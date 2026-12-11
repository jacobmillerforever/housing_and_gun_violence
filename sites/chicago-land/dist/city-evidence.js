// The image gateway serves one checked JPEG from the dated release per request.
// Administrative histories and the layer codebook contain display-safe fields only.
let bookRequest;
let bookUrl;
const recent = new Map();

async function getJSON(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) throw Error("Parcel evidence unavailable");
  return response.json();
}

function byYear(rows, index = 0) {
  const result = new Map();
  for (const row of rows || []) {
    const year = Number(String(row[index]).slice(0, 4));
    if (!result.has(year)) result.set(year, []);
    result.get(year).push(row);
  }
  return result;
}

function permitRecords(rows) {
  const found = new Map();
  for (const [date, number, type, description, source, match] of rows) {
    const key = [source,date,number ? String(number).replace(/^B(?=\d)/i, "") : [type,description]].join(":");
    if (found.has(key)) {
      const previous = found.get(key);
      if (match && !previous.matchMethod.includes(match)) previous.matchMethod += " and " + match;
      continue;
    }
    found.set(key, {date, number, type, description, matchMethod:match,
      source:source === "city" ? "Chicago Department of Buildings" : "Cook County Assessor"});
  }
  return [...found.values()];
}

export function expandCityEvidence(id, data, book, imageBase) {
  const [history, fixed, pins, address, addressYear, status, certificate] = data.base;
  if (!/^[RBNCYOAV]{16}$/.test(history) || data.features?.length !== 16) throw Error("Incomplete plot history");
  const shapes = byYear(data.geometry);
  const land = byYear(data.cmap);
  const classes = byYear(data.classes);
  const permits = byYear([...(data.permits || []), ...(data["map-permits"] || [])]);
  const years = data.features.map((feature, index) => {
    const year = 2010 + index;
    const [code, buildingArea, assessedBuildingValue, permitCoverage, ...counts] = feature;
    const area = (land.get(year) || []).map(([,code,share]) => ({code:String(code), share, name:book.cmap[code] || "Land use"}));
    let cmap = null;
    if (area.length) {
      const major = area[0];
      cmap = `${major.name} (${major.code}), ${Math.round(100*major.share)}% of plot`;
      const known = area.reduce((n,a) => n + (a.code === "9999" ? 0 : a.share), 0);
      if (known < .99 || area.reduce((n,a) => n+a.share, 0) > 1.001) cmap += " · incomplete inventory coverage";
    }
    const exception = shapes.get(year)?.[0];
    const geometryYear = exception?.[1] ?? year;
    const geometryBasis = exception?.[2] ?? "dated_parcel";
    const outlineNote = geometryBasis === "dated_parcel" ? "plot outline from " : "reference outline from ";
    const image = kind => new URL(`v1/plots/${id}/${year}/${kind}`, imageBase).href;
    const valid = code && code !== "__MISSING__";
    return {year,state:history[index],geometryYear,geometryBasis,buildingArea,assessedBuildingValue,
      assessor:valid ? `${book.classes[code] || "Assessor classification"} (class ${code})` : null,
      assessorRecords:(classes.get(year)||[]).map(([,pin,code,kind]) =>
        ({pin,code,source:kind === "u" ? "Parcel universe" : "Building characteristics"})),
      permits:permitCoverage && counts.every(n=>n!=null) ? counts.map((n,i)=>n ? n+" "+book.permits[i] : null)
        .filter(Boolean).join(" · ") || "No matched permits in model inputs" : null,
      permitRecords:permitRecords(permits.get(year)||[]),cmap,cmapRecords:area,
      image:image("wide.jpg"),outlineImage:image("outline.png"),modelImage:image("close.jpg"),
      imageSource:`Verified wide model input · ${year} · ${outlineNote}${geometryYear}`,
      modelImageSource:`Verified masked model input · ${year} · ${outlineNote}${geometryYear}`};
  });
  return {id,address,addressYear,pins,history,paperCohort:fixed,ownership:book.owners[status],certificate,years};
}

export function createCityEvidenceProvider({assetBase, imageBase}) {
  const assets = new URL(assetBase || "./", document.baseURI);
  const images = new URL(imageBase || "./", document.baseURI);
  const dictionary = new URL("citywide/evidence/codebook.json", assets).href;
  return async id => {
    if (!/^plot_[a-f0-9]{20}$/.test(id)) throw Error("Invalid plot identifier");
    if (!bookRequest || bookUrl !== dictionary) {
      bookUrl = dictionary;
      bookRequest = getJSON(dictionary).catch(error => { bookRequest = null; throw error; });
    }
    const url = new URL("v1/plots/"+id+".json", images).href;
    if (!recent.has(url)) {
      if (recent.size >= 12) recent.delete(recent.keys().next().value);
      const request = getJSON(url, {cache:"no-cache"}).catch(error => { if (recent.get(url) === request) recent.delete(url); throw error; });
      recent.set(url, request);
    }
    const [data, book] = await Promise.all([recent.get(url), bookRequest]);
    return expandCityEvidence(id, data, book, images);
  };
}
