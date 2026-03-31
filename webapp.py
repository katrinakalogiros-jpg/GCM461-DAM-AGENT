#!/usr/bin/env python3
"""
Simple dashboard for the DAM demo. UI: webapp_index.html.
Run from project root:

  .venv/bin/uvicorn webapp:app --host 127.0.0.1 --port 3001

Or: python webapp.py
"""

from __future__ import annotations

import json
import re
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Generator, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel
from uuid import uuid4

try:
    from dam_agent import inbox_job_dirs, load_metadata, process_job, safe_slug
except ModuleNotFoundError:
    # Minimal fallback so the chat + intake UI can still run even if the staging agent module
    # isn't present in this trimmed workspace.
    ALLOWED_EXT = {".jpg", ".jpeg", ".pdf", ".svg"}

    def inbox_job_dirs(inbox: Path) -> list[Path]:
        if not inbox.is_dir():
            return []
        return sorted(d for d in inbox.iterdir() if d.is_dir() and d.name.startswith("job_"))

    def load_metadata(job_dir: Path) -> dict[str, Any]:
        meta_path = job_dir / "metadata.json"
        if not meta_path.is_file():
            raise FileNotFoundError(f"Missing metadata.json in {job_dir}")
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def safe_slug(s: str, max_len: int = 48) -> str:
        out: list[str] = []
        for c in s.strip().lower().replace(" ", "_"):
            if c.isalnum() or c in ("_", "-", "."):
                out.append(c)
        slug = "".join(out) or "untitled"
        return slug[:max_len]

    def process_job(*args, **kwargs):
        raise RuntimeError("Staging agent (dam_agent.py) not available in this workspace.")

PROJECT_ROOT = Path(__file__).resolve().parent
INBOX = PROJECT_ROOT / "enfocus_out"
STAGING = PROJECT_ROOT / "dam_staging"
RECEIPTS = PROJECT_ROOT / "receipts"
PROMPTS_FILE = PROJECT_ROOT / "PROMPTS.md"
INDEX_HTML = PROJECT_ROOT / "webapp_index.html"
SYSTEM_PROMPT_FILE = PROJECT_ROOT / "system_prompt.md"
PACKAGE_FILE_NAME = "dam_package.json"
AGENT_RUNS_LOG = PROJECT_ROOT / "logs" / "agent_runs.jsonl"

_NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"}

app = FastAPI(title="TMU DAM Agent Demo", version="0.1.0")


def _dashboard_html() -> str:
    """Serve the dashboard HTML from the project file."""
    if not INDEX_HTML.is_file():
        raise HTTPException(status_code=500, detail=f"Dashboard missing: {INDEX_HTML.name} not found")
    return INDEX_HTML.read_text(encoding="utf-8")


@app.on_event("startup")
def _startup_log_dashboard_source() -> None:
    print(f"[webapp] Dashboard: light theme from {INDEX_HTML.name}")


def _job_snapshot(job_dir: Path) -> dict:
    out: dict = {"id": job_dir.name, "path": str(job_dir), "metadata": None, "assets": []}
    try:
        out["metadata"] = load_metadata(job_dir)
    except Exception as e:
        out["metadata_error"] = str(e)
    ad = job_dir / "assets"
    if ad.is_dir():
        out["assets"] = sorted(p.name for p in ad.iterdir() if p.is_file())
    return out


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(content=_dashboard_html(), headers=_NO_CACHE_HEADERS)


@app.get("/api/config")
def api_config() -> dict:
    return {
        "project_root": str(PROJECT_ROOT),
        "inbox": str(INBOX),
        "staging": str(STAGING),
        "receipts": str(RECEIPTS),
    }


@app.get("/api/jobs")
def api_jobs() -> dict:
    jobs = [_job_snapshot(p) for p in inbox_job_dirs(INBOX)]
    return {
        "inbox": str(INBOX),
        "staging": str(STAGING),
        "receipts": str(RECEIPTS),
        "jobs": jobs,
    }


@app.get("/api/system-prompt")
def api_system_prompt() -> dict[str, str]:
    if not SYSTEM_PROMPT_FILE.is_file():
        raise HTTPException(status_code=404, detail="system_prompt.md not found")
    return {
        "system_prompt": SYSTEM_PROMPT_FILE.read_text(encoding="utf-8"),
        "source": "system_prompt.md",
    }


def _next_job_id() -> str:
    # human-friendly and stable enough for local demo
    return "job_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


class ChatTurn(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    job_id: str
    message: str
    history: list[ChatTurn] = []
    model: str = "gpt-4.1-mini"


class AgentProcessRequest(BaseModel):
    original_filename: Optional[str] = None
    content_type: Optional[str] = None
    source: Optional[str] = None
    submitted_at: Optional[str] = None
    notes: Optional[str] = None
    client_hint: Optional[str] = None
    campaign_hint: Optional[str] = None


class AgentProcessResponse(BaseModel):
    original_filename: str
    clean_filename: str
    file_type: str
    category: str
    tags: list[str]
    description: str
    destination_folder: str
    status: str
    confidence: float
    review_reason: Optional[str]


class AgentProcessBatchItem(BaseModel):
    original_filename: Optional[str] = None
    content_type: Optional[str] = None
    source: Optional[str] = None
    submitted_at: Optional[str] = None
    notes: Optional[str] = None
    client_hint: Optional[str] = None
    campaign_hint: Optional[str] = None


class AgentProcessBatchRequest(BaseModel):
    source: Optional[str] = None
    submitted_at: Optional[str] = None
    items: list[AgentProcessBatchItem]


class AgentBatchSummary(BaseModel):
    total_files: int
    ready: int
    needs_review: int
    error: int
    ready_for_zapier_pickup: int


class AgentProcessBatchResult(BaseModel):
    original_filename: str
    clean_filename: str
    file_type: str
    category: str
    tags: list[str]
    description: str
    destination_folder: str
    status: str
    confidence: float
    review_reason: Optional[str]
    zapier_handoff: str


class AgentProcessBatchResponse(BaseModel):
    batch_summary: AgentBatchSummary
    results: list[AgentProcessBatchResult]


_ALLOWED_EXT_PROCESSOR = {".jpg", ".jpeg", ".png", ".pdf"}


def _read_system_prompt_contract() -> str:
    if not SYSTEM_PROMPT_FILE.is_file():
        raise HTTPException(status_code=500, detail="system_prompt.md not found")
    return SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")


def _slug_component(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    # Keep alnum only; collapse separators to underscore
    tokens = re.split(r"[^A-Za-z0-9]+", s)
    cleaned = "_".join(t for t in tokens if t)
    return cleaned[:48]


def _tokenize_filename(name: str) -> list[str]:
    base = Path(name).stem
    tokens = re.split(r"[^A-Za-z0-9]+", base)
    out: list[str] = []
    for t in tokens:
        tt = t.strip().lower()
        if not tt:
            continue
        out.append(tt)
    return out


def _is_unclear_filename(original_filename: str) -> tuple[bool, Optional[str]]:
    name = (original_filename or "").strip()
    if not name:
        return True, "missing_filename"
    p = Path(name)
    if not p.suffix:
        return True, "missing_file_extension"
    stem = p.stem.strip()
    if not stem:
        return True, "missing_filename_stem"
    tokens = [t for t in _tokenize_filename(name) if len(t) >= 3]
    if len(tokens) < 2:
        return True, "unclear_filename"
    return False, None


def _classify_category(tokens: list[str], file_ext: str) -> tuple[str, float]:
    # Deterministic keyword scoring based ONLY on tokens/ext
    social_kw = {"ig", "instagram", "tiktok", "tt", "story", "reel", "feed", "post", "social", "fb", "facebook"}
    ad_kw = {"ad", "ads", "banner", "display", "ppc", "cta", "retarget", "retargeting", "paid", "google", "meta"}
    print_kw = {"print", "poster", "flyer", "brochure", "onepager", "one-pager", "sell", "sheet", "sell-sheet"}

    s = sum(1 for t in tokens if t in social_kw)
    a = sum(1 for t in tokens if t in ad_kw)
    p = sum(1 for t in tokens if t in print_kw)

    # PDF slightly nudges toward print, but does not force it.
    if file_ext == ".pdf":
        p += 1

    scores = {"Social Media": s, "Digital Ad": a, "Print": p}
    best_cat = max(scores.items(), key=lambda kv: kv[1])[0]
    best_score = scores[best_cat]
    sorted_scores = sorted(scores.values(), reverse=True)
    second = sorted_scores[1] if len(sorted_scores) > 1 else 0

    if best_score <= 0:
        return "Uncertain", 0.35
    if best_score == 1 and second == 1:
        return "Uncertain", 0.55

    # Confidence: stronger if clearly above others
    margin = best_score - second
    conf = 0.65 + min(0.25, 0.1 * best_score) + (0.05 if margin >= 2 else 0.0)
    return best_cat, min(0.95, conf)


def _category_folder(category: str, confidence: float) -> tuple[str, str, str]:
    # returns (category_for_output, folder_leaf, status_override_folder)
    if category == "Social Media":
        return category, "Social/", "Social/"
    if category == "Digital Ad":
        return category, "Ads/", "Ads/"
    if category == "Print":
        return category, "Print/", "Print/"
    return "Uncertain", "Needs Review/", "Needs Review/"


def _category_filename_segment(category: str) -> str:
    if category == "Social Media":
        return "SocialMedia"
    if category == "Digital Ad":
        return "DigitalAd"
    if category == "Print":
        return "Print"
    return "Uncertain"


def _tags_from(tokens: list[str], file_type: str, category: str) -> list[str]:
    stop = {
        "final",
        "v1",
        "v2",
        "v3",
        "v4",
        "v5",
        "ver",
        "version",
        "copy",
        "new",
        "draft",
        "edit",
        "edited",
        "export",
        "img",
        "image",
        "scan",
        "file",
    }
    base: list[str] = []
    for t in tokens:
        if len(t) < 3:
            continue
        if t in stop:
            continue
        if t.isdigit():
            continue
        if t not in base:
            base.append(t)

    # Add deterministic type/category tags if needed (derived from type/category only)
    cat_tag = (
        "social"
        if category == "Social Media"
        else "ad"
        if category == "Digital Ad"
        else "print"
        if category == "Print"
        else "needs_review"
    )
    type_tag = "pdf" if file_type == "pdf" else "image"

    tags = base[:6]
    if cat_tag not in tags:
        tags.append(cat_tag)
    if type_tag not in tags:
        tags.append(type_tag)

    # Ensure 3–6 tags
    tags = tags[:6]
    while len(tags) < 3:
        filler = "asset" if "asset" not in tags else "dam"
        tags.append(filler)
        tags = tags[:6]
    return tags


def process_asset_metadata(filename: Optional[str], meta: AgentProcessRequest) -> AgentProcessResponse:
    # Read the contract prompt even though processing is deterministic.
    _ = _read_system_prompt_contract()

    original = (filename or "").strip()
    unclear, unclear_reason = _is_unclear_filename(original)
    if unclear:
        # best-effort derive extension if present
        ext = Path(original).suffix.lower() if original else ""
        file_type = ext.lstrip(".") if ext else "unknown"
        category = "Uncertain"
        cat_seg = _category_filename_segment(category)
        clean = f"UnknownClient_General_{cat_seg}_001.{file_type if file_type != 'unknown' else 'bin'}"
        dest = "UnknownClient/General/Needs Review/"
        return AgentProcessResponse(
            original_filename=original or "",
            clean_filename=clean,
            file_type=file_type if file_type != "unknown" else "unknown",
            category=category,
            tags=["needs_review", "filename", "metadata"],
            description="Asset metadata could not be finalized because the filename is missing or unclear.",
            destination_folder=dest,
            status="needs_review",
            confidence=0.2,
            review_reason=unclear_reason or "unclear_filename",
        )

    p = Path(original)
    ext = p.suffix.lower()
    if ext not in _ALLOWED_EXT_PROCESSOR:
        file_type = ext.lstrip(".") if ext else "unknown"
        cat_seg = "Uncertain"
        clean = f"UnknownClient_General_{cat_seg}_001.{file_type if file_type != 'unknown' else 'bin'}"
        dest = "UnknownClient/General/Error/"
        return AgentProcessResponse(
            original_filename=original,
            clean_filename=clean,
            file_type=file_type if file_type != "unknown" else "unknown",
            category="Uncertain",
            tags=["error", "unsupported", "file_type"],
            description="Asset cannot be processed because the file type is unsupported.",
            destination_folder=dest,
            status="error",
            confidence=0.0,
            review_reason="unsupported_file_type",
        )

    file_type = "jpg" if ext in {".jpg", ".jpeg"} else ("png" if ext == ".png" else "pdf")
    tokens = _tokenize_filename(original)
    category, base_conf = _classify_category(tokens, ext)
    category_out, folder_leaf, _ = _category_folder(category, base_conf)

    client = (meta.client_hint or "").strip()
    campaign = (meta.campaign_hint or "").strip()
    client_out = _slug_component(client) or "UnknownClient"
    campaign_out = _slug_component(campaign) or "General"

    # If uncertain or low confidence, route to Needs Review.
    status = "ready"
    review_reason: Optional[str] = None
    confidence = float(base_conf)
    if category_out == "Uncertain" or confidence < 0.7:
        status = "needs_review"
        review_reason = "low_confidence_category" if category_out != "Uncertain" else "uncertain_category"
        folder_leaf = "Needs Review/"

    cat_seg = _category_filename_segment(category_out)
    clean_filename = f"{client_out}_{campaign_out}_{cat_seg}_001{ext}"

    destination_folder = f"{client_out}/{campaign_out}/{folder_leaf}"

    tags = _tags_from(tokens, file_type, category_out)
    description = (
        "Digital ad asset prepared for organized DAM intake."
        if category_out == "Digital Ad"
        else "Social media asset prepared for organized DAM intake."
        if category_out == "Social Media"
        else "Print asset prepared for organized DAM intake."
        if category_out == "Print"
        else "Asset prepared for organized DAM intake with metadata requiring review."
    )

    if status != "ready" and not review_reason:
        review_reason = "needs_review"
    if status == "ready":
        review_reason = None

    return AgentProcessResponse(
        original_filename=original,
        clean_filename=clean_filename,
        file_type=file_type,
        category=category_out,
        tags=tags,
        description=description,
        destination_folder=destination_folder,
        status=status,
        confidence=round(confidence, 2),
        review_reason=review_reason,
    )


def _append_agent_run_log(run_id: str, req: dict[str, Any], out: dict[str, Any]) -> None:
    AGENT_RUNS_LOG.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "run_id": run_id,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": out.get("status"),
        "request": req,
        "output": out,
    }
    AGENT_RUNS_LOG.write_text("", encoding="utf-8") if not AGENT_RUNS_LOG.exists() else None
    with AGENT_RUNS_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


@app.post("/api/agent/process")
def api_agent_process(req: AgentProcessRequest) -> dict[str, Any]:
    """
    Zapier-friendly JSON-only processor endpoint.
    Returns STRICT JSON with the exact schema defined in system_prompt.md.
    """
    run_id = str(uuid4())
    out_model = process_asset_metadata(req.original_filename, req)
    out = out_model.model_dump()
    _append_agent_run_log(run_id, req.model_dump(), out)
    return out


@app.post("/api/agent/process-batch")
def api_agent_process_batch(req: AgentProcessBatchRequest) -> dict[str, Any]:
    """
    Batch processor endpoint (JSON-only).
    Processes each item deterministically and returns one result per file.
    """
    run_id = str(uuid4())

    results: list[dict[str, Any]] = []
    counts = {"ready": 0, "needs_review": 0, "error": 0}

    for item in req.items or []:
        # Inherit batch-level fields when missing.
        merged = AgentProcessRequest(
            original_filename=item.original_filename,
            content_type=item.content_type,
            source=(item.source or req.source),
            submitted_at=(item.submitted_at or req.submitted_at),
            notes=item.notes,
            client_hint=item.client_hint,
            campaign_hint=item.campaign_hint,
        )
        out_model = process_asset_metadata(merged.original_filename, merged)
        out = out_model.model_dump()

        st = str(out.get("status") or "")
        if st in counts:
            counts[st] += 1

        if st == "ready":
            zapier_handoff = "Ready for Zapier pickup"
        elif st == "needs_review":
            zapier_handoff = "Needs Review before Zapier"
        else:
            zapier_handoff = "Not eligible for Zapier"

        out_with_handoff = {**out, "zapier_handoff": zapier_handoff}
        results.append(out_with_handoff)

        # Log each item as its own run line (same run_id for the batch).
        _append_agent_run_log(run_id, merged.model_dump(), out)

    summary = {
        "total_files": len(req.items or []),
        "ready": counts["ready"],
        "needs_review": counts["needs_review"],
        "error": counts["error"],
        "ready_for_zapier_pickup": counts["ready"],
    }

    return {"batch_summary": summary, "results": results}


@app.get("/api/agent/runs")
def api_agent_runs(limit: int = 50) -> dict[str, Any]:
    """Return most recent processor runs for demo presentation."""
    if not AGENT_RUNS_LOG.is_file():
        return {"runs": []}
    try:
        lines = AGENT_RUNS_LOG.read_text(encoding="utf-8").splitlines()
    except Exception:
        return {"runs": []}
    recent = []
    for line in reversed(lines[-max(1, min(500, limit)) :]):
        try:
            recent.append(json.loads(line))
        except Exception:
            continue
    return {"runs": recent}


def _extract_pdf_text(path: Path, max_chars: int) -> str:
    try:
        from pypdf import PdfReader
    except Exception:
        return ""
    try:
        reader = PdfReader(str(path))
        out: list[str] = []
        remaining = max_chars
        for i, page in enumerate(reader.pages):
            if remaining <= 0:
                break
            t = (page.extract_text() or "").strip()
            if not t:
                continue
            chunk = t[:remaining]
            out.append(f"[page {i+1}]\n{chunk}")
            remaining -= len(chunk)
        return "\n\n".join(out).strip()
    except Exception:
        return ""


def _extract_svg_text(path: Path, max_chars: int) -> str:
    try:
        import xml.etree.ElementTree as ET
    except Exception:
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
        if not raw:
            return ""
        root = ET.fromstring(raw)
        texts: list[str] = []
        for el in root.iter():
            tag = el.tag.rsplit("}", 1)[-1]  # strip namespace
            if tag in {"title", "desc", "text"}:
                if el.text and el.text.strip():
                    texts.append(el.text.strip())
        joined = "\n".join(texts).strip()
        return joined[:max_chars]
    except Exception:
        return ""


def _job_context(job_id: str) -> dict[str, Any]:
    job_dir = INBOX / job_id
    if not job_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")
    meta = load_metadata(job_dir)
    assets_dir = job_dir / "assets"
    if not assets_dir.is_dir():
        raise HTTPException(status_code=400, detail=f"Missing assets/ for job: {job_id}")

    max_total_text = 12000
    assets: list[dict[str, Any]] = []
    remaining = max_total_text
    for p in sorted(assets_dir.iterdir()):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        rec: dict[str, Any] = {"name": p.name, "ext": ext}
        if ext == ".pdf" and remaining > 0:
            t = _extract_pdf_text(p, min(6000, remaining))
            if t:
                rec["text_excerpt"] = t
                remaining -= len(t)
        elif ext == ".svg" and remaining > 0:
            t = _extract_svg_text(p, min(3000, remaining))
            if t:
                rec["text_excerpt"] = t
                remaining -= len(t)
        assets.append(rec)

    return {
        "job_id": job_id,
        "metadata": meta,
        "assets": assets,
        "constraints": {
            "allowed_extensions": [".jpg", ".jpeg", ".pdf", ".svg"],
            "naming_rule": "{slug(project_title)}__{original_basename}",
        },
    }


def _asset_type(ext: str) -> str:
    ext = (ext or "").lower()
    if ext in {".jpg", ".jpeg"}:
        return "jpg"
    if ext == ".pdf":
        return "pdf"
    if ext == ".svg":
        return "svg"
    return "other"


def _group_assets(ctx: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"jpg": [], "pdf": [], "svg": [], "other": []}
    for a in ctx.get("assets") or []:
        name = str(a.get("name") or "")
        ext = str(a.get("ext") or "")
        if not name:
            continue
        out[_asset_type(ext)].append(name)
    return out


def _suggest_tags(ctx: dict[str, Any]) -> list[str]:
    meta = ctx.get("metadata") or {}
    tags: list[str] = []
    # From metadata-proposed tags
    for t in meta.get("proposed_tags") or []:
        if isinstance(t, str) and t.strip():
            tags.append(t.strip())
    # From collection
    coll = str(meta.get("dam_collection") or "").strip()
    if coll:
        tags.append(coll)
    # From project title tokens
    title = str(meta.get("project_title") or "").strip()
    for tok in title.replace("-", " ").replace("_", " ").split():
        tok2 = "".join(c for c in tok if c.isalnum()).strip()
        if len(tok2) >= 3:
            tags.append(tok2)
    # From file types
    groups = _group_assets(ctx)
    if groups["svg"]:
        tags.append("vector")
    if groups["pdf"]:
        tags.append("document")
    if groups["jpg"]:
        tags.append("photo")

    # De-dupe while preserving order
    seen: set[str] = set()
    out: list[str] = []
    for t in tags:
        k = t.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
    return out[:20]


def _tag_reasons(ctx: dict[str, Any], tags: list[str]) -> dict[str, str]:
    meta = ctx.get("metadata") or {}
    title = str(meta.get("project_title") or "").strip()
    coll = str(meta.get("dam_collection") or "").strip()
    proposed = [t.strip().lower() for t in (meta.get("proposed_tags") or []) if isinstance(t, str)]
    groups = _group_assets(ctx)
    reasons: dict[str, str] = {}
    for t in tags:
        k = t.lower()
        if k in proposed:
            reasons[t] = "Provided during intake (proposed tags)."
            continue
        if coll and k == coll.lower():
            reasons[t] = "Matches the selected DAM collection."
            continue
        if title and k in title.lower():
            reasons[t] = "Derived from the project title."
            continue
        if k == "vector" and groups["svg"]:
            reasons[t] = "SVG files detected (vector artwork)."
            continue
        if k == "document" and groups["pdf"]:
            reasons[t] = "PDF documents detected."
            continue
        if k == "photo" and groups["jpg"]:
            reasons[t] = "JPG/JPEG images detected."
            continue
        reasons[t] = "Relevant keyword for searching and filtering in the DAM."
    return reasons


def _keywords_from_excerpts(ctx: dict[str, Any], limit: int = 12) -> list[str]:
    text = " ".join(
        str(a.get("text_excerpt") or "") for a in (ctx.get("assets") or []) if a.get("text_excerpt")
    ).lower()
    if not text.strip():
        return []
    # very lightweight keyword extraction: alnum words, drop common stopwords
    stop = {
        "the","and","for","with","from","that","this","are","you","your","into","will","have","has","was","were",
        "a","an","to","of","in","on","at","by","or","as","it","is","be","we","our","their","they","can",
        "page","pages","svg","pdf","jpg","jpeg"
    }
    words: list[str] = []
    cur: list[str] = []
    for ch in text:
        if ch.isalnum():
            cur.append(ch)
        else:
            if cur:
                w = "".join(cur)
                cur = []
                if len(w) >= 4 and w not in stop:
                    words.append(w)
    if cur:
        w = "".join(cur)
        if len(w) >= 4 and w not in stop:
            words.append(w)

    freq: dict[str, int] = {}
    for w in words:
        freq[w] = freq.get(w, 0) + 1
    ranked = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked[:limit]]


def _description(ctx: dict[str, Any]) -> str:
    meta = ctx.get("metadata") or {}
    title = str(meta.get("project_title") or "").strip() or "Untitled project"
    coll = str(meta.get("dam_collection") or "").strip() or "Unspecified collection"
    submitter = str(meta.get("submitter_email") or "").strip() or "Unknown submitter"
    notes = str(meta.get("notes") or "").strip()
    groups = _group_assets(ctx)
    counts = f"{len(groups['jpg'])} JPG, {len(groups['pdf'])} PDF, {len(groups['svg'])} SVG"
    base = (
        f"DAM ingest package prepared for “{title}” in collection “{coll}”, submitted by {submitter}. "
        f"It contains {counts}."
    )
    if notes:
        return base + " Notes: " + notes
    return base


def _search_keywords(ctx: dict[str, Any], tags: list[str]) -> list[str]:
    meta = ctx.get("metadata") or {}
    kws: list[str] = []
    title = str(meta.get("project_title") or "").strip()
    coll = str(meta.get("dam_collection") or "").strip()
    if title:
        kws.append(title)
        # also add slug for exact-match searching
        kws.append(safe_slug(title))
    if coll:
        kws.append(coll)
    for t in tags:
        kws.append(t)
    kws.extend(_keywords_from_excerpts(ctx))
    # de-dupe
    seen: set[str] = set()
    out: list[str] = []
    for k in kws:
        k2 = str(k).strip()
        if not k2:
            continue
        key = k2.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(k2)
    return out[:24]


def _build_dam_package(ctx: dict[str, Any]) -> dict[str, Any]:
    meta = ctx.get("metadata") or {}
    groups = _group_assets(ctx)
    proposed = _fallback_proposed_names(ctx)
    tags = _suggest_tags(ctx)
    reasons = _tag_reasons(ctx, tags)
    desc = _description(ctx)
    kws = _search_keywords(ctx, tags)
    warns = _warnings(ctx)

    assets_out: list[dict[str, Any]] = []
    staged_map = {p["original"]: p["staged"] for p in proposed}
    for a in (ctx.get("assets") or []):
        name = str(a.get("name") or "")
        ext = str(a.get("ext") or "")
        if not name:
            continue
        assets_out.append(
            {
                "original_name": name,
                "staged_name": staged_map.get(name, name),
                "asset_type": _asset_type(ext),
                "ext": ext,
                "text_excerpt": a.get("text_excerpt", ""),
            }
        )

    return {
        "job_id": ctx.get("job_id"),
        "metadata": meta,
        "assets": assets_out,
        "counts_by_type": {k: len(v) for k, v in groups.items()},
        "tags": tags,
        "tag_reasons": reasons,
        "description": desc,
        "search_keywords": kws,
        "warnings": warns,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

def _warnings(ctx: dict[str, Any]) -> list[str]:
    meta = ctx.get("metadata") or {}
    warnings: list[str] = []
    for k in ("submitter_email", "project_title", "dam_collection"):
        if not str(meta.get(k) or "").strip():
            warnings.append(f"Missing required metadata field: {k}.")
    if not str(meta.get("usage_rights") or "").strip():
        warnings.append("Usage rights is missing — a real DAM upload would likely require human review.")
    return warnings


def _citations(ctx: dict[str, Any], max_items: int = 4) -> list[dict[str, str]]:
    cites: list[dict[str, str]] = []
    for a in ctx.get("assets") or []:
        name = str(a.get("name") or "")
        excerpt = str(a.get("text_excerpt") or "").strip()
        if not name or not excerpt:
            continue
        # keep it short
        short = excerpt.replace("\n", " ").strip()
        if len(short) > 240:
            short = short[:237].rstrip() + "…"
        loc = "excerpt"
        if excerpt.startswith("[page "):
            loc = excerpt.split("]", 1)[0].lstrip("[") + "]"
        cites.append({"file": name, "excerpt": short, "location": loc})
        if len(cites) >= max_items:
            break
    return cites


def _prompted_response(system_prompt: str, ctx: dict[str, Any], req: ChatRequest) -> dict[str, Any]:
    """
    Deterministic, 'prompted' response grounded in ctx. The system_prompt is displayed in Settings;
    here we follow its rules in code (no external model calls).
    """
    meta = ctx.get("metadata") or {}
    package = _build_dam_package(ctx)
    groups = _group_assets(ctx)
    proposed = [
        {"original": a["original_name"], "staged": a["staged_name"]}
        for a in (package.get("assets") or [])
        if a.get("original_name") and a.get("staged_name")
    ]
    tags = list(package.get("tags") or [])
    tag_reasons = dict(package.get("tag_reasons") or {})
    warns = list(package.get("warnings") or [])
    cites = _citations(ctx)
    desc = str(package.get("description") or "").strip()
    kws = list(package.get("search_keywords") or [])

    # Build an easy-to-follow assistant message.
    title = str(meta.get("project_title") or "").strip() or "(untitled project)"
    coll = str(meta.get("dam_collection") or "").strip() or "(no collection)"
    submitter = str(meta.get("submitter_email") or "").strip() or "(no email)"

    def fmt_list(xs: list[str]) -> str:
        return ", ".join(xs) if xs else "—"

    msg_lines: list[str] = []
    msg_lines.append(f"Here’s what I have for this intake job `{ctx.get('job_id')}`.")
    msg_lines.append("")
    msg_lines.append("Metadata")
    msg_lines.append(f"- Submitter: {submitter}")
    msg_lines.append(f"- Project: {title}")
    msg_lines.append(f"- Collection: {coll}")
    if str(meta.get("usage_rights") or "").strip():
        msg_lines.append(f"- Usage rights: {meta.get('usage_rights')}")
    msg_lines.append("")
    msg_lines.append("Files detected (by type)")
    msg_lines.append(f"- JPG/JPEG: {fmt_list(groups['jpg'])}")
    msg_lines.append(f"- PDF: {fmt_list(groups['pdf'])}")
    msg_lines.append(f"- SVG: {fmt_list(groups['svg'])}")
    if groups.get("other"):
        msg_lines.append(f"- Other: {fmt_list(groups['other'])}")
    msg_lines.append("")
    msg_lines.append("What will be prepared for DAM upload (mocked)")
    msg_lines.append("- Files will be bucketed into folders: `jpg/`, `pdf/`, `svg/`.")
    msg_lines.append("- Staged filenames will follow: `slug(project_title)__original_filename`.")
    if proposed:
        msg_lines.append("- Proposed staged filenames:")
        for p in proposed[:10]:
            msg_lines.append(f"  - {p['original']} → {p['staged']}")
    msg_lines.append("")

    q = (req.message or "").lower()
    if "summar" in q or "what" in q or "upload" in q or "stage" in q:
        if cites:
            msg_lines.append("Document context (best-effort excerpts)")
            for c in cites:
                msg_lines.append(f"- {c['file']}: “{c['excerpt']}”")
            msg_lines.append("")

    msg_lines.append("Tags (and why)")
    if tags:
        for t in tags:
            why = tag_reasons.get(t) or "Relevant keyword for searching and filtering in the DAM."
            msg_lines.append(f"- {t} — {why}")
    else:
        msg_lines.append("- —")
    msg_lines.append("")

    if desc:
        msg_lines.append("Upload description")
        msg_lines.append(desc)
        msg_lines.append("")

    if kws:
        msg_lines.append("To find this in the DAM, search for")
        msg_lines.append("- " + ", ".join(kws[:16]))
        msg_lines.append("")
    if warns:
        msg_lines.append("Warnings")
        for w in warns:
            msg_lines.append(f"- {w}")
        msg_lines.append("")

    msg_lines.append("Next steps")
    msg_lines.append("- If the job looks right, click **Run the agent** to create the local staging folders + manifest (still no real DAM upload).")
    msg_lines.append("- Ask me follow-ups like: “Summarize the PDF”, “Suggest better tags”, or “How should these be named?”")

    assistant_message = "\n".join(msg_lines).strip()
    return {
        "assistant_message": assistant_message,
        "suggested_tags": tags,
        "proposed_asset_names": proposed,
        "warnings": warns,
        "citations": cites,
        "tag_reasons": tag_reasons,
        "description": desc,
        "search_keywords": kws,
    }


def _fallback_proposed_names(ctx: dict[str, Any]) -> list[dict[str, str]]:
    meta = ctx.get("metadata") or {}
    prefix = safe_slug(str(meta.get("project_title", "untitled")))
    out: list[dict[str, str]] = []
    for a in ctx.get("assets") or []:
        name = str(a.get("name", ""))
        if not name:
            continue
        out.append({"original": name, "staged": f"{prefix}__{name}"})
    return out


@app.post("/api/intake")
async def api_intake(
    submitter_email: str = Form(...),
    project_title: str = Form(...),
    dam_collection: str = Form(...),
    usage_rights: str = Form(""),
    notes: str = Form(""),
    proposed_tags: str = Form(""),
    files: list[UploadFile] = File(...),
) -> dict:
    """
    Create a job_* folder under the inbox from user-provided files.
    This is a UI convenience: the underlying staging logic remains in dam_agent.py.
    """
    job_id = _next_job_id()
    job_dir = INBOX / job_id
    assets_dir = job_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    skipped: list[dict[str, str]] = []
    accepted: list[str] = []
    for f in files:
        name = Path(f.filename or "").name
        ext = Path(name).suffix.lower()
        if ext not in {".jpg", ".jpeg", ".pdf", ".svg"}:
            skipped.append({"file": name or "(unnamed)", "reason": "unsupported_extension"})
            continue
        data = await f.read()
        (assets_dir / name).write_bytes(data)
        accepted.append(name)

    tags_list = [t.strip() for t in proposed_tags.split(",") if t.strip()]
    meta = {
        "submitter_email": submitter_email.strip(),
        "project_title": project_title.strip(),
        "dam_collection": dam_collection.strip(),
        "usage_rights": usage_rights.strip(),
        "notes": notes.strip(),
        "proposed_tags": tags_list,
        "intake_source": "web_ui_upload",
        "intake_job_id": job_id,
        "intake_at": datetime.now(timezone.utc).isoformat(),
    }
    (job_dir / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Build and persist a DAM-ready package (mocked upload) immediately on intake.
    try:
        ctx = _job_context(job_id)
        pkg = _build_dam_package(ctx)
        (job_dir / PACKAGE_FILE_NAME).write_text(json.dumps(pkg, indent=2), encoding="utf-8")
    except Exception:
        # Intake should still succeed even if package generation fails
        pass

    assistant_messages: list[str] = []
    if accepted:
        assistant_messages.append(
            f"I’ve created `{job_id}` with {len(accepted)} file(s). Next, I can sort and stage them for DAM upload."
        )
    else:
        assistant_messages.append(
            f"I created `{job_id}`, but none of the uploaded files were supported. Please upload JPG, PDF, or SVG."
        )
    if skipped:
        assistant_messages.append(
            "I skipped unsupported files: " + ", ".join(s["file"] for s in skipped) + "."
        )
    if not usage_rights.strip():
        assistant_messages.append(
            "Before uploading to a real DAM, add usage rights (license/permission) so this doesn’t need human review."
        )

    return {
        "ok": True,
        "job_id": job_id,
        "accepted_files": accepted,
        "skipped_files": skipped,
        "metadata_written": True,
        "assistant_messages": assistant_messages,
    }


@app.get("/api/job/{job_id}/package")
def api_job_package(job_id: str) -> dict[str, Any]:
    job_dir = INBOX / job_id
    pkg_path = job_dir / PACKAGE_FILE_NAME
    if pkg_path.is_file():
        return json.loads(pkg_path.read_text(encoding="utf-8"))
    # If missing, attempt to build on-demand (e.g. older jobs)
    ctx = _job_context(job_id)
    pkg = _build_dam_package(ctx)
    return pkg


@app.post("/api/chat")
def api_chat(req: ChatRequest) -> dict[str, Any]:
    if not SYSTEM_PROMPT_FILE.is_file():
        raise HTTPException(status_code=500, detail="system_prompt.md not found")
    system_prompt = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")
    ctx = _job_context(req.job_id)
    parsed = _prompted_response(system_prompt, ctx, req)
    return {"ok": True, "job_id": req.job_id, **parsed}


@app.post("/api/chat/stream")
def api_chat_stream(req: ChatRequest):
    def ndjson_line(obj: dict[str, Any]) -> bytes:
        return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")

    def error_stream(message: str):
        def gen_err() -> Generator[bytes, None, None]:
            yield ndjson_line({"type": "error", "message": message})

        return StreamingResponse(gen_err(), media_type="application/x-ndjson")

    try:
        if not SYSTEM_PROMPT_FILE.is_file():
            return error_stream("system_prompt.md not found")
        system_prompt = SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")
        ctx = _job_context(req.job_id)
    except HTTPException as e:
        return error_stream(str(e.detail))
    except Exception as e:
        return error_stream(str(e))

    def gen() -> Generator[bytes, None, None]:
        try:
            parsed = _prompted_response(system_prompt, ctx, req)
            text = str(parsed.get("assistant_message") or "")
            # Simulate "typing" by chunking the final message.
            chunk_size = 36
            for i in range(0, len(text), chunk_size):
                yield ndjson_line({"type": "delta", "text": text[i : i + chunk_size]})
            yield ndjson_line({"type": "final", "result": {"ok": True, "job_id": req.job_id, **parsed}})
        except Exception as e:
            yield ndjson_line({"type": "error", "message": str(e)})

    return StreamingResponse(gen(), media_type="application/x-ndjson")


@app.post("/api/run")
def api_run(dry_run: bool = False) -> dict:
    if not INBOX.is_dir():
        raise HTTPException(status_code=400, detail=f"Inbox missing: {INBOX}")
    jobs = inbox_job_dirs(INBOX)
    if not jobs:
        raise HTTPException(status_code=400, detail="No job_* folders in inbox.")
    results = []
    errors = []
    for job in jobs:
        try:
            receipt = process_job(job, STAGING, RECEIPTS, dry_run=dry_run, log=False)
            results.append({"job_id": job.name, "receipt": receipt})
        except Exception as e:
            errors.append({"job_id": job.name, "error": str(e), "trace": traceback.format_exc()})
    return {"dry_run": dry_run, "results": results, "errors": errors}


@app.get("/api/receipts")
def api_receipts() -> dict:
    if not RECEIPTS.is_dir():
        return {"receipts": []}
    out = []
    for p in sorted(RECEIPTS.glob("job_*_receipt.json")):
        try:
            text = p.read_text(encoding="utf-8")
            out.append({"file": p.name, "content": json.loads(text)})
        except Exception as e:
            out.append({"file": p.name, "error": str(e)})
    return {"receipts": out}


@app.get("/api/prompts")
def api_prompts() -> PlainTextResponse:
    if not PROMPTS_FILE.is_file():
        raise HTTPException(status_code=404, detail="PROMPTS.md not found")
    return PlainTextResponse(PROMPTS_FILE.read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")


@app.get("/download/manifest/{job_id}")
def download_manifest(job_id: str):
    """Best-effort: find upload_manifest under staging for job_id (e.g. job_001)."""
    matches = list(STAGING.glob(f"**/{job_id}/upload_manifest.json"))
    if not matches:
        raise HTTPException(status_code=404, detail="Manifest not found")
    return FileResponse(matches[0], filename="upload_manifest.json", media_type="application/json")


def main() -> None:
    import uvicorn

    uvicorn.run("webapp:app", host="127.0.0.1", port=3001, reload=False)


if __name__ == "__main__":
    main()
