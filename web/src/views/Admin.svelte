<script>
  import { onMount, tick } from 'svelte';
  import { ANTENNA_UNITS, RATINGS, DEFAULT_GAIN_DB, formatDuration, formatMHz, formatSize, OTHER_USES, RECORDED_USES, api, formatRange, formatRanges, formatTime, nearestStep } from '../lib.js';
  import Notice from '../Notice.svelte';
  import { clearAfter, NOTICE_MS } from '../notice.svelte.js';
  import GainField from '../GainField.svelte';

  const TABS = [['users', 'Users'], ['sources', 'SDR sources'], ['antennas', 'Antennas'], ['nodes', 'Nodes'], ['peerlinks', 'Peer links'], ['peering', 'Peering'], ['bans', 'Bans'], ['audit', 'Audit log'], ['settings', 'Settings'], ['uploads', 'Uploads and feeds'], ['keepalive', 'Broadcastify keep-alive'], ['email', 'Email'], ['toneouts', 'Tone-outs'], ['warnings', 'Warnings']];
  const MUTE_CHOICES = [['1', '1 hour'], ['4', '4 hours'], ['8', '8 hours'], ['24', '1 day'], ['72', '3 days'], ['168', '1 week'], ['', 'Until I unmute it']];
  const PERMISSIONS = [
    ['listen_live', 'Listen live'], ['listen_recordings', 'Play recordings'], ['download', 'Download'],
    ['assign', 'Assign and schedule'], ['manage_targets', 'Manage targets'], ['protect', 'Protect recordings'],
    ['transcribe', 'Request transcripts'], ['maps', 'Maps'], ['tuner', 'Web tuner'],
  ];

  let tab = $state('users');
  let error = $state('');
  let message = $state('');
  clearAfter(() => message, () => (message = ''));

  let users = $state([]);
  let selected = $state(null);
  let userSessions = $state([]);
  let oneTimeSecret = $state(null);

  let sources = $state([]);
  let available = $state([]);
  let nodes = $state([]);
  const blankSource = () => ({
    id: null, key: '', name: '', description: '', antenna_id: '', gain: DEFAULT_GAIN_DB, ppm: 0,
    tuner: '', steps: '', capMin: '', capMax: '', uses: [], rtlTcpPort: '', lat: '', lon: '', alt: '', quiet: false, maxChannels: '',
  });
  const MULTI_DEFAULT_CHANNELS = 8, MULTI_MAX_CHANNELS = 16;  // keep in step with sentrysdr/pipelines.py
  let benchmarking = $state(false);
  let benchmark = $state(null);  // the last Check this machine result, for the SDR in the form
  const TUNERS = ['R820T', 'R820T2', 'R828D', 'FC0012', 'FC0013', 'FC2580', 'E4000'];
  let detecting = $state(false);
  let sourceForm = $state(blankSource());

  let antennas = $state([]);
  const ANTENNA_TYPES = ['Discone', 'Dipole', 'Ground plane', 'Collinear', 'J-pole', 'Slim Jim', 'Yagi', 'Log periodic', 'Whip', 'Telescopic', 'Loop', 'Magnetic mount'];
  const blankAntenna = () => ({ id: null, name: '', kind: '', length: '', length_unit: 'in', notes: '', ranges: [], newLow: '', newHigh: '', newRating: 'ideal' });
  let antennaForm = $state(blankAntenna());
  let rangeProblem = $state('');

  let nodeName = $state('');
  let enrollment = $state(null);

  // --- peer links: keys this master hands out, so other masters can dial in here
  let peerLinks = $state([]);
  let peerLinkName = $state('');
  let peerLinkKey = $state(null);

  // --- peering: links this master dials out on, with the key the other master gave me
  const blankPeer = () => ({ id: null, name: '', url: '', key: '', shares: [], grants: { tracks: false, listen: false, calls: false }, enabled: true });
  let peerLinksOut = $state([]);
  let peerShareSources = $state([]);  // my sources, for the share checkboxes
  let peerForm = $state(blankPeer());
  // A serial can appear on more than one of my nodes; share it once.
  const shareChoices = $derived(peerShareSources.filter((s, i) => peerShareSources.findIndex((o) => o.serial === s.serial) === i));
  const shareName = (serial) => shareChoices.find((s) => s.serial === serial)?.name ?? serial;

  let bans = $state([]);
  let ban = $state({ kind: 'ip', value: '', reason: '' });

  let warnings = $state({ current: [], cleared: [] });
  let muteFor = $state({});

  let audit = $state([]);
  let auditSearch = $state('');

  let settings = $state(null);
  let systems = $state([]);
  const SERVICES = [
    { id: 'broadcastify', name: 'Broadcastify Calls', idLabel: 'Broadcastify system ID', idHint: 'Not the RadioReference ID.', numeric: true },
    { id: 'clearcut', name: 'ClearCut', idLabel: 'ClearCut system ID', idHint: 'Such as us-ny-monroe.', numeric: false },
    { id: 'rdio', name: 'RDIO Scanner', idLabel: 'RDIO system ID', idHint: '', numeric: true },
  ];
  const serviceOf = (id) => SERVICES.find((s) => s.id === id) ?? SERVICES[0];
  const blankSystem = (service = 'broadcastify') => ({ id: null, service, name: '', system_id: '', api_key: '' });
  let systemForm = $state(blankSystem());
  const formService = $derived(serviceOf(systemForm.service));
  let systemReplies = $state({});

  // --- Broadcastify keep-alive
  const KEEPALIVE_UNITS = [[1, 'seconds'], [60, 'minutes'], [3600, 'hours'], [86400, 'days']];
  const blankKeepAlive = () => ({ id: null, target_id: '', interval_value: 1, interval_unit: 3600, enabled: true, audio_name: '' });
  let keepAliveData = $state({ schedules: [], targets: [], log: [] });
  let keepAliveForm = $state(blankKeepAlive());
  let keepAliveFile = null;
  let keepAliveFileNote = $state('');
  let keepAliveBusy = $state(false);
  let keepAliveSending = $state(null);

  const unused = $derived(available.filter((item) => !item.defined));
  const pending = $derived(users.filter((user) => user.status === 'pending').length);

  async function run(action, success) {
    error = '';
    message = '';
    try {
      const reply = await action();
      if (success) {
        message = typeof success === 'function' ? success(reply) : success;
        scrollTo(0, 0);
      }
      return reply ?? true;
    } catch (failure) {
      error = failure.message;
      scrollTo(0, 0);
      return null;
    }
  }

  const loaders = {
    // Requests waiting for a decision come first.
    users: async () => { users = (await api('admin/users')).sort((a, b) => (b.status === 'pending') - (a.status === 'pending')); },
    sources: async () => { [sources, available, antennas] = await Promise.all([api('sources'), api('sources/available'), api('antennas')]); },
    antennas: async () => { antennas = await api('antennas'); },
    nodes: async () => { nodes = await api('nodes'); },
    peerlinks: async () => { peerLinks = await api('admin/peer-links'); },
    peering: async () => { [peerLinksOut, peerShareSources] = await Promise.all([api('admin/peer-links'), api('sources')]); },
    bans: async () => { bans = await api('admin/bans'); },
    audit: async () => { audit = await api(`admin/audit?limit=200${auditSearch ? `&search=${encodeURIComponent(auditSearch)}` : ''}`); },
    settings: async () => { settings = await api('admin/settings'); systems = await api('admin/upload-systems'); },
    uploads: async () => { settings = await api('admin/settings'); systems = await api('admin/upload-systems'); },
    keepalive: async () => { keepAliveData = await api('admin/keepalives'); },
    warnings: async () => { warnings = await api('admin/warnings'); },
    toneouts: async () => {
      [toneOuts, toneTables] = await Promise.all([api('admin/tone-outs'), api('tone-tables')]);
      if (!toneTables.some((table) => table.id === toneTableId)) toneTableId = toneTables[0]?.id ?? null;
    },
    email: async () => { settings = await api('admin/settings'); smtpPassword = ''; },
  };

  function open(next) {
    tab = next;
    message = '';
    selected = null;
    oneTimeSecret = null;
    peerLinkKey = null;
    enrollment = null;
    if (location.hash !== `#/admin?tab=${next}`) history.replaceState(null, '', `#/admin?tab=${next}`);
    run(loaders[next]);
  }

  // The address names the section, so #/admin?tab=warnings (from the warnings banner) opens it.
  function openFromAddress() {
    if (!location.hash.startsWith('#/admin')) return;
    const wanted = new URLSearchParams(location.hash.split('?')[1] ?? '').get('tab');
    open(TABS.some(([id]) => id === wanted) ? wanted : 'users');
  }

  onMount(() => {
    openFromAddress();
    addEventListener('hashchange', openFromAddress);
    return () => removeEventListener('hashchange', openFromAddress);
  });

  // --- users
  async function updateUser(user, body, success) {
    if (await run(() => api(`admin/users/${user.id}`, { method: 'PATCH', body }), success)) {
      await loaders.users();
      if (selected?.id === user.id) selected = { ...structuredClone($state.snapshot(users.find((u) => u.id === user.id))), history: selected.history };
    }
  }

  let userGeneration = 0;
  async function selectUser(user) {
    selected = structuredClone($state.snapshot(user));
    oneTimeSecret = null;
    const mine = ++userGeneration;
    const [sessions, history] = await Promise.all([
      api(`admin/users/${user.id}/sessions`).catch(() => []),
      api(`admin/audit?user_id=${user.id}&limit=50`).catch(() => []),
    ]);
    if (mine !== userGeneration) return;  // another user was clicked while these were in flight
    userSessions = sessions;
    selected.history = history;
    await tick();
    document.getElementById('user-detail')?.scrollIntoView();
  }

  async function resetPassword(user) {
    const reply = await run(() => api(`admin/users/${user.id}/reset-password`, { method: 'POST' }));
    if (reply) {
      oneTimeSecret = reply.temporary_password;
      document.getElementById('user-detail')?.scrollIntoView();
    }
  }

  const banUser = (user, kind, value) => confirm(`Ban ${value}?`) && run(async () => {
    await api('admin/bans', { method: 'POST', body: { kind, value, reason: `Banned from ${user.email}` } });
    await loaders.users();
  }, `Banned ${value}.`);

  function overrideState(name) {
    return selected.perm_overrides?.[name] === undefined ? 'default' : (selected.perm_overrides[name] ? 'allow' : 'deny');
  }

  function setOverride(user, name, value) {
    const next = { ...user.perm_overrides };
    if (value === 'default') delete next[name];
    else next[name] = value === 'allow';
    updateUser(user, { perm_overrides: next }, 'Permissions updated.');
  }

  // --- sources
  async function saveSource(event) {
    event.preventDefault();
    const [nodeId, ...serial] = sourceForm.key.split('|');
    const body = {
      node_id: Number(nodeId), serial: serial.join('|'), name: sourceForm.name, description: sourceForm.description,
      antenna_id: sourceForm.antenna_id === '' ? null : Number(sourceForm.antenna_id),
      gain_db: sourceForm.gain === '' || sourceForm.gain === null ? null : Number(sourceForm.gain), ppm: Number(sourceForm.ppm),
      tuner: sourceForm.tuner.trim() || null, gain_steps: parseSteps(sourceForm.steps),
      cap_min_hz: filled(sourceForm.capMin) ? toHz(sourceForm.capMin) : null,
      cap_max_hz: filled(sourceForm.capMax) ? toHz(sourceForm.capMax) : null, uses: sourceForm.uses,
      rtl_tcp_port: filled(sourceForm.rtlTcpPort) ? Number(sourceForm.rtlTcpPort) : null,
      lat: filled(sourceForm.lat) ? Number(sourceForm.lat) : null, lon: filled(sourceForm.lon) ? Number(sourceForm.lon) : null,
      alt_m: filled(sourceForm.alt) ? Number(sourceForm.alt) : null, quiet_offline: sourceForm.quiet,
      max_channels: filled(sourceForm.maxChannels) ? Number(sourceForm.maxChannels) : null,
    };
    if (body.gain_steps.some(Number.isNaN)) {
      error = 'Gain steps must be numbers, separated by spaces or commas.';
      return;
    }
    const done = await run(() => (sourceForm.id
      ? api(`sources/${sourceForm.id}`, { method: 'PUT', body })
      : api('sources', { method: 'POST', body })), 'Source saved.');
    if (done) {
      if (done.warning) message = `Source saved. ${done.warning}`;
      sourceForm = blankSource();
      await loaders.sources();
    }
  }

  function editSource(source) {
    sourceForm = {
      id: source.id, key: `${source.node_id}|${source.serial}`, name: source.name, description: source.description,
      antenna_id: source.antenna_id ?? '', gain: source.gain_db ?? '', ppm: source.ppm, feederId: source.feeder_uuid ?? '',
      tuner: source.tuner, steps: source.gain_steps.join(' '),
      capMin: source.cap_min_hz == null ? '' : plain(source.cap_min_hz), capMax: source.cap_max_hz == null ? '' : plain(source.cap_max_hz),
      uses: [...source.uses], rtlTcpPort: source.rtl_tcp_port ?? '',
      lat: source.lat ?? '', lon: source.lon ?? '', alt: source.alt_m ?? '', quiet: !!source.quiet_offline,
      maxChannels: source.max_channels === MULTI_DEFAULT_CHANNELS ? '' : source.max_channels,
    };
    benchmark = null;
    document.getElementById('source-form')?.scrollIntoView();
  }

  const parseSteps = (text) => text.split(/[\s,]+/).filter(Boolean).map(Number);
  const formSteps = $derived(parseSteps(sourceForm.steps).filter((n) => !Number.isNaN(n)));
  const formNearest = $derived(nearestStep(formSteps, sourceForm.gain));

  // Times the multi-channel DSP on the machine this SDR is plugged into. Nothing pauses; nothing is saved.
  async function checkMachine() {
    const [nodeId, ...serial] = sourceForm.key.split('|');
    benchmarking = true;
    benchmark = await run(() => api('sources/benchmark', { method: 'POST', body: { node_id: Number(nodeId), serial: serial.join('|') } }));
    benchmarking = false;
  }
  const percent = (share) => `${(share * 100).toFixed(share < 0.1 ? 1 : 0)}%`;

  // Reads the tuner from the stick itself. Fills the form; nothing is saved until Save.
  async function detect() {
    const [nodeId, ...serial] = sourceForm.key.split('|');
    const existing = sources.find((s) => s.node_id === Number(nodeId) && s.serial === serial.join('|'));
    if (existing?.active_target && !confirm(`Detect the tuner on ${existing.name}? It stops listening on ${existing.active_target.name} for a few seconds.`)) return;
    detecting = true;
    const found = await run(() => api('sources/detect', { method: 'POST', body: { node_id: Number(nodeId), serial: serial.join('|') } }));
    detecting = false;
    if (!found) return;
    sourceForm.tuner = found.tuner;
    sourceForm.steps = found.gain_steps.join(' ');
    const snapped = nearestStep(found.gain_steps, sourceForm.gain);
    const moved = snapped === null ? '' : ` Gain moved from ${sourceForm.gain} to ${snapped} dB, the nearest step.`;
    if (snapped !== null) sourceForm.gain = snapped;
    if (found.freq_min_hz != null) sourceForm.capMin = plain(found.freq_min_hz);
    if (found.freq_max_hz != null) sourceForm.capMax = plain(found.freq_max_hz);
    message = `Found ${found.tuner} with ${found.gain_steps.length} gain steps${found.freq_min_hz == null ? '. Its range isn\'t known, so enter it if you want it checked' : ''}. Save to keep it.${moved}`;
  }

  // --- antennas
  const toHz = (mhz) => Math.round(Number(mhz) * 1e6);
  const filled = (value) => value !== '' && value !== null && value !== undefined;
  const plain = (hz) => +(hz / 1e6).toFixed(4);

  function badRange(low, high) {
    if (!filled(low) || !filled(high)) return 'Enter both ends of the range.';
    if (Number(low) < 0 || Number(high) < 0) return 'Frequencies can\'t be negative.';
    if (Number(low) > Number(high)) return 'The low end is above the high end.';
    return '';
  }

  function addRange() {
    rangeProblem = badRange(antennaForm.newLow, antennaForm.newHigh);
    if (rangeProblem) return false;
    antennaForm.ranges.push({ low: antennaForm.newLow, high: antennaForm.newHigh, rating: antennaForm.newRating });
    antennaForm.newLow = '';
    antennaForm.newHigh = '';
    antennaForm.newRating = 'ideal';
    document.getElementById('new-range-low')?.focus();
    return true;
  }

  function addOnEnter(event) {
    if (event.key !== 'Enter') return;
    event.preventDefault();  // Enter here means add this range, not save the antenna
    addRange();
  }

  async function saveAntenna(event) {
    event.preventDefault();
    rangeProblem = '';
    // A range typed into the add row but not added yet still counts.
    if ((filled(antennaForm.newLow) || filled(antennaForm.newHigh)) && !addRange()) return;
    const broken = antennaForm.ranges.map((r) => badRange(r.low, r.high)).find(Boolean);
    if (broken) {
      rangeProblem = broken;
      return;
    }
    const body = {
      name: antennaForm.name, kind: antennaForm.kind, notes: antennaForm.notes,
      length: filled(antennaForm.length) ? Number(antennaForm.length) : null, length_unit: antennaForm.length_unit,
      ranges: antennaForm.ranges.map((r) => ({ low_hz: toHz(r.low), high_hz: toHz(r.high), rating: r.rating })),
    };
    const done = await run(() => (antennaForm.id
      ? api(`antennas/${antennaForm.id}`, { method: 'PUT', body })
      : api('antennas', { method: 'POST', body })), 'Antenna saved.');
    if (done) {
      antennaForm = blankAntenna();
      await loaders.antennas();
    }
  }

  function editAntenna(antenna) {
    antennaForm = {
      ...blankAntenna(), id: antenna.id, name: antenna.name, kind: antenna.kind, notes: antenna.notes,
      length: antenna.length ?? '', length_unit: antenna.length_unit,
      ranges: antenna.ranges.map(([low, high, rating]) => ({ low: plain(low), high: plain(high), rating: rating ?? 'ideal' })),
    };
    rangeProblem = '';
    document.getElementById('antenna-form')?.scrollIntoView();
  }

  function removeAntenna(antenna) {
    const used = antenna.sources.length ? ` ${antenna.sources.join(', ')} will have no antenna set.` : '';
    if (!confirm(`Remove antenna ${antenna.name}?${used}`)) return;
    run(async () => {
      await api(`antennas/${antenna.id}`, { method: 'DELETE' });
      if (antennaForm.id === antenna.id) antennaForm = blankAntenna();
      await loaders.antennas();
    }, 'Antenna removed.');
  }

  const unitLabel = (unit) => ANTENNA_UNITS.find(([id]) => id === unit)?.[1] ?? unit;
  const formatLength = (antenna) => (antenna.length == null ? 'Not set' : `${antenna.length} ${unitLabel(antenna.length_unit)}`);

  const removeSource = (source) => confirm(`Remove source ${source.name}? Its recordings are kept.`) && run(async () => {
    await api(`sources/${source.id}`, { method: 'DELETE' });
    await loaders.sources();
  }, 'Source removed. Its recordings are kept.');

  // --- nodes
  async function addNode(event) {
    event.preventDefault();
    const reply = await run(() => api('nodes', { method: 'POST', body: { name: nodeName } }));
    if (reply) {
      enrollment = reply;
      nodeName = '';
      await loaders.nodes();
    }
  }

  const restartSource = (source) => confirm(`Restart ${source.name}? Its tool stops and starts again, which takes a few seconds. A call in progress is saved.`) && run(async () => {
    await api(`sources/${source.id}/restart`, { method: 'POST' });
    await loaders.sources();
  }, `${source.name} restarted.`);

  const restartService = (node) => confirm(`Restart SentrySDR on ${node.name}? Every SDR on it stops for about 10 seconds. Calls in progress are saved.${node.is_local ? ' This page reconnects when it\'s back.' : ''}`) && run(async () => {
    await api(`nodes/${node.id}/restart`, { method: 'POST' });
  }, `${node.name} is restarting. It should be back in about 10 seconds.`);

  const revokeNode = (node) => confirm(`Revoke ${node.name}? It will disconnect, and need a new token to come back.`) && run(async () => {
    await api(`nodes/${node.id}`, { method: 'DELETE' });
    await loaders.nodes();
  }, `${node.name} revoked.`);

  // A revoked node stays in the database, since its SDR entries refer to it, but leaves this list.
  const removeNode = (node) => confirm(`Remove ${node.name} from this list? It's already revoked, so this only tidies the list.`) && run(async () => {
    await api(`nodes/${node.id}/hide`, { method: 'POST' });
    await loaders.nodes();
  }, `${node.name} removed.`);

  // --- nodes: no warning while offline
  const setNodeQuiet = (node, quiet) => run(async () => {
    await api(`nodes/${node.id}/quiet`, { method: 'POST', body: { quiet } });
    await loaders.nodes();
    dispatchEvent(new Event('warnings-changed'));
  }, quiet ? `No warnings when ${node.name} is offline.` : `${node.name} warns when offline again.`);

  // --- peer links
  const GRANTS = [['tracks', 'Tracks'], ['listen', 'Listen'], ['calls', 'Calls']];
  const grantText = (grants) => GRANTS.filter(([id]) => grants?.[id]).map(([, label]) => label).join(', ') || 'None';

  async function addPeerLink(event) {
    event.preventDefault();
    const reply = await run(() => api('admin/peer-links', { method: 'POST', body: { name: peerLinkName.trim() } }));
    if (reply) {
      peerLinkKey = reply;
      peerLinkName = '';
      await loaders.peerlinks();
    }
  }

  async function copyKey(text) {
    try {
      await navigator.clipboard.writeText(text);
      message = 'Copied to the clipboard.';
    } catch {
      message = "Couldn't copy. Select it and copy by hand.";
    }
  }

  const revokePeerLink = (link) => confirm(`Revoke ${link.name}? It disconnects, and needs a new key to come back.`) && run(async () => {
    await api(`admin/peer-links/${link.id}`, { method: 'DELETE' });
    await loaders.peerlinks();
  }, `${link.name} revoked.`);

  // --- peering
  async function savePeer(event) {
    event.preventDefault();
    const done = peerForm.id
      ? await run(() => api(`admin/peer-links/${peerForm.id}`, { method: 'PUT', body: { name: peerForm.name.trim(), shares: peerForm.shares, grants: peerForm.grants, enabled: peerForm.enabled } }), 'Link saved.')
      : await run(() => api('admin/peer-links', { method: 'POST', body: { name: peerForm.name.trim(), url: peerForm.url.trim(), key: peerForm.key.trim() } }), 'Link added.');
    if (done) {
      peerForm = blankPeer();
      await loaders.peering();
    }
  }

  function editPeerLink(link) {
    peerForm = {
      id: link.id, name: link.name, url: link.url, key: '', shares: [...(link.shares ?? [])],
      grants: { tracks: false, listen: false, calls: false, ...(link.grants ?? {}) }, enabled: link.enabled !== false,
    };
    document.getElementById('peer-form')?.scrollIntoView();
  }

  const setPeerEnabled = (link, enabled) => run(async () => {
    await api(`admin/peer-links/${link.id}`, { method: 'PUT', body: { enabled } });
    await loaders.peering();
  }, enabled ? `${link.name} enabled.` : `${link.name} disabled. Its shared sources stay listed there, but nothing new arrives from it.`);

  const removePeerLink = (link) => confirm(`Remove link ${link.name}? The saved key is deleted.`) && run(async () => {
    await api(`admin/peer-links/${link.id}`, { method: 'DELETE' });
    await loaders.peering();
  }, `${link.name} removed.`);

  // --- warnings: muted for this admin only
  const muteWarning = (warning) => run(async () => {
    const hours = muteFor[warning.key] ?? '8';
    await api('admin/warnings/mute', { method: 'POST', body: { key: warning.key, hours: hours === '' ? null : Number(hours) } });
    await loaders.warnings();
    dispatchEvent(new Event('warnings-changed'));
  }, 'Warning muted for you.');

  const acknowledgeWarning = (warning) => run(async () => {
    await api('warnings/acknowledge', { method: 'POST', body: { key: warning.key } });
    await loaders.warnings();
    dispatchEvent(new Event('warnings-changed'));
  }, 'Acknowledged, for everyone. Only new failures will warn again.');

  const unmuteWarning = (key) => run(async () => {
    await api('admin/warnings/unmute', { method: 'POST', body: { key } });
    await loaders.warnings();
    dispatchEvent(new Event('warnings-changed'));
  }, 'Warning unmuted.');

  const muteText = (until) => (until ? `Muted for you until ${formatTime(until)}` : 'Muted for you until you unmute it');

  // --- bans
  async function addBan(event) {
    event.preventDefault();
    const done = await run(() => api('admin/bans', { method: 'POST', body: ban }), 'Ban added.');
    if (done) {
      ban = { kind: ban.kind, value: '', reason: '' };
      await loaders.bans();
    }
  }

  const removeBan = (row) => run(async () => {
    await api(`admin/bans/${row.id}`, { method: 'DELETE' });
    await loaders.bans();
  }, 'Ban removed.');

  // --- settings
  async function saveSettings(event) {
    event.preventDefault();
    const body = {
      audit_retention_days: Number(settings.audit_retention_days),
      recording_retention_days: Number(settings.recording_retention_days),
      registration_open: settings.registration_open === 'true' || settings.registration_open === true,
      rdio_server: settings.rdio_server, clearcut_server: settings.clearcut_server,
      clearcut_page_url: settings.clearcut_page_url, map_tile_url: settings.map_tile_url,
      broadcastify_server: settings.broadcastify_server,
      message_retention_days: Number(settings.message_retention_days),
      recording_retention_gb: Number(settings.recording_retention_gb || 0),
      airframes_station_id: settings.airframes_station_id.trim(), airframes_feed: settings.airframes_feed.trim(),
    };
    const reply = await run(() => api('admin/settings', { method: 'PATCH', body }), 'Settings saved.');
    if (reply) settings = reply;
  }

  // --- email
  let smtpPassword = $state('');
  let testing = $state(false);
  const SMTP_PORTS = { starttls: 587, tls: 465, none: 25 };

  async function saveEmail(event) {
    event.preventDefault();
    const body = {
      email_alerts_enabled: settings.email_alerts_enabled === 'true' || settings.email_alerts_enabled === true,
      email_daily_cap: Number(settings.email_daily_cap), smtp_host: settings.smtp_host.trim(), smtp_port: Number(settings.smtp_port),
      smtp_security: settings.smtp_security, smtp_username: settings.smtp_username.trim(), smtp_from: settings.smtp_from.trim(),
    };
    if (smtpPassword) body.smtp_password = smtpPassword;
    const reply = await run(() => api('admin/settings', { method: 'PATCH', body }), 'Email settings saved.');
    if (reply) {
      settings = reply;
      smtpPassword = '';
    }
  }

  async function testEmail() {
    testing = true;
    const reply = await run(() => api('admin/email/test', { method: 'POST' }));
    if (reply) message = reply.detail;
    testing = false;
  }

  // --- backup
  let backupPassword = $state('');
  let backingUp = $state(false);

  async function downloadBackup(event) {
    event.preventDefault();
    backingUp = true;
    error = '';
    try {
      const response = await fetch('api/admin/backup', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-SentrySDR': '1' },
        body: JSON.stringify({ password: backupPassword }),
      });
      if (!response.ok) {
        error = (await response.json().catch(() => ({}))).detail ?? `Backup failed (${response.status})`;
        scrollTo(0, 0);
        return;
      }
      const name = /filename="?([^";]+)"?/.exec(response.headers.get('content-disposition') ?? '')?.[1] ?? 'sentrysdr-backup.tar.gz';
      const link = document.createElement('a');
      link.href = URL.createObjectURL(await response.blob());
      link.download = name;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 10000);
      backupPassword = '';
      message = 'Backup downloaded.';
    } catch {
      // The only way here past the !response.ok check is the fetch itself failing, i.e. no connection.
      error = 'Can’t reach the server. Check your connection.';
      scrollTo(0, 0);
    } finally {
      backingUp = false;
    }
  }

  // --- tone-outs
  let toneOuts = $state([]);
  let toneTables = $state([]);
  let toneTableId = $state(null);
  let toneTableName = $state('');
  let newToneTableName = $state('');
  const toneTable = $derived(toneTables.find((table) => table.id === toneTableId) ?? null);
  const tableToneOuts = $derived(toneOuts.filter((row) => (row.table_id ?? toneTables[0]?.id) === toneTableId));

  function pickToneTable(event) {
    toneTableId = Number(event.target.value);
    toneTableName = '';
    toneOutForm = blankToneOut();
  }
  async function createToneTable(event) {
    event.preventDefault();
    if (await run(() => api('admin/tone-tables', { method: 'POST', body: { name: newToneTableName.trim() } }), 'Table added.')) {
      newToneTableName = '';
      await loaders.toneouts();
    }
  }
  async function renameToneTable(event) {
    event.preventDefault();
    if (await run(() => api(`admin/tone-tables/${toneTable.id}`, { method: 'PUT', body: { name: toneTableName.trim() } }), 'Table renamed.')) {
      toneTableName = '';
      await loaders.toneouts();
    }
  }
  const removeToneTable = () => confirm(`Delete table ${toneTable.name}? Its tone-outs move to the default table.`) && run(async () => {
    await api(`admin/tone-tables/${toneTable.id}`, { method: 'DELETE' });
    await loaders.toneouts();
  }, 'Table removed. Its tone-outs are in the default table now.');

  const blankToneOut = () => ({ id: null, name: '', a_hz: '', b_hz: '', notes: '' });
  let toneOutForm = $state(blankToneOut());
  let toneOutCsv = $state('');
  async function saveToneOut(event) {
    event.preventDefault();
    const body = { name: toneOutForm.name.trim(), a_hz: Number(toneOutForm.a_hz), b_hz: toneOutForm.b_hz === '' ? null : Number(toneOutForm.b_hz), notes: toneOutForm.notes.trim() };
    const path = toneOutForm.id ? `admin/tone-outs/${toneOutForm.id}` : 'admin/tone-outs';
    body.table_id = Number(toneOutForm.table_id ?? toneTableId);  // on an edit, changing this moves the row
    if (await run(() => api(path, { method: toneOutForm.id ? 'PUT' : 'POST', body }), 'Tone-out saved.')) {
      toneOutForm = blankToneOut();
      await loaders.toneouts();
    }
  }
  async function removeToneOut(row) {
    if (!confirm(`Remove ${row.name}? People following it stop getting its emails.`)) return;
    if (await run(() => api(`admin/tone-outs/${row.id}`, { method: 'DELETE' }), 'Tone-out removed.')) await loaders.toneouts();
  }
  async function importToneOuts(event) {
    event.preventDefault();
    const reply = await run(() => api('admin/tone-outs/import', { method: 'POST', body: { text: toneOutCsv, table_id: Number(toneTableId) } }),
      (r) => `Added ${r.added}${r.skipped ? `, skipped ${r.skipped} already listed` : ''}.${r.problems.length ? ' ' + r.problems.join(' ') : ''}`);
    if (reply) { toneOutCsv = ''; await loaders.toneouts(); }
  }

  async function exportToneOuts() {
    // The selected table's rows, in the CSV shape the import reads back.
    error = '';
    try {
      const response = await fetch(`api/admin/tone-outs/export?table_id=${toneTableId}`, { credentials: 'same-origin' });
      if (!response.ok) {
        error = (await response.json().catch(() => ({}))).detail ?? `Export failed (${response.status})`;
        return;
      }
      const link = document.createElement('a');
      link.href = URL.createObjectURL(await response.blob());
      link.download = `${(toneTable?.name ?? 'tone-outs').replace(/[^\w-]+/g, '-').toLowerCase()}-tones.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 10000);
    } catch {
      error = "Can't reach the server. Check your connection.";
      scrollTo(0, 0);
    }
  }

  // --- upload systems: Broadcastify, ClearCut and RDIO
  async function saveSystem(event) {
    event.preventDefault();
    const body = { service: systemForm.service, name: systemForm.name, system_id: String(systemForm.system_id).trim(), api_key: systemForm.api_key || null };
    const path = systemForm.id ? `admin/upload-systems/${systemForm.id}` : 'admin/upload-systems';
    if (await run(() => api(path, { method: systemForm.id ? 'PUT' : 'POST', body }), 'System saved.')) {
      systemForm = blankSystem(systemForm.service);
      systems = await api('admin/upload-systems');
    }
  }

  async function removeSystem(system) {
    if (!confirm(`Remove ${serviceOf(system.service).name} system ${system.name}? Its saved key is deleted.`)) return;
    if (await run(() => api(`admin/upload-systems/${system.id}`, { method: 'DELETE' }), 'System removed.')) {
      systems = await api('admin/upload-systems');
    }
  }

  async function testSystem(system) {
    systemReplies[system.id] = 'Asking Broadcastify...';
    try {
      const text = `Broadcastify replied: ${(await api(`admin/upload-systems/${system.id}/test`, { method: 'POST' })).reply}`;
      systemReplies[system.id] = text;
      setTimeout(() => { if (systemReplies[system.id] === text) delete systemReplies[system.id]; }, NOTICE_MS);
    } catch (failure) {
      systemReplies[system.id] = failure.message;
    }
  }

  // --- Broadcastify keep-alive
  const keepAliveUnit = (seconds) => {
    const exact = [...KEEPALIVE_UNITS].reverse().find(([size]) => seconds % size === 0);
    return exact ?? [1, 'seconds'];
  };
  const keepAliveUnitLabel = (size, count) => {
    const plural = KEEPALIVE_UNITS.find(([value]) => value === size)?.[1] ?? 'seconds';
    return count === 1 ? plural.replace(/s$/, '') : plural;
  };
  const describeInterval = (seconds) => {
    const [size, plural] = keepAliveUnit(seconds);
    const count = seconds / size;
    return `${count} ${keepAliveUnitLabel(size, count)}`;
  };
  const keepAliveFileChanged = (event) => {
    keepAliveFile = event.target.files?.[0] ?? null;
    keepAliveFileNote = keepAliveFile?.name ?? keepAliveForm.audio_name ?? '';
  };
  const cancelKeepAlive = () => {
    keepAliveForm = blankKeepAlive();
    keepAliveFile = null;
    keepAliveFileNote = '';
  };
  function editKeepAlive(schedule) {
    const [size] = keepAliveUnit(schedule.interval_seconds);
    keepAliveForm = {
      id: schedule.id, target_id: schedule.target_id, interval_value: schedule.interval_seconds / size,
      interval_unit: size, enabled: schedule.enabled, audio_name: schedule.audio_name,
    };
    keepAliveFile = null;
    keepAliveFileNote = schedule.audio_name;
  }
  async function refreshKeepAlive() {
    try {
      keepAliveData = await api('admin/keepalives');
    } catch (failure) {
      error = failure.message;
    }
  }
  async function saveKeepAlive(event) {
    event.preventDefault();
    const seconds = Math.round(Number(keepAliveForm.interval_value) * Number(keepAliveForm.interval_unit));
    if (!Number.isFinite(seconds) || seconds < 60) {
      error = 'The interval must be at least one minute.';
      return;
    }
    if (!keepAliveForm.id && !keepAliveFile) {
      error = 'Choose an MP3 file.';
      return;
    }
    const form = new FormData();
    form.append('target_id', String(keepAliveForm.target_id));
    form.append('interval_seconds', String(seconds));
    form.append('enabled', keepAliveForm.enabled ? 'true' : 'false');
    if (keepAliveFile) form.append('audio', keepAliveFile);
    keepAliveBusy = true;
    const path = keepAliveForm.id ? `admin/keepalives/${keepAliveForm.id}` : 'admin/keepalives';
    const done = await run(() => api(path, { method: keepAliveForm.id ? 'PUT' : 'POST', body: form }),
      keepAliveForm.id ? 'Keep-alive saved.' : 'Keep-alive added.');
    keepAliveBusy = false;
    if (done) {
      cancelKeepAlive();
      await refreshKeepAlive();
    }
  }
  async function removeKeepAlive(schedule) {
    if (!confirm(`Remove the keep-alive for ${schedule.target_name}? Its MP3 file is deleted.`)) return;
    if (await run(() => api(`admin/keepalives/${schedule.id}`, { method: 'DELETE' }), 'Keep-alive removed.')) {
      await refreshKeepAlive();
    }
  }
  async function sendKeepAlive(schedule) {
    if (!confirm(`Send a fake call for ${schedule.target_name} to Broadcastify now?`)) return;
    keepAliveSending = schedule.id;
    await run(() => api(`admin/keepalives/${schedule.id}/send`, { method: 'POST' }), 'Fake call sent to Broadcastify.');
    keepAliveSending = null;
    await refreshKeepAlive();
  }

  const statusClass = (status) => ({ active: 'st-ok', pending: 'st-warn', denied: 'st-bad', disabled: 'st-bad', revoked: 'st-bad' }[status] ?? '');
</script>

<h1>Admin</h1>

<label class="section-pick">
  <span class="small">Section</span>
  <select value={tab} onchange={(event) => open(event.target.value)}>
    {#each TABS as [id, label] (id)}<option value={id}>{label}</option>{/each}
  </select>
</label>
<div class="tabs" role="tablist">
  {#each TABS as [id, label] (id)}
    <button role="tab" aria-selected={tab === id} onclick={() => open(id)}>{label}</button>
  {/each}
</div>

{#if error}<div class="err" role="alert">{error}</div>{/if}
{#if message}<Notice ondismiss={() => (message = '')}>{message}</Notice>{/if}

{#if tab === 'users'}
  {#if pending}<div class="warn">{pending} account request{pending === 1 ? '' : 's'} waiting for a decision.</div>{/if}
  <div class="box">
    <table class="table">
      <thead><tr><th>Name</th><th>Email</th><th>Role</th><th>Status</th><th>Last address</th><th>Last sign-in</th><th>Actions</th></tr></thead>
      {#each users as user (user.id)}
        <tbody>
          <tr>
            <td class="title-cell">{user.name}</td>
            <td data-label="Email"><span>{user.email}</span></td>
            <td data-label="Role"><span>{user.role}</span></td>
            <td data-label="Status"><span class={statusClass(user.status)}>{user.status}</span></td>
            <td data-label="Last address"><span class="mono small">{user.last_ip ?? 'None'}</span></td>
            <td data-label="Last sign-in"><span class="small">{formatTime(user.last_login_at)}</span></td>
            <td>
              <div class="buttons" style="margin:0">
                {#if user.status === 'pending'}
                  <button class="main" onclick={() => updateUser(user, { status: 'active' }, `${user.email} approved.`)}>Approve</button>
                  <button class="bad" onclick={() => confirm(`Deny the request from ${user.email}?`) && updateUser(user, { status: 'denied' }, `${user.email} denied.`)}>Deny</button>
                {/if}
                <button onclick={() => selectUser(user)}>Manage</button>
              </div>
            </td>
          </tr>
        </tbody>
      {/each}
    </table>
  </div>

  {#if selected}
    {@const original = users.find((u) => u.id === selected.id)}
    <div id="user-detail">
      <div class="buttons"><strong class="wrap-any">{selected.email}</strong> <button onclick={() => (selected = null)}>Close</button></div>
      {#if oneTimeSecret}
        <div class="warn">
          Temporary password, shown once. Send it securely. They'll have to change it when they sign in.
          <div class="secret">{oneTimeSecret}</div>
        </div>
      {/if}
      <form onsubmit={(event) => { event.preventDefault(); updateUser(original, { name: selected.name, email: selected.email, role: selected.role }, 'User saved.'); }}>
        <fieldset>
          <legend>Details</legend>
          <label class="field"><span>Name</span><input bind:value={selected.name} required /></label>
          <label class="field"><span>Email</span><input type="email" bind:value={selected.email} required /></label>
          <label class="field"><span>Role</span>
            <select bind:value={selected.role}>
              <option value="listener">Listener</option>
              <option value="operator">Operator</option>
              <option value="admin">Admin</option>
            </select>
          </label>
          <div class="buttons form-buttons"><button class="main">Save</button></div>
        </fieldset>
      </form>

      {#if selected.role !== 'admin'}
        <fieldset>
          <legend>Permissions</legend>
          <p class="small">These change what the role allows for this user.</p>
          {#each PERMISSIONS as [name, label] (name)}
            <label class="field"><span>{label}</span>
              <select value={overrideState(name)} onchange={(event) => setOverride(original, name, event.target.value)}>
                <option value="default">Role default ({selected.permissions.includes(name) && overrideState(name) === 'default' ? 'allowed' : overrideState(name) === 'default' ? 'not allowed' : 'overridden'})</option>
                <option value="allow">Allow</option>
                <option value="deny">Deny</option>
              </select>
            </label>
          {/each}
        </fieldset>
      {/if}

      <fieldset>
        <legend>Access</legend>
        <p class="small">Requested from <span class="mono">{selected.signup_ip ?? 'unknown'}</span>. Created {formatTime(selected.created_at)}.</p>
        <div class="buttons">
          <button onclick={() => confirm(`Reset the password for ${selected.email}? They will be signed out.`) && resetPassword(selected)}>Reset password</button>
          {#if selected.totp_enabled}<button onclick={() => run(() => api(`admin/users/${selected.id}/reset-totp`, { method: 'POST' }), 'Two-factor reset.')}>Reset two-factor</button>{/if}
          {#if selected.status === 'active'}
            <button class="bad" onclick={() => confirm(`Disable ${selected.email}? They will be signed out.`) && updateUser(original, { status: 'disabled' }, 'Account disabled.')}>Disable</button>
          {:else}
            <button onclick={() => updateUser(original, { status: 'active' }, 'Account enabled.')}>Enable</button>
          {/if}
          <button class="bad" onclick={() => banUser(selected, 'email', selected.email)}>Ban email</button>
          {#if selected.last_ip}<button class="bad" onclick={() => banUser(selected, 'ip', selected.last_ip)}>Ban {selected.last_ip}</button>{/if}
        </div>
      </fieldset>

      <div class="box">
        <h2>Sessions</h2>
        <table class="table">
          <thead><tr><th>Started</th><th>From</th><th>Browser</th></tr></thead>
          <tbody>
            {#each userSessions as row}
              <tr>
                <td data-label="Started"><span class="small">{formatTime(row.created_at)}</span></td>
                <td data-label="From"><span class="mono small">{row.ip}</span></td>
                <td data-label="Browser"><span class="small">{row.user_agent}</span></td>
              </tr>
            {:else}
              <tr><td class="empty" colspan="3">No active sessions.</td></tr>
            {/each}
          </tbody>
        </table>
      </div>

      <div class="box">
        <h2>Audit log for this user</h2>
        <table class="table">
          <thead><tr><th>When</th><th>Action</th><th>Subject</th><th>From</th></tr></thead>
          <tbody>
            {#each selected.history ?? [] as row (row.id)}
              <tr>
                <td data-label="When"><span class="small">{formatTime(row.ts)}</span></td>
                <td data-label="Action"><span class="mono small">{row.action}</span></td>
                <td data-label="Subject"><span class="small">{row.target ?? ''}</span></td>
                <td data-label="From"><span class="mono small">{row.ip}</span></td>
              </tr>
            {:else}
              <tr><td class="empty" colspan="4">Nothing logged.</td></tr>
            {/each}
          </tbody>
        </table>
      </div>
    </div>
  {/if}
{/if}

{#if tab === 'sources'}
  <div class="box">
    <table class="table">
      <thead><tr><th>Name</th><th>Node</th><th>Serial</th><th>Stick</th><th>Antenna</th><th>Gain</th><th>Actions</th></tr></thead>
      {#each sources as source (source.id)}
        <tbody>
          <tr>
            <td class="title-cell">{source.name}{#if source.description}<div class="small dim" style="font-weight:normal">{source.description}</div>{/if}</td>
            <td data-label="Node"><span>{source.node_name}</span></td>
            <td data-label="Serial"><span class="mono small">{source.serial}</span></td>
            <td data-label="Stick">
              <span class="small">
                {source.tuner || 'Tuner not set'}{#if source.cap_min_hz != null || source.cap_max_hz != null}, <span class="mono">{formatRange(source.cap_min_hz, source.cap_max_hz)}</span>{/if}
                {#if source.uses.length}<br />{[...RECORDED_USES, ...OTHER_USES].filter(([id]) => source.uses.includes(id)).map(([, label]) => label).join(', ')}{/if}
              </span>
            </td>
            <td data-label="Antenna"><span class="small">{source.antenna_name || 'Not set'}{#if source.antenna_id}<br /><span class="mono">{formatRanges(source.antenna_ranges)}</span>{/if}</span></td>
            <td data-label="Gain"><span class="small">{source.gain_db == null ? 'Auto (AGC)' : `${source.gain_db} dB`}</span></td>
            <td>
              <div class="buttons" style="margin:0">
                <button onclick={() => editSource(source)}>Edit</button>
                <button onclick={() => restartSource(source)} disabled={!source.node_online} title="Stop and start this SDR's tool, for a stick that was unplugged">Restart</button>
                <button class="bad" onclick={() => removeSource(source)}>Remove</button>
              </div>
            </td>
          </tr>
        </tbody>
      {:else}
        <tbody><tr><td class="empty" colspan="7">No sources set up yet.</td></tr></tbody>
      {/each}
    </table>
  </div>

  <form id="source-form" onsubmit={saveSource}>
    <fieldset>
      <legend>{sourceForm.id ? 'Edit source' : 'Add a source'}</legend>
      {#if !sourceForm.id && !unused.length}
        <div class="warn small">No unused SDRs. A node only offers the serials listed under <span class="mono">sdr.serials</span> in its configuration file.</div>
      {/if}
      <label class="field"><span>SDR</span>
        <select bind:value={sourceForm.key} required disabled={!!sourceForm.id}>
          <option value="" disabled>Choose...</option>
          {#if sourceForm.id}<option value={sourceForm.key}>{sourceForm.key.split('|').slice(1).join('|')}</option>{/if}
          {#each unused as item (`${item.node_id}|${item.serial}`)}
            <option value={`${item.node_id}|${item.serial}`}>{item.serial} on {item.node_name}{item.connected ? '' : ' (not connected)'}</option>
          {/each}
        </select>
      </label>
      <label class="field"><span>Name</span><input bind:value={sourceForm.name} required maxlength="120" /></label>
      {#if sourceForm.feederId}
        <div class="field"><span>Feeder ID</span>
          <span class="mono small copyable">{sourceForm.feederId}</span>
          <span class="hint">Identifies this SDR to ADS-B aggregators. Keep it private.</span>
        </div>
      {/if}
      <label class="field"><span>Description</span><input bind:value={sourceForm.description} maxlength="500" /></label>
      <label class="field"><span>Antenna</span>
        <select bind:value={sourceForm.antenna_id}>
          <option value="">None</option>
          {#each antennas as antenna (antenna.id)}<option value={antenna.id}>{antenna.name}{antenna.kind && antenna.kind !== antenna.name ? ` (${antenna.kind})` : ''}</option>{/each}
        </select>
        <span class="hint">Add antennas under Antennas.</span>
      </label>
      <label class="field"><span>Gain (dB)</span>
        <GainField steps={formSteps} bind:value={sourceForm.gain} />
        {#if formNearest !== null}<span class="hint st-warn">Not one of this stick's gain steps. It will use {formNearest} dB. Choose a step to save.</span>{/if}
        {#if formSteps.length}
          <span class="hint">AGC is automatic gain.</span>
        {:else}
          <span class="hint">Empty is automatic gain (AGC).</span>
        {/if}
      </label>
      <label class="field"><span>Frequency correction (ppm)</span><input type="number" min="-500" max="500" bind:value={sourceForm.ppm} /></label>
      <div class="field"><span>Location</span>
        <div class="pair">
          <input class="mono" type="number" inputmode="decimal" step="any" min="-90" max="90" aria-label="Latitude" placeholder="Latitude" bind:value={sourceForm.lat} />
          <input class="mono" type="number" inputmode="decimal" step="any" min="-180" max="180" aria-label="Longitude" placeholder="Longitude" bind:value={sourceForm.lon} />
        </div>
        <span class="hint">Decimal degrees. Shown to anyone who can see maps.</span>
      </div>
      <label class="field"><span>Antenna height (m)</span>
        <input class="mono" type="number" inputmode="decimal" step="any" min="-500" max="10000" bind:value={sourceForm.alt} />
      </label>
      <label class="field"><span>rtl_tcp port</span>
        <input class="mono" type="number" inputmode="numeric" min="1024" max="65535" placeholder="Picked for you" bind:value={sourceForm.rtlTcpPort} />
        <span class="hint">Each SDR on one machine needs its own.</span>
      </label>
      <div class="field"><span>Warnings</span>
        <label class="tick"><input type="checkbox" bind:checked={sourceForm.quiet} /> Don't warn if its stick is unplugged</label>
        <span class="hint">Other faults still warn.</span>
      </div>
      <label class="field"><span>Multi-channel: most channels</span>
        <input class="mono" type="number" inputmode="numeric" min="1" max={MULTI_MAX_CHANNELS} placeholder={String(MULTI_DEFAULT_CHANNELS)} bind:value={sourceForm.maxChannels} />
        <span class="hint">Empty is {MULTI_DEFAULT_CHANNELS}; at most {MULTI_MAX_CHANNELS}. Check the machine first.</span>
      </label>
      <div class="buttons form-buttons">
        <button type="button" disabled={!sourceForm.key || benchmarking} onclick={checkMachine}>{benchmarking ? 'Checking...' : 'Check this machine'}</button>
      </div>
      {#if benchmark}
        <div class="msg form-buttons" role="status">
          On {benchmark.node_name}, about {Math.round(benchmark.overhead)} times the DSP's own time allowed for recording:
          {#each [['typical', 'Channels within about 860 kHz (1.024 MS/s)'], ['widest', 'The widest span, about 2 MHz (2.4 MS/s)']] as [span, label] (span)}
            {@const b = benchmark[span]}
            <div>{label}: {percent(b.fixed)} to start with, {percent(b.per_channel)} for each channel.
              {#if b.recommended}Up to <strong>{b.recommended}</strong> keeps it under {percent(benchmark.target_load)}.{:else}<span class="st-warn">Too much for this machine.</span>{/if}</div>
          {/each}
          {#if benchmark.widest.recommended || benchmark.typical.recommended}
            <div class="buttons">
              {#if benchmark.widest.recommended}<button type="button" onclick={() => (sourceForm.maxChannels = benchmark.widest.recommended)}>Use {benchmark.widest.recommended} (safe at any span)</button>{/if}
              {#if benchmark.typical.recommended > benchmark.widest.recommended}<button type="button" onclick={() => (sourceForm.maxChannels = benchmark.typical.recommended)}>Use {benchmark.typical.recommended} (channels close together)</button>{/if}
              <span class="small">then Save.</span>
            </div>
          {:else}
            Multi-channel isn't recommended on this machine. Single channel still works.
          {/if}
          <span class="small dim">A rough estimate. The Sources page shows the real load.</span>
        </div>
      {/if}
    </fieldset>
    <fieldset>
      <legend>What this stick can do</legend>
      <p class="small dim form-buttons">These only warn; any target can still be assigned.</p>
      <div class="buttons form-buttons">
        <button type="button" disabled={!sourceForm.key || detecting} onclick={detect}>{detecting ? 'Detecting...' : 'Detect from the stick'}</button>
      </div>
      <p class="small dim form-buttons">Pauses the stick for a few seconds.</p>
      <label class="field"><span>Tuner</span>
        <input bind:value={sourceForm.tuner} maxlength="40" list="tuner-names" placeholder="R820T" />
        <datalist id="tuner-names">{#each TUNERS as name (name)}<option value={name}></option>{/each}</datalist>
      </label>
      <div class="field"><span>Frequency range (MHz)</span>
        <div class="pair">
          <input class="mono" type="number" inputmode="decimal" step="any" min="0" aria-label="Lowest frequency" placeholder="From" bind:value={sourceForm.capMin} />
          <input class="mono" type="number" inputmode="decimal" step="any" min="0" aria-label="Highest frequency" placeholder="To" bind:value={sourceForm.capMax} />
        </div>
      </div>
      <label class="field"><span>Gain steps (dB)</span>
        <input class="mono" bind:value={sourceForm.steps} placeholder="0.0 0.9 1.4 ..." />
        <span class="hint">Separated by spaces or commas.</span>
      </label>
      <div class="field top"><span>Uses</span>
        <div>
          <div class="small dim">Checked against targets</div>
          <div class="flags">{#each RECORDED_USES as [id, label] (id)}<label class="tick"><input type="checkbox" value={id} bind:group={sourceForm.uses} /> {label}</label>{/each}</div>
          <div class="small dim" style="margin-top:.3rem">Labels only</div>
          <div class="flags">{#each OTHER_USES as [id, label] (id)}<label class="tick"><input type="checkbox" value={id} bind:group={sourceForm.uses} /> {label}</label>{/each}</div>
        </div>
      </div>
      <div class="buttons form-buttons">
        <button class="main">Save</button>
        {#if sourceForm.id}<button type="button" onclick={() => (sourceForm = blankSource())}>Cancel</button>{/if}
      </div>
    </fieldset>
  </form>
{/if}

{#if tab === 'antennas'}
  <div class="box">
    <table class="table">
      <thead><tr><th>Name</th><th>Type</th><th>Length</th><th>Effective ranges</th><th>Used by</th><th>Actions</th></tr></thead>
      {#each antennas as antenna (antenna.id)}
        <tbody>
          <tr>
            <td class="title-cell">{antenna.name}{#if antenna.notes}<div class="small dim" style="font-weight:normal">{antenna.notes}</div>{/if}</td>
            <td data-label="Type"><span>{antenna.kind || 'Not set'}</span></td>
            <td data-label="Length"><span class="small">{formatLength(antenna)}</span></td>
            <td data-label="Ranges"><span class="mono small">{formatRanges(antenna.ranges)}</span></td>
            <td data-label="Used by"><span class="small">{antenna.sources.join(', ') || 'No SDRs'}</span></td>
            <td>
              <div class="buttons" style="margin:0">
                <button onclick={() => editAntenna(antenna)}>Edit</button>
                <button class="bad" onclick={() => removeAntenna(antenna)}>Remove</button>
              </div>
            </td>
          </tr>
        </tbody>
      {:else}
        <tbody><tr><td class="empty" colspan="6">No antennas yet.</td></tr></tbody>
      {/each}
    </table>
  </div>

  <form id="antenna-form" onsubmit={saveAntenna}>
    <fieldset>
      <legend>{antennaForm.id ? 'Edit antenna' : 'Add an antenna'}</legend>
      <label class="field"><span>Name</span><input bind:value={antennaForm.name} required maxlength="120" placeholder="Roof discone" /></label>
      <label class="field"><span>Type</span>
        <input bind:value={antennaForm.kind} maxlength="60" list="antenna-types" />
        <datalist id="antenna-types">{#each ANTENNA_TYPES as kind (kind)}<option value={kind}></option>{/each}</datalist>
      </label>
      <div class="field"><span>Length</span>
        <div class="pair">
          <input type="number" inputmode="decimal" step="any" min="0" aria-label="Length" bind:value={antennaForm.length} />
          <select aria-label="Unit" bind:value={antennaForm.length_unit}>
            {#each ANTENNA_UNITS as [id, label] (id)}<option value={id}>{label}</option>{/each}
          </select>
        </div>
      </div>
      <div class="field top"><span>Effective ranges (MHz)</span>
        <table class="ranges">
          <thead><tr><th>From</th><th>To</th><th></th></tr></thead>
          <tbody>
            {#each antennaForm.ranges as range, index (range)}
              <tr>
                <td><input class="mono" type="number" inputmode="decimal" step="any" min="0" aria-label={`Range ${index + 1} from`} bind:value={range.low} required /></td>
                <td><input class="mono" type="number" inputmode="decimal" step="any" min="0" aria-label={`Range ${index + 1} to`} bind:value={range.high} required /></td>
                <td><button type="button" aria-label={`Remove range ${index + 1}`} onclick={() => antennaForm.ranges.splice(index, 1)}>Remove</button></td>
              </tr>
              <tr class="rating-row">
                <td colspan="3">
                  <div class="ratings" role="radiogroup" aria-label={`Range ${index + 1} rating`}>
                    {#each RATINGS as [id, label] (id)}<label class="tick small"><input type="radio" name={`rating-${index}`} value={id} bind:group={range.rating} /> {label}</label>{/each}
                  </div>
                </td>
              </tr>
            {/each}
            <tr class:adding={antennaForm.ranges.length > 0}>
              <td><input id="new-range-low" class="mono" type="number" inputmode="decimal" step="any" min="0" aria-label="New range from" placeholder="144" bind:value={antennaForm.newLow} onkeydown={addOnEnter} /></td>
              <td><input class="mono" type="number" inputmode="decimal" step="any" min="0" aria-label="New range to" placeholder="148" bind:value={antennaForm.newHigh} onkeydown={addOnEnter} /></td>
              <td><button type="button" onclick={addRange}>+ Add</button></td>
            </tr>
            <tr class="rating-row">
              <td colspan="3">
                <div class="ratings" role="radiogroup" aria-label="New range rating">
                  {#each RATINGS as [id, label] (id)}<label class="tick small"><input type="radio" name="rating-new" value={id} bind:group={antennaForm.newRating} /> {label}</label>{/each}
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      {#if rangeProblem}<p class="small st-bad form-buttons" role="alert">{rangeProblem}</p>{/if}
      <p class="small dim form-buttons">Where ranges overlap, the best rating counts. Targets outside every range get a warning.</p>
      <label class="field"><span>Notes</span><input bind:value={antennaForm.notes} maxlength="500" placeholder="Mounting, feed line, splitter..." /></label>
      <div class="buttons form-buttons">
        <button class="main">{antennaForm.id ? 'Save antenna' : 'Add antenna'}</button>
        {#if antennaForm.id}<button type="button" onclick={() => { antennaForm = blankAntenna(); rangeProblem = ''; }}>Cancel</button>{/if}
      </div>
    </fieldset>
  </form>
{/if}

{#if tab === 'nodes'}
  {#if enrollment}
    <div class="warn">
      Token for <strong>{enrollment.name}</strong>, shown once and good for 24 hours. Put this in that slave's configuration file:
      <div class="secret">[master]<br />enrollment_token = "{enrollment.enrollment_token}"</div>
    </div>
  {/if}
  <div class="box">
    <table class="table">
      <thead><tr><th>Name</th><th>Type</th><th>Status</th><th>Version</th><th>SDRs</th><th>Last address</th><th>Actions</th></tr></thead>
      {#each nodes as node (node.id)}
        <tbody>
          <tr>
            <td class="title-cell">{node.name}</td>
            <td data-label="Type"><span>{node.is_local ? 'This server' : 'Slave'}</span></td>
            <td data-label="Status">
              <span>
                <span class={statusClass(node.status)}>{node.status}</span>{#if node.status === 'active'}, <span class={node.online ? 'st-ok' : 'st-warn'}>{node.online ? 'online' : 'offline'}</span>{/if}
                {#if !node.is_local && node.status !== 'revoked'}
                  <label class="tick small"><input type="checkbox" checked={node.quiet_offline} onchange={(event) => setNodeQuiet(node, event.target.checked)} /> Don't warn if offline</label>
                {/if}
              </span>
            </td>
            <td data-label="Version">
              <span class="small">
                {node.version ?? 'Unknown'}{#if node.build}{' '}<span class="mono dim">{node.build}</span>{/if}
                {#if !node.matches_master && node.status === 'active' && !node.is_local}<br /><span class="st-warn">Differs from this server. Upgrade it.</span>{/if}
              </span>
            </td>
            <td data-label="SDRs"><span class="mono small">{node.serials.join(', ') || 'None'}</span></td>
            <td data-label="Last address"><span class="mono small">{node.last_ip ?? 'None'}</span></td>
            <td>
              <div class="buttons" style="margin:0">
                {#if node.status === 'active'}<button onclick={() => restartService(node)} disabled={!node.online && !node.is_local}>Restart service</button>{/if}
                {#if !node.is_local && node.status !== 'revoked'}<button class="bad" onclick={() => revokeNode(node)}>Revoke</button>{/if}
                {#if node.status === 'revoked'}<button onclick={() => removeNode(node)}>Remove</button>{/if}
              </div>
            </td>
          </tr>
        </tbody>
      {/each}
    </table>
  </div>
  <form onsubmit={addNode}>
    <fieldset>
      <legend>Add a slave</legend>
      <label class="field"><span>Name</span><input bind:value={nodeName} required maxlength="120" /></label>
      <div class="buttons form-buttons"><button class="main">Create token</button></div>
    </fieldset>
  </form>
{/if}

{#if tab === 'peerlinks'}
  {#if peerLinkKey}
    <div class="warn">
      Key for <strong>{peerLinkKey.name}</strong>, shown once. Copy it now, it won't be shown again. Send it to the other master's administrator, who puts it in their Peering page and dials out to this server with it.
      <div class="secret">{peerLinkKey.key}</div>
      <button type="button" onclick={() => copyKey(peerLinkKey.key)}>Copy</button>
    </div>
  {/if}
  <div class="box">
    <table class="table">
      <thead><tr><th>Name</th><th>Status</th><th>Grants</th><th>Created</th><th>Actions</th></tr></thead>
      {#each peerLinks as link (link.id)}
        <tbody>
          <tr>
            <td class="title-cell">{link.name}</td>
            <td data-label="Status"><span class={link.status === 'active' ? 'st-ok' : 'st-bad'}>{link.status}</span></td>
            <td data-label="Grants"><span class="small">{grantText(link.grants)}</span></td>
            <td data-label="Created"><span class="small">{formatTime(link.created_at)}</span></td>
            <td>
              <div class="buttons" style="margin:0">
                <button class="bad" onclick={() => revokePeerLink(link)}>Revoke</button>
              </div>
            </td>
          </tr>
        </tbody>
      {/each}
    </table>
  </div>
  <form onsubmit={addPeerLink}>
    <fieldset>
      <legend>Give another master a key</legend>
      <label class="field"><span>Name</span><input bind:value={peerLinkName} required maxlength="120" /></label>
      <div class="buttons form-buttons"><button class="main">Create key</button></div>
    </fieldset>
  </form>
{/if}

{#if tab === 'peering'}
  <p class="small dim">Each link dials out to the other master with the key it gave me. Nothing of mine is reachable there unless I share it under the link.</p>
  <div class="box">
    <table class="table">
      <thead><tr><th>Name</th><th>Their address</th><th>Status</th><th>Shares</th><th>Grants</th><th>Actions</th></tr></thead>
      {#each peerLinksOut as link (link.id)}
        <tbody>
          <tr>
            <td class="title-cell">{link.name}</td>
            <td data-label="Their address"><span class="mono small">{link.url}</span></td>
            <td data-label="Status">
              <span>
                <span class={link.enabled ? 'st-ok' : 'st-warn'}>{link.enabled ? 'enabled' : 'disabled'}</span>
                {#if link.enabled}<br /><span class="small">{link.last_seen ? `Last seen ${formatTime(link.last_seen)}` : 'Never connected'}</span>{/if}
                {#if link.last_error}<br /><span class="st-bad small wrap-any">{link.last_error}</span>{/if}
              </span>
            </td>
            <td data-label="Shares"><span class="small">{link.shares?.length ? link.shares.map(shareName).join(', ') : 'Nothing'}</span></td>
            <td data-label="Grants"><span class="small">{grantText(link.grants)}</span></td>
            <td>
              <div class="buttons" style="margin:0">
                <label class="tick small"><input type="checkbox" checked={link.enabled} onchange={(event) => setPeerEnabled(link, event.target.checked)} /> Enabled</label>
                <button onclick={() => editPeerLink(link)}>Edit</button>
                <button class="bad" onclick={() => removePeerLink(link)}>Remove</button>
              </div>
            </td>
          </tr>
        </tbody>
      {/each}
    </table>
  </div>
  <form id="peer-form" onsubmit={savePeer}>
    <fieldset>
      <legend>{peerForm.id ? `Link ${peerForm.name}` : 'Add a peer link'}</legend>
      <label class="field"><span>Name</span><input bind:value={peerForm.name} required maxlength="120" /></label>
      {#if peerForm.id}
        <div class="field top"><span>Shares</span>
          <div>
            {#each shareChoices as source (source.serial)}
              <label class="tick"><input type="checkbox" value={source.serial} bind:group={peerForm.shares} /> {source.name}{source.node_name ? ` (${source.node_name})` : ''}</label>
            {:else}
              <p class="small dim">No sources set up yet.</p>
            {/each}
            <span class="hint">Nothing of mine is reachable on the other master unless it's checked here.</span>
          </div>
        </div>
        <div class="field top"><span>Grants</span>
          <div>
            <label class="tick"><input type="checkbox" bind:checked={peerForm.grants.tracks} /> Tracks: send ACARS positions</label>
            <label class="tick"><input type="checkbox" bind:checked={peerForm.grants.listen} /> Listen: let it listen to my sources live</label>
            <label class="tick"><input type="checkbox" bind:checked={peerForm.grants.calls} /> Calls: let it store my uploaded calls</label>
          </div>
        </div>
        <div class="field"><span>Enabled</span>
          <label class="tick"><input type="checkbox" bind:checked={peerForm.enabled} /> Dial out to this master</label>
        </div>
      {:else}
        <label class="field"><span>Their address</span><input class="mono" bind:value={peerForm.url} required placeholder="https://their-master.example.com" />
          <span class="hint">The other master's address, as its own users reach it.</span>
        </label>
        <label class="field"><span>The key it gave me</span><input class="mono" bind:value={peerForm.key} required />
          <span class="hint">Shown once on the other master's Peer links page.</span>
        </label>
      {/if}
      <div class="buttons form-buttons">
        <button class="main">{peerForm.id ? 'Save' : 'Add link'}</button>
        {#if peerForm.id}<button type="button" onclick={() => (peerForm = blankPeer())}>Cancel</button>{/if}
      </div>
    </fieldset>
  </form>
{/if}

{#if tab === 'bans'}
  <form onsubmit={addBan}>
    <fieldset>
      <legend>Add a ban</legend>
      <label class="field"><span>Type</span>
        <select bind:value={ban.kind}><option value="ip">IP address or range</option><option value="email">Email</option></select>
      </label>
      <label class="field"><span>{ban.kind === 'ip' ? 'Address or range' : 'Email'}</span><input bind:value={ban.value} required /></label>
      <label class="field"><span>Reason</span><input bind:value={ban.reason} maxlength="255" /></label>
      <div class="buttons form-buttons"><button class="main">Add ban</button></div>
    </fieldset>
  </form>
  <div class="box">
    <table class="table">
      <thead><tr><th>Banned</th><th>Reason</th><th>By</th><th>When</th><th>Actions</th></tr></thead>
      {#each bans as row (row.id)}
        <tbody>
          <tr>
            <td class="title-cell"><span class="mono small">{row.value}</span></td>
            <td data-label="Reason"><span>{row.reason || 'None given'}</span></td>
            <td data-label="By"><span class="small">{row.created_by}</span></td>
            <td data-label="When"><span class="small">{formatTime(row.created_at)}</span></td>
            <td><button onclick={() => removeBan(row)}>Remove</button></td>
          </tr>
        </tbody>
      {:else}
        <tbody><tr><td class="empty" colspan="5">No bans.</td></tr></tbody>
      {/each}
    </table>
  </div>
{/if}

{#if tab === 'audit'}
  <form onsubmit={(event) => { event.preventDefault(); run(loaders.audit); }}>
    <fieldset>
      <legend>Search</legend>
      <label class="field"><span>Action, email, address or subject</span><input type="search" bind:value={auditSearch} /></label>
      <div class="buttons form-buttons">
        <button class="main">Search</button>
        {#if auditSearch}<button type="button" onclick={() => { auditSearch = ''; run(loaders.audit); }}>Clear</button>{/if}
      </div>
    </fieldset>
  </form>
  <div class="box">
    <table class="table">
      <thead><tr><th>When</th><th>User</th><th>From</th><th>Action</th><th>Subject</th></tr></thead>
      {#each audit as row (row.id)}
        <tbody>
          <tr>
            <td data-label="When"><span class="small">{formatTime(row.ts)}</span></td>
            <td data-label="User"><span class="small">{row.email ?? 'None'}</span></td>
            <td data-label="From"><span class="mono small">{row.ip ?? 'None'}</span></td>
            <td data-label="Action"><span class="mono small">{row.action}</span></td>
            <td data-label="Subject"><span class="small">{row.target ?? ''}</span></td>
          </tr>
        </tbody>
      {:else}
        <tbody><tr><td class="empty" colspan="5">Nothing found.</td></tr></tbody>
      {/each}
    </table>
  </div>
{/if}

{#if (tab === 'settings' || tab === 'uploads') && settings}
  <form onsubmit={saveSettings}>
    {#if tab === 'settings'}
    <fieldset>
      <legend>How long to keep things</legend>
      <label class="field"><span>Recordings (days)</span>
        <input type="number" inputmode="numeric" min="0" bind:value={settings.recording_retention_days} />
        <span class="hint">0 keeps them forever. Protected recordings are kept.</span>
      </label>
      <label class="field"><span>Audit logs (days)</span>
        <input type="number" inputmode="numeric" min="0" bind:value={settings.audit_retention_days} />
        <span class="hint">0 keeps them forever.</span>
      </label>
      <label class="field"><span>Recordings size limit (GB)</span>
        <input type="number" inputmode="decimal" min="0" step="any" bind:value={settings.recording_retention_gb} />
        <span class="hint">0 is no limit; the oldest go first. Using {formatSize(settings.recordings_bytes)}{settings.disk ? `, with ${formatSize(settings.disk.free)} free on that disk` : ''}.</span>
      </label>
      <label class="field"><span>ACARS messages (days)</span>
        <input type="number" inputmode="numeric" min="0" bind:value={settings.message_retention_days} />
        <span class="hint">0 keeps them forever.</span>
      </label>
      <p class="small wrap-any">Recordings are in <span class="mono">{settings.recordings_dir}</span> and logs in <span class="mono">{settings.log_dir}</span>. Set in the configuration file.</p>
    </fieldset>
    <fieldset>
      <legend>Sign-ups</legend>
      <label class="tick">
        <input type="checkbox" checked={settings.registration_open === 'true' || settings.registration_open === true}
          onchange={(event) => (settings.registration_open = event.target.checked)} />
        Let people request accounts
      </label>
    </fieldset>
    {:else}
    <fieldset>
      <legend>Upload servers</legend>
      <label class="field"><span>Broadcastify Calls upload address</span><input class="mono" type="url" bind:value={settings.broadcastify_server} /></label>
      <label class="field"><span>ClearCut server</span><input class="mono" type="url" bind:value={settings.clearcut_server} /></label>
      <label class="field"><span>ClearCut link for users</span><input class="mono" type="url" bind:value={settings.clearcut_page_url} /></label>
      <label class="field"><span>RDIO Scanner server</span><input class="mono" type="url" bind:value={settings.rdio_server} /></label>
    </fieldset>
    <fieldset>
      <legend>airframes.io feed</legend>
      <p class="small">No account needed.</p>
      <label class="field"><span>Station ID</span>
        <input class="mono" bind:value={settings.airframes_station_id} maxlength="40" pattern="[A-Za-z0-9][A-Za-z0-9\-]*" placeholder="KE-KSEA-ACARS" />
        <span class="hint">Initials, nearest airport, ACARS. Empty sends nothing.</span>
      </label>
      <label class="field"><span>Feed address</span><input class="mono" bind:value={settings.airframes_feed} maxlength="260" placeholder="feed.acars.io:5550" /></label>
    </fieldset>
    {/if}
    {#if tab === 'settings'}
    <fieldset>
      <legend>Maps</legend>
      <label class="field"><span>Map tile URL</span><input class="mono" bind:value={settings.map_tile_url} /></label>
    </fieldset>
    {/if}
    <div class="buttons"><button class="main">{tab === 'uploads' ? 'Save uploads and feeds' : 'Save settings'}</button></div>
  </form>
  {#if tab === 'settings'}
    <form onsubmit={downloadBackup}>
      <fieldset>
        <legend>Backup</legend>
        <p class="small">The database and <span class="mono">secret.key</span>, which decrypts saved keys. Audio isn't included. Keep it private.</p>
        <label class="field"><span>Your password</span><input type="password" bind:value={backupPassword} required autocomplete="current-password" /></label>
        <div class="buttons form-buttons"><button disabled={backingUp}>{backingUp ? 'Preparing...' : 'Download backup'}</button></div>
      </fieldset>
    </form>
  {/if}
  {#if tab === 'uploads'}
  <form onsubmit={saveSystem}>
    <fieldset>
      <legend>Upload systems</legend>
      <p class="small">Targets choose a system and talkgroup. Saved keys are never shown again.</p>
      {#each SERVICES as service (service.id)}
        {@const mine = systems.filter((s) => s.service === service.id)}
        {#if mine.length}
          <h4 class="small" style="margin:.6rem 0 .2rem">{service.name}</h4>
          {#each mine as system (system.id)}
            <div class="small" style="margin:.3rem 0 .5rem">
              <strong>{system.name}</strong>, <span class="mono">{system.system_id}</span>{#if !system.key_set}, <span class="st-warn">no API key, so nothing is sent</span>{/if}
              <div class="buttons" style="margin:.2rem 0">
                {#if system.service === 'broadcastify'}<button type="button" onclick={() => testSystem(system)}>Check credentials</button>{/if}
                <button type="button" onclick={() => (systemForm = { ...blankSystem(system.service), id: system.id, name: system.name, system_id: system.system_id })}>Edit</button>
                <button type="button" onclick={() => removeSystem(system)}>Remove</button>
              </div>
              {#if systemReplies[system.id]}<Notice ondismiss={() => delete systemReplies[system.id]}>{systemReplies[system.id]}</Notice>{/if}
            </div>
          {/each}
        {/if}
      {/each}
      <label class="field"><span>Service</span>
        <select bind:value={systemForm.service} disabled={Boolean(systemForm.id)}>
          {#each SERVICES as option (option.id)}<option value={option.id}>{option.name}</option>{/each}
        </select>
      </label>
      <label class="field"><span>Name</span><input bind:value={systemForm.name} maxlength="120" required /></label>
      <label class="field"><span>{formService.idLabel}</span>
        {#if formService.numeric}<input type="number" inputmode="numeric" min="1" bind:value={systemForm.system_id} required />
        {:else}<input class="mono" bind:value={systemForm.system_id} maxlength="64" pattern="[A-Za-z0-9_.\-]+" required />{/if}
        {#if formService.idHint}<span class="hint">{formService.idHint}</span>{/if}</label>
      <label class="field"><span>API key{systemForm.id ? ' (leave blank to keep the saved key)' : ''}</span><input type="password" bind:value={systemForm.api_key} autocomplete="off" required={!systemForm.id} /></label>
      <div class="buttons form-buttons"><button>{systemForm.id ? 'Save system' : 'Add system'}</button>
        {#if systemForm.id}<button type="button" onclick={() => (systemForm = blankSystem(systemForm.service))}>Cancel</button>{/if}
      </div>
    </fieldset>
  </form>
  {/if}
{/if}

{#if tab === 'toneouts'}
  <p class="small">Names for pages heard on targets that decode tone-outs. Tones match within 1.5%.</p>
  <form onsubmit={createToneTable}>
    <fieldset>
      <legend>Tone tables</legend>
      <p class="small">Each table holds its own set of tone-outs, so a target can match pages by location.</p>
      <label class="field"><span>Table</span>
        <select value={toneTableId ?? ''} onchange={pickToneTable}>
          {#each toneTables as table (table.id)}<option value={table.id}>{table.name}{table.is_default ? ' (default)' : ''}</option>{/each}
        </select>
      </label>
      <label class="field"><span>New table name</span><input bind:value={newToneTableName} maxlength="120" required placeholder="Station 5" /></label>
      <div class="buttons form-buttons"><button>Add table</button></div>
    </fieldset>
  </form>
  {#if toneTable && !toneTable.is_default}
  <form onsubmit={renameToneTable}>
    <fieldset>
      <legend>{toneTable.name}</legend>
      <label class="field"><span>Rename to</span><input bind:value={toneTableName} maxlength="120" placeholder={toneTable.name} required /></label>
      <div class="buttons form-buttons">
        <button>Rename table</button>
        <button type="button" class="bad" onclick={() => removeToneTable()}>Delete table</button>
      </div>
    </fieldset>
  </form>
  {:else if toneTable}
  <p class="small dim">The default table can't be renamed or deleted.</p>
  {/if}
  <div class="box">
    {#each tableToneOuts as row (row.id)}
      <div class="call">
        <div><strong>{row.name}</strong> <span class="mono small">{row.a_hz}{row.b_hz ? ` / ${row.b_hz}` : ' (long tone)'} Hz</span></div>
        {#if row.notes}<div class="small dim">{row.notes}</div>{/if}
        <div class="buttons">
          <button type="button" onclick={() => (toneOutForm = { ...row, b_hz: row.b_hz ?? '' })}>Edit</button>
          <button type="button" class="bad" onclick={() => removeToneOut(row)}>Remove</button>
        </div>
      </div>
    {:else}
      <p class="small dim">None yet.</p>
    {/each}
  </div>
  <form onsubmit={saveToneOut}>
    <fieldset>
      <legend>{toneOutForm.id ? 'Edit tone-out' : `Add a tone-out to ${toneTable?.name ?? 'the default table'}`}</legend>
      {#if toneOutForm.id}
        <label class="field"><span>Table</span>
          <select bind:value={toneOutForm.table_id}>
            {#each toneTables as table (table.id)}<option value={table.id}>{table.name}{table.is_default ? ' (default)' : ''}</option>{/each}
          </select>
          <span class="hint">Changing this moves the tone-out to that table.</span>
        </label>
      {/if}
      <label class="field"><span>A tone (Hz)</span><input class="mono" type="number" inputmode="decimal" step="0.1" min="250" max="3200" bind:value={toneOutForm.a_hz} required /></label>
      <label class="field"><span>B tone (Hz)</span><input class="mono" type="number" inputmode="decimal" step="0.1" min="250" max="3200" bind:value={toneOutForm.b_hz} /><span class="hint">Empty for a single long tone.</span></label>
      <label class="field"><span>Notes</span><input bind:value={toneOutForm.notes} maxlength="300" /></label>
      <div class="buttons form-buttons"><button class="main">{toneOutForm.id ? 'Save tone-out' : 'Add tone-out'}</button>
        {#if toneOutForm.id}<button type="button" onclick={() => (toneOutForm = blankToneOut())}>Cancel</button>{/if}
      </div>
    </fieldset>
  </form>
  <form onsubmit={importToneOuts}>
    <fieldset>
      <legend>Import</legend>
      <p class="small">CSV: name, A tone, B tone, notes. Duplicates are skipped. Rows land in <strong>{toneTable?.name ?? 'the default table'}</strong>, the selected table above.</p>
      <textarea class="mono" rows="6" aria-label="Tone-outs CSV" bind:value={toneOutCsv} placeholder="Station 5,1006.9,1530.0,Engine 5 and Rescue 5"></textarea>
      <div class="buttons form-buttons"><button class="main" disabled={!toneOutCsv.trim()}>Import</button>
        <button type="button" onclick={exportToneOuts}>Export {toneTable?.name ?? 'table'}</button></div>
    </fieldset>
  </form>
{/if}

{#if tab === 'keepalive'}
  <p class="small">Broadcastify keeps a node active only while calls keep arriving. This sends a fake call from a target when its last Broadcastify upload — real or fake — is older than the interval. Fake calls don't appear under Recordings or the upload list.</p>
  <form onsubmit={saveKeepAlive}>
    <fieldset>
      <legend>{keepAliveForm.id ? 'Edit keep-alive' : 'Add a keep-alive'}</legend>
      <label class="field"><span>Target channel</span>
        <select bind:value={keepAliveForm.target_id} required>
          <option value="">Choose a target</option>
          {#each keepAliveData.targets as target (target.id)}
            <option value={target.id}>{target.name} — {formatMHz(target.frequency_hz)} (slot {target.broadcastify_slot})</option>
          {/each}
        </select>
        {#if !keepAliveData.targets.length}<span class="hint">Enable Broadcastify uploads on an audio target first.</span>{/if}
      </label>
      <div class="field"><span>After inactivity</span>
        <div style="display:flex; gap:.5rem; align-items:center">
          <input type="number" min="1" step="1" bind:value={keepAliveForm.interval_value} required style="width:8rem" />
          <select bind:value={keepAliveForm.interval_unit}>
            {#each KEEPALIVE_UNITS as [value, label] (value)}<option value={value}>{label}</option>{/each}
          </select>
        </div>
        <span class="hint">Minimum one minute. The timer resets after every upload to Broadcastify, real or fake.</span>
      </div>
      <label class="field"><span>MP3 file{keepAliveForm.id ? ' (leave blank to keep the current file)' : ''}</span>
        <input type="file" accept=".mp3,audio/mpeg" onchange={keepAliveFileChanged} />
        <span class="hint">{keepAliveFileNote || 'No file chosen'} — up to 900 KB</span>
      </label>
      <div class="field"><span>Status</span><label class="tick"><input type="checkbox" bind:checked={keepAliveForm.enabled} /> Enabled</label></div>
      <div class="buttons form-buttons"><button class="main" disabled={keepAliveBusy}>{keepAliveForm.id ? 'Save keep-alive' : 'Add keep-alive'}</button>
        {#if keepAliveForm.id}<button type="button" onclick={cancelKeepAlive}>Cancel</button>{/if}
      </div>
    </fieldset>
  </form>
  <h3>Schedules</h3>
  {#if !keepAliveData.schedules.length}
    <p class="small">No keep-alive schedules yet.</p>
  {/if}
  {#each keepAliveData.schedules as schedule (schedule.id)}
    <div class="small" style="margin:.5rem 0 .75rem">
      <strong>{schedule.target_name || `Target ${schedule.target_id}`}</strong>
      {#if schedule.target_frequency_hz != null}· {formatMHz(schedule.target_frequency_hz)}{/if}
      {#if schedule.target_slot != null}· slot {schedule.target_slot}{/if}
      · every {describeInterval(schedule.interval_seconds)}
      {#if !schedule.enabled}<span class="st-warn">· disabled</span>{/if}
      {#if !schedule.target_eligible}<span class="st-bad">· target isn't set to upload to Broadcastify</span>{/if}
      <div>Audio: {schedule.audio_name} ({formatDuration(schedule.audio_duration)}, {formatSize(schedule.audio_size)})</div>
      <div>Last Broadcastify upload:
        {#if schedule.last_upload}
          <strong>{schedule.last_upload.kind === 'fake' ? 'fake keep-alive' : 'genuine call'}</strong> at {formatTime(schedule.last_upload.at)}
        {:else}
          none yet
        {/if}
        {#if schedule.enabled && schedule.next_due_at} · next due {formatTime(schedule.next_due_at)}{/if}
      </div>
      {#if schedule.last_error}<div class="st-bad">Last error: {schedule.last_error}</div>{/if}
      <div class="buttons" style="margin:.25rem 0">
        <button type="button" onclick={() => editKeepAlive(schedule)}>Edit</button>
        <button type="button" disabled={keepAliveSending === schedule.id} onclick={() => sendKeepAlive(schedule)}>{keepAliveSending === schedule.id ? 'Sending...' : 'Send now'}</button>
        <button type="button" onclick={() => removeKeepAlive(schedule)}>Remove</button>
      </div>
    </div>
  {/each}
  <h3>Keep-alive log</h3>
  {#if keepAliveData.log.length}
    <table class="table">
      <thead><tr><th>When</th><th>Target</th><th>Trigger</th><th>Result</th><th>Detail</th></tr></thead>
      <tbody>
        {#each keepAliveData.log as event (event.id)}
          <tr>
            <td>{formatTime(event.at)}</td>
            <td>{event.target_name}</td>
            <td>{event.trigger === 'manual' ? 'Manual' : 'Scheduled'}</td>
            <td class={event.status === 'sent' ? 'st-ok' : 'st-bad'}>{event.status === 'sent' ? 'Sent' : 'Failed'}</td>
            <td>{event.detail || ''}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  {:else}
    <p class="small">No keep-alive calls fired yet.</p>
  {/if}
{/if}

{#if tab === 'warnings'}
  <p class="small dim">Muting hides a warning for you only.</p>
  <div class="box">
    {#each warnings.current as warning (warning.key)}
      <div class="call">
        <div><span class={warning.level === 'bad' ? 'st-bad' : 'st-warn'}>{warning.level === 'bad' ? 'Problem' : 'Warning'}</span>: <a href={warning.page}>{warning.text}</a></div>
        {#if warning.quiet}
          <div class="small dim">Not shown to anyone. {warning.quiet}</div>
        {:else if warning.muted}
          <div class="small dim">{muteText(warning.muted_until)}.</div>
          <div class="buttons" style="margin:.3rem 0 0"><button onclick={() => unmuteWarning(warning.key)}>Unmute</button></div>
        {:else}
          {#if warning.acknowledge}
            <div class="buttons" style="margin:.3rem 0 0"><button onclick={() => acknowledgeWarning(warning)}>Acknowledge</button></div>
            <p class="small dim">Clears it for everyone until something new fails.</p>
          {/if}
          <div class="pair" style="margin-top:.3rem">
            <select aria-label="Mute for how long" value={muteFor[warning.key] ?? '8'} onchange={(event) => (muteFor[warning.key] = event.target.value)}>
              {#each MUTE_CHOICES as [hours, label] (hours)}<option value={hours}>{label}</option>{/each}
            </select>
            <button onclick={() => muteWarning(warning)}>Mute</button>
          </div>
        {/if}
      </div>
    {:else}
      <p class="pad dim">Nothing needs attention.</p>
    {/each}
  </div>
  {#if warnings.cleared.length}
    <h2>Muted, but cleared for now</h2>
    <p class="small dim">Stopped for now. Mutes still apply.</p>
    <div class="box">
      {#each warnings.cleared as mute (mute.key)}
        <div class="call">
          <div>{mute.text}</div>
          <div class="small dim">{muteText(mute.muted_until)}.</div>
          <div class="buttons" style="margin:.3rem 0 0"><button onclick={() => unmuteWarning(mute.key)}>Unmute</button></div>
        </div>
      {/each}
    </div>
  {/if}
{/if}

{#if tab === 'email' && settings}
  <form onsubmit={saveEmail}>
    <fieldset>
      <legend>Alert emails</legend>
      <p class="small">Users choose their own alerts. Mail goes through this server.</p>
      <label class="tick"><input type="checkbox" checked={settings.email_alerts_enabled === 'true' || settings.email_alerts_enabled === true} onchange={(event) => (settings.email_alerts_enabled = event.target.checked)} /> Send alert emails</label>
      <label class="field"><span>Most emails per person per day</span>
        <input type="number" inputmode="numeric" min="1" max="1000" bind:value={settings.email_daily_cap} />
        <span class="hint">Per user. Confirmation emails don't count.</span>
      </label>
    </fieldset>
    <fieldset>
      <legend>Mail server (SMTP)</legend>
      <label class="field"><span>Server</span><input class="mono" bind:value={settings.smtp_host} maxlength="253" placeholder="smtp.example.com" autocomplete="off" /></label>
      <label class="field"><span>Encryption</span>
        <select bind:value={settings.smtp_security} onchange={() => (settings.smtp_port = SMTP_PORTS[settings.smtp_security])}>
          <option value="starttls">STARTTLS (port 587)</option>
          <option value="tls">TLS (port 465)</option>
          <option value="none">None (this machine)</option>
        </select>
      </label>
      <label class="field"><span>Port</span><input class="mono" type="number" inputmode="numeric" min="1" max="65535" bind:value={settings.smtp_port} /></label>
      <label class="field"><span>Username</span><input bind:value={settings.smtp_username} maxlength="254" autocomplete="off" /></label>
      <label class="field"><span>Password {settings.smtp_password_set ? '(saved)' : '(not set)'}</span>
        <input type="password" bind:value={smtpPassword} autocomplete="new-password" />
        <span class="hint">Empty keeps the saved one. Gmail and Outlook need an app password.</span>
      </label>
      <label class="field"><span>From</span>
        <input bind:value={settings.smtp_from} maxlength="254" placeholder="SentrySDR <alerts@example.com>" />
        <span class="hint">One the mail server may send as.</span>
      </label>
      <div class="buttons form-buttons">
        <button class="main">Save email settings</button>
        <button type="button" disabled={testing || !settings.smtp_host} onclick={testEmail}>{testing ? 'Sending...' : 'Send me a test email'}</button>
      </div>
      <p class="small dim form-buttons">Uses saved settings; goes to your address.</p>
    </fieldset>
  </form>
{/if}
