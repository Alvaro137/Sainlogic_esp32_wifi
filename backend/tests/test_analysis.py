"""
Pruebas unitarias y de integración para el módulo de análisis agrometeorológico.
"""

import sqlite3
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.analysis import (
    build_analysis_payload,
    classify_rain_intensity,
    compute_rain_delta,
    get_agri_month_index,
    get_agri_year_key,
    invalidate_analysis_cache,
    sync_daily_summary,
)
from backend.app.main import app
from backend.app.utils import init_db, get_rain_24h


def test_classify_rain_intensity_scale():
    assert classify_rain_intensity(0.0)["label"] == "Sin lluvia"
    assert classify_rain_intensity(0.6)["label"] == "Mojabobos"
    assert classify_rain_intensity(1.5)["label"] == "Chiriviri"
    assert classify_rain_intensity(4.2)["label"] == "Lluvia"
    assert classify_rain_intensity(12.0)["label"] == "Chaparrón"
    assert classify_rain_intensity(30.0)["label"] == "Diluvio"


def test_compute_rain_delta_handles_resets_and_glitches():
    # Incremento normal
    assert compute_rain_delta(10.0, 10.6, dt_seconds=16) == pytest.approx(0.6)
    # Reinicio de contador (409.5 -> 0.0) NO debe sumar 409.5
    assert compute_rain_delta(409.5, 0.0, dt_seconds=16) == 0.0
    # Reinicio de contador con nueva lluvia (409.5 -> 0.9) suma solo 0.9
    assert compute_rain_delta(409.5, 0.9, dt_seconds=16) == pytest.approx(0.9)
    # Salto espurio (> 30 mm en menos de 5 min) se descarta
    assert compute_rain_delta(10.0, 65.0, dt_seconds=16) == 0.0


def test_agri_year_helpers():
    from datetime import date

    assert get_agri_year_key(date(2026, 10, 1)) == "2026/27"
    assert get_agri_year_key(date(2026, 12, 19)) == "2026/27"
    assert get_agri_year_key(date(2026, 9, 30)) == "2025/26"
    assert get_agri_month_index(10) == 0
    assert get_agri_month_index(12) == 2
    assert get_agri_month_index(1) == 3
    assert get_agri_month_index(9) == 11


def _seed_sample_db(db_path):
    with patch("backend.app.utils.get_db_path", return_value=db_path):
        init_db()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    # Datos de campaña anterior (2025/26): oct y nov 2025
    rows = [
        # 2025-10-15: 20.0 mm lluvia, T 8.0 -> 20.0
        ("2025-10-15T08:00:00.000000", 80, 75, 100),
        ("2025-10-15T10:00:00.000000", 140, 80, 200),
        ("2025-10-15T14:00:00.000000", 200, 65, 300),
        # 2025-12-10: 10.0 mm lluvia, helada -1.0 -> 9.0
        ("2025-12-10T06:00:00.000000", -10, 90, 300),
        ("2025-12-10T14:00:00.000000", 90, 70, 400),
        # Campaña actual (2026/27):
        # 2026-10-20: 35.0 mm lluvia, T 7.0 -> 19.0
        ("2026-10-20T08:00:00.000000", 70, 80, 0),
        ("2026-10-20T12:00:00.000000", 190, 70, 350),
        # 2026-12-14 (hace 5 días): lluvia útil de 12.0 mm con pico de Chaparrón (6 mm en 20 min -> 12 mm/h)
        ("2026-12-14T10:00:00.000000", 50, 90, 350),
        ("2026-12-14T10:10:00.000000", 52, 92, 380),
        ("2026-12-14T10:20:00.000000", 55, 95, 410),
        ("2026-12-14T12:00:00.000000", 110, 85, 470),
        # 2026-12-18 (ayer): mojabobos de 0.3 mm (NO útil), T 1.0 -> 10.5
        ("2026-12-18T06:00:00.000000", 10, 80, 470),
        ("2026-12-18T14:00:00.000000", 105, 65, 473),
        # 2026-12-19 (hoy): helada -1.5 -> 8.5, lloviendo ahora (1.5 mm en últimos 20 min -> 3.0 mm/h Lluvia)
        ("2026-12-19T06:00:00.000000", -15, 92, 473),
        ("2026-12-19T11:35:00.000000", 80, 85, 473),
        ("2026-12-19T11:45:00.000000", 85, 88, 480),
        ("2026-12-19T11:55:00.000000", 82, 90, 488),
    ]
    conn.executemany(
        "INSERT INTO datos (timestamp, temperatura, humedad, lluvia) VALUES (?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn


def test_sync_and_build_analysis_payload(tmp_path):
    invalidate_analysis_cache()
    db_path = tmp_path / "analisis_test.db"
    conn = _seed_sample_db(db_path)

    now_utc = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)

    # Primera sincronización consolida los 5 días anteriores a hoy
    synced = sync_daily_summary(conn, now_utc=now_utc)
    assert synced == 5

    # Segunda sincronización no vuelve a reescribir nada
    assert sync_daily_summary(conn, now_utc=now_utc) == 0

    payload = build_analysis_payload(conn, now_utc=now_utc, use_cache=False)

    # Periodos
    assert payload["periods"]["today"]["rain_mm"] == pytest.approx(1.5)
    assert payload["periods"]["today"]["temp_min"] == pytest.approx(-1.5)
    assert payload["periods"]["today"]["temp_max"] == pytest.approx(8.5)
    assert payload["periods"]["today"]["frost"] is True

    assert payload["periods"]["yesterday"]["rain_mm"] == pytest.approx(0.3)
    assert payload["periods"]["yesterday"]["temp_min"] == pytest.approx(1.0)
    assert payload["periods"]["yesterday"]["temp_max"] == pytest.approx(10.5)

    assert payload["periods"]["last_7d"]["rain_mm"] == pytest.approx(13.8)  # 12.0 + 0.3 + 1.5

    # Intensidad actual (1.5 mm en 30 min -> 3.0 mm/h -> Lluvia)
    assert payload["intensity"]["current_mmh"] == pytest.approx(3.0)
    assert payload["intensity"]["current_label"] == "Lluvia"
    assert payload["intensity"]["is_raining"] is True
    assert payload["intensity"]["last_7d_max_mmh"] >= 12.0
    assert payload["intensity"]["last_7d_max_label"] == "Chaparrón"

    # Última lluvia útil (>= 2 mm) ignora el 0.3 mm de ayer y el 1.5 mm de hoy -> 2026-12-14
    useful = payload["last_useful_rain"]
    assert useful is not None
    assert useful["date"] == "2026-12-14"
    assert useful["days_ago"] == 5
    assert useful["rain_mm"] == pytest.approx(12.0)
    assert useful["label"] == "Chaparrón"

    # Año agrícola
    ag = payload["agricultural_years"]
    assert ag["current_year"] == "2026/27"
    assert "2025/26" in ag["years"]
    assert ag["years"]["2026/27"]["ytd_rain"] == pytest.approx(48.8)  # 35.0 + 12.0 + 0.3 + 1.5
    assert ag["years"]["2025/26"]["ytd_rain"] == pytest.approx(30.0)  # 20.0 + 10.0

    conn.close()


def test_get_rain_24h_handles_reset_without_spike(tmp_path):
    db_path = tmp_path / "reset_test.db"
    with patch("backend.app.utils.get_db_path", return_value=db_path):
        init_db()
    conn = sqlite3.connect(str(db_path))
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    conn.execute("INSERT INTO datos (timestamp, lluvia) VALUES (?, ?)", (now_iso, 4095))
    conn.execute("INSERT INTO datos (timestamp, lluvia) VALUES (?, ?)", (now_iso, 6))
    conn.commit()

    res = get_rain_24h(conn)
    assert res["rain_24h"] == pytest.approx(0.6)
    conn.close()


def test_api_analisis_endpoint(tmp_path):
    invalidate_analysis_cache()
    db_path = tmp_path / "api_test.db"
    conn = _seed_sample_db(db_path)
    conn.close()

    with patch("backend.app.utils.get_db_path", return_value=db_path), \
         patch("backend.app.main.get_db_path", return_value=db_path):
        client = TestClient(app)
        resp = client.get("/meteo/api/analisis")
        assert resp.status_code == 200
        data = resp.json()
        assert "periods" in data
        assert "intensity" in data
        assert "agricultural_years" in data
        assert len(data["agricultural_years"]["months"]) == 12
