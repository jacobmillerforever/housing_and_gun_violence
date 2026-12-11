import {preparePlot, plotKinds} from "./cartography.js";
import {stateLayers} from "./plot-years.js";

const origin = [-87.94, 41.64], originMicro = [-87940000, 41640000];
const hex = Array.from({length: 256}, (_, byte) => byte.toString(16).padStart(2, "0"));
const geometry = new WeakMap();

function coordinates(x, y) {
  return [(originMicro[0] + x) / 1e6, (originMicro[1] + y) / 1e6];
}

function absoluteRing(ring, x, y) {
  return ring.map((offset, i) => offset + (i % 2 ? y : x));
}

function datedShape([mask, dx, dy, rings], base, lon, lat) {
  const x = lon + dx, y = lat + dy;
  const outline = rings.map((ring, i) => {
    if (Array.isArray(ring)) return absoluteRing(ring, x, y);
    const original = base[10][i];
    return ring ? original.slice(ring * 2).concat(original.slice(0, ring * 2)) : original;
  });
  return {mask, center: coordinates(x, y), outline};
}

const pin10 = value => String(value).padStart(10, "0");

export function decodeParcelMap([version, encodedIds, points, pinSteps, rings, labels, info, addresses, changes, incidents]) {
  const ids = atob(encodedIds), rows = [], history = [];
  if (version !== 1 || ids.length !== info.length * 10) throw Error("Invalid parcel map.");
  let x = 0, y = 0, pin = 0, special = 0;
  for (let i = 0; i < info.length; i++) {
    x += points[i*2]; y += points[i*2+1]; pin += pinSteps[i];
    let id = "plot_";
    for (let k=i*10; k<(i+1)*10; k++) id += hex[ids.charCodeAt(k)];
    const [owner, cert, onset, ward, community, inventory, vintage, study, group, first] = info[i];
    const [lon, lat] = coordinates(x, y);
    const rep = pin10(pin);
    const row = [id, lon, lat, labels[i][15], owner, cert, onset, ward, community, rep,
      rings[i].map(ring => absoluteRing(ring, x, y)), inventory, vintage, addresses[i],
      labels[i], [rep], study, group, first];
    rows.push(row);
    if (changes[special]?.[0] === i) {
      const [, extraPins, arrival, shapes, refs] = changes[special++];
      for (const delta of extraPins) row[15].push(pin10(pin + delta));
      history[i] = {arrival, shapes: shapes.map(shape => datedShape(shape, row, x, y)), refs};
    }
  }
  if (special !== changes.length) throw Error("Invalid dated parcel index.");
  return {rows, history, incidents};
}

export function residentialParcels(pack, supplementalDates) {
  const rows = [], history = [];
  for (const [i, row] of pack.rows.entries()) {
    if (!row[11]) continue; // Passed a CMAP inventory and the railroad screen.
    const dates = supplementalDates[row[0]];
    const index = rows.length;
    rows.push(row);
    if (pack.history[i]) history[index] = pack.history[i];
    if (dates) {
      row[6] = dates[0];
      history[index] = {...(history[index] || {shapes: [], refs: []}), arrival: dates[1]};
    }
  }
  return {rows, history, incidents: pack.incidents};
}

function prepared(row) {
  let shape = geometry.get(row[10]);
  if (!shape || shape.lon !== row[1] || shape.lat !== row[2]) {
    const plot = preparePlot(origin, row);
    shape = {lon: row[1], lat: row[2], x: plot.x, y: plot.y, path: plot.path, box: plot.box};
    geometry.set(row[10], shape);
  }
  return {row, x: shape.x, y: shape.y, path: shape.path, box: shape.box, kinds: plotKinds(row)};
}

export function parcelRowsForYear(pack, year) {
  if (year === 2025) return pack.rows;
  const offset = year - 2010, mask = 1 << offset;
  return pack.rows.map((base, i) => {
    const row = base.slice(), h = pack.history[i];
    const shape = h?.shapes.find(shape => shape.mask & mask);
    if (shape) {
      [row[1], row[2]] = shape.center;
      row[10] = shape.outline;
    }
    row[3] = base[14][offset];
    row[4] = "";
    row[5] = 0;
    row[6] = h?.arrival && h.arrival <= year ? base[6] : 0;
    row[12] = h?.refs.find(([, years]) => years & mask)?.[0] ?? year;
    return row;
  });
}

export function mapPlotsForYear(pack, year) {
  return parcelRowsForYear(pack, year).map((row, i) => {
    const plot = prepared(row);
    plot.kinds = stateLayers(plot, year);
    // A converted site can later be vacant again. Keep its dated land-use layer too.
    const onset = pack.rows[i][6];
    if (onset && onset <= year && !plot.kinds.includes("converted")) plot.kinds.push("converted");
    return plot;
  });
}
