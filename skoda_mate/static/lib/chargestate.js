// The car's charge state as Overview and Control show it, with two exceptions where evcc or the user knows better:
// - a pause by an energy manager. Since Škoda API 1.2.0 the car reports a long pause of the wallbox as CHARGING_ERROR
//   with the reason ERROR_CHARGING_SYSTEM. evcc's Smart pause Mate recognises itself (lib/evcc.js); for any other
//   energy manager the user can say so in Settings (ems_pauses). Every other charging error stays red.
// - the cable pulled at home. A parked car reports only when it wakes up, so for a while it still says "plugged in" or
//   "charging error". evcc sees the wallbox live: with the car at home and evcc reporting no car connected, that wins.
import { h } from './dom.js';
import { chip } from './ui.js';
import * as f from './format.js';
import { t, tEnum, N_ } from '../i18n.js';
import { evccPausedAt } from './evcc.js';

/** The error reasons an energy manager's pause produces. Others (plug lock, no grid voltage) are faults. */
export const PAUSE_REASONS = ['ERROR_CHARGING_SYSTEM'];

/** The car's charge state → [label, chip kind], as Overview and Control show it. */
export const CHARGE_STATE = {
  CHARGING: [N_('Charging##state'), 'good'], READY_FOR_CHARGING: [N_('Plugged in, not charging'), 'info'], CONNECT_CABLE: [N_('Cable not connected'), ''],
  CONSERVING: [N_('Conserving (battery care)'), 'info'], DISCHARGING: ['Discharging', 'warn'], CHARGING_INTERRUPTED: ['Charging interrupted', 'warn'],
  CHARGING_ERROR: [N_('Charging error'), 'bad'],
};

/** Metres between two points (haversine, as costs.distance_m). */
function distanceM(lat1, lon1, lat2, lon2) {
  const r = Math.PI / 180, p1 = lat1 * r, p2 = lat2 * r;
  const a = Math.sin((p2 - p1) / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(((lon2 - lon1) * r) / 2) ** 2;
  return 2 * 6371000 * Math.asin(Math.sqrt(a));
}

/** Whether the car's last position is at home (the tariff's home place). Unknown position or no home: false. evcc
 * only knows the home wallbox, so whatever it says applies to the car only there. */
export function atHome(s, tariff) {
  if (s?.lat == null || s?.lon == null || tariff?.home_lat == null || tariff?.home_lon == null) return false;
  return distanceM(s.lat, s.lon, tariff.home_lat, tariff.home_lon) <= (tariff.home_radius_m || 150);
}

/** evcc sees no car at the wallbox while the car, parked at home, still reports a plugged-in state: the cable was
 * pulled and the car has not reported it yet. Away from home evcc says nothing about the plug. */
export function unpluggedPerEvcc(s, lp, tariff) {
  if (!lp?.at_wallbox || lp.error || lp.connected !== false) return false;
  if (!s?.charge_state || s.charge_state === 'CONNECT_CABLE' || s.charging) return false;
  return atHome(s, tariff);
}

/** What to show, pure for the unit checks. show: 'unplugged' (evcc: the cable is out, the car has not said so yet),
 * 'evcc' (evcc's pause instead of the error), 'ems' (the error shown as an interruption, as the user asked) or 'car'
 * (the car's state as reported). charging: whether to show the car as charging (power, time left). evccMin: the Min
 * SoC evcc pauses at, or null. hint: a pause-like error nobody explained, so the note asks about an energy manager.
 * asleep (opts, from the poller): the car's last report shows an active state but is old, so the note says the state
 * may be out of date. */
export function chargeStateView(s, lp, ems, tariff, { asleep = false } = {}) {
  if (unpluggedPerEvcc(s, lp, tariff)) return { show: 'unplugged', charging: false, evccMin: null, hint: false, stale: false };
  const pauseLike = s?.charge_state === 'CHARGING_ERROR' && PAUSE_REASONS.includes(s.charge_error_reason);
  const evccMin = atHome(s, tariff) ? evccPausedAt(lp, s) : null;  // a pause at the home wallbox says nothing elsewhere
  if (pauseLike && evccMin != null) return { show: 'evcc', charging: false, evccMin, hint: false, stale: false };
  if (pauseLike && ems) return { show: 'ems', charging: false, evccMin: null, hint: false, stale: false };
  // with evcc set up for this car, evcc would have known
  return { show: 'car', charging: !!s?.charging, evccMin, hint: pauseLike && !lp, stale: !!(asleep && s?.charging) };
}

const pauseChip = () => chip(t('Paused by evcc'), 'info', 'sun');

/** The chips for the charge state. tariff: for the home place; opts as chargeStateView. */
export function chargeStateChips(s, lp, ems, tariff, opts) {
  const v = chargeStateView(s, lp, ems, tariff, opts);
  if (v.show === 'evcc') return [pauseChip()];
  const cs = CHARGE_STATE[{ ems: 'CHARGING_INTERRUPTED', unplugged: 'CONNECT_CABLE' }[v.show] || s.charge_state];
  return [cs ? chip(t(cs[0]), cs[1], v.charging ? 'bolt' : 'plug') : chip(t('Unknown'), '', 'plug'),
    v.show === 'car' && s.charge_state === 'CHARGING_ERROR' && s.charge_error_reason ? chip(tEnum(s.charge_error_reason), 'bad') : null,
    v.evccMin != null ? pauseChip() : null];
}

/** The line under the chips: that evcc saw the cable pulled, why evcc pauses, that the car's report is old, or the
 * question about an energy manager. */
export function chargeStateNote(s, lp, ems, tariff, opts) {
  const v = chargeStateView(s, lp, ems, tariff, opts);
  const note = (text) => h('div', { class: 'tiny muted', role: 'note' }, text);
  if (v.show === 'unplugged') {
    return note(t('According to evcc, no car is connected to the wallbox. The car will report this the next time it wakes up.'));
  }
  if (v.evccMin != null) {
    return note(t('Charge mode in evcc is Smart: it charges at full power up to the Min SoC of {min} %, above that only with solar surplus.', { min: v.evccMin }));
  }
  if (v.stale) {
    return note(t('The car last reported {ago} and has most likely fallen asleep since, so this may be out of date. “Wake up car” at the top asks it to report.', { ago: f.ago(s.captured_at) }));
  }
  if (!v.hint) return null;
  return h('div', { class: 'small muted', role: 'note' },
    t('Do you charge with an energy manager (EMS) for solar surplus? It may pause charging until there is enough sun, and the car reports such a pause as this error.'),
    ' ', h('a', { href: '#/settings' }, t('You can hide this error under Settings → Energy manager (EMS): connect your EMS there (currently we only support evcc), or suppress the error with the option for other energy managers in the same section.')));
}
