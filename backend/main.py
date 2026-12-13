from __future__ import annotations

import threading
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.analyzer import list_cloudinary_history




load_dotenv()

from backend.analyzer import (
    AnalysisSession,
    RejectedFile,
    analyze_session,
    compare_pair,
    delete_from_cloudinary,
    export_csv,
    export_json,
    generate_clean_zip,
    generate_contact_sheet_png,
    generate_diff_heatmap_png,
    make_session_dir,
    process_uploaded_file,
    sync_clean_images_to_cloudinary,
)

MAX_FILES = 1000
MAX_FILE_BYTES = 25 * 1024 * 1024

SESSIONS: dict[str, AnalysisSession] = {}
LOCK = threading.Lock()


class BulkDeleteRequest(BaseModel):
    image_ids: list[str]


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    with LOCK:
        for sess in SESSIONS.values():
            sess.cleanup()
        SESSIONS.clear()


app = FastAPI(title="Image Similarity & Duplicate Detection System", version="2.3.2", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


def _get_session(session_id: str) -> AnalysisSession:
    with LOCK:
        sess = SESSIONS.get(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="Session not found.")
    return sess


@app.get("/", include_in_schema=False)
def serve_index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.post("/api/analyze")
async def api_analyze(
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(...),
    threshold: float = Form(90.0, ge=50.0, le=100.0),
    detect_rotations: bool = Form(True),
    enable_orb: bool = Form(False),
) -> dict:
    if not files or len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Upload between 1 and {MAX_FILES} files.")

    session_id = str(uuid.uuid4())
    session = AnalysisSession(
        session_id=session_id,
        temp_dir=make_session_dir(),
        threshold=threshold,
        detect_rotations=detect_rotations,
        enable_orb=enable_orb,
    )
    with LOCK:
        SESSIONS[session_id] = session

    for up in files:
        fname = Path(up.filename or "unnamed").name
        try:
            raw = await up.read(MAX_FILE_BYTES + 1)
        except Exception as exc:
            session.rejected.append(RejectedFile(filename=fname, reason=f"Read error: {exc}"))
            continue
        finally:
            await up.close()

        if len(raw) > MAX_FILE_BYTES:
            session.rejected.append(RejectedFile(filename=fname, reason="Exceeds 25 MB limit."))
            continue

        rec, rej = process_uploaded_file(session.temp_dir, fname, up.content_type, raw)
        if rec:
            session.records.append(rec)
        elif rej:
            session.rejected.append(rej)

    report = analyze_session(session, threshold, detect_rotations, enable_orb)
    saved_imgs = [
        {
            "filename": r.filename,
            "width": getattr(r, "width", None),
            "height": getattr(r, "height", None),
            "format": getattr(r, "fmt", None),
            "bytes": getattr(r, "size_bytes", None),
        }
        for r in session.records
    ]
    save_session_to_db(session_id, saved_imgs, extra={"analysis": report})
    background_tasks.add_task(sync_clean_images_to_cloudinary, session)
    return report


@app.post("/api/rethreshold")
def api_rethreshold(
    session_id: str = Form(...),
    threshold: float = Form(..., ge=50.0, le=100.0),
    detect_rotations: bool = Form(True),
    enable_orb: bool = Form(False),
) -> dict:
    session = _get_session(session_id)
    return analyze_session(session, threshold, detect_rotations, enable_orb)


@app.delete("/api/sessions/{session_id}/images/{image_id}")
def api_delete_image(session_id: str, image_id: str, background_tasks: BackgroundTasks) -> dict:
    session = _get_session(session_id)
    target = next((r for r in session.records if r.image_id == image_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="Image not found.")
    session.records = [r for r in session.records if r.image_id != image_id]
    target.file_path.unlink(missing_ok=True)
    background_tasks.add_task(delete_from_cloudinary, session_id, target)
    return analyze_session(session, session.threshold, session.detect_rotations, session.enable_orb)


@app.post("/api/sessions/{session_id}/bulk-delete")
def api_bulk_delete(session_id: str, payload: BulkDeleteRequest, background_tasks: BackgroundTasks) -> dict:
    session = _get_session(session_id)
    ids_to_remove = set(payload.image_ids)
    kept = []
    for rec in session.records:
        if rec.image_id in ids_to_remove:
            rec.file_path.unlink(missing_ok=True)
            background_tasks.add_task(delete_from_cloudinary, session_id, rec)
        else:
            kept.append(rec)
    session.records = kept
    return analyze_session(session, session.threshold, session.detect_rotations, session.enable_orb)


@app.get("/api/compare")
def api_compare(session_id: str = Query(...), image_a_id: str = Query(...), image_b_id: str = Query(...)) -> dict:
    session = _get_session(session_id)
    by_id = {r.image_id: r for r in session.records}
    if image_a_id not in by_id or image_b_id not in by_id:
        raise HTTPException(status_code=404, detail="Selected image not found.")
    return compare_pair(by_id[image_a_id], by_id[image_b_id], session.threshold, session.detect_rotations)


@app.get("/api/diff-heatmap")
def api_diff_heatmap(session_id: str = Query(...), image_a_id: str = Query(...), image_b_id: str = Query(...)) -> Response:
    session = _get_session(session_id)
    by_id = {r.image_id: r for r in session.records}
    if image_a_id not in by_id or image_b_id not in by_id:
        raise HTTPException(status_code=404, detail="Selected image not found.")
    return Response(content=generate_diff_heatmap_png(by_id[image_a_id], by_id[image_b_id]), media_type="image/png")


@app.get("/api/download-clean-zip")
def api_download_clean_zip(session_id: str = Query(...)) -> Response:
    session = _get_session(session_id)
    zip_bytes = generate_clean_zip(session)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="clean_collection_{session_id[:8]}.zip"'},
    )


@app.get("/api/contact-sheet")
def api_contact_sheet(session_id: str = Query(...), group_id: str = Query(...)) -> Response:
    session = _get_session(session_id)
    try:
        png_bytes = generate_contact_sheet_png(session, group_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Content-Disposition": f'attachment; filename="contact_sheet_{group_id}.png"'},
    )


@app.get("/api/export")
def api_export(session_id: str = Query(...), fmt: Literal["json", "csv"] = Query("json")) -> Response:
    session = _get_session(session_id)
    report = session.last_report or analyze_session(
        session, session.threshold, session.detect_rotations, session.enable_orb
    )
    if fmt == "csv":
        return PlainTextResponse(
            export_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="report_{session_id[:8]}.csv"'},
        )
    return PlainTextResponse(
        export_json(report),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="report_{session_id[:8]}.json"'},
    )


@app.get("/api/files/{session_id}/{stored_name}")
def api_serve_file(session_id: str, stored_name: str) -> Response:
    safe = Path(stored_name).name
    if safe != stored_name:
        raise HTTPException(status_code=404, detail="File not found.")

    try:
        session = _get_session(session_id)
        target = (session.temp_dir / safe).resolve()
        if str(target).startswith(str(session.temp_dir.resolve())) and target.is_file():
            return FileResponse(target)

        stem = Path(safe).stem
        matched = next((r for r in session.records if r.image_id == stem and r.cloud_url), None)
        if matched and matched.cloud_url:
            return RedirectResponse(url=matched.cloud_url)
    except Exception:
        pass

    try:
        import json
        from backend.db import DEFAULT_DB_PATH, _get_conn
        stem = Path(safe).stem
        with _get_conn(DEFAULT_DB_PATH) as conn:
            row = conn.execute(
                "SELECT payload_json FROM sessions_history WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        if row and row[0]:
            payload = json.loads(row[0]) if isinstance(row[0], str) else {}
            imgs = payload.get("images") if isinstance(payload, dict) else []
            if isinstance(imgs, list):
                for img in imgs:
                    if not isinstance(img, dict):
                        continue
                    fname = str(img.get("filename") or "")
                    pid = str(img.get("public_id") or "")
                    if (
                        safe in (fname, f"{stem}.png", f"{stem}.jpg", f"{stem}.jpeg", f"{stem}.webp")
                        or stem in (fname, pid)
                    ):
                        cloud_url = img.get("cloud_url") or img.get("secure_url") or img.get("url")
                        if cloud_url:
                            return RedirectResponse(url=str(cloud_url))
    except Exception:
        pass

    raise HTTPException(status_code=404, detail="File not found.")
from backend.db import delete_session_from_db, get_all_history, init_history_db, save_session_to_db

init_history_db()


@app.get("/api/history")
def api_history(max_results: int = 100):
    clamped = max(1, min(max_results, 500))
    return get_all_history(max_results=clamped)

@app.delete("/api/history/{session_id}")
def api_delete_history(session_id: str):
    deleted = delete_session_from_db(session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Session not found in history.")
    return {"deleted": True, "session_id": session_id}
