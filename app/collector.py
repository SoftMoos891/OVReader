"""Achtergrondtaak die periodiek de realtime feeds ophaalt en in SQLite opslaat."""
import datetime as dt
import json
import os
import re
import time
import traceback

import requests
from apscheduler.schedulers.background import BackgroundScheduler

from . import db, tram_disruptions, uov_bericht
from .gtfs_rt import (
    UtrechtIndex, fetch_vehicle_positions, fetch_trip_updates_feed,
    parse_trip_delays, parse_cancellations, fetch_alerts, DRT_SHORT_NAMES,
    count_unresolved_cancellations_by_prefix,
)
from .knmi_warnings import format_active_from
# Sinds 2 okt 2026 via de DVZ RSS-bridge i.p.v. zelf bij KNMI/Luchtmeetnet, zie bridge_weer.py.
from .bridge_weer import fetch_air_quality, fetch_de_bilt_weather, fetch_utrecht_warnings
from .ns_rail_alerts import fetch_utrecht_rail_alerts
from .ns_liften import fetch_utrecht_liften
from .staking import staking_dagen_uit_meldingen
# Sinds 2 okt 2026 maakt de DVZ RSS-bridge de wegsituaties (zie bridge_wegen.py); de
# regels (welke situaties een melding geven) staan nog steeds in road_situations.py.
from .bridge_wegen import fetch_utrecht_road_situations
from .road_situations import (
    NEGLIGIBLE_SEVERITY,
    RSS_ROAD_TYPES,
    is_demonstration,
    road_where,
)

# OVapi laat per adres hooguit ongeveer één ronde per twee minuten door; bij 30, 60 en 70 s
# kreeg elke tweede ronde 429 Too Many Requests.
FETCH_INTERVAL_SECONDS = 120
# Na een (her)start wacht de eerste OVapi-ronde zo lang (2 okt 2026). Eerst haalde
# de nieuwe collector meteen alles op, vlak na de laatste ronde van de oude, en
# een halve minuut later de eerste vaste ronde: OVapi gaf dan 429 Too Many Requests
# (vandaag 5 keer bij herstarts). Iets langer dan één ronde = gegarandeerd ruimte.
COLLECT_STARTUP_DELAY_SECONDS = FETCH_INTERVAL_SECONDS + 5
# Hoe lang vehicle_positions als RUWE rijen bewaard blijft (zie
# cleanup_old_data()). Bepaalt hoever /busnummers terug kan kijken: zodra
# deze rijen weg zijn, is niet meer te herleiden welk voertuig welke rit
# reed (de rolluptabellen bevatten geen vehicle_id).
#
# Deze tabel is veel kleiner dan trip_delays hieronder -- ~215 rijen per
# ophaalcyclus tegenover ~5.800, dus ruim een factor 25 -- en is daarom
# bewust NIET verlaagd toen de vertragingsretentie omlaag ging.
RETENTION_DAYS = 7
# Hoe lang trip_delays als RUWE (per-halte/per-fetch) rijen bewaard blijft.
# Apart van RETENTION_DAYS hierboven, want dit is verreweg de duurste tabel:
# ~5.800 rijen per collectorronde (FETCH_INTERVAL_SECONDS).
#
# Was gelijk aan RETENTION_DAYS (7 dagen, ~117 mln rijen). Verlaagd naar 2
# omdat vrijwel niets die diepte nodig heeft: de trend- en piekgrafieken
# lezen ruwe data uitsluitend voor VANDAAG en halen al het oudere uit
# route_stats_daily/route_stats_period_daily, en de live-weergaven kijken
# hooguit 20 minuten terug (LIVE_DELAY_FRESHNESS_SECONDS in timetable.py)
# of VEHICLE_FRESHNESS_SECONDS (server.py). Kost:
# individuele-rit-drilldown (/api/stats/trips) werkt alleen nog binnen dit
# kortere venster.
#
# Verlagen is veilig: cleanup_old_data() gaat nooit voorbij de
# rollup_watermark, dus nog niet opgetelde data blijft hoe dan ook staan.
DELAY_RETENTION_DAYS = 2
# In tegenstelling tot trip_delays hierboven is dit GEEN dure tabel: hoogstens
# 1 rij per rit per dag (geen per-halte/per-fetch-detail), dus jaren aan
# geschiedenis kost nauwelijks schijfruimte. Ruim gezet zodat uitvaltrends
# over meerdere jaren zichtbaar blijven i.p.v. na ruim een jaar te verdwijnen.
CANCELLATION_HISTORY_RETENTION_DAYS = 1825  # 5 jaar
# "Op tijd" (Dienstregeling): zelfde definitie als in server.py -- tussen 2 min
# te vroeg en 3 min te laat. Buiten die band telt een rit niet meer als op tijd.
ON_TIME_MIN_DELAY = -120
ON_TIME_MAX_DELAY = 180
# Vanaf welk uitvalpercentage (van vandaag, per vervoerder) een permanente
# RSS-melding wordt vastgelegd (zie check_cancellation_alerts_job()).
CANCELLATION_ALERT_THRESHOLD_PCT = 5.0
# Zoveel ritten (gereden + uitgevallen) moeten er vandaag minstens zijn: net na middernacht is één
# uitgevallen rit al meer dan 5%, en daarmee was de ene melding van die dag verbruikt.
CANCELLATION_ALERT_MIN_TRIPS = 100

# Zelfde ernst-detectie als severeAlertLabel() in templates/index.html en
# lite.html (JS) -- hier geport naar Python zodat de RSS-feed ook zonder
# browser kan bepalen welke U-OV-meldingen (bus/tram) "ernstig" zijn.
# Bewust in sync houden met de JS-versie als die wijzigt.
#
# "stremming" is hier bewust geen keyword (meer): de description van KV15-
# afkomstige meldingen (via OVapi) bevat standaard "Oorzaak : Stremming
# Effect : Omleiding Maatregelen : ..." bij ELKE aangekondigde halte-
# verplaatsing, ook routinematige, dagen van tevoren geplande -- niet
# alleen bij echte actuele incidenten. Met cause daarbij op OTHER_CAUSE
# (niet ACCIDENT e.d.) is dat woord dus geen betrouwbaar ernst-signaal.
#
# "defect" (dekt "defecte tram"/"defect voertuig") wél: een technische
# storing aan het voertuig zelf is altijd een actueel incident, in
# tegenstelling tot "stremming" komt dit woord niet standaard in geplande
# halte-aankondigingen voor.
SEVERE_ALERT_KEYWORDS = [
    "verstoring", "storing", "brand", "hulpdiensten", "politie",
    "ongeval", "aanrijding", "ambulance", "gewonde", "calamiteit", "defect",
]
SEVERE_ALERT_CAUSES = {"ACCIDENT", "POLICE_ACTIVITY", "MEDICAL_EMERGENCY", "DEMONSTRATION", "STRIKE"}

# Alleen in de KOP (header), niet in de beschrijving: daar staat bij KV15-meldingen
# standaard "Oorzaak : Stremming", ook bij routinematige halteverplaatsingen. In de
# kop zelf is "i.v.m. een stremming rijden er geen trams" wel een actueel incident.
# Zelfde patroon als SEVERE_HEADER_PATTERN in static/js/severity.js.
SEVERE_HEADER_PATTERN = r"stremming|gestremd|rijden (?:er )?(?:tot nader order )?geen (?:trams|bussen)|geen tramverkeer"
_SEVERE_HEADER_RE = re.compile(rf"(?<![^\W\d_])(?:{SEVERE_HEADER_PATTERN})(?![^\W\d_])", re.I)

# Zie de gelijknamige constante in static/js/severity.js voor de onderbouwing;
# tests/test_severity_sync.py bewaakt dat de twee hetzelfde blijven.
SEVERE_ALERT_MIN_STOPS = 6

# Extra dienst (GTFS-RT effect ADDITIONAL_SERVICE) die MEER DAN 40 haltes raakt, telt
# altijd als urgent, ook zonder trefwoord of ernstige oorzaak (Danny, 6 okt 2026, n.a.v.
# "Houdt rekening met vertraging of uitval vanwege werkzaamheden Utrecht Centrum":
# MAINTENANCE, 338 haltes). De oude blanket-regel (elke ADDITIONAL_SERVICE urgent) was te
# breed -- meestal is het een routine "halte vervalt" -- maar bij deze omvang is het een
# stadsbrede verstoring. Zulke meldingen gaan als category 'kritiek' de RSS-feed in, zodat
# de DVZ Reader ze ook als kritiek (knipperende kaart + push) behandelt.
# Zelfde getal als EXTRA_DIENST_KRITIEK_MIN_STOPS in static/js/severity.js.
EXTRA_DIENST_KRITIEK_MIN_STOPS = 41


def _bevat_trefwoord(text, kw):
    """Trefwoord aan het begin of het eind van een woord ("brandweer",
    "verkeersongeval"), niet ergens middenin ("Rembrandtlaan" gaf op 29 sep
    2026 een valse "Brand"-melding). Zelfde regel als bevatTrefwoord() in
    static/js/severity.js. In de regex betekent [^\\W\\d_] "een letter"."""
    kw = re.escape(kw)
    return re.search(rf"(?<![^\W\d_]){kw}|{kw}(?![^\W\d_])", text) is not None


def _is_extra_dienst_kritiek(effect, stop_count, valid_from=None, now=None):
    """Extra dienst met meer dan 40 haltes (zie EXTRA_DIENST_KRITIEK_MIN_STOPS).
    Een nog te beginnen melding telt (net als hieronder) niet."""
    if valid_from and now and valid_from > now:
        return False
    return effect == "ADDITIONAL_SERVICE" and stop_count >= EXTRA_DIENST_KRITIEK_MIN_STOPS


def _is_severe_alert(header, description, cause, valid_from=None, now=None,
                     stop_count=0, route_count=0, effect=None):
    """Nog te beginnen meldingen (valid_from ligt in de toekomst) tellen niet
    als ernstig/urgent, ook niet bij een woord als "stremming" in de tekst --
    dat is dan een aankondiging van gepland werk, geen actuele situatie.

    Naast het trefwoord telt ook de OMVANG: een melding die maar een paar
    haltes raakt is geen urgente situatie, ook al staat het woord "ongeval"
    erin. Een melding op lijnniveau (route_count > 0) is altijd groot genoeg.
    Zelfde regel als severeAlertIsLargeEnough() in static/js/severity.js."""
    if valid_from and now and valid_from > now:
        return False
    if _is_extra_dienst_kritiek(effect, stop_count):
        return True
    if not route_count and stop_count < SEVERE_ALERT_MIN_STOPS:
        return False
    text = f"{header or ''} {description or ''}".lower()
    if any(_bevat_trefwoord(text, kw) for kw in SEVERE_ALERT_KEYWORDS):
        return True
    if _SEVERE_HEADER_RE.search(header or ""):
        return True
    return cause in SEVERE_ALERT_CAUSES

_index = None


def _now():
    return int(time.time())


def _mark_rss_item_resolved(conn, guid, now):
    """Zet resolved_at op een rss_feed_items-rij zodra de onderliggende
    situatie weer normaal is, en hangt ' (voorbij)' achter de titel -- geen
    nieuwe melding (guid/pub_date blijven ongewijzigd, dus geen re-notify),
    alleen het bestaande bericht bijgewerkt. Werkt alleen op nog-onopgeloste
    rijen (idempotent: een tweede keer oproepen voor dezelfde guid doet niks
    meer) en is een no-op als er geen rij met deze guid bestaat (bv. omdat de
    onderliggende melding nooit als ernstig genoeg werd gelogd).

    Geldt NIET voor wegsituaties (kind='road_situation') -- die worden
    verwijderd i.p.v. gemarkeerd, zie _remove_resolved_rss_item()."""
    conn.execute(
        """UPDATE rss_feed_items SET title = title || ' (voorbij)', resolved_at = :now
           WHERE guid = :guid AND resolved_at IS NULL""",
        {"guid": guid, "now": now},
    )


# Een melding die één ophaalronde ontbreekt is niet voorbij; pas na tien minuten.
VOORBIJ_NA_SECONDEN = 600


def _markeer_voorbij(conn, kind, tabel, now):
    """Pas "(voorbij)" als de melding tien minuten uit de bron weg is, of al over haar eindtijd heen."""
    eind = "OR (a.valid_until IS NOT NULL AND a.valid_until <= :now)" if tabel == "alerts" else ""
    voor = "bus-alert-" if tabel == "alerts" else "rail-alert-"
    for r in conn.execute(
        f"""SELECT r.guid FROM {tabel} a JOIN rss_feed_items r ON r.guid = '{voor}' || a.alert_id
            WHERE r.kind = :kind AND r.resolved_at IS NULL AND a.active = 0
              AND (a.last_seen <= :grens {eind})""",
        {"kind": kind, "now": now, "grens": now - VOORBIJ_NA_SECONDEN},
    ).fetchall():
        _mark_rss_item_resolved(conn, r["guid"], now)


def _heropen_rss_item(conn, guid):
    """De melding staat weer in de bron: "(voorbij)" eraf, guid en pub_date blijven."""
    conn.execute(
        """UPDATE rss_feed_items SET title = substr(title, 1, length(title) - 10), resolved_at = NULL
           WHERE guid = ? AND resolved_at IS NOT NULL AND title LIKE '% (voorbij)'""", (guid,))


def _remove_resolved_rss_item(conn, guid):
    """Verwijdert een rss_feed_items-rij zodra de onderliggende situatie
    voorbij is -- i.p.v. 'm te markeren met _mark_rss_item_resolved().
    Alleen voor wegsituaties: die zijn typisch kortdurend (een file,
    ongeval) en op verzoek moet de RSS-feed ze niet als "(voorbij)" blijven
    tonen zoals de andere meldingssoorten (NS/uitval/bus) wel doen."""
    conn.execute("DELETE FROM rss_feed_items WHERE guid = :guid", {"guid": guid})


def collect_once():
    global _index
    if _index is None:
        _index = UtrechtIndex()

    fetched_at = _now()
    conn = db.get_conn()
    try:
        try:
            positions = fetch_vehicle_positions(_index)
            conn.executemany(
                """INSERT INTO vehicle_positions
                   (fetched_at, vehicle_id, trip_id, route_id, lat, lon, speed, bearing,
                    direction_id, current_status, stop_id, headsign, delay_seconds)
                   VALUES (:fetched_at, :vehicle_id, :trip_id, :route_id, :lat, :lon, :speed, :bearing,
                           :direction_id, :current_status, :stop_id, :headsign, :delay_seconds)""",
                [{**p, "fetched_at": fetched_at} for p in positions],
            )
        except Exception:
            print("[collector] fout bij ophalen vehicle positions:")
            traceback.print_exc()

        trip_updates_feed = None
        trip_updates_ext = {}
        realtime_fout = None
        try:
            trip_updates_feed, trip_updates_ext = fetch_trip_updates_feed()
        except Exception as e:
            realtime_fout = f"trip-updates feed: {e}"
            print("[collector] fout bij ophalen trip-updates feed:")
            traceback.print_exc()

        try:
            delays = parse_trip_delays(trip_updates_feed, _index, trip_updates_ext) if trip_updates_feed is not None else []
            conn.executemany(
                """INSERT INTO trip_delays
                   (fetched_at, trip_id, route_id, stop_id, stop_sequence, arrival_delay, departure_delay)
                   VALUES (:fetched_at, :trip_id, :route_id, :stop_id, :stop_sequence, :arrival_delay, :departure_delay)""",
                [{**d, "fetched_at": fetched_at} for d in delays],
            )
            today = time.strftime("%Y-%m-%d", time.localtime(fetched_at))
            conn.executemany(
                "INSERT OR IGNORE INTO trips_ran_daily (service_date, trip_id, route_id) VALUES (?, ?, ?)",
                {(today, d["trip_id"], d["route_id"]) for d in delays},
            )
        except Exception as e:
            realtime_fout = realtime_fout or f"trip updates verwerken: {e}"
            print("[collector] fout bij verwerken trip updates:")
            traceback.print_exc()

        # Lukte het ophalen en verwerken van de trip-updates, dan is de realtime-
        # verzameling in orde, ook als de feed (midden in de nacht) leeg was.
        try:
            if realtime_fout is None:
                conn.execute(
                    """INSERT INTO realtime_fetch_status (id, last_success_at) VALUES (1, :now)
                       ON CONFLICT(id) DO UPDATE SET last_success_at=:now""",
                    {"now": fetched_at},
                )
            else:
                conn.execute(
                    """INSERT INTO realtime_fetch_status (id, last_error_at, last_error) VALUES (1, :now, :err)
                       ON CONFLICT(id) DO UPDATE SET last_error_at=:now, last_error=:err""",
                    {"now": fetched_at, "err": realtime_fout[:500]},
                )
        except Exception:
            print("[collector] fout bij bijwerken realtime_fetch_status:")
            traceback.print_exc()

        try:
            cancellations = parse_cancellations(trip_updates_feed, _index, trip_updates_ext) if trip_updates_feed is not None else []
            for c in cancellations:
                service_date = c["service_date"] or time.strftime("%Y-%m-%d", time.localtime(fetched_at))
                conn.execute(
                    """INSERT INTO trip_cancellations (trip_id, service_date, route_id, start_time, first_seen, last_seen)
                       VALUES (:trip_id, :service_date, :route_id, :start_time, :now, :now)
                       ON CONFLICT(trip_id, service_date) DO UPDATE SET
                           last_seen=:now,
                           start_time=COALESCE(trip_cancellations.start_time, :start_time)""",
                    {
                        "trip_id": c["trip_id"],
                        "service_date": service_date,
                        "route_id": c["route_id"],
                        "start_time": c["start_time"],
                        "now": fetched_at,
                    },
                )
        except Exception:
            print("[collector] fout bij ophalen cancellations:")
            traceback.print_exc()

        try:
            if trip_updates_feed is not None:
                today = time.strftime("%Y-%m-%d", time.localtime(fetched_at))
                unresolved_counts = count_unresolved_cancellations_by_prefix(
                    trip_updates_feed, _index, trip_updates_ext
                )
                for prefix, cnt in unresolved_counts.items():
                    conn.execute(
                        """INSERT INTO unresolved_cancellations_daily (service_date, prefix, unresolved_count)
                           VALUES (:day, :prefix, :cnt)
                           ON CONFLICT(service_date, prefix) DO UPDATE SET
                               unresolved_count = unresolved_count + :cnt""",
                        {"day": today, "prefix": prefix, "cnt": cnt},
                    )
        except Exception:
            print("[collector] fout bij tellen onopgeloste cancellations:")
            traceback.print_exc()

        # Overgeslagen haltes (GTFS-RT SKIPPED) werden hier verzameld in
        # skipped_stops, voor het paneel "Vaak overgeslagen haltes" op
        # /uitval. Dat paneel is verwijderd omdat het in de praktijk niets
        # opleverde, waarna deze tabel elke 30 seconden bleef aangroeien
        # zonder dat iets 'm nog las -- op verzoek gestopt.
        #
        # De tabel zelf blijft bestaan (zie app/db.py) en houdt de al
        # verzamelde historie vast; die valt vanzelf weg via de retentie in
        # cleanup_old_data(). Terugzetten betekent: dit blok herstellen en
        # parse_skipped_stops() weer toevoegen aan app/gtfs_rt.py.

        try:
            alerts = fetch_alerts(_index)
            seen_ids = [a["alert_id"] for a in alerts]
            for a in alerts:
                conn.execute(
                    """INSERT INTO alerts
                       (alert_id, first_seen, last_seen, route_ids, stop_ids, header, description,
                        effect, cause, valid_from, valid_until, active)
                       VALUES (:alert_id, :now, :now, :route_ids, :stop_ids, :header, :description,
                               :effect, :cause, :valid_from, :valid_until, 1)
                       ON CONFLICT(alert_id) DO UPDATE SET
                           last_seen=:now, route_ids=:route_ids, stop_ids=:stop_ids, header=:header,
                           description=:description, effect=:effect, cause=:cause,
                           valid_from=:valid_from, valid_until=:valid_until, active=1""",
                    {
                        "alert_id": a["alert_id"],
                        "now": fetched_at,
                        "route_ids": ",".join(a["route_ids"]),
                        "stop_ids": ",".join(a["stop_ids"]),
                        "header": a["header"],
                        "description": a["description"],
                        "effect": a["effect"],
                        "cause": a["cause"],
                        "valid_from": a["valid_from"],
                        "valid_until": a["valid_until"],
                    },
                )
                # Permanente RSS-melding voor ernstige U-OV-meldingen (bus/tram),
                # zelfde log-i.p.v.-live-status-redenering als bij de NS- en
                # uitval-meldingen: eenmalig vastgelegd bij eerste constatering
                # (INSERT OR IGNORE op alert_id), blijft staan ook nadat de
                # melding zelf weer inactief wordt.
                # Gepland werk (tram_disruptions.is_planned, met de echte first_seen) alleen op de dag
                # zelf, vanaf het begin (uov_bericht.gepland_vandaag); aankondigingen niet.
                eerst = conn.execute("SELECT first_seen FROM alerts WHERE alert_id=?", (a["alert_id"],)).fetchone()
                gepland = tram_disruptions.is_planned({**a, "first_seen": eerst[0] if eerst else fetched_at})
                if (_is_severe_alert(a["header"], a["description"], a["cause"], a["valid_from"], fetched_at,
                                     len(a["stop_ids"]), len(a["route_ids"]), a["effect"])
                        and (not gepland or uov_bericht.gepland_vandaag(a, fetched_at))):
                    header, body = a["header"], a["description"]
                    tram = tram_disruptions.is_tram_alert(
                        {**a, "route_ids": ",".join(a["route_ids"]), "stop_ids": ",".join(a["stop_ids"])}, _index)
                    if tram:
                        header, body = tram_disruptions.mark_tram(header, body)
                    kern, description = uov_bericht.titel_en_tekst(a, _index.stops, header, body, tram, fetched_at, gepland)
                    title = f"Melding U-OV: {kern or 'zie details'}"
                    description = (description + " Klik hier voor meer data.").strip()
                    # Gepland werk is nooit kritiek (21 nov 2026: werkzaamheden aan de tram met effect
                    # ADDITIONAL_SERVICE en 527 haltes knipperden rood in de reader).
                    kritiek = not gepland and _is_extra_dienst_kritiek(a["effect"], len(a["stop_ids"]), a["valid_from"], fetched_at)
                    conn.execute(
                        """INSERT OR IGNORE INTO rss_feed_items
                           (guid, kind, title, description, pub_date, created_at, category)
                           VALUES (:guid, 'bus_alert', :title, :description, :now, :now, :category)""",
                        {
                            "guid": f"bus-alert-{a['alert_id']}",
                            "title": title,
                            "description": description,
                            "now": fetched_at,
                            "category": "kritiek" if kritiek else None,
                        },
                    )
                    _heropen_rss_item(conn, f"bus-alert-{a['alert_id']}")
            if seen_ids:
                placeholders = ",".join("?" * len(seen_ids))
                newly_inactive = conn.execute(
                    f"SELECT alert_id FROM alerts WHERE active=1 AND alert_id NOT IN ({placeholders})",
                    seen_ids,
                ).fetchall()
                conn.execute(
                    f"UPDATE alerts SET active=0 WHERE active=1 AND alert_id NOT IN ({placeholders})",
                    seen_ids,
                )
            else:
                newly_inactive = conn.execute("SELECT alert_id FROM alerts WHERE active=1").fetchall()
                conn.execute("UPDATE alerts SET active=0 WHERE active=1")
            _markeer_voorbij(conn, "bus_alert", "alerts", fetched_at)
        except Exception:
            print("[collector] fout bij ophalen alerts:")
            traceback.print_exc()

        conn.commit()
    finally:
        conn.close()

    print(f"[collector] fetch klaar op {fetched_at}")


def _today_start_epoch():
    today = dt.date.today()
    return int(dt.datetime.combine(today, dt.time.min).timestamp())


_ON_CONFLICT_SOM = """
        sample_count = sample_count + excluded.sample_count,
        on_time_count = on_time_count + excluded.on_time_count,
        avg_delay_seconds = (avg_delay_seconds * sample_count + excluded.avg_delay_seconds * excluded.sample_count)
                            / (sample_count + excluded.sample_count),
        max_delay_seconds = MAX(max_delay_seconds, excluded.max_delay_seconds)
"""

# Optellen en wegschrijven zijn twee stappen: de SELECT over een hele dag ruwe
# trip_delays duurt tientallen seconden, en als INSERT ... SELECT hield die de
# schrijflock al die tijd vast (elke nacht rond 00:02 "database is locked" in
# de andere jobs). Een losse SELECT leest naast de schrijvers (WAL); daarna is
# het wegschrijven van een paar duizend rijen een kwestie van milliseconden.
# De dag is afgesloten, dus er komen tussen de twee stappen geen rijen bij.
_ROLLUP_SELECT_DAILY = """
    SELECT
        strftime('%Y-%m-%d', fetched_at, 'unixepoch', 'localtime') AS day,
        route_id,
        COUNT(*) AS sample_count,
        SUM(CASE WHEN COALESCE(arrival_delay, departure_delay, 0) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS on_time_count,
        AVG(COALESCE(arrival_delay, departure_delay, 0)) AS avg_delay_seconds,
        MAX(COALESCE(arrival_delay, departure_delay, 0)) AS max_delay_seconds
    FROM trip_delays
    WHERE fetched_at >= ? AND fetched_at < ?
    GROUP BY day, route_id
"""

_ROLLUP_INSERT_DAILY = """
    INSERT INTO route_stats_daily (day, route_id, sample_count, on_time_count, avg_delay_seconds, max_delay_seconds)
    VALUES (?, ?, ?, ?, ?, ?)
    ON CONFLICT(day, route_id) DO UPDATE SET""" + _ON_CONFLICT_SOM


def _rollup_select_period_daily():
    return f"""
    SELECT
        strftime('%Y-%m-%d', fetched_at, 'unixepoch', 'localtime') AS day,
        route_id,
        {db.period_hour_sql()} AS period,
        COUNT(*) AS sample_count,
        SUM(CASE WHEN COALESCE(arrival_delay, departure_delay, 0) BETWEEN ? AND ? THEN 1 ELSE 0 END) AS on_time_count,
        AVG(COALESCE(arrival_delay, departure_delay, 0)) AS avg_delay_seconds,
        MAX(COALESCE(arrival_delay, departure_delay, 0)) AS max_delay_seconds
    FROM trip_delays
    WHERE fetched_at >= ? AND fetched_at < ?
    GROUP BY day, route_id, period
"""


_ROLLUP_INSERT_PERIOD_DAILY = """
    INSERT INTO route_stats_period_daily (day, route_id, period, sample_count, on_time_count, avg_delay_seconds, max_delay_seconds)
    VALUES (?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(day, route_id, period) DO UPDATE SET""" + _ON_CONFLICT_SOM


def rollup_completed_days():
    """Telt volledig afgesloten lokale dagen op bij route_stats_daily/
    route_stats_period_daily, los van RETENTION_DAYS. Draait vaker dan de
    opschoning en verwerkt daardoor telkens maar een klein, nieuw stukje van
    trip_delays (sinds de laatste rollup_watermark) in plaats van dat
    /api/stats/trend en /api/stats/peak zelf elke keer dagen ruwe data
    moeten doorrekenen.

    Verwerkt hooguit EEN dag per transactie/commit, in een lus. Een eerdere
    versie deed de hele achterstand in een enkele transactie -- bij de
    allereerste run (watermark nog niet gezet) kan die achterstand oplopen
    tot RETENTION_DAYS dagen ruwe data (tientallen miljoenen rijen), en zo'n
    query hield de schrijflock zo lang vast dat collect_once() (elke 30s,
    eigen korte busy_timeout) minutenlang stukliep op "database is locked".
    Door na elke dag te committen -- en de watermark meteen bij te werken --
    duurt een schrijflock-venster hooguit zo lang als een dag kost, en kan
    een onderbroken rollup (bv. door een herstart) altijd hervatten waar hij
    gebleven was i.p.v. van voren af aan te beginnen.

    Zonder bestaande watermark-rij (verse deploy/migratie) begint dit NIET
    bij epoch 0: dat zou de lus door tientallen jaren lege dagen laten lopen
    voordat er echte data wordt bereikt. In plaats daarvan begint hij bij de
    oudste ruwe rij die daadwerkelijk aanwezig is (normaliter hooguit
    RETENTION_DAYS oud, want cleanup_old_data() ruimt daarbuiten toch al op)
    -- zo wordt nooit data overgeslagen, ook niet als opschoning een keer
    een tijdje heeft stilgelegen.

    Bestaat de watermark-rij al, dan wordt die waarde vertrouwd zonder
    ondergrens: dit is de enige plek die hem zet, en hij loopt bij normaal
    gebruik altijd monotoon vooruit. Handmatig terugzetten naar een oudere
    waarde telt dezelfde periode dubbel (sample_count e.d. worden additief
    bijgewerkt) tenzij de bijbehorende rijen in route_stats_daily/
    route_stats_period_daily ook worden teruggedraaid -- dat is bewust geen
    ondersteund pad, niet iets om automatisch achter aan te klemmen."""
    today_start = _today_start_epoch()
    while True:
        conn = db.get_conn()
        try:
            row = conn.execute("SELECT rolled_through_epoch FROM rollup_watermark WHERE id = 1").fetchone()
            if row:
                since = row["rolled_through_epoch"]
            else:
                earliest = conn.execute("SELECT MIN(fetched_at) AS m FROM trip_delays").fetchone()["m"]
                since = today_start if earliest is None else earliest
            if since >= today_start:
                return
            day_end = min(since + 86400, today_start)
            args = (ON_TIME_MIN_DELAY, ON_TIME_MAX_DELAY, since, day_end)
            daily = [tuple(r) for r in conn.execute(_ROLLUP_SELECT_DAILY, args).fetchall()]
            period = [tuple(r) for r in conn.execute(_rollup_select_period_daily(), args).fetchall()]
            conn.executemany(_ROLLUP_INSERT_DAILY, daily)
            conn.executemany(_ROLLUP_INSERT_PERIOD_DAILY, period)
            conn.execute(
                "INSERT INTO rollup_watermark (id, rolled_through_epoch) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET rolled_through_epoch = excluded.rolled_through_epoch",
                (day_end,),
            )
            conn.commit()
        finally:
            conn.close()
        print(f"[collector] dag-rollup klaar (tot {day_end})")


# Vraagafhankelijk vervoer (U-flex): geen vaste dienstregeling, dus niet in
# een gepland-vs-gezien-vergelijking. Zie schedule_gap_daily in app/db.py.
_DRT_SHORT_NAMES = DRT_SHORT_NAMES


def _service_active_on(calendar_entry, date_str, weekday):
    """True als een GTFS calendar-service_id (calendar_entry, uit
    UtrechtIndex.calendar) op date_str (YYYYMMDD) rijdt, calendar_dates-
    uitzonderingen (added/removed) inbegrepen."""
    if calendar_entry is None:
        return False
    if date_str in calendar_entry.get("removed", []):
        return False
    if date_str in calendar_entry.get("added", []):
        return True
    days = calendar_entry.get("days") or [False] * 7
    if not days[weekday]:
        return False
    start, end = calendar_entry.get("start_date") or "", calendar_entry.get("end_date") or ""
    if start and date_str < start:
        return False
    if end and date_str > end:
        return False
    return True


def _scheduled_trip_ids_for_day(index, service_date):
    """{operator: set(trip_id)} met de volgens de statische dienstregeling op
    service_date (YYYY-MM-DD) geplande trip_id's, DRT-lijnen uitgesloten
    (zie _DRT_SHORT_NAMES)."""
    d = dt.date.fromisoformat(service_date)
    date_str = d.strftime("%Y%m%d")
    weekday = d.weekday()
    result = {}
    for trip_id, meta in index.trip_meta.items():
        entry = index.calendar.get(meta.get("service_id", ""))
        if not _service_active_on(entry, date_str, weekday):
            continue
        route = index.routes.get(meta["route_id"], {})
        if route.get("short_name") in _DRT_SHORT_NAMES:
            continue
        operator = route.get("operator", "Onbekend")
        result.setdefault(operator, set()).add(trip_id)
    return result


def rollup_schedule_gap():
    """Vult schedule_gap_daily bij voor elke volledig afgesloten dag die de
    huidige statische calendar nog dekt en nog niet verwerkt is: per
    operator hoeveel ritten er gepland stonden tegenover hoeveel daarvan
    ook daadwerkelijk iets in trips_ran_daily/trip_cancellations hebben
    achtergelaten (zie schedule_gap_daily in app/db.py voor de achtergrond).

    De calendar dekt alleen een voorwaarts venster vanaf de laatste
    build_static_index.py-run (huidige feed: vanaf 8-9 sep 2026) -- dagen
    daarvoor kunnen niet met terugwerkende kracht berekend worden en worden
    overgeslagen (start_day wordt nooit vóór earliest_date gezet).

    Net als rollup_completed_days() verwerkt dit één dag per transactie/
    commit: de berekening zelf (één keer over trip_meta, ~150k entries) is
    goedkoop, maar zo blijft een onderbreking hervatbaar en de schrijflock
    kort."""
    global _index
    if _index is None:
        _index = UtrechtIndex()
    if not _index.calendar:
        return  # nog geen calendar.json gebouwd op deze installatie

    all_dates = set()
    for entry in _index.calendar.values():
        all_dates.update(entry.get("added", []))
        if entry.get("start_date"):
            all_dates.add(entry["start_date"])
        if entry.get("end_date"):
            all_dates.add(entry["end_date"])
    if not all_dates:
        return
    earliest = min(all_dates)
    earliest_date = dt.date(int(earliest[0:4]), int(earliest[4:6]), int(earliest[6:8]))

    today = dt.date.today()
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT MAX(service_date) AS m FROM schedule_gap_daily").fetchone()
    finally:
        conn.close()
    start_day = dt.date.fromisoformat(row["m"]) + dt.timedelta(days=1) if row and row["m"] else earliest_date
    start_day = max(start_day, earliest_date)

    day = start_day
    while day < today:  # vandaag is nog niet afgesloten -- 'gepland' zou nog groeien
        service_date = day.isoformat()
        scheduled = _scheduled_trip_ids_for_day(_index, service_date)
        conn = db.get_conn()
        try:
            recorded_ran = {r[0] for r in conn.execute(
                "SELECT trip_id FROM trips_ran_daily WHERE service_date = ?", (service_date,)
            )}
            recorded_canceled = {r[0] for r in conn.execute(
                "SELECT trip_id FROM trip_cancellations WHERE service_date = ?", (service_date,)
            )}
            recorded_any = recorded_ran | recorded_canceled
            for operator, trip_ids in scheduled.items():
                seen = len(trip_ids & recorded_any)
                conn.execute(
                    """INSERT INTO schedule_gap_daily (service_date, operator, scheduled_count, seen_count)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(service_date, operator) DO UPDATE SET
                           scheduled_count = excluded.scheduled_count,
                           seen_count = excluded.seen_count""",
                    (service_date, operator, len(trip_ids), seen),
                )
            conn.commit()
        finally:
            conn.close()
        print(f"[collector] schedule-gap-rollup klaar voor {service_date}")
        day += dt.timedelta(days=1)


_CLEANUP_BATCH_SIZE = 50_000


def _delete_batched(table, column, cutoff, batch_size=_CLEANUP_BATCH_SIZE):
    """Verwijdert rijen met column < cutoff in stappen van batch_size, elk in
    een eigen transactie/commit -- zelfde patroon als rollup_completed_days().

    trip_delays/vehicle_positions groeien met RETENTION_DAYS=7 dagen aan
    metingen per 30s (tientallen miljoenen rijen) en dragen samen meerdere
    GB's aan indexen. Eén ongebatchte DELETE over de hele achterstand hield
    op 7 aug de schrijflock minutenlang vast, waardoor collect_once() (elke
    30s) stukliep op "database is locked" -- de collector-service stond
    daardoor 38 minuten stil voor uitvalcijfers bijwerkten. Door na elke
    batch te committen duurt een schrijflock-venster hooguit zo lang als een
    batch kost, en kan een onderbroken opschoning altijd verder gaan waar
    hij gebleven was.

    Gebruikt id IN (SELECT id ... LIMIT ?) in plaats van DELETE ... LIMIT,
    want die laatste vereist een SQLite-build met SQLITE_ENABLE_UPDATE_DELETE_LIMIT
    die hier niet aanwezig is. table/column komen alleen uit code, nooit uit
    gebruikersinvoer.

    De 0.2s pauze na elke batch is er niet voor de duur van dit commit zelf
    (dat is al kort), maar om de schrijflock even los te laten -- zonder
    pauze grijpt deze loop 'm anders meteen weer terug voordat een andere
    job (collect_once() / fetch_*_job()) aan de beurt komt, wat bij een
    grote achterstand (tientallen batches) alsnog tot herhaalde "database is
    locked" bij die andere jobs leidde, ook al duurde geen enkele batch zelf
    lang genoeg om de busy-timeout te raken."""
    while True:
        conn = db.get_conn()
        try:
            cur = conn.execute(
                f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} WHERE {column} < ? LIMIT ?)",
                (cutoff, batch_size),
            )
            deleted = cur.rowcount
            conn.commit()
        finally:
            conn.close()
        if deleted < batch_size:
            return
        time.sleep(0.2)


def cleanup_old_data():
    """Verwijdert ruwe metingen ouder dan hun bewaartermijn. De
    dagstatistieken zijn hier al opgeteld door rollup_completed_days(), dus
    er hoeft hier geen aggregatie meer te gebeuren -- alleen een veilige
    delete, nooit voorbij de rollup_watermark (om te voorkomen dat nog niet
    opgetelde ruwe data verdwijnt).

    De twee ruwe tabellen hebben een eigen termijn: trip_delays is de dure
    (DELAY_RETENTION_DAYS), vehicle_positions is klein maar bepaalt hoever
    /busnummers terugkijkt (RETENTION_DAYS). Allebei gebatcht verwijderd
    (zie _delete_batched); de kleinere geschiedenistabellen (per
    service_date, dus laag volume) blijven in één transactie."""
    cutoff = _now() - RETENTION_DAYS * 86400
    delay_cutoff = _now() - DELAY_RETENTION_DAYS * 86400
    conn = db.get_conn()
    try:
        row = conn.execute("SELECT rolled_through_epoch FROM rollup_watermark WHERE id = 1").fetchone()
        watermark = row["rolled_through_epoch"] if row else 0
        safe_cutoff = min(delay_cutoff, watermark)
    finally:
        conn.close()

    _delete_batched("trip_delays", "fetched_at", safe_cutoff)
    _delete_batched("vehicle_positions", "fetched_at", cutoff)

    history_cutoff_date = time.strftime(
        "%Y-%m-%d", time.localtime(_now() - CANCELLATION_HISTORY_RETENTION_DAYS * 86400)
    )
    conn = db.get_conn()
    try:
        conn.execute("DELETE FROM trip_cancellations WHERE service_date < ?", (history_cutoff_date,))
        conn.execute("DELETE FROM trips_ran_daily WHERE service_date < ?", (history_cutoff_date,))
        conn.execute("DELETE FROM skipped_stops WHERE service_date < ?", (history_cutoff_date,))
        conn.execute("DELETE FROM unresolved_cancellations_daily WHERE service_date < ?", (history_cutoff_date,))
        conn.commit()
    finally:
        conn.close()
    print(f"[collector] opschoning klaar (cutoff={safe_cutoff})")


def vacuum_db():
    """Geeft schijfruimte van verwijderde rijen terug aan het OS.

    SQLite hergebruikt vrijgekomen pagina's uit DELETE's vanzelf voor nieuwe
    rijen (freelist), dus bus_monitor.db groeit hierdoor niet onbeperkt door --
    dit compacteert alleen het bestand zelf terug richting zijn minimale
    omvang. Niet meer als scheduled job actief (zie start_scheduler): de
    dagelijkse VACUUM vereist tijdelijk evenveel vrije schijfruimte als de
    database groot is en faalde daardoor herhaaldelijk met "disk is full",
    wat cleanup_old_data/collect_once meesleepte in "database is locked"-
    fouten. Los, handmatig te draaien zodra er genoeg vrije schijfruimte is.
    VACUUM vereist een eigen verbinding zonder open transactie, dus niet
    hergebruiken binnen een bestaande conn.
    """
    conn = db.get_conn()
    try:
        conn.execute("VACUUM")
    finally:
        conn.close()
    print("[collector] vacuum klaar")


# Nachtelijke back-up van de ONVERVANGBARE historie: de compacte tabellen
# waar de langetermijntrends (5 jaar retentie) op draaien. trip_delays/
# vehicle_positions blijven er bewust buiten -- die zijn gigantisch (GB's),
# worden toch periodiek opgerold en zijn dus vervangbaar; deze tabellen niet.
BACKUP_TABLES = [
    "trip_cancellations", "trips_ran_daily", "skipped_stops",
    "route_stats_daily", "route_stats_period_daily", "alerts",
]
BACKUP_KEEP = 7  # aantal dagelijkse back-ups dat blijft staan


def backup_history():
    """Schrijft de compacte historie-tabellen naar een gecomprimeerd
    SQLite-bestand in data/backups/ (history_YYYY-MM-DD.db.gz) en ruimt
    back-ups ouder dan BACKUP_KEEP dagen op. Lokaal beschermt dit tegen een
    kapotte database/migratie; haal het bestand ook periodiek van de server
    af (zie /api/backup/latest en DEPLOY.md) om tegen verlies van de hele
    VPS beschermd te zijn."""
    import gzip
    import shutil

    backup_dir = db.DB_PATH.parent / "backups"
    backup_dir.mkdir(exist_ok=True)
    target = backup_dir / f"history_{time.strftime('%Y-%m-%d')}.db.gz"
    tmp_db = backup_dir / "history_tmp.db"
    if tmp_db.exists():
        tmp_db.unlink()

    conn = db.get_conn()
    try:
        conn.execute("ATTACH DATABASE ? AS backup", (str(tmp_db),))
        for table in BACKUP_TABLES:
            conn.execute(f"CREATE TABLE backup.{table} AS SELECT * FROM {table}")
        conn.execute("DETACH DATABASE backup")
    finally:
        conn.close()

    with open(tmp_db, "rb") as src, gzip.open(target, "wb") as dst:
        shutil.copyfileobj(src, dst)
    tmp_db.unlink()

    backups = sorted(backup_dir.glob("history_*.db.gz"))
    for old in backups[:-BACKUP_KEEP]:
        old.unlink()
    print(f"[collector] backup klaar: {target.name} ({target.stat().st_size // 1024} KB)")


WEB_BASE_URL = "http://127.0.0.1:5151"
# /trends draait sinds de vereenvoudiging (geen 'op tijd'-data meer) alleen
# nog op /api/records (dagelijks gecachet, zie _cached_daily() in server.py)
# en /api/cancellations (ongecachet maar intrinsiek goedkoop: trip_cancellations/
# trips_ran_daily zijn compacte tabellen, geen scan over trip_delays) -- dus
# alleen /api/records is de moeite van voorverwarmen waard.
TRENDS_WARMUP_PATHS = [
    "/api/records",
]


def warm_trends_cache():
    """Belast 's nachts alvast de zware /trends-aggregaties voor (zie
    _cached_daily() in app/server.py, ververst om 03:30), zodat de eerste
    bezoeker van de dag niet zelf hoeft te wachten. Draait als gewone HTTP-
    requests naar de lokale webservice i.p.v. de queries hier zelf uit te
    voeren, want de response-cache leeft in dat (aparte) proces. Met 2
    gunicorn-workers heeft elk zijn eigen cache -- twee pogingen per pad
    vergroot de kans dat beide warm starten, een garantie is dat niet."""
    auth = None
    password = os.environ.get("BUS_MONITOR_PASSWORD")
    if password:
        auth = (os.environ.get("BUS_MONITOR_USER", "admin"), password)
    for path in TRENDS_WARMUP_PATHS:
        for _ in range(2):
            try:
                requests.get(f"{WEB_BASE_URL}{path}", auth=auth, timeout=120)
            except requests.RequestException:
                print(f"[collector] voorverwarmen {path} mislukt:")
                traceback.print_exc()
    print("[collector] /trends voorverwarmd")


def detect_strike_days_job():
    """Zet stakingsdagen uit de U-OV-meldingen in staking_dagen (zie
    app/staking.py), zodat ze net als de handmatige lijst buiten de records en
    trends blijven. Afgeblazen stakingen gaan er weer uit."""
    conn = db.get_conn()
    try:
        meldingen = conn.execute(
            "SELECT alert_id, first_seen, header, description FROM alerts "
            "WHERE header LIKE '%stak%' OR description LIKE '%stak%'"
        ).fetchall()
        dagen, afgeblazen = staking_dagen_uit_meldingen(meldingen)
        nu = _now()
        nieuw = 0
        for datum, (alert_id, tekst) in dagen.items():
            cur = conn.execute(
                "INSERT OR IGNORE INTO staking_dagen (date, label, description, alert_id, found_at) VALUES (?, ?, ?, ?, ?)",
                (datum, "Staking", tekst[:300], alert_id, nu),
            )
            nieuw += cur.rowcount
        weg = 0
        for datum in afgeblazen:
            weg += conn.execute("DELETE FROM staking_dagen WHERE date = ?", (datum,)).rowcount
        conn.commit()
    finally:
        conn.close()
    if nieuw or weg:
        print(f"[collector] stakingsdagen: {nieuw} nieuw, {weg} afgeblazen")


def warm_dashboard_stats():
    """Houdt /api/stats (punctualiteit op het live overzicht) warm. Koud kost
    die ~13 s (alle ruwe metingen van vandaag); de webservice rekent een
    verlopen waarde op de achtergrond opnieuw uit, maar na een herstart is er
    nog niets om terug te geven. Een verzoek per 20 minuten vangt beide op."""
    auth = None
    password = os.environ.get("BUS_MONITOR_PASSWORD")
    if password:
        auth = (os.environ.get("BUS_MONITOR_USER", "admin"), password)
    try:
        requests.get(f"{WEB_BASE_URL}/api/stats", auth=auth, timeout=120)
    except requests.RequestException as e:
        print(f"[collector] voorverwarmen /api/stats mislukt: {e}")


def fetch_rail_alerts_job():
    """Haalt NS-storingen op het spoor binnen de provincie Utrecht op (zie
    ns_rail_alerts.py) en synchroniseert ze naar de rail_alerts-tabel, met
    dezelfde first_seen/last_seen/active-boekhouding als de alerts-sync
    hierboven. Draait op een eigen, rustiger interval dan collect_once()
    (elke 30s): de NS API is -- in tegenstelling tot de vrije NDOV-feed --
    een gemeten abonnement (limiet: 300 requests per 5 minuten). Elke 2
    minuten (30/5 min) blijft daar ruim onder, en de respons zelf heeft
    toch een Cache-Control max-age van 60s -- vaker heeft dus geen zin.

    Zonder NS_API_KEY (env var) wordt deze bron stilzwijgend overgeslagen --
    de rest van de app blijft gewoon werken."""
    api_key = os.environ.get("NS_API_KEY")
    if not api_key:
        return
    fetched_at = _now()
    conn = db.get_conn()
    try:
        rail_alerts = fetch_utrecht_rail_alerts(api_key)
        seen_ids = [a["alert_id"] for a in rail_alerts]
        for a in rail_alerts:
            conn.execute(
                """INSERT INTO rail_alerts
                   (alert_id, first_seen, last_seen, disruption_type, type_label,
                    title, description, start_time, end_time, impact, consequence_level, stations, active)
                   VALUES (:alert_id, :now, :now, :disruption_type, :type_label,
                           :title, :description, :start_time, :end_time, :impact, :consequence_level, :stations, 1)
                   ON CONFLICT(alert_id) DO UPDATE SET
                       last_seen=:now, disruption_type=:disruption_type, type_label=:type_label,
                       title=:title, description=:description, start_time=:start_time,
                       end_time=:end_time, impact=:impact, consequence_level=:consequence_level,
                       stations=:stations, active=1""",
                {
                    "alert_id": a["alert_id"],
                    "now": fetched_at,
                    "disruption_type": a["disruption_type"],
                    "type_label": a["type_label"],
                    "title": a["title"],
                    "description": a["description"],
                    "start_time": a["start_time"],
                    "end_time": a["end_time"],
                    "impact": a["impact"],
                    "consequence_level": a["consequence_level"],
                    "stations": ",".join(a["stations"]),
                },
            )
            # Permanente RSS-melding (zie check_cancellation_alerts_job()
            # hierboven voor dezelfde log-i.p.v.-live-status-redenering).
            # INSERT OR IGNORE op alert_id zorgt dat dit maar één keer per
            # storing gebeurt, ongeacht hoe vaak 'm hierna nog als actief
            # gezien wordt.
            title = f"NS-storing ({a['type_label']}): {a['title']}"
            stations = ", ".join(a["stations"]) or "onbekend station"
            description = f"{a['description'] or a['title']} Getroffen station(s): {stations}. Klik hier voor meer data."
            conn.execute(
                """INSERT OR IGNORE INTO rss_feed_items
                   (guid, kind, title, description, pub_date, created_at)
                   VALUES (:guid, 'rail_alert', :title, :description, :now, :now)""",
                {"guid": f"rail-alert-{a['alert_id']}", "title": title, "description": description, "now": fetched_at},
            )
            _heropen_rss_item(conn, f"rail-alert-{a['alert_id']}")
        if seen_ids:
            placeholders = ",".join("?" * len(seen_ids))
            newly_inactive = conn.execute(
                f"SELECT alert_id FROM rail_alerts WHERE active=1 AND alert_id NOT IN ({placeholders})",
                seen_ids,
            ).fetchall()
            conn.execute(
                f"UPDATE rail_alerts SET active=0 WHERE active=1 AND alert_id NOT IN ({placeholders})",
                seen_ids,
            )
        else:
            newly_inactive = conn.execute("SELECT alert_id FROM rail_alerts WHERE active=1").fetchall()
            conn.execute("UPDATE rail_alerts SET active=0 WHERE active=1")
        _markeer_voorbij(conn, "rail_alert", "rail_alerts", fetched_at)
        conn.execute(
            """INSERT INTO ns_fetch_status (id, last_success_at) VALUES (1, :now)
               ON CONFLICT(id) DO UPDATE SET last_success_at=:now""",
            {"now": fetched_at},
        )
        conn.commit()
    except Exception as e:
        print("[collector] fout bij ophalen NS-spoorstoringen:")
        traceback.print_exc()
        conn.execute(
            """INSERT INTO ns_fetch_status (id, last_error_at, last_error) VALUES (1, :now, :err)
               ON CONFLICT(id) DO UPDATE SET last_error_at=:now, last_error=:err""",
            {"now": fetched_at, "err": str(e)[:500]},
        )
        conn.commit()
    finally:
        conn.close()


def fetch_road_situations_job():
    """Haalt actuele wegsituaties op (NDW open data -- RWS-snelwegen,
    provinciale en lokale wegen) binnen de provincie Utrecht en
    synchroniseert ze naar road_situations, met dezelfde first_seen/
    last_seen/active-boekhouding als rail_alerts. Sinds 2 okt 2026 komt de
    lijst van de DVZ RSS-bridge (bridge_wegen.py), die NDW elke 2 minuten
    ophaalt en parset met een kopie van road_situations.py; elke 5 minuten
    vragen is ruim actueel genoeg."""
    fetched_at = _now()
    conn = db.get_conn()
    try:
        situations = fetch_utrecht_road_situations()
        seen_ids = [s["situation_id"] for s in situations]
        for s in situations:
            conn.execute(
                """INSERT INTO road_situations
                   (situation_id, first_seen, last_seen, record_type, type_label,
                    comment, cause, severity, start_time, end_time, lat, lon,
                    road_number, road_location, active)
                   VALUES (:situation_id, :now, :now, :record_type, :type_label,
                           :comment, :cause, :severity, :start_time, :end_time, :lat, :lon,
                           :road_number, :road_location, 1)
                   ON CONFLICT(situation_id) DO UPDATE SET
                       last_seen=:now, record_type=:record_type, type_label=:type_label,
                       comment=:comment, cause=:cause, severity=:severity, start_time=:start_time,
                       end_time=:end_time, lat=:lat, lon=:lon,
                       road_number=:road_number, road_location=:road_location, active=1""",
                {
                    "situation_id": s["situation_id"],
                    "now": fetched_at,
                    "record_type": s["record_type"],
                    "type_label": s["type_label"],
                    "comment": s["comment"],
                    "cause": s["cause"],
                    "severity": s["severity"],
                    "start_time": s["start_time"],
                    "end_time": s["end_time"],
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "road_number": s["road_number"],
                    "road_location": s["road_location"],
                },
            )
            # Permanente RSS-melding, alleen voor de echt urgente typen (een
            # wegwerkzaamheid met maandenlange geldigheid is geen incident),
            # en niet bij ernst "gering" (NEGLIGIBLE_SEVERITY) -- op verzoek.
            # Een demonstratie (cause-veld) telt altijd als urgent, ook bij
            # ernst "gering" -- NDW tagt demonstraties zelf vaak met severity
            # "lowest", dus zonder deze uitzondering zou de RSS-melding er
            # nooit voor komen.
            if (s["record_type"] in RSS_ROAD_TYPES and s["severity"] != NEGLIGIBLE_SEVERITY) or is_demonstration(
                s["cause"]
            ):
                # Wegnummer + plaatsaanduiding vooraan: zonder die context zegt
                # "Ongeval" in een feedlezer weinig.
                where = road_where(s["road_number"], s["road_location"])
                title = f"Wegsituatie ({s['type_label']}): {where or s['comment'] or s['type_label']}"
                parts = [f"{s['type_label']} op {where}." if where else f"{s['type_label']}."]
                # cause (sit:causeDescription, bv. "Demonstratie") is vaak
                # specifieker dan het generieke type_label en regelmatig
                # gevuld terwijl comment leeg is -- eerst toevoegen, comment
                # erna alleen als het niet gewoon hetzelfde zegt.
                if s["cause"] and s["cause"] != s["type_label"]:
                    parts.append(s["cause"])
                # De vrije tekst is lang niet altijd gevuld, en soms een
                # letterlijke herhaling van het type of van cause -- dan
                # niets toevoegen.
                if s["comment"] and s["comment"] != s["type_label"] and s["comment"] != s["cause"]:
                    parts.append(s["comment"])
                parts.append("Klik hier voor meer data.")
                description = " ".join(parts)
                conn.execute(
                    """INSERT OR IGNORE INTO rss_feed_items
                       (guid, kind, title, description, pub_date, created_at)
                       VALUES (:guid, 'road_situation', :title, :description, :now, :now)""",
                    {
                        "guid": f"road-situation-{s['situation_id']}",
                        "title": title,
                        "description": description,
                        "now": fetched_at,
                    },
                )
                # De oorzaak van de RWS-verkeerscentrale komt vaak een paar
                # minuten na het (automatisch gedetecteerde) ongeval binnen en
                # verandert dan het label (de bridge leent die oorzaak, zie
                # wegsituaties_ophalen.py daar): titel en tekst bijwerken, pub_date laten.
                conn.execute(
                    """UPDATE rss_feed_items SET title=:title, description=:description
                       WHERE guid=:guid AND resolved_at IS NULL
                         AND (title != :title OR description != :description)""",
                    {
                        "guid": f"road-situation-{s['situation_id']}",
                        "title": title,
                        "description": description,
                    },
                )
        if seen_ids:
            placeholders = ",".join("?" * len(seen_ids))
            newly_inactive = conn.execute(
                f"SELECT situation_id FROM road_situations WHERE active=1 AND situation_id NOT IN ({placeholders})",
                seen_ids,
            ).fetchall()
            conn.execute(
                f"UPDATE road_situations SET active=0 WHERE active=1 AND situation_id NOT IN ({placeholders})",
                seen_ids,
            )
        else:
            newly_inactive = conn.execute("SELECT situation_id FROM road_situations WHERE active=1").fetchall()
            conn.execute("UPDATE road_situations SET active=0 WHERE active=1")
        for r in newly_inactive:
            _remove_resolved_rss_item(conn, f"road-situation-{r['situation_id']}")
        # Vangnet: verwijdert ook road_situation-items die vóór deze aanpak
        # (toen wegsituaties nog met _mark_rss_item_resolved() als
        # "(voorbij)" werden gemarkeerd i.p.v. verwijderd) al resolved_at
        # gezet kregen. Die worden hierboven niet meer als "newly_inactive"
        # herkend (de overgang actief->inactief ligt al in het verleden),
        # dus zonder dit blijven ze voor altijd als "(voorbij)" in de feed
        # staan. Kan met een gewone kind='road_situation'-filter, want alle
        # andere soorten (NS/uitval/bus) horen hun "(voorbij)"-item wel te
        # behouden.
        conn.execute("DELETE FROM rss_feed_items WHERE kind='road_situation' AND resolved_at IS NOT NULL")
        conn.execute(
            """INSERT INTO road_fetch_status (id, last_success_at) VALUES (1, :now)
               ON CONFLICT(id) DO UPDATE SET last_success_at=:now""",
            {"now": fetched_at},
        )
        conn.commit()
    except Exception as e:
        # Een verwachte toestand (bridge net herstart, nog geen of te oude wegsituaties,
        # bridge even onbereikbaar) is één regel waard; alleen onverwachte fouten de hele traceback.
        if isinstance(e, (RuntimeError, requests.RequestException)):
            print(f"[collector] wegsituaties niet opgehaald: {e}")
        else:
            print("[collector] fout bij ophalen wegsituaties:")
            traceback.print_exc()
        conn.execute(
            """INSERT INTO road_fetch_status (id, last_error_at, last_error) VALUES (1, :now, :err)
               ON CONFLICT(id) DO UPDATE SET last_error_at=:now, last_error=:err""",
            {"now": fetched_at, "err": str(e)[:500]},
        )
        conn.commit()
    finally:
        conn.close()


def fetch_knmi_warnings_job():
    """Haalt de actuele KNMI-weerwaarschuwingen op voor provincie Utrecht
    (via de DVZ RSS-bridge, zie bridge_weer.py) en vervangt de knmi_warnings-tabel volledig --
    dit is een huidige-status-snapshot (max 7 fenomenen), geen groeiende
    log zoals rail_alerts/road_situations, dus geen active/inactive-
    boekhouding nodig: gewoon DELETE + INSERT. Code geel/oranje/rood komt
    daarnaast ook in de RSS-feed terecht (rss_feed_items, kind='knmi_warning'),
    zie de logica hieronder vóór de DELETE.

    Sinds 2 okt 2026 komen de waarschuwingen van de DVZ RSS-bridge (zie
    bridge_weer.py), die het KNMI elke 10 minuten ophaalt; geen KNMI_API_KEY
    meer nodig. Elke 5 minuten vragen is lokaal en kost het KNMI niets, en
    houdt de "is begonnen"-melding (zie hieronder) dicht op de ingangstijd."""
    fetched_at = _now()
    conn = db.get_conn()
    try:
        warnings = fetch_utrecht_warnings()

        # Vorige snapshot (vóór de DELETE hieronder) bewaren om een 0->1-
        # overgang in is_current te kunnen zien: een waarschuwing die bij de
        # vorige fetch nog "vanaf morgen 09:00" was en nu is aangebroken,
        # krijgt dan een aparte "is begonnen"-melding (zie hieronder) i.p.v.
        # dat de lezer dat alleen aan het verstrijken van de tijd kan zien.
        previous_state = {
            r["phenomenon_id"]: (r["color"], r["is_current"])
            for r in conn.execute("SELECT phenomenon_id, color, is_current FROM knmi_warnings")
        }

        # Permanente RSS-melding bij code geel/oranje/rood, zelfde log-i.p.v.-
        # live-status-redenering als bij de andere bronnen hierboven -- ook al
        # is knmi_warnings zelf een snapshot-tabel (DELETE+INSERT hieronder,
        # geen first_seen/active-boekhouding). De kleur zit in de guid
        # (knmi-warning-<fenomeen>-<kleur>) zodat een verergering (geel ->
        # oranje) als nieuwe melding verschijnt, maar een ongewijzigde
        # waarschuwing niet elke 30 min opnieuw wordt gemeld (INSERT OR
        # IGNORE). Zodra een fenomeen niet meer met die exacte kleur
        # voorkomt (voorbij, of verergerd/verzwakt naar een andere kleur)
        # wordt de bijbehorende melding als 'voorbij' gemarkeerd.
        active_guids = set()
        for w in warnings:
            guid = f"knmi-warning-{w['phenomenon_id']}-{w['color']}"
            started_guid = f"{guid}-started"
            active_guids.add(guid)
            active_guids.add(started_guid)
            # is_current is False zolang alle timeslices met deze kleur nog
            # in de toekomst liggen (bv. code geel vanaf morgen 09:00) --
            # zonder deze vermelding suggereert de melding dat de
            # waarschuwing al geldt, terwijl de KNMI-brontekst zelf vaak
            # geen tijdsaanduiding bevat (bv. "Het Nationaal Hitteplan is
            # actief.", ongeacht of dat al zo is).
            if w["is_current"]:
                timing = ""
            else:
                timing = f" vanaf {format_active_from(w['active_from'])}"
            # Een lichtere kleur die eerder begint: noemen, en het bericht daarover open laten staan.
            eerder = None if w["is_current"] else w.get("eerder")
            if eerder:
                timing += f", {'nu' if eerder['is_current'] else 'eerst'} code {eerder['color_label'].lower()}"
                active_guids.update({f"knmi-warning-{w['phenomenon_id']}-{eerder['color']}", f"knmi-warning-{w['phenomenon_id']}-{eerder['color']}-started"})
            title = f"Weerwaarschuwing: code {w['color_label'].lower()}{timing} ({w['phenomenon_label']})"
            body = w['description'] or w['header'] or w['phenomenon_label']
            if eerder:
                body = f"{'Nu' if eerder['is_current'] else 'Vanaf ' + format_active_from(eerder['active_from'])} geldt {'' if eerder['is_current'] else 'al '}code {eerder['color_label'].lower()}. {body}"
            prefix = "" if w["is_current"] else f"Geldt vanaf {format_active_from(w['active_from'])}. "
            description = f"{prefix}{body} Klik hier voor meer data.".strip()
            # Upsert i.p.v. INSERT OR IGNORE: de guid bevat geen tijdstip
            # (alleen fenomeen+kleur), dus een eerdere, allang afgehandelde
            # waarschuwing met dezelfde combinatie laat anders een nieuwe
            # waarschuwing stilzwijgend verdwijnen (guid bestaat al -> IGNORE
            # -> geen nieuwe RSS-melding). Bij een nog open rij (resolved_at
            # IS NULL) verandert de WHERE-clause niets, dus geen re-notify
            # elke 30 min voor een ongewijzigde waarschuwing.
            category = w["color_label"].lower()
            conn.execute(
                """INSERT INTO rss_feed_items
                   (guid, kind, title, description, pub_date, created_at, resolved_at, category)
                   VALUES (:guid, 'knmi_warning', :title, :description, :now, :now, NULL, :category)
                   ON CONFLICT(guid) DO UPDATE SET
                       title=excluded.title,
                       description=excluded.description,
                       pub_date=excluded.pub_date,
                       created_at=excluded.created_at,
                       resolved_at=NULL,
                       category=excluded.category
                   WHERE rss_feed_items.resolved_at IS NOT NULL""",
                {"guid": guid, "title": title, "description": description, "now": fetched_at, "category": category},
            )
            # Losse "is begonnen"-melding zodra deze exacte kleur overgaat
            # van "nog niet actief" naar "actief" -- alleen bij een expliciet
            # geziene overgang (vorige fetch had dezelfde kleur met
            # is_current=0), niet bij de allereerste keer dat een fenomeen
            # wordt gezien (dan is er nog geen "was nog niet actief" om vanaf
            # te melden, en zou dit bv. direct na een herstart van de
            # collector een valse melding geven voor een waarschuwing die
            # allang liep).
            if w["is_current"] and previous_state.get(w["phenomenon_id"]) == (w["color"], 0):
                started_title = f"Weerwaarschuwing: code {w['color_label'].lower()} is begonnen ({w['phenomenon_label']})"
                started_description = f"{body} Klik hier voor meer data.".strip()
                conn.execute(
                    """INSERT INTO rss_feed_items
                       (guid, kind, title, description, pub_date, created_at, resolved_at, category)
                       VALUES (:guid, 'knmi_warning', :title, :description, :now, :now, NULL, :category)
                       ON CONFLICT(guid) DO UPDATE SET
                           title=excluded.title,
                           description=excluded.description,
                           pub_date=excluded.pub_date,
                           created_at=excluded.created_at,
                           resolved_at=NULL,
                           category=excluded.category
                       WHERE rss_feed_items.resolved_at IS NOT NULL""",
                    {"guid": started_guid, "title": started_title, "description": started_description, "now": fetched_at, "category": category},
                )
        open_rows = conn.execute(
            "SELECT guid FROM rss_feed_items WHERE kind='knmi_warning' AND resolved_at IS NULL"
        ).fetchall()
        for r in open_rows:
            if r["guid"] not in active_guids:
                _mark_rss_item_resolved(conn, r["guid"], fetched_at)

        conn.execute("DELETE FROM knmi_warnings")
        for w in warnings:
            conn.execute(
                """INSERT INTO knmi_warnings
                   (phenomenon_id, phenomenon_label, color, color_label,
                    active_from, worst_at, header, description, is_current, eerder, last_updated)
                   VALUES (:phenomenon_id, :phenomenon_label, :color, :color_label,
                           :active_from, :worst_at, :header, :description, :is_current, :eerder, :now)""",
                {**w, "is_current": int(w["is_current"]), "eerder": json.dumps(w["eerder"]) if w.get("eerder") else None, "now": fetched_at},
            )
        conn.execute(
            """INSERT INTO knmi_fetch_status (id, last_success_at) VALUES (1, :now)
               ON CONFLICT(id) DO UPDATE SET last_success_at=:now""",
            {"now": fetched_at},
        )
        conn.commit()
    except Exception as e:
        print("[collector] fout bij ophalen KNMI-weerwaarschuwingen:")
        traceback.print_exc()
        conn.execute(
            """INSERT INTO knmi_fetch_status (id, last_error_at, last_error) VALUES (1, :now, :err)
               ON CONFLICT(id) DO UPDATE SET last_error_at=:now, last_error=:err""",
            {"now": fetched_at, "err": str(e)[:500]},
        )
        conn.commit()
    finally:
        conn.close()


def fetch_knmi_weather_job():
    """Haalt de actuele weerwaarneming op voor De Bilt (provincie Utrecht,
    via de DVZ RSS-bridge) en vervangt de knmi_weather-tabel volledig (één
    rij, zelfde opzet als knmi_warnings). Sinds 2 okt 2026 via de DVZ
    RSS-bridge (zie bridge_weer.py), die het KNMI elke 10 minuten ophaalt;
    hier elke 5 minuten vragen houdt de vertraging klein."""
    fetched_at = _now()
    conn = db.get_conn()
    try:
        w = fetch_de_bilt_weather()
        conn.execute(
            """INSERT INTO knmi_weather
               (id, station, observed_at, temperature, dew_point, humidity,
                wind_speed_ms, wind_speed_bft, wind_gust_ms, wind_direction,
                wind_direction_compass, pressure, cloud_cover_okta, last_updated)
               VALUES (1, :station, :observed_at, :temperature, :dew_point, :humidity,
                       :wind_speed_ms, :wind_speed_bft, :wind_gust_ms, :wind_direction,
                       :wind_direction_compass, :pressure, :cloud_cover_okta, :now)
               ON CONFLICT(id) DO UPDATE SET
                   station=:station, observed_at=:observed_at, temperature=:temperature,
                   dew_point=:dew_point, humidity=:humidity, wind_speed_ms=:wind_speed_ms,
                   wind_speed_bft=:wind_speed_bft, wind_gust_ms=:wind_gust_ms,
                   wind_direction=:wind_direction, wind_direction_compass=:wind_direction_compass,
                   pressure=:pressure, cloud_cover_okta=:cloud_cover_okta, last_updated=:now""",
            {**w, "now": fetched_at},
        )
        conn.execute(
            """INSERT INTO knmi_weather_fetch_status (id, last_success_at) VALUES (1, :now)
               ON CONFLICT(id) DO UPDATE SET last_success_at=:now""",
            {"now": fetched_at},
        )
        conn.commit()
    except Exception as e:
        print("[collector] fout bij ophalen KNMI-weerwaarneming:")
        traceback.print_exc()
        conn.execute(
            """INSERT INTO knmi_weather_fetch_status (id, last_error_at, last_error) VALUES (1, :now, :err)
               ON CONFLICT(id) DO UPDATE SET last_error_at=:now, last_error=:err""",
            {"now": fetched_at, "err": str(e)[:500]},
        )
        conn.commit()
    finally:
        conn.close()


def fetch_air_quality_job():
    """Haalt de actuele luchtkwaliteit op (Utrecht-Griftpark, zie
    via de DVZ RSS-bridge) en vervangt de air_quality-tabel volledig (één rij,
    zelfde opzet als knmi_weather). Sinds 2 okt 2026 via de DVZ RSS-bridge
    (zie bridge_weer.py), die RIVM Luchtmeetnet elke 30 minuten ophaalt; RIVM
    levert zelf eens per uur een nieuwe waarde."""
    fetched_at = _now()
    conn = db.get_conn()
    try:
        aq = fetch_air_quality()
        conn.execute(
            """INSERT INTO air_quality
               (id, station, measured_at, lki, lki_label, lki_color, concentrations, last_updated)
               VALUES (1, :station, :measured_at, :lki, :lki_label, :lki_color, :concentrations, :now)
               ON CONFLICT(id) DO UPDATE SET
                   station=:station, measured_at=:measured_at, lki=:lki, lki_label=:lki_label,
                   lki_color=:lki_color, concentrations=:concentrations, last_updated=:now""",
            {**aq, "concentrations": json.dumps(aq["concentrations"]), "now": fetched_at},
        )
        conn.execute(
            """INSERT INTO air_quality_fetch_status (id, last_success_at) VALUES (1, :now)
               ON CONFLICT(id) DO UPDATE SET last_success_at=:now""",
            {"now": fetched_at},
        )
        conn.commit()
    except Exception as e:
        print("[collector] fout bij ophalen luchtkwaliteit:")
        traceback.print_exc()
        conn.execute(
            """INSERT INTO air_quality_fetch_status (id, last_error_at, last_error) VALUES (1, :now, :err)
               ON CONFLICT(id) DO UPDATE SET last_error_at=:now, last_error=:err""",
            {"now": fetched_at, "err": str(e)[:500]},
        )
        conn.commit()
    finally:
        conn.close()


def check_cancellation_alerts_job():
    """Legt permanent een RSS-melding vast (rss_feed_items, zie db.py) zodra
    het uitvalpercentage van VANDAAG voor een vervoerder boven
    CANCELLATION_ALERT_THRESHOLD_PCT komt. guid is cancel-alert-{operator}-
    {datum}: INSERT OR IGNORE zorgt dat dit maar één keer per vervoerder per
    dag gebeurt, en de melding blijft daarna staan ook als het percentage
    later weer onder de grens zakt -- de RSS-feed (/lite/rss.xml) is bewust
    een log van gebeurtenissen, geen weerspiegeling van de actuele status.

    Zelfde up_to_now-correctie als op /api/cancellations (server.py) en de
    'tot nu toe'-toggle op /lite: zonder die correctie kan een vooraf
    aangekondigde uitval voor later vandaag het percentage al opblazen
    voordat de bijbehorende vertrektijd is verstreken."""
    global _index
    if _index is None:
        _index = UtrechtIndex()

    now = _now()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    now_time_str = time.strftime("%H:%M:%S", time.localtime(now))
    conn = db.get_conn()
    try:
        canceled_rows = conn.execute(
            "SELECT route_id, start_time, COUNT(*) AS cnt FROM trip_cancellations "
            "WHERE service_date = ? GROUP BY route_id, start_time",
            (today,),
        ).fetchall()
        ran_rows = conn.execute(
            """SELECT r.route_id, COUNT(*) AS cnt FROM trips_ran_daily r
               WHERE r.service_date = ? AND NOT EXISTS (
                   SELECT 1 FROM trip_cancellations c
                   WHERE c.trip_id = r.trip_id AND c.service_date = r.service_date
               )
               GROUP BY r.route_id""",
            (today,),
        ).fetchall()

        per_operator = {}
        for r in canceled_rows:
            if not _index.is_bus_route(r["route_id"]):
                continue
            if r["start_time"] and r["start_time"] > now_time_str:
                continue  # vooraf aangekondigde uitval voor een vertrektijd die nog moet komen
            operator = (_index.route_info(r["route_id"]) or {}).get("operator", "Onbekend")
            op = per_operator.setdefault(operator, {"canceled": 0, "ran": 0})
            op["canceled"] += r["cnt"]
        for r in ran_rows:
            if not _index.is_bus_route(r["route_id"]):
                continue
            operator = (_index.route_info(r["route_id"]) or {}).get("operator", "Onbekend")
            op = per_operator.setdefault(operator, {"canceled": 0, "ran": 0})
            op["ran"] += r["cnt"]

        today_display = time.strftime("%d-%m-%Y", time.localtime(now))
        for operator, a in per_operator.items():
            total = a["canceled"] + a["ran"]
            guid = f"cancel-alert-{operator}-{today}"
            if total < CANCELLATION_ALERT_MIN_TRIPS:
                continue
            pct = 100.0 * a["canceled"] / total
            # Bewust GEEN _mark_rss_item_resolved() hier zoals bij rail_alert/
            # bus_alert: het uitvalpercentage van vandaag schommelt de hele
            # dag door boven en onder de grens, dus "(voorbij)" zou hier
            # constant aan/uit kunnen flipperen i.p.v. een echt afgeronde
            # gebeurtenis markeren zoals bij een storing die stopt.
            if pct <= CANCELLATION_ALERT_THRESHOLD_PCT:
                continue
            title = f"Verhoogd uitvalpercentage {operator}: {pct:.1f}% ({today_display})"
            description = (
                f"Bij {operator} is vandaag {pct:.1f}% van de busritten uitgevallen. "
                "Klik hier voor meer. Let op: data kunnen licht afwijken van precieze "
                "cijfers. Gebruik bij evt. berichtgeving geen exacte percentages."
            )
            conn.execute(
                """INSERT OR IGNORE INTO rss_feed_items
                   (guid, kind, title, description, pub_date, created_at)
                   VALUES (:guid, 'cancellation', :title, :description, :now, :now)""",
                {"guid": guid, "title": title, "description": description, "now": now},
            )
        conn.commit()
    except Exception:
        print("[collector] fout bij controleren uitval-signalering:")
        traceback.print_exc()
    finally:
        conn.close()


def fetch_liften_job():
    """Status van de liften op NS-stations in de provincie Utrecht (zie
    ns_liften.py). Alleen een wissel van status wordt in lift_wissels gezet,
    zodat we kunnen zien hoe lang een lift al buiten werking is."""
    api_key = os.environ.get("NS_API_KEY")
    if not api_key:
        return
    now = _now()
    conn = db.get_conn()
    try:
        liften = fetch_utrecht_liften(api_key)
        bekend = {r["lift_id"]: r for r in conn.execute("SELECT lift_id, status, active FROM liften")}
        for l in liften:
            oud = bekend.get(l["lift_id"])
            if oud is None:
                # Eerste keer gezien: begin van de meting, geen wissel.
                conn.execute(
                    """INSERT INTO liften (lift_id, station_code, station_naam, naam, lat, lng,
                                           status, status_sinds, first_seen, last_seen, active)
                       VALUES (:lift_id, :station_code, :station_naam, :naam, :lat, :lng,
                               :status, :now, :now, :now, 1)""",
                    {**l, "now": now},
                )
                continue
            if oud["status"] != l["status"]:
                conn.execute(
                    "INSERT INTO lift_wissels (lift_id, ts, oude_status, nieuwe_status) VALUES (?, ?, ?, ?)",
                    (l["lift_id"], now, oud["status"], l["status"]),
                )
                conn.execute("UPDATE liften SET status=?, status_sinds=? WHERE lift_id=?",
                             (l["status"], now, l["lift_id"]))
            conn.execute(
                """UPDATE liften SET station_code=:station_code, station_naam=:station_naam, naam=:naam,
                       lat=:lat, lng=:lng, last_seen=:now, active=1 WHERE lift_id=:lift_id""",
                {**l, "now": now},
            )
        gezien = {l["lift_id"] for l in liften}
        for lift_id, r in bekend.items():
            if lift_id not in gezien and r["active"]:
                conn.execute("UPDATE liften SET active=0 WHERE lift_id=?", (lift_id,))
        conn.commit()
    except Exception:
        print("[collector] fout bij ophalen liften:")
        traceback.print_exc()
    finally:
        conn.close()


def start_scheduler():
    db.init_db()
    scheduler = BackgroundScheduler()
    scheduler.add_job(collect_once, "interval", seconds=FETCH_INTERVAL_SECONDS, id="collect", max_instances=1,
                      next_run_time=dt.datetime.now().astimezone() + dt.timedelta(seconds=COLLECT_STARTUP_DELAY_SECONDS))
    scheduler.add_job(rollup_completed_days, "interval", hours=1, id="rollup", max_instances=1)
    scheduler.add_job(rollup_schedule_gap, "interval", hours=1, id="schedule_gap_rollup", max_instances=1)
    scheduler.add_job(cleanup_old_data, "interval", hours=6, id="cleanup", max_instances=1)
    # vacuum_db() is bewust niet meer gescheduled: de dagelijkse VACUUM
    # vereist tijdelijk ~evenveel vrije schijfruimte als de database groot
    # is en faalde daardoor elke dag met "disk is full", wat cleanup/collect
    # meesleepte in "database is locked"-fouten. Handmatig te draaien zodra
    # er genoeg vrije schijfruimte is.
    # 5 minuten na de cache-boundary in server.py (TRENDS_REFRESH_HOUR:MINUTE
    # = 03:30) zodat er geen twijfel is of die grens al gepasseerd is.
    scheduler.add_job(warm_trends_cache, "cron", hour=3, minute=35, id="warm_trends", max_instances=1)
    scheduler.add_job(detect_strike_days_job, "interval", hours=1, id="stakingsdagen", max_instances=1,
                      next_run_time=dt.datetime.now().astimezone() + dt.timedelta(minutes=3))
    scheduler.add_job(warm_dashboard_stats, "interval", minutes=20, id="warm_stats", max_instances=1,
                      next_run_time=dt.datetime.now().astimezone() + dt.timedelta(minutes=2))
    scheduler.add_job(backup_history, "cron", hour=4, minute=15, id="backup", max_instances=1)
    scheduler.add_job(fetch_rail_alerts_job, "interval", minutes=2, id="rail_alerts", max_instances=1)
    scheduler.add_job(fetch_liften_job, "interval", minutes=10, id="liften", max_instances=1)
    scheduler.add_job(check_cancellation_alerts_job, "interval", minutes=5, id="cancellation_alerts", max_instances=1)
    scheduler.add_job(fetch_road_situations_job, "interval", minutes=5, id="road_situations", max_instances=1)
    # Weer, waarschuwingen en luchtkwaliteit komen sinds 2 okt 2026 lokaal van de DVZ RSS-bridge.
    scheduler.add_job(fetch_knmi_warnings_job, "interval", minutes=5, id="knmi_warnings", max_instances=1)
    scheduler.add_job(fetch_knmi_weather_job, "interval", minutes=5, id="knmi_weather", max_instances=1)
    scheduler.add_job(fetch_air_quality_job, "interval", minutes=10, id="air_quality", max_instances=1)
    scheduler.start()
    # Meteen een eerste keer ophalen bij opstarten, niet pas na 30s wachten -- behalve
    # OVapi (collect_once): die wacht COLLECT_STARTUP_DELAY_SECONDS, zie aldaar.
    fetch_rail_alerts_job()
    fetch_liften_job()
    check_cancellation_alerts_job()
    fetch_road_situations_job()
    fetch_knmi_warnings_job()
    fetch_knmi_weather_job()
    fetch_air_quality_job()
    # Idem voor de rollup -- anders duurt het tot een uur voordat /trends
    # voordeel heeft van de nieuwe dagstatistieken. Veilig om hier synchroon
    # te doen: rollup_completed_days() verwerkt hooguit RETENTION_DAYS dagen
    # in kleine, losse transacties (zie aldaar), dus dit blokkeert hoogstens
    # een paar korte lock-vensters i.p.v. een enkele, minutenlange transactie.
    rollup_completed_days()
    rollup_schedule_gap()
    return scheduler
