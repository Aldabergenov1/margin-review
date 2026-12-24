# margin-review

Turns a PDF and a list of findings into a PDF with review notes in the margin. Every note sits next
to the sentence or equation it is about, with real formulas and any alphabet.

[Русская версия](README.ru.md)

![A page with highlighted quotes and notes in the margin](docs/annotated.png)

*The review in this example was written by Claude Opus 5.6 working as an agent in Claude Code. The sample
document and its mistakes were made up for the demo, so it shows the format of the result and says nothing
about how well a model finds errors. Full output: [annotated PDF](examples/output/sample_annotated.pdf),
[report](examples/output/report.pdf).*

The review itself comes from whatever you like: ChatGPT, Claude, Gemini, a local model, a coding agent
or your own hands. It is a plain JSON file. The script never calls a language model and needs no API key.

## Quick start

1. **Get the review.** Open any chatbot that reads PDFs, attach your PDF and [PROMPT.md](PROMPT.md), and
   write: *Review this PDF following PROMPT.md.*
2. **Save the answer** as `review.json`. Code fences and text around the JSON do no harm.
3. **Run the script.** With [uv](https://docs.astral.sh/uv/getting-started/installation/) there is nothing
   else to install:

   ```
   uv run https://raw.githubusercontent.com/Aldabergenov1/margin-review/main/margin_review.py paper.pdf review.json
   ```

The result is in `paper-review/`:

| File | Contents |
|---|---|
| `paper_annotated.pdf` | your PDF with highlights and a margin full of notes |
| `report.pdf`, `report.html` | issues by severity: screenshots, what is wrong, how to fix it |
| `verify.md` | a task for a second opinion that removes false findings, see below |
| `fix-prompt.txt` | appears only if some quotes were not found, see below |

To try it without a chatbot, clone the repository and run it on the sample, a made-up note with
deliberate mistakes:

```
uv run margin_review.py examples/sample.pdf examples/review.json
```

<details>
<summary>Without uv</summary>

Python 3.10 or newer:

```
pip install pymupdf playwright markdown-it-py rapidfuzz
python margin_review.py paper.pdf review.json
```
</details>

The script uses a Chromium-based browser to typeset the notes. It takes the one from Playwright, Chrome
or Edge, and if there is none, downloads a headless Chromium once (about 140 MB on Windows).

## Removing false findings

Chatbots invent problems: they misread a character in the page image, or call a correct citation wrong. Two things help.

**The script refutes invented typos.** For a claim about characters the chatbot has to give the faulty text in the
field `typo`. If the PDF does not contain it, or the field is empty in a cosmetic finding, the note is left out and listed in
the terminal. In a scan the text comes from OCR and proves nothing, so there such notes are only flagged.

**A second opinion removes the rest.** Attach the PDF and `verify.md` to a *new* chat, better with another model, and
write: *Do the task in verify.md.* The file holds the review, the exact text of the PDF and instructions to refute every
finding. Save the JSON from the answer and run the script again. It must be a new chat: in the old one the model tends to
defend what it wrote. Until this is done, the PDF and the report carry the line "Draft: nobody has tried to refute these
notes yet".

Some false findings will survive this, so read the notes before you send them to anyone.

## Checking the references

`check_sources.py` looks up every entry of the reference list, without a language model:

```
uv run https://raw.githubusercontent.com/Aldabergenov1/margin-review/main/check_sources.py paper.pdf
```

![Notes next to references with wrong identifiers, wrong authors and a dead link](docs/sources.png)

*A made-up page with planted mistakes: [examples/references.pdf](examples/references.pdf).*

It reports identifiers that do not exist or lead to another paper, authors that do not match, dead links,
citations without an entry, entries nobody cites, and duplicates. Two files appear in `paper-review/`:

| File | Use |
|---|---|
| `sources.json` | the findings as a review. Print them in the margin together with your own: `margin_review.py paper.pdf review.json sources.json`, or alone. Written only if something was found |
| `sources.md` | every source with its database record and the sentences that cite it |

**Does the source support the claim?** A database cannot tell. Attach `sources.md` to the chatbot along with
the PDF and PROMPT.md, and it will compare the sentences with the sources it can open. Prefer a chatbot with
web search.

What to keep in mind:

- "Not found in the databases" is a reason to look, not a verdict. Books, theses and new papers are often
  missing. A database that did not answer gives "could not be checked", never a finding.
- Lists in the styles `[1]`, `1.`, `[ABC+24]` and author-year are recognized. Superscript citation numbers are not:
  for them only the entries are checked.
- [OpenAlex](https://openalex.org) has a daily limit, roughly a hundred title searches without a key. Entries with a DOI
  or an arXiv number do not use it up. A free key goes into the variable `OPENALEX_API_KEY`.
- `--lang ru` writes the notes in Russian, `--offline` only compares the citations with the list.

## When a quote is not found

Chatbots sometimes misquote or invent a passage. The script looks for each quote like this:

1. on the stated page, ignoring spaces, line breaks, hyphens, ligatures and quote styles;
2. on the other pages, because page numbers are often off by one;
3. approximately, if the quote is long enough. Such marks are listed in the terminal so you can check them.

If all of that fails, the note is still printed, with a red "quote not found" line, and
`fix-prompt.txt` appears. Paste it into the same chat and you get a corrected JSON. Treat a missing quote
as a warning sign: the finding behind it may be made up too.

A quote that is found proves only that the passage exists. Whether the criticism is right is for you to judge.

## With coding agents

Any agent that can read files and run commands can do the whole job. [AGENTS.md](AGENTS.md) describes the
steps. Clone the repository and ask:

> Review ~/papers/draft.pdf following AGENTS.md in the margin-review folder.

For Claude Code the repository also works as a skill:

```
git clone https://github.com/Aldabergenov1/margin-review ~/.claude/skills/margin-review
```

## Options

| Option | Effect |
|---|---|
| `-o DIR` | output folder |
| `--check` | only check the quotes and typos; exit code 1 if any is missing or refuted |
| `--strict` | build nothing if a quote is missing or a typo is refuted |
| `--no-report` | only the annotated PDF |
| `--browser PATH` | use this Chromium-based browser (also `MARGIN_REVIEW_BROWSER`) |
| `-` as the review | read the JSON from stdin |
| several JSON files | are joined into one review |

The format of the JSON is described in [PROMPT.md](PROMPT.md), with a complete example in
[examples/review.json](examples/review.json). Interface labels are in English or Russian, chosen by
`"language"`. For other languages add `"labels"` to the JSON, for example
`"labels": {"problem": "Was ist falsch", "fix": "Korrektur"}`; the keys are listed in `LABELS` at the top
of the script.

## Limits

- Scanned PDFs have no text to search. Run OCR first, for example with
  [OCRmyPDF](https://github.com/ocrmypdf/OCRmyPDF).
- Text inside pictures cannot be highlighted. Such notes go to the top of the page's margin.
- `"equation"` works for numbers in parentheses on the right side of the column.
- Links inside the PDF are not clickable in the annotated copy.

## Privacy

`margin_review.py` works on your computer and does not upload the document. It downloads only KaTeX, from
jsDelivr; without a network the notes are still built, with formulas shown as LaTeX source. What you attach
to a chatbot is covered by that service's terms, which matters for unpublished work and papers under
peer review.

`check_sources.py` sends titles, DOIs and arXiv numbers from the reference list to arXiv, doi.org, OpenAlex and
Crossref, and opens the links in it. The text of the document is not sent. `--offline` sends nothing.

## Development

```
uv run --with pytest --with-requirements margin_review.py python -m pytest
```

`examples/make_sample.py` rebuilds the sample PDF.

## License

[AGPL-3.0](LICENSE), the same as [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which does the PDF work.
