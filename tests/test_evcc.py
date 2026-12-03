import asyncio
import json
from datetime import UTC, datetime

import httpx
import pytest

from skoda_mate import costs, evcc, messages, recorder, schema
from skoda_mate.store import set_setting

from .fixtures import VIN
from .helpers import client_for, make_app, sign_up

TARIFF = {**costs.DEFAULT_TARIFF, "home_kwh": 0.26, "evcc": {"feedin_kwh": None}}  # evcc module on
OFF = {**TARIFF, "evcc": None}  # evcc module off

# Shaped like evcc's GET /api/sessions (nanosecond timestamps with a local offset, as evcc writes them).
SESSIONS = [
    {"id": 308, "created": "2026-11-25T17:58:02.823774949+01:00", "finished": "2026-11-26T12:41:32.762919009+01:00",
     "vehicle": " Skoda Enyaq 60", "chargedEnergy": 22.858, "solarPercentage": 94.44, "price": 2.06, "pricePerKWh": 0.0901},
    {"id": 307, "created": "2026-11-25T14:52:32.8+01:00", "finished": "2026-11-25T15:13:03.0+01:00",
     "vehicle": " Skoda Enyaq 60", "chargedEnergy": 3.04, "solarPercentage": 0, "price": 0.797, "pricePerKWh": 0.2622},
    {"id": 1, "created": "2026-11-25T18:00:00+01:00", "finished": "2026-11-25T19:00:00+01:00",
     "vehicle": "Guest car", "chargedEnergy": 5.0, "solarPercentage": 0, "price": 1.3},
    {"id": 2, "created": "2026-11-20T10:00:00+01:00", "finished": "2026-11-20T10:01:00+01:00",
     "vehicle": " Skoda Enyaq 60", "chargedEnergy": 0, "price": 0},
]
NOW = datetime(2026, 11, 26, 13, 0, tzinfo=UTC)


def fake_evcc(state=None, sessions=None):
    """A MockTransport handler for evcc's two read endpoints: /api/state (STATE by default) and /api/sessions."""
    def handler(request: httpx.Request):
        if request.url.path == "/api/state":
            return httpx.Response(200, json=STATE if state is None else state)
        return httpx.Response(200, json=SESSIONS if sessions is None else sessions)
    return handler


def db_with_charges():
    conn = schema.connect(":memory:")
    vid = recorder.upsert_vehicle(conn, VIN, battery_kwh=58.0)
    for start, end, kwh, kind in (("2026-11-25T16:59:26+00:00", "2026-11-26T11:57:21+00:00", 42.99, "AC"),
                                  ("2026-11-25T13:54:20+00:00", "2026-11-25T14:14:22+00:00", 2.23, "AC"),
                                  ("2026-11-24T09:00:00+00:00", "2026-11-24T09:40:00+00:00", 30.0, "DC")):
        conn.execute("INSERT INTO charges (vehicle_id, started_at, ended_at, energy_kwh, charge_type) VALUES (?,?,?,?,?)",
                     (vid, start, end, kwh, kind))
    conn.commit()
    return conn, vid


def charges(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM charges ORDER BY started_at DESC")]


def enyaq(conn):
    """The sessions as the sync hands them over with the car linked to evcc's " Skoda Enyaq 60"."""
    vid = conn.execute("SELECT MIN(id) FROM vehicles").fetchone()[0]
    return evcc.for_vehicles(evcc.parse_sessions(SESSIONS), {vid: "Skoda Enyaq 60"})


def test_parse_sessions_reads_nanoseconds_drops_empty_and_keeps_the_vehicle():
    all_ = evcc.parse_sessions(SESSIONS)
    assert [s["id"] for s in all_] == [308, 307, 1]  # the session without energy is gone
    assert all_[0]["start"] == datetime(2026, 11, 25, 16, 58, 2, 823774, tzinfo=UTC)
    assert [s["vehicle"] for s in all_] == ["Skoda Enyaq 60", "Skoda Enyaq 60", "Guest car"]
    assert evcc.parse_sessions({"result": SESSIONS[:1]})[0]["id"] == 308  # older evcc wraps answers
    running = evcc.parse_sessions([{**SESSIONS[0], "finished": "0001-01-01T00:00:00Z"}])
    assert running[0]["end"] is None
    with pytest.raises(ValueError):
        evcc.parse_sessions({"error": "nope"})


def test_assign_prices_each_home_charge_from_the_session_it_overlaps_most():
    conn, _ = db_with_charges()
    assert evcc.assign(conn, enyaq(conn), now=NOW) == 2
    night, short, dc = charges(conn)
    assert night["evcc_sessions"] == 1 and night["evcc_kwh"] == 22.858 and night["evcc_solar_pct"] == 94.4
    assert short["evcc_cost"] == 0.797 and dc["evcc_sessions"] is None  # DC is never the home wallbox
    c = costs.charge_cost(night, TARIFF)
    assert c == {"amount": 2.06, "kind": "home", "basis": "evcc"}  # not 42.99 kWh x 0.26
    # A charge marked Public by hand is not given a wallbox session, and a manual cost still wins.
    conn.execute("UPDATE charges SET place_kind='public' WHERE id=?", (short["id"],))
    conn.execute("UPDATE charges SET cost_manual=5 WHERE id=?", (night["id"],))
    evcc.assign(conn, enyaq(conn), now=NOW)
    night, short, _ = charges(conn)
    assert short["evcc_sessions"] is None and costs.charge_cost(night, TARIFF)["basis"] == "manual"


def test_assign_sums_several_sessions_and_clears_stale_matches():
    conn, _ = db_with_charges()
    conn.execute("UPDATE charges SET started_at='2026-11-25T13:00:00+00:00' WHERE energy_kwh=42.99")  # one wide window
    conn.execute("DELETE FROM charges WHERE energy_kwh=2.23")
    evcc.assign(conn, enyaq(conn), now=NOW)
    wide = charges(conn)[0]
    assert wide["evcc_sessions"] == 2 and wide["evcc_cost"] == pytest.approx(2.857)
    assert wide["evcc_solar_pct"] == pytest.approx(94.44 * 22.858 / (22.858 + 3.04), abs=0.1)  # energy-weighted
    evcc.assign(conn, [], now=NOW)
    assert charges(conn)[0]["evcc_sessions"] == 2  # an empty answer (evcc reset, new database) wipes nothing
    later = [{**enyaq(conn)[0], "start": datetime(2026, 11, 26, 12, 40, tzinfo=UTC), "end": datetime(2026, 11, 26, 12, 50, tzinfo=UTC)}]
    evcc.assign(conn, later, now=NOW)
    assert charges(conn)[0]["evcc_sessions"] == 2  # older than anything evcc still reports: kept
    earlier = [{**enyaq(conn)[0], "start": datetime(2026, 11, 25, 10, 0, tzinfo=UTC), "end": datetime(2026, 11, 25, 10, 20, tzinfo=UTC)}]
    evcc.assign(conn, earlier, now=NOW)
    assert charges(conn)[0]["evcc_sessions"] is None  # inside the reported span and no longer matched: cleared


def test_a_feed_in_tariff_set_in_mate_reprices_the_solar_share():
    conn, _ = db_with_charges()
    evcc.assign(conn, enyaq(conn), now=NOW)
    night = charges(conn)[0]  # 22.858 kWh, 94.4 % solar, evcc says 2.06
    assert costs.charge_cost(night, TARIFF)["amount"] == 2.06  # no feed-in set: evcc's own price
    # Only the solar share is repriced: evcc's grid price (dynamic tariffs included) stays as evcc metered it.
    t = {**TARIFF, "evcc": {"feedin_kwh": 0.0794, "evcc_feedin_kwh": None}}  # evcc without a feed-in tariff: solar at 0
    assert costs.charge_cost(night, t) == {"amount": round(2.06 + 22.858 * 0.944 * 0.0794, 2), "kind": "home", "basis": "evcc"}
    t = {**TARIFF, "evcc": {"feedin_kwh": 0.0794, "evcc_feedin_kwh": 0.08}}  # evcc's 0.08 out, Mate's 0.0794 in
    assert costs.charge_cost(night, t)["amount"] == round(2.06 + 22.858 * 0.944 * (0.0794 - 0.08), 2)
    assert costs.charge_cost({**night, "cost_manual": 4.0}, t)["amount"] == 4.0  # manual still wins


def test_evccs_metered_price_beats_the_home_places_flat_rate():
    conn, _ = db_with_charges()
    evcc.assign(conn, enyaq(conn), now=NOW)
    night = charges(conn)[0]
    home = {"kind": "home", "price_kwh": 0.30}
    assert costs.charge_cost(night, TARIFF, home) == {"amount": 2.06, "kind": "home", "basis": "evcc"}
    assert costs.charge_cost(night, OFF, home) == {"amount": round(42.99 * 0.30, 2), "kind": "home", "basis": "place"}


def test_without_evcc_no_charge_is_priced_or_placed_from_solar_data():
    conn, _ = db_with_charges()
    evcc.assign(conn, enyaq(conn), now=NOW)
    night = charges(conn)[0]
    assert costs.charge_cost(night, OFF) == {"amount": round(42.99 * 0.26, 2), "kind": "unknown", "basis": "tariff-guess"}
    evcc.clear_when_off(conn)  # at start, evcc not set up: the solar figures are gone
    assert charges(conn)[0]["evcc_sessions"] is None


def test_feed_in_tariff_lives_in_the_evcc_settings():
    assert evcc.clean_config({"feedin_kwh": "0.08"}) == {"feedin_kwh": 0.08}
    assert evcc.clean_config({"feedin_kwh": ""}) == {"feedin_kwh": None}
    with pytest.raises(ValueError):
        evcc.clean_config({"feedin_kwh": 1001})
    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(fake_evcc(sessions=[]))
    with client_for(app) as c:
        sign_up(c)
        assert c.get("/api/settings").json()["tariff"]["evcc"] is None  # off: Mate prices nothing from solar
        assert c.put("/api/settings", json={"tariff": {"feedin_kwh": 0.08}}).json()["tariff"]["evcc"] is None  # not a tariff field
        r = c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070", "feedin_kwh": 0.08}).json()
        assert r["config"]["feedin_kwh"] == 0.08 and c.get("/api/settings").json()["tariff"]["evcc"]["feedin_kwh"] == 0.08
        assert c.put("/api/evcc", json={"feedin_kwh": ""}).json()["config"] == {"enabled": True, "url": "http://evcc.local:7070", "vehicles": {}, "vehicle": "", "feedin_kwh": None}
        assert "evcc" not in json.loads(conn.execute("SELECT value FROM settings WHERE key='tariff'").fetchone()[0])


@pytest.mark.parametrize("url", ["ftp://x", "192.168.1.5:7070", "http://user:pw@evcc:7070", "http://evcc/?a=1"])
def test_clean_config_rejects_odd_addresses(url):
    with pytest.raises(ValueError):
        evcc.clean_config({"url": url})


def test_clean_config_trims_the_dashboard_hash():
    assert evcc.clean_config({"url": " http://192.168.170.15:7070/#/ "})["url"] == "http://192.168.170.15:7070"


def test_settings_api_saves_syncs_and_switches_off():
    seen = []
    serve = fake_evcc()

    def handler(request: httpx.Request):
        seen.append(str(request.url))
        return serve(request)

    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(handler)
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        conn.execute("INSERT INTO charges (vehicle_id, started_at, ended_at, energy_kwh, charge_type) VALUES (?,?,?,?,?)",
                     (vid, "2026-11-25T16:59:26+00:00", "2026-11-26T11:57:21+00:00", 42.99, "AC"))
        conn.commit()
        assert c.get("/api/evcc").json()["status"]["state"] == "disabled"
        assert c.put("/api/evcc", json={"enabled": True}).status_code == 400  # no address yet
        r = c.put("/api/evcc", json={"enabled": True, "url": "http://192.168.170.15:7070/#/", "vehicles": {str(vid): "Skoda Enyaq 60"}}).json()
        assert "http://192.168.170.15:7070/api/sessions" in seen
        assert r["status"]["state"] == "ok" and r["status"]["matched"] == 1 and r["status"]["sessions"] == 2  # the guest's is left out
        assert (r["status"]["version"], r["status"]["site"]) == ("0.319.1", "Zu Hause")  # who answered, next to Connected
        ch = c.get(f"/api/vehicles/{vid}/charges").json()["items"][0]
        assert ch["cost"] == 2.06 and ch["cost_basis"] == "evcc" and ch["evcc_solar_pct"] == 94.4
        assert json.loads(conn.execute("SELECT value FROM settings WHERE key='evcc'").fetchone()[0])["vehicles"] == {str(vid): "Skoda Enyaq 60"}
        r = c.put("/api/evcc", json={"enabled": False}).json()
        assert r["status"]["state"] == "disabled"
        assert c.get(f"/api/vehicles/{vid}/charges").json()["items"][0]["cost_basis"] == "tariff-guess"  # no home set


def test_a_failing_evcc_is_reported_and_keeps_the_last_prices():
    state = {"fail": False}
    serve = fake_evcc()

    def handler(request):
        return httpx.Response(500) if state["fail"] else serve(request)

    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(handler)
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        conn.execute("INSERT INTO charges (vehicle_id, started_at, ended_at, energy_kwh, charge_type) VALUES (?,?,?,?,?)",
                     (vid, "2026-11-25T16:59:26+00:00", "2026-11-26T11:57:21+00:00", 42.99, "AC"))
        conn.commit()
        c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070"})
        state["fail"] = True
        r = c.post("/api/evcc/sync").json()
        assert r["status"]["state"] == "error" and "500" in r["status"]["error"]
        assert c.get(f"/api/vehicles/{vid}/charges").json()["items"][0]["cost_basis"] == "evcc"


@pytest.mark.parametrize("state", [{"loadpoints": []}, {"version": ""}, [], "<html>"])
def test_a_server_that_is_not_evcc_is_not_connected(state):
    """Something answers at the address, but without evcc's version in its state: an error, and no sessions are read."""
    seen = []
    serve = fake_evcc(state=state)

    def handler(request):
        seen.append(request.url.path)
        return serve(request)

    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(handler)
    with client_for(app) as c:
        sign_up(c)
        st = c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070"}).json()["status"]
        assert st["state"] == "error" and st["version"] is None and "/api/sessions" not in seen
        assert st["error_i18n"]["message"] in (messages.EVCC_NOT_EVCC, messages.EVCC_NO_STATE)  # a template: translatable

# Shaped like evcc 0.3xx GET /api/state: its version and site, two loadpoints, the car on the second, its SoC settings.
STATE = {"version": "0.319.1", "siteTitle": "Zu Hause", "apiReady": True, "loadpoints": [
    {"title": "Carport", "mode": "off", "connected": False, "charging": False, "vehicleTitle": "Guest car"},
    {"title": "Garage", "mode": "smart", "connected": True, "charging": False, "vehicleTitle": " Skoda Enyaq 60",
     "vehicleName": "db:16", "limitSoc": 0, "effectiveLimitSoc": 80, "effectiveMinSoc": 50}],
    "vehicles": {"db:16": {"title": " Skoda Enyaq 60", "minSoc": 50, "limitSoc": 80}}}


def evcc_app():
    """An app with evcc set up against a fake evcc that keeps the loadpoint modes and SoC settings it is sent."""
    state = json.loads(json.dumps(STATE))
    posts = []

    def handler(request: httpx.Request):
        path = request.url.path
        if request.method == "POST" and path.startswith("/api/loadpoints/"):
            _, _, _, n, what, value = path.split("/")
            lp = state["loadpoints"][int(n) - 1]
            if what == "limitsoc":
                posts.append((int(n), what, int(value)))
                lp["limitSoc"] = lp["effectiveLimitSoc"] = int(value)
            else:
                posts.append((int(n), value))
                lp["mode"] = value
            return httpx.Response(200, json=value)
        if request.method == "POST" and path.startswith("/api/vehicles/"):
            _, _, _, name, what, value = path.split("/")
            posts.append((name, what, int(value)))
            state["vehicles"][name]["minSoc"] = int(value)
            return httpx.Response(200, json=value)
        if path == "/api/state":
            return httpx.Response(200, json=state)
        return httpx.Response(200, json=[])

    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(handler)
    return app, conn, posts


def test_the_sync_reads_evccs_feed_in_tariff_for_the_prices_page():
    app, conn, _ = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        r = c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070"}).json()
        assert r["status"]["feedin_kwh"] is None  # this evcc has no feed-in tariff
    assert evcc.feedin_of({"tariffFeedIn": 0.08}) == 0.08 and evcc.feedin_of({"tariffFeedIn": "x"}) is None
    assert evcc.feedin_of({}) is None and evcc.feedin_of({"tariffFeedIn": 1001}) is None
    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json={**STATE, "tariffFeedIn": 0.08} if r.url.path == "/api/state" else SESSIONS))
    with client_for(app) as c:
        sign_up(c)
        r = c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070"}).json()
        assert r["status"]["feedin_kwh"] == 0.08 and r["config"]["feedin_kwh"] is None  # read, not an override
        assert c.get("/api/settings").json()["tariff"]["evcc"] == {"feedin_kwh": None, "evcc_feedin_kwh": 0.08}  # evcc's own prices count


def test_the_sync_lists_evccs_vehicles_for_the_settings_dropdown():
    state = {**STATE, "vehicles": {"db:16": {"title": " Skoda Enyaq 60"}, "db:3": {"title": "Oma's Zoe"}, "ev": {}}}
    assert evcc.vehicles_of(state) == ["Oma's Zoe", "Skoda Enyaq 60", "ev"]  # trimmed titles, the name when there is none
    assert evcc.vehicles_of({}) == [] and evcc.vehicles_of({"vehicles": "x"}) == []
    app, conn = make_app()
    app.state.ctx.evcc.transport = httpx.MockTransport(
        lambda r: httpx.Response(200, json=state if r.url.path == "/api/state" else SESSIONS))
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        assert c.get("/api/evcc").json()["status"]["vehicles"] == []  # nothing before evcc is reached
        r = c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070"}).json()
        assert r["status"]["vehicles"] == ["Oma's Zoe", "Skoda Enyaq 60", "ev"]
        assert r["cars"] == [{"id": vid, "name": None, "vin": VIN}] and r["map"] == {}  # one row per car, nothing linked
        r = c.put("/api/evcc", json={"vehicles": {str(vid): "Skoda Enyaq 60"}}).json()  # a title picked from the list
        assert r["map"] == {str(vid): "Skoda Enyaq 60"} and r["status"]["sessions"] == 2
        assert c.get(f"/api/evcc/loadpoint?vehicle_id={vid}").json()["title"] == "Garage"


def test_charge_mode_is_hidden_without_evcc_and_marks_the_active_mode():
    app, conn, posts = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        assert c.get(f"/api/evcc/loadpoint?vehicle_id={vid}").json() == {"available": False}
        assert c.post("/api/evcc/loadpoint/mode", json={"mode": "now"}).status_code == 400 and posts == []
        c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070", "vehicles": {str(vid): "Skoda Enyaq 60"}})
        lp = c.get(f"/api/evcc/loadpoint?vehicle_id={vid}").json()
        assert lp == {"available": True, "error": None, "error_i18n": None, "modes": ["off", "smart", "now"], "vehicle": "Skoda Enyaq 60", "at_wallbox": True,
                      "id": 2, "title": "Garage", "mode": "smart", "connected": True, "charging": False,
                      "limit_soc": 80, "min_soc": 50, "vehicle_name": "db:16"}  # the Enyaq's loadpoint, Smart active


def test_target_and_min_soc_go_straight_to_evcc_in_steps_of_five():
    """Ziel-SoC is evcc's session limit at the loadpoint, Min-SoC the evcc vehicle's minimum: no Škoda request."""
    app, conn, posts = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070", "vehicles": {str(vid): "Skoda Enyaq 60"}})
        r = c.post("/api/evcc/loadpoint/soc", json={"kind": "limit", "soc": 90, "vehicle_id": vid})
        assert r.status_code == 200 and r.json()["limit_soc"] == 90 and posts == [(2, "limitsoc", 90)]
        r = c.post("/api/evcc/loadpoint/soc", json={"kind": "min", "soc": 30, "vehicle_id": vid})
        assert r.status_code == 200 and r.json()["min_soc"] == 30 and posts[-1] == ("db:16", "minsoc", 30)
        assert c.post("/api/evcc/loadpoint/soc", json={"kind": "min", "soc": 0, "vehicle_id": vid}).json()["min_soc"] == 0  # no minimum
        for bad in ({"kind": "limit", "soc": 82}, {"kind": "limit", "soc": 15}, {"kind": "min", "soc": 105}, {"kind": "max", "soc": 80}):
            assert c.post("/api/evcc/loadpoint/soc", json={**bad, "vehicle_id": vid}).status_code == 400
        assert len(posts) == 3  # nothing invalid reached evcc
        ev = [e[0] for e in conn.execute("SELECT detail FROM events WHERE vehicle_id=? AND kind='command' ORDER BY id", (vid,))]
        assert ev[:3] == ["evcc_limit_soc:90 sent", "evcc_min_soc:30 sent", "evcc_min_soc:0 sent"]


def test_min_soc_needs_the_vehicle_evcc_sees_at_the_wallbox():
    lp = evcc.pick_loadpoint({"loadpoints": [{"title": "Garage", "effectiveLimitSoc": 0, "limitSoc": 0}]})
    assert lp is not None and lp["vehicle_name"] is None and lp["min_soc"] is None and lp["limit_soc"] is None


def test_an_evcc_that_is_still_starting_is_not_connected_yet():
    with pytest.raises(ValueError, match="starting up"):
        evcc.identity_of({"version": "0.320.0", "apiReady": False})
    assert evcc.identity_of({"version": "0.199.0"})["version"] == "0.199.0"  # older evcc: no apiReady at all


def test_switching_the_charge_mode_posts_to_evccs_loadpoint_and_logs_it():
    app, conn, posts = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070", "vehicles": {str(vid): "Skoda Enyaq 60"}})
        r = c.post("/api/evcc/loadpoint/mode", json={"mode": "now", "vehicle_id": vid})
        assert r.status_code == 200 and r.json()["mode"] == "now" and posts == [(2, "now")]
        assert c.post("/api/evcc/loadpoint/mode", json={"mode": "pv"}).status_code == 400 and posts == [(2, "now")]
        ev = conn.execute("SELECT detail FROM events WHERE vehicle_id=? AND kind='command'", (vid,)).fetchall()
        assert [e[0] for e in ev] == ["evcc_mode_now sent"]  # the Events page shows it as "evcc charge mode: Fast"


VIN2 = "TMBJB9NY5RF888888"


def test_a_fleet_maps_each_car_to_its_evcc_vehicle():
    """Two Škodas and a guest at the same wallbox: each session goes to its own car's charge, the guest's to none."""
    conn = schema.connect(":memory:")
    a, b = recorder.upsert_vehicle(conn, VIN), recorder.upsert_vehicle(conn, VIN2)
    for vid in (a, b):  # both cars have a charge in the same window
        conn.execute("INSERT INTO charges (vehicle_id, started_at, ended_at, energy_kwh, charge_type) VALUES (?,?,?,?,?)",
                     (vid, "2026-11-25T13:00:00+00:00", "2026-11-26T12:00:00+00:00", 20.0, "AC"))
    sessions = evcc.parse_sessions([{**SESSIONS[0], "vehicle": "Firma 1"}, {**SESSIONS[1], "vehicle": "Firma 10"},
                                    {**SESSIONS[2], "vehicle": "Guest car"}])
    linked = evcc.for_vehicles(sessions, {a: "Firma 1", b: "Firma 10"})  # exact names: "Firma 1" is not "Firma 10"
    assert [(s["id"], s["vid"]) for s in linked] == [(308, a), (307, b)]
    assert evcc.assign(conn, linked, now=NOW) == 2
    got = {r["vehicle_id"]: r["evcc_cost"] for r in conn.execute("SELECT vehicle_id, evcc_cost FROM charges")}
    assert got == {a: 2.06, b: 0.797}
    assert [s["vid"] for s in evcc.for_vehicles(sessions, {})] == [None, None, None]  # nothing linked: every session counts


def test_charge_mode_follows_the_car_and_never_switches_another_cars_wallbox():
    app, conn, posts = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        a, b, c3 = (recorder.upsert_vehicle(conn, v) for v in (VIN, VIN2, "TMBJB9NY5RF777777"))
        r = c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070",
                                     "vehicles": {str(a): "Skoda Enyaq 60", str(b): "Firmenwagen 2"}})
        assert r.status_code == 200
        assert c.get(f"/api/evcc/loadpoint?vehicle_id={a}").json()["title"] == "Garage"
        away = c.get(f"/api/evcc/loadpoint?vehicle_id={b}").json()  # linked, but at none of evcc's wallboxes
        assert away["available"] and away["at_wallbox"] is False and "id" not in away
        assert c.post("/api/evcc/loadpoint/mode", json={"mode": "now", "vehicle_id": b}).status_code == 400 and posts == []
        assert c.get(f"/api/evcc/loadpoint?vehicle_id={c3}").json() == {"available": False}  # not linked: no control
        bad = c.put("/api/evcc", json={"vehicles": {str(a): "Skoda Enyaq 60", str(b): " skoda enyaq 60"}})
        assert bad.status_code == 400 and "one car only" in bad.json()["detail"]
        assert c.put("/api/evcc", json={"vehicles": {"999": "Skoda Enyaq 60"}}).status_code == 400  # no such car


def test_an_older_single_vehicle_filter_still_links_the_first_car():
    app, conn, _ = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        set_setting(conn, "evcc", json.dumps({"enabled": True, "url": "http://evcc.local:7070", "vehicle": "Enyaq"}))
        set_setting(conn, "evcc_status", json.dumps({"vehicles": ["Skoda Enyaq 60", "Guest car"]}))
        conn.commit()
        assert evcc.vehicle_map(conn) == {vid: "Skoda Enyaq 60"}  # the evcc title the old filter named
        assert c.get("/api/evcc").json()["map"] == {str(vid): "Skoda Enyaq 60"}
        r = c.put("/api/evcc", json={"vehicles": {str(vid): "Skoda Enyaq 60"}}).json()  # saving makes it a real link
        assert r["config"]["vehicle"] == "" and r["config"]["vehicles"] == {str(vid): "Skoda Enyaq 60"}


def test_an_evcc_session_never_moves_a_charge_away_from_home_to_home():
    """Review #70: nothing linked, a guest's session at home must not price your car's charge at work at the same time."""
    conn, vid = db_with_charges()
    conn.execute("INSERT INTO geofences (kind, name, lat, lon, radius_m) VALUES ('place', 'Work', 52.5, 13.4, 150)")
    work = conn.execute("SELECT id FROM geofences WHERE name='Work'").fetchone()[0]
    night, short, _ = charges(conn)
    conn.execute("UPDATE charges SET geofence_id=? WHERE id=?", (work, night["id"]))  # linked to a place that is not home
    set_setting(conn, "tariff", json.dumps({"home_lat": 52.78, "home_lon": 9.24}))
    conn.execute("UPDATE charges SET lat=52.5, lon=13.4 WHERE id=?", (short["id"],))  # away from home, no place linked
    conn.commit()
    guest = evcc.for_vehicles(evcc.parse_sessions(SESSIONS), {})  # nothing linked: every session counts
    assert evcc.assign(conn, guest, now=NOW) == 0
    assert [c["evcc_sessions"] for c in charges(conn)] == [None, None, None]
    # and a linked place that is not home beats evcc when Mate decides home or public
    assert costs.place_kind({"evcc_sessions": 1}, TARIFF, {"kind": "place"}) == "public"
    assert costs.place_kind({"evcc_sessions": 1}, TARIFF) == "home"


def test_without_a_linked_car_mate_never_guesses_between_several_wallboxes():
    """Review #70: two wallboxes and no car linked: no controls at all, so the other wallbox is never switched."""
    app, conn, _ = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070"})
        assert c.get(f"/api/evcc/loadpoint?vehicle_id={vid}").json() == {"available": False}
        assert c.post("/api/evcc/loadpoint/mode", json={"mode": "now", "vehicle_id": vid}).status_code == 400
    one = {**STATE, "loadpoints": STATE["loadpoints"][1:]}  # evcc's only wallbox: that one is the car's
    assert evcc.pick_loadpoint(one)["title"] == "Garage" and evcc.pick_loadpoint(STATE) is None


def test_an_unknown_charge_mode_never_reaches_the_event_log():
    app, conn, _ = evcc_app()
    with client_for(app) as c:
        sign_up(c)
        vid = recorder.upsert_vehicle(conn, VIN)
        c.put("/api/evcc", json={"enabled": True, "url": "http://evcc.local:7070", "vehicles": {str(vid): "Skoda Enyaq 60"}})
        assert c.post("/api/evcc/loadpoint/mode", json={"mode": "<b>x</b>", "vehicle_id": vid}).status_code == 400
        ev = [e[0] for e in conn.execute("SELECT detail FROM events WHERE vehicle_id=? AND kind='command'", (vid,))]
        assert len(ev) == 1 and ev[0].startswith("evcc_mode failed") and "<b>" not in ev[0]


def test_evcc_knows_whether_a_car_at_home_charges_so_it_need_not_be_woken():
    """poller.auto_wake asks this before waking a silent "charging" report: at home with a readable evcc, the dashboard
    shows evcc's view, so a wake-up would only cost the 12 V battery."""
    conn = schema.connect(":memory:")
    vid = recorder.upsert_vehicle(conn, VIN)
    home = (52.7868, 9.2409)
    set_setting(conn, "tariff", json.dumps({"home_lat": 52.7867, "home_lon": 9.2408, "home_radius_m": 150}))
    ok = httpx.MockTransport(fake_evcc())
    knows = lambda lat, lon, t=ok: asyncio.run(evcc.knows_charging(conn, vid, lat, lon, t))  # noqa: E731
    assert knows(*home) is False  # evcc not set up
    set_setting(conn, "evcc", json.dumps({"enabled": True, "url": "http://evcc.local:7070", "vehicles": {str(vid): "Skoda Enyaq 60"}}))
    assert knows(*home) is True
    assert knows(52.5, 13.4) is False  # away from home evcc knows nothing about the car
    assert knows(None, None) is False  # no position: no guess
    down = httpx.MockTransport(lambda request: httpx.Response(503))
    assert knows(*home, t=down) is False  # evcc unreadable: the car's own rule applies
    set_setting(conn, "evcc", json.dumps({"enabled": True, "url": "http://evcc.local:7070", "vehicles": {str(vid): "Someone else"}}))
    assert knows(*home) is False  # the linked evcc vehicle is at none of evcc's wallboxes
