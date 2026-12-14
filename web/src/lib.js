// API access and display formatting. All URLs are relative (see vite.config.js).

export class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === 'string' ? detail : 'Please check the values you entered.');
    this.status = status;
    this.detail = detail;
  }
}

let onSignedOut = () => {};
export function setSignedOutHandler(handler) {
  onSignedOut = handler;
}

export async function api(path, { method = 'GET', body, headers = {} } = {}) {
  let response;
  const form = body instanceof FormData;
  try {
    response = await fetch(`api/${path}`, {
      method,
      credentials: 'same-origin',
      headers: {
        'X-SentrySDR': '1',
        ...(body !== undefined && !form ? { 'Content-Type': 'application/json' } : {}),
        ...headers,
      },
      body: body === undefined ? undefined : form ? body : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, 'Can’t reach the server. Check your connection.');
  }
  const text = await response.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null;
  }
  if (!response.ok) {
    if (response.status === 401 && data?.detail === 'Not signed in') onSignedOut();
    throw new ApiError(response.status, data?.detail ?? `Request failed (${response.status})`);
  }
  return data;
}

export const MODULATIONS = [
  { value: 'nfm', label: 'NFM, narrowband (12.5 kHz channels)' },
  { value: 'fm', label: 'FM, wideband (25 kHz channels)' },
  { value: 'am', label: 'AM (airband)' },
  { value: 'wfm', label: 'WFM (broadcast)' },
  { value: 'p25p1', label: 'P25 Phase 1' },
  { value: 'p25p2', label: 'P25 Phase 2' },
  { value: 'dmr', label: 'DMR' },
  { value: 'nxdn48', label: 'NXDN48' },
  { value: 'nxdn96', label: 'NXDN96' },
  { value: 'dstar', label: 'D-STAR' },
  { value: 'ysf', label: 'YSF (Fusion)' },
];

export const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

export const formatMHz = (hz) => (hz == null ? '' : `${(hz / 1e6).toFixed(4).replace(/0{1,2}$/, '')} MHz`);
const plainMHz = (hz) => String(+(hz / 1e6).toFixed(4));
// How well an antenna works over a range, best first; where ranges overlap the best wins. Keep in step with routes_radio.py.
export const RATINGS = [['ideal', 'Ideal'], ['usable', 'Usable'], ['deaf', 'Deaf']];
const ratingOf = (range) => (RATINGS.some(([id]) => id === range[2]) ? range[2] : 'ideal');
export const formatRanges = (ranges) => (ranges?.length
  ? `${ranges.map((r) => `${plainMHz(r[0])} to ${plainMHz(r[1])}${ratingOf(r) === 'ideal' ? '' : ` (${ratingOf(r)})`}`).join(', ')} MHz`
  : 'Not set');
// ideal, usable or deaf; 'outside' when no range covers it; null when there are no ranges to judge by, as on the server.
export function antennaRating(ranges, hz) {
  if (!ranges?.length) return null;
  const found = ranges.filter(([low, high]) => low <= hz && hz <= high).map(ratingOf);
  return RATINGS.map(([id]) => id).find((id) => found.includes(id)) ?? 'outside';
}
export const ANTENNA_UNITS = [['in', 'inches'], ['ft', 'feet'], ['cm', 'cm'], ['m', 'meters']];
export const formatTime = (epoch) => (epoch ? new Date(epoch * 1000).toLocaleString() : 'Never');

export function formatDuration(seconds) {
  const total = Math.round(seconds ?? 0);
  const minutes = Math.floor(total / 60);
  return minutes ? `${minutes}m ${String(total % 60).padStart(2, '0')}s` : `${total}s`;
}

export function formatSize(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / 1048576).toFixed(1)} MB`;
}

// A moment as the master's time zone sees it, since schedules run on the master's clock.
export function inZone(epoch, timeZone, options) {
  return new Intl.DateTimeFormat(undefined, { timeZone: timeZone || undefined, ...options }).format(new Date(epoch * 1000));
}

// The value a datetime-local input shows for a moment, in the master's time zone.
export function zonedInputValue(epoch, timeZone) {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {
    timeZone: timeZone || undefined, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).formatToParts(new Date(epoch * 1000)).map((p) => [p.type, p.value]));
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
}

export function formatSchedule(recorder, timeZone) {
  if (!recorder.schedule_days) return 'Always on';
  if (recorder.repeat === 'once') {
    const day = inZone(recorder.once_start, timeZone, { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric' });
    const time = (epoch) => inZone(epoch, timeZone, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    const sameDay = recorder.once_end - recorder.once_start < 86400
      && inZone(recorder.once_start, timeZone, { dateStyle: 'short' }) === inZone(recorder.once_end - 1, timeZone, { dateStyle: 'short' });
    return sameDay ? `${day}, ${time(recorder.once_start)}–${time(recorder.once_end)}`
      : `${day} ${time(recorder.once_start)} to ${inZone(recorder.once_end, timeZone, { weekday: 'short', day: 'numeric', month: 'short' })} ${time(recorder.once_end)}`;
  }
  const days = recorder.schedule_days.map((day) => DAYS[day]).join(', ');
  return `${days} · ${recorder.schedule_start}–${recorder.schedule_end}`;
}

// Where new gain boxes start: AGC, the same empty value every gain field uses.
export const DEFAULT_GAIN_DB = '';

export const STATE_LABELS = {
  listening: 'Listening', idle: 'Idle', error: 'Fault', offline: 'Offline', measuring: 'Measuring noise',
  detecting: 'Detecting tuner',
};

// What a stick can do. Keep in step with sentrysdr/capabilities.py.
export const RECORDED_USES = [['voice', 'Analog voice'], ['digital', 'Digital voice'], ['adsb', 'ADS-B'], ['ais', 'AIS'], ['acars', 'ACARS']];
export const OTHER_USES = [['broadcast_fm', 'Broadcast FM']];
const ANALOG_MODES = ['nfm', 'fm', 'am', 'wfm'];
export const useLabel = (key) => [...RECORDED_USES, ...OTHER_USES].find(([id]) => id === key)?.[1] ?? key;

// The step the stick will really use when a gain isn't one of its steps, else null.
export function nearestStep(steps, gain) {
  if (!steps?.length || gain === '' || gain === null || gain === undefined) return null;
  const value = Number(gain);
  const nearest = steps.reduce((best, step) => (Math.abs(step - value) < Math.abs(best - value) ? step : best));
  return Math.abs(nearest - value) <= 0.05 ? null : nearest;
}

function neededUses(target) {
  if (target.kind === 'rtltcp') return [];  // raw samples: any stick can serve them
  if (['adsb', 'ais', 'acars'].includes(target.kind)) return [target.kind];
  if (target.modulation === 'wfm') return ['voice', 'broadcast_fm'];
  if (ANALOG_MODES.includes(target.modulation)) return ['voice'];
  return ['digital'];
}

// Short reasons a stick may not suit a target, for marking pickers. Unset values aren't judged.
export function stickProblems(source, target) {
  if (!source || !target) return [];
  const found = [];
  const hz = target.frequency_hz;
  if ((source.cap_min_hz != null && hz < source.cap_min_hz) || (source.cap_max_hz != null && hz > source.cap_max_hz)) found.push('outside stick range');
  const needed = neededUses(target);
  if (source.uses?.length && needed.length && !needed.some((use) => source.uses.includes(use))) found.push('stick not set up for this');
  const rating = antennaRating(source.antenna_ranges, hz);
  if (rating === 'outside') found.push('outside antenna range');
  if (rating === 'deaf') found.push('antenna deaf here');
  return found;
}
// A softer note than a problem: the antenna works here, just not at its best.
export const antennaUsable = (source, target) => !!(source && target) && antennaRating(source.antenna_ranges, target.frequency_hz) === 'usable';
// Short, so a long target name still fits in a dropdown. The hint below it gives the reasons.
export const problemNote = (source, target) => (stickProblems(source, target).length ? ' (may not suit)' : antennaUsable(source, target) ? ' (antenna usable)' : '');
export const formatRange = (low, high) => (low == null && high == null ? 'Not set' : `${low == null ? '?' : plainMHz(low)} to ${high == null ? '?' : plainMHz(high)} MHz`);

// Feeding other services. Keep in step with sentrysdr/feeds.py.
export const ADSB_AGGREGATORS = [['adsbx', 'ADS-B Exchange'], ['airplanes_live', 'airplanes.live'], ['adsb_lol', 'adsb.lol'], ['adsb_fi', 'adsb.fi']];
export const AIS_SERVICES = [['marinetraffic', 'MarineTraffic'], ['aishub', 'AISHub'], ['vesselfinder', 'VesselFinder']];
export const feedLabel = (key) => [...ADSB_AGGREGATORS, ...AIS_SERVICES, ['community', 'aiscatcher.org']].find(([id]) => id === key)?.[1] ?? key;

// --- how one user arranges the Sources page -----------------------------------------------
// A saved layout is { items: [{ source: id } | { group, sources: [id], collapsed }] }. Groups and
// ungrouped sources mix in one list. arrangeSources() lays the current sources out by it: ones it
// doesn't mention (new since) go at the end, ones that are gone are left out, empty groups stay.
export function arrangeSources(sources, layout) {
  const byId = new Map(sources.map((s) => [s.id, s]));
  const placed = new Set();
  const take = (id) => {
    const source = byId.get(id);
    if (!source || placed.has(id)) return null;
    placed.add(id);
    return source;
  };
  const entries = [];
  for (const item of layout?.items ?? []) {
    if (item.group !== undefined) {
      entries.push({ group: item.group, collapsed: !!item.collapsed, sources: (item.sources ?? []).map(take).filter(Boolean) });
    } else {
      const source = take(item.source);
      if (source) entries.push({ source });
    }
  }
  for (const source of sources) if (!placed.has(source.id)) entries.push({ source });
  return entries;
}

// The arranged entries back into what's saved.
export const layoutOf = (entries) => ({
  items: entries.map((e) => (e.source ? { source: e.source.id } : { group: e.group, collapsed: e.collapsed, sources: e.sources.map((s) => s.id) })),
});

// Tone squelch choices, as sentrysdr/subaudible.py.
export const CTCSS_TONES = ['67.0', '69.3', '71.9', '74.4', '77.0', '79.7', '82.5', '85.4', '88.5', '91.5', '94.8', '97.4', '100.0', '103.5', '107.2', '110.9', '114.8', '118.8', '123.0', '127.3', '131.8', '136.5', '141.3', '146.2', '150.0', '151.4', '156.7', '159.8', '162.2', '165.5', '167.9', '171.3', '173.8', '177.3', '179.9', '183.5', '186.2', '189.9', '192.8', '196.6', '199.5', '203.5', '206.5', '210.7', '218.1', '225.7', '229.1', '233.6', '241.8', '250.3', '254.1'];
export const DCS_CODES = ['023', '025', '026', '031', '032', '036', '043', '047', '051', '053', '054', '065', '071', '072', '073', '074', '114', '115', '116', '122', '125', '131', '132', '134', '143', '145', '152', '155', '156', '162', '165', '172', '174', '205', '212', '223', '225', '226', '243', '244', '245', '246', '251', '252', '255', '261', '263', '265', '266', '271', '274', '306', '311', '315', '325', '331', '332', '343', '346', '351', '356', '364', '365', '371', '411', '412', '413', '423', '431', '432', '445', '446', '452', '454', '455', '462', '464', '465', '466', '503', '506', '516', '523', '526', '532', '546', '565', '606', '612', '624', '627', '631', '632', '654', '662', '664', '703', '712', '723', '731', '732', '734', '743', '754'];
