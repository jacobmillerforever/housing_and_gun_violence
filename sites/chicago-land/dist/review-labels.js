// This module is loaded only by an explicit owner-review link.
const buffers = new Map();
const writes = new Map();
let sessionRequest;
let afterAdvance = "";
let publishing;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, action) {
  const node = element("button", text);
  node.type = "button";
  node.onclick = action;
  return node;
}

export async function api(path, payload, csrfToken) {
  const options = {cache:"no-store", credentials:"same-origin", redirect:"error"};
  if (payload !== undefined) Object.assign(options, {
    method:"POST", headers:{"Content-Type":"application/json", "X-Editor-CSRF":csrfToken},
    body:JSON.stringify(payload)
  });
  const response = await fetch("/__editor/" + path, options);
  if (!response.ok) {
    const error = new Error("Private label request failed");
    error.status = response.status;
    if ([401, 403].includes(error.status)) sessionRequest = undefined;
    throw error;
  }
  return response.json();
}

export function session() {
  if (!sessionRequest) sessionRequest = api("session").then(result => {
    if (!result.editor || !result.csrfToken) throw new Error("Owner session required");
    return result;
  }).catch(error => { sessionRequest = undefined; throw error; });
  return sessionRequest;
}

function dirty(edit) {
  return edit.state !== edit.originalState || edit.note !== edit.originalNote;
}

// Keep unfinished edits in this tab if the owner uses the parcel list or browser history.
window.addEventListener("beforeunload", event => {
  if (publishing || writes.size || [...buffers.values()].some(edits => [...edits.values()].some(dirty))) {
    event.preventDefault();
    event.returnValue = true;
  }
});

export async function attachEditor({plot, onset, states, status, frames, dialog, isCurrent, next}) {
  const path = "plots/" + encodeURIComponent(plot);
  const years = [onset - 1, onset];
  let saved, csrfToken;
  let saving = false;
  let conflict = false;
  const editors = [];
  const edits = buffers.get(plot) || new Map();
  const actions = element("div", undefined, "lot-draft-buttons");
  const message = element("p");
  message.setAttribute("role", "status");
  const publish = element("div", undefined, "lot-publish");
  const save = button("Save draft", () => commit(false));
  const advance = button("Save & next parcel", () => commit(true));
  save.className = "lot-save";
  advance.className = "lot-save";
  const reload = button("Discard edits and reload", () => {
    edits.clear();
    buffers.delete(plot);
    load();
  });
  reload.hidden = true;
  actions.append(save);
  if (next) actions.append(advance);
  actions.append(reload);
  status.removeAttribute("role");

  function refreshActions() {
    const changed = [...edits.values()].filter(dirty);
    const canSave = changed.length && changed.every(edit => states[edit.state]) && !saving && !conflict;
    actions.hidden = !edits.size && !conflict;
    save.disabled = advance.disabled = !canSave;
    save.textContent = changed.length > 1 ? "Save drafts" : "Save draft";
    reload.hidden = !conflict;
  }

  function renderYear(index) {
    const year = years[index], host = editors[index], draft = saved.get(year), edit = edits.get(year);
    const summary = draft
      ? (draft.version === draft.published_version ? "Published human label" : "Private draft") + " · " + states[draft.state][0]
      : "Human label";
    host.replaceChildren(element("p", summary, "lot-human-state"));
    if (!edit) {
      const start = button("Edit " + year, () => {
        edits.set(year, {
          year, state:draft?.state || "", note:draft?.note || "", version:draft?.version || 0,
          originalState:draft?.state || "", originalNote:draft?.note || ""
        });
        buffers.set(plot, edits);
        renderYear(index);
        refreshActions();
        host.querySelector("select").focus({preventScroll:true});
      });
      start.disabled = saving;
      host.append(start);
      return;
    }
    const stateLabel = element("label", "Label for " + year);
    const select = element("select");
    select.setAttribute("aria-label", stateLabel.textContent);
    select.add(new Option("Choose a label", ""));
    for (const [code, [name]] of Object.entries(states)) select.add(new Option(name, code));
    select.value = edit.state;
    select.onchange = () => { edit.state = select.value; refreshActions(); };
    stateLabel.append(select);
    const noteLabel = element("label", "Note (optional)");
    const note = element("textarea");
    note.rows = 2;
    note.maxLength = 2000;
    note.value = edit.note;
    note.oninput = () => { edit.note = note.value; refreshActions(); };
    noteLabel.append(note);
    const cancel = button("Cancel", () => {
      edits.delete(year);
      if (!edits.size) buffers.delete(plot);
      renderYear(index);
      refreshActions();
      host.querySelector("button").focus({preventScroll:true});
    });
    select.disabled = note.disabled = cancel.disabled = saving;
    host.append(stateLabel, noteLabel, cancel);
  }

  async function commit(move) {
    const changes = [...edits.values()].filter(dirty);
    if (saving || conflict || !changes.length || changes.some(e => !states[e.state])) return;
    saving = true;
    refreshActions();
    years.forEach((_, i) => renderYear(i));
    message.textContent = "Saving private draft…";
    const labels = changes.map(({year,state,note,version}) => ({year,state,note,version}));
    const request = api(path, {labels}, csrfToken);
    writes.set(plot, request);
    try {
      const data = await request;
      saved = new Map(data.labels.map(label => [label.year, label]));
      edits.clear();
      buffers.delete(plot);
      if (!isCurrent()) return;
      const receipt = "Saved private " + (labels.length === 1 ? "draft" : "drafts") + " for " + labels.map(l => l.year).join(" and ") + ".";
      if (move && next) {
        afterAdvance = receipt;
        next();
        return;
      }
      message.textContent = receipt;
      showPublication(publish, csrfToken, states, isCurrent, refreshAfterPublish);
    } catch (error) {
      if (!isCurrent()) return;
      conflict = error.status === 409;
      message.textContent = conflict
        ? "A newer version was saved elsewhere. Discard these edits and reload the saved labels before editing again."
        : (error.status === 403 || error.status === 401)
          ? "Your owner session has ended. Reopen the private owner link to save."
          : "Could not confirm the save. Your edits are still here. Try saving again.";
    } finally {
      writes.delete(plot);
      saving = false;
      if (isCurrent()) {
        years.forEach((_, i) => renderYear(i));
        refreshActions();
      }
    }
  }

  async function refreshAfterPublish() {
    const data = await api(path);
    if (!isCurrent()) return;
    saved = new Map(data.labels.map(label => [label.year, label]));
    years.forEach((_, i) => renderYear(i));
  }

  async function load() {
    try {
      ({csrfToken} = await session());
    } catch {
      if (!isCurrent()) return;
      status.replaceChildren(element("p", "Open the private owner link to edit labels."), button("Retry owner access", load));
      return;
    }
    try {
      // If Back returns here during a save, wait for the server's answer before reading.
      await writes.get(plot)?.catch(() => {});
      const data = await api(path);
      if (!isCurrent()) return;
      saved = new Map(data.labels.map(label => [label.year, label]));
      conflict = [...edits.values()].some(edit => edit.version !== (saved.get(edit.year)?.version || 0));
      status.replaceChildren(actions, message, publish);
      message.textContent = conflict ? "A newer version of a label is available. Reload to see it." : afterAdvance;
      afterAdvance = "";
      dialog.classList.add("lot-owner");
      years.forEach((_, index) => {
        if (!editors[index]) {
          editors[index] = element("div", undefined, "lot-year-editor");
          editors[index].dataset.ownerEditor = "";
          frames[index].append(editors[index]);
        }
        renderYear(index);
      });
      refreshActions();
      showPublication(publish, csrfToken, states, isCurrent, refreshAfterPublish);
    } catch {
      if (isCurrent()) status.replaceChildren(element("p", "Saved labels could not be loaded."), button("Retry labels", load));
    }
  }
  await load();
}

export async function showPublication(host, csrfToken, states, current, refreshLabels, receipt = "") {
  // A save can refresh this panel while an earlier count request is still in flight.
  const panel = element("div");
  host.replaceChildren(panel);
  const message = element("p", receipt);
  message.setAttribute("role", "status");
  const live = () => current() && panel.parentNode === host;
  const refresh = () => showPublication(host, csrfToken, states, current, refreshLabels);
  async function waitForPublication(request) {
    panel.replaceChildren(message);
    message.textContent = "Building the private dataset release…";
    try {
      const release = await request;
      if (!live()) return;
      const count = release.count;
      const confirmation = "Recorded " + count + (count === 1 ? " human label" : " human labels") + " in private release " + release.release_id + ". "
        + release.included_count + " included in the datasets. " + release.held_count + " held for review.";
      await showPublication(host, csrfToken, states, current, refreshLabels, confirmation);
      await refreshLabels().catch(() => {});
    } catch (error) {
      if (!live()) return;
      panel.replaceChildren(message, button("Reload drafts", refresh));
      message.textContent = error.status === 409
        ? "A saved draft changed. Reload drafts and review the updated list before publishing."
        : "Could not confirm publication. Reload drafts to check their status.";
    }
  }
  if (publishing) return waitForPublication(publishing);
  try {
    const data = await api("drafts");
    if (!live()) return;
    const pending = data.labels.filter(label => label.version > (label.published_version || 0));
    const details = element("details");
    const heading = element("summary", "Publish drafts (" + pending.length + ")");
    details.append(heading);
    if (pending.length) {
      const text = element("p", "Create a private training, validation and test dataset release with these saved human labels?");
      const list = element("ul");
      for (const label of pending) {
        list.append(element("li", label.plot_id + " · " + label.year + " · " + states[label.state][0]));
      }
      const submit = button("Publish " + pending.length + (pending.length === 1 ? " label" : " labels"), () => {
        const items = pending.map(({plot_id, year, version}) => ({plot_id, year, version}));
        publishing = api("publish", {items}, csrfToken).finally(() => { publishing = undefined; });
        return waitForPublication(publishing);
      });
      const cancel = button("Cancel", () => { details.open = false; heading.focus(); });
      details.append(text, list, submit, cancel);
    } else details.append(element("p", "There are no private drafts to publish."));
    panel.append(message, details);
  } catch {
    if (live()) panel.replaceChildren(message, element("p", "The list of private drafts is unavailable."), button("Reload drafts", refresh));
  }
}
