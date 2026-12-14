import {states} from "./inspector.js";
import {api, session} from "./review-labels.js";
import {node, photo} from "./review-photos.js";
import {labelKeys} from "./label-keys.js";

const el = id => document.getElementById(id);
const pid = new URLSearchParams(location.search).get("plot");
const path = "annual/" + encodeURIComponent(pid);
let token, plot, years = [], busy = false, stale = false, finished = false;
const keyboard = labelKeys(el("label-keys"), {
  locked:() => busy || stale || el("annual").hidden,
  choose(row, code) {
    row.state = code;
    row.select.value = code;
    refresh();
  },
  end:() => el("save-history").focus(),
  enter:() => saveHistory(true)
});

function dirty() {
  return years.some(row => row.state !== (row.saved?.state || row.model));
}

function refresh() {
  const loaded = years.filter(row => row.images?.every(img => img.complete && img.naturalWidth)).length;
  el("save-history").disabled = busy || stale || loaded !== 16 || finished && !dirty();
  el("view").disabled = busy;
  for (const row of years) if (row.select) row.select.disabled = busy || stale;
  if (stale) el("message").textContent = "Labels changed in another tab. Reload saved labels before continuing.";
  else if (busy) el("message").textContent = "Saving all sixteen years…";
  else if (loaded !== 16) el("message").textContent = loaded + " of 16 photos ready";
  else if (finished && !dirty()) el("message").textContent = "All 16 years saved. This plot’s set-aside review is complete.";
  else {
    const changed = years.filter(row => row.state !== (row.saved?.state || row.model)).length;
    el("message").textContent = changed ? changed + (changed === 1 ? " changed year" : " changed years") + " · Enter to save" : "16 photos ready";
  }
  keyboard.refresh();
}

function render() {
  const selectedYear = keyboard.current?.year;
  const panels = years.map(row => {
    const article = node("article");
    const frame = photo(plot, row.year, row.year === plot.onset ? "Onset" : "", row.model,
      row.saved?.state, el("view").value, refresh);
    row.images = [...frame.querySelectorAll("img")];
    row.frame = frame;
    row.title = row.year + " · " + plot.address;
    const label = node("label", "Review label");
    const select = row.select = node("select");
    select.setAttribute("aria-label", "Review label for " + row.year);
    for (const [code, [name]] of Object.entries(states)) select.add(new Option(name, code));
    select.value = row.state;
    select.onchange = () => {
      row.state = select.value;
      keyboard.activate(row, true);
      refresh();
    };
    label.append(select);
    article.append(frame, label);
    if (row.saved?.note) article.append(node("p", row.saved.note, "location"));
    return article;
  });
  el("years").replaceChildren(...panels);
  keyboard.reset(years, years.find(row => row.year === selectedYear) || years.find(row => !row.saved) || years[0]);
  refresh();
}

async function load() {
  try {
    ({csrfToken:token} = await session());
    const data = await api(path);
    plot = data.plot;
    const saved = new Map(data.labels.map(label => [label.year, label]));
    years = data.model.map((model, i) => {
      const year = 2010 + i, label = saved.get(year);
      return {year, model, saved:label, state:label?.state || model, getState() { return this.state; }};
    });
    el("back").href = "batch-review.html?at=" + encodeURIComponent(pid);
    el("records").href = "atlas.html?" + new URLSearchParams({review:"switchers", edit:"1", plot:pid, year:plot.onset});
    el("address").textContent = plot.address;
    el("status").textContent = plot.neighborhood + " · Block group " + plot.group + " · PIN " + plot.pins.join(", ");
    el("note").textContent = data.note ? "Your note · " + data.note : "";
    el("note").hidden = !data.note;
    el("annual").hidden = false;
    el("reload").hidden = true;
    stale = false;
    render();
  } catch {
    el("status").textContent = "The annual history could not be opened. Open the private reviewer and try again.";
    el("reload").hidden = false;
  }
}

async function saveHistory(advance) {
  if (el("save-history").disabled) return;
  busy = true;
  refresh();
  const labels = years.map(({year,state,saved}) => ({year,state,version:saved?.version || 0,note:saved?.note || ""}));
  try {
    const result = await api(path, {labels}, token);
    const saved = new Map(result.labels.map(label => [label.year, label]));
    for (const row of years) row.saved = saved.get(row.year);
    finished = true;
    render();
  } catch (error) {
    stale = error.status === 409;
    el("reload").hidden = false;
    if (!stale) el("status").textContent = "Could not confirm the save. Retry or reload the saved labels.";
    return;
  } finally {
    busy = false;
    refresh();
  }
  const data = await api("batch").catch(() => null);
  const next = data?.plots.find(p => p.deferred && p.id !== pid);
  if (next) {
    el("next-held").href = "annual-review.html?plot=" + encodeURIComponent(next.id);
    el("next-held").hidden = false;
    if (advance && !dirty()) location.assign(el("next-held").href);
  } else if (advance && data && !dirty()) {
    location.assign(el("back").href);
  }
}
el("save-history").onclick = () => saveHistory(false);
el("save-history").onkeydown = e => {
  if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey) {
    e.preventDefault();
    if (!e.repeat) saveHistory(true);
  }
};
el("view").onchange = render;
el("reload").onclick = load;
window.addEventListener("beforeunload", event => {
  if (busy || dirty()) { event.preventDefault(); event.returnValue = true; }
});
load();
