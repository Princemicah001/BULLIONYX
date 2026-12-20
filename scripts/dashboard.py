#!/usr/bin/env python3
"""Apple-style dashboard for the Gold Intelligence corpus.

Read-only: connects to the same PostgreSQL DB and only runs SELECT queries,
so it cannot affect ingestion, indexing, or the main project.

Run:

    .venv/bin/python scripts/dashboard.py

Then open http://127.0.0.1:8050

Requires only: psycopg (already installed).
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

PORT = 8050
REFRESH_SECONDS = 3
TARGET_PDFS = 3000


# --------------------------------------------------------------------------- #
# Data layer (read-only)
# --------------------------------------------------------------------------- #
class Store:
    """In-memory cache with a rolling index-rate estimate for ETA."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[str, Any] = {}
        self._last_indexed: int | None = None
        self._last_time: float | None = None
        self._rate_per_sec: float = 0.0

    def refresh(self) -> dict[str, Any]:
        settings = get_settings()
        with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
            cur = conn.cursor()
            row = cur.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM sources WHERE is_enabled) AS sources,
                    (SELECT COUNT(*) FROM documents) AS documents,
                    (SELECT COUNT(DISTINCT sha256) FROM documents
                        WHERE content_type='application/pdf' AND file_path IS NOT NULL
                          AND sha256 IS NOT NULL AND status <> 'duplicate'
                          AND COALESCE(metadata->>'pdf_validation','legacy_unverified') <> 'failed') AS pdfs_acquired,
                    (SELECT COUNT(*) FROM documents WHERE status IN ('downloaded','extracted','scored','indexed')) AS processed,
                    (SELECT COUNT(*) FROM documents WHERE status='indexed') AS indexed,
                    (SELECT COUNT(*) FROM chunks) AS chunks,
                    (SELECT COUNT(*) FROM documents WHERE human_decision IS NULL) AS awaiting_review,
                    (SELECT COUNT(*) FROM documents WHERE status IN ('error','failed')) AS errors,
                    (SELECT COUNT(*) FROM documents WHERE status='failed') AS failed,
                    (SELECT COUNT(*) FROM documents WHERE status='duplicate') AS duplicates,
                    (SELECT COUNT(*) FROM documents WHERE content_type='metadata_only') AS metadata_only,
                    (SELECT COUNT(*) FROM documents WHERE status='needs_ocr') AS needs_ocr,
                    (SELECT COUNT(*) FROM documents WHERE
                        COALESCE(metadata->>'rights_review','pending_human_review') NOT IN
                        ('approved_internal_indexing','public_domain','open_license_verified','permission_granted','blocked')) AS rights_pending,
                    (SELECT COUNT(*) FROM documents WHERE human_decision='accept') AS human_accepted,
                    (SELECT COUNT(*) FROM documents WHERE metadata->>'rights_review' IN
                        ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')) AS rights_cleared,
                    (SELECT COUNT(*) FROM documents WHERE status='indexed' AND human_decision='accept'
                        AND metadata->>'rights_review' IN
                        ('approved_internal_indexing','public_domain','open_license_verified','permission_granted')) AS rag_ready_documents
                """
            ).fetchone()
            data = dict(row) if row else {}

        # Per-category breakdowns.
        with psycopg.connect(settings.database_url, row_factory=dict_row) as conn:
            cur = conn.cursor()
            bands = cur.execute(
                """
                SELECT score_band, COUNT(*) AS n
                FROM documents
                WHERE content_type='application/pdf' AND extracted_text IS NOT NULL
                GROUP BY score_band ORDER BY
                    CASE score_band
                        WHEN 'A — high priority' THEN 1
                        WHEN 'B — useful candidate' THEN 2
                        WHEN 'C — low priority' THEN 3
                        WHEN 'D — weak candidate' THEN 4
                        ELSE 5
                    END
                """
            ).fetchall()
            data["bands"] = [dict(r) for r in bands]

            domains = cur.execute(
                """
                SELECT COALESCE(metadata->>'source_domain','unknown') AS domain,
                       COUNT(*) AS n,
                       ROUND(AVG(score_total)::numeric, 1) AS avg_score
                FROM documents
                WHERE content_type='application/pdf' AND extracted_text IS NOT NULL
                GROUP BY 1 ORDER BY n DESC LIMIT 10
                """
            ).fetchall()
            data["top_domains"] = [dict(r) for r in domains]

        # ETA math.
        now = time.time()
        indexed = int(data.get("indexed", 0) or 0)
        accepted = int(data.get("human_accepted", 0) or 0)
        remaining = max(accepted - indexed, 0)

        with self._lock:
            if self._last_indexed is not None and self._last_time is not None:
                dt = now - self._last_time
                if dt > 0:
                    delta = indexed - self._last_indexed
                    inst_rate = delta / dt
                    # EWMA smoothing for a stable rate.
                    self._rate_per_sec = (
                        0.25 * inst_rate + 0.75 * self._rate_per_sec
                    )
            self._last_indexed = indexed
            self._last_time = now

        rate = self._rate_per_sec
        eta_seconds = remaining / rate if rate > 0 else None
        if eta_seconds is not None:
            eta_seconds = max(0, eta_seconds)
        data["index_rate_per_min"] = round(rate * 60, 1)
        data["index_remaining"] = remaining
        data["eta_seconds"] = eta_seconds
        data["eta_human"] = self._fmt_eta(eta_seconds) if eta_seconds is not None else "—"
        data["target_pdfs"] = TARGET_PDFS
        data["progress_pct"] = round((data.get("pdfs_acquired", 0) / TARGET_PDFS) * 100, 1)
        data["index_progress_pct"] = round(
            (indexed / max(accepted, 1)) * 100, 1
        )
        now_utc = datetime.now(timezone.utc)
        data["updated_at"] = now_utc.strftime("%H:%M:%S")
        data["updated_date"] = now_utc.strftime("%b %d, %Y")
        return data

    @staticmethod
    def _fmt_eta(seconds: float | None) -> str:
        if seconds is None:
            return "—"
        seconds = int(seconds)
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        if h:
            return f"{h}h {m}m {s}s"
        if m:
            return f"{m}m {s}s"
        return f"{s}s"


store = Store()


def fetch_stats() -> dict[str, Any]:
    with store._lock:
        return dict(store._data) if store._data else {}


# --------------------------------------------------------------------------- #
# SF Symbol–style icons (inline SVG, Apple palette)
# --------------------------------------------------------------------------- #
ICONS = {
    "sources": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M2 4h14v10H2zM4 6h10v1H4zM4 8h10v1H4zM4 10h10v1H4z" fill="#007AFF"/></svg>',
    "documents": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M4 2h10v14H4zM6 4h6v1H6zM6 6h6v1H6zM6 8h6v1H6z" fill="#007AFF"/></svg>',
    "pdfs": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M4 2h10v14H4zM6 4h2v1H6zM6 6h2v1H6zM8 8h2v1H8z" fill="#34C759"/></svg>',
    "indexed": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M9 2L2 9l7 7 7-7z" fill="#007AFF"/></svg>',
    "chunks": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M2 2h14v14H2zM4 4h10v1H4zM4 6h10v1H4zM4 8h10v1H4z" fill="#AF52DE"/></svg>',
    "ragready": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M9 2a7 7 0 1 0 0 14 7 7 0 0 0 0-14z" fill="#FF9500"/><path d="M9 6v6" stroke="#FF9500" stroke-width="2" stroke-linecap="round"/><path d="M7 11h4" stroke="#FF9500" stroke-width="2" stroke-linecap="round"/></svg>',
    "accepted": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M5 9L8 12l4-4" stroke="#34C759" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/><path d="M9 2a7 7 0 1 0 0 14 7 7 0 0 0 0-14z" fill="#34C759" opacity="0.15"/></svg>',
    "rejected": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M9 2a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM9 6v6" stroke="#FF3B30" stroke-width="2.5" stroke-linecap="round"/><path d="M7 11h4" stroke="#FF3B30" stroke-width="2.5" stroke-linecap="round"/></svg>',
    "quarantined": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M9 2a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM6 8h6v1H6zM6 10h6v1H6z" fill="#FF9500" opacity="0.2"/><path d="M9 6v6M7 11h4" stroke="#FF9500" stroke-width="2" stroke-linecap="round"/></svg>',
    "dups": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M4 4h10v10H4zM6 6h6v6H6z" fill="#8E8E93" opacity="0.2"/><path d="M6 6h6v6H6z" stroke="#8E8E93" stroke-width="1.5"/></svg>',
    "pending": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><circle cx="9" cy="9" r="1.5" fill="#FF9500"/><path d="M4 4h10v10H4zM6 6h6v6H6z" fill="#FF9500" opacity="0.1"/></svg>',
    "ocr": '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" xmlns="http://www.w3.org/2000/svg"><path d="M2 2h14v14H2zM6 4h2v1H6zM6 6h2v1H6zM8 8h2v1H8z" fill="#FF9500"/></svg>',
}


LABELS = {
    "sources": ("Sources", "enabled in registry"),
    "documents": ("Documents", "total stored"),
    "pdfs": ("PDFs Acquired", "validated SHA-256"),
    "indexed": ("Indexed", "chunked + embedded"),
    "chunks": ("Chunks", "pgvector rows"),
    "ragready": ("RAG Ready", "accepted + rights-cleared"),
    "accepted": ("Accepted", "human-approved"),
    "rejected": ("Failed", "acquisition errors"),
    "quarantined": ("Metadata-Only", "no full text"),
    "dups": ("Duplicates", "exact-content skip"),
    "pending": ("Rights Pending", "awaiting review"),
    "ocr": ("Needs OCR", "scanned pages"),
}

ICON_FOR = {k: ICONS[k] for k in LABELS}

# --------------------------------------------------------------------------- #
# CSS / JS (Apple design system, animated)
# --------------------------------------------------------------------------- #
CSS = """
:root{
  --bg:#f5f5f7;
  --card:#ffffff;
  --ink:#1d1d1f;
  --ink2:#86868b;
  --line:#d2d2d7;
  --blue:#007aff;
  --green:#34c759;
  --red:#ff3b30;
  --orange:#ff9500;
  --purple:#af52de;
  --radius:22px;
  --shadow:0 24px 48px -16px rgba(0,0,0,0.10);
}
*, *::before, *::after { box-sizing: border-box; }
html { -webkit-font-smoothing: antialiased; }
body{
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Display", "SF Pro Text",
    "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  background: var(--bg);
  color: var(--ink);
  min-height: 100vh;
  padding: 40px 24px 70px;
  margin: 0;
}
.wrap { max-width: 1180px; margin: 0 auto; }

/* Header */
header { margin-bottom: 34px; }
.brand{
  display: flex; align-items: center; gap: 14px;
  font-size: 21px; font-weight: 700; letter-spacing: -0.02em;
  color: var(--ink);
}
.dot{
  width: 10px; height: 10px; background: var(--green);
  border-radius: 50%;
  box-shadow: 0 0 0 7px rgba(52,199,89,0.16);
  animation: pulse 2.5s infinite;
}
.sub{ color: var(--ink2); font-size: 13px; margin-top: 4px; }
.refresh{
  margin-left: auto; background: var(--card); border: 1px solid var(--line);
  color: var(--ink); font-size: 12px; padding: 6px 14px; border-radius: 20px;
  cursor: pointer; transition: transform .15s, box-shadow .15s, border-color .15s;
}
.refresh:hover{ transform: translateY(-1px); box-shadow: 0 6px 16px rgba(0,0,0,0.08); border-color: #bfbfc3; }
.refresh:active{ transform: translateY(0); }
.refresh:focus{ outline: none; box-shadow: 0 0 0 4px rgba(0,122,255,0.2); }

/* Kicker row with ETA */
.kicker{
  display: flex; gap: 16px; align-items: center; margin-bottom: 8px;
}
.kicker .eta{
  background: #f2f2f7; color: var(--ink); font-size: 12.5px; font-weight: 600;
  padding: 6px 14px; border-radius: 20px; border: 1px solid var(--line);
}
.kicker .eta b{ color: var(--blue); }

/* Stat grid */
.grid{
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 14px;
  margin-bottom: 26px;
}
.stat{
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 24px 20px;
  box-shadow: var(--shadow);
  transition: transform .2s, border-color .2s;
}
.stat:hover{ border-color: #c7c7cc; transform: translateY(-2px); }
.stat .top{
  display: flex; align-items: center; gap: 12px;
}
.stat .icon{ width: 30px; height: 30px; border-radius: 10px; display: grid; place-items: center; }
.stat .icon svg{ width: 16px; height: 16px; }
.stat .k{ font-size: 12px; font-weight: 700; color: var(--ink2); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 6px; }
.stat .v{ font-size: 36px; font-weight: 800; letter-spacing: -0.03em; line-height: 1; }
.stat .d{ font-size: 12px; color: var(--ink2); margin-top: 6px; }
.stat .v.anim{ animation: countUp 0.7s ease-out both; }

/* Panels */
.panel{
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: var(--radius);
  padding: 24px;
  box-shadow: var(--shadow);
  margin-bottom: 24px;
}
.panel h2{
  font-size: 16px; font-weight: 700; letter-spacing: -0.02em;
  margin-bottom: 18px; color: var(--ink);
}

/* Progress bars */
.pbar-wrap{ display: flex; flex-direction: column; gap: 8px; }
.pbar{ height: 10px; background: #e5e5ea; border-radius: 6px; overflow: hidden; position: relative; }
.pbar .fill{
  height: 100%; border-radius: 6px;
  transition: width 1.2s cubic-bezier(0.23, 1, 0.32, 1);
  position: relative; overflow: hidden;
}
.pbar .fill::after{
  content: ""; position: absolute; inset: 0;
  background: linear-gradient(90deg, transparent, rgba(255,255,255,0.4), transparent);
  transform: translateX(-100%); animation: shimmer 2.2s infinite;
}
.pbar .fill.g{ background: linear-gradient(90deg, #34c759, #5ac8fa); }
.pbar .fill.b{ background: linear-gradient(90deg, #007aff, #5ac8fa); }
.pbartext{ display: flex; justify-content: space-between; font-size: 12.5px; color: var(--ink2); }
.pbartext b{ color: var(--ink); font-weight: 700; }

/* Tables */
.row{ display: flex; gap: 16px; flex-wrap: wrap; }
.col{ flex: 1; min-width: 280px; }
table{ width: 100%; border-collapse: collapse; font-size: 13px; }
th{
  text-align: left; font-weight: 700; color: var(--ink2);
  font-size: 11px; padding: 10px 8px; letter-spacing: 0.04em;
  text-transform: uppercase; border-bottom: 1px solid var(--line);
}
td{ padding: 10px 8px; border-bottom: 1px solid #f2f2f7; vertical-align: top; }
tr:hover td{ background: #fafafa; }
.tag{
  display: inline-block; font-size: 10.5px; font-weight: 700;
  padding: 3px 10px; border-radius: 10px; color: #fff; letter-spacing: 0.02em;
}
.tag.a{ background: var(--blue); }
.tag.b{ background: var(--green); }
.tag.c{ background: var(--orange); }
.tag.d{ background: var(--red); }

.badge{
  font-size: 11px; font-weight: 700; padding: 3px 8px; border-radius: 10px; color: #fff;
}

.updated{
  font-size: 11px; color: var(--ink2); margin-top: 10px;
  display: flex; gap: 8px; align-items: center;
}
.updated .tick{ width: 6px; height: 6px; background: var(--green); border-radius: 50%; animation: blink 1.5s infinite; }

/* ETA card */
.eta-card{
  background: linear-gradient(135deg, #ffffff 0%, #f8f9fa 100%);
  border: 1px solid var(--line);
  border-radius: 20px;
  padding: 20px 22px;
  margin-bottom: 20px;
  box-shadow: var(--shadow);
}
.eta-card .eta-top{ display: flex; justify-content: space-between; align-items: center; }
.eta-card .eta-label{ font-size: 13px; font-weight: 700; color: var(--ink2); text-transform: uppercase; letter-spacing: 0.04em; }
.eta-card .eta-value{ font-size: 27px; font-weight: 800; color: var(--blue); letter-spacing: -0.02em; }
.eta-card .eta-sub{ font-size: 12.5px; color: var(--ink2); margin-top: 6px; }
.eta-card .eta-meta{ font-size: 12px; color: var(--ink2); }

/* Empty state */
.empty{ color: var(--ink2); font-size: 13px; text-align: center; padding: 30px; }

@keyframes pulse {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 7px rgba(52,199,89,0.16); }
  50% { opacity: 0.7; box-shadow: 0 0 0 14px rgba(52,199,89,0.06); }
}
@keyframes blink {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}
@keyframes countUp {
  from { opacity: 0; transform: translateY(6px); }
  to { opacity: 1; transform: translateY(0); }
}
@keyframes shimmer {
  0% { transform: translateX(-100%); }
  40%, 100% { transform: translateX(120%); }
}
@media (max-width: 760px){ .grid{ grid-template-columns: 1fr 1fr; } }
"""

JS = """
const REFRESH_MS = __REFRESH_MS__;
let ticking = false;

async function load(){
  if (ticking) return;
  ticking = true;
  try {
    const res = await fetch('/api/stats', { cache: 'no-store' });
    const d = await res.json();
    document.getElementById('ts').textContent = d.updated_at || '--';
    document.getElementById('date').textContent = d.updated_date || '';
    setNum('sources', d.sources);
    setNum('documents', d.documents);
    setNum('pdfs', d.pdfs_acquired);
    setNum('indexed', d.indexed);
    setNum('chunks', d.chunks);
    setNum('ragready', d.rag_ready_documents);
    setNum('accepted', d.human_accepted);
    setNum('rejected', d.errors);
    setNum('quarantined', d.metadata_only);
    setNum('dups', d.duplicates);
    setNum('pending', d.rights_pending);
    setNum('ocr', d.needs_ocr);

    // ETA
    const rateEl = document.getElementById('rate');
    const etaEl = document.getElementById('eta');
    if (rateEl) rateEl.textContent = (d.index_rate_per_min ?? 0).toFixed(1) + ' docs/min';
    if (etaEl) etaEl.textContent = d.eta_human || '—';

    setPct('progpdf', d.progress_pct ?? 0, '/3000 target');
    setPct('progidx', d.index_progress_pct ?? 0, 'indexed');

    renderTable(d.bands || [], 'bands', ['Band', 'Docs']);
    renderTable(d.top_domains || [], 'domains', ['Domain', 'Docs', 'Avg Score']);
  } catch (e) {
    console.error('stats load failed', e);
  } finally {
    ticking = false;
  }
}

function setNum(id, v){
  const el = document.getElementById(id);
  if (!el) return;
  const next = (v ?? 0).toLocaleString();
  if (el.textContent !== next) {
    el.classList.add('anim');
    setTimeout(() => el.classList.remove('anim'), 700);
    el.textContent = next;
  }
}

function setPct(id, v, label){
  const bar = document.getElementById(id);
  const p = document.getElementById(id + '-p');
  const pct = Math.min(100, Math.max(0, v));
  if (bar) {
    const fill = bar.querySelector('.fill');
    if (fill) fill.style.width = pct + '%';
  }
  if (p) p.textContent = v.toFixed(1) + '% ' + label;
}

function renderTable(data, containerId, headers){
  const t = document.getElementById(containerId);
  if (!t) return;
  t.innerHTML = '';
  const thead = document.createElement('thead');
  const trh = document.createElement('tr');
  for (const h of headers) {
    const th = document.createElement('th');
    th.textContent = h;
    trh.appendChild(th);
  }
  thead.appendChild(trh);
  t.appendChild(thead);
  const tbody = document.createElement('tbody');
  for (const r of data) {
    const tr = document.createElement('tr');
    let html = '';
    for (const k of headers) {
      let val = r[k] ?? '';
      if (typeof val === 'number') val = val.toLocaleString();
      html += '<td>' + escapeHtml(String(val)) + '</td>';
    }
    tr.innerHTML = html;
    tbody.appendChild(tr);
  }
  t.appendChild(tbody);
}

function escapeHtml(s){
  return s.replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":"&#39;" }[c]));
}

setInterval(load, REFRESH_MS);
load();
"""


def page(d: dict[str, Any]) -> str:
    def stat(key: str) -> str:
        label, desc = LABELS[key]
        icon = ICON_FOR[key]
        value = d.get(key, 0)
        color_class = ""
        if key == "pdfs":
            color_class = "g"
        elif key == "indexed":
            color_class = "b"
        elif key == "ragready":
            color_class = "b"
        return f"""
        <div class="stat">
          <div class="top">
            <div class="icon" style="background:{_icon_bg(key)}">{icon}</div>
            <div>
              <div class="k">{label}</div>
              <div class="v anim" id="{key}">{value:,}</div>
              <div class="d">{desc}</div>
            </div>
          </div>
        </div>"""

    def _icon_bg(key: str) -> str:
        m = {
            "sources": "#e7f1ff", "documents": "#e7f1ff", "pdfs": "#e9f7ec",
            "indexed": "#e7f1ff", "chunks": "#f4eaff", "ragready": "#fdf0e3",
            "accepted": "#e9f7ec", "rejected": "#fdeaea", "quarantined": "#fdf0e3",
            "dups": "#f2f2f7", "pending": "#fdf0e3", "ocr": "#fdf0e3",
        }
        return m.get(key, "#f2f2f7")

    band_rows = ""
    band_tag = {"A": "a", "B": "b", "C": "c", "D": "d"}
    for r in d.get("bands", []):
        band = str(r.get("score_band", ""))
        tag = band_tag.get(band[0], "a")
        band_rows += (
            f"<tr><td>{escape(band)}</td>"
            f"<td><span class='tag {tag}'>{escape(band)}</span></td>"
            f"<td>{int(r.get('n') or 0):,}</td></tr>"
        )

    domain_rows = ""
    for r in d.get("top_domains", []):
        domain_rows += (
            f"<tr><td>{escape(str(r.get('domain','')))}</td>"
            f"<td>{int(r.get('n') or 0):,}</td>"
            f"<td>{float(r.get('avg_score') or 0):.1f}</td></tr>"
        )

    eta = d.get("eta_human") or "—"
    rate = d.get("index_rate_per_min") or 0
    remaining = d.get("index_remaining") or 0

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GIE Corpus Dashboard</title>
<style>{CSS}</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <div class="dot"></div>
      <div>GIE Corpus <span style="font-weight:400;font-size:14px;color:var(--ink2);">· Gold Intelligence Engine</span></div>
    </div>
    <div class="sub">Read-only live view of the PostgreSQL corpus — no writes, no ingestion impact.</div>
    <button class="refresh" onclick="load()">Refresh</button>
  </header>

  <div class="kicker">
    <div class="eta">
      ⏱ <b>{remaining:,}</b> docs remaining · <b>{rate:.1f}</b> docs/min · ETA <b>{eta}</b>
    </div>
    <div class="updated">
      <div class="tick"></div>
      <span>Updated <b>{d.get('updated_at','--')}</b> · {d.get('updated_date','')}</span>
    </div>
  </div>

  <div class="grid">
    {stat('sources')}
    {stat('documents')}
    {stat('pdfs')}
    {stat('indexed')}
    {stat('chunks')}
    {stat('ragready')}
    {stat('accepted')}
    {stat('rejected')}
    {stat('quarantined')}
    {stat('dups')}
    {stat('pending')}
    {stat('ocr')}
  </div>

  <div class="eta-card">
    <div class="eta-top">
      <div>
        <div class="eta-label">Indexing Progress</div>
        <div class="eta-value">{d.get('index_progress_pct', 0):.1f}%</div>
        <div class="eta-sub">{d.get('indexed', 0):,} of {d.get('human_accepted', 0):,} accepted documents embedded into pgvector</div>
      </div>
      <div style="text-align:right;">
        <div style="font-size:12px;color:var(--ink2);">Harvest Progress</div>
        <div style="font-size:20px;font-weight:800;color:var(--green);">{d.get('progress_pct', 0):.1f}%</div>
        <div class="eta-sub" style="margin-top:4px;">{d.get('pdfs_acquired', 0):,} / {d.get('target_pdfs', 3000):,} verified PDFs</div>
      </div>
    </div>
    <div class="pbar-wrap" style="margin-top:14px;">
      <div class="pbartext"><span>Indexing</span><b id="progidx-p">{d.get('index_progress_pct', 0):.1f}% indexed</b></div>
      <div class="pbar"><div class="fill b" style="width:{d.get('index_progress_pct', 0):.1f}%"></div></div>
      <div class="pbartext" style="margin-top:8px;"><span>Harvest</span><b id="progpdf-p">{d.get('progress_pct', 0):.1f}% to target</b></div>
      <div class="pbar"><div class="fill g" style="width:{d.get('progress_pct', 0):.1f}%"></div></div>
    </div>
  </div>

  <div class="row">
    <div class="col panel">
      <h2>Score Band Distribution</h2>
      <table id="bands">
        <thead><tr><th>Band</th><th>Quality</th><th>Docs</th></tr></thead>
        <tbody>{band_rows}</tbody>
      </table>
      {f'<div class="empty">No scored documents yet.</div>' if not d.get('bands') else ''}
    </div>
    <div class="col panel">
      <h2>Top Source Domains</h2>
      <table id="domains">
        <thead><tr><th>Domain</th><th>Docs</th><th>Avg Score</th></tr></thead>
        <tbody>{domain_rows}</tbody>
      </table>
      {f'<div class="empty">No domain data yet.</div>' if not d.get('top_domains') else ''}
    </div>
  </div>
</div>
<script>{JS.replace("__REFRESH_MS__", str(REFRESH_SECONDS * 1000))}</script>
</body>
</html>"""
    return html


def escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # silence default logs
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            with store._lock:
                data = dict(store._data) if store._data else {}
            body = page(data).encode("utf-8")
            self._send(200, body, "text/html; charset=utf-8")
        elif self.path == "/api/stats":
            data = store.refresh()
            body = json.dumps(data, default=str).encode("utf-8")
            self._send(200, body, "application/json")
        elif self.path == "/api/health":
            self._send(200, b'{"ok":true}', "application/json")
        else:
            self._send(404, b"not found", "text/plain")


def main():
    data = store.refresh()  # warm cache / fail fast on bad DB
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"GIE Dashboard running: http://127.0.0.1:{PORT}")
    print(f"Initial stats: pdfs={data.get('pdfs_acquired')} indexed={data.get('indexed')} "
          f"accepted={data.get('human_accepted')} chunks={data.get('chunks')} "
          f"rate={data.get('index_rate_per_min')} docs/min eta={data.get('eta_human')}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
