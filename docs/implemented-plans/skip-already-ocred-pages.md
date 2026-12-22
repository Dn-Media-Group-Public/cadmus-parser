# Skip OCR on PDF pages that are already OCRed

**Status: implemented.** All items under "Decisions" were agreed in discussion.

## Problem / Goal

A PDF page is a scan when its image objects cover `min_object_cover` (0.9) of it, and every scan is OCRed, also when it already carries an OCR text layer
([figure extraction](../implemented-plans/figure-extraction.md)). On a 255-page, previously OCRed file in an article-graph sample, all 255 pages went to the OCR model,
although 187 already had a hidden text layer. It was by far the slowest file (about 37 minutes, most of it in OCR calls that timed out).

Goal: do not OCR such pages again unless the `ocr` profile asks for it.

## Decisions

1. An already OCRed page is a scan page with a meaningful amount of **hidden** text: at least `CADMUS_OCR_MIN_CHARS` (20) characters.
2. Hidden means either invisible text, or visible text behind the image.
3. Skipped pages still run the layout chain (figures, tables, redactions).
4. A profile setting controls it.
5. No router call on skipped pages (see "Skipped pages"), with a word threshold slightly higher than the router's.
6. A `full` layout profile contributes only figure links on a skipped page.
7. Skipped pages count against `CADMUS_OCR_MAX_PAGES` when they run layout.

## Design

### Detection (`page_ocr.py`)

A text object is hidden when:

- its render mode is invisible (`FPDF_TEXTRENDERMODE_INVISIBLE` = 3, or clip only = 7), or
- an image object painted **after** it contains the centre of its bounding box (pdfium enumerates objects in paint order).

A page is already OCRed when it is in `dominant` (scan) and the characters of its hidden text objects (`FPDFTextObj_GetText`) add up to at least `ocr.MIN_CHARS`.
Visible text on top is ignored: stamps over an OCR layer are normal (no page of the sample had *only* invisible text).
A page whose objects cannot be read is not already OCRed, so it is OCRed as today.

Known limits:

- Image transparency is not examined: text under a transparent overlay (a watermark on a born-digital page) counts as hidden. The page keeps its text layer, which is the right text.
- Bounds of objects inside form XObjects are in the form's coordinates (`_objects` has the same limit today). Invisible render mode is unaffected.
- A bad OCR layer is kept. `reocr` is the way out.

### Setting

`reocr` (boolean, default `false`) on a profile in `CADMUS_OCR_PROFILES`. `true` gives today's behaviour.

The decision is made in the parser before any call to the sidecar, so the value has to reach it: `overlay.py` copies it into the `CADMUS_OCR_TABLE` entry,
and `wrapper.py` sets `CADMUS_OCR_REOCR=1` in the job's environment when the job's `ocr` profile has it. A deployment that writes the table itself sets it there.

**This changes the default behaviour** for existing deployments.

### Skipped pages

- The page unit manifest gets `"ocr": false`; `ocr_page` then makes no `ocr` call. The layout chain, orientation, crops and redactions are unchanged.
- The page text is the existing text layer, followed by the figure links.
- The page is still treated as a scan: the full-page bitmap is **not** extracted as an image object.
- Without a layout chain the page is not rendered and yields no figures.
- A note says `page N already OCRed: not re-OCRed`; `pages.json` gets `"already_ocred": true`.
- No `ocr-route` call. The layout chain is `layout` when `count_words(hidden text)` is at least the new option `options["page-ocr"]["ocred_min_words"]` (30; `router_min_words` is 20), else `layout-image`.
- A `full` layout profile's Markdown is dropped, only its figure links are kept: it would duplicate the existing text, or replace it, which is re-OCR by another route.
- Skipped pages that run layout count against `CADMUS_OCR_MAX_PAGES`: they are still rendered and sent to a model.
- Images and video frames are unaffected (they have no text layer).

## Implementation order

1. Detection function in `page_ocr.py`, with tests on generated PDFs: invisible text over an image; visible text then image; image then visible text (not hidden);
   invisible text under 20 characters; an OCR layer plus a visible stamp.
2. `"ocr": false` through `run_pages` / `PageOcr` / `ocr_page`; test that no `ocr` or `ocr-route` call is made and layout still runs.
3. `reocr`: `overlay.py`, `wrapper.py`, tests for both.
4. Docs.

## Files to change

| File | Change |
|---|---|
| `server/cadmus_parser_server/page_ocr.py` | detection; `ocr` flag in the page unit; note and `pages.json` field |
| `server/cadmus_parser_server/ocr.py` | `ocr_page` without the OCR text and router calls; `ocred_min_words` in `PAGE_DEFAULTS`; no `full` Markdown |
| `server/cadmus_parser_server/overlay.py` | copy `reocr` into the `ocr` table |
| `server/cadmus_parser_server/wrapper.py` | `CADMUS_OCR_REOCR` in the job environment |
| `server/tests/test_page_ocr.py`, `test_overlay.py`, wrapper tests | tests above |

The `ocr-sidecar` should need no change (it is expected to ignore the extra profile key; verify).

## Docs to update

- `docs/reference.md`: the `reocr` profile field; the `ocred_min_words` option; rule (2) of "Images of PDF pages".
- `docs/processors.md`: `page-ocr`.
- `docs/CHANGES.md`: the changed default.
