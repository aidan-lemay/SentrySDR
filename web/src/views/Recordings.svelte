<script>
  import { onMount, untrack } from 'svelte';
  import NowPlaying from '../NowPlaying.svelte';
  import { CallPlayer } from '../player.svelte.js';
  import { api, formatMHz, formatTime, formatDuration, formatSize } from '../lib.js';
  import Pager from '../Pager.svelte';

  let { user, route } = $props();
  const PAGE = 25;
  const can = (permission) => user.permissions.includes(permission);

  let items = $state([]);
  let total = $state(0);
  let offset = $state(0);
  let search = $state('');
  let start = $state('');
  let end = $state('');
  let protectedOnly = $state(false);
  let importantOnly = $state(false);
  let dataFilter = $state('voice');  // voice by default; all or data on request
  let order = $state('desc');
  let error = $state('');
  let loaded = $state(false);
  let transcribing = $state({});
  const player = new CallPlayer();
  let requested = $state({});

  const sourceFilter = $derived(new URLSearchParams(route.split('?')[1] ?? '').get('source_id'));
  const callFilter = $derived(new URLSearchParams(route.split('?')[1] ?? '').get('call'));  // from an alert email
  const toneFilter = $derived(new URLSearchParams(route.split('?')[1] ?? '').get('tone'));  // from a chip on a call
  const toneOutFilter = $derived(new URLSearchParams(route.split('?')[1] ?? '').get('tone_out'));  // from a named tone-out chip
  const targetFilter = $derived(new URLSearchParams(route.split('?')[1] ?? '').get('target_id'));  // from a channel's name on a call

  // The filters last searched with. Polling uses these, not what's half typed in the form.
  const DEFAULTS = { search: '', start: '', end: '', protectedOnly: false, importantOnly: false, data: 'voice', order: 'desc' };
  let applied = $state({ ...DEFAULTS });
  // Anything typed, ticked or linked that isn't the default view: Clear then shows.
  const filtered = $derived(!!(sourceFilter || callFilter || toneFilter || toneOutFilter || targetFilter || search || start || end || protectedOnly || importantOnly || dataFilter !== 'voice' || order !== 'desc'));
  let generation = 0;
  let loadFailed = $state(false);

  async function load() {
    const params = new URLSearchParams({ limit: PAGE, offset });
    if (applied.search) params.set('search', applied.search);
    if (sourceFilter) params.set('source_id', sourceFilter);
    if (targetFilter) params.set('target_id', targetFilter);
    if (callFilter) params.set('call', callFilter);
    if (toneFilter) params.set('tone', toneFilter);
    if (toneOutFilter) params.set('tone_out', toneOutFilter);
    if (applied.start) params.set('start', new Date(applied.start).getTime() / 1000);
    if (applied.end) params.set('end', new Date(applied.end).getTime() / 1000);
    if (applied.protectedOnly) params.set('protected', 'true');
    if (applied.importantOnly) params.set('important', 'true');
    if (applied.data === 'data') params.set('data_only', 'true');
    if (applied.data === 'voice') params.set('data_only', 'false');
    if (applied.order !== 'desc') params.set('order', applied.order);
    const mine = ++generation;
    try {
      const reply = await api(`recordings?${params}`);
      if (mine !== generation) return;  // a newer search or page has been asked for
      items = reply.items;
      total = reply.total;
      player.offer(reply.items);
      if (loadFailed) error = '';  // a failed action's error stays until the next action
      loadFailed = false;
    } catch (failure) {
      if (mine !== generation) return;
      error = failure.message;
      loadFailed = true;
    } finally {
      loaded = true;
    }
  }

  // Reload when the route's source changes, but not on each filter keystroke.
  $effect(() => {
    sourceFilter;
    callFilter;
    toneFilter;
    toneOutFilter;
    targetFilter;
    untrack(() => {
      offset = 0;
      load();
    });
  });

  function applyFilters(event) {
    event.preventDefault();
    applied = { search, start, end, protectedOnly, importantOnly, data: dataFilter, order };
    offset = 0;
    load();
  }

  function clearFilters() {
    ({ search, start, end, protectedOnly, importantOnly, order } = DEFAULTS);
    dataFilter = DEFAULTS.data;
    applied = { ...DEFAULTS };
    offset = 0;
    if (sourceFilter || callFilter || toneFilter || toneOutFilter || targetFilter) location.hash = '#/recordings';  // the route change reloads
    else load();
  }

  // New calls, upload results and transcripts show up without reloading. Only the
  // first page follows along, so an older page doesn't shift while you listen.
  let polling = false;
  async function poll() {
    if (polling || offset !== 0 || applied.order !== 'desc' || document.hidden) return;
    polling = true;
    try {
      await load();
    } finally {
      polling = false;
    }
  }

  onMount(() => {
    const timer = setInterval(poll, 5000);
    return () => {
      clearInterval(timer);
      player.stop();  // leaving the page stops autoplay
    };
  });

  function toggleAutoplay() {
    player.toggle();
    if (player.on && applied.order !== 'desc') {  // new calls arrive on the first page, newest first
      order = 'desc';
      applied = { ...applied, order };
      offset = 0;
      load();
    } else if (player.on && offset !== 0) page(-offset);
  }

  function page(delta, top = false) {
    offset = Math.max(0, offset + delta);
    load();
    if (!top) scrollTo(0, 0);
  }

  async function setProtected(call, value) {
    error = '';
    try {
      await api(`recordings/${call.id}/protect`, { method: 'POST', body: { protected: value } });
      call.protected = value;
    } catch (failure) {
      error = failure.message;
    }
  }

  async function setImportant(call, value) {
    error = '';
    try {
      const reply = await api(`recordings/${call.id}/important`, { method: 'POST', body: { important: value } });
      call.important = reply.important;
      call.protected = reply.protected;
      call.important_by = value ? user.email : null;
    } catch (failure) {
      error = failure.message;
    }
  }

  async function remove(call) {
    if (!confirm(`Permanently delete this recording of ${call.target_name}?`)) return;
    error = '';
    try {
      await api(`recordings/${call.id}`, { method: 'DELETE' });
      await load();
    } catch (failure) {
      error = failure.message;
    }
  }

  const uploadedToClearcut = (call) => call.clearcut_system && call.uploads.some((u) => u.destination === 'clearcut' && u.status === 'done');

  async function requestTranscript(call) {
    transcribing[call.id] = true;
    error = '';
    try {
      const reply = await api(`recordings/${call.id}/transcribe`, { method: 'POST' });
      call.transcript = reply.transcript;
      if (!reply.transcript) requested[call.id] = true;
    } catch (failure) {
      error = failure.message;
    } finally {
      delete transcribing[call.id];
    }
  }

  const UPLOAD_LABEL = { clearcut: 'ClearCut', rdio: 'RDIO', broadcastify: 'Broadcastify' };
  const uploadClass = (status) => ({ done: 'st-ok', failed: 'st-bad' }[status] ?? 'st-warn');

</script>

<h1>Recordings</h1>
<p class="small">
  {total} call{total === 1 ? '' : 's'}{#if callFilter}, the one from your alert email. <a href="#/recordings">Show all</a>{:else if toneFilter}, with tone <span class="mono">{toneFilter}</span>. <a href="#/recordings">Show all</a>{:else if toneOutFilter}, with a matching tone-out. <a href="#/recordings">Show all</a>{:else if targetFilter}, on one channel. <a href="#/recordings">Show all</a>{:else if sourceFilter}, from one source. <a href="#/recordings">Show all</a>{/if}
  {#if user.clearcut_page_url}{' | '}<a href={user.clearcut_page_url} target="_blank" rel="noopener noreferrer">Open ClearCut</a>{/if}
</p>

{#if error}<div class="err" role="alert">{error}</div>{/if}

<form onsubmit={applyFilters}>
  <div class="search">
    <div class="pair">
      <input type="search" bind:value={search} aria-label="Search recordings" placeholder="Target, source, unit or transcript" />
      <button class="main">Search</button>
      {#if filtered}<button type="button" onclick={clearFilters}>Clear</button>{/if}
    </div>
    <label class="tick small"><input type="checkbox" checked={player.on} onchange={toggleAutoplay} /> Autoplay new calls as they finish, matching this search</label>
    <label class="field"><span>Order</span>
      <select bind:value={order} onchange={applyFilters} disabled={player.on} title={player.on ? 'Autoplay shows the newest first' : null}>
        <option value="desc">Newest first</option>
        <option value="asc">Oldest first</option>
      </select>
    </label>
    <label class="field"><span>Calls</span>
      <select bind:value={dataFilter} onchange={applyFilters}>
        <option value="all">All calls</option>
        <option value="data">Data only</option>
        <option value="voice">Voice only</option>
      </select>
    </label>
    <details>
      <summary class="small">Date and other filters</summary>
      <label class="field"><span>From</span><input type="datetime-local" bind:value={start} /></label>
      <label class="field"><span>To</span><input type="datetime-local" bind:value={end} /></label>
      <div class="field"><span>Protected</span><label class="tick"><input type="checkbox" bind:checked={protectedOnly} /> Protected calls only</label></div>
      <div class="field"><span>Important</span><label class="tick"><input type="checkbox" bind:checked={importantOnly} /> Important only: your keywords, or marked by hand</label></div>
      <div class="buttons form-buttons"><button class="main">Apply filters</button></div>
    </details>
  </div>
</form>

<Pager {offset} {total} size={PAGE} order={applied.order} onpage={(delta) => page(delta, true)} />

<NowPlaying {player} />

<div class="box">
  {#each items as call (call.id)}
    <div class="call" class:important={call.important || call.matches.length}>
      <div>{#if call.target_id}<a class="filter-link" href={`#/recordings?target_id=${call.target_id}`}><strong>{call.target_name || 'Unknown target'}</strong></a>{:else}<strong>{call.target_name || 'Unknown target'}</strong>{/if} <span class="mono small nowrap">{formatMHz(call.frequency_hz)}</span></div>
      <div class="small">{formatTime(call.started_at)}, {formatDuration(call.duration)}, {formatSize(call.size_bytes)}</div>
      {#if call.data_only && call.data_note}
        <div class="small data-note"><strong>Data:</strong> {call.data_note}</div>
      {/if}
      <div class="small dim">
        {call.source_name} on {call.node_name}{#if call.unit_id || call.unit_ids?.length || call.tone || call.tone_outs?.length}{' · '}{/if}
        {#if call.unit_ids?.length}
          {#each call.unit_ids as unit (unit)}<span class="mono small unit-chip" title="Radio unit ID">Unit {unit}</span>{/each}
        {:else if call.unit_id}
          <span class="mono small unit-chip" title="Radio unit ID">Unit {call.unit_id}</span>
        {/if}
        {#if (call.unit_id || call.unit_ids?.length) && (call.tone || call.tone_outs?.length)}{' · '}{/if}
        {#if call.tone}<a class="mono small tone-chip" href={`#/recordings?tone=${encodeURIComponent(call.tone)}`} title="Show only calls with this tone">{call.tone}</a>{/if}
        {#each call.tone_outs as page (page.at)}{#if page.id}<a class="small tone-chip" href={`#/recordings?tone_out=${page.id}`} title="Show only calls with this tone-out">{page.label}</a>{:else}<span class="small tone-chip" title="No named tone-out matched this page">{page.label}</span>{/if}{/each}
      </div>
      {#if call.matches.length || call.important}
        <div class="small">
          {#if call.matches.length}<span class="st-bad">Matches: {call.matches.join(', ')}</span>{/if}
          {#if call.important}{call.matches.length ? ' · ' : ''}<span class="st-bad">Important{call.important_by ? `, marked by ${call.important_by}` : ''}</span>{/if}
        </div>
      {/if}
      {#if call.data_only || call.protected || call.uploads.length}
        <div class="small flags">
          {#if call.data_only}<span class="st-warn">Data only - no voice</span>{/if}
          {#if call.protected}<span class="st-ok">Protected</span>{/if}
          {#each call.uploads as upload}
            <span class={uploadClass(upload.status)} title={upload.detail || null}>{UPLOAD_LABEL[upload.destination]}: {upload.detail?.startsWith('Skipped') ? 'skipped' : upload.status}</span>
            {#if upload.detail && upload.status === 'failed'}<span class="st-bad">{upload.detail}</span>{/if}
          {/each}
        </div>
      {/if}
      {#if !call.data_only}
        <!-- svelte-ignore a11y_media_has_caption -->
        <audio src={`api/recordings/${call.id}/audio`} controls preload="metadata"></audio>
      {/if}
      {#if call.transcript}
        <div class="transcript">{call.transcript}</div>
      {:else if requested[call.id]}
        <p class="small dim">Transcript requested. It will appear here once ClearCut has finished.</p>
      {/if}
      <div class="buttons">
        {#if !call.data_only && can('download')}<a class="button" href={`api/recordings/${call.id}/download`} download>Download</a>{/if}
        {#if !call.data_only && can('transcribe') && uploadedToClearcut(call) && !call.transcript && !requested[call.id]}
          <button disabled={transcribing[call.id]} onclick={() => requestTranscript(call)}>{transcribing[call.id] ? 'Requesting...' : 'Get transcript'}</button>
        {/if}
        {#if can('protect')}
          <button onclick={() => setProtected(call, !call.protected)}>{call.protected ? 'Unprotect' : 'Protect'}</button>
          <button onclick={() => setImportant(call, !call.important)}>{call.important ? 'Not important' : 'Mark important'}</button>
        {/if}
        {#if user.role === 'admin' && !call.protected}
          <button class="bad" onclick={() => remove(call)}>Delete</button>
        {/if}
      </div>
    </div>
  {:else}
    {#if loaded && !loadFailed}<p class="pad dim">No recordings found.</p>{/if}
  {/each}
</div>

<Pager {offset} {total} size={PAGE} order={applied.order} onpage={(delta) => page(delta)} />

<style>
  .tone-chip, .unit-chip { min-height: 0; margin-left: .3rem; padding: 0 .35rem; border: 1px solid var(--rule); border-radius: 1em; text-decoration: none; }
  .filter-link { color: inherit; text-decoration: underline; }  /* a channel's name: filters to its calls */
</style>
