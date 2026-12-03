import json

from skoda_mate import profile, recorder, schema


def make(kwh=77.0):
    conn = schema.connect(":memory:")
    vid = recorder.upsert_vehicle(conn, "TMBJB9NY5RF999999", "Enyaq", None, kwh)
    return conn, vid


def t(h, m=0):
    return f"2026-01-01T{h:02d}:{m:02d}:00+00:00"


def snap(ts, soc=None, **kw):
    return {"ts": ts, "soc": soc, "charging": False, **kw}


def charging(ts, soc, power, **kw):
    return snap(ts, soc, charging=True, charge_state="CHARGING", charge_power_kw=power, charge_type="AC", **kw)


# ------------------------------------------------------------------ charges

def test_charge_session_integrates_power():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(9, 50), 18, charge_state="CONNECT_CABLE"))
    recorder.ingest(conn, vid, charging(t(10), 20, 10.0))
    recorder.ingest(conn, vid, charging(t(11), 40, 10.0))
    recorder.ingest(conn, vid, snap(t(11, 30), 45, charge_state="READY_FOR_CHARGING"))
    c = conn.execute("SELECT * FROM charges").fetchall()
    assert len(c) == 1
    c = c[0]
    assert c["ended_at"] == t(11, 30) and c["start_soc"] == 18 and c["end_soc"] == 45  # SoC from just before the start
    assert abs(c["energy_kwh"] - 12.5) < 1e-6 and c["max_power_kw"] == 10.0 and c["duration_min"] == 90
    assert c["end_estimated"] == 0  # readings at most an hour apart: the end is when Mate saw it
    assert abs(c["energy_battery_kwh"] - (45 - 18) * 77 / 100) < 1e-6  # what reached the pack


def test_unknown_charge_state_does_not_end_a_session():
    """API docs: an omitted state is unknown (e.g. right after a drive), never 'unplugged'."""
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(10), 20, 10.0))
    recorder.ingest(conn, vid, snap(t(10, 20), 25))  # state omitted, plug unknown
    assert conn.execute("SELECT ended_at FROM charges").fetchone()[0] is None
    recorder.ingest(conn, vid, snap(t(10, 40), 30, plug_connected=False, charge_state="CONNECT_CABLE"))
    assert conn.execute("SELECT ended_at FROM charges").fetchone()[0] == t(10, 40)


def test_stale_open_charge_is_closed_at_last_known_time():
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(1), 20, 10.0))
    recorder.ingest(conn, vid, snap(t(8), 20))  # silent for 7 h, state still unknown, nothing charged after the last reading
    c = conn.execute("SELECT * FROM charges").fetchone()
    assert c["ended_at"] == t(1)


def test_stale_open_charge_with_a_rise_ends_when_that_rise_was_charged():
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(1), 20, 10.0))
    recorder.ingest(conn, vid, snap(t(8), 60))  # silent for 7 h, but the battery rose 40 points: 3.4 h more at 10 kW
    c = conn.execute("SELECT * FROM charges").fetchone()
    assert c["end_estimated"] == 1 and c["ended_at"] == "2026-01-01T04:25:20+00:00"


def test_energy_estimated_from_soc_without_power():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(10), 20, charging=True, charge_state="CHARGING"))
    recorder.ingest(conn, vid, snap(t(10, 10), 30, charge_state="COMPLETED_x"))
    c = conn.execute("SELECT * FROM charges").fetchone()
    assert abs(c["energy_kwh"] - 7.7) < 1e-6


def test_energy_over_a_gap_comes_from_the_battery_level():
    """Power readings say nothing about a long hole (the charge may have stopped in it); the rise in level does."""
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(0), 20, 10.0))
    recorder.ingest(conn, vid, charging(t(10), 80, 10.0))
    assert abs(conn.execute("SELECT energy_kwh FROM charges").fetchone()[0] - 60 * 77 / 100 / 0.9) < 1e-6


def test_gap_is_capped_without_a_battery_capacity():
    conn, vid = make(kwh=None)
    recorder.ingest(conn, vid, charging(t(0), 20, 10.0))
    recorder.ingest(conn, vid, charging(t(10), 80, 10.0))
    assert conn.execute("SELECT energy_kwh FROM charges").fetchone()[0] == 10.0


def _charge_with_a_night_gap(conn, vid):
    """Issue #8: readings stop at 22:30 with 50 min left, the next one (06:27) finds the charge over."""
    recorder.ingest(conn, vid, charging("2026-01-01T21:26:00+00:00", 68, 10.5, remaining_min=54))
    recorder.ingest(conn, vid, charging("2026-01-01T21:30:00+00:00", 69, 10.5, remaining_min=50))
    recorder.ingest(conn, vid, snap("2026-01-02T05:27:00+00:00", 80, charge_state="READY_FOR_CHARGING", plug_connected=True))
    return conn.execute("SELECT * FROM charges").fetchone()


def test_end_after_a_long_gap_is_estimated_from_the_rise_in_battery_level():
    conn, vid = make()
    c = _charge_with_a_night_gap(conn, vid)
    # 11 points of 77 kWh at 90 % efficiency is 9.41 kWh from the wall: 53.8 min at 10.5 kW after 21:30
    assert c["end_estimated"] == 1 and c["ended_at"] == "2026-01-01T22:23:47+00:00" and c["duration_min"] == 58
    assert abs(c["energy_kwh"] - (4 / 60 * 10.5 + 11 * 77 / 100 / 0.9)) < 1e-6
    assert conn.execute("SELECT at FROM events WHERE kind='charge_end'").fetchone()[0] == c["ended_at"]


def test_end_after_a_long_gap_falls_back_to_the_cars_remaining_time():
    conn, vid = make(kwh=None)
    c = _charge_with_a_night_gap(conn, vid)
    assert c["end_estimated"] == 1 and c["ended_at"] == "2026-01-01T22:20:00+00:00"


def test_estimated_end_is_never_after_the_reading_that_saw_the_charge_over():
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(1), 20, 10.0))
    recorder.ingest(conn, vid, snap(t(2, 30), 80, charge_state="READY_FOR_CHARGING"))  # 60 points cannot fit in 1.5 h at 10 kW
    assert conn.execute("SELECT ended_at FROM charges").fetchone()[0] == t(2, 30)


def _old_charge_with_a_night_gap(conn, vid):
    """The rows a charge like issue #8's got before gaps were handled: closed at 06:27, energy capped at 1 h per gap."""
    for ts, soc, on, p, rem, state in (("2026-01-01T21:26:00+00:00", 68, 1, 10.5, 54, "CHARGING"),
                                       ("2026-01-01T21:30:00+00:00", 69, 1, 10.5, 50, "CHARGING"),
                                       ("2026-01-02T05:27:00+00:00", 80, 0, 0.0, 0, "READY_FOR_CHARGING")):
        conn.execute("INSERT INTO snapshots(vehicle_id,recorded_at,soc,charging,charge_power_kw,remaining_min,charge_state) "
                     "VALUES(?,?,?,?,?,?,?)", (vid, ts, soc, on, p, rem, state))
    conn.execute("INSERT INTO charges(vehicle_id,started_at,ended_at,start_soc,end_soc,energy_kwh,energy_battery_kwh,duration_min,source) "
                 "VALUES(?,?,?,?,?,?,?,?,'detected')", (vid, "2026-01-01T21:26:00+00:00", "2026-01-02T05:27:00+00:00", 68, 80, 5.95, 9.24, 481))
    conn.execute("INSERT INTO events(vehicle_id,at,kind,detail) VALUES(?,?,'charge_end','5.9 kWh')", (vid, "2026-01-02T05:27:00+00:00"))


def test_charges_recorded_before_gaps_were_handled_are_repaired_once():
    conn, vid = make()
    _old_charge_with_a_night_gap(conn, vid)
    assert recorder.repair_charge_gaps(conn) == 1
    c = conn.execute("SELECT * FROM charges").fetchone()
    assert c["end_estimated"] == 1 and c["ended_at"] == "2026-01-01T22:23:47+00:00" and c["duration_min"] == 58
    assert abs(c["energy_kwh"] - (4 / 60 * 10.5 + 11 * 77 / 100 / 0.9)) < 1e-6
    assert tuple(conn.execute("SELECT at, detail FROM events WHERE kind='charge_end'").fetchone()) == (c["ended_at"], "10.1 kWh")
    conn.execute("UPDATE charges SET ended_at='2026-01-02T05:27:00+00:00', end_estimated=0")
    assert recorder.repair_charge_gaps(conn) == 0  # once per database: a second start changes nothing
    assert conn.execute("SELECT ended_at FROM charges").fetchone()[0] == "2026-01-02T05:27:00+00:00"


def test_repair_leaves_charges_without_gaps_alone():
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(10), 20, 10.0))
    recorder.ingest(conn, vid, snap(t(10, 30), 26, charge_state="READY_FOR_CHARGING"))
    before = dict(conn.execute("SELECT * FROM charges").fetchone())
    assert recorder.repair_charge_gaps(conn) == 0
    assert recorder.repair_repeated_reports(conn) == 0
    assert dict(conn.execute("SELECT * FROM charges").fetchone()) == before


def asleep_day(conn, vid):
    """2026-12-01, solar surplus: evcc pauses when there is no longer enough sun, the car falls asleep with
    "charging, 3 kW" in its last report (13:52), and Škoda hands that report back at every poll until the car next
    reports at 16:13."""
    recorder.ingest(conn, vid, charging(t(13, 30), 74, 3.0, captured_at="2026-01-01T13:30:00Z"))
    recorder.ingest(conn, vid, charging(t(13, 52), 75, 3.0, captured_at="2026-01-01T13:52:30.848Z"))
    for m in range(0, 140, 20):
        recorder.ingest(conn, vid, charging(f"2026-01-01T{14 + m // 60:02d}:{m % 60:02d}:00+00:00", 75, 3.0,
                                            captured_at="2026-01-01T13:52:30.848Z"))
    recorder.ingest(conn, vid, snap(t(16, 15), 77, charge_state="READY_FOR_CHARGING", captured_at="2026-01-01T16:13:00Z"))


def test_a_sleeping_cars_repeated_charging_report_adds_no_energy():
    conn, vid = make(58.0)
    asleep_day(conn, vid)
    c = conn.execute("SELECT * FROM charges").fetchone()
    eff = recorder._efficiency(conn, vid)
    # 13:30-13:52 at 3 kW, then the hours without a report from the rise in battery level (75 -> 77 %)
    expected = 22.5 / 60 * 3.0 + 2 * 58 / 100 / eff
    assert abs(c["energy_kwh"] - expected) < 1e-6  # before: 3 kW counted for every repeated poll, about 7 kWh more
    # it ended when the rise from the last report's power was done, not when the car next reported
    assert c["end_estimated"] == 1 and "2026-01-01T13:52:30+00:00" < c["ended_at"] < t(14, 30)
    assert c["ended_at"].endswith("+00:00") and "." not in c["ended_at"]  # Mate's own time format


def test_a_repeated_old_level_does_not_look_like_a_charge_nobody_watched():
    """Seen live: the 13:52 level (75 %) repeated at the 16:07 poll, then 77 and 78 % reported: inferred as a charge from
    16:07, although that rise belongs to the measured charge before it."""
    conn, vid = make(58.0)
    asleep_day(conn, vid)
    recorder.ingest(conn, vid, snap(t(16, 35), 78, charge_state="READY_FOR_CHARGING", captured_at="2026-01-01T16:14:28.968Z"))
    recorder.infer_charges(conn, vid)
    assert [r["source"] for r in conn.execute("SELECT source FROM charges")] == ["detected"]


def test_hours_of_silence_between_two_charging_reports_split_the_charge():
    """Evcc resumes the next day and the car's next report says "charging" again: that is a new charge, not one of 21 h."""
    conn, vid = make(58.0)
    recorder.ingest(conn, vid, charging(t(13), 70, 3.0, captured_at="2026-01-01T13:00:00Z"))
    recorder.ingest(conn, vid, charging(t(13, 30), 72, 3.0, captured_at="2026-01-01T13:30:00Z"))
    recorder.ingest(conn, vid, charging(t(18), 72, 3.0, captured_at="2026-01-01T13:30:00Z"))  # asleep: the same report
    recorder.ingest(conn, vid, charging("2026-01-02T10:40:00+00:00", 72, 3.0, captured_at="2026-01-01T13:30:00Z"))  # still
    recorder.ingest(conn, vid, charging("2026-01-02T11:00:00+00:00", 74, 3.0, captured_at="2026-01-02T10:59:00Z"))
    first, second = conn.execute("SELECT * FROM charges ORDER BY id").fetchall()
    assert first["ended_at"] == "2026-01-01T13:30:00+00:00" and first["end_soc"] == 72
    assert abs(first["energy_kwh"] - 1.5) < 1e-6  # half an hour at 3 kW, nothing for the night
    assert second["started_at"] == "2026-01-02T11:00:00+00:00" and second["ended_at"] is None and second["start_soc"] == 72


def test_charges_with_a_repeated_report_are_repaired_once():
    """Recorded before repeats were recognised: the stored readings are replayed over the car's own reports."""
    conn, vid = make(58.0)
    rows = [("13:30:00", "13:30:00Z", 74, 1, 3.0), ("13:52:00", "13:52:30Z", 75, 1, 3.0)]
    rows += [(f"{14 + m // 60:02d}:{m % 60:02d}:00", "13:52:30Z", 75, 1, 3.0) for m in range(0, 140, 20)]
    rows += [("16:15:00", "16:13:00Z", 77, 0, 0.0)]
    for rec, cap, soc, ch, kw in rows:
        conn.execute("INSERT INTO snapshots(vehicle_id, recorded_at, captured_at, soc, charging, charge_power_kw, charge_state) "
                     "VALUES(?,?,?,?,?,?,?)", (vid, f"2026-01-01T{rec}+00:00", f"2026-01-01T{cap}", soc, ch, kw,
                                               "CHARGING" if ch else "READY_FOR_CHARGING"))
    conn.execute("INSERT INTO charges(vehicle_id, started_at, ended_at, start_soc, end_soc, energy_kwh, energy_battery_kwh, "
                 "duration_min, source) VALUES(?,?,?,?,?,?,?,?,'detected')",
                 (vid, t(13, 30), t(16, 15), 74, 77, 8.35, 1.74, 165))  # what the old rules made of it
    conn.execute("INSERT INTO events(vehicle_id, at, kind, detail) VALUES(?,?,'charge_end','8.3 kWh')", (vid, t(16, 15)))
    assert recorder.repair_repeated_reports(conn) == 1
    c = conn.execute("SELECT * FROM charges").fetchone()
    expected = 22.5 / 60 * 3.0 + 2 * 58 / 100 / recorder._efficiency(conn, vid)
    assert abs(c["energy_kwh"] - expected) < 1e-6 and c["end_estimated"] == 1 and c["ended_at"] < t(14, 30)
    assert conn.execute("SELECT at FROM events WHERE kind='charge_end'").fetchone()[0] == c["ended_at"]
    conn.execute("UPDATE charges SET energy_kwh=8.35")
    assert recorder.repair_repeated_reports(conn) == 0  # once per database
    assert recorder.repair_repeated_reports(conn, vid) == 1  # but on request (data-quality card) again


# ------------------------------------------------------------------ events

def test_events_ignore_unknowns_and_report_changes():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(10), 50, locked=True, plug_connected=False, climate_state="OFF"))
    recorder.ingest(conn, vid, snap(t(10, 5), 50))  # nothing reported: no event
    recorder.ingest(conn, vid, snap(t(10, 10), 50, locked=False, plug_connected=True, climate_state="HEATING"))
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds == ["unlocked", "plugged_in", "climate"]


# ------------------------------------------------------------------ trips

def test_trip_from_motion_and_parking():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000, lat=50.0, lon=8.0, address="Home"))
    recorder.ingest(conn, vid, snap(t(8, 10), 85, in_motion=True, mileage_km=1000))
    assert conn.execute("SELECT COUNT(*) FROM trips WHERE ended_at IS NULL").fetchone()[0] == 1
    recorder.ingest(conn, vid, snap(t(8, 40), 80, in_motion=False, mileage_km=1040, lat=50.4, lon=8.4, address="Work",
                                    park_captured_at=t(8, 32)))
    tr = conn.execute("SELECT * FROM trips").fetchall()
    assert len(tr) == 1
    tr = tr[0]
    assert tr["distance_km"] == 40 and tr["start_place"] == "Home" and tr["end_place"] == "Work"
    assert tr["started_at"] == t(8, 10) and tr["ended_at"] == t(8, 32) and tr["duration_min"] == 22
    assert tr["start_soc"] == 90 and tr["end_soc"] == 80 and abs(tr["energy_kwh"] - 7.7) < 1e-6
    assert abs(tr["avg_kwh_100km"] - 19.25) < 0.06 and tr["approx"] == 0
    route = json.loads(tr["route_json"])
    assert [p["place"] for p in route] == ["Home", "Work"]
    kinds = [r["kind"] for r in conn.execute("SELECT kind FROM events ORDER BY id")]
    assert kinds == ["trip_start", "trip_end"]


def test_drive_first_seen_mid_way_starts_earlier_and_ends_at_the_cars_own_timestamp():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000, lat=50.0, lon=8.0, address="Home"))
    recorder.ingest(conn, vid, snap(t(9), 80, in_motion=True, mileage_km=1022.5))  # 22.5 km already driven: 30 min at 45 km/h
    recorder.ingest(conn, vid, snap(t(9, 20), 75, in_motion=False, mileage_km=1031, lat=50.4, lon=8.4, address="Work",
                                    captured_at=t(9, 14)))  # no position timestamp: the latest report is better than the poll
    tr = conn.execute("SELECT * FROM trips").fetchone()
    assert tr["started_at"] == t(8, 30) and tr["ended_at"] == t(9, 14) and tr["duration_min"] == 44
    assert [r["at"] for r in conn.execute("SELECT at FROM events WHERE kind='trip_start'")] == [t(8, 30)]


def test_drive_start_is_never_before_the_last_parked_reading():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8, 50), 90, in_motion=False, mileage_km=1000, lat=50.0, lon=8.0))
    recorder.ingest(conn, vid, snap(t(9), 80, in_motion=True, mileage_km=1030))  # 30 km in 10 min is impossible: clamp
    assert conn.execute("SELECT started_at FROM trips").fetchone()[0] == t(8, 50)


def test_short_trip_found_only_through_odometer_jump_is_marked_approximate():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000, lat=50.0, lon=8.0, address="Home"))
    recorder.ingest(conn, vid, snap(t(8, 30), 88, in_motion=False, mileage_km=1009, lat=50.1, lon=8.1, address="Shop"))
    tr = conn.execute("SELECT * FROM trips").fetchone()
    assert tr["approx"] == 1 and tr["distance_km"] == 9 and tr["start_place"] == "Home" and tr["end_place"] == "Shop"
    assert t(8) <= tr["started_at"] < tr["ended_at"]


def test_implausible_odometer_jump_is_not_a_trip():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(8, 30), 88, in_motion=False, mileage_km=2900))  # +1900 km in 30 min
    assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0
    ev = conn.execute("SELECT kind, detail FROM events").fetchall()
    assert [e["kind"] for e in ev] == ["odometer_jump"] and "not recorded" in ev[0]["detail"]
    recorder.ingest(conn, vid, snap(t(9), 88, in_motion=False, mileage_km=2920))  # normal driving continues from the new baseline
    assert conn.execute("SELECT distance_km FROM trips").fetchone()[0] == 20


def test_no_trip_when_odometer_did_not_move():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(8, 20), 90, in_motion=True, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(8, 30), 90, in_motion=False, mileage_km=1000.2))
    assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0


def test_unknown_motion_does_not_close_a_drive_but_stale_does():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(8, 10), 88, in_motion=True, mileage_km=1005))
    recorder.ingest(conn, vid, snap(t(8, 20), 86, mileage_km=1015))  # parking part missing: unknown
    assert conn.execute("SELECT COUNT(*) FROM trips WHERE ended_at IS NULL").fetchone()[0] == 1
    recorder.ingest(conn, vid, snap(t(15), 70, mileage_km=1030))  # 7 h later, still no definite PARKED
    tr = conn.execute("SELECT * FROM trips").fetchone()
    assert tr["ended_at"] is not None and tr["distance_km"] == 30


def test_trip_without_battery_capacity_has_no_energy():
    conn, vid = make(kwh=None)
    recorder.ingest(conn, vid, snap(t(8), 90, in_motion=False, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(8, 10), 88, in_motion=True, mileage_km=1005))
    recorder.ingest(conn, vid, snap(t(8, 30), 80, in_motion=False, mileage_km=1030))
    tr = conn.execute("SELECT * FROM trips").fetchone()
    assert tr["distance_km"] == 30 and tr["energy_kwh"] is None and tr["energy_basis"] == "none"
    conn.execute("INSERT INTO settings(key,value) VALUES('battery_kwh','60')")
    assert recorder.battery_kwh(conn, vid) == 60.0


def test_duplicate_trips_from_the_old_importer_are_removed_once_and_notes_survive():
    conn, vid = make()
    ins = "INSERT INTO trips(vehicle_id,cloud_id,started_at,ended_at,distance_km,note) VALUES(?,?,?,?,?,?)"
    conn.execute(ins, (vid, "a", "2026-11-23T06:02:44.974+00:00", "2026-11-23T06:34:06.972+00:00", 32, None))
    conn.execute(ins, (vid, "b", "2026-11-23T06:02:44.974+00:00", "2026-11-23T06:34:06.972+00:00", 32, "to work"))  # same drive, new id
    conn.execute(ins, (vid, "c", "2026-11-22T13:18:18.516+00:00", "2026-11-22T13:30:34.281+00:00", 6, None))  # a different drive
    conn.execute(ins, (vid, "d", "2026-11-22T13:18:18.516+00:00", "2026-11-22T13:30:40.000+00:00", 6, None))  # same start, different end: keep
    conn.commit()
    assert schema.dedupe_trips(conn) == 1
    rows = conn.execute("SELECT cloud_id, note FROM trips ORDER BY id").fetchall()
    assert [r["cloud_id"] for r in rows] == ["a", "c", "d"] and rows[0]["note"] == "to work"
    assert schema.dedupe_trips(conn) == 0  # idempotent
    schema.migrate(conn)  # and it runs on every start without touching clean data
    assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 3


# ------------------------------------------------------------------ fuel and PHEV

def _phev(make_kwh=13.0, tank=45.0):
    conn, vid = make(make_kwh)
    profile.refresh(conn, vid,
                    {'fuel': {'car_type': 'HYBRID', 'primary': {'engine_type': 'ELECTRIC'},
                              'secondary': {'engine_type': 'GASOLINE'}}},
                    {'charging': 'present', 'fuelStatus': 'present'}, {}, t(7))
    conn.execute('UPDATE vehicles SET tank_capacity=?, fuel_price=? WHERE id=?', (tank, 1.8, vid))
    conn.commit()
    return conn, vid


def _drive(conn, vid, soc0, soc1, fuel0, fuel1, km=110.0):
    recorder.ingest(conn, vid, snap(t(8), soc0, fuel_pct=fuel0, in_motion=False, mileage_km=1000,
                                    lat=50.0, lon=8.0, address='Home'))
    recorder.ingest(conn, vid, snap(t(8, 10), soc0, fuel_pct=fuel0, in_motion=True, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(9), soc1, fuel_pct=fuel1, in_motion=False, mileage_km=1000 + km,
                                    lat=50.1, lon=8.1, address='Work'))


def _last_trip(conn):
    return conn.execute('SELECT * FROM trips WHERE ended_at IS NOT NULL ORDER BY id DESC LIMIT 1').fetchone()


def test_phev_mixed_trip_has_both_energy_values():
    conn, vid = _phev()
    _drive(conn, vid, 70, 55, 60, 48)
    tr = _last_trip(conn)
    assert tr['fuel_l'] == 5.4
    assert tr['fuel_l_100km'] == 4.91
    assert tr['energy_kwh'] == 1.95
    assert tr['energy_basis'] == 'mixed'


def test_fuel_only_trip_is_not_zero_kwh():
    conn, vid = _phev()
    _drive(conn, vid, 70, 70, 60, 48)
    tr = _last_trip(conn)
    assert tr['energy_kwh'] is None
    assert tr['fuel_l'] == 5.4
    assert tr['energy_basis'] == 'fuel'


def test_phev_never_uses_global_battery_default():
    conn, vid = _phev(make_kwh=None)
    conn.execute("INSERT INTO settings(key,value) VALUES('battery_kwh','77')")
    _drive(conn, vid, 70, 50, 60, 60)
    tr = _last_trip(conn)
    assert tr['energy_kwh'] is None
    assert tr['energy_basis'] != 'soc_delta'


def test_bev_trip_without_a_soc_drop_stays_zero_kwh():
    """Unchanged BEV behaviour: a short hop that does not move the whole-percent SoC is 0 kWh by the SoC delta."""
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(8), 70, in_motion=False, mileage_km=1000))
    recorder.ingest(conn, vid, snap(t(8, 5), 70, in_motion=True, mileage_km=1001))
    recorder.ingest(conn, vid, snap(t(8, 15), 70, in_motion=False, mileage_km=1004))
    tr = _last_trip(conn)
    assert tr['energy_kwh'] == 0.0 and tr['energy_basis'] == 'soc_delta'


def test_refuel_does_not_create_negative_fuel():
    conn, vid = _phev()
    _drive(conn, vid, 70, 70, 40, 55)
    tr = _last_trip(conn)
    assert tr['fuel_l'] is None
    assert tr['energy_basis'] == 'none'


def test_migration_adds_columns_to_an_old_database(tmp_path):
    import sqlite3

    p = str(tmp_path / "old.db")
    old = sqlite3.connect(p)
    old.executescript("CREATE TABLE vehicles(id INTEGER PRIMARY KEY, vin TEXT UNIQUE NOT NULL, name TEXT, model TEXT,"
                      " battery_kwh REAL, created_at TEXT);"
                      "CREATE TABLE snapshots(id INTEGER PRIMARY KEY, vehicle_id INTEGER, recorded_at TEXT NOT NULL, soc REAL);"
                      "INSERT INTO vehicles(vin) VALUES('X'); INSERT INTO snapshots(vehicle_id,recorded_at,soc) VALUES(1,'a',5);")
    old.commit()
    old.close()
    conn = schema.connect(p)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(snapshots)")}
    assert {"in_motion", "mileage_km", "plug_connected", "park_captured_at"} <= cols
    assert conn.execute("SELECT soc FROM snapshots").fetchone()[0] == 5  # data survived


# ------------------------------------------------------------------ readings without the charging part (issue #75)

def unknown(ts, soc):
    """A reading whose charging part was missing: no `charging` key at all."""
    return {"ts": ts, "soc": soc}


def test_a_reading_without_charging_data_stores_charging_as_unknown():
    conn, vid = make()
    recorder.ingest(conn, vid, snap(t(10), 63, charge_state="CONNECT_CABLE"))
    recorder.ingest(conn, vid, unknown(t(10, 20), 63))
    assert conn.execute("SELECT charging FROM snapshots ORDER BY id DESC").fetchone()[0] is None


def test_a_reading_without_charging_data_does_not_end_a_charge():
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(16, 30), 30, 2.0))
    recorder.ingest(conn, vid, unknown(t(16, 35), 30))
    recorder.ingest(conn, vid, charging(t(16, 55), 31, 2.0))
    c = conn.execute("SELECT * FROM charges").fetchall()
    assert len(c) == 1 and c[0]["ended_at"] is None


def test_history_leaves_the_power_of_an_unknown_reading_out():
    from skoda_mate import stats
    conn, vid = make()
    recorder.ingest(conn, vid, charging(t(16, 30), 30, 2.0))
    recorder.ingest(conn, vid, unknown(t(16, 35), 30))
    rows = stats.soc_history(conn, vid, 48, t(17))
    assert [r["charging"] for r in rows] == [1, None]


def _old_petrol_reading(conn, vid, ts, soc=100):
    """What Mate stored before the fix for issue #75: no charging part, the petrol engine's level as SoC, charging=0."""
    conn.execute("INSERT INTO snapshots(vehicle_id,recorded_at,soc,charging) VALUES(?,?,?,0)", (vid, ts, soc))


def _fuel_section(conn, vid, primary):
    from skoda_mate import store
    other = "ELECTRIC" if primary != "ELECTRIC" else "GASOLINE"
    store.save_sections(conn, vid, {"fuel": {"car_type": "HYBRID",
                                             "primary": {"engine_type": primary, "soc": 100, "fuel_pct": 100},
                                             "secondary": {"engine_type": other, "soc": 60, "fuel_pct": 75}}}, t(0))


def test_repair_clears_the_petrol_engines_level_and_the_phantom_charges_once():
    conn, vid = make(kwh=19.7)
    _fuel_section(conn, vid, "GASOLINE")
    recorder.ingest(conn, vid, snap(t(15, 56), 63, charge_state="CONNECT_CABLE", range_km=50, plug_connected=True))
    _old_petrol_reading(conn, vid, t(16, 16))
    recorder.ingest(conn, vid, snap(t(16, 36), 63, charge_state="CONNECT_CABLE", range_km=50, plug_connected=True))
    recorder.infer_charges(conn, vid)
    assert conn.execute("SELECT COUNT(*) FROM charges WHERE source='inferred'").fetchone()[0] == 1  # the phantom
    assert recorder.repair_petrol_soc(conn) == 1
    assert tuple(conn.execute("SELECT soc, charging FROM snapshots WHERE recorded_at=?", (t(16, 16),)).fetchone()) == (None, None)
    assert [r[0] for r in conn.execute("SELECT soc FROM snapshots WHERE soc IS NOT NULL")] == [63, 63]  # real readings kept
    assert conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 0
    _old_petrol_reading(conn, vid, t(17))
    assert recorder.repair_petrol_soc(conn) == 0  # once per database


def test_repair_keeps_the_fallback_level_of_an_electric_primary_engine():
    conn, vid = make()
    _fuel_section(conn, vid, "ELECTRIC")
    _old_petrol_reading(conn, vid, t(10), soc=80)
    assert recorder.repair_petrol_soc(conn) == 0
    assert conn.execute("SELECT soc FROM snapshots").fetchone()[0] == 80


def test_repair_keeps_an_edited_phantom_charge():
    conn, vid = make(kwh=19.7)
    _fuel_section(conn, vid, "GASOLINE")
    recorder.ingest(conn, vid, snap(t(15, 56), 63, charge_state="CONNECT_CABLE", range_km=50))
    _old_petrol_reading(conn, vid, t(16, 16))
    recorder.infer_charges(conn, vid)
    conn.execute("UPDATE charges SET note='checked'")
    recorder.repair_petrol_soc(conn)
    assert conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 1  # the user's edit wins, as in infer_charges
