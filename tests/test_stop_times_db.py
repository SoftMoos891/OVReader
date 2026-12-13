"""Tests voor de dienstregeling in SQLite (app/stop_times_db.py) en hoe Timetable die gebruikt.
De grote vergelijking met de echte JSON staat in app/vergelijk_dienstregeling.py."""
import json
from datetime import datetime

from app import stop_times_db, timetable
from app.timetable import Timetable

DATA = {
    "h1": [["t2", 3, "12:10:00"], ["t1", 1, "12:05:00", 2], ["t3", 2, "25:10:00"]],
    "h2": [],
    "h3": [["t1", 2, "12:20:00"]],
}


def test_heen_en_terug_zelfde_rijen_volgorde_en_typen(tmp_path):
    pad = tmp_path / "st.db"
    stop_times_db.schrijf(DATA, pad)
    ht = stop_times_db.HalteTijden(pad)
    for stop_id, lijst in DATA.items():
        assert ht.get(stop_id) == lijst
        assert ht.aantal(stop_id) == len(lijst)
    assert ht.get("onbekend") is None and ht.get("onbekend", []) == []
    assert "h1" in ht and "onbekend" not in ht and len(ht) == 3
    assert not (tmp_path / "st.db.tmp").exists()


def test_herbouw_vervangt_het_bestand_in_een_keer(tmp_path):
    pad = tmp_path / "st.db"
    stop_times_db.schrijf(DATA, pad)
    stop_times_db.schrijf({"h9": [["x", 1, "08:00:00"]]}, pad)
    ht = stop_times_db.HalteTijden(pad)
    assert ht.get("h9") == [["x", 1, "08:00:00"]] and ht.get("h1") is None


def _data_map(tmp_path, met_db):
    (tmp_path / "utrecht_stops.json").write_text(json.dumps({
        "h1": {"name": "Utrecht, Testhalte", "lat": 52.0, "lon": 5.0},
        "h3": {"name": "Utrecht, Andere halte", "lat": 52.1, "lon": 5.1}}))
    (tmp_path / "utrecht_stop_times.json").write_text(json.dumps(DATA))
    (tmp_path / "utrecht_trip_meta.json").write_text(json.dumps({
        t: {"route_id": "R" + t, "service_id": "S1", "headsign": "Ergens"} for t in ("t1", "t2", "t3")}))
    (tmp_path / "utrecht_calendar.json").write_text(json.dumps({
        "S1": {"days": [True] * 7, "start_date": "20260101", "end_date": "20271231", "added": [], "removed": []}}))
    if met_db:
        stop_times_db.schrijf(DATA, tmp_path / "utrecht_stop_times.db")


def _laad(tmp_path, monkeypatch):
    monkeypatch.setattr(timetable, "DATA_DIR", tmp_path)
    monkeypatch.setattr(stop_times_db, "DB_PAD", tmp_path / "utrecht_stop_times.db")
    tt = Timetable()
    monkeypatch.setattr(tt, "_live_delay_by_trip", lambda *a, **kw: {})
    return tt


def test_timetable_uit_sqlite_geeft_hetzelfde_als_uit_json(tmp_path, monkeypatch):
    nu = int(datetime(2026, 12, 16, 12, 0).timestamp())
    _data_map(tmp_path, met_db=False)
    oud = _laad(tmp_path, monkeypatch)
    assert isinstance(oud.stop_times, dict)
    _data_map(tmp_path, met_db=True)
    nieuw = _laad(tmp_path, monkeypatch)
    assert isinstance(nieuw.stop_times, stop_times_db.HalteTijden)
    assert nieuw.next_departures("h1", nu) == oud.next_departures("h1", nu)
    assert [v["scheduled_time"] for v in nieuw.next_departures("h1", nu)] == ["12:05", "12:10"]
    assert nieuw.next_departures("h1", nu)[0]["on_demand"] is True
    assert nieuw.search_stops("utrecht") == oud.search_stops("utrecht")


def test_zonder_db_en_zonder_json_blijft_zoeken_werken(tmp_path, monkeypatch):
    _data_map(tmp_path, met_db=False)
    (tmp_path / "utrecht_stop_times.json").unlink()
    tt = _laad(tmp_path, monkeypatch)
    assert tt.stop_times == {} and tt.search_stops("test")[0]["stop_id"] == "h1"
