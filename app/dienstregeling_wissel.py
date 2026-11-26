"""Vergelijking van de oude en de nieuwe dienstregeling per lijn, voor de
pagina /dienstregeling.

Rond een dienstregelingwissel bevat de GTFS-feed van OVapi beide perioden.
Per soort dag (werkdag, zaterdag, zondag) wordt de laatste dag vóór de
wissel vergeleken met de eerste dag erna: ritten per lijn, eerste en laatste
vertrek, en welke haltes erbij komen of vervallen.

De berekening draait tijdens de herbouw van de statische index (die heeft
alle gegevens toch al in het geheugen) en schrijft een klein JSON-bestand.
De webserver leest alleen dat bestand. Zodra de oude periode uit de feed is,
valt er niets meer te vergelijken en blijft het laatste bestand staan.

Handmatig (zonder herbouw), als utrechtbus:
    venv/bin/python -m app.dienstregeling_wissel
"""
import csv
import io
import json
import re
import sys
import time
import zipfile
from datetime import date, timedelta
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
OUT_WISSEL = DATA_DIR / "dienstregeling_wissel.json"

# Dag waarop de nieuwe dienstregeling ingaat. Elk jaar aanpassen (ook in
# templates/cancellations.html en trends.html).
WISSEL = date(2026, 12, 13)

DAGSOORTEN = (("werkdag", 1), ("zaterdag", 5), ("zondag", 6))  # weekday(): di, za, zo

# Kleiner verschil in ritten telt niet als "meer" of "minder".
MIN_VERSCHIL_RITTEN = 2
MIN_VERSCHIL_FRACTIE = 0.05


def vergelijkingsdagen(wissel=WISSEL):
    """Per dagsoort (oude dag, nieuwe dag): de laatste vóór en de eerste
    vanaf de wisseldatum met dezelfde weekdag."""
    dagen = {}
    for naam, weekdag in DAGSOORTEN:
        oud = wissel - timedelta(days=1)
        while oud.weekday() != weekdag:
            oud -= timedelta(days=1)
        nieuw = wissel
        while nieuw.weekday() != weekdag:
            nieuw += timedelta(days=1)
        dagen[naam] = (oud, nieuw)
    return dagen


def _actief(entry, d):
    ds = d.strftime("%Y%m%d")
    start, end = entry.get("start_date", ""), entry.get("end_date", "")
    gepland = bool(start) and bool(end) and start <= ds <= end and bool(entry.get("days", [False] * 7)[d.weekday()])
    if ds in entry.get("removed", []):
        gepland = False
    if ds in entry.get("added", []):
        gepland = True
    return gepland


def _seconden(tijd):
    try:
        u, m, s = (int(x) for x in tijd.split(":"))
        return u * 3600 + m * 60 + s
    except (ValueError, AttributeError):
        return None


def _hhmm(sec):
    if sec is None:
        return None
    u, m = divmod(sec // 60, 60)
    # GTFS-tijden na middernacht (25:10) horen bij de vorige dienstdag.
    return f"{u % 24:02d}:{m:02d}"


def ritten_per_dag(trip_meta, calendar, dagen):
    """{trip_id: {(dagsoort, 'oud'|'nieuw'), ...}} voor de ritten die op één
    van de vergelijkingsdagen rijden."""
    actief_op = {}
    for naam, (oud, nieuw) in dagen.items():
        for periode, d in (("oud", oud), ("nieuw", nieuw)):
            actief_op[(naam, periode)] = {sid for sid, e in calendar.items() if _actief(e, d)}
    ritten = {}
    for trip_id, meta in trip_meta.items():
        sid = meta.get("service_id")
        sleutels = {k for k, sids in actief_op.items() if sid in sids}
        if sleutels:
            ritten[trip_id] = sleutels
    return ritten


def rit_info_uit_stop_times(stop_times_by_stop, trip_ids):
    """Uit de halte-index van de herbouw: per rit (eerste vertrek in seconden,
    set halte-ID's)."""
    info = {}
    for stop_id, entries in stop_times_by_stop.items():
        for e in entries:
            trip_id = e[0]
            if trip_id not in trip_ids:
                continue
            sec = _seconden(e[2])
            rec = info.get(trip_id)
            if rec is None:
                info[trip_id] = rec = [e[1], sec, set()]
            elif e[1] < rec[0]:
                rec[0], rec[1] = e[1], sec
            rec[2].add(stop_id)
    return {t: (r[1], r[2]) for t, r in info.items()}


def rit_info_uit_zip(zip_path, trip_ids):
    """Zelfde als rit_info_uit_stop_times, maar rechtstreeks uit stop_times.txt
    in de GTFS-zip. Houdt alleen de gevraagde ritten bij, dus weinig geheugen."""
    info = {}
    with zipfile.ZipFile(zip_path) as zf, zf.open("stop_times.txt") as f:
        reader = csv.reader(io.TextIOWrapper(f, encoding="utf-8-sig"))
        header = next(reader)
        idx = {n: i for i, n in enumerate(header)}
        i_trip, i_stop, i_seq = idx["trip_id"], idx["stop_id"], idx["stop_sequence"]
        i_arr, i_dep = idx["arrival_time"], idx["departure_time"]
        for row in reader:
            trip_id = row[i_trip]
            if trip_id not in trip_ids:
                continue
            try:
                seq = int(row[i_seq])
            except ValueError:
                seq = 0
            rec = info.get(trip_id)
            if rec is None:
                info[trip_id] = rec = [seq, _seconden(row[i_dep] or row[i_arr]), set()]
            elif seq < rec[0]:
                rec[0], rec[1] = seq, _seconden(row[i_dep] or row[i_arr])
            rec[2].add(row[i_stop])
    return {t: (r[1], r[2]) for t, r in info.items()}


_PERRON = re.compile(r"\s*\([A-Z]?\d{0,2}[A-Z]?\)$")


def _haltenaam(naam):
    """Haltenaam zonder perron: "Utrecht, CS Jaarbeurszijde (C1)" en "(D4)"
    zijn voor deze vergelijking dezelfde halte."""
    return _PERRON.sub("", naam or "").strip()


def is_flex(route):
    """U-flex rijdt op afroep; de 'ritten' in de dienstregeling zijn
    reserveerbare tijdvakken, geen bussen die echt rijden."""
    return route.get("short_name", "").lower() == "flex" or route.get("long_name", "").lower().startswith("u-flex")


def _lijnsleutels(routes, routes_per_periode):
    """route_id -> sleutel. Normaal het lijnnummer, zodat een lijn die in de
    nieuwe dienstregeling een ander route_id of een andere naam krijgt niet als
    vervallen + nieuw telt. Alleen een nummer dat binnen één periode voor
    meerdere lijnen geldt (U-flex per gebied) krijgt de lange naam erbij."""
    dubbel = set()
    for rids in routes_per_periode.values():
        namen = {}
        for rid in rids:
            r = routes[rid]
            namen.setdefault(r.get("short_name", ""), set()).add(r.get("long_name", ""))
        dubbel |= {k for k, v in namen.items() if len(v) > 1}
    sleutels = {}
    for rid, r in routes.items():
        kort = r.get("short_name", "")
        sleutels[rid] = f"{kort}|{r.get('long_name', '')}" if kort in dubbel else kort
    return sleutels


def bereken(routes, trip_meta, calendar, stops, rit_info, ritten, dagen, feed_info=None):
    per_periode = {"oud": set(), "nieuw": set()}
    for trip_id, sleutelset in ritten.items():
        rid = trip_meta[trip_id].get("route_id")
        if rid in routes:
            for _dagsoort, periode in sleutelset:
                per_periode[periode].add(rid)
    sleutels = _lijnsleutels(routes, per_periode)
    lijnen = {}

    def lijn(rid):
        s = sleutels[rid]
        r = routes[rid]
        if s not in lijnen:
            lijnen[s] = {
                "lijn": r.get("short_name", ""),
                "naam": {"oud": set(), "nieuw": set()},
                "kleur": r.get("color") or "",
                "tekstkleur": r.get("text_color") or "",
                "soort": "tram" if r.get("route_type") == "0" else "bus",
                "flex": is_flex(r),
                "vervoerder": r.get("operator") or "",
                "ritten": {n: {"oud": 0, "nieuw": 0} for n in dagen},
                "vertrek": {n: {"oud": [None, None], "nieuw": [None, None]} for n in dagen},
                "haltes": {"oud": set(), "nieuw": set()},
            }
        return lijnen[s]

    for trip_id, sleutelset in ritten.items():
        rid = trip_meta[trip_id].get("route_id")
        if rid not in routes:
            continue
        l = lijn(rid)
        eerste, halte_ids = rit_info.get(trip_id, (None, set()))
        laatste_halte = trip_meta[trip_id].get("last_stop_id")
        for dagsoort, periode in sleutelset:
            l["naam"][periode].add(routes[rid].get("long_name", ""))
            l["ritten"][dagsoort][periode] += 1
            v = l["vertrek"][dagsoort][periode]
            if eerste is not None:
                v[0] = eerste if v[0] is None else min(v[0], eerste)
                v[1] = eerste if v[1] is None else max(v[1], eerste)
            for sid in list(halte_ids) + [laatste_halte]:
                naam = _haltenaam(stops.get(sid, {}).get("name"))
                if naam:
                    l["haltes"][periode].add(naam)

    uit = []
    for l in lijnen.values():
        oud_tot = sum(r["oud"] for r in l["ritten"].values())
        nieuw_tot = sum(r["nieuw"] for r in l["ritten"].values())
        erbij = sorted(l["haltes"]["nieuw"] - l["haltes"]["oud"])
        weg = sorted(l["haltes"]["oud"] - l["haltes"]["nieuw"])
        wd = l["ritten"]["werkdag"] if "werkdag" in l["ritten"] else {"oud": oud_tot, "nieuw": nieuw_tot}
        verschil = wd["nieuw"] - wd["oud"]
        if oud_tot == 0:
            status = "nieuw"
        elif nieuw_tot == 0:
            status = "vervallen"
        elif erbij or weg:
            status = "route"
        elif abs(verschil) >= MIN_VERSCHIL_RITTEN and abs(verschil) >= MIN_VERSCHIL_FRACTIE * max(wd["oud"], 1):
            status = "meer" if verschil > 0 else "minder"
        else:
            status = "gelijk"
        uit.append({
            "lijn": l["lijn"],
            "naam_oud": sorted(n for n in l["naam"]["oud"] if n),
            "naam_nieuw": sorted(n for n in l["naam"]["nieuw"] if n),
            "kleur": l["kleur"], "tekstkleur": l["tekstkleur"],
            "soort": l["soort"], "vervoerder": l["vervoerder"], "flex": l["flex"],
            "status": status,
            "ritten": l["ritten"],
            "vertrek": {
                n: {p: [_hhmm(v[0]), _hhmm(v[1])] for p, v in pv.items()}
                for n, pv in l["vertrek"].items()
            },
            "haltes_erbij": erbij if oud_tot and nieuw_tot else [],
            "haltes_weg": weg if oud_tot and nieuw_tot else [],
            "haltes_aantal": {"oud": len(l["haltes"]["oud"]), "nieuw": len(l["haltes"]["nieuw"])},
        })

    def lijnvolgorde(x):
        n = x["lijn"]
        return (0, int(n), "") if n.isdigit() else (1, 0, n + " ".join(x["naam_nieuw"] or x["naam_oud"]))

    uit.sort(key=lijnvolgorde)
    vast = [x for x in uit if not x["flex"]]
    totaal = {
        n: {p: sum(x["ritten"][n][p] for x in vast) for p in ("oud", "nieuw")}
        for n in dagen
    }
    return {
        "wissel": WISSEL.isoformat(),
        "dagen": {n: {"oud": o.isoformat(), "nieuw": nw.isoformat()} for n, (o, nw) in dagen.items()},
        "berekend": int(time.time()),
        "feed_version": (feed_info or {}).get("feed_version"),
        "totaal": totaal,
        "lijnen_aantal": {
            p: sum(1 for x in vast if sum(x["ritten"][n][p] for n in dagen) > 0) for p in ("oud", "nieuw")
        },
        "lijnen": uit,
    }


def vergelijking_mogelijk(feed_info, dagen):
    """Alleen rekenen als beide kanten van de wissel in de feed zitten."""
    start = (feed_info or {}).get("feed_start_date") or ""
    eind = (feed_info or {}).get("feed_end_date") or ""
    if not start or not eind:
        return False
    alle = [d.strftime("%Y%m%d") for paar in dagen.values() for d in paar]
    return start <= min(alle) and max(alle) <= eind


def schrijf(resultaat, pad=None):
    pad = pad or OUT_WISSEL
    tmp = pad.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(resultaat, ensure_ascii=False), encoding="utf-8")
    tmp.replace(pad)


def lees(pad=None):
    pad = pad or OUT_WISSEL
    try:
        return json.loads(pad.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def bijwerken_na_herbouw(routes, trip_meta, calendar, stops, stop_times_by_stop, feed_info, log=print):
    dagen = vergelijkingsdagen()
    if not vergelijking_mogelijk(feed_info, dagen):
        log("Dienstregelingwissel: oude of nieuwe periode niet in de feed -- vergelijking niet bijgewerkt.")
        return
    ritten = ritten_per_dag(trip_meta, calendar, dagen)
    rit_info = rit_info_uit_stop_times(stop_times_by_stop, set(ritten))
    res = bereken(routes, trip_meta, calendar, stops, rit_info, ritten, dagen, feed_info)
    schrijf(res)
    log(f"Dienstregelingwissel: {len(res['lijnen'])} lijnen vergeleken -> {OUT_WISSEL.name}")


def main():
    lees_json = lambda naam: json.loads((DATA_DIR / naam).read_text(encoding="utf-8"))
    feed_info = lees_json("gtfs_feed_info.json")
    dagen = vergelijkingsdagen()
    if not vergelijking_mogelijk(feed_info, dagen):
        print("Oude of nieuwe periode niet in de feed; niets berekend.")
        return 1
    routes = lees_json("utrecht_routes.json")
    trip_meta = lees_json("utrecht_trip_meta.json")
    calendar = lees_json("utrecht_calendar.json")
    stops = lees_json("utrecht_stops.json")
    ritten = ritten_per_dag(trip_meta, calendar, dagen)
    rit_info = rit_info_uit_zip(DATA_DIR / "gtfs-nl.zip", set(ritten))
    res = bereken(routes, trip_meta, calendar, stops, rit_info, ritten, dagen, feed_info)
    schrijf(res)
    print(f"{len(res['lijnen'])} lijnen vergeleken -> {OUT_WISSEL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
