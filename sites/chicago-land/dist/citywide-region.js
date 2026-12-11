import {zipped} from "./cartography.js";
import {compactCityOverview} from "./city-overview.js";

const cache = new Map(), pending = new Map();
const parcelQueue = [];
let activeParcels = 0, cachedPlotCount = 0;

async function fetchParcel(path) {
  // Leave connections available for the matching aerial, hits, and inspector.
  if (activeParcels >= 3) await new Promise(resolve => parcelQueue.push(resolve));
  else activeParcels++;
  try {
    const [file, {decodeParcelMap}] = await Promise.all([
      zipped(`citywide/${path}.json.gz`), import("./parcel-map.js"),
    ]);
    return decodeParcelMap(file);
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
export function loadCityOverview(layer) {
  if (layer !== "groups" && layer !== "wards") throw Error("Unknown map geography.");
  if (layer === "groups") {
    if (!compactGroups) compactGroups = compactCityOverview().catch(() => asset("geography/groups")).catch(error => {
      compactGroups = null; throw error;
    });
    return compactGroups;
  }
  return asset(`geography/${layer}`);
}

export function loadRegionOverview(layer, id) {
  return asset(`areas/${areaPath(layer, String(id))}`);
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
