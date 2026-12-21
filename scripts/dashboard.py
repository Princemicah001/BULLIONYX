#!/usr/bin/env python3
"""Read-only live dashboard for BULLIONYX corpus processing.

The dashboard opens a separate PostgreSQL connection for SELECT-only snapshots.
It never writes to documents, chunks, queues, or indexing state.

Run from the repository root:
    .venv/bin/python scripts/dashboard.py
Open http://127.0.0.1:8050
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import psycopg
from psycopg.rows import dict_row

from gie.config import get_settings
try:
    from .chat_ui import CHAT_HTML
except ImportError:
    from chat_ui import CHAT_HTML

from gie.rag import answer as rag_answer

HOST = "127.0.0.1"
PORT = 8050
REFRESH_SECONDS = 3
TARGET_PDFS = 3000
class Store:
    """Thread-safe read-only snapshots and a smoothed indexing throughput."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self._last_progress_indexed: int | None = None
        self._last_progress_time: float | None = None
        self._rate_per_sec = 0.0

    def refresh(self) -> dict[str, Any]:
        settings = get_settings()
        with psycopg.connect(
            settings.database_url, row_factory=dict_row, connect_timeout=4
        ) as conn:
            # Enforce read-only at the database transaction level, not merely by
            # convention. Dashboard polling cannot mutate the corpus.
            conn.execute("SET TRANSACTION READ ONLY")
            row = conn.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM sources WHERE is_enabled) AS sources,
                  (SELECT COUNT(*) FROM documents) AS documents,
                  (SELECT COUNT(DISTINCT sha256) FROM documents
                    WHERE content_type='application/pdf' AND file_path IS NOT NULL
                      AND sha256 IS NOT NULL AND status <> 'duplicate'
                      AND COALESCE(metadata->>'pdf_validation','legacy_unverified') <> 'failed'
                  ) AS pdfs_acquired,
                  (SELECT COUNT(*) FROM documents
                    WHERE extracted_text IS NOT NULL AND length(extracted_text) >= 150
                  ) AS extracted_docs,
                  (SELECT COUNT(*) FROM documents d
                    WHERE d.status <> 'duplicate'
                      AND COALESCE(d.content_type, '') <> 'duplicate_reference'
                      AND NULLIF(BTRIM(d.canonical_url), '') IS NOT NULL
                      AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                  ) AS index_eligible,
                  (SELECT COUNT(*) FROM documents WHERE status='indexed') AS indexed,
                  (SELECT COUNT(*) FROM chunks) AS chunks,
                  (SELECT COUNT(*) FROM documents WHERE status='needs_ocr') AS needs_ocr,
                  (SELECT COUNT(*) FROM documents WHERE status IN ('error','failed')) AS errors,
                  (SELECT COUNT(*) FROM documents WHERE status='failed') AS failed,
                  (SELECT COUNT(*) FROM documents WHERE status='duplicate') AS duplicates,
                  (SELECT COUNT(*) FROM documents
                     WHERE (extracted_text IS NULL OR length(btrim(extracted_text)) < 150)
                       AND (abstract IS NULL OR btrim(abstract) = '')
                 ) AS metadata_only,
                  (SELECT MAX(updated_at) FROM documents) AS last_document_update
                """,
                (),
            ).fetchone()
            data = dict(row or {})

            bands = conn.execute(
                """
                SELECT score_band, COUNT(*) AS n
                FROM documents
                WHERE content_type='application/pdf' AND extracted_text IS NOT NULL
                GROUP BY score_band
                ORDER BY CASE score_band
                  WHEN 'A — high priority' THEN 1
                  WHEN 'B — useful candidate' THEN 2
                  WHEN 'C — low priority' THEN 3
                  WHEN 'D — weak candidate' THEN 4 ELSE 5 END
                """
            ).fetchall()
            data["bands"] = [dict(item) for item in bands]

            domains = conn.execute(
                """
                SELECT COALESCE(metadata->>'source_domain','unknown') AS domain,
                       COUNT(*) AS n,
                       ROUND(AVG(score_total)::numeric, 1) AS avg_score
                FROM documents
                WHERE content_type='application/pdf' AND extracted_text IS NOT NULL
                GROUP BY 1 ORDER BY n DESC LIMIT 8
                """
            ).fetchall()
            data["top_domains"] = [dict(item) for item in domains]

        now = time.monotonic()
        indexed = int(data.get("indexed") or 0)
        with self._lock:
            if self._last_progress_indexed is None:
                self._last_progress_indexed = indexed
                self._last_progress_time = now
            elif indexed < self._last_progress_indexed:
                # An index rebuild/reset invalidates the previous throughput sample.
                self._last_progress_indexed = indexed
                self._last_progress_time = now
                self._rate_per_sec = 0.0
            elif indexed > self._last_progress_indexed:
                # Measure from the last observed commit, not the last 3-second poll.
                # This prevents long indexing batches from artificially driving
                # the estimated throughput toward zero between database commits.
                elapsed = now - (self._last_progress_time or now)
                delta = indexed - self._last_progress_indexed
                if elapsed > 0:
                    instant = delta / elapsed
                    self._rate_per_sec = (
                        instant if self._rate_per_sec <= 0
                        else 0.30 * instant + 0.70 * self._rate_per_sec
                    )
                self._last_progress_indexed = indexed
                self._last_progress_time = now

            # Do not present an old throughput sample as live after a prolonged pause.
            if (
                self._last_progress_time is not None
                and now - self._last_progress_time > 300
            ):
                self._rate_per_sec = 0.0
            rate = self._rate_per_sec

        eligible = int(data.get("index_eligible") or 0)
        indexed_total = indexed + eligible
        remaining = eligible
        eta_seconds = remaining / rate if rate > 0 and remaining > 0 else (0 if remaining == 0 else None)

        data["target_pdfs"] = TARGET_PDFS
        data["progress_pct"] = round(
            min(100.0, int(data.get("pdfs_acquired") or 0) / TARGET_PDFS * 100), 1
        )
        data["index_total"] = indexed_total
        data["index_remaining"] = remaining
        data["index_progress_pct"] = round(
            indexed / indexed_total * 100, 1
        ) if indexed_total else 0.0
        data["index_rate_per_min"] = round(rate * 60, 1)
        data["eta_seconds"] = eta_seconds
        data["eta_human"] = self._format_eta(eta_seconds)
        data["updated_at"] = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        data["updated_date"] = datetime.now(timezone.utc).strftime("%b %d, %Y")
        data["last_document_update"] = (
            data["last_document_update"].isoformat()
            if data.get("last_document_update") else None
        )

        with self._lock:
            self._data = dict(data)
        return data

    @staticmethod
    def _format_eta(seconds: float | None) -> str:
        if seconds is None:
            return "Calculating…"
        if seconds <= 0:
            return "Complete"
        total = int(seconds)
        days, total = divmod(total, 86400)
        hours, total = divmod(total, 3600)
        minutes, _ = divmod(total, 60)
        if days:
            return f"{days}d {hours}h"
        if hours:
            return f"{hours}h {minutes}m"
        if minutes:
            return f"{minutes}m"
        return f"{max(1, total)}s"


store = Store()


def escape(value: Any) -> str:
    return (
        str(value).replace("&", "&amp;").replace("<", "&lt;")
        .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")
    )


CSS = """
:root{color-scheme:light;--bg:#f5f5f7;--surface:#fff;--ink:#1d1d1f;--muted:#86868b;--line:#e5e5ea;--blue:#007aff;--green:#30b45a;--orange:#d88918;--red:#e5484d;--radius:20px}
*{box-sizing:border-box}html{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
body{margin:0;background:var(--bg);color:var(--ink);padding:34px 24px 64px}.shell{max-width:1240px;margin:auto}
header{display:flex;align-items:center;justify-content:space-between;gap:20px;margin-bottom:30px}
.brandline{display:flex;align-items:center;gap:11px}.mark{width:34px;height:34px;border-radius:11px;background:#111;color:#fff;display:grid;place-items:center;font-size:15px;font-weight:750;letter-spacing:-1px}
h1{font-size:23px;line-height:1.1;letter-spacing:-.7px;margin:0;font-weight:720}.subtitle{font-size:12px;color:var(--muted);margin-top:5px}
.header-right{display:flex;align-items:center;gap:12px}.live{display:flex;align-items:center;gap:8px;color:#248b49;font-size:12px;font-weight:650;background:#eaf7ee;border:1px solid #d6efdd;padding:8px 12px;border-radius:999px}.pulse{width:7px;height:7px;background:var(--green);border-radius:50%;animation:pulse 1.8s infinite}
.refresh{border:1px solid var(--line);background:#fff;border-radius:999px;padding:9px 14px;font:600 12px inherit;color:var(--ink);cursor:pointer;transition:transform .18s,box-shadow .18s}.refresh:hover{transform:translateY(-1px);box-shadow:0 5px 15px #0000000d}.chat-link{border:0;background:#171719;color:#fff;border-radius:999px;padding:9px 14px;font:600 12px inherit;text-decoration:none;transition:transform .18s,background .18s}.chat-link:hover{background:#343438;transform:translateY(-1px)}
.section-head{display:flex;justify-content:space-between;align-items:end;margin:0 2px 13px}.section-head h2{font-size:14px;letter-spacing:-.2px;margin:0;font-weight:700}.section-head p{font-size:11px;color:var(--muted);margin:4px 0 0}
.grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:20px}
.metric{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:18px 19px;min-height:118px;box-shadow:0 4px 18px #00000005;animation:rise .45s both;transition:transform .2s,border-color .2s}.metric:hover{transform:translateY(-2px);border-color:#c9c9d0}
.metric-label{font-size:11px;color:var(--muted);font-weight:650;letter-spacing:.035em;text-transform:uppercase}.metric-value{font-size:31px;font-weight:730;letter-spacing:-1.1px;margin-top:13px;line-height:1}.metric-note{font-size:11px;color:var(--muted);margin-top:7px}
.hero{background:var(--surface);border:1px solid var(--line);border-radius:24px;padding:24px;margin:0 0 20px;box-shadow:0 8px 30px #00000006}
.hero-top{display:flex;justify-content:space-between;align-items:start;gap:24px}.eyebrow{font-size:11px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.07em}.eta{font-size:35px;letter-spacing:-1.3px;font-weight:760;margin-top:7px}.eta-note{font-size:12px;color:var(--muted);margin-top:5px}.rate{text-align:right}.rate strong{display:block;font-size:19px;letter-spacing:-.4px}.rate span{font-size:11px;color:var(--muted)}
.progress-block{margin-top:22px}.progress-label{display:flex;justify-content:space-between;gap:12px;font-size:11px;margin-bottom:8px}.progress-label span{color:var(--muted)}.progress-label strong{font-weight:680}
.track{height:8px;border-radius:99px;background:#ececf0;overflow:hidden}.fill{height:100%;width:0;border-radius:99px;background:var(--blue);transition:width .8s cubic-bezier(.2,.7,.2,1)}.fill.green{background:var(--green)}
.two-col{display:grid;grid-template-columns:1fr 1fr;gap:14px}.panel{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);padding:20px;min-width:0}.panel h2{font-size:13px;margin:0 0 15px;font-weight:700;letter-spacing:-.1px}
table{width:100%;border-collapse:collapse;font-size:12px}th{text-align:left;color:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.06em;font-weight:700;padding:9px 7px;border-bottom:1px solid var(--line)}td{padding:11px 7px;border-bottom:1px solid #f1f1f4}tr:last-child td{border-bottom:0}td:last-child,th:last-child{text-align:right}.empty{padding:22px 8px;text-align:center;color:var(--muted);font-size:12px}
.footer{display:flex;justify-content:space-between;gap:12px;color:var(--muted);font-size:10px;padding:16px 3px 0}.error{display:none;background:#fff0ef;color:#b42318;border:1px solid #ffd5d2;border-radius:12px;padding:11px 14px;font-size:12px;margin-bottom:15px}
@keyframes pulse{50%{opacity:.45;box-shadow:0 0 0 5px #30b45a18}}@keyframes rise{from{opacity:0;transform:translateY(7px)}to{opacity:1;transform:translateY(0)}}
@media(max-width:900px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}@media(max-width:620px){body{padding:22px 14px 40px}header{align-items:flex-start}.header-right{gap:7px}.live{padding:7px 9px}.refresh{padding:8px 10px}.subtitle{max-width:230px}.grid{gap:9px}.metric{padding:15px;min-height:105px}.metric-value{font-size:26px}.hero{padding:19px}.eta{font-size:29px}.two-col{grid-template-columns:1fr}.footer{flex-direction:column}}
@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.01ms!important;animation-iteration-count:1!important;scroll-behavior:auto!important;transition-duration:.01ms!important}}
"""

JS = """
const REFRESH_MS=__REFRESH_MS__;let busy=false;
const fmt=n=>Number(n||0).toLocaleString();
function put(id,value){const el=document.getElementById(id);if(el)el.textContent=value}
function progress(id,pct,label){const n=Math.max(0,Math.min(100,Number(pct)||0));const bar=document.getElementById(id);if(bar)bar.style.width=n+'%';put(id+'-label',label)}
function table(id,rows,cols){const el=document.getElementById(id);if(!el)return;el.replaceChildren();if(!rows.length){const p=document.createElement('div');p.className='empty';p.textContent='No data available yet';el.appendChild(p);return}const t=document.createElement('table'),head=document.createElement('thead'),hr=document.createElement('tr');cols.forEach(c=>{const th=document.createElement('th');th.textContent=c.label;hr.appendChild(th)});head.appendChild(hr);t.appendChild(head);const body=document.createElement('tbody');rows.forEach(row=>{const tr=document.createElement('tr');cols.forEach(c=>{const td=document.createElement('td');const v=row[c.key];td.textContent=v==null?'—':c.number?fmt(v):String(v);tr.appendChild(td)});body.appendChild(tr)});t.appendChild(body);el.appendChild(t)}
async function load(){if(busy)return;busy=true;try{const res=await fetch('/api/stats',{cache:'no-store'});if(!res.ok)throw new Error('Database snapshot unavailable ('+res.status+')');const d=await res.json();['sources','documents','pdfs_acquired','extracted_docs','indexed','chunks','index_eligible','metadata_only'].forEach(k=>put(k,fmt(d[k])));put('eta',d.eta_human||'Calculating…');put('rate',Number(d.index_rate_per_min||0).toFixed(1)+' documents / min');put('remaining',fmt(d.index_remaining)+' remaining');put('updated',d.updated_at||'—');put('progress-harvest',Number(d.progress_pct||0).toFixed(1)+'%');put('progress-index',Number(d.index_progress_pct||0).toFixed(1)+'%');progress('harvest-fill',d.progress_pct,fmt(d.pdfs_acquired)+' / '+fmt(d.target_pdfs)+' PDFs');progress('index-fill',d.index_progress_pct,fmt(d.indexed)+' / '+fmt(d.index_total)+' documents');table('bands',d.bands||[],[{key:'score_band',label:'Score band'},{key:'n',label:'Documents',number:true}]);table('domains',d.top_domains||[],[{key:'domain',label:'Source domain'},{key:'n',label:'Documents',number:true},{key:'avg_score',label:'Avg. score',number:true}]);document.getElementById('error').style.display='none';document.getElementById('live-label').textContent='Live · read only'}catch(e){document.getElementById('error').style.display='block';document.getElementById('error').textContent=e.message;document.getElementById('live-label').textContent='Connection issue'}finally{busy=false}}
load();setInterval(load,REFRESH_MS);
"""

def page(data: dict[str, Any]) -> str:
    def number(key: str) -> str:
        return f"{int(data.get(key) or 0):,}"

    cards = [
        ("sources", "Sources", "Enabled in registry"),
        ("documents", "Documents", "All stored records"),
        ("pdfs_acquired", "PDFs acquired", "Validated PDF files"),
        ("extracted_docs", "Text extracted", "Usable extracted text"),
        ("indexed", "Indexed", "Documents text-indexed"),
        ("chunks", "Chunks", "Searchable text passages"),
        ("index_eligible", "Awaiting index", "Non-duplicate records"),
        ("metadata_only", "Metadata only", "Bibliographic leads"),
    ]
    card_html = "".join(
        f'<article class="metric" style="animation-delay:{i*35}ms">'
        f'<div class="metric-label">{label}</div><div class="metric-value" id="{key}">{number(key)}</div>'
        f'<div class="metric-note">{note}</div></article>'
        for i, (key, label, note) in enumerate(cards)
    )
    bands = data.get("bands") or []
    domains = data.get("top_domains") or []

    def initial_table(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> str:
        if not rows:
            return '<div class="empty">No data available yet</div>'
        out = '<table><thead><tr>'
        for key in keys:
            out += f'<th>{escape(key)}</th>'
        out += '</tr></thead><tbody>'
        for row in rows:
            out += '<tr>'
            for key in keys:
                value = row.get(key)
                out += f'<td>{escape(value if value is not None else "—")}</td>'
            out += '</tr>'
        return out + '</tbody></table>'

    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#f5f5f7"><title>BULLIONYX · Corpus Monitor</title><style>{CSS}</style></head>
<body><main class="shell">
<header><div><div class="brandline"><div class="mark">B</div><h1>BULLIONYX</h1></div><div class="subtitle">Gold Intelligence Engine · Corpus operations</div></div>
<div class="header-right"><div class="live"><span class="pulse"></span><span id="live-label">Live · read only</span></div><a class="chat-link" href="/chat">Research chat ↗</a><button class="refresh" onclick="load()">Refresh</button></div></header>
<div class="error" id="error"></div>
<div class="section-head"><div><h2>Processing overview</h2><p>Live database snapshot · refreshed every {REFRESH_SECONDS} seconds</p></div><div class="subtitle" id="updated">{escape(data.get('updated_at','—'))}</div></div>
<section class="grid">{card_html}</section>
<section class="hero">
<div class="hero-top"><div><div class="eyebrow">Estimated indexing time remaining</div><div class="eta" id="eta">{escape(data.get('eta_human','Calculating…'))}</div><div class="eta-note" id="remaining">{number('index_eligible')} documents remaining</div></div>
<div class="rate"><strong id="rate">{float(data.get('index_rate_per_min') or 0):.1f} documents / min</strong><span>Rolling throughput estimate</span></div></div>
<div class="progress-block"><div class="progress-label"><span>PDF acquisition target</span><strong id="progress-harvest">{float(data.get('progress_pct') or 0):.1f}%</strong></div><div class="track"><div class="fill green" id="harvest-fill" style="width:{float(data.get('progress_pct') or 0):.1f}%"></div></div><div class="progress-label" style="margin-top:17px"><span>Chunking &amp; full-text indexing</span><strong id="progress-index">{float(data.get('index_progress_pct') or 0):.1f}%</strong></div><div class="track"><div class="fill" id="index-fill" style="width:{float(data.get('index_progress_pct') or 0):.1f}%"></div></div>
<div class="progress-label" style="margin-top:8px"><span id="harvest-fill-label">{number('pdfs_acquired')} / {TARGET_PDFS} PDFs</span><span id="index-fill-label">{number('indexed')} / {number('index_total')} documents</span></div></div>
</section>
<section class="two-col"><article class="panel"><h2>Score distribution</h2><div id="bands">{initial_table(bands,('score_band','n'))}</div></article>
<article class="panel"><h2>Leading source domains</h2><div id="domains">{initial_table(domains,('domain','n','avg_score'))}</div></article></section>
<footer class="footer"><span>Read-only monitoring · no ingestion or indexing controls</span><span>Database updates are observed, never initiated, by this dashboard.</span></footer>
</main><script>{JS.replace("__REFRESH_MS__",str(REFRESH_SECONDS*1000))}</script></body></html>"""
    return html


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != "/api/chat":
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 65536:
                raise ValueError("Request body must be between 1 byte and 64 KB.")
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("JSON body must be an object.")
            question = str(payload.get("question") or "").strip()
            if len(question) < 5 or len(question) > 4000:
                raise ValueError("Question must contain 5 to 4,000 characters.")
            top_k = max(1, min(int(payload.get("top_k") or 8), 20))
            raw_history = payload.get("history") or []
            if not isinstance(raw_history, list):
                raise ValueError("History must be a list.")
            history = []
            for item in raw_history[-8:]:
                if not isinstance(item, dict):
                    continue
                role = item.get("role")
                content = str(item.get("content") or "").strip()
                if role in {"user", "assistant"} and content:
                    history.append({"role": role, "content": content[:3000]})
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            body = json.dumps({"error": str(exc)}).encode("utf-8")
            self._send(400, body, "application/json; charset=utf-8")
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(event: dict[str, Any]) -> None:
            data = json.dumps(event, ensure_ascii=False, default=str).encode("utf-8") + b"\n"
            chunk = f"{len(data):X}\r\n".encode("ascii") + data + b"\r\n"
            self.wfile.write(chunk)
            self.wfile.flush()

        streamed = False
        try:
            def on_token(piece: str) -> None:
                nonlocal streamed
                streamed = True
                emit({"type": "token", "text": piece})

            result = rag_answer(
                question,
                top_k=top_k,
                history=history,
                on_token=on_token,
            )
            if not streamed and result.get("answer"):
                emit({"type": "token", "text": result["answer"]})
            emit({"type": "done", "result": result})
        except Exception as exc:
            emit({"type": "error", "message": f"Research request failed: {exc}"})
        finally:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self) -> None:
        if self.path in {"/chat", "/chat/"}:
            self._send(200, CHAT_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if self.path == "/":
            with store._lock:
                snapshot = dict(store._data)
            self._send(200, page(snapshot).encode("utf-8"), "text/html; charset=utf-8")
            return
        if self.path == "/api/stats":
            try:
                snapshot = store.refresh()
                body = json.dumps(snapshot, default=str).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            except Exception as exc:
                body = json.dumps({"error": "Database snapshot failed", "detail": str(exc)}).encode("utf-8")
                self._send(503, body, "application/json; charset=utf-8")
            return
        if self.path == "/api/health":
            self._send(200, b'{"ok":true,"read_only":true}', "application/json")
            return
        self._send(404, b"not found", "text/plain; charset=utf-8")


def main() -> None:
    # Warm the snapshot so the first HTML response is populated immediately.
    data = store.refresh()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"BULLIONYX dashboard: http://{HOST}:{PORT}")
    print(
        f"PDFs={data.get('pdfs_acquired', 0)} extracted={data.get('extracted_docs', 0)} "
        f"indexed={data.get('indexed', 0)} chunks={data.get('chunks', 0)} "
        f"ETA={data.get('eta_human', 'Calculating…')}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
