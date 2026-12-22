# One filesystem per side of a job

## Problem / Goal

The wrapper builds a new fsspec filesystem for nearly every storage operation: the status read and writes of `POST /jobs`, the listing, every pulled input,
every uploaded output, `index.json`, and every heartbeat (every 10 s). `Wrapper.fs()` sets `skip_instance_cache`, so each one is a new S3 client that
re-reads botocore's JSON models and builds new TLS contexts: about 40 ms of CPU each, measured in the parser container. A 30 s `py-spy` profile of a busy
wrapper showed about one core, mostly in that setup (~54 % JSON decoding, ~15 % TLS contexts).

A job with N outputs builds up to N + 7 filesystems, plus one per 10 s of runtime. It needs two: one for the input, one for the output.

## Design

- **`Side` owns one filesystem.** `Side.fs()` builds it on first use and returns the same one afterwards. `Side.set()` (renewal) drops it, so the next
  operation builds one with the new credential. Both happen under `Side.lock`, so a filesystem built from the old credential cannot be stored after `set()`.
- **Callers keep calling `side.fs()` for each operation.** They must not hold the result across operations, or they would miss a renewal.
- **`skip_instance_cache` stays.** fsspec's class-level cache does not evict, and would keep every job's client and credential for the life of the process.
  A `Side` dies with its job, and its filesystem with it.
- **`POST /jobs` uses the job's output `Side`** for the old-status read, the `running` write and the read-back. The handler creates that `Side` before the
  409 check and hands it to `Job`.
- **The heartbeat stays** (same interval, same `status.json`): stale detection depends on it. It now costs one small write and no client setup.
- **Renewal behaves as before.** A transfer already running finishes on the filesystem it started with; the next one uses the new credential.
- **Threads.** The heartbeat thread and the job thread now share the output filesystem. fsspec's async filesystems run all calls on one event loop, and
  s3fs locks its session setup, so no extra locking is needed.

No API, `status.json` or `index.json` change.

## Implementation order

1. `Side`: keep the filesystem, drop it in `set()`.
2. `Wrapper.read_status`: take the output `Side` instead of `(url, creds)`. `post`: create it, pass it to `read_status` and to `Job`.
3. Remove the "one per file transfer, never kept" wording and the "per transfer" comments.
4. Tests:
   - new: a job with several outputs and several heartbeats calls `Wrapper.fs` exactly twice (once per side)
   - existing renewal test: also assert the output side is built once more after a renewal; rename it (no longer "per transfer")
5. Docs, then verify under load: `py-spy` on the wrapper should no longer show client creation as a main cost.

## Files to change

| File | Change |
|---|---|
| `server/cadmus_parser_server/wrapper.py` | `Side` caches its filesystem; `read_status` and `post` use the output `Side`; `Job` accepts it; comments |
| `server/tests/test_wrapper.py` | the tests above |

## Docs to update

- `docs/reference.md`, `POST /jobs/renew`: replace "opens its filesystem per file transfer" with: one filesystem per side, replaced on renewal, so every
  operation started after a renewal uses the new credential.
- `docs/implemented-plans/index.md`: link this plan when it moves there.
