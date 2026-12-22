from __future__ import annotations
import argparse
import asyncio
import csv
import json
import logging
from datetime import datetime, timezone
from dataclasses import asdict
from pathlib import Path

from .config import get_settings
from .db import init_db, stats, list_documents
from .discovery import DiscoveryEngine, Candidate
from .crawler import AcquisitionCrawler
from .pipeline import register_sources, index_documents, export_review_csv, import_review_csv, write_report
from .rag import answer
from .evaluation import evaluate_retrieval
from .local_ingest import ingest_local_folder
from .utils import setup_logging, json_dump
from .trading import (
    create_broker, DecisionEngine, ExecutionEngine, TradeJournal,
    BacktestEngine, RiskEngine, StrategyEngine, BrokerType,
    AutonomousTrader,
)
from .trading.types import SetupType, TradeStatus, TradeDirection

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE_CONFIG = PROJECT_ROOT / "sources" / "sources.yaml"
log = logging.getLogger(__name__)


def _candidate_from_json(data: dict) -> Candidate:
    allowed = set(Candidate.__dataclass_fields__)
    cleaned = {k: v for k, v in data.items() if k in allowed}
    return Candidate(**cleaned)


def _load_candidates(path: Path) -> list[Candidate]:
    items = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                items.append(_candidate_from_json(json.loads(line)))
            except Exception as exc:
                log.warning("Skipping invalid candidate line %s: %s", line_number, exc)
    return items


def _export_candidates(path: Path, candidates: list[Candidate]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for item in candidates:
            handle.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")


def _import_candidate_csv(path: Path) -> list[Candidate]:
    items: list[Candidate] = []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            url = (row.get("url") or row.get("canonical_url") or "").strip()
            if not url:
                continue
            from urllib.parse import urlparse
            domain = (row.get("source_domain") or urlparse(url).hostname or "").lower().removeprefix("www.")
            items.append(Candidate(
                url=url, title=(row.get("title") or "").strip(),
                source_name=(row.get("source_name") or domain).strip(), source_domain=domain,
                source_category=(row.get("source_category") or "user_supplied").strip(),
                authority_base=float(row.get("authority_base") or 55), trust_tier=(row.get("trust_tier") or "C2").strip(),
                author=(row.get("author") or None), published_at=(row.get("published_at") or None),
                abstract=(row.get("abstract") or None), doi=(row.get("doi") or None),
                licence_url=(row.get("licence_url") or None), open_access=(row.get("open_access", "").lower() in {"1", "true", "yes"}),
                document_type=(row.get("document_type") or "article").strip(),
                metadata={"discovery_method": "user_csv_import", "terms_reviewed": (row.get("terms_reviewed", "").lower() in {"1", "true", "yes"})},
            ))
    return items


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gie", description="Gold Intelligence Engine — research RAG and market intelligence")
    parser.add_argument("--log-level", default="INFO")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db", help="Create PostgreSQL/pgvector schema and register source registry")
    p.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_CONFIG)

    p = sub.add_parser("discover", help="Discover candidate publications without downloading them")
    p.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_CONFIG)
    p.add_argument("--per-source-limit", type=int, default=50)
    p.add_argument("--no-scholarly", action="store_true")
    p.add_argument("--out", type=Path, default=Path("data/reports/candidates.jsonl"))

    p = sub.add_parser("crawl", help="Acquire and extract a saved candidates JSONL file")
    p.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_CONFIG)
    p.add_argument("--candidates", type=Path, default=Path("data/reports/candidates.jsonl"))
    p.add_argument("--limit", type=int, default=None, help="Maximum queued jobs to attempt in this run")
    p.add_argument("--report-out", type=Path, default=Path("data/reports/last_acquisition_report.json"))

    p = sub.add_parser("harvest", help="Discover and continuously acquire PDFs into the persistent queue")
    p.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_CONFIG)
    p.add_argument("--per-source-limit", type=int, default=500)
    p.add_argument("--batch-size", type=int, default=250)
    p.add_argument("--target-pdfs", type=int, default=3000)
    p.add_argument("--no-scholarly", action="store_true")
    p.add_argument("--out", type=Path, default=Path("data/reports/harvest_candidates.jsonl"))

    sub.add_parser("queue-status", help="Show persistent acquisition queue state")
    p = sub.add_parser("queue-retry-failed", help="Requeue jobs that exhausted transient retries")
    p.add_argument("--limit", type=int, default=None)

    p = sub.add_parser("import-candidates", help="Import manually curated URLs from CSV into candidate JSONL")
    p.add_argument("csv_file", type=Path)
    p.add_argument("--out", type=Path, default=Path("data/reports/user_candidates.jsonl"))

    p = sub.add_parser("run", help="Discover, acquire, score and index in one controlled pipeline")
    p.add_argument("--sources", type=Path, default=DEFAULT_SOURCE_CONFIG)
    p.add_argument("--per-source-limit", type=int, default=30)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--no-scholarly", action="store_true")
    p.add_argument("--skip-index", action="store_true")

    p = sub.add_parser("ingest-local", help="Score and extract PDF files from a local folder")
    p.add_argument("folder", type=Path)
    p.add_argument("--no-recursive", action="store_true")

    p = sub.add_parser("index", help="Chunk and text-index usable corpus passages for PostgreSQL full-text search")
    p.add_argument("--limit", type=int, default=100, help="Maximum documents to index in one batch")
    p.add_argument("--all", dest="index_all", action="store_true", help="Index every remaining document in bounded batches")
    p.add_argument("--batch-size", type=int, default=100, help="Batch size used with --all (1–1000)")
    p = sub.add_parser("vectorize", help="Create or refresh dense vectors for every indexed corpus chunk")
    p.add_argument("--batch-size", type=int, default=64, help="Embedding batch size (1–256)")
    p.add_argument("--limit", type=int, default=None, help="Optional maximum number of chunks to embed in this run")

    p = sub.add_parser("export-review", help="Export scorecard CSV for human review")
    p.add_argument("--out", type=Path, default=Path("data/reports/document_review.csv"))
    p.add_argument("--limit", type=int, default=10000)

    p = sub.add_parser("import-review", help="Import human review decisions from exported CSV")
    p.add_argument("csv_file", type=Path)

    p = sub.add_parser("report", help="Write corpus quality and ingestion report")
    p.add_argument("--out", type=Path, default=Path("data/reports/corpus_report.json"))

    p = sub.add_parser("stats", help="Show database corpus statistics")

    p = sub.add_parser("ask", help="Ask the indexed research corpus")
    p.add_argument("question")
    p.add_argument("--top-k", type=int, default=8)

    p = sub.add_parser("rag-eval", help="Measure retrieval against a DOI-labelled JSONL benchmark")
    p.add_argument("--dataset", type=Path, default=Path("data/evaluation/xauusd_rag_eval.jsonl"))
    p.add_argument("--top-k", type=int, default=8)
    p.add_argument("--out", type=Path, default=Path("data/reports/retrieval_evaluation.json"))

    p = sub.add_parser("market-sync", help="Sync Stage 2 macro, gold price, positioning and news data")
    p.add_argument("--start-date", default="2000-01-01", help="FRED history start date (YYYY-MM-DD)")
    p.add_argument("--no-news", action="store_true", help="Skip GDELT news metadata")
    p.add_argument("--no-cot", action="store_true", help="Skip CFTC gold futures positioning")
    p.add_argument("--no-price", action="store_true", help="Skip Twelve Data XAU/USD candles")
    p.add_argument("--out", type=Path, default=Path("data/reports/market_sync.json"))

    sub.add_parser("market-status", help="Show Stage 2 stored data counts and latest timestamps")

    p = sub.add_parser("serve", help="Start the FastAPI RAG API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)

    # -------- BULLIONYX trading commands (Stages 3-8) --------
    p = sub.add_parser("trade-evaluate", help="Evaluate current market and produce trade proposal(s)")
    p.add_argument("--symbol", default=None, help="Trading symbol (defaults to MT5_SYMBOL)")
    p.add_argument("--timeframe", default=None, help="Entry timeframe override")
    p.add_argument("--mode", default="setup", choices=["setup", "scalp", "both"], help="Strategy mode")
    p.add_argument("--auto-approve", action="store_true", help="Auto-approve valid proposals")

    p = sub.add_parser("trade-dry-run", help="Run one read-only MT5 demo analysis and risk check; never place orders")
    p.add_argument("--symbol", default=None, help="Trading symbol (defaults to MT5_SYMBOL)")
    p.add_argument("--mode", default="both", choices=["setup", "scalp", "both"], help="Strategy mode")
    p.add_argument("--out", type=Path, default=Path("data/reports/mt5_dry_run.json"), help="JSON report path")

    p = sub.add_parser("trade-approve", help="Approve a pending trade proposal")
    p.add_argument("proposal_id", help="Proposal ID to approve")
    p.add_argument("--by", default="human", help="Who is approving")

    p = sub.add_parser("trade-reject", help="Reject a pending trade proposal")
    p.add_argument("proposal_id", help="Proposal ID to reject")
    p.add_argument("--reason", default="Rejected by human", help="Rejection reason")
    p.add_argument("--by", default="human", help="Who is rejecting")

    p = sub.add_parser("trade-list", help="List pending trade proposals awaiting approval")

    p = sub.add_parser("trade-execute", help="Execute an approved proposal through the broker")
    p.add_argument("proposal_id", help="Proposal ID to execute")

    p = sub.add_parser("trade-run", help="Run autonomous trading loop (multi-pair setups + scalping)")
    p.add_argument("--symbol", default=None, help="Single trading symbol override")
    p.add_argument("--symbols", default=None, help="Comma-separated pairs to scan & trade (e.g. XAUUSD,EURUSD,GBPUSD,USDJPY)")
    p.add_argument("--mode", default="both", choices=["setup", "scalp", "both"], help="Trading mode")
    p.add_argument("--interval", type=float, default=10.0, help="Seconds between cycles")
    p.add_argument("--max-cycles", type=int, default=None, help="Optional max cycles before exit")
    p.add_argument("--dry-run", action="store_true", help="Evaluate and log without placing orders")

    p = sub.add_parser("trade-kill-switch", help="Activate or clear the persisted emergency kill switch")
    p.add_argument("--on", action="store_true", help="Activate kill switch")
    p.add_argument("--off", action="store_true", help="Clear kill switch")

    p = sub.add_parser("trade-monitor", help="Monitor open positions and update journal")

    p = sub.add_parser("trade-close", help="Close an open position by trade ID")
    p.add_argument("trade_id", help="Trade journal ID")
    p.add_argument("--reason", default="manual_close", help="Close reason")

    p = sub.add_parser("trade-journal", help="Show trade journal entries")
    p.add_argument("--limit", type=int, default=50, help="Maximum entries to show")
    p.add_argument("--status", help="Filter by status (open, closed, rejected_risk, ...)")

    p = sub.add_parser("trade-performance", help="Show performance metrics")
    p.add_argument("--start", help="Period start date (YYYY-MM-DD)")
    p.add_argument("--end", help="Period end date (YYYY-MM-DD)")
    p.add_argument("--save", action="store_true", help="Save snapshot to database")

    p = sub.add_parser("trade-backtest", help="Run backtest / OOS / walk-forward on historical data")
    p.add_argument("--symbol", default=None, help="Symbol (defaults to MT5_SYMBOL)")
    p.add_argument("--timeframe", default="M15", help="Timeframe")
    p.add_argument("--mode", default="setup", choices=["setup", "scalp"], help="Strategy mode")
    p.add_argument("--start", help="Start date (YYYY-MM-DD)")
    p.add_argument("--end", help="End date (YYYY-MM-DD)")
    p.add_argument("--equity", type=float, default=10000.0, help="Initial equity")
    p.add_argument("--oos-split", type=float, default=None, help="In-sample fraction for OOS test (e.g. 0.7)")
    p.add_argument("--walk-forward", action="store_true", help="Run rolling walk-forward evaluation")
    p.add_argument("--save", action="store_true", help="Save snapshot to database")

    p = sub.add_parser("trade-broker-connect", help="Connect to the broker")
    p.add_argument("--broker-type", default=None, choices=[b.value for b in BrokerType], help="Broker type")
    p = sub.add_parser("trade-broker-account", help="Show broker account info")

    p = sub.add_parser("trade-broker-price", help="Show live broker price")
    p.add_argument("--symbol", default=None, help="Symbol")

    p = sub.add_parser("trade-broker-positions", help="Show open positions")
    p.add_argument("--symbol", default=None, help="Filter by symbol")

    p = sub.add_parser("trade-auto-mode", help="Enable/disable autonomous trading mode")
    p.add_argument("--enable", action="store_true", help="Enable autonomous mode")
    p.add_argument("--disable", action="store_true", help="Disable autonomous mode")

    p = sub.add_parser("trade-dashboard", help="Start the BULLIONYX trading dashboard web server")
    p.add_argument("--host", default="127.0.0.1", help="Host to bind")
    p.add_argument("--port", type=int, default=8001, help="Port to bind")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    setup_logging(args.log_level)
    settings = get_settings()

    if args.command == "init-db":
        init_db()
        count = register_sources(args.sources)
        print(json.dumps({"database": "ready", "registered_sources": count}, indent=2))

    elif args.command == "discover":
        async def go():
            engine = DiscoveryEngine(args.sources)
            return await engine.discover(args.per_source_limit, not args.no_scholarly)
        candidates = asyncio.run(go())
        _export_candidates(args.out, candidates)
        print(json.dumps({"discovered": len(candidates), "output": str(args.out)}, indent=2))

    elif args.command == "crawl":
        init_db()
        candidates = _load_candidates(args.candidates)
        result = asyncio.run(
            AcquisitionCrawler(args.sources).run(
                candidates, args.limit or settings.max_documents_per_run
            )
        )
        acquisition_report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "candidate_file": str(args.candidates),
            "candidate_count": len(candidates),
            "run": result,
            "corpus": stats(),
            "rights_policy": (
                "All acquired and metadata-only records remain pending human rights review. "
                "Open-access status is not treated as a reuse licence."
            ),
            "next_step": (
                "Index all non-duplicate records with at least 150 characters of extracted "
                "text or abstract. Source and review fields remain attached as provenance."
            ),
        }
        json_dump(args.report_out, acquisition_report)
        print(json.dumps({
            "run": result,
            "report": str(args.report_out),
            "corpus": acquisition_report["corpus"],
        }, indent=2, default=str))

    elif args.command == "harvest":
        init_db()
        register_sources(args.sources)

        async def harvest():
            from .acquisition_queue import enqueue_candidates

            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text("", encoding="utf-8")
            checkpointed_candidates = 0
            queued_candidates = 0

            def checkpoint(batch: list[Candidate]) -> None:
                nonlocal checkpointed_candidates, queued_candidates
                queued_candidates += enqueue_candidates(batch)
                with args.out.open("a", encoding="utf-8") as handle:
                    for candidate in batch:
                        handle.write(json.dumps(asdict(candidate), ensure_ascii=False) + "\n")
                checkpointed_candidates += len(batch)

            discovery = DiscoveryEngine(args.sources)
            candidates = await discovery.discover(
                args.per_source_limit,
                not args.no_scholarly,
                on_batch=checkpoint,
            )
            crawler = AcquisitionCrawler(args.sources)
            batches = []
            first_batch = True
            while True:
                corpus_before = stats()
                current_pdfs = int(corpus_before.get("pdfs_acquired", 0))
                if current_pdfs >= args.target_pdfs:
                    break
                batch = await crawler.run(
                    candidates if first_batch else [],
                    args.batch_size,
                )
                first_batch = False
                batches.append(batch)
                corpus_after = stats()
                qstats = batch.get("queue") or {}
                print(json.dumps({
                    "batch": len(batches),
                    "attempted": batch.get("attempted", 0),
                    "pdfs_acquired": corpus_after.get("pdfs_acquired", 0),
                    "target_pdfs": args.target_pdfs,
                    "queue": qstats,
                }, default=str), flush=True)
                if batch.get("attempted", 0) == 0 or (
                    qstats.get("pending", 0) == 0 and qstats.get("retry_due", 0) == 0
                ):
                    break
            final_corpus = stats()
            from .acquisition_queue import queue_stats
            return {
                "discovered": len(candidates),
                "checkpointed_candidates": checkpointed_candidates,
                "queued_candidates": queued_candidates,
                "candidate_file": str(args.out),
                "batches": len(batches),
                "batch_totals": {
                    key: sum(int(batch.get(key, 0)) for batch in batches)
                    for key in (
                        "attempted", "acquired", "metadata_only", "duplicates",
                        "needs_ocr", "failed", "skipped", "discovered_pdf_links",
                    )
                },
                "pdfs_acquired": final_corpus.get("pdfs_acquired", 0),
                "target_pdfs": args.target_pdfs,
                "remaining_to_target": max(0, args.target_pdfs - int(final_corpus.get("pdfs_acquired", 0))),
                "queue": queue_stats(),
                "corpus": final_corpus,
            }

        print(json.dumps(asyncio.run(harvest()), indent=2, default=str))

    elif args.command == "queue-status":
        init_db()
        from .acquisition_queue import queue_stats
        print(json.dumps(queue_stats(), indent=2))

    elif args.command == "queue-retry-failed":
        init_db()
        from .acquisition_queue import retry_permanent_failures, queue_stats
        count = retry_permanent_failures(args.limit)
        print(json.dumps({"requeued": count, "queue": queue_stats()}, indent=2))

    elif args.command == "import-candidates":
        candidates = _import_candidate_csv(args.csv_file)
        _export_candidates(args.out, candidates)
        print(json.dumps({"imported": len(candidates), "output": str(args.out)}, indent=2))

    elif args.command == "run":
        init_db()
        register_sources(args.sources)
        async def pipeline():
            discovery = DiscoveryEngine(args.sources)
            candidates = await discovery.discover(args.per_source_limit, not args.no_scholarly)
            candidates = candidates[:args.limit]
            result = await AcquisitionCrawler(args.sources).run(candidates, args.limit)
            return candidates, result
        candidates, crawl_result = asyncio.run(pipeline())
        _export_candidates(Path("data/reports/last_run_candidates.jsonl"), candidates)
        index_result = {"skipped": True}
        if not args.skip_index:
            index_result = index_documents(limit=max(args.limit, 1))
        report = write_report(Path("data/reports/corpus_report.json"))
        print(json.dumps({"discovered": len(candidates), "crawl": crawl_result, "index": index_result, "stats": report}, indent=2, default=str))

    elif args.command == "ingest-local":
        init_db()
        print(json.dumps(ingest_local_folder(args.folder, recursive=not args.no_recursive), indent=2))

    elif args.command == "index":
        init_db()
        if not args.index_all:
            print(json.dumps(index_documents(args.limit), indent=2))
        else:
            if not 1 <= args.batch_size <= 1000:
                raise SystemExit("--batch-size must be between 1 and 1000")
            totals = {
                "documents_indexed": 0,
                "chunks_indexed": 0,
                "vectorized_chunks": 0,
                "documents_seen": 0,
                "batches": 0,
            }
            while True:
                batch = index_documents(args.batch_size)
                totals["batches"] += 1
                for key in ("documents_indexed", "chunks_indexed", "vectorized_chunks", "documents_seen"):
                    totals[key] += int(batch.get(key, 0))
                print(json.dumps({
                    "batch": totals["batches"],
                    "documents_indexed": batch.get("documents_indexed", 0),
                    "chunks_indexed": batch.get("chunks_indexed", 0),
                    "vectorized_chunks": batch.get("vectorized_chunks", 0),
                    "documents_seen": batch.get("documents_seen", 0),
                    "totals": totals,
                }), flush=True)
                if (
                    int(batch.get("documents_seen", 0)) < args.batch_size
                    or int(batch.get("documents_indexed", 0)) == 0
                ):
                    break
            print(json.dumps({"index_complete": True, **totals}, indent=2))

    elif args.command == "vectorize":
        init_db()
        if not 1 <= args.batch_size <= 256:
            raise SystemExit("--batch-size must be between 1 and 256")
        from .pipeline import vectorize_chunks
        print(json.dumps(vectorize_chunks(args.batch_size, args.limit), indent=2))

    elif args.command == "export-review":
        init_db()
        count = export_review_csv(args.out, args.limit)
        print(json.dumps({"exported": count, "path": str(args.out)}, indent=2))

    elif args.command == "import-review":
        init_db()
        print(json.dumps(import_review_csv(args.csv_file), indent=2))

    elif args.command == "report":
        init_db()
        print(json.dumps(write_report(args.out), indent=2, default=str))

    elif args.command == "stats":
        init_db()
        print(json.dumps(stats(), indent=2))

    elif args.command == "ask":
        print(json.dumps(answer(args.question, args.top_k), indent=2, default=str))

    elif args.command == "rag-eval":
        # Retrieval evaluation is read-only; schema initialization is unnecessary.
        report = evaluate_retrieval(args.dataset, args.top_k)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps(report, indent=2, default=str))
        print(f"\\nSaved retrieval evaluation to {args.out}")

    elif args.command == "market-sync":
        init_db()
        from .market_intelligence import run_market_sync
        report = asyncio.run(run_market_sync(
            start_date=args.start_date,
            include_news=not args.no_news,
            include_cot=not args.no_cot,
            include_price=not args.no_price,
        ))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps(report, indent=2, default=str))
        print(f"\\nSaved Stage 2 market sync report to {args.out}")

    elif args.command == "market-status":
        init_db()
        from .market_intelligence import market_status
        print(json.dumps(market_status(), indent=2, default=str))

    elif args.command == "serve":
        import uvicorn
        uvicorn.run("gie.api:app", host=args.host, port=args.port, reload=False)

    # -------- BULLIONYX trading command handlers --------
    elif args.command == "trade-dry-run":
        if settings.broker_type != "mt5_demo":
            raise SystemExit("trade-dry-run is restricted to BROKER_TYPE=mt5_demo")
        from .trading.dry_run import DryRunEngine
        journal = TradeJournal()
        report = asyncio.run(
            DryRunEngine(journal=journal, settings=settings).run(
                symbol=args.symbol or settings.mt5_symbol,
                mode=args.mode,
            )
        )
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps(report, indent=2, default=str))
        print()
        print(f"Saved read-only MT5 dry-run report to {args.out}")

    elif args.command == "trade-evaluate":
        sym = args.symbol or settings.mt5_symbol
        journal = TradeJournal()
        async def _eval():
            broker = create_broker(settings.broker_type, symbol=sym)
            engine = DecisionEngine(broker=broker, journal=journal)
            if args.mode == "both":
                props = await engine.evaluate_all(mode="both", symbol=sym, persist=True)
            else:
                st = SetupType.SCALP if args.mode == "scalp" else SetupType.SETUP
                props = [await engine.evaluate_market(setup_type=st, timeframe=args.timeframe, symbol=sym, persist=True)]
            if args.auto_approve:
                exec_engine = ExecutionEngine(broker=broker, journal=journal)
                for p in props:
                    if p.status == TradeStatus.PENDING_APPROVAL:
                        exec_engine.approve_proposal(p.proposal_id, approved_by="cli_auto")
            return props
        proposals = asyncio.run(_eval())
        def _fmt(p):
            return {
                "proposal_id": p.proposal_id,
                "symbol": p.symbol,
                "setup_type": p.setup_type.value,
                "timeframe": p.timeframe,
                "direction": p.direction.value,
                "entry_price": p.entry_price,
                "stop_loss": p.stop_loss,
                "take_profit": p.take_profit,
                "position_size_lots": p.position_size_lots,
                "risk_amount_usd": p.risk_amount_usd,
                "risk_reward_ratio": p.risk_reward_ratio,
                "confidence": p.confidence,
                "status": p.status.value,
                "invalidation": p.invalidation,
                "rejection_reason": p.rejection_reason,
                "reasoning": p.reasoning,
            }
        print(json.dumps([_fmt(p) for p in proposals] if len(proposals) > 1 else _fmt(proposals[0]), indent=2, default=str))

    elif args.command == "trade-approve":
        journal = TradeJournal()
        exec_engine = ExecutionEngine(journal=journal)
        proposal = exec_engine.approve_proposal(args.proposal_id, approved_by=args.by)
        if proposal:
            print(json.dumps({"proposal_id": proposal.proposal_id, "status": proposal.status.value, "approved_by": proposal.approved_by}, indent=2))
        else:
            print(f"Proposal {args.proposal_id} not found")

    elif args.command == "trade-reject":
        journal = TradeJournal()
        exec_engine = ExecutionEngine(journal=journal)
        proposal = exec_engine.reject_proposal(args.proposal_id, reason=args.reason, rejected_by=args.by)
        if proposal:
            print(json.dumps({"proposal_id": proposal.proposal_id, "status": proposal.status.value, "rejection_reason": proposal.rejection_reason}, indent=2))
        else:
            print(f"Proposal {args.proposal_id} not found")

    elif args.command == "trade-list":
        journal = TradeJournal()
        exec_engine = ExecutionEngine(journal=journal)
        pending = exec_engine.list_pending()
        print(json.dumps([{
            "proposal_id": p.proposal_id,
            "symbol": p.symbol,
            "setup_type": p.setup_type.value,
            "timeframe": p.timeframe,
            "direction": p.direction.value,
            "entry_price": p.entry_price,
            "stop_loss": p.stop_loss,
            "take_profit": p.take_profit,
            "position_size_lots": p.position_size_lots,
            "risk_reward_ratio": p.risk_reward_ratio,
            "confidence": p.confidence,
            "status": p.status.value,
            "reasoning": p.reasoning,
        } for p in pending], indent=2, default=str))

    elif args.command == "trade-execute":
        journal = TradeJournal()
        broker = create_broker(settings.broker_type)
        exec_engine = ExecutionEngine(broker=broker, journal=journal)
        proposal = exec_engine.get_proposal(args.proposal_id)
        if proposal is None:
            raise SystemExit(f"Proposal {args.proposal_id} not found")
        if proposal.status != TradeStatus.APPROVED:
            raise SystemExit(f"Proposal {args.proposal_id} is not approved (status={proposal.status.value})")
        record = asyncio.run(exec_engine.execute_proposal(proposal=proposal))
        print(json.dumps({
            "trade_id": record.trade_id,
            "proposal_id": record.proposal_id,
            "symbol": record.symbol,
            "direction": record.direction.value,
            "status": record.status.value,
            "entry_price": record.entry_price,
            "stop_loss": record.stop_loss,
            "take_profit": record.take_profit,
            "position_size_lots": record.position_size_lots,
            "broker_order_id": record.broker_order_id,
            "rejection_reason": record.rejection_reason,
        }, indent=2, default=str))

    elif args.command == "trade-run":
        journal = TradeJournal()
        symbols_list = (
            [s.strip() for s in args.symbols.split(",") if s.strip()]
            if getattr(args, "symbols", None)
            else ([args.symbol] if args.symbol else list(settings.mt5_symbols))
        )
        sym = symbols_list[0] if symbols_list else settings.mt5_symbol
        broker = create_broker(settings.broker_type, symbol=sym)
        runner = AutonomousTrader(
            broker=broker,
            journal=journal,
            mode=args.mode,
            symbols=symbols_list,
            poll_seconds=args.interval,
            auto_execute=not args.dry_run,
        )
        try:
            results = asyncio.run(runner.run_forever(max_cycles=args.max_cycles))
        except KeyboardInterrupt:
            runner.stop()
            results = []
        print(json.dumps({"runner": runner.status.to_dict(), "cycles": results[-5:]}, indent=2, default=str))

    elif args.command == "trade-kill-switch":
        journal = TradeJournal()
        if args.on:
            journal.set_state("emergency_shutdown", True)
        elif args.off:
            journal.set_state("emergency_shutdown", False)
        print(json.dumps({"emergency_shutdown": bool(journal.get_state("emergency_shutdown", False))}, indent=2))

    elif args.command == "trade-monitor":
        journal = TradeJournal()
        broker = create_broker(settings.broker_type)
        exec_engine = ExecutionEngine(broker=broker, journal=journal)
        records = asyncio.run(exec_engine.monitor_positions())
        print(json.dumps([{
            "trade_id": r.trade_id,
            "symbol": r.symbol,
            "status": r.status.value,
            "pnl_usd": r.pnl_usd,
            "close_price": r.close_price,
            "exit_reason": r.exit_reason,
        } for r in records], indent=2, default=str))

    elif args.command == "trade-close":
        journal = TradeJournal()
        broker = create_broker(settings.broker_type)
        exec_engine = ExecutionEngine(broker=broker, journal=journal)
        record = asyncio.run(exec_engine.close_position(args.trade_id, reason=args.reason))
        if record:
            print(json.dumps({
                "trade_id": record.trade_id,
                "status": record.status.value,
                "close_price": record.close_price,
                "pnl_usd": record.pnl_usd,
                "exit_reason": record.exit_reason,
            }, indent=2, default=str))
        else:
            print(f"Trade {args.trade_id} not found or not open")

    elif args.command == "trade-journal":
        journal = TradeJournal()
        records = asyncio.run(journal.get_all(limit=args.limit))
        if args.status:
            records = [r for r in records if r.status.value == args.status]
        print(json.dumps([{
            "trade_id": r.trade_id,
            "proposal_id": r.proposal_id,
            "symbol": r.symbol,
            "setup_type": (r.metadata or {}).get("setup_type", "setup"),
            "direction": r.direction.value,
            "status": r.status.value,
            "entry_price": r.entry_price,
            "close_price": r.close_price,
            "pnl_usd": r.pnl_usd,
            "position_size_lots": r.position_size_lots,
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "closed_at": r.closed_at.isoformat() if r.closed_at else None,
            "exit_reason": r.exit_reason,
            "rejection_reason": r.rejection_reason,
        } for r in records], indent=2, default=str))

    elif args.command == "trade-performance":
        journal = TradeJournal()
        start = datetime.fromisoformat(args.start) if args.start else None
        end = datetime.fromisoformat(args.end) if args.end else None
        metrics = asyncio.run(journal.compute_metrics(period_start=start, period_end=end))
        if args.save:
            journal.save_snapshot(metrics)
        print(json.dumps(metrics.to_dict(), indent=2))

    elif args.command == "trade-backtest":
        sym = args.symbol or settings.mt5_symbol
        bt = BacktestEngine(
            symbol=sym,
            timeframe=args.timeframe,
            setup_type=args.mode,
            initial_equity=args.equity,
            commission_per_lot=settings.backtest_commission_per_lot,
            slippage_points=settings.backtest_slippage_points,
            spread_points=settings.backtest_spread_points,
        )
        candles = None
        async def _get_bars():
            broker = create_broker(settings.broker_type, symbol=sym)
            try:
                await broker.connect()
                return await broker.get_candles(sym, args.timeframe, count=500)
            except Exception:
                return []
            finally:
                await broker.disconnect()
        bars = asyncio.run(_get_bars())
        if len(bars) >= 130:
            candles = bars
        if args.walk_forward:
            print(json.dumps(bt.run_walk_forward(candles=candles), indent=2, default=str))
        elif args.oos_split is not None:
            res = bt.run_out_of_sample(candles=candles, train_ratio=args.oos_split)
            print(json.dumps({
                "in_sample": res["in_sample"].to_dict(),
                "out_of_sample": res["out_of_sample"].to_dict(),
            }, indent=2))
        else:
            metrics = bt.run(start_date=args.start, end_date=args.end, candles=candles)
            if args.save:
                TradeJournal().save_snapshot(metrics)
            print(json.dumps(metrics.to_dict(), indent=2))

    elif args.command == "trade-broker-connect":
        async def _conn():
            bt = BrokerType(args.broker_type or settings.broker_type)
            broker = create_broker(bt)
            await broker.connect()
            ok = await broker.is_connected()
            await broker.disconnect()
            return {"broker_type": bt.value, "connected": ok}
        print(json.dumps(asyncio.run(_conn()), indent=2))

    elif args.command == "trade-broker-account":
        async def _acct():
            broker = create_broker(settings.broker_type)
            await broker.connect()
            try:
                acc = await broker.get_account()
                return {
                    "login": acc.login,
                    "balance": acc.balance,
                    "equity": acc.equity,
                    "margin": acc.margin,
                    "free_margin": acc.free_margin,
                    "margin_level": acc.margin_level,
                    "currency": acc.currency,
                    "leverage": acc.leverage,
                    "server": acc.server,
                    "trade_allowed": acc.trade_allowed,
                }
            finally:
                await broker.disconnect()
        print(json.dumps(asyncio.run(_acct()), indent=2))

    elif args.command == "trade-broker-price":
        sym = args.symbol or settings.mt5_symbol
        async def _px():
            broker = create_broker(settings.broker_type, symbol=sym)
            await broker.connect()
            try:
                px = await broker.get_price(sym)
                spec = await broker.get_instrument_spec(sym)
                return {
                    "symbol": px.symbol,
                    "bid": px.bid,
                    "ask": px.ask,
                    "spread_price": px.spread_price,
                    "spread_points": px.spread_points,
                    "mid": px.mid,
                    "timestamp": px.timestamp.isoformat(),
                    "spec": {
                        "digits": spec.digits,
                        "point": spec.point,
                        "min_lot": spec.min_lot,
                        "max_lot": spec.max_lot,
                        "lot_step": spec.lot_step,
                        "contract_size": spec.contract_size,
                    },
                }
            finally:
                await broker.disconnect()
        print(json.dumps(asyncio.run(_px()), indent=2))

    elif args.command == "trade-broker-positions":
        async def _pos():
            broker = create_broker(settings.broker_type)
            await broker.connect()
            try:
                positions = await broker.get_positions(symbol=args.symbol)
                return [{
                    "ticket": p.ticket,
                    "symbol": p.symbol,
                    "type": p.type,
                    "volume": p.volume,
                    "price_open": p.price_open,
                    "price_current": p.price_current,
                    "profit": p.profit,
                    "sl": p.sl,
                    "tp": p.tp,
                } for p in positions]
            finally:
                await broker.disconnect()
        print(json.dumps(asyncio.run(_pos()), indent=2, default=str))

    elif args.command == "trade-auto-mode":
        journal = TradeJournal()
        exec_engine = ExecutionEngine(journal=journal)
        if args.enable:
            exec_engine.enable_auto_mode()
            print("Autonomous mode ENABLED")
        elif args.disable:
            exec_engine.disable_auto_mode()
            print("Autonomous mode DISABLED")
        else:
            print(f"Autonomous mode: {'ENABLED' if exec_engine.is_auto_mode() else 'DISABLED'}")

    elif args.command == "trade-dashboard":
        import uvicorn
        from .trading.dashboard import dashboard_app
        print(f"Starting BULLIONYX dashboard at http://{args.host}:{args.port}/")
        uvicorn.run(dashboard_app, host=args.host, port=args.port, reload=False)

