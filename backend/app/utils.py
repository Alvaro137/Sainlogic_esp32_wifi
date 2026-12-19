"""
Utilidades de persistencia, decodificación y cálculo de métricas para la estación meteorológica.
"""

import os
import sqlite3
from sqlite3 import Connection
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional
from pathlib import Path

from pydantic import ValidationError
from .models import WeatherReading

# Configuración de rutas
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

# Rutas estándar en pendrive USB (Linux / Orange Pi)
USB_BASE_DIR = Path("/mnt/usb")
USB_METEO_DIR = USB_BASE_DIR / "meteo_data"
USB_DEFAULT_DB = USB_METEO_DIR / "datos.db"


def resolve_db_path() -> Path:
    """
    Resuelve dinámicamente la ruta a la base de datos SQLite 'datos.db'.
    Prioridad:
    1. Variable de entorno METEO_DB_PATH (si está definida).
    2. Pendrive USB: /mnt/usb/meteo_data/datos.db si existe y es accesible/escribible.
    3. Pendrive USB: /mnt/usb si está montado y es escribible (crea meteo_data/datos.db).
    4. Fallback local en tarjeta SD/disco: backend/data/datos.db.
    """
    # 1. Variable de entorno METEO_DB_PATH
    env_path = os.getenv("METEO_DB_PATH")
    if env_path:
        p = Path(env_path).resolve()
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        except OSError as e:
            print(f"[DB] Advertencia: No se pudo crear directorio para METEO_DB_PATH ({p}): {e}")

    # 2. Archivo en pendrive USB existente
    try:
        if USB_DEFAULT_DB.exists() and os.access(USB_DEFAULT_DB, os.W_OK):
            return USB_DEFAULT_DB
    except OSError:
        pass

    # 3. Directorio /mnt/usb montado y escribible
    try:
        if USB_BASE_DIR.exists() and os.access(USB_BASE_DIR, os.W_OK):
            USB_METEO_DIR.mkdir(parents=True, exist_ok=True)
            return USB_DEFAULT_DB
    except OSError:
        pass

    # 4. Fallback local estándar (backend/data/datos.db)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    return DATA_DIR / "datos.db"


def get_db_path() -> Path:
    """Devuelve la ruta actual resuelta para la base de datos."""
    return resolve_db_path()


DB_PATH = get_db_path()

# Factores de escala para almacenamiento eficiente en enteros de 1 decimal
SCALE_FACTOR = 10.0
SCALED_FIELDS = ['temperatura', 'lluvia', 'viento_medio', 'rafaga', 'direccion']


def debugprint(msg: str, debug_flag: bool = False) -> None:
    if debug_flag:
        print(msg)


def scale_value(value: Optional[float]) -> int:
    """Convierte un valor float en entero escalado."""
    if value is None:
        return 0
    return int(round(value * SCALE_FACTOR))


def descale_value(value: Optional[int]) -> Optional[float]:
    """Convierte un entero escalado de la base de datos a su float real."""
    if value is None:
        return None
    return value / SCALE_FACTOR


def process_db_row(row: sqlite3.Row) -> Dict[str, Any]:
    """Mapea una fila de SQLite a un diccionario con valores en unidades reales."""
    record = dict(row)
    for field in SCALED_FIELDS:
        if field in record and record[field] is not None:
            record[field] = descale_value(record[field])
    return record


def get_db():
    """
    Dependency injection para FastAPI.
    Abre conexión con optimizaciones WAL y la cierra al finalizar la solicitud.
    """
    target_path = get_db_path()
    conn = sqlite3.connect(target_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row

    # WAL para escrituras concurrentes
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")

    try:
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    target_path = get_db_path()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS datos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            temperatura INTEGER,
            humedad INTEGER,
            lluvia INTEGER,
            viento_medio INTEGER,
            rafaga INTEGER,
            direccion INTEGER,
            rssi INTEGER,
            uptime INTEGER,
            raw_hex TEXT
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_datos_timestamp ON datos(timestamp);")
    cur.execute("""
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
    conn.commit()
    conn.close()


def insert_data(db: Connection, data: Dict[str, Any], hex_string: str, rssi: int, uptime: int) -> None:
    cur = db.cursor()
    try:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
        cur.execute("""
            INSERT INTO datos (
                timestamp, temperatura, humedad, lluvia,
                viento_medio, rafaga, direccion, rssi, uptime, raw_hex
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            now_iso,
            data.get("temperatura"),
            data.get("humedad"),
            data.get("lluvia"),
            data.get("viento_medio"),
            data.get("rafaga"),
            data.get("direccion"),
            rssi,
            uptime,
            hex_string
        ))
        db.commit()
    except Exception as e:
        print(f"Error crítico en insert_data: {e}")


def get_rain_24h(db: Connection) -> Dict[str, float]:
    """
    Calcula la lluvia acumulada en las últimas 24 horas considerando
    posibles reinicios del contador del pluviómetro.
    """
    cursor = db.cursor()
    # Usamos el índice idx_datos_timestamp
    time_limit = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%f")

    cursor.execute("""
        SELECT lluvia FROM datos WHERE timestamp >= ? ORDER BY timestamp ASC
    """, (time_limit,))

    rows = cursor.fetchall()

    if not rows:
        return {"rain_24h": 0.0, "rain_accumulated": 0.0}

    rain_values_mm = [v[0] / SCALE_FACTOR for v in rows if v[0] is not None]

    if not rain_values_mm:
        return {"rain_24h": 0.0, "rain_accumulated": 0.0}

    rain_24h = 0.0
    rain_accumulated = rain_values_mm[-1]

    if len(rain_values_mm) > 1:
        from .analysis import compute_rain_delta
        for i in range(1, len(rain_values_mm)):
            current = rain_values_mm[i]
            previous = rain_values_mm[i - 1]
            rain_24h += compute_rain_delta(previous, current)

    return {
        "rain_24h": round(rain_24h, 1),
        "rain_accumulated": round(rain_accumulated, 1)
    }


def get_recent(db: Connection, limit: int = 1) -> List[Dict[str, Any]]:
    """Obtiene los últimos registros registrados ordenados por timestamp descendente."""
    db.row_factory = sqlite3.Row
    cur = db.cursor()
    try:
        cur.execute("SELECT * FROM datos ORDER BY timestamp DESC, id DESC LIMIT ?", (limit,))
        rows = cur.fetchall()
        return [process_db_row(row) for row in rows]
    except Exception as e:
        print(f"Error en get_recent: {e}")
        return []


def get_all_records(db: Connection) -> List[Dict[str, Any]]:
    """Obtiene todos los registros cronológicos para exportación CSV."""
    db.row_factory = sqlite3.Row
    cur = db.cursor()
    try:
        cur.execute("SELECT * FROM datos ORDER BY timestamp ASC, id ASC")
        rows = cur.fetchall()
        return [process_db_row(row) for row in rows]
    except Exception as e:
        print(f"Error en get_all_records: {e}")
        return []


def decode_raw_msg(msg: bytes) -> Dict[str, Any]:
    """
    Decodifica y valida el payload binario recibido del ESP32.
    Retorna diccionario escalado para almacenamiento o {} si falla.
    """
    try:
        reading = WeatherReading.from_raw_bytes(msg)
        return reading.to_db_dict()
    except (ValueError, ValidationError) as e:
        print(f"Payload descartado por validación: {e}")
        return {}
