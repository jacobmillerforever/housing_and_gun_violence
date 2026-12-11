function element(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function outcome(label, count) {
  const group = document.createElement("div");
  group.append(element("dt", label), element("dd", String(count)));
  return group;
}

export function renderShootingDetails(body, incidents, {year, source, plotAction}) {
  body.replaceChildren();
  const size = incidents.length;
  body.append(element("p", size + (size === 1 ? " shooting incident" : " shooting incidents") + " in " + year + "."));
  const cases = document.createElement("div");
  body.append(cases);
  let rendered = 0;
  const more = element("button", "Show more cases");
  more.type = "button";
  more.className = "text-link";
  function addPage() {
    const end = Math.min(size, rendered + 30);
    for (const incident of incidents.slice(rendered, end)) {
      const article = document.createElement("article");
      article.className = "shooting-case";
      const heading = element("h3", "Case number (RD) · " + incident.caseNumber);
      const place = element("p", incident.year + " · " + incident.label);
      const counts = document.createElement("dl");
      counts.append(outcome("Fatal victims", incident.fatal), outcome("Nonfatal victims", incident.nonfatal));
      if (incident.unknown > 0) counts.append(outcome("Outcome unreported", incident.unknown));
      article.append(heading, place, counts);
      cases.append(article);
    }
    rendered = end;
    more.hidden = rendered === size;
    more.textContent = "Show more cases (" + rendered + " of " + size + ")";
  }
  more.onclick = addPage;
  addPage();
  body.append(more);
  if (size) {
    body.append(element("p", "Dots use the approximate locations published by Chicago police. Cases with the same published coordinates share a marker."));
  }
  if (source) {
    const link = element("a", "Chicago Police Department victim records");
    link.href = source;
    link.target = "_blank";
    link.rel = "noopener";
    const citation = document.createElement("p");
    citation.append(link);
    body.append(citation);
  }
  if (plotAction) {
    const button = element("button", plotAction.label);
    button.type = "button";
    button.className = "text-link";
    button.onclick = plotAction.open;
    body.append(button);
  }
}
