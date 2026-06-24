"""Cymbal Bank CAM Engine — Standalone Web Application.

FastAPI backend that:
  - Accepts document uploads and stores them in GCS
  - Creates an Agent Engine session and streams progress via SSE
  - Proxies the finished PDF back to the browser
"""

import asyncio
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import vertexai
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from google.cloud import storage
from sse_starlette.sse import EventSourceResponse
from vertexai import agent_engines

# ---------------------------------------------------------------------------
# Configuration (overridable via environment variables)
# ---------------------------------------------------------------------------
PROJECT_ID = os.getenv("GCP_PROJECT", "house-atreides")
LOCATION = os.getenv("GCP_LOCATION", "us-central1")
UPLOAD_BUCKET = os.getenv("UPLOAD_BUCKET", "house-atreides-output")
OUTPUT_BUCKET = os.getenv("OUTPUT_BUCKET", "house-atreides-output")
AGENT_RESOURCE_NAME = os.getenv("AGENT_RESOURCE_NAME", "")

app = FastAPI(title="Cymbal Bank CAM Engine", version="1.0.0")

# Serve the static UI from the static/ directory
static_dir = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# ---------------------------------------------------------------------------
# In-memory job registry (single-instance Cloud Run; acceptable for demo)
# ---------------------------------------------------------------------------
jobs: dict[str, dict] = {}
job_queues: dict[str, asyncio.Queue] = {}
_main_loop: asyncio.AbstractEventLoop | None = None


@app.on_event("startup")
async def startup():
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    vertexai.init(project=PROJECT_ID, location=LOCATION)


# ---------------------------------------------------------------------------
# Background agent runner (executes in a daemon thread)
# ---------------------------------------------------------------------------

def _find_job_pdf(job_id: str, created_after: datetime | None) -> str | None:
    """Scan the output bucket for a PDF whose name starts with job_id.

    The agent's compile_and_save_cam_pdf always prefixes the filename with the
    job_id, so this lookup is reliable regardless of the company name chosen.
    Falls back to any PDF created after upload_time if no prefix match exists.
    """
    try:
        gcs_client = storage.Client()
        candidates = []
        for blob in gcs_client.list_blobs(OUTPUT_BUCKET):
            if not blob.name.endswith(".pdf"):
                continue
            if blob.name.startswith("uploads/") or blob.name.startswith("staging/"):
                continue
            # Primary: exact job_id prefix
            if blob.name.startswith(job_id):
                return f"gs://{OUTPUT_BUCKET}/{blob.name}"
            # Secondary: any PDF created after the upload started
            if created_after and blob.time_created and blob.time_created > created_after:
                candidates.append(blob)
        if candidates:
            latest = max(candidates, key=lambda b: b.time_created)
            return f"gs://{OUTPUT_BUCKET}/{latest.name}"
    except Exception:
        pass
    return None


def _put_event(job_id: str, event: dict) -> None:
    """Thread-safe queue insertion into the job's SSE queue."""
    if job_id in job_queues and _main_loop:
        asyncio.run_coroutine_threadsafe(job_queues[job_id].put(event), _main_loop)


def _extract_text(event: object) -> str:
    """Extract human-readable text from an ADK streaming event."""
    # Handle both dict and object representations
    if isinstance(event, dict):
        content = event.get("content", {})
    else:
        content = getattr(event, "content", {}) or {}

    if isinstance(content, dict):
        parts = content.get("parts", [])
    else:
        parts = getattr(content, "parts", []) or []

    fragments = []
    for part in parts:
        if isinstance(part, dict):
            if "text" in part:
                fragments.append(part["text"])
            elif "function_call" in part:
                fc = part["function_call"]
                name = fc.get("name", "tool") if isinstance(fc, dict) else getattr(fc, "name", "tool")
                fragments.append(f"\n[→ Calling {name}...]\n")
            elif "function_response" in part:
                fr = part["function_response"]
                if isinstance(fr, dict):
                    name = fr.get("name", "tool")
                    resp = str(fr.get("response", ""))
                else:
                    name = getattr(fr, "name", "tool")
                    resp = str(getattr(fr, "response", ""))
                # Show first 300 chars of tool response
                short = resp[:300] + ("…" if len(resp) > 300 else "")
                fragments.append(f"[← {name}: {short}]\n")
        else:
            text = getattr(part, "text", None)
            if text:
                fragments.append(text)

    return "".join(fragments)


def _run_agent(job_id: str, gcs_uris: list[str]) -> None:
    """Stream the agent response in a background thread."""
    try:
        jobs[job_id]["status"] = "running"
        _put_event(job_id, {"type": "status", "text": "Connecting to Agent Engine..."})
        print(f"[{job_id}] Starting agent run. AGENT_RESOURCE_NAME={AGENT_RESOURCE_NAME}", flush=True)

        remote_agent = agent_engines.get(AGENT_RESOURCE_NAME)
        print(f"[{job_id}] Agent retrieved: {remote_agent.resource_name}", flush=True)

        # Create a per-job user so sessions don't collide
        user_id = f"web-{job_id}"
        session = remote_agent.create_session(user_id=user_id)
        print(f"[{job_id}] Session created: {session}", flush=True)

        # session may be a dict or an object
        session_id = (
            session.get("id") or session.get("name", "").split("/")[-1]
            if isinstance(session, dict)
            else getattr(session, "id", None) or getattr(session, "name", "").split("/")[-1]
        )
        print(f"[{job_id}] Session ID: {session_id}", flush=True)

        jobs[job_id]["agent_session_id"] = session_id
        _put_event(job_id, {"type": "status", "text": "Session established. Starting CAM generation — this may take 20–40 minutes for a full document."})

        # Build the initial prompt — list files one per line and EXPLICITLY
        # require sequential (one-at-a-time) reading to avoid batching all
        # reads into a single Vertex AI session event (10 MB limit).
        uri_list = "\n".join(f"- {uri}" for uri in gcs_uris)
        message = (
            f"Job ID: {job_id}\n\n"
            f"Please create a Credit Authorization Memo from the following source documents. "
            f"You MUST read these documents ONE AT A TIME — call read_gcs_document (or parse_gcs_uri) "
            f"for exactly ONE document per turn, wait for the result, then proceed to the next document. "
            f"Do NOT call read_gcs_document for multiple documents in the same turn.\n\n"
            f"Documents to process:\n{uri_list}\n\n"
            f"Use '{job_id}' as the job_id parameter in every call to append_to_cam_draft() "
            f"and compile_and_save_cam_pdf(). Name the output PDF file 'CAM_{job_id}'."
        )

        accumulated_text = ""
        upload_time = jobs[job_id].get("upload_time")
        event_count = 0
        print(f"[{job_id}] Calling stream_query...", flush=True)

        for event in remote_agent.stream_query(
            user_id=user_id,
            session_id=session_id,
            message=message,
        ):
            event_count += 1
            text = _extract_text(event)
            # Log every event type to Cloud Run stdout for debugging
            if isinstance(event, dict):
                content = event.get("content", {})
                parts = content.get("parts", []) if isinstance(content, dict) else []
                event_types = []
                for p in parts:
                    if isinstance(p, dict):
                        if "text" in p:
                            event_types.append(f"text({len(p['text'])}ch)")
                        elif "function_call" in p:
                            fc = p["function_call"]
                            event_types.append(f"call({fc.get('name','?') if isinstance(fc,dict) else fc})")
                        elif "function_response" in p:
                            fr = p["function_response"]
                            event_types.append(f"resp({fr.get('name','?') if isinstance(fr,dict) else fr})")
                print(f"[{job_id}] event#{event_count}: finish={event.get('finish_reason')} parts={event_types}", flush=True)
            else:
                print(f"[{job_id}] event#{event_count}: {type(event).__name__}", flush=True)
            if text:
                accumulated_text += text
                _put_event(job_id, {"type": "progress", "text": text})

        print(f"[{job_id}] stream_query finished. Total events: {event_count}. accumulated_text length: {len(accumulated_text)}", flush=True)

        # Locate the output PDF using three strategies in priority order:
        # 1. GCS scan for files prefixed with job_id (most reliable — agent
        #    always prefixes the filename with job_id in compile_and_save_cam_pdf).
        # 2. Regex match on the agent's text output for any gs://...pdf URI.
        # 3. Fallback: deterministic name we asked the agent to use.
        pdf_gcs_path = _find_job_pdf(job_id, upload_time)

        if not pdf_gcs_path:
            pdf_match = re.search(r"gs://[^\s\"'<>]+\.pdf", accumulated_text)
            pdf_gcs_path = pdf_match.group(0) if pdf_match else None

        if not pdf_gcs_path:
            pdf_gcs_path = f"gs://{OUTPUT_BUCKET}/CAM_{job_id}.pdf"

        jobs[job_id]["status"] = "done"
        jobs[job_id]["pdf_gcs_path"] = pdf_gcs_path
        _put_event(job_id, {"type": "done", "pdf_path": pdf_gcs_path})

    except Exception as exc:
        jobs[job_id]["status"] = "error"
        jobs[job_id]["error"] = str(exc)
        _put_event(job_id, {"type": "error", "message": str(exc)})


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.get("/")
async def root():
    return FileResponse(str(static_dir / "index.html"))


@app.post("/upload")
async def upload(files: list[UploadFile] = File(...)):
    """Upload source documents, store in GCS, and kick off the agent."""
    if not AGENT_RESOURCE_NAME:
        raise HTTPException(
            status_code=503,
            detail="AGENT_RESOURCE_NAME environment variable not set. Deploy the agent first.",
        )

    job_id = uuid.uuid4().hex[:10]
    jobs[job_id] = {
        "status": "uploading",
        "files": [],
        "pdf_gcs_path": None,
        "upload_time": datetime.now(timezone.utc),
    }
    job_queues[job_id] = asyncio.Queue()

    gcs_client = storage.Client()
    gcs_uris = []

    for f in files:
        raw = await f.read()
        blob_path = f"uploads/{job_id}/{f.filename}"
        bucket = gcs_client.bucket(UPLOAD_BUCKET)
        blob = bucket.blob(blob_path)
        blob.upload_from_string(
            raw,
            content_type=f.content_type or "application/octet-stream",
        )
        gcs_uri = f"gs://{UPLOAD_BUCKET}/{blob_path}"
        gcs_uris.append(gcs_uri)
        jobs[job_id]["files"].append(f.filename)

    jobs[job_id]["gcs_uris"] = gcs_uris
    jobs[job_id]["status"] = "queued"

    # Start agent in a daemon thread so the upload response returns immediately
    t = threading.Thread(target=_run_agent, args=(job_id, gcs_uris), daemon=True)
    t.start()

    return {"job_id": job_id, "files": jobs[job_id]["files"], "gcs_uris": gcs_uris}


@app.get("/events/{job_id}")
async def events(job_id: str):
    """Server-Sent Events endpoint — streams agent progress to the browser."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    async def generate() -> AsyncIterator[dict]:
        job = jobs[job_id]

        # Immediately send current state so late-connecting clients catch up
        yield {"data": json.dumps({"type": "status", "text": f"Job {job_id}: {job['status']}"})}

        if job["status"] == "done":
            yield {"data": json.dumps({"type": "done", "pdf_path": job["pdf_gcs_path"]})}
            return
        if job["status"] == "error":
            yield {"data": json.dumps({"type": "error", "message": job.get("error", "Unknown error")})}
            return

        queue = job_queues[job_id]
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=45)
                yield {"data": json.dumps(event)}
                if event.get("type") in ("done", "error"):
                    break
            except asyncio.TimeoutError:
                # Keepalive comment so the browser doesn't close the connection
                yield {"comment": "keepalive"}

    return EventSourceResponse(generate())


@app.get("/status/{job_id}")
async def status(job_id: str):
    """Polling alternative to SSE — returns current job status as JSON."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    job = jobs[job_id]
    return {
        "job_id": job_id,
        "status": job["status"],
        "files": job.get("files", []),
        "pdf_ready": job["status"] == "done",
        "error": job.get("error"),
    }


@app.get("/pdf/{job_id}")
async def get_pdf(job_id: str):
    """Proxy the finished PDF from GCS to the browser."""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")

    job = jobs[job_id]
    if job["status"] != "done" or not job.get("pdf_gcs_path"):
        raise HTTPException(status_code=404, detail="PDF not yet available")

    pdf_gcs_path = job["pdf_gcs_path"]
    # Parse gs://bucket/object
    stripped = pdf_gcs_path[5:]  # remove "gs://"
    bucket_name, _, blob_name = stripped.partition("/")

    gcs_client = storage.Client()
    bucket = gcs_client.bucket(bucket_name)
    blob = bucket.blob(blob_name)

    try:
        pdf_bytes = blob.download_as_bytes()
    except Exception as exc:
        raise HTTPException(status_code=404, detail=f"PDF not found in GCS: {exc}")

    filename = blob_name.split("/")[-1]
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )
