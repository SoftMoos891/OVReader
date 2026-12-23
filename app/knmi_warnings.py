"""Tijdsaanduiding voor KNMI-weerwaarschuwingen in de RSS-meldingen.

Sinds 2 okt 2026 haalt de DVZ RSS-bridge de waarschuwingen bij het KNMI
(rssbridge/knmi_ophalen.py) en vraagt de collector ze daar op (bridge_weer.py).
De eigen ophaal- en leescode van dit bestand is toen verwijderd; de tests
daarvan staan nu in de bridge (rssbridge/tests/test_knmi_ophalen.py). Wat
overblijft is format_active_from, voor de titel en tekst van de RSS-melding.
"""
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

_AMSTERDAM = ZoneInfo("Europe/Amsterdam")


def format_active_from(active_from_iso, now=None):
    """Mens-leesbare, dagrelatieve tijdsaanduiding voor active_from (bv.
    "vandaag 14:00 uur", "morgen 09:00 uur", "wo 09:00 uur") -- gebruikt in
    de RSS-titel/-tekst zodat een nog niet actieve waarschuwing niet leest
    alsof die al geldt."""
    now = now or datetime.now(timezone.utc)
    dt = datetime.fromisoformat(active_from_iso).astimezone(_AMSTERDAM)
    now_local = now.astimezone(_AMSTERDAM)
    delta_days = (dt.date() - now_local.date()).days
    time_str = dt.strftime("%H:%M")
    if delta_days == 0:
        return f"vandaag {time_str} uur"
    if delta_days == 1:
        return f"morgen {time_str} uur"
    weekdays = ["ma", "di", "wo", "do", "vr", "za", "zo"]
    return f"{weekdays[dt.weekday()]} {time_str} uur"


def uitklappen(rows, now):
    """Rijen uit de tabel knmi_warnings als lijst voor de API. is_current per verzoek opnieuw, zodat een
    waarschuwing precies op de ingangstijd actief wordt. Zolang de ergste kleur nog moet ingaan en er
    eerder (of nu al) een lichtere geldt, krijgt die een eigen regel."""
    uit = []
    for r in rows:
        basis = {"phenomenon_id": r["phenomenon_id"], "phenomenon_label": r["phenomenon_label"]}
        begonnen = datetime.fromisoformat(r["active_from"]) <= now
        eerder = json.loads(r["eerder"]) if r["eerder"] and not begonnen else None
        for d, worst in ((eerder, None), (r, r["worst_at"])):
            if d:
                uit.append({**basis, "color": d["color"], "color_label": d["color_label"], "active_from": d["active_from"],
                            "is_current": datetime.fromisoformat(d["active_from"]) <= now,
                            "worst_at": worst or d["active_from"], "header": d["header"], "description": d["description"]})
    ernst = {"RED": 3, "ORANGE": 2, "YELLOW": 1}
    return sorted(uit, key=lambda w: -ernst.get(w["color"], 0))
