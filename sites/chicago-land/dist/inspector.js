export const states = {
  R: ["Housing", "A completed dwelling stands on the plot.", "#347465"],
  V: ["Vacant and unused", "The plot has no standing building or identifiable active use.", "#b38b44"],
  C: ["Construction or demolition", "A principal building is going up or coming down.", "#b3664d"],
  N: ["Nonresidential building", "A principal building has an identifiable nonhousing use.", "#687e98"],
  B: ["Building of unknown use", "A principal building is visible. Its use is unresolved.", "#887d99"],
  A: ["Accessory structure", "A garage, shed, or other outbuilding stands here without a principal building.", "#838875"],
  Y: ["Side yard", "The plot forms part of a neighboring home's yard.", "#89a06a"],
  O: ["Other active open land", "The open land has an identifiable use, such as parking, gardening, or recreation.", "#aa985c"],
};
const noState = ["No model label", "The published history has no classification for this year.", "#a7aaa5"];
const number = new Intl.NumberFormat("en-US");
const mapTitle = document.title;
const money = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 0});
let dialog;
let active;
let requestNumber = 0;

function byId(id) {
  return dialog.querySelector("#lot-" + id);
}

function icon(path) {
  return `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
}

function setup() {
  if (dialog) return;
  const host = document.getElementById("inspector");
  host.hidden = false;
  dialog = document.createElement("dialog");
  dialog.className = "lot-inspector";
  dialog.setAttribute("aria-labelledby", "lot-address");
  const photoPanel = (photo, source) => `
    <div class="lot-photo" id="lot-${photo}"></div>
    <figcaption><a href="https://gis.cookcountyil.gov/imagery/rest/services" target="_blank" rel="noopener">Cook County GIS</a><span id="lot-${source}"></span></figcaption>`;
  dialog.innerHTML = `
    <header class="lot-header">
      <div class="lot-header-line"><span id="lot-heading">Parcel history</span>
        <button type="button" id="lot-close" class="lot-icon-btn" aria-label="Close parcel history" autofocus><span id="lot-review-map" hidden>View block group</span>${icon("M6 6l12 12M18 6 6 18")}</button>
      </div>
      <nav id="lot-review-controls" aria-label="Review switcher parcels" hidden>
        <label>Plots<select id="lot-review-scope"><option value="first">First conversions in treated groups</option><option value="all">Mapped conversions in the paper</option></select></label>
        <label>Cohort<select id="lot-review-cohort"></select></label>
        <div class="lot-review-paging">
          <button type="button" id="lot-prev-parcel">Previous parcel</button>
          <button type="button" id="lot-next-parcel">Next parcel</button>
          <span id="lot-review-position" role="status"></span>
        </div>
        <a class="lot-review-directory" href="paper/replication/Switcher%20plots.html">Plot list by cohort</a>
        <a id="lot-batch" hidden>Batch review</a>
      </nav>
      <h2 id="lot-address">Study plot</h2>
      <div id="lot-identification" class="lot-secondary"></div>
      <div id="lot-review-dates" class="lot-secondary" hidden></div>
    </header>
    <div class="lot-scroll">
      <div id="lot-message" role="status"></div>
      <button type="button" id="lot-retry" class="lot-text-btn" hidden>Try loading this plot again</button>
      <div id="lot-content" hidden>
        <section class="lot-section lot-year-section" aria-labelledby="lot-year-heading">
          <div class="lot-year-heading"><h3 id="lot-year-heading">Year</h3>
            <span id="lot-year-value"></span>
            <div class="lot-year-arrows">
              <button type="button" class="lot-icon-btn" id="lot-previous" aria-label="Previous year">${icon("m14 6-6 6 6 6")}</button>
              <button type="button" class="lot-icon-btn" id="lot-next" aria-label="Next year">${icon("m10 6 6 6-6 6")}</button>
            </div>
          </div>
          <div id="lot-years" role="group" aria-label="Select an observation year"></div>
        </section>
        <section id="lot-figure" aria-label="Parcel imagery">
          <div class="lot-image-tabs" id="lot-views"><button type="button" id="lot-color">Aerial + plot outline</button><button type="button" id="lot-exact">Model close-up</button></div>
          <div id="lot-event-pair">
            <figure class="lot-event-frame" id="lot-before" hidden>
              <h3 class="lot-frame-heading"><span id="lot-before-year"></span> · Year before (t−1)</h3>
              <p class="lot-frame-state" id="lot-before-state"></p>
              ${photoPanel("before-photo","before-source")}
            </figure>
            <figure class="lot-event-frame" id="lot-main">
              <h3 class="lot-frame-heading" id="lot-onset-heading" hidden><span id="lot-onset-year"></span> · Conversion onset (t0)</h3>
              <p class="lot-frame-state" id="lot-onset-state" hidden></p>
              ${photoPanel("photo","image-source")}
            </figure>
          </div>
          <figure id="lot-observation" hidden>
            <h3 class="lot-frame-heading" id="lot-selected-heading"></h3>
            ${photoPanel("selected-photo","selected-source")}
          </figure>
        </section>
        <section class="lot-section lot-label" aria-labelledby="lot-model-title">
          <h3 id="lot-model-title">Model classification</h3>
          <div class="lot-state-title"><i id="lot-state-mark"></i><strong id="lot-state"></strong></div>
          <p id="lot-description"></p>
          <p id="lot-score-source"></p>
          <span id="lot-announcement" role="status" class="lot-sr-only"></span>
        </section>
        <section class="lot-section" aria-labelledby="lot-record-title">
          <h3 id="lot-record-title">Administrative records</h3>
          <dl id="lot-records"></dl>
          <details id="lot-details" hidden><summary>View source records</summary><div id="lot-detail-body"></div></details>
        </section>
        <section class="lot-section lot-paper" aria-labelledby="lot-paper-heading">
          <h3 id="lot-paper-heading">This plot in the paper</h3>
          <p id="lot-treatment"></p>
          <a href="paper/index.html#source-sample">How the study dates a conversion</a>
        </section>
      </div>
    </div>`;
  host.append(dialog);
  byId("close").onclick = closeInspector;
  byId("prev-parcel").onclick = () => active.options.review.move(-1);
  byId("next-parcel").onclick = () => active.options.review.move(1);
  byId("review-scope").onchange = event => active.options.review.setScope(event.target.value);
  byId("review-cohort").onchange = event => active.options.review.setCohort(Number(event.target.value));
  byId("previous").onclick = () => selectYear(active.year - 1);
  byId("next").onclick = () => selectYear(active.year + 1);
  byId("color").onclick = () => { active.modelView=false; selectYear(active.year); };
  byId("exact").onclick = () => { active.modelView=true; selectYear(active.year); };
  byId("retry").onclick = () => loadEvidence(active);
  dialog.addEventListener("click", event => {
    if (event.target !== dialog) return;
    const rect = dialog.getBoundingClientRect();
    if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) closeInspector();
  });
  dialog.addEventListener("cancel", event => {
    event.preventDefault();
    closeInspector();
  });
  dialog.addEventListener("keydown", event => {
    if (event.key === "Escape" && active?.options.review && !event.defaultPrevented) {
      event.preventDefault();
      closeInspector();
    }
  });
  byId("years").addEventListener("keydown", event => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const shortcuts = {ArrowLeft: active.year - 1, ArrowRight: active.year + 1, Home: 2010, End: 2025};
    if (!(event.key in shortcuts)) return;
    event.preventDefault();
    selectYear(shortcuts[event.key]);
    byId("years").querySelector('[aria-pressed="true"]')?.focus();
  });
}

function setNavigation(page) {
  const mast = document.querySelector("body > .folio-mast");
  mast.dataset.page = page;
  for (const link of mast.querySelectorAll("[data-section]")) {
    if (link.dataset.section === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

function reviewControls(review) {
  dialog.classList.toggle("lot-review", Boolean(review));
  byId("heading").textContent = review ? "Switcher parcel review" : "Parcel history";
  byId("close").setAttribute("aria-label", review ? "Close review and view the block group" : "Close parcel history");
  byId("close").title = review ? "View this block group on the map" : "Close parcel history";
  byId("review-controls").hidden = !review;
  byId("review-map").hidden = !review;
  byId("review-dates").hidden = !review;
  byId("batch").hidden = !review?.editor;
  if (review?.editor) byId("batch").href = "batch-review.html?at=" + encodeURIComponent(review.plot.id);
  byId("before").hidden = byId("onset-heading").hidden = byId("onset-state").hidden = !review;
  byId("observation").hidden = true;
  if (!review) return;
  const {plot, cohort, cohorts, scope, index, total} = review;
  byId("review-scope").value = scope;
  byId("review-cohort").replaceChildren(new Option("All cohorts", "0"),
    ...cohorts.map(y => new Option(y === 2011 ? "2011 (baseline)" : String(y), String(y))));
  byId("review-cohort").value = String(cohort);
  const previous = byId("prev-parcel"), next = byId("next-parcel");
  const focused = document.activeElement;
  previous.disabled = index === 0;
  next.disabled = index === total - 1;
  if (focused === previous && previous.disabled && !next.disabled) next.focus({preventScroll:true});
  if (focused === next && next.disabled && !previous.disabled) previous.focus({preventScroll:true});
  byId("review-position").textContent = `Parcel ${number.format(index+1)} of ${number.format(total)}`;
  const status = plot.baseline ? "2011 baseline group" : plot.cohort+" cohort";
  byId("review-dates").textContent = [plot.neighborhood, status, "Conversion began "+plot.onset, "Housing in "+plot.housing].filter(Boolean).join(" · ");
}

export function openInspector(plotId, options = {}) {
  setup();
  const previousFocus = dialog.open ? active?.previousFocus : document.activeElement;
  const modelView = Boolean(options.review && active?.options.review && active.modelView);
  active = {id: plotId, options, previousFocus, modelView, year: 2025};
  if (options.review) {
    // Fetch both event photos alongside their administrative history.
    const onset = options.review.plot.onset;
    for (const year of new Set([onset - 1, onset, options.initialYear])) {
      for (const file of modelView ? ["close.jpg"] : ["wide.jpg", "outline.png"]) {
        const image = new Image();
        image.src = "v1/plots/" + plotId + "/" + year + "/" + file;
      }
    }
  }
  clearPhotos();
  byId("figure").querySelectorAll("[data-owner-editor]").forEach(element => element.remove());
  dialog.classList.remove("lot-owner");
  reviewControls(options.review);
  setNavigation(options.review ? "review" : "atlas");
  document.title = options.review ? "After Infill · Parcel review" : mapTitle;
  byId("address").textContent = options.address || "Residential plot";
  byId("identification").textContent = options.review?.plot.pins?.length ? "PIN · " + options.review.plot.pins.join(", ") : options.pin ? "Parcel " + options.pin : "";
  dialog.querySelector(".lot-scroll").scrollTop = 0;
  // The full-page review uses the site's main navigation. A single parcel
  // opens as a modal over the map and keeps keyboard focus in the popup.
  const modal = !options.review;
  if (dialog.open && dialog.matches(":modal") !== modal) dialog.close();
  if (!dialog.open) {
    if (modal) dialog.showModal();
    else dialog.show();
  }
  loadEvidence(active);
}

export function closeInspector() {
  if (!dialog?.open) return;
  const {options, previousFocus} = active;
  active = null;
  requestNumber += 1;
  dialog.close();
  setNavigation("atlas");
  document.title = mapTitle;
  clearPhotos();
  if (previousFocus instanceof HTMLElement && previousFocus.isConnected) previousFocus.focus({preventScroll: true});
  options.onClose?.();
}

function clearPhotos() {
  for (const id of ["before-photo","photo","selected-photo"]) byId(id).replaceChildren();
}

async function loadEvidence(selection) {
  const token = ++requestNumber;
  byId("retry").hidden = true;
  byId("content").hidden = true;
  byId("message").textContent = "Loading plot history…";
  try {
    const provider=selection.options.evidenceProvider ?? (await import("./evidence.js")).getParcelEvidence;
    const data = await provider(selection.id);
    if (requestNumber !== token) return;
    if (!data?.years?.length) throw new Error("Missing history");
    const years = new Map(data.years.map(row => [Number(row.year), row]));
    Object.assign(selection, {data, years});
    const pins = data.pins?.length ? data.pins : selection.options.pin ? [selection.options.pin] : [];
    byId("address").textContent = data.address || selection.options.address || "Study plot";
    byId("identification").textContent = pins.length ? `Parcel ${pins.length === 1 ? "number" : "numbers"} · ${pins.join(", ")}` : `Study plot · ${selection.id}`;
    byId("message").textContent = "";
    byId("content").hidden = false;
    byId("score-source").textContent = data.paperCohort
      ? "Score source · V12 annual imagery classifications for the fixed 2010 CMAP cohort."
      : "Score source · Supplemental V12 imagery classifications for plots qualifying in a later CMAP inventory.";
    byId("treatment").textContent = treatmentText(selection);
    const buttons = [];
    for (let year = 2010; year <= 2025; year++) {
      const [label, , color] = states[years.get(year)?.state] || noState;
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = year;
      button.title = `${year} · ${label}`;
      button.setAttribute("aria-label", button.title);
      button.style.setProperty("--state-color", color);
      button.disabled = !years.has(year);
      button.onclick = () => selectYear(year);
      buttons.push(button);
    }
    byId("years").replaceChildren(...buttons);
    const onset = selection.options.review?.plot.onset;
    const initialYear = [selection.options.initialYear, onset, onset-1, 2025, ...years.keys()].find(y => years.has(y));
    selectYear(initialYear);
    if (selection.options.review?.editor) openLabelEditor(selection);
  } catch {
    if (requestNumber !== token) return;
    byId("message").textContent = "This plot’s records could not be loaded.";
    byId("retry").hidden = false;
  }
}

async function openLabelEditor(selection) {
  const status = document.createElement("div");
  status.dataset.ownerEditor = "";
  status.className = "lot-editor-actions";
  status.setAttribute("role", "status");
  status.textContent = "Opening private labels…";
  byId("event-pair").after(status);
  try {
    const {attachEditor} = await import("./review-labels.js");
    if (active !== selection) return;
    await attachEditor({
      plot: selection.id, onset: selection.options.review.plot.onset, states, status,
      frames: [byId("before"), byId("main")], dialog,
      isCurrent: () => active === selection,
      next: selection.options.review.index + 1 < selection.options.review.total
        ? () => selection.options.review.move(1) : null
    });
  } catch {
    if (active === selection) status.textContent = "Private labels could not be opened. Reload the reviewer to try again.";
  }
}

function treatmentText({data, options}) {
  if (!data.paperCohort) {
    const onset = options.conversionYear;
    const timing = onset ? ` The first confirmed conversion began in ${onset}.` : "";
    return "This plot qualified in a later CMAP inventory. It falls outside the paper’s fixed 2010 sample." + timing;
  }
  const start = Number(options.conversionYear);
  const group = Number(options.firstGroupYear);
  if (options.treatedUnit || (start >= 2012 && start === group)) {
    return `This plot helped set ${group || start} as its block group’s first year of housing construction on previously vacant land. The paper follows the group from that year.`;
  }
  const sentences = [];
  if (start >= 2011) sentences.push(`The model dates the start of this plot’s vacancy-to-housing conversion to ${start}.`);
  else sentences.push("The model records no confirmed vacancy-to-housing conversion on this plot during 2010–2025.");
  if (group === 2011) sentences.push("Its block group had already converted a plot in 2011, the baseline year, and was excluded from the effect estimate.");
  if (group >= 2012) sentences.push(`Another plot set ${group} as the first conversion year for this block group.`);
  return sentences.join(" ");
}

function record(name, value) {
  const term = document.createElement("dt");
  const detail = document.createElement("dd");
  term.textContent = name;
  detail.textContent = value;
  return [term, detail];
}

function selectYear(year) {
  const row = active?.years?.get(year);
  if (!row) return;
  active.year = year;
  const [state, description, color] = states[row.state] || noState;
  byId("year-value").textContent = year;
  byId("previous").disabled = !active.years.has(year - 1);
  byId("next").disabled = !active.years.has(year + 1);
  for (const button of byId("years").children) {
    const selected = Number(button.textContent) === year;
    button.setAttribute("aria-pressed", String(selected));
    button.tabIndex = selected ? 0 : -1;
  }
  byId("state").textContent = state;
  byId("state-mark").style.background = color;
  byId("description").textContent = description;
  byId("announcement").textContent = `${year}. Model classification: ${state}.`;
  byId("record-title").textContent = `Administrative records · ${year}`;
  const inventoryYear = [2010, 2013, 2015, 2020, 2023].includes(year);
  const records = [
    ...record("CMAP land use", row.cmap || (inventoryYear ? "No linked inventory record" : "No inventory this year")),
    ...record("Assessor class", row.assessor || "No linked class"),
    ...record("Building assessment", row.assessedBuildingValue == null ? "No linked assessment" : money.format(row.assessedBuildingValue)),
  ];
  if (row.buildingArea != null) records.push(...record("Largest building", `${number.format(row.buildingArea)} sq ft`));
  if (row.geometryYear != null && row.geometryYear !== year) {
    records.push(...record("Footprint used for imagery", `Reference outline from ${row.geometryYear}`));
  }
  records.push(...record("Permit categories used by model", row.permits || "No linked permit record"));
  if (year === 2025 && active.data.ownership) records.push(...record("Ownership / tax status", active.data.ownership));
  if (year === 2025 && active.data.certificate != null) {
    records.push(...record("Forfeited tax certificate", active.data.certificate ? "Listed in December 2025" : "No linked listing in December 2025"));
  }
  byId("records").replaceChildren(...records);
  const sourceRows=[];
  for(const permit of row.permitRecords || []){
    sourceRows.push([permit.source || "Building permit",[permit.date,permit.number,permit.type,permit.description].filter(Boolean).join(" · ")]);
  }
  for(const use of row.cmapRecords || []){
    sourceRows.push(["CMAP land use",[use.code,use.name,typeof use.share==="number"?Math.round(100*use.share)+"% of plot":""].filter(Boolean).join(" · ")]);
  }
  for(const r of row.assessorRecords || [])sourceRows.push([r.source||"Assessor","Parcel "+r.pin+" · Class "+r.code]);
  byId("details").hidden=!sourceRows.length;
  const detailList=document.createElement("dl");
  for(const [key,value] of sourceRows)detailList.append(...record(key,value));
  byId("detail-body").replaceChildren(detailList);
  showPhotos(row);
  active.options.onYear?.(year);
}

function showPhotos(selected) {
  const onset = active.options.review?.plot.onset;
  const before = active.years.get(onset-1), start = active.years.get(onset);
  const hasExact = selected.modelImage || before?.modelImage || start?.modelImage;
  const exact = Boolean(active.modelView && hasExact);
  byId("views").hidden = !hasExact;
  byId("color").setAttribute("aria-pressed", String(!exact));
  byId("exact").setAttribute("aria-pressed", String(exact));
  if (onset === undefined) {
    renderImage(selected, byId("photo"), byId("image-source"), exact);
    return;
  }

  if (active.pairMode !== exact) {
    active.pairMode = exact;
    byId("before-year").textContent = onset-1;
    byId("onset-year").textContent = onset;
    byId("before-state").textContent = (states[before?.state] || noState)[0];
    byId("onset-state").textContent = (states[start?.state] || noState)[0];
    renderImage(before || {year:onset-1}, byId("before-photo"), byId("before-source"), exact);
    renderImage(start || {year:onset}, byId("photo"), byId("image-source"), exact);
  }
  const extra = selected.year !== onset && selected.year !== onset-1;
  byId("observation").hidden = !extra;
  if (extra) {
    byId("selected-heading").textContent = selected.year+" · Selected observation";
    renderImage(selected, byId("selected-photo"), byId("selected-source"), exact);
  } else {
    byId("selected-photo").replaceChildren();
  }
}

function renderImage(observation, frame, caption, exact) {
  const row = exact ? {...observation,image:observation.modelImage,outlineImage:null,previewImage:null,preferLocalDetail:false,
    imageAttribution:undefined,imageAttributionUrl:undefined,imageSource:observation.modelImageSource || "Verified close-view model input · "+observation.year} : observation;
  const fallback = document.createElement("div");
  fallback.className = "lot-image-message";
  fallback.setAttribute("role", "status");
  frame.replaceChildren(fallback);
  const attribution = caption.parentElement.querySelector("a");
  function credit(text, name="Cook County GIS", url="https://gis.cookcountyil.gov/imagery/rest/services") {
    attribution.textContent = name;
    if (url) attribution.href = url;
    else attribution.removeAttribute("href");
    caption.textContent = [text, row.modelImage ? null : row.modelAvailabilityNote].filter(Boolean).map(note=>" · "+note).join("");
  }
  caption.parentElement.hidden = !row.image;
  if (!row.image) {
    fallback.textContent = `No ${exact ? "model close-up" : "aerial image"} linked for ${row.year}.`;
    return;
  }
  credit(row.imageSource,row.imageAttribution,row.imageAttributionUrl);
  const img = document.createElement("img");
  img.alt = `Aerial photograph of ${active.data.address || "the selected plot"} in ${row.year}.`;
  const stage = document.createElement("div");
  stage.className = "lot-image-stage";
  stage.hidden = true;
  stage.append(img);
  let outlineMissing = false;
  const outline = exact ? null : row.outline ?? active.data.outline;
  if (outline) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 256 256");
    svg.setAttribute("aria-hidden", "true");
    for (const name of ["shadow", "line"]) {
      const path = document.createElementNS(svg.namespaceURI, "path");
      path.setAttribute("d", outline);
      path.setAttribute("class", "lot-outline-" + name);
      svg.append(path);
    }
    stage.append(svg);
  }
  if (row.outlineImage) {
    const overlay = document.createElement("img");
    overlay.className = "lot-raster-outline";
    overlay.alt = "";
    overlay.setAttribute("aria-hidden","true");
    overlay.src = row.outlineImage;
    overlay.onerror = () => {
      outlineMissing = true;
      overlay.remove();
      if (stage.isConnected) credit(row.imageSource.split(" · ").slice(0,2).join(" · ") + " · outline unavailable");
    };
    stage.append(overlay);
  }
  let displayedPreview = false;
  let displayedFull = false;
  let fullFailed = false;
  function offerDetailUpgrade() {
    if (!displayedPreview || (!fullFailed && !row.preferLocalDetail) || caption.querySelector("button")) return;
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "lot-text-btn";
    retry.textContent = fullFailed ? "Retry full-resolution aerial" : "Load full-resolution aerial";
    retry.onclick = () => { retry.remove(); fetchImage(); };
    caption.append(" ", retry);
  }
  function fetchImage() {
    fullFailed = false;
    fallback.textContent = `Loading the ${row.year} aerial…`;
    const full = new Image();
    full.onload = () => {
      if (!stage.isConnected) return;
      displayedFull = true;
      full.alt = img.alt;
      img.replaceWith(full);
      fallback.hidden = true;
      stage.hidden = false;
      credit(outlineMissing ? row.imageSource.split(" · ").slice(0,2).join(" · ")+" · outline unavailable" : row.imageSource,
        row.imageAttribution,row.imageAttributionUrl);
    };
    full.onerror = () => {
      if (!stage.isConnected) return;
      fullFailed = true;
      if (displayedPreview) { offerDetailUpgrade(); return; }
      fallback.textContent = `The ${row.year} aerial could not be loaded. `;
      const retry = document.createElement("button");
      retry.type = "button";
      retry.className = "lot-text-btn";
      retry.textContent = "Retry image";
      retry.onclick = fetchImage;
      fallback.append(retry);
    };
    full.src = row.image;
  }
  frame.append(stage);
  fallback.textContent = `Loading the ${row.year} aerial…`;
  if (row.previewImage) row.previewImage().then(preview => {
    if (!stage.isConnected || displayedFull) return;
    if (!preview) { if (row.preferLocalDetail) fetchImage(); return; }
    img.src = preview.src;
    stage.hidden = false;
    fallback.hidden = true;
    displayedPreview = true;
    credit(preview.source, preview.sourceName, preview.sourceUrl);
    offerDetailUpgrade();
  }).catch(() => { if (row.preferLocalDetail && stage.isConnected) fetchImage(); });
  if (!row.preferLocalDetail || !row.previewImage) fetchImage();
}
