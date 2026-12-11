import {preparePlots} from "./cartography.js";

export function stateLayers(plot, year) {
  const row = plot.row;
  if (row[3] === "V") return year === 2025 && row[11] ? plot.kinds : ["vacant"];
  if (row[3] === "R") return [row[6] ? "converted" : "housing"];
  return [row[3]];
}

// Reuse the default year's packed rings unless the dated model footprint differs.
// Row 12 is always the actual source year of the polygon used for this view.
export function plotsForYear(base, year, history) {
  let rows = base.rows;
  if (year !== 2025) {
    const layer = history?.years[year];
    if (!layer || history.plotIds.length !== rows.length) throw Error("Plot year unavailable.");
    const changes = new Map(layer.overrides);
    const references = new Map(layer.referenceYears);
    const arrivals = new Map(history.arrivals);
    rows = rows.map((original, index) => {
      if (original[0] !== history.plotIds[index]) throw Error("Plot release mismatch.");
      const row = original.slice();
      if (changes.has(index)) {
        [row[1], row[2], row[10]] = history.shapes[changes.get(index)];
      }
      row[3] = row[14][year - history.firstYear];
      row[4] = "";
      row[5] = 0;
      row[6] = arrivals.get(index) <= year ? original[6] : 0;
      row[12] = references.get(index) ?? year;
      return row;
    });
  }
  const plots = preparePlots({origin: base.origin, rows});
  for (const plot of plots) plot.kinds = stateLayers(plot, year);
  return plots;
}
