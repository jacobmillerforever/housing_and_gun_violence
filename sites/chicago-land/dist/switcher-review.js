import {loadResidentialCounts} from "./citywide-region.js";

let rosterRequest;

function loadRoster() {
  if (!rosterRequest) {
    rosterRequest = fetch("assets/switchers.json").then(async response => {
      if (!response.ok) throw Error("Switcher roster unavailable");
      const {version, plots} = await response.json();
      if (version !== 1 || !plots?.length) throw Error("Missing switcher plots");
      const inventory = await loadResidentialCounts();
      const excluded = new Set(inventory.excludedReview);
      return plots.filter(plot => !excluded.has(plot.id));
    }).catch(error => { rosterRequest = undefined; throw error; });
  }
  return rosterRequest;
}

// The document and the reviewer share this order. Parcel evidence is requested
// by ID, independently of the block-group map or other plots in the group.
export async function openSwitcherReview(params, {present, evidence, leave, current}) {
  const plots = await loadRoster();
  if (!current()) return true;
  const requestedId = params.get("plot");
  const requested = requestedId && plots.find(plot => plot.id === requestedId);
  if (requestedId && !requested) return false;
  const editor = params.get("edit") === "1" && ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);

  let scope = params.get("scope") === "all" || (requested && !requested.first) ? "all" : "first";
  let cohort = Number(params.get("cohort")) || 0;
  let eligible, cohorts, selected, index, year, prefetch;

  function filter() {
    const sample = scope === "first" ? plots.filter(plot => plot.first) : plots;
    cohorts = [...new Set(sample.map(plot => plot.cohort))];
    if (!cohorts.includes(cohort)) cohort = 0;
    eligible = cohort ? sample.filter(plot => plot.cohort === cohort) : sample;
  }

  function syncUrl(replace) {
    const url = new URL(location.href);
    url.searchParams.delete("ward");
    url.searchParams.delete("layer");
    url.searchParams.set("group", selected.group);
    url.searchParams.set("plot", selected.id);
    url.searchParams.set("year", year);
    url.searchParams.set("review", "switchers");
    if (scope === "all") url.searchParams.set("scope", "all");
    else url.searchParams.delete("scope");
    if (cohort) url.searchParams.set("cohort", cohort);
    else url.searchParams.delete("cohort");
    if (url.href !== location.href) history[replace ? "replaceState" : "pushState"]({}, "", url);
  }

  function changeFilter(nextScope, nextCohort) {
    scope = nextScope;
    cohort = nextCohort;
    filter();
    const position = eligible.indexOf(selected);
    show(position < 0 ? 0 : position, position < 0 ? null : year);
  }

  function show(position, initialYear, replace = false) {
    if (!current() || position < 0 || position >= eligible.length) return;
    clearTimeout(prefetch);
    index = position;
    const plot = selected = eligible[index];
    year = initialYear || plot.onset;
    syncUrl(replace);

    present(plot.id, {
      address:plot.address, pin:plot.pins?.[0], initialYear:year,
      conversionYear:plot.onset, firstGroupYear:plot.cohort, treatedUnit:plot.first,
      review:{
        plot, index, total:eligible.length, scope, cohort, cohorts, editor,
        move:step => show(index+step),
        setScope:value => changeFilter(value, cohort),
        setCohort:value => changeFilter(scope, value)
      },
      evidenceProvider:async id => {
        const data = await evidence(id);
        if (current() && selected === plot && eligible[index+1] && !navigator.connection?.saveData) {
          // A reader pausing on this parcel is likely to visit the next one.
          // Warm just its small record after current evidence has rendered.
          prefetch = setTimeout(() => {
            if (current() && selected === plot) evidence(eligible[index+1].id).catch(() => {});
          }, 600);
        }
        return data;
      },
      onYear:value => { if (current() && year !== value) { year = value; syncUrl(true); } },
      onClose:() => { clearTimeout(prefetch); if (current()) leave(plot.group, year); }
    });
  }

  if (requested && cohort !== requested.cohort) cohort = 0;
  filter();
  const rawYear = Number(params.get("year"));
  const startYear = Number.isInteger(rawYear) && rawYear >= 2010 && rawYear <= 2025 ? rawYear : null;
  show(requested ? eligible.indexOf(requested) : 0, startYear, true);
  return true;
}
