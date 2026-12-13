from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(
    os.getenv("HISTORY_DB_PATH", "/tmp/simimg_history.db")
    if Path("/tmp").exists()
    else "simimg_history.db"
)


def _get_conn(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_history_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    with _get_conn(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions_history (
                session_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )
            """
        )
        conn.commit()


def save_session_to_db(
    session_id: str,
    images: list[dict[str, Any]],
    extra: dict[str, Any] | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    init_history_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    with _get_conn(db_path) as conn:
        row = conn.execute(
            "SELECT created_at, payload_json FROM sessions_history WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        created_at = row["created_at"] if row else now
        existing_extra: dict[str, Any] = {}
        existing_images: list[dict[str, Any]] = []
        if row and row["payload_json"]:
            try:
                old_payload = json.loads(row["payload_json"])
                if isinstance(old_payload.get("extra"), dict):
                    existing_extra = old_payload["extra"]
                if isinstance(old_payload.get("images"), list):
                    existing_images = old_payload["images"]
            except Exception:
                pass
        merged_extra = {**existing_extra, **(extra or {})}
        final_images = images if images else existing_images
        payload = {
            "session_id": session_id,
            "image_count": len(final_images),
            "images": final_images,
            "extra": merged_extra,
        }

        conn.execute(
            """
            INSERT INTO sessions_history (session_id, created_at, updated_at, payload_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                updated_at = excluded.updated_at,
                payload_json = excluded.payload_json
            """,
            (session_id, created_at, now, json.dumps(payload, default=str)),
        )
        conn.commit()


def _configure_cloudinary_from_env() -> bool:
    cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    api_key = os.getenv("CLOUDINARY_API_KEY", "").strip()
    api_secret = os.getenv("CLOUDINARY_API_SECRET", "").strip()
    if not (cloud_name and api_key and api_secret):
        return False

    import cloudinary

    cloudinary.config(
        cloud_name=cloud_name,
        api_key=api_key,
        api_secret=api_secret,
        secure=True,
    )
    return True


def sync_cloudinary_to_db(
    prefix: str = "simimg_studio",
    max_results: int = 100,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    init_history_db(db_path)
    if not _configure_cloudinary_from_env():
        return {"cloudinary_enabled": False, "synced_sessions": 0}

    import cloudinary.api

    try:
        try:
            res = cloudinary.api.resources(
                type="upload",
                prefix=prefix,
                max_results=max_results,
                timeout=8,
            )
            items = res.get("resources", [])
            if not items and prefix:
                fallback = cloudinary.api.resources(
                    type="upload",
                    max_results=max_results,
                    timeout=8,
                )
                items = fallback.get("resources", [])
        except TypeError:
            res = cloudinary.api.resources(
                type="upload",
                prefix=prefix,
                max_results=max_results,
            )
            items = res.get("resources", [])
            if not items and prefix:
                fallback = cloudinary.api.resources(
                    type="upload",
                    max_results=max_results,
                )
                items = fallback.get("resources", [])
    except Exception as exc:
        return {
            "cloudinary_enabled": True,
            "synced_sessions": 0,
            "error": str(exc),
        }

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        public_id = str(item.get("public_id", ""))
        parts = public_id.split("/")
        if len(parts) >= 3 and parts[0] == "simimg_studio":
            sid = parts[1]
            fname = parts[-1]
        elif len(parts) >= 2:
            sid = parts[0]
            fname = parts[-1]
        else:
            sid = "cloudinary_uploads"
            fname = public_id or "image"

        grouped.setdefault(sid, []).append(
            {
                "public_id": public_id,
                "filename": fname,
                "cloud_url": item.get("secure_url"),
                "width": item.get("width"),
                "height": item.get("height"),
                "format": item.get("format"),
                "bytes": item.get("bytes"),
                "created_at": item.get("created_at"),
            }
        )

    for sid, imgs in grouped.items():
        save_session_to_db(sid, imgs, extra={"source": "cloudinary"}, db_path=db_path)

    return {
        "cloudinary_enabled": True,
        "synced_sessions": len(grouped),
        "total_images": len(items),
    }


def get_all_history(
    max_results: int = 100,
    db_path: Path = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    sync_info = sync_cloudinary_to_db(prefix="simimg_studio", max_results=max_results, db_path=db_path)

    with _get_conn(db_path) as conn:
        rows = conn.execute(
            """
            SELECT session_id, created_at, updated_at, payload_json
            FROM sessions_history
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (max_results,),
        ).fetchall()

    sessions: list[dict[str, Any]] = []
    total_images = 0
    for r in rows:
        data = json.loads(r["payload_json"])
        imgs = data.get("images", [])
        total_images += len(imgs)
        sessions.append(
            {
                "session_id": r["session_id"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "image_count": len(imgs),
                "images": imgs,
                "extra": data.get("extra", {}),
            }
        )

    return {
        "cloudinary_enabled": sync_info.get("cloudinary_enabled", False),
        "sync_error": sync_info.get("error"),
        "sessions": sessions,
        "total_images": total_images,
    }

def delete_session_from_db(
    session_id: str,
    db_path: Path = DEFAULT_DB_PATH,
) -> bool:
    init_history_db(db_path)
    with _get_conn(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM sessions_history WHERE session_id = ?",
            (session_id,),
        )
        conn.commit()
        return cur.rowcount > 0