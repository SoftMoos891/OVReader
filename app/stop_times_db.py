"""Dienstregeling per halte in SQLite (data/utrecht_stop_times.db) in plaats van in het geheugen.

utrecht_stop_times.json werd in de webdienst een Python-dict van ~600 MB (2,8 miljoen halte-tijden), waarvan
bijna alles in de swap belandde. Nu staat dezelfde inhoud in een klein SQLite-bestand, en vraagt Timetable per
halte op wat hij nodig heeft. De JSON blijft daarnaast bestaan als terugval: ontbreekt het .db-bestand, dan laadt
Timetable de JSON zoals vroeger.

Inhoud per rij gelijk aan een element uit de JSON-lijst van die halte: [trip_id, stop_sequence, tijd] plus,
alleen als die er is, een vierde waarde (2 = alleen op afroep, zie find_stop_times_for_trips() in
build_static_index.py). De volgorde binnen een halte blijft die van de JSON (rowid), zodat next_departures()
precies dezelfde uitkomst geeft; scripts/vergelijk_dienstregeling.py controleert dat.

Het bestand wordt naast het oude opgebouwd en daarna in één keer neergezet (os.replace): een lezer ziet altijd
een heel bestand. Lezers openen het alleen-lezen en per opvraging, dus na een herbouw krijgen ze vanzelf het
nieuwe.

Los te draaien om het bestand uit de bestaande JSON te maken:  python -m app.stop_times_db
"""
import json
import os
import sqlite3
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DB_PAD = DATA_DIR / "utrecht_stop_times.db"
JSON_PAD = DATA_DIR / "utrecht_stop_times.json"


def schrijf(stop_times_by_stop, pad=DB_PAD):
    """Bouwt het SQLite-bestand uit {stop_id: [[trip_id, seq, tijd(, extra)], ...]}."""
    pad = Path(pad)
    tmp = pad.with_name(pad.name + ".tmp")
    tmp.unlink(missing_ok=True)
    conn = sqlite3.connect(tmp)
    try:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("CREATE TABLE halte_tijden (stop_id TEXT NOT NULL, trip_id TEXT NOT NULL, "
                     "stop_sequence, tijd TEXT, extra)")
        conn.execute("CREATE TABLE aantallen (stop_id TEXT PRIMARY KEY, n INTEGER NOT NULL)")
        conn.executemany(
            "INSERT INTO halte_tijden VALUES (?, ?, ?, ?, ?)",
            ((stop_id, e[0], e[1], e[2], e[3] if len(e) > 3 else None)
             for stop_id, entries in stop_times_by_stop.items() for e in entries))
        conn.executemany("INSERT INTO aantallen VALUES (?, ?)",
                         ((stop_id, len(entries)) for stop_id, entries in stop_times_by_stop.items()))
        conn.execute("CREATE INDEX halte_tijden_stop ON halte_tijden (stop_id)")
        conn.commit()
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("ANALYZE")
        conn.commit()
    finally:
        conn.close()
    os.chmod(tmp, 0o664)
    os.replace(tmp, pad)


class HalteTijden:
    """Gedraagt zich voor Timetable als de oude dict: .get(stop_id, standaard) geeft de lijst van die halte.
    aantal(stop_id) zonder de rijen zelf op te halen (search_stops)."""

    def __init__(self, pad=DB_PAD):
        self.pad = Path(pad)
        conn = self._open()
        try:
            self.aantallen = dict(conn.execute("SELECT stop_id, n FROM aantallen"))
        finally:
            conn.close()

    def _open(self):
        return sqlite3.connect(f"file:{self.pad}?mode=ro", uri=True, check_same_thread=False)

    def get(self, stop_id, standaard=None):
        if stop_id not in self.aantallen:
            return standaard
        conn = self._open()
        try:
            rijen = conn.execute(
                "SELECT trip_id, stop_sequence, tijd, extra FROM halte_tijden WHERE stop_id = ? ORDER BY rowid",
                (stop_id,)).fetchall()
        finally:
            conn.close()
        return [[t, s, tijd] if extra is None else [t, s, tijd, extra] for t, s, tijd, extra in rijen]

    def aantal(self, stop_id):
        return self.aantallen.get(stop_id, 0)

    def __contains__(self, stop_id):
        return stop_id in self.aantallen

    def __len__(self):
        return len(self.aantallen)


if __name__ == "__main__":
    data = json.loads(JSON_PAD.read_text(encoding="utf-8"))
    schrijf(data)
    print(f"{DB_PAD.name}: {sum(len(v) for v in data.values()):,} halte-tijden voor {len(data):,} haltes, "
          f"{DB_PAD.stat().st_size / 1048576:.0f} MB")
