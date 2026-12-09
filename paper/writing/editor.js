"use strict";

const $ = (id) => document.getElementById(id);
const make = (tag, cls, text) => {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text != null) el.textContent = text;
  return el;
};
const Delta = Quill.import("delta");
const Embed = Quill.import("blots/embed");
const clipboard = Quill.import("modules/clipboard");

class ReferenceToken extends Embed {
  static blotName = "reference";
  static tagName = "span";
  static className = "ref-token";
  static create(value) {
    const node = super.create();
    node.dataset.value = JSON.stringify(value);
    node.classList.add("token-" + value.kind);
    node.setAttribute("title", value.detail || value.raw);
    node.textContent = value.label;
    return node;
  }
  static value(node) { return JSON.parse(node.dataset.value); }
}
class TextClipboard extends clipboard {
  onCopy(range) {
    const data = super.onCopy(range);
    data.text = this.quill.getContents(range).ops.map(op => typeof op.insert === "string" ? op.insert : op.insert.reference.label).join("");
    return data;
  }
  onCaptureCopy(event, cut = false) {
    const range = this.quill.getSelection();
    if (range && !event.defaultPrevented && event.clipboardData) {
      const source = markdownLines(this.quill.getContents(range)).join("\n");
      event.clipboardData.setData("application/x-quarto-prose", source);
    }
    super.onCaptureCopy(event, cut);
  }
  onCapturePaste(event) {
    this.sourceText = event.clipboardData?.getData("application/x-quarto-prose");
    try { super.onCapturePaste(event); }
    finally { this.sourceText = null; }
  }
  convert({text}) {
    if (!this.sourceText) return new Delta().insert(text || "");
    let data = new Delta();
    this.sourceText.split("\n").forEach((line, i) => {
      if (i) data.insert("\n");
      data = data.concat(inline(line));
    });
    return data;
  }
}
Quill.register(ReferenceToken);
Quill.register("modules/clipboard", TextClipboard, true);

let manuscript, activeEditor, saveTimer, sending = false, conflict = false;
const groups = [], sections = [];
const outline = $("outline"), paper = $("paper"), workspace = $("workspace");
let activeSection = null, displayNumber = 0;

function closing(text, start, left, right) {
  let depth = 0;
  for (let i = start; i < text.length; i++) {
    if (text[i] === "\\") { i++; continue; }
    if (text[i] === left) depth++;
    if (text[i] === right && --depth === 0) return i;
  }
  return -1;
}
function citeLabel(key) {
  return (manuscript.citations?.[key] || key).replace(/\s*\((\d{4}[a-z]?)\)$/u, " $1");
}

// Preserve the original spelling of Quarto tokens. Render them as inline objects
// so selecting, moving or undoing a reference retains its exact source.
function inline(text) {
  const result = new Delta();
  function token(raw, kind, label, detail) {
    result.insert({reference:{raw, kind, label, detail:detail || raw}});
  }
  let i = 0;
  while (i < text.length) {
    const rest = text.slice(i);
    if (rest.startsWith("^[") || rest.startsWith("[")) {
      const foot = rest[0] === "^";
      const open = i + Number(foot), end = closing(text, open, "[", "]");
      if (end !== -1) {
        const inner = text.slice(open + 1, end);
        const next = text[end + 1];
        let last = end;
        if (next === "(" || next === "{") {
          const close = closing(text, end + 1, next, next === "(" ? ")" : "}");
          if (close !== -1) last = close;
        }
        const raw = text.slice(i, last + 1);
        if (foot) token(raw, "footnote", "†", inner);
        else if (/^-?@/.test(inner)) {
          const label = inner.replace(/(-?)@([\w:-]+)/g, (_, suppress, key) => {
            const full = citeLabel(key);
            return suppress ? (full.match(/\d{4}[a-z]?/) || [full])[0] : full;
          });
          token(raw, "citation", "(" + label + ")", raw);
        } else if (last !== end) {
          token(raw, inner.startsWith("**") ? "strong" : "link", inner.replace(/\*\*/g, ""));
        } else { result.insert(raw); }
        i = last + 1;
        continue;
      }
    }
    const key = /^@([A-Za-z][\w:-]*)/.exec(rest);
    if (key) {
      const id = key[1], crossref = manuscript.crossrefs?.[id];
      const label = crossref || citeLabel(id).replace(/ (\d{4}[a-z]?)$/, " ($1)");
      token(key[0], crossref ? "link" : "citation", label, manuscript.references?.[id]);
      i += key[0].length;
      continue;
    }
    const style = /^(\*\*\*|\*\*|\*|_)(?=\S)(.+?)\1/u.exec(rest);
    if (style) {
      const marks = style[1] === "***" ? {bold:true, italic:true} : style[1] === "**" ? {bold:true} : {italic:true};
      result.insert(style[2], marks);
      i += style[0].length;
      continue;
    }
    if (text.charCodeAt(i) === 96) {
      const end = text.indexOf(String.fromCharCode(96), i + 1);
      if (end !== -1) {
        token(text.slice(i, end + 1), "code", text.slice(i + 1, end));
        i = end + 1;
        continue;
      }
    }
    if (rest.startsWith("\\") && rest.length > 1 && /[\\$*_{}\[\]]/.test(rest[1])) {
      token(rest.slice(0, 2), "literal", rest[1]);
      i += 2;
      continue;
    }
    const plain = /^[^@[\]^*_\\\x60]+/u.exec(rest);
    const chars = plain ? plain[0] : text[i];
    result.insert(chars);
    i += chars.length;
  }
  return result;
}

function markdownLines(delta) {
  const lines = [""];
  for (const {insert, attributes} of delta.ops) {
    if (typeof insert !== "string") {
      lines[lines.length - 1] += insert.reference.raw;
      continue;
    }
    const mark = (attributes?.bold ? "**" : "") + (attributes?.italic ? "*" : "");
    insert.split("\n").forEach((part, index) => {
      if (index) lines.push("");
      if (!part) return;
      const middle = part.trim();
      if (mark && middle) {
        const start = part.indexOf(middle);
        lines[lines.length - 1] += part.slice(0, start) + mark + middle + mark + part.slice(start + middle.length);
      } else lines[lines.length - 1] += part;
    });
  }
  return lines;
}

function addProse(block, section) {
  const outer = make("div", "prose" + (block.number ? " numbered" : ""));
  if (block.number) outer.append(make("span", "", block.number + "."));
  const host = make("div");
  outer.append(host);
  paper.append(outer);
  const editor = new Quill(host, {theme:null, formats:["bold","italic","reference"],
    modules:{toolbar:false, history:{userOnly:true, delay:650}}});
  editor.root.spellcheck = true;
  editor.root.setAttribute("role", "textbox");
  editor.root.setAttribute("aria-multiline", "true");
  editor.root.setAttribute("aria-label", section.text + " text");
  editor.root.setAttribute("lang", "en");
  let data = new Delta();
  const originals = new Map();
  const original = block.text.replace(/\r\n/g, "\n");
  for (const para of original.split(/\n[ \t]*\n(?:[ \t]*\n)*/)) {
    const delta = inline(para.replace(/\n/g, " "));
    originals.set(markdownLines(delta)[0], para);
    data = data.concat(delta).insert("\n");
  }
  editor.setContents(data, "silent");
  editor.history.clear();
  const initial = markdownLines(editor.getContents()).slice(0,-1).join("\n\n");
  const group = {block, editor, outer, section, saved:original, value:original};
  groups.push(group);
  editor.on("selection-change", (range) => {
    if (range) { activeEditor = editor; toolbarState(); }
  });
  editor.on("text-change", () => {
    const lines = markdownLines(editor.getContents()).slice(0,-1);
    group.value = lines.join("\n\n") === initial ? original : lines.map(s => originals.get(s) ?? s).join("\n\n");
    clearTimeout(saveTimer);
    if (!conflict) saveTimer = setTimeout(save, 1400);
    updateStatus();
    toolbarState();
  });
}

function readable(target, text) {
  for (const op of inline(text).ops) {
    if (typeof op.insert !== "string") {
      const v = op.insert.reference;
      const tag = make("span", "ref-token token-" + v.kind, v.label);
      tag.dataset.value = JSON.stringify(v);
      target.append(tag);
    } else if (op.attributes?.bold || op.attributes?.italic) {
      target.append(make(op.attributes.bold ? "strong" : "em", "", op.insert));
    } else target.append(document.createTextNode(op.insert));
  }
}
function addTable(text) {
  const wrap = make("div", "table-wrap"), table = make("table");
  const rows = text.trim().split(/\r?\n/);
  for (const [index, line] of rows.entries()) {
    if (!line.startsWith("|") || /^\|[\s:|\-]+\|?$/.test(line)) continue;
    const row = table.insertRow();
    for (const cell of line.replace(/^\||\|$/g, "").split("|")) {
      const td = make(index ? "td" : "th");
      for (const [i, part] of cell.trim().split(/<br\s*\/?>/i).entries()) {
        if (i) td.append(make("br"));
        const img = /^!\[([^\]]*)\]\(([^)]+)\)/.exec(part);
        if (img) td.append(exhibitImage(img[2], img[1])); else readable(td, part);
      }
      row.append(td);
    }
  }
  wrap.append(table);
  paper.append(wrap);
}
function exhibitImage(path, alt) {
  const img = make("img");
  img.alt = alt;
  img.loading = "lazy";
  img.src = "/asset/" + path.split("/").map(encodeURIComponent).join("/");
  return img;
}

function draw() {
  $("title").textContent = manuscript.title;
  $("author").textContent = manuscript.author || "";
  let section;
  for (const block of manuscript.nodes) {
    if (block.kind === "heading") {
      const heading = make("h" + Math.min(6, block.level+1), "heading level" + block.level, block.text);
      heading.id = "section-" + sections.length;
      section = {...block, heading, id:heading.id};
      sections.push(section);
      paper.append(heading);
    } else if (block.kind === "prose") {
      addProse(block, section);
    } else if (block.kind === "figure") {
      const figure = make("figure"), caption = make("figcaption");
      readable(caption, "Figure " + (++displayNumber) + ". " + block.text);
      figure.append(exhibitImage(block.path, block.alt), caption);
      paper.append(figure);
    } else if (block.kind === "table") addTable(block.text);
    else if (block.kind === "references") {
      const list = make("div", "reference-list");
      for (const ref of Object.values(manuscript.references || {})) list.append(make("p", "", ref));
      paper.append(list);
    } else {
      const p = make("p", block.kind === "caption" ? "caption" : "locked-text");
      readable(p, block.text);
      paper.append(p);
    }
  }
  drawOutline();
}

function go(section, target = section.heading) {
  if (matchMedia("(max-width:720px)").matches) setOutline(false);
  target.scrollIntoView({block:"start"});
  setActive(section);
}
function navLink(section, cls = "", snippet = "", target = section.heading) {
  const link = make("a", cls, section.text);
  link.href = "#" + section.id;
  link.dataset.section = section.id;
  if (snippet) link.append(make("span", "result-snippet", snippet));
  link.onclick = (event) => { event.preventDefault(); go(section, target); };
  return link;
}
function drawOutline() {
  outline.replaceChildren();
  const query = $("search").value.trim().toLowerCase();
  if (query) {
    for (const section of sections) {
      const match = groups.filter(g => g.section === section)
        .flatMap(g => Array.from(g.editor.root.children)).find(p => p.textContent.toLowerCase().includes(query));
      if (!match && !section.text.toLowerCase().includes(query)) continue;
      const start = match ? Math.max(0, match.textContent.toLowerCase().indexOf(query)-28) : 0;
      outline.append(navLink(section, "", match ? match.textContent.slice(start,start+92) : "", match || section.heading));
    }
    if (!outline.childElementCount) outline.append(make("p", "result-snippet", "No matches"));
    return;
  }
  let parent = outline;
  sections.forEach((section, index) => {
    if (section.level === 1 || index === 0) {
      parent = outline;
      if (sections[index+1]?.level > section.level) {
        const details = make("details"), summary = make("summary");
        const arrow = make("span", "fold", "▸");
        arrow.setAttribute("aria-hidden","true");
        summary.append(navLink(section),arrow);
        details.append(summary);
        outline.append(details);
        parent = details;
        return;
      }
    }
    parent.append(navLink(section, section.level === 3 ? "sub deep" : parent === outline ? "" : "sub"));
  });
  if (activeSection) setActive(activeSection);
}
function setActive(section) {
  activeSection = section;
  $("file-name").textContent = section.file;
  for (const link of outline.querySelectorAll("a")) {
    const current = link.dataset.section === section.id;
    link.classList.toggle("current", current);
    if (current) {
      link.setAttribute("aria-current", "location");
      if (link.closest("details") && !link.closest("summary")) link.closest("details").open = true;
    } else link.removeAttribute("aria-current");
  }
}
function setOutline(open) {
  document.body.classList.toggle("no-outline", !open);
  $("toggle-outline").setAttribute("aria-expanded", String(open));
}

function dirty() { return groups.filter(g => g.value !== g.saved); }
function updateStatus(error = false) {
  if (error || conflict) { $("status").textContent = "Save needs attention"; $("status").dataset.state = "error"; }
  else {
    const state = sending ? "Saving…" : dirty().length ? "Unsaved edits" : "Saved locally";
    $("status").textContent = state;
    $("status").dataset.state = state === "Saved locally" ? "saved" : "";
  }
  $("save").disabled = sending || conflict || !dirty().length;
}
async function save() {
  clearTimeout(saveTimer);
  if (sending || conflict || !dirty().length) return;
  sending = true;
  updateStatus();
  let failed = false;
  try {
    for (const file of new Set(dirty().map(g => g.block.file))) {
      const batch = dirty().filter(g => g.block.file === file).sort((a,b) => a.block.start-b.block.start);
      if (!batch.length) continue;
      const changes = batch.map(g => ({start:g.block.start, end:g.block.end, text:g.value}));
      const response = await fetch("/api/save", {method:"POST", headers:{"Content-Type":"application/json","X-Editor-Token":manuscript.token},
        body:JSON.stringify({file, revision:manuscript.revisions[file], changes})});
      const result = await response.json();
      if (!response.ok) {
        conflict = response.status === 409;
        throw new Error(result.error || "Could not save.");
      }
      manuscript.revisions[file] = result.revision;
      for (const g of groups.filter(g => g.block.file === file)) {
        const start = g.block.start;
        const offset = result.shifts.filter(s => s.start < start).reduce((n,s) => n+s.length-(s.end-s.start), 0);
        const own = result.shifts.find(s => s.start === start);
        g.block.start += offset;
        g.block.end = own ? g.block.start + own.length : g.block.end + offset;
      }
      batch.forEach((g,i) => { g.saved = changes[i].text; });
    }
    $("problem").hidden = true;
  } catch (err) {
    failed = true;
    $("problem").querySelector("span").textContent = err.message + (conflict ? " Download your edits before reopening." : " Your text is still here. Choose Save to retry.");
    $("problem").hidden = false;
  } finally {
    sending = false;
    updateStatus(failed);
    if (!failed && dirty().length) saveTimer = setTimeout(save, 200);
  }
}

function toolbarState() {
  const format = activeEditor?.getSelection() && activeEditor.getFormat();
  for (const id of ["bold","italic"]) $(id).setAttribute("aria-pressed", String(Boolean(format?.[id])));
}
for (const id of ["undo","redo","bold","italic"]) {
  $(id).onmousedown = e => e.preventDefault();
  $(id).onclick = () => {
    if (!activeEditor) return;
    activeEditor.focus();
    if (id === "undo" || id === "redo") activeEditor.history[id]();
    else activeEditor.format(id, !activeEditor.getFormat()[id], "user");
    toolbarState();
  };
}
$("save").onclick = save;
$("download").onclick = () => {
  const body = dirty().map(g => "## " + g.section.text + "\n\n" + g.value).join("\n\n");
  const url = URL.createObjectURL(new Blob([body],{type:"text/plain;charset=utf-8"}));
  const a = make("a"); a.href=url; a.download="unsaved-manuscript-edits.md"; a.click();
  setTimeout(() => URL.revokeObjectURL(url),1000);
};
$("toggle-outline").onclick = () => setOutline(document.body.classList.contains("no-outline"));
$("search").oninput = drawOutline;
$("search").onkeydown = event => { if (event.key === "Escape") { $("search").value=""; drawOutline(); } };
document.addEventListener("keydown", event => {
  if (!(event.ctrlKey || event.metaKey)) return;
  if (event.key.toLowerCase() === "s") { event.preventDefault(); save(); }
  if (event.key.toLowerCase() === "k") { event.preventDefault(); setOutline(true); $("search").focus(); $("search").select(); }
});
window.addEventListener("beforeunload", event => { if (dirty().length || sending) { event.preventDefault(); event.returnValue = ""; } });
let frame = 0;
workspace.addEventListener("scroll", () => {
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    const top = workspace.getBoundingClientRect().top + 60;
    const current = sections.findLast(s => s.heading.getBoundingClientRect().top <= top) || sections[0];
    if (current && current !== activeSection) setActive(current);
  });
});
paper.addEventListener("click", event => {
  const node = event.target.closest(".ref-token");
  if (!node) return;
  const v = JSON.parse(node.dataset.value);
  if (v.kind === "literal") return;
  $("reference").querySelector("h2").textContent = v.kind === "footnote" ? "Footnote" : v.label;
  $("reference").querySelector("p").textContent = v.detail;
  $("reference").showModal();
});
$("close-reference").onclick = () => $("reference").close();
async function openManuscript() {
  const response = await fetch("/api/manuscript");
  if (!response.ok) throw new Error("Could not open the manuscript.");
  manuscript = await response.json();
  draw();
  if (matchMedia("(max-width:720px)").matches) setOutline(false);
  setActive(sections[0]);
  updateStatus();
}
openManuscript().catch(error => { $("status").textContent = error.message; });
