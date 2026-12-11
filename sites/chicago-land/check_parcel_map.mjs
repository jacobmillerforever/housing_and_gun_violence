// Compare the actual client decoder with the original published geography and
// footprint files, including every selectable year and both geography memberships.
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import {fileURLToPath} from "node:url";
import {gunzipSync} from "node:zlib";
import {decodeParcelMap, parcelRowsForYear, residentialParcels} from "./dist/parcel-map.js";

const dir = fileURLToPath(new URL("./dist/citywide/", import.meta.url));
const read = (...parts) => JSON.parse(gunzipSync(fs.readFileSync(path.join(dir, ...parts))));
const signatures = new Map();
const wards = new Map();
const cases = new Map();
for (const source of fs.readdirSync(path.join(dir, "shootings")).sort()) {
  for (const incident of read("shootings", source)) {
    if (!incident.group) continue;
    if (!cases.has(incident.group)) cases.set(incident.group, []);
    cases.get(incident.group).push(incident);
  }
}
const ringText = new WeakMap();
function outline(rings) {
  if (!ringText.has(rings)) ringText.set(rings, JSON.stringify(rings));
  return ringText.get(rings);
}
function digest(row, history) {
  return createHash("sha256").update(JSON.stringify([row, history])).digest("hex");
}

let groupTotal = 0;
for (const shard of fs.readdirSync(path.join(dir, "plots"))) {
  const groups = read("plots", shard), foot = read("footprints", shard);
  for (const [gid, base] of Object.entries(groups)) {
    const pack = decodeParcelMap(read("parcel-map/groups", gid + ".json.gz"));
    const history = foot[gid], arrivals = new Map(base.arrivals);
    assert.deepEqual(pack.rows, base.rows);
    for (let i = 0; i < pack.rows.length; i++) {
      const row = pack.rows[i];
      assert(!signatures.has(row[0]));
      signatures.set(row[0], digest(row, pack.history[i]));
      const key = row[7] + "/" + shard;
      if (!wards.has(key)) wards.set(key, []);
      wards.get(key).push(row[0]);
    }
    for (let y = 2010; y < 2025; y++) {
      const expected = history.years[y], changed = new Map(expected.overrides), refs = new Map(expected.referenceYears);
      const dated = parcelRowsForYear(pack, y);
      for (let i = 0; i < dated.length; i++) {
        const row = dated[i], original = base.rows[i], shape = history.shapes[changed.get(i)];
        assert.equal(row[1], shape ? shape[0] : original[1]);
        assert.equal(row[2], shape ? shape[1] : original[2]);
        assert.equal(outline(row[10]), outline(shape ? shape[2] : original[10]));
        assert.equal(row[3], original[14][y - 2010]);
        assert.equal(row[4], "");
        assert.equal(row[5], 0);
        assert.equal(row[6], arrivals.get(i) <= y ? original[6] : 0);
        assert.equal(row[12], refs.get(i) ?? y);
      }
    }
    groupTotal += base.rows.length;
  }
}
let wardTotal = 0;
for (let ward = 1; ward <= 50; ward++) {
  const meta = read("areas/wards", ward + ".json.gz");
  const expected = meta.plotShards.flatMap(name => wards.get(ward + "/" + name + ".json.gz") || []);
  let offset = 0;
  const files = fs.readdirSync(path.join(dir, "parcel-map/wards", String(ward)));
  for (let n = 0; n < files.length; n++) {
    const pack = decodeParcelMap(read("parcel-map/wards", String(ward), n + ".json.gz"));
    for (let i = 0; i < pack.rows.length; i++) {
      const row = pack.rows[i];
      assert.equal(row[0], expected[offset++]);
      assert.equal(row[7], String(ward));
      assert.equal(digest(row, pack.history[i]), signatures.get(row[0]));
    }
  }
  assert.equal(offset, meta.total);
  wardTotal += offset;
}
assert.equal(groupTotal, 498820);
assert.equal(wardTotal, groupTotal);
let count = 0;
const inventory = read("../assets", "residential-counts.json.gz");
const switchers = new Set(JSON.parse(fs.readFileSync(path.join(dir, "../assets/switchers.json"))).plots.map(p => p.id));
const convertedPlots = new Set();
const totals = () => ({plots:0, vacant:Array(16).fill(0), firstConversions:Array(16).fill(0), studyBaselineVacant:0, developedFromBaseline:0});
const byWard = {}, city = totals();
for (const name of fs.readdirSync(path.join(dir, "areas/groups"))) {
  const meta = read("areas/groups", name);
  const pack = decodeParcelMap(read("parcel-map/groups", name));
  assert.equal(pack.rows.length, meta.total);
  assert.deepEqual(pack.incidents, cases.get(meta.id) || []);
  const eligible = pack.rows.filter(row => row[11] || switchers.has(row[0]));
  const mapped = residentialParcels(pack);
  assert.deepEqual(mapped.rows.map(row => row[0]), eligible.map(row => row[0]));
  assert.equal(mapped.incidents, pack.incidents);
  const group = totals();
  for (const [i, row] of mapped.rows.entries()) {
    if (switchers.has(row[0])) {
      const match = /VC*R/.exec(row[14]);
      assert(row[16] && match);
      assert.equal(row[6], 2011 + match.index);
      assert.equal(mapped.history[i].arrival, 2009 + match.index + match[0].length);
      convertedPlots.add(row[0]);
    } else assert.equal(row[6], 0);
  }
  for (const row of pack.rows) {
    const ward = byWard[row[7]] ??= totals();
    for (const counts of [group, ward, city]) {
      if (row[11]) {
        counts.plots++;
        for (let y = 0; y < 16; y++) if (row[14][y] === "V") counts.vacant[y]++;
      }
      if (row[16] && row[14][0] === "V") counts.studyBaselineVacant++;
      if (switchers.has(row[0])) {
        counts.firstConversions[row[6] - 2010]++;
        if (row[14][0] === "V") counts.developedFromBaseline++;
      }
    }
  }
  assert.deepEqual(group, inventory.groups[meta.id]);
  const annual = Array(16).fill(0);
  for (const incident of pack.incidents) annual[incident.year - 2010]++;
  assert.deepEqual(annual, meta.years.map(y => y.shootings));
  count += pack.incidents.length;
}
assert.deepEqual(byWard, inventory.wards);
assert.deepEqual(city, inventory.city);
assert.equal(city.plots, 498193);
assert.equal(city.vacant[15], 30499);
assert.equal(city.studyBaselineVacant, 27028);
assert.equal(city.developedFromBaseline, 2301);
assert.equal(convertedPlots.size, 2729);
assert.deepEqual(convertedPlots, switchers);
console.log(`Verified ${groupTotal.toLocaleString()} exact parcel rows, their ${(groupTotal * 16).toLocaleString()} annual labels, footprints and vintages, all 50 ordered ward rosters, and all incident details and counts for ${count.toLocaleString()} geographically assigned cases.`);
