import {states} from "./inspector.js";

export function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text) item.textContent = text;
  if (className) item.className = className;
  return item;
}

export function photo(plot, year, title, model, human, view, changed) {
  const frame = node("figure");
  const stack = node("div", null, "frame");
  const retry = node("button", "Retry photo");
  retry.type = "button";
  retry.hidden = true;
  const files = view === "close" ? ["close.jpg"] : ["wide.jpg", "outline.png"];
  for (const file of files) {
    const image = node("img");
    image.alt = file === "outline.png" ? "" : plot.address + " in " + year;
    image.onload = changed;
    image.onerror = () => { retry.hidden = false; changed(); };
    image.src = "/v1/plots/" + plot.id + "/" + year + "/" + file;
    stack.append(image);
  }
  retry.onclick = () => {
    retry.hidden = true;
    for (const image of stack.children) {
      if (image.complete && !image.naturalWidth) image.src = image.src;
    }
    changed();
  };
  const caption = node("figcaption");
  caption.append(node("strong", title ? year + " · " + title : String(year)), node("span", states[model][0]));
  if (human) caption.append(node("span", "Saved · " + states[human][0], "human"));
  frame.append(stack, retry, caption);
  return frame;
}
