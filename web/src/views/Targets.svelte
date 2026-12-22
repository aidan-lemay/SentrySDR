<script>
  import { onMount } from 'svelte';
  let { user } = $props();
  const isAdmin = $derived(user.role === 'admin');
  import { ADSB_AGGREGATORS, AIS_SERVICES, api, CTCSS_TONES, DCS_CODES, feedLabel, formatMHz, MODULATIONS } from '../lib.js';
  import Notice from '../Notice.svelte';
  import { clearAfter } from '../notice.svelte.js';

  const blank = () => ({
    id: null, name: '', description: '', kind: 'audio', mhz: '', modulation: 'nfm', squelch: -40, volume_db: 0, tone_filter: 'medium', toneMode: 'off', toneCode: '', level_calls: true, decode_tone_outs: false, decode_mdc: false, decode_ge_star: false, ge_star_format: 'B', tone_table_id: '',
    clearcut_enabled: false, clearcut_system_ref: '', clearcut_id: '', rdio_enabled: false, rdio_system_ref: '', rdio_talkgroup: '',
    broadcastify_enabled: false, broadcastify_system_ref: '', broadcastify_slot: '',
    channels: [], newChannel: '', airframes_enabled: false, feeds: blankFeeds(),
  });
  function blankFeeds(saved = {}) {
    const udp = Object.fromEntries(AIS_SERVICES.map(([id]) => {
      const found = (saved.udp ?? []).find((d) => d.service === id);
      return [id, { on: Boolean(found), host: found?.host ?? '', port: found?.port ?? '' }];
    }));
    return {
      aggregators: [...(saved.aggregators ?? [])], beastOn: saved.beast_port != null, beastPort: saved.beast_port ?? 30005,
      community: Boolean(saved.community), udp,
    };
  }
  function feedsBody(kind, feeds) {
    if (kind === 'adsb') return { aggregators: feeds.aggregators, beast_port: feeds.beastOn ? Number(feeds.beastPort) : null };
    if (kind === 'ais') {
      return {
        community: feeds.community,
        udp: AIS_SERVICES.filter(([id]) => feeds.udp[id].on).map(([id]) => ({ service: id, host: feeds.udp[id].host.trim(), port: Number(feeds.udp[id].port) })),
      };
    }
    return null;
  }
  function feedSummary(target) {
    const f = target.feeds ?? {};
    return [...(f.aggregators ?? []), ...(f.udp ?? []).map((d) => d.service), ...(f.community ? ['community'] : [])].map(feedLabel)
      .concat(f.beast_port ? [`local port ${f.beast_port}`] : []);
  }
  // The usual channels. North America's fifth, 129.125, doesn't fit on the same stick.
  const PRESETS = {
    na: ['North America', [130.025, 130.45, 131.125, 131.55]],
    eu: ['Europe', [131.525, 131.725, 131.825]],
  };
  const MAX_SPAN_MHZ = 2;
  const GE_STAR_FORMATS = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H', 'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P'];
  const MODE_NAMES = { nfm: 'NFM (12.5 kHz)', fm: 'FM (25 kHz)', adsb: 'ADS-B', uat: 'UAT (978)', ais: 'AIS', acars: 'ACARS', rtltcp: 'rtl_tcp', tuner: 'Tuner' };
  // These frequencies are the standard ones each decoder listens on. ADS-B picks its own band.
  const ADSB_BANDS = { adsb: 1090, uat: 978 };
  const FIXED = { ais: { modulation: 'ais', mhz: 162 } };

  let targets = $state([]);
  let systems = $state([]);
  let toneTables = $state([]);
  // Tone squelch is stored as off, detect, ctcss:179.9 or dcs:023 (dcs:023N to require a polarity).
  const toneRule = (f) => (f.toneMode === 'ctcss' || f.toneMode === 'dcs') && f.toneCode ? `${f.toneMode}:${f.toneCode}` : f.toneMode === 'detect' ? 'detect' : 'off';
  function toneForm(rule) {
    const [mode, code] = (rule || 'off').split(':');
    return { toneMode: mode, toneCode: code ?? '' };
  }
  // Each service's systems are added by an administrator. A target picks one, and its slot or talkgroup there.
  const UPLOADS = [
    { service: 'broadcastify', name: 'Broadcastify', long: 'Broadcastify Calls', enabled: 'broadcastify_enabled', ref: 'broadcastify_system_ref', tg: 'broadcastify_slot',
      idWord: 'node', tgLabel: 'Frequency slot', tgHint: "From Broadcastify's Node Frequencies list." },
    { service: 'clearcut', name: 'ClearCut', long: 'ClearCut', enabled: 'clearcut_enabled', ref: 'clearcut_system_ref', tg: 'clearcut_id',
      idWord: 'system', tgLabel: 'Talkgroup (TGID)', tgHint: '' },
    { service: 'rdio', name: 'RDIO', long: 'RDIO Scanner', enabled: 'rdio_enabled', ref: 'rdio_system_ref', tg: 'rdio_talkgroup',
      idWord: 'system', tgLabel: 'Talkgroup (TGID)', tgHint: '' },
  ];
  let form = $state(blank());
  let error = $state('');
  let message = $state('');
  clearAfter(() => message, () => (message = ''));

  async function refresh() {
    try {
      [targets, systems, toneTables] = await Promise.all([api('targets'), api('upload-systems').catch(() => []), api('tone-tables').catch(() => [])]);
    } catch (failure) {
      error = failure.message;
    }
  }

  onMount(refresh);

  const optionalInt = (value) => (value === '' || value === null ? null : Number(value));
  const optionalNumber = (value) => (value === '' || value === null || value === undefined ? null : Number(value));

  // --- ACARS channels
  let channelProblem = $state('');
  const sortedChannels = $derived([...form.channels].map(Number).sort((a, b) => a - b));
  const span = $derived(sortedChannels.length ? sortedChannels.at(-1) - sortedChannels[0] : 0);

  function addChannel() {
    const mhz = Number(form.newChannel);
    channelProblem = '';
    if (form.newChannel === '' || Number.isNaN(mhz)) channelProblem = 'Enter a frequency in MHz.';
    else if (mhz < 118 || mhz > 137) channelProblem = 'ACARS channels are between 118 and 137 MHz.';
    else if (form.channels.some((c) => Math.abs(c - mhz) < 0.0005)) channelProblem = 'That channel is already in the list.';
    else if (form.channels.length >= 8) channelProblem = 'One target can have at most 8 channels.';
    if (channelProblem) return false;
    form.channels.push(mhz);
    form.newChannel = '';
    return true;
  }

  function addOnEnter(event) {
    if (event.key !== 'Enter') return;
    event.preventDefault();  // Enter here adds the channel instead of saving
    addChannel();
  }

  const usePreset = (key) => { form.channels = [...PRESETS[key][1]]; channelProblem = ''; };

  async function save(event) {
    event.preventDefault();
    error = '';
    message = '';
    const fixed = FIXED[form.kind];
    if (form.kind === 'acars') {
      if (form.newChannel !== '' && !addChannel()) return;
      if (!form.channels.length) {
        channelProblem = 'Add at least one channel, or choose a preset.';
        return;
      }
    }
    const channelsHz = form.kind === 'acars' ? sortedChannels.map((mhz) => Math.round(mhz * 1e6)) : [];
    const audio = form.kind === 'audio';
    const body = {
      name: form.name, description: (form.description ?? '').trim(), kind: form.kind,
      frequency_hz: form.kind === 'acars' ? channelsHz[0]
        : form.kind === 'adsb' ? Math.round((ADSB_BANDS[form.modulation] ?? 1090) * 1e6)
        : Math.round(Number(fixed ? fixed.mhz : form.mhz) * 1e6),
      modulation: form.kind === 'acars' ? 'acars' : ['rtltcp', 'tuner'].includes(form.kind) ? form.kind
        : form.kind === 'adsb' ? (ADSB_BANDS[form.modulation] ? form.modulation : 'adsb')
        : fixed ? fixed.modulation : form.modulation,
      acars_channels: channelsHz, airframes_enabled: form.kind === 'acars' && form.airframes_enabled,
      feeds: feedsBody(form.kind, form.feeds),
      squelch: optionalNumber(form.squelch), volume_db: Number(form.volume_db || 0), tone_filter: form.tone_filter || 'off', tone_squelch: toneRule(form), level_calls: form.kind === 'audio' && Boolean(form.level_calls), decode_tone_outs: form.kind === 'audio' && Boolean(form.decode_tone_outs),
      decode_mdc: audio && ['nfm', 'fm'].includes(form.modulation) && Boolean(form.decode_mdc),
      decode_ge_star: audio && ['nfm', 'fm'].includes(form.modulation) && Boolean(form.decode_ge_star),
      ge_star_format: form.ge_star_format || 'B',
      clearcut_enabled: audio && Boolean(form.clearcut_enabled), clearcut_system_ref: optionalInt(form.clearcut_system_ref), clearcut_id: optionalInt(form.clearcut_id),
      ...(audio && form.decode_tone_outs ? { tone_table_id: form.tone_table_id === '' ? null : Number(form.tone_table_id) } : {}),
      rdio_enabled: audio && Boolean(form.rdio_enabled), rdio_system_ref: optionalInt(form.rdio_system_ref), rdio_talkgroup: optionalInt(form.rdio_talkgroup),
      broadcastify_enabled: audio && Boolean(form.broadcastify_enabled), broadcastify_system_ref: optionalInt(form.broadcastify_system_ref), broadcastify_slot: optionalInt(form.broadcastify_slot),
    };
    try {
      const saved = form.id ? await api(`targets/${form.id}`, { method: 'PUT', body }) : await api('targets', { method: 'POST', body });
      message = saved.profiles_cleared
        ? `Target saved. Its frequency or mode changed, so ${saved.profiles_cleared} saved SDR profile(s) were removed. Measure again on the Sources page.`
        : saved.warning ?? 'Target saved.';
      form = blank();
      await refresh();
    } catch (failure) {
      error = failure.message;
    }
  }

  function edit(target) {
    form = {
      ...blank(), ...target, mhz: target.frequency_hz / 1e6,
      clearcut_enabled: Boolean(target.clearcut_enabled), clearcut_system_ref: target.clearcut_system_ref ?? '', clearcut_id: target.clearcut_id ?? '',
      rdio_enabled: Boolean(target.rdio_enabled), rdio_system_ref: target.rdio_system_ref ?? '', rdio_talkgroup: target.rdio_talkgroup ?? '', volume_db: target.volume_db ?? 0, tone_filter: target.tone_filter ?? 'off', ...toneForm(target.tone_squelch), level_calls: Boolean(target.level_calls), decode_tone_outs: Boolean(target.decode_tone_outs), decode_mdc: Boolean(target.decode_mdc), decode_ge_star: Boolean(target.decode_ge_star), ge_star_format: target.ge_star_format || 'B', tone_table_id: target.tone_table_id ?? '',
      broadcastify_enabled: Boolean(target.broadcastify_enabled), broadcastify_system_ref: target.broadcastify_system_ref ?? '', broadcastify_slot: target.broadcastify_slot ?? '',
      channels: (target.acars_channels ?? []).map((hz) => +(hz / 1e6).toFixed(4)), newChannel: '', airframes_enabled: Boolean(target.airframes_enabled),
      feeds: blankFeeds(target.feeds ?? {}),
    };
    channelProblem = '';
    document.getElementById('target-form')?.scrollIntoView();
  }

  async function remove(target) {
    if (!confirm(`Delete target ${target.name}? Any recorders using it are removed too. Its recordings are kept.`)) return;
    error = '';
    try {
      await api(`targets/${target.id}`, { method: 'DELETE' });
      await refresh();
    } catch (failure) {
      error = failure.message;
    }
  }
</script>

<h1>Targets</h1>
{#if error}<div class="err" role="alert">{error}</div>{/if}
{#if message}<Notice ondismiss={() => (message = '')}>{message}</Notice>{/if}

<div class="box">
  <table class="table">
    <thead><tr><th>Name</th><th>Frequency</th><th>Mode</th><th>Squelch</th><th>Sends to</th><th>Actions</th></tr></thead>
    <tbody>
      {#each targets as target (target.id)}
        <tr>
          <td class="title-cell">
            {target.name}
            {#if target.description}<div class="small dim" style="font-weight:normal">{target.description}</div>{/if}
          </td>
          <td data-label="Frequency"><span class="mono">{target.kind === 'acars' ? (target.acars_channels ?? []).map((hz) => +(hz / 1e6).toFixed(4)).join(', ') + ' MHz' : formatMHz(target.frequency_hz)}</span></td>
          <td data-label="Mode"><span>{MODE_NAMES[target.modulation] ?? target.modulation.toUpperCase()}</span></td>
          {#if target.kind === 'audio'}<td data-label="Squelch"><span class="mono">{target.squelch == null ? 'Off' : `${target.squelch} dB`}</span></td>{:else}<td class="wide-only"></td>{/if}
          <td data-label="Sends to"><span>{[target.clearcut_enabled && 'ClearCut', target.rdio_enabled && 'RDIO', target.broadcastify_enabled && 'Broadcastify', target.airframes_enabled && 'airframes.io', ...feedSummary(target)].filter(Boolean).join(', ') || 'None'}</span></td>
          <td>
            {#if target.kind !== 'rtltcp' || isAdmin}
              <div class="buttons" style="margin:0">
                <button onclick={() => edit(target)}>Edit</button>
                <button class="bad" onclick={() => remove(target)}>Delete</button>
              </div>
            {:else}
              <span class="small dim">Administrators only</span>
            {/if}
          </td>
        </tr>
      {:else}
        <tr><td class="empty" colspan="6">No targets yet. Add one below.</td></tr>
      {/each}
    </tbody>
  </table>
</div>

<form id="target-form" onsubmit={save}>
  <fieldset>
    <legend>{form.id ? 'Edit target' : 'Add a target'}</legend>
    <label class="field"><span>Name / alpha tag</span><input bind:value={form.name} required maxlength="120" /></label>
    <label class="field"><span>Description</span>
      <input bind:value={form.description} maxlength="500" placeholder="Optional" />
      <span class="hint">Such as "Fire dispatch, county-wide".</span>
    </label>
    <label class="field"><span>Type</span>
      <select bind:value={form.kind} onchange={(event) => { if (event.target.value === 'audio' && ADSB_BANDS[form.modulation]) form.modulation = 'nfm'; }}>
        <option value="audio">Voice calls</option>
        <option value="adsb">ADS-B aircraft (1090 or 978 MHz)</option>
        <option value="ais">AIS ships (162 MHz)</option>
        <option value="acars">ACARS aircraft messages</option>
        <option value="tuner">Tuner: tune around from the web, like GQRX</option>
        {#if isAdmin || form.kind === 'rtltcp'}<option value="rtltcp">rtl_tcp: raw samples for GQRX or SDR++</option>{/if}
      </select>
    </label>
    {#if form.kind === 'adsb'}
      <label class="field"><span>Band</span>
        <select value={ADSB_BANDS[form.modulation] ? form.modulation : 'adsb'}
                onchange={(event) => { form.modulation = event.target.value; form.mhz = ADSB_BANDS[event.target.value]; }}>
          <option value="adsb">1090 MHz (readsb)</option>
          <option value="uat">978 MHz UAT (dump978)</option>
        </select>
        <span class="hint">978 needs its own SDR. Next to a 1090 receiver on the same machine the two merge onto one map; alone, a 978 receiver runs its own readsb.</span>
      </label>
    {/if}
    {#if form.kind === 'acars'}
      <div class="field top"><span>Channels (MHz)</span>
        <div>
          <div class="buttons" style="margin-top:0">
            {#each Object.entries(PRESETS) as [key, [label]] (key)}<button type="button" onclick={() => usePreset(key)}>{label}</button>{/each}
          </div>
          <table class="ranges">
            <tbody>
              {#each form.channels as channel, index (index)}
                <tr>
                  <td><input class="mono" type="number" inputmode="decimal" step="0.001" min="118" max="137" aria-label={`Channel ${index + 1}`} bind:value={form.channels[index]} required /></td>
                  <td><button type="button" aria-label={`Remove channel ${index + 1}`} onclick={() => form.channels.splice(index, 1)}>Remove</button></td>
                </tr>
              {/each}
              <tr class:adding={form.channels.length > 0}>
                <td><input id="new-channel" class="mono" type="number" inputmode="decimal" step="0.001" min="118" max="137" aria-label="New channel" placeholder="131.550" bind:value={form.newChannel} onkeydown={addOnEnter} /></td>
                <td><button type="button" onclick={addChannel}>+ Add</button></td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
      {#if channelProblem}<p class="small st-bad form-buttons" role="alert">{channelProblem}</p>{/if}
      {#if span > MAX_SPAN_MHZ}
        <p class="small st-bad form-buttons" role="alert">These span {span.toFixed(3)} MHz; one stick covers {MAX_SPAN_MHZ} MHz.</p>
      {:else}
        <p class="small dim form-buttons">All channels must fit within {MAX_SPAN_MHZ} MHz{sortedChannels.length > 1 ? ` (now ${span.toFixed(3)} MHz)` : ''}.</p>
      {/if}
    {/if}
    {#if form.kind === 'rtltcp'}
      <label class="field"><span>Starting frequency (MHz)</span>
        <input class="mono" type="number" inputmode="decimal" step="0.0001" min="0.5" max="2200" bind:value={form.mhz} required />
        <span class="hint">Nothing is recorded while an SDR serves rtl_tcp.</span>
      </label>
      <p class="small dim form-buttons">rtl_tcp has no password: anyone who can reach its port controls the stick.</p>
    {/if}
    {#if form.kind === 'tuner'}
      <label class="field"><span>Starting center frequency (MHz)</span>
        <input class="mono" type="number" inputmode="decimal" step="0.0001" min="0.5" max="2200" bind:value={form.mhz} required />
        <span class="hint">Where the tuner starts.</span>
      </label>
      <p class="small dim form-buttons">Nothing is recorded while an SDR is a tuner.</p>
    {/if}
    {#if form.kind === 'audio'}
      <label class="field"><span>Frequency (MHz)</span><input class="mono" type="number" inputmode="decimal" step="0.0001" min="0.5" max="2200" bind:value={form.mhz} required /></label>
      <label class="field"><span>Modulation</span>
        <select bind:value={form.modulation}>
          {#each MODULATIONS as option (option.value)}<option value={option.value}>{option.label}</option>{/each}
        </select>
        {#if ['nfm', 'fm'].includes(form.modulation)}<span class="hint">RadioReference's FMN is narrowband, FM is wideband.</span>{/if}
      </label>
      <label class="field"><span>Squelch (dB)</span>
        <input class="mono" type="number" min="-130" max="0" step="0.1" placeholder="Off" bind:value={form.squelch} />
        <span class="hint">Same scale as the tuner's meter. An SDR's saved profile overrides it. Empty records all the time.</span>
      </label>
      {#if ['nfm', 'fm'].includes(form.modulation)}
        <label class="field"><span>Tone squelch</span>
          <select bind:value={form.toneMode} onchange={() => (form.toneCode = '')}>
            <option value="off">Off</option>
            <option value="detect">Detect only: tag each call</option>
            <option value="ctcss">CTCSS tone</option>
            <option value="dcs">DCS code</option>
          </select>
          <span class="hint">Records only while this tone or code is there, like a scanner. Calls are tagged with what was heard. Live audio isn't gated.</span>
        </label>
        {#if form.toneMode === 'ctcss'}
          <label class="field"><span>Tone (Hz)</span>
            <select bind:value={form.toneCode} required>
              <option value="">Choose a tone</option>
              {#each CTCSS_TONES as tone (tone)}<option value={tone}>{tone}</option>{/each}
            </select>
          </label>
        {:else if form.toneMode === 'dcs'}
          <label class="field"><span>Code</span>
            <select bind:value={form.toneCode} required>
              <option value="">Choose a code</option>
              {#each DCS_CODES as code (code)}<option value={code}>{code}</option>{/each}
            </select>
            <span class="hint">Either polarity matches.</span>
          </label>
        {/if}
      {/if}
      {#if ['nfm', 'fm'].includes(form.modulation)}
        <label class="field"><span>Filter mode</span>
          <select bind:value={form.tone_filter}>
            <option value="off">Off</option>
            <option value="low">Low (250 Hz)</option>
            <option value="medium">Medium (300 Hz)</option>
            <option value="high">High (300 Hz, steep)</option>
          </select>
          <span class="hint">Removes the CTCSS hum. Medium can leave a trace of tones above 240 Hz; Off keeps DCS.</span>
        </label>
      {/if}
      <label class="field"><span>Volume (dB)</span>
        <input class="mono" type="number" inputmode="decimal" min="-20" max="30" step="1" bind:value={form.volume_db} />
        <span class="hint">Too much boost clips loud voices.</span>
      </label>
      <div class="field"><span>Call levels</span>
        <label class="tick"><input type="checkbox" bind:checked={form.level_calls} /> Even out each call's level</label>
        <span class="hint">Recordings and uploads only.</span>
      </div>
      {#if ['nfm', 'fm', 'am'].includes(form.modulation)}
        <div class="field"><span>Tone-outs</span>
          <label class="tick"><input type="checkbox" bind:checked={form.decode_tone_outs} /> Decode QC2 and long-tone pages</label>
          <span class="hint">Matches heard pages to the agencies and tone pairs in the chosen tone table.</span>
        </div>
        {#if form.decode_tone_outs}
          <label class="field"><span>Tone table</span>
            <select bind:value={form.tone_table_id}>
              <option value="">Default</option>
              {#each toneTables.filter((table) => !table.is_default) as table (table.id)}<option value={table.id}>{table.name}</option>{/each}
            </select>
            {#if !toneTables.length}<span class="hint">Named from Admin &gt; Tone-outs.</span>{/if}
          </label>
        {/if}
      {/if}
      {#if ['nfm', 'fm'].includes(form.modulation)}
        <div class="field"><span>Unit IDs</span>
          <div class="flags">
            <label class="tick"><input type="checkbox" bind:checked={form.decode_mdc} /> MDC1200</label>
            <label class="tick"><input type="checkbox" bind:checked={form.decode_ge_star} /> GE-Star</label>
          </div>
          <span class="hint">Decode analog ANI/unit ID bursts at the start and end of calls. Enable only the formats this channel uses.</span>
        </div>
        {#if form.decode_ge_star}
          <label class="field"><span>GE-Star format</span>
            <select bind:value={form.ge_star_format}>
              {#each GE_STAR_FORMATS as letter (letter)}<option value={letter}>{letter}</option>{/each}
            </select>
            <span class="hint">Format B is the industry standard. Choose the system's format if it uses another.</span>
          </label>
        {/if}
      {/if}
    {/if}
  </fieldset>
  {#if form.kind === 'adsb'}
  <fieldset>
    <legend>Sharing</legend>
      <div class="field top"><span>Aggregators</span>
        <div class="flags">
          {#each ADSB_AGGREGATORS as [id, label] (id)}<label class="tick"><input type="checkbox" value={id} bind:group={form.feeds.aggregators} /> {label}</label>{/each}
        </div>
      </div>
      <p class="small dim form-buttons">readsb connects out; nothing is opened to the network.{#if form.modulation === 'uat'} A 978 receiver alone feeds these itself; merged into a 1090 receiver on the same machine, the 1090 target's feeds carry its data instead.{/if}</p>
      <div class="field"><span>FlightRadar24, FlightAware</span><label class="tick"><input type="checkbox" bind:checked={form.feeds.beastOn} /> Offer data to fr24feed or piaware</label></div>
      {#if form.feeds.beastOn}
        <label class="field"><span>Local port</span>
          <input class="mono" type="number" inputmode="numeric" min="1025" max="65535" bind:value={form.feeds.beastPort} required />
          <span class="hint">On 127.0.0.1 of the SDR's machine, for fr24feed or piaware.</span>
        </label>
      {/if}
  </fieldset>
  {/if}
  {#if form.kind === 'ais'}
  <fieldset>
    <legend>Sharing</legend>
      <div class="field"><span>aiscatcher.org</span><label class="tick"><input type="checkbox" bind:checked={form.feeds.community} /> Share with the aiscatcher.org community feed</label></div>
      {#each AIS_SERVICES as [id, label] (id)}
        <div class="field"><span>{label}</span><label class="tick"><input type="checkbox" bind:checked={form.feeds.udp[id].on} /> Send to {label}</label></div>
        {#if form.feeds.udp[id].on}
          <div class="field"><span>{label} address</span>
            <div class="pair">
              <input class="mono" aria-label={`${label} host`} placeholder="Host or IP" bind:value={form.feeds.udp[id].host} required maxlength="253" />
              <input class="mono" type="number" inputmode="numeric" min="1" max="65535" aria-label={`${label} port`} placeholder="Port" bind:value={form.feeds.udp[id].port} required style="max-width:7rem" />
            </div>
            <span class="hint">The UDP address {label} gives you when you register a station.</span>
          </div>
        {/if}
      {/each}
  </fieldset>
  {/if}
  {#if form.kind === 'acars'}
  <fieldset>
    <legend>Sharing</legend>
      <div class="field"><span>airframes.io</span><label class="tick"><input type="checkbox" bind:checked={form.airframes_enabled} /> Feed messages to airframes.io</label></div>
      {#if form.airframes_enabled}<p class="small dim form-buttons">Needs a station ID under Admin &gt; Uploads and feeds.</p>{/if}
  </fieldset>
  {/if}
  {#if form.kind === 'audio'}
  <fieldset>
    <legend>Uploads</legend>
      {#each UPLOADS as upload (upload.service)}
        {@const choices = systems.filter((system) => system.service === upload.service)}
        <div class="field"><span>{upload.name}</span><label class="tick"><input type="checkbox" bind:checked={form[upload.enabled]} /> Upload calls to {upload.long}</label></div>
        {#if form[upload.enabled]}
          <label class="field"><span>{upload.name} system</span>
            <select bind:value={form[upload.ref]} required>
              <option value="">Choose a system</option>
              {#each choices as system (system.id)}<option value={system.id}>{system.name} ({upload.idWord} {system.system_id})</option>{/each}
            </select>
            {#if !choices.length}<span class="hint">Add one under Admin &gt; Uploads and feeds.</span>{/if}
          </label>
          <label class="field"><span>{upload.tgLabel}</span>
            <input type="number" inputmode="numeric" min={upload.service === 'broadcastify' ? 1 : 0} bind:value={form[upload.tg]} required />
            {#if upload.tgHint}<span class="hint">{upload.tgHint}</span>{/if}
          </label>
        {/if}
      {/each}
  </fieldset>
  {/if}
    <div class="buttons form-buttons">
      <button class="main">Save</button>
      {#if form.id}<button type="button" onclick={() => (form = blank())}>Cancel</button>{/if}
    </div>
</form>
