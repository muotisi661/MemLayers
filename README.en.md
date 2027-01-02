# MemLayers

[中文](README.md) | **English**

**A personal AI agent system with layered memory governance — local-model driven, runs offline, open source.**

**v0.5.0** · 334 tests green · MIT

[Project page](https://muotisi661.github.io/MemLayers/) · [Releases](https://github.com/muotisi661/MemLayers/releases) · [Changelog](CHANGELOG.md) · [Evaluation log](docs/eval-log.md)

For most AI assistants, "memory" is just a chat log that keeps growing. MemLayers treats memory as an asset that needs governance:
stored in layers, given an expiry horizon, re-verified once it goes stale, and rewritten in place when facts conflict instead of patched over with addenda.

## Features

| Capability | What it does |
|---|---|
| **Four-layer memory visualization** | Four glass panels for L0 KERNEL / L1 VAULT / L2 INDEX / L3 ARCHIVE, dual L0 quota bars, a freshness decay timeline, dream-merge diffs, and feed classification; a single-page frontend with no build step and no external CDN, so it opens offline |
| **Freshness-aware retrieval and Q&A** | BM25 + vector hybrid retrieval (RRF k=30), freshness decay, single-value conflicts (port / version / date / price / host) and semantic conflict flags, coverage-based refusal; `/ask` answers with citations and falls back to quote mode when no LLM is configured |
| **MCP: read-only by default, writes opt-in** | Built on the official Python SDK over stdio for Claude Code / Cursor: five read-only tools plus three read-only resources by default; the six write tools are registered only when `MEMLAYERS_MCP_WRITE=1` (eleven tools total), and they write to the sandbox copy only |
| **Review before ingest** | Text, web pages and audio/video (yt-dlp + faster-whisper local transcription) land as `pending` review cards first; nothing reaches the sandbox until a human approves it; failed tasks are kept with an error code and a fallback hint |

## Screenshots

> All captured from the real page at `http://127.0.0.1:8000`: desktop viewport 1280 wide, mobile 390; the sandbox was reset to the initial 12 sample entries before each capture. Demo data is synthetic and contains no real personal information.

### Four-layer overview

![Four-layer overview: hero memory totals, four glass panels and dual L0 quota bars](docs/assets/overview.png)

Hero memory totals (entries / characters) above the four L0–L3 glass panels; the L0 card carries the KERNEL 2200 / user 1375 dual quota bars.

### Freshness timeline

![Freshness timeline: drag the slider to move the reference date and watch the four buckets update](docs/assets/timeline.png)

Dragging the date slider (reference date +21 days) recomputes the fresh / aging / stale / missing-verified counts on the fly via `GET /freshness?at=`.

### Feed classification

![Feed classification: the perishable example is classified as L1 and written to the sandbox](docs/assets/feed.png)

Paste the perishable example "the local port is 8080" → "Classify" returns layer L1 with a reason → "Write to sandbox" drops a copy and leaves a receipt.

### Ingest review queue

![Ingest review queue: two pending cards showing candidate points, mode badges, similarity/conflict prechecks and an approve button](docs/assets/review.png)

Two synthetic text-ingest tasks waiting in the `pending` queue: each card shows candidate points, the `mode: extractive` badge with the fallback reason, the suggested layer, precheck similarity paths and conflict notes (flagged only, never blocking), per-stage timings and the task ID. Only "Approve" runs the `/feed` rules into the sandbox; "Discard" just changes the status.

### Dream merge

![Dream merge: diff for port 11434 → 8080 with a note on updating verified](docs/assets/dream-diff.png)

The diff after clicking "Preview merge": the old sentence struck through in red, the new one in green, plus affected files and a note on the `verified` update. The same line-level rewrite applies to version / date / price / IP and host conflicts (`kind` follows the value type).

### Memory Q&A

![Memory Q&A: mode badge, conflict note and a list of cited sources](docs/assets/ask.png)

Ask "is the local port 11434 or 8080?" → the badge at the top shows `mode: extractive` with the fallback reason → the conflict note names the `preferred` entry (the newer `verified`) and the superseded one → the citation list shows path, title chain, layer, freshness and `verified` badges. This capture runs without an LLM and uses the extractive fallback; once `MEMLAYERS_LLM_*` is configured, the same spot reads `mode: llm`.

### Mobile

![Single-column layout at 390px wide](docs/assets/mobile.png)

Single-column layout at a 390px viewport with no horizontal overflow.

![Q&A at 390px, single column with no overflow](docs/assets/ask-mobile.png)

The Q&A area at 390px stays single-column; long paths and conflict-group badges wrap instead of overflowing.

## The four memory layers

| Layer | Role | Characteristics |
|---|---|---|
| L0 KERNEL | Core facts read on every startup | Hard character cap forces triage |
| L1 VAULT | Structured long-term memory | Organized into topic folders, with frontmatter |
| L2 INDEX | Indexes and summaries | Fast lookup, never stores full text |
| L3 ARCHIVE | Archive | Superseded or expired entries sink here; nothing is deleted |

Every memory carries a `verified` date. Freshness is computed at read time and never persisted; for values that expire, the note records how to look the value up rather than the value itself.

## Quick start

Requires Python 3.12+. Clone, install, start the server, then open a second terminal to build the index and ask a question:

```bash
git clone https://github.com/muotisi661/MemLayers.git
cd MemLayers

# Create a virtualenv and install dependencies (versions are pinned in requirements.txt / pyproject.toml)
python -m venv .venv
.venv\Scripts\activate            # Windows; on Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

# Optional: audio/video ingest (yt-dlp + faster-whisper; also needs ffmpeg on PATH or MEMLAYERS_FFMPEG)
# pip install -e ".[media]"

# Optional: connect an OpenAI-compatible local model; without it /ask falls back to quote mode
export MEMLAYERS_LLM_BASE_URL="http://127.0.0.1:8080/v1"
export MEMLAYERS_LLM_MODEL="<model-name>"
# export MEMLAYERS_LLM_API_KEY="<optional-api-key>"

# One command to start (defaults to 127.0.0.1:8000; override with MEMLAYERS_HOST / MEMLAYERS_PORT)
python -m backend.app
```

In a second terminal:

```bash
# Build the retrieval index (full build the first time, then incremental by file hash)
curl -X POST http://127.0.0.1:8000/index/rebuild

# Ask a question (build the index first, otherwise /ask returns 400 telling you to)
curl -X POST http://127.0.0.1:8000/ask \
  -H "Content-Type: application/json" \
  -d '{"q": "本地端口到底是 11434 还是 8080？", "k": 5}'
```

Once it is running, open `http://127.0.0.1:8000` for the visual frontend (single page, no build, no external CDN, works offline); `http://127.0.0.1:8000/docs` serves OpenAPI; `GET /health` is the connectivity probe.

Measured: the bundled `sample-vault/` holds 14 files / 15 chunks, and the first full `POST /index/rebuild` takes about 1.2 s. Without an LLM configured, `/ask` returns `mode: extractive` with 5 citations, plus a conflict note and the `preferred` entry.

> The bundled sample vault and its demo questions are in Chinese, which is why the example queries below stay in Chinese.

> On Windows, passing inline Chinese JSON to `-d` in git-bash can fail with `There was an error parsing the body`. Write the request body to a UTF-8 file and send it with `--data-binary @ask.json` instead.

## Evaluation results

Two evaluations sit side by side: **public eval set v1.1** (32 questions, reproducible) and a **private set from a real note vault** (20 questions; only aggregate numbers are published, the questions and entries stay out of the repo). Full data, per-question definitions and the reasoning behind every threshold are in [`docs/eval-log.md`](docs/eval-log.md).

### Public set v1.1 (32 questions = 12 fact / 8 cross-document / 7 conflict / 5 unanswerable, reference date 2027-01-01)

Command: `python eval/run_eval.py --date 2027-01-01 --calibrate --json eval/results/m9-semantic-profile.json`
Config snapshot: RRF k=30 / freshness decay fresh 1.0 · aging 0.9 · stale 0.85 · missing 1.0 / coverage_min 0.65 / hybrid score threshold 0.048 / keyword 0.027 / vector distance 0.558 / bge-small-zh-v1.5 512-dim / 14 files, 15 chunks.

| Mode | Recall@5 | Full hit rate | Citation accuracy | Conflict accuracy | Unanswerable refusal rate | p50 latency (ms) |
|---|---|---|---|---|---|---|
| keyword (BM25 only) | 0.9259 | 0.8889 | 0.8889 | 1.0 | 1.0 | 4.56 |
| hybrid | **0.9444** | **0.9259** | **0.9259** | 1.0 | 1.0 | 9.79 |
| vector | **0.9444** | **0.9259** | **0.9259** | 1.0 | 1.0 | 9.52 |

None of the 27 answerable questions was wrongly refused; the questions that did not score a full hit missed on ranking (keyword F12/X13/X19, hybrid/vector F12/X19), which is outside the QA layer. Re-running the old 30-question subset under the same definitions showed no regression (Recall@5 / full hit rate / citation accuracy: keyword 0.92 / 0.88 / 0.88, hybrid 0.94 / 0.92 / 0.92, vector 0.94 / 0.92 / 0.92; refusal 1.0, conflict 1.0).

### Private set from a real vault (20 questions = 8 fact / 5 cross-document / 3 conflict / 4 unanswerable, aggregates only)

Sample pool of 50 documents (the vault held 57 Markdown files; dropping README/meta and credential-shaped matches left 50), read-only snapshot, 927 chunks / 53 files, same configuration as the public set, reference date 2027-01-01.

| Mode | Recall@5 | Full hit rate | Citation accuracy | Conflict accuracy | Unanswerable refusal rate | p50 latency (ms) |
|---|---|---|---|---|---|---|
| keyword (BM25 only) | 0.9062 | 0.8125 | 0.5625 | 1.0 | 0.75 | 18.27 |
| hybrid | 0.875 | 0.75 | 0.625 | 1.0 | 1.0 | 24.21 |
| vector | 0.7812 | 0.6875 | 0.3125 | 1.0 | 0.75 | 23.67 |

In plain terms:

- **keyword has the best Recall@5 (0.9062) but refuses only 0.75 of the unanswerable questions** (one refused short: its `library_coverage=0.7778` sits above 0.65 and the score stayed under the threshold); vector is 0.75 as well. Raising the coverage threshold would wrongly refuse public answerable question X13 (0.7143), and tightening the vector distance would wrongly refuse public question F04 (0.558), so the thresholds were not bent to make the numbers look better — both distributions are recorded in the eval log.
- **Conflict accuracy of 1.0 across all three modes** rests on appending the other side of a conflict to the end of the result list with `conflict_supplement=true` (`score=0`, excluded from Recall@5 and citation accuracy, not counted against top-k) when only one side is hit — it is not counted as ranked.
- **Semantic profiles are precomputed into the index**: each entry's semantic profile (topic words / named keys / positive and negative clauses) is persisted in the `semantic_profiles` table during incremental indexing, so queries compare against the table instead of scanning entry text; private-set p50 falls to 18.27 / 24.21 / 23.67 ms (keyword / hybrid / vector, versus 12.09 / 27.1 / 22.5 ms before semantic conflict detection and 50.24 / 63.79 / 65.23 ms after it without this optimization), and the public sample vault sits at 4.56 / 9.79 / 9.52 ms. Old indexes without the profile table fall back to computing on the fly without error, and the next incremental rebuild backfills the profiles.
- Keyword and vector citation accuracy on the private set (0.5625 / 0.3125) is clearly below the public set: real vaults have deeper title chains and far more variance in document length. This is a known weak spot.

## REST API

When `MEMLAYERS_TOKEN` is set, every route below except `/health` requires `Authorization: Bearer <token>` (see Security).

| Endpoint | Purpose |
|---|---|
| `GET /health` | Connectivity probe (no auth) |
| `GET /layers` | Four-layer overview (L0 breaks out KERNEL/user sub-quotas and combined usage) |
| `GET /memories?layer=L1` | Entry list (id/title/tags/verified/freshness) |
| `GET /memories/{id}` | Entry detail (content/path/warnings) |
| `GET /freshness?at=YYYY-MM-DD` | Freshness computed on the fly for a given date |
| `POST /ingest` | Create an ingest task (one of `url` / `text` / `media_file`; text/web returns `pending` synchronously; audio/video runs on a background thread and immediately returns `running` + `current_stage`; nothing is written by default) |
| `GET /ingest?status=pending` | Task list (`running`/`pending`/`approved`/`discarded`/`failed`; `running` carries `current_stage`/`elapsed_ms`) |
| `GET /ingest/{id}` | Task detail / progress poll (`running`: `current_stage`/`stages`/`elapsed_ms`; done: `draft` + `precheck`; failed: `error` with fallback hint) |
| `POST /ingest/{id}/approve` | Approve: runs `run_feed` into the sandbox under the write lock, then auto-syncs the affected file into the search index, and returns a receipt |
| `POST /ingest/{id}/discard` | Discard a pending task (nothing is written to memory) |
| `POST /feed` | Feed classification (rule engine v1; writes to the sandbox only with `apply=true`, then auto-syncs the search index and returns `index_sync`) |
| `POST /dream/preview` | Merge preview (conflict-rewrite diff, nothing written) |
| `POST /dream/apply` | Apply a merge to the sandbox copy (optionally with an `expected` fingerprint to guard against drift; auto-syncs the search index after rewriting) |
| `GET /sandbox` | Sandbox status |
| `POST /sandbox/reset` | Clear the sandbox and re-copy it from the source |
| `POST /index/rebuild` | Incremental index rebuild (recomputes only changed files by hash; returns chunk count, duration, model name, dimension, skipped count; clears the dirty marker on success) |
| `GET /search?q=&k=&mode=` | Three retrieval modes (`hybrid`/`vector`/`keyword`; RRF k=30, stale 0.85, conflict flags, `low_confidence`; auto-refreshes the index first if it is dirty) |
| `POST /ask` | QA backend (uses hybrid retrieval internally; returns `answer`/`citations`/`conflict`/`low_confidence`/`mode`; falls back to extractive mode when the LLM is unset or fails; auto-refreshes the index first if it is dirty) |

### Post-write incremental index sync (optimization stage 4+5)

After any write path (`POST /feed`, `POST /dream/apply`, `POST /ingest/{id}/approve`, MCP `feed_memory` / `dream_apply`, CLI `approve`) completes, the affected files are incrementally re-indexed: only those entries' chunks, vectors and semantic profiles (`semantic_profiles`) are recomputed while everything else is left untouched, so new content is searchable without calling `POST /index/rebuild` again. Responses gain an `index_sync` field: `status=updated` carries the incremental result (`rebuilt_files`/`rebuilt_chunks`/`changed_paths` …); when no index exists yet it is `status=skipped` (no full build is triggered as a side effect — call `POST /index/rebuild` once). If the incremental update fails, **the write is not rolled back**: `status=dirty` plus an explicit `error`, a matching `warnings` entry, and the affected paths are recorded in an `<index>.dirty` marker next to the index file. Every subsequent `/search` / `/ask` (including MCP `search_memories` / `ask_memory`) auto-refreshes the marked paths before querying and clears the marker on success; if the refresh still fails the query returns an explicit error and keeps the marker until the cause is fixed or a manual `POST /index/rebuild` succeeds.

### Retrieval and QA definitions

- **Fusion and freshness decay**: RRF fusion with `k=30`; freshness multipliers fresh `1.0` / aging `0.9` / stale `0.85` / missing `1.0`, with entries lacking `verified` flagged.
- **Conflict flags**: single-value conflicts (port / version / date / price / host) and semantic conflicts (same topic, same key, opposite polarity, `conflict_kind=semantic`). When one side of a conflict is hit and the other is outside top-k, the other is appended with `conflict_supplement=true` (`score=0`, does not take a top-k slot, excluded from Recall@5); both sides get `conflict_group` and `preferred` (the newer `verified` wins; on equal `verified`, the side that declares the old value retired or changed).
- **`low_confidence` — two checks (OR)**: (1) top-1 score/distance thresholds (hybrid top-1 < `0.048`, keyword top-1 < `0.027`, vector top-1 distance > `0.558`); (2) query coverage (content character coverage below `0.65` against both the returned top-k text and the whole corpus, catching questions where the entity is found but the asked attribute is not in the vault). Responses echo `query_coverage` / `library_coverage` / `uncovered_chars` and `low_confidence_thresholds`.
- **`POST /ask`**: request `{"q": "question", "k": 5}` (`k` in 1–20, default 5). The response carries `answer`, `citations[]` (numbers map to the `[n]` markers in the answer, each with `path`/`title_chain`/`layer`/`verified`/`freshness`/`stale`/`snippet`/conflict fields), `conflict`, `low_confidence`, `mode` (`llm` / `extractive`), and `refused`/`degraded`/`degrade_reason`/`degrade_detail`. The LLM call is OpenAI-compatible `/v1/chat/completions`; when unconfigured, timed out, non-200 or empty it degrades to extractive mode, and the endpoint neither errors out nor echoes the key. On `low_confidence` it deterministically refuses ("I don't know") and shows the closest sources without calling the LLM; `stale` sources are marked as possibly out of date.

```bash
# Three-mode retrieval
curl -X POST http://127.0.0.1:8000/index/rebuild
curl "http://127.0.0.1:8000/search?q=端口&k=5&mode=hybrid"

# Question answering
curl -X POST http://127.0.0.1:8000/ask -H "Content-Type: application/json" \
  -d '{"q": "本地端口到底是 11434 还是 8080？", "k": 5}'
```

The index lives at `.sandbox/index.sqlite` by default (gitignored); changing the embedding model requires a rebuild. fastembed uses `BAAI/bge-small-zh-v1.5` (ONNX on CPU, 512-dim, downloads on first run, no PyTorch); `sqlite-vec` is pinned to `0.1.9`.

## MCP access (stdio; read-only by default, write tools off unless enabled)

MemLayers ships an MCP server (official Python SDK `mcp==2.4.1`, stdio transport) so Claude Code, Cursor and other MCP clients can work with the layered memory vault directly. **Read-only by default**: without the switch it registers five read-only tools and three read-only resources; the write tools are registered only when `MEMLAYERS_MCP_WRITE=1` is set explicitly; the switch does not affect resource registration.

Start command (the same command the client launches; no HTTP server needs to be running first):

```bash
python -m backend.mcp_server
```

Configuration reuses the existing environment variables — there is no separate config file: `MEMLAYERS_VAULT` (default `sample-vault/`), `MEMLAYERS_SANDBOX_DIR`, `MEMLAYERS_INDEX_PATH`, `MEMLAYERS_LLM_*` (see "Environment variables"). Reads and writes both go to the sandbox copy; the source vault stays read-only. The index (`.sandbox/index.sqlite` by default) is built by starting `python -m backend.app` and calling `POST /index/rebuild` once; without it, search and ask return an explicit index-not-built error.

### Read-only tools (registered by default, five)

| Tool | Parameters | Return semantics |
|---|---|---|
| `search_memories` | `query` (str, required); `k` (int, default 5); `mode` (`hybrid`/`vector`/`keyword`, default `hybrid`) | Searches the layered vault and returns chunks: `path`/`title_chain`/`snippet`/`layer`/`verified`/`freshness`, conflict fields `conflict_group`/`preferred`/`conflict_with`, plus `low_confidence`. Same fields as `GET /search` |
| `ask_memory` | `question` (str, required); `k` (int, default 5) | Cited Q&A: `answer`/`citations`/`conflict`/`low_confidence`/`mode`/`degraded`. Same fields as `POST /ask` |
| `list_layers` | none | Four-layer overview: entry count and character usage per layer, with L0 split into `KERNEL.md` / `user.md` sub-quotas and usage. Same as `GET /layers` |
| `get_memory` | `id` (str, required; path relative to the vault, e.g. `memory/facts/local-model-port.md`) | Single entry detail: `id`/`title`/`tags`/`verified`/`freshness`/`content`/`path`/`warnings`, `freshness` computed for today; explicit error if missing. Same as `GET /memories/{id}` |
| `freshness_report` | none | Freshness report: `verified`/`age_days`/`freshness` per entry plus summary counts, computed for today. Same as `GET /freshness` |

### Read-only resources (registered by default, three)

`resources/list` returns two static resources and `resources/templates/list` returns one template; payloads are JSON and field-for-field identical to the matching read-only tools. They are registered whether the write switch is on or off, are read-only, and never modify the vault:

| Resource URI | Template | Content and semantics |
|---|---|---|
| `memlayers://layers` | static | Four-layer overview: entry count and character usage per layer, with L0 split into `KERNEL.md` / `user.md` sub-quotas and usage. Same as the `list_layers` tool and `GET /layers` |
| `memlayers://freshness` | static | Freshness report computed for **today**: `verified`/`age_days`/`freshness` per entry plus summary counts; freshness state is never persisted. Same as the `freshness_report` tool and `GET /freshness` |
| `memlayers://memory/{+id}` | template | Read one entry by id (path relative to the vault; slashes may be written directly, e.g. `memlayers://memory/memory/facts/local-model-port.md`, and `%2F` encoding is also accepted): `id`/`title`/`tags`/`verified`/`freshness`/`content`/`path`/`warnings`, `freshness` computed for today; explicit error if missing. Same as the `get_memory` tool and `GET /memories/{id}` |

### Write tools (off by default; `MEMLAYERS_MCP_WRITE=1` brings the total to eleven tools)

When unset or anything other than `1` (`0`, `true` etc. all count as off), `tools/list` still returns only the five read-only tools. Only `MEMLAYERS_MCP_WRITE=1` registers six more, **eleven in total = five read-only + six write**:

```json
"env": { "MEMLAYERS_MCP_WRITE": "1" }
```

| Tool | Parameters | Return semantics and rules |
|---|---|---|
| `feed_memory` | `text` (str, required); `title` (str, optional); `apply` (bool, default `true`) | Feed one memory; a thin wrapper over `run_feed`, field-for-field identical to `POST /feed`. The rule engine stops at the first match (perishable value → L1 facts; constraint/preference imperative → L0 candidate; process/steps → L1 procedures; long text >800 chars or link with source → L2 references; anything else that is a one-line fact → L1 facts; unrecognized → inbox). Writes the sandbox copy only; `apply=false` classifies without writing; when L0 is full it returns eviction suggestions but neither evicts nor writes |
| `dream_preview` | `ids` (list[str], optional; omitted = auto-detect, explicit = exactly two entry ids) | Read-only dream-merge preview (no writes, no changes): returns `conflict`/`mode`/`conflicts`/`rewrites`/`affected_files`/`files(diff)`/`warnings`/`fingerprint`, with `applied` always `false`; same as `POST /dream/preview` |
| `dream_apply` | `expected` (str, optional but **you should pass it**: the `fingerprint` from `dream_preview`); `ids` (list[str], optional; keep consistent with the preview) | Applies a dream merge (same lock, same re-check, field-for-field identical to `POST /dream/apply`): re-runs conflict detection inside the write lock and compares `expected`; on a fingerprint mismatch (conflict appeared/disappeared after preview, target file edited) it refuses and **changes nothing** (the REST `409`), and you must preview again before applying. On a match it rewrites the target entry (old sentence rewritten in place + `verified` updated) and writes the **sandbox copy only**. Omitting `expected` applies against the current state (legacy path, not recommended) |
| `ingest_url` | `url` (str, required, `http/https`) | Creates an ingest task (thin wrapper over `POST /ingest`, **nothing written to the vault**): web pages run fetch/refine (LLM or extractive fallback)/precheck (similarity/conflict flagged only) synchronously → `status=pending`; audio/video links run asynchronously and **immediately return the task id, `status=running` and a `poll` hint** (`status_url`/`interval_ms`/`hint`); poll `GET /ingest/{id}` for progress until `pending` or `failed`. Tasks and candidates live under `.sandbox/ingest/`. Fetch failures return a Chinese error with `stage`/`code`/`hint`. **Creates tasks only; no approve/discard** |
| `list_pending` | none | Summary list of tasks awaiting review, same fields as `GET /ingest?status=pending` (`id`/`status`/`title`/`mode`/`suggested_layer`/`similar_count`/`conflict_count`/`duration_ms` …). Read-only; **no approve/discard** |
| `rebuild_index` | none | Manual incremental index rebuild/refresh (thin wrapper over `POST /index/rebuild`, same fields as REST): recomputes chunks, vectors and semantic profiles only for changed/new files by sha256, or does a full rebuild when the index is missing or the model/dimension changed; touches only the index file, never rewrites notes, and clears the dirty marker on success. Writes already sync automatically; use this when sandbox notes were edited externally, or as the fallback when a write receipt reports `index_sync.status=dirty` and the pre-search auto-refresh still fails |

Recommended flow (reconcile the fingerprint so you never blind-write after the state has moved):

1. `dream_preview` (`ids` optional) → inspect the returned `conflicts` / `files` diff / `affected_files`, keep the `fingerprint`;
2. pass that `fingerprint` through unchanged to `dream_apply(expected=..., ids=...)`;
3. if it reports "state changed since preview", the vault was modified in between and **no file was rewritten**; run `dream_preview` again, confirm, then apply. After a successful apply, a fresh `dream_preview` should return `conflict=false`.

### Definitions (passed through verbatim, never reprocessed)

- **`preferred` settles a conflict**: when both sides of a conflict are hit, both are kept; `conflict_group` marks the pair and `preferred` points to the entry with the newer `verified`, the rest are superseded entries; `ask_memory` states that relationship in the answer and citations.
- **`low_confidence` means refuse**: when true, the vault lacks evidence; `ask_memory` deterministically answers "I don't know" and offers the closest sources — **never invent or fill in**; the same applies when `search_memories` returns `low_confidence` hits, which are leads only.
- With no index, search and ask return an explicit error (not an empty result); build the index before calling `search_memories` / `ask_memory`.

### Risks and boundaries

- **Write tools are an explicit opt-in**: five read-only tools by default, so there is no accidental write. Once enabled, the client can feed and merge on its own (sandbox copy only; the source vault is always read-only), and there is no `/sandbox/reset` tool — deleting or rewriting the whole vault still takes a human using REST. `feed_memory` / `dream_apply` auto-sync the search index after a successful write (returning `index_sync`; a failure never rolls back the write and instead marks the index dirty for pre-search auto-refresh), and the tool descriptions say so; `rebuild_index` only touches the index and is a manual fallback.
- **Approval never moves into MCP**: `ingest_url` only creates tasks (media links async, returning the task id and a `poll` hint) and `list_pending` only reads pending summaries (never `running`); neither **exposes approve/discard**. Whether something enters memory must be confirmed by a human in the web panel, via REST `POST /ingest/{id}/approve`, or in the CLI (stated in both the tool descriptions and the server instructions).
- **One lock for every write path**: `feed_memory`, `dream_apply`, `ingest_url`, REST and the CLI share the in-process re-entrant lock plus the cross-process file lock on the sandbox directory in `backend/write_lock.py` (default `.sandbox/.memlayers-write.lock`, Windows `msvcrt.locking` / POSIX `fcntl.flock`). Waiting longer than `MEMLAYERS_LOCK_TIMEOUT` (default 10 s) returns an explicit error (REST 503 / MCP ToolError / CLI exit code 1) instead of hanging.

### Real-client acceptance (Antigravity, 2027-01-01)

On the maintainer's machine, Antigravity was configured over stdio with `memlayers` mounted (default `sample-vault/`, index built) and asked three questions; all three matched the spec:

| Question | Observed result |
|---|---|
| Conflict: "is the local port 11434 or 8080?" | The answer follows the `preferred` entry, gives **8080**, and names the superseded old entry |
| Unanswerable (a field not in the sample vault) | `low_confidence=true`, answers plainly "I don't know", no invention |
| `freshness_report` | Distribution fresh 7 / aging 2 / stale 2 / missing 1 (12 sample entries, computed for today) |

> Acceptance covered the synthetic `sample-vault/` only; the conflict / freshness / refusal semantics returned by the tools match REST `/search`, `/ask` and `/freshness` exactly.

### Claude Code configuration

`.mcp.json` at the project root (paths and user names are placeholders; replace as needed):

```json
{
  "mcpServers": {
    "memlayers": {
      "command": "<absolute path to the venv python, e.g. /path/to/MemLayers/.venv/bin/python>",
      "args": ["-m", "backend.mcp_server"],
      "cwd": "<path to the MemLayers repo, e.g. /path/to/MemLayers>",
      "env": {}
    }
  }
}
```

Leaving `env` empty uses the bundled `sample-vault/`. **Pointing at a real vault requires explicit configuration** (`sample-vault/` is only a demo sample):

```json
"env": { "MEMLAYERS_VAULT": "<absolute path to your real vault>" }
```

> Note: by default MCP exposes only read-only tools (`MEMLAYERS_MCP_WRITE=1` adds the six write tools, and they write the sandbox copy only). Before pointing at a real vault, make sure no other process writes to that directory; pointing `MEMLAYERS_INDEX_PATH` at a separate index file keeps it apart from the demo index. With write tools enabled, point `MEMLAYERS_SANDBOX_DIR` at the sandbox copy of the real vault — the source vault is never rewritten.

### Cursor configuration

`~/.cursor/mcp.json` (global) or `.cursor/mcp.json` in the project (project only); same structure as Claude Code:

```json
{
  "mcpServers": {
    "memlayers": {
      "command": "<absolute path to the venv python>",
      "args": ["-m", "backend.mcp_server"],
      "cwd": "<path to the MemLayers repo>",
      "env": {
        "MEMLAYERS_VAULT": "<absolute path to your real vault; leave empty to use the bundled sample-vault>"
      }
    }
  }
}
```

### stdio notes

- The client launches the subprocess directly over stdio: protocol messages go to stdout only, all logs go to stderr (no banner, no `print`). Do not run it interactively in a terminal.
- Dependencies are pinned in `requirements.txt` / `pyproject.toml` (`mcp==2.4.1`); run `pip install -r requirements.txt` before configuring the client.
- Environment variables are not inherited from the client's shell: put `MEMLAYERS_*` in the config's `env` block and use absolute paths (`cwd` depends on the client).
- If `MEMLAYERS_LLM_*` is configured, `ask_memory` uses LLM generation; when unset or the call fails it falls back to extractive mode (`mode=extractive`), consistent with REST.

## Ingest pipeline (review before entry)

Ingest sits upstream of feed: create a task → `pending` review → a human `approve` writes to the sandbox (`discard` only changes the status). REST, CLI and MCP share one definition, and **the right to approve always stays with a human**.

```bash
# 1) Text ingest (extractive fallback mode=extractive without an LLM; pending by default, nothing written)
curl -X POST http://127.0.0.1:8000/ingest -H "Content-Type: application/json" \
  -d '{"text": "本地模型服务端口改为 9999，客户端需要同步更新连接地址。"}'

# 2) Web page ingest (stdlib fetch + body extraction; 2 MB / 20k character cap)
curl -X POST http://127.0.0.1:8000/ingest -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/article", "title": "optional title"}'

# 3) Inspect the review queue and a task
curl "http://127.0.0.1:8000/ingest?status=pending"
curl http://127.0.0.1:8000/ingest/<task-id>

# 4) Approve into the sandbox (or discard)
curl -X POST http://127.0.0.1:8000/ingest/<task-id>/approve
curl -X POST http://127.0.0.1:8000/ingest/<task-id>/discard
```

Definitions:

- **Task fields**: `id`/`status` (`running` (background) → `pending` (review) / `failed`; `pending` → `approved`/`discarded`)/`execution` (text/web `sync`, audio/video `async`)/`current_stage`/`worker_pid` (while running)/`source`/`draft`/`precheck`/`approval`/`discard`; the task JSON lives in `.sandbox/ingest/`, never in `sample-vault/`.
- **Async ingest (audio/video)**: `POST /ingest` only validates input and immediately returns `status=running`, `current_stage` (first stage `download`) and `worker_pid`; download → audio extract → transcribe → refine → precheck run on a background thread (stdlib `threading`, no external queue dependency), each stage start/finish is written to the task JSON live (`stages[]` uses a `running` placeholder → `done`/`failed`, `current_stage` follows), `GET /ingest/{id}` polls `stages` and live `elapsed_ms`, and the task becomes `pending` or `failed` when done. A `running` task whose process restarted or worker thread disappeared is never faked as alive: `recover_stale_tasks()` at startup and the read paths mark it `failed` (`error.code=interrupted`, `stage` = last stage, its `running` stage becomes `failed`). Text/web keep synchronous execution (`execution=sync`) as before.
- **Refinement**: the LLM path reuses `MEMLAYERS_LLM_*` and produces a candidate `title`/`points`/`source`/`suggested_layer`/`content`; when unconfigured, on call failure, or when it returns invalid JSON, it degrades to extractive mode (title + first paragraph + source link). `mode` says `llm` or `extractive`, and error details never echo the key. `suggested_layer` is only a hint — approve still lets the `/feed` rule engine decide where it lands.
- **Precheck**: the candidate is compared against the existing vault via hybrid retrieval (the index is refreshed incrementally): `similar` gives existing similar entry paths + scores (threshold `0.048`, same source as the `low_confidence` hybrid threshold), and `conflicts` marks candidates with the same topic and a different value (port / version / date / price / host, reusing the dream detection rules, `topic` is the value type). **Flagged only, never blocking**; if the index or model is unavailable the precheck degrades with a stated reason and does not stop task creation.
- **Fetching**: `http/https` pages only, 2 MB / 20k character cap. Failures (bad scheme, HTTP error, network, size, non-HTML/audio-video/binary, no extractable body) return an explicit Chinese error with a fallback suggestion — audio/video points at the media pipeline, anything else suggests `text` mode — never silent.
- **Security**: `/ingest*` is covered by the optional Bearer auth; approve and discard hold the global write lock; a failed write (e.g. L0 full) returns `409` and the task stays `pending`; `failed` tasks reject approve/discard with 409.

### Audio/video (yt-dlp download + local ASR transcription + three-tier fallback)

Optional dependencies (not part of the core install; without them the media pipeline reports the missing dependency explicitly while text/web ingest keeps working):

```bash
pip install -e ".[media]"          # equivalent to pip install -r requirements-media.txt
# also needs ffmpeg on the system PATH (or point MEMLAYERS_FFMPEG at it)
# pinned versions: yt-dlp==2026.12.12, faster-whisper==1.2.1, av==16.1.0
```

- **Download**: yt-dlp with default options only — **no cookies, no auto-login, no anti-bot evasion**.
- **Audio extraction**: ffmpeg converts to 16 kHz mono PCM WAV.
- **ASR**: faster-whisper `1.2.1` runs locally (`av` pinned to `16.1.0`: faster-whisper 1.2.1 calls `av.open(metadata_errors=...)`, which PyAV 19 removed, so an unpinned install fails with `TypeError`). Default model `large-v3` (official HF `Systran/faster-whisper-large-v3`, revision pinned by default, overridable via `MEMLAYERS_ASR_REVISION`); default device `cpu` + `int8` (large-v3 does not fit in 6 GB of VRAM; override with `MEMLAYERS_ASR_DEVICE=cuda` + `MEMLAYERS_ASR_COMPUTE_TYPE=int8_float16`, and the actual settings are recorded in the task). Transcription is timestamped: `transcript.txt` has one `[mm:ss.s -> mm:ss.s] text` line per segment, `transcript.json` keeps all segments.
- **Pipeline wiring**: `POST /ingest {"url": "..."}` takes the media path when the URL ends in `.mp4/.m4a/.mp3/…` or is a video site (douyin/youtube/bilibili/…), or when a page responds with `audio/*`/`video/*`; the transcript goes through the existing refine step (LLM / extractive fallback) → precheck (similarity/conflict flagged only) → `pending` review. **Nothing is written by default**; only `approve` writes the sandbox.
- **Status and timing (true async, no pretend realtime)**: media tasks use `execution=async`; `POST /ingest` returns `status=running` immediately. `stages[]` records `name/status/duration_ms/detail` live (`download`/`audio_extract`/`transcribe`/`refine`/`precheck`, `running` placeholder → `done`/`failed`; `download` is `skipped` for a local file), `GET /ingest/{id}` polls `current_stage` and live `elapsed_ms`, and the task turns `pending`/`failed` on completion; the top-level `duration_ms` is the total. `media.asr` records the actual settings and speed (`model`/`model_revision`/`device`/`compute_type`/`language`/`segment_count`/`chars`/`transcribe_s`/`audio_duration_s`/`speed_x_realtime`). Text/web stay `execution=sync`.
- **Three fallback tiers**:
  1. Automatic fetch fails (anti-bot, login wall, dead link, unsupported): web pages return `422`/`502` synchronously with a Chinese error; media tasks first return `running`, then polling `GET /ingest/{id}` yields `status=failed` + an `error` object: `stage`, `code` (`cookies_required`/`unsupported_url`/`not_found`/`blocked`/`timeout`/`missing_dependency` …), `message` (Chinese reason), `hint` (paste the transcript in `text` mode, or drop the file into `.sandbox/ingest/inbox/` and feed it with `media_file`), with `stages` keeping the failed stage;
  2. Manual feed: `POST /ingest {"text": "..."}`, or `POST /ingest {"media_file": "filename"}` (bare filename inside the inbox only, audio/video extensions only, path traversal rejected; skips download and goes straight to audio extraction and transcription);
  3. Failures are kept: a failed media pipeline writes a `status=failed` task (`error.stage/code/message/hint` plus timings of stages already run), visible via `GET /ingest?status=failed` — **never silently dropped**.
- **Sandbox and safety**: media files, the 16k WAV and `transcript.txt/json` go only to `.sandbox/ingest/media/<task_id>/`, never into the source vault; error details are sanitized (URL query strings/signatures and keys are never echoed).

Measured (2027-01-01, synchronous version, Windows + RTX 4050 Laptop 6GB + 16-thread CPU; media tasks are now async, so failures/progress are polled via `GET /ingest/{id}`; acceptance material was a Douyin tech video supplied by the maintainer, 235.0 s long):

- Feeding the link straight to yt-dlp: Douyin demands fresh cookies (`Fresh cookies (not necessarily logged in) are needed`) → `422` + `cookies_required` + a failed task, with `hint` pointing at `text`/`media_file`;
- Running the supplied audio through the whole chain: yt-dlp download 0.9 s → ffmpeg audio extraction 0.3 s → faster-whisper `large-v3` on CPU `int8` transcribed 227.7 s for 235.0 s of audio ≈ **1.03× realtime** (137 segments, 1363 characters) → refine 13.7 s (the local LLM returned non-JSON, so it fell back to extractive mode per the existing rule) → precheck 0.5 s (4 similar / 2 conflicts, flagged only): the task sat at `pending` in the review queue, nothing written.

### Review entry points: frontend / CLI / MCP

Below "Feed classification" the frontend has an "Ingest review" glass panel: each pending card shows title, candidate points, source, mode badge (`llm` / `extractive` with `degrade_reason`), suggested layer, similarity and conflict notes, and per-stage timings; `running` tasks show a blue progress card (current stage + elapsed time + stage progress) and the panel polls `GET /ingest/{id}` every 1.5 s, then auto-refreshes into pending/failed cards with a notice when all finish; "Approve" calls `POST /ingest/{id}/approve`, "Discard" calls `POST /ingest/{id}/discard`. `failed` tasks are not hidden — a red card shows the error code, failed stage, reason and fallback hint. At 390px the cards stay single-column without overflow.

CLI (`python -m backend.ingest_cli`, calls backend logic directly without HTTP, exit code 0/1):

```bash
python -m backend.ingest_cli list                      # review queue (pending by default)
python -m backend.ingest_cli list --status failed      # approved/discarded/failed/all
python -m backend.ingest_cli show <task_id>            # points/source/precheck/stage timings/failure reason/receipt
python -m backend.ingest_cli approve <task_id>         # approve into the sandbox copy
python -m backend.ingest_cli discard <task_id>         # discard (status change only)
python -m backend.ingest_cli list --status running         # supports running too (shows current stage and elapsed)
python -m backend.ingest_cli add "<url or text>" [--title TITLE] [--wait]   # media tasks are async; --wait blocks until done
```

MCP registers `ingest_url` / `list_pending` only when the write switch is on, and **never exposes approve/discard** (see "MCP access").

## Dream merge

`POST /dream/preview` previews a merge: pass two conflicting entry ids (`{"ids": ["kernel/KERNEL.md", "memory/facts/local-model-port.md"]}`), or omit `ids` to auto-detect a conflicting pair in the sample vault. It returns an old-sentence → new-sentence rewrite diff, affected files and a `fingerprint`, and **writes nothing**. The rewrite rule is to rewrite the sentence in place rather than leave a patch (the old value is replaced in the whole sentence), and the target entry's `verified` is set to the newer of the two dates.

Conflict detection covers comparable single-value pairs of the same topic and type: ports, versions (`版本 v1.2.0` / `1.2.0`), dates (`截止日期：2027-01-31` / `2027年2月1日`), prices/amounts (`¥199/月` / `2500 元/年`), IPs and hostnames (IPv4 literals, `主机 api.example.com`). A conflict requires at least 2 shared topic words and different normalized values; synonyms (`¥199/月` = `199 元/月`) are not reported, and bare dates, decimals, capacity numbers or multiple values of the same type in prose are left alone (better to miss than to raise a false positive). A read-only semantic conflict detector (same topic, same named key, opposite polarity) is also available; `conflicts[].kind` / `rewrites[].kind` are `port`/`version`/`date`/`price`/`host`, or `semantic`.

`POST /dream/apply` applies the previewed rewrite to the sandbox copy and returns a receipt (`changed_files`, `after_snippet`); `POST /sandbox/reset` restores the sample originals in one call. **Conflicts are re-checked before apply**: the body may carry `expected` (the `fingerprint` from preview), and apply re-runs conflict detection under the write lock and compares the fingerprint; if the state moved after the preview (a conflict disappeared or appeared, the target file changed) it returns `409` with the current conflict state and rewrites nothing — preview again, then apply. Omitting `expected` applies against the current state (legacy calls).

```bash
# 1) Preview (auto-detect a conflicting pair): inspect the diff, change nothing
curl -X POST http://127.0.0.1:8000/dream/preview -H "Content-Type: application/json" -d "{}"

# 2) Apply (sandbox only)
curl -X POST http://127.0.0.1:8000/dream/apply -H "Content-Type: application/json" -d "{}"
# Verify: KERNEL no longer contains 11434 and now says 8080
curl http://127.0.0.1:8000/memories/kernel/KERNEL.md

# 3) Reset the sandbox back to the sample originals
curl -X POST http://127.0.0.1:8000/sandbox/reset
```

## Frontend tour

Opening `http://127.0.0.1:8000` shows, from top to bottom:

- **Status strip**: sandbox-mode notice (every write goes to `.sandbox/vault`, the sample originals are untouched).
- **Hero memory totals**: entries / characters, computed live from `GET /layers`.
- **Four glass panels**: responsibility, entry count and character usage per layer, plus the dual L0 quota bars (KERNEL 2200 / user 1375); clicking a panel filters the entry table below by layer (click again to clear).
- **Freshness timeline**: drag the date slider (−30 to +180 days) to drive `GET /freshness?at=`; each entry's bucket (fresh / aging / stale / missing verified) and the four counts recompute for the reference date.
- **Entries and details**: a table of title / path / tags / verified / freshness; click a row to expand the body and warnings.
- **Feed classification**: type a sentence or pick one of four examples (perishable / constraint / process / unrecognized) → "Classify" calls `POST /feed` and returns a verdict without writing → "Write to sandbox" writes it → "Reset sandbox" calls `POST /sandbox/reset` to restore the initial state.
- **Ingest review**: pending cards, approve/discard, and failed cards with error codes and fallback hints (see "Ingest pipeline").
- **Dream merge**: "Preview merge" calls `POST /dream/preview` and shows the diff → "Apply to sandbox" calls `POST /dream/apply`, writes the sandbox only, and refreshes the layer panels, entry table and freshness counts → a second preview should report no conflict → resetting the sandbox brings the conflict pair back.
- **Memory Q&A**: type a question or pick one of three examples (conflict / process / unanswerable) → "Ask" calls `POST /ask` and shows the answer, the `mode` badge (`llm` / `extractive` fallback), the citation list (number + title chain + path + layer + freshness bucket + `verified` badge), the conflict note, and the "I don't know" state and fallback reason when `low_confidence` is set; "Rebuild index" calls `POST /index/rebuild`.
- **Mobile and accessibility**: single column at 390px with no overflow; visible keyboard focus; honors `prefers-reduced-motion`.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `MEMLAYERS_VAULT` | `sample-vault/` | Source vault (read-only originals; no write path touches it) |
| `MEMLAYERS_SANDBOX_DIR` | `.sandbox/vault/` | Sandbox copy directory (gitignored) |
| `MEMLAYERS_HOST` / `MEMLAYERS_PORT` | `127.0.0.1` / `8000` | Listen address |
| `MEMLAYERS_TOKEN` | unset (no auth) | Optional access token; when set, the API requires `Authorization: Bearer <token>` (`/health` and `/` are exempt) |
| `MEMLAYERS_INDEX_PATH` | `.sandbox/index.sqlite` | Single-file SQLite retrieval index (inside the sandbox directory, gitignored) |
| `MEMLAYERS_INGEST_DIR` | `.sandbox/ingest/` | Ingest tasks and candidate JSON (sibling of the sandbox, never in the source vault, gitignored) |
| `MEMLAYERS_INGEST_TIMEOUT` | `10` | Web fetch timeout in seconds (`url` ingest) |
| `MEMLAYERS_INGEST_INBOX` | `.sandbox/ingest/inbox/` | Local media drop directory (`media_file` accepts bare filenames from here only) |
| `MEMLAYERS_ASR_MODEL` | `large-v3` | ASR model (a local model directory path also works); pulled from the official HF `Systran/faster-whisper-large-v3` with a pinned revision by default |
| `MEMLAYERS_ASR_REVISION` | pinned commit per model | Overrides the model revision (defaults are in `backend/media.py`) |
| `MEMLAYERS_ASR_DEVICE` / `MEMLAYERS_ASR_COMPUTE_TYPE` | `cpu` / `int8` | Inference device and quantization (the default because large-v3 does not fit in 6 GB of VRAM; `cuda` + `int8_float16` also works) |
| `MEMLAYERS_ASR_LANGUAGE` | `auto` | Transcription language (`auto` to detect, or e.g. `zh`) |
| `MEMLAYERS_ASR_CPU_THREADS` | `0` (auto) | CPU thread count |
| `MEMLAYERS_ASR_DOWNLOAD_ROOT` | unset | Model download root (HF cache directory) |
| `MEMLAYERS_FFMPEG` | `ffmpeg` on PATH | Path to the ffmpeg executable used for audio extraction |
| `MEMLAYERS_LLM_BASE_URL` | unset (extractive fallback) | LLM endpoint for Q&A and ingest (OpenAI-compatible, e.g. `http://127.0.0.1:8080/v1`); only enabled together with MODEL |
| `MEMLAYERS_LLM_MODEL` | unset (extractive fallback) | LLM model name for Q&A and ingest |
| `MEMLAYERS_LLM_API_KEY` | unset (no auth header) | Optional; when set, calls the LLM with `Authorization: Bearer <key>` |
| `MEMLAYERS_LLM_TIMEOUT` | `60` | Optional; LLM request timeout in seconds |
| `MEMLAYERS_MCP_WRITE` | unset (off) | Only `1` registers the six MCP write tools (eleven tools total) |
| `MEMLAYERS_LOCK_TIMEOUT` | `10` | Cross-process write lock wait in seconds (a timeout returns an explicit error, never hangs) |
| `MEMLAYERS_LOCK_FILE` | `.sandbox/.memlayers-write.lock` | Cross-process write lock file (sibling of the sandbox directory so reset does not remove it) |

## Sandbox and read/write rules

- At startup the source vault is copied into the sandbox directory; **every read endpoint (`/layers`, `/memories`, `/memories/{id}`, `/freshness`) reads the sandbox**, write endpoints write the sandbox only, and the source `sample-vault/` is never rewritten.
- `POST /sandbox/reset` clears the sandbox and re-copies it from the source in one call; `GET /sandbox` reports sandbox status.
- `POST /feed` classifies a memory (rule engine v1): returns the layer + reason + suggested target path; writes the sandbox only with `apply=true`. Rule order: perishable value → constraint/preference (L0 candidate; when full, eviction advice only, no automatic eviction) → process/steps → long text/reference material → one-line fact → unrecognized goes to inbox.
- **Cross-process write lock**: every write path (REST `/feed`, `/dream/*`, `/ingest/{id}/approve|discard`, the MCP write tools, CLI `approve|discard`) shares the in-process `RLock` plus the sandbox-directory file lock in `backend/write_lock.py` (`.sandbox/.memlayers-write.lock`, Windows `msvcrt.locking` / POSIX `fcntl.flock`); waiting past `MEMLAYERS_LOCK_TIMEOUT` (default 10 s) raises an explicit error (REST 503, MCP ToolError, CLI exit code 1) instead of blocking forever.

## Security notes

- **Local-only by default**: the server listens on `127.0.0.1` only; with no token set, all endpoints are open to loopback, which suits local personal use and demos.
- **Exposing it to a network requires a token**: before setting `MEMLAYERS_HOST` to a non-loopback address (e.g. `0.0.0.0` or a LAN IP), you must set `MEMLAYERS_TOKEN`; otherwise `python -m backend.app` prints an error and refuses to start (exit code 2).
- **With a token set**: every API route (`/layers`, `/memories`, `/freshness`, `/feed`, `/dream/*`, `/sandbox*`, `/index/*`, `/search`, `/ask`, `/ingest*`) requires the `Authorization: Bearer <token>` header, otherwise `401` (with `WWW-Authenticate: Bearer`). The static page `/` and `GET /health` stay exempt; the frontend reads the token from `localStorage.memlayers_token` and attaches the header, and on the first `401` it prompts for the token and remembers it (takes effect on refresh). Command-line example:

  ```bash
  export MEMLAYERS_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
  python -m backend.app
  curl -H "Authorization: Bearer $MEMLAYERS_TOKEN" http://127.0.0.1:8000/layers
  # A request without the header gets 401; /health and / need no token
  ```

- **Token generation advice**: use a cryptographically secure random value with at least 32 bytes of entropy, for example

  ```bash
  python -c "import secrets; print(secrets.token_urlsafe(32))"   # recommended
  openssl rand -base64 32                                        # alternative
  ```

  Never write a real token into code, docs or commit history; inject it via the environment or a local `.env` (gitignored). The token is stored only in the browser's `localStorage` — do not sign in on a shared terminal.
- **Sandbox isolation**: all writes go to `.sandbox/` (copy, ingest tasks, media artifacts, index, lock file), and the source vault is read-only; the demo data in `sample-vault/` is synthetic.
- **Caveats**:
  - The startup gate reads the `MEMLAYERS_HOST` environment variable; if you launch with `uvicorn backend.app:app --host 0.0.0.0` instead of `python -m backend.app`, the gate does not run, so set `MEMLAYERS_TOKEN` yourself (or set `MEMLAYERS_HOST` too).
  - `/docs` and `/openapi.json` expose the API description only, contain no memory data, and are not covered by the token.
  - For HTTPS, terminate TLS at a reverse proxy (Nginx/Caddy etc.); a Bearer token over plain HTTP can be captured on the wire.
  - MCP write tools are off by default, approval never enters MCP (no approve/discard), and `ingest_url` only creates tasks (media links return a running task id + `poll` hint; web pages stay synchronous `pending`).

## Roadmap and known limitations (v0.5.0)

Roadmap:

- **Phase 1 · Memory layer visualization** (done): four-layer flow, freshness decay timeline, dream-merge diff, feed classification interaction — consolidated into a single-page frontend (static hosting + four glass panels + timeline filtering + the feed loop + a dream demo)
- **Phase 2 · Local RAG Q&A** (done): chunking and indexing + hybrid retrieval (RRF k=30) + freshness decay + single-value and semantic conflict flags + conflict-pair supplementation + coverage-based refusal + `/ask` and the frontend Q&A area + public eval set v1.1 (hybrid/vector Recall@5 0.9444, conflict 1.0, refusal 1.0) + 20-question private-set aggregate evaluation on a real vault
- **Phase 3 · Content ingest pipeline** (done): text/web/audio-video (yt-dlp + faster-whisper) → refine (LLM / extractive fallback) → precheck (similarity/conflict flagged only) → `pending` review → human approve; three entry points: the frontend review area, the CLI, and MCP (create tasks and list review items only)
- **Candidates for the next phase** (unscheduled): raising citation accuracy; a larger real-vault evaluation and a threshold review

Known limitations:

- **Douyin links need cookies**: feeding a link directly is often stopped by a cookie wall (`cookies_required`). MemLayers does not grab cookies, log in automatically, or fight anti-bot measures — use the fallback path and feed manually (`text` or `media_file`).
- **ASR on CPU runs at about 1× realtime**: local faster-whisper `large-v3` defaults to CPU `int8` (it does not fit in 6 GB of VRAM), so long audio still takes time (measured: 235 s of audio ≈ 227.7 s); media tasks now run asynchronously (`execution=async`) with `POST` returning `running` immediately and progress via `GET /ingest/{id}`, while text/web stay synchronous.
- **Approve is not exposed to MCP**: MCP has only `ingest_url` / `list_pending`; approval must be confirmed by a human in the web panel, via REST, or in the CLI; media tasks run on a background thread and a process restart marks leftover `running` tasks `failed` (`interrupted`) instead of resuming them.
- **Post-write index sync requires an existing index**: `feed` / `dream_apply` / `approve` only sync incrementally when an index already exists (`index_sync.status=skipped` means the index has not been built; no full build is triggered, call `POST /index/rebuild` or MCP `rebuild_index`); an incremental failure never rolls back the write, marks the index dirty (`<index>.dirty`) and retries before the next search, returning an explicit error and keeping the marker if that retry also fails.
- **Semantic profiles are precomputed into the index**: each entry's semantic profile (topic words / named keys / positive and negative clauses) is written to the `semantic_profiles` table during incremental indexing, and queries compare against the table instead of scanning entry text; on the private vault (53 entries / 927 chunks) p50 drops from 50.24 / 63.79 / 65.23 ms to 18.27 / 24.21 / 23.67 ms (keyword / hybrid / vector), while the public sample vault sits at 4.56 / 9.79 / 9.52 ms. Old indexes without profiles compute on the fly without error, and the next incremental rebuild backfills them without recomputing embeddings.
- **Semantic conflict detection prefers misses to false positives**: it only accepts the same topic (topic-word overlap ≥4) + the same named key + opposite polarity + the opposing clause mentioning the other side's title topic words; archive / session / snapshot / profile / index / changelog notes are never conflict sources; multiple values of the same type, same-direction statements and passing mentions are not flagged (0 false positives on synthetic negatives; on the private 53 entries the 2 pairs detected were both expected conflict pairs).
- **Private-set refusals are not force-tuned**: keyword / vector private refusal rates remain 0.75 (one miss each); catching them would drag down the public-set metrics, so the coverage threshold 0.65 and the vector distance 0.558 stay as they are; the hybrid threshold moving 0.054 → 0.048 only rescues 2 private answerable questions that were wrongly refused (the public refusal rate stays 1.0).

## Relationship to agent-memory-kit

[agent-memory-kit](https://github.com/muotisi661/agent-memory-kit) is the "library" of memory governance (rules + the `amk.py` tool),
and MemLayers is the "application" built on top of it: the same governance ideas turned into a complete, interactive, demonstrable system. The two repositories point readers at each other.

## License

MIT
