# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pymupdf>=1.24.10",
#   "rapidfuzz>=3.6",
# ]
# ///
"""Check the reference list of a PDF: do the sources exist, do identifiers lead to the right
paper, do links open, is everything cited.

    uv run check_sources.py paper.pdf

Writes sources.json, a review that margin_review.py prints in the margin, and sources.md, a table
of every source with the sentences that cite it. No language model is used. Whether a source
supports the sentence that cites it is a question for a reader: sources.md is made for that.

Titles, DOIs and arXiv numbers from the reference list are sent to arXiv, doi.org, OpenAlex and
Crossref, and links from it are opened. The rest of the document stays on this computer.
"""
from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import os
import re
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from rapidfuzz import fuzz

HEADING = re.compile(
    r"\s*(?:\d+\.?\s*|[IVX]+\.\s*)?(?:references|bibliography|works cited|литература|библиография|"
    r"список (?:использованн\w+ )?(?:литературы|источников)(?: и литературы)?)\s*:?\s*", re.I)
AFTER_REFERENCES = re.compile(r"\s*(?:appendix|appendices|supplementary|приложени)", re.I)
_ALPHA = r"\[([A-Z][A-Za-z+]{0,9}\d\d[a-z]?)\]"         # labels such as [HBM+22a]
TITLE_MATCH = 88        # 0..100, how closely a found title has to match the entry


# ---------------------------------------------------------------- reading the PDF

@dataclass
class Row:
    """One printed line of the reference list."""
    page: int
    column: int
    x: float
    y: float
    size: float
    text: str


@dataclass
class Entry:
    """One reference."""
    index: int                                        # position in the list, from 1
    page: int
    text: str
    label: str = ""                                   # the printed mark: 12, HBM+22; empty in author-year lists
    quote: str = ""                                   # the beginning, unique on the page
    links: list = field(default_factory=list)         # clickable web links
    broken_ids: list = field(default_factory=list)    # texts of the lines, to re-join split DOIs
    cited: list = field(default_factory=list)         # (page, sentence)

    @property
    def name(self) -> str:
        return f"[{self.label}]" if self.label else self.quote[:60]


def page_rows(page, number: int) -> list[Row]:
    """Lines in reading order: left column, then right. Pieces of one line are joined."""
    pieces = []
    for b in page.get_text("dict")["blocks"]:
        for ln in b.get("lines", []):
            text = "".join(s["text"] for s in ln["spans"])
            if text.strip() and not re.fullmatch(r"\s*\d{1,4}\s*", text):       # page and line numbers
                pieces.append((ln["bbox"], max(s["size"] for s in ln["spans"]), text.strip()))
    middle = page.rect.width / 2
    right = [p for p in pieces if p[0][0] > middle - 5 and len(p[2]) > 15]
    crossing = [p for p in pieces if p[0][0] < middle - 25 and p[0][2] > middle + 25]
    two_columns = len(right) > 5 and len(right) > len(crossing)
    rows = []
    for box, size, text in sorted(
            pieces, key=lambda p: (two_columns and p[0][0] > middle - 5, round(p[0][3]), p[0][0])):
        column = int(two_columns and box[0] > middle - 5)
        last = rows[-1] if rows else None
        if last and last.column == column and abs(last.y - box[3]) < 4 and box[0] > last.x + 5:
            last.text += " " + text
        else:
            rows.append(Row(number, column, box[0], box[3], size, text))
    return rows


def join(lines: list[str]) -> str:
    """Lines of a paragraph as one string, without the hyphens of broken words."""
    out = ""
    for ln in lines:
        if re.search(r"[a-zа-я]-$", out) and re.match(r"[a-zа-я]", ln):
            out = out[:-1] + ln
        elif re.search(r"[^\W\d_]-$", out) and ln[:1].isupper():          # El-|Yaniv
            out += ln
        elif re.search(r"https?://\S*$", out) or re.search(r"(?:arxiv:|doi:|/)$", out, re.I):
            out += ln
        else:
            out += (" " if out else "") + ln
    return re.sub(r"\s+", " ", out).strip()


def read_references(doc) -> tuple[list[Entry], dict[int, str]]:
    """The entries of the reference list and the text of the pages without it."""
    texts = [p.get_text() for p in doc]
    for start in range(len(texts) - 1, -1, -1):
        if any(HEADING.fullmatch(ln) for ln in texts[start].splitlines()):
            rows = page_rows(doc[start], start + 1)
            at = next((i for i, r in enumerate(rows) if HEADING.fullmatch(r.text)), None)
            if at is not None:
                break
    else:
        return [], {i + 1: t for i, t in enumerate(texts)}

    heading, refs, body = rows[at], [], {i + 1: t for i, t in enumerate(texts)}
    body[start + 1] = "\n".join(r.text for r in rows[:at])
    pending = rows[at + 1:]
    top_rows = Counter(r[0].text for p in range(start, len(doc)) if (r := page_rows(doc[p], p + 1)))
    for p in range(start, len(doc)):
        if p > start:
            pending = page_rows(doc[p], p + 1)
            if pending and (top_rows[pending[0].text] > 1 or pending[0].y < 50):
                pending = pending[1:]                                            # running header
        end = next((i for i, r in enumerate(pending) if len(r.text) < 90 and (
            AFTER_REFERENCES.match(r.text) and r.size > _body_size(refs + pending) + 0.5
            or r.size > heading.size - 0.4 and r.size > _body_size(refs + pending) + 0.9
            and "/" not in r.text)), None)
        refs += pending[:end]
        body[p + 1] = (body[p + 1] if p == start else "") + "\n".join(r.text for r in pending[end:] if end is not None)
        if end is not None:
            break
    return _split(refs, doc), body


def _body_size(rows: list[Row]) -> float:
    return Counter(round(r.size, 1) for r in rows).most_common(1)[0][0] if rows else 10


def _split(rows: list[Row], doc) -> list[Entry]:
    """Cut the list into entries by [1], by 1., by [ABC+24], by hanging indent or by vertical gaps."""
    starts, mark = [], None
    for pattern in (r"\[(\d+)\]", r"(\d{1,3})\.\s"):
        hits, expected = [], 1
        for i, r in enumerate(rows):
            m = re.match(pattern, r.text)
            if m and int(m[1]) in (expected, expected + 1):
                hits.append(i)
                expected = int(m[1]) + 1
        if len(hits) >= 3 and hits[0] == 0:
            starts, mark = hits, pattern
            break
    if not starts:
        hits = [i for i, r in enumerate(rows) if re.match(_ALPHA, r.text)]
        if len(hits) >= 3 and hits[0] == 0:
            starts, mark = hits, _ALPHA
    if not starts and rows:
        left = {c: min(r.x for r in rows if r.column == c) for c in {r.column for r in rows}}
        indented = [r.x > left[r.column] + 4 for r in rows]
        if sum(indented) > 0.2 * len(rows):
            starts = [i for i, ind in enumerate(indented) if not ind]
        else:
            steps = [b.y - a.y for a, b in zip(rows, rows[1:]) if b.page == a.page and b.y > a.y]
            step = sorted(steps)[len(steps) // 3] if steps else 0

            def begins(a: Row, b: Row) -> bool:
                if (a.page, a.column) == (b.page, b.column):
                    return b.y - a.y > 1.15 * step
                # no gap to measure across a column break: a finished entry, then something like "Tan, M."
                return a.text.endswith(".") and bool(re.match(r"[^\W\d_][\w'’\-]+,? (?:[^\W\d_]\.|[^\W\d_]\w+,)", b.text))

            starts = [0] + [i + 1 for i, (a, b) in enumerate(zip(rows, rows[1:])) if begins(a, b)]

    entries = []
    for i, e in zip(starts, starts[1:] + [len(rows)]):
        part = rows[i:e]
        text = join([r.text for r in part])
        if len(text) < 15:
            continue
        m = re.match(mark, part[0].text) if mark else None
        entry = Entry(len(entries) + 1, part[0].page, text, m[1] if m else "")
        entry.broken_ids = [r.text for r in part]
        for page in {r.page for r in part}:
            mine = [r for r in part if r.page == page]
            for ln in doc[page - 1].get_links():
                y = (ln["from"].y0 + ln["from"].y1) / 2
                if ln.get("uri", "").startswith("http") and any(
                        r.y - 1.6 * r.size < y < r.y + 2 and (r.column == 0 or ln["from"].x0 > r.x - 5)
                        and (ln["from"].x0 < doc[page - 1].rect.width / 2 or r.column == 1
                             or not any(q.column for q in rows if q.page == page)) for r in mine):
                    entry.links.append(ln["uri"])
        entry.links = list(dict.fromkeys(entry.links))
        entries.append(entry)
    for en in entries:
        words = en.text.split()
        page_text = plain(" ".join(r.text for r in rows if r.page == en.page))
        n = min(9, len(words))
        while n < min(len(words), 30) and page_text.count(plain(" ".join(words[:n]))) > 1:
            n += 1
        en.quote = " ".join(words[:n])
    return entries


# ---------------------------------------------------------------- comparing text

def plain(s: str) -> str:
    """Letters and digits only, lower case, no accents: what two spellings of a title share."""
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s.lower() if c.isalnum())


def words_of(s: str) -> set[str]:
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c) and c not in "´`¨ˇ˘˜ˆ")
    return {plain(w) for w in re.findall(r"[^\W\d_][\w'’\-]*", s)}


def title_matches(title: str, entry: Entry) -> bool:
    t, e = plain(re.sub(r"<[^>]+>|\$", "", title)), plain(entry.text)
    if not t:
        return False
    return t in e or len(t) > 20 and fuzz.partial_ratio(t, e) >= TITLE_MATCH


def authors_match(authors: list[str], entry: Entry) -> bool:
    """Does the entry name at least one of the first authors? True if the record has none."""
    known = [plain(a.split(",")[0] if "," in a else a.split()[-1]) for a in authors[:5] if a.strip()]
    text = words_of(entry.text) | {plain(entry.text)}
    return not known or any(k in text or len(k) > 5 and k in plain(entry.text) for k in known)


def guess_title(entry: Entry) -> str:
    """The part of an entry that looks most like a title, for the search."""
    text = re.sub(r"^\[?\d+[\].]\s*", "", entry.text)
    quoted = re.search(r"[“\"«]([^”\"»]{12,})[”\"»]", text)
    if quoted:
        return quoted[1].strip(" ,.")
    best, best_score = text[:200], -1.0
    for i, part in enumerate(re.split(r"(?<=[^\W\d_]{2})[.?!]\s+|(?<=\d)\)?[.:]\s+|\s//\s", text)):
        words = re.findall(r"[^\W\d_]{2,}", part)
        if len(words) < 3:
            continue
        lower = sum(w[0].islower() for w in words) / len(words)
        venue = bool(re.search(r"\b(proceedings|conference|journal|preprint|press|https?|url|advances in|pp)\b", part, re.I))
        score = lower - venue - 0.12 * i - 0.8 * (part.count(",") > 3)
        if score > best_score:
            best, best_score = part, score
    return best.strip(" ,.")[:250]


# ---------------------------------------------------------------- citations in the text

_YEAR = r"(?:19|20)\d\d[a-z]?"
_AUTHOR_YEAR = re.compile(
    r"(?P<name>[^\W\d_][\w'’\-]+)(?P<more>\s+et\s+al\.?|(?:,\s+[^\W\d_][\w'’\-]+){0,4},?\s+(?:and|&)\s+[^\W\d_][\w'’\-]+)?,?\s*(?P<open>[(\[]?)\s*"
    rf"(?P<years>{_YEAR}(?:\s*[,;]\s*{_YEAR})*)")


def find_citations(entries: list[Entry], body: dict[int, str]) -> list[tuple[int, str, str]]:
    """Fill entry.cited. Returns citations without an entry: (page, citation, quote)."""
    labelled = {e.label: e for e in entries if e.label}
    lost = {}
    heads = [(e, words_of(e.text[:90])) for e in entries]
    for page, raw in body.items():
        text = join(raw.splitlines())

        def sentence(m) -> str:
            a = max((x.end() for x in re.finditer(r"(?<!al)(?<!Fig)(?<!Eq)[.!?]\s+(?=[A-ZА-Я])", text[:m.start()])), default=0)
            b = re.search(r"(?<!al)[.!?](?:\s+(?=[A-ZА-Я])|$)", text[m.end():])
            return text[max(a, m.start() - 300):m.end() + min(b.end() if b else 200, 200)].strip()

        def quote(m) -> str:
            return " ".join(text[:m.start()].split()[-4:] + [m.group().strip(" (;,")])

        if labelled:
            for m in re.finditer(r"\[([\w+]{1,14}(?:\s*[,;–\-]\s*[\w+]{1,14})*)\]", text):
                labels = []
                for part in re.split(r"\s*[,;]\s*", m[1]):
                    span = re.fullmatch(r"(\d{1,3})\s*[–\-]\s*(\d{1,3})", part)
                    labels += map(str, range(int(span[1]), int(span[2]) + 1)) if span else [part]
                numeric = next(iter(labelled)).isdigit()
                if not all(re.fullmatch(r"[1-9]\d{0,2}" if numeric else _ALPHA[2:-2].strip("()"), x) for x in labels):
                    continue                        # an interval such as [0, 1] or a word in brackets
                for x in labels:
                    if x in labelled:
                        labelled[x].cited.append((page, sentence(m)))
                    else:
                        lost.setdefault(x, (page, f"[{x}]", quote(m)))
        else:
            for m in _AUTHOR_YEAR.finditer(text):
                name = words_of(m["name"])
                for year in re.findall(_YEAR, m["years"]):
                    named = [e for e, head in heads if name & head]
                    exact = [e for e in named if year in e.text] or [e for e in named if year[:4] in e.text]
                    for e in exact:
                        if (page, s := sentence(m)) not in e.cited:
                            e.cited.append((page, s))
                    # "Sonnet and GPT-4o, 2024" is not a citation, "(Sutton and Barto, 2018)" is
                    clear = m["more"] and ("al" in m["more"].split()[-1] or m["open"] or text[m.start() - 1:m.start()] in ("(", "[", ";"))
                    if not exact and clear and m["name"][0].isupper() and not re.search(r"\d", m["name"] + m["more"]):
                        label = f"{m['name']}{m['more']}, {year}"
                        lost.setdefault(plain(label), (page, label, quote(m)))
    return list(lost.values())


# ---------------------------------------------------------------- network

class Absent(Exception):
    """The server is sure there is no such thing."""


class Unknown(Exception):
    """Could not be checked: no network, a refusal, a limit, a strange answer."""


def _require_public(url: str) -> None:
    """Links come from a stranger's PDF: never open addresses inside the local network."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Unknown("not a web address")
    try:
        found = socket.getaddrinfo(parts.hostname, None)
    except (OSError, UnicodeError):
        raise Absent(f"no such site: {parts.hostname}") from None
    if any(not ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found):
        raise Unknown("a local address")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_Redirects)


# seconds between requests to one database; Crossref also refuses parallel requests
_PAUSE = {"api.crossref.org": 1.0, "doi.org": 0.25, "api.openalex.org": 0.15, "export.arxiv.org": 3.0}
_turns = {host: threading.Lock() for host in _PAUSE}
CROSSREF_SECONDS = 120      # it takes 5-10 s per search; entries beyond this stay "could not be checked"
_exhausted = set()          # databases that keep refusing: a daily limit, no use in asking again


def fetch(url: str, accept: str = "*/*", limit: int = 5_000_000, deadline: float = float("inf")) -> bytes:
    url = urllib.parse.quote(url, safe="%/:=&?~#+!$,;'@()*[]")
    _require_public(url)
    request = urllib.request.Request(url, headers={"User-Agent": "margin-review", "Accept": accept})
    host = urllib.parse.urlsplit(url).hostname
    for attempt in (1, 2, 3):
        if host in _exhausted:
            raise Unknown(f"{host} refuses requests, the limit is probably used up")
        try:
            if host in _turns:
                with _turns[host]:
                    if time.monotonic() > deadline:         # the queue was too long
                        raise Unknown(f"no time left for {host}")
                    time.sleep(_PAUSE[host])
                    with _opener.open(request, timeout=25) as r:
                        return r.read(limit)
            with _opener.open(request, timeout=15) as r:
                return r.read(limit)
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                raise Absent(f"HTTP {e.code}") from None
            if e.code in (429, 503) and attempt < 3 and host in _turns:
                time.sleep(3 * attempt)
                continue
            if e.code == 429 and host in _turns:
                _exhausted.add(host)
            raise Unknown(f"HTTP {e.code}") from None
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise Unknown(str(e)[:80] or type(e).__name__) from None
    raise Unknown("no answer")


def fetch_json(url: str, accept: str = "application/json", deadline: float = float("inf")) -> dict:
    try:
        return json.loads(fetch(url, accept, deadline=deadline))
    except ValueError:
        raise Unknown("not JSON") from None


@dataclass
class Record:
    """A publication as a database describes it."""
    title: str
    authors: list
    year: str
    url: str

    def __str__(self):
        who = ", ".join(self.authors[:3]) + (" et al." if len(self.authors) > 3 else "")
        return f"{self.title} ({who}, {self.year})"


def _arxiv(query: str) -> dict[str, Record]:
    """Records by arXiv number. Raises Unknown."""
    try:
        root = ET.fromstring(fetch(f"https://export.arxiv.org/api/query?max_results=50&{query}"))
    except (ET.ParseError, Absent) as e:
        raise Unknown(f"arXiv: {e}") from None
    out, ns = {}, {"a": "http://www.w3.org/2005/Atom"}
    for e in root.findall("a:entry", ns):
        number = re.sub(r"v\d+$", "", e.findtext("a:id", "", ns).rpartition("/abs/")[2])
        out[number] = Record(" ".join(e.findtext("a:title", "", ns).split()),
                             [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)],
                             e.findtext("a:published", "", ns)[:4], f"https://arxiv.org/abs/{number}")
    return out


@dataclass
class ArxivAnswers:
    """What arXiv knows about the whole list, asked in a few large requests.
    None instead of an answer: arXiv did not respond."""
    by_number: dict | None        # number -> Record, or None if there is no such number
    by_title: list | None         # records with titles like those of the entries without a number or DOI


def ask_arxiv(entries: list[Entry]) -> ArxivAnswers:
    numbers = sorted({n for e in entries if (n := arxiv_id(e))})
    # an exact phrase must not contain punctuation, so the longest piece without it is searched
    titles = [max(re.split(r"\s*(?:\S*[^\w\s]\S*)\s*", guess_title(e)), key=len) for e in entries
              if not arxiv_id(e) and not dois(e)]
    titles = [" ".join(t.split()[:14]) for t in titles if len(t.split()) >= 3]
    by_number, by_title = {}, []
    try:
        for k in range(0, len(numbers), 50):
            found = _arxiv("id_list=" + ",".join(numbers[k:k + 50]))
            by_number |= {n: found.get(n) for n in numbers[k:k + 50]}
    except Unknown:
        by_number = None
    try:
        for k in range(0, len(titles), 8):
            query = " OR ".join(f'ti:"{t}"' for t in titles[k:k + 8])
            by_title += _arxiv(urllib.parse.urlencode({"search_query": query})).values()
    except Unknown:
        by_title = None
    return ArxivAnswers(by_number, by_title)


def _name(a: dict) -> str:
    return f"{a.get('family') or a.get('literal') or a.get('name') or ''}, {a.get('given', '')}"


def _crossref(item: dict) -> Record:
    title = item.get("title") or ""
    year = (item.get("issued", {}).get("date-parts") or [[None]])[0]
    return Record(title[0] if isinstance(title, list) else title, [_name(a) for a in item.get("author", [])],
                  str(year[0]) if year and year[0] else "?", f"https://doi.org/{item.get('DOI', '')}")


def _openalex(w: dict) -> Record:
    return Record(w.get("title") or "", [a["author"].get("display_name") or "" for a in w.get("authorships", [])],
                  str(w.get("publication_year")), w.get("doi") or w.get("id") or "")


def doi_record(doi: str) -> Record:
    """Raises Absent if the DOI is not registered anywhere."""
    quoted = urllib.parse.quote(doi, safe="/")
    fetch_json("https://doi.org/api/handles/" + quoted)
    url = "https://doi.org/" + quoted
    try:
        record = _openalex(fetch_json("https://api.openalex.org/works/" + url))
        if record.title:
            return record
    except (Absent, Unknown):
        pass
    try:
        return _crossref(fetch_json(url, "application/vnd.citationstyles.csl+json"))
    except Absent:
        raise Unknown("the DOI is registered, but has no description") from None


def search(entry: Entry, on_arxiv: list[Record] | None, deadline: float) -> Record | None:
    """Look the entry up by title. None: every database answered and none knows it.

    A record with other authors is returned only for a long and fully equal title: many papers
    are called "Deep reinforcement learning". Raises Unknown if a database did not answer.
    """
    query, near, answers = guess_title(entry), None, 0
    key = os.environ.get("OPENALEX_API_KEY")

    def openalex():
        q = urllib.parse.urlencode({"search": re.sub(r"[^\w\s\-]", " ", query), "per-page": 5,
                                    "select": "title,authorships,publication_year,doi,id"} | ({"api_key": key} if key else {}))
        for w in fetch_json(f"https://api.openalex.org/works?{q}").get("results", []):
            yield _openalex(w)

    def arxiv():
        if on_arxiv is None:
            raise Unknown("arXiv did not answer")
        return on_arxiv

    def crossref():
        q = urllib.parse.urlencode({"query.bibliographic": query, "rows": 5, "select": "title,author,issued,DOI"})
        for item in fetch_json(f"https://api.crossref.org/works?{q}", deadline=deadline)["message"]["items"]:
            yield _crossref(item)

    sources = (arxiv, openalex, crossref)
    for source in sources:
        try:
            for r in source():
                if len(plain(r.title)) > 8 and title_matches(r.title, entry):
                    if authors_match(r.authors, entry):
                        return r
                    if len(r.title.split()) >= 5 and fuzz.ratio(plain(r.title), plain(query)) >= 95:
                        near = near or r
            answers += 1
        except (Unknown, Absent, KeyError, TypeError):
            pass
    if near:
        return near
    if answers < len(sources):
        raise Unknown("a database did not answer")
    return None


# ---------------------------------------------------------------- checking

def arxiv_id(entry: Entry) -> str | None:
    for text in (*entry.links, entry.text, "".join(entry.broken_ids)):
        m = re.search(r"arxiv(?:\.org/(?:abs|pdf|html)/|[\s:.]*(?:preprint)?[\s:]*(?:arxiv)?[\s:]*)(\d{4})\.\s?(\d{4,5})", text, re.I)
        if m:
            return f"{m[1]}.{m[2] if int(m[1]) >= 1501 else m[2][:4]}"      # five digits since 2015
    return None


def dois(entry: Entry) -> list[str]:
    """Possible readings of the DOI: a line break may have cut or glued it."""
    found = []
    for text in (*map(urllib.parse.unquote, entry.links), entry.text, "".join(entry.broken_ids)):
        for m in re.finditer(r"10\.\d{4,9}/[^\s\"<>]+", text):
            found.append(re.sub(r"[.,;)\]]+$", "", m.group()))
    return [d for d in dict.fromkeys(found) if not d.lower().startswith("10.48550/arxiv")]


@dataclass
class Result:
    entry: Entry
    status: str = "unknown"      # ok | absent_id | other_paper | other_title | other_authors | not_found | unknown
    record: Record | None = None
    detail: str = ""
    dead_links: list = field(default_factory=list)          # (url, reason)
    unchecked_links: list = field(default_factory=list)     # (url, reason)


def compare(record: Record, entry: Entry) -> str:
    title, authors = title_matches(record.title, entry), authors_match(record.authors, entry)
    if title:
        return "ok" if authors else "other_authors"
    return "other_title" if authors else "other_paper"


def check(entry: Entry, arxiv: ArxivAnswers, deadline: float) -> Result:
    """deadline: time.monotonic() after which Crossref is not searched any more."""
    res = Result(entry)
    number, readings = arxiv_id(entry), dois(entry)
    if number and arxiv.by_number is not None:
        res.record = arxiv.by_number.get(number)
        res.status, res.detail = ("absent_id" if res.record is None else compare(res.record, entry)), f"arXiv:{number}"
    elif readings:
        absent = 0
        for doi in readings:
            try:
                res.record, res.detail = doi_record(doi), doi
                res.status = compare(res.record, entry)
                break
            except Absent:
                absent += 1
            except Unknown as e:
                res.detail = f"{doi}: {e}"
        if absent == len(readings):
            res.status, res.detail = "absent_id", readings[0]
    elif number:
        res.detail = "arXiv did not answer"
    else:
        try:
            res.record = search(entry, arxiv.by_title, deadline)
            res.status = compare(res.record, entry) if res.record else "not_found"
        except Unknown as e:
            res.detail = str(e)

    for url in entry.links[:5]:
        if re.search(r"arxiv\.org/(abs|pdf)|//(dx\.)?doi\.org/", url):
            continue                            # checked above
        try:
            fetch(url, limit=2000)
        except Absent as e:
            res.dead_links.append((url, str(e)))
        except Unknown as e:
            res.unchecked_links.append((url, str(e)))
        else:
            if res.record is None and res.status in ("not_found", "unknown") and not (number or readings):
                res.status, res.detail = "ok", "not in the databases, but the link opens"
    return res


# ---------------------------------------------------------------- output

TEXT = {
    "en": {
        "title": "Reference check",
        "summary": "{n} references checked: {ok} found, {bad} with problems, {unknown} could not be checked. "
                   "Checked against arXiv, doi.org, OpenAlex and Crossref.",
        "absent_id": ("major", "Identifiers that do not exist", "`{detail}` is not registered. A typo in the number, or the source was made up.",
                      "Find the source and correct the identifier. If it cannot be found, remove the reference and the claim that rests on it."),
        "other_paper": ("major", "Identifiers that lead to another paper", "`{detail}` is a different paper: {record}.",
                        "Correct the identifier or the reference."),
        "other_authors": ("major", "Authors do not match", "The title was found, but with other authors: {record}. Could also be another paper with the same title.",
                          "Compare with the original and correct the authors."),
        "other_title": ("minor", "Title differs", "`{detail}` is now called: {record}. The paper may have been renamed in a later version.",
                        "Use the current title, or cite the version you mean."),
        "lost": ("major", "Cited, but not in the reference list", "{detail} has no entry in the reference list.", "Add the missing entries or correct the citations."),
        "dead_link": ("minor", "Links that do not open", "The link does not open ({reason}): {url}", "Replace the link, or give an archived copy."),
        "not_found": ("minor", "Not found in the databases", "Not found in OpenAlex, arXiv and Crossref. This proves nothing by itself: books, theses, web pages and new papers are often missing there. Check by hand.",
                      "Add a DOI, an arXiv number or a link, so that readers can find the source."),
        "uncited": ("minor", "In the list, but never cited", "No citation of this source was found in the text.", "Cite the source or remove it."),
        "duplicate": ("cosmetic", "Duplicate references", "The same source as {detail}.", "Keep one entry."),
        "states": {"ok": "found", "absent_id": "IDENTIFIER DOES NOT EXIST", "other_paper": "IDENTIFIER OF ANOTHER PAPER",
                   "other_authors": "AUTHORS DIFFER", "other_title": "title differs", "not_found": "not found in the databases",
                   "unknown": "could not be checked"},
    },
    "ru": {
        "title": "Проверка источников",
        "summary": "Проверено источников: {n}. Найдено: {ok}, с проблемами: {bad}, не удалось проверить: {unknown}. "
                   "Сверка по arXiv, doi.org, OpenAlex и Crossref.",
        "absent_id": ("major", "Идентификатор не существует", "`{detail}` не зарегистрирован. Опечатка в номере или выдуманный источник.",
                      "Найти источник и исправить идентификатор. Если найти не удалось, убрать ссылку и утверждение, которое на ней держится."),
        "other_paper": ("major", "Идентификатор ведёт на другую работу", "`{detail}` ведёт на другую работу: {record}.",
                        "Исправить идентификатор или саму ссылку."),
        "other_authors": ("major", "Авторы не совпадают", "Название найдено, но авторы другие: {record}. Возможно, это другая работа с тем же названием.",
                          "Сверить с оригиналом и исправить авторов."),
        "other_title": ("minor", "Название отличается", "`{detail}` сейчас называется так: {record}. Возможно, работу переименовали в новой версии.",
                        "Указать текущее название или ту версию, которая имеется в виду."),
        "lost": ("major", "В тексте есть, в списке нет", "Для {detail} нет записи в списке литературы.", "Добавить недостающие записи или исправить ссылки в тексте."),
        "dead_link": ("minor", "Ссылки не открываются", "Ссылка не открывается ({reason}): {url}", "Заменить ссылку или дать архивную копию."),
        "not_found": ("minor", "Не нашлось в базах", "Нет в OpenAlex, arXiv и Crossref. Само по себе это ничего не доказывает: книг, диссертаций, сайтов и свежих статей там часто нет. Проверить вручную.",
                      "Добавить DOI, номер arXiv или ссылку, чтобы источник можно было найти."),
        "uncited": ("minor", "В списке есть, в тексте не упоминается", "В тексте не нашлось ссылки на этот источник.", "Сослаться на источник или убрать его."),
        "duplicate": ("cosmetic", "Повторы в списке", "Тот же источник, что и {detail}.", "Оставить одну запись."),
        "states": {"ok": "найден", "absent_id": "ИДЕНТИФИКАТОР НЕ СУЩЕСТВУЕТ", "other_paper": "ИДЕНТИФИКАТОР ДРУГОЙ РАБОТЫ",
                   "other_authors": "АВТОРЫ НЕ СОВПАДАЮТ", "other_title": "название отличается", "not_found": "нет в базах",
                   "unknown": "не удалось проверить"},
    },
}


def _literal(s: str) -> str:
    """Titles from databases as plain text: no accidental formulas or Markdown."""
    return re.sub(r"([\\`*_\[\]<>])", r"\\\1", s.replace("$", ""))


def make_review(results: list[Result], lost: list, lang: str) -> dict:
    """The findings as a review for margin_review.py."""
    t = TEXT[lang]
    marks = {k: [] for k in t if isinstance(t[k], tuple)}

    def add(kind: str, page: int, quote: str, **values) -> None:
        marks[kind].append({"page": page, "kind": "wrong" if t[kind][0] == "major" else "context",
                            "quote": quote, "note": t[kind][2].format(**values)})

    seen = {}
    for r in results:
        e = r.entry
        if r.status in marks:
            add(r.status, e.page, e.quote, detail=r.detail, record=_literal(str(r.record)))
        for url, reason in r.dead_links:
            add("dead_link", e.page, e.quote, url=f"`{url}`", reason=reason)
        if r.record and r.status == "ok":
            first = seen.setdefault(plain(r.record.title), e)
            if first is not e:
                add("duplicate", e.page, e.quote, detail=_literal(first.name))
    for page, label, quote in lost:
        add("lost", page, quote, detail=_literal(label))
    # if most entries look uncited, it is the citation style that was not recognized
    uncited = [r.entry for r in results if not r.entry.cited]
    if len(uncited) <= 0.3 * len(results):
        for e in uncited:
            add("uncited", e.page, e.quote)

    issues = []
    for kind, found in marks.items():
        if found:
            severity, title, _, fix = t[kind]
            listed = "\n".join(f"- [#{i}] {m['note']}" for i, m in enumerate(found, 1))
            issues.append({"severity": severity, "title": f"{title}: {len(found)}", "problem": listed, "fix": fix, "marks": found})
    count = Counter(r.status for r in results)
    return {"title": t["title"], "language": lang, "verified": True, "issues": issues, "summary": t["summary"].format(
        n=len(results), ok=count["ok"], unknown=count["unknown"], bad=len(results) - count["ok"] - count["unknown"])}


def make_table(results: list[Result], review: dict, lang: str) -> str:
    """Every source with its state and the sentences that cite it, for a person or a model."""
    out = [f"# {review['title']}", "", review["summary"], ""]
    for r in results:
        e = r.entry
        out += [f"## {e.index}. {e.text}", "", f"- status: {TEXT[lang]['states'][r.status]}" + (f" ({r.detail})" if r.detail else "")]
        if r.record:
            out.append(f"- database record: {r.record} {r.record.url}")
        out += [f"- link does not open ({why}): {url}" for url, why in r.dead_links]
        out += [f"- link not checked ({why}): {url}" for url, why in r.unchecked_links]
        out += [f'- cited on page {page}: "{s}"' for page, s in e.cited] or ["- cited: not found in the text"]
        out.append("")
    return "\n".join(out)


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="check-sources", description="Check the references of a PDF against open databases.")
    ap.add_argument("pdf")
    ap.add_argument("-o", "--output", help="output folder (default: <pdf name>-review next to the PDF)")
    ap.add_argument("--lang", choices=sorted(TEXT), default="en", help="language of the notes")
    ap.add_argument("--offline", action="store_true", help="only compare citations with the list, send nothing")
    args = ap.parse_args(argv)
    pdf = Path(args.pdf)
    try:
        doc = pymupdf.open(pdf, filetype="pdf")
        if doc.needs_pass:
            raise ValueError("the PDF is password protected")
    except Exception as e:
        print(f"error: cannot open {pdf}: {e}", file=sys.stderr)
        return 2

    entries, body = read_references(doc)
    if not entries:
        print("error: no reference list found (looked for a heading such as References or Литература)", file=sys.stderr)
        return 2
    lost = find_citations(entries, body)
    print(f"{len(entries)} references, {sum(not e.cited for e in entries)} without a citation, "
          f"{len(lost)} citations without a reference")
    if args.offline:
        results = [Result(e, detail="offline") for e in entries]
    else:
        print("Asking arXiv, OpenAlex, Crossref and doi.org, this takes a minute or two...", flush=True)
        arxiv = ask_arxiv(entries)
        deadline = time.monotonic() + CROSSREF_SECONDS
        with ThreadPoolExecutor(8) as pool:
            results = list(pool.map(lambda e: check(e, arxiv, deadline), entries))
        if _exhausted:
            print(f"warning: {', '.join(sorted(_exhausted))} stopped answering, try again later"
                  + (". A free key in OPENALEX_API_KEY raises the limit" if "api.openalex.org" in _exhausted else ""))

    review = make_review(results, lost, args.lang)
    outdir = Path(args.output) if args.output else pdf.with_name(f"{pdf.stem}-review")
    outdir.mkdir(parents=True, exist_ok=True)
    table, found = outdir / "sources.md", outdir / "sources.json"
    table.write_text(make_table(results, review, args.lang), encoding="utf-8")
    print(review["summary"])
    for i in review["issues"]:
        print(f"  {i['severity']}: {i['title']}")
    print(f"Done:\n  {table}")
    if review["issues"]:
        found.write_text(json.dumps(review, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"  {found}")
    else:
        found.unlink(missing_ok=True)
        print("  no problems found, so there is no sources.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
