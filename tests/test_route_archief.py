"""Oude route_id's (na een dienstregelingwissel uit de GTFS verdwenen) blijven via
app/route_archief.py meetellen in uitval, trends en records."""
from datetime import date, timedelta

from app import route_archief
from app.gtfs_rt import UtrechtIndex


def test_bijwerken_houdt_oude_lijnen_en_huidige_gegevens_gaan_voor(tmp_path):
    pad = tmp_path / "archief.json"
    route_archief.bijwerken({"OUD": {"short_name": "28", "operator": "Transdev"},
                             "K": {"short_name": "1", "operator": "Onbekend"}}, pad)
    archief = route_archief.bijwerken({"K": {"short_name": "1", "operator": "Keolis"},
                                       "NIEUW": {"short_name": "28", "operator": "Transdev"}}, pad)
    assert set(archief) == {"OUD", "K", "NIEUW"}
    assert archief["K"]["operator"] == "Keolis"
    assert route_archief.uitgefaseerd({"K": {}, "NIEUW": {}}, pad) == {
        "OUD": {"short_name": "28", "operator": "Transdev"}}
    assert not (tmp_path / "archief.json.tmp").exists()


def test_aanvullen_overschrijft_niets(tmp_path):
    pad = tmp_path / "archief.json"
    route_archief.bijwerken({"A": {"operator": "Keolis"}}, pad)
    assert route_archief.aanvullen({"A": {"operator": "Fout"}, "B": {"operator": "Transdev"}}, pad) == 1
    assert route_archief.lees(pad) == {"A": {"operator": "Keolis"}, "B": {"operator": "Transdev"}}
    route_archief.aanvullen({"C": {"operator": "Transdev bus"}}, pad)
    assert route_archief.lees(pad)["C"] == {"operator": "Transdev"}


def test_lees_zonder_bestand_is_leeg(tmp_path):
    assert route_archief.lees(tmp_path / "bestaat-niet.json") == {}
    assert route_archief.uitgefaseerd({}, tmp_path / "bestaat-niet.json") == {}


def test_uitval_telt_oude_transdev_route_mee(client, temp_db, monkeypatch):
    from app import server

    # De client-fixture laat is_bus_route alles doorlaten; hier juist de echte.
    monkeypatch.setattr(server._index, "is_bus_route", UtrechtIndex.is_bus_route.__get__(server._index))
    monkeypatch.setattr(server._index, "retired_routes", {
        "OUD_T": {"short_name": "28", "operator": "Transdev"},
        "OUD_TRAM": {"short_name": "20", "operator": "Transdev tram"},
    })
    monkeypatch.delitem(server._index.routes, "OUD_T", raising=False)
    dag = (date.today() - timedelta(days=10)).isoformat()
    conn = temp_db.get_conn()
    for trip, rid in (("t1", "OUD_T"), ("t2", "OUD_T"), ("t3", "OUD_TRAM"), ("t4", "WEG")):
        conn.execute("INSERT INTO trips_ran_daily (service_date, trip_id, route_id) VALUES (?, ?, ?)",
                     (dag, trip, rid))
    conn.execute("""INSERT INTO trip_cancellations
                    (trip_id, service_date, route_id, start_time, first_seen, last_seen)
                    VALUES ('t5', ?, 'OUD_T', '08:00:00', 0, 0)""", (dag,))
    conn.commit()
    conn.close()

    data = server.app.test_client().get("/api/cancellations?range=all").get_json()

    transdev = data["daily_by_operator"]["Transdev"]
    assert [(d["date"], d["canceled"], d["ran"]) for d in transdev] == [(dag, 1, 2)]
    assert data["total_ran"] == 2  # tram en onbekende route tellen niet mee
    lijn = next(r for r in data["per_route"] if r["route_id"] == "OUD_T")
    assert lijn["short_name"] == "28" and lijn["operator"] == "Transdev"
    assert "OUD_T" in server._index.route_ids_for_operator("Transdev")


def test_records_vindt_vervoerder_van_oude_route(monkeypatch):
    from app import server

    monkeypatch.setattr(server._index, "retired_routes", {"OUD_T": {"operator": "Transdev"}})
    monkeypatch.delitem(server._index.routes, "OUD_T", raising=False)
    assert server._index.route_info("OUD_T") == {"operator": "Transdev"}
    assert server._index.route_info("BESTAAT_NIET") is None
