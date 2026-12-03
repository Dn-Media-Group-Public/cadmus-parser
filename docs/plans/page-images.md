# Plan: extract and caption the images of PDF pages

**Status: DRAFT, all design decisions agreed in discussion; ready for review.** Supersedes the earlier draft `page-caption.md` (captioning only).

## Problem / Goal

Images inside PDFs are mostly lost today:

1. A page without a text layer goes through `page-ocr` (`ocr.ocr_page`): Tesseract first, the remote OCR when Tesseract is poor. The layout chain runs only when the job asked for `layout` **and** Tesseract found at least `min_text_chars` (200) characters. So for exactly the pages with little or no text (a photo, a drawing, a stamp, a mostly redacted page, handwriting), layout never runs.
2. A page with a text layer is never looked at as an image at all: its embedded images are left alone (`reference.md`, Figure extraction). This includes OCR'd scans, whose text layer is untrusted, and born-digital pages with photos.
3. Only layout crops (`page-NNNN/fig-N.png`) ever become members, so a client that wants the picture of such a page has to re-render the PDF itself, outside the sandbox the parser exists to provide.
4. Nothing describes these images. The docstring of `ocr_page` says "a photo without text is the caption's job", but no code path makes that so for a PDF page, while a standalone image file gets `_SCENE_:` plus OCR text.

Goal: every image of a PDF page that is worth having is **extracted as an image member** and, when the job asked for `caption`, **captioned by the normal image chain**, in addition to the page's text. No page-image special case: a full-page image is a figure whose bbox is the page.

## Design

### The rules, per page

The same rules apply to every page; a page with no text layer simply has an empty rule 1.

1. **Text layer.** If the page has a text layer, its text (pdfium) is the page text, always, trusted or not.
2. **Dominant image (union coverage >= `min_object_cover`, 0.9).** The union area of the page's image objects (so a page scanned as tiles counts) covers at least 90% of the page. The page is then a scan and is **OCRed** (Tesseract, remote OCR when poor; `CADMUS_OCR_MAX_PAGES` still bounds how many pages are OCRed), and that OCR text is **appended** to the page text (rule 1). There is no dedup: an OCR'd scan carries its content twice (layer + our OCR). Known tradeoff; see Alternatives. Then the Tesseract pass decides the image output (tiers below).
3. **Smaller images (each < 0.9).** Every embedded image object below the dominant threshold is extracted **individually** from the PDF at native resolution (pdfium image object -> PNG), on any page, text layer or not. No layout, no OCR of the page for this.
4. **Every extracted image is captioned** when the job asked for `caption` (and the sidecar is configured), by the normal image chain.

### Tiers (rule 2 only: one Tesseract pass decides)

Tesseract already runs on a scanned page (it is the layout gate today). Its text length and **word coverage** (sum of the word-box areas / page area, from the `image_to_data` boxes `_tesseract` already makes; no extra pass) place the page in a tier:

| Tier | Test | Image output | Layout |
|---|---|---|---|
| **C. text-rich** | Tesseract text >= `min_text_chars` (200, existing) | layout crops, as today | runs when the job asked for it |
| **A. nothing readable** | not C, and word coverage <= `text_cover` (0.01) | one full-page figure | never |
| **B. image with a little text** (caption, title, stamp, sparse text) | not C, and word coverage > `text_cover` | one full-page figure, text included | never |

- **Layout is not asked to find near-full-page images.** Layout models are trained on text pages with a few figures; a full-page picture is out of distribution and can come back empty without any signal. If layout later proves reliable on tier B, it can run there with the whole page as the fallback; not in this plan.
- A and B differ only in what is recorded (`tier` in `pages.json`). They are kept apart because their thresholds are separate knobs and may diverge; both are extracted and captioned the same way.
- `min_text_chars` 200 and `text_cover` 0.01 are initial defaults to be tuned; both are options.
- **Rejected: Tesseract's own image-block classification** (`ocr_photo` in hOCR, `PT_*_IMAGE`) as the gate: photo blocks are reported on text pages and missed on image pages. Text volume is the reliable signal.
- **Word coverage, not word count, for A vs B**: independent of page size and DPI.

### What a figure is

All images are normal figure members `<pdf>.d/page-NNNN/fig-N.png`, in page order, recorded in `figures/<pdf.rel>/figures.json` with `label: "picture"` and a `bbox` in page pixels (for a full-page figure: the whole page). They go through the normal image chain (thumbnail, metadata, `caption`, OCR, `media-markdown`); `FIGURE_NAME` already keeps them out of layout. There is **no `page.png`, no new name pattern and no OCR skip** for them: a full-page figure is OCRed like any crop, so a tier B caption's text appears both in the page section and in the figure's own `.md`. Same as crops today.

Pixels:

- **Full-page figure (tiers A/B):** the embedded object when a single image object covers at least `min_object_cover` of the page (native resolution, not a re-render); otherwise (tiles, no such object, or extraction failure) the page rendered at `CADMUS_OCR_DPI`, the scratch PNG `pdf_markdown` already makes.
- **Smaller embedded images (rule 3):** the object at native resolution. When extraction fails, the image is skipped with a note (no render fallback: the bbox crop of a render is not worth it).
- **Native resolution is kept**, bounded only by `Image.MAX_IMAGE_PIXELS`; no `max_side` downscale (the caption already downscales).

### Filters (all candidates, rule 3 and full-page figures)

Applied before a member is created; a filtered candidate gets a note and a `pages.json` entry, and costs no caption call:

- **Minimum size:** area below `min_area_frac` (0.01 of the page, the layout option reused) is skipped, so icons, bullets and spacers never become members.
- **Blank:** pixel standard deviation below `min_stddev` (default about 2 on a 0-255 scale, Pillow `ImageStat`) is skipped (blank pages, solid masks).
- **Dedup:** a per-file content hash of the decoded pixels. The first occurrence becomes a member and is captioned; repeats (logos, headers, watermarks) are skipped with a note.

### Caps

The existing figure caps apply: `max_figures` per page (30) and `max_figure_members` per file (tightening the layout profile's own cap), with a note when it stops. No new member cap and no separate caption cap (`max_figure_members` bounds the vision calls; a dedicated `max_caption_images` can be added if real data shows cost problems).

### Captions

The caption lives **only on the image member** (`parsed/<pdf>.d/page-NNNN/fig-N.md`, `_SCENE_:`), for crops, embedded images and full-page figures alike. It is not copied into the PDF's own markdown. The existing `caption` profile and its `prompt` are reused (`POST /process` carries no prompt; the operator tunes `prompt` per profile); no `caption-page` feature.

### Records

`pages.json` next to `figures.json`: `images/<pdf.rel>/pages.json`, one entry per page that was OCRed or had image candidates: `{page, coverage, tier: "A"|"B"|"C"|null, text_chars, word_cover, candidates: [{kind: "page"|"object", member | null, skipped: null|"small"|"blank"|"duplicate"|"extract-failed"}]}`. It makes the tiering and the filters inspectable.

### Options

New in `options["page-ocr"]`: `text_cover` (0.01), `min_object_cover` (0.9), `min_stddev` (about 2). Reused as they are: `min_text_chars` (200), `min_area_frac` (0.01), `max_figures`, `max_figure_members`.

### Not changed

- Standalone image files (already one unit, with OCR, captioned).
- The caption sidecar protocol and the layout sidecar.
- A page's text layer is never replaced or de-duplicated (rule 1/2).
- Layout on tier C pages (now also reached by text-layer pages that have a dominant image).
- Output for PDFs with no page images (no image objects, only tiny ones) stays byte-identical.

### Alternatives and known limits

- **Dedup of layer text against our OCR** (fuzzy line matching) would remove the duplicated content on OCR'd scans; rejected for now as expensive and bug-prone. Upgrade path if the duplication hurts search or LLM reading.
- **Skipping the added OCR when the layer already has >= `min_text_chars`** was rejected: the text layers of the target dataset are untrusted OCR overlays.
- A tiled scan **with** a text layer yields one caption per tile (rule 3 extracts them individually) when no tile reaches 0.9 and the union rule sends the page through rule 2: it is then one full-page figure from the render, and its tiles are not extracted separately. (Implementation to make this explicit and test it.)

## Implementation order

1. `ocr.py`: word coverage in `_tesseract` from the `image_to_data` boxes, returned with the text; `probe_page` (Tesseract only) and the tier decision; `ocr_page` returns `tier` and `word_cover` and runs layout only for tier C.
2. `page_ocr.py` / `pdf_markdown`: per page, read the image objects from pdfium (union coverage, sizes, bboxes); route pages to rule 2 (OCR + tiers, appended to the layer text) or rule 3 (individual extraction); emit full-page figures and embedded images as `fig-N.png` members in page order through the existing figure machinery; filters (size, blank, dedup), caps and notes; write `pages.json`. Fix the stale `ocr_page` docstring ("a photo without text is the caption's job") and the "no page image is ever an output" statement.
3. Option defaults (`PAGE_DEFAULTS`) and the `page_ocr` docstring and option list.
4. Tests (below).
5. Docs; move this plan to `docs/implemented-plans/` and update both indexes.

## Tests

With stub sidecars and generated PDFs (no real documents):

- Scanned page, no text layer, no text: tier A, one full-page `fig-1.png` in `index.json` with thumbnail and metadata, extracted from the embedded object at native size, `figures.json` has a page-sized `picture`, layout never called.
- Scanned page with a short caption under a large picture: tier B, full-page figure, the caption text in the page section, `pages.json` tier B.
- Scanned text-rich page: tier C, layout crops as today, no full-page figure.
- OCR'd scan (text layer + dominant image): text layer text and our OCR text both in the page section (appended, no dedup), tier decides the figures.
- Tiled scan (several image objects, union >= 0.9): one full-page figure from the render, no per-tile members.
- Born-digital page with a text layer and a few small images: pdfium text only, each image extracted individually at native size, no Tesseract run, no layout.
- Born-digital page with no images: output byte-identical to today.
- Extraction failure of a full-page object: falls back to the render; of a small object: skipped with a note.
- Filters: a tiny image, a blank image and a repeated logo are not extracted; each gets a `pages.json` entry and a note.
- `max_figure_members` reached: stops with a note, the rest of the document is intact.
- `caption` on: each figure member has `_SCENE_:`; `caption` off: no caption call, figures still extracted.
- Image file, video, audio and PDFs without image objects: output byte-identical before and after.
- Thresholds: `text_cover`, `min_text_chars`, `min_object_cover`, `min_stddev` change the outcome.

## Files to change

| File | Change |
|---|---|
| `server/cadmus_parser_server/ocr.py` | word coverage from the TSV boxes; `probe_page`; tier decision; `ocr_page` returns `tier`/`word_cover`, layout only for tier C; fix the docstring; `PAGE_DEFAULTS` gets `text_cover`, `min_object_cover`, `min_stddev` |
| `server/cadmus_parser_server/page_ocr.py` | image-object listing and union coverage, rule 2/3 routing, full-page and embedded figure emission as `fig-N.png`, filters, `pages.json`, docstring and option list |
| `server/cadmus_parser_server/parse.py`, `media_markdown.py`, `wrapper.py` | no change expected (figures go through the existing image chain; no new feature) |
| server tests | cases above |

## Docs to update

`docs/reference.md` (Figure extraction: the rules, tiers, embedded images, filters, `pages.json`, the reversed "left alone" and "no page image is ever an output" statements; Caption: images of PDF pages), `docs/processors.md` (`page-ocr` section: rules, tiers and new options; `caption`), `docs/plans/index.md` (link this plan), and on implementation `docs/implemented-plans/index.md` plus a "See also" link to the implemented plan in each updated section.
