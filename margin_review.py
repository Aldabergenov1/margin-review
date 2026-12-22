# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "pymupdf>=1.24.10",
#   "playwright>=1.45",
#   "markdown-it-py>=3.0",
#   "rapidfuzz>=3.6",
# ]
# ///
"""Turn a PDF and a review.json into a PDF with review notes in the margin.

    uv run margin_review.py paper.pdf review.json

The JSON can come from any chatbot, any agent or a human: see PROMPT.md.
This script never calls a language model.
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from markdown_it import MarkdownIt
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright
from rapidfuzz import fuzz

# ---------------------------------------------------------------- constants

COLORS = {"wrong": "#dc2626", "conflict": "#ea8c00", "context": "#2563eb"}
SEVERITIES = ["critical", "major", "minor", "cosmetic"]
SEVERITY_COLORS = {
    "critical": ("#fee2e2", "#991b1b"),
    "major": ("#ffedd5", "#9a3412"),
    "minor": ("#fef9c3", "#854d0e"),
    "cosmetic": ("#e5e7eb", "#374151"),
}
LABELS = {
    "en": {
        "critical": "Critical", "major": "Major", "minor": "Minor", "cosmetic": "Cosmetic",
        "wrong": "wrong", "conflict": "conflicts with another place",
        "context": "context the explanation relies on",
        "issue": "Issue", "problem": "What is wrong", "fix": "How to fix it",
        "summary": "Summary", "page": "p.", "not_found": "quote not found on the page",
    },
    "ru": {
        "critical": "Блокирует", "major": "Серьёзно", "minor": "Средне", "cosmetic": "Косметика",
        "wrong": "неверно", "conflict": "противоречит другому месту",
        "context": "опора: на это место ссылается объяснение",
        "issue": "Пункт", "problem": "Что не так", "fix": "Как исправить",
        "summary": "Коротко", "page": "с.", "not_found": "цитата на странице не найдена",
    },
}

MARGIN = 270          # width of the added margin, pt
CARD_W = 252          # width of a note card, pt
PX = 4 / 3            # CSS px per pt
FUZZY_MIN_SCORE = 86  # 0..100, below this a quote counts as not found
FUZZY_MIN_LEN = 15    # shorter quotes must match exactly

KATEX = "https://cdn.jsdelivr.net/npm/katex@0.16.11/dist"


class ReviewError(Exception):
    """The input cannot be used at all."""


# ---------------------------------------------------------------- reading the JSON

_N_COMMANDS = re.compile(
    r"n(?:u|abla|eq?|eg|ot|otin|mid|i|atural|earrow|warrow|leq|geq|parallel|subseteq|olimits|onumber|ewline)"
    r"(?![A-Za-z])")


def load_json(text: str):
    """Find the review in a chatbot's answer and parse it. Text and code fences around the
    JSON are skipped, trailing commas and LaTeX with single backslashes are repaired.
    Correct JSON is read as is.
    """
    pos = 0
    while start := re.compile(r'\{\s*"|\[\s*\{').search(text, pos):
        repaired, pos = _repair_value(text, start.start())
        try:
            data = json.loads(repaired, strict=False)
        except json.JSONDecodeError as e:
            around = e.doc[max(0, e.pos - 60):e.pos + 60].replace("\n", " ")
            raise ReviewError(f"the review is not valid JSON: {e.msg}, near: ...{around}...") from None
        if isinstance(data, list):
            data = {"issues": data}
        if data.get("issues"):
            return data
    raise ReviewError('there is no JSON with a non-empty "issues" list in the review file')


def _repair_value(text: str, start: int) -> tuple[str, int]:
    """The JSON value that begins at start, repaired, and the position after it.

    `"$\\beta$"` written with one backslash is legal JSON (\\b is backspace), so
    this has to run before parsing and not only after a parse error.
    """
    out, i, depth, in_str, in_math = [], start, 0, False, False
    while i < len(text):
        c = text[i]
        if not in_str:
            if c == '"':
                in_str, in_math = True, False
            elif c == "," and re.match(r"\s*[}\]]", text[i + 1:]):
                i += 1
                continue
            depth += (c in "{[") - (c in "}]")
            out.append(c)
            i += 1
            if depth == 0:
                break
            continue
        if c == '"':
            in_str = False
        elif c == "$":
            in_math = not in_math
        elif c == "\\":
            nxt = text[i + 1:i + 2]
            if nxt == "\\":
                if text[i + 2:i + 3] in ("(", "["):
                    in_math = True
                elif text[i + 2:i + 3] in (")", "]"):
                    in_math = False
                out.append("\\\\")
                i += 2
                continue
            if nxt in ("(", "["):
                in_math = True
            elif nxt in (")", "]"):
                in_math = False
            keep = nxt in ('"', "/")
            if nxt == "u":
                keep = bool(re.match(r"[0-9a-fA-F]{4}", text[i + 2:i + 6]))
            elif nxt == "n":
                keep = not (in_math and _N_COMMANDS.match(text, i + 1))
            elif nxt and nxt in "bfrt":
                keep = not (in_math and text[i + 2:i + 3].isalpha())
            out.append("\\" + nxt if keep else "\\\\" + nxt)
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out), i


@dataclass
class Mark:
    issue: int
    n: int
    page: int
    kind: str
    note: str
    quote: str = ""
    equation: str = ""
    occurrence: int = 1
    rects: list = field(default_factory=list)
    status: str = "page"      # exact | moved | fuzzy | page | missing
    detail: str = ""

    @property
    def label(self) -> str:
        return f"{self.issue}.{self.n}"


@dataclass
class Issue:
    id: int
    severity: str
    title: str
    problem: str
    fix: str
    marks: list


@dataclass
class Review:
    title: str
    summary: str
    labels: dict
    lang: str
    issues: list

    @property
    def marks(self):
        return [m for i in self.issues for m in i.marks]


def _text(obj: dict, *names: str) -> str:
    for name in names:
        v = obj.get(name)
        if isinstance(v, list):
            v = "\n".join(f"- {x}" for x in v)
        if v not in (None, ""):
            return str(v).strip()
    return ""


def _int(v, default: int) -> int:
    m = re.search(r"\d+", str(v))
    return int(m.group()) if m else default


def parse_review(text: str) -> tuple[Review, list[str]]:
    """Return the review and a list of warnings about values that were guessed."""
    data = load_json(text)
    raw_issues = data["issues"]
    if not isinstance(raw_issues, list):
        raise ReviewError('"issues" is not a list')

    warnings, issues = [], []
    for num, ri in enumerate(raw_issues, 1):
        if not isinstance(ri, dict):
            raise ReviewError(f"issue {num} is not an object")
        severity = _text(ri, "severity").lower()
        if severity not in SEVERITIES:
            warnings.append(f'issue {num}: unknown severity "{severity}", using "major"')
            severity = "major"
        marks = []
        for k, rm in enumerate(ri.get("marks") or [], 1):
            if not isinstance(rm, dict):
                raise ReviewError(f"mark {num}.{k} is not an object")
            kind = _text(rm, "kind").lower()
            if kind not in COLORS:
                warnings.append(f'mark {num}.{k}: unknown kind "{kind}", using "wrong"')
                kind = "wrong"
            if "page" not in rm:
                warnings.append(f"mark {num}.{k}: no page number, searching from page 1")
            marks.append(Mark(
                issue=num, n=k, page=_int(rm.get("page", 1), 1), kind=kind,
                note=_text(rm, "note"), quote=_text(rm, "quote"),
                equation=_text(rm, "equation"),
                occurrence=max(1, _int(rm.get("occurrence", 1), 1))))
        issues.append(Issue(
            id=num, severity=severity, title=_text(ri, "title") or f"#{num}",
            problem=_text(ri, "problem"), fix=_text(ri, "fix"), marks=marks))

    lang = _text(data, "language").lower()[:2] or "en"
    labels = dict(LABELS.get(lang, LABELS["en"]))
    custom = data.get("labels")
    if isinstance(custom, dict):
        labels.update({k: str(v) for k, v in custom.items() if k in labels})
    return Review(title=_text(data, "title") or "Review", summary=_text(data, "summary"),
                  labels=labels, lang=lang if lang.isalpha() else "en", issues=issues), warnings


# ---------------------------------------------------------------- finding quotes

_DROP = set("-\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u00ad\u200b\u200c\u200d\ufeff")
_QUOTES = {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u00ab": '"', "\u00bb": '"'}


def normalize(s: str) -> str:
    """Drop everything a PDF and a chatbot are likely to disagree on:
    spaces, line breaks, dashes, ligatures, curly quotes."""
    out = []
    for c in unicodedata.normalize("NFKC", s):
        if c.isspace() or c in _DROP:
            continue
        out.append(_QUOTES.get(c, c))
    return "".join(out)


def _lower(s: str) -> str:
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in s)   # keeps the length


class PageText:
    def __init__(self, page):
        self.width = page.rect.width
        self.chars = []       # (char, rect, line id)
        self.lines = {}       # line id -> rect
        self.blocks = []      # rects of text blocks
        self.numbered = []    # for each block: does it end with an equation number
        lid = 0
        for b in page.get_text("rawdict")["blocks"]:
            if b.get("type") != 0:
                continue
            start = len(self.chars)
            for ln in b["lines"]:
                lid += 1
                for sp in ln["spans"]:
                    for ch in sp["chars"]:
                        for c in normalize(ch["c"]):
                            r = pymupdf.Rect(ch["bbox"])
                            self.chars.append((c, r, lid))
                            self.lines[lid] = self.lines.get(lid, pymupdf.Rect(r)) | r
            if len(self.chars) > start:
                tail = "".join(c for c, _, _ in self.chars[start:][-8:])
                self.blocks.append(pymupdf.Rect(b["bbox"]))
                self.numbered.append(tail.endswith(")") and any(c.isdigit() for c in tail.rpartition("(")[2]))
        self.text = "".join(c for c, _, _ in self.chars)
        self.lower = _lower(self.text)

    def rects(self, start: int, end: int) -> list:
        per_line = {}
        for _, r, lid in self.chars[start:end]:
            per_line[lid] = per_line.get(lid, pymupdf.Rect(r)) | r
        return list(per_line.values())

    def exact(self, needle: str) -> list[int]:
        for hay, n in ((self.text, needle), (self.lower, _lower(needle))):
            hits = [m.start() for m in re.finditer(f"(?={re.escape(n)})", hay)] if n else []
            if hits:
                return hits
        return []

    def fuzzy(self, needle: str):
        """(score, start, end) of the closest piece of the page, or None."""
        if len(needle) > len(self.text) or not needle:
            return None
        a = fuzz.partial_ratio_alignment(_lower(needle), self.lower)
        return (a.score, a.dest_start, a.dest_end) if a else None

    def bounds(self) -> tuple[float, float]:
        if not self.blocks:
            return 40, self.width - 40
        return min(b.x0 for b in self.blocks), max(b.x1 for b in self.blocks)

    def column(self, r) -> tuple[float, float] | None:
        """Left and right edge of the text column that holds r; None inside figures."""
        cx = (r.x0 + r.x1) / 2
        wide = [b for b in self.blocks if b.width > 0.25 * self.width and b.x0 - 2 <= cx <= b.x1 + 2]
        if not wide:
            return None
        home = min(wide, key=lambda b: (not (b.y0 - 2 <= (r.y0 + r.y1) / 2 <= b.y1 + 2), b.width))
        return home.x0, home.x1

    def equation(self, number: str):
        """Box around the display equation with this number, e.g. "(8)"."""
        needle = normalize(number)
        if needle and not needle.startswith("("):
            needle = f"({needle.strip('()')})"
        best = None
        for s in self.exact(needle):
            e = s + len(needle)
            r = pymupdf.Rect(self.chars[s][1])
            for _, q, _ in self.chars[s:e]:
                r |= q
            lid = self.chars[s][2]
            if e < len(self.chars) and self.chars[e][2] == lid:
                continue                                    # text goes on: a reference in prose
            # an equation number is flush right with its column
            peers = [b for b in self.blocks if b.width > 0.25 * self.width and abs(b.x1 - r.x1) < 15]
            if not peers:
                continue
            alone = s == 0 or self.chars[s - 1][2] != lid
            gap = 999 if alone else r.x0 - self.chars[s - 1][1].x1
            if gap < 8:
                continue
            box = self._equation_box(r, self._left_edge(r, peers))
            if best is None or gap > best[0]:
                best = (gap, box)
        return best[1] if best else None


    def _left_edge(self, r, peers) -> float:
        """Left edge of the column: the one most of its prose starts at."""
        prose = [b for b, num in zip(self.blocks, self.numbered) if b in peers and not num] or peers
        area = {}
        for b in prose:
            area[round(b.x0 / 4)] = area.get(round(b.x0 / 4), 0) + b.width * b.height
        top = max(area, key=area.get)
        return min(min(b.x0 for b in prose if round(b.x0 / 4) == top), r.x0 - 40)

    def _equation_box(self, r, x0: float):
        """The formula to the left of its number r, including fractions and limits of sums."""
        box = pymupdf.Rect(x0 - 2, r.y0 - 4, r.x0 - 4, r.y1 + 4)
        column = [ln for ln in self.lines.values()
                  if ln.x0 >= x0 - 2 and ln.x0 < r.x0 - 1 and ln.height < 60]

        def take(lines):
            for ln in lines:
                box.y0, box.y1 = min(box.y0, ln.y0 - 2), max(box.y1, ln.y1 + 2)

        row = [ln for ln in column if ln.y1 > r.y0 + 1 and ln.y0 < r.y1 - 1]
        if not row:                     # a long formula pushes its number to the next line
            above = [ln for ln in column if r.y0 - 40 < ln.y1 <= r.y0 + 1]
            if above:
                base = max(above, key=lambda ln: (ln.width > 40, ln.y1))
                row = [ln for ln in column if ln.y1 > base.y0 + 1 and ln.y0 < base.y1 - 1]
                box.x1 = max(box.x1, max(ln.x1 for ln in row) + 2)
        take(row)
        take([ln for ln in column if ln.width < 40 and ln.y1 > box.y0 - 1 and ln.y0 < box.y1 + 1])
        # in a dense group stop halfway to the neighbouring equation numbers
        for ln in self.lines.values():
            if ln.x0 > r.x0 - 12 and abs(ln.x1 - r.x1) < 6:
                middle = (ln.y0 + ln.y1 + r.y0 + r.y1) / 4
                if ln.y1 <= r.y0 + 2:
                    box.y0 = max(box.y0, middle)
                elif ln.y0 >= r.y1 - 2:
                    box.y1 = min(box.y1, middle)
        return box


def locate(marks: list[Mark], pages: list[PageText]) -> None:
    """Fill rects, status and, when the quote sits elsewhere, page of every mark."""
    for m in marks:
        asked = m.page
        m.page = min(max(m.page, 1), len(pages))
        # the stated page first, then outwards: chatbots are often off by one or two
        order = sorted(range(1, len(pages) + 1), key=lambda p: abs(p - m.page))

        if m.equation:
            for p in order:
                box = pages[p - 1].equation(m.equation)
                if box:
                    m.rects, m.status = [box], "exact" if p == asked else "moved"
                    m.page = p
                    break
            if m.rects:
                continue
        if not m.quote:
            if m.equation:
                m.status, m.detail = "missing", f"equation {m.equation} not found"
            continue

        # "start ... end": use the longest piece
        needle = max((normalize(x) for x in re.split(r"\.\.\.|\u2026", m.quote)), key=len)
        for p in order:
            hits = pages[p - 1].exact(needle)
            if hits:
                s = hits[min(m.occurrence, len(hits)) - 1]
                m.rects = pages[p - 1].rects(s, s + len(needle))
                m.status, m.page = "exact" if p == asked else "moved", p
                if m.occurrence > len(hits):
                    m.detail = f"occurrence {m.occurrence} asked, only {len(hits)} on the page, the last one is used"
                elif len(hits) > 1 and m.occurrence == 1:
                    m.detail = f"{len(hits)} matches on the page, the first one is used"
                break
        if m.rects:
            continue

        best = None
        for p in order:
            f = pages[p - 1].fuzzy(needle)
            if f and (best is None or f[0] > best[0] + 1e-9):
                best = (*f, p)
        if best:
            score, s, e, p = best
            found = pages[p - 1].text[s:e]
            if score >= FUZZY_MIN_SCORE and len(needle) >= FUZZY_MIN_LEN:
                m.rects, m.status, m.page = pages[p - 1].rects(s, e), "fuzzy", p
                m.detail = f"{score:.0f}% match"
                continue
            if score >= 60:
                m.detail = f'closest text, page {p}, spaces removed: "{found}"'
        m.status = "missing"


def format_fix_prompt(error: str) -> str:
    return (
        f"Your review could not be read: {error}\n\n"
        "Return the same review again as one complete, valid JSON object in the format from the "
        "instructions. Do not change the findings, quotes or notes. Usual causes: a double quote inside "
        "a string that is not escaped as \\\", a missing comma, or an answer that was cut off before the end.\n")


def quote_fix_prompt(problems: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in problems)
    return (
        "The review JSON you produced has problems:\n\n"
        f"{listed}\n\n"
        "Open the PDF again and correct these places. Each quote must be copied character for "
        "character from the page, 4 to 15 consecutive words, no paraphrase and no ellipsis. If the "
        "passage does not exist in the PDF, the finding is probably wrong: delete the mark, and the "
        "issue if nothing else supports it. For text inside a picture leave \"quote\" empty.\n"
        "Return the complete corrected JSON, not only the changed parts.\n")


# ---------------------------------------------------------------- text -> HTML

_md = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
_MATH = re.compile(
    r"(?P<d>\$\$.+?\$\$|\\\[.+?\\\])"
    r"|(?P<i>\$(?=\S)(?:[^$\n]*?[^\s$])\$(?!\d)|\\\(.+?\\\))", re.S)
_REF = re.compile(r"\[#(\d+)(?:\.(\d+))?\]")


def to_html(text: str, kinds: dict, issue: int, inline: bool = False) -> str:
    """Markdown with $math$ and [#n] / [#issue.n] references. Raw HTML is escaped."""
    kept = []

    def keep(h: str) -> str:
        kept.append(h)
        return f"\ue000{len(kept) - 1}\ue001"

    def math(m):
        s = m.group()
        cut = 2 if m["d"] or s.startswith("\\") else 1
        tex = html.escape(s[cut:-cut])
        return keep(f'<span class="math"{" data-display" if m["d"] else ""}>{tex}</span>')

    def ref(m):
        key = (int(m[1]), int(m[2])) if m[2] else (issue, int(m[1]))
        if key not in kinds:
            return m.group()
        return keep(f'<span class="bd {kinds[key]}">{key[0]}.{key[1]}</span>')

    text = text.replace("\ue000", "").replace("\ue001", "")
    text = _REF.sub(ref, _MATH.sub(math, text))
    out = _md.renderInline(text) if inline else _md.render(text)
    return re.sub("\ue000(\\d+)\ue001", lambda m: kept[int(m[1])], out)


BADGE_CSS = (
    ".bd{display:inline-block;color:#fff;font-weight:700;font-size:.82em;line-height:1.5;"
    "border-radius:9px;padding:0 6px;white-space:nowrap}"
    + "".join(f".bd.{k}{{background:{c}}}" for k, c in COLORS.items()))

HEAD = f"""<meta charset="utf-8">
<link rel="stylesheet" href="{KATEX}/katex.min.css">
<script src="{KATEX}/katex.min.js"></script>
<script>addEventListener('DOMContentLoaded',()=>{{if(window.katex)
document.querySelectorAll('.math').forEach(e=>katex.render(e.textContent,e,
{{displayMode:'display' in e.dataset,throwOnError:false}}))}})</script>"""


# ---------------------------------------------------------------- browser

def launch(p, path: str | None):
    """A Chromium-based browser: the given one, else an installed one, else a downloaded one."""
    if path:
        return p.chromium.launch(executable_path=path)
    broken = []
    for kw in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
        try:
            return p.chromium.launch(**kw)
        except BrowserError as e:
            if not re.search(r"executable doesn't exist|is not found", str(e), re.I):
                broken.append(e)
    if broken:                      # installed but does not start: a download would not help
        raise broken[0]
    print("No Chrome, Edge or Chromium found. Downloading a headless Chromium for Playwright, once...")
    r = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"])
    if r.returncode:
        raise ReviewError("could not install Chromium; pass a Chromium-based browser with --browser PATH")
    return p.chromium.launch()


def render_cards(browser, review: Review, marks: list[Mark], kinds: dict, tmp: Path):
    """One PDF page per card. Returns (pdf, heights in pt)."""
    titles = {i.id: i.title for i in review.issues}
    cards = []
    for m in marks:
        flag = (f'<div class="nf">{html.escape(review.labels["not_found"])}: '
                f'{html.escape(m.quote or m.equation)}</div>') if m.status == "missing" else ""
        cards.append(
            f'<div class="card" style="border-color:{COLORS[m.kind]}"><div class="hd">'
            f'<span class="bd {m.kind}">{m.label}</span>'
            f'<span class="tt">{html.escape(titles[m.issue])}</span></div>{flag}'
            f'<div class="tx">{to_html(m.note, kinds, m.issue)}</div></div>')
    width = round(CARD_W * PX)
    page_html = f"""<!DOCTYPE html><html lang="{review.lang}"><head>{HEAD}<style>
*{{-webkit-print-color-adjust:exact;print-color-adjust:exact}}
html,body{{margin:0;padding:0}}
body{{width:{width}px;font:11.5px/1.42 'Segoe UI','Helvetica Neue',Arial,'Noto Sans',sans-serif;color:#1f2328}}
.card{{border-left:4px solid;background:#fff;padding:6px 8px 7px;border-radius:3px;box-sizing:border-box;
break-after:page;overflow-wrap:anywhere}}
.card:last-of-type{{break-after:auto}}
.hd{{display:flex;align-items:center;gap:6px;margin-bottom:3px}} .hd .bd{{flex:none;font-size:10.5px}}
.tt{{font-size:9.5px;line-height:1.25;color:#57606a}}
.nf{{font-size:9.5px;color:#991b1b;background:#fee2e2;border-radius:3px;padding:2px 5px;margin-bottom:3px}}
.tx p,.tx ul,.tx ol{{margin:0 0 4px}} .tx ul,.tx ol{{padding-left:16px}} .tx :last-child{{margin-bottom:0}}
code{{background:#eef0f2;border-radius:3px;padding:0 3px;font-size:92%}}
{BADGE_CSS}</style></head><body>{''.join(cards)}</body></html>"""
    src, dst = tmp / "cards.html", tmp / "cards.pdf"
    src.write_text(page_html, encoding="utf-8")
    pg = browser.new_page(viewport={"width": width, "height": 800})
    pg.goto(src.as_uri(), wait_until="load", timeout=60000)
    pg.evaluate("document.fonts.ready.then(() => 1)")
    heights = pg.evaluate("[...document.querySelectorAll('.card')].map(e => e.getBoundingClientRect().height)")
    if pg.evaluate("document.querySelectorAll('.math').length > 0 && !window.katex"):
        print("warning: KaTeX could not be loaded (no network?), formulas are left as LaTeX source")
    bad = pg.evaluate("[...document.querySelectorAll('.katex-error')].map(e => e.textContent)")
    pg.pdf(path=str(dst), width=f"{width}px", height=f"{int(max(heights)) + 6}px", print_background=True,
           margin=dict.fromkeys(("top", "bottom", "left", "right"), "0"))
    pg.close()
    pdf = pymupdf.open(dst)
    if pdf.page_count != len(marks):
        raise RuntimeError(f"expected {len(marks)} cards, the browser printed {pdf.page_count}")
    return pdf, [h / PX for h in heights], bad


# ---------------------------------------------------------------- drawing

def rgb(kind: str):
    c = COLORS[kind]
    return tuple(int(c[i:i + 2], 16) / 255 for i in (1, 3, 5))


def draw_marks(page, pt: PageText, marks: list[Mark]) -> None:
    """Highlights and numbered badges, in page coordinates."""
    left_edge = pt.bounds()[0]
    placed = []
    for m in marks:
        if not m.rects:
            continue
        col = rgb(m.kind)
        for r in m.rects:
            page.draw_rect(pymupdf.Rect(r.x0 - 1.5, r.y0 - 1, r.x1 + 1.5, r.y1 + 1),
                           color=col, fill=col, width=0.9, fill_opacity=0.16, stroke_opacity=0.9)
        r0, radius = m.rects[0], 7.5
        column = None if m.equation else pt.column(r0)      # an equation box already starts at the column edge
        bx = (column[0] if column else r0.x0) - radius - 4
        by = (r0.y0 + r0.y1) / 2
        outer = bx < left_edge + 5          # free page margin on the left: shift there, else shift down
        while any(abs(bx - x) < 2 * radius + 1 and abs(by - y) < 2 * radius + 1 for x, y in placed):
            if outer and bx > 3 * radius:
                bx -= 2 * radius + 2
            else:
                by += 2
        bx = max(bx, radius + 1)
        placed.append((bx, by))
        page.draw_circle((bx, by), radius, color=col, fill=col)
        size = 6.3 if len(m.label) <= 3 else 5.2
        tw = pymupdf.get_text_length(m.label, "hebo", size)
        page.insert_text((bx - tw / 2, by + size * 0.36), m.label, fontname="hebo", fontsize=size, color=(1, 1, 1))


def stack(tops: list[float], heights: list[float], page_h: float) -> list[float]:
    """Card positions: as close to the marks as possible, without overlaps."""
    gap, first = 7, 14

    def down(ys):
        y, res = first, []
        for t, h in zip(ys, heights):
            t = max(t, y)
            res.append(t)
            y = t + h + gap
        return res

    ys = down(tops)
    if ys and ys[-1] + heights[-1] > page_h - 14:
        limit, up = page_h - 14, []
        for t, h in zip(reversed(ys), reversed(heights)):
            t = min(t, limit - h)
            up.append(t)
            limit = t - gap
        ys = down(up[::-1])
    return ys


def build_annotated(src, pages, review: Review, marks, cards, heights, path: Path) -> None:
    out = pymupdf.open()
    index = {id(m): i for i, m in enumerate(marks)}
    for pno, pt in enumerate(pages, 1):
        w, h = src[pno - 1].rect.width, src[pno - 1].rect.height
        here = sorted((m for m in marks if m.page == pno),
                      key=lambda m: m.rects[0].y0 if m.rects else -1)
        hs = [heights[index[id(m)]] for m in here]
        ys = stack([m.rects[0].y0 - 4 if m.rects else 14 for m in here], hs, h)
        full_h = max(h, ys[-1] + hs[-1] + 14) if here else h
        page = out.new_page(width=w + MARGIN, height=full_h)
        page.draw_rect(pymupdf.Rect(w, 0, w + MARGIN, full_h), color=None, fill=(0.955, 0.96, 0.967))
        page.draw_line((w, 0), (w, full_h), color=(0.82, 0.84, 0.87), width=0.6)
        page.show_pdf_page(pymupdf.Rect(0, 0, w, h), src, pno - 1)
        draw_marks(page, pt, here)
        x = w + 9
        for m, y, ch in zip(here, ys, hs):
            if m.rects:
                r = max(m.rects, key=lambda r: r.x1)        # start where no text of the quote is crossed
                page.draw_line((r.x1 + 2, (r.y0 + r.y1) / 2), (x, y + 9), color=rgb(m.kind),
                               width=0.6, stroke_opacity=0.5, dashes="[2 1.5] 0")
            page.show_pdf_page(pymupdf.Rect(x, y, x + CARD_W, y + ch), cards, index[id(m)],
                               clip=pymupdf.Rect(0, 0, CARD_W, ch))
    toc = src.get_toc()
    if toc:
        try:
            out.set_toc(toc)
        except ValueError:
            pass                    # broken outline in the source PDF
    out.save(path, garbage=3, deflate=True)


def screenshots(src, pages, issue: Issue):
    """(page number, PNG bytes, width in pt) for every cluster of marks of one issue."""
    for pno in sorted({m.page for m in issue.marks if m.rects}):
        here = sorted((m for m in issue.marks if m.page == pno and m.rects), key=lambda m: m.rects[0].y0)
        clusters = []
        for m in here:
            top, bottom = min(r.y0 for r in m.rects), max(r.y1 for r in m.rects)
            if clusters and top - clusters[-1][1] < 130:
                clusters[-1][1] = max(clusters[-1][1], bottom)
            else:
                clusters.append([top, bottom])
        pt = pages[pno - 1]
        page_rect = src[pno - 1].rect
        tmp = pymupdf.open()
        page = tmp.new_page(width=page_rect.width, height=page_rect.height)
        page.show_pdf_page(page.rect, src, pno - 1)
        draw_marks(page, pt, here)
        x0, x1 = pt.bounds()
        for top, bottom in clusters:
            y0, y1 = top - 28, bottom + 28
            for ln in pt.lines.values():            # do not cut a line of text in half
                if ln.y0 < y0 < ln.y1 <= top:
                    y0 = ln.y1 + 0.5
                if bottom <= ln.y0 < y1 < ln.y1:
                    y1 = ln.y0 - 0.5
            clip = pymupdf.Rect(x0 - 40, y0, x1 + 10, y1) & page.rect
            yield pno, page.get_pixmap(matrix=pymupdf.Matrix(2.2, 2.2), clip=clip).tobytes("png"), clip.width


REPORT_CSS = """
body{font:16px/1.55 'Segoe UI','Helvetica Neue',Arial,'Noto Sans',sans-serif;max-width:900px;margin:0 auto;padding:24px 20px 80px;color:#1f2328;background:#fff}
h1{font-size:26px;margin:0 0 12px} h2{font-size:21px;margin:48px 0 12px;padding-top:16px;border-top:1px solid #e5e7eb}
h3{font-size:14px;text-transform:uppercase;letter-spacing:.04em;color:#57606a;margin:20px 0 6px}
figure{margin:14px 0;border:1px solid #d0d7de;border-radius:8px;overflow:hidden}
figure img{display:block;max-width:100%;height:auto}
figcaption{padding:6px 12px;font-size:14px;color:#57606a;border-top:1px solid #e5e7eb}
.lvl{font-size:12px;font-weight:600;padding:2px 8px;border-radius:10px;vertical-align:middle;white-space:nowrap}
.legend{font-size:14px;color:#57606a} .legend>span{margin-right:16px} .legend i{display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:5px}
.short{background:#f6f8fa;border:1px solid #d0d7de;border-radius:8px;padding:12px 16px} .short p{margin:4px 0}
blockquote{margin:10px 0;padding:8px 14px;background:#f0fdf4;border-left:4px solid #16a34a;border-radius:4px} blockquote p{margin:0}
code{background:#f3f4f6;padding:1px 5px;border-radius:4px;font-size:90%} pre{background:#f3f4f6;padding:12px;border-radius:6px;overflow-x:auto;font-size:13px} pre code{padding:0}
table{border-collapse:collapse;margin:10px 0;font-size:14px} td,th{border:1px solid #d0d7de;padding:6px 10px;text-align:left;vertical-align:top}
ul,ol{padding-left:24px} li{margin:4px 0} .toc a{color:inherit}
@media print{*{-webkit-print-color-adjust:exact;print-color-adjust:exact}
body{max-width:none;padding:0;font-size:12.5px} h1{font-size:22px}
h2{font-size:18px;margin:0 0 10px;padding-top:0;border-top:none;break-before:page} h2,h3{break-after:avoid}
figure,blockquote,table,li{break-inside:avoid} figure img{width:100%} pre{white-space:pre-wrap} a{text-decoration:none}}
"""


def build_report(src, pages, review: Review, kinds: dict) -> str:
    lab = review.labels

    def level(i: Issue) -> str:
        bg, fg = SEVERITY_COLORS[i.severity]
        return f'<span class="lvl" style="background:{bg};color:{fg}">{html.escape(lab[i.severity])}</span>'

    body = []
    for i in review.issues:
        figs = "".join(
            f'<figure><img alt="" width="{int(w * 1.3)}" src="data:image/png;base64,{base64.b64encode(png).decode()}">'
            f'<figcaption>{html.escape(lab["page"])} {pno}</figcaption></figure>'
            for pno, png, w in screenshots(src, pages, i))
        body.append(f'<section id="i{i.id}"><h2>{i.id}. {html.escape(i.title)} {level(i)}</h2>{figs}')
        for name, text in (("problem", i.problem), ("fix", i.fix)):
            if text:
                body.append(f"<h3>{html.escape(lab[name])}</h3>{to_html(text, kinds, i.id)}")
        body.append("</section>")
    toc = "".join(f'<li><a href="#i{i.id}">{html.escape(i.title)}</a> {level(i)}</li>' for i in review.issues)
    legend = "".join(f'<span><i style="background:{c}"></i>{html.escape(lab[k])}</span>' for k, c in COLORS.items())
    summary = (f'<div class="short"><b>{html.escape(lab["summary"])}</b>{to_html(review.summary, kinds, 0)}</div>'
               if review.summary else "")
    return (f'<!DOCTYPE html><html lang="{review.lang}"><head>{HEAD}<title>{html.escape(review.title)}</title>'
            f"<style>{REPORT_CSS}{BADGE_CSS}</style></head><body><h1>{html.escape(review.title)}</h1>{summary}"
            f'<p class="legend">{legend}</p><ol class="toc">{toc}</ol>{"".join(body)}</body></html>')


def print_report(browser, src: Path, dst: Path) -> None:
    pg = browser.new_page()
    pg.goto(src.resolve().as_uri(), wait_until="load", timeout=120000)
    pg.evaluate("document.fonts.ready.then(() => 1)")
    pg.pdf(path=str(dst), format="A4", print_background=True, display_header_footer=True,
           margin={"top": "14mm", "bottom": "16mm", "left": "14mm", "right": "14mm"},
           header_template="<span></span>",
           footer_template='<div style="font-size:9px;color:#888;width:100%;text-align:center">'
                           '<span class="pageNumber"></span> / <span class="totalPages"></span></div>')
    pg.close()


# ---------------------------------------------------------------- command line

def open_pdf(path: Path):
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except Exception as e:
        raise ReviewError(f"cannot open {path}: {e}") from None
    if doc.needs_pass:
        raise ReviewError("the PDF is password protected")
    for page in doc:
        if page.rotation:
            page.remove_rotation()
    return doc


def run(args) -> int:
    pdf = Path(args.pdf)
    raw = sys.stdin.read() if args.review == "-" else Path(args.review).read_text(encoding="utf-8-sig")
    outdir = Path(args.output) if args.output else pdf.with_name(f"{pdf.stem}-review")
    prompt_file = outdir / "fix-prompt.txt"
    src = open_pdf(pdf)

    def save_prompt(prompt):
        outdir.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(prompt, encoding="utf-8")
        print(f"  paste this into the same chat to get a corrected JSON: {prompt_file}")

    try:
        review, warnings = parse_review(raw)
    except ReviewError as e:
        print(f"error: {e}")
        save_prompt(format_fix_prompt(str(e)))
        return 2
    for w in warnings:
        print(f"warning: {w}")

    pages = [PageText(p) for p in src]
    if not any(p.chars for p in pages):
        print("warning: this PDF has no text layer (a scan?), quotes cannot be located. "
              "Run OCR first, for example: ocrmypdf in.pdf out.pdf")
    marks = review.marks
    stated = {id(m): m.page for m in marks}
    locate(marks, pages)
    missing = [m for m in marks if m.status == "missing"]
    for m in marks:
        if m.status == "moved":
            print(f"  {m.label}: found on page {m.page}, not on {stated[id(m)]}")
        elif m.status == "fuzzy":
            print(f"  {m.label}: page {m.page}, approximate match, check it ({m.detail})")
        elif m.detail and m.status != "missing":
            print(f"  {m.label}: page {m.page}, {m.detail}")
    for m in missing:
        print(f"  {m.label}: NOT FOUND, page {m.page}: {m.quote or m.equation}")
    print(f"{len(review.issues)} issues, {len(marks)} marks, {len(missing)} not found")
    if missing:
        save_prompt(quote_fix_prompt([f'mark {m.label}, page {stated[id(m)]}: not found in the PDF: "{m.quote or m.equation}"'
                     + (f" ({m.detail})" if m.detail else "") for m in missing]))
    elif prompt_file.exists():
        prompt_file.unlink()
    if args.check or (args.strict and missing):
        return 1 if missing else 0

    outdir.mkdir(parents=True, exist_ok=True)
    kinds = {(m.issue, m.n): m.kind for m in marks}
    annotated = outdir / f"{pdf.stem}_annotated.pdf"
    results = []
    with tempfile.TemporaryDirectory(prefix="margin-review-", ignore_cleanup_errors=True) as t, sync_playwright() as p:
        browser = launch(p, args.browser)
        if marks:
            cards, heights, bad = render_cards(browser, review, marks, kinds, Path(t))
            for tex in bad:
                print(f"warning: KaTeX cannot render: {tex}")
            build_annotated(src, pages, review, marks, cards, heights, annotated)
            cards.close()
            results.append(annotated)
        else:
            print("warning: the review has no marks, only the report is built")
        if not args.no_report:
            report = outdir / "report.html"
            report.write_text(build_report(src, pages, review, kinds), encoding="utf-8")
            print_report(browser, report, outdir / "report.pdf")
            results += [report, outdir / "report.pdf"]
        browser.close()
    print("Done:")
    for r in results:
        print(f"  {r}")
    return 0


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(
        prog="margin-review", description="PDF + review.json -> PDF with review notes in the margin.")
    ap.add_argument("pdf", help="the document that was reviewed")
    ap.add_argument("review", help='the JSON from your chatbot or agent, "-" for stdin')
    ap.add_argument("-o", "--output", help="output folder (default: <pdf name>-review next to the PDF)")
    ap.add_argument("--check", action="store_true", help="only check that every quote is found, build nothing")
    ap.add_argument("--strict", action="store_true", help="build nothing if a quote is not found")
    ap.add_argument("--no-report", action="store_true", help="only the annotated PDF, no report.html / report.pdf")
    ap.add_argument("--browser", default=os.environ.get("MARGIN_REVIEW_BROWSER"),
                    help="path to a Chromium-based browser (default: found or downloaded automatically)")
    args = ap.parse_args(argv)
    try:
        return run(args)
    except BrowserError as e:
        print(f"error: the browser failed: {e.message.strip()[:600]}", file=sys.stderr)
        return 2
    except (ReviewError, OSError, UnicodeDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
