# Dashboard developer guide

Vanilla ES modules, no build step, no npm at runtime. Served from `skoda_mate/static/`, shell in `index.html`.

## Facts that shape every page (read first)
The data source is the **official MyŠkoda Public API** (see `docs/superpowers/specs/2026-11-23-official-api-rewrite.md`).
It gives one live reading per request (20 requests/hour/car), **no history**. Therefore:
- **Trips and charges are derived by Mate** from snapshots (odometer, parked/driving state, charging power). Label them
  honestly: trip times are accurate to the poll interval, `approx=1` trips were found only through an odometer jump, energy
  needs the battery capacity the user enters in Settings (`overview.needs_capacity`). Costs use a price in effect at the
  event: a manual price on the trip or charge (`trips.electric_price_manual`, `trips.fuel_price_manual`,
  `charges.price_kwh_manual`, `charges.cost_manual`) first, then a place's rate of that date (`place_price_history`
  through `pricing.Book.place_at`; the `geofences` price columns are only the rate in effect now) or evcc's metered
  cost, then the
  `price_history` point in effect (newest `valid_from` at or before the event, one series per kind; before the first
  point the first point is used), otherwise unknown, never zero.
- **Not available** (never offer, never fake): lock/unlock, honk, a real wake-up, route/speed traces, outside temperature,
  maintenance/warnings, battery health (only an *estimate*), push updates. `overview.unavailable` lists them with reasons.
  The header's *Wake up car* is a workaround and says so: command `wake_up` re-sends the car's own charge mode. Its
  first use shows a note on the 12 V battery (hidden per browser with `localStorage.wakeNoteHidden`). The poller can
  also send it by itself (`auto_wake` settings, `poller.auto_wake`, logged with source `auto`).
- `poller.asleep`: the last report shows an active state (charging, climate, driving) but is older than 30 minutes, so
  the car has most likely fallen asleep and the state may be out of date. `lib/chargestate.js` adds a note for it, and
  lets evcc's live wallbox state win over an old "charging" report at home (`chargeStateView(…).charging`).
- A missing field means *unknown*, not false/zero. `null` booleans must render as "unknown"/"–", never as "closed"/"off".
- Gate every control and page on `overview.features`, `overview.parts` and `overview.commands[].supported`; show the
  reason (`parts[x].reason`) instead of hiding silently.
- Commands return 202 = "request performed", not "done": say so, then `ctx.refresh()`.

## Shell contract (`static/app.js`)
A page is `static/pages/<name>.js`: `export default async function (root, ctx) { ...; return cleanup? }`.
`ctx`: `api` (get/post/put/patch/del → JSON, throws Error with the server's message), `vid`, `vin`, `params` (regex groups,
e.g. trip id), `query` (URLSearchParams from the hash), `overview` (latest, refreshed every 30 s), `settings`, `currency`,
`nav(path)`, `toast(msg, kind)`, `t`, `f` (format.js), `refresh()` (reload overview + header), `onTick(fn)` (called
every 30 s, and with `changed = true` after Refresh now), `setTitle()`. A page still loading when the user moves on
cannot register a tick handler any more, and leaving a page closes its open dialogs (`closeAll()` in `route()`).
Switching cars drops the previous car's overview at once; a late answer for it is ignored.

**Tabs stay open for days.** The shell is built for that; keep to these rules:
- `onTick(fn)` calls `fn(changed)`. `changed` is true when the overview (apart from the `poller` block, whose countdown
  changes on every call) differs from the last tick, or when the connection just came back. A page that refetches or
  redraws on a tick does so only `if (changed)`, as Battery and Statistics do; Overview also redraws now and then because
  ages ("reported 5 min ago") move with the clock.
- Ticks never overlap and back off after failures (2 failures skip 1 tick, 3 skip 3, more skip 7); a banner says the data
  is stale, and the tick loop stops while the browser is offline. A new `/health` version shows a "reload" banner.
- Every `api` call has a timeout (15 s for a GET, 60 s otherwise) and throws an Error with `timeout: true`.
- A Leaflet map keeps listening to window resizes until `map.remove()`. `mapView` registers every map; the router disposes
  them when a page is left, and a page that redraws (a charge, a trip) lets go of the maps it replaced.
  `scripts/dom-smoke/longrun.mjs` checks all of this in a real browser with a sped-up clock.

Routes live in one table, `PAGES` in `app.js`: `{ path, name, label?, icon?, section?, sepBefore? }`. The sidebar
(`label` present), the router, the nav highlight (`section`) and the preloaded modules all derive from it, so a page is
one entry plus its `pages/<name>.js`. Detail routes reuse a page module with a different pattern and name their section
(`trips/:id` → `trip` in section `trips`).

`''` overview · `trips` · `trips/:id` → `trip` · `charges` · `charges/:id` → `charge` · `battery` ·
`fuel` · `control` · `prices` · `stats` · `map` · `places` · `places/:id` → `place` · `events` · `import` ·
`settings` · `system` · `system/:tab` → `system` (`status|capabilities|calls|diagnostics`). The old `#/capabilities`
link redirects to `system/capabilities`.

The car's `profile` gates the pages: `charges` needs `can_charge`, `battery` needs `has_battery`, and `fuel` needs
`has_fuel`. Overview, Control, Prices, Statistics, Map, Places, Activity, Settings and System stay. Statistics shows its
Charging tab only for `can_charge` and its Parked tab only for `has_battery`; the monthly table shows electric or fuel
columns to match. A car with `drivetrain: unknown` keeps every page and shows a banner until Mate can classify it; a
direct link to a hidden page renders `Not available for this car`, never a 404.

## Libraries (`static/lib/`)
`dom.js` h()/svg()/mount()/clear() — **no innerHTML, ever** (names, addresses and notes come from outside).
`ui.js` card, stat, chip, button, asyncButton, banner, empty, loading, field, seg, kv, socBar, table, modal (returns its
`close`), closeAll, confirmDialog, toast. `optimistic.js` the Start/Stop toggle that shows the state a command heads for
until the car confirms it (Overview quick controls and Control). `chargestate.js` `CHARGE_STATE` (the labels) and
`chargeStateChips(snapshot, loadpoint, emsPauses, tariff)`. `charts.js` lineChart (`gaps: [{from, to}]` shades stretches without data and draws no line across
them), barChart, sparkline. `mapview.js` mapView (Leaflet from cdnjs, OpenStreetMap tiles, optional marker
clustering, offline fallback).
`car.js` carView. `quality.js` checkLabel/actionLabel, the data-quality names shared by System and the Activity List
tab. `icons.js` icon(name) (see ICON_NAMES). `format.js` km/mi aware formatters (`f.km`, `f.cons`, `f.kwh`,
`f.money`, `f.duration`, `f.dateTime`, `f.dayLabel`, `f.shortPlace`, `f.placeName`, …). `i18n.js` `t('English', vars)`, `tn(one, other, n)`, `N_`,
`tm`/`tx` for backend messages; German goes into `i18n/de.json` ([TRANSLATIONS.md](TRANSLATIONS.md)). `style.css` holds tokens and components; page styles live in
`pages-a.css` / `pages-b.css` (loaded by `index.html`), keep a new rule next to the page it belongs to.

`setup.js` with `setup.html` / `login.html` is the one deliberate exception: it renders before a session (and before
the language setting) exists, so it is English-only and outside `t()` coverage.

## Places and the map
`places.py` owns the geofences, matching, assignment and summaries; `routers/places.py` exposes CRUD, and the map
endpoint in `routers/reports.py` reads them. Trips store `start_geofence_id`/`end_geofence_id`, charges `geofence_id`.
Matching is backend work, never a page: it runs when those rows are written and when a place is created or edited. One
home row (a partial unique index), radius 20–5000 m, smallest radius wins, ties go to the lower id. `assign_all()`
rewrites every trip and charge after a place is created or edited (and once per start), so a moved or shrunk place
never leaves stale links; deleting a place clears the links to it.

`GET /api/places` returns summaries (`visit_count`, `day_count`, `charge_count`, `last_seen`);
`GET /api/places/{id}` adds visits, the newest 100 charges and their totals. Both take `tz_offset` so day counts use the
viewer's local day. The pages are `pages/places.js` (map, list, detected clusters, form exported for reuse) and
`pages/place.js` (detail, reusing that form).

`GET /api/vehicles/{vid}/map?limit=` (1–2000, default 1000) returns `parked`, `charges`, `trips`, `places`, `limit`,
`current` and `tariff`. Parked clusters carry `place_id`; charges and trips carry their geofence ids. The map page asks
for 1000; **Show all** asks for 2000, each layer newest first. `mapView({...})` draws one circle per place, and only a
circle with an `id` is clickable — the legacy ownerless `circle` stays passive. Focusing an item in the list paints
only that item's place circle (none when it has no place) and fits the view to that item alone (the "Car now" pin stays
drawn but carries `noFit`, so a car parked far away does not zoom the view out); **Show everything** restores all of
them. Pins cluster by
default through leaflet.markercluster 1.5.3 (cdnjs, SRI): markers are drawn immediately, the cluster group replaces
them only once the plugin loads, and a failed load leaves the plain pins in place. Markers with `noCluster` (trip
endpoints) or `draggable` stay in a separate plain layer above the clusters. Circles and lines sit in their own layer
under the clusters.

## Activity, parked loss and data quality
The route `#/events` is the **Activity** page (`pages/events.js`) with two tabs: **Timeline** (`GET /timeline`, local
days, `tz_offset`) and **List** (the event log, which also records quality fixes and reviews). Parked loss (`GET
/parked-loss`) feeds the **Parked** tab of Statistics and the parked card on Overview, which fails soft. The **Data
quality** card lives on `#/system` (`pages/system.js`, `GET /quality`, `POST /quality/fix` and `/quality/review`).
`lib/quality.js` also holds `sampleNode`, the translated line for one finding. `lib/ui.js` `modal(title, body,
actions, { onClose })` calls `onClose` once however the dialog closes, and `confirmDialog` resolves `false` on Escape,
a scrim click and Cancel (only the topmost dialog reacts to Escape). All logic is backend work in `activity.py` and
`quality.py`; a page only renders what it gets. What the numbers mean, the fixes and the review rules are in
[ACTIVITY.md](ACTIVITY.md).

Timeline details (`pages/events.js`): a precision note under the legend, a week line from `summary` above the days, and a
day line that adds climate, "not heard from", km and cost (prefixed "at least" when `cost_partial`) only when non-zero.
`lib/dates.js` holds the pure helpers: `dayStartMs` and `barBox` position bars in the server's day (`tz_offset`, never
the browser's midnight, so a DST week is stable), `monthsAgo` clamps a month step to the month's last day, and `isoDay`
is the one local `YYYY-MM-DD` of a date. Only drive
and charge bars with a record are buttons; `tl-estimated` dims estimated intervals. The previous-week button stops at
today minus 30. Statistics keeps its tab bar in loading and error states, shares one period control between its tabs,
remembers the tab and the period in `sessionStorage` (wrapped in try/catch) and asks for `/stats` only on Overview.
`lib/floor.js` is the one place for the "below the detection floor" display (zero median or zero energy), used by the
Overview parked card and the Parked tab. The Overview card draws after the first page paint and again when the
parked-loss answer arrives; if every stand is flagged as an unrecorded charge it shows the quiet line with the count.
Its subtitle stays two translated fragments around the number, because `t()` takes a single argument.

## Insight
`analytics.py` owns charging and driving insight and the projected range; the routes are in `routers/reports.py`.
`pages/stats.js` has the tabs Overview, Charging, Driving and Parked. The two insight tabs are rendered by
`lib/insight-charging.js` and `lib/insight-driving.js` (data in, nodes out), the weekday × hour grid with its table
fallback is `lib/heatmap.js`, and the Battery card is `lib/rangecard.js`. One sequence number in `stats.js` stops a late
answer from drawing over another tab or period. What the numbers mean is in [INSIGHTS.md](INSIGHTS.md).

## Automation
`automation.py` names the events of a reading (`collect`), which `recorder.ingest` returns; only the poller passes them
to `Cloud.dispatch`, which queues webhooks (`webhooks.py`) and publishes them on MQTT. `ha_values.py` holds what Mate
derives for MQTT. The webhook worker belongs to the app's lifespan, not to the Škoda connection. The Settings card is
`lib/automation.js`. Events and delivery rules: [WEBHOOKS.md](WEBHOOKS.md).

## Quality bar
Mobile first (360 px), keyboard operable, visible focus, labels on inputs, colour never the only signal, respects
`prefers-reduced-motion`, light and dark via the CSS variables only (no hard-coded colours), empty/loading/error states
for every fetch, destructive actions confirmed. Look at `pages/overview.js` for the house style.

## Verifying without a browser
`scripts/dom-smoke` needs Node 26 (`.nvmrc`, `nvm use`) and one `npm ci`. `run.mjs` renders routes in jsdom against a
running server (see its header) and reports console errors, error banners and the rendered text. Use `FULL=1` to print
complete page text. It does not run Leaflet or layout, so also read your own code critically for layout and a11y.

## API (see `skoda_mate/routers/`, shapes in `tests/test_web.py`)
One module per area: `pages`, `auth`, `setup`, `mqtt`, `vehicles`, `trips`, `charges`, `reports`, `places`,
`settings`. They share `AppContext` (`context.py`, via `deps.ContextDep`) for auth, the current vehicle and derived
values.

`GET /api/vehicles` · `GET|PUT /api/settings` · `GET|PUT /api/settings/mqtt` · `POST /api/settings/mqtt/test` ·
`GET|POST /api/places` · `GET|PUT|DELETE /api/places/{id}` ·
`GET /api/vehicles/{id}/overview|capabilities|stats|battery|history|events|map|commands|raw|calls|diagnostics` ·
`GET /api/vehicles/{id}/trips|trips/{tid}|charges|charges/{cid}` · `POST …/refresh` · `POST …/command {name, params}` ·
`POST …/trips/merge` · `POST …/trips/{tid}/unmerge` · `POST …/import/trips` · `PATCH …/charges/{cid}` ·
`PUT /api/trips/{tid}/note` · `PUT /api/vehicles/{id}` (battery_kwh) · `POST …/home-here` ·
`GET …/export/{trips|charges|events|snapshots}.csv` · `GET /api/backup` · `POST /api/login|logout` ·
setup: `GET /api/setup/status`, `POST /api/setup/login|skoda|vehicles`, `DELETE /api/setup/skoda|vehicles/{vin}`,
`PUT /api/setup/spin`.
