"""
Módulo de análisis agrometeorológico para la Estación Sainlogic Espadaña.

Mantiene una tabla preagregada `resumen_diario` en SQLite (1 fila/día en hora local
Europe/Madrid) para consultas instantáneas (<20 ms) con mínimo desgaste del pendrive USB.
"""

from __future__ import annotations

import calendar
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from sqlite3 import Connection
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

MADRID_TZ = ZoneInfo("Europe/Madrid")
SCALE_FACTOR = 10.0
USEFUL_RAIN_THRESHOLD_MM = 2.0
RATE_WINDOW_SECONDS = 1800  # Ventana deslizante de 30 min -> pasos de 0.3 mm mapean limpio a mm/h
CURRENT_RAIN_LOOKBACK_MINUTES = 30
CURRENT_RAIN_STALE_MINUTES = 20

AGRI_MONTH_NUMS = [10, 11, 12, 1, 2, 3, 4, 5, 6, 7, 8, 9]
AGRI_MONTH_LABELS = ["Oct", "Nov", "Dic", "Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep"]
ES_MONTH_SHORT = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

# Caché en memoria TTL (60s) indexada por ruta de BD para no interferir con tests
_ANALYSIS_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
CACHE_TTL_SECONDS = 60.0


def invalidate_analysis_cache() -> None:
    """Limpia la caché en memoria del endpoint de análisis."""
    _ANALYSIS_CACHE.clear()


def classify_rain_intensity(rate_mmh: float) -> Dict[str, str]:
    """
    Clasifica la intensidad de lluvia (mm/h = L/m²·h) en la escala de campo:
    Mojabobos, Chiriviri, Lluvia, Chaparrón, Diluvio.
    """
    if rate_mmh is None or rate_mmh <= 0.0:
        return {"label": "Sin lluvia", "slug": "none", "description": "Sin precipitación"}
    if rate_mmh < 1.0:
        return {"label": "Mojabobos", "slug": "mojabobos", "description": "Apenas moja"}
    if rate_mmh < 2.5:
        return {"label": "Chiriviri", "slug": "chiriviri", "description": "Fina pero constante"}
    if rate_mmh < 8.0:
        return {"label": "Lluvia", "slug": "lluvia", "description": "De la buena, cala el terreno"}
    if rate_mmh < 25.0:
        return {"label": "Chaparrón", "slug": "chaparron", "description": "Cae con ganas"}
    return {"label": "Diluvio", "slug": "diluvio", "description": "¡Saca la barca!"}


def parse_utc_timestamp(ts: str) -> Optional[datetime]:
    """Convierte timestamps ISO guardados en SQLite (UTC naive o con Z/+00:00) a datetime UTC."""
    if not ts:
        return None
    s = str(ts).strip()
    if s.endswith("+00:00Z"):
        s = s[:-1]
    elif s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.fromisoformat(s.replace(" ", "T"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Clasificación de cada paso del contador acumulado de lluvia
# ---------------------------------------------------------------------------
LIVE_MAX_GAP_S = 30 * 60            # intervalo "continuo": la estación estaba enviando datos
ESTIMATE_MAX_GAP_DAYS = 7           # hasta aquí repartimos la lluvia caída sin conexión
MAX_LIVE_RATE_MMH = 200.0           # por encima es un salto espurio del contador
MIN_RATE_WINDOW_S = 300.0           # suelo de dt para no inflar la tasa si dos lecturas llegan casi juntas
MAX_GAP_MM_PER_DAY = 150.0          # plausibilidad de la lluvia acumulada durante un hueco
SUMMARY_SCHEMA_VERSION = 2
MIN_MONTH_COVERAGE = 0.8            # fracción de días con dato para tratar un mes como comparable
STAT_MIN_TEMP_DAYS = 5              # días con datos para dar una media mensual de temperatura


def classify_rain_step(prev_mm: float, curr_mm: float, dt_seconds: Optional[float]) -> Tuple[str, float]:
    """
    Interpreta el paso del contador acumulado entre dos lecturas consecutivas.
    Devuelve (tipo, mm):
      - "live":   lluvia medida con la estación enviando datos (dt <= 30 min). Sirve para intensidad.
      - "gap":    la estación estuvo sin conexión (30 min < dt <= 7 días). El contador sigue sumando,
                  así que los mm son reales pero no sabemos cuándo cayeron: se reparten.
      - "glitch": salto físicamente imposible del contador. Se ignora.
      - "skip":   hueco demasiado largo (> 7 días) para atribuir la lluvia a ningún día.
    """
    dt = max(0.0, float(dt_seconds)) if dt_seconds is not None else 0.0

    if curr_mm < prev_mm:
        # Reinicio del contador (cambio de pilas, nuevo offset): solo cuenta lo acumulado tras el cero.
        mm = curr_mm if 0.0 <= curr_mm <= 50.0 else 0.0
        if dt <= LIVE_MAX_GAP_S:
            return "live", mm
        if dt <= ESTIMATE_MAX_GAP_DAYS * 86400:
            return "gap", mm
        return "skip", 0.0

    delta = curr_mm - prev_mm
    if dt <= LIVE_MAX_GAP_S:
        rate = delta / (max(dt, MIN_RATE_WINDOW_S) / 3600.0)
        if rate > MAX_LIVE_RATE_MMH:
            return "glitch", 0.0
        return "live", delta
    if dt <= ESTIMATE_MAX_GAP_DAYS * 86400:
        if delta > MAX_GAP_MM_PER_DAY * max(dt / 86400.0, 1.0):
            return "glitch", 0.0
        return "gap", delta
    return "skip", 0.0


def compute_rain_delta(prev_mm: float, curr_mm: float, dt_seconds: Optional[float] = None) -> float:
    """mm de lluvia entre dos lecturas del contador (ignora saltos espurios; incluye lluvia de huecos)."""
    kind, mm = classify_rain_step(prev_mm, curr_mm, dt_seconds)
    return mm if kind in ("live", "gap") else 0.0


# ---------------------------------------------------------------------------
# Tabla resumen_diario (v2)
# ---------------------------------------------------------------------------
_SUMMARY_COLUMNS = (
    "fecha", "lluvia_mm", "lluvia_estimada_mm", "temp_min", "temp_max", "temp_media",
    "helada", "max_rate_mmh", "rain_duration_min", "cobertura_h", "num_lecturas",
)


def ensure_summary_table(db: Connection) -> None:
    """
    Crea `resumen_diario`. Es una tabla derivada: si el algoritmo cambia (user_version < 2) se
    descarta y se reconstruye desde `datos` en la siguiente sincronización.
    """
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version < SUMMARY_SCHEMA_VERSION:
        db.execute("DROP TABLE IF EXISTS resumen_diario")
    db.execute("""
        CREATE TABLE IF NOT EXISTS resumen_diario (
            fecha TEXT PRIMARY KEY,
            lluvia_mm REAL NOT NULL DEFAULT 0.0,
            lluvia_estimada_mm REAL NOT NULL DEFAULT 0.0,
            temp_min REAL,
            temp_max REAL,
            temp_media REAL,
            helada INTEGER NOT NULL DEFAULT 0,
            max_rate_mmh REAL NOT NULL DEFAULT 0.0,
            rain_duration_min INTEGER NOT NULL DEFAULT 0,
            cobertura_h REAL NOT NULL DEFAULT 0.0,
            num_lecturas INTEGER NOT NULL DEFAULT 0
        );
    """)
    if version < SUMMARY_SCHEMA_VERSION:
        db.execute(f"PRAGMA user_version = {SUMMARY_SCHEMA_VERSION}")
    db.commit()


class _DayAcc:
    """Acumulador diario en streaming (sin guardar lecturas en memoria)."""

    __slots__ = ("n", "t_min", "t_max", "t_sum", "t_n", "rain_live", "rain_est",
                 "max_rate", "first_rain", "last_rain", "cov_s")

    def __init__(self) -> None:
        self.n = 0
        self.t_min: Optional[float] = None
        self.t_max: Optional[float] = None
        self.t_sum = 0.0
        self.t_n = 0
        self.rain_live = 0.0
        self.rain_est = 0.0
        self.max_rate = 0.0
        self.first_rain: Optional[float] = None
        self.last_rain: Optional[float] = None
        self.cov_s = 0.0

    def add_temp(self, t: float) -> None:
        self.t_min = t if self.t_min is None else min(self.t_min, t)
        self.t_max = t if self.t_max is None else max(self.t_max, t)
        self.t_sum += t
        self.t_n += 1

    def to_record(self) -> Dict[str, Any]:
        t_min = round(self.t_min, 1) if self.t_min is not None else None
        duration = 0
        if self.first_rain is not None and self.last_rain is not None:
            duration = max(1, int(round((self.last_rain - self.first_rain) / 60.0)))
        return {
            "lluvia_mm": round(self.rain_live + self.rain_est, 1),
            "lluvia_estimada_mm": round(self.rain_est, 1),
            "temp_min": t_min,
            "temp_max": round(self.t_max, 1) if self.t_max is not None else None,
            "temp_media": round(self.t_sum / self.t_n, 1) if self.t_n else None,
            "helada": 1 if (t_min is not None and t_min <= 0.0) else 0,
            "max_rate_mmh": round(self.max_rate, 1),
            "rain_duration_min": duration,
            "cobertura_h": round(self.cov_s / 3600.0, 1),
            "num_lecturas": self.n,
        }


def _madrid_day_bounds(d: date) -> Tuple[datetime, datetime]:
    start = datetime(d.year, d.month, d.day, tzinfo=MADRID_TZ).astimezone(timezone.utc)
    nxt = d + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=MADRID_TZ).astimezone(timezone.utc)
    return start, end


def _fold_readings(
    readings: Iterable[Tuple[datetime, Optional[float], Optional[float]]],
    carry: Optional[Tuple[datetime, float]] = None,
) -> Tuple[Dict[date, _DayAcc], deque, Optional[datetime]]:
    """
    Recorre lecturas ordenadas (dt_utc, temp_c, lluvia_acumulada_mm) y reparte temperatura y lluvia por día
    local (Europe/Madrid). `carry` es la última lectura anterior al primer día a calcular.
    Devuelve (días, ventana de intensidad de los últimos 30 min, instante de la última lectura).
    """
    days: Dict[date, _DayAcc] = {}
    window: deque = deque()
    window_sum = 0.0
    prev_dt: Optional[datetime] = carry[0] if carry else None
    prev_rain: Optional[float] = carry[1] if carry else None
    last_dt: Optional[datetime] = None

    for dt_utc, temp_c, rain_mm in readings:
        day = dt_utc.astimezone(MADRID_TZ).date()
        acc = days.get(day)
        if acc is None:
            acc = days[day] = _DayAcc()
        acc.n += 1
        last_dt = dt_utc
        if temp_c is not None and -40.0 <= temp_c <= 65.0:
            acc.add_temp(temp_c)
        if rain_mm is None:
            continue

        if prev_rain is not None and prev_dt is not None:
            dt_s = (dt_utc - prev_dt).total_seconds()
            kind, mm = classify_rain_step(prev_rain, rain_mm, dt_s)
            if kind == "live":
                acc.cov_s += max(dt_s, 0.0)
                if mm > 0.0:
                    acc.rain_live += mm
                    ts = dt_utc.timestamp()
                    window.append((ts, mm))
                    window_sum += mm
                    while window and window[0][0] < ts - RATE_WINDOW_SECONDS:
                        window_sum -= window.popleft()[1]
                    rate = window_sum * (3600.0 / RATE_WINDOW_SECONDS)
                    if rate > acc.max_rate:
                        acc.max_rate = rate
                    if acc.first_rain is None:
                        acc.first_rain = ts
                    acc.last_rain = ts
            elif kind == "gap":
                _spread_gap_rain(days, prev_dt, dt_utc, mm)
        prev_dt, prev_rain = dt_utc, rain_mm

    return days, window, last_dt


def _spread_gap_rain(days: Dict[date, _DayAcc], start: datetime, end: datetime, mm: float) -> None:
    """Reparte `mm` de forma uniforme entre start y end por día local; crea los días vacíos del hueco."""
    total_s = max((end - start).total_seconds(), 1.0)
    d = start.astimezone(MADRID_TZ).date()
    last = end.astimezone(MADRID_TZ).date()
    while d <= last:
        d_start, d_end = _madrid_day_bounds(d)
        overlap = (min(end, d_end) - max(start, d_start)).total_seconds()
        acc = days.get(d)
        if acc is None:
            acc = days[d] = _DayAcc()
        if overlap > 0 and mm > 0:
            acc.rain_est += mm * (overlap / total_s)
        d += timedelta(days=1)


def _iter_rows(cur) -> Iterator[Tuple[datetime, Optional[float], Optional[float]]]:
    while True:
        batch = cur.fetchmany(5000)
        if not batch:
            return
        for ts_str, temp_raw, rain_raw in batch:
            dt_utc = parse_utc_timestamp(ts_str)
            if dt_utc is None:
                continue
            yield (
                dt_utc,
                (temp_raw / SCALE_FACTOR) if temp_raw is not None else None,
                (rain_raw / SCALE_FACTOR) if rain_raw is not None else None,
            )


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")


def _load_carry(db: Connection, before_utc: datetime) -> Optional[Tuple[datetime, float]]:
    row = db.execute(
        "SELECT timestamp, lluvia FROM datos WHERE timestamp < ? AND lluvia IS NOT NULL "
        "ORDER BY timestamp DESC, id DESC LIMIT 1",
        (_iso(before_utc),),
    ).fetchone()
    if not row:
        return None
    dt = parse_utc_timestamp(row[0])
    return (dt, row[1] / SCALE_FACTOR) if dt else None


def sync_daily_summary(db: Connection, now_utc: Optional[datetime] = None) -> int:
    """
    Consolida en `resumen_diario` los días completos anteriores a hoy (hora Madrid).
    En cada tanda nueva se recalculan también los últimos 7 días, porque la lluvia de un hueco puede
    repartirse hacia atrás. Solo se escribe lo que cambia (menos desgaste del pendrive).
    Devuelve el número de días nuevos o modificados.
    """
    ensure_summary_table(db)
    now = now_utc or datetime.now(timezone.utc)
    today = now.astimezone(MADRID_TZ).date()
    today_start_utc, _ = _madrid_day_bounds(today)

    cur = db.cursor()
    last = cur.execute("SELECT MAX(fecha) FROM resumen_diario").fetchone()[0]
    start_date: Optional[date] = None
    if last:
        last_date = date.fromisoformat(last)
        if last_date + timedelta(days=1) >= today:
            return 0
        start_date = last_date - timedelta(days=ESTIMATE_MAX_GAP_DAYS)

    if start_date is not None:
        start_utc, _ = _madrid_day_bounds(start_date)
        carry = _load_carry(db, start_utc)
        cur.execute(
            "SELECT timestamp, temperatura, lluvia FROM datos WHERE timestamp >= ? AND timestamp < ? "
            "ORDER BY timestamp ASC, id ASC",
            (_iso(start_utc), _iso(today_start_utc)),
        )
    else:
        carry = None
        cur.execute(
            "SELECT timestamp, temperatura, lluvia FROM datos WHERE timestamp < ? ORDER BY timestamp ASC, id ASC",
            (_iso(today_start_utc),),
        )

    days, _, _ = _fold_readings(_iter_rows(cur), carry)
    records = {
        d.isoformat(): acc.to_record()
        for d, acc in days.items()
        if d < today and (start_date is None or d >= start_date)
    }
    if not records:
        return 0

    existing = {}
    if start_date is not None:
        for row in db.execute(
            f"SELECT {', '.join(_SUMMARY_COLUMNS)} FROM resumen_diario WHERE fecha >= ?", (start_date.isoformat(),)
        ):
            existing[row[0]] = tuple(row[1:])

    to_write = []
    for fecha, rec in sorted(records.items()):
        values = tuple(rec[c] for c in _SUMMARY_COLUMNS[1:])
        if existing.get(fecha) != values:
            to_write.append((fecha,) + values)

    if to_write:
        placeholders = ", ".join("?" for _ in _SUMMARY_COLUMNS)
        db.executemany(
            f"INSERT OR REPLACE INTO resumen_diario ({', '.join(_SUMMARY_COLUMNS)}) VALUES ({placeholders})",
            to_write,
        )
        db.commit()
    return len(to_write)


def _compute_today_and_current_intensity(
    db: Connection, now_utc: datetime
) -> Tuple[Optional[Dict[str, Any]], float]:
    """Resumen en vivo de hoy (hora Madrid) e intensidad actual (mm/h) con solo las lecturas de hoy."""
    today = now_utc.astimezone(MADRID_TZ).date()
    today_start_utc, _ = _madrid_day_bounds(today)
    carry = _load_carry(db, today_start_utc)
    cur = db.cursor()
    cur.execute(
        "SELECT timestamp, temperatura, lluvia FROM datos WHERE timestamp >= ? AND timestamp <= ? "
        "ORDER BY timestamp ASC, id ASC",
        (_iso(today_start_utc), _iso(now_utc + timedelta(minutes=5))),
    )
    days, window, last_dt = _fold_readings(_iter_rows(cur), carry)

    acc = days.get(today)
    record = acc.to_record() if acc is not None and acc.n > 0 else None

    current_rate = 0.0
    if last_dt is not None and (now_utc - last_dt).total_seconds() <= CURRENT_RAIN_STALE_MINUTES * 60:
        cutoff = last_dt.timestamp() - RATE_WINDOW_SECONDS
        recent = sum(mm for ts, mm in window if ts >= cutoff)
        current_rate = round(recent * (3600.0 / RATE_WINDOW_SECONDS), 1)
    return record, current_rate


def get_agri_year_key(d: date) -> str:
    """Devuelve la etiqueta del año agrícola (Oct -> Sep), ej. '2026/27'."""
    start_year = d.year if d.month >= 10 else d.year - 1
    end_short = (start_year + 1) % 100
    return f"{start_year}/{end_short:02d}"


def get_agri_month_index(month: int) -> int:
    """Oct=0, Nov=1, Dic=2, Ene=3 ... Sep=11."""
    return (month - 10) % 12


def get_agri_day_of_year(d: date) -> int:
    """Número de día dentro del año agrícola (1 Oct = 0)."""
    start_year = d.year if d.month >= 10 else d.year - 1
    return (d - date(start_year, 10, 1)).days


def _format_short_date(d: date) -> str:
    return f"{d.day} {ES_MONTH_SHORT[d.month]}"


def _summarize_range(
    daily_map: Dict[date, Dict[str, Any]], dates: List[date], label: str, sub: str
) -> Dict[str, Any]:
    rain_total = 0.0
    mins: List[float] = []
    maxs: List[float] = []
    max_rate = 0.0
    rain_days = 0
    frost_days = 0
    known_days = 0

    for d in dates:
        rec = daily_map.get(d)
        if not rec:
            continue
        known_days += 1
        r = rec.get("lluvia_mm") or 0.0
        rain_total += r
        if r >= 0.3:
            rain_days += 1
        if rec.get("temp_min") is not None:
            mins.append(rec["temp_min"])
        if rec.get("temp_max") is not None:
            maxs.append(rec["temp_max"])
        if rec.get("helada"):
            frost_days += 1
        if (rec.get("max_rate_mmh") or 0.0) > max_rate:
            max_rate = rec["max_rate_mmh"]

    t_min = round(min(mins), 1) if mins else None
    t_max = round(max(maxs), 1) if maxs else None

    return {
        "label": label,
        "sub": sub,
        "rain_mm": round(rain_total, 1),
        "temp_min": t_min,
        "temp_max": t_max,
        "frost": (t_min is not None and t_min <= 0.0) or frost_days > 0,
        "frost_days": frost_days,
        "rain_days": rain_days,
        "known_days": known_days,
        "total_days": len(dates),
        "max_rate_mmh": round(max_rate, 1),
        "max_rate_class": classify_rain_intensity(max_rate)["label"],
    }


def build_analysis_payload(
    db: Connection,
    db_cache_key: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Construye el payload completo para `/api/analisis`:
    - Resumen de Hoy, Ayer, Últimos 7 días y Último mes (lluvia, Tª mín/máx, helada, intensidad máx)
    - Intensidad actual y máximas recientes con escala (Mojabobos -> Diluvio)
    - Última lluvia útil (>= 2 L/m²)
    - Comparativa de Año Agrícola (Oct -> Sep) mensual y acumulada para lluvia y temperatura
    """
    if use_cache and db_cache_key:
        cached = _ANALYSIS_CACHE.get(db_cache_key)
        if cached and (time.monotonic() - cached[0]) < CACHE_TTL_SECONDS:
            return cached[1]

    now = now_utc or datetime.now(timezone.utc)
    today_madrid = now.astimezone(MADRID_TZ).date()

    # 1. Consolidar días pasados en resumen_diario
    sync_daily_summary(db, now_utc=now)

    # 2. Leer todos los días históricos de resumen_diario (~365 filas/año, <2 ms)
    cur = db.cursor()
    cur.execute("""
        SELECT fecha, lluvia_mm, temp_min, temp_max, temp_media,
               helada, max_rate_mmh, rain_duration_min, num_lecturas, lluvia_estimada_mm
        FROM resumen_diario
        ORDER BY fecha ASC
    """)
    daily_map: Dict[date, Dict[str, Any]] = {}
    for row in cur.fetchall():
        d = date.fromisoformat(row[0])
        daily_map[d] = {
            "lluvia_mm": float(row[1] or 0.0),
            "temp_min": row[2],
            "temp_max": row[3],
            "temp_media": row[4],
            "helada": int(row[5] or 0),
            "max_rate_mmh": float(row[6] or 0.0),
            "rain_duration_min": int(row[7] or 0),
            "num_lecturas": int(row[8] or 0),
            "lluvia_estimada_mm": float(row[9] or 0.0),
        }

    # 3. Calcular hoy en vivo e intensidad actual
    today_agg, current_rate_mmh = _compute_today_and_current_intensity(db, now)
    if today_agg is not None:
        daily_map[today_madrid] = today_agg

    # 4. Periodos: Hoy, Ayer, Últimos 7 días, Último mes (30 días)
    yesterday = today_madrid - timedelta(days=1)
    last_7_dates = [today_madrid - timedelta(days=i) for i in range(7)]
    last_30_dates = [today_madrid - timedelta(days=i) for i in range(30)]

    periods = {
        "today": _summarize_range(daily_map, [today_madrid], "Hoy", _format_short_date(today_madrid)),
        "yesterday": _summarize_range(daily_map, [yesterday], "Ayer", _format_short_date(yesterday)),
        "last_7d": _summarize_range(daily_map, last_7_dates, "Últimos 7 días", "7 días"),
        "last_30d": _summarize_range(daily_map, last_30_dates, "Último mes", "30 días"),
    }

    # 5. Intensidad actual y máximas recientes
    curr_class = classify_rain_intensity(current_rate_mmh)
    today_max_rate = periods["today"]["max_rate_mmh"]
    last_7d_max_rate = periods["last_7d"]["max_rate_mmh"]
    last_30d_max_rate = periods["last_30d"]["max_rate_mmh"]

    intensity = {
        "current_mmh": current_rate_mmh,
        "current_label": curr_class["label"],
        "current_slug": curr_class["slug"],
        "current_description": curr_class["description"],
        "is_raining": current_rate_mmh > 0.0,
        "today_max_mmh": today_max_rate,
        "today_max_label": classify_rain_intensity(today_max_rate)["label"],
        "today_max_slug": classify_rain_intensity(today_max_rate)["slug"],
        "last_7d_max_mmh": last_7d_max_rate,
        "last_7d_max_label": classify_rain_intensity(last_7d_max_rate)["label"],
        "last_30d_max_mmh": last_30d_max_rate,
        "last_30d_max_label": classify_rain_intensity(last_30d_max_rate)["label"],
    }

    # 6. Última lluvia útil (>= 2.0 L/m²)
    last_useful: Optional[Dict[str, Any]] = None
    for d in sorted(daily_map.keys(), reverse=True):
        if d > today_madrid:
            continue
        rec = daily_map[d]
        if rec["lluvia_mm"] >= USEFUL_RAIN_THRESHOLD_MM:
            estimated = rec["lluvia_estimada_mm"] > 0.5 * rec["lluvia_mm"]
            if estimated:
                cls = {"label": "Estimada", "slug": "estimada",
                       "description": "Cayó mientras la estación no enviaba datos"}
            else:
                cls = classify_rain_intensity(rec["max_rate_mmh"])
            last_useful = {
                "estimated": estimated,
                "threshold_mm": USEFUL_RAIN_THRESHOLD_MM,
                "date": d.isoformat(),
                "date_short": _format_short_date(d),
                "days_ago": (today_madrid - d).days,
                "rain_mm": round(rec["lluvia_mm"], 1),
                "max_rate_mmh": round(rec["max_rate_mmh"], 1),
                "duration_min": rec["rain_duration_min"],
                "label": cls["label"],
                "slug": cls["slug"],
                "description": cls["description"],
            }
            break

    # 7. Comparativa de Año Agrícola (Oct -> Sep)
    current_agri_key = get_agri_year_key(today_madrid)
    current_month_idx = get_agri_month_index(today_madrid.month)
    current_agri_doy = get_agri_day_of_year(today_madrid)

    # Agrupar días por (agri_year, month_idx)
    agri_buckets: Dict[str, Dict[int, List[Dict[str, Any]]]] = {}
    ytd_buckets: Dict[str, List[Dict[str, Any]]] = {}
    ytd_days = current_agri_doy + 1  # días del año agrícola transcurridos hasta hoy (incluido)

    for d, rec in daily_map.items():
        if d > today_madrid:
            continue
        ykey = get_agri_year_key(d)
        midx = get_agri_month_index(d.month)
        agri_buckets.setdefault(ykey, {}).setdefault(midx, []).append(rec)

        if get_agri_day_of_year(d) <= current_agri_doy:
            ytd_buckets.setdefault(ykey, []).append(rec)

    # Asegurar que el año actual aparece aunque aún no tenga datos
    agri_buckets.setdefault(current_agri_key, {})
    ytd_buckets.setdefault(current_agri_key, [])

    years_payload: Dict[str, Any] = {}
    for ykey in sorted(agri_buckets.keys(), reverse=True):
        m_map = agri_buckets[ykey]
        is_current = ykey == current_agri_key

        rain_monthly: List[Optional[float]] = []
        rain_coverage: List[Optional[float]] = []
        temp_coverage: List[Optional[float]] = []
        rain_cumulative: List[Optional[float]] = []
        temp_min_list: List[Optional[float]] = []
        temp_max_list: List[Optional[float]] = []
        temp_mean_list: List[Optional[float]] = []
        frost_monthly: List[Optional[int]] = []

        running_rain = 0.0
        has_started = False

        for midx in range(12):
            if is_current and midx > current_month_idx:
                rain_monthly.append(None)
                rain_coverage.append(None)
                temp_coverage.append(None)
                rain_cumulative.append(None)
                temp_min_list.append(None)
                temp_max_list.append(None)
                temp_mean_list.append(None)
                frost_monthly.append(None)
                continue

            recs = m_map.get(midx, [])
            month_year = int(ykey[:4]) + (1 if midx >= 3 else 0)
            month_num = AGRI_MONTH_NUMS[midx]
            days_in_month = calendar.monthrange(month_year, month_num)[1]
            if is_current and midx == current_month_idx:
                days_in_month = today_madrid.day  # solo los días transcurridos
            rain_coverage.append(round(min(1.0, len(recs) / days_in_month), 2))
            temp_days = sum(1 for r in recs if r["temp_media"] is not None)
            temp_coverage.append(round(min(1.0, temp_days / days_in_month), 2))
            if recs:
                has_started = True
                m_rain = round(sum(r["lluvia_mm"] for r in recs), 1)
                running_rain = round(running_rain + m_rain, 1)

                mins = [r["temp_min"] for r in recs if r["temp_min"] is not None]
                maxs = [r["temp_max"] for r in recs if r["temp_max"] is not None]
                means = [r["temp_media"] for r in recs if r["temp_media"] is not None]
                frosts = sum(1 for r in recs if r["helada"])

                rain_monthly.append(m_rain)
                rain_cumulative.append(running_rain)
                enough = len(means) >= STAT_MIN_TEMP_DAYS
                temp_min_list.append(round(sum(mins) / len(mins), 1) if mins and enough else None)
                temp_max_list.append(round(sum(maxs) / len(maxs), 1) if maxs and enough else None)
                temp_mean_list.append(round(sum(means) / len(means), 1) if means and enough else None)
                frost_monthly.append(frosts)
            else:
                # Mes sin ningún dato: es "sin datos", no "0 mm"
                rain_monthly.append(None)
                rain_cumulative.append(running_rain if has_started else None)
                temp_min_list.append(None)
                temp_max_list.append(None)
                temp_mean_list.append(None)
                frost_monthly.append(None)

        # Métricas comparables a la misma fecha del año agrícola (Oct 1 -> hoy)
        ytd_recs = ytd_buckets.get(ykey, [])
        ytd_rain = round(sum(r["lluvia_mm"] for r in ytd_recs), 1)
        ytd_means = [r["temp_media"] for r in ytd_recs if r["temp_media"] is not None]
        ytd_temp_mean = round(sum(ytd_means) / len(ytd_means), 1) if ytd_means else None
        ytd_frost = sum(1 for r in ytd_recs if r["helada"])
        ytd_temp_days = len(ytd_means)
        total_rain = round(sum(v for v in rain_monthly if v is not None), 1)

        years_payload[ykey] = {
            "rain_monthly": rain_monthly,
            "rain_coverage": rain_coverage,
            "temp_coverage": temp_coverage,
            "rain_cumulative": rain_cumulative,
            "temp_min": temp_min_list,
            "temp_max": temp_max_list,
            "temp_mean": temp_mean_list,
            "frost_days": frost_monthly,
            "total_rain": total_rain,
            "ytd_rain": ytd_rain,
            "ytd_temp_mean": ytd_temp_mean,
            "ytd_frost_days": ytd_frost,
            "ytd_rain_coverage": round(min(1.0, len(ytd_recs) / ytd_days), 2),
            "ytd_temp_coverage": round(min(1.0, ytd_temp_days / ytd_days), 2),
        }

    payload = {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "timezone": "Europe/Madrid",
        "today_iso": today_madrid.isoformat(),
        "periods": periods,
        "intensity": intensity,
        "last_useful_rain": last_useful,
        "agricultural_years": {
            "months": AGRI_MONTH_LABELS,
            "min_coverage": MIN_MONTH_COVERAGE,
            "current_year": current_agri_key,
            "current_month_index": current_month_idx,
            "available_years": list(years_payload.keys()),
            "years": years_payload,
        },
    }

    if use_cache and db_cache_key:
        _ANALYSIS_CACHE[db_cache_key] = (time.monotonic(), payload)

    return payload
