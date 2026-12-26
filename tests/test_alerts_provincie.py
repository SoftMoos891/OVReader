"""Haltemeldingen buiten de provincie tellen niet mee; meldingen met een lijn wel."""
from types import SimpleNamespace

from google.transit import gtfs_realtime_pb2

from app import gtfs_rt

STOPS = {
    "krimpen": {"name": "Krimpen, Stormsweg", "lat": 51.915, "lon": 4.595},
    "weesp": {"name": "Weesp, Station", "lat": 52.312, "lon": 5.043},
    "utrecht": {"name": "Utrecht, Draaiweg", "lat": 52.1010, "lon": 5.1200},
    "leerdam": {"name": "Leerdam, Station", "lat": 51.8935, "lon": 5.0920},
    "glasmuseum": {"name": "Leerdam, Glasmuseum", "lat": 51.881835, "lon": 5.086067},
    "zonder": {"name": "Onbekend"},
}


def _haal(monkeypatch, haltes, route=None, kop=""):
    feed = gtfs_realtime_pb2.FeedMessage()
    e = feed.entity.add()
    e.id = "KV15:TEST:1"
    if kop:
        e.alert.header_text.translation.add().text = kop
    for h in haltes:
        e.alert.informed_entity.add().stop_id = h
    if route:
        e.alert.informed_entity.add().route_id = route
    index = SimpleNamespace(stops=STOPS, route_id_for=lambda trip, rid: rid)
    monkeypatch.setattr(gtfs_rt, "_fetch_feed", lambda url: (feed, b""))
    return gtfs_rt.fetch_alerts(index)


def test_halte_buiten_provincie_telt_niet(monkeypatch):
    assert _haal(monkeypatch, ["krimpen"]) == []
    assert _haal(monkeypatch, ["weesp", "krimpen"]) == []


def test_halte_in_provincie_telt(monkeypatch):
    assert _haal(monkeypatch, ["utrecht"])[0]["stop_ids"] == ["utrecht"]
    assert len(_haal(monkeypatch, ["leerdam"])) == 1
    assert len(_haal(monkeypatch, ["glasmuseum"])) == 1


def test_eigen_melding_van_uov_blijft(monkeypatch):
    assert len(_haal(monkeypatch, ["krimpen"], kop="U-OV: halte vervalt")) == 1
    assert _haal(monkeypatch, ["krimpen"], kop="RET: halte vervalt") == []


def test_gemengd_houdt_alle_haltes(monkeypatch):
    assert _haal(monkeypatch, ["weesp", "utrecht"])[0]["stop_ids"] == ["utrecht", "weesp"]


def test_lijn_of_onbekende_plek_blijft(monkeypatch):
    assert len(_haal(monkeypatch, ["krimpen"], route="r1")) == 1
    assert len(_haal(monkeypatch, ["zonder"])) == 1
