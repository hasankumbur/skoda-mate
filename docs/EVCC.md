# evcc

Škoda Mate can use [evcc](https://evcc.io) to tell solar charging from grid charging at home. This page explains why,
what Mate takes from evcc, and where the line is.

## Why evcc, and why not more

evcc is a mature, well-maintained product. It knows practically every wallbox on the market, controls them, follows
the PV surplus and meters every charging session. Mate does not rebuild any of that, and it does not try to mirror
evcc's features in its own dashboard either.

Mate needs one thing from it: knowing whether a home charge ran on cheap solar power or on electricity from the grid.
A kWh from your own PV costs you only the feed-in tariff you give up (often around 8 ct); a kWh from the grid costs
the full price (often around 30 ct). Without that distinction every home charge would be priced as grid power. evcc
already measures exactly this, so Mate reads it instead of building its own inverter or meter integration.

Everything else stays in evcc: charging plans, battery control, the choice of wallbox and how it is driven. Use evcc's
own interface for those.

The one thing Mate takes over as a small convenience is evcc's basic control: the three charge modes Off, Smart and
Fast, and on the Control page the Target SoC and Min SoC. If Mate is already open and you want to switch to fast
charging or charge a little further, you should not have to change to another app for that. A limit set at the
wallbox also costs no Škoda request, unlike the car's own charge limit. Anything beyond that stays in evcc.

## What Mate uses

| What | evcc endpoint | Purpose |
|---|---|---|
| Charging sessions | `GET /api/sessions` | Metered energy, price and solar share of each wallbox session, matched to Mate's charges |
| Loadpoint state | `GET /api/state` | evcc's version, site name and `apiReady` (to confirm evcc answers and is ready), the current charge mode, Target and Min SoC, whether the car is connected or charging, evcc's feed-in tariff and its vehicle list |
| Charge mode | `POST /api/loadpoints/{id}/mode/{mode}` | The three basic modes, Off / Smart / Fast, on Overview and Control |
| Target SoC | `POST /api/loadpoints/{id}/limitsoc/{soc}` | evcc's charge limit for the current session (Control); once the car is unplugged evcc falls back to the vehicle's own limit |
| Min SoC | `POST /api/vehicles/{name}/minsoc/{soc}` | The evcc vehicle's minimum, charged at full power even without sun (Control) |

That is the whole list. All five are local requests that evcc answers without a login. Mate never calls an endpoint
that needs evcc's admin password: it cannot read or change evcc's configuration, devices, tariffs, logs or backups.

## Setting it up

1. In Mate, open **Settings → Energy manager (EMS)**, next to Home Assistant; evcc is its first section.
2. Enter evcc's address on your network, for example `http://192.168.1.10:7070`, and tick **Enabled**.
3. Pick your car from the list of vehicles evcc knows; the list fills in once the address is saved.
4. The **feed-in tariff** on the Charge prices page, under Home, comes from evcc and is read-only. Tick **Override
   feed-in tariff** only if evcc cannot provide one: a second value in Mate can drift apart from the one evcc uses.

evcc's remote access (via evcc.cloud) is not needed: Mate talks to evcc on the local network.

Demo mode (`DEMO=1`) makes no network requests, so evcc cannot be set up there: saving the settings, syncing and
changing the charge mode or a SoC are refused ("Demo mode sends nothing over the network.").

## How it works

- Every 5 minutes Mate first reads evcc's state. Only an answer that carries evcc's version counts as evcc, and only
  once it reports `apiReady` (an evcc still starting up is an error until then; versions without the flag count as
  ready). Settings then shows it next to Connected (for example "evcc 0.319.1 · Zu Hause"). Anything else at the
  address is an error, and no sessions are read from it.
- Mate then reads evcc's sessions and gives each one to the Mate charge it overlaps most in time. These
  requests stay on your network and do not count against Škoda's request budget.
- Only a charge that can have been at the home wallbox gets a session: one marked Home, one at the home place, or one
  without a place to tell (no linked place and no position, or no home place set). DC charges, charges marked Public,
  charges at another place and charges away from home never do, so a guest's session at home cannot price your car's
  charge at work at the same time. A linked place that is not home also wins over evcc when Mate decides home or public.
- Each sync rewrites only the time span evcc's sessions cover: older charges keep their evcc figures, so an evcc that
  answers with few or no sessions (after a reset or with a new database) wipes nothing.
- A home charge with an evcc session then costs what it really cost: the price evcc calculated for the session, with
  the grid share at evcc's real grid price (dynamic tariffs included) and the solar share at evcc's feed-in tariff.
  With the feed-in tariff overridden in Mate, only the solar share is repriced: evcc's feed-in value out, Mate's in.
  evcc reports its feed-in tariff only as it is now, so that is the value taken out (none: evcc priced solar at 0).
- A cost entered by hand always wins; evcc's metered price comes before a flat rate set on the home place (Places).
- The charge-mode buttons on Overview and Control act on the wallbox your car is at, as evcc sees it. If it is at none
  of evcc's wallboxes, there are no buttons. With no car linked to an evcc vehicle Mate only controls evcc's single
  wallbox; with several there is no evcc control at all, as which one the car is at would be a guess.
- Overview and Control ask evcc on every refresh (30 s) but never wait for it: an evcc that is offline holds nothing
  up, and a slider being moved is not reset by a refresh.
- Target SoC and Min SoC (Control only) are sliders in 5 % steps with − and + buttons. There is no "Set" button: the
  value goes to evcc once it has settled for a moment. Min SoC needs the vehicle evcc recognises at the wallbox.
- In Smart mode evcc charges at full power up to the Min SoC and above it only with solar surplus. While it waits (Smart,
  car connected, not charging, level from the Min SoC up to the target, the car at the home place), Overview and
  Control show a "Paused by evcc" label with that explanation. Since Škoda API 1.2.0 the car reports such a long pause as a charging error with the
  reason `ERROR_CHARGING_SYSTEM`; during evcc's pause Mate shows only the label and the note, not the error. Fast or
  Off, a level below the Min SoC, an unreadable evcc or any other error reason (a plug lock error, no grid voltage)
  keep the red error: then it is worth a look.
- A parked car reports only when it wakes up, so after the cable is pulled it may still say "plugged in" or "charging
  error" for a while. evcc sees the wallbox live: while the car stands at the home place (Places) and evcc reports no
  car connected, Overview and Control show "Cable not connected" with a note that this comes from evcc, and Start
  charging is disabled. Away from home, or without a home place or a position, the car's own state stands.
- The same goes for a charge that ends while the car sleeps: Škoda keeps its last report ("charging") until the car
  wakes up. When that report is more than 10 minutes old, the car is at the home place and evcc's wallbox has the car
  connected but is not charging, Overview and Control show "Plugged in, not charging" with an "According to evcc" chip
  and a note on when the car last reported, and hide power and time left. If evcc sees no car connected, "Cable not
  connected" as above, with the same chip. evcc is only this fallback, never the main source: it knows only the home
  wallbox, says no more than charging yes/no, and cannot tell a guest's car at the wallbox from yours when no evcc
  vehicle is linked. A fresher report from the car always
  wins: right after a start evcc may not have caught up yet. The stored readings, the event log, Home Assistant and
  webhooks keep what the car reported.
- For the same reason the automatic wake-up (Settings → Polling) leaves such a car alone: while evcc can be read and
  the car's last position is at the home place, evcc already says whether it charges. Away from home, or with evcc
  unreachable, a silent "charging" report is woken as without evcc (`evcc.knows_charging`).
- If evcc cannot be reached, the prices from the last good sync stay and Settings shows the error.

## Other energy managers

Mate only knows evcc. For any other energy manager (EMS) that pauses charging while there is too little sun, the
**Energy manager (EMS)** card in Settings has a second section, **Other energy manager**, with a switch: with it on,
the car's `ERROR_CHARGING_SYSTEM` is shown as "Charging interrupted" instead of a red error; other error reasons still
show. While it is off and no evcc is set up for the car, that error carries a short question about an energy manager
with a link to Settings. The switch changes only what Overview and Control show: the event log, Home Assistant and
webhooks still report the error as the car sends it. An energy manager Mate could ask, as it asks evcc, is welcome as
an issue.

## Off means off

evcc support is an optional module (`skoda_mate/evcc.py`). While it is not set up, none of it is visible or active:
no solar share, no feed-in tariff, no charge-mode buttons, and every charge is priced from your tariff alone.
Switching it off removes the evcc figures from all charges.

## Security

evcc lets any device on your network switch its charge mode; that is how evcc is designed. Mate does not widen that:
the browser never talks to evcc directly, only to Mate, and Mate's evcc endpoints sit behind the dashboard login. Each
mode or SoC change made through Mate is recorded in the car's event log.
