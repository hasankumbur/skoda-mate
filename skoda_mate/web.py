"""FastAPI app: configuration, lifespan, middleware and router wiring. Nothing else.

The routes live in `routers/` (pages, auth, setup, mqtt, evcc, vehicles, trips, charges, reports, places, prices,
settings, webhooks), the state they share in `context.py`, the Škoda/MQTT connection in `cloud.py`, the evcc sync in `evcc.py`,
the row shaping in `presenters.py`. This module is the only place that knows about all of them.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from . import costs, demo, messages, places, pricing, recorder, schema
from .auth import Auth
from .client import SkodaApi
from .cloud import Cloud
from .config import Config
from .context import AppContext
from .evcc import EvccSync, clear_when_off
from .middleware import BodyLimit, SecurityHeaders
from .poller import Poller
from .routers import auth as auth_routes
from .routers import charges, evcc, mqtt, pages, quality, reports, settings, setup, trips, vehicles
from .routers import places as places_routes
from .routers import prices as prices_routes
from .routers import webhooks as webhook_routes
from .secrets_store import SecretBox

_LOG = logging.getLogger(__name__)
HERE = Path(__file__).parent


def create_app(cfg: Config | None = None, conn=None, poller: Poller | None = None, api_factory=SkodaApi) -> FastAPI:
    """`conn`, `poller` and `api_factory` can be injected (tests). Otherwise the dashboard login and the Škoda API key
    come from the database, where the /setup form put them (never from environment variables)."""
    cfg = cfg or Config.from_env()
    conn = conn or schema.connect(cfg.db_path)
    key_path = None if cfg.db_path == ":memory:" else str(Path(cfg.db_path).with_name("secret.key"))
    box = SecretBox(key_path)
    login = Auth(box.key, conn)
    recorder.repair_charge_gaps(conn)  # once: charges recorded before gaps in the readings were handled (issue #8)
    recorder.repair_petrol_soc(conn)  # once: a hybrid's petrol level stored as battery SoC (issue #75)
    recorder.repair_repeated_reports(conn)  # once: a sleeping car's repeated "charging" report counted again at each poll
    for v in conn.execute("SELECT id FROM vehicles").fetchall():  # backfill charges that can be read off existing trips/readings
        recorder.infer_charges(conn, v["id"])
    places.assign_all(conn)  # once per start: link rows stored before places existed (or before a place was moved)
    clear_when_off(conn)  # the evcc module's data exists only while evcc is set up
    pricing.ensure(conn, costs.load_tariff(conn))  # seed the timeline once, at EPOCH, from the current prices
    pricing.catch_up(conn)  # a dated change whose day came while Mate was stopped

    ctx = AppContext(
        conn=conn, cfg=cfg, auth=login, box=box, cloud=Cloud(conn, box, cfg, poller), api_factory=api_factory,
        evcc=EvccSync(conn),
        setup_file=None if cfg.db_path == ":memory:" else Path(cfg.db_path).with_name("setup-code.txt"),
    )
    ctx.init_setup_code()

    @asynccontextmanager
    async def lifespan(_app):
        if cfg.demo and ctx.poller is None:
            _start_demo(ctx)
        await ctx.cloud.start_saved(api_factory)
        # demo mode makes no network requests: no webhook deliveries and no evcc
        ours = not cfg.demo and ctx.cloud.webhooks.start()  # also resumes what was still waiting at the last stop
        if not cfg.demo:
            ctx.evcc.start()
        yield
        await ctx.evcc.stop()
        await ctx.cloud.stop()
        if ours:
            await ctx.cloud.webhooks.stop()

    app = FastAPI(title="Škoda Mate", lifespan=lifespan, dependencies=[Depends(ctx.guard)])
    # Added last = runs first: headers wrap everything, and the size check runs before any body is parsed.
    app.add_middleware(BodyLimit, authorized=ctx.authorized)
    app.add_middleware(SecurityHeaders)
    app.add_exception_handler(messages.UserError, messages.user_error_response)  # refusals with their template
    app.state.ctx = ctx
    app.state.setup_code = ctx.setup_code  # for tests; people read the code from the log
    static_dir = HERE / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    for module in (pages, auth_routes, setup, mqtt, evcc, vehicles, trips, charges, reports, quality, places_routes,
                   prices_routes, settings, webhook_routes):
        app.include_router(module.router)
    return app


def _start_demo(ctx: AppContext) -> None:
    """DEMO=1: a fictional car (or two) and ~60 days of history, no account and no network."""
    conn = ctx.conn
    if not conn.execute("SELECT 1 FROM vehicles WHERE vin=?", (demo.DEMO_VIN,)).fetchone():
        demo.seed(conn)
        demo.seed_webhook(conn, ctx.box)
    if ctx.cfg.demo_cars >= 3:
        if not conn.execute("SELECT 1 FROM vehicles WHERE vin=?", (demo.DEMO_VIN3,)).fetchone():
            demo.seed_phev(conn)
        if not conn.execute("SELECT 1 FROM vehicles WHERE vin=?", (demo.DEMO_VIN4,)).fetchone():
            demo.seed_diesel(conn)
        vins = [demo.DEMO_VIN, demo.DEMO_VIN3, demo.DEMO_VIN4]
    else:
        if ctx.cfg.demo_cars >= 2 and not conn.execute("SELECT 1 FROM vehicles WHERE vin=?", (demo.DEMO_VIN2,)).fetchone():
            demo.seed(conn, rng_seed=11, vin=demo.DEMO_VIN2, name=demo.SECOND["name"], plate=demo.SECOND["plate"],
                      model=demo.SECOND["model"], render_url=None)
        vins = [demo.DEMO_VIN, *([demo.DEMO_VIN2] if ctx.cfg.demo_cars >= 2 else [])]
    def latest(vin):
        row = conn.execute("SELECT id FROM vehicles WHERE vin=?", (vin,)).fetchone()
        return recorder.last_snapshot(conn, row["id"]) if row else None

    pricing.ensure(conn, costs.load_tariff(conn))  # the demo cars exist only now, so seed their fuel points here
    last, phev, diesel = latest(demo.DEMO_VIN), latest(demo.DEMO_VIN3), latest(demo.DEMO_VIN4)
    ctx.cloud.start(demo.DemoApi(odo=(last["mileage_km"] if last and last["mileage_km"] else 14820),
                                 soc=(last["soc"] if last and last["soc"] is not None else 64.0), vins=vins,
                                 phev_soc=(phev["soc"] if phev and phev["soc"] is not None else None),
                                 phev_fuel=(phev["fuel_pct"] if phev and phev["fuel_pct"] is not None else None),
                                 phev_odo=(phev["mileage_km"] if phev and phev["mileage_km"] else None),
                                 diesel_fuel=(diesel["fuel_pct"] if diesel and diesel["fuel_pct"] is not None else None),
                                 diesel_odo=(diesel["mileage_km"] if diesel and diesel["mileage_km"] else None)), vins)


def app():  # uvicorn --factory skoda_mate.web:app
    return create_app()
