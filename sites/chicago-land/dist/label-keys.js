import {states} from "./inspector.js";
import {node} from "./review-photos.js";

// Order used by the original site-state labeling desk.
const codes = ["R", "N", "B", "C", "A", "Y", "O", "V"];
const names = ["Housing", "Nonresidential", "Unknown building", "Construction / demolition",
  "Accessory", "Side yard", "Other open land", "Vacant"];

export function labelKeys(toolbar, {choose, end, enter, setAside, locked}) {
  const target = node("strong");
  target.setAttribute("aria-live", "polite");
  const buttons = codes.map((code, i) => {
    const button = node("button");
    button.type = "button";
    button.title = states[code][0];
    button.setAttribute("aria-keyshortcuts", String(i + 1));
    button.append(node("kbd", String(i + 1)), names[i]);
    button.onclick = () => apply(code);
    return button;
  });
  const keys = node("div", null, "state-keys");
  keys.append(...buttons);
  toolbar.append(target, keys);

  let rows = [], current, writing = false, manualScroll = false;
  function activate(row, scroll = false) {
    current?.frame.classList.remove("key-target");
    current?.frame.removeAttribute("aria-current");
    current = row;
    if (row) {
      row.frame.classList.add("key-target");
      row.frame.setAttribute("aria-current", "true");
      if (scroll) {
        manualScroll = false;
        row.frame.focus({preventScroll:true});
        const box = row.frame.getBoundingClientRect();
        const bottom = document.querySelector(".save-bar").getBoundingClientRect().top;
        if (box.top < toolbar.getBoundingClientRect().bottom || box.bottom > bottom) {
          row.frame.scrollIntoView({block:"center", behavior:"instant"});
        }
      }
    }
    target.textContent = row ? row.title : "No years to label on this page";
    refresh();
  }
  function refresh() {
    const disabled = !current || writing || locked() ||
      ![...current.frame.querySelectorAll("img")].every(img => img.complete && img.naturalWidth);
    buttons.forEach((button, i) => {
      button.disabled = disabled;
      button.setAttribute("aria-pressed", String(current?.getState() === codes[i]));
    });
  }
  function followScroll() {
    if (!manualScroll || writing || locked() || !rows.length) return;
    const top = Math.max(0, toolbar.getBoundingClientRect().bottom);
    const bottom = Math.min(innerHeight, document.querySelector(".save-bar").getBoundingClientRect().top);
    if (bottom <= top) return;
    const line = top + (bottom - top) * .40;
    const distance = row => {
      const box = row.frame.closest("article").getBoundingClientRect();
      return box.bottom <= top || box.top >= bottom ? Infinity : Math.abs((box.top + box.bottom) / 2 - line);
    };
    // The two comparison years sit side by side. Keep the selected one while
    // its parcel is under the reading line.
    let best = current, nearest = current ? distance(current) : Infinity;
    for (const row of rows) {
      const d = distance(row);
      if (d < nearest) { best = row; nearest = d; }
    }
    if (nearest < Infinity && best !== current) activate(best);
  }
  async function apply(code) {
    followScroll();
    if (!current || buttons[codes.indexOf(code)].disabled || writing || locked()) return;
    const row = current;
    const box = row.frame.querySelector(".frame").getBoundingClientRect();
    const bottom = Math.min(innerHeight, document.querySelector(".save-bar").getBoundingClientRect().top);
    if (box.bottom <= toolbar.getBoundingClientRect().bottom || box.top >= bottom) {
      activate(row, true);
      return;
    }
    writing = true;
    manualScroll = false;
    refresh();
    try {
      const ok = await choose(row, code);
      if (ok === false || row !== current) return;
      const next = rows[rows.indexOf(row) + 1];
      if (next) activate(next, true);
      else end();
    } finally {
      writing = false;
      refresh();
    }
  }
  function reset(entries, preferred) {
    for (const row of rows) {
      row.frame.onfocus = row.frame.onclick = null;
      row.frame.removeAttribute("tabindex");
    }
    rows = entries;
    for (const row of rows) {
      row.frame.tabIndex = 0;
      row.frame.setAttribute("aria-label", row.title);
      row.frame.onfocus = row.frame.onclick = event => {
        if (!writing && !locked() && !event.target.closest("button,input,select,a")) {
          manualScroll = false;
          activate(row);
        }
      };
    }
    manualScroll = false;
    activate(preferred || rows.find(row => !row.getState()) || rows[0]);
  }
  window.addEventListener("wheel", () => { manualScroll = true; }, {passive:true});
  window.addEventListener("touchmove", () => { manualScroll = true; }, {passive:true});
  window.addEventListener("pointerdown", e => {
    if (e.clientX >= document.documentElement.clientWidth) manualScroll = true;
  });
  window.addEventListener("scroll", followScroll, {passive:true});
  document.addEventListener("keydown", e => {
    if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.isComposing ||
        toolbar.closest("[hidden]") || e.target.isContentEditable ||
        e.target.closest("input,textarea,select,dialog,[role=dialog],#publication")) return;
    if (["PageDown","PageUp","Home","End"].includes(e.key)) { manualScroll = true; return; }
    const digit = /^[1-8]$/.test(e.key);
    const arrow = e.key === "ArrowUp" || e.key === "ArrowDown";
    const hold = setAside && e.key.toLowerCase() === "s";
    const submit = e.key === "Enter" && !e.target.closest("a,button,summary");
    if (!digit && !arrow && !submit && !hold) return;
    e.preventDefault();
    if (writing || locked() || e.repeat) return;
    followScroll();
    if (digit) apply(codes[Number(e.key) - 1]);
    else if (hold && current) setAside(current);
    else if (submit) enter();
    else {
      const neighbor = rows[rows.indexOf(current) + (e.key === "ArrowDown" ? 1 : -1)];
      if (neighbor) activate(neighbor, true);
    }
  });
  return {reset, refresh, activate, get current() { return current; }};
}
