"""The thin-proxy check (docs/implemented-plans/thin-sidecars.md, Design 2): is the ocr / asr / caption sidecar really a thin forwarder? Run by hand before a release:

    server/.venv/bin/python scripts/check_thin_sidecar.py [ocr|asr|caption ...] [--n 4,50,200] [--delay 0.5]

Starts the real sidecar app under uvicorn against a local stub upstream (answers /chat/completions after --delay seconds, counts the requests in flight), drives it with N
concurrent requests with realistic bodies (ocr/caption: 2 MB, asr: 1 MB), and prints per N: how many answered 200 / 503, the peak in flight at the upstream (== N without a cap),
the sidecar's CPU seconds per request, its peak RSS growth over idle (VmHWM, so N runs ascending in one process) and the latency it adds over the stub's delay."""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BODY = {"ocr": ("image/png", 2 << 20), "caption": ("image/jpeg", 2 << 20), "asr": ("audio/ogg", 1 << 20)}


def stub(port: int, delay: float) -> None:
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    st = {"cur": 0, "peak": 0}

    async def chat(request):
        await request.body()
        st["cur"] += 1
        st["peak"] = max(st["peak"], st["cur"])
        await asyncio.sleep(delay)
        st["cur"] -= 1
        return JSONResponse({"choices": [{"message": {"content": "{\"segments\": []}"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})

    async def stats(request):
        peak, st["peak"] = st["peak"], st["cur"]
        return JSONResponse({"peak": peak})
    uvicorn.run(Starlette(routes=[Route("/v1/chat/completions", chat, methods=["POST"]), Route("/stats", stats)]), port=port, log_level="error")


def proc_stat(pid: int) -> tuple[float, int]:
    """(CPU seconds, peak RSS KiB) of a process."""
    f = open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()
    cpu = (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")
    hwm = next(int(l.split()[1]) for l in open(f"/proc/{pid}/status") if l.startswith("VmHWM"))
    return cpu, hwm


async def wait_up(url: str) -> None:
    async with httpx.AsyncClient() as c:
        for _ in range(100):
            try:
                await c.get(url)
                return
            except httpx.TransportError:
                await asyncio.sleep(0.1)
    raise SystemExit(f"{url} did not come up")


async def run(feature: str, ns: list, delay: float) -> None:
    sport, uport = 18090, 18091
    me = [sys.executable, os.path.abspath(__file__)]
    up = subprocess.Popen([*me, "--stub", str(sport), "--delay", str(delay)])
    profile = {"p": {"token": "tok", "base_url": f"http://127.0.0.1:{sport}/v1", "model": "m", "auth": "none", **({"backend": "chat"} if feature == "asr" else {})}}
    env = {**os.environ, f"CADMUS_{feature.upper()}_PROFILES": json.dumps(profile), f"CADMUS_{feature.upper()}_MAX_BODY": str(64 << 20)}
    sc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app:app_from_env", "--factory", "--app-dir", os.path.join(ROOT, f"{feature}-sidecar"), "--port", str(uport),
                           "--log-level", "error"], env=env)
    try:
        await wait_up(f"http://127.0.0.1:{sport}/stats")
        await wait_up(f"http://127.0.0.1:{uport}/health")
        ctype, size = BODY[feature]
        body = os.urandom(size)
        lim = httpx.Limits(max_connections=None)
        async with httpx.AsyncClient(timeout=600, limits=lim) as c:
            await c.get(f"http://127.0.0.1:{sport}/stats")
            idle_cpu, idle_hwm = proc_stat(sc.pid)
            print(f"{feature}: body {size >> 20} MiB, upstream delay {delay} s, idle RSS peak {idle_hwm >> 10} MiB")
            print(f"{'N':>5} {'200':>5} {'503':>5} {'peak@upstream':>14} {'cpu ms/req':>11} {'RSS peak MiB':>13} {'added latency ms':>17}")
            for n in ns:
                cpu0, _ = proc_stat(sc.pid)
                t0 = time.monotonic()
                lat = []

                async def one():
                    t = time.monotonic()
                    r = await c.post(f"http://127.0.0.1:{uport}/process", content=body, headers={"Authorization": "Bearer tok", "Content-Type": ctype})
                    lat.append(time.monotonic() - t)
                    return r.status_code
                codes = await asyncio.gather(*[one() for _ in range(n)])
                cpu1, hwm = proc_stat(sc.pid)
                peak = (await c.get(f"http://127.0.0.1:{sport}/stats")).json()["peak"]
                ok = [l for l, s in zip(lat, codes) if s == 200]
                added = (sorted(ok)[len(ok) // 2] - delay) * 1000 if ok else float("nan")  # the median: with N large the load generator itself adds queueing
                print(f"{n:>5} {codes.count(200):>5} {codes.count(503):>5} {peak:>14} {(cpu1 - cpu0) * 1000 / n:>11.1f} {hwm >> 10:>13} {added:>17.0f}")
    finally:
        sc.terminate()
        up.terminate()
        sc.wait()
        up.wait()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("features", nargs="*", default=list(BODY))
    ap.add_argument("--n", default="4,50,200")
    ap.add_argument("--delay", type=float, default=0.5)
    ap.add_argument("--stub", type=int)
    a = ap.parse_args()
    if a.stub:
        return stub(a.stub, a.delay)
    for f in a.features:
        asyncio.run(run(f, [int(x) for x in a.n.split(",")], a.delay))


if __name__ == "__main__":
    main()
