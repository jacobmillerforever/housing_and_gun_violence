"""Package the rendered Quarto paper for the map's static site, without re-estimating it."""

import base64
import gzip
import hashlib
import html
import json
import re
import shutil
import struct
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, unquote_to_bytes, urlsplit
from xml.etree import ElementTree
from site_navigation import navigation


SITE = Path(__file__).resolve().parent
SOURCE = SITE.parents[1] / "paper"
DEST = SITE / "dist" / "paper"


class References(HTMLParser):
    """Collect URLs and fragment destinations from markup, skipping script text."""

    def __init__(self):
        super().__init__()
        self.urls = []
        self.ids = set()

    def handle_starttag(self, tag, attributes):
        attr = dict(attributes)
        self.urls.extend(attr[key] for key in ("src", "href") if attr.get(key))
        if "id" in attr:
            self.ids.add(attr["id"])


def write_asset(relative, data):
    path = DEST / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return relative


def local_reference(url):
    parts = urlsplit(url)
    if parts.netloc or parts.scheme or not parts.path:
        return None
    return unquote(parts.path)


def build():
    markup = (SOURCE / "paper.html").read_text(encoding="utf-8")
    original = References()
    original.feed(markup)
    # Preserve ordinary reader links, including the PDF and full-resolution lightboxes.
    for url in set(original.urls):
        rel = local_reference(url)
        if rel:
            source = (SOURCE / rel).resolve()
            source.relative_to(SOURCE)
            target = DEST / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)

    roster = Path("replication/Switcher plots.html")
    (DEST / roster.parent).mkdir(parents=True, exist_ok=True)
    # The downloadable directory links to the public domain. Its web copy
    # should open parcel histories on the same host, including a local preview.
    directory = (SOURCE / roster).read_text(encoding="utf-8")
    directory = directory.replace('href="https://afterinfill.com/atlas.html?', 'href="../../atlas.html?')
    counts = json.loads(gzip.decompress((SITE / "dist/assets/residential-counts.json.gz").read_bytes()))
    excluded = set(counts["excludedReview"])
    def directory_link(match):
        if match["pid"] in excluded:
            return match["address"]
        return match[0]

    directory = re.sub(r'<a class="parcel" href="[^"]*?&amp;plot=(?P<pid>plot_[a-f0-9]+)[^"]*">'
                       r'(?P<address>[^<]*)</a>', directory_link, directory)
    directory = directory.replace("Each address opens", "Unlinked addresses are railroad sites excluded "
                                  "from the atlas. Each linked address opens", 1)
    directory = directory.replace("</head>", '<link rel="stylesheet" href="../../site-nav.css">'
                                  '<link rel="icon" href="../../assets/mark.svg?v=paper-white" type="image/svg+xml"></head>', 1)
    directory, count = re.subn(r'<header class="directory-mast">.*?</header>',
                               lambda _: navigation("directory", "../../"), directory, count=1)
    if count != 1:
        raise ValueError("Missing standalone parcel directory masthead")
    (DEST / roster).write_bytes(directory.encode("utf-8"))

    # Reuse the figure's published filename so its image and lightbox share one request.
    images = {}
    for folder in ("exhibits", "data_construction_assets"):
        for path in (SOURCE / folder).glob("*.png"):
            images[hashlib.sha256(path.read_bytes()).digest()] = path.relative_to(SOURCE).as_posix()

    def image(match):
        data = base64.b64decode(match["payload"], validate=True)
        digest = hashlib.sha256(data)
        relative = images.get(digest.digest(), f"assets/{digest.hexdigest()[:16]}.png")
        write_asset(relative, data)
        width, height = struct.unpack(">II", data[16:24])
        return f'src="{relative}" width="{width}" height="{height}" loading="lazy" decoding="async"'

    markup = re.sub(r'src="data:image/png;base64,(?P<payload>[^"]+)"', image, markup)

    def stylesheet(match):
        data = unquote_to_bytes(match["payload"])
        path = write_asset(f"assets/{match['id']}.css", data)
        return f'href="{path}" rel="stylesheet" id="{match["id"]}"'

    markup = re.sub(
        r'href="data:text/css,(?P<payload>[^"]+)" rel="stylesheet" id="(?P<id>[\w-]+)"',
        stylesheet,
        markup,
    )

    def font_style(match):
        data = match[1].encode("utf-8")
        path = write_asset("assets/bootstrap-icons.css", data)
        return f'<link href="{path}" rel="stylesheet">'

    markup = re.sub(r'<style type="text/css">(\s*@font-face\s*\{.*?)</style>', font_style, markup, flags=re.S)

    def map_image(match):
        svg = match[0]
        # HTML mode repairs these SVG names automatically. A standalone SVG uses XML.
        svg = svg.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1)
        svg = svg.replace(" viewbox=", " viewBox=").replace("clippath", "clipPath")
        attrs = ElementTree.fromstring(svg).attrib
        path = write_asset("assets/block-group-conversions.svg", svg.encode("utf-8"))
        return (
            f'<img src="{path}" alt="{html.escape(attrs["aria-label"], quote=True)}" '
            'width="660" height="740" style="display:block;width:100%;max-width:660px;'
            'height:auto;margin:0 auto" loading="lazy" decoding="async">'
        )

    markup = re.sub(r'<svg id="svg_[^"]+" role="img".*?</svg>', map_image, markup, flags=re.S)

    # The source embeds four audit receipts for replication. They have no reader UI.
    receipts = ("parcel-evidence", "count-evidence", "v12-test-evidence", "review-sample-sources")
    for receipt in receipts:
        if markup.count(receipt) == 1:
            markup = re.sub(
                fr'<script id="{receipt}" type="application/json">.*?</script>', "", markup, flags=re.S,
            )

    # Keep site navigation separate from the authored Quarto article.
    markup = re.sub(r'(<body\b[^>]*>)', lambda m: m[0] + navigation("paper", "../"), markup, count=1)
    style = ('<link href="../site-nav.css" rel="stylesheet">'
             '<link rel="icon" href="../assets/mark.svg?v=paper-white" type="image/svg+xml">')
    site_meta = ('<meta name="application-name" content="After Infill">'
                 '<meta property="og:site_name" content="After Infill">')
    markup = markup.replace("</head>", site_meta + style + "</head>", 1)
    links = References()
    links.feed(markup)
    for url in links.urls:
        rel = local_reference(url)
        if not rel or rel == "../":
            continue
        target = DEST / rel
        if target.is_dir():
            target /= "index.html"
        if target.resolve() != (DEST / "index.html").resolve() and not target.is_file():
            raise ValueError(f"Missing paper dependency: {rel}")
    broken = {url for url in links.urls if url.startswith("#") and len(url) > 1 and unquote(url[1:]) not in links.ids}
    if broken:
        raise ValueError(f"Broken paper section links: {sorted(broken)}")
    (DEST / "index.html").write_text(markup, encoding="utf-8")
    print(f"Packaged HTML paper ({len(markup.encode('utf-8')):,} bytes) and verified local links.")


if __name__ == "__main__":
    build()
