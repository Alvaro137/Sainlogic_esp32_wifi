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

    # Primera sincronización consolida los 5 días con lecturas y los 3 días sin conexión (15-17 dic) del hueco
    synced = sync_daily_summary(conn, now_utc=now_utc)
    assert synced == 8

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


# ---------------------------------------------------------------------------
# Huecos de datos, saltos espurios y cobertura
# ---------------------------------------------------------------------------

def _new_db(tmp_path, name="robust.db"):
    db_path = tmp_path / name
    with patch("backend.app.utils.get_db_path", return_value=db_path):
        init_db()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _insert(conn, rows):
    conn.executemany("INSERT INTO datos (timestamp, temperatura, humedad, lluvia) VALUES (?, ?, ?, ?)", rows)
    conn.commit()


def _day(conn, fecha):
    return conn.execute("SELECT * FROM resumen_diario WHERE fecha = ?", (fecha,)).fetchone()


def test_classify_rain_step_kinds():
    from backend.app.analysis import classify_rain_step

    assert classify_rain_step(10.0, 10.3, 60) == ("live", pytest.approx(0.3))
    # Dos lecturas casi simultáneas con un vuelco de 0,3 mm no son un "chaparrón"
    assert classify_rain_step(10.0, 10.3, 2) == ("live", pytest.approx(0.3))
    # Salto imposible (71,9 mm en 5 min) -> espurio
    assert classify_rain_step(0.7, 72.6, 290) == ("glitch", 0.0)
    # Estación sin conexión 6 h: la lluvia es real pero no sabemos cuándo cayó
    assert classify_rain_step(10.0, 14.0, 6 * 3600) == ("gap", pytest.approx(4.0))
    # Hueco de más de una semana: no se atribuye a ningún día
    assert classify_rain_step(4.8, 743.2, 30 * 86400) == ("skip", 0.0)
    # Cambio de offset del contador (996 -> 692): no suma nada
    assert classify_rain_step(996.0, 692.0, 20 * 86400) == ("skip", 0.0)
    assert classify_rain_step(996.0, 692.0, 60) == ("live", 0.0)


def test_gap_rain_is_spread_and_not_counted_as_intensity(tmp_path):
    conn = _new_db(tmp_path)
    # 10 dic 12:00 UTC -> 13 dic 12:00 UTC sin conexión; el contador sube 6,0 mm
    _insert(conn, [
        ("2026-12-10T12:00:00.000000", 50, 80, 1000),
        ("2026-12-13T12:00:00.000000", 50, 80, 1060),
        ("2026-12-13T12:10:00.000000", 50, 80, 1060),
    ])
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    sync_daily_summary(conn, now_utc=now)

    rows = {r["fecha"]: r for r in conn.execute("SELECT * FROM resumen_diario")}
    assert sorted(rows) == ["2026-12-10", "2026-12-11", "2026-12-12", "2026-12-13"]
    total = sum(r["lluvia_mm"] for r in rows.values())
    assert total == pytest.approx(6.0, abs=0.2)
    # Ningún día se come los 6 mm de golpe y ninguno presume de intensidad
    assert max(r["lluvia_mm"] for r in rows.values()) < 3.0
    assert all(r["max_rate_mmh"] == 0.0 for r in rows.values())
    assert all(r["lluvia_estimada_mm"] == r["lluvia_mm"] for r in rows.values())
    # Los días internos del hueco existen sin lecturas ni temperatura
    assert rows["2026-12-11"]["num_lecturas"] == 0 and rows["2026-12-11"]["temp_media"] is None
    conn.close()


def test_spurious_jump_is_ignored(tmp_path):
    conn = _new_db(tmp_path)
    _insert(conn, [
        ("2026-12-10T12:00:00.000000", 50, 80, 7),
        ("2026-12-10T12:04:48.000000", 50, 80, 726),   # +71,9 mm en 4,8 min
        ("2026-12-10T12:10:00.000000", 50, 80, 729),   # +0,3 mm normales
    ])
    sync_daily_summary(conn, now_utc=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
    row = _day(conn, "2026-12-10")
    assert row["lluvia_mm"] == pytest.approx(0.3)
    assert row["max_rate_mmh"] < 2.0
    conn.close()


def test_gap_longer_than_a_week_creates_no_days(tmp_path):
    conn = _new_db(tmp_path)
    _insert(conn, [
        ("2026-11-01T12:00:00.000000", 100, 80, 100),
        ("2026-11-01T12:10:00.000000", 100, 80, 100),
        ("2026-11-20T12:00:00.000000", 100, 80, 500),
        ("2026-11-20T12:10:00.000000", 100, 80, 503),
    ])
    sync_daily_summary(conn, now_utc=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
    fechas = [r["fecha"] for r in conn.execute("SELECT fecha FROM resumen_diario ORDER BY fecha")]
    assert fechas == ["2026-11-01", "2026-11-20"]
    assert _day(conn, "2026-11-20")["lluvia_mm"] == pytest.approx(0.3)  # lo de 40 mm del hueco se descarta
    conn.close()


def test_sync_is_idempotent_and_incremental_recomputes_tail(tmp_path):
    conn = _new_db(tmp_path)
    _insert(conn, [
        ("2026-12-10T12:00:00.000000", 50, 80, 100),
        ("2026-12-10T12:10:00.000000", 50, 80, 103),
    ])
    d1 = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    assert sync_daily_summary(conn, now_utc=d1) >= 1
    assert sync_daily_summary(conn, now_utc=d1) == 0

    # La estación vuelve tras 2 días y reporta lluvia: el hueco se reparte hacia atrás (11 y 12 dic)
    _insert(conn, [
        ("2026-12-12T12:00:00.000000", 50, 80, 163),
        ("2026-12-12T12:10:00.000000", 50, 80, 163),
    ])
    d2 = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
    assert sync_daily_summary(conn, now_utc=d2) >= 2
    assert _day(conn, "2026-12-11")["lluvia_mm"] > 0
    assert sum(r["lluvia_mm"] for r in conn.execute("SELECT * FROM resumen_diario")) == pytest.approx(6.3, abs=0.2)
    conn.close()


def test_old_summary_schema_is_rebuilt(tmp_path):
    conn = _new_db(tmp_path)
    conn.execute("CREATE TABLE resumen_diario (fecha TEXT PRIMARY KEY, lluvia_mm REAL)")
    conn.execute("INSERT INTO resumen_diario VALUES ('2026-01-01', 999.0)")
    conn.commit()
    _insert(conn, [("2026-12-10T12:00:00.000000", 50, 80, 100), ("2026-12-10T12:10:00.000000", 50, 80, 101)])
    sync_daily_summary(conn, now_utc=datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc))
    assert _day(conn, "2026-01-01") is None
    assert _day(conn, "2026-12-10")["lluvia_mm"] == pytest.approx(0.1)
    assert conn.execute("PRAGMA user_version").fetchone()[0] >= 2
    conn.close()


def test_payload_reports_coverage_and_marks_missing_months(tmp_path):
    invalidate_analysis_cache()
    conn = _new_db(tmp_path)
    rows = []
    # Campaña 2025/26: solo hay datos en enero 2026 (todos los días)
    for day in range(1, 32):
        rows.append((f"2026-01-{day:02d}T12:00:00.000000", 50, 80, 100 + day))
        rows.append((f"2026-01-{day:02d}T12:10:00.000000", 50, 80, 100 + day))
    # Campaña 2026/27: octubre completo
    for day in range(1, 32):
        rows.append((f"2026-10-{day:02d}T12:00:00.000000", 100, 80, 500 + day))
        rows.append((f"2026-10-{day:02d}T12:10:00.000000", 100, 80, 500 + day))
    _insert(conn, rows)

    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    payload = build_analysis_payload(conn, now_utc=now, use_cache=False)
    ag = payload["agricultural_years"]
    prev = ag["years"]["2025/26"]
    cur = ag["years"]["2026/27"]

    assert ag["min_coverage"] == pytest.approx(0.8)
    # Enero (índice 3) completo; octubre/noviembre/diciembre 2025 sin ningún dato
    assert prev["rain_coverage"][3] == pytest.approx(1.0)
    assert prev["rain_coverage"][0] == 0.0 and prev["rain_monthly"][0] is None
    assert prev["rain_monthly"][1] is None
    # Octubre 2026 completo, noviembre vacío
    assert cur["rain_coverage"][0] == pytest.approx(1.0)
    assert cur["rain_coverage"][1] == 0.0 and cur["rain_monthly"][1] is None
    # La campaña anterior no cubre Oct-hoy: no debe ser comparable
    assert prev["ytd_rain_coverage"] < 0.8
    assert cur["ytd_rain_coverage"] < 0.8
    assert 0.0 <= prev["ytd_temp_coverage"] <= 1.0
    conn.close()


def test_last_useful_rain_flags_estimated_rain(tmp_path):
    invalidate_analysis_cache()
    conn = _new_db(tmp_path)
    _insert(conn, [
        ("2026-12-10T12:00:00.000000", 50, 80, 100),
        ("2026-12-10T12:10:00.000000", 50, 80, 100),
        ("2026-12-12T12:00:00.000000", 50, 80, 160),   # 6 mm mientras estaba sin conexión
        ("2026-12-12T12:10:00.000000", 50, 80, 160),
    ])
    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    payload = build_analysis_payload(conn, now_utc=now, use_cache=False)
    useful = payload["last_useful_rain"]
    assert useful is not None
    assert useful["estimated"] is True
    assert useful["label"] == "Estimada"
    assert useful["max_rate_mmh"] == 0.0
    assert payload["periods"]["last_7d"]["known_days"] <= payload["periods"]["last_7d"]["total_days"] == 7
    conn.close()
