from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import shutil
import tempfile
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cloudinary
import cloudinary.uploader
import cv2
import imagehash
import numpy as np
from PIL import ExifTags, Image, ImageDraw, ImageOps, UnidentifiedImageError

ALLOWED_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_MIME_TYPES: set[str] = {"image/jpeg", "image/png", "image/webp"}
HASH_SIZE: int = 8
HASH_BITS: int = HASH_SIZE * HASH_SIZE
ROTATION_ANGLES: tuple[int, ...] = (0, 90, 180, 270)
ORB_MAX_DIM: int = 640
BLUR_THRESHOLD: float = 80.0


class BKTree:
    """Burkhard-Keller tree for fast Hamming-distance range queries over 64-bit integer hashes."""

    def __init__(self) -> None:
        self.root: tuple[int, list[Any], dict[int, Any]] | None = None

    def add(self, hash_int: int, payload: Any) -> None:
        if self.root is None:
            self.root = (hash_int, [payload], {})
            return
        node = self.root
        while True:
            node_hash, payloads, children = node
            dist = (hash_int ^ node_hash).bit_count()
            if dist == 0:
                payloads.append(payload)
                return
            if dist in children:
                node = children[dist]
            else:
                children[dist] = (hash_int, [payload], {})
                return

    def query(self, hash_int: int, max_dist: int) -> list[tuple[int, Any]]:
        if self.root is None:
            return []
        results: list[tuple[int, Any]] = []
        stack = [self.root]
        while stack:
            node_hash, payloads, children = stack.pop()
            dist = (hash_int ^ node_hash).bit_count()
            if dist <= max_dist:
                for p in payloads:
                    results.append((dist, p))
            low, high = dist - max_dist, dist + max_dist
            for edge_dist, child in children.items():
                if low <= edge_dist <= high:
                    stack.append(child)
        return results


@dataclass
class ImageRecord:
    image_id: str
    filename: str
    stored_name: str
    file_path: Path
    size_bytes: int
    width: int
    height: int
    format: str
    color_mode: str
    sharpness_score: float
    exif: dict[str, str]
    sha256: str
    phash_str: str
    dhash_str: str
    phash_rotations: dict[int, int]
    dhash_int: int
    orb_descriptors: np.ndarray | None
    cloud_url: str | None = None
    cloud_public_id: str | None = None

    @property
    def pixel_area(self) -> int:
        return self.width * self.height

    def to_public_dict(self, session_id: str) -> dict[str, Any]:
        return {
            "image_id": self.image_id,
            "filename": self.filename,
            "url": f"/api/files/{session_id}/{self.stored_name}",
            "cloud_url": self.cloud_url,
            "cloud_public_id": self.cloud_public_id,
            "size_bytes": self.size_bytes,
            "width": self.width,
            "height": self.height,
            "resolution": f"{self.width}x{self.height}",
            "format": self.format,
            "color_mode": self.color_mode,
            "sharpness_score": self.sharpness_score,
            "is_blurry": self.sharpness_score < BLUR_THRESHOLD,
            "exif": self.exif,
            "sha256": self.sha256,
            "phash": self.phash_str,
            "dhash": self.dhash_str,
        }


@dataclass
class RejectedFile:
    filename: str
    reason: str


@dataclass
class AnalysisSession:
    session_id: str
    temp_dir: Path
    threshold: float
    detect_rotations: bool = True
    enable_orb: bool = False
    records: list[ImageRecord] = field(default_factory=list)
    rejected: list[RejectedFile] = field(default_factory=list)
    last_report: dict[str, Any] = field(default_factory=dict)

    def cleanup(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)


class UnionFind:
    def __init__(self, items: list[str]) -> None:
        self.parent: dict[str, str] = {item: item for item in items}

    def find(self, item: str) -> str:
        root = self.parent[item]
        if root != item:
            self.parent[item] = self.find(root)
        return self.parent[item]

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def hash_to_int(h: imagehash.ImageHash) -> int:
    return int(str(h), 16)


def hamming_to_similarity(dist: int) -> float:
    return round(max(0.0, min(100.0, (1.0 - dist / float(HASH_BITS)) * 100.0)), 2)


def is_cloudinary_configured() -> bool:
    return bool(
        os.environ.get("CLOUDINARY_CLOUD_NAME")
        and os.environ.get("CLOUDINARY_API_KEY")
        and os.environ.get("CLOUDINARY_API_SECRET")
    )


def _configure_cloudinary() -> None:
    cloudinary.config(
        cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME"),
        api_key=os.environ.get("CLOUDINARY_API_KEY"),
        api_secret=os.environ.get("CLOUDINARY_API_SECRET"),
        secure=True,
    )


def delete_from_cloudinary(session_id: str, rec: ImageRecord) -> None:
    if not is_cloudinary_configured():
        return
    if not rec.cloud_url and not rec.cloud_public_id:
        return
    try:
        _configure_cloudinary()
        public_id = rec.cloud_public_id or f"simimg_studio/{session_id}/{rec.image_id}"
        cloudinary.uploader.destroy(public_id, invalidate=True, resource_type="image")
        rec.cloud_url = None
        rec.cloud_public_id = None
    except Exception:
        pass


def sync_clean_images_to_cloudinary(session: AnalysisSession) -> None:
    if not is_cloudinary_configured() or not session.records:
        return
    try:
        _configure_cloudinary()
        report = session.last_report or analyze_session(
            session, session.threshold, session.detect_rotations, session.enable_orb
        )
        keep_ids: set[str] = {img["image_id"] for img in report.get("unique_images", [])}
        for key in ("exact_groups", "near_duplicate_groups", "similar_groups"):
            for grp in report.get(key, []):
                if grp.get("recommended_keep_id"):
                    keep_ids.add(grp["recommended_keep_id"])

        for rec in session.records:
            if rec.image_id not in keep_ids or not rec.file_path.is_file():
                continue
            if rec.cloud_url:
                continue
            folder_path = f"simimg_studio/{session.session_id}"
            res = cloudinary.uploader.upload(
                str(rec.file_path),
                folder=folder_path,
                public_id=rec.image_id,
                overwrite=True,
                resource_type="image",
            )
            secure_url = res.get("secure_url")
            if secure_url:
                rec.cloud_url = str(secure_url)
                rec.cloud_public_id = str(res.get("public_id") or f"{folder_path}/{rec.image_id}")

        analyze_session(session, session.threshold, session.detect_rotations, session.enable_orb)
    except Exception:
        pass


def compute_sharpness_score(rgb_img: Image.Image) -> float:
    w, h = rgb_img.size
    scale = min(1.0, 640 / float(max(w, h)))
    resized = rgb_img.resize((max(1, int(w * scale)), max(1, int(h * scale)))) if scale < 1.0 else rgb_img
    gray = cv2.cvtColor(np.asarray(resized), cv2.COLOR_RGB2GRAY)
    return round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 1)


def extract_exif_summary(img: Image.Image) -> dict[str, str]:
    info: dict[str, str] = {}
    try:
        raw_exif = img.getexif()
        if raw_exif:
            wanted = {"Make": "camera_make", "Model": "camera_model", "DateTime": "date_taken", "Software": "software"}
            for tag_id, value in raw_exif.items():
                tag_name = ExifTags.TAGS.get(tag_id, "")
                if tag_name in wanted and value:
                    info[wanted[tag_name]] = str(value).strip()[:60]
    except Exception:
        pass
    return info


def extract_orb_descriptors(rgb_img: Image.Image) -> np.ndarray | None:
    w, h = rgb_img.size
    scale = min(1.0, ORB_MAX_DIM / float(max(w, h)))
    resized = rgb_img.resize((max(1, int(w * scale)), max(1, int(h * scale)))) if scale < 1.0 else rgb_img
    gray = cv2.cvtColor(np.asarray(resized), cv2.COLOR_RGB2GRAY)
    orb = cv2.ORB_create(nfeatures=500)
    _kp, desc = orb.detectAndCompute(gray, None)
    return desc


def compute_orb_similarity(desc_a: np.ndarray | None, desc_b: np.ndarray | None) -> float:
    if desc_a is None or desc_b is None or len(desc_a) < 2 or len(desc_b) < 2:
        return 0.0
    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    matches = matcher.knnMatch(desc_a, desc_b, k=2)
    good = 0
    for pair in matches:
        if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance:
            good += 1
    denom = max(1, min(len(desc_a), len(desc_b)))
    return round(min(100.0, (good / float(denom)) * 200.0), 2)


def validate_file_metadata(filename: str | None, content_type: str | None) -> tuple[bool, str]:
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return False, f"Unsupported extension '{ext or 'none'}'. Allowed: JPG, JPEG, PNG, WEBP."
    if content_type and content_type.lower() not in ALLOWED_MIME_TYPES:
        return False, f"Unsupported MIME type '{content_type}'."
    return True, ""


def process_uploaded_file(
    session_dir: Path,
    filename: str,
    content_type: str | None,
    raw_bytes: bytes,
) -> tuple[ImageRecord | None, RejectedFile | None]:
    ok, reason = validate_file_metadata(filename, content_type)
    if not ok:
        return None, RejectedFile(filename=filename, reason=reason)
    if not raw_bytes:
        return None, RejectedFile(filename=filename, reason="Empty file (0 bytes).")

    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    try:
        with Image.open(io.BytesIO(raw_bytes)) as probe:
            fmt = (probe.format or "").upper()
            if fmt not in {"JPEG", "PNG", "WEBP"}:
                return None, RejectedFile(filename=filename, reason=f"Unsupported format '{fmt}'.")
            probe.verify()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
        return None, RejectedFile(filename=filename, reason=f"Corrupted image: {exc}")

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            exif_info = extract_exif_summary(img)
            color_mode = img.mode or "RGB"
            img_format = (img.format or Path(filename).suffix.lstrip(".")).upper()
            normalized = ImageOps.exif_transpose(img)
            width, height = normalized.size
            if width <= 0 or height <= 0:
                return None, RejectedFile(filename=filename, reason="Invalid dimensions.")
            rgb = normalized.convert("RGB")
            sharpness = compute_sharpness_score(rgb)
            phash_0 = imagehash.phash(rgb, hash_size=HASH_SIZE)
            dhash_0 = imagehash.dhash(rgb, hash_size=HASH_SIZE)
            phash_rotations: dict[int, int] = {0: hash_to_int(phash_0)}
            for angle in (90, 180, 270):
                rotated = rgb.rotate(angle, expand=True)
                phash_rotations[angle] = hash_to_int(imagehash.phash(rotated, hash_size=HASH_SIZE))
            orb_desc = extract_orb_descriptors(rgb)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        return None, RejectedFile(filename=filename, reason=f"Decode failure: {exc}")

    image_id = str(uuid.uuid4())
    ext = Path(filename).suffix.lower()
    stored_name = f"{image_id}{ext}"
    file_path = session_dir / stored_name
    file_path.write_bytes(raw_bytes)

    return (
        ImageRecord(
            image_id=image_id,
            filename=filename,
            stored_name=stored_name,
            file_path=file_path,
            size_bytes=len(raw_bytes),
            width=width,
            height=height,
            format=img_format,
            color_mode=color_mode,
            sharpness_score=sharpness,
            exif=exif_info,
            sha256=sha256_hex,
            phash_str=str(phash_0),
            dhash_str=str(dhash_0),
            phash_rotations=phash_rotations,
            dhash_int=hash_to_int(dhash_0),
            orb_descriptors=orb_desc,
        ),
        None,
    )


def _recommended_keep_id(members: list[ImageRecord]) -> str:
    return max(members, key=lambda r: (r.pixel_area, r.sharpness_score, r.size_bytes, r.filename)).image_id


def best_phash_match(a: ImageRecord, b: ImageRecord, detect_rotations: bool) -> tuple[float, int, int]:
    base_a = a.phash_rotations[0]
    angles = ROTATION_ANGLES if detect_rotations else (0,)
    best_dist = HASH_BITS
    best_angle = 0
    for angle in angles:
        d = (base_a ^ b.phash_rotations[angle]).bit_count()
        if d < best_dist:
            best_dist = d
            best_angle = angle
    return hamming_to_similarity(best_dist), best_dist, best_angle


def analyze_session(
    session: AnalysisSession,
    threshold: float,
    detect_rotations: bool = True,
    enable_orb: bool = False,
) -> dict[str, Any]:
    session.threshold = threshold
    session.detect_rotations = detect_rotations
    session.enable_orb = enable_orb
    records = session.records
    session_id = session.session_id

    by_sha: dict[str, list[ImageRecord]] = {}
    for rec in records:
        by_sha.setdefault(rec.sha256, []).append(rec)

    exact_groups: list[dict[str, Any]] = []
    exact_ids: set[str] = set()
    representatives: list[ImageRecord] = []

    for idx, (digest, members) in enumerate(by_sha.items(), start=1):
        representatives.append(members[0])
        if len(members) > 1:
            exact_ids.update(m.image_id for m in members)
            exact_groups.append(
                {
                    "group_id": f"exact-{idx}",
                    "label": f"Duplicate Group {idx}",
                    "type": "exact_duplicate",
                    "similarity": 100.0,
                    "sha256": digest,
                    "recommended_keep_id": _recommended_keep_id(members),
                    "images": [m.to_public_dict(session_id) for m in members],
                }
            )

    max_hamming = int(math.floor((1.0 - threshold / 100.0) * HASH_BITS + 1e-9))
    bktree = BKTree()
    angles_to_index = ROTATION_ANGLES if detect_rotations else (0,)

    for rep in representatives:
        for angle in angles_to_index:
            bktree.add(rep.phash_rotations[angle], (rep.image_id, angle))

    uf = UnionFind([r.image_id for r in representatives])
    matched_pairs: dict[tuple[str, str], dict[str, Any]] = {}

    for rep in representatives:
        hits = bktree.query(rep.phash_rotations[0], max_hamming)
        for dist, (other_id, angle) in hits:
            if other_id == rep.image_id:
                continue
            pair_key = (min(rep.image_id, other_id), max(rep.image_id, other_id))
            sim = hamming_to_similarity(dist)
            if sim < threshold:
                continue
            existing = matched_pairs.get(pair_key)
            if existing is None or sim > existing["similarity"]:
                matched_pairs[pair_key] = {
                    "image_a_id": pair_key[0],
                    "image_b_id": pair_key[1],
                    "similarity": sim,
                    "hamming_distance": dist,
                    "matched_rotation": angle,
                    "method": "pHash",
                }
            uf.union(rep.image_id, other_id)

    if enable_orb and len(representatives) <= 100:
        for i in range(len(representatives)):
            a = representatives[i]
            for j in range(i + 1, len(representatives)):
                b = representatives[j]
                pair_key = (min(a.image_id, b.image_id), max(a.image_id, b.image_id))
                if pair_key in matched_pairs:
                    continue
                orb_sim = compute_orb_similarity(a.orb_descriptors, b.orb_descriptors)
                if orb_sim >= threshold:
                    matched_pairs[pair_key] = {
                        "image_a_id": pair_key[0],
                        "image_b_id": pair_key[1],
                        "similarity": orb_sim,
                        "hamming_distance": None,
                        "matched_rotation": 0,
                        "method": "ORB",
                    }
                    uf.union(a.image_id, b.image_id)

    clusters: dict[str, list[ImageRecord]] = {}
    for rep in representatives:
        clusters.setdefault(uf.find(rep.image_id), []).append(rep)

    near_duplicate_groups: list[dict[str, Any]] = []
    similar_groups: list[dict[str, Any]] = []
    near_dup_ids: set[str] = set()
    similar_ids: set[str] = set()
    near_dup_cutoff = max(threshold, 95.0)

    grp_idx = 1
    for cluster_reps in clusters.values():
        if len(cluster_reps) <= 1:
            continue

        expanded: list[ImageRecord] = []
        seen: set[str] = set()
        for rep in cluster_reps:
            for member in by_sha[rep.sha256]:
                if member.image_id not in seen:
                    seen.add(member.image_id)
                    expanded.append(member)

        rep_id_set = {r.image_id for r in cluster_reps}
        cluster_sims = [
            m["similarity"]
            for (id_a, id_b), m in matched_pairs.items()
            if id_a in rep_id_set and id_b in rep_id_set
        ]
        max_sim = max(cluster_sims) if cluster_sims else threshold
        avg_sim = round(sum(cluster_sims) / len(cluster_sims), 2) if cluster_sims else threshold
        methods = sorted(
            {
                m["method"]
                for (id_a, id_b), m in matched_pairs.items()
                if id_a in rep_id_set and id_b in rep_id_set
            }
        )

        is_near = max_sim >= near_dup_cutoff
        group_id = f"{'near' if is_near else 'similar'}-{grp_idx}"
        payload = {
            "group_id": group_id,
            "label": f"{'Near-Duplicate' if is_near else 'Similar'} Group {grp_idx}",
            "type": "near_duplicate" if is_near else "similar",
            "similarity": max_sim,
            "average_similarity": avg_sim,
            "methods": methods,
            "recommended_keep_id": _recommended_keep_id(expanded),
            "images": [m.to_public_dict(session_id) for m in expanded],
        }
        grp_idx += 1

        if is_near:
            near_duplicate_groups.append(payload)
            for m in expanded:
                if m.image_id not in exact_ids:
                    near_dup_ids.add(m.image_id)
        else:
            similar_groups.append(payload)
            for m in expanded:
                if m.image_id not in exact_ids and m.image_id not in near_dup_ids:
                    similar_ids.add(m.image_id)

    grouped_ids = exact_ids | near_dup_ids | similar_ids
    unique_images = [r.to_public_dict(session_id) for r in records if r.image_id not in grouped_ids]

    summary = {
        "total_images": len(records),
        "exact_duplicates": len(exact_ids),
        "near_duplicates": len(near_dup_ids),
        "similar_images": len(similar_ids),
        "unique_images": len(unique_images),
        "rejected_files": len(session.rejected),
        "threshold": threshold,
        "detect_rotations": detect_rotations,
        "enable_orb": enable_orb,
        "cloudinary_enabled": is_cloudinary_configured(),
    }

    report = {
        "session_id": session_id,
        "summary": summary,
        "exact_groups": exact_groups,
        "near_duplicate_groups": near_duplicate_groups,
        "similar_groups": similar_groups,
        "unique_images": unique_images,
        "all_images": [r.to_public_dict(session_id) for r in records],
        "rejected_files": [{"filename": rf.filename, "reason": rf.reason} for rf in session.rejected],
    }
    session.last_report = report
    return report


def compare_pair(a: ImageRecord, b: ImageRecord, threshold: float, detect_rotations: bool) -> dict[str, Any]:
    exact = a.sha256 == b.sha256
    if exact:
        p_sim, p_dist, rot = 100.0, 0, 0
        d_sim = 100.0
        orb_sim = 100.0
    else:
        p_sim, p_dist, rot = best_phash_match(a, b, detect_rotations)
        d_sim = hamming_to_similarity((a.dhash_int ^ b.dhash_int).bit_count())
        orb_sim = compute_orb_similarity(a.orb_descriptors, b.orb_descriptors)

    keep = max([a, b], key=lambda r: (r.pixel_area, r.sharpness_score, r.size_bytes, r.filename))
    return {
        "is_exact_duplicate": exact,
        "phash_similarity": p_sim,
        "phash_hamming_distance": p_dist,
        "matched_rotation": rot,
        "dhash_similarity": d_sim,
        "orb_similarity": orb_sim,
        "meets_threshold": exact or p_sim >= threshold or orb_sim >= threshold,
        "recommended_keep_id": keep.image_id,
        "recommended_keep_filename": keep.filename,
    }


def generate_diff_heatmap_png(a: ImageRecord, b: ImageRecord) -> bytes:
    with Image.open(a.file_path) as im_a, Image.open(b.file_path) as im_b:
        rgb_a = ImageOps.exif_transpose(im_a).convert("RGB")
        rgb_b = ImageOps.exif_transpose(im_b).convert("RGB")
        target_w = min(800, max(rgb_a.width, rgb_b.width))
        ratio = target_w / float(max(1, rgb_a.width))
        target_h = max(1, int(rgb_a.height * ratio))
        arr_a = np.asarray(rgb_a.resize((target_w, target_h)))
        arr_b = np.asarray(rgb_b.resize((target_w, target_h)))

    diff = cv2.absdiff(arr_a, arr_b)
    gray_diff = cv2.cvtColor(diff, cv2.COLOR_RGB2GRAY)
    boosted = np.clip(gray_diff.astype(np.float32) * 3.0, 0, 255).astype(np.uint8)
    heat_bgr = cv2.applyColorMap(boosted, cv2.COLORMAP_INFERNO)
    heat_rgb = cv2.cvtColor(heat_bgr, cv2.COLOR_BGR2RGB)
    blended = cv2.addWeighted(arr_a, 0.35, heat_rgb, 0.65, 0)

    out = io.BytesIO()
    Image.fromarray(blended).save(out, format="PNG")
    return out.getvalue()


def generate_clean_zip(session: AnalysisSession) -> bytes:
    report = session.last_report or analyze_session(
        session, session.threshold, session.detect_rotations, session.enable_orb
    )
    keep_ids: set[str] = {img["image_id"] for img in report.get("unique_images", [])}
    for key in ("exact_groups", "near_duplicate_groups", "similar_groups"):
        for grp in report.get(key, []):
            if grp.get("recommended_keep_id"):
                keep_ids.add(grp["recommended_keep_id"])

    by_id = {r.image_id: r for r in session.records}
    buf = io.BytesIO()
    used_names: dict[str, int] = {}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for img_id in keep_ids:
            rec = by_id.get(img_id)
            if not rec or not rec.file_path.is_file():
                continue
            name = rec.filename
            if name in used_names:
                used_names[name] += 1
                stem, suffix = Path(name).stem, Path(name).suffix
                arcname = f"{stem}_{used_names[name]}{suffix}"
            else:
                used_names[name] = 0
                arcname = name
            zf.write(rec.file_path, arcname=arcname)
    return buf.getvalue()


def generate_contact_sheet_png(session: AnalysisSession, group_id: str) -> bytes:
    report = session.last_report or analyze_session(
        session, session.threshold, session.detect_rotations, session.enable_orb
    )
    all_groups = (
        report.get("exact_groups", [])
        + report.get("near_duplicate_groups", [])
        + report.get("similar_groups", [])
    )
    group = next((g for g in all_groups if g["group_id"] == group_id), None)
    if group is None:
        raise ValueError(f"Group '{group_id}' not found.")

    rec_by_id = {r.image_id: r for r in session.records}
    images = [rec_by_id[i["image_id"]] for i in group["images"] if i["image_id"] in rec_by_id]
    keep_id = group.get("recommended_keep_id")

    cols = min(3, max(1, len(images)))
    rows = math.ceil(len(images) / cols)
    cell_w, cell_h = 260, 290
    pad = 16
    header_h = 48

    sheet_w = cols * cell_w + (cols + 1) * pad
    sheet_h = header_h + rows * cell_h + (rows + 1) * pad
    canvas = Image.new("RGB", (sheet_w, sheet_h), (248, 250, 252))
    draw = ImageDraw.Draw(canvas)
    draw.text(
        (pad, 14),
        f"{group['label']}  |  Similarity: {group['similarity']}%  |  Images: {len(images)}",
        fill=(15, 23, 42),
    )

    for idx, rec in enumerate(images):
        r, c = divmod(idx, cols)
        x = pad + c * (cell_w + pad)
        y = header_h + pad + r * (cell_h + pad)
        draw.rectangle([x, y, x + cell_w, y + cell_h], fill=(255, 255, 255), outline=(203, 213, 225))
        with Image.open(rec.file_path) as im:
            thumb = ImageOps.fit(ImageOps.exif_transpose(im).convert("RGB"), (cell_w - 16, 200))
            canvas.paste(thumb, (x + 8, y + 8))
        label = rec.filename[:28] + ("..." if len(rec.filename) > 28 else "")
        draw.text((x + 10, y + 216), label, fill=(15, 23, 42))
        draw.text((x + 10, y + 236), f"{rec.width}x{rec.height} | Sharp: {rec.sharpness_score}", fill=(100, 116, 139))
        if rec.image_id == keep_id:
            draw.rectangle([x + 10, y + 258, x + 130, y + 280], fill=(220, 252, 231))
            draw.text((x + 16, y + 263), "RECOMMENDED KEEP", fill=(22, 101, 52))

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


def export_csv(report: dict[str, Any]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "category",
            "group_id",
            "similarity_pct",
            "filename",
            "resolution",
            "size_bytes",
            "sharpness",
            "format",
            "sha256",
            "phash",
            "cloud_url",
            "recommended_keep",
        ]
    )
    for key, label in [
        ("exact_groups", "exact_duplicate"),
        ("near_duplicate_groups", "near_duplicate"),
        ("similar_groups", "similar"),
    ]:
        for grp in report.get(key, []):
            keep_id = grp.get("recommended_keep_id")
            for img in grp.get("images", []):
                writer.writerow(
                    [
                        label,
                        grp["group_id"],
                        grp["similarity"],
                        img["filename"],
                        img["resolution"],
                        img["size_bytes"],
                        img["sharpness_score"],
                        img["format"],
                        img["sha256"],
                        img["phash"],
                        img.get("cloud_url") or "",
                        "yes" if img["image_id"] == keep_id else "no",
                    ]
                )
    for img in report.get("unique_images", []):
        writer.writerow(
            [
                "unique",
                "",
                "",
                img["filename"],
                img["resolution"],
                img["size_bytes"],
                img["sharpness_score"],
                img["format"],
                img["sha256"],
                img["phash"],
                img.get("cloud_url") or "",
                "yes",
            ]
        )
    return buf.getvalue()


def export_json(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2)


def make_session_dir() -> Path:
    base = Path(os.environ.get("IMAGE_SIMILARITY_TMP_DIR", tempfile.gettempdir()))
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="img_sim_", dir=str(base)))
def list_cloudinary_history(prefix: str = "simimg_studio", max_results: int = 100) -> dict:
    if not is_cloudinary_enabled():
        return {"cloudinary_enabled": False, "sessions": [], "total_images": 0}

    import cloudinary.api

    try:
        res = cloudinary.api.resources(
            type="upload",
            prefix=prefix,
            max_results=max_results,
        )
    except Exception as exc:
        return {
            "cloudinary_enabled": True,
            "error": str(exc),
            "sessions": [],
            "total_images": 0,
        }

    grouped: dict[str, list[dict]] = {}
    for item in res.get("resources", []):
        public_id = item.get("public_id", "")
        parts = public_id.split("/")
        session_id = parts[1] if len(parts) >= 3 else "misc"
        filename = parts[-1] if parts else public_id

        grouped.setdefault(session_id, []).append({
            "public_id": public_id,
            "filename": filename,
            "cloud_url": item.get("secure_url"),
            "format": item.get("format"),
            "width": item.get("width"),
            "height": item.get("height"),
            "bytes": item.get("bytes"),
            "created_at": item.get("created_at"),
        })

    sessions = [
        {
            "session_id": sid,
            "image_count": len(imgs),
            "images": imgs,
        }
        for sid, imgs in grouped.items()
    ]

    return {
        "cloudinary_enabled": True,
        "sessions": sessions,
        "total_images": len(res.get("resources", [])),
    }
