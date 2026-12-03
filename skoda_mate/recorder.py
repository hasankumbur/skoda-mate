"""Turns a stream of snapshots into events, charge sessions and trips.

The official API has no trip or charging history, so both are DERIVED here from what each poll reports:
* charges: `charging.status.state == CHARGING` plus `chargePowerInKw` integrated over time;
* trips: `parkingPosition.state` IN_MOTION/PARKED and odometer changes.
Pure logic over a sqlite connection (no network), so it is fully testable. Everything derived is honest
about its precision: times are accurate to the poll interval, trips found only through an odometer jump
carry `approx=1`.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from . import automation, costs, places, profile
from .store import set_setting

MAX_GAP_H = 1.0  # never integrate power over a longer hole than this
STALE_CHARGE_H = 3.0  # an open charge with no CHARGING snapshot for this long is closed
STALE_TRIP_H = 6.0  # an open trip older than this is closed even without a definite PARKED
MIN_TRIP_KM = 0.5  # shorter movements are GPS/odometer noise
MAX_PLAUSIBLE_KMH = 250.0  # an odometer jump implying more than this average speed is not a trip
GUESS_KMH = 45.0  # to place an odometer-jump trip in time when nothing else is known

EVENT_FLAGS = (("locked", "locked", "unlocked"), ("doors_open", "door_opened", "door_closed"),
               ("windows_open", "window_opened", "window_closed"), ("trunk_open", "trunk_opened", "trunk_closed"),
               ("bonnet_open", "bonnet_opened", "bonnet_closed"), ("sunroof_open", "sunroof_opened", "sunroof_closed"),
               ("lights_on", "lights_on", "lights_off"), ("plug_connected", "plugged_in", "unplugged"),
               ("plug_locked", "plug_locked", "plug_unlocked"))
EVENT_STATES = (("climate_state", "climate"), ("aux_state", "aux_heating"), ("vent_state", "ventilation"))


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _hours(a: str, b: str) -> float:
    return max(0.0, (_dt(b) - _dt(a)).total_seconds() / 3600)


def _iso(d: datetime) -> str:
    return d.isoformat()


def upsert_vehicle(conn, vin: str, name=None, model=None, battery_kwh=None) -> int:
    conn.execute(
        "INSERT INTO vehicles(vin,name,model,battery_kwh) VALUES(?,?,?,?) "
        "ON CONFLICT(vin) DO UPDATE SET name=COALESCE(excluded.name,name), "
        "model=COALESCE(excluded.model,model), battery_kwh=COALESCE(excluded.battery_kwh,battery_kwh)",
        (vin, name, model, battery_kwh),
    )
    conn.commit()
    return conn.execute("SELECT id FROM vehicles WHERE vin=?", (vin,)).fetchone()["id"]


def battery_kwh(conn, vid: int) -> float | None:
    """Usable capacity: the API does not report it, so it is user-set (vehicle row, else global setting).

    The global default is a BEV convenience. A PHEV, HEV or ICE must set its own capacity: a 77 kWh
    default would turn a 15 % PHEV drop into 11.55 kWh. Unknown profiles keep the old fallback so a
    database that has not been polled since the upgrade still behaves as before."""
    r = conn.execute("SELECT battery_kwh FROM vehicles WHERE id=?", (vid,)).fetchone()
    if r and r["battery_kwh"]:
        return float(r["battery_kwh"])
    if profile.load(conn, vid).drivetrain not in ("bev", "unknown"):
        return None
    s = conn.execute("SELECT value FROM settings WHERE key='battery_kwh'").fetchone()
    try:
        return float(s["value"]) if s else None
    except (TypeError, ValueError):
        return None


def tank_capacity(conn, vid: int) -> float | None:
    r = conn.execute("SELECT tank_capacity FROM vehicles WHERE id=?", (vid,)).fetchone()
    return float(r["tank_capacity"]) if r and r["tank_capacity"] else None


def fuel_price(conn, vid: int) -> float | None:
    r = conn.execute("SELECT fuel_price FROM vehicles WHERE id=?", (vid,)).fetchone()
    return float(r["fuel_price"]) if r and r["fuel_price"] is not None else None


def last_snapshot(conn, vehicle_id: int):
    return conn.execute(
        "SELECT * FROM snapshots WHERE vehicle_id=? ORDER BY recorded_at DESC, id DESC LIMIT 1", (vehicle_id,)
    ).fetchone()


def _columns(conn) -> list[str]:
    return [r["name"] for r in conn.execute("PRAGMA table_info(snapshots)") if r["name"] not in ("id", "vehicle_id")]


def _db_value(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return v


def ingest(conn: sqlite3.Connection, vehicle_id: int, s: dict) -> list[dict]:
    """Store one normalised snapshot (`ts` required) and update events, charges and trips.

    Returns the events this reading produced (see `automation.collect`); only the poller passes them on."""
    prev = last_snapshot(conn, vehicle_id)
    since = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
    cols = _columns(conn)
    row = {"recorded_at": s["ts"], **{k: _db_value(v) for k, v in s.items() if k in cols and k != "recorded_at"}}
    # No charging part in this reading: unknown, not "not charging" (issue #75). Explicit NULL, as the column defaults to 0.
    row.setdefault("charging", None)
    names = list(row)
    cur = conn.execute(f"INSERT INTO snapshots(vehicle_id,{','.join(names)}) VALUES(?,{','.join('?' * len(names))})",
                       (vehicle_id, *row.values()))
    snap_id = int(cur.lastrowid or 0)  # an INSERT always has one
    _events(conn, vehicle_id, prev, s, snap_id)
    _charge(conn, vehicle_id, prev, s)
    ended_before = conn.execute("SELECT COUNT(*) FROM events WHERE vehicle_id=? AND kind='trip_end'", (vehicle_id,)).fetchone()[0]
    _trips(conn, vehicle_id, prev, s, snap_id)
    ended_after = conn.execute("SELECT COUNT(*) FROM events WHERE vehicle_id=? AND kind='trip_end'", (vehicle_id,)).fetchone()[0]
    rose = prev is not None and prev["soc"] is not None and s.get("soc") is not None and s["soc"] - prev["soc"] >= 2
    if rose or ended_after != ended_before:  # new evidence that the car was charged while nobody was watching
        infer_charges(conn, vehicle_id)
    conn.commit()
    return automation.collect(conn, vehicle_id, since, prev, s, snap_id)


# ---------------------------------------------------------------------------------------------- events

def _event(conn, vid, at, kind, detail=None):
    conn.execute("INSERT INTO events(vehicle_id,at,kind,detail) VALUES(?,?,?,?)", (vid, at, kind, detail))


def _last_known(conn, vid, col, before_id):
    """Last non-NULL value of a column. A poll that omits a field must not hide a later real change."""
    r = conn.execute(f"SELECT {col} FROM snapshots WHERE vehicle_id=? AND id<? AND {col} IS NOT NULL "
                     "ORDER BY recorded_at DESC, id DESC LIMIT 1", (vid, before_id)).fetchone()
    return r[0] if r else None


def _events(conn, vid, prev, s, snap_id):
    if prev is None:
        return
    ts = s["ts"]
    for key, on, off in EVENT_FLAGS:
        new = s.get(key)
        if new is None:
            continue  # unknown never counts as a change
        old = _last_known(conn, vid, key, snap_id)
        if old is None or int(bool(new)) == old:
            continue
        _event(conn, vid, ts, on if new else off)
    for key, kind in EVENT_STATES:
        new = s.get(key)
        old = _last_known(conn, vid, key, snap_id) if new is not None else None
        if new is not None and old is not None and new != old:
            _event(conn, vid, ts, kind, f"{old} -> {new}")
    new = s.get("charge_state")
    old = _last_known(conn, vid, "charge_state", snap_id) if new is not None else None
    if new is not None and old is not None and new != old and new != "CHARGING" and old != "CHARGING":
        _event(conn, vid, ts, "charge_state", f"{old} -> {new}")
    if new == "CHARGING_ERROR" and old != new:  # also from CHARGING, which the line above leaves out
        _event(conn, vid, ts, "charge_error", s.get("charge_error_reason"))


# ---------------------------------------------------------------------------------------------- charges

def open_charge(conn, vid):
    return conn.execute(
        "SELECT * FROM charges WHERE vehicle_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1", (vid,)
    ).fetchone()


def _reported(row) -> str:
    """When the car made this report (its `captured_at`), else when Mate read it. A sleeping car's report comes back
    unchanged at every poll: only the car's own time says how old the power and battery level in it are. In Mate's
    own time format (whole seconds, +00:00), as every stored time, since times are compared as text in SQL."""
    return _stamp(row["captured_at"]) or row["recorded_at"]


def _stamp(t: str | None) -> str | None:
    """A time as Mate stores it: '2026-12-01T13:52:30+00:00' (the car writes '…30.848Z')."""
    return _dt(t).replace(microsecond=0).isoformat() if t else None


def _charge(conn, vid, prev, s):
    ts, charging = s["ts"], bool(s.get("charging"))
    at = _stamp(s.get("captured_at")) or ts  # this report's time (see _reported)
    cur = open_charge(conn, vid)
    power = s.get("charge_power_kw") or 0.0
    if cur is not None and charging and prev is not None and s.get("captured_at") and prev["captured_at"] == s["captured_at"]:
        return  # the same report again (the car sleeps): it says nothing new, and its power must not be counted again
    if (cur is not None and charging and prev is not None and prev["charging"] and _hours(_reported(prev), at) > STALE_CHARGE_H
            and _hours(prev["recorded_at"], ts) <= MAX_GAP_H):
        # Hours without a word between two "charging" reports while Mate kept asking: the car fell asleep with
        # "charging" in its last report (an energy manager paused it when there was no longer enough sun), and this is
        # the next charge. Close the old one at that report. (A hole in Mate's own readings is different: the car may
        # have charged all through it.)
        _close_charge(conn, vid, cur, cur["energy_kwh"] or 0.0, prev["soc"] if prev["soc"] is not None else cur["end_soc"],
                      _reported(prev), False)
        cur = None
        start_soc = prev["soc"]  # nothing happened in between: the level the car last reported
    else:
        start_soc = s.get("soc")
        if prev is not None and prev["charging"] == 0 and prev["soc"] is not None and _hours(prev["recorded_at"], ts) <= 0.5:
            start_soc = prev["soc"]  # the SoC just before we noticed the charge starting
    if charging and cur is None:
        place = places.match(conn, s.get("lat"), s.get("lon"))
        conn.execute(
            "INSERT INTO charges(vehicle_id,started_at,start_soc,end_soc,max_power_kw,charge_type,lat,lon,address,"
            "target_soc,source,geofence_id) VALUES(?,?,?,?,?,?,?,?,?,?,'detected',?)",
            (vid, ts, start_soc, s.get("soc"), power, s.get("charge_type"), s.get("lat"), s.get("lon"),
             s.get("address"), s.get("target_soc"), place["id"] if place else None))
        _event(conn, vid, ts, "charge_start", s.get("charge_type"))
        return
    if cur is None:
        return
    kwh, eff = battery_kwh(conn, vid), _efficiency(conn, vid)
    soc = s.get("soc") if s.get("soc") is not None else cur["end_soc"]
    energy = cur["energy_kwh"] or 0.0
    if prev is not None:  # between the two reports, not the two polls: a repeated report adds no time
        energy += _step_energy({"recorded_at": _reported(prev), "soc": prev["soc"], "charge_power_kw": prev["charge_power_kw"]},
                               {"recorded_at": at, "soc": s.get("soc"), "charge_power_kw": power}, kwh, eff)
    if charging:
        conn.execute("UPDATE charges SET energy_kwh=?, end_soc=?, max_power_kw=MAX(max_power_kw,?),"
                     " charge_type=COALESCE(charge_type,?), target_soc=COALESCE(?,target_soc) WHERE id=?",
                     (energy, soc, power, s.get("charge_type"), s.get("target_soc"), cur["id"]))
        return
    # Not charging now. An omitted state is UNKNOWN (e.g. shortly after a drive), not "ended":
    # only close when the car says something definite, or when it has been silent for too long.
    definite = s.get("charge_state") is not None or s.get("plug_connected") is False
    # the last report that said "charging", at the car's time (a sleeping car repeats it at every poll)
    row = conn.execute("SELECT recorded_at, captured_at, soc, charge_power_kw, remaining_min FROM snapshots "
                       "WHERE vehicle_id=? AND charging=1 ORDER BY id DESC LIMIT 1", (vid,)).fetchone()
    last_charging = None if row is None else {**dict(row), "recorded_at": _reported(row)}
    stale = last_charging is not None and _hours(last_charging["recorded_at"], ts) > STALE_CHARGE_H
    if not (definite or stale):
        return
    guess = _estimate_end(last_charging, at, soc, kwh, eff) if last_charging is not None else None
    ended = guess or (last_charging["recorded_at"] if stale and last_charging is not None and not definite else at)
    _close_charge(conn, vid, cur, energy, soc, ended, guess is not None)


def _close_charge(conn, vid, cur, energy: float, soc, ended: str, estimated: bool) -> None:
    kwh = battery_kwh(conn, vid)
    batt = None
    if kwh and cur["start_soc"] is not None and soc is not None:
        batt = max(0.0, (soc - cur["start_soc"]) * kwh / 100)
    if energy <= 0 and batt:  # no usable power readings: fall back to the pack-side estimate
        energy = batt
    dur = round((_dt(ended) - _dt(cur["started_at"])).total_seconds() / 60)
    conn.execute("UPDATE charges SET energy_kwh=?, energy_battery_kwh=?, end_soc=?, ended_at=?, duration_min=?, end_estimated=? "
                 "WHERE id=?", (energy, batt, soc, ended, dur, int(estimated), cur["id"]))
    _event(conn, vid, ended, "charge_end", f"{energy:.1f} kWh")
    infer_charges(conn, vid)  # a measured charge replaces any inferred one covering the same moments


def _efficiency(conn, vid) -> float:
    return measured_efficiency(conn, vid) or DEFAULT_EFFICIENCY


def _step_energy(prev, cur, kwh, eff) -> float:
    """Wall energy between two readings of one charge (rows or dicts with recorded_at, soc, charge_power_kw).

    Normally the trapezoid of the two power readings. Across a hole longer than MAX_GAP_H the power readings say
    nothing (the charge may have stopped in it), so the rise in battery level is used instead, divided by the charging
    efficiency. Only without a battery capacity or level does the hole count as MAX_GAP_H at the two powers."""
    h = _hours(prev["recorded_at"], cur["recorded_at"])
    p0, p1 = prev["charge_power_kw"] or 0.0, cur["charge_power_kw"] or 0.0
    if h <= MAX_GAP_H:
        return h * (p0 + p1) / 2
    if kwh and prev["soc"] is not None and cur["soc"] is not None:
        return max(0.0, cur["soc"] - prev["soc"]) * kwh / 100 / eff
    return MAX_GAP_H * (p0 + p1) / 2


def _estimate_end(last, closed_at: str, soc, kwh, eff) -> str | None:
    """When a charge stopped, if Mate had no readings then (issue #8): None when the reading that saw it over came
    within MAX_GAP_H of the last CHARGING one (that reading's time is then accurate enough), or when nothing to
    estimate from is known.

    From the last CHARGING reading: the time its power needs for the rest of the rise in battery level, else the
    car's own remaining time. Never later than the reading that saw the charge over."""
    if _hours(last["recorded_at"], closed_at) <= MAX_GAP_H:
        return None
    hours = None
    if kwh and soc is not None and last["soc"] is not None and last["charge_power_kw"]:
        hours = max(0.0, soc - last["soc"]) * kwh / 100 / eff / last["charge_power_kw"]
    elif last["remaining_min"] is not None:
        hours = last["remaining_min"] / 60
    if hours is None:
        return None
    end = _dt(last["recorded_at"]) + timedelta(seconds=round(hours * 3600))
    return _iso(min(end, _dt(closed_at)))


REPAIRED_GAPS_KEY = "repaired_charge_gaps"


def repair_charge_gaps(conn, vid: int | None = None) -> int:
    """Once per database: correct live-detected charges recorded before gaps in the readings were handled (issue #8).

    They were closed at the first reading after the gap and had each gap counted as at most MAX_GAP_H of power. The
    readings are still stored, so the charge is replayed with today's rules. Only charges closed by a definite
    reading are touched; a stale-closed one already ends at its last CHARGING reading. Returns how many changed.

    With `vid` (the data-quality card) it runs on request for that car only: the once-per-database flag is neither
    consulted nor set, and other cars' charges are untouched."""
    if vid is not None:
        n = sum(_repair_charge(conn, c) for c in conn.execute(
            "SELECT * FROM charges WHERE vehicle_id=? AND COALESCE(source,'detected')='detected' AND ended_at IS NOT NULL",
            (vid,)).fetchall())
        conn.commit()
        return n
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (REPAIRED_GAPS_KEY,)).fetchone():
        return 0
    n = sum(_repair_charge(conn, c) for c in conn.execute(
        "SELECT * FROM charges WHERE COALESCE(source,'detected')='detected' AND ended_at IS NOT NULL").fetchall())
    set_setting(conn, REPAIRED_GAPS_KEY, "1")
    conn.commit()
    return n


REPAIRED_PETROL_SOC_KEY = "repaired_petrol_soc"
REPAIRED_REPEATS_KEY = "repaired_repeated_reports"


def repair_repeated_reports(conn, vid: int | None = None) -> int:
    """Once per database: correct charges recorded before a repeated report was recognised.

    A car that fell asleep with "charging" in its last report got that report back at every poll, and its power was
    counted again each time (a solar surplus charge paused when there was no longer enough sun showed twice the energy
    evcc metered), and the charge ended only when the car next reported. The readings are stored, so each charge is
    replayed over the car's own reports. Only charges with a repeated report are touched. With `vid` it runs on request
    for that car only, as repair_charge_gaps. Returns how many changed."""
    if vid is None and conn.execute("SELECT 1 FROM settings WHERE key=?", (REPAIRED_REPEATS_KEY,)).fetchone():
        return 0
    q = "SELECT * FROM charges WHERE COALESCE(source,'detected')='detected' AND ended_at IS NOT NULL"
    found = conn.execute(q + " AND vehicle_id=?", (vid,)) if vid is not None else conn.execute(q)
    n = sum(_repair_repeats(conn, c) for c in found.fetchall())
    if vid is None:
        set_setting(conn, REPAIRED_REPEATS_KEY, "1")
    conn.commit()
    return n


def _repair_repeats(conn, c) -> int:
    vid = c["vehicle_id"]
    snaps = conn.execute("SELECT recorded_at, captured_at, soc, charging, charge_power_kw, remaining_min FROM snapshots "
                         "WHERE vehicle_id=? AND recorded_at BETWEEN ? AND ? ORDER BY recorded_at, id",
                         (vid, c["started_at"], c["ended_at"])).fetchall()
    reports: list = []
    counted_twice = False  # a repeated "charging" report with power: what made the energy too high
    for s in snaps:  # each report once, at the car's time
        if reports and s["captured_at"] and s["captured_at"] == reports[-1]["captured_at"]:
            counted_twice = counted_twice or bool(s["charging"] and s["charge_power_kw"])
            continue
        reports.append(s)
    last_i = next((i for i in range(len(reports) - 1, -1, -1) if reports[i]["charging"]), None)
    if not counted_twice or last_i is None:
        return 0
    pts = [{"recorded_at": _reported(r), "soc": r["soc"], "charge_power_kw": r["charge_power_kw"],
            "remaining_min": r["remaining_min"]} for r in reports]
    kwh, eff = battery_kwh(conn, vid), _efficiency(conn, vid)
    energy = sum(_step_energy(a, b, kwh, eff) for a, b in zip(pts, pts[1:], strict=False))
    if energy <= 0 and c["energy_battery_kwh"]:
        energy = c["energy_battery_kwh"]
    closing, last_pt = pts[-1], pts[last_i]
    soc = closing["soc"] if closing["soc"] is not None else c["end_soc"]
    guess = None if reports[-1]["charging"] else _estimate_end(last_pt, closing["recorded_at"], soc, kwh, eff)
    ended = guess or (closing["recorded_at"] if not reports[-1]["charging"] else last_pt["recorded_at"])
    ended = min(ended, c["ended_at"], key=lambda x: _dt(x))
    dur = round((_dt(ended) - _dt(c["started_at"])).total_seconds() / 60)
    conn.execute("UPDATE charges SET energy_kwh=?, ended_at=?, duration_min=?, end_estimated=? WHERE id=?",
                 (energy, ended, dur, int(guess is not None), c["id"]))
    conn.execute("UPDATE events SET at=?, detail=? WHERE vehicle_id=? AND kind='charge_end' AND at=?",
                 (ended, f"{energy:.1f} kWh", vid, c["ended_at"]))
    return 1


def repair_petrol_soc(conn) -> int:
    """Once per database: undo readings stored before issue #75 was fixed.

    When a hybrid's reading had no charging part, its SoC was taken from the first fuelStatus engine that reported one.
    On a car whose primary engine burns fuel, that is the fuel level (a Kodiaq iV reported 100 %), and the reading was
    stored as not charging, so the battery seemed to jump and phantom charges were inferred. Those readings are
    recognisable: every value the charging part sets is empty. Their SoC and charging state become unknown, as the
    recorder stores such a reading now, and the inferred charges are worked out again (user-edited ones are kept).
    Returns how many readings changed."""
    if conn.execute("SELECT 1 FROM settings WHERE key=?", (REPAIRED_PETROL_SOC_KEY,)).fetchone():
        return 0
    n = 0
    for r in conn.execute("SELECT vehicle_id, json FROM vehicle_state WHERE key='fuel'").fetchall():
        try:
            fuel = json.loads(r["json"]) or {}
        except (TypeError, ValueError):
            continue
        engines = [e for e in (fuel.get("primary"), fuel.get("secondary")) if isinstance(e, dict)]
        first = next((e for e in engines if e.get("soc") is not None), None)
        if first is None or first.get("engine_type") == "ELECTRIC":
            continue  # the fallback took a battery level: nothing wrong
        vid = r["vehicle_id"]
        changed = conn.execute(
            "UPDATE snapshots SET soc=NULL, charging=NULL WHERE vehicle_id=? AND soc IS NOT NULL AND charge_state IS NULL "
            "AND range_km IS NULL AND charge_power_kw IS NULL AND target_soc IS NULL AND plug_connected IS NULL", (vid,)).rowcount
        if changed:
            n += changed
            infer_charges(conn, vid)
    set_setting(conn, REPAIRED_PETROL_SOC_KEY, "1")
    conn.commit()
    return n


def _repair_charge(conn, c) -> int:
    vid = c["vehicle_id"]
    snaps = conn.execute("SELECT recorded_at, soc, charging, charge_power_kw, remaining_min FROM snapshots WHERE vehicle_id=? "
                         "AND recorded_at BETWEEN ? AND ? ORDER BY recorded_at, id", (vid, c["started_at"], c["ended_at"])).fetchall()
    pairs = list(zip(snaps, snaps[1:], strict=False))
    last = next((s for s in reversed(snaps) if s["charging"]), None)
    if last is None or snaps[-1]["charging"] or not any(_hours(a["recorded_at"], b["recorded_at"]) > MAX_GAP_H for a, b in pairs):
        return 0
    kwh, eff = battery_kwh(conn, vid), _efficiency(conn, vid)
    energy = sum(_step_energy(a, b, kwh, eff) for a, b in pairs)
    if energy <= 0 and c["energy_battery_kwh"]:
        energy = c["energy_battery_kwh"]
    soc = snaps[-1]["soc"] if snaps[-1]["soc"] is not None else c["end_soc"]
    guess = _estimate_end(last, snaps[-1]["recorded_at"], soc, kwh, eff)
    ended = guess or c["ended_at"]
    dur = round((_dt(ended) - _dt(c["started_at"])).total_seconds() / 60)
    conn.execute("UPDATE charges SET energy_kwh=?, ended_at=?, duration_min=?, end_estimated=? WHERE id=?",
                 (energy, ended, dur, int(guess is not None), c["id"]))
    conn.execute("UPDATE events SET at=?, detail=? WHERE vehicle_id=? AND kind='charge_end' AND at=?",
                 (ended, f"{energy:.1f} kWh", vid, c["ended_at"]))
    return 1


# ---------------------------------------------------------------------------------------------- inferred charges

INFER_MIN_RISE = 3.0  # percentage points: smaller rises are rounding noise
DEFAULT_EFFICIENCY = 0.90  # wall energy -> battery energy, used only when no real charge has measured it yet
INFER_WINDOW_DAYS = 45


def _anchors(conn, vid, since_iso):
    """Every moment the battery level is known, in time order: readings while parked, and the start/end of each trip."""
    a = []
    for t in conn.execute("SELECT started_at, ended_at, start_soc, end_soc, start_lat, start_lon, end_lat, end_lon, start_place, end_place "
                          "FROM trips WHERE vehicle_id=? AND ended_at IS NOT NULL AND ended_at>=?", (vid, since_iso)):
        if t["start_soc"] is not None and t["started_at"]:
            a.append({"t": t["started_at"], "soc": t["start_soc"], "kind": "drive-start", "lat": t["start_lat"], "lon": t["start_lon"], "place": t["start_place"]})
        if t["end_soc"] is not None:
            a.append({"t": t["ended_at"], "soc": t["end_soc"], "kind": "drive-end", "lat": t["end_lat"], "lon": t["end_lon"], "place": t["end_place"]})
    seen: set[str] = set()
    for r in conn.execute("SELECT recorded_at, captured_at, soc, lat, lon, address FROM snapshots WHERE vehicle_id=? AND soc IS NOT NULL "
                          "AND recorded_at>=? AND (in_motion IS NULL OR in_motion=0) ORDER BY recorded_at, id", (vid, since_iso)):
        # each report once, at the car's time: a sleeping car's old level repeated at a later poll would look like the
        # level at that poll, and a rise reported after it like a charge nobody watched (see _reported)
        if r["captured_at"]:
            if r["captured_at"] in seen:
                continue
            seen.add(r["captured_at"])
        a.append({"t": _reported(r), "soc": r["soc"], "kind": "reading", "lat": r["lat"], "lon": r["lon"], "place": r["address"]})
    a.sort(key=lambda x: _dt(x["t"]))
    return a


def infer_charges(conn, vid: int, days: int = INFER_WINDOW_DAYS) -> int:
    """Charges nobody watched: the battery level went UP between two moments with no driving in between.

    The official API has no charging history and Mate can only see a charge while it polls during it. Every trip stores
    its start and end level, so a trip that starts higher than the previous one ended proves a charge in between.
    These rows are `source='inferred'`: the time window is only "somewhere between the two moments", the energy is the
    level change times the battery capacity (divided by a typical efficiency for the wall figure), the type is unknown.
    Live-detected charges always win: inferred rows that overlap one are dropped. User edits (note, place, cost) are kept."""
    latest = conn.execute("SELECT MAX(t) FROM (SELECT MAX(recorded_at) t FROM snapshots WHERE vehicle_id=? UNION ALL "
                          "SELECT MAX(ended_at) FROM trips WHERE vehicle_id=?)", (vid, vid)).fetchone()[0]
    if not latest:
        return 0
    since = _iso(_dt(latest) - timedelta(days=days))
    anchors = _anchors(conn, vid, since)
    cands: list[dict] = []
    cur = None

    def flush():
        if cur and cur["rise"] >= INFER_MIN_RISE:
            cands.append(cur)

    for a, b in zip(anchors, anchors[1:], strict=False):
        if a["kind"] == "drive-start" or b["kind"] == "drive-end":  # the car was driving between these two: not a charge
            flush()
            cur = None
            continue
        d = b["soc"] - a["soc"]
        if d > 0:
            cur = {"a": a, "b": b, "rise": d} if cur is None else {**cur, "b": b, "rise": cur["rise"] + d}
        else:
            flush()
            cur = None
    flush()

    real = [(r["started_at"], r["ended_at"] or "9999") for r in conn.execute(
        "SELECT started_at, ended_at FROM charges WHERE vehicle_id=? AND COALESCE(source,'detected')!='inferred'", (vid,))]
    kwh = battery_kwh(conn, vid)
    eff = _efficiency(conn, vid)
    keep, n = set(), 0
    for c in cands:
        t0, t1 = c["a"]["t"], c["b"]["t"]
        if any(rs <= t1 and re >= t0 for rs, re in real):  # a live-detected charge already explains this rise
            continue
        batt = round(c["rise"] * kwh / 100, 2) if kwh else None
        place = places.match(conn, c["a"]["lat"], c["a"]["lon"])
        vals = (t1, c["a"]["soc"], c["b"]["soc"], None if batt is None else round(batt / eff, 2), batt,
                round((_dt(t1) - _dt(t0)).total_seconds() / 60), c["a"]["lat"], c["a"]["lon"], c["a"]["place"],
                place["id"] if place else None)
        existing = conn.execute("SELECT id FROM charges WHERE vehicle_id=? AND source='inferred' AND started_at=?", (vid, t0)).fetchone()
        if existing:
            conn.execute("UPDATE charges SET ended_at=?, start_soc=?, end_soc=?, energy_kwh=?, energy_battery_kwh=?, duration_min=?, "
                         "lat=?, lon=?, address=?, geofence_id=? WHERE id=?", (*vals, existing["id"]))
        else:
            conn.execute("INSERT INTO charges(vehicle_id,started_at,source,ended_at,start_soc,end_soc,energy_kwh,energy_battery_kwh,"
                         "duration_min,lat,lon,address,geofence_id) VALUES(?,?,'inferred',?,?,?,?,?,?,?,?,?,?)", (vid, t0, *vals))
            n += 1
        keep.add(t0)
    # inferred rows that no longer hold (a real charge now covers them, or the readings changed), unless the user edited them
    for r in conn.execute("SELECT id, started_at, note, cost_manual, place_kind FROM charges WHERE vehicle_id=? AND source='inferred' AND started_at>=?",
                          (vid, since)).fetchall():
        if r["started_at"] not in keep and not (r["note"] or r["cost_manual"] is not None or r["place_kind"]):
            conn.execute("DELETE FROM charges WHERE id=?", (r["id"],))
    conn.commit()
    return n


def rerate_energy(conn, vid: int) -> int:
    """Energy of the charges read off the battery level, worked out again with the capacity as it is set now: inferred
    charges (level rise) and public charges from a trip export (level gained on the way). Charges inferred while no
    capacity was set have no energy at all until then, and infer_charges only revisits its recent window, so saving the
    capacity is what fixes the whole history. Measured charges and manual costs are left alone. -> rows changed."""
    kwh = battery_kwh(conn, vid)
    if not kwh:
        return 0
    eff = _efficiency(conn, vid)
    n = 0
    for r in conn.execute("SELECT id, start_soc, end_soc FROM charges WHERE vehicle_id=? AND source='inferred' "
                          "AND start_soc IS NOT NULL AND end_soc IS NOT NULL AND end_soc > start_soc", (vid,)).fetchall():
        batt = round((r["end_soc"] - r["start_soc"]) * kwh / 100, 2)
        n += conn.execute("UPDATE charges SET energy_kwh=?, energy_battery_kwh=? WHERE id=?", (round(batt / eff, 2), batt, r["id"])).rowcount
    for r in conn.execute("SELECT c.id, t.public_soc_gained AS gained FROM charges c JOIN trips t ON t.vehicle_id=c.vehicle_id "
                          "AND t.started_at=c.started_at WHERE c.vehicle_id=? AND c.source='import-trip' AND t.public_soc_gained > 0",
                          (vid,)).fetchall():
        batt = round(r["gained"] * kwh / 100, 2)  # as the importer does it (importer._public_charge)
        n += conn.execute("UPDATE charges SET energy_kwh=?, energy_battery_kwh=? WHERE id=?",
                          (round(batt / DEFAULT_EFFICIENCY, 2), batt, r["id"])).rowcount
    conn.commit()
    return n


def measured_efficiency(conn, vid) -> float | None:
    """Pack energy / wall energy over charges that were really measured. Inferred charges and those read off a trip
    export got their wall energy from DEFAULT_EFFICIENCY, so counting them would only report the default back."""
    marks = ",".join("?" * len(costs.INFERRED_SOURCES))
    r = conn.execute("SELECT SUM(energy_battery_kwh) b, SUM(energy_kwh) w FROM charges WHERE vehicle_id=? AND ended_at IS NOT NULL "
                     f"AND COALESCE(source,'detected') NOT IN ({marks}) AND energy_battery_kwh>0 AND energy_kwh>0 "
                     "AND end_soc-start_soc>=20", (vid, *costs.INFERRED_SOURCES)).fetchone()
    if r and r["w"]:
        e = r["b"] / r["w"]
        return e if 0.6 <= e <= 1.0 else None  # a sparse-poll artefact must not distort the estimate
    return None


# ---------------------------------------------------------------------------------------------- trips

def open_trip(conn, vid):
    return conn.execute("SELECT * FROM trips WHERE vehicle_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
                        (vid,)).fetchone()


def _last_parked(conn, vid, before_id):
    """The latest snapshot while parked (or with a known odometer), i.e. where the car last stood still."""
    return conn.execute(
        "SELECT * FROM snapshots WHERE vehicle_id=? AND id<? AND (in_motion=0 OR in_motion IS NULL) "
        "AND (lat IS NOT NULL OR mileage_km IS NOT NULL) ORDER BY recorded_at DESC, id DESC LIMIT 1",
        (vid, before_id)).fetchone()


def _trips(conn, vid, prev, s, snap_id):
    ts, moving = s["ts"], s.get("in_motion") is True
    open_ = open_trip(conn, vid)
    if moving:
        if open_ is None:
            ref = _last_parked(conn, vid, snap_id)
            started = _drive_start(ref, s)
            start_lat, start_lon = (ref["lat"], ref["lon"]) if ref else (None, None)
            place = places.match(conn, start_lat, start_lon)
            conn.execute(
                "INSERT INTO trips(vehicle_id,cloud_id,started_at,start_soc,start_fuel_pct,start_place,start_lat,start_lon,"
                "odo_start,approx,start_geofence_id) VALUES(?,?,?,?,?,?,?,?,?,0,?)",
                (vid, f"drv-{ts}", started, ref["soc"] if ref else s.get("soc"), ref["fuel_pct"] if ref else s.get("fuel_pct"),
                 ref["address"] if ref else None, start_lat, start_lon,
                 (ref["mileage_km"] if ref and ref["mileage_km"] is not None else s.get("mileage_km")),
                 place["id"] if place else None))
            _event(conn, vid, started, "trip_start")
        else:
            conn.execute("UPDATE trips SET end_soc=COALESCE(?,end_soc) WHERE id=?", (s.get("soc"), open_["id"]))
        return
    if open_ is not None:
        # Close on a definite PARKED. An unknown state (position part missing this time) must not end a drive,
        # but a trip that has been "open" for hours is stuck and gets closed with what we have.
        if s.get("in_motion") is False or _hours(open_["started_at"], ts) > STALE_TRIP_H:
            _close_trip(conn, vid, open_, s)
        return
    # Parked and nothing open: did the odometer jump since the previous snapshot with a reading?
    if s.get("mileage_km") is None:
        return
    ref = conn.execute("SELECT * FROM snapshots WHERE vehicle_id=? AND id<? AND mileage_km IS NOT NULL "
                       "ORDER BY recorded_at DESC, id DESC LIMIT 1", (vid, snap_id)).fetchone()
    if ref is None or s["mileage_km"] - ref["mileage_km"] < MIN_TRIP_KM:
        return
    km = s["mileage_km"] - ref["mileage_km"]
    elapsed_h = max(_hours(ref["recorded_at"], ts), 1 / 60)
    if km / elapsed_h > MAX_PLAUSIBLE_KMH:
        # More distance than any car covers in that time: the odometer source changed (or readings were lost for a
        # long while). Do not invent a trip; leave a trace instead.
        _event(conn, vid, ts, "odometer_jump", f"+{km:.0f} km in {elapsed_h:.1f} h, not recorded as a trip")
        return
    ended = _clamp_end(s, ref["recorded_at"])
    start_dt = max(_dt(ref["recorded_at"]), _dt(ended) - timedelta(hours=km / GUESS_KMH))
    _finish(conn, vid, None, s, start_iso=_iso(start_dt), end_iso=ended, km=km, odo_start=ref["mileage_km"],
            start_soc=ref["soc"], start_fuel=ref["fuel_pct"], start=(ref["address"], ref["lat"], ref["lon"]), approx=1)


def _drive_start(ref, s) -> str:
    """When a drive began. The first poll that sees the car moving is usually mid-drive: if the odometer is already
    ahead of the last parked reading, place the start that far back (at a typical speed), never before that reading."""
    ts = s["ts"]
    if ref is None or ref["mileage_km"] is None or s.get("mileage_km") is None:
        return ts
    km = s["mileage_km"] - ref["mileage_km"]
    if km < MIN_TRIP_KM:
        return ts
    return _iso(max(_dt(ref["recorded_at"]), _dt(ts) - timedelta(hours=km / GUESS_KMH)))


def _clamp_end(s, not_before_iso: str) -> str:
    """When the car stopped: the car's own timestamp (position, else the latest report) if it is sane, else the poll time."""
    for cap in (s.get("park_captured_at"), s.get("captured_at")):
        if cap and _dt(not_before_iso) <= _dt(cap) <= _dt(s["ts"]):
            return cap
    return s["ts"]


def _close_trip(conn, vid, t, s):
    odo_start = t["odo_start"]
    km = None
    if odo_start is not None and s.get("mileage_km") is not None:
        km = s["mileage_km"] - odo_start
    ended = _clamp_end(s, t["started_at"])
    _finish(conn, vid, t["id"], s, start_iso=t["started_at"], end_iso=ended, km=km, odo_start=odo_start,
            start_soc=t["start_soc"], start_fuel=t["start_fuel_pct"], start=(t["start_place"], t["start_lat"], t["start_lon"]),
            approx=0)


def _finish(conn, vid, trip_id, s, *, start_iso, end_iso, km, odo_start, start_soc, start_fuel, start, approx):
    if km is not None and km < MIN_TRIP_KM:
        if trip_id is not None:  # the car moved but the odometer did not: not a real trip
            conn.execute("DELETE FROM trips WHERE id=?", (trip_id,))
        return
    minutes = max(1, round((_dt(end_iso) - _dt(start_iso)).total_seconds() / 60))
    p = profile.load(conn, vid)
    kwh = battery_kwh(conn, vid)
    end_soc = s.get("soc")
    end_fuel = s.get("fuel_pct")
    energy = fuel = None
    # A car without fuel keeps the old rule: an unchanged SoC is a 0 kWh trip. A car that also burns fuel needs a real
    # drop, or a fuel-only trip would be stored as "0.0 kWh by the SoC delta".
    soc_used = start_soc is not None and end_soc is not None and (start_soc > end_soc or (start_soc == end_soc and not p.has_fuel))
    if (p.can_charge or p.drivetrain == "unknown") and kwh and soc_used:
        energy = round((start_soc - end_soc) * kwh / 100, 2)
    tank = tank_capacity(conn, vid)
    if p.has_fuel and tank and start_fuel is not None and end_fuel is not None and km and km >= 2:
        drop = start_fuel - end_fuel
        if drop > 0:  # a refuel is not negative consumption
            fuel = round(drop / 100 * tank, 2)
    if energy is not None and fuel is not None:
        basis = "mixed"
    elif energy is not None:
        basis = "soc_delta"
    elif fuel is not None:
        basis = "fuel"
    else:
        basis = "none"
    per100 = round(energy / km * 100, 1) if energy is not None and km and km >= 2 else None
    fuel_per100 = round(fuel / km * 100, 2) if fuel is not None and km and km >= 2 else None
    route = [{"lat": start[1], "lon": start[2], "place": start[0], "soc": start_soc},
             {"lat": s.get("lat"), "lon": s.get("lon"), "place": s.get("address"), "soc": end_soc}]
    route = [p for p in route if p["lat"] is not None and p["lon"] is not None]
    start_place = places.match(conn, start[1], start[2])
    end_place = places.match(conn, s.get("lat"), s.get("lon"))
    links = (start_place["id"] if start_place else None, end_place["id"] if end_place else None)
    vals = (end_iso, km, minutes, round(km / minutes * 60, 1) if km else None, per100, fuel_per100, energy, fuel, basis,
            end_soc, end_fuel, s.get("address"), s.get("lat"), s.get("lon"), s.get("mileage_km"), json.dumps(route), approx)
    if trip_id is not None:
        conn.execute(
            "UPDATE trips SET ended_at=?,distance_km=?,duration_min=?,avg_speed_kmh=?,avg_kwh_100km=?,fuel_l_100km=?,"
            "energy_kwh=?,fuel_l=?,energy_basis=?,end_soc=?,end_fuel_pct=?,end_place=?,end_lat=?,end_lon=?,odo_end=?,"
            "route_json=?,approx=?,start_geofence_id=?,end_geofence_id=? WHERE id=?",
            (*vals, *links, trip_id))
    else:
        conn.execute(
            "INSERT INTO trips(ended_at,distance_km,duration_min,avg_speed_kmh,avg_kwh_100km,fuel_l_100km,energy_kwh,"
            "fuel_l,energy_basis,end_soc,end_fuel_pct,end_place,end_lat,end_lon,odo_end,route_json,approx,vehicle_id,"
            "cloud_id,started_at,odo_start,start_soc,start_fuel_pct,start_place,start_lat,start_lon,start_geofence_id,"
            "end_geofence_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*vals, vid, f"odo-{start_iso}", start_iso, odo_start, start_soc, start_fuel, start[0], start[1], start[2], *links))
    _event(conn, vid, end_iso, "trip_end", f"{km:.1f} km" if km is not None else None)
