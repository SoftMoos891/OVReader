from datetime import date

from app import dienstregeling_wissel as w

WISSEL = date(2026, 12, 13)


def _cal(start, end, days=(True,) * 7):
    return {"days": list(days), "start_date": start, "end_date": end, "added": [], "removed": []}


def _situatie():
    routes = {
        "r1": {"short_name": "1", "long_name": "A - B", "route_type": "3", "color": "ff0000"},
        "r1n": {"short_name": "1", "long_name": "A - B", "route_type": "3"},  # nieuw route_id, zelfde lijn
        "r2": {"short_name": "2", "long_name": "Vervalt", "route_type": "3"},
        "r3": {"short_name": "3", "long_name": "Nieuw", "route_type": "3"},
        "r4o": {"short_name": "4", "long_name": "Oud traject", "route_type": "3"},
        "r4n": {"short_name": "4", "long_name": "Nieuw traject", "route_type": "3"},
        "fa": {"short_name": "Flex", "long_name": "U-flex Noord", "route_type": "3"},
        "fb": {"short_name": "Flex", "long_name": "U-flex Zuid", "route_type": "3"},
    }
    calendar = {"oud": _cal("20261126", "20261212"), "nieuw": _cal("20261213", "20271211")}
    stops = {
        "s1": {"name": "Halte X (C1)"}, "s1b": {"name": "Halte X (D4)"},
        "s2": {"name": "Halte Y"}, "s3": {"name": "Halte Z"}, "s4": {"name": "Halte Q"},
    }
    trip_meta, rit_info = {}, {}

    def rit(tid, rid, sid, haltes, eerste):
        trip_meta[tid] = {"route_id": rid, "service_id": sid, "last_stop_id": haltes[-1]}
        rit_info[tid] = (eerste, set(haltes))

    # Lijn 1: zelfde haltes (alleen ander perron), 10 -> 20 ritten.
    for i in range(10):
        rit(f"1o{i}", "r1", "oud", ["s1", "s2"], 6 * 3600 + i * 60)
    for i in range(20):
        rit(f"1n{i}", "r1n", "nieuw", ["s1b", "s2"], 6 * 3600 + i * 60)
    rit("2o", "r2", "oud", ["s2", "s3"], 7 * 3600)
    rit("3n", "r3", "nieuw", ["s3", "s4"], 7 * 3600)
    # Lijn 4: zelfde nummer, ander traject.
    rit("4o", "r4o", "oud", ["s1", "s3"], 8 * 3600)
    rit("4n", "r4n", "nieuw", ["s1", "s4"], 8 * 3600)
    # Twee U-flex-gebieden tegelijk; Zuid stopt.
    for i in range(50):
        rit(f"fao{i}", "fa", "oud", ["s2"], 9 * 3600)
        rit(f"fan{i}", "fa", "nieuw", ["s2"], 9 * 3600)
        rit(f"fb{i}", "fb", "oud", ["s3"], 9 * 3600)
    return routes, trip_meta, calendar, stops, rit_info


def _bereken():
    routes, trip_meta, calendar, stops, rit_info = _situatie()
    dagen = w.vergelijkingsdagen(WISSEL)
    ritten = w.ritten_per_dag(trip_meta, calendar, dagen)
    return w.bereken(routes, trip_meta, calendar, stops, rit_info, ritten, dagen)


def _lijn(res, nummer, naam=None):
    return next(l for l in res["lijnen"] if l["lijn"] == nummer and (naam is None or naam in l["naam_oud"] + l["naam_nieuw"]))


def test_vergelijkingsdagen_zelfde_weekdag_rond_wissel():
    d = w.vergelijkingsdagen(WISSEL)
    assert d["werkdag"] == (date(2026, 12, 8), date(2026, 12, 15))
    assert d["zaterdag"] == (date(2026, 12, 12), date(2026, 12, 19))
    assert d["zondag"] == (date(2026, 12, 6), date(2026, 12, 13))


def test_status_per_lijn():
    res = _bereken()
    assert _lijn(res, "1")["status"] == "meer"
    assert _lijn(res, "2")["status"] == "vervallen"
    assert _lijn(res, "3")["status"] == "nieuw"


def test_ander_route_id_zelfde_lijn_en_perron_telt_niet():
    l = _lijn(_bereken(), "1")
    assert l["ritten"]["werkdag"] == {"oud": 10, "nieuw": 20}
    assert l["haltes_erbij"] == [] and l["haltes_weg"] == []
    assert l["vertrek"]["werkdag"]["oud"] == ["06:00", "06:09"]


def test_hergebruikt_lijnnummer_is_een_lijn_met_andere_route():
    res = _bereken()
    vier = [l for l in res["lijnen"] if l["lijn"] == "4"]
    assert len(vier) == 1
    assert vier[0]["status"] == "route"
    assert vier[0]["naam_oud"] == ["Oud traject"] and vier[0]["naam_nieuw"] == ["Nieuw traject"]
    assert vier[0]["haltes_erbij"] == ["Halte Q"] and vier[0]["haltes_weg"] == ["Halte Z"]


def test_flex_per_gebied_en_niet_in_totaal():
    res = _bereken()
    assert _lijn(res, "Flex", "U-flex Zuid")["status"] == "vervallen"
    assert _lijn(res, "Flex", "U-flex Noord")["status"] == "gelijk"
    assert _lijn(res, "Flex", "U-flex Noord")["flex"] is True
    assert res["totaal"]["werkdag"] == {"oud": 10 + 1 + 1, "nieuw": 20 + 1 + 1}
    assert res["lijnen_aantal"] == {"oud": 3, "nieuw": 3}


def test_vergelijking_alleen_als_beide_perioden_in_feed():
    dagen = w.vergelijkingsdagen(WISSEL)
    assert w.vergelijking_mogelijk({"feed_start_date": "20261126", "feed_end_date": "20271211"}, dagen)
    assert not w.vergelijking_mogelijk({"feed_start_date": "20261214", "feed_end_date": "20271211"}, dagen)
    assert not w.vergelijking_mogelijk({"feed_start_date": "20261126", "feed_end_date": "20261212"}, dagen)
    assert not w.vergelijking_mogelijk({}, dagen)


def test_rit_info_uit_stop_times_neemt_laagste_volgnummer():
    st = {"a": [("t1", 2, "07:10:00")], "b": [("t1", 1, "07:00:00"), ("t2", 1, "25:05:00", 2)]}
    info = w.rit_info_uit_stop_times(st, {"t1", "t2"})
    assert info["t1"] == (7 * 3600, {"a", "b"})
    assert w._hhmm(info["t2"][0]) == "01:05"


def test_api(client, tmp_path, monkeypatch):
    monkeypatch.setattr(w, "OUT_WISSEL", tmp_path / "wissel.json")
    with client.session_transaction() as s:
        s["authenticated"] = True
    assert client.get("/api/dienstregeling-wissel").get_json() == {"beschikbaar": False}
    w.schrijf(_bereken())
    data = client.get("/api/dienstregeling-wissel").get_json()
    assert data["beschikbaar"] is True and data["wissel"] == "2026-12-13"
    assert client.get("/dienstregeling").status_code == 200
