"""Vergelijkt de dienstregeling uit SQLite (utrecht_stop_times.db) met die uit utrecht_stop_times.json.

Laadt Timetable twee keer, één keer op de oude manier (JSON in het geheugen) en één keer uit SQLite, en
controleert dat ze overal hetzelfde antwoord geven:
  1. de ruwe halte-tijden van elke halte (zelfde rijen, zelfde volgorde, zelfde typen);
  2. search_stops() voor elke beginletter-combinatie en een reeks losse woorden;
  3. next_departures() voor elke halte op een reeks momenten: nu, vroeg en laat op een werkdag, rond
     middernacht (ritten van gisteren na 24:00) en in het weekend.
Live vertraging (uit bus_monitor.db) blijft buiten beschouwing: die is voor beide gelijk.

Draaien als utrechtbus:  venv/bin/python -m app.vergelijk_dienstregeling      (exit 0 = alles gelijk)
Kost ~1 GB geheugen voor de duur van de test (de JSON-kant).
"""
import json
import sys
import time
from datetime import datetime, timedelta

from . import stop_times_db
from .timetable import Timetable


def maak(soort):
    tt = object.__new__(Timetable)
    if soort == "json":
        bewaar = stop_times_db.DB_PAD
        stop_times_db.DB_PAD = stop_times_db.DATA_DIR / "bestaat-niet.db"
        try:
            Timetable.reload(tt)
        finally:
            stop_times_db.DB_PAD = bewaar
        assert isinstance(tt.stop_times, dict), "JSON-kant laadde geen dict"
    else:
        Timetable.reload(tt)
        assert isinstance(tt.stop_times, stop_times_db.HalteTijden), "SQLite-kant laadde geen HalteTijden"
    tt._live_delay_by_trip = lambda *a, **kw: {}
    return tt


def momenten():
    nu = datetime.now().replace(second=0, microsecond=0)
    dag = nu.date()
    while dag.weekday() != 2:   # eerstvolgende woensdag (of vandaag)
        dag += timedelta(days=1)
    zaterdag = dag + timedelta(days=3)
    zondag = dag + timedelta(days=4)
    uit = [nu]
    for d, tijden in ((dag, ["05:30", "08:15", "12:00", "17:45", "23:50"]), (dag + timedelta(days=1), ["00:20", "01:10"]),
                      (zaterdag, ["09:00", "22:30"]), (zondag, ["07:30", "13:00"])):
        for t in tijden:
            h, m = map(int, t.split(":"))
            uit.append(datetime(d.year, d.month, d.day, h, m))
    return uit


def main():
    if not stop_times_db.DB_PAD.exists():
        print(f"{stop_times_db.DB_PAD} ontbreekt: eerst  python -m app.stop_times_db")
        return 2
    t0 = time.time()
    oud, nieuw = maak("json"), maak("sqlite")
    print(f"geladen in {time.time() - t0:.1f}s: {len(oud.stop_times)} haltes (JSON), {len(nieuw.stop_times)} (SQLite)")
    fouten = []

    # 1. ruwe gegevens
    if set(oud.stop_times) != set(nieuw.stop_times.aantallen):
        fouten.append("andere set haltes")
    rijen = 0
    for stop_id, lijst in oud.stop_times.items():
        rijen += len(lijst)
        if nieuw.stop_times.get(stop_id) != lijst or nieuw.stop_times.aantal(stop_id) != len(lijst):
            fouten.append(f"halte-tijden verschillen bij {stop_id}")
    if nieuw.stop_times.get("bestaat-niet", []) != [] or nieuw.stop_times.get("bestaat-niet") is not None:
        fouten.append("onbekende halte geeft niet het standaardantwoord")
    print(f"1. ruwe halte-tijden: {rijen:,} rijen vergeleken")

    # 2. zoeken
    namen = {s.get("name", "") for s in oud.stops.values()}
    zoek = sorted({n[:k].lower() for n in namen for k in (1, 2, 3) if len(n) >= k})
    zoek += ["utrecht", "cs", "jaarbeurs", "station", "nieuwegein", "zeist", "amersfoort", "p+r", "ziekenhuis", "(c1)", "xyz"]
    for q in zoek:
        if oud.search_stops(q) != nieuw.search_stops(q):
            fouten.append(f"search_stops verschilt voor {q!r}")
    print(f"2. zoeken: {len(zoek)} zoektermen vergeleken")

    # 3. vertrekken
    aantal = leeg = 0
    t1 = time.time()
    duur_oud = duur_nieuw = 0.0
    for moment in momenten():
        ts = int(moment.timestamp())
        for stop_id in oud.stops:
            a = time.perf_counter(); r_oud = oud.next_departures(stop_id, ts); b = time.perf_counter()
            r_nieuw = nieuw.next_departures(stop_id, ts); c = time.perf_counter()
            duur_oud += b - a; duur_nieuw += c - b
            aantal += 1
            leeg += not r_oud
            if r_oud != r_nieuw:
                fouten.append(f"next_departures verschilt bij {stop_id} op {moment:%a %d-%m %H:%M}")
    n = max(1, aantal)
    print(f"3. vertrekken: {aantal:,} opvragingen ({len(momenten())} momenten × {len(oud.stops)} haltes; "
          f"{aantal - leeg:,} met vertrekken) in {time.time() - t1:.0f}s; "
          f"gemiddeld {1000 * duur_oud / n:.2f} ms (JSON) tegen {1000 * duur_nieuw / n:.2f} ms (SQLite)")

    if fouten:
        print(f"\nNIET GELIJK: {len(fouten)} verschil(len)")
        for f in fouten[:30]:
            print("  -", f)
        return 1
    print("\nALLES GELIJK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
