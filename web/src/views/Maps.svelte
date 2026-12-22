<script>
  import { onMount, untrack } from 'svelte';
  import L from 'leaflet';
  import { api } from '../lib.js';

  let { user, route = '' } = $props();
  const routeParams = (text) => new URLSearchParams(text.split('?')[1] ?? '');
  const routeKind = $derived(['adsb', 'ais'].includes(routeParams(route).get('kind')) ? routeParams(route).get('kind') : '');
  const routeSelect = $derived(routeParams(route).get('select') ?? '');
  let kind = $state('adsb');
  let items = $state([]);
  let receivers = $state([]);
  let showTrails = $state(true);
  let showCoverage = $state(true);
  let error = $state('');
  let loaded = $state(false);
  let pendingSelect = $state('');
  let selectNotice = $state('');
  let host;
  let map;
  let receiverLayer;
  let trailLayer;
  let markerLayer;
  let fitted = false;

  const located = $derived(items.filter((item) => Number.isFinite(item.lat) && Number.isFinite(item.lon)));
  const inEmergency = $derived(items.filter((item) => item.emergency));

  const label = (item) => kind === 'adsb'
    ? (item.flight?.trim() || item.hex)
    : (item.shipname?.trim() || item.mmsi);

  // Where to read about a registration: the FAA's registry for a US N-number, which its search box
  // takes without the N, and FlightAware for any country, which takes it without the hyphen.
  const US_REGISTRATION = /^N[1-9][0-9A-Z]{0,4}$/;
  function registryLinks(registration) {
    const reg = String(registration).toUpperCase().replace(/[^A-Z0-9-]/g, '');
    if (!reg) return [];
    const flightaware = ['FlightAware', `https://www.flightaware.com/resources/registration/${encodeURIComponent(reg.replace(/-/g, ''))}`];
    return US_REGISTRATION.test(reg)
      ? [['FAA registry', `https://registry.faa.gov/AircraftInquiry/Search/NNumberResult?nNumberTxt=${encodeURIComponent(reg.slice(1))}`], flightaware]
      : [flightaware];
  }

  function outLink(text, href, title) {
    const link = document.createElement('a');
    link.href = href;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';  // the other site isn't told this page's address
    link.textContent = text;
    if (title) link.title = title;
    return link;
  }

  function bold(text) {
    const element = document.createElement('strong');
    element.textContent = text;
    return element;
  }

  // Remote data is only ever placed with textContent, never parsed as HTML.
  function popup(item) {
    const node = document.createElement('div');
    const detail = (name, value) => ({ name, value });
    const lines = kind === 'adsb'
      ? [label(item), item.registration ? { registration: item.registration } : null, detail('Hex', item.hex),
         item.band ? detail('Band', `${item.band} MHz${item.band === '978' ? ' UAT' : ' ADS-B'}`) : null,
         item.alt_baro != null ? detail('Altitude', `${item.alt_baro} ft`) : null,
         item.gs != null ? detail('Speed', `${Math.round(item.gs)} kt`) : null]
      : [label(item), detail('MMSI', item.mmsi), item.speed != null ? detail('Speed', `${item.speed} kt`) : null,
         item.destination ? detail('Destination', item.destination) : null];
    if (item.emergency) lines.unshift({ emergency: item.emergency });
    if (item.receiver) lines.push(detail('Source', item.receiver));
    for (const line of lines.filter(Boolean)) {
      const row = document.createElement('div');
      if (line.registration) {
        // The registration opens its record; FlightAware is offered too, beside the FAA.
        const [first, ...more] = registryLinks(line.registration);
        row.append(bold('Registration:'), ' ');
        row.append(first ? outLink(line.registration, first[1], `Look it up on ${first[0]}`) : line.registration);
        for (const [name, href] of more) row.append(' (', outLink(name, href), ')');
      } else if (line.emergency) {
        row.append(bold('EMERGENCY:'), ` ${line.emergency}`);
      } else if (line.name) {
        row.append(bold(`${line.name}:`), ` ${line.value}`);
      } else {
        row.textContent = String(line);
      }
      node.append(row);
    }
    if (kind === 'adsb') {
      const tail = item.acars_tail || item.registration || '';
      const flight = String(item.flight || '').trim();
      if (tail || flight) {
        const link = document.createElement('a');
        link.href = tail ? `#/messages?tail=${encodeURIComponent(tail)}` : `#/messages?search=${encodeURIComponent(flight)}`;
        link.textContent = item.acars_count
          ? `${item.acars_count} ACARS message${item.acars_count === 1 ? '' : 's'} in the last hour`
          : 'Show ACARS messages';
        node.append(link);
      }
    }
    return node;
  }

  // Markers are kept and moved, not redrawn, so an info box someone has open stays open
  // and shows the latest. Trails are redrawn each time; receivers only when they change.
  const markers = new Map();
  let receiversDrawn = '';
  const keyOf = (item) => String(kind === 'adsb' ? item.hex : item.mmsi);

  function drawReceivers(hue) {
    const signature = JSON.stringify([receivers, showCoverage, hue]);
    if (signature === receiversDrawn) return;
    receiversDrawn = signature;
    receiverLayer.clearLayers();
    for (const receiver of receivers) {
      if (showCoverage && receiver.coverage?.length) {
        L.polygon(receiver.coverage, { color: hue, weight: 1, fillOpacity: 0.12, interactive: false }).addTo(receiverLayer);
      }
      const node = document.createElement('div');
      for (const line of [receiver.name, receiver.farthest_km ? `Farthest aircraft: ${Math.round(receiver.farthest_km)} km` : null].filter(Boolean)) {
        const row = document.createElement('div');
        row.textContent = line;
        node.append(row);
      }
      L.marker([receiver.lat, receiver.lon], {
        icon: L.divIcon({ className: 'receiver-mark', iconSize: [14, 14] }), keyboard: true, title: receiver.name,
      }).bindPopup(node).addTo(receiverLayer);
    }
  }

  function place(item, hue) {
    const key = keyOf(item);
    let marker = markers.get(key);
    if (!marker) {
      marker = L.circleMarker([item.lat, item.lon]);
      marker.bindPopup(() => popup(marker.item));
      // The map pans to show an info box when it opens, but not again as the aircraft moves on.
      marker.on('popupopen', (event) => { event.popup.options.autoPan = false; });
      marker.on('popupclose', (event) => { event.popup.options.autoPan = true; });
      marker.addTo(markerLayer);
      markers.set(key, marker);
    } else {
      marker.setLatLng([item.lat, item.lon]);
    }
    marker.item = item;
    // Red is kept for emergencies, which also keep their label showing.
    const tip = item.emergency ? `${label(item)}: ${item.emergency.split(' (')[0]}` : String(label(item));
    const look = `${item.emergency ? 'emergency' : hue}|${tip}`;
    if (marker.look !== look) {
      marker.look = look;
      marker.setStyle(item.emergency
        ? { color: '#c00000', weight: 4, fillColor: '#ff3030', fillOpacity: 0.8 }
        : { color: hue, weight: 2, fillColor: hue, fillOpacity: 0.5 });
      marker.setRadius(item.emergency ? 11 : 7);
      marker.unbindTooltip();
      marker.bindTooltip(tip, item.emergency ? { permanent: true, direction: 'top', className: 'emergency-label' } : {});
    }
    if (marker.isPopupOpen()) marker.getPopup().update();
    if (item.emergency) marker.bringToFront();
  }

  function applySelection() {
    if (!pendingSelect || !map) return;
    const item = located.find((entry) => keyOf(entry) === pendingSelect);
    if (!item) {
      if (loaded) selectNotice = kind === 'adsb' ? 'That aircraft is no longer being tracked.' : 'That ship is no longer being tracked.';
      return;
    }
    const marker = markers.get(pendingSelect);
    if (!marker) return;
    pendingSelect = '';
    selectNotice = '';
    map.setView([item.lat, item.lon], Math.max(map.getZoom(), 9));
    marker.openPopup();
  }

  function draw() {
    if (!markerLayer) return;
    const style = getComputedStyle(document.documentElement);
    const hue = style.getPropertyValue('--viz').trim() || '#2a78d6';
    const uat = style.getPropertyValue('--green').trim() || '#0a6200';
    drawReceivers(hue);
    trailLayer.clearLayers();
    const here = new Set();
    for (const item of located) {
      // 978 targets are green; everything on 1090 stays the one map blue.
      const color = kind === 'adsb' && item.band === '978' ? uat : hue;
      if (kind === 'adsb' && showTrails && item.trail?.length > 1) {
        L.polyline(item.trail, { color, weight: 2, opacity: 0.6, interactive: false }).addTo(trailLayer);
      }
      here.add(keyOf(item));
      place(item, color);
    }
    for (const [key, marker] of markers) {
      if (!here.has(key)) {
        markerLayer.removeLayer(marker);
        markers.delete(key);
      }
    }
    if (located.length && !fitted) {
      map.fitBounds(L.latLngBounds(located.map((i) => [i.lat, i.lon])), { maxZoom: 10, padding: [30, 30] });
      fitted = true;
    }
    applySelection();
  }

  let generation = 0;
  async function refresh() {
    const mine = ++generation;
    try {
      const reply = await api(`maps/${kind}`);
      if (mine !== generation) return;  // switched map, or a newer refresh, while this one was out
      items = reply.items;
      receivers = reply.receivers ?? [];
      error = '';
      loaded = true;
      draw();
    } catch (failure) {
      error = failure.message;
    }
  }

  function choose(next) {
    kind = next;
    fitted = false;
    items = [];
    loaded = false;
    pendingSelect = '';
    selectNotice = '';
    if (!markerLayer) return;
    markerLayer.clearLayers();
    markers.clear();
    draw();
    refresh();
  }

  let routeKey = '';
  $effect(() => {
    const key = `${routeKind}|${routeSelect}`;
    if (key === routeKey) return;
    routeKey = key;
    untrack(() => {
      if (routeKind && routeKind !== kind) choose(routeKind);
      pendingSelect = routeSelect;
      selectNotice = '';
      if (markerLayer) draw();
    });
  });

  onMount(() => {
    const initial = routeParams(route);
    kind = initial.get('kind') === 'ais' ? 'ais' : 'adsb';
    pendingSelect = initial.get('select') ?? '';
    map = L.map(host, { worldCopyJump: true }).setView([39.5, -98.35], 4);
    L.tileLayer(user.map_tile_url, {
      maxZoom: 18,
      attribution: '&copy; OpenStreetMap contributors',
      referrerPolicy: 'strict-origin-when-cross-origin',
    }).addTo(map);
    receiverLayer = L.layerGroup().addTo(map);
    trailLayer = L.layerGroup().addTo(map);
    markerLayer = L.layerGroup().addTo(map);
    refresh();
    const timer = setInterval(() => {
      if (!document.hidden) refresh();
    }, 3000);
    const onVisible = () => {
      if (!document.hidden) refresh();
    };
    addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      removeEventListener('visibilitychange', onVisible);
      map.remove();
    };
  });
</script>

 <h1>Maps</h1>
 {#if error}<div class="err" role="alert">{error}</div>{/if}
 {#if selectNotice}<div class="err" role="status">{selectNotice}</div>{/if}
{#if inEmergency.length}
  <div class="err" role="status">
    {#each inEmergency as item (kind === 'adsb' ? item.hex : item.mmsi)}
      <div><strong>Emergency:</strong> {label(item)}, {item.emergency}{Number.isFinite(item.lat) ? '' : ' (no position)'}</div>
    {/each}
    <a href="#/alerts?tab=emergencies">All emergencies</a>
  </div>
{/if}
<div class="buttons">
  <button aria-pressed={kind === 'adsb'} style:font-weight={kind === 'adsb' ? 'bold' : 'normal'} onclick={() => choose('adsb')}>Aircraft</button>
  <button aria-pressed={kind === 'ais'} style:font-weight={kind === 'ais' ? 'bold' : 'normal'} onclick={() => choose('ais')}>Ships</button>
  {#if user.tar1090_available}<a class="button" href="api/tar1090/index.html" target="_blank" rel="noopener">Open tar1090</a>{/if}
</div>
<div class="flags">
  {#if kind === 'adsb'}<label class="tick small"><input type="checkbox" bind:checked={showTrails} onchange={draw} /> Trails</label>{/if}
  {#if kind === 'adsb'}<label class="tick small"><input type="checkbox" bind:checked={showCoverage} onchange={draw} /> Coverage</label>{/if}
  {#if kind === 'adsb'}
    <span class="small"><span class="band-dot" style:background="var(--viz)"></span>1090</span>
    <span class="small"><span class="band-dot" style:background="var(--green)"></span>978</span>
  {/if}
</div>
<div class="box">
  <div class="map" bind:this={host}></div>
</div>
<p class="small">
  {located.length} {kind === 'adsb' ? 'aircraft' : 'ships'} with a position{items.length !== located.length ? `, ${items.length - located.length} without` : ''}.
  {#if !items.length}Assign an {kind === 'adsb' ? 'ADS-B' : 'AIS'} target to a source to see traffic here.{/if}
  {#if receivers.length}Squares are receivers{kind === 'adsb' ? '; outlines show their range' : ''}.{/if}
</p>
