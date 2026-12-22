"""Scanned pages as page units (docs/implemented-plans/figure-extraction.md). The parent (`documents` for a PDF, `media-markdown` for an image) writes one unit manifest `page-NNNN.json`
per page ({page, image, prefix, layout}; `"ocr": false` and `words` for an already OCRed page) and runs the chain on it as a synthetic member, the idiom of caption-split; `page-ocr` accepts only those, claims them and leaves its
result (`page.json`: text, how, notes, figures, tables) and the crops in its `ctx.dir()`. It creates no member and no output: the parent assembles the text, and the figure crops
become real members of the real file, `<pdf>.d/page-0003/fig-1.png`, recursed by the parent in page order. The images of a PDF page (a full-page figure, or each embedded image) are figures too (docs/plans/page-images.md).
Options `options["page-ocr"]`: max_side (2048), score_min (0.3), min_side (64), min_area_frac (0.01), max_figures (30) per page, max_figure_members per file
(tightens the answering profile's own cap), workers (4), min_object_cover (0.9), min_stddev (2), router_min_words (20), ocred_min_words (30), orient_min_score (0.6), max_black_frac (0.95).
docs/implemented-plans/ocr-models.md: no tiers and no full-page figure for a scan: the router decides (text route or image route) and the layout chain finds the figures."""

import hashlib
import json
import os
import re

from cadmus_parser_server import layout, ocr
from cadmus_parser_server.asr import HANDLERS

UNIT_NAME = re.compile(r"^page-\d{4,}\.json$")
FIGURE_NAME = re.compile(r"^page-\d{4,}/(fig-\d+\.png|table-\d+\.md)$")  # what the parent made from a page: it never goes through layout again


def is_figure(file) -> bool:
    return bool(file.depth) and bool(FIGURE_NAME.match(file.name))


def _unit_of(file) -> dict | None:
    if file.index_address is None or not UNIT_NAME.match(file.name):
        return None
    try:
        with open(file.path) as f:
            u = json.load(f)
        return u if u["image"] and u["prefix"] else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class PageOcr:
    name, top_dirs, before = "page-ocr", (), HANDLERS

    def accepts(self, file) -> bool:
        return _unit_of(file) is not None

    def process(self, sink, file, ctx) -> None:
        ctx.claim()  # first: a page that fails is left out by its parent, never parsed as a file of its own
        from PIL import Image

        u = _unit_of(file)
        with Image.open(u["image"]) as img:
            img.load()
            res = ocr.ocr_page(img, ctx.options_of("page-ocr"), ctx.dir(), u["prefix"], u["layout"], bool(u.get("drop_whole")), u["words"] if u.get("ocr") is False else None)
        with open(os.path.join(ctx.dir(), "page.json"), "w") as f:
            json.dump(res, f)


def capped(file, ctx) -> bool:
    """An image extracted from a scanned page past the OCR page cap: OCRing it would undo the cap."""
    return is_figure(file) and os.path.isdir(os.path.join(ctx.work, "ocr-capped", os.path.dirname(file.rel)))


# ---- the parent's side --------------------------------------------------------------------------------------------

def run_pages(ctx, sink, file, pages: list, layout_ok: bool, drop_whole: bool = False, ocred: dict | None = None) -> list:
    """pages [(number, image path)] -> [page result or None], in order: the units are run in parallel as synthetic members of `file`. `ocred`: {number: word count} of the
    already OCRed pages, which get layout only."""
    o = {**ocr.PAGE_DEFAULTS, **ctx.options_of("page-ocr")}
    if ctx.options_of("ocr").get("langs"):
        sink.note("ocr: options.ocr.langs is ignored (the models detect the language themselves)")
    base, items = ctx.dir(), []
    for n, image in pages:
        name = f"page-{n:04d}.json"
        with open(os.path.join(base, name), "w") as f:
            skip = {"ocr": False, "words": ocred[n]} if ocred and n in ocred else {}
            json.dump({"page": n, "image": image, "prefix": f"page-{n:04d}", "layout": layout_ok, "drop_whole": drop_whole, **skip}, f)
        items.append((os.path.join(base, name), name))
    out = []
    for m in ctx.recurse_many(items, workers=int(o["workers"]), synthetic=True):
        try:
            with open(os.path.join(m.dir(m.claimed_by), "page.json")) as f:
                out.append(json.load(f))
        except (OSError, ValueError, TypeError):
            out.append(None)
    return out


def emit_figures(ctx, sink, file, pages: list, results: list) -> set:
    """The crops of every page as members of `file` (in page order, so the entries in index.json are in page order), and `figures/<rel>/figures.json`. A cap on members per
    file (the answering profile's `max_figure_members`, tightened by the job's) stops the extraction with a note; a table without markdown is recorded but not extracted."""
    o, records, count, stopped, kept = ctx.options_of("page-ocr"), [], 0, False, set()
    for (n, _), res in zip(pages, results):
        if not res:
            continue
        for note in res["notes"]:
            sink.note(f"{file.rel}: page {n}: {note}")
        caps = [int(c) for c in (res.get("max_figure_members"), o.get("max_figure_members")) if c]
        cap = min(caps) if caps else None
        for label, items in (("picture", res["figures"]), ("table", res["tables"])):
            for it in items:
                rec = {"page": n, "label": label, "member": None, "bbox": it["bbox"], "page_size": res["size"], "score": it.get("score"), "profile": res["profile"], "engine": res["engine"]}
                if it["file"] and cap is not None and count >= cap:
                    if not stopped:
                        sink.note(f"{file.rel}: figures stopped at page {n} (max_figure_members {cap})")
                    stopped = True
                elif it["file"]:
                    ctx.recurse(it["file"], it["member"])
                    rec["member"], count = it["member"], count + 1
                    kept.add(it["member"])
                records.append(rec)
        for it in res.get("redactions") or []:  # withheld content stays visible downstream: recorded, no file, no link
            records.append({"page": n, "label": "picture", "kind": "redaction", "member": None, "bbox": it["bbox"], "page_size": res["size"], "score": it.get("score"), "profile": res["profile"], "engine": res["engine"]})
    if records:
        sink.put_bytes(f"figures/{file.rel}/figures.json", json.dumps(records).encode(), "application/json")
    return kept


def want_layout(ctx, file) -> bool:
    return not is_figure(file) and (layout.enabled("layout") or layout.enabled("layout-image"))  # the wrapper sets a chain only when the job asked for that feature


def _objects(page) -> list:
    """[(bbox in render pixels, pdfium image object)] of the page's image objects (nested ones too)."""
    import pypdfium2.raw as raw

    k, h = ocr.DPI / 72, page.get_height()
    out = []
    for obj in page.get_objects(filter=(raw.FPDF_PAGEOBJ_IMAGE,), max_depth=15):
        l, b, r, t = obj.get_bounds()  # PDF points, y up
        out.append(((l * k, (h - t) * k, r * k, (h - b) * k), obj))
    return out


def _hidden_text(page) -> list:
    """The page's hidden text (an OCR layer), one non-empty string per object: text objects in an invisible render mode, or painted before an image that covers their centre. pdfium lists objects in paint order.
    ponytail: image transparency is not examined, and bounds inside form XObjects are in the form's coordinates."""
    import ctypes

    import pypdfium2.raw as raw

    textpage, images, out = page.get_textpage(), [], []  # the textpage of this same page instance: pdfium matches the objects by pointer
    for obj in reversed(list(page.get_objects(filter=(raw.FPDF_PAGEOBJ_TEXT, raw.FPDF_PAGEOBJ_IMAGE), max_depth=15))):
        l, b, r, t = obj.get_bounds()
        if obj.type == raw.FPDF_PAGEOBJ_IMAGE:
            images.append((l, b, r, t))
        elif (raw.FPDFTextObj_GetTextRenderMode(obj) in (raw.FPDF_TEXTRENDERMODE_INVISIBLE, raw.FPDF_TEXTRENDERMODE_CLIP)
              or any(x0 <= (l + r) / 2 <= x1 and y0 <= (b + t) / 2 <= y1 for x0, y0, x1, y1 in images)):
            size = raw.FPDFTextObj_GetText(obj, textpage, None, 0)  # bytes of UTF-16LE, the NUL included
            buf = ctypes.create_string_buffer(size)
            raw.FPDFTextObj_GetText(obj, textpage, ctypes.cast(buf, ctypes.POINTER(raw.FPDF_WCHAR)), size)
            if piece := buf.raw.decode("utf-16-le", "replace").rstrip("\0").strip():
                out.append(piece)
    return out[::-1]


def _coverage(boxes: list, size: tuple) -> float:
    """The union area of the boxes / the page area, on a coarse mask (tiles that overlap count once)."""
    from PIL import Image, ImageDraw

    f = 400 / max(size)
    m = Image.new("L", (max(1, round(size[0] * f)), max(1, round(size[1] * f))))
    d = ImageDraw.Draw(m)
    for x0, y0, x1, y1 in boxes:
        d.rectangle((x0 * f, y0 * f, x1 * f, y1 * f), fill=255)
    return m.histogram()[255] / (m.width * m.height)


def _pixels(obj):
    from PIL import Image

    img = obj.get_bitmap(render=False).to_pil()
    return img if img.mode in ("RGB", "RGBA", "L") else img.convert("RGB")


def _candidates(n: int, size: tuple, cands: list, start: int, o: dict, seen: set, base: str, sink, path: str) -> tuple[list, list]:
    """([figure dict], [pages.json candidate]) for `cands` = [(kind, bbox, loader)]: the filters (size, blank, repeat), the PNG at native resolution. `loader()` gives the PIL image
    or raises; the figures are named from fig-`start`."""
    from PIL import ImageStat

    figs, recs = [], []
    for kind, bb, load in cands:
        rec = {"kind": kind, "member": None, "skipped": None}
        recs.append(rec)
        if (bb[2] - bb[0]) * (bb[3] - bb[1]) < float(o["min_area_frac"]) * size[0] * size[1]:
            rec["skipped"] = "small"
            continue
        try:
            img = load()
        except Exception as e:  # noqa: BLE001  a broken image object is skipped, never fails the document
            sink.note(f"{path}: page {n}: image not extracted ({type(e).__name__})")
            rec["skipped"] = "extract-failed"
            continue
        if ImageStat.Stat(img.convert("L")).stddev[0] < float(o["min_stddev"]):
            rec["skipped"] = "blank"
        elif (key := hashlib.sha1(img.mode.encode() + repr(img.size).encode() + img.tobytes()).digest()) in seen:
            rec["skipped"] = "duplicate"
        else:
            seen.add(key)
            k = start + len(figs)
            file = os.path.join(base, f"member-p{n:04d}-{k}.png")
            img.save(file, "PNG")
            rec["member"] = f"page-{n:04d}/fig-{k}.png"
            figs.append({"file": file, "member": rec["member"], "bbox": [round(v) for v in bb], "score": None})
        if rec["skipped"]:
            sink.note(f"{path}: page {n}: image skipped ({rec['skipped']})")
    return figs, recs


def pdf_markdown(raw: bytes, path: str, text: str, sink, ctx, file) -> str:
    """`text` is markitdown's output for the PDF; returns what parsed/<path>.md should hold. docs/plans/page-images.md: a page with no text layer, or one whose image objects cover
    `min_object_cover` of it (a scan), is OCRed as a page unit (the OCR text after the text layer's), except a scan that already has hidden text (unless the profile says
    `reocr`): that one gets the layout chain only; every image object of a page that is not a scan is extracted on its own. The figures become members of the PDF. With nothing to OCR, markitdown's output stands."""
    import pypdfium2

    o = {**ocr.PAGE_DEFAULTS, **ctx.options_of("page-ocr")}
    pdf = pypdfium2.PdfDocument(raw)
    pages = [p.get_textpage().get_text_range() for p in pdf]
    objs, cover, dominant = {}, {}, set()
    for n, pg in enumerate(pdf, 1):
        try:
            objs[n] = _objects(pg)
        except Exception:  # noqa: BLE001  a page whose objects cannot be read is a page without images
            objs[n] = []
        size = (pg.get_width() * ocr.DPI / 72, pg.get_height() * ocr.DPI / 72)
        cover[n] = _coverage([b for b, _ in objs[n]], size) if objs[n] else 0.0
        if cover[n] >= float(o["min_object_cover"]):
            dominant.add(n)
    layer = {n: len(t.strip()) >= ocr.MIN_CHARS for n, t in enumerate(pages, 1)}
    ocred = {}  # already OCRed scans -> words of their hidden text
    if os.environ.get("CADMUS_OCR_REOCR") != "1":
        for n in sorted(dominant):
            try:
                hidden = _hidden_text(pdf[n - 1])
            except Exception:  # noqa: BLE001  unreadable: OCRed as usual
                continue
            if sum(map(len, hidden)) >= ocr.MIN_CHARS:  # characters of the objects, no separators
                ocred[n] = ocr.count_words(" ".join(hidden))
    boxes = want_layout(ctx, file)
    idle = {n for n, words in ocred.items() if not (boxes and layout.enabled(ocr.ocred_kind(words, o)))}  # nothing to do on them: not rendered
    # ponytail: with any OCRed page the document is rebuilt from pdfium's per-page text (markitdown's formatting is lost); fine for scans
    wanted = [n for n in range(1, len(pages) + 1) if (not layer[n] or n in dominant) and n not in idle]
    scanned, skipped = wanted[:ocr.MAX_PAGES], set(wanted[ocr.MAX_PAGES:])  # the cap limits what is OCRed, never what is output
    if skipped:
        sink.note(f"{path}: ocr page cap ({ocr.MAX_PAGES}): {len(skipped)} pages not OCRed")
        sink.warn("ocr_page_cap", pages_skipped=len(skipped))
        for n in skipped:
            os.makedirs(os.path.join(ctx.work, "ocr-capped", f"{file.rel}.d", f"page-{n:04d}"), exist_ok=True)
    base, units = ctx.dir(), []
    for n in scanned:
        image = os.path.join(base, f"page-{n:04d}.png")
        pdf[n - 1].render(scale=ocr.DPI / 72).to_pil().save(image, "PNG")
        units.append((n, image))
    got = dict(zip(scanned, run_pages(ctx, sink, file, units, boxes, ocred=ocred))) if units else {}
    seen, records, results, out = set(), {}, [], []
    for n in range(1, len(pages) + 1):
        res, pg = got.get(n), pdf[n - 1]
        size = (round(pg.get_width() * ocr.DPI / 72), round(pg.get_height() * ocr.DPI / 72))
        if n in ocred:
            sink.note(f"{path}: page {n} already OCRed: not re-OCRed")
            if n in got and res is None:
                sink.note(f"{path}: page {n} layout failed")
            out.append(f"\n\n<!-- page {n} -->\n" + "\n\n".join(x for x in (pages[n - 1], res["text"] if res else "") if x))
        elif n in got:
            if res is None:
                sink.note(f"{path}: page {n} ocr failed")
            else:
                sink.note(f"{path}: page {n} ocr {res['how']}")
            body = (res["text"] if res else "")
            out.append(f"\n\n<!-- page {n} (ocr) -->\n" + (pages[n - 1] + "\n\n" + body if layer[n] and body else pages[n - 1] if layer[n] else body))
        else:
            out.append(f"\n\n<!-- page {n} -->\n{pages[n - 1]}")
        res = res or {"notes": [], "figures": [], "redactions": [], "tables": [], "profile": None, "engine": None, "max_figure_members": None, "size": list(size), "route": None, "words": None,
                      "ocr_failed": False, "layout_failed": False}
        if n not in dominant or (n in skipped and n not in ocred):  # an OCRed scan's figures are the layout chain's boxes; any other page's are its image objects at native resolution
            figs, recs = _candidates(n, size, [("object", b, lambda ob=ob: _pixels(ob)) for b, ob in objs[n][:int(o["max_figures"])]], len(res["figures"]) + 1, o, seen, base, sink, path)
            res["figures"] = res["figures"] + figs
        else:
            recs = [{"kind": "redaction", "member": None, "skipped": None, "bbox": it["bbox"]} for it in res.get("redactions") or []]
        if n in got or recs or n in ocred:
            records[n] = {"page": n, "coverage": round(cover[n], 4), "route": res["route"], "words": res["words"], "ocr_failed": res["ocr_failed"], "layout_failed": res["layout_failed"], "candidates": recs,
                          **({"already_ocred": True} if n in ocred else {})}
        results.append(res)
    kept = emit_figures(ctx, sink, file, [(n, None) for n in range(1, len(pages) + 1)], results)
    for r in records.values():
        for c in r["candidates"]:
            if c["member"] and c["member"] not in kept:
                c["member"], c["skipped"] = None, "cap"
    if records:
        sink.put_bytes(f"images/{file.rel}/pages.json", json.dumps(list(records.values())).encode(), "application/json")
    if all(n in ocred and not (got[n] or {}).get("text") for n in scanned):
        return text  # nothing OCRed and no figure link to add: markitdown's output stands
    return "".join(out).strip()


def image_markdown(file, ctx, sink) -> str:
    """The OCR text of an image file, as page 1 (media-markdown); its figures become members `page-0001/fig-1.png`."""
    if capped(file, ctx):
        return ""
    units = [(1, file.path)]
    (res,) = run_pages(ctx, sink, file, units, want_layout(ctx, file), drop_whole=True)
    if res is None:
        sink.note(f"{file.rel}: ocr failed")
        return ""
    sink.note(f"{file.rel}: ocr {res['how']}")
    emit_figures(ctx, sink, file, units, [res])
    return res["text"]


def plain_image_text(raw: bytes, path: str, ctx, sink) -> str:
    """OCR of an image that media-decode did not take (`documents`): the text only, no layout, no router. "" without an `ocr` profile; never fails the parse."""
    import io

    from PIL import Image

    if not ocr.enabled():
        return ""
    try:
        with Image.open(io.BytesIO(raw)) as img:
            if img.width * img.height > Image.MAX_IMAGE_PIXELS:
                sink.note(f"{path}: ocr skipped: image too large")
                return ""
            text, truncated = ocr.ocr_text(img)
        sink.note(f"{path}: ocr remote" + (" (truncated at max_tokens)" if truncated else ""))
        return text
    except Exception as e:  # noqa: BLE001  OCR never fails the parse
        sink.note(f"{path}: ocr failed ({ocr._why(e)}): text empty")
    return ""
