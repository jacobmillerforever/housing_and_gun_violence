import {states} from "./inspector.js";
import {api, session, showPublication} from "./review-labels.js";
import {node, photo} from "./review-photos.js";
import {labelKeys} from "./label-keys.js";

const el = id => document.getElementById(id);
let plots = [], pageSize, page, token, busy = false;
let cards = [];
const keyboard = labelKeys(el("label-keys"), {
  choose:saveYear, enter:() => el("approve").click(), locked:() => busy || el("work").hidden,
  setAside:row => row.card.checkbox.click(),
  end() {
    const remaining = cards.flatMap(card => card.plot.deferred ? [] : card.years).find(row => !row.getState());
    if (remaining) keyboard.activate(remaining, true);
    else if (page + 1 < el("page").length) showPage(page + 1);
    else el("approve").focus();
  }
});

function keyboardRows(preferred) {
  const rows = cards.flatMap(card => card.plot.deferred ? [] : card.years);
  keyboard.reset(rows, rows.includes(preferred) ? preferred : undefined);
}

async function saveYear(row, state) {
  busy = true;
  refreshActions();
  try {
    const path = "plots/" + encodeURIComponent(row.plot.id);
    // Read the current revision and note before the first edit on this parcel.
    const data = row.card.saved || await api(path);
    const previous = data.labels.find(label => label.year === row.year);
    if ((previous?.state || null) !== row.getState()) {
      fail("This label changed in another tab. Reload the batch to review it.");
      return false;
    }
    const labels = [{year:row.year, state, version:previous?.version || 0, note:previous?.note || ""}];
    row.card.saved = await api(path, {labels}, token);
    row.plot.human[row.slot] = state;
    const caption = row.frame.querySelector("figcaption");
    const human = caption.querySelector(".human") || node("span", null, "human");
    human.textContent = "Saved · " + states[state][0];
    caption.append(human);
    el("status").textContent = "Saved " + row.title + " · " + states[state][0];
    refreshProgress();
    schedulePublication();
    return true;
  } catch (error) {
    fail(error.status === 409 ? "This label changed in another tab. Reload the batch to review it."
      : "Could not confirm the label. Reload to check the saved state.");
    return false;
  } finally {
    busy = false;
    refreshActions();
  }
}

function pending(plot) {
  return !plot.deferred && plot.human.includes(null);
}

function nextReviewStep() {
  if (page + 1 < el("page").length) {
    return {label:"Continue to next batch", go:() => showPage(page + 1)};
  }
  const index = plots.findIndex(pending);
  if (index >= 0) {
    return {label:"Continue to pending plots", go:() => showPage(Math.floor(index / pageSize), plots[index].id)};
  }
  const held = plots.find(plot => plot.deferred);
  if (held) {
    return {label:"Review set-aside plots", go:() => location.assign("annual-review.html?plot=" + encodeURIComponent(held.id))};
  }
  return {label:"Review complete"};
}

function refreshActions() {
  const selected = cards.filter(card => pending(card.plot));
  const waiting = selected.filter(card => card.images.some(img => !img.complete || !img.naturalWidth));
  const count = selected.length;
  const continuation = count ? null : nextReviewStep();
  el("approve").disabled = busy || waiting.length > 0 || (continuation !== null && !continuation.go);
  el("approve").textContent = continuation ? continuation.label
    : "Approve " + count + (count === 1 ? " plot" : " plots") + (page + 1 < el("page").length ? " & continue" : "");
  el("selection").textContent = busy ? "Saving…" : waiting.length
    ? "Waiting for photos on " + waiting.length + (waiting.length === 1 ? " plot." : " plots.")
    : count ? "Plots " + el("page").selectedOptions[0].text + " · ready to approve" : "No pending labels selected on this page.";
  el("page").disabled = busy;
  el("view").disabled = busy;
  el("previous").disabled = busy || page === 0;
  el("next").disabled = busy || page + 1 >= el("page").length;
  el("deferred").disabled = busy || el("deferred").length <= 1;
  for (const card of cards) card.checkbox.disabled = busy;
  keyboard.refresh();
}

function refreshProgress() {
  const deferred = plots.filter(p => p.deferred);
  const reviewed = plots.filter(p => !p.human.includes(null)).length;
  el("progress").textContent = reviewed + " of " + plots.length + " plots have both labels saved";
  el("deferred").replaceChildren(new Option("Set aside (" + deferred.length + ")", ""),
    ...deferred.map(plot => new Option(plot.address, plot.id)));
}

function fail(message) {
  el("work").hidden = true;
  el("status").textContent = message;
  el("reload").hidden = false;
  busy = false;
}

function makeCard(plot, position) {
  const article = node("article");
  article.id = plot.id;
  article.dataset.deferred = plot.deferred;
  article.tabIndex = -1;
  const heading = node("h2", (position + 1) + ". " + plot.address);
  const location = node("p", plot.neighborhood + " · Block group " + plot.group, "location");
  const photos = node("div", null, "photos");
  const view = el("view").value;
  photos.append(photo(plot, plot.onset - 1, "Before", plot.model[0], plot.human[0], view, refreshActions),
    photo(plot, plot.onset, "Onset", plot.model[1], plot.human[1], view, refreshActions));
  if (plot.housing > plot.onset) photos.append(photo(plot, plot.housing, "Housing", "R", null, view, refreshActions));
  const controls = node("div", null, "controls");
  const label = node("label");
  const checkbox = node("input");
  checkbox.type = "checkbox";
  checkbox.checked = plot.deferred;
  label.append(checkbox, " Set aside");
  checkbox.onchange = async () => {
    busy = true;
    refreshActions();
    try {
      const result = await api("defer", {plot_id:plot.id, deferred:checkbox.checked}, token);
      plot.deferred = result.deferred;
      article.dataset.deferred = result.deferred;
      refreshProgress();
      const nextPlot = cards.slice(cards.indexOf(card) + 1).find(c => !c.plot.deferred);
      keyboardRows(plot.deferred && keyboard.current?.plot === plot ? nextPlot?.years[0] : keyboard.current);
    } catch {
      fail("Could not confirm this change. Reload the batch to see which plots are set aside.");
    } finally {
      busy = false;
      refreshActions();
      if (!el("work").hidden) {
        if (keyboard.current) keyboard.activate(keyboard.current, true);
        else el("approve").focus();
      }
    }
  };
  const detail = node("a", "View history / edit labels");
  detail.href = "atlas.html?" + new URLSearchParams({review:"switchers", edit:"1", plot:plot.id, year:plot.onset});
  const annual = node("a", "Review all 16 years");
  annual.href = "annual-review.html?plot=" + encodeURIComponent(plot.id);
  controls.append(label, detail, annual);
  const info = node("div", null, "plot-info");
  info.append(heading, location, controls);
  article.append(info, photos);
  const card = {plot, article, checkbox, images:[...photos.querySelectorAll("img")]};
  card.years = [0, 1].map(slot => {
    const year = plot.onset - 1 + slot;
    return {card, plot, slot, year, frame:photos.children[slot], getState:() => plot.human[slot],
      title:year + " · " + plot.address};
  });
  return card;
}

function showPage(index, focusId) {
  page = index;
  el("page").value = String(page);
  history.replaceState(null, "", "?page=" + (page + 1));
  const start = page * pageSize;
  cards = plots.slice(start, start + pageSize).map((plot, i) => makeCard(plot, start + i));
  el("cards").replaceChildren(...cards.map(card => card.article));
  keyboardRows(cards.find(card => card.plot.id === focusId && !card.plot.deferred)?.years[0]);
  refreshProgress();
  refreshActions();
  if (focusId) document.getElementById(focusId)?.focus();
  else {
    window.scrollTo(0, 0);
    if (keyboard.current) keyboard.current.frame.focus({preventScroll:true});
  }
}

async function load() {
  try {
    ({csrfToken:token} = await session());
    const result = await api("batch");
    plots = result.plots;
    pageSize = result.pageSize;
    if (!plots.length) throw Error("Empty roster");
    const n = Math.ceil(plots.length / pageSize);
    el("page").replaceChildren(...Array.from({length:n}, (_, i) =>
      new Option((1 + i * pageSize) + "–" + Math.min((i + 1) * pageSize, plots.length), String(i))));
    const params = new URLSearchParams(location.search);
    const at = plots.findIndex(plot => plot.id === params.get("at"));
    const requested = Number(params.get("page")) - 1;
    const firstPending = Math.max(0, plots.findIndex(pending));
    const index = at >= 0 ? Math.floor(at / pageSize) : Number.isInteger(requested) && requested >= 0 && requested < n
      ? requested : Math.floor(firstPending / pageSize);
    el("work").hidden = false;
    el("reload").hidden = true;
    el("status").textContent = "";
    showPage(index, at >= 0 ? plots[at].id : null);
    publication();
  } catch {
    fail("The private queue could not be opened. Use Open private reviewer on the research computer, then reload.");
  }
}

let publicationTimer;
function schedulePublication() {
  clearTimeout(publicationTimer);
  publicationTimer = setTimeout(publication, 450);
}
function publication() {
  clearTimeout(publicationTimer);
  showPublication(el("publication"), token, states, () => !el("work").hidden, async () => {});
}

el("previous").onclick = () => showPage(page - 1);
el("next").onclick = () => showPage(page + 1);
el("page").onchange = event => showPage(Number(event.target.value));
el("view").onchange = () => showPage(page);
el("deferred").onchange = event => {
  if (event.target.value) location.assign("annual-review.html?plot=" + encodeURIComponent(event.target.value));
};
el("reload").onclick = load;
el("approve").onclick = async () => {
  if (el("approve").disabled) return;
  const items = [];
  for (const {plot} of cards.filter(card => pending(card.plot))) {
    plot.human.forEach((state, i) => {
      if (!state) items.push({plot_id:plot.id, year:plot.onset - 1 + i, state:plot.model[i]});
    });
  }
  if (!items.length) {
    el("status").textContent = "";
    nextReviewStep().go?.();
    return;
  }
  busy = true;
  refreshActions();
  try {
    const receipt = await api("approve", {page, items}, token);
    const result = await api("batch");
    plots = result.plots;
    el("status").textContent = "Saved " + receipt.years + " comparison-year " + (receipt.years === 1 ? "label" : "labels")
      + " across " + receipt.plots + (receipt.plots === 1 ? " plot." : " plots.");
    busy = false;
    showPage(Math.min(page + 1, el("page").length - 1));
    publication();
  } catch (error) {
    fail(error.status === 409 ? "The batch changed in another tab. Reload to review the current labels."
      : "Could not confirm the approval. Reload to see the saved labels before retrying.");
  }
};
window.addEventListener("beforeunload", event => {
  if (busy) { event.preventDefault(); event.returnValue = true; }
});
window.addEventListener("pageshow", event => { if (event.persisted) load(); });
load();
