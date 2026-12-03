"""Settings: tariff, poll intervals, units, language, theme and the battery capacity per car."""
from __future__ import annotations

from dataclasses import asdict

from fastapi import APIRouter
from pydantic import BaseModel

from .. import costs, languages, messages, places, recorder, store
from ..deps import ContextDep
from ..poller import AUTO_WAKE_DEFAULT_MIN, AUTO_WAKE_MAX_MIN, AUTO_WAKE_MIN_MIN, AUTO_WAKE_PER_DAY
from ..presenters import rows
from ..store import get_setting, set_setting

router = APIRouter()


class SettingsBody(BaseModel):
    tariff: dict | None = None
    battery_kwh: dict | None = None  # {vehicle_id: kWh}
    poll_idle_s: int | None = None
    poll_active_s: int | None = None
    command_reserve: int | None = None
    units: str | None = None
    language: str | None = None
    theme: str | None = None
    battery_kwh_default: float | None = None
    ems_pauses: bool | None = None  # an energy manager pauses charging: its "charging system error" is shown as a pause
    auto_wake: bool | None = None  # wake a car whose "charging" report has gone silent (poller.auto_wake)
    auto_wake_after_min: int | None = None  # minutes of silence before that


@router.get("/api/settings")
def get_settings(ctx: ContextDep):
    conn = ctx.conn
    idle, active = ctx.poller.intervals() if ctx.poller else (1200, 300)
    # A stored code that is not offered (a downgrade, a hand edit) reads as English.
    language = languages.BY_CODE.get(get_setting(conn, "language", "en"), languages.DEFAULT)
    return {"tariff": ctx.tariff(), "poll_idle_s": idle, "poll_active_s": active, "poll_min_s": 180,
            "command_reserve": store.int_setting(conn, "command_reserve", 4, 0, 10),
            "units": get_setting(conn, "units", "km"), "language": language.code, "locale": language.locale,
            "languages": [asdict(x) for x in languages.LANGUAGES],
            "theme": get_setting(conn, "theme", "auto"),
            "ems_pauses": get_setting(conn, "ems_pauses", "0") == "1",
            "auto_wake": get_setting(conn, "auto_wake", "0") == "1",
            "auto_wake_after_min": store.int_setting(conn, "auto_wake_after_min", AUTO_WAKE_DEFAULT_MIN, AUTO_WAKE_MIN_MIN, AUTO_WAKE_MAX_MIN),
            "auto_wake_limits": {"min": AUTO_WAKE_MIN_MIN, "max": AUTO_WAKE_MAX_MIN, "per_day": AUTO_WAKE_PER_DAY},
            "battery_kwh_default": get_setting(conn, "battery_kwh"),
            "vehicles": [{"id": v["id"], "name": v["name"], "vin": v["vin"], "battery_kwh": v["battery_kwh"],
                          "drivetrain": v["drivetrain"], "fuel_type": v["fuel_type"], "tank_capacity": v["tank_capacity"],
                          "fuel_unit": v["fuel_unit"], "fuel_price": v["fuel_price"]}
                         for v in rows(conn.execute("SELECT * FROM vehicles ORDER BY id"))]}


@router.put("/api/settings")
def put_settings(body: SettingsBody, ctx: ContextDep):
    conn = ctx.conn
    if body.tariff is not None:
        try:
            new = costs.clean_tariff(body.tariff)
        except (ValueError, TypeError) as e:
            raise messages.UserError(400, e) from e
        costs.save_tariff(conn, {**ctx.tariff(), **new})
        # Legacy clients still send the home coordinates with the tariff; keep the home place in step. An omitted or
        # cleared coordinate is not a home: it leaves the place alone (clean_tariff refuses non-finite ones).
        lat, lon = new.get("home_lat"), new.get("home_lon")
        if lat is not None and lon is not None:
            places.upsert_home(conn, lat, lon, new.get("home_radius_m"))
    for key, val, lo, hi in (("poll_idle_s", body.poll_idle_s, 180, 6 * 3600), ("poll_active_s", body.poll_active_s, 180, 3600),
                             ("command_reserve", body.command_reserve, 0, 10),
                             ("auto_wake_after_min", body.auto_wake_after_min, AUTO_WAKE_MIN_MIN, AUTO_WAKE_MAX_MIN)):
        if val is not None:
            if not lo <= val <= hi:
                raise messages.UserError(400, messages.SETTING_RANGE(key=key, lo=lo, hi=hi))
            set_setting(conn, key, str(val))
    for key, choice, allowed in (("units", body.units, ("km", "mi")), ("language", body.language, tuple(languages.BY_CODE)),
                                 ("theme", body.theme, ("auto", "light", "dark"))):
        if choice is not None:
            if choice not in allowed:
                raise messages.UserError(400, messages.SETTING_CHOICE(key=key, choices=", ".join(allowed)))
            set_setting(conn, key, choice)
    if body.ems_pauses is not None:
        set_setting(conn, "ems_pauses", "1" if body.ems_pauses else "0")
    if body.auto_wake is not None:
        set_setting(conn, "auto_wake", "1" if body.auto_wake else "0")
    if body.battery_kwh_default is not None:
        if not 10 <= body.battery_kwh_default <= 200:
            raise messages.UserError(400, messages.BATTERY_RANGE)
        set_setting(conn, "battery_kwh", str(body.battery_kwh_default))
    conn.commit()
    if body.battery_kwh_default is not None:  # cars without their own capacity use the default: recompute their kWh
        for (vid,) in conn.execute("SELECT id FROM vehicles WHERE battery_kwh IS NULL OR battery_kwh=0").fetchall():
            recorder.rerate_energy(conn, vid)
    p = ctx.poller
    if p:
        for rt in p.rt.values():
            rt.budget.configure(reserve=store.int_setting(conn, "command_reserve", 4, 0, 10))
    return get_settings(ctx)
