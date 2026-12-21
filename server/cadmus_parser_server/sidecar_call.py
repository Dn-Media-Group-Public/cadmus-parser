"""The one POST to a sidecar, for all four clients (ocr, asr, caption, layout): a `503` (the sidecar says it, or its upstream model, is busy: docs/sidecar-protocol.md)
is waited out and retried; everything else propagates unchanged. A busy answer is not an attempt (it does not count against a processor's `max_attempts`).

Wait: full jitter, a uniform random time in [0, CADMUS_<F>_BUSY_WAIT x 2^n] (capped at MAX_WAIT) so concurrent workers do not retry in lockstep; the `Retry-After` the
sidecar forwarded is honoured instead (plus up to 20 % random). Limits, optional, per call (one page / audio file / image): CADMUS_PARSER_MAX_RETRY_TIME (seconds waited)
and CADMUS_PARSER_MAX_RETRIES. Unset = wait indefinitely. Exceeded = `RateLimited`, which fails the job (worker.main): it is a BaseException so that no catch-all in a
processor turns it into a note or a fallback that would hit the same busy upstream."""

import os
import random
import time
import urllib.error
import urllib.request

BUSY_WAIT: float | None = None  # overrides CADMUS_<F>_BUSY_WAIT (tests set 0)
MAX_WAIT = 60.0


class RateLimited(BaseException):
    def __init__(self, feature: str, waited: float, retries: int, status: int = 503):
        super().__init__(f"{feature} still busy after {waited:.0f} s / {retries} retries")
        self.feature, self.waited, self.retries, self.status = feature, waited, retries, status


def _limit(name: str) -> float | None:
    v = os.environ.get(name)
    return float(v) if v else None


def post(url: str, body: bytes, headers: dict, timeout: float, feature: str) -> bytes:
    return post_with_headers(url, body, headers, timeout, feature)[0]


def post_with_headers(url: str, body: bytes, headers: dict, timeout: float, feature: str) -> tuple[bytes, dict]:
    """(response body, response headers with lower-case names) of POST `url`; waits (jittered) while the sidecar answers 503. Raises RateLimited past a set limit, any other error as it is."""
    base = BUSY_WAIT if BUSY_WAIT is not None else float(os.environ.get(f"CADMUS_{feature.upper()}_BUSY_WAIT") or 3)
    max_time, max_retries = _limit("CADMUS_PARSER_MAX_RETRY_TIME"), _limit("CADMUS_PARSER_MAX_RETRIES")
    waited, retries = 0.0, 0
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, method="POST", headers=headers), timeout=timeout) as r:  # no proxy variable is honoured here: there is none
                return r.read(), {k.lower(): v for k, v in r.headers.items()}
        except urllib.error.HTTPError as e:
            if e.code != 503:
                raise
            ra = (e.headers.get("Retry-After") or "").strip() if e.headers else ""
            wait = int(ra) * random.uniform(1, 1.2) if ra.isdigit() else random.uniform(0, min(MAX_WAIT, base * 2 ** retries))
            if (max_retries is not None and retries >= max_retries) or (max_time is not None and waited + wait > max_time):
                raise RateLimited(feature, waited, retries) from None
            time.sleep(wait)
            waited, retries = waited + wait, retries + 1
