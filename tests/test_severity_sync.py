"""Bewaakt dat de ernst-detectie in Python en JavaScript gelijk blijft.

Dezelfde regels bestaan noodgedwongen twee keer: static/js/severity.js
bepaalt in de browser welke melding een rode badge krijgt, en
app/collector.py bepaalt in een los proces (zonder browser) welke melding
in de RSS-feed komt. Dat kon tot nu toe alleen met een comment ("bewust in
sync houden") bewaakt worden -- deze test leest de JS-bron in en vergelijkt
'm met de Python-kant, zodat de twee niet ongemerkt uit elkaar lopen.

Faalt deze test na een bewuste wijziging? Pas dan de ándere kant ook aan;
dat is precies wat 'ie moet afdwingen.
"""
import json
import re
from pathlib import Path

import pytest

from app.collector import (
    EXTRA_DIENST_KRITIEK_MIN_STOPS,
    SEVERE_ALERT_CAUSES,
    SEVERE_ALERT_KEYWORDS,
    SEVERE_ALERT_MIN_STOPS,
    SEVERE_HEADER_PATTERN,
    _bevat_trefwoord,
    _is_extra_dienst_kritiek,
    _is_severe_alert,
)

SEVERITY_JS = Path(__file__).resolve().parent.parent / "static" / "js" / "severity.js"


@pytest.fixture(scope="module")
def js_source():
    assert SEVERITY_JS.exists(), f"{SEVERITY_JS} ontbreekt"
    return SEVERITY_JS.read_text(encoding="utf-8")


def _js_array(source, name):
    """Leest een `const <naam> = [ ... ];`-array uit de JS-bron."""
    match = re.search(rf"const {name} = \[(.*?)\];", source, re.S)
    assert match, f"{name} niet gevonden in severity.js"
    return [m.group(1) for m in re.finditer(r"'([^']*)'", match.group(1))]


def _js_number(source, name):
    """Leest een `const <naam> = <getal>;` uit de JS-bron."""
    match = re.search(rf"const {name} = (\d+);", source)
    assert match, f"{name} niet gevonden in severity.js"
    return int(match.group(1))


def _js_object_keys(source, name):
    """Leest de sleutels van een `const <naam> = {{ ... }};`-object."""
    match = re.search(rf"const {name} = \{{(.*?)\}};", source, re.S)
    assert match, f"{name} niet gevonden in severity.js"
    return {m.group(1) for m in re.finditer(r"(\w+):", match.group(1))}


def test_keyword_lists_are_identical(js_source):
    """Zelfde woorden én zelfde volgorde: 'verstoring' moet vóór 'storing'
    staan, anders levert de JS-kant het verkeerde label op (de eerste match
    wint, en 'verstoring' bevat de substring 'storing')."""
    assert _js_array(js_source, "SEVERE_ALERT_KEYWORDS") == SEVERE_ALERT_KEYWORDS


def test_cause_lists_are_identical(js_source):
    """De JS-kant heeft labels bij de oorzaken en Python alleen de namen --
    de verzameling oorzaken die als ernstig telt moet wel gelijk zijn."""
    assert _js_object_keys(js_source, "SEVERE_CAUSE_LABELS") == SEVERE_ALERT_CAUSES


def test_verstoring_is_checked_before_storing(js_source):
    """Los van de vergelijking hierboven: deze volgorde-eis is subtiel genoeg
    om apart vast te leggen."""
    for keywords in (SEVERE_ALERT_KEYWORDS, _js_array(js_source, "SEVERE_ALERT_KEYWORDS")):
        assert keywords.index("verstoring") < keywords.index("storing")


def test_stremming_is_not_a_keyword(js_source):
    """Stond er ooit in en gaf massaal valse urgente meldingen: elke
    routinematige halteverplaatsing draagt "Oorzaak : Stremming" in zijn
    beschrijving. Hoort aan geen van beide kanten terug te komen."""
    assert "stremming" not in SEVERE_ALERT_KEYWORDS
    assert "stremming" not in _js_array(js_source, "SEVERE_ALERT_KEYWORDS")


def test_header_pattern_is_identical(js_source):
    """Het kop-patroon (stremming, geen trams ...) moet aan beide kanten gelijk zijn."""
    match = re.search(r"const SEVERE_HEADER_PATTERN = '([^']*)';", js_source)
    assert match, "SEVERE_HEADER_PATTERN niet gevonden in severity.js"
    assert match.group(1) == SEVERE_HEADER_PATTERN


@pytest.mark.parametrize("header,description,verwacht", [
    ("U-OV: i.v.m. een stremming rijden er geen trams tussen Zuilenstein en Nieuwegein City.",
     "Oorzaak : Stremming \nEffect : Omleiding", True),
    ("U-ov: geen tramverkeer mogelijk tussen Utrecht Centraal en Science park.", "", True),
    ("Lijn 12 gestremd bij de Uithof", "", True),
    ("U-OV: Door werkzaamheden rijden er tot nader order geen bussen over de Biltstraat", "", True),
    # De vaste regel "Oorzaak : Stremming" in de beschrijving telt nog steeds niet.
    ("Lijn 77: halte vervalt", "Oorzaak : Stremming \nEffect : Omleiding", False),
    # Alleen hele woorden of woorddelen aan het begin/eind.
    ("Halte Bestremmingerlaan vervalt", "", False),
])
def test_stremming_in_header_is_severe(header, description, verwacht):
    assert _is_severe_alert(header, description, "OTHER_CAUSE",
                            stop_count=SEVERE_ALERT_MIN_STOPS) is verwacht


def test_stremming_in_header_respects_size_and_start():
    kop = "i.v.m. een stremming rijden er geen trams"
    assert not _is_severe_alert(kop, "", "OTHER_CAUSE", stop_count=SEVERE_ALERT_MIN_STOPS - 1)
    assert not _is_severe_alert(kop, "", "OTHER_CAUSE", valid_from=2000, now=1000,
                                stop_count=SEVERE_ALERT_MIN_STOPS)


def test_python_and_js_agree_on_a_set_of_example_alerts(js_source):
    """Vergelijkt het daadwerkelijke oordeel, niet alleen de lijsten -- zo
    valt ook een wijziging in de logica zelf op."""


    voorbeelden = [
        ({"header": "i.v.m. een ongeval rijden er geen trams", "description": "",
          "cause": "OTHER_CAUSE"}, True),
        ({"header": "halte vervalt i.v.m. werkzaamheden", "description": "",
          "cause": "OTHER_CAUSE"}, False),
        ({"header": "halte vervalt", "description": "Oorzaak : Stremming Effect : Omleiding",
          "cause": "OTHER_CAUSE"}, False),
        ({"header": "melding", "description": "", "cause": "POLICE_ACTIVITY"}, True),
        ({"header": "melding", "description": "", "cause": "MAINTENANCE"}, False),
        # Trefwoord middenin een woord telt niet (29 sep 2026, Rembrandtlaan).
        ({"header": "Op 30 september vervalt de halte: Veenendaal Station Centrum/Rembrandtlaan.",
          "description": "Omleiding lijn 83 i.v.m. kabel en leidingwerkzaamheden", "cause": "UNKNOWN_CAUSE"}, False),
        # Samenstellingen met het trefwoord aan het begin of eind tellen wel.
        ({"header": "halte vervalt i.v.m. brandweerinzet", "description": "", "cause": "OTHER_CAUSE"}, True),
        ({"header": "omleiding door een verkeersongeval", "description": "", "cause": "OTHER_CAUSE"}, True),
    ]

    keywords = _js_array(js_source, "SEVERE_ALERT_KEYWORDS")
    causes = _js_object_keys(js_source, "SEVERE_CAUSE_LABELS")
    # Ruim boven de omvangdrempel: deze test gaat over de woord-/oorzaak-
    # herkenning, niet over de omvang (die heeft zijn eigen tests hieronder).
    groot = SEVERE_ALERT_MIN_STOPS
    for alert, verwacht_ernstig in voorbeelden:
        python_oordeel = _is_severe_alert(
            alert["header"], alert["description"], alert["cause"], stop_count=groot
        )
        tekst = f"{alert['header']} {alert['description']}".lower()
        js_oordeel = any(_bevat_trefwoord(tekst, k) for k in keywords) or alert["cause"] in causes

        assert python_oordeel == verwacht_ernstig, alert
        assert js_oordeel == verwacht_ernstig, alert


def test_threshold_is_identical(js_source):
    """De omvangdrempel staat aan beide kanten hard gecodeerd; loopt die uit
    elkaar, dan verschilt de rode badge op het dashboard van wat er in de
    RSS-feed belandt."""
    assert _js_number(js_source, "SEVERE_ALERT_MIN_STOPS") == SEVERE_ALERT_MIN_STOPS


def test_small_accident_is_not_severe():
    """De aanleiding voor de omvangdrempel: "Halte vervalt tot nader order
    i.v.m een ongeval" raakte 4 stop_ids (2 haltes, beide richtingen) en
    kreeg toch dezelfde rode badge als een tramlijn die stillag."""
    assert not _is_severe_alert(
        "Halte vervalt tot nader order i.v.m een ongeval.",
        "Oorzaak : Ongeval Effect : Omleiding Maatregelen : Vervallen halte(n)",
        "OTHER_CAUSE",
        stop_count=4,
    )


def test_large_accident_is_still_severe():
    """Het tegenvoorbeeld uit dezelfde week: geen trams tussen P+R Westraven
    en Jaarbeursplein, 16 stop_ids. Moet urgent blijven."""
    assert _is_severe_alert(
        "U-OV: i.v.m. een ongeval rijden er geen trams tussen P+R Westraven en Jaarbeursplein.",
        "Oorzaak : Ongeval Effect : Omleiding",
        "OTHER_CAUSE",
        stop_count=16,
    )


def test_line_level_alert_bypasses_the_stop_threshold():
    """Een melding die op lijnniveau is aangemeld is per definitie breder dan
    een paar losse haltes, ook als er weinig stop_ids bij staan."""
    assert _is_severe_alert(
        "Lijn 12 rijdt niet i.v.m. een aanrijding.", "", "OTHER_CAUSE",
        stop_count=0, route_count=1,
    )


def test_magnitude_alone_is_not_enough():
    """Omvang vervangt het trefwoord niet: de optocht-melding op lijn 81 raakt
    ~20 haltes maar blijft een geplande, routinematige situatie."""
    assert not _is_severe_alert(
        "Lijn 81: halte vervallen tot 17:00.",
        "Oorzaak : Optocht Effect : Omleiding",
        "OTHER_CAUSE",
        stop_count=20,
    )


def test_js_uses_the_same_word_boundary_rule(js_source):
    """De voorbeelden hierboven simuleren de JS-kant met de Python-functie;
    dit controleert dat severity.js die regel ook echt gebruikt in plaats van
    een kale includes() (die "brand" in "Rembrandtlaan" vond)."""
    assert "function bevatTrefwoord(" in js_source
    assert "bevatTrefwoord(text, k)" in js_source
    assert "text.includes(k)" not in js_source


# ── Extra dienst met meer dan 40 haltes (6 okt 2026) ─────────────────────────
WERKZAAMHEDEN_CENTRUM = (
    "Houdt rekening met vertraging of uitval vanwege werkzaamheden Utrecht Centrum. Plan je reis in de U-OV app. ",
    "Oorzaak : Werkzaamheden \nEffect : Omleiding \nMaatregelen : Vervallen halte(n) \n"
    "Houdt rekening met vertraging of uitval vanwege werkzaamheden Utrecht Centrum. Plan je reis in de U-OV app. \n",
    "MAINTENANCE",
)


def test_extra_dienst_drempel_is_identiek(js_source):
    assert EXTRA_DIENST_KRITIEK_MIN_STOPS == 41  # "meer dan 40 haltes"
    assert _js_number(js_source, "EXTRA_DIENST_KRITIEK_MIN_STOPS") == EXTRA_DIENST_KRITIEK_MIN_STOPS


def test_js_kent_de_extra_dienst_regel(js_source):
    assert "a.effect === 'ADDITIONAL_SERVICE' && (a.stops || []).length >= EXTRA_DIENST_KRITIEK_MIN_STOPS" in js_source


def test_werkzaamheden_centrum_is_urgent_en_kritiek():
    """De aanleiding: MAINTENANCE, geen trefwoord, 338 haltes, geen lijnen."""
    h, d, c = WERKZAAMHEDEN_CENTRUM
    assert _is_severe_alert(h, d, c, stop_count=338, route_count=0, effect="ADDITIONAL_SERVICE")
    assert _is_extra_dienst_kritiek("ADDITIONAL_SERVICE", 338)


def test_extra_dienst_grens_ligt_boven_40():
    h, d, c = WERKZAAMHEDEN_CENTRUM
    assert not _is_severe_alert(h, d, c, stop_count=40, effect="ADDITIONAL_SERVICE")
    assert not _is_extra_dienst_kritiek("ADDITIONAL_SERVICE", 40)
    assert _is_severe_alert(h, d, c, stop_count=41, effect="ADDITIONAL_SERVICE")
    assert _is_extra_dienst_kritiek("ADDITIONAL_SERVICE", 41)


def test_ander_effect_met_veel_haltes_blijft_routine():
    """Alleen extra dienst: een gewone omleiding (DETOUR) met 338 haltes zonder
    trefwoord blijft routine (zie test_magnitude_alone_is_not_enough)."""
    h, d, c = WERKZAAMHEDEN_CENTRUM
    assert not _is_severe_alert(h, d, c, stop_count=338, effect="DETOUR")
    assert not _is_extra_dienst_kritiek("DETOUR", 338)


def test_extra_dienst_in_de_toekomst_telt_niet():
    h, d, c = WERKZAAMHEDEN_CENTRUM
    assert not _is_severe_alert(h, d, c, valid_from=2000, now=1000, stop_count=338, effect="ADDITIONAL_SERVICE")
    assert not _is_extra_dienst_kritiek("ADDITIONAL_SERVICE", 338, valid_from=2000, now=1000)
