import asyncio
import json
from datetime import UTC, datetime

import pytest

from skoda_mate import commands, recorder, schema, store
from skoda_mate.client import ApiError, RateInfo
from skoda_mate.poller import AFTER_WAKE_S, AUTO_WAKE_PER_DAY, SILENT_AFTER_S, Poller

from .fixtures import BEV, TS, VIN, bev
from .helpers import Clock, FakeApi

REPORTED = datetime.fromisoformat(TS.replace("Z", "+00:00")).timestamp()  # when the fixture car last reported


def setup(responses=None, spin=""):
    clock = Clock(REPORTED + 60)  # a minute after the car's report: it is awake
    conn = schema.connect(":memory:")
    api = FakeApi(responses, clock)
    p = Poller(conn, api, spin_getter=lambda: spin, clock=clock)
    vid = recorder.upsert_vehicle(conn, VIN, "Enyaq")
    p.add_vehicle(VIN, vid)
    return p, api, conn, clock, vid


def run(coro):
    return asyncio.run(coro)


def err(status, kind, retry_after=None, remaining=None):
    return ApiError(status, kind, "x", retry_after, RateInfo(20, remaining, 100, 0))


def test_one_poll_is_one_request_and_stores_everything():
    p, api, conn, clock, vid = setup()
    assert run(p.poll(VIN))["ok"]
    assert api.calls == [("get", VIN)]  # all parts in a single request
    snap = recorder.last_snapshot(conn, vid)
    assert snap["soc"] == 55 and snap["charging"] == 1 and snap["mileage_km"] == 12345
    sec = store.load_sections(conn, vid)
    assert {"charging", "status", "position", "climate", "profiles", "info", "operations", "part_state", "raw"} <= set(sec)
    assert sec["operations"]["list"][0] == "startCharging"
    assert conn.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0] == 1
    st = p.status(VIN)
    assert st["key_expires_at"] == "2027-06-01T00:00:00Z" and st["budget"]["used"] == 1 and st["active"] is True


class Publisher:
    def __init__(self):
        self.calls = []

    def publish_state(self, *args, **kwargs):
        self.calls.append((args, kwargs))


def test_a_poll_publishes_the_profile_with_the_state():
    p, api, conn, clock, vid = setup()
    p.publisher = Publisher()
    assert run(p.poll(VIN))["ok"]
    args, kwargs = p.publisher.calls[-1]
    assert args[0] == VIN and kwargs["profile"]["drivetrain"] == "bev"
    assert kwargs["profile"]["can_charge"] is True and kwargs["profile"]["has_fuel"] is False
    assert args[1]["asleep"] is False  # reported a minute ago
    clock.advance(SILENT_AFTER_S + 60)
    run(p.poll(VIN))  # the same "charging" report, now half an hour old
    assert p.publisher.calls[-1][0][1]["asleep"] is True and p.publisher.calls[-1][0][1]["charging"] is True


def test_intervals_active_vs_idle_and_user_overrides():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))  # charging -> active
    assert p.rt[VIN].next_poll == clock.t + 300
    p.api.responses = [bev(**{"charging.status.state": "READY_FOR_CHARGING"})]
    run(p.poll(VIN))
    assert p.rt[VIN].next_poll == clock.t + 1200  # parked and quiet
    conn.execute("INSERT INTO settings(key,value) VALUES('poll_idle_s','900'),('poll_active_s','1')")
    assert p.intervals() == (900, 180)  # the floor protects the quota: 20/h cannot go faster than 180 s


def test_tick_polls_only_what_is_due():
    p, api, conn, clock, vid = setup()
    assert run(p.tick()) == 1
    assert run(p.tick()) == 0
    clock.advance(301)
    assert run(p.tick()) == 1  # active vehicle: 5 min


def test_budget_stops_background_polls_but_leaves_slots_for_commands():
    p, api, conn, clock, vid = setup()
    for _ in range(16):
        assert run(p.poll(VIN))["ok"]
    r = run(p.poll(VIN))
    assert r["kind"] == "budget" and len(api.calls) == 16  # nothing was sent
    run(p.run_command(VIN, "stop_charging"))  # still possible: the reserve
    assert api.calls[-1][2] == "stopCharging"


def test_manual_refresh_may_use_the_reserve():
    p, api, conn, clock, vid = setup()
    for _ in range(16):
        run(p.poll(VIN))
    assert run(p.poll(VIN, reason="manual"))["ok"]


def test_429_waits_for_retry_after_and_blocks_commands_too():
    p, api, conn, clock, vid = setup([err(429, "rate-limit-exceeded", retry_after=600, remaining=0)])
    r = run(p.poll(VIN))
    assert not r["ok"] and r["kind"] == "rate-limit-exceeded" and r["retryable"]
    assert p.rt[VIN].next_poll == clock.t + 600 and p.rt[VIN].budget.status()["limited"]
    with pytest.raises(commands.CommandError, match="limit"):
        run(p.run_command(VIN, "stop_charging"))
    clock.advance(601)
    p.api.responses = [BEV]
    assert run(p.poll(VIN))["ok"]


def test_vehicle_not_accepting_requests_is_retried_later_without_blocking():
    p, api, conn, clock, vid = setup([err(429, "vehicle-not-accepting-requests", retry_after=120)])
    run(p.poll(VIN))
    assert not p.rt[VIN].blocked and p.rt[VIN].next_poll == clock.t + 120


def test_key_errors_stop_polling_and_do_not_consume_quota():
    p, api, conn, clock, vid = setup([err(401, "api-key-expired")])
    run(p.poll(VIN))
    r = p.rt[VIN]
    assert r.blocked and r.error_kind == "api-key-expired" and "expired" in r.last_error
    assert r.budget.used() == 0 and conn.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0] == 0  # 401 is free
    assert run(p.tick()) == 0  # not retried
    p.reset_block()  # a new key was entered
    p.api.responses = [BEV]
    assert run(p.tick()) == 1 and not p.rt[VIN].blocked


def test_transient_errors_back_off_exponentially_and_recover():
    p, api, conn, clock, vid = setup([err(503, "http-503"), err(503, "http-503"), BEV])
    run(p.poll(VIN))
    assert p.rt[VIN].next_poll == clock.t + 120 and p.rt[VIN].budget.used() == 1  # a 5xx DOES count (docs)
    run(p.poll(VIN))
    assert p.rt[VIN].next_poll == clock.t + 240
    assert run(p.poll(VIN))["ok"] and p.rt[VIN].backoff == 60 and p.rt[VIN].last_error is None


def test_a_reading_that_cannot_be_saved_backs_off_and_keeps_nothing_half_saved(monkeypatch):
    """Regression: an exception after the request (parse, profile, recorder, save) escaped to run(), next_poll stayed
    in the past and the loop asked Škoda again every second until the polling budget was gone, showing no error."""
    p, api, conn, clock, vid = setup()

    def broken(*_a, **_k):
        raise KeyError("odd field")

    monkeypatch.setattr(store, "save_sections", broken)  # after recorder.ingest has written the snapshot
    r = run(p.poll(VIN))
    rt = p.rt[VIN]
    assert r["ok"] is False and r["kind"] == "processing" and len(api.calls) == 1
    assert rt.next_poll == clock.t + 120 and rt.failures == 1 and "odd field" in rt.last_error
    assert rt.error_kind == "processing" and p.status(VIN)["error_i18n"]["params"]["error"]
    assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 0  # rolled back, not saved later
    assert conn.execute("SELECT COUNT(*) FROM api_calls").fetchone()[0] == 1  # the request itself still counts
    clock.t += 1
    assert run(p.tick()) == 0 and len(api.calls) == 1  # no second request a second later
    monkeypatch.undo()
    clock.t += 120
    assert run(p.tick()) == 1 and rt.last_error is None and rt.failures == 0 and rt.backoff == 60


def test_network_error_does_not_consume_quota():
    p, api, conn, clock, vid = setup([ApiError(0, "network", "no route")])
    run(p.poll(VIN))
    assert p.rt[VIN].budget.used() == 0 and not p.rt[VIN].blocked and p.rt[VIN].next_poll > clock.t


def test_header_quota_is_authoritative():
    p, api, conn, clock, vid = setup()
    api.remaining = 5  # the phone app used the rest of the hour
    run(p.poll(VIN))
    assert p.rt[VIN].budget.status()["header_remaining"] == 4
    assert p.rt[VIN].budget.remaining() == 0  # 4 left, 4 reserved for commands


def test_header_with_more_room_keeps_polling_past_the_ledger():
    """Škoda's window reset mid-hour: it reports room although Mate sent 16 requests within 60 minutes."""
    p, api, conn, clock, vid = setup()
    for _ in range(10):
        assert run(p.poll(VIN))["ok"]
    api.remaining = 20  # Škoda's window starts over; the next response says 19 left
    for _ in range(6):
        assert run(p.poll(VIN))["ok"]
    assert run(p.poll(VIN))["ok"] and len(api.calls) == 17  # the ledger alone would have refused this one
    st = p.rt[VIN].budget.status()
    assert st["used"] == 17 and st["header_remaining"] == 13 and st["quota_used"] == 7


def test_command_success_is_logged_and_schedules_a_refresh():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    res = run(p.run_command(VIN, "set_charge_limit", {"percent": 70}))
    assert res["ok"] and res["status"] == 202
    assert api.calls[-1] == ("op", VIN, "setChargingLimit", {"targetStateOfChargeInPercent": 70}, {})
    c = conn.execute("SELECT * FROM commands").fetchone()
    assert c["name"] == "set_charge_limit" and c["ok"] == 1 and json.loads(c["params"]) == {"percent": 70}
    assert p.rt[VIN].next_poll <= clock.t + 45
    assert conn.execute("SELECT detail FROM events WHERE kind='command'").fetchone()[0].startswith("set_charge_limit sent")


def test_a_car_silent_while_charging_is_asked_at_the_idle_interval():
    """Asleep after charging, the car keeps its last report ("CHARGING") at Škoda: asking every 5 min changes nothing."""
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    assert p.rt[VIN].next_poll == clock.t + 300 and p.status(VIN)["asleep"] is False  # reported a minute ago
    clock.advance(SILENT_AFTER_S)  # the same report, now more than half an hour old
    run(p.poll(VIN))
    assert p.rt[VIN].next_poll == clock.t + 1200
    st = p.status(VIN)
    assert st["active"] is False and st["asleep"] is True
    assert recorder.last_snapshot(conn, vid)["charging"] == 1  # what the car reported stays as it was
    p.api.responses = [bev(**{"charging.carCapturedTimestamp": "2026-11-23T07:31:30Z"})]  # it reports again
    run(p.poll(VIN))
    assert p.rt[VIN].next_poll == clock.t + 300 and p.status(VIN)["asleep"] is False


def test_a_quiet_car_is_never_asleep():
    p, api, conn, clock, vid = setup([bev(**{"charging.status.state": "READY_FOR_CHARGING"})])
    run(p.poll(VIN))
    clock.advance(SILENT_AFTER_S + 1)
    assert p.status(VIN)["asleep"] is False  # nothing to be wrong about: parked cars report rarely anyway


def test_wake_up_sends_the_charge_mode_the_car_already_has():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    res = run(p.run_command(VIN, "wake_up"))
    assert res["ok"] and res["refresh_in"] == AFTER_WAKE_S
    assert api.calls[-1] == ("op", VIN, "setChargeMode", {"chargeMode": "MANUAL"}, {})
    assert p.rt[VIN].next_poll == clock.t + AFTER_WAKE_S  # after the minute the car usually needs, not before
    assert conn.execute("SELECT name FROM commands").fetchone()[0] == "wake_up"


def test_wake_up_reads_first_when_the_last_reading_is_old():
    """The charge mode to send again comes from the last reading. Minutes later it may have been changed in the MyŠkoda
    app; waking with the old one would undo that. So an older reading is refreshed first: 3 requests instead of 2."""
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    clock.advance(121)
    p.api.responses = [bev(**{"charging.settings.preferredChargeMode": "TIMER"})]  # changed in the app meanwhile
    res = run(p.run_command(VIN, "wake_up"))
    assert res["ok"] and res["read_first"] is True
    assert api.calls[-2] == ("get", VIN)
    assert api.calls[-1] == ("op", VIN, "setChargeMode", {"chargeMode": "TIMER"}, {})  # what the car has now


def test_wake_up_right_after_a_reading_does_not_read_again():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    clock.advance(60)
    n = len(api.calls)
    assert run(p.run_command(VIN, "wake_up"))["read_first"] is False
    assert len(api.calls) == n + 1


def test_wake_up_sends_nothing_when_the_reading_first_fails():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    clock.advance(600)
    api.responses = [err(503, "http-503")]
    res = run(p.run_command(VIN, "wake_up"))
    assert res["ok"] is False and not [c for c in api.calls if c[0] == "op"]
    assert conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0


def test_refresh_right_after_a_command_keeps_the_follow_up_reading():
    """Seen live: Refresh now 29 s after Wake up found the car still silent and moved the next reading 20 min away, so
    the report the car sent a few seconds later was never fetched."""
    p, api, conn, clock, vid = setup([bev(**{"charging.status.state": "READY_FOR_CHARGING"})])
    run(p.poll(VIN))
    run(p.run_command(VIN, "wake_up"))
    clock.advance(29)
    run(p.poll(VIN, reason="manual"))
    assert p.rt[VIN].next_poll == clock.t + AFTER_WAKE_S - 29  # the follow-up stands
    clock.advance(AFTER_WAKE_S - 29)
    assert run(p.tick()) == 1
    assert p.rt[VIN].next_poll == clock.t + 1200 and p.rt[VIN].follow_up is None  # done: the normal interval again


def auto_wake_on(conn, minutes=30):
    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('auto_wake','1'),('auto_wake_after_min',?)", (str(minutes),))


def reported(minutes_after_fixture):
    """The BEV fixture, still charging, with the charging part reported that many minutes after the fixture's time."""
    t = datetime.fromtimestamp(REPORTED + minutes_after_fixture * 60, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return bev(**{"charging.carCapturedTimestamp": t})


def test_auto_wake_is_off_unless_switched_on():
    p, api, conn, clock, vid = setup()
    run(p.tick())
    clock.advance(3600)
    run(p.tick())
    assert not [c for c in api.calls if c[0] == "op"]


def test_auto_wake_wakes_a_silent_charging_report_once():
    p, api, conn, clock, vid = setup()
    auto_wake_on(conn)
    assert run(p.tick()) == 1  # reported a minute ago: nothing to wake
    clock.advance(28 * 60)
    p.rt[VIN].next_poll = clock.t
    assert run(p.tick()) == 1  # silent for 29 min: not yet
    clock.advance(61)
    p.rt[VIN].next_poll = clock.t
    assert run(p.tick()) == 2  # the reading and the wake-up
    assert api.calls[-1] == ("op", VIN, "setChargeMode", {"chargeMode": "MANUAL"}, {})
    row = conn.execute("SELECT name, ok, source FROM commands").fetchone()
    assert tuple(row) == ("wake_up", 1, "auto")
    assert p.rt[VIN].next_poll == clock.t + AFTER_WAKE_S
    clock.advance(AFTER_WAKE_S)
    assert run(p.tick()) == 1  # the car did not answer: the same report is not woken for again
    clock.advance(4 * 3600)
    p.rt[VIN].next_poll = clock.t
    assert run(p.tick()) == 1 and conn.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 1


def test_auto_wake_never_for_a_car_that_is_not_charging():
    p, api, conn, clock, vid = setup([bev(**{"charging.status.state": "READY_FOR_CHARGING"})])
    auto_wake_on(conn)
    clock.advance(3 * 3600)
    run(p.tick())
    assert not [c for c in api.calls if c[0] == "op"]


def test_auto_wake_is_spaced_and_capped_per_day():
    p, api, conn, clock, vid = setup()
    auto_wake_on(conn, 15)
    sent = []
    for step in range(12):  # a new silent "charging" report every 40 min, a reading 20 min after each
        p.api.responses = [reported(step * 40)]
        clock.t = REPORTED + (step * 40 + 20) * 60
        p.rt[VIN].next_poll = clock.t
        if run(p.tick()) == 2:
            sent.append(step)
    assert sent == [0, 2, 4]  # at least an hour apart, and no more than AUTO_WAKE_PER_DAY a day
    assert len(sent) == AUTO_WAKE_PER_DAY


def test_auto_wake_skips_a_car_evcc_already_reports_on():
    """With evcc able to tell (car at home, evcc readable) the dashboard already shows whether it charges: no wake-up."""
    p, api, conn, clock, vid = setup()
    auto_wake_on(conn)
    asked = []

    async def evcc_says(answer, vid_, lat, lon):
        asked.append((vid_, lat, lon))
        if isinstance(answer, Exception):
            raise answer
        return answer

    run(p.poll(VIN))
    for answer, woken in ((True, False), (RuntimeError("evcc down"), True)):
        p.evcc_knows = lambda v, la, lo, a=answer: evcc_says(a, v, la, lo)
        clock.advance(31 * 60)
        p.rt[VIN].next_poll = clock.t
        assert (run(p.tick()) == 2) is woken
    assert asked[0] == (vid, 50.11, 8.68)  # asked with the car's last position
    assert [c[2] for c in api.calls if c[0] == "op"] == ["setChargeMode"]  # only once evcc could not tell


def test_auto_wake_leaves_the_last_requests_alone():
    p, api, conn, clock, vid = setup()
    auto_wake_on(conn)
    run(p.poll(VIN))
    clock.advance(31 * 60)
    p.rt[VIN].budget.observe(20, 1, clock.t + 600)  # Škoda says one request is left
    p.rt[VIN].next_poll = clock.t
    run(p.tick())
    assert not [c for c in api.calls if c[0] == "op"]


def test_wake_up_without_a_known_charge_mode_sends_nothing():
    p, api, conn, clock, vid = setup([bev(**{"charging.settings.preferredChargeMode": None})])
    run(p.poll(VIN))
    n = len(api.calls)
    with pytest.raises(commands.CommandError, match="charge mode"):
        run(p.run_command(VIN, "wake_up"))
    assert len(api.calls) == n


def test_command_failure_reports_skodas_reason():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    api.operate_error = err(422, "operation-disabled")
    res = run(p.run_command(VIN, "stop_charging"))
    disabled = "That feature is currently disabled for the car (consent, licence or workshop mode)."
    assert res == {"ok": False, "kind": "operation-disabled", "status": 422,
                   "error": disabled, "error_i18n": {"message": disabled, "params": {}}}
    c = conn.execute("SELECT * FROM commands").fetchone()
    assert c["ok"] == 0 and c["kind"] == "operation-disabled" and c["http_status"] == 422


def test_unsupported_and_invalid_commands_never_reach_the_api():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    n = len(api.calls)
    with pytest.raises(commands.CommandError, match="does not support"):
        run(p.run_command(VIN, "start_aux_heating", {}))  # not in this car's operations
    with pytest.raises(commands.CommandError):
        run(p.run_command(VIN, "set_charge_limit", {"percent": 500}))
    with pytest.raises(commands.CommandError):
        run(p.run_command("TMBXXXXXXXXXXXXXX", "stop_charging"))
    assert len(api.calls) == n and p.rt[VIN].budget.used() == 1


def test_aux_fields_the_car_does_not_list_never_reach_the_api():
    d = bev()
    d["vehicle"]["operations"] = [{"name": "startAuxiliaryHeating", "vehicleDependentParameters": [{"name": "targetTemperature"}]}]
    p, api, conn, clock, vid = setup([d], spin="4711")
    run(p.poll(VIN))
    assert p.rt[VIN].operation_params == {"startAuxiliaryHeating": ["targetTemperature"]}
    n = len(api.calls)
    with pytest.raises(commands.CommandError, match="choose between heating and ventilation"):
        run(p.run_command(VIN, "start_aux_heating", {"temperature": 22, "mode": "VENTILATION"}))
    assert len(api.calls) == n and p.rt[VIN].budget.used() == 1  # refused before a request was spent
    run(p.run_command(VIN, "start_aux_heating", {"temperature": 22, "duration_min": 30}))
    assert api.calls[-1][3]["targetTemperature"]["value"] == 22.0 and "startMode" not in api.calls[-1][3]
    # the list survives a restart: it is stored with the operations
    assert store.load_sections(conn, vid)["operations"]["params"] == {"startAuxiliaryHeating": ["targetTemperature"]}


def test_spin_is_used_but_never_logged():
    d = bev()
    d["vehicle"]["operations"] = [{"name": "startAuxiliaryHeating"}]
    p, api, conn, clock, vid = setup([d], spin="4711")
    run(p.poll(VIN))
    run(p.run_command(VIN, "start_aux_heating", {"temperature": 22, "spin": "4711"}))
    assert api.calls[-1][3]["spin"] == "4711"
    logged = conn.execute("SELECT params FROM commands").fetchone()[0]
    assert "4711" not in logged and "4711" not in conn.execute("SELECT detail FROM events WHERE kind='command'").fetchone()[0]


def test_profile_update_uses_the_last_reported_profile():
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    run(p.run_command(VIN, "update_charging_profile", {"profile_id": 7, "target_soc": 60}))
    op = api.calls[-1]
    assert op[2] == "updateChargingProfile" and op[4] == {"id": 7} and op[3]["settings"]["targetStateOfChargeInPercent"] == 60


def test_request_ledger_survives_a_restart():
    p, api, conn, clock, vid = setup()
    for _ in range(5):
        run(p.poll(VIN))
    p2 = Poller(conn, FakeApi(clock=clock), clock=clock)
    p2.add_vehicle(VIN, vid)
    assert p2.rt[VIN].budget.used() == 5


def test_a_restart_does_not_poll_again_before_the_interval_is_up():
    """Issue #8: each restart polled at once, so a few restarts in a row used up Škoda's hourly quota."""
    p, api, conn, clock, vid = setup()
    run(p.poll(VIN))
    clock.advance(30)
    p2 = Poller(conn, FakeApi(clock=clock), clock=clock)
    p2.add_vehicle(VIN, vid)
    assert run(p2.tick()) == 0
    clock.advance(271)  # the active interval (300 s) since the last request
    assert run(p2.tick()) == 1


def test_derived_data_flows_through_polls():
    """Three polls: parked, driving, parked elsewhere -> one derived trip and the position."""
    parked = bev(**{"odometer.mileageInKm": 1000})
    moving = bev(parkingPosition={"state": "IN_MOTION"}, **{"odometer.mileageInKm": 1010})
    moving["vehicle"]["charging"]["status"]["state"] = "READY_FOR_CHARGING"
    arrived = bev(**{"odometer.mileageInKm": 1030})
    arrived["vehicle"]["charging"]["status"]["state"] = "READY_FOR_CHARGING"
    arrived["vehicle"]["parkingPosition"]["gpsCoordinates"] = {"latitude": 50.3, "longitude": 8.9}
    arrived["vehicle"]["parkingPosition"]["formattedAddress"] = "Office"
    p, api, conn, clock, vid = setup([parked, moving, arrived])
    conn.execute("UPDATE vehicles SET battery_kwh=77"); conn.commit()
    for _ in range(3):
        run(p.poll(VIN))
        clock.advance(600)
    t = conn.execute("SELECT * FROM trips").fetchone()
    assert t["distance_km"] == 30 and t["end_place"] == "Office" and t["approx"] == 0
