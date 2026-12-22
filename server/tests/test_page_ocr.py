"""Figure extraction (docs/implemented-plans/ocr-models.md): the layout chain client, the router, `ocr_page` (filtering, crops, redactions, full profiles) and the page units
end to end through the worker (the sidecars are faked)."""

import io
import json
import os
import shutil
import tempfile

import pytest

pytest.importorskip("PIL")
from PIL import Image

from cadmus_parser_server import layout, ocr, page_ocr, parse, processors, worker
from conftest import MemSink

TEXT = "word " * 60  # 60 words: a text page for the router


def png_bytes(w=400, h=300, colour="white") -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (w, h), colour).save(b, "PNG")
    return b.getvalue()


REMOTE = {"ocr": TEXT, "ocr-route": TEXT}  # what each OCR role answers; an Exception is raised


@pytest.fixture(autouse=True)
def fake_remote(monkeypatch):
    REMOTE.update({"ocr": TEXT, "ocr-route": TEXT})
    monkeypatch.setattr(ocr, "ORIENT_MODEL", "/nonexistent")  # a parser image has the real classifier: the tests rotate only through a patched `_classify`
    monkeypatch.setattr(ocr, "_worker", None)
    monkeypatch.setenv("CADMUS_OCR_URL", "http://ocr")
    monkeypatch.setenv("CADMUS_OCR_TOKEN", "t")
    for v in ("CADMUS_OCR_ROUTE_URL", "CADMUS_LAYOUT_CHAIN", "CADMUS_LAYOUT_IMAGE_CHAIN"):
        monkeypatch.delenv(v, raising=False)

    def remote(img, role="ocr", ct="image/png"):
        if isinstance(REMOTE[role], Exception):
            raise REMOTE[role]
        return REMOTE[role], False
    monkeypatch.setattr(ocr, "remote_ocr", remote)


def route(monkeypatch):
    monkeypatch.setenv("CADMUS_OCR_ROUTE_URL", "http://route")
    monkeypatch.setenv("CADMUS_OCR_ROUTE_TOKEN", "t")


def chain(monkeypatch, *names, var="CADMUS_LAYOUT_CHAIN"):
    monkeypatch.setenv(var, json.dumps([{"name": n, "url": "http://x", "token": "t"} for n in names]))


def answer(boxes, below=0.5, **kw):
    return {"engine": "yolo-onnx", "model": "m", "width": 400, "height": 300, "boxes": boxes, "escalate_below": below, "max_figure_members": 2000, **kw}


def pic(x0, y0, x1, y1, score=0.9, label="picture"):
    return {"label": label, "bbox": [x0, y0, x1, y1], "score": score}


# ---- the chain ------------------------------------------------------------------------------------------------------

def test_escalation_unsure_empty_and_failed_and_last_stands(monkeypatch):
    chain(monkeypatch, "cheap", "docling", "vlm")
    def run(answers):
        it = iter(answers)
        def fake(entry, png):
            a = next(it)
            if isinstance(a, Exception):
                raise a
            return a
        return layout.detect(b"png", "layout", fake)
    good = answer([pic(0, 0, 10, 10, 0.9)])
    a, name, notes = run([good])
    assert name == "cheap" and notes == ["layout cheap"]
    a, name, notes = run([answer([pic(0, 0, 10, 10, 0.2)]), good])  # low confidence -> next
    assert name == "docling" and notes == ["layout cheap unsure", "layout docling (escalated from cheap)"]
    a, name, notes = run([answer([]), OSError("down"), answer([], below=None)])  # empty, then an error, then the last answer stands (even empty)
    assert name == "vlm" and a["boxes"] == [] and notes[-1] == "layout vlm (escalated from cheap, docling)"
    a, name, notes = run([answer([]), OSError(), OSError()])
    assert a is None and notes[-1] == "layout vlm failed (OSError)"
    a, name, _ = run([answer([pic(0, 0, 1, 1, 0.1)], below=None)])  # a profile without a threshold (a VLM) never escalates on score
    assert name == "cheap"
    a, name, _ = run([answer([pic(0, 0, 1, 1, 0.1)], below=0.5, score=0.9)])  # the page-level score wins over the boxes'
    assert name == "cheap"


# ---- ocr_page -----------------------------------------------------------------------------------------------------

def page(monkeypatch, tmp_path, ans, img=None, want=True, **o):
    chain(monkeypatch, "cheap")
    monkeypatch.setattr(layout, "call", lambda entry, png: ans)
    return ocr.ocr_page(img or Image.new("RGB", (800, 600), "white"), o, str(tmp_path), "page-0003", want)


def test_crops_are_cut_at_full_resolution_and_filtered(monkeypatch, tmp_path):
    boxes = [pic(40, 30, 240, 180),  # 200x150 in the 400x300 detection frame -> 400x300 at full resolution
             pic(0, 0, 20, 20),  # too small
             pic(0, 0, 100, 100, 0.1),  # under score_min
             pic(0, 0, 400, 300, 0.9, "table"), pic(300, 200, 399, 299)]
    r = page(monkeypatch, tmp_path, answer(boxes))
    assert [f["bbox"] for f in r["figures"]] == [[80, 60, 480, 360], [600, 400, 798, 598]] and [f["member"] for f in r["figures"]] == ["page-0003/fig-1.png", "page-0003/fig-2.png"]
    assert Image.open(r["figures"][0]["file"]).size == (400, 300) and os.path.basename(r["figures"][0]["file"]) == "member-0001.png"
    assert r["tables"] == [{"file": None, "member": None, "bbox": [0, 0, 800, 600], "score": 0.9}]  # recorded, not extracted
    assert r["text"] == TEXT.strip() + "\n\n![](page-0003/fig-1.png)\n\n![](page-0003/fig-2.png)"  # the OCR text, then the links in reading order (no positions in the text)
    r = page(monkeypatch, tmp_path, answer(boxes), max_figures=1)
    assert len(r["figures"]) == 1


def test_lighton_image_placeholders_are_dropped(monkeypatch, tmp_path):
    REMOTE["ocr"] = "![image](image_1.png)\n\n**Title**\n"
    assert ocr.ocr_page(Image.new("RGB", (100, 100)), {}, str(tmp_path))["text"].strip() == "**Title**"


def test_layout_must_be_asked_and_failures_are_flagged_not_raised(monkeypatch, tmp_path):
    chain(monkeypatch, "cheap")
    monkeypatch.setattr(layout, "call", lambda *a: pytest.fail("layout was not asked"))
    r = ocr.ocr_page(Image.new("RGB", (800, 600)), {}, str(tmp_path), want_layout=False)
    assert r["figures"] == [] and r["profile"] is None and r["text"] == TEXT and not r["layout_failed"]
    monkeypatch.setattr(layout, "call", lambda *a: (_ for _ in ()).throw(OSError("down")))
    REMOTE["ocr"] = TimeoutError()
    r = ocr.ocr_page(Image.new("RGB", (800, 600)), {}, str(tmp_path), want_layout=True)
    assert r["text"] == "" and r["ocr_failed"] and r["layout_failed"] and r["figures"] == []
    assert "ocr failed (TimeoutError): page text empty" in r["notes"] and "layout cheap failed (OSError)" in r["notes"]


def test_router_text_route_image_route_and_failure(monkeypatch, tmp_path):
    chain(monkeypatch, "mineru")
    chain(monkeypatch, "granite", var="CADMUS_LAYOUT_IMAGE_CHAIN")
    used = []
    monkeypatch.setattr(layout, "call", lambda entry, png: used.append(entry["name"]) or answer([pic(40, 30, 240, 180)]))
    img = Image.new("RGB", (800, 600), "white")
    r = ocr.ocr_page(img, {}, str(tmp_path), want_layout=True)  # no router configured: every page is a text page
    assert (r["route"], r["words"], used) == ("text", None, ["mineru"])
    route(monkeypatch)
    REMOTE["ocr-route"], used[:] = "Bates 12 ![](x.png) <b>few</b> words here", []
    r = ocr.ocr_page(img, {}, str(tmp_path), want_layout=True)  # 4 words under the default 20: an image page
    assert (r["route"], r["words"], used, r["text"].startswith("![]")) == ("image", 4, ["granite"], True) and "image page: no text" in r["notes"]
    assert "ocr failed" not in " ".join(r["notes"]) and r["how"] == "image route"
    REMOTE["ocr"] = AssertionError("the image route never calls LightOn")  # raised inside a text-route call it would be noted as `ocr failed`
    assert not ocr.ocr_page(img, {}, str(tmp_path), want_layout=True)["ocr_failed"]
    REMOTE["ocr"], used[:] = TEXT, []
    assert ocr.ocr_page(img, {"router_min_words": 4}, str(tmp_path), want_layout=True)["route"] == "text"  # threshold is an option
    REMOTE["ocr-route"], used[:] = TimeoutError(), []
    r = ocr.ocr_page(img, {}, str(tmp_path), want_layout=True)  # a failed read: the text route, noted
    assert r["route"] == "text" and used == ["mineru"] and "route read failed (TimeoutError): text route" in r["notes"]


def test_black_crops_are_redactions_not_figures_and_crops_are_rotated_upright(monkeypatch, tmp_path):
    img = Image.new("RGB", (800, 600), "white")
    img.paste((0, 0, 0), (80, 60, 480, 360))  # the first box is solid black
    r = page(monkeypatch, tmp_path, answer([pic(40, 30, 240, 180), pic(300, 200, 399, 299)]), img)
    assert r["redactions"] == [{"bbox": [80, 60, 480, 360], "score": 0.9}] and [f["member"] for f in r["figures"]] == ["page-0003/fig-1.png"]  # numbered without the gap
    assert not os.path.exists(os.path.join(tmp_path, "member-0002.png")) and "fig-2" not in r["text"]
    monkeypatch.setattr(ocr, "_classify", lambda img: (90, 0.9))
    r = page(monkeypatch, tmp_path, answer([pic(300, 200, 399, 299)]), img)
    assert r["figures"][0]["bbox"] == [600, 400, 798, 598] and Image.open(r["figures"][0]["file"]).size == (198, 198)
    img2 = Image.new("RGB", (800, 600), "white")
    r = page(monkeypatch, tmp_path, answer([pic(40, 30, 240, 180)]), img2)
    assert Image.open(r["figures"][0]["file"]).size == (300, 400)  # 400x300 crop turned 90 degrees
    monkeypatch.setattr(ocr, "_classify", lambda img: (90, 0.3))
    assert Image.open(page(monkeypatch, tmp_path, answer([pic(40, 30, 240, 180)]), img2)["figures"][0]["file"]).size == (400, 300)  # unsure: not rotated
    monkeypatch.setattr(ocr, "_classify", lambda img: 1 / 0)
    r = page(monkeypatch, tmp_path, answer([pic(40, 30, 240, 180)]), img2)
    assert Image.open(r["figures"][0]["file"]).size == (400, 300) and "orientation failed (ZeroDivisionError): crops not rotated" in r["notes"]


def test_full_profile_replaces_ocr_text_and_makes_a_table_member(monkeypatch, tmp_path):
    monkeypatch.setattr(ocr, "remote_ocr", lambda *a, **k: ("remote text", False))  # LightOn's text is not used when a full profile did the OCR
    boxes = [{**pic(0, 0, 400, 30, 1.0, "title"), "markdown": "# Heading"}, pic(40, 40, 240, 200), {**pic(0, 210, 400, 290, 1.0, "table"), "markdown": "| a |\n|---|\n| 1 |"},
             {**pic(0, 295, 400, 300, 1.0, "text"), "markdown": "Closing."}]
    r = page(monkeypatch, tmp_path, answer(boxes, full=True))
    assert r["full"] and r["text"] == "# Heading\n\n![](page-0003/fig-1.png)\n\n| a |\n|---|\n| 1 |\n\nClosing."
    assert r["tables"][0]["member"] == "page-0003/table-1.md" and open(r["tables"][0]["file"]).read().startswith("| a |")


# ---- the page units, end to end -------------------------------------------------------------------------------------

def make_pdf(n_pages=3) -> bytes:
    pdfium = pytest.importorskip("pypdfium2")
    pdf = pdfium.PdfDocument.new()
    for _ in range(n_pages):
        pdf.new_page(200, 100)
    b = io.BytesIO()
    pdf.save(b)
    return b.getvalue()


def run_tree(files: dict, features=(), options=None, procs=None):
    d = tempfile.mkdtemp()
    for name, data in files.items():
        os.makedirs(os.path.dirname(f"{d}/in/tree/{name}"), exist_ok=True)
        open(f"{d}/in/tree/{name}", "wb").write(data)
    os.makedirs(f"{d}/work")
    s = MemSink()
    procs = procs or processors.order([c() for c in parse.PROCESSORS] + [page_ocr.PageOcr()])
    worker.Runner(s, procs, {"files": {"ctypes": {n: "application/pdf" for n in files}}, **(options or {})}, list(features), f"{d}/work").run_tree(f"{d}/in/tree")
    shutil.rmtree(d, ignore_errors=True)
    return s


def test_scanned_pdf_pages_become_units_and_figures_members_in_page_order(monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    texts = iter(["A text layer long enough to count.", "", ""])
    monkeypatch.setattr(pdfium.PdfTextPage, "get_text_range", lambda self, *a, **k: next(texts))
    from cadmus_parser_server import extract
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: "md")
    monkeypatch.setattr(ocr, "DPI", 144)  # a 200x100 pt page -> 400x200 px: boxes below are in this frame
    chain(monkeypatch, "cheap")
    seen = []

    def fake(entry, png):
        seen.append(Image.open(io.BytesIO(png)).size)
        return answer([pic(50, 20, 250, 150)], width=400, height=200)
    monkeypatch.setattr(layout, "call", fake)
    created = []
    orig = MemSink.for_file
    monkeypatch.setattr(MemSink, "for_file", lambda self, address: (created.append(address), orig(self, address))[1])
    s = run_tree({"d.pdf": make_pdf()}, features=["layout"])
    md = s.files["parsed/d.pdf.md"].decode()
    assert md.index("<!-- page 1 -->") < md.index("<!-- page 2 (ocr) -->") < md.index("<!-- page 3 (ocr) -->") and md.count("word") == 120
    assert seen == [(400, 200)] * 2
    assert [a for a in created if len(a) == 2] == [["d.pdf", "page-0002/fig-1.png"], ["d.pdf", "page-0003/fig-1.png"]]  # page order, no page entry, no page image or unit entry
    assert not any(a[-1].startswith("page-0002.") for a in created)
    figs = json.loads(s.files["figures/d.pdf/figures.json"])
    assert [(f["page"], f["member"], f["bbox"], f["page_size"], f["profile"], f["engine"]) for f in figs] == [
        (2, "page-0002/fig-1.png", [50, 20, 250, 150], [400, 200], "cheap", "yolo-onnx"), (3, "page-0003/fig-1.png", [50, 20, 250, 150], [400, 200], "cheap", "yolo-onnx")]
    assert "original/d.pdf.d/page-0002/fig-1.png" in s.files  # `members` keeps the crop, not the page
    assert not any(k.endswith("page-0002.png") or "page-0002.json" in k for k in s.files)
    assert "d.pdf: page 2: layout cheap" in s.notes and "d.pdf: page 2 ocr remote" in s.notes


def test_no_layout_chain_or_not_asked_leaves_the_pdf_output_as_it_was(monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    texts = iter(["A text layer long enough to count.", ""])
    monkeypatch.setattr(pdfium.PdfTextPage, "get_text_range", lambda self, *a, **k: next(texts))
    from cadmus_parser_server import extract
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: "md")
    s = run_tree({"d.pdf": make_pdf(2)})
    assert s.files["parsed/d.pdf.md"].decode().startswith("<!-- page 1 -->") and not any(k.startswith("figures/") for k in s.files)


def test_all_text_layers_keep_markitdown_output(monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    monkeypatch.setattr(pdfium.PdfTextPage, "get_text_range", lambda self, *a, **k: "A text layer long enough to count.")
    from cadmus_parser_server import extract
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: "markitdown says")
    assert run_tree({"d.pdf": make_pdf(2)}).files["parsed/d.pdf.md"] == b"markitdown says"


def test_max_figure_members_caps_the_file_in_page_order(monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    monkeypatch.setattr(pdfium.PdfTextPage, "get_text_range", lambda self, *a, **k: "")
    from cadmus_parser_server import extract
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: "md")
    monkeypatch.setattr(ocr, "DPI", 144)
    chain(monkeypatch, "cheap")
    monkeypatch.setattr(layout, "call", lambda e, p: answer([pic(50, 20, 250, 150), pic(260, 20, 390, 150)], width=400, height=200, max_figure_members=3))
    s = run_tree({"d.pdf": make_pdf(3)}, features=["layout"])
    figs = json.loads(s.files["figures/d.pdf/figures.json"])
    assert [f["member"] for f in figs if f["member"]] == ["page-0001/fig-1.png", "page-0001/fig-2.png", "page-0002/fig-1.png"]  # the first three, whatever thread ran first
    assert any("max_figure_members 3" in n for n in s.notes)
    s = run_tree({"d.pdf": make_pdf(3)}, features=["layout"], options={"page-ocr": {"max_figure_members": 1}})  # a job can only tighten it
    assert len([f for f in json.loads(s.files["figures/d.pdf/figures.json"]) if f["member"]]) == 1


def test_image_is_page_one_and_a_crop_does_not_go_through_layout_again(monkeypatch):
    chain(monkeypatch, "cheap")
    calls = []

    def fake(entry, png):
        calls.append(1)
        return answer([pic(40, 30, 240, 180)])
    monkeypatch.setattr(layout, "call", fake)
    d = tempfile.mkdtemp()
    os.makedirs(f"{d}/in/tree/work", exist_ok=True)
    open(f"{d}/in/tree/p.png", "wb").write(png_bytes(800, 600))
    os.makedirs(f"{d}/work/media-decode/p.png")
    json.dump({"kind": "image"}, open(f"{d}/work/media-decode/p.png/decode.json", "w"))
    os.makedirs(f"{d}/work/media-decode/p.png.d/page-0001/fig-1.png")  # what media-decode writes for the crop in a real run: media-markdown then OCRs it too
    json.dump({"kind": "image"}, open(f"{d}/work/media-decode/p.png.d/page-0001/fig-1.png/decode.json", "w"))
    s = MemSink()
    from cadmus_parser_server import metadata
    monkeypatch.setattr(metadata, "extract_metadata", lambda *a, **k: {})
    procs = processors.order(processors.load())  # the installed chain: `members` runs before media-markdown claims the crop
    worker.Runner(s, procs, {}, ["layout"], f"{d}/work").run_tree(f"{d}/in/tree/p.png".rsplit("/", 1)[0])
    assert "parsed/p.png.d/page-0001/fig-1.png.md" in s.files  # the crop went through media-markdown (OCR)
    assert len(calls) == 1  # the crop was recursed as `page-0001/fig-1.png` and media-markdown skipped layout for it
    assert "figures/p.png/figures.json" in s.files and "original/p.png.d/page-0001/fig-1.png" in s.files
    shutil.rmtree(d, ignore_errors=True)


# ---- images of PDF pages (docs/plans/page-images.md) ------------------------------------------------------------------

def image_pdf(images, text="", size=(200, 100)) -> bytes:
    """One page; `images` [(PIL image, (x0, y0, x1, y1) in points, y up)]."""
    pdfium = pytest.importorskip("pypdfium2")
    pdf = pdfium.PdfDocument.new()
    pg = pdf.new_page(*size)
    for img, (x0, y0, x1, y1) in images:
        obj = pdfium.PdfImage.new(pdf)
        obj.set_bitmap(pdfium.PdfBitmap.from_pil(img.convert("RGBA")))
        obj.set_matrix(pdfium.PdfMatrix().scale(x1 - x0, y1 - y0).translate(x0, y0))
        pg.insert_obj(obj)
    pg.gen_content()
    b = io.BytesIO()
    pdf.save(b)
    return b.getvalue()


def noisy(w=60, h=40, seed=1):
    import random
    r = random.Random(seed)
    img = Image.new("RGB", (w, h))
    img.putdata([(r.randrange(256),) * 3 for _ in range(w * h)])
    return img


def pdf_run(monkeypatch, pdf, text="", ocr_text="", **kw):
    pdfium = pytest.importorskip("pypdfium2")
    monkeypatch.setattr(pdfium.PdfTextPage, "get_text_range", lambda self, *a, **k: text)
    from cadmus_parser_server import extract
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: "md")
    REMOTE["ocr"] = ocr_text
    return run_tree({"d.pdf": pdf}, **kw)


def pages_json(s):
    return json.loads(s.files["images/d.pdf/pages.json"])


def test_scan_has_no_tier_or_full_page_figure_the_router_and_layout_decide(monkeypatch):
    route(monkeypatch)
    chain(monkeypatch, "granite", var="CADMUS_LAYOUT_IMAGE_CHAIN")
    monkeypatch.setattr(ocr, "DPI", 144)
    monkeypatch.setattr(layout, "call", lambda e, p: answer([pic(0, 0, 400, 200)], width=400, height=200))
    REMOTE["ocr-route"] = "Bates 1"  # a photo page: the image route
    s = pdf_run(monkeypatch, image_pdf([(noisy(80, 40), (0, 0, 200, 100))]), features=["layout-image"])
    (p,) = pages_json(s)
    assert (p["route"], p["words"], p["ocr_failed"], p["layout_failed"], p["candidates"]) == ("image", 1, False, False, []) and "tier" not in p
    assert s.files["parsed/d.pdf.md"].decode().strip().endswith("![](page-0001/fig-1.png)")  # no text, the box as the figure
    assert Image.open(io.BytesIO(s.files["original/d.pdf.d/page-0001/fig-1.png"])).size == (400, 200)  # cut from the render, not the embedded object
    REMOTE["ocr-route"] = TEXT  # a text page: LightOn's text, and the chain `layout`, which is not configured: no figure
    s = pdf_run(monkeypatch, image_pdf([(noisy(), (0, 0, 200, 100))]), ocr_text="Some caption", features=["layout-image"])
    assert pages_json(s)[0]["route"] == "text" and "Some caption" in s.files["parsed/d.pdf.md"].decode() and not any(k.startswith("original/d.pdf.d/") for k in s.files)


def test_redaction_is_recorded_without_file_or_link(monkeypatch):
    chain(monkeypatch, "mineru")
    monkeypatch.setattr(ocr, "DPI", 144)
    monkeypatch.setattr(layout, "call", lambda e, p: answer([pic(0, 0, 400, 200)], width=400, height=200))
    s = pdf_run(monkeypatch, image_pdf([(Image.new("RGB", (80, 40), "black"), (0, 0, 200, 100))]), ocr_text="Some text", features=["layout"])
    assert not any(k.startswith("original/d.pdf.d/") for k in s.files) and "![](" not in s.files["parsed/d.pdf.md"].decode()
    assert pages_json(s)[0]["candidates"] == [{"kind": "redaction", "member": None, "skipped": None, "bbox": [0, 0, 400, 200]}]
    (f,) = json.loads(s.files["figures/d.pdf/figures.json"])
    assert f["kind"] == "redaction" and f["member"] is None and f["bbox"] == [0, 0, 400, 200]


def test_ocr_scan_appends_to_the_text_layer(monkeypatch):
    s = pdf_run(monkeypatch, image_pdf([(noisy(), (0, 0, 200, 100))]), text="layer text of the page, long enough", ocr_text="our ocr")
    md = s.files["parsed/d.pdf.md"].decode()
    assert md.index("layer text") < md.index("our ocr")


def test_born_digital_small_images_are_extracted_filtered_and_deduped(monkeypatch):
    big = [(noisy(50, 30, 1), (10, 10, 60, 40)), (noisy(50, 30, 2), (70, 10, 120, 40)), (noisy(50, 30, 1), (130, 10, 180, 40)),  # the third repeats the first
           (Image.new("RGB", (50, 30), "white"), (10, 50, 60, 80)),  # blank
           (noisy(4, 4, 3), (190, 90, 192, 92))]  # tiny
    s = pdf_run(monkeypatch, image_pdf(big), text="A text layer long enough to count.")
    assert s.files["parsed/d.pdf.md"] == b"md"  # markitdown stands: nothing was OCRed
    assert sorted(k for k in s.files if k.startswith("original/d.pdf.d/")) == ["original/d.pdf.d/page-0001/fig-1.png", "original/d.pdf.d/page-0001/fig-2.png"]
    assert sorted(c["skipped"] or "" for c in pages_json(s)[0]["candidates"]) == ["", "", "blank", "duplicate", "small"]


def test_no_images_writes_nothing_and_the_cap_stops_with_a_note(monkeypatch):
    s = pdf_run(monkeypatch, make_pdf(1), text="A text layer long enough to count.")
    assert s.files["parsed/d.pdf.md"] == b"md" and "images/d.pdf/pages.json" not in s.files
    imgs = [(noisy(50, 30, i), (10 + 20 * i, 10, 25 + 20 * i, 40)) for i in range(1, 4)]
    s = pdf_run(monkeypatch, image_pdf(imgs), text="A text layer long enough to count.", options={"page-ocr": {"max_figure_members": 1}})
    assert len([k for k in s.files if k.startswith("original/d.pdf.d/")]) == 1 and any("max_figure_members 1" in n for n in s.notes)
    assert [c["skipped"] for c in pages_json(s)[0]["candidates"]].count("cap") == 2


def test_thresholds_change_the_outcome(monkeypatch):
    pdf = image_pdf([(noisy(), (0, 0, 200, 100))])
    s = pdf_run(monkeypatch, pdf, text="A text layer long enough to count.", options={"page-ocr": {"min_object_cover": 1.5}})  # not dominant: extracted as an object
    assert pages_json(s)[0]["candidates"][0]["kind"] == "object"
    s = pdf_run(monkeypatch, pdf, options={"page-ocr": {"min_object_cover": 1.5, "min_stddev": 999}})
    assert pages_json(s)[0]["candidates"][0]["skipped"] == "blank"


def test_pages_past_the_ocr_cap_keep_their_text_and_are_not_ocred(monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    scan = Image.effect_noise((200, 100), 64)  # one image covering each page: a scan
    doc = pdfium.PdfDocument.new()
    for _ in range(4):
        one = pdfium.PdfDocument(image_pdf([(scan, (0, 0, 200, 100))]))
        doc.import_pages(one)
    b = io.BytesIO()
    doc.save(b)
    ocred = []
    monkeypatch.setattr(ocr, "MAX_PAGES", 2)
    monkeypatch.setattr(ocr, "ocr_page", lambda *a: ocred.append(a[3]) or {"text": "OCR", "how": "x", "notes": [], "figures": [], "redactions": [], "tables": [],
                        "profile": None, "engine": None, "max_figure_members": None, "size": [1, 1], "route": None, "words": 1, "ocr_failed": False, "layout_failed": False})
    from cadmus_parser_server import metadata
    monkeypatch.setattr(metadata, "extract_metadata", lambda *a, **k: {})
    s = pdf_run(monkeypatch, b.getvalue(), text="the layer text of this page is long enough", procs=processors.order(processors.load()))  # with media-decode: members are images
    md = s.files["parsed/d.pdf.md"].decode()
    assert md.count("the layer text") == 4 and "<!-- page 4 -->" in md
    assert s.warnings == [{"code": "ocr_page_cap", "pages_skipped": 2}]
    assert "original/d.pdf.d/page-0003/fig-1.png" in s.files  # the image objects of a skipped page are still extracted
    assert "media/d.pdf.d/page-0003/fig-1.png/thumb.jpg" in s.files
    assert sorted(ocred) == ["page-0001", "page-0002"]  # and not OCRed as members either


def test_whole_image_box_dropped_only_for_image_files():
    from cadmus_parser_server import ocr

    boxes = [{"label": "picture", "bbox": [0, 0, 1169, 413], "score": 0.9}, {"label": "picture", "bbox": [100, 50, 400, 300], "score": 0.9}]
    o = dict(ocr.PAGE_DEFAULTS)
    assert len(ocr._kept_pictures(boxes, (1, 1), (1170, 413), o)) == 2  # a PDF page keeps a whole-page figure
    assert len(ocr._kept_pictures(boxes, (1, 1), (1170, 413), o, drop_whole=True)) == 1  # a standalone image does not


# ---- already OCRed pages (docs/implemented-plans/skip-already-ocred-pages.md) -----------------------------------------

LAYER = "hidden layer words from an earlier scan"


def scan_pdf(items) -> bytes:
    """One 200x100 pt page; `items` in paint order: "image" (covers the page), ("invisible" | "visible", text)."""
    import ctypes

    pdfium = pytest.importorskip("pypdfium2")
    raw = pdfium.raw
    pdf = pdfium.PdfDocument.new()
    pg = pdf.new_page(200, 100)
    for i, it in enumerate(items):
        if it == "image":
            obj = pdfium.PdfImage.new(pdf)
            obj.set_bitmap(pdfium.PdfBitmap.from_pil(noisy(80, 40).convert("RGBA")))
            obj.set_matrix(pdfium.PdfMatrix().scale(200, 100))
            pg.insert_obj(obj)
            continue
        mode, text = it
        obj = raw.FPDFPageObj_NewTextObj(pdf, b"Helvetica", 4)
        units = (ctypes.c_ushort * (len(text) + 1))(*map(ord, text), 0)
        raw.FPDFText_SetText(obj, units)
        raw.FPDFTextObj_SetTextRenderMode(obj, raw.FPDF_TEXTRENDERMODE_INVISIBLE if mode == "invisible" else raw.FPDF_TEXTRENDERMODE_FILL)
        raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, 10, 10 + 10 * i)
        raw.FPDFPage_InsertObject(pg, obj)
    pg.gen_content()
    b = io.BytesIO()
    pdf.save(b)
    return b.getvalue()


@pytest.mark.parametrize("items, hidden", [
    (["image", ("invisible", LAYER)], LAYER),  # invisible text over the image
    ([("visible", LAYER), "image"], LAYER),  # visible text behind it
    (["image", ("visible", LAYER)], ""),  # on top: not hidden
    (["image", ("invisible", "too short")], "too short"),
    (["image", ("invisible", LAYER), ("visible", "a visible stamp")], LAYER),
])
def test_hidden_text(items, hidden):
    pdfium = pytest.importorskip("pypdfium2")
    assert " ".join(page_ocr._hidden_text(pdfium.PdfDocument(scan_pdf(items))[0])) == hidden


def reuse_run(monkeypatch, features=("layout",), words=LAYER, chains=("CADMUS_LAYOUT_CHAIN",), boxes=None, **ans):
    """One already OCRed page; returns (sink, the OCR roles called on the whole page (the crops are OCRed as members), the layout chains called)."""
    roles, used = [], []

    def remote(img, role="ocr", ct="image/png"):
        if Image.open(io.BytesIO(img)).size == (400, 200):
            roles.append(role)
        return "fresh ocr " + TEXT, False
    monkeypatch.setattr(ocr, "remote_ocr", remote)
    route(monkeypatch)
    for var in chains:
        chain(monkeypatch, var.removeprefix("CADMUS_").lower(), var=var)
    monkeypatch.setattr(ocr, "DPI", 144)
    monkeypatch.setattr(layout, "call", lambda e, p: used.append(e["name"]) or answer(boxes or [pic(50, 20, 250, 150)], width=400, height=200, **ans))
    from cadmus_parser_server import extract
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: "md")
    pieces = [words] if isinstance(words, str) else words  # one text object each
    return run_tree({"d.pdf": scan_pdf(["image", *(("invisible", w) for w in pieces)])}, features=list(features)), roles, used


def test_already_ocred_page_gets_layout_but_no_ocr_or_router_call(monkeypatch):
    s, roles, used = reuse_run(monkeypatch)
    assert roles == [] and used == []  # 7 words: `layout-image`, which is not configured
    assert s.files["parsed/d.pdf.md"] == b"md" and "d.pdf: page 1 already OCRed: not re-OCRed" in s.notes
    (p,) = pages_json(s)
    assert p["already_ocred"] and p["candidates"] == [] and not any(k.startswith("original/d.pdf.d/") for k in s.files)  # no render, no full-page bitmap

    s, roles, used = reuse_run(monkeypatch, words="many words " * 20)
    assert roles == [] and used == ["layout_chain"]
    md = s.files["parsed/d.pdf.md"].decode()
    assert md.startswith("<!-- page 1 -->") and md.index("many words") < md.index("![](page-0001/fig-1.png)") and "fresh ocr" not in md
    assert pages_json(s)[0]["already_ocred"] and pages_json(s)[0]["route"] == "text" and "original/d.pdf.d/page-0001/fig-1.png" in s.files


def test_already_ocred_page_with_few_words_takes_the_image_chain_and_full_gives_links_only(monkeypatch):
    s, roles, used = reuse_run(monkeypatch, features=("layout-image",), chains=("CADMUS_LAYOUT_IMAGE_CHAIN",), full=True,
                               boxes=[{**pic(0, 0, 400, 30, 1.0, "title"), "markdown": "# Again"}, pic(50, 40, 250, 150), {**pic(0, 160, 400, 190, 1.0, "table"), "markdown": "| a |"}])
    md = s.files["parsed/d.pdf.md"].decode()
    assert roles == [] and used == ["layout_image_chain"] and "# Again" not in md and "| a |" not in md and "![](page-0001/fig-1.png)" in md
    assert not any("table-1" in k for k in s.files)


def test_reocr_ocrs_the_page_again(monkeypatch):
    monkeypatch.setenv("CADMUS_OCR_REOCR", "1")
    s, roles, _ = reuse_run(monkeypatch)
    assert sorted(roles) == ["ocr", "ocr-route"] and "fresh ocr" in s.files["parsed/d.pdf.md"].decode() and "already_ocred" not in pages_json(s)[0]


@pytest.mark.parametrize("words", ["too short", ["ab"] * 8])  # 16 characters in 8 objects: separators do not count
def test_too_little_hidden_text_is_ocred(monkeypatch, words):
    s, roles, _ = reuse_run(monkeypatch, words=words)
    assert sorted(roles) == ["ocr", "ocr-route"] and "already_ocred" not in pages_json(s)[0]


def test_already_ocred_page_past_the_cap_keeps_its_bitmap_in(monkeypatch):
    monkeypatch.setattr(ocr, "MAX_PAGES", 0)
    s, roles, used = reuse_run(monkeypatch, words="many words " * 20)
    assert roles == [] and used == [] and not any(k.startswith("original/d.pdf.d/") for k in s.files)
    assert pages_json(s)[0]["already_ocred"]
