"""OCR (docs/implemented-plans/ocr-models.md). The sidecar is faked: no network."""

import io
import os
import sys

import pytest

pytest.importorskip("PIL")
from PIL import Image

from cadmus_parser_server import ocr


def png() -> bytes:
    b = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(b, "PNG")
    return b.getvalue()


class Ctx:
    def options_of(self, name):
        return {}


class Notes:
    def __init__(self, notes):
        self.note = notes.append


def run(notes):
    from cadmus_parser_server import page_ocr
    return page_ocr.plain_image_text(png(), "a.png", Ctx(), Notes(notes))


def remote(monkeypatch, fn):
    monkeypatch.setenv("CADMUS_OCR_URL", "http://s")
    monkeypatch.setenv("CADMUS_OCR_TOKEN", "t")
    monkeypatch.setattr(ocr, "remote_ocr", fn)


def test_text_comes_from_the_remote_and_no_ocr_means_no_text(monkeypatch):
    monkeypatch.delenv("CADMUS_OCR_URL", raising=False)
    n = []
    assert run(n) == "" and n == []
    remote(monkeypatch, lambda img, role="ocr", ct="image/png": ("remote text", False))
    n = []
    assert run(n) == "remote text" and n == ["a.png: ocr remote"]


def test_remote_failure_and_truncation_are_noted_never_raised(monkeypatch):
    def boom(*a, **k):
        raise TimeoutError

    remote(monkeypatch, boom)
    n = []
    assert run(n) == "" and n == ["a.png: ocr failed (TimeoutError): text empty"]
    remote(monkeypatch, lambda *a, **k: ("cut", True))
    n = []
    assert run(n) == "cut" and "truncated" in n[0]


def test_png_prep_is_rgb_lanczos_downscaled_never_upscaled():
    big = Image.open(io.BytesIO(ocr._png(Image.new("L", (4096, 1024)))))
    assert big.mode == "RGB" and big.size == (2048, 512)
    assert Image.open(io.BytesIO(ocr._png(Image.new("RGBA", (100, 50))))).size == (100, 50)
    assert Image.open(io.BytesIO(ocr._png(Image.new("RGB", (4096, 1024)), native=True))).size == (4096, 1024)


def test_oversize_image_noted_not_failed(monkeypatch):
    remote(monkeypatch, lambda *a, **k: pytest.fail("not sent"))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    n = []
    assert run(n) == "" and "too large" in n[0]


def test_word_count_strips_markup():
    assert ocr.count_words("<b>Hello</b> wonderful ![](page-0001/fig-1.png) ab 12 world") == 3


@pytest.mark.skipif(not os.path.isdir(os.path.join(os.path.dirname(__file__), "..", "..", "ocr-sidecar")), reason="ocr-sidecar/ not next to server/")
def test_ocr_client_talks_to_the_sidecar(monkeypatch):
    """ocr.py against the real sidecar app (upstream faked), with the variables the wrapper would hand a parser: the common sidecar protocol."""
    import socket
    import sys
    import threading
    import time

    import httpx
    import uvicorn

    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "ocr-sidecar"))
    import app as sidecar

    prof = {"p": {"token": "tk", "base_url": "http://up/v1", "model": "m"}}
    up = httpx.MockTransport(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "OCR text"}}]}))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    srv = uvicorn.Server(uvicorn.Config(sidecar.make_app(prof, transport=up), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    try:
        monkeypatch.delenv("CADMUS_OCR_URL", raising=False)
        assert not ocr.enabled()
        monkeypatch.setenv("CADMUS_OCR_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("CADMUS_OCR_TOKEN", "tk")
        assert ocr.enabled() and ocr.remote_ocr(b"\x89PNG") == ("OCR text", False)
        monkeypatch.setenv("CADMUS_OCR_TOKEN", "other")
        with pytest.raises(Exception):
            ocr.remote_ocr(b"\x89PNG")
    finally:
        srv.should_exit = True


class Sink:
    def __init__(self):
        self.notes, self.files, self.infos = [], {}, []

    def note(self, m): self.notes.append(m)
    def info(self, **k): self.infos.append(k)
    def put_bytes(self, p, b, ct): self.files[p] = b


def documents(monkeypatch, tmp_path, words):
    from types import SimpleNamespace as NS
    from cadmus_parser_server import extract, parse

    f = tmp_path / "a.png"
    f.write_bytes(png())
    monkeypatch.setattr(parse, "_ctype", lambda file, ctx: "image/png")
    monkeypatch.setattr(extract, "file_to_markdown", lambda *a: pytest.fail("markitdown must not run for images"))
    monkeypatch.setenv("CADMUS_OCR_URL", "http://s")
    monkeypatch.setenv("CADMUS_OCR_TOKEN", "t")
    monkeypatch.setattr(ocr, "remote_ocr", lambda *a, **k: (words, False))
    s = Sink()
    parse.Documents().process(s, NS(path=str(f), rel="a.png", size=1, depth=0), Ctx())
    return s


def test_image_without_text_writes_nothing(monkeypatch, tmp_path):
    s = documents(monkeypatch, tmp_path, "")
    assert s.files == {} and s.infos == [] and s.notes == ["a.png: ocr remote"]


def test_image_with_text_writes_md(monkeypatch, tmp_path):
    assert documents(monkeypatch, tmp_path, "Hello").files["parsed/a.png.md"] == b"Hello"


def test_frame_text_prefers_the_frames_profile_and_is_empty_without_any(monkeypatch):
    roles = []
    monkeypatch.setattr(ocr, "remote_ocr", lambda img, role="ocr", ct="image/png": (roles.append(role), False) and ("t", False))
    for v in ("CADMUS_OCR_URL", "CADMUS_OCR_FRAMES_URL"):
        monkeypatch.delenv(v, raising=False)
    assert ocr.frame_text(Image.new("RGB", (8, 8))) == "" and roles == []
    monkeypatch.setenv("CADMUS_OCR_URL", "http://s")
    monkeypatch.setenv("CADMUS_OCR_TOKEN", "t")
    ocr.frame_text(Image.new("RGB", (8, 8)))
    monkeypatch.setenv("CADMUS_OCR_FRAMES_URL", "http://f")
    monkeypatch.setenv("CADMUS_OCR_FRAMES_TOKEN", "t")
    ocr.frame_text(Image.new("RGB", (8, 8)))
    assert roles == ["ocr", "ocr-frames"]


FAKE_WORKER = """
import json, sys
print(json.dumps({"ready": True}), flush=True)
for line in sys.stdin:
    print(json.dumps({"angle": 270, "score": 0.9 if json.loads(line)["path"].endswith(".png") else 0}), flush=True)
"""


def test_orientation_worker_protocol_failure_and_no_classifier(monkeypatch, tmp_path):
    img, o = Image.new("RGB", (20, 20)), {"orient_min_score": 0.6}
    monkeypatch.setattr(ocr, "_worker", None)
    monkeypatch.setattr(ocr, "ORIENT_MODEL", str(tmp_path / "none"))
    n = []
    assert ocr.orientation(img, o, n) == 0 and n == []  # no weights in the image: silently upright, no process
    (tmp_path / "m").mkdir()
    monkeypatch.setattr(ocr, "ORIENT_MODEL", str(tmp_path / "m"))
    script = tmp_path / "w.py"
    script.write_text(FAKE_WORKER)
    monkeypatch.setattr(ocr, "ORIENT_CMD", [sys.executable, str(script)])
    try:
        assert ocr.orientation(img, o, n) == 270 and ocr.orientation(img, o, n) == 270 and n == []  # one process answers both
        assert ocr.orientation(img, {"orient_min_score": 0.95}, n) == 0  # unsure
    finally:
        ocr._worker.kill()
    monkeypatch.setattr(ocr, "_worker", None)
    monkeypatch.setattr(ocr, "ORIENT_CMD", [sys.executable, "-c", "import sys; sys.exit(3)"])
    assert ocr.orientation(img, o, n) == 0 and n == ["orientation failed (RuntimeError): crops not rotated"] and ocr._worker is False
    n.clear()
    assert ocr.orientation(img, o, n) == 0 and n == []  # not retried
