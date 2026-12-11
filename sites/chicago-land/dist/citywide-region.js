import {frame, zipped} from "./cartography.js";
import {aerialBoundaryChunk, compactCityOverview} from "./city-overview.js";

const cache = new Map(), pending = new Map();
const parcelQueue = [];
let activeParcels = 0, cachedPlotCount = 0;

let residentialRequest;
export function loadResidentialCounts() {
  if (!residentialRequest) {
    residentialRequest = zipped("assets/residential-counts.json.gz").catch(error => {
      residentialRequest = null;
      throw error;
    });
  }
  return residentialRequest;
}

async function fetchParcel(path) {
  // Leave connections available for the matching aerial, hits, and inspector.
  if (activeParcels >= 3) await new Promise(resolve => parcelQueue.push(resolve));
  else activeParcels++;
  try {
    const [file, {decodeParcelMap, residentialParcels}, inventory] = await Promise.all([
      zipped(`citywide/${path}.json.gz`), import("./parcel-map.js"), loadResidentialCounts(),
    ]);
    return residentialParcels(decodeParcelMap(file), inventory.supplementalDates);
  }
  finally {
    if (parcelQueue.length) parcelQueue.shift()();
    else activeParcels--;
  }
}

function asset(path) {
  if (cache.has(path)) {
    const value = cache.get(path);
    cache.delete(path);
    cache.set(path, value);
    return Promise.resolve(value);
  }
  if (pending.has(path)) return pending.get(path);
  const parcel = path.startsWith("parcel-map/");
  const result = (parcel ? fetchParcel(path) : zipped(`citywide/${path}.json.gz`)).then(value => {
    cache.set(path, value);
    if (parcel) cachedPlotCount += value.rows.length;
    // Keep a complete large ward warm for its year slider. Release old
    // projected shapes as the visitor moves across the city on a phone.
    while (cache.size > 160 || cachedPlotCount > 40000) {
      const oldest = cache.keys().next().value;
      if (oldest.startsWith("parcel-map/")) cachedPlotCount -= cache.get(oldest).rows.length;
      cache.delete(oldest);
    }
    return value;
  }).finally(() => {
    pending.delete(path);
  });
  pending.set(path, result);
  return result;
}

function areaPath(layer, id) {
  if (layer === "groups" && /^17\d{10}$/.test(id)) return `groups/${id}`;
  if (layer === "wards" && /^(?:[1-9]|[1-4]\d|50)$/.test(id)) return `wards/${id}`;
  throw Error("Unknown map geography.");
}

let compactGroups;
async function rawCityOverview(layer) {
  if (layer !== "groups" && layer !== "wards") throw Error("Unknown map geography.");
  if (layer === "groups") {
    if (!compactGroups) compactGroups = compactCityOverview().catch(() => asset("geography/groups")).catch(error => {
      compactGroups = null; throw error;
    });
    return compactGroups;
  }
  return asset(`geography/${layer}`);
}

function residentialSummary(area, counts) {
  return {...area, vacant: counts.vacant[15], converted: counts.firstConversions.reduce((a,b) => a+b, 0),
    baseline: counts.vacant[0], developed: counts.developedFromBaseline};
}

export async function loadCityOverview(layer) {
  const [overview, inventory] = await Promise.all([rawCityOverview(layer), loadResidentialCounts()]);
  return {city: residentialSummary(overview.city, inventory.city),
    areas: overview.areas.map(area => residentialSummary(area, inventory[layer][area.id]))};
}

export async function loadRegionOverview(layer, id) {
  const [area, inventory] = await Promise.all([asset(`areas/${areaPath(layer, String(id))}`), loadResidentialCounts()]);
  const counts = inventory[layer][id];
  let converted = 0;
  return {...residentialSummary(area, counts), years: area.years.map((row, i) => {
    converted += counts.firstConversions[i];
    return {...row, vacant: counts.vacant[i], firstConversions: counts.firstConversions[i], converted};
  })};
}

const boundaryIndexes = new Map();

export function loadAerialBoundaries(layer) {
  if (layer !== "groups" && layer !== "wards") throw Error("Unknown map geography.");
  if (!boundaryIndexes.has(layer)) {
    const load = fetch(`assets/aerial-boundaries/${layer}/index.json`, {priority:"low"})
      .then(async response => {
        if (!response.ok) throw Error("Aerial boundary index unavailable.");
        const index = await response.json();
        if (index.version !== 1 || !index.chunks?.length) throw Error("Unknown aerial boundary index.");
        return boundaryLayer(layer, index.chunks);
      }).catch(error => {boundaryIndexes.delete(layer); throw error;});
    boundaryIndexes.set(layer, load);
  }
  return boundaryIndexes.get(layer);
}

function boundaryLayer(layer, bounds) {
  const areas = [], chunks = bounds.map((b, index) => ({...frame(b), index, state:"idle"}));
  let viewport, queue = [], loading = 0, onChange, onError;
  function pump() {
    while (loading < 3 && queue.length) {
      const chunk = queue.shift();
      chunk.state = "loading";
      loading++;
      aerialBoundaryChunk(layer,chunk.index).then(value => {
        areas.push(...value);
        chunk.state = "ready";
        onChange?.();
      }, () => {
        chunk.state = "failed";
        if (viewport && intersects(chunk)) onError?.();
      }).finally(() => {loading--; pump();});
    }
  }
  function intersects(c) {
    const [left, top, right, bottom] = viewport;
    return c.x <= right && c.y <= bottom && c.x+c.w >= left && c.y+c.h >= top;
  }
  function coversPoint(chunk, [x,y]) {
    return x>=chunk.x && x<=chunk.x+chunk.w && y>=chunk.y && y<=chunk.y+chunk.h;
  }
  function prioritize(point) {
    if (point) queue.sort((a,b) => Number(coversPoint(b,point))-Number(coversPoint(a,point)));
  }
  function queueVisible(point) {
    if (!viewport) return;
    const [left,top,right,bottom] = viewport, x = (left+right)/2, y = (top+bottom)/2;
    const distance = c => Math.hypot(c.x+c.w/2-x,c.y+c.h/2-y);
    queue = chunks.filter(c => c.state==="idle" && intersects(c)).sort((a,b) => distance(a)-distance(b));
    prioritize(point);
    pump();
  }
  return {
    layer, areas,
    request(nw, se, change, error, point) {
      onChange = change; onError = error;
      if (viewport && viewport[0]===nw[0] && viewport[1]===nw[1] &&
          viewport[2]===se[0] && viewport[3]===se[1]) return;
      viewport = [...nw,...se];
      queueVisible(point);
      if (chunks.some(c => c.state==="failed" && intersects(c))) onError?.();
    },
    pendingAt(point) {
      prioritize(point);
      return chunks.some(c => (c.state==="idle" || c.state==="loading") && coversPoint(c,point));
    },
    pause() {viewport=null; queue=[]; onChange=null; onError=null;},
    retry() {
      for (const c of chunks) if (c.state==="failed") c.state="idle";
      queueVisible();
    }
  };
}

async function areaBundles(layer, id, consume, current = () => true) {
  const prefix = "parcel-map/" + areaPath(layer, id);
  if (layer === "groups") {
    const pack = await asset(prefix);
    return current() ? consume(pack) : [];
  }
  const [meta, first] = await Promise.all([loadRegionOverview(layer, id), asset(prefix + "/0")]);
  if (!current()) return [];
  const count = 1 + Math.ceil(Math.max(0, meta.total - 160) / 1250);
  const batches = new Array(count);
  // The first small pack is enough to make central parcels clickable. Multiple
  // large downloads at this point compete with that first paint and the aerial.
  batches[0] = await consume(first);
  let next = 1;
  async function worker() {
    while (current() && next < count) {
      const i = next++, pack = await asset(prefix + "/" + i);
      if (current()) batches[i] = await consume(pack);
    }
  }
  await Promise.all(Array.from({length:Math.min(2, count - 1)}, worker));
  return batches.flat();
}

export function loadRegionRows(layer, id) {
  return areaBundles(layer, String(id), pack => pack.rows);
}

export async function loadRegionPlots(layer, id, year, onChunk, current) {
  id = String(id);
  year = Number(year);
  if (!Number.isInteger(year) || year < 2010 || year > 2025) throw Error("Unknown map year.");
  const decoder = import("./parcel-map.js");
  return areaBundles(layer, id, async pack => {
    const result = (await decoder).mapPlotsForYear(pack, year);
    if (onChunk && result.length) {
      onChunk(result, pack.rows);
      // Give input and a scheduled map redraw a turn even with warm HTTP data.
      if (globalThis.scheduler?.yield) await globalThis.scheduler.yield();
      else await new Promise(resolve => setTimeout(resolve, 0));
    }
    return result;
  }, current);
}

export async function loadRegionShootings(layer, id) {
  id = String(id);
  const meta = await loadRegionOverview(layer, id);
  let records;
  if (layer === "groups") records = (await asset("parcel-map/" + areaPath(layer, id))).incidents;
  if (!records) {
    const buckets = await Promise.all(meta.shootingShards.map(ward => asset(`shootings/${ward}`)));
    records = buckets.flat().filter(record => layer === "wards" || record.group === id);
  }
  const incidents = records.slice().sort((a,b) => a.year - b.year || a.caseNumber.localeCompare(b.caseNumber));
  const totals = Array.from({length: 16}, () => 0);
  for (const record of incidents) totals[record.year - 2010]++;
  if (totals.some((count, i) => count !== meta.years[i].shootings)) throw Error("Annual incident release mismatch.");
  return {group: id, firstYear: 2010, lastYear: 2025, total: incidents.length,
    totals, incidents, source: meta.sources.shootings};
}
