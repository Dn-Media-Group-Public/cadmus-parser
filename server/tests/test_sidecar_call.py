"""The shared sidecar POST (docs/implemented-plans/thin-sidecars.md): 503 is waited out, limits end in RateLimited, which fails the job past every catch-all;
and index.json `failed` (what has no parse result)."""

import http.server
import json
import threading
import time

import pytest

from cadmus_parser_server import ocr, sidecar_call, worker
from cadmus_parser_server.sidecar_call import RateLimited
from conftest import MemSink
from harness import script
from test_processors import P, run


class Stub:
    """A sidecar stand-in: answers the queued statuses in order, then 200 `text`."""

    def __init__(self, statuses, retry_after=None):
        self.statuses, self.hits = list(statuses), 0
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.hits += 1
                st = outer.statuses.pop(0) if outer.statuses else 200
                self.send_response(st)
                if st == 503 and retry_after:
                    self.send_header("Retry-After", retry_after)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok" if st == 200 else b"{}")

            def log_message(self, *a):
                pass
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"


@pytest.fixture
def stub(monkeypatch):
    made = []
    monkeypatch.setenv("CADMUS_OCR_TOKEN", "t")
    monkeypatch.setattr(sidecar_call, "BUSY_WAIT", 0)

    def make(*a, **k):
        made.append(Stub(*a, **k))
        monkeypatch.setenv("CADMUS_OCR_URL", made[-1].url)
        return made[-1]
    yield make
    for s in made:
        s.srv.shutdown()


def test_ocr_waits_out_503_the_bug_of_the_e2e_run(stub):
    s = stub([503, 503])
    assert ocr.remote_ocr(b"png") == ("ok", False) and s.hits == 3


def test_unset_limits_wait_indefinitely_and_other_errors_propagate(stub):
    s = stub([503] * 12)
    assert ocr.remote_ocr(b"png") == ("ok", False) and s.hits == 13
    stub([502])
    with pytest.raises(Exception, match="502"):
        ocr.remote_ocr(b"png")


def test_waits_are_jittered_and_retry_after_is_honoured(stub, monkeypatch):
    monkeypatch.setattr(sidecar_call, "BUSY_WAIT", 3)
    slept, bounds = [], []
    monkeypatch.setattr(time, "sleep", slept.append)
    monkeypatch.setattr(sidecar_call.random, "uniform", lambda a, b: bounds.append((a, b)) or b)
    stub([503, 503, 503])
    ocr.remote_ocr(b"png")
    assert bounds == [(0, 3), (0, 6), (0, 12)] and slept == [3, 6, 12]  # full jitter in [0, 3 x 2^n]
    slept.clear(), bounds.clear()
    stub([503], retry_after="7")
    ocr.remote_ocr(b"png")
    assert bounds == [(1, 1.2)] and slept == [pytest.approx(7 * 1.2)]  # Retry-After plus up to 20 %


@pytest.mark.parametrize("var, val", [("CADMUS_PARSER_MAX_RETRIES", "2"), ("CADMUS_PARSER_MAX_RETRY_TIME", "0.05")])
def test_a_set_limit_ends_in_rate_limited_and_no_empty_page_fallback(stub, monkeypatch, var, val):
    monkeypatch.setenv(var, val)
    monkeypatch.setattr(sidecar_call, "BUSY_WAIT", 0.03)
    s = stub([503] * 50)
    with pytest.raises(RateLimited, match="ocr still busy"):
        ocr.remote_ocr(b"png")
    assert s.hits < 50
    monkeypatch.setattr(ocr, "remote_ocr", lambda *a, **k: (_ for _ in ()).throw(RateLimited("ocr", 1, 2)))
    from PIL import Image
    monkeypatch.setattr(ocr, "enabled", lambda role="ocr": True)
    with pytest.raises(RateLimited):  # ocr_page's catch-all does not take it: the job fails, no empty page is kept
        ocr.ocr_page(Image.new("RGB", (40, 40)), {}, "/nonexistent")


def test_rate_limited_crosses_a_thread_pool_and_carries_its_file():
    class Limited(P):
        def process(self, sink, file, ctx):
            if file.depth == 0:
                ctx.recurse_many([(file.path, "m1"), (file.path, "m2")], workers=2)
            else:
                raise RateLimited("asr", 5, 2)
    with pytest.raises(RateLimited) as e:
        run([Limited("p")], {"a.bin": b"x"})
    assert e.value.address == ["a.bin", "m1"] or e.value.address == ["a.bin", "m2"]


def test_failed_kinds():
    s = run([P("bad", fail=True), P("worse", fail=True)], {"a.bin": b"x"})
    assert [(a, k) for a, k, _ in s.failed] == [(["a.bin"], "error")]
    s = run([P("bad", fail=True), P("good", claim=True)], {"a.bin": b"x"})
    assert s.failed == []  # a later processor claimed it: it has a result
    s = run([P("never", accept=False)], {"a.bin": b"x"})
    assert [(a, k) for a, k, _ in s.failed] == [(["a.bin"], "no_processor")]


def rec(**r):
    return "os.write(1, " + repr(json.dumps(r).encode() + b"\n") + ")"


def test_killed_job_lists_not_reached_and_rate_limited_in_index(service):
    s = service(parser_cmd=script(rec(**{"in": ["a.md"], "done": True}) + "\n" + rec(**{"in": ["b.md"], "failed": {"kind": "error", "reason": "boom"}}) + "\n" + rec(**{"in": ["b.md"], "done": True}) + "\n"
                                  + rec(error="rate limited: ocr still busy after 9 s / 3 retries", **{"in": ["c.md"]}) + "\nsys.exit(3)"))
    j = s.job({"a.md": b"# a", "b.md": b"# b", "c.md": b"# c", "d.md": b"# d"})
    j.post()
    st = j.wait()
    assert st["status"] == "failed" and st["error"] == "parser exited with 3: rate limited: ocr still busy after 9 s / 3 retries"
    failed = {tuple(f["file"]): f["kind"] for f in j.index()["failed"]}
    assert failed == {("b.md",): "error", ("c.md",): "rate_limited", ("d.md",): "not_reached"}  # a.md was finished: not listed
    ok = service(parser_cmd=script(rec(**{"in": ["a.md"], "done": True})))
    j = ok.job({"a.md": b"# a"})
    j.post()
    assert j.wait()["status"] == "done" and j.index()["failed"] == []


def test_response_headers_come_back_lower_cased(stub):
    s = stub([])
    body, h = sidecar_call.post_with_headers(s.url, b"x", {}, 5, "ocr")
    assert body == b"ok" and h["content-length"] == "2"
