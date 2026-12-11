"""Fuse AI Knowledge Assistant: the FastAPI app and its routes.

Everything behind the routes lives in its own module:
  settings.py, clients.py, auth.py, schemas.py, database.py, answering.py,
  retrieval/ (search, file index, classic RAG) and agents/ (the agent).
"""
import os
import threading
import time
from datetime import datetime
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response

import clients
import database
import settings
from answering import generate_answer
from auth import is_admin, require_admin, verify_password
from retrieval.file_index import get_file_index
from retrieval.scoping import in_folder
from schemas import EvaluationRequest, FeedbackRequest, QueryRequest

app = FastAPI(title="Fuse AI Knowledge Assistant")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Created here, once, so a missing key stops the app at startup as before.
clients.init_clients()


# ── Startup ───────────────────────────────────────────────
@app.on_event("startup")
def startup():
    database.init_db()

    def warm_file_index():
        try:
            print(f"File index ready: {len(get_file_index())} files")
        except Exception as e:
            print(f"Could not build the file index at startup: {e}")
    threading.Thread(target=warm_file_index, daemon=True).start()


# ── Pages and session ─────────────────────────────────────
@app.get("/")
def root():
    return {"status": "Fuse AI Knowledge Assistant is running"}


@app.get("/logout")
def logout():
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Logged out",
        headers={"WWW-Authenticate": "Basic"},
    )


@app.get("/me")
def get_me(username: str = Depends(verify_password)):
    return {"username": username, "is_admin": is_admin(username)}


@app.get("/ui")
def serve_ui(username: str = Depends(verify_password)):
    return FileResponse(os.path.join(settings.BASE_DIR, "app.html"))


@app.get("/admin")
def serve_admin(username: str = Depends(require_admin)):
    return FileResponse(os.path.join(settings.BASE_DIR, "logs.html"))


# ── Folders and files ─────────────────────────────────────
@app.get("/folders")
def get_folders(refresh: bool = False, username: str = Depends(verify_password)):
    files = get_file_index(refresh=refresh)
    return {"folders": sorted({f["folder_path"] for f in files}, key=str.lower)}


@app.get("/files")
def get_files(folder_path: str = None, username: str = Depends(verify_password)):
    files = get_file_index()
    if folder_path:
        files = [f for f in files if in_folder(f["folder_path"], folder_path)]
    return {"files": files}


# ── Asking a question ─────────────────────────────────────
@app.post("/query")
def query(request: QueryRequest, username: str = Depends(verify_password)):
    start_time = time.perf_counter()

    result = generate_answer(
        request.question,
        request.folder_path,
        request.selected_file,
        request.history
    )

    latency_ms = int((time.perf_counter() - start_time) * 1000)

    row_id = database.log_conversation(
        username=username,
        question=request.question,
        answer=result["answer"],
        folder_path=request.folder_path,
        selected_file=request.selected_file,
        sources=result.get("sources", []),
        rewritten_query=result.get("rewritten_query"),
        retrieved_chunks=result.get("retrieved_chunks", []),
        model=result.get("model"),
        latency_ms=latency_ms
    )

    # Keep the UI payload lean; the full retrieved_chunks stay in the DB for eval.
    return {
        "id": row_id,
        "answer": result["answer"],
        "sources": result.get("sources", []),
    }


@app.post("/feedback")
def submit_feedback(request: FeedbackRequest, username: str = Depends(verify_password)):
    """Any logged-in user can rate an answer (👍/👎) with an optional comment."""
    try:
        updated = database.save_feedback(request.conversation_id, request.feedback, request.comment)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not save feedback: {e}")
    if not updated:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"ok": True, "id": request.conversation_id}


# ── Evaluation console (admin) ────────────────────────────
@app.post("/evaluate")
def evaluate(request: EvaluationRequest, username: str = Depends(require_admin)):
    """Admin fills in the expected answer and/or review status for a row."""
    if request.expected_answer is None and request.evaluation_status is None:
        raise HTTPException(status_code=400, detail="Nothing to update")
    try:
        updated = database.save_evaluation(
            request.conversation_id, request.expected_answer, request.evaluation_status
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not save evaluation: {e}")
    if not updated:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"ok": True, "id": request.conversation_id}


@app.get("/logs")
def get_logs(limit: Optional[int] = None, username: str = Depends(require_admin)):
    """Full conversation history (no 100-row cap). Pass ?limit=N to page."""
    rows = database.fetch_all_rows(limit=limit)
    return {"count": len(rows), "conversations": rows}


@app.get("/logs/export")
def export_logs(format: str = "jsonl", username: str = Depends(require_admin)):
    rows = database.fetch_all_rows()
    stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")

    if format == "csv":
        content = database.rows_to_csv(rows)
        media_type = "text/csv"
        filename = f"fuse_eval_dataset_{stamp}.csv"
    else:
        content = database.rows_to_jsonl(rows)
        media_type = "application/x-ndjson"
        filename = f"fuse_eval_dataset_{stamp}.jsonl"

    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/debug/db")
def debug_db(username: str = Depends(require_admin)):
    """Admin-only diagnostics: confirms which DB file is in use, its real schema,
    row count, and the last logging error (if any)."""
    return database.debug_info()
