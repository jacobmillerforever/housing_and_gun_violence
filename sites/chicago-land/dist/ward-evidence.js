import {zipped} from "./cartography.js";
import {wardDetailUrl, wardDetailSource} from "./ward-aerial.js";
import {wardParcelDetail} from "./ward-detail.js";

const shards = new Map();
let modelIndex;
let aerialIndex;
const aerials = new Map();

function asset(path) {
  return new URL("./ward27/" + path, import.meta.url).href;
}

function readShard(prefix) {
  if (!shards.has(prefix)) {
    if (shards.size >= 12) shards.delete(shards.keys().next().value);
    const loading = zipped(asset("records/" + prefix + ".json.gz")).catch(error => {
      if (shards.get(prefix) === loading) shards.delete(prefix);
      throw error;
    });
    shards.set(prefix, loading);
  }
  return shards.get(prefix);
}

function readModelIndex() {
  if (!modelIndex) modelIndex = zipped(asset("model-index.json")).catch(() => {
    modelIndex = null;
    return null;
  });
  return modelIndex;
}

function mercator(lon, lat) {
  return [6378137 * lon * Math.PI / 180, 6378137 * Math.asinh(Math.tan(lat * Math.PI / 180))];
}

async function overviewCrop(year, crop) {
  if (!aerialIndex) aerialIndex = zipped(asset("media/aerial-years.json")).catch(error => {
    aerialIndex = null;
    throw error;
  });
  const view = (await aerialIndex).years[year];
  if (!view) return null;
  if (!aerials.has(year)) {
    if (aerials.size >= 2) aerials.delete(aerials.keys().next().value);
    const source = new Image();
    source.src = new URL(view.image, import.meta.url).href;
    const loading = source.decode().then(() => source).catch(error => {
      if (aerials.get(year) === loading) aerials.delete(year);
      throw error;
    });
    aerials.set(year, loading);
  }
  const source = await aerials.get(year);
  const [west,south,east,north] = view.bounds;
  const [left,bottom] = mercator(west,south), [right,top] = mercator(east,north);
  const sx = (c,v) => (c-left)*v/(right-left);
  const sy = (c,v) => (top-c)*v/(top-bottom);
  const x = sx(crop[0],source.naturalWidth), y = sy(crop[3],source.naturalHeight);
  const w = sx(crop[2],source.naturalWidth)-x, h = sy(crop[1],source.naturalHeight)-y;
  if (w < 1 || h < 1) return null;
  const preview = document.createElement("canvas");
  preview.width = preview.height = 256;
  const ctx = preview.getContext("2d", {willReadFrequently:true});
  ctx.drawImage(source,x,y,w,h,0,0,256,256);
  const samples = ctx.getImageData(96,96,64,64).data;
  let opaque = 0;
  for (let i=3;i<samples.length;i+=4) if (samples[i]>127) opaque++;
  if (opaque < 512) return null;
  return {src:preview.toDataURL("image/png"), source:"Ward overview crop, " + year,
    sourceName:view.source || "Annual ward imagery", sourceUrl:view.sourceUrl || null};
}

export async function getWard27Evidence(id) {
  if (!/^plot_[a-f0-9]{20}$/.test(id)) throw Error("Invalid Ward 27 plot identifier.");
  const [records, models] = await Promise.all([readShard(id.slice(5, 7)), readModelIndex()]);
  const plot = records[id];
  if (!plot || plot.id !== id || plot.years.length !== 16) throw Error("Ward 27 plot evidence unavailable.");
  const verified = new Set(models?.plots[id] || []);
  const years = plot.years.map(row => {
    const crop = plot.crops[row.crop];
    const image = crop && wardDetailUrl(row.year, crop.slice(0, 4));
    const modelImage = verified.has(row.year) ? asset("models/" + id + "/" + row.year + ".jpg") : null;
    const outline = row.geometryYear == null ? "plot outline" :
      (row.geometryYear === row.year ? "plot outline from " : "reference outline from ") + row.geometryYear;
    return {...row, image, outline:crop?.[4] || null, modelImage,
      preferLocalDetail:true,
      previewImage:crop ? async () => {
        const local = await wardParcelDetail(row.year, crop.slice(0,4)).catch(()=>null);
        return local || overviewCrop(row.year, crop);
      } : null,
      imageAttribution:wardDetailSource(row.year),
      imageAttributionUrl:image ? image.split("/exportImage?")[0] : null,
      imageSource:"Cook County aerial, " + row.year + " · " + outline,
      modelImageSource:modelImage ? "Archived model crop · Cook County, " + row.year : null,
      modelAvailabilityNote:modelImage ? "" : "The public model close-up collection covers conversion milestones and the four featured plots."};
  });
  return {...plot, years};
}
