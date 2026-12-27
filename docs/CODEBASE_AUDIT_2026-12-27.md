# BULLIONYX codebase audit — 27 December 2026

## Executive summary

This audit pass examined the XAUUSD trading control path, market-data ingestion, strategy and legacy backtest paths, MT5 synchronization, trading journal, dashboard APIs, MCP/OAuth boundary, research RAG and database path, crawler/discovery, extraction/indexing, UI rendering, deployment configuration and selected regression tests.

The repository inventory at the start of this pass contained 140 tracked files (108 Python files and two large HTML applications, plus documentation, scripts, configuration and bundled binaries). The review concentrated on executable application code and tests. Bundled third-party executables were not disassembled or independently authenticated; remaining auxiliary scripts and test files still need a separate file-by-file pass. This is a first audit report, not certification that every tracked line, dependency or runtime deployment has been proven safe.

The main control principle remains unchanged: BULLIONYX trades XAUUSD only, and the final risk/execution engines—not strategy preference or AI confidence—must determine whether an order is permitted. No strategy, lot-size target, autonomy opt-in or live-trading permission was expanded in this audit.

## Remediations prepared for this audit commit

| Area | Correction |
|---|---|
| Product boundary | Added canonical XAUUSD-only rejection to the independent RiskEngine and ExecutionEngine boundaries, not only to the decision layer. The decision layer sends canonical XAUUSD; the broker adapter resolves the terminal's configured suffix internally. |
| Local/mock performance | Performance periods now select completed trades by close time and count only closed trades. The old implementation filtered by proposal creation time and counted pending/open/rejected records in total_trades. |
| Sharpe metric | Local/mock Sharpe is now based on daily realized portfolio returns, annualized over 252 sessions, matching the MT5 reporting method. It remains undefined with fewer than two trading days. |
| Market data | Twelve Data numeric parsing rejects NaN/infinity; OHLC records require all four finite, positive prices and valid high/low structure. The request and returned metadata must identify XAU/USD. |
| Chat links | Structured assistant link blocks only emit clickable HTTP/HTTPS anchors; other protocols render as non-clickable content. |
| Configuration sample | Removed the obsolete no-auth MCP/tunnel wording and stale example tunnel hostname; the sample now reflects OAuth-protected MCP and human approval by default. |

Regression tests were added for the affected boundaries. They have **not yet been run** in a local environment. No test suite or CI workflow was run as part of this audit.

## Additional MCP findings and remediations in the second audit tranche

### P1 — MCP position tools could manage manual/unrelated account positions

**Original finding:** `close_demo_position` and `modify_demo_position` accepted any broker position ticket returned by MT5 after a generic confirmation boolean. They did not prove that the position had a corresponding active BULLIONYX journal record. `cancel_demo_pending_order` similarly selected from all account pending orders and cancelled without checking BULLIONYX ownership markers. This contradicted the MCP server's own instruction not to manage unrelated/manual positions.

**Remediation committed:** close/modify now require an active XAUUSD trade record linked to the exact MT5 position ticket (or verified position identifier). Pending-order cancellation is restricted to XAUUSD orders carrying both the BULLIONYX magic number and `BYX-` comment marker. Position, order and deal-history read tools now default to XAUUSD rather than returning all account symbols.

### P1 — MCP autonomous runner bypassed the shared process lock

**Original finding:** the dashboard start route acquired the filesystem XAUUSD session lock, but the MCP start tool called `runner.start_background()` directly. The dashboard and MCP are separate services/processes, so both could start autonomous loops against the same MT5 account despite the dashboard's lock.

**Remediation committed:** the MCP start route now acquires the same machine-wide session lock before mutating/starting the runner and releases it if startup fails. Runner shutdown releases the lock through its existing cleanup path.

### P1/P2 — MCP symbol boundary depended on the environment allowlist

**Original finding:** `_allowed_symbol` trusted `MT5_SYMBOLS`. A mistakenly expanded environment value could expose non-XAU market reads and allow an autonomous preflight to query another instrument even though downstream decision/execution code blocked non-XAU orders.

**Remediation committed:** MCP now requires the configured primary symbol to be exactly XAUUSD, canonicalizes XAU/USD to XAUUSD, rejects all other symbols regardless of `MT5_SYMBOLS`, and scopes unfiltered position/order/history reads to XAUUSD. Autonomous symbol selection is consequently XAUUSD-only.

### P2 — Emergency stop activation depended on ordinary demo write permission

**Original finding:** MCP's kill-switch tool called the same helper used for ordinary order writes. When demo order writes were disabled, the operator could not enable the emergency shutdown through MCP.

**Remediation committed:** enabling the kill switch is now treated as a protective action and remains available with ordinary order writes disabled. Disabling the kill switch still requires the full demo write gate and explicit confirmation.

### P2 — OAuth browser login has no persistent failed-attempt throttling

The MCP OAuth provider uses authorization-code + PKCE, opaque authorization codes, token-family rotation/revocation and constant-time credential comparison. However, the login callback has no account/IP-based rate limit, progressive delay or persistent lockout for repeated invalid credentials. Add a bounded, persistent rate limiter and operational alerting before exposing the MCP login page broadly. Do not rely solely on reverse-proxy defaults.

### P2 — MCP tunnel identity default had become stale

**Original finding:** `gie/mcp_server.py` embedded an old ngrok hostname both as the fallback issuer/resource origin and in the default host allowlist. This could silently bind a fresh installation's OAuth metadata to an obsolete tunnel identity even when `.env.example` no longer specified it.

**Remediation committed:** the code now defaults to loopback MCP origin and localhost-only hosts; a public HTTPS origin must be explicitly configured.

## Findings — priority order

### P1 — Trading and research APIs lack an owner authentication boundary

**Evidence:** `gie/trading/dashboard.py` creates `dashboard_app` without an authentication dependency or middleware. The mounted research API in `gie/api.py` exposes `/api/v1/ask`, `/api/v1/search`, corpus listing and statistics without an application identity check, and mounts the trading dashboard at `/dashboard`. Trading control routes include `/api/v1/approve`, `/api/v1/execute`, `/api/v1/close`, runner controls and the kill switch. WebSocket routes are also part of the unauthenticated surface. The approval request accepts a caller-supplied `approved_by` label; that is data, not proof of identity.

**Impact:** The launch script defaults to loopback, which materially limits exposure when left unchanged. However, the bind host is configurable and the service can be placed behind a reverse proxy or tunnel. Any such exposure makes account information and broker control routes reachable without an owner identity check. Existing demo-only, server-identity, Algo Trading and autonomous opt-in checks are valuable safeguards, but they do not authenticate the person issuing the request.

**Required fix:** Implement owner authentication for the complete research and trading API surface, including WebSockets, with explicit authorization for approve/execute/close/runner/kill-switch operations. Add HTTPS and trusted-proxy handling, origin/CSRF protection appropriate to the chosen auth mechanism, rate limits and audit records tied to an authenticated principal. Fail closed on non-loopback binding until this is implemented. Do not treat a caller-provided name as an approval identity.

### P1 — Crawler/discovery fetches are vulnerable to SSRF through redirects and recursive sitemap URLs

**Evidence:** `gie/crawler.py` accepts HTTP(S) candidates and fetches with an HTTPX client configured to follow redirects; the final redirect destination is not revalidated. `gie/discovery.py` recursively fetches nested sitemap locations before the later candidate-page domain filter is applied. `gie/utils.py:is_domain_allowed` checks host suffixes, but it does not reject private, loopback, link-local, reserved or metadata-service IP addresses and is not consistently applied to every fetch.

**Impact:** A malicious or compromised sitemap, imported candidate or redirect can cause a locally hosted crawler to request internal services. Checking the initial URL's scheme or hostname is not sufficient when redirects and recursive sitemap links can change the destination.

**Required fix:** Centralize URL validation for every network fetch. Restrict source-domain and redirect destinations, reject IP literals and DNS resolutions to non-public/reserved address ranges, revalidate every redirect hop, block credentials and unusual ports as appropriate, and bind the validated destination to the actual connection to mitigate DNS rebinding. Add tests for redirect-to-loopback, private IPv4/IPv6, encoded IP forms, nested external sitemaps and DNS changes. Keep this fix shared by crawler, discovery, robots, browser and API-discovery fetches.

### P1 — Manual execution does not re-evaluate the news blackout or proposal freshness

**Evidence:** `ExecutionEngine.execute_proposal` accepts `news_blackout_active=False` by default. The autonomous runner passes a flag, but `gie/trading/dashboard.py:/api/v1/execute` calls the method without it. The runner's flag is derived from the AI fundamental assessment's `news_risk == "high"` for scalps; it is not a deterministic scheduled-event window. `news_blackout_minutes_before` and `news_blackout_minutes_after` are configured but are not used by the final execution gate. The manual execute path also has no explicit maximum proposal age.

**Impact:** An approved proposal can be executed after its context has aged or after a high-impact release window has begun, provided the other gates—including current quote/slippage—still pass. The model's news-risk label is not a substitute for a point-in-time economic calendar.

**Required fix:** Add a deterministic, timestamped high-impact event calendar with source provenance and stale-data handling. Recheck it immediately before every manual and autonomous order. Fail closed when the calendar is unavailable or stale for a configured protected event window. Introduce a configurable proposal TTL and re-evaluate the setup after expiry. Do not rely on the AI-generated `news_risk` string for a hard blackout.

### P1/P2 — Legacy backtest path can misstate out-of-sample performance

**Evidence:** `gie/trading/backtest.py:BacktestEngine.run` generates a signal from a window ending at the current completed candle, then assumes entry at that same candle's close plus spread/slippage. With OHLC candles only, the next executable price is not established by that close. `run_out_of_sample` slices the OOS history without prior indicator warm-up, discarding the first 60 bars from measured decisions. Conversely, `run_walk_forward` prepends 60 training bars to each test slice but calls the un-gated `run`, so trades can be generated inside those warm-up bars and contaminate OOS metrics. On insufficient history or too few windows, it can return a single full-history run under the `aggregate_oos` label.

**Impact:** Legacy backtest metrics can be optimistic or mislabelled as out-of-sample. The newer `strategy_backtest.py` uses next-M1-bar entry and evaluation-window gating for Strategy Brain research, but it is a different engine and does not test Groq's final decisions or a combined portfolio.

**Required fix:** Add a measured-entry start boundary to the legacy simulator while retaining earlier bars only for indicator warm-up; execute no earlier than the next available bar (preferably quote/tick replay); include gap-aware stop fills, bid/ask and round-turn costs; and return an explicit insufficient-data status rather than relabelling a full-history run as OOS. Add tests proving no warm-up-window trade is counted and no signal is filled on its own candle.

### P2 — Portfolio margin estimation can misprice manually opened positions in other symbols

**Evidence:** `gie/trading/risk.py` estimates the margin/notional contribution of every existing broker position using the proposed XAUUSD instrument's `usd_per_unit` and leverage assumptions. The broker account snapshot includes actual used margin, but the existing-position calculation does not use per-position instrument specifications.

**Impact:** If the MT5 account also contains a manually opened non-XAUUSD position, its existing exposure can be materially over- or under-estimated. This can distort the account-wide exposure gate even though BULLIONYX itself only submits XAUUSD orders.

**Required fix:** In margin mode, use broker-reported account margin as the existing used-margin baseline and add the proposed XAUUSD margin. In notional mode, calculate every existing position using its own instrument specification or fail closed when it cannot be valued. Add mixed-symbol account tests.

### P2 — Automatic PostgreSQL/SQLite journal selection can split durable trading state

**Evidence:** `gie/trading/journal.py:TradeJournal._select_backend` selects PostgreSQL when reachable and silently selects a local SQLite file when PostgreSQL is unavailable in `auto` mode. The selected backend remains fixed for that process. The schema stores proposals, trade records, MT5 deals, runtime state, stop flags, peak equity and autonomous-session state.

**Impact:** A process started during a PostgreSQL outage can write approvals, journal rows, MT5 deal history and runtime flags to SQLite. A later restart when PostgreSQL is available can select PostgreSQL and show a different state without automatically reconciling the SQLite records. That can look like missing trades or lost stop/approval state and complicates crash recovery.

**Required fix:** For an MT5 demo trading process, prefer a single explicitly configured durable journal backend and fail closed rather than switching stores silently. If fallback is retained for non-trading research or mock mode, expose the selected backend prominently and implement an explicit, audited migration/reconciliation procedure before switching. Test restarts across database outage/recovery.

### P2 — Historical macro observations are not fully point-in-time reproducible

**Evidence:** `gie/market_intelligence.py:parse_fred_observations` retains FRED `realtime_start` and `realtime_end` metadata, but `_upsert_observations` keys observations by provider, series and observation date and overwrites the prior value on conflict. BLS observations similarly lack a complete immutable release-vintage archive in the current schema.

**Impact:** Later revisions can replace what was originally known on a historical date. A future macro/event backtest using the current table may see revised data unavailable to a trader at the time, creating look-ahead/vintage bias.

**Required fix:** Store immutable observation vintages with provider release/real-time start and retrieval timestamps. Query historical features as-of the decision timestamp. Keep current/latest values as a separate materialized view, not by overwriting historical vintages.

### P2 — MT5 bridge and bundled executable supply-chain controls need tightening

**Evidence:** `scripts/mt5_rpyc_server.py` binds RPyC to loopback, which is preferable, but its protocol configuration enables broad attribute access and pickle support. `scripts/mt5_bridge.py` downloads a pinned Windows server binary and validates the executable signature/size before launch, but does not verify a pinned SHA-256 digest or publisher signature. The repository also tracks large third-party executable/runtime artifacts.

**Impact:** The loopback binding reduces remote access, but any local untrusted process can potentially access a powerful local automation bridge. A compromised download endpoint or changed release binary is not detected by a cryptographic checksum. Accidentally exposing the RPyC port through a tunnel is particularly unsafe.

**Required fix:** Disable pickle and broad attribute access; expose only a narrow allowlisted RPC surface; retain loopback-only networking unless authenticated TLS is added. Pin and verify a SHA-256 digest and, where available, publisher signatures for every downloaded/bundled executable. Document provenance, license, version and update procedure. Never tunnel port 18812.

### P2 — Strategy validation endpoint's default history is too short for the slower strategies

**Evidence:** `GET /api/v1/strategy-validation` caps M1 history at 5,000 bars (roughly 3.5 days), then assigns the final 20% to out-of-sample. D1/H4 catalogue entries cannot generate a meaningful 30-trade OOS sample from that window.

**Impact:** Most higher-timeframe strategies will correctly remain sample-insufficient; a short report should not be interpreted as evidence that these strategies are good or bad.

**Required fix:** Provide a configurable, date-bounded multi-week/month historical source, preferably broker tick or variable-spread history. Validate each strategy on a time horizon compatible with its signal timeframe, and show explicit history sufficiency per timeframe.

### P2 — Manual close P/L is provisional until broker-history reconciliation

**Evidence:** `ExecutionEngine.close_position` first estimates P/L from price difference and a contract-size fallback, then tries to query only `entry == "out"` deals. Its local estimate does not include every `inout/out_by` path or fee component. `MT5TradeSynchronizer` later rebuilds the closed result from all associated broker deals, including profit, swap, commission and fee.

**Impact:** The journal/dashboard may briefly display a provisional P/L as if final, until the next successful sync repairs it.

**Required fix:** Mark the close response as pending reconciliation, or obtain a complete broker deal-history result before labelling P/L final. Use the synchronizer's single authoritative calculation for all MT5 close paths and expose reconciliation status in the UI.

## Additional limitations and maintainability items

- The shadow-outcome ledger samples broker quotes on runner cycles. It is not tick-by-tick, does not include all broker costs and is not actual account P/L.
- Strategy-context execution attribution is co-occurrence, not proof that a strategy caused a trade.
- Isolated strategy backtests are not a combined, correlated portfolio simulation. The Groq analyst, AI position management, partial fills, variable spreads, financing and outages are not all simulated.
- The RAG stack checks source/reference presence and labels evidence scope; it does not prove that each cited passage entails each generated claim. Treat citations as traceability, not formal claim verification.
- Changing `EMBEDDING_DIMENSION` on an already-created PostgreSQL schema needs an explicit vector-column migration; `CREATE TABLE IF NOT EXISTS` does not change the existing vector dimension.
- Several async journal methods perform synchronous SQLite/psycopg operations on the event loop. Under database latency or retry, this can stall WebSocket updates and the autonomous polling loop. Move blocking DB work to an async driver or bounded worker thread and measure loop lag.
- The default news feeds are primary-source discovery metadata, not an economic consensus feed or deterministic calendar. The LLM's assessment can inform context but must not be the only blackout authority.
- The strategy catalogue includes research-only, data-dependent and context-only entries. Missing inputs must stay explicitly unavailable; do not silently replace them with guessed values.
- The dashboard and RAG APIs should be rate-limited even after authentication, because AI endpoints can consume provider quotas and local resources.

## Validation checklist before any live-trading discussion

1. Pull the audit commit and run `python -m compileall -q gie scripts tests`.
2. Run the focused regression tests added by this audit, then the full local `pytest -q` suite.
3. Manually inspect demo account identity, instrument tick value/size, contract size, min lot and lot step.
4. Exercise order rejection for non-XAU symbols, stale quotes, spread, slippage, daily loss, drawdown, blackout and proposal expiry.
5. Test database outage/recovery, process restart, duplicate order request, MT5 partial close, `INOUT`/`OUT_BY`, and history gaps.
6. Test crawler redirect and sitemap SSRF cases before any untrusted crawling is enabled.
7. Add owner authentication before binding the dashboard or RAG service outside loopback.
8. Keep `ALLOW_LIVE_TRADING=false`; no automated test or audit outcome authorizes a live order.

## Audit status

- **Remediations in this commit:** code changes and regression tests added; not runtime-verified.
- **Open high-priority work:** API owner authentication; SSRF containment; deterministic event blackout plus proposal TTL; legacy OOS simulator correction.
- **No profitability conclusion:** this audit is an engineering review, not evidence of a positive trading edge.
