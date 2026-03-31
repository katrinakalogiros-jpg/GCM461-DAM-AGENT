# GCM471 — Local DAM agent demo

Folder-based workflow mock: **Google Form → Drive → Enfocus Switch** (you simulate hand-off) → **`dam_agent.py`** stages JPG / PDF / SVG and writes **JSON receipts** (no real TMU DAM API).

## Setup

```bash
cd "/Users/katrinakalogiros/Desktop/GCM471 AI"
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`requirements.txt`: **Pillow** (mock assets), **FastAPI** + **Uvicorn** (web UI on port 3001). Core ingest logic in `dam_agent.py` uses the Python standard library only.

## Generate mock Switch output

```bash
python make_mock_job.py
```

This creates **`enfocus_out/job_001/`** with `metadata.json`, `assets/` (mixed `.jpg`, `.jpeg`, `.pdf`, `.svg`, plus a `.tmp` file to show **skipped** files in the receipt).

## Run the agent

```bash
python dam_agent.py --inbox ./enfocus_out --staging ./dam_staging --receipts ./receipts
```

Optional: `--dry-run` — validate and print receipt JSON without copying files or writing manifests.

## Web UI (port 3001)

```bash
source .venv/bin/activate
python webapp.py
```

Or: `uvicorn webapp:app --host 127.0.0.1 --port 3001`

Open **http://127.0.0.1:3001** — **Generate mock job**, **Run agent**, **Refresh**. Use **Open PROMPTS.md** for the professor-facing prompt text during screen capture.

## Prompts (course evidence)

See **`PROMPTS.md`**: system prompt + user examples aligned with the same policy as `dam_agent.py`.

## Screen recording checklist

1. Show **`enfocus_out/job_001/`** — `metadata.json` and **`assets/`** with mixed types.
2. Run the agent from the **terminal** or the **web UI** and show receipt JSON.
3. Open **`dam_staging/<collection-slug>/job_001/`** — folders **`jpg/`**, **`pdf/`**, **`svg/`** and **`upload_manifest.json`**.
4. Open **`receipts/job_001_receipt.json`** — status, counts, `skipped_files`, mock DAM note.

## Layout

| Path | Role |
|------|------|
| `enfocus_out/job_*` | Inbox (what Switch would drop) |
| `dam_staging/<slug>/job_*` | Staged copies + `upload_manifest.json` |
| `receipts/job_*_receipt.json` | Audit / demo receipt |
