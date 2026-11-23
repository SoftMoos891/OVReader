"""Meerdere dagen voor één maand: "op 23 en 24 november" (U-OV, 19 nov 2026)."""
import datetime as dt

from app.staking import staking_dagen_uit_meldingen


def _ts(s):
    return dt.datetime.fromisoformat(s).timestamp()


def _dagen(tekst):
    dagen, _ = staking_dagen_uit_meldingen([("x", _ts("2026-11-19T10:00"), tekst, "")])
    return sorted(dagen)


def test_en():
    assert _dagen("U-OV: op 23 en 24 november wordt er gestaakt in het streekvervoer.") == ["2026-11-23", "2026-11-24"]


def test_komma_en():
    assert _dagen("Staking streekvervoer 23, 24 en 26 nov: minder bussen") == ["2026-11-23", "2026-11-24", "2026-11-26"]


def test_tm_en_streepje():
    assert _dagen("Staking busvervoer 23 t/m 25 november") == ["2026-11-23", "2026-11-24", "2026-11-25"]
    assert _dagen("Staking busvervoer 23-24 november") == ["2026-11-23", "2026-11-24"]


def test_los_blijft_werken():
    assert _dagen("WOENSDAG 25 NOVEMBER: STAKING VAKBONDEN STREEKVERVOER, minder bussen") == ["2026-11-25"]
    assert _dagen("Staking in streekvervoer op 25/11") == ["2026-11-25"]


def test_ander_getal_ervoor_niet_als_dag():
    # "lijn 21 en 22 rijden niet op 25 november" mag lijnnummers niet als dagen zien
    assert "2026-11-21" not in _dagen("Staking: tram 21 rijdt niet op 25 november")
