"""Stream a request body to the upstream instead of buffering it (docs/implemented-plans/thin-sidecars.md): memory per request is about one chunk, not the body
and its 1.4 times base64 copy. The upstream request carries an explicit Content-Length (some gateways reject or buffer chunked bodies), computed from the incoming one.
A body without Content-Length is read (counted, capped) into memory first: it is rare and the length must be known."""

import json
import secrets
from collections.abc import AsyncIterator

CHUNK = 65535  # 64 KiB less one: a multiple of 3: the base64 of every chunk but the last has no padding, so the pieces concatenate to the base64 of the whole
MARK = "@@BODY@@"  # in a JSON payload: the place the base64 of the body goes (inside a string)


class TooLarge(Exception):
    pass


def b64_len(n: int) -> int:
    return 4 * ((n + 2) // 3)


async def incoming(request, max_body: int) -> tuple[int, AsyncIterator[bytes]]:
    """(length, chunks) of the request body. TooLarge from the declared length before anything is read, or while counting."""
    n = int(request.headers.get("content-length") or -1)
    if n > max_body:
        raise TooLarge
    if n < 0:
        data = bytearray()
        async for c in request.stream():
            data += c
            if len(data) > max_body:
                raise TooLarge
        n, src = len(data), _once(bytes(data))
    else:
        src = request.stream()

    async def counted():
        seen = 0
        async for c in src:
            seen += len(c)
            if seen > max_body:
                raise TooLarge
            yield c
    return n, counted()


async def _once(b: bytes):
    yield b


async def _b64(chunks) -> AsyncIterator[bytes]:
    import base64
    buf = bytearray()
    async for c in chunks:
        buf += c
        while len(buf) >= CHUNK:
            yield base64.b64encode(bytes(buf[:CHUNK]))
            del buf[:CHUNK]
    if buf:
        yield base64.b64encode(bytes(buf))


def json_body(payload: dict, n: int, chunks) -> tuple[dict, AsyncIterator[bytes]]:
    """(headers, body) of the JSON `payload` in which the string MARK stands for the base64 of the n-byte body `chunks`. Pass them as `headers=` and `content=`."""
    pre, post = json.dumps(payload).split(MARK)  # exactly one MARK: a ValueError otherwise
    pre, post = pre.encode(), post.encode()

    async def gen():
        yield pre
        async for c in _b64(chunks):
            yield c
        yield post
    return {"Content-Type": "application/json", "Content-Length": str(len(pre) + b64_len(n) + len(post))}, gen()


def multipart_body(fields: dict, filename: str, ctype: str, n: int, chunks) -> tuple[dict, AsyncIterator[bytes]]:
    """(headers, body) of a multipart/form-data upload: the text `fields`, then the n-byte body as the `file` part."""
    b = secrets.token_hex(16)
    pre = "".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n' for k, v in fields.items())
    pre += f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: {ctype}\r\n\r\n'
    pre, post = pre.encode(), f"\r\n--{b}--\r\n".encode()

    async def gen():
        yield pre
        async for c in chunks:
            yield c
        yield post
    return {"Content-Type": f"multipart/form-data; boundary={b}", "Content-Length": str(len(pre) + n + len(post))}, gen()
