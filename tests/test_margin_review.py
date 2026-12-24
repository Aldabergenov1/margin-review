import json
import sys
from pathlib import Path

import pymupdf
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import margin_review as mr  # noqa: E402

SAMPLE = ROOT / "examples" / "sample.pdf"
REVIEW = ROOT / "examples" / "review.json"


def one_mark(**mark):
    return json.dumps({"issues": [{"title": "t", "severity": "minor", "marks": [{"page": 1, "kind": "wrong", **mark}]}]})


def locate(doc, **kw):
    return mr.locate(mr.Mark(**{"issue": 1, "n": 1, "page": 1, "kind": "wrong", "note": "", **kw}), doc)


@pytest.fixture(scope="module")
def sample():
    return mr.Document(SAMPLE)


# ---- JSON from chatbots

def test_valid_json_is_not_changed():
    text = REVIEW.read_text(encoding="utf-8")
    assert mr.load_json(text) == json.loads(text)


@pytest.mark.parametrize("tex", [r"\beta", r"\frac{a}{b}", r"\nabla u", r"\rho", r"\tau \le \theta", r"\underline{x}", r"\gamma"])
def test_single_backslashes_in_math_survive(tex):
    raw = '{"issues":[{"marks":[{"page":1,"note":"a $%s$ b"}]}]}' % tex
    review, _ = mr.parse_review(raw)
    assert review.marks[0].note == f"a ${tex}$ b"


def test_real_newlines_survive():
    raw = r'{"issues":[{"problem":"costs $5\nNext line $x$\n\nEnd","marks":[]}]}'
    assert mr.parse_review(raw)[0].issues[0].problem == "costs $5\nNext line $x$\n\nEnd"


def test_fences_chatter_and_trailing_commas():
    raw = 'Here is the review:\n```json\n{"issues":[{"title":"a, ]","marks":[],},],}\n```\nHope it helps!'
    assert mr.parse_review(raw)[0].issues[0].title == "a, ]"


@pytest.mark.parametrize("before, after", [
    ("Review of [paper.pdf] {draft}:\n", ""), ("", "\nSee [1] and {x}."), ('Format: {"a": 1}\n', "\n```\n")])
def test_brackets_around_the_json(before, after):
    raw = before + '{"issues":[{"title":"t {[","marks":[]}]}' + after
    assert mr.parse_review(raw)[0].issues[0].title == "t {["


def test_truncated_answer_is_not_read_partially():
    raw = '{"issues":[{"title":"a","marks":[{"page":1,"note":"n"}]},{"title":"b","marks":[{"page":2}'
    with pytest.raises(mr.ReviewError, match="not valid JSON"):
        mr.parse_review(raw)


def test_example_in_the_prompt_is_valid():
    review, warnings = mr.parse_review((ROOT / "PROMPT.md").read_text(encoding="utf-8"))
    assert len(review.marks) == 2 and not warnings


def test_guessed_values_are_reported():
    review, warnings = mr.parse_review('{"issues":[{"severity":"huge","marks":[{"page":"p. 3","kind":"bad"}]}]}')
    assert review.marks[0].page == 3 and review.marks[0].kind == "wrong"
    assert len(warnings) == 2


@pytest.mark.parametrize("raw", ["no json here", "{}", '{"issues":[]}', '{"issues":["x"]}', '{"issues":[{"title":"a" "b"}]}'])
def test_unusable_input_is_a_clear_error(raw):
    with pytest.raises(mr.ReviewError):
        mr.parse_review(raw)


def test_merged_reviews_are_renumbered():
    def review(title):
        return mr.parse_review(json.dumps({"title": title, "summary": title, "issues": [
            {"title": title, "problem": "[#1] [#1.1]", "marks": [{"page": 1, "kind": "wrong", "note": "[#1.1]"}]}]}))[0]
    merged = mr.merge_reviews([review("a"), review("b")])
    assert [m.label for m in merged.marks] == ["1.1", "2.1"]
    assert merged.issues[1].problem == "[#1] [#2.1]" and merged.marks[1].note == "[#2.1]"
    assert merged.title == "a" and merged.summary == "a\n\nb"


# ---- finding quotes

def test_every_example_quote_is_exact(sample):
    review, warnings = mr.parse_review(REVIEW.read_text(encoding="utf-8"))
    assert not warnings
    assert {mr.locate(m, sample).status for m in review.marks} == {"exact"}


def test_wrong_page_is_corrected(sample):
    m = locate(sample, page=1, quote="the error drops by a factor of two")
    assert (m.status, m.page) == ("moved", 2)


def test_page_out_of_range(sample):
    assert locate(sample, page=99, quote="the error drops by a factor of two").page == 2


def test_typographic_differences(sample):
    assert locate(sample, quote="simplest explicit finite\u2011difference\n scheme").status == "exact"


def test_small_misquote_is_fuzzy(sample):
    m = locate(sample, page=2, quote="the error drops by the factor of two")
    assert m.status == "fuzzy" and m.rects


def test_occurrence_beyond_the_last_is_reported(sample):
    m = locate(sample, page=2, quote="the error drops by a factor of two", occurrence=5)
    assert m.rects and "only 1" in m.detail


def test_invented_quote_is_missing(sample):
    m = locate(sample, quote="neural networks outperform every classical solver by far")
    assert m.status == "missing" and not m.rects


@pytest.mark.parametrize("typo, status", [
    ("the scheme is stab1e whenever", "refuted"), ("n0 linear solver", "refuted"), ("(G reater", "refuted"),
    ("the scheme is stable whenever", "exact"), ("needs no linear  solver", "exact"), ("", "exact")])
def test_claimed_typo_is_compared_with_the_text(sample, typo, status):
    assert locate(sample, page=2, quote="the scheme is stable whenever", typo=typo).status == status


def test_equation_box(sample):
    m = locate(sample, page=1, equation="3")
    assert m.status == "exact"
    assert m.rects[0].height > 20 and m.rects[0].width > 200


def paper(*extra):
    """Two paragraphs of prose from x=60 to x=540 and the given (x, y, text) lines."""
    page = pymupdf.open().new_page()
    for y in (60, 300):
        page.insert_textbox((60, y, 540, y + 100), "Ordinary prose that fills the whole line of text. " * 12,
                            fontsize=10, align=3)
    for x, y, text in extra:
        page.insert_text((x, y), text, fontsize=10)
    return mr.PageText(page)


def test_equation_box_starts_at_the_column_edge():
    pt = paper((250, 200, "a = b + c + d + e + f + g + h + i + j"), (525, 200, "(1)"),
               (250, 230, "k = l + m + n + o + p + q + r + s + t"), (525, 230, "(2)"))
    box = pt.equation("(2)")
    assert box.x0 < 62 and 210 < box.y0 < 225 and 230 < box.y1 < 245


def test_dense_equations_do_not_overlap():
    rows = [(x, y, t) for y, n in ((200, 1), (213, 2), (226, 3))
            for x, t in ((250, "a = b + c + d + e + f + g"), (400, "(k)"), (525, f"({n})"))]
    pt = paper(*rows, (300, 206, "i=0"), (300, 219, "i=0"))
    boxes = [pt.equation(f"({n})") for n in (1, 2, 3)]
    assert boxes[0].y1 <= boxes[1].y0 and boxes[1].y1 <= boxes[2].y0


def test_equation_number_on_the_next_line():
    pt = paper((60, 200, "a long formula that fills the column " * 2), (525, 214, "(3)"))
    box = pt.equation("(3)")
    assert box.y0 < 192 and box.y1 > 205


def test_reference_in_prose_is_not_the_equation():
    assert paper((60, 200, "as shown in (7) above")).equation("(7)") is None


def test_badges_stand_at_the_edge_of_their_column(tmp_path):
    pdf = pymupdf.open()
    page = pdf.new_page()
    text = "Some words that fill the column from edge to edge so that it looks like a paper. " * 5
    page.insert_textbox((50, 60, 290, 300), text + "leftmark", fontsize=10)
    page.insert_textbox((310, 60, 550, 300), text + "rightmark", fontsize=10)
    pdf.save(tmp_path / "two.pdf")
    doc = mr.Document(tmp_path / "two.pdf")
    assert locate(doc, quote="leftmark").badge_x < 60
    assert 300 < locate(doc, quote="rightmark").badge_x < 320


def test_quote_used_when_the_equation_is_missing(sample):
    quote = "since the stability condition is still satisfied"
    both, plain = locate(sample, page=2, quote=quote, equation="(99)"), locate(sample, page=2, quote=quote)
    assert both.rects == plain.rects and both.badge_x == plain.badge_x < 100


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_rotated_page(tmp_path, angle):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((100, 100), "a sentence on a rotated page")
    page.set_rotation(angle)
    doc.save(tmp_path / "r.pdf")
    rotated = mr.Document(tmp_path / "r.pdf")
    m = locate(rotated, quote="on a rotated page")
    assert m.status == "exact" and rotated.rect(1).contains(m.rects[0])


# ---- text to HTML

def test_html_is_escaped_and_math_is_kept():
    out = mr.to_html("<script>x</script> $a_b < c_d$ and $5 or $6, see [#2] and [#9], [3]", {(1, 2): "wrong"}, 1)
    assert "<script>" not in out
    assert '<span class="math">a_b &lt; c_d</span>' in out
    assert "$5 or $6" in out
    assert '<span class="bd wrong">1.2</span>' in out
    assert "[#9]" in out and "[3]" in out


def test_cards_do_not_overlap():
    hs = [80, 120, 60, 200]
    ys = mr.stack([700, 705, 710, 715], hs, 842)
    assert all(ys[i] + hs[i] < ys[i + 1] for i in range(3))
    assert ys[0] >= 14 and ys[-1] + hs[-1] <= 842


# ---- whole program

def test_check_writes_a_fix_prompt(tmp_path, capsys):
    f = tmp_path / "r.json"
    f.write_text(one_mark(quote="neural networks outperform every classical solver"), encoding="utf-8")
    assert mr.main([str(SAMPLE), str(f), "-o", str(tmp_path / "out"), "--check"]) == 1
    assert "neural networks" in (tmp_path / "out" / "fix-prompt.txt").read_text(encoding="utf-8")
    f.write_text(one_mark(quote="needs no linear solver"), encoding="utf-8")
    assert mr.main([str(SAMPLE), str(f), "-o", str(tmp_path / "out"), "--check"]) == 0
    assert not (tmp_path / "out" / "fix-prompt.txt").exists()


def test_broken_json_prompt_does_not_ask_to_delete_findings(tmp_path):
    f = tmp_path / "r.json"
    f.write_text('{"issues":[{"title":"a "quoted" word"}]}', encoding="utf-8")
    assert mr.main([str(SAMPLE), str(f), "-o", str(tmp_path / "out")]) == 2
    prompt = (tmp_path / "out" / "fix-prompt.txt").read_text(encoding="utf-8")
    assert "not valid JSON" in prompt and "delete" not in prompt


def test_browser_that_does_not_start_is_a_clear_error(tmp_path, capsys):
    args = [str(SAMPLE), str(REVIEW), "-o", str(tmp_path / "out"), "--browser", str(tmp_path / "nope")]
    assert mr.main(args) == 2
    assert "the browser failed" in capsys.readouterr().err


def test_broken_browser_does_not_trigger_a_download(monkeypatch):
    class Playwright:
        class chromium:
            @staticmethod
            def launch(**kw):
                raise mr.BrowserError("Host system is missing dependencies" if not kw else "chrome is not found")
    monkeypatch.setattr(mr.subprocess, "run", lambda *a, **k: pytest.fail("download started"))
    with pytest.raises(mr.BrowserError, match="missing dependencies"):
        mr.launch(Playwright, None)


def test_refuted_marks_are_left_out(tmp_path, capsys):
    good = {"page": 1, "kind": "wrong", "quote": "needs no linear solver", "note": "goodnote"}
    bad = {"page": 1, "kind": "wrong", "quote": "needs no linear solver", "note": "badnote", "typo": "n0 linear"}
    f, out = tmp_path / "r.json", tmp_path / "out"
    f.write_text(json.dumps({"issues": [{"title": "mixed", "severity": "minor", "marks": [bad, good]},
                                        {"title": "invented", "severity": "cosmetic", "marks": [bad]}]}), encoding="utf-8")
    assert mr.main([str(SAMPLE), str(f), "-o", str(out), "--check"]) == 1
    assert mr.main([str(SAMPLE), str(f), "-o", str(out)]) == 0
    text = pymupdf.open(out / "sample_annotated.pdf")[0].get_text()
    assert "goodnote" in text and "1.2" in text and "badnote" not in text
    assert "invented" not in (out / "report.html").read_text(encoding="utf-8")
    assert "n0 linear" in (out / "fix-prompt.txt").read_text(encoding="utf-8")


def test_cosmetic_finding_needs_the_faulty_text(sample):
    quote = "the scheme is stable whenever"
    assert locate(sample, page=2, quote=quote, cosmetic=True).status == "refuted"
    assert locate(sample, page=2, quote=quote, cosmetic=True, kind="context").status == "exact"
    assert locate(sample, page=2, quote=quote, cosmetic=True, typo="is stable whenever").status == "exact"


@pytest.mark.parametrize("note, unproven", [
    ("Missing closing parenthesis.", True), ("Опечатка в слове.", True), ("The limit is 1/2.", False)])
def test_claims_about_characters_without_proof_are_flagged(sample, note, unproven):
    assert locate(sample, page=2, quote="the scheme is stable whenever", note=note).unproven == unproven


def test_typos_are_not_refuted_by_the_text_of_a_scan(tmp_path):
    src = pymupdf.open(SAMPLE)
    scan = pymupdf.open()
    page = scan.new_page(width=src[0].rect.width, height=src[0].rect.height)
    page.insert_image(page.rect, pixmap=src[0].get_pixmap(dpi=40))
    page.insert_text((100, 100), "words that OCR has read", render_mode=3)
    scan.save(tmp_path / "scan.pdf")
    doc = mr.Document(tmp_path / "scan.pdf")
    m = locate(doc, quote="words that OCR has read", typo="w0rds that")
    assert doc.scanned and m.status == "exact" and m.unproven
    assert not mr.Document(SAMPLE).scanned


@pytest.mark.parametrize("verified", [True, False])
def test_unverified_review_is_marked_as_a_draft(tmp_path, verified):
    f = tmp_path / "r.json"
    f.write_text(json.dumps({"language": "ru", "verified": verified, "issues": [{"title": "t", "severity": "minor", "marks": [
        {"page": 1, "kind": "wrong", "quote": "needs no linear solver", "note": "n"}]}]}), encoding="utf-8")
    assert mr.main([str(SAMPLE), str(f), "-o", str(tmp_path / "out")]) == 0
    text = pymupdf.open(tmp_path / "out" / "sample_annotated.pdf")[0].get_text()
    assert ("Черновик" in text) != verified
    assert ("Черновик" in (tmp_path / "out" / "report.html").read_text(encoding="utf-8")) != verified


def test_verify_file_holds_the_review_and_the_text(tmp_path):
    assert mr.main([str(SAMPLE), str(REVIEW), "-o", str(tmp_path), "--check"]) == 0
    text = (tmp_path / "verify.md").read_text(encoding="utf-8")
    again = mr.parse_review(text)[0]
    original = mr.parse_review(REVIEW.read_text(encoding="utf-8"))[0]
    assert again.issues == original.issues
    assert "--- page 2 ---" in text and "the error drops by a factor of two" in text.partition("# Text of the PDF")[2]


def test_full_run_cyrillic_missing_quote_and_long_note(tmp_path):
    review = {"language": "ru", "title": "Проверка", "issues": [{
        "title": "Заголовок", "severity": "major", "problem": "Текст $x^2$ [#1]", "fix": "> замена",
        "marks": [
            {"page": 1, "kind": "wrong", "quote": "needs no linear solver", "note": "Русская заметка $\\frac{a}{b}$"},
            {"page": 2, "kind": "conflict", "quote": "такой цитаты в файле точно нет", "note": "потерялась"},
            {"page": 2, "kind": "context", "note": "Очень длинная заметка. " * 250}]}]}
    f = tmp_path / "r.json"
    f.write_text(json.dumps(review, ensure_ascii=False), encoding="utf-8")
    assert mr.main([str(SAMPLE), str(f), "-o", str(tmp_path / "out")]) == 0
    doc = pymupdf.open(tmp_path / "out" / "sample_annotated.pdf")
    assert doc.page_count == 2
    assert "Русская заметка" in doc[0].get_text()
    assert "потерялась" in doc[1].get_text() and "не найдена" in doc[1].get_text()
    assert doc[1].rect.height > 850                       # the page grew to fit the long note
    assert (tmp_path / "out" / "report.pdf").stat().st_size > 1000
    assert "Что не так" in (tmp_path / "out" / "report.html").read_text(encoding="utf-8")
