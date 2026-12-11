"""Render the shared website navigation as ordinary HTML links."""

from html import escape
from pathlib import Path


DIST = Path(__file__).resolve().parent / "dist"
REPOSITORY = "https://github.com/jacobmillerforever/housing_and_gun_violence"
# Set this to the website-relative deck URL when the slides are ready to share.
SLIDES_URL = None
START = "<!-- site-nav:start -->"
END = "<!-- site-nav:end -->"


def navigation(page, prefix=""):
    if page == "home":
        links = [("Read the paper", "paper/"), ("Explore the map", "atlas.html"),
                 ("Review vacant-to-housing plots", "atlas.html?review=switchers")]
        if SLIDES_URL:
            links.append(("Slides", SLIDES_URL))
        links.append(("GitHub", REPOSITORY))
        return "\n".join([
            START, '<nav class="study-links" aria-label="Explore the study">',
            *(f'  <a href="{escape(url, quote=True)}">{label}</a>' for label, url in links),
            '</nav>', END,
        ])
    links = [("paper", "Paper", "paper/"), ("atlas", "Interactive map", "atlas.html"),
             ("review", "Parcel review", "atlas.html?review=switchers")]
    if SLIDES_URL:
        links.append(("slides", "Slides", SLIDES_URL))

    anchors = []
    for key, label, url in links:
        current = ' aria-current="page"' if page == key else ""
        anchors.append(f'<a href="{escape(prefix + url, quote=True)}" data-section="{key}"{current}>{label}</a>')
    anchors.append(f'<a href="{REPOSITORY}" aria-label="GitHub research repository">GitHub <span aria-hidden="true">↗</span></a>')
    return "\n".join([
        START,
        f'<header class="folio-mast" data-page="{page}">',
        f'  <a class="folio-brand" href="{prefix or "./"}" aria-label="After Infill home">After Infill</a>',
        '  <nav class="folio-nav" aria-label="Site navigation">',
        *("    " + anchor for anchor in anchors),
        '  </nav>',
        '</header>',
        END,
    ])


def update_header(path, page, prefix=""):
    source = path.read_text(encoding="utf-8")
    if source.count(START) != 1 or source.count(END) != 1:
        raise ValueError(f"Missing unique site-navigation markers in {path}")
    before, marked = source.split(START)
    _, after = marked.split(END)
    result = before + navigation(page, prefix) + after
    if result != source:
        path.write_text(result, encoding="utf-8")


if __name__ == "__main__":
    update_header(DIST / "index.html", "home")
    update_header(DIST / "atlas.html", "atlas")
    update_header(DIST / "paper" / "index.html", "paper", "../")
    update_header(DIST / "paper" / "replication" / "Switcher plots.html", "directory", "../../")
