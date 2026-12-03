// Overview: the car, battery and range, charging, status, climate, position, last trip/charge, SoC history.
import { h, mount } from '../lib/dom.js';
import { icon } from '../lib/icons.js';
import { asyncButton, card, chip, empty, fuelNeeds, kv, socBar, stat, toast } from '../lib/ui.js';
import { carView } from '../lib/car.js';
import { lineChart } from '../lib/charts.js';
import { mapView } from '../lib/mapview.js';
import * as f from '../lib/format.js';
import { t, tx, tn, N_ } from '../i18n.js';
import { estimateNote, liveSoc } from '../lib/livesoc.js';
import { kwhOrFloor, medianLossStat } from '../lib/floor.js';
import { evccModeControl } from '../lib/evcc.js';
import { CHARGE_STATE, chargeStateChips, chargeStateNote, chargeStateView } from '../lib/chargestate.js';
import { optimistic } from '../lib/optimistic.js';
import { isoDay } from '../lib/dates.js';

// The cached profile decides, so a PHEV whose charging part is briefly disabled keeps its battery and plug cards.
// Without a known profile the reported charging part decides, as before.
function caps(o) {
  const known = o?.profile && o.profile.drivetrain !== 'unknown';
  const hasBattery = known ? !!o.profile.has_battery : o?.parts.charging?.available === true;
  return { hasBattery, canCharge: known ? !!o.profile.can_charge : hasBattery };
}

const CLIMATE_STATE = { COOLING: 'Cooling', HEATING: 'Heating', HEATING_AUXILIARY: N_('Heating (auxiliary heater)'), VENTILATION: 'Ventilation' };

export default async function overview(root, ctx) {
  ctx.setTitle(t('Overview'));
  let map = null;
  let history = [];
  let fuelHistory = [];
  let parked = null;  // the last parked-loss answer; null (never answered, or failed) draws no card
  let parkedKey = '';
  // a quick control shows the state its command heads for until the car confirms it, as on Control (lib/optimistic.js)
  const opt = optimistic();
  // evcc's charge mode (optional module): one element, kept across redraws and refreshed with them
  const evccBox = h('div');
  let evccOn = false, evccEl = null;
  // -> true when the box appeared or went, so the page has to redraw; otherwise it was refreshed in place (sliders kept)
  const loadEvcc = async () => {
    if (evccEl && await evccEl.refresh()) return false;
    const was = evccOn;
    const el = await evccModeControl(ctx);
    evccOn = !!el; evccEl = el;
    if (el) mount(evccBox, el);
    return evccOn !== was;
  };

  const state = (o) => {
    const s = o.snapshot || {};
    if (!s.recorded_at) return null;  // the DB column; `ts` only exists inside the poller
    return s;
  };

  /** The parked-loss card's data arrives after the page is on screen; the page draws again only when the answer changed. */
  async function refreshParked() {
    const today = new Date(), weekAgo = new Date(today);
    weekAgo.setDate(weekAgo.getDate() - 6);
    const q = new URLSearchParams({ from: isoDay(weekAgo), to: isoDay(today), min_hours: '6', tz_offset: String(today.getTimezoneOffset()) });
    const out = await ctx.api.get(`/api/vehicles/${ctx.vid}/parked-loss?${q}`).catch(() => null);  // fail soft: no card, the rest stays
    const key = JSON.stringify(out);
    if (key === parkedKey) return;
    parked = out; parkedKey = key;
    render();
  }

  async function draw() {
    const { hasBattery } = caps(ctx.overview);
    history = hasBattery ? await ctx.api.get(`/api/vehicles/${ctx.vid}/history?hours=48`).catch(() => []) : [];
    fuelHistory = !hasBattery && ctx.overview?.profile?.has_fuel
      ? ((await ctx.api.get(`/api/vehicles/${ctx.vid}/fuel?hours=48`).catch(() => null))?.history || []) : [];
    render();
    if (hasBattery) refreshParked();
  }

  function render() {
    const o = ctx.overview;
    const s = state(o);
    if (!s) { mount(root, empty(t('No reading yet'), t('Mate is asking Škoda for the first time. This takes a moment.'), 'refresh')); return; }
    const ch = o.sections.charging, st = o.sections.status, cl = o.sections.climate, pos = o.sections.position, fuel = o.sections.fuel;
    const { hasBattery, canCharge } = caps(o);
    const hasFuel = !!o.profile?.has_fuel || !!fuel;
    const fuelUnit = f.fuelUnit(o.profile?.fuel_unit);
    const cs = CHARGE_STATE[s.charge_state];
    const lp = evccEl?.loadpoint(), ems = ctx.settings?.ems_pauses, csOpts = { asleep: !!o.poller?.asleep };
    // what to show of the charge: evcc may know better than an old report (lib/chargestate.js)
    const view = chargeStateView(s, lp, ems, o.tariff, csOpts);
    const evccUnplugged = view.show === 'unplugged';

    // --- hero: car + battery
    // Charging is shown once: state line, then power / time left / done at. Nothing repeats the battery number or limit.
    const showLimit = s.target_soc != null && s.target_soc > 0;
    const togo = view.charging && showLimit && s.soc != null && s.soc < s.target_soc;
    const typeLabel = s.charge_type && s.charge_type !== 'OFF' ? s.charge_type : null;
    const figs = view.charging ? [
      s.charge_power_kw != null ? [f.kw(s.charge_power_kw), t('Power'), false] : null,
      s.remaining_min != null ? [f.duration(s.remaining_min), showLimit ? t('Until {soc} %', { soc: Math.round(s.target_soc) }) : t('Time left'), true] : null,
      ch?.fully_charged_at ? [f.time(ch.fully_charged_at), t('Done at'), false] : null,
    ].filter(Boolean) : [];
    // no projection from a report the car has most likely stopped giving updates on
    const live = hasBattery && view.charging && !view.stale ? liveSoc(s, o.vehicle?.capacity_kwh) : null;
    const shownSoc = live ? live.soc : s.soc;
    const estNote = estimateNote(live, s);
    const batteryCol = h('div', { class: 'stack' },
      hasBattery ? h('div', null,
        h('div', { class: 'stat' }, h('div', { class: 'label' }, icon('battery', { size: 15 }), t('Battery')),
          h('div', { class: 'row-base' },
            h('div', { class: 'value', style: { fontSize: '44px', marginTop: 0 } }, shownSoc != null ? `${live ? '≈ ' : ''}${Math.round(shownSoc)}` : '–', h('small', null, '%')),
            s.range_km != null ? h('span', { class: 'range' }, hasFuel ? `${t('Electric range')}: ${f.km(s.range_km)}` : t('{distance} range', { distance: f.km(s.range_km) })) : null), estNote),
        socBar(shownSoc, s.target_soc, { togo: togo && shownSoc < s.target_soc }),
        showLimit ? h('div', { class: 'limit-lbl' }, h('span', { class: s.target_soc > 88 ? 'end' : '', style: s.target_soc > 88 ? null : { left: `${s.target_soc}%` } }, `${t('Charge limit')} ${Math.round(s.target_soc)} %`)) : null) : null,
      fuel ? h('div', { class: 'stack' }, stat(t('Fuel'), s.fuel_pct != null ? `${Math.round(s.fuel_pct)}` : '–', { unit: '%', ic: 'gauge',
        sub: s.fuel_range_km != null ? t('{distance} range', { distance: f.km(s.fuel_range_km) }) : null }),
        // the car's own total (never electric + fuel added up by Mate); for a car with only fuel it equals the fuel range
        s.total_range_km != null && hasBattery ? h('div', { class: 'small' }, `${t('Total range')}: ${f.km(s.total_range_km)}`) : null,
        fuelNeeds(o)) : null,
      canCharge && cs && view.charging ? h('div', { class: 'status-line' }, icon('bolt', { size: 16 }), t(cs[0]), typeLabel ? [h('span', { class: 'sep' }, '·'), h('span', { class: 'meta' }, typeLabel)] : null)
        : canCharge && cs ? h('div', { class: 'row' }, ...chargeStateChips(s, lp, ems, o.tariff, csOpts), typeLabel && view.show !== 'idle' ? chip(typeLabel, '') : null) : null,
      canCharge ? chargeStateNote(s, lp, ems, o.tariff, csOpts) : null,
      figs.length ? h('div', { class: 'figs', style: { gridTemplateColumns: `repeat(${figs.length}, minmax(0, 1fr))` } },
        ...figs.map(([n, l, lead]) => h('div', { class: ['fig', lead ? 'lead' : ''] }, h('span', { class: 'n' }, n), h('span', { class: 'l' }, l)))) : null,
      !hasBattery && !fuel ? h('div', { class: 'muted' }, t('No battery or fuel data reported by this car.')) : null);
    const hero = card(null, h('div', { class: 'grid g2', style: { alignItems: 'center' } }, carView(o, view.charging), batteryCol), { cls: 'hero' });

    // --- stat row
    const stats = h('div', { class: 'grid auto' },
      card(null, stat(t('Odometer'), s.mileage_km != null ? f.num(f.toDist(s.mileage_km)) : '–', { unit: f.distUnit(), ic: 'gauge', sub: o.sections.info?.license_plate })),
      card(null, stat(t('Climate'), cl ? (cl.running ? t(CLIMATE_STATE[cl.state] || 'Running') : t('Off')) : '–', {
        ic: 'thermo', sub: cl ? `${t('target {temp}', { temp: f.temp(cl.target?.value ?? s.climate_target) })}${cl.reach_at && cl.running ? ` · ${t('ready {time}', { time: f.time(cl.reach_at) })}` : ''}` : o.parts.airConditioning?.reason })),
      // evcc sees the cable pulled at home before the car reports it (lib/chargestate.js)
      canCharge ? card(null, evccUnplugged ? stat(t('Plug'), t('Not connected'), { ic: 'plug', sub: t('According to evcc') })
        : stat(t('Plug'), s.plug_connected == null ? '–' : s.plug_connected ? t('Connected') : t('Not connected'), {
          ic: 'plug', sub: s.plug_locked == null ? null : s.plug_locked ? t('cable locked') : t('cable unlocked') })) : null);

    // --- position
    const place = pos?.state === 'IN_MOTION' ? t('Driving: the position is not reported while moving') : f.shortPlace(pos?.address);
    const markers = pos?.lat != null ? [{ lat: pos.lat, lon: pos.lon, label: pos.address || t('Parked here') }] : [];
    if (!map && markers.length) map = mapView({ height: 'short', markers, zoom: 15 });
    else if (map && markers.length) map.update({ markers });
    const posCard = card(t('Position'), h('div', { class: 'stack' }, markers.length ? map : empty(t('No position'), place, 'pin'),
      markers.length ? h('div', { class: 'small' }, icon('pin', { size: 14 }), ' ', place) : null,
      pos?.captured_at ? h('div', { class: 'tiny muted' }, t('reported {ago}', { ago: f.ago(pos.captured_at) })) : null), { ic: 'pin' });

    // --- last trip / charge
    const lt = o.last_trip, lc = o.last_charge, ot = o.open_trip;
    const tripCard = card(t('Last trip'), ot ? h('div', { class: 'stack' }, chip(t('Driving now'), 'info', 'route'), h('div', { class: 'small muted' }, `${t('since {date}', { date: f.time(ot.started_at) })} · ${f.shortPlace(ot.start_place)}`))
      : lt ? h('a', { href: `#/trips/${lt.id}`, style: { color: 'inherit', textDecoration: 'none' } }, h('div', { class: 'stack' },
        h('div', null, h('strong', null, `${f.shortPlace(lt.start_place)} → ${f.shortPlace(lt.end_place)}`), h('div', { class: 'small muted' }, `${f.dayLabel(lt.started_at)}, ${f.time(lt.started_at)}`)),
        kv([[t('Distance'), f.km(lt.distance_km, 1)], [t('Duration'), f.duration(lt.duration_min)],
          ...(lt.energy_kwh != null ? [[t('Energy'), f.kwh(lt.energy_kwh)], [t('Consumption'), f.cons(lt.avg_kwh_100km)]] : []),
          ...(lt.fuel_l != null ? [[t('Fuel'), `${f.num(lt.fuel_l, 1)} ${fuelUnit}`],
            [t('Fuel use'), f.fuelCons(lt.fuel_l_100km, o.profile?.fuel_unit)]] : [])])))
        : empty(t('No trips yet'), t('Mate derives trips from the odometer and the car’s parked/driving state.'), 'route'), { ic: 'route' });
    const chargeCard = !canCharge ? null : card(t('Last charge'), lc ? h('a', { href: `#/charges/${lc.id}`, style: { color: 'inherit', textDecoration: 'none' } }, h('div', { class: 'stack' },
      h('div', null, h('strong', null, `${lc.open ? t('Charging now') : f.kwh(lc.energy_kwh)} ${lc.charge_type ? `· ${lc.charge_type}` : ''}`), h('div', { class: 'small muted' }, `${f.dayLabel(lc.started_at)}, ${f.time(lc.started_at)}`)),
      kv([[t('Battery'), `${f.pct(lc.start_soc)} → ${f.pct(lc.end_soc)}`], [t('Duration'), f.duration(lc.duration_min)], [t('Max power'), f.kw(lc.max_power_kw)],
        [t('Cost'), lc.cost != null ? f.money(lc.cost, ctx.currency) : '–']])))
      : empty(t('No charges yet'), t('Charges are detected while the car reports that it is charging.'), 'plug'), { ic: 'plug' });

    // --- parked loss, last seven days (sessions flagged as unrecorded charges are already out of the aggregates)
    // the counts come from the aggregates: `sessions` is only one page of the period
    const pa = parked?.aggregates || {}, pWarn = pa.flagged || 0;
    // no stand to report: none long enough, or every one of them flagged as an unrecorded charge (then the warnings are counted)
    const pUsable = (parked?.total || 0) > pWarn;
    const parkedCard = !hasBattery || !parked ? null : card(t('Parked, last 7 days'), !pUsable
      ? h('div', { class: 'stack' }, h('p', { class: 'small muted' }, t('No parked stand long enough yet.'), ' ', t('A session needs at least six hours, a charge level at both ends and no charging or driving in between.')),
        pWarn ? h('div', { class: 'tiny muted' }, tn('{n} left out as likely unrecorded charge', '{n} left out as likely unrecorded charges', pWarn, { n: f.num(pWarn) })) : null)
      : h('div', { class: 'stack' },
        medianLossStat(pa.median_kwh_per_day),
        // an energy total of exactly zero reads as the floor text (null, shown as a dash, means no stand counted)
        kv([[t('Parked sessions'), pa.count != null ? f.num(pa.count) : '–'], [t('Energy'), kwhOrFloor(pa.kwh)]]),
        // two translated fragments around the number: t() takes one argument, so the sentence cannot carry a placeholder
        parked.detection_floor_kwh != null ? h('div', { class: 'tiny muted' }, t('One percent of the battery is about {energy}, so smaller losses are not measurable.', { energy: f.kwh(parked.detection_floor_kwh, 2) })) : null,
        pWarn ? h('div', { class: 'tiny muted' }, tn('{n} left out as likely unrecorded charge', '{n} left out as likely unrecorded charges', pWarn, { n: f.num(pWarn) })) : null,
        h('div', null, h('a', { class: 'btn sm', href: '#/stats' }, t('Details')))), { ic: 'clock' });

    // --- history chart
    const chart = hasBattery ? card(t('Battery, last 48 hours'), history.length > 1 ? lineChart({
      height: 210, yLeft: { min: 0, max: 100, fmt: (v) => `${v}%` }, yRight: { min: 0, fmt: (v) => `${v} kW` },
      series: [{ name: t('Battery'), data: history.map((p) => ({ x: p.t, y: p.soc })), area: true, fmt: (v) => f.pct(v) },
        // the power line (and its axis) only appears when the car actually charged in this window
        ...(history.some((p) => p.charging && p.p > 0) ? [{ name: t('Charging power'), data: history.map((p) => ({ x: p.t, y: p.charging == null ? null : p.charging ? p.p : 0 })), axis: 'right', color: 'var(--chart-3)', step: true, fmt: (v) => f.kw(v) }] : [])],
    }) : empty(t('Not enough readings yet'), t('The chart fills in as Mate reads the car.'), 'trend'), { ic: 'trend' })
      : hasFuel ? card(t('Fuel history'), fuelHistory.length > 1 ? lineChart({
        height: 210, yLeft: { min: 0, max: 100, fmt: (v) => `${v}%` }, yRight: { min: 0, fmt: (v) => `${v} km` },
        series: [{ name: t('Fuel level'), data: fuelHistory.map((p) => ({ x: p.t, y: p.fuel_pct })), area: true, fmt: (v) => f.pct(v) },
          ...(fuelHistory.some((p) => p.fuel_range_km != null) ? [{ name: t('Range##distance'), data: fuelHistory.map((p) => ({ x: p.t, y: p.fuel_range_km })), axis: 'right', color: 'var(--chart-3)', fmt: (v) => f.km(v) }] : [])],
      }) : empty(t('Not enough readings yet'), t('The chart fills in as Mate reads the car.'), 'trend'), { ic: 'fuel' }) : null;

    // --- quick controls
    // key/on: the toggle and the state the command heads for. The button flips at once, so a second press does not send
    // the same command again while the car has not confirmed it yet.
    const feat = o.features, call = (name, params, key, on) => async () => {
      const r = await ctx.api.post(`/api/vehicles/${ctx.vid}/command`, { name, params });
      if (!r.ok) { toast(tx(r), 'bad'); return; }
      opt.set(key, on);
      toast(t('Sent. The car confirms on the next reading.'), 'good');
      render();
      await ctx.refresh();
      if (!left) render();
    };
    const quick = [];
    const unplugged = s.plug_connected === false || evccUnplugged;  // evcc may know before the car reports it
    const aux = ['HEATING_AUXILIARY', 'VENTILATION'].includes(cl?.state);
    const chargingOn = opt.isOn('charging', view.charging);
    const climateOn = opt.isOn('climate', !!cl?.running && !aux), ventOn = opt.isOn('vent', !!cl?.running && cl?.state === 'VENTILATION');
    // one toggle per function; Start is disabled (with the reason in its tooltip) when the car cannot do it right now
    if (feat.charge_control?.available) quick.push(chargingOn ? asyncButton(t('Stop charging'), call('stop_charging', undefined, 'charging', false), { ic: 'stop', kind: 'danger' })
      : asyncButton(t('Start charging'), call('start_charging', undefined, 'charging', true), { ic: 'play', kind: 'primary', disabled: unplugged, title: unplugged ? t('Plug in the car to start charging.') : undefined }));
    if (feat.climate?.available) quick.push(climateOn ? asyncButton(t('Stop climate'), call('stop_climate', undefined, 'climate', false), { ic: 'x', kind: 'danger' })
      : asyncButton(t('Start climate {temp} °C', { temp: f.num(cl?.target?.value ?? 21, 1) }), call('start_climate', { temperature: cl?.target?.value ?? 21, without_external_power: unplugged }, 'climate', true), { ic: 'thermo' }));
    if (feat.ventilation?.available) quick.push(ventOn ? asyncButton(t('Stop ventilation'), call('stop_ventilation', undefined, 'vent', false), { ic: 'x', kind: 'danger' })
      : asyncButton(t('Start ventilation'), call('start_ventilation', undefined, 'vent', true), { ic: 'fan' }));
    const unpluggedHint = unplugged && feat.charge_control?.available ? h('div', { class: 'small muted' }, icon('info', { size: 14 }), ' ', t('Plug in the car to start charging.')) : null;
    const waiting = ['charging', 'climate', 'vent'].some((k) => opt.pending(k))
      ? h('div', { class: 'small muted' }, icon('clock', { size: 14 }), ' ', t('Waiting for the car to confirm …')) : null;
    const controls = card(t('Quick controls'), h('div', { class: 'stack' }, quick.length ? h('div', { class: 'row' }, ...quick) : null, waiting, unpluggedHint,
      evccOn ? evccBox : null,
      h('div', { class: 'tiny muted' }, t('Škoda confirms commands with a short delay. More options under Control.'))), { ic: 'sliders' });
    const hasControls = quick.length || evccOn;

    mount(root, hero, stats, h('div', { class: 'grid split' }, chart, hasControls ? controls : posCard),
      h('div', { class: 'grid g3' }, hasControls ? posCard : null, tripCard, chargeCard, parkedCard));
  }

  await loadEvcc();
  await draw();
  // The car reports about every 20 minutes, so most ticks bring nothing new. Then the history and the parked-loss answer
  // are not asked again; the page only redraws now and then (every 4th tick, every tick while charging) because ages
  // ("reported 5 min ago") and the live charge estimate move with the clock.
  let quiet = 0, left = false;
  ctx.onTick(async (changed) => {
    // evcc's charge mode stays current on every tick, but is not waited for: an evcc that is offline must not hold the
    // redraw up (its box refreshes itself; the page redraws only when the box appears or goes)
    loadEvcc().then((shown) => { if (shown && !left) render(); }).catch(() => {});
    if (changed) { quiet = 0; await draw(); return; }
    if (++quiet >= 4 || ctx.overview?.snapshot?.charging) { quiet = 0; render(); }
  });
  return () => { left = true; };  // a late evcc answer must not draw over the next page
}
