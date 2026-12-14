"""Archief van alle lijnen die ooit in de statische index stonden.

utrecht_routes.json bevat alleen de lijnen uit de huidige GTFS. Krijgt een
vervoerder bij een dienstregelingwissel nieuwe route_id's (Transdev deed dat
voor de hele concessie), dan verdwijnen de oude id's uit die lijst, terwijl de
historische rijen in trip_cancellations/trips_ran_daily ze nog gebruiken.
Zonder archief vallen die rijen weg uit uitval, trends en records.

Elke herbouw voegt de huidige lijnen hier toe; er gaat nooit iets uit. Voor
alles wat 'nu' is (kaart, keuzelijsten, realtime koppelen) blijft
utrecht_routes.json de bron; dit archief is alleen het naslagwerk voor oude
route_id's.
"""
import json
import os
import sys
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
PAD = DATA_DIR / "utrecht_routes_archief.json"


def lees(pad=None):
    pad = Path(pad) if pad else PAD
    try:
        data = json.loads(pad.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _schrijf(data, pad):
    tmp = pad.with_name(pad.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.replace(tmp, pad)


def bijwerken(routes, pad=None):
    """Zet de huidige lijnen in het archief (huidige gegevens gaan voor) en
    geeft het hele archief terug."""
    pad = Path(pad) if pad else PAD
    archief = lees(pad)
    archief.update(routes)
    _schrijf(archief, pad)
    return archief


def aanvullen(oude_routes, pad=None):
    """Voegt alleen route_id's toe die nog niet in het archief staan, voor het
    eenmalig vullen uit een oude kopie van utrecht_routes.json. Geeft het
    aantal toegevoegde lijnen terug."""
    pad = Path(pad) if pad else PAD
    archief = lees(pad)
    nieuw = {}
    for rid, r in oude_routes.items():
        if rid in archief:
            continue
        r = dict(r)
        if r.get("operator") == "Transdev bus":  # oude naam, nu "Transdev"
            r["operator"] = "Transdev"
        nieuw[rid] = r
    if nieuw:
        archief.update(nieuw)
        _schrijf(archief, pad)
    return len(nieuw)


def uitgefaseerd(routes, pad=None):
    """Lijnen uit het archief die niet (meer) in de huidige index staan."""
    return {rid: r for rid, r in lees(pad).items() if rid not in routes}


if __name__ == "__main__":
    # Eenmalig vullen: python -m app.route_archief aanvullen < oude_utrecht_routes.json
    if sys.argv[1:] != ["aanvullen"]:
        sys.exit("gebruik: python -m app.route_archief aanvullen < oude_utrecht_routes.json")
    huidig = json.loads((DATA_DIR / "utrecht_routes.json").read_text(encoding="utf-8"))
    bijwerken(huidig)
    erbij = aanvullen(json.load(sys.stdin))
    print(f"{erbij} oude lijnen toegevoegd; archief telt nu {len(lees())} lijnen, "
          f"waarvan {len(uitgefaseerd(huidig))} niet meer in de huidige index.")
