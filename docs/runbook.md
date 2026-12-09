# Runbook

Operational procedures: standing the app up, tearing it down, rebuilding the corpus, and diagnosing
an outage. Not imported into CLAUDE.md — read this when you're operating the app, not writing code
for it.

## Prerequisites (once, per environment)

1. `.env` with `OPENAI_API_KEY` and `PINECONE_API_KEY`, both required (copy `.env.example`).
2. A Pinecone index named `strudel-doc-index`, dimension 1536 (matching `text-embedding-3-small`),
   created **before** the first run. TODO: the exact console/CLI steps aren't recorded anywhere in
   this repo, and nothing in the code creates the index — `PineconeVectorStore(...)` in both
   `core.py` and `ingestion.py` assumes it already exists.
3. `conda env create -f environment.yml`, then `conda activate StrudelAssistant`
4. `(cd sandbox && npm install)` — optional; the agent degrades to "unverified" pattern answers
   without it, it doesn't fail to start.
5. `data/chunks.json` — gitignored, not created by the conda env. Either copy one from another
   environment or run ingestion (below). Without it, BM25 is skipped and retrieval silently falls
   back to vector-only.

## Start

```bash
python app/server.py            # binds $HOST:$PORT (default 127.0.0.1:8000)
```

For workers or a reverse proxy, run uvicorn directly instead:

```bash
uvicorn server:app --app-dir app --host 0.0.0.0 --port 8000
```

Add `STRUDEL_DEBUG=1` in front of either command to also return tracebacks and raw error text to the
browser. Leave it off anywhere a stranger can reach the page.

### Settings read from the shell

These are read before `.env` loads, so they must be set in the shell or the host's environment.
`.env` values for them are ignored.

| Variable | Default | What it does |
| --- | --- | --- |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Where `python app/server.py` listens |
| `STRUDEL_DEBUG` | off | Tracebacks and raw error text in the browser |
| `STRUDEL_RATE_LIMIT` | `30/600` | Chat + hum requests per client IP per window (seconds); `0` turns it off |
| `STRUDEL_MODELS` | all three | Comma-separated subset offered in the picker, e.g. drop `gpt-5.6-sol` publicly. An unknown id stops startup |

### Health checks

- `GET /healthz`: 200 whenever the process serves. Use it for liveness.
- `GET /readyz`: 503 `"loading"` while `backend.core` builds BM25 and opens Pinecone, 503
  `"failed to load; see the server log"` if that failed, then 200 with `"validator": true|false`
  (whether the Node sandbox is usable). Use it for readiness. It never triggers the load itself.

### Logs

Each model request prints one line, with no question text:
`[request] /api/chat status=200 model=gpt-5.6-luna ms=9431 chars=42 history=4 tools=retrieve_context:2,validate_pattern:1`.
Failures add `error=<ExceptionType>`, and the traceback follows on stderr.

There's no auto-reload. A Python change needs the process restarted; a change under `app/web/` only
needs a browser reload.

## Stop

Foreground process: Ctrl-C. There's no daemon, service file, or process manager checked into the
repo. TODO: write a real stop procedure once this runs as a long-lived service (systemd unit,
launchd plist, or similar).

## Deploy

TODO — there is no deployment target yet. As of this log the app has only run on a developer's own
machine (`docs/next-steps.html` steps 02/03/15 are all still open). Before writing real steps here,
at minimum:

- pick a host for the FastAPI process,
- put a real hostname and TLS certificate in front of it,
- resolve the AGPL question the README's License note raises: `sandbox/` runs Strudel server-side as
  part of a networked service, not just loaded from a CDN into a visitor's browser, which the README
  says needs a lawyer, not a guess.

Whatever the host, these are already decided by the code and need the deployment to match:

- **Give the process a memory limit** (container or cgroup). The Node sandbox caps the JS heap at
  256 MB, but typed arrays are allocated outside it, so a pattern can still grow a validation to
  several GB. Only the OS can stop that.
- **Behind a reverse proxy, run uvicorn with `--proxy-headers --forwarded-allow-ips=<proxy ip>`**,
  or the rate limiter sees every visitor as the proxy and they all share one budget.
- **Cap request bodies at the proxy** (about 9 MB covers a hum upload). The server refuses an
  oversized `Content-Length`, but a chunked body without one is only stopped by the proxy.
- **One worker, or accept a looser limit.** The rate limit is counted per process, so N workers
  allow N times `STRUDEL_RATE_LIMIT`.
- Consider `STRUDEL_MODELS=gpt-5.6-luna,gpt-5.6-terra` so visitors can't run up Sol.

## Rollback

TODO — no deployment means no rollback procedure exists yet. When one does: the app has no
persistent state of its own to roll back. Everything persistent lives in Pinecone and in
`data/chunks.json`, and both are the Migrations case below, not the app version. Rolling back the
app code should be as simple as redeploying an older commit, *provided* that commit's expected chunk
shape and embedding model haven't changed since (see the embedding-model invariant in
`docs/architecture.md`).

## Migrations (rebuilding the corpus)

There's no database migration in the usual sense. The closest equivalent is re-running ingestion,
which is long-running and paid:

```bash
python app/ingestion.py
```

What it does: crawls strudel.cc with Tavily, fetches and parses JSDoc comments from the Strudel
source on Codeberg, writes `data/chunks.json` (overwriting it), and upserts embeddings to Pinecone
(updating existing ids by content hash, never deleting old ones).

Before running it:

- Confirm `TAVILY_API_KEY` is set. Ingestion needs it even though `.env.example`'s comment implies
  it's only for an optional `search_web` chat tool — that tool doesn't exist (see
  `docs/architecture.md`).
- If you're changing the embedding model, do it in **both** `ingestion.py` and `core.py` first, and
  recreate the Pinecone index at the new model's dimension before running this — mismatched query
  and stored vectors return silent noise, not an error.

After running it:

- Check the exit code and the last lines. If any Pinecone batch failed, the run ends with
  "PIPELINE FINISHED WITH ERRORS", the failed batch numbers, and exit code 1. `chunks.json` is
  already written by then, so it is ahead of the index until you re-run (safe: ids are content
  hashes).
- **Commit the new `data/chunks.json`** if this environment's copy is meant to be shared — it's
  gitignored, so nothing forces this, and a stale copy makes BM25 disagree with what's actually in
  Pinecone.
- If you've re-run ingestion several times over changing content, consider clearing the Pinecone
  index first. Changed chunks get new content-addressed ids; the vectors under their old ids are
  never deleted, so repeated runs accumulate orphaned, stale vectors on the vector side only. TODO:
  there's no scripted way to do this yet (`docs/next-steps.html` item 17 proposes one) — today it
  means going into the Pinecone console/CLI by hand.

## What to check when it's down

Roughly in order of how often each one turns out to be the cause:

1. **Nothing answers at `:8000` (or `$PORT`).** The process isn't running, or died at startup. Check
   the terminal it was started in — `_prewarm()` logs `[server] retriever not ready: ...` there if
   the retriever failed to build, but the page itself still serves in that case, and `/readyz`
   answers 503 "failed to load". A process that isn't running at all is a different problem from a
   page that loads but can't answer (next). An invalid `STRUDEL_RATE_LIMIT` or `STRUDEL_MODELS`
   stops the process at startup with a `ValueError` naming the variable.
2. **The page loads but every question errors.** Read the error text the UI shows —
   `_explain()` in `server.py` already maps the common cases to a plain sentence:
   - *"No valid OpenAI API key"* → `OPENAI_API_KEY` missing or invalid in `.env`. Restart the server
     after fixing it — `.env` is only read once, at the lazy `core.py` import.
   - *"Couldn't reach the Pinecone index"* → check `PINECONE_API_KEY`, and whether
     `strudel-doc-index` actually exists and has vectors in it (run ingestion if it's empty).
   - *"The model API is rate limiting"* → OpenAI's limit, after 5 retries with backoff. Wait.
   - *"Too many requests. Try again in N seconds."* → this server's own limit
     (`STRUDEL_RATE_LIMIT`). If every visitor hits it at once, the proxy is hiding client IPs; see
     Deploy.
   - *"took too many steps"* → the agent hit `AGENT_MAX_STEPS` without converging. One-off is fine;
     if it recurs on ordinary questions, look at what the validator keeps reporting.
   - *"took too long"* → a model call exceeded `MODEL_TIMEOUT_SEC` (60 s).
   - *"Something went wrong on the server"* → not a mapped case. The `[request]` log line names the
     exception type and the traceback follows it. Consider adding a case to `_explain()` if it recurs
     (see CLAUDE.md's "fix with ground truth, not prompt rules" rule — the equivalent here is: fix
     with a better error mapping, not a workaround).
3. **Need the full traceback.** Restart with `STRUDEL_DEBUG=1` (see Start) to also get it in the
   browser. The terminal always has it via `traceback.print_exc()` regardless of debug mode or
   uvicorn's own log configuration.
4. **Answers work but patterns come back "unverified".** The Node sandbox is unavailable — either
   `node` isn't on `PATH`, or `sandbox/node_modules` doesn't exist (`cd sandbox && npm install`).
   Startup logs a "Pattern validator disabled" warning and `/readyz` reports `"validator": false`;
   requests themselves don't error.
5. **Retrieval seems to ignore exact function names.** `data/chunks.json` is probably missing
   (gitignored, not restored by the conda env) — BM25 silently falls back to vector-only. Restore the
   file or re-run ingestion.
6. **Humming requests fail specifically, chat is fine.** `POST /api/hum` imports `backend.melody`
   (and therefore `librosa`) lazily, inside the handler. Confirm the conda env actually has
   `librosa`/`soundfile`/`scipy` — a partial install would only surface here, not at server
   startup.

## Tests

```bash
pytest              # ~6s, no network or API keys needed
```

This covers `app/backend/melody.py` against synthesized hums, the HTTP layer in `server.py` with
the model stubbed (`tests/test_server.py`), and the Node sandbox's isolation and report
(`tests/test_sandbox.py`, skipped when the sandbox isn't installed). It proves nothing about the
agent loop, retrieval or the frontend — those need a manual run with real API keys. A test failing on an otherwise-unrelated change usually means a shared constant moved
(`STEPS_PER_BEAT`, `BPM_MIN`/`BPM_MAX`, `DIP_PROMINENCE`, ...) — see the test files' own docstrings
and `docs/humming.md` for what each threshold was measured against before changing it.
