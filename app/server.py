"""Flask-app: dashboard + JSON API voor het busvervoer-monitoringssysteem
van U-OV (Keolis en Transdev, gezamenlijke concessiehouder busvervoer
provincie Utrecht)."""
import hashlib
import hmac
import json
import os
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

from flask import (
    Flask, Response, jsonify, redirect, render_template, request, send_file,
    session, url_for,
)

from . import db, dienstregeling_wissel, records, tram_disruptions
from .service_events import events_in_range, excluded_operator_dates
from .collector import DELAY_RETENTION_DAYS, FETCH_INTERVAL_SECONDS, RETENTION_DAYS
from .gtfs_rt import UtrechtIndex
from .road_situations import DEMONSTRATION_CAUSE, NEGLIGIBLE_SEVERITY, SEVERE_ROAD_TYPES
from .timetable import Timetable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
app = Flask(
    __name__,
    template_folder=str(PROJECT_ROOT / "templates"),
    static_folder=str(PROJECT_ROOT / "static"),
)


# Zelfde cache-busting als in lite_server.py (zie de uitleg daar): nginx
# serveert theme.css zeven dagen uit de cache, dus zonder ?v=<mtime> zag een
# terugkerende bezoeker een CSS-wijziging pas na een week. Sinds 29 sep 2026
# (nieuw logo) ook voor de pagina's van deze app.
@app.context_processor
def _versies():
    try:
        versie = str(int(os.path.getmtime(os.path.join(app.static_folder, "css/theme.css"))))
    except OSError:
        versie = "0"
    return {"css_versie": versie}


_index = UtrechtIndex()
_timetable = Timetable()

# Vereenvoudigde routetrajecten (zie app/build_static_index.py) voor het
# tekenen van de lijn op de kaart. Bewust alleen hier geladen (niet in
# UtrechtIndex, dat ook door de collector wordt gebruikt) -- de collector
# heeft hier niets aan, en lite_server.py laadt 'm om dezelfde reden als
# utrecht_stop_times.json niet: alleen de hoofd-webservice toont de kaart.
_ROUTE_SHAPES_PATH = PROJECT_ROOT / "data" / "utrecht_shapes.json"
_route_shapes = (
    json.loads(_ROUTE_SHAPES_PATH.read_text(encoding="utf-8")) if _ROUTE_SHAPES_PATH.exists() else {}
)

_GTFS_FEED_INFO_PATH = PROJECT_ROOT / "data" / "gtfs_feed_info.json"


# Zoveel dagen vóór feed_end_date gaat de statuspagina al waarschuwen. Een
# GTFS-feed loopt normaal maanden vooruit en wordt ruim op tijd vervangen;
# als het venster hieronder in zicht komt zonder verse feed is er iets mis
# met de nachtelijke herbouw, en dan wil je dat weten vóórdat de
# dienstregeling daadwerkelijk verlopen is.
GTFS_FEED_EXPIRY_WARNING_DAYS = 14


def _gtfs_feed_info():
    """Dienstregelingversie/geldigheid van de geladen statische feed, voor de
    statuspagina. Bewust bij elke aanroep van schijf gelezen (niet bij import
    gecachet): de nachtelijke herbouw werkt dit bestand bij terwijl deze
    webservice al draait, en dan hoort de statuspagina de nieuwe waarde te
    tonen zodra de herstart erachteraan komt -- of eerder. Ontbreekt tot de
    eerste herbouw met deze versie van build_static_index.py.

    Vult zelf een 'status' aan (ok/stale/no_data), zodat een verlopen of
    bijna verlopen dienstregeling zichtbaar wordt i.p.v. dat je het pas
    merkt aan rare data."""
    if not _GTFS_FEED_INFO_PATH.exists():
        return None
    try:
        info = json.loads(_GTFS_FEED_INFO_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None

    end_raw = (info.get("feed_end_date") or "").strip()
    try:
        end_date = datetime.strptime(end_raw, "%Y%m%d").date()
    except ValueError:
        info["status"] = "no_data"  # geen bruikbare einddatum in de feed
        return info
    days_left = (end_date - date.today()).days
    info["feed_end_date_iso"] = end_date.isoformat()
    info["days_until_expiry"] = days_left
    if days_left < 0:
        info["status"] = "no_data"  # dienstregeling is verlopen
    elif days_left <= GTFS_FEED_EXPIRY_WARNING_DAYS:
        info["status"] = "stale"
    else:
        info["status"] = "ok"
    return info

# Voertuignummer -> bustype (zie app/build_bus_types_index.py), voor de
# voertuig-popup op de kaart. Zelfde bewuste keuze als _route_shapes hierboven:
# alleen hier geladen, niet in UtrechtIndex (collector heeft er niets aan) en
# niet in lite_server.py (die toont geen kaart/popup-detail).
_BUS_TYPES_PATH = PROJECT_ROOT / "data" / "bus_types.json"
_bus_types = (
    json.loads(_BUS_TYPES_PATH.read_text(encoding="utf-8")) if _BUS_TYPES_PATH.exists() else {}
)

ON_TIME_MAX_DELAY = 180  # seconden; conform gangbare NL OV-definitie van "op tijd"
ON_TIME_MIN_DELAY = -120  # meer dan 2 min te vroeg telt niet meer als "op tijd" (Dienstregeling)
VEHICLE_FRESHNESS_SECONDS = 300  # ruim twee collectorrondes van 120 s
# Cache-TTL voor de zware aggregatie-endpoints (/api/stats, /api/stats/trend,
# /api/stats/peak, /api/records): groeperen over tientallen miljoenen rijen
# trip_delays en kosten daardoor seconden tot tientallen seconden per call.
# Punctualiteits-/trendcijfers veranderen sowieso traag, dus verse data elke
# 30 minuten is ruim vers genoeg -- en voorkomt dat /trends beide cores
# verzadigt zodra iemand de pagina laadt of ververst.
STATS_CACHE_TTL_SECONDS = 1800

_response_cache = {}


def _cached(cache_key, ttl_seconds, compute_fn, achtergrond=False):
    """Simpele in-process TTL-cache voor dure aggregatie-endpoints (/api/stats,
    /api/records) -- voorkomt dat meerdere gelijktijdige bezoekers (of een
    pollende client) dezelfde zware query binnen een paar seconden/minuten
    steeds opnieuw laten uitvoeren. Per gunicorn-worker, niet gedeeld tussen
    workers -- dat hoeft ook niet, het doel is alleen herhaald werk binnen
    één worker te schelen.

    Met achtergrond=True krijgt een bezoeker na het verlopen meteen de vorige
    uitkomst en wordt de nieuwe op de achtergrond berekend; alleen de allereerste
    keer na een herstart wordt er gewacht (de collector warmt dat voor)."""
    now = time.time()
    cached = _response_cache.get(cache_key)
    if cached and now - cached[0] < ttl_seconds:
        return cached[1]
    if cached and achtergrond:
        _ververs_op_achtergrond(cache_key, compute_fn)
        return cached[1]
    value = compute_fn()
    _response_cache[cache_key] = (time.time(), value)
    return value


# Sleutels die nu op de achtergrond opnieuw berekend worden (nooit twee tegelijk).
_bezig = set()
_bezig_lock = threading.Lock()


def _ververs_op_achtergrond(cache_key, compute_fn):
    """Verlopen waarde opnieuw berekenen zonder dat de bezoeker wacht: hij krijgt
    nog de vorige uitkomst, de volgende bezoeker de nieuwe."""
    with _bezig_lock:
        if cache_key in _bezig:
            return
        _bezig.add(cache_key)

    def werk():
        try:
            _response_cache[cache_key] = (time.time(), compute_fn())
        except Exception:
            app.logger.exception("achtergrondberekening %s mislukt", cache_key)
        finally:
            with _bezig_lock:
                _bezig.discard(cache_key)

    threading.Thread(target=werk, daemon=True).start()


TRENDS_REFRESH_HOUR, TRENDS_REFRESH_MINUTE = 3, 30  # servertijd


def _next_daily_boundary(after_ts, hour=TRENDS_REFRESH_HOUR, minute=TRENDS_REFRESH_MINUTE):
    after_dt = datetime.fromtimestamp(after_ts)
    boundary = after_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if boundary <= after_dt:
        boundary += timedelta(days=1)
    return boundary.timestamp()


def _cached_daily(cache_key, compute_fn):
    """Als _cached(), maar in plaats van een vaste TTL-duur blijft het
    resultaat geldig tot de eerstvolgende keer dat de klok
    TRENDS_REFRESH_HOUR:TRENDS_REFRESH_MINUTE slaat -- dus hoogstens één
    herberekening per dag (per gunicorn-worker), ongeacht hoe laat op de dag
    de vorige berekening precies plaatsvond. Voor de zware /trends-data, die
    toch maar eens per nacht hoeft te verversen."""
    now = time.time()
    cached = _response_cache.get(cache_key)
    if cached:
        cached_at, value = cached
        if now < _next_daily_boundary(cached_at):
            return value
    value = compute_fn()
    _response_cache[cache_key] = (now, value)
    return value


# HTTP Basic Auth: staat standaard UIT (handig voor lokaal gebruik). Zet de
# omgevingsvariabele BUS_MONITOR_PASSWORD op de server om dit verplicht te
# maken -- doe dit altijd voordat de app vanaf het internet bereikbaar is.
# Een tweede account (bv. een read-only kijker) kan via BUS_MONITOR_USER2 /
# BUS_MONITOR_PASSWORD2 worden ingesteld.
AUTH_USER = os.environ.get("BUS_MONITOR_USER", "admin")
AUTH_PASSWORD = os.environ.get("BUS_MONITOR_PASSWORD")
AUTH_USER2 = os.environ.get("BUS_MONITOR_USER2")
AUTH_PASSWORD2 = os.environ.get("BUS_MONITOR_PASSWORD2")

# Sessie-secret voor de inlogpagina (zie login()/logout() hieronder). Staat als
# BUS_MONITOR_SECRET_KEY in .env (32 random bytes), zodat ingelogde sessies een
# herstart/redeploy overleven -- de deploy-webhook herstart de service bij elke
# push.
#
# Was tot 14 sep 2026 afgeleid van BUS_MONITOR_PASSWORD. Dat is bewust
# losgekoppeld: met een wachtwoord-afgeleide sleutel is elk sessiecookie een
# offline orakel op dat wachtwoord (het cookie is ondertekend met sha256 ervan,
# dus kraken kan op de machine van de aanvaller, buiten bereik van rate limiting
# of CrowdSec) -- en BUS_MONITOR_PASSWORD is kort. Nu levert een buitgemaakt
# cookie niets meer op dan dat ene cookie.
#
# De oude afleiding blijft als terugval staan voor een .env zonder
# BUS_MONITOR_SECRET_KEY (verse kloon, oude kopie): de app start dan gewoon
# door i.p.v. te vallen over een ontbrekende sleutel.
app.secret_key = os.environ.get("BUS_MONITOR_SECRET_KEY") or hashlib.sha256(
    f"ovreader-session:{AUTH_PASSWORD or 'dev'}".encode()
).hexdigest()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = True
# login() zet session.permanent, en zonder deze regel is dat Flasks standaard
# van 31 dagen -- onnodig lang voor een cookie dat toegang tot de hele app
# geeft. Een week betekent in de praktijk ~1x per week opnieuw inloggen.
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=7)


def _valid_credentials(username, password):
    if not username or not password:
        return False
    if hmac.compare_digest(username, AUTH_USER) and hmac.compare_digest(password, AUTH_PASSWORD):
        return True
    return bool(
        AUTH_USER2 and AUTH_PASSWORD2
        and hmac.compare_digest(username, AUTH_USER2)
        and hmac.compare_digest(password, AUTH_PASSWORD2)
    )


# Foutpagina's in DVZ-huisstijl (huisstijl-idee 28, 26 okt 2026): een gewone bezoeker krijgt templates/fout.html,
# API-aanroepen houden een kort JSON-antwoord. De statuscode blijft gelijk (CrowdSec/bot-detectie kijkt naar 404).
_FOUTEN = {
    404: ("Deze pagina bestaat niet", "Het adres klopt niet, of de pagina is verplaatst."),
    500: ("Er ging iets mis op de server", "Dat ligt niet aan jou. Probeer het over een minuut opnieuw."),
}


def _foutpagina(code):
    if request.path.startswith(("/api/", "/lite/api/")) or "text/html" not in request.headers.get("Accept", ""):
        return jsonify({"error": _FOUTEN[code][0]}), code
    titel, uitleg = _FOUTEN[code]
    return render_template("fout.html", code=code, titel=titel, uitleg=uitleg), code


@app.errorhandler(404)
def _niet_gevonden(_e):
    return _foutpagina(404)


@app.errorhandler(500)
def _serverfout(_e):
    return _foutpagina(500)


OPENBARE_PADEN = {"/liften", "/api/liften"}


def _via_tweestaps():
    """True als nginx de bezoeker al via de tweestapsinlog (dvz-auth) heeft
    doorgelaten: dan zet nginx de kop X-DVZ-2FA (naam van het apparaat). nginx
    overschrijft die kop altijd, dus een bezoeker kan hem niet zelf meesturen;
    alleen verzoeken via de lokale proxy tellen."""
    return bool(request.headers.get("X-DVZ-2FA")) and request.remote_addr in ("127.0.0.1", "::1")


@app.before_request
def require_auth():
    if not AUTH_PASSWORD:
        return None
    # Onbekende paden nooit naar /login sturen: anders krijgt elke scanner die
    # op goed geluk paden probeert (bv. webshell-scans op /fw.php) alsnog een
    # 200'de loginpagina te zien, en missen bot-detectiescenario's (die op 404
    # letten) dit verkeer. request.url_rule staat hier al vast (Flask matcht
    # de route voordat before_request draait), dus onbekende paden kunnen
    # gewoon direct de normale 404-afhandeling in.
    if request.url_rule is None:
        return None
    if request.path == "/login" or request.path.startswith("/static/"):
        return None
    # Liftenoverzicht is openbaar: alleen openbare NS-gegevens.
    if request.path in OPENBARE_PADEN:
        return None
    if session.get("authenticated") or _via_tweestaps():
        return None
    # Basic Auth blijft ook werken (naast de sessie-login hieronder) -- o.a.
    # /api/backup/latest wordt vanaf een andere machine met `curl -u`
    # opgehaald, en dat scriptje moet niet stuk gaan door deze wijziging.
    auth = request.authorization
    if auth is not None and _valid_credentials(auth.username, auth.password):
        return None
    if request.path.startswith("/api/"):
        return Response(
            "Authenticatie vereist", 401, {"WWW-Authenticate": 'Basic realm="Bus Monitor"'}
        )
    return redirect(url_for("login", next=request.full_path))


@app.route("/login", methods=["GET", "POST"])
def login():
    if not AUTH_PASSWORD:
        return redirect(url_for("index"))
    next_url = request.values.get("next") or url_for("index")
    # Open-redirect-guard: alleen relatieve paden toestaan. Backslashes worden
    # eerst genormaliseerd naar '/', want browsers doen dat ook -- zonder dit
    # zou '/\evil.com' langs de '//'-check heen glippen en na normalisatie
    # alsnog als protocol-relatieve URL naar een extern domein uitkomen.
    normalized = next_url.replace("\\", "/")
    if not normalized.startswith("/") or normalized.startswith("//"):
        next_url = url_for("index")
    if _via_tweestaps():
        return redirect(next_url)
    error = None
    if request.method == "POST":
        if _valid_credentials(request.form.get("username", ""), request.form.get("password", "")):
            session.clear()
            session["authenticated"] = True
            session.permanent = True
            return redirect(next_url)
        error = "Onjuiste gebruikersnaam of wachtwoord."
    if error:
        return render_template("login.html", error=error, next=next_url), 401
    return render_template("login.html", error=error, next=next_url)


@app.route("/logout")
def logout():
    session.clear()
    if _via_tweestaps():
        # Uitloggen bij de tweestapsinlog gaat via de apparatenpagina van dvz-auth.
        return redirect("/auth/apparaten.html")
    return redirect(url_for("login"))


def route_meta(route_id):
    r = _index.routes.get(route_id, {})
    return {
        "route_id": route_id,
        "short_name": r.get("short_name", "?"),
        "long_name": r.get("long_name", ""),
        "agency_name": r.get("agency_name", "?"),
        "operator": r.get("operator", "Onbekend"),
        # Officiële merkkleur van de lijn (hex zonder '#', zoals in de GTFS-
        # feed) -- los van de vertragingskleur op de kaart, die functioneel
        # blijft (status i.p.v. lijnidentiteit).
        "color": r.get("color") or None,
        "text_color": r.get("text_color") or None,
    }


def stop_meta(stop_id):
    s = _index.stops.get(stop_id, {})
    return {
        "stop_id": stop_id,
        "name": s.get("name", "?"),
        # lat/lon zodat de frontend de halte direct op de kaart kan tonen
        # (bv. een 'halte vervalt'-marker) zonder aparte lookup.
        "lat": s.get("lat"),
        "lon": s.get("lon"),
    }


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/meta")
def api_meta():
    agencies = sorted({r["agency_name"] for r in _index.routes.values()})
    operators = sorted({r.get("operator", "Onbekend") for r in _index.routes.values()})
    routes = [
        {"route_id": rid, **route_meta(rid)}
        for rid in _index.routes
    ]
    return jsonify({
        "agencies": agencies, "operators": operators,
        "routes": routes, "route_count": len(routes),
    })


CANCELLATION_STALE_AFTER_SECONDS = 26 * 3600  # ruim over 24u: uitval komt sporadisch binnen, geen 30s-heartbeat
# fetch_rail_alerts_job() draait elke 2 minuten (zie collector.py); 10
# minuten geeft ruimte voor een paar gemiste cycli (bv. een tijdelijke
# NS-API-hik) voordat dit als stilgevallen wordt gemeld.
RAIL_ALERTS_STALE_AFTER_SECONDS = 600
# fetch_road_situations_job() draait elke 5 minuten; 20 minuten geeft ruimte
# voor een paar gemiste cycli. Publieke, sleutelloze bron (geen
# 'not_configured' zoals bij NS_API_KEY) -- hoort altijd te draaien.
ROAD_SITUATIONS_STALE_AFTER_SECONDS = 1200
# fetch_knmi_warnings_job() draait elke 5 minuten (via de DVZ RSS-bridge, zie
# bridge_weer.py); 90 minuten geeft ruim de tijd voordat 'verouderd' aanslaat.
KNMI_WARNINGS_STALE_AFTER_SECONDS = 5400
# fetch_knmi_weather_job() draait elke 15 minuten; 45 minuten geeft ruimte
# voor een paar gemiste cycli.
KNMI_WEATHER_STALE_AFTER_SECONDS = 2700
# fetch_air_quality_job() draait elke 30 minuten; 90 minuten geeft ruimte
# voor een paar gemiste cycli. Publieke, sleutelloze bron (geen
# 'not_configured'), net als road_situations.
AIR_QUALITY_STALE_AFTER_SECONDS = 5400
LIFTEN_STALE_AFTER_SECONDS = 1800  # liften worden elke 10 min opgehaald


@app.route("/api/health")
def api_health():
    """Laat zien hoe recent de collector nog data heeft binnengekregen, zodat
    een stilgevallen achtergrondverzamelaar (bv. na een OVapi-storing of een
    gecrashte service) opvalt zonder dat je handmatig journalctl hoeft te
    bekijken.

    'trip_delays' zegt alleen iets over vertragingen -- uitval
    (trip_cancellations) wordt in de collector in een eigen, onafhankelijke
    try/except verwerkt en kan dus stilzwijgend stuklopen terwijl
    vertragingen gewoon doorlopen. Daarom een apart component ervoor, met een
    veel ruimer stale-venster: een dag zonder uitval is normaal, geen teken
    dat de verwerking kapot is.

    'rail_alerts' (NS) is nog een aparte bron: rail_alerts zelf krijgt alleen
    nieuwe rijen zolang er een actieve storing is, dus MAX(last_seen) daarop
    zou "geen storingen" en "de job is stukgelopen" niet uit elkaar houden.
    ns_fetch_status (zie collector.py) houdt daarom apart bij wanneer de job
    voor het laatst succesvol/met een fout afrondde, los van of er iets te
    tonen viel. Zonder NS_API_KEY draait die job niet en blijft
    ns_fetch_status leeg -- status 'not_configured', geen storing."""
    now = int(time.time())
    conn = db.get_conn()
    try:
        vp_last = conn.execute("SELECT MAX(fetched_at) AS t FROM vehicle_positions").fetchone()["t"]
        td_last = conn.execute("SELECT MAX(fetched_at) AS t FROM trip_delays").fetchone()["t"]
        rt_status = conn.execute(
            "SELECT last_success_at, last_error_at FROM realtime_fetch_status WHERE id = 1"
        ).fetchone()
        cancel_last = conn.execute("SELECT MAX(last_seen) AS t FROM trip_cancellations").fetchone()["t"]
        ns_status = conn.execute(
            "SELECT last_success_at, last_error_at FROM ns_fetch_status WHERE id = 1"
        ).fetchone()
        road_status = conn.execute(
            "SELECT last_success_at, last_error_at FROM road_fetch_status WHERE id = 1"
        ).fetchone()
        knmi_status = conn.execute(
            "SELECT last_success_at, last_error_at FROM knmi_fetch_status WHERE id = 1"
        ).fetchone()
        knmi_weather_status = conn.execute(
            "SELECT last_success_at, last_error_at FROM knmi_weather_fetch_status WHERE id = 1"
        ).fetchone()
        air_quality_status = conn.execute(
            "SELECT last_success_at, last_error_at FROM air_quality_fetch_status WHERE id = 1"
        ).fetchone()
        liften_last = conn.execute("SELECT MAX(last_seen) AS t FROM liften").fetchone()["t"]
    finally:
        conn.close()

    rt_last = rt_status["last_success_at"] if rt_status else None

    def component(last_fetched_at, stale_after=VEHICLE_FRESHNESS_SECONDS):
        if last_fetched_at is None:
            return {"last_fetched_at": None, "seconds_ago": None, "status": "no_data"}
        seconds_ago = now - last_fetched_at
        status = "ok" if seconds_ago <= stale_after else "stale"
        return {"last_fetched_at": last_fetched_at, "seconds_ago": seconds_ago, "status": status}

    if ns_status is None:
        rail_alerts_component = {"last_fetched_at": None, "seconds_ago": None, "status": "not_configured"}
    else:
        rail_alerts_component = component(ns_status["last_success_at"], stale_after=RAIL_ALERTS_STALE_AFTER_SECONDS)
    road_situations_component = component(
        road_status["last_success_at"] if road_status else None,
        stale_after=ROAD_SITUATIONS_STALE_AFTER_SECONDS,
    )
    if knmi_status is None:
        knmi_warnings_component = {"last_fetched_at": None, "seconds_ago": None, "status": "not_configured"}
    else:
        knmi_warnings_component = component(knmi_status["last_success_at"], stale_after=KNMI_WARNINGS_STALE_AFTER_SECONDS)
    if knmi_weather_status is None:
        knmi_weather_component = {"last_fetched_at": None, "seconds_ago": None, "status": "not_configured"}
    else:
        knmi_weather_component = component(knmi_weather_status["last_success_at"], stale_after=KNMI_WEATHER_STALE_AFTER_SECONDS)
    air_quality_component = component(
        air_quality_status["last_success_at"] if air_quality_status else None,
        stale_after=AIR_QUALITY_STALE_AFTER_SECONDS,
    )

    components = {
        "vehicle_positions": component(vp_last),
        "trip_delays": component(td_last),
        "realtime_fetch": component(rt_last),
        "cancellations": component(cancel_last, stale_after=CANCELLATION_STALE_AFTER_SECONDS),
        "rail_alerts": rail_alerts_component,
        "road_situations": road_situations_component,
        "knmi_warnings": knmi_warnings_component,
        "knmi_weather": knmi_weather_component,
        "air_quality": air_quality_component,
        "liften": component(liften_last, stale_after=LIFTEN_STALE_AFTER_SECONDS),
    }
    # Uitval en NS-spoorstoringen tellen bewust niet mee in de totaalstatus:
    # dat signaal gaat over of de collector-loop voor bus/tram leeft, niet
    # over deze aanvullende, onafhankelijke bronnen.
    # Ook de laatste geslaagde fetch telt mee: 's nachts kan de feed een uur leeg
    # zijn (geen bussen) terwijl de collector gewoon draait (15 okt 2026).
    latest = max((t for t in (vp_last, td_last, rt_last) if t is not None), default=None)
    overall_status = component(latest)["status"] if latest is not None else "no_data"

    return jsonify({
        "now": now,
        "collector_interval_seconds": FETCH_INTERVAL_SECONDS,
        "stale_after_seconds": VEHICLE_FRESHNESS_SECONDS,
        "cancellation_stale_after_seconds": CANCELLATION_STALE_AFTER_SECONDS,
        "rail_alerts_stale_after_seconds": RAIL_ALERTS_STALE_AFTER_SECONDS,
        "status": overall_status,
        "components": components,
        # Welke dienstregelingversie er nu geladen is (uit feed_info.txt, zie
        # build_static_index.py) -- maakt zichtbaar of de nachtelijke herbouw
        # zijn werk doet, i.p.v. dat alleen aan verkeerde data te merken.
        "gtfs_feed": _gtfs_feed_info(),
    })


@app.route("/api/diagnostics/feed")
def api_diagnostics_feed():
    """Vangnet tegen stilzwijgend gemiste uitval, ontstaan na de
    uitval-vergelijking met de provincie van 7 sep 2026 (Transdev-cijfer lag
    structureel lager dan wat de provincie meldde, zonder aanwijsbare oorzaak
    in de eigen matching-logica op dat moment). Twee losse signalen:

    - 'route_index_builds': per maandelijkse build_static_index.py-run het
      aantal gevonden U-OV-lijnen per operator, plus welke route_id's
      bijkwamen/verdwenen t.o.v. de vorige build. Vangt dienstregeling-
      wijzigingen die route_id's laten verschuiven (zie route_id_for() in
      gtfs_rt.py) -- is al twee keer eerder de oorzaak geweest van
      stilvallende matching.
    - 'unresolved_cancellations_daily': per dag, per OVapi realtime_trip_id-
      prefix (landelijke vervoerdercode, bv. 'KEOLIS'/'CXX'), het aantal
      CANCELED-meldingen die niet naar een bekende Utrecht-route herleid
      konden worden. Prefix is GEEN garantie dat het om een Utrecht-rit gaat
      (dezelfde vervoerders rijden ook elders) -- dit is een baseline om een
      plotselinge stijging in te kunnen signaleren, geen directe
      'gemiste Transdev-uitval'-teller."""
    conn = db.get_conn()
    try:
        builds = conn.execute(
            """SELECT built_at, total_routes, keolis_count, transdev_count, transdev_tram_count,
                      unknown_count, routes_added, routes_removed
               FROM route_index_builds ORDER BY built_at DESC LIMIT 12"""
        ).fetchall()
        unresolved = conn.execute(
            """SELECT service_date, prefix, unresolved_count
               FROM unresolved_cancellations_daily
               WHERE service_date >= date('now', '-30 days')
               ORDER BY service_date DESC, prefix"""
        ).fetchall()
    finally:
        conn.close()

    return jsonify({
        "route_index_builds": [
            {
                "built_at": b["built_at"],
                "total_routes": b["total_routes"],
                "keolis_count": b["keolis_count"],
                "transdev_count": b["transdev_count"],
                "transdev_tram_count": b["transdev_tram_count"],
                "unknown_count": b["unknown_count"],
                "routes_added": json.loads(b["routes_added"]),
                "routes_removed": json.loads(b["routes_removed"]),
            }
            for b in builds
        ],
        "unresolved_cancellations_daily": [
            {"service_date": u["service_date"], "prefix": u["prefix"], "unresolved_count": u["unresolved_count"]}
            for u in unresolved
        ],
    })


@app.route("/api/backup/latest")
def api_backup_latest():
    """Nieuwste nachtelijke back-up van de historie-tabellen (zie
    backup_history() in app/collector.py), als download. Valt achter dezelfde
    Basic Auth als de rest van de app -- bedoeld om vanaf een andere machine
    periodiek op te halen (curl/geplande taak), zodat de langetermijndata
    ook verlies van de hele VPS overleeft."""
    backup_dir = db.DB_PATH.parent / "backups"
    backups = sorted(backup_dir.glob("history_*.db.gz")) if backup_dir.exists() else []
    if not backups:
        return jsonify({"error": "Nog geen back-up beschikbaar (draait dagelijks om 04:15)"}), 404
    return send_file(backups[-1], as_attachment=True)


@app.route("/api/vehicles")
def api_vehicles():
    cutoff = int(time.time()) - VEHICLE_FRESHNESS_SECONDS
    conn = db.get_conn()
    try:
        # vehicle_id komt uit vehicle.label (zie gtfs_rt.py) en is bij OVapi
        # niet voor elk voertuig gevuld (~98% wel); val in dat geval terug op
        # trip_id als unieke identiteit per voertuig/rit zodat we niet alle
        # "vehicle_id-loze" bussen op elkaar dedupliceren.
        rows = conn.execute(
            """
            SELECT vp.*, COALESCE(NULLIF(vp.vehicle_id, ''), vp.trip_id) AS ident
            FROM vehicle_positions vp
            JOIN (
                SELECT COALESCE(NULLIF(vehicle_id, ''), trip_id) AS ident, MAX(fetched_at) AS max_fetched
                FROM vehicle_positions
                WHERE fetched_at >= ? AND trip_id IS NOT NULL
                GROUP BY ident
            ) latest ON COALESCE(NULLIF(vp.vehicle_id, ''), vp.trip_id) = latest.ident
                    AND vp.fetched_at = latest.max_fetched
            """,
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()

    # Laatst bekende vertraging per trip erbij zoeken voor kleurcodering op de kaart.
    conn = db.get_conn()
    try:
        # INDEXED BY afgedwongen: zonder ANALYZE-statistieken koos SQLite hier
        # idx_td_trip_id (volledige scan van alle 91M+ rijen in trip_delays,
        # 60+ sec) i.p.v. idx_td_fetched_route_covering, dat via fetched_at
        # direct naar het relevante tijdvenster springt (0,06 sec).
        delay_rows = conn.execute(
            """
            SELECT trip_id, arrival_delay, departure_delay
            FROM trip_delays INDEXED BY idx_td_fetched_route_covering
            WHERE fetched_at >= ?
            GROUP BY trip_id
            HAVING fetched_at = MAX(fetched_at)
            """,
            (cutoff,),
        ).fetchall()
    finally:
        conn.close()
    delay_by_trip = {
        r["trip_id"]: r["arrival_delay"] if r["arrival_delay"] is not None else r["departure_delay"]
        for r in delay_rows
    }

    vehicles = []
    for r in rows:
        if not _index.is_relevant_route(r["route_id"]):
            # Kan voorkomen vlak na het herbouwen van de statische index
            # (build_static_index.py), als de database nog verse rijen van
            # een inmiddels uitgesloten lijn bevat. Verdwijnt vanzelf zodra
            # die rijen buiten het freshness-venster vallen.
            continue
        meta = route_meta(r["route_id"])
        trip_meta = _timetable.trip_meta.get(r["trip_id"], {})
        stop = _timetable.stops.get(r["stop_id"]) if r["stop_id"] else None
        vehicles.append({
            "ident": r["ident"],
            "vehicle_id": r["vehicle_id"],
            "vehicle_type": _bus_types.get(r["vehicle_id"]) if r["vehicle_id"] else None,
            "trip_id": r["trip_id"],
            "route_id": r["route_id"],
            "route_short_name": meta["short_name"],
            "agency_name": meta["agency_name"],
            "operator": meta["operator"],
            "headsign": trip_meta.get("headsign") or None,
            "direction_id": r["direction_id"],
            "current_status": r["current_status"],
            "current_stop_name": stop["name"] if stop else None,
            "lat": r["lat"],
            "lon": r["lon"],
            "bearing": r["bearing"],
            "speed": r["speed"],
            # Vertraging komt bij voorkeur uit de voertuigrij zelf (OVapi's
            # eigen extensie op de voertuigfeed, ~96% gevuld); de koppeling
            # met trip_delays blijft als terugval voor de rest en voor rijen
            # van vóór die uitbreiding.
            "delay_seconds": (
                r["delay_seconds"] if r["delay_seconds"] is not None
                else delay_by_trip.get(r["trip_id"])
            ),
            "fetched_at": r["fetched_at"],
        })
    return jsonify({"vehicles": vehicles, "count": len(vehicles), "as_of": int(time.time())})


@app.route("/api/vehicle-types")
def api_vehicle_types():
    """Volledige voertuignummer -> bustype-lijst (zie app/build_bus_types_index.py),
    voor de autocomplete op /busnummers. Klein genoeg (546 stuks) om in één
    keer te dumpen i.p.v. een zoek-endpoint te bouwen."""
    return jsonify({"vehicle_types": _bus_types})


@app.route("/api/vehicles/history")
def api_vehicle_history():
    """Geschiedenis van ritten voor één voertuignummer (voor /busnummers),
    puur uit vehicle_positions -- de enige tabel waar vehicle_id in staat.
    Werkt alleen binnen het raw-retentievenster (RETENTION_DAYS): zodra
    cleanup_old_data() ruwe rijen oprolt tot dagstatistieken is de
    voertuig-koppeling weg (route_stats_daily bevat geen vehicle_id).

    Groepeert per (trip_id, dag) i.p.v. puur trip_id: dezelfde geplande rit
    (trip_id) herhaalt elke dienstdag, dus zonder de dag-groepering zouden
    meerdere dagen met dezelfde rit tot één rij met een dagenlange
    tijdspanne samensmelten."""
    vehicle_id = (request.args.get("vehicle_id") or "").strip()
    if not vehicle_id:
        return jsonify({"error": "vehicle_id is verplicht"}), 400

    conn = db.get_conn()
    try:
        rows = conn.execute(
            """
            SELECT trip_id, route_id,
                   strftime('%Y-%m-%d', fetched_at, 'unixepoch', 'localtime') AS day,
                   MIN(fetched_at) AS first_seen,
                   MAX(fetched_at) AS last_seen,
                   MAX(headsign) AS headsign
            FROM vehicle_positions
            WHERE vehicle_id = ?
            GROUP BY trip_id, day
            ORDER BY last_seen DESC
            LIMIT 300
            """,
            (vehicle_id,),
        ).fetchall()

        trip_ids = sorted({r["trip_id"] for r in rows if r["trip_id"]})
        delay_by_trip_day = {}
        if trip_ids:
            placeholders = ",".join("?" * len(trip_ids))
            delay_rows = conn.execute(
                f"""
                SELECT trip_id,
                       strftime('%Y-%m-%d', fetched_at, 'unixepoch', 'localtime') AS day,
                       arrival_delay, departure_delay
                FROM trip_delays
                WHERE trip_id IN ({placeholders})
                GROUP BY trip_id, day
                HAVING fetched_at = MAX(fetched_at)
                """,
                trip_ids,
            ).fetchall()
            delay_by_trip_day = {
                (r["trip_id"], r["day"]): r["arrival_delay"] if r["arrival_delay"] is not None else r["departure_delay"]
                for r in delay_rows
            }

        # Laatst bekende locatie (los van de rit-groepering hierboven: puur de
        # meest recente rij met coördinaten, ongeacht welke rit dat was).
        last_pos_row = conn.execute(
            """
            SELECT lat, lon, fetched_at, route_id, trip_id, stop_id, current_status, headsign
            FROM vehicle_positions
            WHERE vehicle_id = ? AND lat IS NOT NULL AND lon IS NOT NULL
            ORDER BY fetched_at DESC
            LIMIT 1
            """,
            (vehicle_id,),
        ).fetchone()
    finally:
        conn.close()

    items = []
    for r in rows:
        # headsign is pas sinds de kolomtoevoeging op het moment zelf
        # opgeslagen (zie app/db.py-migratie) -- voor rijen van vóór die
        # migratie valt dit terug op trip_meta, met dezelfde beperking als
        # eerder (klopt niet meer na een herbouw van de statische index).
        headsign = r["headsign"] or _timetable.trip_meta.get(r["trip_id"], {}).get("headsign") or None
        items.append({
            "trip_id": r["trip_id"],
            "day": r["day"],
            **route_meta(r["route_id"]),
            "headsign": headsign,
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
            "last_delay_seconds": delay_by_trip_day.get((r["trip_id"], r["day"])),
        })

    last_position = None
    if last_pos_row is not None:
        stop = _timetable.stops.get(last_pos_row["stop_id"]) if last_pos_row["stop_id"] else None
        last_position = {
            "lat": last_pos_row["lat"],
            "lon": last_pos_row["lon"],
            "fetched_at": last_pos_row["fetched_at"],
            "seconds_ago": int(time.time()) - last_pos_row["fetched_at"],
            **route_meta(last_pos_row["route_id"]),
            "headsign": last_pos_row["headsign"] or _timetable.trip_meta.get(last_pos_row["trip_id"], {}).get("headsign") or None,
            "current_status": last_pos_row["current_status"],
            "stop_name": stop["name"] if stop else None,
        }

    return jsonify({
        "vehicle_id": vehicle_id,
        "vehicle_type": _bus_types.get(vehicle_id),
        "raw_retention_days": RETENTION_DAYS,
        "count": len(items),
        "items": items,
        "last_position": last_position,
    })


@app.route("/api/alerts")
def api_alerts():
    conn = db.get_conn()
    try:
        # first_seen, niet last_seen: de collector stempelt last_seen elke
        # cyclus voor ALLE actieve meldingen bij (zie collector.py), dus die
        # kolom onderscheidt niets tussen ze en sorteert in de praktijk op
        # insertievolgorde -- daarmee zakken net verschenen meldingen naar
        # onderen in plaats van bovenaan te staan.
        rows = conn.execute(
            "SELECT * FROM alerts WHERE active=1 ORDER BY first_seen DESC"
        ).fetchall()
    finally:
        conn.close()
    alerts = []
    for r in rows:
        route_ids = [rid for rid in (r["route_ids"] or "").split(",") if rid]
        stop_ids = [sid for sid in (r["stop_ids"] or "").split(",") if sid]
        alerts.append({
            "alert_id": r["alert_id"],
            "header": r["header"],
            "description": r["description"],
            "effect": r["effect"],
            "cause": r["cause"],
            "routes": [route_meta(rid) for rid in route_ids],
            "stops": [stop_meta(sid) for sid in stop_ids],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
            "valid_from": r["valid_from"],
            "valid_until": r["valid_until"],
        })
    return jsonify({"alerts": alerts, "count": len(alerts)})


@app.route("/api/rail-alerts")
def api_rail_alerts():
    """Storingen op het spoor (NS) binnen de provincie Utrecht -- aparte
    databron t.o.v. /api/alerts (zie app/ns_rail_alerts.py). Leeg (niet een
    fout) als NS_API_KEY niet is ingesteld: de collector slaat die bron dan
    stilzwijgend over."""
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM rail_alerts WHERE active=1 ORDER BY first_seen DESC"
        ).fetchall()
    finally:
        conn.close()
    alerts = [
        {
            "alert_id": r["alert_id"],
            "disruption_type": r["disruption_type"],
            "type_label": r["type_label"],
            "title": r["title"],
            "description": r["description"],
            "start_time": r["start_time"],
            "end_time": r["end_time"],
            "impact": r["impact"],
            "consequence_level": r["consequence_level"],
            "stations": [s for s in (r["stations"] or "").split(",") if s],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
        }
        for r in rows
    ]
    return jsonify({"alerts": alerts, "count": len(alerts)})


@app.route("/api/road-situations")
def api_road_situations():
    """Actuele wegsituaties (NDW open data -- RWS-snelwegen, provinciale en
    lokale wegen) binnen de provincie Utrecht -- aparte databron t.o.v.
    /api/alerts (zie app/road_situations.py). Publieke, sleutelloze bron (NDW), dus altijd
    actief -- niet afhankelijk van een env var zoals NS_API_KEY.

    Alleen de urgente typen (zie SEVERE_ROAD_TYPES in road_situations.py) en
    nooit ernst "gering" (NEGLIGIBLE_SEVERITY) -- op verzoek. Demonstraties
    (cause-veld, zie DEMONSTRATION_CAUSE) tellen altijd als urgent, ook bij
    ernst "gering" -- NDW tagt demonstraties in de praktijk zelf met severity
    "lowest" terwijl ze wel degelijk tot afsluitingen kunnen leiden, dus de
    gering-uitsluiting zou de demonstratie-uitzondering anders zinloos maken.
    De collector bewaart wel alle situaties -- de rest is vrijwel altijd
    langlopende wegwerkzaamheden/omleidingen die de lijst zouden overspoelen
    zonder iets te zeggen over de actuele situatie."""
    types = tuple(sorted(SEVERE_ROAD_TYPES))
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM road_situations WHERE active=1 "
            f"AND ((record_type IN ({','.join('?' * len(types))}) "
            "AND (severity IS NULL OR severity != ?)) OR cause LIKE '%' || ? || '%') "
            "ORDER BY first_seen DESC",
            types + (NEGLIGIBLE_SEVERITY, DEMONSTRATION_CAUSE),
        ).fetchall()
    finally:
        conn.close()
    situations = [
        {
            "situation_id": r["situation_id"],
            "record_type": r["record_type"],
            "type_label": r["type_label"],
            "comment": r["comment"],
            "cause": r["cause"],
            "severity": r["severity"],
            "start_time": r["start_time"],
            "end_time": r["end_time"],
            "lat": r["lat"],
            "lon": r["lon"],
            "road_number": r["road_number"],
            "road_location": r["road_location"],
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
        }
        for r in rows
    ]
    return jsonify({"situations": situations, "count": len(situations)})


@app.route("/api/weather-warnings")
def api_weather_warnings():
    """Actuele KNMI-weerwaarschuwingen voor provincie Utrecht (sinds 2 okt 2026
    via de DVZ RSS-bridge, zie app/bridge_weer.py). Leeg (niet een fout) als er
    nog niets binnen is."""
    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM knmi_warnings ORDER BY "
            "CASE color WHEN 'RED' THEN 3 WHEN 'ORANGE' THEN 2 WHEN 'YELLOW' THEN 1 ELSE 0 END DESC"
        ).fetchall()
    finally:
        conn.close()
    # is_current wordt hier bij elke request opnieuw bepaald (i.p.v. eenmalig
    # bij de collector-fetch opgeslagen) zodat een waarschuwing die pas om
    # bv. 09:00 morgen ingaat niet als "code geel" wordt getoond zolang het
    # nog niet zover is -- anders zou dat tot 30 minuten (de fetch-cyclus)
    # achterlopen op de klok.
    now = datetime.now(timezone.utc)
    warnings = [
        {
            "phenomenon_id": r["phenomenon_id"],
            "phenomenon_label": r["phenomenon_label"],
            "color": r["color"],
            "color_label": r["color_label"],
            "active_from": r["active_from"],
            "is_current": datetime.fromisoformat(r["active_from"]) <= now,
            "worst_at": r["worst_at"],
            "header": r["header"],
            "description": r["description"],
        }
        for r in rows
    ]
    return jsonify({"warnings": warnings, "count": len(warnings)})


@app.route("/api/weather")
def api_weather():
    """Actuele weerwaarneming (De Bilt, provincie Utrecht) van het KNMI, sinds
    2 okt 2026 via de DVZ RSS-bridge (zie app/bridge_weer.py). Leeg object
    (niet een fout) als er nog geen waarneming binnen is."""
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT * FROM knmi_weather WHERE id = 1").fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"weather": None})
    return jsonify({"weather": {
        "station": row["station"],
        "observed_at": row["observed_at"],
        "temperature": row["temperature"],
        "dew_point": row["dew_point"],
        "humidity": row["humidity"],
        "wind_speed_ms": row["wind_speed_ms"],
        "wind_speed_bft": row["wind_speed_bft"],
        "wind_gust_ms": row["wind_gust_ms"],
        "wind_direction": row["wind_direction"],
        "wind_direction_compass": row["wind_direction_compass"],
        "pressure": row["pressure"],
        "cloud_cover_okta": row["cloud_cover_okta"],
    }})


@app.route("/api/air-quality")
def api_air_quality():
    """Actuele luchtkwaliteit (Utrecht-Griftpark) via het RIVM Luchtmeetnet
    (sinds 2 okt 2026 via de DVZ RSS-bridge, zie app/bridge_weer.py). Leeg
    object (niet een fout) als er nog geen meting binnen is."""
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT * FROM air_quality WHERE id = 1").fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"air_quality": None})
    return jsonify({"air_quality": {
        "station": row["station"],
        "measured_at": row["measured_at"],
        "lki": row["lki"],
        "lki_label": row["lki_label"],
        "lki_color": row["lki_color"],
        "concentrations": json.loads(row["concentrations"]) if row["concentrations"] else {},
    }})


@app.route("/api/stats")
def api_stats():
    """Punctualiteit per operator en per route, over ruwe data (zie
    DELAY_RETENTION_DAYS in app/collector.py) aangevuld met opgerolde
    dagstatistieken voor oudere periodes. Optioneel
    ?range=today/week/2weeks/30d/all om tot een periode te beperken (zonder
    parameter: alle historie, zoals voorheen -- gebruikt door het live-dashboard).

    Zonder ?range= (het live dashboard) blijft dit een rollende TTL van
    STATS_CACHE_TTL_SECONDS. Mét ?range= (alleen gebruikt door /trends) volgt
    dit de dagelijkse ververscyclus van die pagina, zie _cached_daily()."""
    range_key = request.args.get("range")
    if range_key is None:
        return jsonify(_cached(("stats", range_key), STATS_CACHE_TTL_SECONDS, lambda: _compute_stats(range_key),
                               achtergrond=True))
    return jsonify(_cached_daily(("stats", range_key), lambda: _compute_stats(range_key)))


def _compute_stats(range_key):
    since_date = until_date = since_ts = until_ts = None
    if range_key:
        since_date, until_date = _date_bounds_for_range(range_key)
        since_ts, until_ts = _range_to_epoch(since_date, until_date)

    conn = db.get_conn()
    try:
        # Ruwe rijen alleen vanaf de rollup-watermark: alles daarvoor staat al opgeteld in
        # route_stats_daily (collector.rollup_completed_days), maar blijft nog
        # DELAY_RETENTION_DAYS als ruwe rij bestaan. Tot 6 okt 2026 telde dit endpoint beide,
        # dus de laatste ~2 dagen dubbel (~1,8% van de samples), en scande het daarvoor de
        # hele tabel (32 s). De trend-endpoints splitsten al zo (raw_since_ts). Zonder
        # watermark-rij (verse database) alles ruw, zoals voorheen.
        wm_row = conn.execute("SELECT rolled_through_epoch FROM rollup_watermark WHERE id = 1").fetchone()
        raw_vanaf = wm_row["rolled_through_epoch"] if wm_row else 0
        raw_sql = """
            SELECT route_id,
                   COUNT(*) AS sample_count,
                   SUM(CASE WHEN COALESCE(arrival_delay, departure_delay, 0) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS on_time_count,
                   AVG(COALESCE(arrival_delay, departure_delay, 0)) AS avg_delay_seconds,
                   MAX(COALESCE(arrival_delay, departure_delay, 0)) AS max_delay_seconds
            FROM trip_delays INDEXED BY idx_td_fetched_route_covering
            {where}
            GROUP BY route_id
        """
        rolled_sql = """
            SELECT route_id,
                   SUM(sample_count) AS sample_count,
                   SUM(on_time_count) AS on_time_count,
                   AVG(avg_delay_seconds) AS avg_delay_seconds,
                   MAX(max_delay_seconds) AS max_delay_seconds
            FROM route_stats_daily
            {where}
            GROUP BY route_id
        """
        if range_key:
            raw = conn.execute(
                raw_sql.format(where="WHERE fetched_at >= ? AND fetched_at <= ?"),
                (ON_TIME_MIN_DELAY, ON_TIME_MAX_DELAY, max(since_ts, raw_vanaf), until_ts),
            ).fetchall()
            rolled = conn.execute(
                rolled_sql.format(where="WHERE day >= ? AND day <= ?"), (since_date, until_date)
            ).fetchall()
        else:
            raw = conn.execute(
                raw_sql.format(where="WHERE fetched_at >= ?"), (ON_TIME_MIN_DELAY, ON_TIME_MAX_DELAY, raw_vanaf)
            ).fetchall()
            rolled = conn.execute(rolled_sql.format(where="")).fetchall()
    finally:
        conn.close()

    by_route = {}
    for r in list(raw) + list(rolled):
        rid = r["route_id"]
        if not _index.is_bus_route(rid):
            # Historische rijen van lijnen die niet meer in de huidige index
            # zitten (bv. na een scope-wijziging of dienstregelingswijziging).
            continue
        entry = by_route.setdefault(rid, {"sample_count": 0, "on_time_count": 0, "avg_sum": 0.0, "max_delay": 0})
        entry["sample_count"] += r["sample_count"] or 0
        entry["on_time_count"] += r["on_time_count"] or 0
        entry["avg_sum"] += (r["avg_delay_seconds"] or 0) * (r["sample_count"] or 0)
        entry["max_delay"] = max(entry["max_delay"], r["max_delay_seconds"] or 0)

    per_route = []
    per_agency = {}
    for rid, e in by_route.items():
        if e["sample_count"] == 0:
            continue
        meta = route_meta(rid)
        avg_delay = e["avg_sum"] / e["sample_count"]
        on_time_pct = 100.0 * e["on_time_count"] / e["sample_count"]
        per_route.append({
            **meta,
            "sample_count": e["sample_count"],
            "on_time_pct": round(on_time_pct, 1),
            "avg_delay_seconds": round(avg_delay, 1),
            "max_delay_seconds": e["max_delay"],
        })
        agg = per_agency.setdefault(meta["operator"], {"sample_count": 0, "on_time_count": 0, "avg_sum": 0.0})
        agg["sample_count"] += e["sample_count"]
        agg["on_time_count"] += e["on_time_count"]
        agg["avg_sum"] += avg_delay * e["sample_count"]

    operator_stats = []
    for name, a in per_agency.items():
        if a["sample_count"] == 0:
            continue
        operator_stats.append({
            "operator": name,
            "sample_count": a["sample_count"],
            "on_time_pct": round(100.0 * a["on_time_count"] / a["sample_count"], 1),
            "avg_delay_seconds": round(a["avg_sum"] / a["sample_count"], 1),
        })

    per_route.sort(key=lambda x: -x["sample_count"])
    operator_stats.sort(key=lambda x: -x["sample_count"])

    # Alleen de ruwe rijen = alles sinds de laatste dag-rollup, normaal dus
    # vandaag. Het live overzicht zet dit naast "Uitval per operator (vandaag)".
    today_agg = {}
    for r in raw:
        if not _index.is_bus_route(r["route_id"]) or not r["sample_count"]:
            continue
        a = today_agg.setdefault(route_meta(r["route_id"])["operator"], {"n": 0, "op_tijd": 0, "som": 0.0})
        a["n"] += r["sample_count"]
        a["op_tijd"] += r["on_time_count"] or 0
        a["som"] += (r["avg_delay_seconds"] or 0) * r["sample_count"]
    operator_today = sorted(
        ({"operator": name, "sample_count": a["n"], "on_time_pct": round(100.0 * a["op_tijd"] / a["n"], 1),
          "avg_delay_seconds": round(a["som"] / a["n"], 1)} for name, a in today_agg.items()),
        key=lambda x: -x["sample_count"],
    )

    return {
        "on_time_threshold_seconds": ON_TIME_MAX_DELAY,
        "on_time_min_delay_seconds": ON_TIME_MIN_DELAY,
        "range": range_key,
        "since_date": since_date,
        "until_date": until_date,
        "per_operator": operator_stats,
        "per_operator_today": operator_today,
        "per_route": per_route,
    }


RANGE_DAYS = {"today": 1, "week": 7, "2weeks": 14, "30d": 30}
EARLIEST_POSSIBLE_DATE = "2000-01-01"  # ondergrens voor range=all
WEEKDAY_NAMES_NL = ["Maandag", "Dinsdag", "Woensdag", "Donderdag", "Vrijdag", "Zaterdag", "Zondag"]


def _iso_week_key(d):
    """ISO-weeksleutel ('2026-W28') voor een date-object, gedeeld door de
    per-week-per-operator-uitvalcijfers op /uitval."""
    iso_year, iso_week, _ = d.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


@app.route("/uitval")
def uitval_page():
    return render_template("cancellations.html")


@app.route("/trends")
def trends_page():
    return render_template("trends.html")


@app.route("/busnummers")
def busnummers_page():
    return render_template("busnummers.html")


@app.route("/dienstregeling")
def dienstregeling_page():
    return render_template("dienstregeling.html")


@app.route("/api/dienstregeling-wissel")
def api_dienstregeling_wissel():
    """Vergelijking oude/nieuwe dienstregeling per lijn; wordt bij de
    nachtelijke herbouw berekend (zie app/dienstregeling_wissel.py)."""
    data = dienstregeling_wissel.lees()
    if data is None:
        return jsonify({"beschikbaar": False})
    data["beschikbaar"] = True
    return jsonify(data)


@app.route("/liften")
def liften_page():
    return render_template("liften.html", ingelogd=bool(session.get("authenticated")) or _via_tweestaps())


@app.route("/api/liften")
def api_liften():
    """Liften op NS-stations in de provincie Utrecht met hun huidige status,
    hoe vaak en hoe lang ze sinds het begin van de meting buiten werking
    waren, en de wissels van de laatste 14 dagen."""
    nu = int(time.time())
    conn = db.get_conn()
    try:
        liften = conn.execute(
            "SELECT * FROM liften WHERE active=1 ORDER BY station_naam, naam"
        ).fetchall()
        start = conn.execute("SELECT MIN(first_seen) FROM liften").fetchone()[0]
        per_lift = {}
        for w in conn.execute("SELECT lift_id, ts, oude_status, nieuwe_status FROM lift_wissels ORDER BY ts"):
            per_lift.setdefault(w["lift_id"], []).append(w)
        wissels = conn.execute(
            """SELECT w.lift_id, w.ts, w.oude_status, w.nieuwe_status,
                      l.station_naam, l.naam
               FROM lift_wissels w LEFT JOIN liften l ON l.lift_id = w.lift_id
               WHERE w.ts >= ? ORDER BY w.ts DESC LIMIT 500""",
            (nu - 14 * 86400,),
        ).fetchall()
        laatst = conn.execute("SELECT MAX(last_seen) FROM liften").fetchone()[0]
    finally:
        conn.close()
    return jsonify({
        "meting_sinds": start,
        "laatst_opgehaald": laatst,
        "liften": [_lift_met_cijfers(r, per_lift.get(r["lift_id"], []), nu) for r in liften],
        "wissels": [dict(r) for r in wissels],
    })


def _lift_met_cijfers(r, wissels, nu):
    """Loopt de statusperiodes van één lift af. De status bij het begin van
    de meting is de oude_status van de eerste wissel (of de huidige status
    als er nog geen wissel was). Een storing die al liep toen de meting
    begon telt mee, maar de duur daarvan is een ondergrens."""
    status = wissels[0]["oude_status"] if wissels else r["status"]
    van = r["first_seen"]
    gemeten = max(1, nu - van)
    perioden = []  # (begin, eind, status)
    for w in wissels:
        perioden.append((van, w["ts"], status))
        status, van = w["nieuwe_status"], w["ts"]
    perioden.append((van, nu, status))
    storingen = [(b, e) for b, e, st in perioden if st == "buiten_werking"]
    afgerond = [e - b for b, e in storingen if e != nu and b != r["first_seen"]]
    buiten = sum(e - b for b, e in storingen)
    onbekend = sum(e - b for b, e, st in perioden if st == "onbekend")
    return {
        "lift_id": r["lift_id"],
        "station_code": r["station_code"],
        "station": r["station_naam"],
        "naam": r["naam"],
        "lat": r["lat"],
        "lng": r["lng"],
        "status": r["status"],
        "status_sinds": r["status_sinds"],
        "sinds_begin_meting": r["status_sinds"] == r["first_seen"],
        "wissels": len(wissels),
        "storingen": len(storingen),
        "pct_buiten": round(100 * buiten / gemeten, 1),
        "pct_onbekend": round(100 * onbekend / gemeten, 1),
        "buiten_seconden": buiten,
        "langste_storing": max((e - b for b, e in storingen), default=0),
        # Alleen storingen waarvan we begin én eind zagen.
        "gem_storing": round(sum(afgerond) / len(afgerond)) if afgerond else None,
        "gemeten_seconden": gemeten,
    }


def _date_bounds_for_range(range_key):
    """Geeft (since_date, until_date) als ISO-datumstrings voor een range-key
    ('today'/'week'/'2weeks'/'30d'/'all'/'this_month'/'last_month'/
    'month:YYYY-MM'), gedeeld door de uitval- en statistiek-endpoints.

    'this_month'/'last_month'/'month:YYYY-MM' zijn de enige ranges waarbij
    until_date niet per se vandaag is: 'last_month' en een afgesloten
    'month:YYYY-MM' uit het verleden leveren een volledig-in-het-verleden
    periode terug (1e t/m laatste dag van die maand). Callers die today_str
    als variabelenaam gebruikten voor de tweede returnwaarde deden dat omdat
    until_date voorheen altijd vandaag was -- dat klopt sinds deze
    uitbreiding niet meer, dus daar waar de daadwerkelijke datum van vandaag
    nodig is (los van de gekozen range) moet een aparte date.today() gebruikt
    worden."""
    today = date.today()
    today_str = today.isoformat()
    if range_key == "all":
        return EARLIEST_POSSIBLE_DATE, today_str
    if range_key == "this_month":
        return today.replace(day=1).isoformat(), today_str
    if range_key == "last_month":
        last_day_prev_month = today.replace(day=1) - timedelta(days=1)
        first_day_prev_month = last_day_prev_month.replace(day=1)
        return first_day_prev_month.isoformat(), last_day_prev_month.isoformat()
    if range_key and range_key.startswith("month:"):
        # Vrij te kiezen maand uit de maand-dropdown, bv. 'month:2026-07'.
        # last_day = laatste dag van die maand, maar niet voorbij vandaag
        # (een nog lopende of toekomstige maand zou anders een until_date
        # in de toekomst opleveren).
        try:
            year, month = (int(p) for p in range_key[len("month:"):].split("-"))
            first_day = date(year, month, 1)
        except (ValueError, TypeError):
            return today.replace(day=1).isoformat(), today_str
        next_month_first = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        last_day = min(next_month_first - timedelta(days=1), today)
        return first_day.isoformat(), last_day.isoformat()
    days = RANGE_DAYS.get(range_key, 1)
    since_date = (today - timedelta(days=days - 1)).isoformat()
    return since_date, today_str


def _range_to_epoch(since_date, until_date):
    """Zet een (since_date, until_date) ISO-datumrange om in unix-epoch-grenzen
    (lokale tijd, hele dagen) voor het filteren van raw fetched_at-timestamps."""
    since_dt = datetime.combine(date.fromisoformat(since_date), dtime.min)
    until_dt = datetime.combine(date.fromisoformat(until_date), dtime.max)
    return int(since_dt.timestamp()), int(until_dt.timestamp())


def _route_ids_filter(route_id, operator):
    """Bepaalt op welke route_ids een verzoek beperkt moet worden op basis van
    de optionele ?route_id=/?operator=-parameters. None betekent: geen filter
    (alle lijnen in de huidige index)."""
    if route_id:
        return {route_id}
    if operator:
        return {rid for rid, r in _index.routes.items() if r.get("operator") == operator}
    return None


@app.route("/api/stats/trend")
def api_stats_trend():
    """Dagreeks (op-tijd % en gem. vertraging) voor een lijn/operator/alle
    lijnen, over een gekozen periode -- voor de trendgrafiek op /trends."""
    range_key = request.args.get("range", "30d")
    route_id = request.args.get("route_id")
    operator = request.args.get("operator")
    cache_key = ("stats-trend", range_key, route_id, operator)
    return jsonify(_cached_daily(cache_key, lambda: _compute_stats_trend(range_key, route_id, operator)))


def _compute_stats_trend(range_key, route_id, operator):
    since_date, until_date = _date_bounds_for_range(range_key)
    since_ts, until_ts = _range_to_epoch(since_date, until_date)
    route_ids = _route_ids_filter(route_id, operator)

    # route_stats_daily wordt elk uur bijgewerkt tot en met gisteren (zie
    # collector.rollup_completed_days), dus ruwe trip_delays hoeft alleen nog
    # voor vandaag doorzocht te worden -- in plaats van de hele gevraagde
    # periode (tot 30 dagen ruwe data, tientallen miljoenen rijen).
    today_start_ts = int(datetime.combine(date.today(), dtime.min).timestamp())
    raw_since_ts = max(since_ts, today_start_ts)

    conn = db.get_conn()
    try:
        raw = conn.execute(
            """
            SELECT strftime('%Y-%m-%d', fetched_at, 'unixepoch', 'localtime') AS day,
                   route_id,
                   COUNT(*) AS sample_count,
                   SUM(CASE WHEN COALESCE(arrival_delay, departure_delay, 0) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS on_time_count,
                   AVG(COALESCE(arrival_delay, departure_delay, 0)) AS avg_delay_seconds
            FROM trip_delays
            WHERE fetched_at >= ? AND fetched_at <= ?
            GROUP BY day, route_id
            """,
            (ON_TIME_MIN_DELAY, ON_TIME_MAX_DELAY, raw_since_ts, until_ts),
        ).fetchall()
        rolled = conn.execute(
            """
            SELECT day, route_id, sample_count, on_time_count, avg_delay_seconds
            FROM route_stats_daily
            WHERE day >= ? AND day <= ?
            """,
            (since_date, until_date),
        ).fetchall()
    finally:
        conn.close()

    by_day = {}
    for r in list(raw) + list(rolled):
        if not _index.is_bus_route(r["route_id"]):
            continue
        if route_ids is not None and r["route_id"] not in route_ids:
            continue
        entry = by_day.setdefault(r["day"], {"sample_count": 0, "on_time_count": 0, "avg_sum": 0.0})
        entry["sample_count"] += r["sample_count"] or 0
        entry["on_time_count"] += r["on_time_count"] or 0
        entry["avg_sum"] += (r["avg_delay_seconds"] or 0) * (r["sample_count"] or 0)

    daily = []
    for day in sorted(by_day):
        e = by_day[day]
        if e["sample_count"] == 0:
            continue
        daily.append({
            "date": day,
            "sample_count": e["sample_count"],
            "on_time_pct": round(100.0 * e["on_time_count"] / e["sample_count"], 1),
            "avg_delay_seconds": round(e["avg_sum"] / e["sample_count"], 1),
        })

    return {"range": range_key, "since_date": since_date, "until_date": until_date, "daily": daily}


@app.route("/api/stats/peak")
def api_stats_peak():
    """Punctualiteit gesplitst naar spits (07-09 en 16-18) vs. dal, voor een
    lijn/operator/alle lijnen, over een gekozen periode."""
    range_key = request.args.get("range", "30d")
    route_id = request.args.get("route_id")
    operator = request.args.get("operator")
    cache_key = ("stats-peak", range_key, route_id, operator)
    return jsonify(_cached_daily(cache_key, lambda: _compute_stats_peak(range_key, route_id, operator)))


def _compute_stats_peak(range_key, route_id, operator):
    since_date, until_date = _date_bounds_for_range(range_key)
    since_ts, until_ts = _range_to_epoch(since_date, until_date)
    route_ids = _route_ids_filter(route_id, operator)

    # Zelfde redenering als _compute_stats_trend: route_stats_period_daily
    # dekt alles tot en met gisteren, ruwe data hoeft alleen voor vandaag.
    today_start_ts = int(datetime.combine(date.today(), dtime.min).timestamp())
    raw_since_ts = max(since_ts, today_start_ts)

    conn = db.get_conn()
    try:
        raw = conn.execute(
            f"""
            SELECT route_id, {db.period_hour_sql()} AS period,
                   COUNT(*) AS sample_count,
                   SUM(CASE WHEN COALESCE(arrival_delay, departure_delay, 0) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS on_time_count,
                   AVG(COALESCE(arrival_delay, departure_delay, 0)) AS avg_delay_seconds
            FROM trip_delays
            WHERE fetched_at >= ? AND fetched_at <= ?
            GROUP BY route_id, period
            """,
            (ON_TIME_MIN_DELAY, ON_TIME_MAX_DELAY, raw_since_ts, until_ts),
        ).fetchall()
        rolled = conn.execute(
            """
            SELECT route_id, period, sample_count, on_time_count, avg_delay_seconds
            FROM route_stats_period_daily
            WHERE day >= ? AND day <= ?
            """,
            (since_date, until_date),
        ).fetchall()
    finally:
        conn.close()

    by_period = {
        "peak": {"sample_count": 0, "on_time_count": 0, "avg_sum": 0.0},
        "offpeak": {"sample_count": 0, "on_time_count": 0, "avg_sum": 0.0},
    }
    for r in list(raw) + list(rolled):
        if not _index.is_bus_route(r["route_id"]):
            continue
        if route_ids is not None and r["route_id"] not in route_ids:
            continue
        e = by_period[r["period"]]
        e["sample_count"] += r["sample_count"] or 0
        e["on_time_count"] += r["on_time_count"] or 0
        e["avg_sum"] += (r["avg_delay_seconds"] or 0) * (r["sample_count"] or 0)

    periods = []
    for period in ("peak", "offpeak"):
        e = by_period[period]
        if e["sample_count"] == 0:
            periods.append({"period": period, "sample_count": 0, "on_time_pct": None, "avg_delay_seconds": None})
            continue
        periods.append({
            "period": period,
            "sample_count": e["sample_count"],
            "on_time_pct": round(100.0 * e["on_time_count"] / e["sample_count"], 1),
            "avg_delay_seconds": round(e["avg_sum"] / e["sample_count"], 1),
        })

    return {
        "range": range_key, "since_date": since_date, "until_date": until_date,
        "peak_hours": sorted(db.PEAK_HOURS),
        "periods": periods,
    }


@app.route("/api/stats/trips")
def api_stats_trips():
    """Drill-down: individuele ritten met hun hoogst waargenomen vertraging,
    voor een lijn/operator over een gekozen periode. Werkt alleen binnen het
    raw-retentievenster van trip_delays (zie DELAY_RETENTION_DAYS in
    app/collector.py) -- oudere metingen zijn al opgerold tot dagstatistieken
    en per-rit-detail is dan niet meer beschikbaar."""
    range_key = request.args.get("range", "week")
    since_date, until_date = _date_bounds_for_range(range_key)
    since_ts, until_ts = _range_to_epoch(since_date, until_date)
    route_id = request.args.get("route_id")
    operator = request.args.get("operator")
    route_ids = _route_ids_filter(route_id, operator)
    min_delay = int(request.args.get("min_delay_seconds", 300))
    limit = min(int(request.args.get("limit", 100)), 500)
    offset = max(int(request.args.get("offset", 0)), 0)

    conn = db.get_conn()
    try:
        rows = conn.execute(
            """
            SELECT trip_id, route_id,
                   MAX(COALESCE(arrival_delay, departure_delay, 0)) AS max_delay_seconds,
                   MAX(fetched_at) AS last_seen
            FROM trip_delays
            WHERE fetched_at >= ? AND fetched_at <= ?
            GROUP BY trip_id, route_id
            HAVING max_delay_seconds >= ?
            ORDER BY max_delay_seconds DESC
            """,
            (since_ts, until_ts, min_delay),
        ).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        if not _index.is_bus_route(r["route_id"]):
            continue
        if route_ids is not None and r["route_id"] not in route_ids:
            continue
        items.append({
            "trip_id": r["trip_id"],
            **route_meta(r["route_id"]),
            "max_delay_seconds": r["max_delay_seconds"],
            "last_seen": r["last_seen"],
        })

    return jsonify({
        "range": range_key, "since_date": since_date, "until_date": until_date,
        # Dit endpoint leest trip_delays, niet vehicle_positions -- dus de
        # (kortere) vertragingsretentie, niet die van de voertuighistorie.
        "raw_retention_days": DELAY_RETENTION_DAYS,
        "total": len(items),
        "limit": limit, "offset": offset,
        "items": items[offset:offset + limit],
    })


@app.route("/api/records")
def api_records():
    """Curated 'record'-signalering: hoogste uitvalpercentage, netwerkbreed
    en per operator ('ooit'/'deze maand') -- zie app/records.py. Volgt de
    dagelijkse ververscyclus van /trends (zie _cached_daily()) i.p.v. een
    vaste TTL."""
    def compute():
        conn = db.get_conn()
        try:
            result, thresholds = records.find_records(conn, _index)
        finally:
            conn.close()
        return {"min_samples": thresholds, **result}

    data = _cached_daily(("records",), compute)
    return jsonify({"generated_at": int(time.time()), **data})


# Cache-TTL voor de tramanalyse op /trends. Korter dan STATS_CACHE_TTL_SECONDS:
# de `alerts`-tabel is klein (honderden rijen, geen aggregatie over miljoenen
# metingen), dus dit hoeft niet zuinig te zijn -- en een storing die net begon
# wil je binnen een paar minuten terugzien i.p.v. pas na een half uur.
TRAM_CACHE_TTL_SECONDS = 180


@app.route("/api/tram/disruptions")
def api_tram_disruptions():
    """Verstoringen op de U-tram 20/21/22 over een gekozen periode -- hoe vaak,
    op welke dagen/uren, en met welke gemelde oorzaak. Zie
    app/tram_disruptions.py; de tram valt buiten de uitval- en
    punctualiteitscijfers van de rest van /trends omdat de trip-updates-feed er
    geen bruikbare uitval voor levert.

    Twee caches met opzet: de meldingen zelf zijn goedkoop en mogen vaak
    verversen, de punctualiteitsreeks leunt op dezelfde dagelijkse cyclus als de
    andere /trends-grafieken omdat die wél ruwe trip_delays van vandaag leest."""
    range_key = request.args.get("range", "30d")
    overview = _cached(("tram-disruptions", range_key), TRAM_CACHE_TTL_SECONDS,
                       lambda: _compute_tram_disruptions(range_key))
    punctuality = _cached_daily(("tram-punctuality", range_key),
                                lambda: _compute_tram_punctuality(range_key))
    return jsonify({"range": range_key, "generated_at": int(time.time()),
                    "punctuality": punctuality, **overview})


def _compute_tram_disruptions(range_key):
    since_date, until_date = _date_bounds_for_range(range_key)
    _, until_ts = _range_to_epoch(since_date, until_date)

    conn = db.get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM alerts WHERE first_seen <= ? ORDER BY first_seen", (until_ts,)
        ).fetchall()
    finally:
        conn.close()

    tram_rows = [r for r in rows if tram_disruptions.is_tram_alert(r, _index)]
    # range=all rekt since_date op tot EARLIEST_POSSIBLE_DATE (jaar 2000);
    # zonder deze inkorting zou per_day duizenden lege dagen bevatten van
    # vóórdat de collector überhaupt draaide.
    if tram_rows:
        first_day = time.strftime("%Y-%m-%d", time.localtime(tram_rows[0]["first_seen"]))
        since_date = max(since_date, first_day)
    in_range = [r for r in tram_rows if r["first_seen"] >= _epoch_of_date(since_date)]
    return tram_disruptions.build_overview(in_range, since_date, until_date)


def _epoch_of_date(iso_date):
    return int(datetime.combine(date.fromisoformat(iso_date), dtime.min).timestamp())


def _compute_tram_punctuality(range_key):
    """Dagreeks op-tijd%/gem. vertraging voor alleen de tramlijnen. Zelfde
    opbouw als _compute_stats_trend() (dagrollup + ruwe data van vandaag), maar
    met het tegenovergestelde routefilter: hier juist alléén de tram."""
    since_date, until_date = _date_bounds_for_range(range_key)
    since_ts, until_ts = _range_to_epoch(since_date, until_date)
    tram_routes = _index.tram_route_ids()
    if not tram_routes:
        return []

    today_start_ts = int(datetime.combine(date.today(), dtime.min).timestamp())
    raw_since_ts = max(since_ts, today_start_ts)
    placeholders = ",".join("?" * len(tram_routes))
    tram_route_list = sorted(tram_routes)

    conn = db.get_conn()
    try:
        raw = conn.execute(
            f"""
            SELECT strftime('%Y-%m-%d', fetched_at, 'unixepoch', 'localtime') AS day,
                   COUNT(*) AS sample_count,
                   SUM(CASE WHEN COALESCE(arrival_delay, departure_delay, 0) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS on_time_count,
                   AVG(COALESCE(arrival_delay, departure_delay, 0)) AS avg_delay_seconds
            FROM trip_delays
            WHERE fetched_at >= ? AND fetched_at <= ? AND route_id IN ({placeholders})
            GROUP BY day
            """,
            (ON_TIME_MIN_DELAY, ON_TIME_MAX_DELAY, raw_since_ts, until_ts, *tram_route_list),
        ).fetchall()
        rolled = conn.execute(
            f"""
            SELECT day, sample_count, on_time_count, avg_delay_seconds
            FROM route_stats_daily
            WHERE day >= ? AND day <= ? AND route_id IN ({placeholders})
            """,
            (since_date, until_date, *tram_route_list),
        ).fetchall()
    finally:
        conn.close()

    by_day = {}
    for r in list(raw) + list(rolled):
        entry = by_day.setdefault(r["day"], {"sample_count": 0, "on_time_count": 0, "avg_sum": 0.0})
        entry["sample_count"] += r["sample_count"] or 0
        entry["on_time_count"] += r["on_time_count"] or 0
        entry["avg_sum"] += (r["avg_delay_seconds"] or 0) * (r["sample_count"] or 0)

    return [
        {
            "date": day,
            "sample_count": by_day[day]["sample_count"],
            "on_time_pct": round(100.0 * by_day[day]["on_time_count"] / by_day[day]["sample_count"], 1),
            "avg_delay_seconds": round(by_day[day]["avg_sum"] / by_day[day]["sample_count"], 1),
        }
        for day in sorted(by_day) if by_day[day]["sample_count"]
    ]


@app.route("/api/stops")
def api_stops():
    query = request.args.get("q", "")
    return jsonify({"stops": _timetable.search_stops(query)})


@app.route("/api/stops/<stop_id>/departures")
def api_stop_departures(stop_id):
    if stop_id not in _timetable.stops:
        return jsonify({"error": "Onbekende halte"}), 404
    window_minutes = min(int(request.args.get("window_minutes", 90)), 240)
    departures = _timetable.next_departures(stop_id, int(time.time()), window_minutes=window_minutes)
    for d in departures:
        d.update(route_meta(d["route_id"]))
    stop = _timetable.stops[stop_id]
    return jsonify({
        "stop": {"stop_id": stop_id, "name": stop.get("name", ""), "lat": stop.get("lat"), "lon": stop.get("lon")},
        "departures": departures,
        "count": len(departures),
    })


@app.route("/api/routes/<route_id>/shape")
def api_route_shape(route_id):
    """Vereenvoudigd routetraject (lijst van [lat,lon]-lijsten) voor het
    tekenen van de lijn op de kaart. Zonder ?direction_id= worden alle
    bekende richtingen teruggegeven (meestal 2: heen en terug, over elkaar
    getekend); met een geldige ?direction_id=0|1 alleen het traject van die
    kant op, zodat een specifiek voertuig niet per ongeluk mede de terugrit
    laat zien. Leeg als de lijn geen shape_id had in de GTFS-feed of niet
    bestaat."""
    shapes_by_direction = _route_shapes.get(route_id, {})
    direction_id = request.args.get("direction_id")
    if isinstance(shapes_by_direction, list):
        # Oude data/utrecht_shapes.json (vóór de richting-uitsplitsing, zie
        # build_static_index.py) -- voorkomt een crash totdat de statische
        # index opnieuw is gebouwd; valt terug op alle richtingen tonen.
        shapes = shapes_by_direction
    elif direction_id is not None and direction_id in shapes_by_direction:
        shapes = [shapes_by_direction[direction_id]]
    else:
        shapes = list(shapes_by_direction.values())
    return jsonify({"route_id": route_id, "shapes": shapes})


@app.route("/api/trips/<trip_id>/nearby-stops")
def api_trip_nearby_stops(trip_id):
    """Begin- en eindpunt van de rit (voor het kaart-popup), rechtstreeks uit
    de statische dienstregeling (eerste/laatste halte op stop_sequence,
    gevuld door build_static_index.py). Eerder werd dit afgeleid uit live
    trip_delays-posities ('vorige/volgende halte t.o.v. nu'), maar dat bleek
    onbetrouwbaar -- kon zelfs een halte in de tegenovergestelde richting
    tonen (trip_delays-snapshots liepen soms niet netjes op stop_sequence
    op)."""
    meta = _timetable.trip_meta.get(trip_id, {})

    def stop_info(stop_id):
        if not stop_id:
            return None
        return {"stop_id": stop_id, "name": _index.stops.get(stop_id, {}).get("name", stop_id)}

    return jsonify({
        "trip_id": trip_id,
        "first_stop": stop_info(meta.get("first_stop_id")),
        "last_stop": stop_info(meta.get("last_stop_id")),
    })


def _cancellation_totals(since_date, until_date):
    """Compacte uitval-samenvatting (totalen + percentage per operator) over
    een datumrange -- gebruikt voor de vergelijking met de vorige periode in
    /api/cancellations. Zelfde tel-definitie als daar: vervallen ritten vs.
    daadwerkelijk waargenomen gereden ritten, alleen buslijnen."""
    conn = db.get_conn()
    try:
        canceled_rows = conn.execute(
            """SELECT route_id, COUNT(*) AS cnt FROM trip_cancellations
               WHERE service_date >= ? AND service_date <= ? GROUP BY route_id""",
            (since_date, until_date),
        ).fetchall()
        ran_rows = conn.execute(
            """SELECT r.route_id, COUNT(*) AS cnt
               FROM trips_ran_daily r
               WHERE r.service_date >= ? AND r.service_date <= ?
                 AND NOT EXISTS (
                     SELECT 1 FROM trip_cancellations c
                     WHERE c.trip_id = r.trip_id AND c.service_date = r.service_date
                 )
               GROUP BY r.route_id""",
            (since_date, until_date),
        ).fetchall()
    finally:
        conn.close()

    total_canceled = total_ran = 0
    per_operator = defaultdict(lambda: {"canceled": 0, "ran": 0})
    for r in canceled_rows:
        if not _index.is_bus_route(r["route_id"]):
            continue
        total_canceled += r["cnt"]
        per_operator[route_meta(r["route_id"])["operator"]]["canceled"] += r["cnt"]
    for r in ran_rows:
        if not _index.is_bus_route(r["route_id"]):
            continue
        total_ran += r["cnt"]
        per_operator[route_meta(r["route_id"])["operator"]]["ran"] += r["cnt"]

    total = total_canceled + total_ran
    return {
        "since_date": since_date,
        "until_date": until_date,
        "total_canceled": total_canceled,
        "total_ran": total_ran,
        "cancellation_pct": round(100.0 * total_canceled / total, 1) if total else 0.0,
        "per_operator": {
            op: {
                "canceled": a["canceled"], "ran": a["ran"],
                "cancellation_pct": round(100.0 * a["canceled"] / (a["canceled"] + a["ran"]), 1)
                if (a["canceled"] + a["ran"]) else 0.0,
            }
            for op, a in per_operator.items()
        },
    }


@app.route("/api/cancellations")
def api_cancellations():
    """Aantal uitgevallen (CANCELED) ritten over een gekozen periode.

    'Uitvalpercentage' wordt berekend als vervallen / (vervallen + daadwerkelijk
    gereden), waarbij 'gereden' is afgeleid uit de realtime feed (ritten waarvoor
    we minstens één halte-update zagen). Dit is een praktische benadering op
    basis van wat de realtime feeds daadwerkelijk rapporteren, geen exacte
    telling tegen de volledige dienstregeling.

    Optioneel ?up_to_now=1: vervoerders melden een uitgevallen rit soms al
    ruim voordat de geplande vertrektijd is verstreken. Zonder deze vlag telt
    zo'n vooraf aangekondigde uitval voor later vandaag al mee in de teller,
    terwijl 'gereden' vanzelfsprekend alleen ritten bevat die al daadwerkelijk
    zijn waargenomen -- dat scheeft het percentage van de nog lopende dag
    omhoog (uitval hele dag vs. gereden tot nu toe). Met ?up_to_now=1 worden
    vervallen ritten van VANDAAG met een nog niet verstreken start_time
    genegeerd, ongeacht welke ?range= is gekozen; voltooide dagen in de
    periode zijn hoe dan ook al compleet en blijven ongewijzigd."""
    range_key = request.args.get("range", "today")
    up_to_now = request.args.get("up_to_now") in ("1", "true", "yes")
    # Alleen /trends stuurt dit mee: bekende stakingsdagen (zie
    # app/service_events.py) tellen dan niet mee, zodat zo'n eenmalige dag
    # niet blijvend het langjarige gemiddelde en de records vertekent.
    # /uitval laat 'm bewust weg -- daar wil je juist zien wat er die dag
    # daadwerkelijk gebeurde.
    exclude_events = request.args.get("exclude_events") in ("1", "true", "yes")
    excluded = excluded_operator_dates() if exclude_events else set()
    # Bovengrens is niet per se vandaag (bv. 'last_month' is een afgesloten,
    # volledig verleden periode) -- today_str blijft apart nodig voor de
    # up_to_now-vergelijking hieronder, die altijd de daadwerkelijke datum
    # van vandaag bedoelt, ongeacht de gekozen range.
    since_date, until_date = _date_bounds_for_range(range_key)
    today_str = date.today().isoformat()
    now_time_str = datetime.now().strftime("%H:%M:%S")

    conn = db.get_conn()
    try:
        canceled_rows = conn.execute(
            """SELECT service_date, route_id, start_time, COUNT(*) AS cnt
               FROM trip_cancellations WHERE service_date >= ? AND service_date <= ?
               GROUP BY service_date, route_id, start_time""",
            (since_date, until_date),
        ).fetchall()
        ran_rows = conn.execute(
            """SELECT r.service_date, r.route_id, COUNT(*) AS cnt
               FROM trips_ran_daily r
               WHERE r.service_date >= ? AND r.service_date <= ?
                 AND NOT EXISTS (
                     SELECT 1 FROM trip_cancellations c
                     WHERE c.trip_id = r.trip_id AND c.service_date = r.service_date
                 )
               GROUP BY r.service_date, r.route_id""",
            (since_date, until_date),
        ).fetchall()
        schedule_gap_rows = conn.execute(
            """SELECT operator, SUM(scheduled_count) AS scheduled, SUM(seen_count) AS seen
               FROM schedule_gap_daily WHERE service_date >= ? AND service_date <= ?
               GROUP BY operator""",
            (since_date, until_date),
        ).fetchall()
        # De standaardweergave is 'today', en die dag is per definitie nooit
        # afgesloten -- zonder fallback zou het "geen data"-cijfer dus bij elk
        # bezoek aan /uitval onzichtbaar zijn totdat iemand zelf een andere
        # periode kiest. Val daarom terug op de laatst afgesloten dag die
        # schedule_gap_daily al heeft verwerkt, duidelijk gelabeld als zodanig.
        schedule_gap_fallback_date = None
        if not schedule_gap_rows:
            latest_row = conn.execute("SELECT MAX(service_date) AS d FROM schedule_gap_daily").fetchone()
            if latest_row and latest_row["d"]:
                schedule_gap_fallback_date = latest_row["d"]
                schedule_gap_rows = conn.execute(
                    """SELECT operator, SUM(scheduled_count) AS scheduled, SUM(seen_count) AS seen
                       FROM schedule_gap_daily WHERE service_date = ?
                       GROUP BY operator""",
                    (schedule_gap_fallback_date,),
                ).fetchall()
    finally:
        conn.close()

    # Per operator: van de geplande ritten (DRT-lijnen als U-flex uitgesloten,
    # zie schedule_gap_daily in app/db.py) hoeveel er GEEN enkele data hebben
    # opgeleverd -- niet gereden, niet als uitgevallen gezien. Alleen gevuld
    # voor dagen die schedule_gap_daily al heeft verwerkt (afgesloten dagen
    # binnen het dekkingsvenster van de huidige statische calendar); een
    # gekozen periode zonder zulke dagen valt terug op de laatste afgesloten
    # dag (zie schedule_gap_fallback_date hierboven).
    schedule_gap_by_op = {
        r["operator"]: {"scheduled": r["scheduled"], "seen": r["seen"], "no_data": r["scheduled"] - r["seen"]}
        for r in schedule_gap_rows
    }

    daily = {}
    route_canceled = {}
    route_ran = {}
    weekday_canceled = [0] * 7
    weekday_ran = [0] * 7
    hour_canceled = [0] * 24
    # Zelfde tellingen, maar gesplitst per operator (Keolis/Transdev) zodat
    # het uitval-dashboard een verschil tussen de twee concessies kan tonen.
    daily_by_op = defaultdict(lambda: defaultdict(lambda: {"canceled": 0, "ran": 0}))
    weekday_by_op = defaultdict(lambda: {"canceled": [0] * 7, "ran": [0] * 7})
    hour_by_op = defaultdict(lambda: [0] * 24)
    week_by_op = defaultdict(lambda: defaultdict(lambda: {"canceled": 0, "ran": 0}))
    month_by_op = defaultdict(lambda: defaultdict(lambda: {"canceled": 0, "ran": 0}))
    for r in canceled_rows:
        if not _index.is_bus_route(r["route_id"]):
            continue  # historische rij van een lijn die niet meer in de huidige index zit
        if (up_to_now and r["service_date"] == today_str
                and r["start_time"] and r["start_time"] > now_time_str):
            continue  # vooraf aangekondigde uitval voor een vertrektijd die nog moet komen
        operator = route_meta(r["route_id"])["operator"]
        if (r["service_date"], operator) in excluded:
            continue
        d = daily.setdefault(r["service_date"], {"canceled": 0, "ran": 0})
        d["canceled"] += r["cnt"]
        daily_by_op[operator][r["service_date"]]["canceled"] += r["cnt"]
        route_canceled[r["route_id"]] = route_canceled.get(r["route_id"], 0) + r["cnt"]
        service_date = date.fromisoformat(r["service_date"])
        weekday = service_date.weekday()
        weekday_canceled[weekday] += r["cnt"]
        weekday_by_op[operator]["canceled"][weekday] += r["cnt"]
        week_by_op[operator][_iso_week_key(service_date)]["canceled"] += r["cnt"]
        month_by_op[operator][r["service_date"][:7]]["canceled"] += r["cnt"]
        if r["start_time"]:
            try:
                hour = int(r["start_time"].split(":")[0]) % 24
                hour_canceled[hour] += r["cnt"]
                hour_by_op[operator][hour] += r["cnt"]
            except (ValueError, IndexError):
                pass
    for r in ran_rows:
        if not _index.is_bus_route(r["route_id"]):
            continue  # historische rij van een lijn die niet meer in de huidige index zit
        operator = route_meta(r["route_id"])["operator"]
        if (r["service_date"], operator) in excluded:
            continue
        d = daily.setdefault(r["service_date"], {"canceled": 0, "ran": 0})
        d["ran"] += r["cnt"]
        daily_by_op[operator][r["service_date"]]["ran"] += r["cnt"]
        route_ran[r["route_id"]] = route_ran.get(r["route_id"], 0) + r["cnt"]
        service_date = date.fromisoformat(r["service_date"])
        weekday = service_date.weekday()
        weekday_ran[weekday] += r["cnt"]
        weekday_by_op[operator]["ran"][weekday] += r["cnt"]
        week_by_op[operator][_iso_week_key(service_date)]["ran"] += r["cnt"]
        month_by_op[operator][r["service_date"][:7]]["ran"] += r["cnt"]

    daily_list = []
    for d in sorted(daily.keys()):
        c, r = daily[d]["canceled"], daily[d]["ran"]
        total = c + r
        daily_list.append({
            "date": d, "canceled": c, "ran": r,
            "cancellation_pct": round(100.0 * c / total, 1) if total else 0.0,
        })

    total_canceled = sum(d["canceled"] for d in daily.values())
    total_ran = sum(d["ran"] for d in daily.values())
    total = total_canceled + total_ran

    per_route = []
    per_operator_acc = {}
    for rid in set(route_canceled) | set(route_ran):
        c = route_canceled.get(rid, 0)
        r = route_ran.get(rid, 0)
        meta = route_meta(rid)
        # Operator-optelling moet over alle lijnen gaan (ook lijnen zonder
        # uitval die dag), anders wordt het percentage berekend over een
        # instabiele deelverzameling en klopt het niet met het totaal.
        agg = per_operator_acc.setdefault(meta["operator"], {"canceled": 0, "ran": 0})
        agg["canceled"] += c
        agg["ran"] += r
        if c == 0:
            continue  # in de lijnen-tabel alleen lijnen met minstens 1 vervallen rit tonen
        rtotal = c + r
        per_route.append({
            **meta, "canceled": c, "ran": r,
            "cancellation_pct": round(100.0 * c / rtotal, 1) if rtotal else 0.0,
        })
    per_route.sort(key=lambda x: -x["canceled"])

    per_operator = []
    for name, a in per_operator_acc.items():
        atotal = a["canceled"] + a["ran"]
        gap = schedule_gap_by_op.get(name)
        per_operator.append({
            "operator": name, "canceled": a["canceled"], "ran": a["ran"],
            "cancellation_pct": round(100.0 * a["canceled"] / atotal, 1) if atotal else 0.0,
            "scheduled": gap["scheduled"] if gap else None,
            "no_data": gap["no_data"] if gap else None,
            "no_data_pct": round(100.0 * gap["no_data"] / gap["scheduled"], 1) if gap and gap["scheduled"] else None,
        })
    per_operator.sort(key=lambda x: -x["canceled"])

    per_weekday = []
    for i, name in enumerate(WEEKDAY_NAMES_NL):
        c, r = weekday_canceled[i], weekday_ran[i]
        wtotal = c + r
        per_weekday.append({
            "weekday": name, "canceled": c, "ran": r,
            "cancellation_pct": round(100.0 * c / wtotal, 1) if wtotal else 0.0,
        })

    per_hour = [{"hour": h, "canceled": hour_canceled[h]} for h in range(24)]

    operators_present = sorted(
        set(daily_by_op) | set(weekday_by_op) | set(hour_by_op) | set(week_by_op) | set(month_by_op)
    )

    daily_by_operator = {}
    for op in operators_present:
        rows_by_date = daily_by_op[op]
        lst = []
        for d in sorted(rows_by_date.keys()):
            c, r = rows_by_date[d]["canceled"], rows_by_date[d]["ran"]
            total_op = c + r
            lst.append({
                "date": d, "canceled": c, "ran": r,
                "cancellation_pct": round(100.0 * c / total_op, 1) if total_op else 0.0,
            })
        daily_by_operator[op] = lst

    per_weekday_by_operator = {}
    for op in operators_present:
        wk = weekday_by_op[op]
        lst = []
        for i, name in enumerate(WEEKDAY_NAMES_NL):
            c, r = wk["canceled"][i], wk["ran"][i]
            wtotal = c + r
            lst.append({
                "weekday": name, "canceled": c, "ran": r,
                "cancellation_pct": round(100.0 * c / wtotal, 1) if wtotal else 0.0,
            })
        per_weekday_by_operator[op] = lst

    per_hour_by_operator = {
        op: [{"hour": h, "canceled": hour_by_op[op][h]} for h in range(24)]
        for op in operators_present
    }

    per_week_by_operator = {}
    for op in operators_present:
        weeks = week_by_op[op]
        lst = []
        for week_key in sorted(weeks.keys()):
            c, r = weeks[week_key]["canceled"], weeks[week_key]["ran"]
            wtotal = c + r
            iso_year, iso_week = week_key.split("-W")
            week_start = date.fromisocalendar(int(iso_year), int(iso_week), 1).isoformat()
            lst.append({
                "week": week_key, "week_start": week_start,
                "canceled": c, "ran": r,
                "cancellation_pct": round(100.0 * c / wtotal, 1) if wtotal else 0.0,
            })
        per_week_by_operator[op] = lst

    per_month_by_operator = {}
    for op in operators_present:
        months = month_by_op[op]
        lst = []
        for month_key in sorted(months.keys()):
            c, r = months[month_key]["canceled"], months[month_key]["ran"]
            mtotal = c + r
            lst.append({
                "month": month_key,
                "canceled": c, "ran": r,
                "cancellation_pct": round(100.0 * c / mtotal, 1) if mtotal else 0.0,
            })
        per_month_by_operator[op] = lst

    # Vorige periode van gelijke lengte, direct voorafgaand aan de gekozen
    # periode -- voor de delta's op de KPI-tegels. 'all' heeft geen vorige
    # periode. NB: up_to_now wordt hier bewust niet toegepast (de vorige
    # periode ligt volledig in het verleden); bij range=today met up_to_now
    # vergelijk je dus vandaag-tot-nu-toe met heel gisteren -- een lichte
    # scheefheid die we accepteren om het simpel te houden.
    previous = None
    if range_key != "all":
        period_days = (date.fromisoformat(until_date) - date.fromisoformat(since_date)).days
        prev_until = date.fromisoformat(since_date) - timedelta(days=1)
        prev_since = prev_until - timedelta(days=period_days)
        previous = _cancellation_totals(prev_since.isoformat(), prev_until.isoformat())
        if previous["total_canceled"] + previous["total_ran"] == 0:
            # Helemaal geen data in de vorige periode (bv. de collector
            # draaide toen nog niet) -- een delta t.o.v. "0%" zou misleidend
            # zijn, dus dan liever geen delta tonen.
            previous = None

    return jsonify({
        "range": range_key,
        "since_date": since_date,
        "until_date": until_date,
        "up_to_now": up_to_now,
        "exclude_events": exclude_events,
        "events": events_in_range(since_date, until_date),
        "total_canceled": total_canceled,
        "total_ran": total_ran,
        "cancellation_pct": round(100.0 * total_canceled / total, 1) if total else 0.0,
        "schedule_gap_covered": bool(schedule_gap_by_op),
        "schedule_gap_fallback_date": schedule_gap_fallback_date,
        "daily": daily_list,
        "daily_by_operator": daily_by_operator,
        "per_route": per_route,
        "per_operator": per_operator,
        "per_weekday": per_weekday,
        "per_weekday_by_operator": per_weekday_by_operator,
        "per_hour": per_hour,
        "per_hour_by_operator": per_hour_by_operator,
        "per_week_by_operator": per_week_by_operator,
        "per_month_by_operator": per_month_by_operator,
        "previous": previous,
    })


@app.route("/api/cancellations/available-months")
def api_cancellations_available_months():
    """Vroegste maand waarvoor data bestaat, voor de maand-dropdown op
    /uitval. Afgeleid uit trips_ran_daily (niet trip_cancellations): die
    wordt elke dag gevuld zodra de collector draait, ook op dagen zonder een
    enkele uitval, en is dus een betrouwbaardere 'sinds wanneer draait dit'-
    indicator dan een tabel die alleen bij daadwerkelijke uitval een rij
    krijgt."""
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT MIN(service_date) AS earliest FROM trips_ran_daily").fetchone()
    finally:
        conn.close()
    earliest = row["earliest"] if row and row["earliest"] else date.today().isoformat()
    return jsonify({"earliest_date": earliest})


@app.route("/api/cancellations/trips")
def api_cancellation_trips():
    """Drill-down: individuele vervallen ritten, gepagineerd en optioneel
    gefilterd op lijn/operator, voor wie de ruwe data wil inzien.

    ?up_to_now=1: net als /api/cancellations geen vooraf aangekondigde uitval
    van vandaag met een vertrektijd die nog moet komen, zodat de lijst bij de
    tegels erboven past."""
    range_key = request.args.get("range", "today")
    up_to_now = request.args.get("up_to_now") in ("1", "true", "yes")
    today_str = date.today().isoformat()
    now_time_str = datetime.now().strftime("%H:%M:%S")
    since_date, until_date = _date_bounds_for_range(range_key)
    route_id = request.args.get("route_id")
    operator = request.args.get("operator")
    limit = min(int(request.args.get("limit", 100)), 500)
    offset = max(int(request.args.get("offset", 0)), 0)

    route_ids_filter = None
    if operator:
        route_ids_filter = {rid for rid, r in _index.routes.items() if r.get("operator") == operator}

    conn = db.get_conn()
    try:
        rows = conn.execute(
            """SELECT trip_id, service_date, route_id, start_time, first_seen, last_seen
               FROM trip_cancellations
               WHERE service_date >= ? AND service_date <= ?
               ORDER BY service_date DESC, start_time DESC""",
            (since_date, until_date),
        ).fetchall()
    finally:
        conn.close()

    items = []
    for r in rows:
        if not _index.is_bus_route(r["route_id"]):
            continue  # historische rij van een lijn die niet meer in de huidige index zit
        if route_id and r["route_id"] != route_id:
            continue
        if route_ids_filter is not None and r["route_id"] not in route_ids_filter:
            continue
        if (up_to_now and r["service_date"] == today_str
                and r["start_time"] and r["start_time"] > now_time_str):
            continue  # vooraf aangekondigd, vertrektijd moet nog komen
        meta = route_meta(r["route_id"])
        items.append({
            "trip_id": r["trip_id"],
            "service_date": r["service_date"],
            "start_time": r["start_time"],
            **meta,
            "first_seen": r["first_seen"],
            "last_seen": r["last_seen"],
        })

    return jsonify({
        "total": len(items),
        "limit": limit,
        "offset": offset,
        "items": items[offset:offset + limit],
    })


def create_app():
    db.init_db()
    return app


if __name__ == "__main__":
    from .collector import start_scheduler
    create_app()
    start_scheduler()
    # debug/reloader uit: dit is een langlopende dataverzamelaar, geen reload gewenst.
    app.run(host="127.0.0.1", port=5151, debug=False, use_reloader=False)
