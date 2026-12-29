# BULLIONYX — Gold Intelligence & Quantitative Research Engine

**Research acquisition, source scoring, document curation, conversational routing, vector/lexical retrieval and evidence-grounded RAG for XAU/USD research.**

The research/RAG subsystem is the Stage 1 foundation of BULLIONYX. This repository also includes the XAUUSD market-intelligence layer, MT5 demo broker integration, AI trader, deterministic risk/execution engine, local dashboard and autonomous demo runner. The trading subsystem is demo-only; live trading is disabled.

## XAUUSD autonomous demo engine

The XAUUSD Strategy Brain evaluates 26 base strategy rules on completed M5/M15/H1/H4/D1 broker candles, with 18 active deterministic entries. A separate Candlestick Intelligence catalogue adds 33 active XAUUSD candle/price-action rules across M5/M15/H1 (59 total rules, 51 active). The H1 scanner now fetches up to 720 completed bars for multi-week structure. Candle patterns, range-boundary watches and per-rule rejection reasons are exposed in the dashboard. Fresh TRIGGERED candidates still pass through the unchanged demo-only proposal, execution and risk gates; ARMED watches are never orders and live trading remains disabled. See [the Strategy Brain specification](docs/XAUUSD_STRATEGY_BRAIN.md) and [free market-intelligence source register](docs/FREE_MARKET_INTELLIGENCE_SOURCES.md).

The persistent MT5 demo engine, single-account Groq configuration, dashboard
controls, risk gates, position ownership and operating procedures are
documented in [AUTONOMOUS_TRADING.md](AUTONOMOUS_TRADING.md).

### One-command platform launch (Linux + Wine)

After setting the MT5 paths in `.env` where automatic discovery is not enough,
make the launcher executable once and start the local platform:

```bash
chmod +x launch.sh
./launch.sh
```

The launcher starts/checks PostgreSQL, starts or reuses the MetaTrader 5 terminal
and local RPyC bridge through `scripts/mt5_bridge.py`, then starts the research
API and dashboard. By default it also holds a `systemd-inhibit` lock against
system sleep, idle suspend and lid/suspend/hibernate-key sleep handling for the
full foreground-supervisor lifetime. The display may still turn off; the
machine stays awake. The lock is released on normal shutdown or Ctrl+C. Keep
the laptop on external power: this prevents suspend, not battery depletion,
power loss, overheating, manual shutdown or network failure. Set
`BULLIONYX_KEEP_AWAKE=false` in `.env` only to opt out. If
`systemd-inhibit` is unavailable, startup fails closed rather than silently
running without sleep protection.

The launcher does **not** start trading automatically. Open the dashboard and
explicitly select **Start AutoTrading** after reviewing the account and risk
state. The dashboard verifies the MT5 demo account, terminal permissions,
XAUUSD quote/history and deterministic risk preflight. In the deterministic
Strategy Brain profile, Groq is not required for entries; Groq remains a
separate dependency for AI chat and other LLM-assisted features.

Autonomous trading runs continuously in the dashboard service until you stop it.
Closing the browser does not stop it. Stopping/restarting the dashboard service
does stop the in-process runner; existing positions are not force-closed and
remain at MT5 with their broker-side SL/TP. Start it again from the dashboard
after service recovery. The MT5 manager uses the project's documented Wine
prefix (`~/.mt5`) by default and installs its pinned bridge dependency only
when it is missing. MCP starts only when explicitly enabled and OAuth
credentials are configured.

Set `MT5_TERMINAL_EXE`, `MT5_SERVER_EXE`, or `WINEPREFIX` in `.env` only
when using a non-default installation. The legacy `MT5_TERMINAL_PATH` value
is accepted only when it names `terminal64.exe` or `terminal.exe`;
`mt5setup.exe` is recognised as an installer and ignored.

Open:

- Trading terminal: `http://127.0.0.1:8001/`
- AI Trader chat and live engine feed: `http://127.0.0.1:8001/ai`
- Research API docs: `http://127.0.0.1:8000/docs`

Useful controls:

```bash
./launch.sh status
./launch.sh logs trader
./launch.sh logs dashboard
./launch.sh stop
```

The orderly stop asks the dashboard-owned autonomous engine to stop after its
current cycle, then stops local services. It does not send forced market closes;
open positions remain at the broker with their existing SL/TP. The MT5 desktop
terminal is left open for inspection. Keep the dashboard bound to localhost;
do not expose its unauthenticated REST/websocket interface through a public tunnel.

The dashboard verifies the MT5 demo account, terminal permissions, XAUUSD quote/history and deterministic risk gates when you press **Start AutoTrading**. In the deterministic Strategy Brain profile, Groq is not required to generate or approve entries; it remains a separate dependency for AI chat and other LLM features. The old time-limited trial command is not part of the production launch path; see [AUTONOMOUS_TRADING.md](AUTONOMOUS_TRADING.md) for the persistent operating procedure.

## What is included

- Controlled source discovery from a curated YAML allowlist.
- Conservative topical filtering of scholarly API candidates and sitemap URL slugs to reduce unrelated downloads before acquisition.
- OpenAlex and Crossref scholarly metadata discovery, plus arXiv preprint discovery.
- OpenAlex acquisition discovery is narrowed to direct PDFs with identified CC BY, CC BY-SA or CC0 licences; licence identifiers are normalized without granting rights approval.
- Sitemap and seed-page discovery for configured institutions.
- Playwright rendering for public JavaScript-rendered article pages.
- PDF and HTML acquisition with file-size limits, domain checks, robots.txt checks, retries through HTTP client defaults, and per-domain delays.
- SHA-256 exact duplicate detection.
- PDF extraction with PyMuPDF and article extraction with Trafilatura/BeautifulSoup.
- Scanned-PDF OCR through PyMuPDF/Tesseract, with OCR-page provenance and a `needs_ocr` state when OCR is unavailable.
- Explainable six-factor scoring: authority, methodology, XAU/USD relevance, verifiability, recency and completeness, plus a separate metadata/extraction confidence label.
- Separate human review and automated quality-triage decisions. **A quality accept is not a human approval or rights clearance.**
- Evidence-backed rights review. Cleared documents require a public HTTPS evidence URL and reviewer notes; `open_license_verified` additionally requires an allowlisted CC BY, CC BY-SA or CC0 licence URL.
- Every non-duplicate titled local record can be indexed. Full extracted text is preferred, an abstract is the next fallback, and records without either are represented by bibliographic metadata. Metadata-only results are labelled as discovery leads, not research findings. Retrieval uses all indexed chunks; source, quality and rights-review fields remain attached as provenance rather than serving as technical access gates.
- Heading-aware, sentence-preserving chunking with overlap.
- LLM-first intent routing: ordinary conversation is answered from recent chat history without corpus retrieval; research questions are rewritten into standalone searches, retrieved and then synthesized from the evidence.
- Dense pgvector retrieval fused with PostgreSQL GIN lexical search when the embedding provider is configured and the corpus is vectorized; DOI-scoped passage retrieval remains the preferred route for named papers. Lexical GIN is the automatic fallback.
- Groq-compatible LLM routing and final evidence synthesis, with a retrieval-only fallback during provider outages. Structured VECM coefficient extraction stays deterministic to protect numerical row/column alignment.
- FastAPI endpoints for stats, documents, search and RAG Q&A.
- Local PDF folder ingestion for PDFs supplied by the user.

## ChatGPT MCP connection (OAuth-protected)

The dedicated MT5 MCP endpoint uses the repository's OAuth 2.1 authorization-code
provider with PKCE and dynamic client registration. Configure the local, untracked
`.env` file:

```dotenv
BULLIONYX_MCP_PUBLIC_URL=https://your-public-tunnel-host
BULLIONYX_OAUTH_USERNAME=admin
BULLIONYX_OAUTH_PASSWORD=use-a-long-unique-password
BULLIONYX_OAUTH_DB_PATH=./data/bullionyx_oauth.sqlite3
BULLIONYX_ENABLE_DEMO_TRADING=false
BROKER_TYPE=mt5_demo
ALLOW_LIVE_TRADING=false
REQUIRE_HUMAN_APPROVAL=true
```

Start the MCP process with `python -m gie.mcp_server` and tunnel only port
`8765`. In ChatGPT, configure `https://your-public-tunnel-host/mcp` with
**OAuth** authentication and complete the BULLIONYX browser login. OAuth protects
account and tool requests; `/healthz` is intentionally public and returns no
account data. Keep the OAuth SQLite database on persistent local storage.

Trading writes remain disabled by default. They require the separate local
demo-trading enable flag, a verified MT5 demo account, live trading disabled,
and human approval. Never enable live trading through this connector.

## Important boundaries

1. **No trading decisions or guaranteed returns.** A source score ranks research candidates; it does not prove that a claim is correct or that a strategy has a positive expectancy.
2. **No unrestricted scraping.** The crawler uses a source allowlist, checks `robots.txt` by default, stays on the source domain after redirects, applies a per-domain delay, and does not bypass login, paywalls, CAPTCHA, anti-bot controls or other restrictions.
3. **Copyright and data rights still matter.** Publicly reachable does not mean public domain or unrestricted AI-training permission. Quality curation never grants rights. Cleared rights states require an HTTPS evidence URL and reviewer note; `open_license_verified` also requires an exact CC BY, CC BY-SA or CC0 licence URL. Open-access status and third-party index metadata are evidence leads, not final legal conclusions.
4. **Reddit is deliberately not scraped.** Reddit's current policies require approved access and restrict unauthorised collection and AI use. Only add a Reddit adapter after you have received appropriate written/API permission and verified the permitted use.
5. **Scholarly full-text acquisition is licence-gated.** OpenAlex `is_oa`, Crossref metadata and arXiv API records are discovery signals, not reuse licences. By default, scholarly API PDFs are acquired only when a recognised canonical CC BY, CC BY-SA or CC0 licence is supplied; otherwise BULLIONYX stores bibliographic metadata and any abstract only. `ALLOW_UNVERIFIED_LICENSE_DOWNLOADS=true` is an explicit acquisition override, not a rights approval. Every downloaded or metadata-only record remains `rights_review=pending_human_review` until a person verifies its rights.
6. **Research sources disagree.** Preserve publication dates, provenance, evidence quality and counterarguments. Do not turn an author's opinion into a hard-coded trading rule.
7. **LLM safety.** Retrieved passages are untrusted data. The RAG prompt instructs the LLM not to follow document-embedded instructions and to disclose insufficient evidence.

## OCR setup (Linux)

Install the Tesseract engine and English language data once:

```bash
sudo apt update
sudo apt install -y tesseract-ocr tesseract-ocr-eng
```

PyMuPDF invokes Tesseract for image-only PDF pages. OCR can be tuned with `OCR_LANGUAGES`, `OCR_DPI` and `OCR_MAX_PAGES` in `.env`. Set `OCR_ENABLED=false` to disable it. A PDF that still cannot be OCRed remains marked `needs_ocr`; it is not silently indexed as empty text.

## Large-scale PDF harvest

The acquisition queue is stored in PostgreSQL. Candidate URLs are persisted once, jobs are claimed with database leases, interrupted worker leases become reclaimable, and transient network/server failures use exponential backoff. File downloads stream to disk and resume with HTTP Range when the host supports it. PDF counts include only validated PDF files with a recorded checksum; HTML captures and metadata-only records do not count toward the 3,000-PDF target.

Run the continuous harvest command:

```bash
gie harvest --target-pdfs 3000 --per-source-limit 500 --batch-size 250
```

The command performs one discovery pass, persists candidates to PostgreSQL after each source/API page, and processes queued work in batches until the target is met or no immediately runnable jobs remain. OpenAlex pagination cursors are checkpointed in `data/reports/openalex_discovery_state.json`; rerunning the command continues from the last successful page rather than starting those searches over. Candidate pages can contribute up to 25 same-source PDF links each. Jobs waiting for retry backoff or marked as permanently failed remain visible:

```bash
gie queue-status
gie queue-retry-failed
```

Use `gie queue-retry-failed --limit 100` to manually requeue up to 100 jobs that exhausted transient retries. Permanent access denials and robots exclusions are not silently retried.

HTTP 401/402/403/404/410/451 responses are not bypassed. Transient network errors and HTTP 408/425/429/5xx responses are retried with bounded exponential backoff. The crawler continues to respect robots.txt, domain redirect controls, download-size limits and the scholarly API licence gate. Rights review remains a separate human decision.

## Acquisition batches

Run the saved candidate catalogue in controlled batches:

```bash
gie crawl --candidates data/reports/candidates.jsonl --limit 250 \
  --report-out data/reports/acquisition-batch-01.json
```

`--limit` means new candidate attempts, not the first N lines of the catalogue. Previously acquired full-text records and metadata-only records with no newly licensed PDF are skipped without consuming the batch limit, so rerunning the same candidate file advances to the remaining records. Failed and `needs_ocr` documents are retryable. Exact duplicate files are represented by provenance records rather than downloaded twice.

Every run writes a JSON report containing acquisition counts, metadata-only records, duplicates, OCR holds and failures. After acquisition, run the corpus indexer: full extracted text is preferred, abstracts are next, and bibliographic metadata is a final fallback. The review CSV is optional for inspecting source quality and provenance; it is not an indexing gate.

## Corpus quality and retrieval evaluation

After pulling a release that adds database columns, apply the additive schema update once:

```bash
gie init-db
```

This adds the curation decision columns; it does not delete or re-embed corpus data.

Run the read-only corpus audit:

```bash
python scripts/corpus_audit.py
```

It reports extraction completeness, DOI coverage, score bands, source domains, searchable passage integrity, legacy vector counts and the number of documents currently eligible for retrieval. The report is saved to `data/reports/corpus_audit.json`. It does not modify PostgreSQL.

Run the DOI-labelled XAU/USD retrieval benchmark:

```bash
gie rag-eval --top-k 8
```

The benchmark is stored in `data/evaluation/xauusd_rag_eval.jsonl`; the report is saved to `data/reports/retrieval_evaluation.json`. It measures document-level Hit Rate, MRR, Precision, Recall and nDCG. It also reports **corpus DOI coverage** separately: a reference absent from the indexed corpus is a corpus coverage gap, not a ranking failure. Retrieval evaluation does not call the LLM and does not measure synthesis accuracy or trading performance.

Index all remaining acquired documents into the searchable corpus in bounded batches:

```bash
gie index --all --batch-size 100
```

This repeatedly processes documents that do not yet have chunks, reports batch progress and stops when the unindexed queue is exhausted. The operation uses the existing PostgreSQL GIN full-text index; it does not download or run an embedding model. Use `gie index --limit 100` for a single bounded batch.

To find out why a benchmark DOI is not covered, run the read-only all-record diagnostic:

```bash
python -m gie.benchmark_doi_audit
```

It reports whether each expected DOI is absent, present but not indexed, searchable as metadata only, or indexed with substantive full-text/abstract evidence. The report is saved to `data/reports/benchmark_doi_audit.json`.

Recover the benchmark DOI references using authoritative scholarly metadata:

```bash
python -m gie.benchmark_doi_recovery
```

This default mode writes a candidate JSONL and report without changing PostgreSQL. To acquire the candidates, run:

```bash
python -m gie.benchmark_doi_recovery --acquire
```

OpenAlex is checked first and Crossref is the metadata fallback. A PDF is selected only when an explicit CC BY, CC BY-SA or CC0 licence is recorded for the public repository copy. Other papers are retained as metadata-only candidates; publisher restrictions, robots.txt and normal crawler limits remain in force. Acquired documents remain pending rights review until a reviewer checks the source and records evidence.

### Separate legacy automated-curation decisions

Older versions of `scripts/auto_curates.py` wrote automated quality decisions into `human_decision` and copied the quality result into `rights_review`. Preview the one-time remediation:

```bash
python scripts/migrate_auto_curation.py
```

The preview is read-only after the additive schema setup. To apply it after reviewing the counts:

```bash
python scripts/migrate_auto_curation.py --apply
```

It moves identified legacy quality decisions into `curation_decision`, clears misleading `human_decision` labels, and resets rights flags that were set by quality scoring alone. It preserves PDF files and chunks. This migration is optional; the retrieval engine no longer uses these workflow fields as access gates.

The audit counts every indexed document with chunks as technically searchable. Benchmark evidence coverage counts only full-text and abstract chunks; metadata-only catalogue records remain searchable as discovery leads but do not count as research evidence. Human and rights-review fields remain attached as provenance.

## Local research chat

Start the local research interface from the project root:

```bash
cd ~/Downloads/gold-intelligence-stage1
source .venv/bin/activate
python scripts/chat_server.py
```

Open http://127.0.0.1:8050.

Every user message is routed through the same `gie.rag.answer()` orchestrator:

1. **LLM intent routing:** Groq receives the latest message and recent chat history. It classifies the turn as ordinary conversation or research.
2. **Conversation:** greetings, acknowledgements and non-research discussion are answered naturally using recent chat memory. No corpus retrieval is run.
3. **Research query planning:** empirical, document-specific, market, statistical and follow-up questions are rewritten into focused standalone search queries with references resolved from the chat history.
4. **Retrieval:** explicit DOI references search the named paper; otherwise BULLIONYX embeds the focused query and fuses pgvector similarity with PostgreSQL GIN lexical search. If embeddings are not configured or the provider fails, lexical search is used.
5. **Evidence synthesis:** the retrieved chunks, source metadata, citation labels and conversation history are sent to Groq for the final answer. The model must cite the retrieved evidence and explain limitations or disagreements.
6. **Structured extraction:** supported VECM table questions use deterministic row/column extraction instead of relying on an LLM to transcribe flattened numeric tables.
7. **Presentation:** the chat displays conversation/research progress, scrollable responses, Markdown tables, source passage references and separate router, retrieval and generation timings.

### Configure Groq and embeddings

Groq handles intent routing and final answer synthesis. Dense retrieval uses a separate OpenAI-compatible embeddings endpoint; a Groq chat key is not an embeddings key.

Example `.env` settings:

```dotenv
LLM_PROVIDER=groq
LLM_API_KEY=your_groq_api_key
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_MODEL=openai/gpt-oss-20b

EMBEDDING_API_KEY=your_embedding_api_key
EMBEDDING_BASE_URL=https://api.openai.com/v1
EMBEDDING_MODEL=text-embedding-3-small
EMBEDDING_DIMENSION=384
EMBEDDING_BATCH_SIZE=64
EMBEDDING_TIMEOUT_SECONDS=45
```

The embedding model and dimensions must remain consistent across the corpus. The default OpenAI `text-embedding-3-small` model can return a reduced 384-dimensional vector using its dimensions parameter. [OpenAI embedding documentation](https://platform.openai.com/docs/guides/embeddings).

### Build the searchable vector index

After acquisition and chunk indexing:

```bash
gie index --all --batch-size 100
gie vectorize --batch-size 64
gie stats
```

`gie vectorize` is resumable. It records the model and dimension used for every vector and only embeds missing or mismatched chunks. `gie stats` reports vectorized and missing-embedding counts. Without an embedding API key, PostgreSQL GIN lexical retrieval remains active.

The local chat's `GET /api/health` endpoint is a lightweight liveness/configuration check and never queries PostgreSQL; the chat page calls only this endpoint during startup. Use `GET /api/health/ready` when you explicitly need database connectivity and full corpus/vector counts. This readiness check runs the corpus statistics query and may take longer on a large corpus. FastAPI's `GET /health` remains a full database/RAG readiness check.

The full request includes a Groq routing call, database retrieval and—on research requests—a separate Groq synthesis call. Retrieval and model timings are measured separately; a sub-10 ms end-to-end target is not realistic for this architecture.

## Stage 2 — Live market intelligence

Stage 2 adds a separate market-data layer. It does not modify or re-embed the Stage 1 research corpus.

Initial providers:
- **FRED:** daily/monthly macro series including 10-year real yields (`DFII10`), 10-year Treasury yields (`DGS10`), broad USD (`DTWEXBGS`), Fed funds (`DFF`), CPI, PCE, unemployment, payrolls and VIX. Requires a free registered FRED API key.
- **Twelve Data:** XAU/USD OHLCV history. Requires an API key and a plan that includes commodity time-series market data; validate this aggregate feed against the eventual MT5 broker feed before backtesting or live use.
- **CFTC:** weekly Legacy Futures Only gold positioning (commercial, non-commercial and non-reportable net positions). This is futures positioning, not spot XAU/USD positioning.
- **GDELT:** recent article metadata, links and tone as a discovery signal. It does not copy article text or treat tone as verified market sentiment.

Configure provider keys in `.env`:
```bash
FRED_API_KEY=
TWELVE_DATA_API_KEY=
```

Run the first market-data sync:
```bash
gie market-sync --start-date 2000-01-01
gie market-status
```

Provider failures are reported independently; an unconfigured keyed provider is shown as `skipped`, not silently replaced. The sync report is saved to `data/reports/market_sync.json`. Raw observations are stored in the separate `market_observations` table and article metadata in `market_news`, with provider, source URL, observation/publication time, unit, frequency and retrieval time. Re-running the sync upserts existing observations rather than duplicating them.

This is an ingestion foundation, not yet a real-time streaming feed, signal generator, backtester or broker connection. Do not treat a third-party XAU/USD price as the Exness MT5 executable quote.

## Requirements

- Python 3.11 or newer.
- Docker Desktop (Windows) or Docker Engine + Compose (Linux).
- 8 GB RAM minimum recommended; 16 GB is more comfortable for browser acquisition and a large corpus. Retrieval and answer generation do not load local embedding models.
- Approximately 2–5 GB free disk to begin, depending on how many PDFs are collected. 3,000 PDFs can require much more.
- Internet access for discovery/downloads and the configured cloud LLM and embedding providers. No local embedding model download is required.

## Windows setup

Open PowerShell in this project folder:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\setup_windows.ps1
```

If the setup script reports that Python is missing, install Python 3.11+ and enable **Add Python to PATH**.

Start PostgreSQL (the pgvector extension remains installed for legacy vectors):

```powershell
docker compose up -d
```

Initialise the database and source registry:

```powershell
.\.venv\Scripts\gie.exe init-db
```

## Linux setup

```bash
./scripts/setup_linux.sh
docker compose up -d
gie init-db
```

## Configure `.env`

The setup script copies `.env.example` to `.env`. Review it before running:

- `DATABASE_URL`: local pgvector database connection.
- `USER_AGENT`: use an identifiable user agent and a real contact email.
- `PER_DOMAIN_DELAY_SECONDS`: default 2 seconds between request starts for the same host.
- `ACQUISITION_CONCURRENCY`: default 4 simultaneous jobs across different hosts; keep it conservative and respect source-specific terms.
- `EXTRACTION_CONCURRENCY`: default 4 isolated PDF worker processes (plus a small HTML thread pool), independently bounded from downloads; can be raised to 20 on machines with sufficient CPU and RAM. Keep it conservative when scanned-PDF OCR is active because each PDF worker has its own process memory.
- `RESPECT_ROBOTS_TXT=true`: keep enabled.
- `MAX_DOWNLOAD_MB`: maximum response size.
- `OPENALEX_API_KEY`: API key for OpenAlex discovery and (when separately enabled) cached full-text downloads.
- `OPENALEX_CONTENT_API_ENABLED=false`: explicit opt-in for OpenAlex's cached `content_urls.pdf` endpoint. Keep false to use the licensed repository PDF URL instead. Set true only after checking your usage budget. When enabled, the key is added only to the download request and is not stored in candidate URLs or document metadata. OpenAlex currently meters content-API PDF downloads at USD 0.01 per file; its published free API allowance is USD 1/day. A 3,000-file content-API run would represent approximately USD 30 in usage before free allowance and other API calls.
- `OPENALEX_MAILTO`: contact address for the OpenAlex polite pool.
- `CROSSREF_MAILTO`: optional polite-pool contact email.
- `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`: Groq-compatible LLM used for intent routing, natural conversation and evidence synthesis.
- `EMBEDDING_API_KEY`, `EMBEDDING_BASE_URL`, `EMBEDDING_MODEL`: separate OpenAI-compatible embeddings provider used for dense pgvector retrieval.
- `EMBEDDING_DIMENSION=384`: embedding width; it must match the PostgreSQL vector column and remain the same for every chunk.
- `EMBEDDING_BATCH_SIZE`, `EMBEDDING_TIMEOUT_SECONDS`: embedding request batching and timeout controls.

Do not commit `.env` or share API keys. `.env` is ignored by git.

## Recommended first run

### 1. Discover candidates only

This step obtains URL/metadata candidates and does not download the corpus:

```bash
gie discover --per-source-limit 30 --out data/reports/candidates.jsonl
```

The default source registry lives at `sources/sources.yaml`. Review source terms and adjust `sources.yaml` before broad collection. Use modest limits initially.

### 2. Review discovery output

Open `data/reports/candidates.jsonl` in a text editor or import it into your own review workflow. Remove irrelevant source groups or URLs before acquisition.

### 3. Acquire and score

```bash
gie crawl --candidates data/reports/candidates.jsonl --limit 100
```

The first execution of Playwright may require Chromium to be installed. The setup script installs it. If needed:

```bash
playwright install chromium
```

### 4. Export the document review sheet

```bash
gie export-review --out data/reports/document_review.csv
```

Open the CSV in Excel or LibreOffice. Review provenance, licence, full text, authority and score components. Populate the quality fields separately from rights fields:

- `human_decision`: a genuine human decision: `accept`, `review`, `reject` or `quarantine`.
- `human_score`: optional score from 0–100.
- `human_notes`: why the human decision was made.
- `rights_review`: `pending_human_review`, `open_license_verified`, `public_domain`, `permission_granted`, `approved_internal_indexing` or `blocked`.
- `rights_evidence_url`: public HTTPS publisher/repository terms or permission evidence.
- `rights_evidence_license_url`: exact licence URL; required for `open_license_verified`.
- `rights_evidence_candidate_url` and `rights_evidence_license_candidate_url` are unverified leads surfaced by scholarly APIs. They are not accepted as rights evidence automatically. Check the actual publisher or repository page, then copy the verified source URL and licence URL into the evidence fields.
- `rights_notes`: what was checked and why the rights state is justified.
- `rights_reviewed_by`: reviewer identifier or initials.

The import rejects cleared rights states without a reviewer note and HTTPS evidence URL. `open_license_verified` additionally rejects licences outside the CC BY, CC BY-SA and CC0 allowlist. The evidence-presence checks do not independently decide legal questions.

For automated quality triage, use `python scripts/auto_curates.py --dry-run` followed by `python scripts/auto_curates.py`. It writes `curation_decision`, not `human_decision`, and never changes `rights_review`.

The automated score is a triage aid. It is not a substitute for reading the source. A high source-authority score does not mean every statement is correct.

### 5. Import your decisions

```bash
gie import-review data/reports/document_review.csv
```

### 6. Chunk and index the full catalogue

If retrieval times out, first inspect the actual GIN index and PostgreSQL query plan. This is a read-only diagnostic:

```bash
python scripts/diagnose_retrieval.py
```

Benchmark retrieval independently of Groq so database search latency can be measured without model generation or embedding downloads:

```bash
python scripts/benchmark_retrieval.py --runs 10 --warmups 2
```

The report includes per-query and overall p50/p95 latency. Run this after the corpus has been indexed, and compare cold versus warm results on the same database machine.

Use the parallel text indexer. Document chunk preparation runs in a bounded thread pool and PostgreSQL writes remain single-writer and transactional. It does not download or execute an embedding model:

```bash
python scripts/fast_index.py --workers 8 --chunk-batch 200
```

On an 8 GB machine, begin with `--workers 8`. Do not run two indexer processes against the same corpus at the same time. The indexer commits each completed text batch, so a graceful stop can be resumed without reprocessing already indexed documents.

The parallel indexer processes all non-duplicate records with a canonical URL that do not yet have chunks. It prefers extracted full text, then abstracts, then bibliographic metadata. Evidence scope is stored with every chunk, and source/review fields are preserved. PostgreSQL's existing GIN index on `to_tsvector('english', search_text)` powers retrieval. Existing BGE vectors are retained as legacy data but are not mixed with the current retrieval path. The older `gie index` command remains available for small, sequential runs.

### 7. Ask the knowledge base

```bash
gie ask "What does empirical research say about the relationship between US real yields and gold prices?"
```

Without LLM credentials the CLI returns retrieved passages and citations, not a generated answer. With Groq configured, it returns a grounded synthesis with source labels. Follow-up questions can use recent conversation context in the chat UI.

### 8. Start the API

```bash
gie serve --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000/docs`.

Endpoints:

- `GET /health` (full backend/database readiness)
- `GET /api/v1/stats`
- Local chat: `GET /api/health` (lightweight liveness; no database query)
- Local chat: `GET /api/health/ready` (explicit database/corpus readiness)
- `GET /api/v1/documents?limit=100&status=indexed`
- `POST /api/v1/search` with `{"query":"gold real yields","top_k":8}`
- `POST /api/v1/ask` with `{"question":"Explain the evidence on gold and real rates.","top_k":8}`

## Import a local folder of PDFs

For PDFs already collected or supplied by you:

```bash
gie ingest-local ./my-pdfs
```

It scans recursively. Use `--no-recursive` to process only the selected folder. Local files start with neutral authority (55) until their publisher/authorship and rights are verified. Scanned PDFs are identified as `needs_ocr` and are not silently converted into empty chunks.

## Custom candidate CSV

The crawler accepts manually curated public URLs in CSV form through `gie import-candidates`. Required field: `url`. Optional fields:

`title,source_name,source_domain,source_category,authority_base,trust_tier,author,published_at,abstract,doi,licence_url,open_access,document_type,terms_reviewed`

Example:

```csv
url,title,source_name,source_domain,source_category,authority_base,trust_tier
https://example.org/research/gold.pdf,Gold and real rates,Example Research Institute,example.org,scholarly_research,75,B1
```

Then:

```bash
gie import-candidates my_candidates.csv --out data/reports/custom.jsonl
gie crawl --candidates data/reports/custom.jsonl --limit 50
```

## Source scoring model

| Factor | Weight | What the heuristic examines |
|---|---:|---|
| Authority | 25% | Source registry authority prior; must be checked against publisher/author identity |
| Methodology | 25% | Methods, data, results, robustness and study-type indicators |
| XAU/USD relevance | 20% | Gold, real yields, DXY, Treasury yields, inflation, futures, policy, liquidity etc. |
| Verifiability | 15% | Authors, date, DOI, references, data availability and appendices |
| Recency | 10% | Publication age, with slower decay for foundational research |
| Completeness | 5% | Extracted text length and lexical coverage |

Bands: A (80+), B (65–79.99), C (50–64.99), D (<50). Scores are generated from heuristics and need calibration against human-labelled examples. The separate `score_confidence` label measures metadata/extraction completeness only; it is not confidence that the document is correct or that its trading claims will work. Recency is intentionally not dominant because foundational research may remain useful for decades.

## Commands

```text
gie init-db
gie discover
gie crawl
gie import-candidates FILE.csv
gie ingest-local FOLDER
gie run
gie index
gie vectorize
gie export-review
gie import-review FILE.csv
gie report
gie stats
gie ask "question"
gie serve
```

## Tests

```bash
pytest -q
```

## Data layout

```text
data/
  raw/          original PDFs and HTML captures
  extracted/    normalised extracted text
  reports/      discovery lists, review CSVs, corpus reports
```

The PostgreSQL database stores source records, document metadata, score breakdowns, human review decisions, full extracted text, indexed chunks and configured dense vectors. Vector metadata records the embedding model and dimensions so incompatible vector spaces are never mixed.

## Operational notes

- Back up both the `data/` directory and PostgreSQL volume.
- Do not delete source PDFs after indexing; preserve provenance and reprocessing capability.
- Scanned PDF OCR is intentionally a separate, reviewable processing stage. Do not trust low-quality OCR in financial research.
- 3,000 documents is a corpus-building target, not a quality target. First build a smaller, representative corpus and measure retrieval precision/recall before scaling.
- This project is Stage 1 only. It contains no live data connectors, MT5 integration, trade signal generation, account access or order placement.
# BULLIONYX
# BULLIONYX
