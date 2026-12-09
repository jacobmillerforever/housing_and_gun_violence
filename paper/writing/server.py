"""Local prose editor for this paper. Start with the repository's Python environment."""

import argparse
import hashlib
import json
import mimetypes
import os
import re
import secrets
import tempfile
import threading
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup


APP = Path(__file__).resolve().parent
PAPER = APP.parent
MAIN = "paper.qmd"
SOURCES = {MAIN, "_data-construction-appendix-source.qmd", "_robustness-appendix-source.qmd"}
ASSETS = {"exhibits", "data_construction_assets"}
STATIC = {"index.html", "editor.css", "editor.js", "vendor/quill.js", "vendor/quill.core.css"}
LOCK = threading.Lock()
TOKEN = secrets.token_urlsafe(32)
HEADING = re.compile(r"^(#{1,6}) +(.+?)(?:\s+\{[^}]*\})?$")
IMAGE = re.compile(r'^!\[(.*?)\]\(([^)]+)\)(?:\{(.*)\})?$')
INCLUDE = re.compile(r"^\{\{<\s*include\s+([^\s]+)\s*>\}\}$")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def asset_path(paper, name):
    path = (paper / name).resolve()
    if not any(path.is_relative_to((paper / folder).resolve()) for folder in ASSETS):
        raise ValueError("Unknown exhibit path.")
    return path


def read_manuscript(paper):
    nodes, revisions = [], {}
    title = author = ""

    def visit(name):
        nonlocal title, author
        if name in revisions:
            raise ValueError(f"Repeated manuscript include: {name}")
        data = (paper / name).read_bytes()
        revisions[name] = digest(data)
        source = data.decode("utf-8")
        begin = 0
        if name == MAIN:
            meta = re.match(r"\ufeff?---\r?\n.*?\r?\n---(?:\r?\n|$)", source, re.S)
            if meta:
                begin = meta.end()
                match = re.search(r'^title:\s*"(.*?)"\s*$', meta[0], re.M)
                title = match[1] if match else "Manuscript"
                byline = re.search(r'^\s*- name:\s*([^\r\n]+)', meta[0], re.M)
                author = byline[1].strip(' "') if byline else ""

        # Blank lines separate the blocks in this manuscript. Never expose YAML,
        # fenced code, HTML comments or Quarto directives as editable prose.
        pattern = re.compile(r"[^\r\n]+(?:\r?\n(?![ \t]*\r?$)[^\r\n]+)*", re.M)
        protected = []
        for match in re.finditer(r"<!--.*?-->|^(?P<fence>`{3,}|~{3,})[^\n]*\n.*?^(?P=fence)[ \t]*\r?$", source[begin:], re.M | re.S):
            protected.append((begin + match.start(), begin + match.end()))
        prose = None
        for match in pattern.finditer(source, begin):
            raw = match[0]
            start, end = match.span()
            line = raw.strip()
            if not line:
                continue
            node = None
            if any(start < b and end > a for a, b in protected):
                pass
            elif heading := HEADING.fullmatch(line):
                node = dict(kind="heading", level=len(heading[1]), text=heading[2], file=name)
            elif include := INCLUDE.fullmatch(line):
                prose = None
                if include[1] in SOURCES:
                    visit(include[1])
                    continue
                inc = asset_path(paper, include[1])
                if inc.suffix == ".md":
                    value = inc.read_text(encoding="utf-8").strip()
                    node = dict(kind="table" if value.startswith("|") else "display", text=value)
            elif figure := IMAGE.fullmatch(line):
                alt = re.search(r'fig-alt="([^"]*)"', figure[3] or "")
                node = dict(kind="figure", text=figure[1], path=figure[2], alt=alt[1] if alt else figure[1])
            elif line.startswith("|"):
                node = dict(kind="table", text=line)
            elif line.startswith(": "):
                node = dict(kind="caption", text=re.sub(r"\s+\{#.*?\}$", "", line[2:]))
            elif line.startswith(":::") or line.startswith(("<", "{{<")):
                if "{#refs}" in line:
                    node = dict(kind="references")
            else:
                number = re.match(r"(\d+)\. ", raw)
                if number:
                    start += number.end()
                if (prose and not number and not prose.get("number") and
                        source[prose["end"]:start].isspace()):
                    prose.update(end=end, text=source[prose["start"]:end])
                    continue
                node = dict(kind="prose", file=name, start=start, end=end, text=source[start:end])
                if number:
                    node["number"] = number[1]
            prose = node if node and node["kind"] == "prose" else None
            if node:
                nodes.append(node)

    visit(MAIN)
    return dict(title=title, author=author, nodes=nodes, revisions=revisions)


@lru_cache(maxsize=1)
def reference_labels(rendered, mtime):
    soup = BeautifulSoup(rendered.read_bytes(), "html.parser")
    refs = {tag["id"][4:]: tag.get_text(" ", strip=True) for tag in soup.select("#refs .csl-entry[id]")}
    citations = {}
    for tag in soup.select("span.citation[data-cites]"):
        keys = tag["data-cites"].split()
        if len(keys) == 1:
            label = tag.get_text("", strip=False).strip()
            citations.setdefault(keys[0], label)
            if label.startswith("(") and label.endswith(")"):
                citations[keys[0]] = label[1:-1]
    crossrefs = {}
    for tag in soup.select("a.quarto-xref[href^='#']"):
        label = tag.get_text(" ", strip=True)
        if label:
            crossrefs[tag["href"][1:]] = label
    # The paper's Lua filter prints some references as plain text. Their
    # targets still carry Quarto's numbered captions in the reading copy.
    for tag in soup.select("[id^='fig-'], [id^='tbl-']"):
        caption = tag.select_one("figcaption, .quarto-float-caption")
        if caption:
            label = re.search(r"\b(Figure|Table)\s+\d+(?:\.\d+)*", caption.get_text(" ", strip=True))
            if label:
                crossrefs[tag["id"]] = " ".join(label[0].split())
    return dict(references=refs, citations=citations, crossrefs=crossrefs)


class Conflict(Exception):
    pass


def save_changes(paper, message):
    name = message.get("file")
    if not isinstance(name, str) or name not in SOURCES:
        raise ValueError("Unknown manuscript.")
    path = paper / name
    with LOCK:
        original = path.read_bytes()
        if digest(original) != message.get("revision"):
            raise Conflict("This file changed outside this tab. Your edits are still here.")
        source = original.decode("utf-8")
        changes = message.get("changes")
        if not isinstance(changes, list) or not changes:
            raise ValueError("No edits to save.")
        output, shifts, cursor = [], [], 0
        for change in changes:
            start, end, text = change["start"], change["end"], change["text"]
            if (type(start) is not int or type(end) is not int or not isinstance(text, str)
                    or not cursor <= start <= end <= len(source) or "\x00" in text):
                raise ValueError("Invalid edit range.")
            newline = "\r\n" if "\r\n" in (source[start:end] or source) or (
                "\n" not in source[start:end] and "\r\n" in source) else "\n"
            text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline)
            output.extend([source[cursor:start], text])
            shifts.append(dict(start=start, end=end, length=len(text)))
            cursor = end
        output.append(source[cursor:])
        updated = "".join(output).encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as temp:
            staged = Path(temp.name)
        try:
            staged.write_bytes(updated)
            if path.read_bytes() != original:
                raise Conflict("This file changed during the save. Your edits are still here.")
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)
        return dict(revision=digest(updated), shifts=shifts)


class Handler(BaseHTTPRequestHandler):
    def local_request(self):
        host = f"127.0.0.1:{self.server.server_port}"
        return self.headers.get("Host") == host

    def send_data(self, body, mime, status=HTTPStatus.OK):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def reply(self, value, status=HTTPStatus.OK):
        self.send_data(json.dumps(value, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def do_GET(self):
        if not self.local_request():
            return self.send_error(403)
        route = unquote(urlsplit(self.path).path).lstrip("/")
        try:
            if route == "api/manuscript":
                document = read_manuscript(self.server.paper)
                rendered = self.server.paper / "paper.html"
                labels = reference_labels(rendered, rendered.stat().st_mtime_ns) if rendered.exists() else {}
                return self.reply(dict(**document, **labels, token=TOKEN))
            if route == "api/health":
                return self.reply({"app": "vacant-lots-paper-editor", "paper": str(self.server.paper)})
            if route.startswith("asset/"):
                path = asset_path(self.server.paper, route[6:])
                if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".svg", ".gif", ".webp"}:
                    return self.send_error(404)
            elif (route or "index.html") in STATIC:
                path = APP / (route or "index.html")
            else:
                return self.send_error(404)
            self.send_data(path.read_bytes(), mimetypes.guess_type(path)[0] or "application/octet-stream")
        except (OSError, ValueError) as exc:
            self.reply({"error": str(exc)}, 404)

    def do_POST(self):
        if (not self.local_request() or self.path != "/api/save"
                or self.headers.get("Origin") != f"http://{self.headers['Host']}"
                or self.headers.get("X-Editor-Token") != TOKEN):
            return self.send_error(403)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 4_000_000:
                return self.send_error(413)
            result = save_changes(self.server.paper, json.loads(self.rfile.read(length)))
            self.reply(result)
        except Conflict as exc:
            self.reply({"error": str(exc)}, 409)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            self.reply({"error": str(exc)}, 400)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=4322)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.paper = PAPER
        print(f"Paper editor at http://127.0.0.1:{args.port}", flush=True)
        server.serve_forever()
