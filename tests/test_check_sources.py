"""No test here uses the network: the answers of the databases are replaced."""
import json
import sys
from pathlib import Path

import pymupdf
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import check_sources as cs  # noqa: E402
import margin_review as mr  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(url, *a, **kw):
        raise cs.Unknown("no network in tests")
    monkeypatch.setattr(cs, "fetch", refuse)


def make_pdf(path, body, refs, indent=10, gap=6):
    """A page of text and a page with a reference list; refs are lists of printed lines."""
    pdf = pymupdf.open()
    page = pdf.new_page()
    for i, ln in enumerate(body):
        page.insert_text((60, 80 + 14 * i), ln, fontsize=10)
    page = pdf.new_page()
    page.insert_text((60, 80), "References", fontsize=14)
    y = 100
    for ref in refs:
        for i, ln in enumerate(ref):
            page.insert_text((60 + (indent if i else 0), y), ln, fontsize=10)
            y += 12
        y += gap
    pdf.save(path)
    return pymupdf.open(path)


HANGING = [["Jane Smith and Bob Jones. A theory of small", "things that matter. Journal of Tests, 2019."],
           ["Ran El-Yaniv, Ann Lee, and Tom Fox. Selective", "answers for hard questions. arXiv:2101.00001, 2021."],
           ["Kim Park. Never mentioned results about", "nothing in particular. Test Press, 2020."]]


def test_author_year_list(tmp_path):
    doc = make_pdf(tmp_path / "a.pdf", ["It is known (Smith and Jones, 2019). El-", "Yaniv et al. [2021] disagree.",
                                        "See (Ghost et al., 2018). Models (Sonnet and GPT-4o, 2024)."], HANGING)
    entries, body = cs.read_references(doc)
    lost = cs.find_citations(entries, body)
    assert [bool(e.cited) for e in entries] == [True, True, False]
    assert entries[0].cited[0] == (1, "It is known (Smith and Jones, 2019).")
    assert [x[1] for x in lost] == ["Ghost et al., 2018"]
    assert cs.arxiv_id(entries[1]) == "2101.00001"


@pytest.mark.parametrize("citation", [
    "(Smith and Jones 2019)", "Smith & Jones (2019)", "(Smith, Jones, and others 2019)", "(see Smith et al., 2018, 2019)", "Smith [2019a]"])
def test_citation_styles(citation):
    entry = cs.Entry(1, 2, "Jane Smith and Bob Jones. A theory of small things. Journal of Tests, 2019.")
    cs.find_citations([entry], {1: f"As shown {citation} before."})
    assert entry.cited


def test_list_without_indent_is_split_by_gaps(tmp_path):
    entries, _ = cs.read_references(make_pdf(tmp_path / "a.pdf", ["x"], HANGING, indent=0, gap=4))
    assert [e.text.split()[0] for e in entries] == ["Jane", "Ran", "Kim"]


def test_numbered_list(tmp_path):
    refs = [[f"[{i}] A. Author{i}. Title of the work number {i},", "some journal, 2020."] for i in range(1, 6)]
    doc = make_pdf(tmp_path / "a.pdf", ["As in [1, 3-4] and [9], on the interval [0, 1]."], refs)
    entries, body = cs.read_references(doc)
    lost = cs.find_citations(entries, body)
    assert [e.label for e in entries if e.cited] == ["1", "3", "4"]
    assert [x[1] for x in lost] == ["[9]"]


def test_alphabetic_labels(tmp_path):
    refs = [["[ABC+22a] A. Abc. First title here, 2022."], ["[Bcd21] B. Bcd. Second title here, 2021."],
            ["[CDE+20] C. Cde. Third title here, 2020."]]
    entries, body = cs.read_references(make_pdf(tmp_path / "a.pdf", ["Known [ABC+22a, Bcd21] and [XYZ+19]."], refs))
    lost = cs.find_citations(entries, body)
    assert [bool(e.cited) for e in entries] == [True, True, False] and [x[1] for x in lost] == ["[XYZ+19]"]


def test_appendix_is_not_part_of_the_list(tmp_path):
    doc = make_pdf(tmp_path / "a.pdf", ["x"], HANGING)
    page = doc.new_page()
    page.insert_text((60, 80), "Appendix A", fontsize=14)
    page.insert_text((60, 100), "More text (Park, 2020).", fontsize=10)
    entries, body = cs.read_references(doc)
    cs.find_citations(entries, body)
    assert len(entries) == 3 and "Appendix" not in entries[-1].text
    assert entries[2].cited == [(3, "Appendix A More text (Park, 2020).")]


@pytest.mark.parametrize("text, number", [
    ("arXiv preprint arXiv:1312.5602, 2013", "1312.5602"), ("CoRR. arXiv:1312.56022013", "1312.5602"),
    ("URL https://arxiv.org/abs/2501.12948v2.", "2501.12948"), ("Journal 2501.12948", None)])
def test_arxiv_number(text, number):
    assert cs.arxiv_id(cs.Entry(1, 1, text)) == number


@pytest.mark.parametrize("text, title", [
    ("Jane Smith and Bob Jones. A theory of small things that matter. Journal of Tests, 2019.", "A theory of small things that matter"),
    ("Smith, J., and Jones, B. 2019. A theory of small things. In Proceedings of the 3rd Conference, 1-9.", "A theory of small things"),
    ("[3] J. Smith, “A theory of small things,” J. Tests, vol. 1, 2019.", "A theory of small things")])
def test_title_guess(text, title):
    assert cs.guess_title(cs.Entry(1, 1, text)) == title


ENTRY = cs.Entry(1, 1, "Jane Smith and Bob Jones. A theory of small things that matter. arXiv:2101.00001, 2019.", quote="Jane Smith")


@pytest.mark.parametrize("record, status", [
    (cs.Record("A Theory of Small Things that Matter", ["Jane Smith"], "2019", ""), "ok"),
    (cs.Record("A Theory of Small Things that Matter", ["Ivan Petrov"], "2019", ""), "other_authors"),
    (cs.Record("Soil bacteria of the northern steppe", ["Ivan Petrov"], "2019", ""), "other_paper"),
    (cs.Record("Little things, revisited and extended", ["Bob Jones"], "2020", ""), "other_title"),
    (None, "absent_id")])
def test_identifier_is_compared_with_the_entry(record, status):
    assert cs.check(ENTRY, cs.ArxivAnswers({"2101.00001": record}, []), 0).status == status


def test_no_answer_is_never_a_finding():
    plain = cs.Entry(1, 1, "Jane Smith. A theory of small things that matter. Test Press, 2019. doi:10.1234/abc", cited=[(1, "x")])
    results = [cs.check(e, cs.ArxivAnswers(None, None), 0) for e in (ENTRY, plain)]
    assert [r.status for r in results] == ["unknown", "unknown"]
    ENTRY.cited = [(1, "x")]
    assert cs.make_review(results, [], "en")["issues"] == []


def search_with(monkeypatch, title, *authors):
    def answer(url, *a, **kw):
        if "crossref" in url:
            return {"message": {"items": [{"title": [title], "author": [{"family": x} for x in authors]}]}}
        return {"results": []}
    monkeypatch.setattr(cs, "fetch_json", answer)


def test_generic_title_by_other_authors_is_not_an_accusation(monkeypatch):
    search_with(monkeypatch, "Introduction to reinforcement learning", "Ghasemi")
    sutton = cs.Entry(1, 1, "Sutton, Richard S and Barto, Andrew G. Introduction to reinforcement learning. MIT Press, 1998.")
    assert cs.check(sutton, cs.ArxivAnswers({}, []), float("inf")).status == "not_found"


def test_real_title_with_invented_authors(monkeypatch):
    search_with(monkeypatch, "A theory of small things that matter", "Petrov")
    entry = cs.Entry(1, 1, "Jane Smith and Bob Jones. A theory of small things that matter. Journal of Tests, 2019.")
    assert cs.check(entry, cs.ArxivAnswers({}, []), float("inf")).status == "other_authors"


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/x", "http://localhost/x", "http://192.168.1.1/", "file:///etc/passwd", "http://[::1]/"])
def test_local_addresses_are_not_opened(url):
    with pytest.raises(cs.Unknown):
        cs._require_public(url)


@pytest.mark.parametrize("lang", ["en", "ru"])
def test_findings_land_in_the_margin(tmp_path, lang):
    """The contract with margin_review.py: it reads the JSON and finds every quote."""
    path = tmp_path / "a.pdf"
    doc = make_pdf(path, ["It is known (Smith and Jones, 2019). El-", "Yaniv et al. [2021] disagree.", "See (Ghost et al., 2018)."], HANGING)
    entries, body = cs.read_references(doc)
    lost = cs.find_citations(entries, body)
    other = cs.Record("Costs $5 and *more* [x]", ["A"], "2020", "")
    results = [cs.Result(entries[0], "other_paper", other, "10.1/x"), cs.Result(entries[1], "ok", dead_links=[("https://x.org/a_b", "HTTP 404")]),
               cs.Result(entries[2], "not_found")]
    review, warnings = mr.parse_review(json.dumps(cs.make_review(results, lost, lang)))
    assert not warnings and len(review.issues) == 4
    pdf = mr.Document(path)
    assert {mr.locate(m, pdf).status for m in review.marks} == {"exact"}


def test_command_line_offline(tmp_path, capsys):
    make_pdf(tmp_path / "a.pdf", ["It is known (Smith and Jones, 2019). El-", "Yaniv et al. [2021] disagree."], HANGING)
    assert cs.main([str(tmp_path / "a.pdf"), "--offline", "--lang", "ru"]) == 0
    assert "Yaniv et al. [2021] disagree" in (tmp_path / "a-review" / "sources.md").read_text(encoding="utf-8")
    assert cs.main([str(ROOT / "examples" / "sample.pdf"), "-o", str(tmp_path)]) == 2
    assert "no reference list" in capsys.readouterr().err
