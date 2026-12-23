"""Code oranje die pas later ingaat terwijl er al (of eerst) een lichtere kleur geldt."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app import collector


def _w(oranje_over_uur, eerder=True):
    nu = datetime.now(timezone.utc)
    oranje = (nu + timedelta(hours=oranje_over_uur)).isoformat()
    geel = {"color": "YELLOW", "color_label": "Geel", "active_from": (nu - timedelta(hours=1)).isoformat(),
            "is_current": True, "header": "Wind", "description": "Windstoten."}
    return [{"phenomenon_id": "FX", "phenomenon_label": "Wind", "color": "ORANGE", "color_label": "Oranje",
             "active_from": oranje, "is_current": oranje_over_uur <= 0, "worst_at": oranje,
             "header": "Storm", "description": "Zware windstoten.", "eerder": geel if eerder else None}]


def _geel():
    return [{**_w(1)[0], "color": "YELLOW", "color_label": "Geel", "is_current": True, "eerder": None}]


def _ronde(lijst):
    with patch.object(collector, "fetch_utrecht_warnings", return_value=lijst):
        collector.fetch_knmi_warnings_job()


def _items(temp_db):
    conn = temp_db.get_conn()
    try:
        return {r["guid"]: r for r in conn.execute("SELECT * FROM rss_feed_items")}
    finally:
        conn.close()


def test_geel_blijft_open_tot_oranje_begint(temp_db):
    _ronde(_geel())
    _ronde(_w(3))
    items = _items(temp_db)
    assert items["knmi-warning-FX-YELLOW"]["resolved_at"] is None
    oranje = items["knmi-warning-FX-ORANGE"]
    assert "vanaf" in oranje["title"] and "nu code geel (Wind)" in oranje["title"]
    assert "Nu geldt code geel." in oranje["description"]
    assert "knmi-warning-FX-ORANGE-started" not in items
    _ronde(_w(0, eerder=False))
    items = _items(temp_db)
    assert items["knmi-warning-FX-YELLOW"]["resolved_at"] is not None
    assert "knmi-warning-FX-ORANGE-started" in items


def test_api_toont_lopend_geel_en_aangekondigd_oranje(client, temp_db):
    from app import lite_server
    _ronde(_w(3))
    for data in (client.get("/api/weather-warnings").get_json(),
                 lite_server.app.test_client().get("/lite/api/weather-warnings").get_json()):
        assert [(w["color"], w["is_current"]) for w in data["warnings"]] == [("ORANGE", False), ("YELLOW", True)]
        assert data["count"] == 2
