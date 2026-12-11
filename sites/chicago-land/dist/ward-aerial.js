const illinoisYears = new Set([2010, 2011, 2012, 2013, 2014, 2015, 2016, 2018]);

export function wardDetailSource(year) {
  return illinoisYears.has(Number(year)) ? "Cook County GIS · Illinois State Geological Survey" : "Cook County GIS";
}

// Both archives export the dated county RGB imagery in the atlas's Web Mercator frame.
export function wardDetailUrl(year, bounds3857, width = 384, height = 384) {
  const vintage = Number(year);
  if (!Number.isInteger(vintage) || vintage < 2010 || vintage > 2025 ||
      !Array.isArray(bounds3857) || bounds3857.length !== 4 ||
      !bounds3857.every(Number.isFinite) || bounds3857[2] <= bounds3857[0] ||
      bounds3857[3] <= bounds3857[1]) return null;
  if (![width, height].every(n => Number.isFinite(n) && n >= 1 && n <= 4100)) return null;
  const service = illinoisYears.has(vintage)
    ? `https://data.isgs.illinois.edu/arcgis/rest/services/Imagery/IL_Cook_${vintage}`
    : `https://gis.cookcountyil.gov/imagery/rest/services/CookOrtho${vintage}`;
  // These four state copies have a fixed offset from the study's original county
  // tiles, measured at three ward locations against the archived RGB photographs.
  const box = vintage >= 2013 && vintage <= 2016
    ? bounds3857.map((v, i) => v + (i % 2 === 0 ? -0.64 : 1.17)) : bounds3857;
  const endpoint = new URL(`${service}/ImageServer/exportImage`);
  endpoint.search = new URLSearchParams({
    f: "image", bbox: box.map(v => v.toFixed(3)).join(","),
    bboxSR: "3857", imageSR: "3857", size: [Math.round(width), Math.round(height)].join(","),
    format: "jpg", bandIds: "0,1,2", interpolation: "RSP_BilinearInterpolation",
    adjustAspectRatio: "false"
  });
  return endpoint.href;
}
