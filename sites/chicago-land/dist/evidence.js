// A plot click fetches only its sixteen annual records. Image URLs are resolved
// here, leaving each year's image download to the inspector on selection.
const recordCache = new Map();
let mediaManifest;

function relative(path) {
  return new URL(path, import.meta.url).href;
}

async function readJSON(path) {
  const response = await fetch(relative(path));
  if (!response.ok) throw new Error("Could not load the pilot's parcel evidence.");
  return response.json();
}

function exceptions(rows) {
  return new Set((rows || []).map(([id, year]) => id + ":" + year));
}

function media() {
  if (!mediaManifest) {
    mediaManifest = readJSON("./pilot/media/imagery.json").then(info => ({
      missing: exceptions(info.missingRecords),
      missingModel: exceptions(info.missingModelRecords),
      reference: exceptions(info.referenceRecords)
    })).catch(error => {
      mediaManifest = undefined;
      throw error;
    });
  }
  return mediaManifest;
}

async function readPlot(id) {
  const [plot, coverage] = await Promise.all([readJSON("./pilot/records/" + id + ".json"), media().catch(() => null)]);
  if (plot.id !== id || plot.years.length !== 16) throw new Error("Incomplete plot evidence.");
  const years = plot.years.map(row => {
    const key = id + ":" + row.year;
    const image = coverage?.missing.has(key) ? null : relative("./pilot/media/plots/" + id + "/" + row.year + ".webp");
    const modelImage = !coverage || coverage.missingModel.has(key) ? null : relative("./pilot/media/models/" + id + "/" + row.year + ".jpg");
    const isReference = coverage?.reference.has(key) || (row.geometryYear != null && row.geometryYear !== row.year);
    let footprint = "plot outline";
    if (row.geometryYear != null) footprint = (isReference ? "reference outline from " : "plot outline from ") + row.geometryYear;
    return {...row, image, outline: null, modelImage,
      imageSource: "Cook County aerial, " + row.year + " · " + footprint,
      modelImageSource: modelImage ? "Archived model crop · Cook County, " + row.year : null};
  });
  return {...plot, years};
}

export function getParcelEvidence(id) {
  if (!/^plot_[a-f0-9]{20}$/.test(id)) return Promise.reject(new Error("Invalid plot identifier."));
  if (!recordCache.has(id)) {
    if (recordCache.size >= 20) recordCache.delete(recordCache.keys().next().value);
    const promise = readPlot(id).catch(error => {
      if (recordCache.get(id) === promise) recordCache.delete(id);
      throw error;
    });
    recordCache.set(id, promise);
  }
  return recordCache.get(id);
}
