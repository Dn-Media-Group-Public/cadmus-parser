import json
import os
import sys

import httpx
from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "common"))
import app as sidecar  # noqa: E402
import egress_rules  # noqa: E402

PROFILES = {"remote": {"token": "tr", "base_url": "https://llm.example/v1", "model": "m1", "auth": "bearer", "api_key": "K"},
            "lan": {"token": "tl", "base_url": "http://10.0.0.7:8000/v1", "model": "m2", "auth": "none"}}
PNG = b"\x89PNG\r\n"


def client(**kw):
    seen = []

    def upstream(request: httpx.Request):
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "hello text"}}]})
    return TestClient(sidecar.make_app(PROFILES, transport=httpx.MockTransport(upstream), **kw)), seen


def test_token_picks_the_profile_and_nothing_else_is_accepted():
    c, seen = client()
    r = c.post("/process", content=PNG, headers={"Authorization": "Bearer tr", "Content-Type": "image/png"})
    assert r.text == "hello text" and r.headers["content-type"].startswith("text/plain")
    req = seen[0]
    assert str(req.url) == "https://llm.example/v1/chat/completions" and req.headers["authorization"] == "Bearer K"
    body = json.loads(req.content)
    assert body["model"] == "m1" and body["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    c.post("/process", content=PNG, headers={"Authorization": "Bearer tl", "Content-Type": "image/jpeg"})
    assert str(seen[1].url).startswith("http://10.0.0.7:8000/") and "authorization" not in seen[1].headers  # the other profile, no credentials
    for h in ({}, {"Authorization": "Bearer nope"}, {"Authorization": "tr"}):
        assert c.post("/process", content=PNG, headers={**h, "Content-Type": "image/png"}).status_code == 401
    assert len(seen) == 2


def test_caps_and_types():
    c, seen = client(max_body=10)
    h = {"Authorization": "Bearer tr", "Content-Type": "image/png"}
    assert c.post("/process", content=b"x" * 11, headers=h).status_code == 413
    assert c.post("/process", content=b"x", headers={**h, "Content-Type": "text/html"}).status_code == 415
    assert c.post("/process?url=http://evil", content=b"x", headers=h).status_code == 200 and "evil" not in str(seen[-1].url)  # never takes a URL
    assert not seen[:-1]


def test_protocol_errors_are_json_with_standard_codes_and_health_is_open():
    c, _ = client(max_body=10)
    h = {"Authorization": "Bearer tr", "Content-Type": "image/png"}
    for r in (c.post("/process", content=PNG, headers={"Content-Type": "image/png"}), c.post("/process", content=b"x" * 11, headers=h),
              c.post("/process", content=b"x", headers={**h, "Content-Type": "text/html"})):
        assert r.status_code in (401, 413, 415) and r.headers["content-type"].startswith("application/json") and r.json()["error"]
    assert c.get("/health").status_code == 200 and c.get("/process").status_code == 405 and c.post("/ocr", content=PNG, headers=h).status_code == 404


def test_upstream_failure_is_a_502():
    app = sidecar.make_app(PROFILES, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert TestClient(app).post("/process", content=PNG, headers={"Authorization": "Bearer tr", "Content-Type": "image/png"}).status_code == 502


def test_egress_is_pinned_to_the_profile_endpoints():
    ips = {"llm.example": "93.184.216.34"}
    eps = egress_rules.endpoints({**PROFILES, "g": {"base_url": "https://llm.example/v1", "auth": "google"}}, lambda h: ips.get(h, h))
    assert eps == [("93.184.216.34", 443), ("10.0.0.7", 8000), ("169.254.169.254", 80)]
    flat = [" ".join(c) for c in egress_rules.pinned_rules(7, ["127.0.0.11"], eps)]
    own = "-m owner --uid-owner 7"
    assert f"iptables -A OUTPUT {own} -d 10.0.0.7 -p tcp --dport 8000 -j ACCEPT" in flat  # a LAN profile is possible
    assert f"iptables -A OUTPUT {own} -d 127.0.0.11 -j ACCEPT" in flat  # Docker's resolver on any port (found on the live swarm)
    assert not any("127.0.0.11" in f and "--dport 53" in f for f in flat)
    assert flat.index(f"iptables -A OUTPUT {own} -d 169.254.169.254 -p tcp --dport 80 -j ACCEPT") < flat.index(f"iptables -A OUTPUT {own} -j REJECT")
    assert flat[-2:] == [f"iptables -A OUTPUT {own} -j REJECT", f"ip6tables -A OUTPUT {own} -j REJECT"]
    assert not any("169.254" in " ".join(c) for c in egress_rules.pinned_rules(7, [], egress_rules.endpoints(PROFILES, lambda h: h)))


def test_job_token_attributes_usage_and_a_forged_id_does_nothing():
    clock = [1000.0]
    seen = []

    def upstream(request):
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "t"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}})
    app = sidecar.make_app(PROFILES, transport=httpx.MockTransport(upstream), admin_token="adm", max_calls=2)
    c = TestClient(app)
    adm = {"Authorization": "Bearer adm"}
    assert c.post("/admin/jobs", json={"job": "j1", "profile": "lan"}).status_code == 401  # the profile token is no admin token
    assert c.post("/admin/jobs", json={"job": "j1", "profile": "lan"}, headers={"Authorization": "Bearer tl"}).status_code == 401
    jt = c.post("/admin/jobs", json={"job": "j1", "profile": "lan"}, headers=adm).json()["token"]
    h = {"Content-Type": "image/png"}
    for _ in range(3):  # the job token selects the profile; the third call is past max_calls
        assert c.post("/process", content=PNG, headers={**h, "Authorization": f"Bearer {jt}", "X-Job": "other"}).text == "t"
    assert str(seen[0].url).startswith("http://10.0.0.7:8000/")
    c.post("/process", content=PNG, headers={**h, "Authorization": "Bearer tl", "X-Job": "j1"})  # profile token + forged id: not recorded
    r = c.get("/admin/jobs/j1/usage", headers=adm).json()
    assert r["truncated"] and len(r["calls"]) == 2
    assert r["calls"][0].pop("duration_ms") >= 0
    assert r["calls"][0] | {"t": 0} == {"feature": "ocr", "profile": "lan", "model": "m2", "unit": "tokens", "outcome": "ok", "input": 5, "output": 2, "t": 0}
    assert c.get("/admin/jobs/j1/usage", headers=adm).status_code == 404  # read once
    assert c.post("/process", content=PNG, headers={**h, "Authorization": f"Bearer {jt}"}).status_code == 401  # the job token died with it


def test_job_token_expires_and_failures_are_recorded():
    clock = [1000.0]
    from usage import Usage
    u = Usage("adm", clock=lambda: clock[0])
    app = sidecar.make_app(PROFILES, transport=httpx.MockTransport(lambda r: httpx.Response(500)), admin_token="adm")
    c = TestClient(app)
    jt = c.post("/admin/jobs", json={"job": "j", "profile": "lan", "ttl": 5}, headers={"Authorization": "Bearer adm"}).json()["token"]
    assert c.post("/process", content=PNG, headers={"Authorization": f"Bearer {jt}", "Content-Type": "image/png"}).status_code == 502
    assert c.get("/admin/jobs/j/usage", headers={"Authorization": "Bearer adm"}).json()["calls"][0]["outcome"] == "error"
    u.tokens["x"] = ("j", "lan", 1005.0)
    assert u.resolve("x") == ("lan", "j")
    clock[0] = 1006.0
    assert u.resolve("x") is None
    assert TestClient(sidecar.make_app(PROFILES)).post("/admin/jobs", json={"job": "j", "profile": "lan"}).status_code in (401, 404)  # no admin token: no routes in use


def test_oauth2_profile_fetches_a_token_and_a_token_failure_is_a_502():
    import upstream_auth
    upstream_auth._cache.clear()
    prof = {"o": {"token": "to", "base_url": "https://llm.example/v1", "model": "m", "auth": "oauth2", "token_url": "https://idp.example/token",
                  "client_id": "c", "client_secret": "S"}}
    fail, seen = [False], []

    def upstream(request: httpx.Request):
        seen.append(request)
        if request.url.host == "idp.example":
            return httpx.Response(500, text="S") if fail[0] else httpx.Response(200, json={"access_token": "T", "expires_in": 300})
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})
    c = TestClient(sidecar.make_app(prof, transport=httpx.MockTransport(upstream)))
    h = {"Authorization": "Bearer to", "Content-Type": "image/png"}
    assert c.post("/process", content=PNG, headers=h).text == "x" and seen[-1].headers["authorization"] == "Bearer T"
    upstream_auth._cache.clear()
    fail[0] = True
    r = c.post("/process", content=PNG, headers=h)
    assert r.status_code == 502 and r.json() == {"error": "oauth2 token: 500"}
    assert egress_rules.endpoints(prof, lambda h: {"llm.example": "1.1.1.1", "idp.example": "2.2.2.2"}[h]) == [("1.1.1.1", 443), ("2.2.2.2", 443)]
    with __import__("pytest").raises(ValueError):
        sidecar.make_app({"o": {**prof["o"], "client_secret": ""}})


def test_language_header_is_a_prompt_hint():
    c, seen = client()
    c.post("/process", content=PNG, headers={"Authorization": "Bearer tr", "Content-Type": "image/png", "X-Language": "nb, en"})
    assert "The text is in: nb, en." in json.loads(seen[0].content)["messages"][0]["content"][0]["text"]
    c.post("/process", content=PNG, headers={"Authorization": "Bearer tr", "Content-Type": "image/png"})
    assert "The text is in" not in json.loads(seen[1].content)["messages"][0]["content"][0]["text"]


# ---- no cap, upstream busy is forwarded (docs/implemented-plans/thin-sidecars.md)

def _busy_client(status, headers=None, **kw):
    app = sidecar.make_app(PROFILES, transport=httpx.MockTransport(lambda r: httpx.Response(status, headers=headers or {}, json={"error": "x"})), admin_token="adm", **kw)
    return TestClient(app)


def _job_token(c, profile):
    adm = {"Authorization": "Bearer adm"}
    return c.post("/admin/jobs", json={"job": "j1", "profile": profile}, headers=adm).json()["token"], adm


def test_upstream_busy_is_a_503_with_retry_after_and_no_usage_row():
    for status, ra, want in ((429, "7", "7"), (503, None, None), (429, "Wed, 21 Oct 2026 07:28:00 GMT", None)):
        c = _busy_client(status, {"Retry-After": ra} if ra else None)
        tok, adm = _job_token(c, 'lan')
        r = c.post("/process", content=PNG, headers={**{'Content-Type': 'image/png'}, "Authorization": f"Bearer {tok}"})
        assert r.status_code == 503 and r.json() == {"error": "upstream busy"} and r.headers.get("retry-after") == want
        assert c.get("/admin/jobs/j1/usage", headers=adm).json()["calls"] == []
    c = _busy_client(500)  # any other failure stays an error, and is a usage row
    tok, adm = _job_token(c, 'lan')
    assert c.post("/process", content=PNG, headers={**{'Content-Type': 'image/png'}, "Authorization": f"Bearer {tok}"}).status_code == 502
    assert len(c.get("/admin/jobs/j1/usage", headers=adm).json()["calls"]) == 1


def test_there_is_no_concurrency_cap():
    import asyncio
    peak = cur = 0

    async def upstream(request):
        nonlocal peak, cur
        cur += 1
        peak = max(peak, cur)
        await asyncio.sleep(0.1)
        cur -= 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "t"}}]})

    async def go():
        app = sidecar.make_app(PROFILES, transport=httpx.MockTransport(upstream))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            rs = await asyncio.gather(*[c.post("/process", content=PNG, headers={**{'Content-Type': 'image/png'}, "Authorization": f"Bearer tl"}) for _ in range(12)])
        assert all(r.status_code == 200 for r in rs)
    asyncio.run(go())
    assert peak == 12


def test_verbatim_empty_prompt_max_tokens_and_truncation():
    profiles = {"l": {"token": "t", "base_url": "http://x/v1", "model": "m", "auth": "none", "prompt": "", "max_tokens": 50},
                "p": {"token": "u", "base_url": "http://x/v1", "model": "m", "auth": "none", "prompt": "OCR:"}}
    seen, finish = [], ["length"]

    def upstream(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "t"}, "finish_reason": finish[0]}]})
    c = TestClient(sidecar.make_app(profiles, transport=httpx.MockTransport(upstream)))
    h = {"Content-Type": "image/png", "X-Language": "nb"}
    r = c.post("/process", content=PNG, headers={**h, "Authorization": "Bearer t"})
    assert [x["type"] for x in seen[0]["messages"][0]["content"]] == ["image_url"] and seen[0]["max_tokens"] == 50 and r.headers["x-truncated"] == "1"  # no text part, no language hint
    finish[0] = "stop"
    r = c.post("/process", content=PNG, headers={**h, "Authorization": "Bearer u"})
    assert seen[1]["messages"][0]["content"][0]["text"] == "OCR:" and "max_tokens" not in seen[1] and "x-truncated" not in r.headers


# reconstructed from LiteLLM's log of the overflow (docs/implemented-plans/upstream-overflow-retry.md), not a captured response
OVERFLOW = {"error": {"message": "litellm.InternalServerError: InternalServerError: OpenAIException - <html><head><title>500 Server Error</title></head><body><h1>Error: Server Error</h1>"
                                 "<h2>The server encountered an error and could not complete your request.<p>Please try again in 30 seconds.</h2></body></html>", "code": "500"}}


def test_the_overflow_500_is_busy():
    for ra, want in ((None, "30"), ("7", "7")):
        app = sidecar.make_app(PROFILES, transport=httpx.MockTransport(lambda r: httpx.Response(500, headers={"Retry-After": ra} if ra else {}, json=OVERFLOW)), admin_token="adm")
        c = TestClient(app)
        tok, adm = _job_token(c, "lan")
        r = c.post("/process", content=PNG, headers={"Content-Type": "image/png", "Authorization": f"Bearer {tok}"})
        assert r.status_code == 503 and r.json() == {"error": "upstream busy"} and r.headers["retry-after"] == want
        assert c.get("/admin/jobs/j1/usage", headers=adm).json()["calls"] == []
