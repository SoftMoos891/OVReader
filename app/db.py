"""SQLite opslag voor realtime busdata van de provincie Utrecht."""
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "bus_monitor.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS vehicle_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at INTEGER NOT NULL,
    vehicle_id TEXT,
    trip_id TEXT,
    route_id TEXT,
    lat REAL,
    lon REAL,
    speed REAL,
    bearing REAL,
    delay_seconds INTEGER,
    -- direction_id (0/1, voor de bestemmingsnaam via trip_meta) en
    -- current_status (IN_TRANSIT_TO/STOPPED_AT/INCOMING_AT) -- allebei al
    -- in de feed aanwezig, tot nu toe ongebruikt.
    direction_id INTEGER,
    current_status TEXT,
    -- Halte waar current_status betrekking op heeft (zie gtfs_rt.py) --
    -- voor "Huidige halte: X" in de voertuig-popup.
    stop_id TEXT,
    -- Bestemming, opgeslagen op het moment van de rit zelf i.p.v. achteraf
    -- via trip_id in trip_meta opgezocht -- zie migratie hieronder.
    headsign TEXT
);
CREATE INDEX IF NOT EXISTS idx_vp_fetched_at ON vehicle_positions(fetched_at);
CREATE INDEX IF NOT EXISTS idx_vp_route ON vehicle_positions(route_id);
-- Voor de voertuiggeschiedenis (/api/vehicles/history, "welke ritten heeft
-- voertuig X gedaan"): zonder deze index scant WHERE vehicle_id = ? de hele
-- tabel (zelfde klasse probleem als idx_td_trip_id hieronder bij
-- trip_delays -- op productieschaal duurde zo'n scan >20s).
CREATE INDEX IF NOT EXISTS idx_vp_vehicle_id ON vehicle_positions(vehicle_id, fetched_at);

CREATE TABLE IF NOT EXISTS trip_delays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at INTEGER NOT NULL,
    trip_id TEXT,
    route_id TEXT,
    stop_id TEXT,
    stop_sequence INTEGER,
    arrival_delay INTEGER,
    departure_delay INTEGER
);
-- Samengestelde COVERING indexes (i.p.v. losse enkelvoudige indexen op
-- fetched_at/route_id): de aggregatiequeries in server.py/records.py lezen
-- altijd route_id + arrival_delay + departure_delay samen (per route, met of
-- zonder fetched_at-filter), en de kaart-/haltezoeker-endpoints filteren op
-- trip_id. Zonder deze covering indexes moet SQLite voor elke rij nog een
-- keer de tabel raadplegen voor de niet-geindexeerde kolommen -- bij
-- miljoenen rijen trip_delays was dat het verschil tussen >20s en <2s voor
-- bijvoorbeeld /api/stats.
-- idx_td_route_covering (route_id, arrival_delay, departure_delay) is sinds 6 okt 2026
-- weg: alleen /api/stats zonder periode gebruikte hem (hele tabel per lijn), en dat
-- endpoint leest nu alleen ruwe rijen vanaf de rollup-watermark via de fetched_at-index.
-- Elke nieuwe rij kwam in die index op een willekeurige plek, wat het grootste deel van
-- het schrijfvolume van de collector veroorzaakte (~250 GB/dag). Zie _migrate().
CREATE INDEX IF NOT EXISTS idx_td_fetched_route_covering ON trip_delays(fetched_at, route_id, arrival_delay, departure_delay);
CREATE INDEX IF NOT EXISTS idx_td_trip_id ON trip_delays(trip_id, fetched_at);

CREATE TABLE IF NOT EXISTS alerts (
    alert_id TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    route_ids TEXT,
    header TEXT,
    description TEXT,
    effect TEXT,
    active INTEGER DEFAULT 1,
    -- Officiële geldigheidsperiode uit het GTFS-RT alert zelf
    -- (active_period.start/end), los van first_seen/last_seen die alleen
    -- zeggen wanneer WIJ de melding voor het eerst/laatst zagen. Kan in de
    -- toekomst liggen (nog te beginnen werkzaamheden) of ruimer zijn dan de
    -- periode waarin de melding actief=1 stond.
    valid_from INTEGER,
    valid_until INTEGER,
    -- GTFS-RT Alert.cause (bv. ACCIDENT/POLICE_ACTIVITY/MEDICAL_EMERGENCY) --
    -- betrouwbaarder signaal voor de ernstig-badge dan tekst-keywords, als
    -- de vervoerder het veld daadwerkelijk vult (vaak UNKNOWN_CAUSE).
    cause TEXT,
    -- Halte-ID's uit informed_entity die geen route/trip hebben (bv. een
    -- melding die alleen een halte noemt, "halte vervalt i.v.m.
    -- brandweer") -- zonder dit veld is nergens te zien welke halte het
    -- betreft als route_ids leeg is. Komma-gescheiden, zelfde vorm als
    -- route_ids.
    stop_ids TEXT
);

CREATE TABLE IF NOT EXISTS rail_alerts (
    alert_id TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    disruption_type TEXT,
    type_label TEXT,
    title TEXT,
    description TEXT,
    start_time TEXT,
    end_time TEXT,
    impact INTEGER,
    stations TEXT,
    active INTEGER DEFAULT 1,
    -- Gestructureerd ernst/gevolg-veld uit de NS-respons (bv. 'LESS_TRAINS'),
    -- naast het al gebruikte impact-getal.
    consequence_level TEXT
);

-- Los van rail_alerts zelf: die tabel krijgt alleen nieuwe/bijgewerkte rijen
-- zolang er ook daadwerkelijk een actieve NS-storing in Utrecht is, dus
-- "geen storingen al dagen" en "de NS-fetch-job is stukgelopen" zijn dan
-- niet van elkaar te onderscheiden via MAX(last_seen). Deze tabel houdt
-- apart bij wanneer de job voor het laatst succesvol resp. met een fout
-- afrondde, ongeacht of er iets te tonen was.
CREATE TABLE IF NOT EXISTS ns_fetch_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_success_at INTEGER,
    last_error_at INTEGER,
    last_error TEXT
);

-- Zelfde idee voor de bus/tram-realtimefeed (15 okt 2026): 's nachts kan de
-- feed een uur lang geen enkele rit bevatten (geen bussen), waardoor
-- MAX(fetched_at) van vehicle_positions/trip_delays veroudert terwijl de
-- collector gewoon elke 30 s ophaalt. Deze rij zegt of het ophalen zelf lukte.
CREATE TABLE IF NOT EXISTS realtime_fetch_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_success_at INTEGER,
    last_error_at INTEGER,
    last_error TEXT
);

-- Actuele wegsituaties (NDW open data -- RWS-snelwegen, provinciale en
-- lokale wegen) binnen de provincie Utrecht -- via de DVZ RSS-bridge, zie app/bridge_wegen.py.
-- Zelfde active-boekhouding als rail_alerts.
CREATE TABLE IF NOT EXISTS road_situations (
    situation_id TEXT PRIMARY KEY,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    record_type TEXT,
    type_label TEXT,
    comment TEXT,
    -- DATEX II sit:cause/sit:causeDescription -- vaak specifieker dan
    -- comment (bv. "Demonstratie", "Wegwerkzaamheden", "Door grenscontrole")
    -- en regelmatig gevuld terwijl comment leeg is.
    cause TEXT,
    severity TEXT,
    start_time TEXT,
    end_time TEXT,
    active INTEGER DEFAULT 1,
    -- Representatief punt (eerste coordinaat binnen Utrecht) voor een
    -- kaartlink -- zonder dit veld was nergens te zien WAAR een wegsituatie
    -- zich voordoet (de feed zelf gebruikt AlertC-locatiecodes, geen
    -- leesbare weg-/plaatsnaam).
    lat REAL,
    lon REAL,
    -- Wegnummer (bv. "A27") en plaatsaanduiding (bv. "Everdingen - A2"),
    -- opgezocht via de AlertC-code in de VILD-tabel (zie
    -- app/build_vild_index.py). Leeg als die tabel niet gebouwd is of de
    -- situatie geen bruikbare code heeft.
    road_number TEXT,
    road_location TEXT
);

-- Zelfde reden als ns_fetch_status hierboven: road_situations krijgt alleen
-- rijen zolang er daadwerkelijk iets relevants is, dus apart bijhouden
-- wanneer de job voor het laatst succesvol/met een fout afrondde.
CREATE TABLE IF NOT EXISTS road_fetch_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_success_at INTEGER,
    last_error_at INTEGER,
    last_error TEXT
);

-- Weerwaarschuwingen (KNMI) voor provincie Utrecht -- via de DVZ RSS-bridge, zie app/bridge_weer.py.
-- In tegenstelling tot rail_alerts/road_situations geen active-boekhouding
-- met eigen id's: dit is een compacte huidige-status-snapshot (max 7 rijen,
-- één per fenomeen), die de collector bij elke fetch volledig vervangt
-- (DELETE + INSERT) i.p.v. bij te houden wat er ooit is langsgekomen.
CREATE TABLE IF NOT EXISTS knmi_warnings (
    phenomenon_id TEXT PRIMARY KEY,
    phenomenon_label TEXT,
    color TEXT,
    color_label TEXT,
    active_from TEXT,
    worst_at TEXT,
    header TEXT,
    description TEXT,
    -- Of het fenomeen bij de vorige fetch al actief was (active_from <= now
    -- op dat moment) -- bewaard zodat de collector een 0->1-overgang kan
    -- signaleren (waarschuwing is inmiddels ingegaan) voor een aparte
    -- "is begonnen"-RSS-melding, zie fetch_knmi_warnings_job().
    is_current INTEGER,
    -- JSON: de lichtere kleur die eerder begint dan de ergste (of leeg), zie knmi_warnings.uitklappen().
    eerder TEXT,
    last_updated INTEGER
);

CREATE TABLE IF NOT EXISTS knmi_fetch_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_success_at INTEGER,
    last_error_at INTEGER,
    last_error TEXT
);

-- Actueel weer (De Bilt) -- via de DVZ RSS-bridge, zie app/bridge_weer.py. Zelfde opzet als
-- knmi_warnings: één rij, volledig vervangen bij elke fetch, geen log.
CREATE TABLE IF NOT EXISTS knmi_weather (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    station TEXT,
    observed_at TEXT,
    temperature REAL,
    dew_point REAL,
    humidity REAL,
    wind_speed_ms REAL,
    wind_speed_bft INTEGER,
    wind_gust_ms REAL,
    wind_direction REAL,
    wind_direction_compass TEXT,
    pressure REAL,
    cloud_cover_okta REAL,
    last_updated INTEGER
);

CREATE TABLE IF NOT EXISTS knmi_weather_fetch_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_success_at INTEGER,
    last_error_at INTEGER,
    last_error TEXT
);

-- Actuele luchtkwaliteit (Utrecht-Griftpark, RIVM Luchtmeetnet) -- zie
-- de DVZ RSS-bridge (app/bridge_weer.py). Zelfde opzet als knmi_weather: één rij, volledig
-- vervangen bij elke fetch, geen log. concentrations is een JSON-blob
-- (variabele set stoffen per station, alleen voor weergave, niet bevraagd).
CREATE TABLE IF NOT EXISTS air_quality (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    station TEXT,
    measured_at TEXT,
    lki REAL,
    lki_label TEXT,
    lki_color TEXT,
    concentrations TEXT,
    last_updated INTEGER
);

CREATE TABLE IF NOT EXISTS air_quality_fetch_status (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_success_at INTEGER,
    last_error_at INTEGER,
    last_error TEXT
);

-- Permanente geschiedenis van RSS-meldingen (/lite/rss.xml): items worden
-- hier één keer geschreven door de collector zodra een gebeurtenis zich
-- voordoet (uitval boven de signaleringsgrens, een nieuwe NS-storing) en
-- blijven daarna staan, ook als de situatie weer normaal is -- de feed is
-- bewust GEEN weerspiegeling van de actuele live-status, maar een log van
-- wat er is gebeurd. guid is de PRIMARY KEY, dus INSERT OR IGNORE zorgt
-- vanzelf dat eenzelfde gebeurtenis (bv. dezelfde vervoerder+dag, of
-- dezelfde NS alert_id) maar één keer wordt vastgelegd.
CREATE TABLE IF NOT EXISTS rss_feed_items (
    guid TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    pub_date INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    -- Gezet zodra de onderliggende situatie weer normaal is (uitval weer
    -- onder de grens, NS-storing/U-OV-melding niet meer actief) -- de titel
    -- krijgt dan " (voorbij)" erachter, zodat een lezer van de feed/
    -- geschiedenispagina meteen ziet dat het achterhaald is. guid/pub_date
    -- blijven ongewijzigd (geen nieuwe melding, geen re-notify).
    resolved_at INTEGER,
    -- Optioneel: RSS <category> voor meldingen met een eigen ernst-kleur
    -- (op dit moment alleen knmi_warning: 'geel'/'oranje'/'rood'), zodat een
    -- RSS-lezer die kan tonen zonder de titel te moeten parsen. NULL voor
    -- soorten zonder zo'n kleur (uitval, spoorstoringen, wegsituaties).
    category TEXT
);
CREATE INDEX IF NOT EXISTS idx_rss_items_pubdate ON rss_feed_items(pub_date);

CREATE TABLE IF NOT EXISTS route_stats_daily (
    day TEXT NOT NULL,
    route_id TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    on_time_count INTEGER NOT NULL,
    avg_delay_seconds REAL NOT NULL,
    max_delay_seconds INTEGER NOT NULL,
    PRIMARY KEY (day, route_id)
);

CREATE TABLE IF NOT EXISTS route_stats_period_daily (
    day TEXT NOT NULL,
    route_id TEXT NOT NULL,
    period TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    on_time_count INTEGER NOT NULL,
    avg_delay_seconds REAL NOT NULL,
    max_delay_seconds INTEGER NOT NULL,
    PRIMARY KEY (day, route_id, period)
);

CREATE TABLE IF NOT EXISTS trip_cancellations (
    trip_id TEXT NOT NULL,
    service_date TEXT NOT NULL,
    route_id TEXT,
    start_time TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (trip_id, service_date)
);
CREATE INDEX IF NOT EXISTS idx_cancel_date ON trip_cancellations(service_date);
CREATE INDEX IF NOT EXISTS idx_cancel_route ON trip_cancellations(route_id);

-- Individueel overgeslagen tussenhaltes (GTFS-RT stop_time_update met
-- schedule_relationship SKIPPED) -- los van trip_cancellations, die alleen
-- volledig geannuleerde ritten bijhoudt.
--
-- WORDT NIET MEER GEVULD. De enige weergave hiervan ("Vaak overgeslagen
-- haltes" op /uitval) is verwijderd, waarna de collector deze tabel alleen
-- nog maar zat te vullen zonder lezer -- op verzoek gestopt (zie
-- collect_once() in app/collector.py). De tabel blijft staan zodat de al
-- verzamelde historie niet verloren gaat; die valt vanzelf weg via de
-- retentie in cleanup_old_data(). Weghalen kan pas als die historie
-- definitief niet meer nodig is.
CREATE TABLE IF NOT EXISTS skipped_stops (
    trip_id TEXT NOT NULL,
    service_date TEXT NOT NULL,
    route_id TEXT,
    stop_id TEXT NOT NULL,
    stop_sequence INTEGER,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (trip_id, service_date, stop_id)
);
CREATE INDEX IF NOT EXISTS idx_skipped_date ON skipped_stops(service_date);
CREATE INDEX IF NOT EXISTS idx_skipped_stop ON skipped_stops(stop_id);

CREATE TABLE IF NOT EXISTS trips_ran_daily (
    service_date TEXT NOT NULL,
    trip_id TEXT NOT NULL,
    route_id TEXT,
    PRIMARY KEY (service_date, trip_id)
);
CREATE INDEX IF NOT EXISTS idx_ran_date ON trips_ran_daily(service_date);

-- Onthoudt tot welk tijdstip (unix-epoch, exclusief) volledig afgesloten
-- lokale dagen al zijn opgeteld in route_stats_daily/route_stats_period_daily.
-- Losstaand van RETENTION_DAYS, zodat /trends niet elke keer de volledige
-- ruwe trip_delays-tabel hoeft te scannen om dagen te kunnen tonen die nog
-- niet buiten de retentie zijn gevallen.
CREATE TABLE IF NOT EXISTS rollup_watermark (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    rolled_through_epoch INTEGER NOT NULL DEFAULT 0
);

-- Eén rij per maandelijkse build_static_index.py-run: hoeveel U-OV-lijnen er
-- toen gevonden werden (per operator) en welke route_id's t.o.v. de vorige
-- build zijn bijgekomen/verdwenen. Losstaand vangnet tegen het probleem dat
-- een dienstregelingwijziging trip/route-id's laat verschuiven waardoor
-- cancellations stil onopgelost blijven (zie realtime_trip_meta_for() in
-- gtfs_rt.py) -- ontstaan na de uitval-vergelijking met de provincie van
-- 7 sep 2026, die liet zien dat het Transdev-uitvalcijfer structureel lager
-- lag dan wat de provincie meldde.
CREATE TABLE IF NOT EXISTS route_index_builds (
    built_at INTEGER PRIMARY KEY,
    total_routes INTEGER NOT NULL,
    keolis_count INTEGER NOT NULL,
    transdev_count INTEGER NOT NULL,
    transdev_tram_count INTEGER NOT NULL,
    unknown_count INTEGER NOT NULL,
    routes_added TEXT NOT NULL,
    routes_removed TEXT NOT NULL
);

-- Per collector-cyclus bijgewerkte dagteller: CANCELED-meldingen in de
-- ruwe trip-updates feed die niet naar een bekende Utrecht-route herleid
-- konden worden, gegroepeerd op het prefix van hun OVapi realtime_trip_id
-- ("KEOLIS"/"CXX"/overig). Prefix is een landelijke vervoerdercode, dus dit
-- is GEEN directe "gemiste Transdev-uitval"-teller (de meeste van deze
-- meldingen horen bij ritten buiten de provincie Utrecht) -- wel een
-- baseline om een plotselinge stijging (bv. door een dienstregelingwijziging
-- die onze statische index veroudert) aan af te kunnen zien.
CREATE TABLE IF NOT EXISTS unresolved_cancellations_daily (
    service_date TEXT NOT NULL,
    prefix TEXT NOT NULL,
    unresolved_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (service_date, prefix)
);

-- Eén rij per (afgesloten dag, operator): hoeveel ritten er volgens de
-- statische dienstregeling die dag gepland stonden (scheduled_count) tegenover
-- hoeveel daarvan ook daadwerkelijk ergens in trips_ran_daily/
-- trip_cancellations zijn beland (seen_count). Het verschil is een rit
-- waarover de realtime feed HELEMAAL niets heeft gemeld -- niet gereden,
-- niet als CANCELED gezien -- en die dus in geen van beide tabellen
-- voorkomt. Losstaand van unresolved_cancellations_daily (dat vangt alleen
-- CANCELED-meldingen die niet aan een route te koppelen waren; dit hier
-- vangt ritten die de feed nooit heeft benoemd). U-flex-lijnen (vraag-
-- afhankelijk vervoer) zijn uitgesloten: hun statische trip_id's zijn
-- honderden theoretische boekingsslots per dag, geen vaste dienstregeling,
-- en zouden scheduled_count kunstmatig opblazen (zie rollup_schedule_gap()
-- in app/collector.py). Gevuld vanaf 8 sep 2026, de vroegste dag die de
-- huidige statische calendar (voorwaarts kijkend vanaf de laatste
-- build_static_index.py-run) nog dekt -- oudere dagen kunnen met de huidige
-- statische index niet met terugwerkende kracht berekend worden en blijven
-- daarom afwezig in deze tabel i.p.v. op 0 gezet.
CREATE TABLE IF NOT EXISTS schedule_gap_daily (
    service_date TEXT NOT NULL,
    operator TEXT NOT NULL,
    scheduled_count INTEGER NOT NULL,
    seen_count INTEGER NOT NULL,
    PRIMARY KEY (service_date, operator)
);
CREATE INDEX IF NOT EXISTS idx_schedule_gap_date ON schedule_gap_daily(service_date);

-- Liften op NS-stations in de provincie Utrecht (zie ns_liften.py). NS geeft
-- alleen de huidige status; status_sinds en lift_wissels houden we zelf bij.
CREATE TABLE IF NOT EXISTS liften (
    lift_id TEXT PRIMARY KEY,
    station_code TEXT,
    station_naam TEXT,
    naam TEXT,
    lat REAL,
    lng REAL,
    status TEXT,
    status_sinds INTEGER,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS lift_wissels (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lift_id TEXT NOT NULL,
    ts INTEGER NOT NULL,
    oude_status TEXT,
    nieuwe_status TEXT
);
CREATE INDEX IF NOT EXISTS idx_lift_wissels_ts ON lift_wissels(ts);
CREATE INDEX IF NOT EXISTS idx_lift_wissels_lift ON lift_wissels(lift_id, ts);
-- Stakingsdagen die de collector zelf uit de U-OV-meldingen haalt (zie
-- app/staking.py); app/service_events.py voegt ze bij de handmatige lijst.
CREATE TABLE IF NOT EXISTS staking_dagen (
    date TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    description TEXT,
    alert_id TEXT,
    found_at INTEGER NOT NULL
);
"""


def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    # In WAL-modus veilig (de database raakt nooit beschadigd); alleen bij stroomuitval kan
    # de laatste commit verloren gaan. Scheelt een fsync per commit (6 okt 2026).
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    return conn


# Spitsuren (lokale tijd) voor de piek/dal-analyse: 07:00-08:59 en 16:00-17:59.
PEAK_HOURS = {7, 8, 16, 17}


def period_hour_sql(fetched_at_expr="fetched_at"):
    """SQL-CASE-expressie die 'peak'/'offpeak' teruggeeft o.b.v. het lokale uur
    van fetched_at (unix-epoch seconden), consistent met PEAK_HOURS."""
    hours = ",".join(str(h) for h in sorted(PEAK_HOURS))
    return (
        f"CASE WHEN CAST(strftime('%H', {fetched_at_expr}, 'unixepoch', 'localtime') AS INTEGER) "
        f"IN ({hours}) THEN 'peak' ELSE 'offpeak' END"
    )


def _migrate(conn):
    """Voegt kolommen toe die in een eerdere versie van het schema ontbraken,
    zonder bestaande data te verliezen."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(trip_cancellations)")}
    if "start_time" not in cols:
        conn.execute("ALTER TABLE trip_cancellations ADD COLUMN start_time TEXT")

    vp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(vehicle_positions)")}
    if "direction_id" not in vp_cols:
        conn.execute("ALTER TABLE vehicle_positions ADD COLUMN direction_id INTEGER")
    if "current_status" not in vp_cols:
        conn.execute("ALTER TABLE vehicle_positions ADD COLUMN current_status TEXT")
    if "stop_id" not in vp_cols:
        conn.execute("ALTER TABLE vehicle_positions ADD COLUMN stop_id TEXT")
    if "headsign" not in vp_cols:
        # Opgeslagen op het moment van de rit zelf (net als route_id hierboven),
        # i.p.v. achteraf opgezocht in trip_meta -- anders klopt de richting
        # niet meer zodra de statische index na de rit is herbouwd en het
        # trip_id inmiddels niet meer voorkomt (zie /api/vehicles/history).
        conn.execute("ALTER TABLE vehicle_positions ADD COLUMN headsign TEXT")

    alert_cols = {r["name"] for r in conn.execute("PRAGMA table_info(alerts)")}
    if "valid_from" not in alert_cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN valid_from INTEGER")
    if "valid_until" not in alert_cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN valid_until INTEGER")
    if "cause" not in alert_cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN cause TEXT")
    if "stop_ids" not in alert_cols:
        conn.execute("ALTER TABLE alerts ADD COLUMN stop_ids TEXT")

    rss_item_cols = {r["name"] for r in conn.execute("PRAGMA table_info(rss_feed_items)")}
    if "resolved_at" not in rss_item_cols:
        conn.execute("ALTER TABLE rss_feed_items ADD COLUMN resolved_at INTEGER")
    if "category" not in rss_item_cols:
        conn.execute("ALTER TABLE rss_feed_items ADD COLUMN category TEXT")

    knmi_warning_cols = {r["name"] for r in conn.execute("PRAGMA table_info(knmi_warnings)")}
    if "is_current" not in knmi_warning_cols:
        conn.execute("ALTER TABLE knmi_warnings ADD COLUMN is_current INTEGER")
    if "eerder" not in knmi_warning_cols:
        conn.execute("ALTER TABLE knmi_warnings ADD COLUMN eerder TEXT")

    rail_alert_cols = {r["name"] for r in conn.execute("PRAGMA table_info(rail_alerts)")}
    if "consequence_level" not in rail_alert_cols:
        conn.execute("ALTER TABLE rail_alerts ADD COLUMN consequence_level TEXT")

    road_situation_cols = {r["name"] for r in conn.execute("PRAGMA table_info(road_situations)")}
    if "lat" not in road_situation_cols:
        conn.execute("ALTER TABLE road_situations ADD COLUMN lat REAL")
    if "lon" not in road_situation_cols:
        conn.execute("ALTER TABLE road_situations ADD COLUMN lon REAL")
    if "road_number" not in road_situation_cols:
        conn.execute("ALTER TABLE road_situations ADD COLUMN road_number TEXT")
    if "road_location" not in road_situation_cols:
        conn.execute("ALTER TABLE road_situations ADD COLUMN road_location TEXT")
    if "cause" not in road_situation_cols:
        conn.execute("ALTER TABLE road_situations ADD COLUMN cause TEXT")

    # Vervangen door de covering indexes hierboven (idx_td_route_covering /
    # idx_td_fetched_route_covering dekken elke query die deze twee ook
    # konden bedienen, en dan zonder de extra tabel-lookup per rij) -- op een
    # bestaande database blijven de oude indexen anders als dode gewicht
    # meegesleept bij elke INSERT/DELETE op trip_delays.
    conn.execute("DROP INDEX IF EXISTS idx_td_fetched_at")
    conn.execute("DROP INDEX IF EXISTS idx_td_route")
    # idx_td_route_covering (zie SCHEMA) is overbodig geworden. Weggooien houdt de
    # schrijflock vast zolang SQLite de ~1 GB aan indexpagina's vrijgeeft, dus alleen
    # 's nachts (02:00-05:00): dan valt het op de nachtelijke herbouw-herstart (~03:15),
    # als er geen bussen rijden. Overdag blijft hij nog even staan (niemand gebruikt hem).
    if _nachtvenster():
        conn.execute("DROP INDEX IF EXISTS idx_td_route_covering")


def _nachtvenster():
    return 2 <= time.localtime().tm_hour < 5


def init_db():
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = get_conn()
    # De web- en collector-service roepen init_db() allebei aan bij opstart.
    # Schema-DDL (CREATE INDEX) houdt een schrijflock vast voor de hele duur
    # van de index-build -- op een grote trip_delays-tabel kan dat ruim boven
    # de standaard busy-timeout van get_conn() (30s) duren, waardoor de
    # service die als tweede start met "database is locked" crasht i.p.v. te
    # wachten tot de eerste klaar is. Alleen voor deze eenmalige
    # opstart-migratie een veel ruimere marge; request-handling connecties
    # (get_conn() elders) houden hun kortere timeout.
    conn.execute("PRAGMA busy_timeout = 120000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    init_db()
    print(f"Database geinitialiseerd op {DB_PATH}")
