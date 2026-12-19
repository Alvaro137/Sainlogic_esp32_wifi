"""
Módulo de análisis agrometeorológico para la Estación Sainlogic Espadaña.

Mantiene una tabla preagregada `resumen_diario` en SQLite (1 fila/día en hora local
Europe/Madrid) para consultas instantáneas (<20 ms) con mínimo desgaste del pendrive USB.
"""

from __future__ import annotations

import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from sqlite3 import Connection
from typing import Any, Dict, List, Optional, Tuple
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


def compute_rain_delta(prev_mm: float, curr_mm: float, dt_seconds: Optional[float] = None) -> float:
    """
    Calcula el incremento real de lluvia entre dos lecturas consecutivas del contador acumulado,
    manejando reinicios del contador (ej. 409.5 -> 0.0 o cambio de pilas) y descartando saltos espurios.
    """
    if curr_mm >= prev_mm:
        delta = curr_mm - prev_mm
        # Descartar saltos corruptos (> 30 mm en menos de 5 minutos)
        if dt_seconds is not None and dt_seconds < 300 and delta > 30.0:
            return 0.0
        # Descartar saltos absurdos puntuales (> 150 mm en un solo paso)
        if delta > 150.0:
            return 0.0
        return delta

    # Reinicio de contador (curr_mm < prev_mm): solo sumamos lo acumulado tras el cero si es plausible
    if 0.0 <= curr_mm <= 50.0:
        return curr_mm
    return 0.0


def ensure_summary_table(db: Connection) -> None:
    """Crea la tabla preagregada `resumen_diario` si no existe."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS resumen_diario (
            fecha TEXT PRIMARY KEY,
            lluvia_mm REAL NOT NULL DEFAULT 0.0,
            temp_min REAL,
            temp_max REAL,
            temp_media REAL,
            helada INTEGER NOT NULL DEFAULT 0,
            max_rate_mmh REAL NOT NULL DEFAULT 0.0,
            rain_duration_min INTEGER NOT NULL DEFAULT 0,
            num_lecturas INTEGER NOT NULL DEFAULT 0
        );
    """)
    db.commit()


def _aggregate_day_rows(rows: List[Tuple[datetime, Optional[float], Optional[float]]]) -> Dict[str, Any]:
    """
    Agrega las lecturas de un solo día: (dt_utc, temp_c, rain_acc_mm).
    Devuelve lluvia total, mín/máx/media de temperatura, helada, intensidad máx (ventana 30m) y duración.
    """
    temps: List[float] = []
    rain_total = 0.0
    prev_rain: Optional[float] = None
    prev_dt: Optional[datetime] = None

    # Ventana deslizante de 30 minutos para intensidad máxima en mm/h
    window: deque[Tuple[float, float]] = deque()
    window_sum = 0.0
    max_rate_mmh = 0.0
    first_rain_ts: Optional[float] = None
    last_rain_ts: Optional[float] = None

    for dt_utc, temp_c, rain_mm in rows:
        if temp_c is not None and -40.0 <= temp_c <= 65.0:
            temps.append(temp_c)

        if rain_mm is not None:
            ts_sec = dt_utc.timestamp()
            if prev_rain is not None:
                dt_sec = (ts_sec - prev_dt.timestamp()) if prev_dt is not None else None
                delta = compute_rain_delta(prev_rain, rain_mm, dt_sec)
                if delta > 0.0:
                    rain_total += delta
                    window.append((ts_sec, delta))
                    window_sum += delta
                    if first_rain_ts is None:
                        first_rain_ts = ts_sec
                    last_rain_ts = ts_sec

                    cutoff = ts_sec - RATE_WINDOW_SECONDS
                    while window and window[0][0] < cutoff:
                        _, old_delta = window.popleft()
                        window_sum -= old_delta

                    # Ventana de 30 min -> * 2 para convertir a mm/h
                    rate = window_sum * (3600.0 / RATE_WINDOW_SECONDS)
                    if rate > max_rate_mmh:
                        max_rate_mmh = rate
            prev_rain = rain_mm
            prev_dt = dt_utc

    temp_min = round(min(temps), 1) if temps else None
    temp_max = round(max(temps), 1) if temps else None
    temp_media = round(sum(temps) / len(temps), 1) if temps else None
    helada = 1 if (temp_min is not None and temp_min <= 0.0) else 0

    duration_min = 0
    if first_rain_ts is not None and last_rain_ts is not None:
        duration_min = max(1, int(round((last_rain_ts - first_rain_ts) / 60.0)))

    return {
        "lluvia_mm": round(rain_total, 1),
        "temp_min": temp_min,
        "temp_max": temp_max,
        "temp_media": temp_media,
        "helada": helada,
        "max_rate_mmh": round(max_rate_mmh, 1),
        "rain_duration_min": duration_min,
        "num_lecturas": len(rows),
    }


def sync_daily_summary(db: Connection, now_utc: Optional[datetime] = None) -> int:
    """
    Sincroniza la tabla `resumen_diario` para todos los días completos anteriores a hoy (hora Madrid).
    Solo escanea en `datos` a partir del último día ya consolidado (o desde el inicio si está vacía).
    Devuelve el número de días insertados/actualizados.
    """
    ensure_summary_table(db)
    now = now_utc or datetime.now(timezone.utc)
    today_madrid = now.astimezone(MADRID_TZ).date()
    today_start_utc = datetime(
        today_madrid.year, today_madrid.month, today_madrid.day, tzinfo=MADRID_TZ
    ).astimezone(timezone.utc)
    today_start_iso = today_start_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")

    cur = db.cursor()
    cur.execute("SELECT MAX(fecha) FROM resumen_diario")
    row = cur.fetchone()
    last_summarized_str = row[0] if row and row[0] else None

    if last_summarized_str:
        last_date = date.fromisoformat(last_summarized_str)
        next_date = last_date + timedelta(days=1)
        if next_date >= today_madrid:
            return 0
        start_utc = datetime(
            next_date.year, next_date.month, next_date.day, tzinfo=MADRID_TZ
        ).astimezone(timezone.utc)
        start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")
        cur.execute(
            """
            SELECT timestamp, temperatura, lluvia
            FROM datos
            WHERE timestamp >= ? AND timestamp < ?
            ORDER BY timestamp ASC, id ASC
            """,
            (start_iso, today_start_iso),
        )
    else:
        cur.execute(
            """
            SELECT timestamp, temperatura, lluvia
            FROM datos
            WHERE timestamp < ?
            ORDER BY timestamp ASC, id ASC
            """,
            (today_start_iso,),
        )

    # Agrupación en streaming por bloques para mantener baja la RAM en Orange Pi
    buckets: Dict[str, List[Tuple[datetime, Optional[float], Optional[float]]]] = {}
    while True:
        batch = cur.fetchmany(5000)
        if not batch:
            break
        for ts_str, temp_raw, rain_raw in batch:
            dt_utc = parse_utc_timestamp(ts_str)
            if dt_utc is None:
                continue
            day_key = dt_utc.astimezone(MADRID_TZ).date().isoformat()
            if day_key >= today_madrid.isoformat():
                continue
            temp_c = (temp_raw / SCALE_FACTOR) if temp_raw is not None else None
            rain_mm = (rain_raw / SCALE_FACTOR) if rain_raw is not None else None
            buckets.setdefault(day_key, []).append((dt_utc, temp_c, rain_mm))

    if not buckets:
        return 0

    records_to_upsert = []
    for day_key in sorted(buckets.keys()):
        agg = _aggregate_day_rows(buckets[day_key])
        records_to_upsert.append((
            day_key,
            agg["lluvia_mm"],
            agg["temp_min"],
            agg["temp_max"],
            agg["temp_media"],
            agg["helada"],
            agg["max_rate_mmh"],
            agg["rain_duration_min"],
            agg["num_lecturas"],
        ))

    cur.executemany(
        """
        INSERT OR REPLACE INTO resumen_diario (
            fecha, lluvia_mm, temp_min, temp_max, temp_media,
            helada, max_rate_mmh, rain_duration_min, num_lecturas
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        records_to_upsert,
    )
    db.commit()
    return len(records_to_upsert)


def _compute_today_and_current_intensity(
    db: Connection, now_utc: datetime
) -> Tuple[Dict[str, Any], float]:
    """
    Calcula el resumen en vivo de hoy (hora Madrid) y la intensidad actual de lluvia (mm/h)
    leyendo únicamente las filas del día en curso en `datos`.
    """
    today_madrid = now_utc.astimezone(MADRID_TZ).date()
    today_start_utc = datetime(
        today_madrid.year, today_madrid.month, today_madrid.day, tzinfo=MADRID_TZ
    ).astimezone(timezone.utc)
    # Incluimos 35 min antes de medianoche por si la ventana de intensidad cruza las 00:00
    query_start_utc = min(
        today_start_utc,
        now_utc - timedelta(minutes=CURRENT_RAIN_LOOKBACK_MINUTES + 5),
    )
    query_start_iso = query_start_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")

    cur = db.cursor()
    cur.execute(
        """
        SELECT timestamp, temperatura, lluvia
        FROM datos
        WHERE timestamp >= ?
        ORDER BY timestamp ASC, id ASC
        """,
        (query_start_iso,),
    )

    today_rows: List[Tuple[datetime, Optional[float], Optional[float]]] = []
    recent_rain_rows: List[Tuple[datetime, float]] = []
    recent_cutoff = now_utc - timedelta(minutes=CURRENT_RAIN_LOOKBACK_MINUTES)

    for ts_str, temp_raw, rain_raw in cur.fetchall():
        dt_utc = parse_utc_timestamp(ts_str)
        if dt_utc is None or dt_utc > now_utc + timedelta(minutes=5):
            continue
        temp_c = (temp_raw / SCALE_FACTOR) if temp_raw is not None else None
        rain_mm = (rain_raw / SCALE_FACTOR) if rain_raw is not None else None

        if dt_utc >= today_start_utc:
            today_rows.append((dt_utc, temp_c, rain_mm))
        if dt_utc >= recent_cutoff and rain_mm is not None:
            recent_rain_rows.append((dt_utc, rain_mm))

    today_agg = _aggregate_day_rows(today_rows)

    # Intensidad actual: suma de deltas en los últimos 30 min extrapolada a mm/h
    current_rate_mmh = 0.0
    if len(recent_rain_rows) >= 2:
        last_dt = recent_rain_rows[-1][0]
        if (now_utc - last_dt).total_seconds() <= CURRENT_RAIN_STALE_MINUTES * 60:
            rain_window = 0.0
            for i in range(1, len(recent_rain_rows)):
                prev_dt, prev_val = recent_rain_rows[i - 1]
                curr_dt, curr_val = recent_rain_rows[i]
                delta = compute_rain_delta(prev_val, curr_val, (curr_dt - prev_dt).total_seconds())
                rain_window += delta
            current_rate_mmh = round(rain_window * (60.0 / CURRENT_RAIN_LOOKBACK_MINUTES), 1)

    return today_agg, current_rate_mmh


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

    for d in dates:
        rec = daily_map.get(d)
        if not rec:
            continue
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
               helada, max_rate_mmh, rain_duration_min, num_lecturas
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
        }

    # 3. Calcular hoy en vivo e intensidad actual
    today_agg, current_rate_mmh = _compute_today_and_current_intensity(db, now)
    if today_agg["num_lecturas"] > 0:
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
            eff_rate = rec["max_rate_mmh"] if rec["max_rate_mmh"] > 0 else round(rec["lluvia_mm"] / 2.0, 1)
            cls = classify_rain_intensity(eff_rate)
            last_useful = {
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
                rain_cumulative.append(None)
                temp_min_list.append(None)
                temp_max_list.append(None)
                temp_mean_list.append(None)
                frost_monthly.append(None)
                continue

            recs = m_map.get(midx, [])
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
                temp_min_list.append(round(sum(mins) / len(mins), 1) if mins else None)
                temp_max_list.append(round(sum(maxs) / len(maxs), 1) if maxs else None)
                temp_mean_list.append(round(sum(means) / len(means), 1) if means else None)
                frost_monthly.append(frosts)
            else:
                rain_monthly.append(0.0 if has_started else None)
                rain_cumulative.append(running_rain if has_started else None)
                temp_min_list.append(None)
                temp_max_list.append(None)
                temp_mean_list.append(None)
                frost_monthly.append(0 if has_started else None)

        # Métricas comparables a la misma fecha del año agrícola (Oct 1 -> hoy)
        ytd_recs = ytd_buckets.get(ykey, [])
        ytd_rain = round(sum(r["lluvia_mm"] for r in ytd_recs), 1)
        ytd_means = [r["temp_media"] for r in ytd_recs if r["temp_media"] is not None]
        ytd_temp_mean = round(sum(ytd_means) / len(ytd_means), 1) if ytd_means else None
        ytd_frost = sum(1 for r in ytd_recs if r["helada"])
        total_rain = round(sum(v for v in rain_monthly if v is not None), 1)

        years_payload[ykey] = {
            "rain_monthly": rain_monthly,
            "rain_cumulative": rain_cumulative,
            "temp_min": temp_min_list,
            "temp_max": temp_max_list,
            "temp_mean": temp_mean_list,
            "frost_days": frost_monthly,
            "total_rain": total_rain,
            "ytd_rain": ytd_rain,
            "ytd_temp_mean": ytd_temp_mean,
            "ytd_frost_days": ytd_frost,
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
            "current_year": current_agri_key,
            "current_month_index": current_month_idx,
            "available_years": list(years_payload.keys()),
            "years": years_payload,
        },
    }

    if use_cache and db_cache_key:
        _ANALYSIS_CACHE[db_cache_key] = (time.monotonic(), payload)

    return payload
