# Reuse the client's filesystem and the sidecars' Google ID token

## Problem / Goal

`Client.read()` passes `skip_instance_cache`, so every read builds a new fsspec filesystem: about 117 ms of CPU for S3. `wait()` reads `status.json`
through it, at intervals backing off from 50 ms to 1 s, for every running job. Even at 1 s that is about a tenth of a core per job. This is read from
the code and that timing, not from a profile.

[per-side-filesystem](../implemented-plans/per-side-filesystem.md) fixed the same thing in the wrapper only.

The model sidecars have the same kind of waste in `auth: google` (`common/upstream_auth.py`): every model call runs `fetch_id_token`, which caches nothing
(checked in google-auth 2.63.7). With a service account file each call reads and parses the key, signs a JWT and exchanges it for a token over the network;
on a metadata server each call pings the server and fetches a token. Read from the code, not measured. `oauth2` in the same file already caches.

## Design

### Client filesystem

- **`Client` keeps the filesystems it built**, keyed by base URL: `base_url -> (options, fs, path)`, where `options` is the merged dict
  (`store_options` + the credential) the filesystem was built with.
- **Rebuild when the options differ.** `read()` still resolves a callable `options` on every call, so a renewed credential replaces the filesystem on
  the next read. A GCS `Credentials` object compares by identity, which is what is wanted.
- **Bounded.** At most 64 entries, oldest dropped first, so a long-lived `Client` that serves many jobs does not keep every job's client and
  credential. With more than 64 jobs polling on one `Client` they evict each other and the cost returns; raise the limit then.
- **`skip_instance_cache` stays.** fsspec's class-level cache does not evict.
- **Threads.** A lock around lookup, build and eviction. The read itself runs outside it.

### Google ID token

- **Keep one credentials object per `audience`**, from `google.oauth2.id_token.fetch_id_token_credentials`. Call `refresh` only when it is not
  `valid`; google-auth tracks the expiry, with its own margin, so there is no expiry logic of ours.
- **Lock per audience**, as `_token` does, so concurrent requests fetch once. Building and refreshing run in `asyncio.to_thread`.
- **401/403 drops the cached credentials**, and retries once unless the body is a stream: the same rule as `oauth2`. Without it a rejected token
  would be reused until it expires.
- **Failures are not cached.** A credentials object is stored only after its first successful refresh.

No config, API or wire change. Other per-request objects in the sidecars (`httpx.AsyncClient`, `MinerUClient`) stay as they are.

`mint` and `revoke` also build boto3 IAM/STS clients, but per job and per renewal, not per poll: out of scope, measure again
after this.

## Implementation order

1. `client.py`: the cache in `Client`, used by `read()`.
2. Tests: repeated reads with the same options build one filesystem; changed options (a renewal) build a new one; the cache does not exceed its limit.
3. `upstream_auth.py`: the credentials cache, and the 401/403 rule for `google`.
4. Tests (google-auth faked): repeated calls fetch once; an invalid credential is refreshed; a 401 fetches anew and retries once.
5. Docs.

## Files to change

| File | Change |
|---|---|
| `client/cadmus_parser/client.py` | filesystem cache in `Client`, used by `read()` |
| `client/tests/test_client.py` | the filesystem cache tests |
| `common/upstream_auth.py` | cached Google credentials per audience; drop them on 401/403; module docstring |
| `common/tests/test_upstream_auth.py` | the token tests |

## Docs to update

- `docs/client.md`: a `Client` keeps one filesystem per base URL and replaces it when the options change.
- `docs/reference.md`, upstream auth: `google` tokens are cached per `audience`, and a 401/403 drops them as for `oauth2`.
- `docs/sidecar-protocol.md`, "Upstream auth": `google` tokens are cached too.
- `docs/implemented-plans/index.md`: link this plan when it moves there.

## Open questions

- **Cache shape.** Proposed: keyed by base URL with a limit of 64, because `Client.run` lets one `Client` serve many jobs at once. The simpler
  alternative is a single remembered entry, enough for a caller with one `Client` per job but no help to a shared one.
