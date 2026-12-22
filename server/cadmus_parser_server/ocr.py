"""OCR of images and scanned PDF pages (docs/implemented-plans/ocr-models.md): every model is remote. The text comes from the OCR sidecar (LightOnOCR), the figure boxes from the layout chain
(MinerU), a router read (`ocr-route`) decides per page whether it is a text page (both) or an image page (the `layout-image` chain only, no text); `ocr_page` is the one place where
the work for a page happens. The wrapper puts CADMUS_OCR_URL/TOKEN (and CADMUS_OCR_ROUTE_*, CADMUS_OCR_FRAMES_*) in the environment only for the features the job asked for; without them
there is no remote code path. A failure (sidecar down, timeout, token or endpoint error) never fails the parse: that part of the page is empty, noted, and flagged in pages.json."""

import io
import json
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from cadmus_parser_server import layout, sidecar_call

TIMEOUT = int(os.environ.get("CADMUS_OCR_TIMEOUT") or 120)
MIN_CHARS = int(os.environ.get("CADMUS_OCR_MIN_CHARS") or 20)  # a PDF text layer with at least this many characters counts as a text layer
DPI = int(os.environ.get("CADMUS_OCR_DPI") or 200)
MAX_PAGES = int(os.environ.get("CADMUS_OCR_MAX_PAGES") or 50)
MAX_SIDE = int(os.environ.get("CADMUS_OCR_MAX_SIDE") or 2048)
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp", "image/gif", "image/tiff", "image/bmp"}
ROLES = {"ocr": "CADMUS_OCR", "ocr-route": "CADMUS_OCR_ROUTE", "ocr-frames": "CADMUS_OCR_FRAMES"}  # the OCR features -> environment prefix


def enabled(role: str = "ocr") -> bool:
    p = ROLES[role]
    return bool(os.environ.get(f"{p}_URL") and os.environ.get(f"{p}_TOKEN"))


def remote_ocr(image: bytes, role: str = "ocr", content_type: str = "image/png") -> tuple[str, bool]:
    """(transcript, truncated) of a PNG/JPEG (already prepared by `_png`) from the profile of `role` this job was given. Raises on any failure."""
    p = ROLES[role]
    headers = {"Authorization": f"Bearer {os.environ[p + '_TOKEN']}", "Content-Type": content_type}
    body, h = sidecar_call.post_with_headers(os.environ[p + "_URL"].rstrip("/") + "/process", image, headers, TIMEOUT, "ocr")
    return body.decode("utf-8", "replace"), h.get("x-truncated") == "1"  # the transcript is the text/plain body


def _png(img, native: bool = False) -> bytes:
    """RGB PNG of a PIL image, the longest side downscaled to MAX_SIDE (LANCZOS), never upscaled; `native`: no downscale (the router read)."""
    from PIL import Image

    img = img.convert("RGB")
    if not native and max(img.size) > MAX_SIDE:
        img.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _why(e: Exception) -> str:
    return f"{type(e).__name__}{f' {e.code}' if isinstance(e, urllib.error.HTTPError) else ''}"


def ocr_text(img, role: str = "ocr", native: bool = False) -> tuple[str, bool]:
    """(text, truncated) of a PIL image through the profile of `role`; raises on failure (callers note it)."""
    return remote_ocr(_png(img, native), role)


def frame_text(img) -> str:
    """The text of one video frame: the `ocr-frames` profile when the job has one, else its `ocr` profile; "" when neither."""
    role = "ocr-frames" if enabled("ocr-frames") else "ocr"
    return ocr_text(img, role)[0] if enabled(role) else ""


# ---- the router ---------------------------------------------------------------------------------------------------

def count_words(text: str) -> int:
    """Words of three or more letters in `text` after stripping markup (tags, link targets)."""
    return len(re.findall(r"[A-Za-z]{3,}", re.sub(r"<[^>]*>|\]\([^)]*\)", " ", text)))


def pick_route(img, o: dict, notes: list) -> tuple[str, int | None]:
    """("text" | "image", word count). Without an `ocr-route` profile every page is a text page; a failed read is one too (a wrong "image" loses the page's text), with a note."""
    if not enabled("ocr-route"):
        return "text", None
    try:
        n = count_words(ocr_text(img, "ocr-route", native=True)[0])
    except Exception as e:  # noqa: BLE001  RateLimited is a BaseException: it fails the job
        notes.append(f"route read failed ({_why(e)}): text route")
        return "text", None
    return ("text" if n >= int(o["router_min_words"]) else "image"), n


def ocred_kind(words: int, o: dict) -> str:
    """The layout chain of an already OCRed page: its hidden text stands in for the router read."""
    return "layout" if words >= int(o["ocred_min_words"]) else "layout-image"


# ---- orientation --------------------------------------------------------------------------------------------------

ORIENT_MODEL = "/models/PP-LCNet_x1_0_doc_ori"  # baked into the image at a pinned revision; no download at runtime
ORIENT_TIMEOUT = 120  # seconds per answer (the first includes loading paddle)
ORIENT_CMD = [sys.executable, "-m", "cadmus_parser_server.orient_worker"]  # + the model directory
_worker = None  # the classifier process (orient_worker), started on first use; False = unavailable or failed: no retry in this process
_worker_lock = threading.Lock()


def _ask(proc, line: str) -> dict:
    """One request/answer with the worker, with a deadline; raises on any failure."""
    proc.stdin.write(line + "\n")
    proc.stdin.flush()
    if not select.select([proc.stdout], [], [], ORIENT_TIMEOUT)[0]:
        raise TimeoutError("orientation worker")
    if not (ans := proc.stdout.readline()):
        raise EOFError("orientation worker exited")
    return json.loads(ans)


def _classify(img) -> tuple[int, float] | None:
    """(angle, score) from the classifier process, None when the image has no classifier (no weights, no paddlex). Raises on failure (the worker is then not used again)."""
    global _worker
    with _worker_lock:
        if _worker is False or (_worker is None and not os.path.isdir(ORIENT_MODEL)):
            return None
        try:
            if _worker is None:
                # paddle must not share a process with onnxruntime (markitdown imports it): a child of its own, same venv
                _worker = subprocess.Popen([*ORIENT_CMD, ORIENT_MODEL], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, text=True)
                if not select.select([_worker.stdout], [], [], ORIENT_TIMEOUT)[0] or not _worker.stdout.readline():
                    raise RuntimeError("orientation worker did not start")
            with tempfile.NamedTemporaryFile(suffix=".png") as f:
                img.convert("RGB").save(f, "PNG")
                f.flush()
                a = _ask(_worker, json.dumps({"path": f.name}))
            return int(a["angle"]), float(a["score"])
        except Exception:
            if _worker:
                _worker.kill()
            _worker = False
            raise


def orientation(img, o: dict, notes: list) -> int:
    """Degrees (0, 90, 180, 270) to rotate counter-clockwise (PIL `rotate`) to make the page upright, from PP-LCNet_x1_0_doc_ori (CPU, its own process); 0 when the image has
    no classifier, it is unsure (score < orient_min_score) or fails (a note)."""
    try:
        r = _classify(img)
    except Exception as e:  # noqa: BLE001  never a failed page
        notes.append(f"orientation failed ({type(e).__name__}): crops not rotated")
        return 0
    return r[0] if r and r[1] >= float(o["orient_min_score"]) and r[0] in (90, 180, 270) else 0


# ---- the page -----------------------------------------------------------------------------------------------------

PAGE_DEFAULTS = {"max_side": MAX_SIDE, "score_min": 0.3, "min_side": 64, "min_area_frac": 0.01, "whole_frac": 0.95, "max_figures": 30, "workers": 4, "min_object_cover": 0.9, "min_stddev": 2.0,
                 "router_min_words": 20, "ocred_min_words": 30, "orient_min_score": 0.6, "max_black_frac": 0.95, "dark": 16}


def _kept_pictures(boxes: list, scale: tuple, size: tuple, o: dict, drop_whole: bool = False) -> list:
    """[(box, full-resolution bbox)] of the picture boxes worth cropping, in the answer's order."""
    out = []
    for b in boxes:
        if b.get("label") != "picture" or float(b.get("score") or 0) < float(o["score_min"]):
            continue
        x0, y0, x1, y1 = (max(0, min(lim, round(v * s))) for v, s, lim in zip(b["bbox"], (scale[0], scale[1], scale[0], scale[1]), (size[0], size[1], size[0], size[1])))
        if min(x1 - x0, y1 - y0) < int(o["min_side"]) or (x1 - x0) * (y1 - y0) < float(o["min_area_frac"]) * size[0] * size[1]:
            continue
        if drop_whole and (x1 - x0) * (y1 - y0) >= float(o["whole_frac"]) * size[0] * size[1]:
            continue  # a standalone image file: its near-full box is the file itself, a re-encoded copy would be a new node (and recurse)
        out.append((b, (x0, y0, x1, y1)))
    return out[:int(o["max_figures"])]


def black_fraction(crop, dark: int) -> float:
    h = crop.convert("L").histogram()
    return sum(h[:dark]) / max(1, crop.width * crop.height)


def ocr_page(img, o: dict, out_dir: str, prefix: str = "page-0001", want_layout: bool = False, drop_whole: bool = False, ocred_words: int | None = None) -> dict:
    """Everything for one page image: the router, then on the text route LightOn's text and the layout chain (in parallel), on the image route the `layout-image` chain only; the text
    (the answering profile's markdown for a `full` one, else the OCR text followed by the figure links in reading order), and the figure crops (`member-NNNN.png`, rotated upright by
    the page's orientation) and table files (`member-tNNNN.md`) in `out_dir`, cut from the full-resolution image. A box whose crop is almost all black is a redaction: no file,
    no link, recorded in `redactions`. `want_layout`: the job may have layout (false for the crops of an earlier page). `drop_whole`: the page is a standalone image file, not a PDF page: no figure covering `whole_frac` of it. `prefix` names the members (`<prefix>/fig-1.png`).
    `ocred_words`: the page is already OCRed and has this many words of hidden text: no OCR and no router call, `text` is the figure links only (also with a `full` profile).
    Returns {route, words, text, how, notes, full, profile, engine, max_figure_members, ocr_failed, layout_failed, figures: [{file, member, bbox, score}], redactions: [{bbox, score}],
    tables: [{file, member, bbox}], size}. Never raises for OCR or layout failures."""
    from PIL import Image

    o = {**PAGE_DEFAULTS, **o}
    r = {"route": "text", "words": None, "text": "", "how": "", "notes": [], "full": False, "profile": None, "engine": None, "max_figure_members": None, "ocr_failed": False,
         "layout_failed": False, "figures": [], "redactions": [], "tables": [], "size": [img.width, img.height]}
    if img.width * img.height > Image.MAX_IMAGE_PIXELS:
        return {**r, "how": "skipped: image too large"}
    reuse = ocred_words is not None
    if reuse:
        kind = ocred_kind(ocred_words, o)
        r["route"], r["words"] = "text" if kind == "layout" else "image", ocred_words
    else:
        r["route"], r["words"] = pick_route(img, o, r["notes"])
        kind = "layout" if r["route"] == "text" else "layout-image"
    want_text = not reuse and r["route"] == "text" and enabled("ocr")
    want_boxes = want_layout and layout.enabled(kind)
    if r["route"] == "image" and not reuse:
        r["notes"].append("image page: no text")
    text, ans = "", None
    with ThreadPoolExecutor(2) as ex:  # two independent upstreams
        f_text = ex.submit(ocr_text, img) if want_text else None
        f_boxes = ex.submit(layout.detect, _png(img), kind) if want_boxes else None
        if f_text:
            try:
                text, truncated = f_text.result()
                text = re.sub(r"[ \t]*!\[[^\]]*\]\(image_\d+\.\w+\)[ \t]*\n?", "", text)  # LightOn's own image placeholders point at nothing: our figure links follow the text
                if truncated:
                    r["notes"].append("ocr: page truncated at max_tokens")
            except Exception as e:  # noqa: BLE001  RateLimited is a BaseException: it propagates
                r["ocr_failed"] = True
                r["notes"].append(f"ocr failed ({_why(e)}): page text empty")
        if f_boxes:
            ans, r["profile"], notes = f_boxes.result()
            r["notes"] += notes
            r["layout_failed"] = ans is None
    r["how"] = "remote" if want_text else r["route"] + " route"
    r["text"] = text
    if ans is None:
        return r
    r["engine"], r["max_figure_members"], r["full"] = ans.get("engine"), ans.get("max_figure_members"), bool(ans.get("full")) and not reuse  # its Markdown would be a re-OCR
    scale = (img.width / ans["width"], img.height / ans["height"])
    os.makedirs(out_dir, exist_ok=True)
    figs, md = _kept_pictures(ans["boxes"], scale, img.size, o, drop_whole), []
    angle = orientation(img, o, r["notes"]) if figs else 0
    links = {}
    for b, bb in figs:
        crop = img.crop(bb)
        if black_fraction(crop, int(o["dark"])) >= float(o["max_black_frac"]):
            r["redactions"].append({"bbox": list(bb), "score": b.get("score")})
            continue
        k = len(r["figures"]) + 1
        path = os.path.join(out_dir, f"member-{k:04d}.png")
        crop = crop.rotate(angle, expand=True) if angle else crop
        crop.convert("RGBA" if crop.mode in ("RGBA", "LA", "P") else "RGB").save(path, "PNG")
        r["figures"].append({"file": path, "member": f"{prefix}/fig-{k}.png", "bbox": list(bb), "score": b.get("score"), "link": f"![]({prefix}/fig-{k}.png)"})
        links[id(b)] = r["figures"][-1]
    for b in ans["boxes"]:
        if b.get("label") == "table":  # recorded always; a member only when the answering profile gave its markdown (`full`)
            j, bb = len(r["tables"]) + 1, [round(v * s) for v, s in zip(b["bbox"], (scale[0], scale[1], scale[0], scale[1]))]
            t = {"file": None, "member": None, "bbox": bb, "score": b.get("score")}
            if r["full"] and b.get("markdown"):
                t["file"], t["member"] = os.path.join(out_dir, f"member-t{j:04d}.md"), f"{prefix}/table-{j}.md"
                with open(t["file"], "w") as f:
                    f.write(b["markdown"])
            r["tables"].append(t)
        if r["full"] and (m := links[id(b)]["link"] if id(b) in links else b.get("markdown")):
            md.append(m)
    if r["full"] and md:  # the answering profile did the OCR: the remote OCR text is not used for this page
        r["text"], r["how"] = "\n\n".join(md), f"layout {r['profile']} (full)"
    elif r["figures"]:  # the OCR text has no positions: the links follow it, in reading order
        order = sorted(r["figures"], key=lambda f: (f["bbox"][1], f["bbox"][0]))
        r["text"] = "\n\n".join(x for x in (text.strip(), *(f["link"] for f in order)) if x)
    return r
