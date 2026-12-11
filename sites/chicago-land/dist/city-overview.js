import {xy} from "./cartography.js";

// The city-scale choropleth and the aerials use different outline resolutions.
const owners = ["city", "county", "certificate", "private", "other_public", "unresolved"];
const counts = ["total", "vacant", "baseline", "developed", "converted", "everConverted", "certificateAny", "shootings"];
const precision = [60000, 3000, 100, 1]; // nanodegrees
const unsignedColumns = ["id", ...counts, "inventoryGap", "cohortGap", "vacancyGap", "first", "paperGroup", "community", ...owners];

function signed(v) { return v % 2 ? -(v+1)/2 : v/2; }

function groupName(id) {
  const code = id.slice(5,11), tract = Number(code.slice(0,4));
  return `Block group ${id.at(-1)}, tract ${tract}${code.endsWith("00") ? "" : "."+code.slice(4)}`;
}

function reader(bytes, start) {
  let offset = start;
  function read() {
    let result = 0, factor = 1;
    do {
      if (offset >= bytes.length || factor > Number.MAX_SAFE_INTEGER) throw Error("Invalid city boundary file.");
      const byte = bytes[offset++];
      result += (byte & 127) * factor;
      if (byte < 128) return result;
      factor *= 128;
    } while (true);
  }
  return {read, get offset() { return offset; }};
}

export function decodeCityOverview(buffer) {
  const bytes = new Uint8Array(buffer), decoder = new TextDecoder();
  if (decoder.decode(bytes.subarray(0,4)) !== "CBG1") throw Error("Unknown city boundary format.");
  const header = reader(bytes,4), size = header.read();
  const [length, city, names] = JSON.parse(decoder.decode(bytes.subarray(header.offset,header.offset+size)));
  const fields = reader(bytes,header.offset+size);
  const areas = Array.from({length}, () => ({}));
  for (const field of unsignedColumns) for (const a of areas) a[field] = fields.read();
  const shapeBytes = fields.read(), eastBytes = fields.read();
  const rings = reader(bytes,fields.offset), eastStart = fields.offset+shapeBytes, northStart = eastStart+eastBytes;
  const xs = reader(bytes,eastStart), ys = reader(bytes,northStart);
  let last = 0, px = -88000000000, py = 41600000000;
  for (const a of areas) {
    last += a.id; a.id = String(last);
    a.name = groupName(a.id);
    a.inventory = a.total - a.inventoryGap; a.study = a.total - a.cohortGap;
    a.studyVacant = a.vacant + signed(a.vacancyGap);
    delete a.inventoryGap; delete a.cohortGap; delete a.vacancyGap;
    a.communityName = names[a.community]; a.community = a.community ? String(a.community) : null;
    a.paperGroup = Boolean(a.paperGroup); a.first = a.first ? 2010+a.first : null;
    a.owners = {};
    for (const k of owners) { a.owners[k] = a[k]; delete a[k]; }
    const n = rings.read(); a.rings = [];
    let west = Infinity, south = Infinity, east = -Infinity, north = -Infinity;
    for (let r=0; r<n; r++) {
      const tag = rings.read(), step = precision[tag%precision.length], pointCount = Math.floor(tag/precision.length);
      const ring = [];
      let x = Math.floor(px/step), y = Math.floor(py/step);
      for (let i=0; i<pointCount; i++) {
        x += signed(xs.read()); y += signed(ys.read());
        px = x*step; py = y*step;
        const lon = px/1e9, lat = py/1e9;
        west = Math.min(west,lon); south = Math.min(south,lat);
        east = Math.max(east,lon); north = Math.max(north,lat);
        ring.push([lon,lat]);
      }
      a.rings.push(ring);
    }
    a.bounds = [west,south,east,north];
  }
  if (rings.offset !== eastStart || xs.offset !== northStart || ys.offset !== bytes.length) throw Error("City boundary length mismatch.");
  return {city, areas};
}

async function boundaryAsset(url, priority) {
  const response = await fetch(url,{priority});
  if (!response.ok) throw Error("City boundary asset unavailable.");
  let bytes = await response.arrayBuffer();
  const head = new Uint8Array(bytes,0,Math.min(2,bytes.byteLength));
  if (head[0] === 31 && head[1] === 139) {
    bytes = await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer();
  }
  return bytes;
}

export async function compactCityOverview() {
  return decodeCityOverview(await boundaryAsset("assets/chicago-groups.bin.gz","high"));
}

// The original nine-decimal outlines are packed without the annual study data.
// Project directly into Path2D so the geographic coordinate arrays need not be retained.
export async function aerialBoundaryChunk(layer, index) {
  const bytes = new Uint8Array(await boundaryAsset(`assets/aerial-boundaries/${layer}/${index}.bin.gz`,"low"));
  if (new TextDecoder().decode(bytes.subarray(0,4)) !== "CAB1") throw Error("Unknown aerial boundary format.");
  const header = reader(bytes,4);
  const count = header.read(), shapeSize = header.read(), eastSize = header.read();
  const shapes = reader(bytes,header.offset), eastStart = header.offset+shapeSize, northStart = eastStart+eastSize;
  const xs = reader(bytes,eastStart), ys = reader(bytes,northStart);
  const areas = [];
  let areaId = 0, lon = 0, lat = 0, lastYield = performance.now();
  for (let a=0; a<count; a++) {
    areaId += shapes.read();
    const path = new Path2D(), rings = shapes.read();
    let west = Infinity, north = Infinity, east = -Infinity, south = -Infinity;
    for (let r=0; r<rings; r++) {
      const points = shapes.read();
      for (let p=0; p<points; p++) {
        lon += signed(xs.read()); lat += signed(ys.read());
        const [x,y] = xy(lon/1e9,lat/1e9);
        if (p) path.lineTo(x,y); else path.moveTo(x,y);
        west = Math.min(west,x); north = Math.min(north,y);
        east = Math.max(east,x); south = Math.max(south,y);
      }
      path.closePath();
    }
    const id = String(areaId);
    areas.push({id, name:layer==="groups"?groupName(id):"Ward "+id,
      box:{x:west,y:north,w:east-west,h:south-north}, path});
    if (performance.now()-lastYield >= 8) {
      if (globalThis.scheduler?.yield) await scheduler.yield();
      else await new Promise(resolve => setTimeout(resolve,0));
      lastYield = performance.now();
    }
  }
  if (shapes.offset!==eastStart || xs.offset!==northStart || ys.offset!==bytes.length) throw Error("Aerial boundary length mismatch.");
  return areas;
}
