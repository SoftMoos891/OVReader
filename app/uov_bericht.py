"""Titel en tekst van een U-OV-melding voor de readerfeed.

U-OV schrijft soms een kop die zonder context niets zegt ("Bushalte tijdelijk
vervallen. Plan uw reis via de reisplanner!"), terwijl de melding zelf wel
zegt welke haltes het zijn, wat de oorzaak is en tot wanneer het duurt. Een
korte kop (één zin) wordt met die gegevens aangevuld, alleen met wat er nog
niet in staat. Een langere kop zegt het meestal al en blijft zoals hij is, op
de standaardzinnen na.
"""
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .tram_disruptions import GTFS_CAUSE_LABELS

_AMSTERDAM = ZoneInfo("Europe/Amsterdam")

# Zoveel haltenamen noemen in de tekst; de rest wordt "en nog N haltes".
MAX_HALTES_GENOEMD = 3
# Boven dit aantal (verschillende) haltes zegt een plaats in de titel niets
# meer (hele lijn, staking).
MAX_HALTES_VOOR_PLAATS = 10
# Alleen een kop van één zin en hoogstens zoveel tekens wordt aangevuld.
MAX_KOP_VOOR_AANVULLEN = 70
# Een eindtijd verder weg dan dit is geen nuttige "tot" meer.
MAX_EINDTIJD_SECONDEN = 7 * 24 * 3600

# Zinnen die bij elke melding staan en niets zeggen.
_STANDAARDZIN_RE = re.compile(
    r"\s*\b(Plan (uw|je) reis|Raadpleeg de reisplanner|Download de [\w-]+[ -]app)[^!]*?(?:[.!](?=\s|$)|$)", re.IGNORECASE)
_UOV_PREFIX_RE = re.compile(r"^\s*U-OV:\s*", re.IGNORECASE)
_KAAL_VERVALLEN_RE = re.compile(r"^(bus)?halte(\(?s\)?)? (is |zijn )?(tijdelijk )?vervallen$", re.IGNORECASE)
# U-OV stuurt de velden soms zonder regeleinden ("Oorzaak : onbekend Omleiding ... Effect : ...").
_OORZAAK_RE = re.compile(r"Oorzaak\s*:\s*([^\n]*?)\s*(?=\n|\b(?:Effect|Maatregelen)\s*:|$)")
# De kop noemt al een oorzaak.
_OORZAAK_IN_KOP_RE = re.compile(
    r"\b(vanwege|wegens|i\.?v\.?m\.?|in verband met|door een|door de|als gevolg van|staking|gestaakt|ongeval|aanrijding|"
    r"storing|defect|werkzaamheden)\b", re.IGNORECASE)
# De kop noemt al een datum of tijd: dan geen "(tot ...)" erachter.
_TIJD_IN_KOP_RE = re.compile(
    r"(\d{1,2}[:.]\d{2}|\b(t/m|tot|vanaf|januari|februari|maart|april|mei|juni|juli|augustus|september|oktober|"
    r"november|december|maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag|vandaag|morgen)\b)", re.IGNORECASE)
_NIETSZEGGENDE_OORZAAK = {"", "onbekend", "niet gemeld", "overige oorzaak", "andere oorzaak", "anders", "overig"}
_MAANDEN = ["jan", "feb", "mrt", "apr", "mei", "jun", "jul", "aug", "sep", "okt", "nov", "dec"]


# Begindatum uit de tekst ("op 23 november", "op 23 en 24 november", "van 24 november 20:00", "op zaterdag
# 5 september", "WOENSDAG 14 OKTOBER: staking", "op 14/10"). Ruimer dan START_RE in rssbridge/ovmeldingen.js:
# daar bepaalt een herkende datum ook wat in de balk komt. U-OV zet als valid_from vaak het begin van de
# aankondiging, niet van het werk zelf.
_MAANDEN_NR = {"jan": 1, "januari": 1, "feb": 2, "februari": 2, "mrt": 3, "maart": 3, "apr": 4, "april": 4, "mei": 5,
               "jun": 6, "juni": 6, "jul": 7, "juli": 7, "aug": 8, "augustus": 8, "sep": 9, "sept": 9, "september": 9,
               "okt": 10, "oktober": 10, "nov": 11, "november": 11, "dec": 12, "december": 12}
_WEEKDAG = r"(?:maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag)"
_MAAND = (r"(januari|februari|maart|april|mei|juni|juli|augustus|september|oktober|november|december|"
          r"jan|feb|mrt|apr|jun|jul|aug|sept|sep|okt|nov|dec)")
_START_RE = re.compile(
    rf"(?:\b(?:van(?:af)?|op)\s+(?:{_WEEKDAG}\s+)?|(?<!t/m )(?<!tot )(?<!met )\b{_WEEKDAG}\s+)"
    rf"(\d{{1,2}})(?:(?:\s+(?:en|t/m|-)\s+(?:{_WEEKDAG}\s+)?\d{{1,2}})?\s+{_MAAND}\b|/(\d{{1,2}})\b(?!/))"
    rf"(?:\s+(?:van(?:af)?\s+)?(\d{{1,2}})[:.](\d{{2}}))?", re.IGNORECASE)


def start_uit_tekst(tekst, nu):
    """Begintijd (epoch) uit de tekst, het jaar dat het dichtst bij nu ligt; None als er geen staat."""
    m = _START_RE.search(tekst or "")
    if not m:
        return None
    dag, maand = int(m.group(1)), _MAANDEN_NR[m.group(2).lower()] if m.group(2) else int(m.group(3))
    uur, minuut = (int(m.group(4)), int(m.group(5))) if m.group(4) else (0, 0)
    jaar = datetime.fromtimestamp(nu, _AMSTERDAM).year
    beste = None
    for j in (jaar - 1, jaar, jaar + 1):
        try:
            t = datetime(j, maand, dag, uur, minuut, tzinfo=_AMSTERDAM).timestamp()
        except ValueError:
            continue
        if beste is None or abs(t - nu) < abs(beste - nu):
            beste = t
    return beste


def gepland_vandaag(alert, nu):
    """Gepland werk komt alleen op de dag zelf in de reader (Danny, 21 nov 2026): vanaf het begin,
    en alleen als dat begin vandaag is. Begin = datum uit de kop of tekst, anders valid_from.
    Werk dat al op een eerdere dag begon, komt er dus niet (meer) in."""
    start = (start_uit_tekst(alert.get("header"), nu) or start_uit_tekst(alert.get("description"), nu)
             or alert.get("valid_from"))
    if not start or start > nu:
        return False
    return datetime.fromtimestamp(start, _AMSTERDAM).date() == datetime.fromtimestamp(nu, _AMSTERDAM).date()


def haltenamen(stop_ids, stops):
    """Verschillende haltenamen in volgorde van de melding (één halte telt per
    richting en per perron apart mee). GTFS schrijft "Plaats, Naam": liggen ze
    allemaal in één plaats, dan alleen de naam, anders "Plaats Naam"."""
    namen = []
    for sid in stop_ids:
        naam = (stops.get(sid) or {}).get("name")
        if naam and naam not in namen:
            namen.append(naam)
    plaatsen = {n.split(", ", 1)[0] for n in namen if ", " in n}
    uit = []
    for n in namen:
        if ", " in n:
            plaats, rest = n.split(", ", 1)
            n = rest if len(plaatsen) == 1 else f"{plaats} {rest}"
        if n not in uit:
            uit.append(n)
    return uit


def haltes_opsomming(namen):
    """"A, B, C en nog 4 haltes" (hoogstens MAX_HALTES_GENOEMD namen)."""
    if len(namen) <= MAX_HALTES_GENOEMD:
        return namen[0] if len(namen) == 1 else ", ".join(namen[:-1]) + " en " + namen[-1]
    rest = len(namen) - MAX_HALTES_GENOEMD
    return ", ".join(namen[:MAX_HALTES_GENOEMD]) + f" en nog {rest} {'halte' if rest == 1 else 'haltes'}"


def oorzaak(alert):
    """De oorzaak zoals U-OV die meldt, anders de GTFS-oorzaak; "" als die niets zegt."""
    m = _OORZAAK_RE.search(alert.get("description") or "")
    tekst = (m.group(1) if m else "").strip()
    # "onbekend Omleiding lijn 83 i.v.m. werkzaamheden.": U-OV zet soms de hele
    # tekst op de oorzaakregel. Dan de GTFS-oorzaak.
    if tekst.lower().startswith("onbekend") or len(tekst) > 30:
        tekst = ""
    tekst = tekst or GTFS_CAUSE_LABELS.get(alert.get("cause"), "")
    return "" if tekst.lower() in _NIETSZEGGENDE_OORZAAK else tekst


def _tijd(ts, nu):
    t = datetime.fromtimestamp(ts, _AMSTERDAM)
    if t.date() == datetime.fromtimestamp(nu, _AMSTERDAM).date():
        return t.strftime("%H:%M")
    return f"{t.day} {_MAANDEN[t.month - 1]} {t.strftime('%H:%M')}"


def _schoon(tekst, tram):
    tekst = _STANDAARDZIN_RE.sub("", tekst or "").strip()
    if tram:
        tekst = re.sub(r"\b([Bb])ushalte", lambda m: "Halte" if m.group(1) == "B" else "halte", tekst)
    return tekst


def titel_en_tekst(alert, stops, header, body, tram, nu, gepland=False, met_tijd=True):
    """(kern van de titel, beschrijving) voor de readerfeed.

    alert: de melding uit fetch_alerts() (stop_ids als lijst, cause, description,
    valid_from/valid_until); header/body: kop en tekst, al met "Tram: " gemarkeerd
    als het een trammelding is; gepland: aangekondigd werk (tram_disruptions.is_planned),
    dan begint de titel met "Gepland: " zodat een acute storing ertussen opvalt;
    met_tijd=False: geen "(tot ...)" (voor /verkeer, dat de tijden zelf toont)."""
    namen = haltenamen(alert.get("stop_ids") or [], stops)
    tot, van = alert.get("valid_until"), alert.get("valid_from")

    kop = _schoon(header, tram)
    voorvoegsel = ""
    if kop.startswith("Tram: "):
        voorvoegsel, kop = "Tram: ", kop[len("Tram: "):]
    kop = _UOV_PREFIX_RE.sub("", kop).strip()
    if not kop:
        kop = _UOV_PREFIX_RE.sub("", _schoon(body, tram)).strip()[:80]
    kop = kop.rstrip(" .!")
    if namen and _KAAL_VERVALLEN_RE.match(kop):
        kop = f"{len(namen)} haltes tijdelijk vervallen" if len(namen) > 1 else "Halte tijdelijk vervallen"

    if kop and len(kop) <= MAX_KOP_VOOR_AANVULLEN and not re.search(r"[.!?:]\s", re.sub(r"^Lijn \d+: ", "", kop)):
        basis = kop
        laag = kop.lower()
        # De volgorde van de haltes in de melding is willekeurig (beide richtingen
        # door elkaar), dus geen "X t/m Y" maar twee voorbeelden; de hele lijst
        # staat in de tekst.
        if namen and len(namen) <= MAX_HALTES_VOOR_PLAATS and not any(n.lower() in laag for n in namen):
            if len(namen) == 1:
                kop += f" bij {namen[0]}"
            elif len(namen) == 2:
                kop += f" bij {namen[0]} en {namen[1]}"
            else:
                kop += f", o.a. {namen[0]} en {namen[1]},"
        o = oorzaak(alert)
        if o and not _OORZAAK_IN_KOP_RE.search(basis):
            kop += f" door {o.lower()}"
        kop = kop.rstrip(",")
        if met_tijd and tot and nu < tot <= nu + MAX_EINDTIJD_SECONDEN and not _TIJD_IN_KOP_RE.search(basis):
            kop += f" (tot {_tijd(tot, nu)})"
    if gepland and kop:
        voorvoegsel = "Tram, gepland: " if voorvoegsel else "Gepland: "
        kop = kop[0].upper() + kop[1:]
    titel = voorvoegsel + kop

    # Beschrijving: de velden van U-OV (Oorzaak/Effect/Maatregelen) blijven staan,
    # de kopregel en standaardzinnen gaan eruit, haltes en tijd komen erbij.
    tekst = body or ""
    if header and header in tekst:
        tekst = tekst.replace(header, "")
    tekst = _schoon(tekst, tram)
    delen = [tekst] if tekst else []
    if namen:
        delen.append(f"{'Haltes' if len(namen) > 1 else 'Halte'}: {haltes_opsomming(namen)}.")
    if van and tot and tot <= nu + MAX_EINDTIJD_SECONDEN:
        delen.append(f"Geldig {_tijd(van, nu)}–{_tijd(tot, nu)}.")
    return titel, " ".join(delen)
