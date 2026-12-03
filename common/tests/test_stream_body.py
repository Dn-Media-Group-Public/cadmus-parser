import asyncio
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import stream_body as sb  # noqa: E402


class Req:
    def __init__(self, data: bytes, length="auto", piece=10000):
        self.data, self.piece = data, piece
        self.headers = {} if length is None else {"content-length": str(len(data) if length == "auto" else length)}

    async def stream(self):
        for i in range(0, len(self.data), self.piece):
            yield self.data[i:i + self.piece]


async def collect(gen):
    return b"".join([c async for c in gen])


@pytest.mark.parametrize("size", [0, 1, 2, 3, 65534, 65535, 65536, 65537, 200001])  # lengths that are not a multiple of 3 (nor of the chunk)
@pytest.mark.parametrize("length", ["auto", None])
def test_json_body_is_the_buffered_body_with_the_right_content_length(size, length):
    data = os.urandom(size)
    payload = {"model": "m", "messages": [{"content": [{"type": "image_url", "image_url": {"url": f"data:image/png;base64,{sb.MARK}"}}]}]}

    async def go():
        n, chunks = await sb.incoming(Req(data, length), 1 << 30)
        h, body = sb.json_body(payload, n, chunks)
        return h, await collect(body)
    h, out = asyncio.run(go())
    want = json.loads(json.dumps(payload).replace(sb.MARK, base64.b64encode(data).decode()))
    assert json.loads(out) == want and int(h["Content-Length"]) == len(out)


def test_multipart_body_length_and_parts():
    data = os.urandom(1000)

    async def go():
        n, chunks = await sb.incoming(Req(data), 1 << 20)
        h, body = sb.multipart_body({"model": "w", "prompt": "a\nb"}, "chunk.opus", "audio/ogg", n, chunks)
        return h, await collect(body)
    h, out = asyncio.run(go())
    assert int(h["Content-Length"]) == len(out) and data in out and b'name="prompt"\r\n\r\na\nb\r\n' in out
    assert out.endswith(("--" + h["Content-Type"].split("boundary=")[1] + "--\r\n").encode())


def test_too_large_from_the_declared_length_before_reading_and_while_counting():
    r = Req(b"x" * 100)
    with pytest.raises(sb.TooLarge):
        asyncio.run(sb.incoming(r, 99))
    for req in (Req(b"x" * 100, None), Req(b"x" * 100, length=1)):  # no Content-Length / a lying one
        async def go():
            n, chunks = await sb.incoming(req, 99)
            await collect(chunks)
        with pytest.raises(sb.TooLarge):
            asyncio.run(go())


def test_memory_is_one_chunk_not_the_body():
    sizes = []

    async def go():
        n, chunks = await sb.incoming(Req(b"x" * (10 << 20), piece=1 << 20), 1 << 30)
        _, body = sb.json_body({"d": sb.MARK}, n, chunks)
        async for c in body:
            sizes.append(len(c))
    asyncio.run(go())
    assert max(sizes) <= sb.b64_len(sb.CHUNK) + 16
