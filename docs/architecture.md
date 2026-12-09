# Architecture

How StrudelAssistant is put together, why the pieces are shaped the way they are,
and which parts you have to keep in step with each other.

For "how do I change X", see [extending.md](extending.md).

## The two pipelines

The project is really two programs that only meet through stored data:

| | Ingestion | Serving |
| --- | --- | --- |
| Entry point | `app/ingestion.py` | `app/server.py` |
| When | Run by hand, rarely | Every request |
| Cost | Paid and slow (crawl + embed thousands of chunks) | One model call per question |
| Writes | `data/chunks.json`, Pinecone index | nothing |
| Reads | the web | `data/chunks.json`, Pinecone index |

Ingestion builds the corpus. Serving answers questions from it. Nothing in the
serving path ever writes to the corpus, so you can restart, edit and redeploy
the app freely without touching the index.

Serving has two ways in, `POST /api/chat` and `POST /api/hum`, and both end at
the same `run_llm` agent. The chat path comes first below. The hum path has its
own section, and [humming.md](humming.md) covers it in full.

## Serving: what happens when you ask a question

```mermaid
flowchart TD
    B["Browser<br/>app/web/static/app.js"] -->|"POST /api/chat<br/>{message, history}"| S["FastAPI<br/>app/server.py"]
    S --> R["run_llm()<br/>app/backend/core.py"]
    R --> A["LangChain agent<br/>model picked by the user<br/>(default gpt-5.6-luna)"]
    A -->|"tool call — may repeat"| T["retrieve_context()"]
    A -->|"tool call — may repeat"| V["validate_pattern()"]
    V --> SB["Node sandbox<br/>sandbox/validate.mjs"]
    SB -->|"VALID / INVALID + error"| V
    V --> A
    T --> E["EnsembleRetriever<br/>reciprocal rank fusion"]
    E --> BM["BM25<br/>data/chunks.json"]
    E --> PC["Pinecone<br/>strudel-doc-index"]
    BM --> E
    PC --> E
    E -->|"top chunks"| T
    T -->|"text for the model<br/>+ Documents as artifact"| A
    A -->|"final answer"| R
    R -->|"{answer, context}"| S
    S -->|"{answer_html, answer_md, sources}"| B
```

Step by step:

1. **The browser posts the question plus prior turns.** `history` deliberately
   excludes the current question — the server appends it last. Without history
   the agent cannot resolve follow-ups like *"now add reverb to that"*.
2. **`server.py` hands off to `run_llm`.** The endpoint is a plain `def`, not
   `async def`, so FastAPI runs it in a worker thread — `run_llm` blocks on the
   network and would otherwise stall the event loop for every other request.
3. **The agent decides whether to search.** The system prompt instructs it to
   always call `retrieve_context` before answering anything about Strudel, and
   to search again with different wording if the first pass is unhelpful. So one
   question can produce several retrievals.
4. **Retrieval is hybrid** (see below).
5. **The agent loops** — tool call, observation, maybe another tool call — until
   it produces a plain text answer. That is the last message in the transcript.
   The loop is capped at `AGENT_MAX_STEPS` (25 graph steps, about 12 model
   calls), and each model call at `MODEL_TIMEOUT_SEC` (60 s). LangGraph's own
   default cap is about 10,000 steps, so without this a loop that never
   converges keeps calling the paid model. Hitting the cap raises
   `GraphRecursionError`, which `_explain` turns into "took too many steps".
6. **`run_llm` walks the whole transcript** collecting retrieved documents from
   every `ToolMessage`, and returns `{answer, context, tool_calls}`. The
   per-tool counts only feed the server's request log.
7. **`server.py` renders the markdown to HTML** and de-duplicates the sources.
8. **The browser decorates the HTML**: every fenced code block becomes a
   playable pattern module.

### The agent loop is ReAct, and the sandbox is what it reacts to

The agent has two tools and is told to use them in a loop rather than once
each: search the documentation, write a pattern, run it, read the error,
search for the function it got wrong, fix it, run it again.

That only works because the second tool returns ground truth.
`validate_pattern` evaluates the candidate in Node with the real Strudel
engine and reports either what the pattern does or the exact error. An
undefined function, a mini-notation parse error, a pattern that is silent, a
General MIDI soundfont this app never loads: all of them come back as text the
agent can act on.

The alternative was another rule in the system prompt, and that approach was
visibly running out of road. Every failure mode we found had to be anticipated
and written down, and the model still produced new ones. A tool that runs the
code does not need to anticipate anything.

The runner lives in `app/backend/sandbox.py` (`run_pattern`). `core.py` only
wraps it as the `validate_pattern` tool, whose docstring the model reads.
`sandbox.py` has no heavy imports, so `tests/test_sandbox.py` exercises it
without loading `core`.

These properties of the sandbox are load-bearing and easy to break:

- **It never plays audio.** Patterns are *queried*, which is Strudel's own way
  of asking what events fall between two cycles. That is pure computation, so
  there is no audio device, no scheduler and no real time involved.
- **It runs under Node's permission model.** Measured against this sandbox:
  without `--permission`, evaluated code wrote to `/tmp` and opened sockets
  successfully. With `--permission --allow-fs-read=sandbox/`, filesystem
  writes, network and subprocesses are all denied while ordinary patterns
  still evaluate. The code being run is model output, and a user can steer
  the model, so those flags in `SANDBOX_FLAGS` are a security control, not a
  tidiness preference.
- **It gets a scrubbed environment.** Node's permission model does not gate
  `process.env`, and `load_dotenv()` has already put the API keys into the
  server's environment. Before 2026-12-09 the child inherited it, and
  `s('bd').fast(JSON.parse(process.env.OPENAI_API_KEY))` put the key into an
  error message the agent could repeat. `sandbox_env()` now passes `PATH` and
  nothing else, and a test checks that a canary variable is unreadable.
- **Its memory and output are capped, partly.** `--max-old-space-size=256`
  stops a pattern that fills the JS heap ("used too much memory"), but typed
  arrays are allocated outside that heap. One validation reached 3.3 GB RSS
  that way, so the hard cap has to come from the deployment's container memory
  limit. `validate.mjs` drops stdout/stderr past 64 KB, because the server holds
  all of it in memory. At most `MAX_CONCURRENT` (4) validations run at once.

Sound names are the one thing a query cannot check, because they resolve when
audio plays rather than when the pattern is queried. The sandbox therefore
reports which sounds a pattern asks for and flags `gm_` soundfonts explicitly,
since those are known not to be loaded.

### What a VALID from the sandbox does and does not mean

- **stdout carries only the JSON report.** `@strudel/core` prints a banner on
  import, and patterns may log. `validate.mjs` sends every stdout write to
  stderr until it emits the report. `validate_pattern` parses stdout and ignores
  the exit code, which is always 0. Anything that isn't JSON reaches the agent as
  `The validator crashed: <last stderr line>`. The pattern goes in on stdin,
  never argv, so model output never goes through shell quoting.
- **Importing Strudel needs the `@kabelsalat/web` stub.** `@strudel/core@1.2.6`
  depends on a published `@kabelsalat/web` that no longer exports `SalatRepl`.
  The import throws before any Strudel code runs. Every release tested (0.3.0 to
  0.4.1) fails the same way, and core has no newer release. The stub in
  `sandbox/stubs/kabelsalat-web` exports a `SalatRepl` that throws when
  constructed, and only live audio ever constructs one.
- **REPL names are stubs, not the real functions.** `setcpm`, `setcps`, `setbpm`,
  `samples`, `hush`, `initStrudel`, `all` and `each` live in the browser REPL,
  not in core. `replStubs` defines them as no-ops. `$:` compiles to `.p()`, which
  lives in the module that builds the audio engine, so the sandbox reimplements
  it: it collects each pattern and stacks them at the end. A REPL function
  missing from `replStubs` comes back as "not defined", and the prompt tells the
  agent to believe that. Fix it by adding the stub, not a prompt rule.
- **The browser and the sandbox run different Strudel versions.** The page loads
  `@strudel/web@1.3.0` from unpkg, while the sandbox validates with
  `@strudel/core` 1.2.6. When a function exists in only one version, the
  sandbox's version decides whether it counts as valid.
- **Sound names are barely checked.** The browser loads only dirt-samples and the
  built-in synths (`ensureStrudel` in `app.js`), so `piano` and every `gm_*`
  soundfont fail at playback. The sandbox flags only the `gm_` prefix, so a
  made-up sample name passes validation and plays silence. `DEFAULT_SOUND` and
  `AVAILABLE_SOUNDS` in `melody.py` encode the same rule for the hum path.
- **A missing sandbox is logged once, at startup.** If `node` isn't on PATH or
  `sandbox/node_modules` is missing, `core.py` prints a "Pattern validator
  disabled" warning when it loads, and the tool returns a sentence telling the
  agent to answer unverified. Chat still works; the answer says its pattern is
  unverified. `GET /readyz` reports `"validator": false` in that state.
- **Every call is a cold start.** Each validation spawns Node and re-imports
  Strudel, and a correction loop pays that cost on every attempt.
  `SANDBOX_TIMEOUT_SEC` (20 s) exists to stop infinite loops, not slow patterns.

### Why retrieval is hybrid

`_build_retriever()` in `core.py` merges two retrievers with
`EnsembleRetriever` (reciprocal rank fusion), weighted 50/50, `k=10` each:

- **BM25** is lexical. It matches literal tokens, which is what you need for
  exact function names — a query for `lpf` should surface the `lpf` reference
  entry, and dense embeddings sometimes rank short function names poorly.
- **Pinecone** is semantic. It matches paraphrases — *"how do I make it sound
  muffled"* should reach the low-pass filter docs even though no word overlaps.

If `data/chunks.json` is missing, BM25 cannot be built and the retriever
silently degrades to vector-only, logging a warning. The app still works; it
just gets worse at exact-name lookups.

### The corpus has two very different halves

`retrieve_context` puts a `Source:` URL in front of every chunk, and the system
prompt tells the model to use that field to tell the halves apart:

- **Tutorial prose** from `strudel.cc/workshop`, `/learn`, `/recipes` — crawled
  web pages, split into 4000-character chunks. Good for concepts.
- **API reference entries** — one document per Strudel function, built from the
  JSDoc comment above that function in the Strudel source. Good for exact
  syntax, parameter types and synonyms.

The prompt tells the model to trust the reference entries over its own prior
knowledge, because Strudel is a moving target and the model's training data may
describe an older version or plain TidalCycles.

### How sources survive to the UI

This is the least obvious mechanism in the codebase and worth understanding
before you change the tool.

`retrieve_context` is declared `@tool(response_format="content_and_artifact")`,
so it returns a **2-tuple**:

```python
return serialized, retrieved_docs
#      └ str: what the MODEL sees (goes into the prompt)
#              └ any Python object: the model never sees this
```

LangChain stores the second element on the resulting `ToolMessage.artifact`.
That is how the original `Document` objects — with their metadata — reach the
application intact, instead of being flattened into prompt text that would have
to be re-parsed. `run_llm` then scans the transcript for `ToolMessage`s and
collects those artifacts.

Consequence: the citations in the UI's **Sources** panel are *what was
retrieved*, which is not necessarily *what the model cited* in its prose. Both
are shown, and they are deliberately different things.

### The hum path reuses the chat agent

`POST /api/hum` takes a multipart `audio` upload and ends in the same `run_llm`.
There is no second agent and no second system prompt. The seams:

- **The model never hears the audio.** The browser decodes the recording to
  16 kHz mono WAV (`blobToWav` in `app.js`), because libsndfile (under
  `soundfile`) can't read WebM or AAC. `transcribe()` in `melody.py` tracks pitch
  with pYIN and splits repeated notes at dips in loudness (RMS). Tempo is the
  median gap between note starts, and `beat_track` is used only when there are
  fewer than 3 usable gaps. Notes are quantised to 16ths, and `build_prompt()`
  hands the agent a text summary.
- **`melody.py` is imported inside the handler.** The server boots without
  librosa, and the first hum request pays the import cost.
- **One request returns two patterns.** `pattern` (from `to_pattern`) is the
  literal transcription, and `answer_md` is the agent's version. Both build the
  melody through `melody_expression`, so they can't disagree on the notes or the
  `.slow(n)`. `STEPS_PER_BEAT`, `BEATS_PER_CYCLE` and the cpm conversion all
  assume one 4/4 bar per cycle. Change one and `setcpm` stops matching the note
  lengths.
- **The server edits the model's answer.** The agent drops the `.slow(n)` that a
  multi-bar melody needs often enough to matter, so `repair_answer()` puts it back
  and sets `repaired: true`. It acts only on a code block that contains the exact
  transcribed mini-notation. If the model rewrote the melody, the answer is left
  alone.
- **A failed model call still returns 200.** If `run_llm` raises, the response
  still carries `transcription` and `pattern`, with empty `answer_*` fields and a
  `warning`. Clients have to check `warning`, not the status code.

## Ingestion: building the corpus

```mermaid
flowchart TD
    subgraph prose["Tutorial prose"]
        C["TavilyCrawl<br/>strudel.cc"] --> D["Document per page<br/>+ source URL"]
        D --> SP["RecursiveCharacterTextSplitter<br/>4000 chars / 200 overlap"]
    end
    subgraph ref["API reference"]
        G["Codeberg git-trees API<br/>list packages/**/*.mjs"] --> H["fetch raw files<br/>(3 at a time, retries on 429)"]
        H --> J["parse /** ... */ blocks<br/>one Document per @name"]
    end
    SP --> M["all_chunks"]
    J --> M
    M --> ID["content-addressed ids<br/>sha256(source + text)"]
    ID --> F["data/chunks.json<br/>(feeds BM25)"]
    ID --> P["Pinecone upsert<br/>batches of 500"]
```

Several things deserve explanation:

**Why scrape the Strudel source at all.** Strudel's function reference is not a
crawlable web page — it is a panel inside the REPL, rendered client-side from
data baked into the JS bundle at build time. That data comes from JSDoc comments
in `packages/**/*.mjs`. Re-parsing those comments is the only way to get the
reference into a RAG corpus. `fetch_reference_docs()` degrades to an empty list
on network failure, so a Codeberg outage doesn't abort the whole run — but it
does silently produce a corpus with no API reference in it.

**Why reference entries are not split.** Each documented function is already one
self-contained unit of meaning. Running it through the text splitter would cut
examples away from the description they belong to. Only the crawled prose is
split.

**Content-addressed ids.** `_chunk_id()` hashes `source + page_content`, so
re-running ingestion over unchanged pages upserts the *same* vector rather than
adding a duplicate. See the traps section for the flip side of this.

**A partly failed upsert exits 1.** `add_batch` catches each batch's exception
and reports success as a bool, so `index_documents_async` returns the numbers of
the batches that failed. If there are any, `main` prints them, says the run
finished with errors, and the process exits 1. `chunks.json` is written *before*
the upsert, so a failed run leaves BM25 ahead of Pinecone until you re-run.
Re-running is safe: ids are content hashes, so batches that already succeeded
are upserted onto themselves. This path is verified with a stubbed Pinecone,
not with a real failure.

**Importing `ingestion.py` has side effects too.** Import builds the embeddings
client, the Pinecone store and the Tavily crawl tool. It also sets `SSL_CERT_FILE`
and `REQUESTS_CA_BUNDLE` in `os.environ`, which changes TLS for the whole
process. Don't import it from the server or from tests. Nothing in the code
creates the Pinecone index, so it has to exist before the first run.

## The frontend

No bundler, no framework, no build step: `app/web/index.html` plus one
stylesheet and one script. Three moving parts.

**1. The transport** — one audio engine, so at most one thing plays at a time.
`activeBtn` tracks which control is the current source; `setActive()` resets the
previous one. The lane in the top rail is driven by `repl.scheduler.now()`,
which returns the current **cycle position**, so the sweep is Strudel's real
clock rather than an animation at a guessed tempo.

**2. Pattern modules** — `decoratePatches()` finds every `pre > code` in a
rendered answer and replaces it with a panel carrying Play, Edit and Copy. The
code is highlighted by a small hand-rolled tokenizer (`highlight()`), which also
dims mini-notation operators *inside* strings so sound names stay legible.

**3. The editor** — a transparent `<textarea>` sitting exactly on top of a
highlighted copy of the same text. Editing stays native (caret, selection, undo,
IME) while the text underneath is coloured. `⌘/Ctrl+Enter` re-evaluates the
buffer, which swaps the pattern without stopping the transport — the normal
live-coding gesture. Its width is a single custom property, `--editor-w`, read
by the panel, by the body offset that shifts the conversation and by the
composer, so dragging the grip resizes both columns at once.

Strudel reports failures by dispatching a `strudel.log` CustomEvent on
`document` rather than by rejecting `evaluate()`. The app listens for those and
shows the message in the rail readout; without that, a broken pattern would
light the transport and play nothing.

**The editor overlay needs identical text metrics.** The `<textarea>` and the
highlighted `<pre>` under it must share every property that affects text
layout, or the caret drifts away from the glyphs. One rule sets both:
`.editor__hl, .editor textarea`.

**Playback needs two outside hosts.** `@strudel/web` comes from unpkg, pinned to
1.3.0. If unpkg can't be reached, `audioAvailable` is false and nothing plays.
The first Play then fetches `github:tidalcycles/dirt-samples` inside
`ensureStrudel`'s prebake, so without GitHub the drum banks don't load.

## Data and contracts

**`POST /api/chat`**

```jsonc
// request
{ "message": "what does lpf do?",
  "history": [{ "role": "user"|"assistant", "content": "..." }],
  "model": "gpt-5.6-terra" }   // optional; an id from GET /api/models, default when omitted

// 200
{ "answer_html": "<p>…</p>",   // markdown rendered server-side
  "answer_md":   "…",          // raw markdown, kept for the next turn's history
  "sources":     ["https://…"] // de-duplicated, first-seen order
}

// 4xx / 5xx
// 400  empty message, message over 4,000 characters, or a model id not on the list
// 413  Content-Length over 1 MB (refused before the body is read)
// 429  over STRUDEL_RATE_LIMIT for this client IP; carries Retry-After
// 500  the model call failed; unrecognised errors get a generic sentence unless
//      STRUDEL_DEBUG is set, which also adds "trace"
{ "error": "a sentence saying what to fix" }
```

The server keeps only the last 20 history turns, each cut to 8,000 characters,
and the client sends no more than 20. Both caps exist because everything sent is
billed as prompt tokens.

**`GET /api/models`** returns `{ "default": "gpt-5.6-luna", "models": [{ id, label, note }] }`. The list
is the allowlist in `app/backend/models.py`, which is also what the dropdown shows. `STRUDEL_MODELS`
can narrow it per deployment, and the default falls back to the first listed model if Luna is
excluded.

**`GET /healthz`** always returns `{"status": "ok"}` while the process serves. **`GET /readyz`**
returns 503 `{"ready": false, "reason": "loading" | "failed to load; see the server log"}` until
`backend.core` has loaded, then `{"ready": true, "validator": <sandbox available>}`. Neither one
triggers the heavy import.

Every response carries `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options: DENY` and a
`Permissions-Policy` that allows the microphone only on this origin. There is no CSP yet: Strudel
evaluates code with `eval` and loads samples and fonts from several hosts, so a policy needs its own
testing pass.

The client stores `answer_md` (not the HTML) in its history, so the next turn
sends the model the same text it produced.

**`POST /api/hum`**: multipart, one field `audio` (the browser sends 16 kHz mono WAV) and an
optional `model` field with the same meaning as in chat

```jsonc
// 200
{ "transcription": { /* bpm, cpm, key, cycles, steps_per_cycle, duration_sec, note_count,
                        lowest, highest, confidence, notes[{note, step, length}], mini_notation */ },
  "pattern":     "setcpm(25)\nnote(\"…\").slow(2).sound(\"triangle\")", // literal, no model
  "answer_html": "<p>…</p>",
  "answer_md":   "…",            // the agent's version
  "repaired":    false,          // true when repair_answer re-inserted .slow(n)
  "sources":     ["https://…"] }

// still 200 when the model call fails: answer_html/answer_md are "", sources is [],
// there is no "repaired", and "warning" carries _explain(exc)

// 400 empty upload · 413 over 8 MB · 422 TranscriptionError (message is for the user)
// 422 also for audio longer than MAX_AUDIO_SEC (60 s), read from the header before
//     decoding: 30 minutes of compressed silence is under 100 KB, well inside 8 MB
// 429 over STRUDEL_RATE_LIMIT (shared with /api/chat)
// 500 any other analysis failure, plus "trace" when STRUDEL_DEBUG is set
```

**`data/chunks.json`** — a flat array, one object per chunk:

```jsonc
{ "id": "<sha256 of source + content>",
  "page_content": "…",
  "metadata": { "source": "https://…", "type": "api-reference", "name": "lpf", "tags": [...] } }
```

`metadata.source` is load-bearing: it is what the tool puts in front of each
chunk and what the UI cites. `type`/`name`/`tags` are only present on API
reference entries.

## Invariants and traps

These are the things that will bite you.

**The embedding model must match in two places.** `ingestion.py` and `core.py`
both construct `OpenAIEmbeddings(model="text-embedding-3-small")`. Query vectors
and stored vectors must come from the same model or similarity search returns
noise. Changing it means changing both *and* re-indexing from scratch — and the
Pinecone index has to be recreated with the new dimension (1536 for this model).

**BM25 and Pinecone drift apart across re-runs.** `chunks.json` is *overwritten*
each run, but Pinecone is *upserted* into. When a chunk's text changes it gets a
new id, the new vector is written, and the vector under the old id is left
orphaned in the index forever. Over several runs the vector side accumulates
stale content the lexical side no longer has. If retrieval starts surfacing
documentation that no longer exists on the site, clear the index and re-ingest.

**`chunks.json` must correspond to what is in Pinecone.** They are two views of
one corpus. Copying in a `chunks.json` from elsewhere, or re-ingesting without
committing the new dump, makes the two retrievers disagree.

**Imports depend on how you launch.** `core.py` does `from logger import ...`
and `server.py` does `from backend.core import ...` — both resolve because
`app/` ends up on `sys.path`. `server.py` inserts its own directory explicitly,
so `python app/server.py` and `uvicorn server:app` both work. Move these
files and the imports break.

**`core.py` does real work at import time.** Importing it builds the BM25 index
from `chunks.json` and opens the Pinecone handle. `server.py` therefore imports
it lazily, behind a lock, warmed by a background thread at startup — so the page
loads instantly and a missing API key surfaces as a readable message in the chat
instead of a stack trace at boot.

**`.env` is loaded late, and by `core.py`.** `server.py` never calls
`load_dotenv()`. It reads `STRUDEL_DEBUG`, `STRUDEL_RATE_LIMIT`, `HOST` and `PORT`
at import, and `models.py` reads `STRUDEL_MODELS`, all before the lazy import of
`core.py` loads `.env`. Set them in the shell, because `.env` values for them are
silently ignored. API keys and `LANGSMITH_*` do work from `.env`, since they are
read after it loads.

**`python app/server.py` binds `$HOST`, default `127.0.0.1`.** It takes no flags.
For anything more (workers, `--proxy-headers`), run uvicorn directly (see
[runbook.md](runbook.md)).

**The rate limiter counts per process and per IP.** Each uvicorn worker keeps its
own count, and behind a reverse proxy every request has the proxy's address
unless uvicorn runs with `--proxy-headers --forwarded-allow-ips=<proxy>`.
Without that, every visitor shares one budget.

**A fresh agent is built per request, and that is fine.** `run_llm` calls
`create_agent(...)` on every call. Measured on 2026-10-15 it takes about 1.2 ms
(max 2.7 ms over 20 builds), against roughly 10 s for the model call, so
caching it would save nothing a user could notice. Don't hoist it for speed.

**Answer HTML is rendered with raw HTML disabled.** `MarkdownIt("commonmark",
{"html": False})` escapes any HTML in the model's output. Keep it that way —
the answer text is derived from crawled third-party content.

## Known rough edges

Present in the code as committed, none of them load-bearing:

- `langsmith` looks unused but is not: LangChain picks it up through the `LANGSMITH_*`
  environment variables without an explicit import.

Docs and config that disagree with the code:

- `data/chunks.json` is gitignored. The README says the repo ships with it, and
  extending.md (and the traps above) say to commit it. A fresh clone has no dump,
  so retrieval quietly falls back to vector-only.
