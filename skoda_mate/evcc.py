"""evcc (https://evcc.io): the real price of home charges, solar share included. An optional module: everything about
PV surplus charging lives here and works only while evcc is set up (`pricing` is the switch the rest of Mate asks).

evcc already knows what each wallbox session cost: it meters the energy and prices every kWh by where it came from
(PV surplus at the feed-in tariff you give up, home battery, grid). Mate reads `GET /api/sessions` from evcc on the
local network, matches each session to the Mate charge it overlaps most, and stores the result on the charge
(`evcc_*` columns). `costs.charge_cost` then asks `charge_price` before the flat home tariff; a manual cost still wins.
A feed-in tariff set here reprices the solar share; without one evcc's own price stands.

No Škoda request is involved, so this does not touch the request budget. evcc's read API needs no login.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlsplit

import httpx

from . import messages
from .store import get_setting, set_setting

_LOG = logging.getLogger(__name__)

DEFAULT_CONFIG = {"enabled": False, "url": "",
                  "vehicles": {},  # Mate vehicle id (as text) -> evcc vehicle title: which evcc car is which Škoda
                  "vehicle": "",  # before the mapping: one free-text filter (read by vehicle_map, replaced on save)
                  "feedin_kwh": None}  # feed-in tariff for the solar share; None = evcc's own price
SYNC_EVERY_S = 300
TIMEOUT_S = 10
# Mate sees a charge start and end only at its polls (minutes apart), evcc to the second: allow that much slack.
SLACK = timedelta(minutes=30)
MIN_KWH = 0.05  # a session that only plugged in (no energy) prices nothing
_FRACTION = re.compile(r"(\.\d{6})\d+")  # evcc writes nanoseconds; fromisoformat wants at most microseconds


# ------------------------------------------------------------------ settings
def load_config(conn) -> dict:
    c = dict(DEFAULT_CONFIG)
    with suppress(ValueError, TypeError):
        c.update({k: v for k, v in json.loads(get_setting(conn, "evcc", "{}")).items() if k in DEFAULT_CONFIG})
    return c


def clean_config(raw: dict) -> dict:
    """Validate user input; raises ValueError with a message the dashboard can show."""
    out: dict = {}
    if "enabled" in raw:
        out["enabled"] = bool(raw["enabled"])
    if "url" in raw:
        url = str(raw["url"] or "").strip().split("#")[0].rstrip("/")
        if url:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.query or parts.username:
                raise ValueError(messages.EVCC_ADDRESS)
        out["url"] = url
    if "vehicle" in raw:
        out["vehicle"] = str(raw["vehicle"] or "").strip()[:80]
    if "vehicles" in raw:
        if not isinstance(raw["vehicles"], dict):
            raise ValueError(messages.EVCC_VEHICLE_MAP)
        m = {str(k): str(v or "").strip()[:80] for k, v in raw["vehicles"].items() if str(k).isdigit()}
        m = {k: v for k, v in m.items() if v}
        if len({_key(v) for v in m.values()}) < len(m):
            raise ValueError(messages.EVCC_ONE_CAR_PER_VEHICLE)
        out["vehicles"], out["vehicle"] = m, ""  # the mapping replaces the old single filter
    if "feedin_kwh" in raw:  # can be cleared: empty = use evcc's own price
        feedin = None if raw["feedin_kwh"] in (None, "") else float(raw["feedin_kwh"])
        if feedin is not None and not 0 <= feedin <= 1000:
            raise ValueError(messages.EVCC_FEEDIN_RANGE)
        out["feedin_kwh"] = feedin
    return out


def is_active(conf: dict) -> bool:
    return bool(conf.get("enabled") and conf.get("url"))


def _key(title) -> str:
    """evcc vehicle titles are compared exactly, ignoring case and stray spaces (evcc writes " Skoda Enyaq 60")."""
    return str(title or "").strip().casefold()


def vehicle_map(conn) -> dict[int, str]:
    """Mate vehicle id -> evcc vehicle title. Empty = nothing linked: every session counts, the first loadpoint is used.
    An older single free-text filter ("Enyaq") still works: it belongs to the first car, as the evcc title it names."""
    conf = load_config(conn)
    m = {int(k): v for k, v in (conf["vehicles"] or {}).items() if str(k).isdigit() and v}
    if not m and conf["vehicle"]:
        first = conn.execute("SELECT MIN(id) FROM vehicles").fetchone()[0]
        if first is not None:
            want = _key(conf["vehicle"])
            hits = [t for t in (load_status(conn).get("vehicles") or []) if want in _key(t)]
            m = {first: hits[0] if len(hits) == 1 else conf["vehicle"]}
    return m


def pricing(conn) -> dict | None:
    """What `costs` needs to price a home charge from evcc, or None while evcc is not set up. This is the one switch:
    without it no charge is priced, placed or shown with evcc data."""
    conf = load_config(conn)
    if not is_active(conf):
        return None
    # evcc's own feed-in tariff (from the last sync): what evcc priced the solar share at, so an override can swap it
    return {"feedin_kwh": conf["feedin_kwh"], "evcc_feedin_kwh": load_status(conn).get("feedin_kwh")}


def charge_price(charge: dict, tariff: dict) -> float | None:
    """The price of a home charge metered by evcc, or None (evcc off, or no session for this charge). evcc's own price,
    which already holds the real grid price (dynamic tariffs included) and the solar share at evcc's feed-in tariff.
    With a feed-in tariff set in Mate, only the solar share is repriced: evcc's feed-in value out, Mate's in. evcc
    reports its feed-in tariff only as it is now, so that is the one taken out (none: evcc priced solar at 0)."""
    p = tariff.get("evcc")
    if p is None or charge.get("evcc_cost") is None:
        return None
    kwh, solar = charge.get("evcc_kwh"), charge.get("evcc_solar_pct")
    if p["feedin_kwh"] is None or not kwh or solar is None:
        return charge["evcc_cost"]
    solar_kwh = kwh * min(max(solar, 0), 100) / 100
    return charge["evcc_cost"] + solar_kwh * (p["feedin_kwh"] - (p.get("evcc_feedin_kwh") or 0))


def clear(conn) -> None:
    """Forget every evcc value on the charges (evcc switched off): they fall back to the tariff."""
    conn.execute("UPDATE charges SET evcc_kwh=NULL, evcc_cost=NULL, evcc_solar_pct=NULL, evcc_sessions=NULL "
                 "WHERE evcc_sessions IS NOT NULL")
    set_setting(conn, "evcc_status", "{}")
    conn.commit()


def clear_when_off(conn) -> None:
    """At start: no evcc values linger on the charges while evcc is not set up."""
    if not is_active(load_config(conn)):
        clear(conn)


def load_status(conn) -> dict:
    with suppress(ValueError, TypeError):
        return json.loads(get_setting(conn, "evcc_status", "{}"))
    return {}


# ------------------------------------------------------------------ evcc data
def _ts(value) -> datetime | None:
    """evcc timestamp -> aware UTC datetime; None for missing or Go's zero time (a session still running)."""
    if not value or str(value).startswith("0001-"):
        return None
    try:
        d = datetime.fromisoformat(_FRACTION.sub(r"\1", str(value)).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.astimezone(UTC) if d.tzinfo else d.replace(tzinfo=UTC)


def _num(value) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def parse_sessions(raw) -> list[dict]:
    """The useful part of evcc's session list: start, end, metered kWh, price, solar share and the evcc vehicle.
    Sessions without energy are dropped."""
    if isinstance(raw, dict):  # evcc before 0.200 wrapped every answer in {"result": ...}
        raw = raw.get("result")
    if not isinstance(raw, list):
        raise ValueError(messages.EVCC_NO_SESSIONS)
    out = []
    for s in raw:
        if not isinstance(s, dict):
            continue
        start, kwh = _ts(s.get("created")), _num(s.get("chargedEnergy"))
        if start is None or not kwh or kwh < MIN_KWH:
            continue
        out.append({"id": s.get("id"), "start": start, "end": _ts(s.get("finished")), "kwh": kwh,
                    "price": _num(s.get("price")), "solar_pct": _num(s.get("solarPercentage")),
                    "vehicle": str(s.get("vehicle") or "").strip()})
    return out


def for_vehicles(sessions: list[dict], vmap: dict[int, str]) -> list[dict]:
    """With cars linked: only sessions of a linked evcc vehicle, each tagged with its Mate car (`vid`); a guest's or an
    unlinked car's session is dropped. Nothing linked: every session, for any car."""
    if not vmap:
        return [{**s, "vid": None} for s in sessions]
    owner = {_key(t): vid for vid, t in vmap.items()}
    return [{**s, "vid": owner[_key(s["vehicle"])]} for s in sessions if _key(s["vehicle"]) in owner]


async def fetch_sessions(url: str, transport: httpx.AsyncBaseTransport | None = None):
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport, follow_redirects=False) as client:
        r = await client.get(f"{url}/api/sessions")
        r.raise_for_status()
        return r.json()


async def fetch_state(url: str, transport: httpx.AsyncBaseTransport | None = None, timeout: float = TIMEOUT_S) -> dict:
    async with httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False) as client:
        r = await client.get(f"{url}/api/state")
        r.raise_for_status()
        state = r.json()
    if isinstance(state, dict) and isinstance(state.get("result"), dict):  # evcc before 0.200
        state = state["result"]
    if not isinstance(state, dict):
        raise ValueError(messages.EVCC_NO_STATE)
    return state


def identity_of(state: dict) -> dict:
    """Who answered: evcc's version and site title. An answer without a version is not evcc; one with `apiReady`
    false is evcc still starting up (older versions have no such flag)."""
    version = str(state.get("version") or "").strip()
    if not version:
        raise ValueError(messages.EVCC_NOT_EVCC)
    if state.get("apiReady") is False:
        raise ValueError(messages.EVCC_STARTING)
    return {"version": version[:40], "site": str(state.get("siteTitle") or "").strip()[:80] or None}


def feedin_of(state: dict) -> float | None:
    """The feed-in tariff configured in evcc (`tariffFeedIn`, per kWh), or None when evcc has none."""
    v = _num(state.get("tariffFeedIn"))
    return v if v is not None and 0 <= v <= 1000 else None


def vehicles_of(state: dict) -> list[str]:
    """The vehicles configured in evcc, by the title evcc shows (for the vehicle choice in Settings)."""
    v = state.get("vehicles")
    items = v.items() if isinstance(v, dict) else []
    titles = {str((d.get("title") if isinstance(d, dict) else None) or name).strip() for name, d in items}
    return sorted(t for t in titles if t)


# ------------------------------------------------------------------ charge mode (evcc's own three modes, nothing more)
MODES = ("off", "smart", "now")  # evcc 0.3xx: Off / Smart / Fast
LIVE_TIMEOUT_S = 3  # the dashboard asks on every tick: an evcc that is offline must not hold the page up


def pick_loadpoint(state, vehicle: str | None = None, single_car: bool = False) -> dict | None:
    """The loadpoint of an evcc vehicle (by title, exactly). Without a vehicle only evcc's single loadpoint: with several,
    which one the car is at would be a guess. A single linked car with a single loadpoint gets that one even when evcc
    has not recognised the car there yet. -> {id (evcc's 1-based number), title, mode, connected, charging} or None."""
    lps = [lp if isinstance(lp, dict) else {} for lp in (state.get("loadpoints") or [])] if isinstance(state, dict) else []
    if not lps:
        return None
    if vehicle is None:
        idx: int | None = 0 if len(lps) == 1 else None
    else:
        idx = next((i for i, lp in enumerate(lps) if _key(lp.get("vehicleTitle")) == _key(vehicle)), None)
        if idx is None and single_car and len(lps) == 1:
            idx = 0
    if idx is None:
        return None
    lp = lps[idx]
    name = str(lp.get("vehicleName") or "")  # evcc's internal name ("db:16"), the key for the vehicle endpoints
    car = (state.get("vehicles") or {}).get(name) if isinstance(state.get("vehicles"), dict) else None
    car = car if isinstance(car, dict) else {}
    return {"id": idx + 1, "title": str(lp.get("title") or ""), "mode": lp.get("mode"),
            "connected": bool(lp.get("connected")), "charging": bool(lp.get("charging")),
            # Ziel-SoC: what evcc charges to now (a session limit, else the vehicle's); Min-SoC: the vehicle's setting
            "limit_soc": _soc(lp.get("effectiveLimitSoc"), lp.get("limitSoc")),
            "min_soc": _soc(car.get("minSoc"), lp.get("effectiveMinSoc"), zero=True), "vehicle_name": name or None}


def _soc(*values, zero: bool = False) -> int | None:
    """The first usable charge level in percent. evcc writes 0 for an unset limit (unknown here); a minimum of 0 is
    real (no minimum), so `zero` keeps it."""
    for v in values:
        n = _num(v)
        if n is not None and (n >= 0 if zero else n > 0) and n <= 100:
            return round(n)
    return None


async def loadpoint(conn, vehicle_id: int | None = None, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """The charge mode of the loadpoint a car is at, as the dashboard shows it. {available: False} while evcc is not
    set up, for a car that is not linked while others are, and while no car is linked but evcc has several wallboxes
    (which one is this car's would be a guess): no evcc control at all then."""
    conf = load_config(conn)
    if not is_active(conf):
        return {"available": False}
    vmap = vehicle_map(conn)
    title = vmap.get(vehicle_id) if vehicle_id is not None else None
    if vmap and title is None:
        return {"available": False}
    base = {"available": True, "error": None, "error_i18n": None, "modes": list(MODES), "vehicle": title}
    try:
        state = await fetch_state(conf["url"], transport, LIVE_TIMEOUT_S)
    except (httpx.HTTPError, ValueError) as e:
        return {**base, **_error(e)}
    if title is None and isinstance(state.get("loadpoints"), list) and len(state["loadpoints"]) > 1:
        return {"available": False}
    lp = pick_loadpoint(state, title, single_car=len(vmap) == 1)
    if lp is None:  # a linked car at none of evcc's wallboxes, or an evcc without any
        return {**base, "at_wallbox": False} if title else {**base, **_error(ValueError(messages.EVCC_NO_LOADPOINT))}
    return {**base, "at_wallbox": True, **lp}


async def knows_charging(conn, vehicle_id: int, lat: float | None, lon: float | None,
                         transport: httpx.AsyncBaseTransport | None = None) -> bool:
    """Whether evcc can tell right now if this car charges, so waking it to find out is not needed (poller.auto_wake):
    evcc readable, a wallbox for the car, and the car's last position at the home place. The dashboard then shows
    evcc's view of a silent "charging" report (lib/chargestate.js, same home rule): plugged in and charging or not, or
    no car connected. Away from home evcc knows nothing about the car."""
    lp = await loadpoint(conn, vehicle_id, transport)
    if not lp.get("available") or lp.get("error") or not lp.get("at_wallbox"):
        return False
    from .costs import distance_m, load_tariff  # costs imports this module
    t = load_tariff(conn)
    if lat is None or lon is None or t.get("home_lat") is None or t.get("home_lon") is None:
        return False
    return distance_m(t["home_lat"], t["home_lon"], lat, lon) <= (t.get("home_radius_m") or 150)


def _error(e: Exception) -> dict:
    """{error, error_i18n} for a failed talk with evcc: our own message, or the network error inside one."""
    why = (messages.EVCC_UNREACHABLE(error=f"{type(e).__name__}: {e}"[:250]) if isinstance(e, httpx.HTTPError)
           else messages.of(e))
    return {"error": str(why)[:300], "error_i18n": messages.i18n(why)}


async def set_mode(conn, mode: str, vehicle_id: int | None = None, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Switch evcc's charge mode at the car's loadpoint (POST /api/loadpoints/{id}/mode/{mode}) and return it as evcc
    reports it now. Only the loadpoint `loadpoint` finds for the car, never a guess between several wallboxes."""
    if mode not in MODES:
        raise ValueError(messages.EVCC_MODE)
    return await _post(conn, vehicle_id, transport, lambda lp: f"/api/loadpoints/{lp['id']}/mode/{mode}")


# Ziel-SoC and Min-SoC, in 5 % steps like evcc's own sliders. The target is evcc's session limit at the loadpoint (it
# falls back to the vehicle's own limit when the car is unplugged); the minimum belongs to the evcc vehicle.
SOC_STEP = 5
SOC_RANGE = {"limit": (20, 100), "min": (0, 100)}


async def set_soc(conn, kind: str, soc, vehicle_id: int | None = None,
                  transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Set the Ziel-SoC (POST /api/loadpoints/{id}/limitsoc/{soc}) or the Min-SoC of the evcc vehicle at the car's
    loadpoint (POST /api/vehicles/{name}/minsoc/{soc}), and return the loadpoint as evcc reports it now."""
    if kind not in SOC_RANGE:
        raise ValueError(messages.EVCC_SOC_KIND)
    lo, hi = SOC_RANGE[kind]
    if isinstance(soc, bool) or not isinstance(soc, int | float) or soc != int(soc) or not lo <= soc <= hi or soc % SOC_STEP:
        raise ValueError(messages.EVCC_SOC_RANGE(lo=lo, hi=hi, step=SOC_STEP))
    soc = int(soc)

    def path(lp: dict) -> str:
        if kind == "limit":
            return f"/api/loadpoints/{lp['id']}/limitsoc/{soc}"
        if not lp.get("vehicle_name"):
            raise ValueError(messages.EVCC_NO_VEHICLE)
        return f"/api/vehicles/{quote(lp['vehicle_name'], safe=':')}/minsoc/{soc}"

    return await _post(conn, vehicle_id, transport, path)


async def _post(conn, vehicle_id: int | None, transport: httpx.AsyncBaseTransport | None, path) -> dict:
    """POST one evcc setting for the loadpoint the car is at (`path(loadpoint)`), then read it back. Only the
    loadpoint `loadpoint` finds for the car: the linked car's, or evcc's only one; never a guess between several."""
    lp = await loadpoint(conn, vehicle_id, transport)
    if not lp["available"]:
        raise ValueError(messages.EVCC_NOT_ENABLED)
    if lp.get("error"):
        raise ValueError(messages.from_i18n(lp["error_i18n"]))
    if not lp.get("at_wallbox"):
        raise ValueError(messages.EVCC_NOT_AT_WALLBOX)
    url = load_config(conn)["url"]
    async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=transport, follow_redirects=False) as client:
        r = await client.post(f"{url}{path(lp)}")
        r.raise_for_status()
    return await loadpoint(conn, vehicle_id, transport)


# ------------------------------------------------------------------ matching
def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%S+00:00")  # the format Mate stores, so text comparison in SQL works


def _overlap(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> float:
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


def _maybe_home(c, tariff: dict) -> bool:
    """Whether a charge can have been at the home wallbox: marked Home, at the home place, or with no place to tell (no
    linked place and no position, or no home set). A charge at another place, or away from home, never gets an evcc
    session: a guest's session at home must not price your car's charge at work at the same time."""
    from .costs import distance_m  # costs imports this module
    if c["place_kind"] in ("home", "public"):
        return c["place_kind"] == "home"
    if c["place"] is not None:
        return c["place"] == "home"
    if None in (c["lat"], c["lon"], tariff.get("home_lat"), tariff.get("home_lon")):
        return True
    return distance_m(tariff["home_lat"], tariff["home_lon"], c["lat"], c["lon"]) <= (tariff.get("home_radius_m") or 150)


def assign(conn, sessions: list[dict], now: datetime | None = None) -> int:
    """Give each evcc session to the charge it overlaps most (of its Mate car when `vid` is set, see for_vehicles; DC
    charges and charges that cannot be at home never get one), then write the totals onto the charges. Only the time
    span the sessions cover is rewritten: a charge there that no longer matches is cleared, older charges keep their
    figures, so an evcc that answers with few or no sessions (reset, new database) wipes nothing. -> charges priced."""
    from .costs import load_tariff  # costs imports this module
    now = now or datetime.now(UTC)
    tariff = load_tariff(conn)
    per_charge: dict[int, list[dict]] = {}
    for s in sessions:
        s_end = s["end"] or now
        car = "AND c.vehicle_id=? " if s.get("vid") is not None else ""
        cands = conn.execute(
            "SELECT c.id, c.started_at, c.ended_at, c.lat, c.lon, c.place_kind, g.kind AS place FROM charges c "
            "LEFT JOIN geofences g ON g.id = c.geofence_id WHERE c.started_at <= ? AND (c.ended_at IS NULL OR c.ended_at >= ?) "
            f"{car}AND COALESCE(c.charge_type,'') != 'DC'",
            (_iso(s_end + SLACK), _iso(s["start"] - SLACK), *([s["vid"]] if car else []))).fetchall()
        best, best_overlap = None, 0.0
        for c in cands:
            c0, c1 = _ts(c["started_at"]), _ts(c["ended_at"]) or now
            if c0 is None or not _maybe_home(c, tariff):
                continue
            ov = _overlap(c0 - SLACK, c1 + SLACK, s["start"], s_end)
            if ov > best_overlap:
                best, best_overlap = c["id"], ov
        if best is not None:
            per_charge.setdefault(best, []).append(s)
    if sessions:  # rewrite only the span evcc reported on
        since = min(s["start"] for s in sessions) - SLACK
        conn.execute("UPDATE charges SET evcc_kwh=NULL, evcc_cost=NULL, evcc_solar_pct=NULL, evcc_sessions=NULL "
                     "WHERE started_at >= ? AND evcc_sessions IS NOT NULL", (_iso(since),))
    for cid, ss in per_charge.items():
        kwh = sum(s["kwh"] for s in ss)
        priced = [s for s in ss if s["price"] is not None]
        cost = round(sum(s["price"] for s in priced), 4) if len(priced) == len(ss) else None
        with_solar = [s for s in ss if s["solar_pct"] is not None]
        solar = (round(sum(s["solar_pct"] * s["kwh"] for s in with_solar) / sum(s["kwh"] for s in with_solar), 1)
                 if with_solar else None)
        conn.execute("UPDATE charges SET evcc_kwh=?, evcc_cost=?, evcc_solar_pct=?, evcc_sessions=? WHERE id=?",
                     (round(kwh, 3), cost, solar, len(ss), cid))
    conn.commit()
    return len(per_charge)


# ------------------------------------------------------------------ background sync
class EvccSync:
    """Pulls evcc's sessions every few minutes while enabled. Every failure is logged and shown on the Prices page;
    the prices from the last good sync stay on the charges."""

    def __init__(self, conn, transport: httpx.AsyncBaseTransport | None = None):
        self.conn, self.transport = conn, transport
        self.task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()

    async def sync_now(self) -> dict:
        conf = load_config(self.conn)
        if not is_active(conf):
            return self.status()
        async with self._lock:
            status = load_status(self.conn)
            status["last_try"] = time.time()
            try:
                # first make sure it is evcc that answers (its state carries the version), then read the sessions
                state = await fetch_state(conf["url"], self.transport)
                status.update(**identity_of(state), feedin_kwh=feedin_of(state), vehicles=vehicles_of(state))
                sessions = for_vehicles(parse_sessions(await fetch_sessions(conf["url"], self.transport)), vehicle_map(self.conn))
                matched = assign(self.conn, sessions)
                status.update(ok=True, error=None, error_i18n=None, last_ok=time.time(), sessions=len(sessions), matched=matched)
            except (httpx.HTTPError, ValueError) as e:
                _LOG.warning("evcc sync from %s failed: %s", conf["url"], e)
                status.update(ok=False, **_error(e))  # the template too, so the dashboard shows it in the user's language
            set_setting(self.conn, "evcc_status", json.dumps(status))
            self.conn.commit()
        return self.status()

    def status(self) -> dict:
        conf = load_config(self.conn)
        st = load_status(self.conn)
        state = "disabled" if not is_active(conf) else "ok" if st.get("ok") else "error" if "ok" in st else "waiting"
        err = state == "error"
        return {"state": state, "error": st.get("error") if err else None, "error_i18n": st.get("error_i18n") if err else None,
                "last_ok": st.get("last_ok"),
                "last_try": st.get("last_try"), "sessions": st.get("sessions"), "matched": st.get("matched"),
                "version": st.get("version"), "site": st.get("site"),  # who answered: shown next to Connected
                "feedin_kwh": st.get("feedin_kwh"),  # evcc's own feed-in tariff, None when evcc has none
                "vehicles": st.get("vehicles") or []}  # the vehicles evcc knows, for the choice in Settings

    def poke(self) -> None:
        self._wake.set()

    async def run(self) -> None:
        while True:
            try:
                await self.sync_now()
            except Exception:  # never let the loop die on something unexpected
                _LOG.exception("evcc sync crashed")
            self._wake.clear()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), SYNC_EVERY_S)

    def start(self) -> None:
        self._wake = asyncio.Event()
        self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
