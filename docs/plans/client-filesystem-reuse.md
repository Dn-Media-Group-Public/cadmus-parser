# The client reuses its filesystem between reads

## Problem / Goal

`Client.read()` passes `skip_instance_cache`, so every read builds a new fsspec filesystem: about 117 ms of CPU for S3. `wait()` reads `status.json`
through it, at intervals backing off from 50 ms to 1 s, for every running job. Even at 1 s that is about a tenth of a core per job. This is read from
the code and that timing, not from a profile.

[per-side-filesystem](../implemented-plans/per-side-filesystem.md) fixed the same thing in the wrapper only.

## Design

- **`Client` keeps the filesystems it built**, keyed by base URL: `base_url -> (options, fs, path)`, where `options` is the merged dict
  (`store_options` + the credential) the filesystem was built with.
- **Rebuild when the options differ.** `read()` still resolves a callable `options` on every call, so a renewed credential replaces the filesystem on
  the next read. A GCS `Credentials` object compares by identity, which is what is wanted.
- **Bounded.** At most 64 entries, oldest dropped first, so a long-lived `Client` that serves many jobs does not keep every job's client and
  credential. With more than 64 jobs polling on one `Client` they evict each other and the cost returns; raise the limit then.
- **`skip_instance_cache` stays.** fsspec's class-level cache does not evict.
- **Threads.** A lock around lookup, build and eviction. The read itself runs outside it.

No API or wire change. `mint` and `revoke` also build boto3 IAM/STS clients, but per job and per renewal, not per poll: out of scope, measure again
after this.

## Implementation order

1. `client.py`: the cache in `Client`, used by `read()`.
2. Tests: repeated reads with the same options build one filesystem; changed options (a renewal) build a new one; the cache does not exceed its limit.
3. Docs.

## Files to change

| File | Change |
|---|---|
| `client/cadmus_parser/client.py` | filesystem cache in `Client`, used by `read()` |
| `client/tests/test_client.py` | the tests above |

## Docs to update

- `docs/client.md`: a `Client` keeps one filesystem per base URL and replaces it when the options change.
- `docs/implemented-plans/index.md`: link this plan when it moves there.

## Open questions

- **Cache shape.** Proposed: keyed by base URL with a limit of 64, because `Client.run` lets one `Client` serve many jobs at once. The simpler
  alternative is a single remembered entry, enough for a caller with one `Client` per job but no help to a shared one.
