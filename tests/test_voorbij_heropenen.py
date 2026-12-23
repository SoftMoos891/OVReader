"""Een storing die één ophaalronde ontbreekt is niet voorbij; komt ze later terug, dan gaat "(voorbij)" eraf."""
from app import collector


def test_voorbij_pas_na_tien_minuten_en_heropenen(temp_db):
    conn = temp_db.get_conn()
    conn.execute("INSERT INTO rss_feed_items (guid, kind, title, description, pub_date, created_at) VALUES ('rail-alert-x', 'rail_alert', 'Geen treinen', '', 1000, 1000)")
    kol = {r["name"]: r for r in conn.execute("PRAGMA table_info(rail_alerts)")}
    waarden = {"alert_id": "x", "first_seen": 1000, "last_seen": 1000, "active": 0}
    for n, r in kol.items():
        if n not in waarden and r["notnull"] and r["dflt_value"] is None:
            waarden[n] = ""
    conn.execute(f"INSERT INTO rail_alerts ({','.join(waarden)}) VALUES ({','.join('?' * len(waarden))})", list(waarden.values()))
    titel = lambda: conn.execute("SELECT title, resolved_at FROM rss_feed_items").fetchone()
    collector._markeer_voorbij(conn, "rail_alert", "rail_alerts", 1120)
    assert titel()["title"] == "Geen treinen"
    collector._markeer_voorbij(conn, "rail_alert", "rail_alerts", 1700)
    assert titel()["title"] == "Geen treinen (voorbij)"
    collector._heropen_rss_item(conn, "rail-alert-x")
    assert tuple(titel()) == ("Geen treinen", None)
    collector._heropen_rss_item(conn, "rail-alert-x")
    assert titel()["title"] == "Geen treinen"
    conn.close()


def test_terugblik_op_staking_is_niet_afgeblazen():
    from app.staking import _AFGEBLAZEN
    assert not _AFGEBLAZEN.search("Door de staking op 14 oktober zijn veel busritten geannuleerd")
    assert _AFGEBLAZEN.search("Staking streekvervoer 14 oktober geannuleerd")
    assert _AFGEBLAZEN.search("De staking gaat toch niet door")
