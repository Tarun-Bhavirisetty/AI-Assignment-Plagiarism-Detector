import os



import re



import uuid



import mimetypes



from datetime import datetime, timedelta, timezone



from typing import List, Optional



import hashlib



import logging
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, status, Query
from collections import OrderedDict
import threading
from fastapi.responses import FileResponse, JSONResponse, Response

logger = logging.getLogger(__name__)



from sqlalchemy.orm import Session



from sqlalchemy import func



from pydantic import BaseModel



from jose import JWTError, jwt







from database import get_db



import models
import notification_service



from metadata import extract_metadata



from duplicate_detector import get_exact_hash, get_image_phash, calculate_phash_similarity



from ai_engine import generate_text_embedding, search_similar, add_to_chroma



from text_extractor import extract_and_clean



from comparison import compare_texts



from email_service import (



    generate_verification_token, hash_token, send_verification_email,



    get_smtp_config, validate_smtp_config, verify_smtp_connection



)







router = APIRouter()







# JWT configuration



SECRET_KEY = os.getenv("SECRET_KEY", "secret")



ALGORITHM = os.getenv("ALGORITHM", "HS256")



ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))







# Ensure uploads directory exists (resolved relative to backend directory)
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BACKEND_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

# Authoritative similarity thresholds (single source of truth across all modules)
EXACT_MATCH_THRESHOLD = 99.9
HIGH_SIMILARITY_THRESHOLD = 80.0
MODERATE_SIMILARITY_THRESHOLD = 30.0
IST_ZONE = ZoneInfo("Asia/Kolkata")


def resolve_upload_file_path(file_path: Optional[str]) -> Optional[str]:
    """Resolve stored upload path whether absolute or relative to backend/."""
    if not file_path:
        return None
    if os.path.isabs(file_path) and os.path.exists(file_path):
        return file_path
    rel_candidate = os.path.join(BACKEND_DIR, file_path)
    if os.path.exists(rel_candidate):
        return rel_candidate
    basename_candidate = os.path.join(UPLOAD_DIR, os.path.basename(file_path))
    if os.path.exists(basename_candidate):
        return basename_candidate
    return None


def to_utc_aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a datetime (aware or naive) to timezone-aware UTC."""
    if dt is None:
        return None
    if isinstance(dt, str):
        return parse_date_str(dt)
    if getattr(dt, "tzinfo", None) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_utc_iso(dt: Optional[datetime]) -> Optional[str]:
    """Serialize any datetime to explicit UTC ISO-8601 string ending in Z."""
    aware = to_utc_aware(dt)
    if aware is None:
        return None
    return aware.isoformat().replace("+00:00", "Z")


def classify_similarity(score: Optional[float], exact_hash_match: bool = False, analysis_status: str = "Completed") -> tuple[str, Optional[str]]:
    """Single source of truth for (similarity_status, duplicate_type)."""
    if analysis_status == "Analysis Failed":
        return "Analysis Failed", None
    if analysis_status == "Processing":
        return "Processing", None
    if analysis_status == "Pending Analysis":
        return "Pending Analysis", None
    if exact_hash_match:
        return "Exact Duplicate", "Exact Duplicate"
    if score is None:
        return "Clean", None
    if score >= EXACT_MATCH_THRESHOLD:
        return "Exact Duplicate", "Exact Content Match"
    if score >= HIGH_SIMILARITY_THRESHOLD:
        return "Potential Match", "Similar Duplicate"
    if score >= MODERATE_SIMILARITY_THRESHOLD:
        return "Moderate Overlap", "Moderate Overlap"
    return "Clean", None


def get_authoritative_analysis_status(upload: models.Upload) -> str:
    """Resolve reliable analysis_status even for legacy rows."""
    meta = upload.metadata_json if isinstance(upload.metadata_json, dict) else {}
    if meta.get("processing_status") == "failed":
        return "Analysis Failed"
    status_val = getattr(upload, "analysis_status", None)
    if status_val in ("Completed", "Analysis Failed", "Processing", "Pending Analysis"):
        if status_val == "Pending Analysis" and (
            upload.similarity_score is not None
            or upload.extracted_text is not None
            or upload.duplicate_type is not None
            or getattr(upload, "comparison_timestamp", None) is not None
        ):
            return "Completed"
        return status_val
    if upload.similarity_score is not None or upload.extracted_text is not None:
        return "Completed"
    return "Pending Analysis"


VALID_EVALUATION_STATUSES = {
    "Pending Evaluation",
    "Ready for Review",
    "Under Review",
    "Evaluation Completed",
    "Resubmission Requested",
    "Requires Further Review",
}


def normalize_evaluation_status(raw_status: Optional[str]) -> str:
    """Normalize display aliases to canonical stored evaluation status."""
    s = (raw_status or "").strip()
    alias_map = {
        "": "Pending Evaluation",
        "pending": "Pending Evaluation",
        "submitted": "Pending Evaluation",
        "pending evaluation": "Pending Evaluation",
        "ready for review": "Ready for Review",
        "under review": "Under Review",
        "evaluation in progress": "Under Review",
        "evaluated": "Evaluation Completed",
        "completed": "Evaluation Completed",
        "re-evaluated": "Evaluation Completed",
        "evaluation completed": "Evaluation Completed",
        "resubmission requested": "Resubmission Requested",
        "requires further review": "Requires Further Review",
    }
    return alias_map.get(s.lower(), s)


def derive_submission_statuses(upload: models.Upload, eval_record: Optional[models.Evaluation]) -> dict:
    """
    Separate the three orthogonal concepts:
    - submission_status: whether the student submitted a document
    - analysis_status: whether plagiarism analysis completed
    - evaluation_status: whether an authorized evaluator reviewed/graded it
    """
    analysis_status = get_authoritative_analysis_status(upload)
    sim_score = upload.similarity_score
    exact_match = bool(getattr(upload, "exact_hash_match", False)) or (
        analysis_status == "Completed" and sim_score is not None and sim_score >= EXACT_MATCH_THRESHOLD
    )
    sim_status, dup_type = classify_similarity(sim_score, exact_hash_match=exact_match, analysis_status=analysis_status)

    if analysis_status != "Completed":
        sim_score_out = None
    else:
        sim_score_out = round(float(sim_score), 2) if sim_score is not None else 0.0

    is_resubmission = (upload.version or 1) > 1
    if eval_record:
        eval_status = eval_record.status or "Pending Evaluation"
        if eval_status == "Evaluation Completed":
            sub_status = "Evaluated"
        elif eval_status == "Resubmission Requested" or eval_record.decision == "Needs Revision":
            sub_status = "Resubmission Requested"
        elif is_resubmission:
            sub_status = "Resubmitted Late" if upload.is_late else "Resubmitted"
        else:
            sub_status = "Submitted Late" if upload.is_late else "Submitted"
    else:
        eval_status = "Pending Evaluation"
        if is_resubmission:
            sub_status = "Resubmitted Late" if upload.is_late else "Resubmitted"
        else:
            sub_status = "Submitted Late" if upload.is_late else "Submitted"

    return {
        "submission_status": sub_status,
        "analysis_status": analysis_status,
        "evaluation_status": eval_status,
        "similarity_status": sim_status,
        "duplicate_type": dup_type,
        "similarity_score": sim_score_out,
        "exact_hash_match": exact_match,
    }


def is_eligible_predecessor(cand: Optional[models.Upload], upload: models.Upload) -> bool:
    """Strict directional predecessor check: never self, never same user, never deleted, never future, never failed."""
    if not cand:
        return False
    if cand.id >= upload.id:
        return False
    if cand.user_id == upload.user_id:
        return False
    if getattr(cand, "is_deleted", False):
        return False
    if get_authoritative_analysis_status(cand) == "Analysis Failed":
        return False
    return True


def resolve_authoritative_reference(upload: models.Upload, db: Session, embedding: Optional[list] = None) -> tuple[Optional[models.Upload], bool, float]:
    """
    Single authoritative reference lookup used by upload, compare, highlight PDF, analytics, and reconciliation.
    Returns (matched_upload, is_exact_hash_match, candidate_hint_score).
    """
    # 1. Exact SHA-256 hash match against earliest eligible predecessor across ALL users/sections
    if upload.hash:
        exact_matches = (
            db.query(models.Upload)
            .filter(
                models.Upload.hash == upload.hash,
                models.Upload.id < upload.id,
                models.Upload.user_id != upload.user_id,
                models.Upload.is_deleted == False,
            )
            .order_by(models.Upload.id.asc())
            .all()
        )
        for cand in exact_matches:
            if is_eligible_predecessor(cand, upload):
                return cand, True, 100.0

    # 2. Explicit stored reference_upload_id / metadata_json.matched_upload_id
    cand_id = getattr(upload, "reference_upload_id", None)
    if not cand_id and isinstance(upload.metadata_json, dict):
        cand_id = upload.metadata_json.get("reference_upload_id") or upload.metadata_json.get("matched_upload_id")
    if cand_id:
        try:
            ref_cand = db.query(models.Upload).filter(models.Upload.id == int(cand_id)).first()
            if is_eligible_predecessor(ref_cand, upload):
                return ref_cand, False, float(upload.similarity_score or 0.0)
        except (ValueError, TypeError):
            pass

    # 3. Image perceptual hash check
    if upload.file_type and "image" in upload.file_type.lower():
        phash = (upload.metadata_json or {}).get("phash") if isinstance(upload.metadata_json, dict) else None
        if phash:
            best_img = None
            best_sim = 0.0
            candidates = (
                db.query(models.Upload)
                .filter(
                    models.Upload.file_type.like("%image%"),
                    models.Upload.id < upload.id,
                    models.Upload.user_id != upload.user_id,
                    models.Upload.is_deleted == False,
                )
                .order_by(models.Upload.id.asc())
                .all()
            )
            for img in candidates:
                if not is_eligible_predecessor(img, upload):
                    continue
                img_phash = (img.metadata_json or {}).get("phash") if isinstance(img.metadata_json, dict) else None
                if img_phash:
                    sim = calculate_phash_similarity(phash, img_phash)
                    if sim > best_sim:
                        best_sim = sim
                        best_img = img
            if best_img and best_sim >= MODERATE_SIMILARITY_THRESHOLD:
                return best_img, False, best_sim

    # 4. ChromaDB semantic candidate lookup among eligible predecessors
    text_for_embed = upload.cleaned_text or upload.extracted_text or ""
    if embedding is None and text_for_embed.strip():
        try:
            embedding = generate_text_embedding(text_for_embed[:2000])
        except Exception:
            embedding = None

    if embedding is not None:
        search_result = search_similar(embedding, threshold=0.50, n_results=10)
        matched_candidates = search_result.get("all_candidates", [])
        matched_metadatas = search_result.get("all_metadatas", [])
        matched_distances = search_result.get("all_distances", [])
        for idx, cid in enumerate(matched_candidates):
            cmeta = matched_metadatas[idx] if idx < len(matched_metadatas) and isinstance(matched_metadatas[idx], dict) else {}
            db_cand = None
            if cmeta.get("upload_id"):
                try:
                    db_cand = db.query(models.Upload).filter(models.Upload.id == int(cmeta["upload_id"])).first()
                except (ValueError, TypeError):
                    db_cand = None
            if not db_cand and cid:
                db_cand = db.query(models.Upload).filter(models.Upload.file_path.like(f"%{cid}%")).first()
            if not db_cand and cid:
                db_cand = db.query(models.Upload).filter(models.Upload.file_name == cid).first()
            if not is_eligible_predecessor(db_cand, upload):
                continue
            if db_cand.extracted_text or resolve_upload_file_path(db_cand.file_path):
                dist = matched_distances[idx] if idx < len(matched_distances) else 2.0
                hint = max(0.0, min(100.0, 100.0 - (dist * 50.0)))
                return db_cand, False, round(hint, 2)

    return None, False, 0.0


def run_upload_analysis(upload: models.Upload, db: Session, embedding: Optional[list] = None) -> dict:
    """
    Execute authoritative plagiarism comparison for an already-persisted Upload record.
    Updates upload snapshot columns, metadata_json, SubmissionEvidence, and SimilarityMatch atomically.
    """
    now_utc = datetime.now(timezone.utc)
    upload_pages = upload.metadata_json.get("pages_text", []) if isinstance(upload.metadata_json, dict) else []
    metadata = dict(upload.metadata_json) if isinstance(upload.metadata_json, dict) else {}

    matched_upload, is_hash_exact, hint_score = resolve_authoritative_reference(upload, db, embedding=embedding)

    db.query(models.SubmissionEvidence).filter(models.SubmissionEvidence.upload_id == upload.id).delete(synchronize_session=False)
    db.query(models.SimilarityMatch).filter(models.SimilarityMatch.source_upload_id == upload.id).delete(synchronize_session=False)

    if not matched_upload:
        upload.reference_upload_id = None
        upload.matched_student = None
        upload.exact_hash_match = False
        upload.similarity_score = 0.0
        upload.normalized_similarity = 0.0
        upload.lexical_similarity = 0.0
        upload.semantic_similarity = -1.0
        upload.sentence_similarity = 0.0
        upload.paragraph_similarity = 0.0
        upload.page_similarity = 0.0
        upload.detection_method = "clean_verified"
        upload.duplicate_type = None
        upload.similarity_status = "Clean"
        upload.analysis_status = "Completed"
        upload.evidence_count = 0
        upload.comparison_timestamp = now_utc
        for k in ("matched_upload_id", "reference_upload_id", "reference_upload_timestamp", "analysis_error"):
            metadata.pop(k, None)
        metadata["processing_status"] = "completed"
        metadata["direction"] = "ORIGINAL_SUBMISSION"
        upload.metadata_json = metadata
        db.commit()
        db.refresh(upload)
        return {"analysis_status": "Completed", "similarity_status": "Clean", "overall_similarity": 0.0}

    # Image perceptual hash path
    if upload.file_type and "image" in upload.file_type.lower() and not is_hash_exact:
        sim_score = round(float(hint_score), 2)
        sim_status, dup_type = classify_similarity(sim_score, exact_hash_match=False, analysis_status="Completed")
        upload.reference_upload_id = matched_upload.id
        upload.matched_student = matched_upload.owner.name if matched_upload.owner else "Unknown"
        upload.exact_hash_match = False
        upload.similarity_score = sim_score
        upload.normalized_similarity = sim_score
        upload.lexical_similarity = 0.0
        upload.semantic_similarity = -1.0
        upload.sentence_similarity = 0.0
        upload.paragraph_similarity = 0.0
        upload.page_similarity = 0.0
        upload.detection_method = "image_phash"
        upload.duplicate_type = dup_type
        upload.similarity_status = sim_status
        upload.analysis_status = "Completed"
        upload.evidence_count = 0
        upload.comparison_timestamp = now_utc
        metadata["matched_upload_id"] = matched_upload.id
        metadata["reference_upload_id"] = matched_upload.id
        metadata["reference_upload_timestamp"] = to_utc_iso(matched_upload.upload_time)
        metadata["direction"] = f"NEW_SUBMISSION -> REFERENCE_{matched_upload.id}"
        metadata["processing_status"] = "completed"
        metadata.pop("analysis_error", None)
        upload.metadata_json = metadata
        db.add(models.SimilarityMatch(
            source_upload_id=upload.id,
            target_upload_id=matched_upload.id,
            match_type="image",
            similarity_score=sim_score,
        ))
        db.commit()
        db.refresh(upload)
        return {"analysis_status": "Completed", "similarity_status": sim_status, "overall_similarity": sim_score}

    matched_text = matched_upload.extracted_text or ""
    matched_pages = matched_upload.metadata_json.get("pages_text", []) if isinstance(matched_upload.metadata_json, dict) else []
    comp = compare_texts(
        upload.extracted_text or "",
        matched_text,
        upload_pages=upload_pages,
        matched_pages=matched_pages,
        is_file_exact=is_hash_exact,
    )
    overall_sim = 100.0 if is_hash_exact else round(float(comp.get("overall_similarity", 0.0)), 2)
    breakdown = comp.get("breakdown", {}) or {}
    heatmap = comp.get("page_heatmap", []) or []
    page_avg = round(sum(p.get("similarity", 0.0) for p in heatmap) / len(heatmap), 2) if heatmap else 0.0
    evidence_records = comp.get("evidence_records", []) or []
    sim_status, dup_type = classify_similarity(overall_sim, exact_hash_match=is_hash_exact, analysis_status="Completed")

    if sim_status == "Clean" and not is_hash_exact:
        upload.reference_upload_id = None
        upload.matched_student = None
        upload.exact_hash_match = False
        upload.similarity_score = overall_sim
        upload.normalized_similarity = round(float(breakdown.get("Normalized Content", 0.0)), 2)
        upload.lexical_similarity = round(float(breakdown.get("Lexical Similarity", 0.0)), 2)
        sem_val = breakdown.get("Semantic Similarity", -1.0)
        upload.semantic_similarity = round(float(sem_val), 2) if sem_val is not None else -1.0
        upload.sentence_similarity = round(float(breakdown.get("Sentence Similarity", 0.0)), 2)
        upload.paragraph_similarity = round(float(breakdown.get("Paragraph Similarity", 0.0)), 2)
        upload.page_similarity = page_avg
        upload.detection_method = comp.get("detection_method", "clean_verified")
        upload.duplicate_type = None
        upload.similarity_status = "Clean"
        upload.analysis_status = "Completed"
        upload.evidence_count = 0
        upload.comparison_timestamp = now_utc
        for k in ("matched_upload_id", "reference_upload_id", "reference_upload_timestamp", "analysis_error"):
            metadata.pop(k, None)
        metadata["direction"] = "ORIGINAL_SUBMISSION"
        metadata["processing_status"] = "completed"
        upload.metadata_json = metadata
        db.commit()
        db.refresh(upload)
        return {"analysis_status": "Completed", "similarity_status": "Clean", "overall_similarity": overall_sim}

    upload.reference_upload_id = matched_upload.id
    upload.matched_student = matched_upload.owner.name if matched_upload.owner else "Unknown"
    upload.exact_hash_match = is_hash_exact
    upload.similarity_score = overall_sim
    upload.normalized_similarity = round(float(breakdown.get("Normalized Content", 0.0)), 2)
    upload.lexical_similarity = round(float(breakdown.get("Lexical Similarity", 0.0)), 2)
    sem_val = breakdown.get("Semantic Similarity", -1.0)
    upload.semantic_similarity = round(float(sem_val), 2) if sem_val is not None else -1.0
    upload.sentence_similarity = round(float(breakdown.get("Sentence Similarity", 0.0)), 2)
    upload.paragraph_similarity = round(float(breakdown.get("Paragraph Similarity", 0.0)), 2)
    upload.page_similarity = page_avg
    upload.detection_method = "exact_hash" if is_hash_exact else comp.get("detection_method", "hybrid_st_tfidf")
    upload.duplicate_type = dup_type
    upload.similarity_status = sim_status
    upload.analysis_status = "Completed"
    upload.evidence_count = len(evidence_records)
    upload.comparison_timestamp = now_utc

    metadata["matched_upload_id"] = matched_upload.id
    metadata["reference_upload_id"] = matched_upload.id
    metadata["reference_upload_timestamp"] = to_utc_iso(matched_upload.upload_time)
    metadata["direction"] = f"NEW_SUBMISSION -> REFERENCE_{matched_upload.id}"
    metadata["processing_status"] = "completed"
    metadata.pop("analysis_error", None)
    upload.metadata_json = metadata

    for ev in evidence_records:
        db.add(models.SubmissionEvidence(
            upload_id=upload.id,
            reference_upload_id=matched_upload.id,
            matched_sentence=ev.get("matched_sentence"),
            reference_sentence=ev.get("reference_sentence"),
            uploaded_page=ev.get("uploaded_page"),
            reference_page=ev.get("reference_page"),
            start_offset=ev.get("start_offset"),
            end_offset=ev.get("end_offset"),
            ref_start_offset=ev.get("ref_start_offset"),
            ref_end_offset=ev.get("ref_end_offset"),
            sentence_index=ev.get("sentence_index"),
            paragraph_index=ev.get("paragraph_index"),
            match_type=ev.get("match_type"),
            similarity_score=ev.get("score"),
            color=ev.get("color", "red"),
            location_status=ev.get("location_status", "mapped"),
        ))

    db.add(models.SimilarityMatch(
        source_upload_id=upload.id,
        target_upload_id=matched_upload.id,
        match_type="exact" if is_hash_exact else "semantic",
        similarity_score=overall_sim,
    ))

    db.commit()
    db.refresh(upload)
    return {
        "analysis_status": "Completed",
        "similarity_status": sim_status,
        "overall_similarity": overall_sim,
        "reference_upload_id": matched_upload.id,
        "evidence_count": len(evidence_records),
    }


def get_latest_submissions_for_assignment(assignment_id: int, db: Session) -> list[models.Upload]:
    """Return latest non-deleted Upload per student for an assignment (prevents double-counting resubmissions)."""
    all_subs = (
        db.query(models.Upload)
        .filter(
            models.Upload.assignment_id == assignment_id,
            models.Upload.is_deleted == False,
        )
        .order_by(models.Upload.version.desc(), models.Upload.id.desc())
        .all()
    )
    latest_by_user: dict[int, models.Upload] = {}
    for s in all_subs:
        if s.user_id not in latest_by_user:
            latest_by_user[s.user_id] = s
    return list(latest_by_user.values())


def get_latest_version_ids(uploads: list[models.Upload]) -> set[int]:
    """Identify the latest upload ID per (user_id, assignment_id) pair."""
    latest: dict[tuple, models.Upload] = {}
    for u in uploads:
        if u.assignment_id is None:
            latest[("solo", u.id)] = u
            continue
        key = (u.user_id, u.assignment_id)
        prev = latest.get(key)
        if not prev or (u.version or 1, u.id) > (prev.version or 1, prev.id):
            latest[key] = u
    return {u.id for u in latest.values()}


def get_evaluator_assigned_section_ids(evaluator_id: int, db: Session) -> list[int]:
    mappings = db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == evaluator_id).all()
    return [m.section_id for m in mappings]


def is_assignment_owner(assign: Optional[models.Assignment], user: Optional[models.User]) -> bool:
    """Strict ID-based assignment ownership check (never name/email/frontend state)."""
    if not assign or not user or assign.creator_id is None or user.id is None:
        return False
    return int(assign.creator_id) == int(user.id)


def can_evaluate_upload(upload: models.Upload, current_user: models.User, db: Session) -> tuple[bool, str]:
    """
    Strict backend evaluation authorization:
    - Admin retains authorized system-wide access.
    - For assignment-linked submissions, ONLY the assignment creator (creator_id == current_user.id)
      or an Administrator may evaluate, assign marks, request resubmission, or post feedback by default.
    - Unowned historical assignments (creator_id IS NULL) require Administrator review.
    - Legacy general uploads (assignment_id IS NULL) require evaluator assigned section (or admin).
    """
    user_role = normalize_role(current_user.role)
    if user_role == "admin":
        return True, ""
    if user_role == "student":
        return False, "Students cannot evaluate submissions."

    if upload.assignment_id is not None:
        assign = upload.assignment or db.query(models.Assignment).filter(models.Assignment.id == upload.assignment_id).first()
        if not assign:
            return False, "Associated assignment record not found."
        if assign.creator_id is None:
            return False, "Access denied: this historical assignment has no recorded owner and requires Administrator review."
        if is_assignment_owner(assign, current_user):
            return True, ""
        return False, "Access denied: only the creator/owner of this assignment or an Administrator is authorized to evaluate its submissions."

    # Legacy non-assignment general uploads
    if user_role == "evaluator":
        assigned_sections = get_evaluator_assigned_section_names(current_user.id, db)
        if upload.section_name and upload.section_name in assigned_sections:
            return True, ""
        return False, "Access denied: upload is outside your assigned sections and has no assignment ownership."
    if user_role == "hod":
        sec = db.query(models.Section).filter(models.Section.name == upload.section_name).first()
        if sec and sec.department and current_user.department and sec.department == current_user.department:
            return True, ""
        return False, "Access denied: legacy upload is outside your department."
    return False, "Access denied: only an Administrator or assigned evaluator may evaluate general uploads."


def check_assignment_manage_permission(assign: models.Assignment, current_user: models.User, db: Session) -> tuple[bool, list[int]]:
    """Return (can_manage_global, manageable_section_ids). Strictly owner/admin for evaluators and faculty."""
    user_role = normalize_role(current_user.role)
    assign_sec_ids = [s.section_id for s in assign.sections]

    if user_role == "admin":
        return True, assign_sec_ids

    if user_role == "hod":
        same_dept = (assign.department or "Computer Science") == (current_user.department or "Computer Science")
        can_global = same_dept or is_assignment_owner(assign, current_user)
        return can_global, (assign_sec_ids if can_global else [])

    if user_role in ("evaluator", "faculty"):
        if is_assignment_owner(assign, current_user):
            return True, assign_sec_ids
        return False, []

    return False, []


def compute_assignment_availability(assign: models.Assignment, student_section_name: Optional[str], now_utc: datetime, db: Session) -> dict:
    """Single source of truth for assignment availability across upload validation and dashboards."""
    is_allocated = False
    section_is_active = False
    if student_section_name:
        sec_mapping = (
            db.query(models.AssignmentSection)
            .filter(
                models.AssignmentSection.assignment_id == assign.id,
                models.AssignmentSection.section_name == student_section_name,
            )
            .first()
        )
        if sec_mapping:
            is_allocated = True
            section_is_active = True if getattr(sec_mapping, "is_active", None) is None else bool(sec_mapping.is_active)

    global_status = assign.status or "Draft"
    global_is_active = global_status in ("Active", "Published", "Scheduled")

    start_dt = to_utc_aware(assign.start_date)
    due_dt = to_utc_aware(assign.due_date)
    late_dt = to_utc_aware(assign.late_deadline)

    is_future = bool(start_dt and now_utc < start_dt)
    is_past_due = bool(due_dt and now_utc > due_dt)
    is_late_window_expired = bool(is_past_due and assign.allow_late_submissions and late_dt and now_utc > late_dt)
    is_late_allowed = bool(assign.allow_late_submissions and not is_late_window_expired)

    if not is_allocated:
        return {
            "is_allocated": False,
            "section_is_active": False,
            "global_is_active": global_is_active,
            "is_available": False,
            "is_future": is_future,
            "is_past_due": is_past_due,
            "is_late_allowed": is_late_allowed,
            "is_late_window_expired": is_late_window_expired,
            "availability_state": "not_allocated",
            "block_reason": "Assignment is not allocated to your section.",
        }
    if global_status == "Draft":
        return {
            "is_allocated": True,
            "section_is_active": section_is_active,
            "global_is_active": False,
            "is_available": False,
            "is_future": is_future,
            "is_past_due": is_past_due,
            "is_late_allowed": is_late_allowed,
            "is_late_window_expired": is_late_window_expired,
            "availability_state": "draft",
            "block_reason": "Assignment has not been published yet.",
        }
    if global_status == "Archived":
        return {
            "is_allocated": True,
            "section_is_active": section_is_active,
            "global_is_active": False,
            "is_available": False,
            "is_future": is_future,
            "is_past_due": is_past_due,
            "is_late_allowed": is_late_allowed,
            "is_late_window_expired": is_late_window_expired,
            "availability_state": "archived",
            "block_reason": "Assignment has been archived and is closed to submissions.",
        }
    if global_status in ("Closed", "Inactive", "Disabled", "Paused"):
        return {
            "is_allocated": True,
            "section_is_active": section_is_active,
            "global_is_active": False,
            "is_available": False,
            "is_future": is_future,
            "is_past_due": is_past_due,
            "is_late_allowed": is_late_allowed,
            "is_late_window_expired": is_late_window_expired,
            "availability_state": "deactivated",
            "block_reason": "Assignment is temporarily disabled by your evaluator.",
        }
    if not section_is_active:
        return {
            "is_allocated": True,
            "section_is_active": False,
            "global_is_active": True,
            "is_available": False,
            "is_future": is_future,
            "is_past_due": is_past_due,
            "is_late_allowed": is_late_allowed,
            "is_late_window_expired": is_late_window_expired,
            "availability_state": "section_deactivated",
            "block_reason": f"Assignment is temporarily disabled for section {student_section_name}.",
        }
    if is_future:
        return {
            "is_allocated": True,
            "section_is_active": True,
            "global_is_active": True,
            "is_available": False,
            "is_future": True,
            "is_past_due": False,
            "is_late_allowed": is_late_allowed,
            "is_late_window_expired": False,
            "availability_state": "scheduled",
            "block_reason": f"Assignment submissions are not open yet. Opens at {format_datetime_ist(start_dt)}.",
        }
    if is_past_due:
        if not assign.allow_late_submissions:
            return {
                "is_allocated": True,
                "section_is_active": True,
                "global_is_active": True,
                "is_available": False,
                "is_future": False,
                "is_past_due": True,
                "is_late_allowed": False,
                "is_late_window_expired": True,
                "availability_state": "deadline_closed",
                "block_reason": "Submission deadline has passed. Late submissions are not accepted.",
            }
        if is_late_window_expired:
            return {
                "is_allocated": True,
                "section_is_active": True,
                "global_is_active": True,
                "is_available": False,
                "is_future": False,
                "is_past_due": True,
                "is_late_allowed": False,
                "is_late_window_expired": True,
                "availability_state": "deadline_closed",
                "block_reason": f"Late submission window closed at {format_datetime_ist(late_dt)}.",
            }
        return {
            "is_allocated": True,
            "section_is_active": True,
            "global_is_active": True,
            "is_available": True,
            "is_future": False,
            "is_past_due": True,
            "is_late_allowed": True,
            "is_late_window_expired": False,
            "availability_state": "late_open",
            "block_reason": None,
        }
    return {
        "is_allocated": True,
        "section_is_active": True,
        "global_is_active": True,
        "is_available": True,
        "is_future": False,
        "is_past_due": False,
        "is_late_allowed": bool(assign.allow_late_submissions),
        "is_late_window_expired": False,
        "availability_state": "live",
        "block_reason": None,
    }


def check_upload_staff_access(upload: models.Upload, current_user: models.User, db: Session, allow_referenced: bool = False) -> bool:
    """Authoritative access check across compare, download, highlighted PDF, and source discovery."""
    user_role = normalize_role(current_user.role)
    if user_role == "admin":
        return True
    if user_role == "student":
        return upload.user_id == current_user.id
    if user_role == "evaluator":
        if upload.assignment_id is not None:
            assign = upload.assignment or db.query(models.Assignment).filter(models.Assignment.id == upload.assignment_id).first()
            if is_assignment_owner(assign, current_user):
                return True
        if allow_referenced:
            owned_assign_ids = [
                a[0] for a in db.query(models.Assignment.id).filter(models.Assignment.creator_id == current_user.id).all()
            ]
            if owned_assign_ids:
                ref_hit = (
                    db.query(models.Upload)
                    .filter(
                        models.Upload.assignment_id.in_(owned_assign_ids),
                        models.Upload.reference_upload_id == upload.id,
                        models.Upload.is_deleted == False,
                    )
                    .first()
                )
                if ref_hit:
                    return True
                ev_hit = (
                    db.query(models.SubmissionEvidence)
                    .join(models.Upload, models.SubmissionEvidence.upload_id == models.Upload.id)
                    .filter(
                        models.Upload.assignment_id.in_(owned_assign_ids),
                        models.SubmissionEvidence.reference_upload_id == upload.id,
                        models.Upload.is_deleted == False,
                    )
                    .first()
                )
                if ev_hit:
                    return True
        return False
    if user_role in ("hod", "faculty"):
        if upload.assignment_id is not None:
            assign = upload.assignment or db.query(models.Assignment).filter(models.Assignment.id == upload.assignment_id).first()
            if is_assignment_owner(assign, current_user):
                return True
        sec = db.query(models.Section).filter(models.Section.name == upload.section_name).first()
        assigned_sections = get_evaluator_assigned_section_names(current_user.id, db)
        user_dept = (current_user.department or "").strip()
        target_dept = (
            (sec.department if (sec and sec.department) else None)
            or (upload.assignment.department if (upload.assignment and upload.assignment.department) else None)
            or (upload.owner.department if (upload.owner and upload.owner.department) else None)
        )
        is_same_dept = bool(user_dept and target_dept and target_dept.strip() == user_dept)
        if is_same_dept or upload.section_name in assigned_sections:
            return True
        if allow_referenced and current_user.department:
            dept_sections = [
                s[0] for s in db.query(models.Section.name).filter(models.Section.department == current_user.department).all()
            ]
            if dept_sections:
                ref_hit = (
                    db.query(models.Upload)
                    .filter(
                        models.Upload.section_name.in_(dept_sections),
                        models.Upload.reference_upload_id == upload.id,
                        models.Upload.is_deleted == False,
                    )
                    .first()
                )
                if ref_hit:
                    return True
        return False
    return False


def serialize_staff_submission(
    u: models.Upload,
    eval_record: Optional[models.Evaluation],
    latest_ids: Optional[set[int]] = None,
    ref_map: Optional[dict[int, models.Upload]] = None,
    viewer_user: Optional[models.User] = None,
) -> dict:
    """Single authoritative serialization format for Evaluator, Faculty, HOD, and Admin submission tables."""
    statuses = derive_submission_statuses(u, eval_record)
    resolved_path = resolve_upload_file_path(u.file_path)
    file_size_bytes = 0
    if resolved_path:
        try:
            file_size_bytes = os.path.getsize(resolved_path)
        except Exception:
            pass
    if file_size_bytes >= 1024 * 1024:
        file_size_formatted = f"{file_size_bytes / (1024 * 1024):.1f} MB"
    elif file_size_bytes > 0:
        file_size_formatted = f"{file_size_bytes / 1024:.1f} KB"
    else:
        file_size_formatted = "N/A"

    assign_obj = u.assignment
    max_marks = eval_record.max_marks if (eval_record and eval_record.max_marks is not None) else (assign_obj.max_marks if assign_obj else 100.0)
    owner = u.owner
    sim_score = statuses["similarity_score"]
    ref_id = getattr(u, "reference_upload_id", None)
    ref_obj = ref_map.get(ref_id) if (ref_map and ref_id) else None
    if ref_obj and not is_eligible_predecessor(ref_obj, u):
        ref_obj = None
    ref_owner = ref_obj.owner if ref_obj else None

    eval_st = statuses["evaluation_status"]
    sub_base = "Resubmitted" if (u.version or 1) > 1 else "Submitted"
    if eval_st == "Evaluation Completed":
        combined_status = f"{sub_base} — Evaluated"
    elif eval_st == "Pending Evaluation":
        combined_status = f"{sub_base} — Pending Evaluation"
    else:
        combined_status = f"{sub_base} — {eval_st}"

    dept_val = (
        (assign_obj.department if (assign_obj and assign_obj.department) else None)
        or (owner.department if (owner and owner.department) else None)
        or "N/A"
    )

    owner_id = assign_obj.creator_id if assign_obj else None
    is_owner_val = bool(viewer_user and assign_obj and is_assignment_owner(assign_obj, viewer_user))
    viewer_role = normalize_role(viewer_user.role) if viewer_user else None
    can_eval_val = bool(
        viewer_user and (
            viewer_role == "admin"
            or (assign_obj is not None and is_owner_val)
            or (assign_obj is None and viewer_role in ("evaluator", "hod"))
        )
    )

    return {
        "id": u.id,
        "assignment_id": u.assignment_id,
        "assignment_owner_id": owner_id,
        "assignment_status": assign_obj.status if assign_obj else None,
        "is_assignment_owner": is_owner_val,
        "can_evaluate": can_eval_val,
        "department": dept_val,
        "file_name": u.file_name,
        "file_type": u.file_type,
        "file_size_bytes": file_size_bytes,
        "file_size_formatted": file_size_formatted,
        "file_exists": bool(resolved_path),
        "has_extracted_text": bool(u.extracted_text),
        "student_name": owner.name if owner else "Unknown",
        "student_email": owner.email if owner else "",
        "uploaded_by_name": owner.name if owner else "Unknown",
        "uploaded_by_email": owner.email if owner else "",
        "registration_number": owner.registration_number if (owner and owner.registration_number) else "N/A",
        "section_name": u.section_name or (owner.section_name if owner else None) or "N/A",
        "assignment_title": u.assignment_title or (assign_obj.title if assign_obj else None) or "N/A",
        "upload_time": format_datetime_ist(u.upload_time),
        "upload_time_iso": to_utc_iso(u.upload_time),
        "comparison_timestamp": format_datetime_ist(getattr(u, "comparison_timestamp", None)) if getattr(u, "comparison_timestamp", None) else None,
        "submission_status": statuses["submission_status"],
        "analysis_status": statuses["analysis_status"],
        "similarity_status": statuses["similarity_status"],
        "similarity_score": sim_score,
        "duplicate_type": statuses["duplicate_type"] or statuses["similarity_status"],
        "exact_hash_match": statuses["exact_hash_match"],
        "detection_method": getattr(u, "detection_method", None),
        "reference_upload_id": ref_obj.id if ref_obj else ref_id,
        "reference_student_name": (ref_owner.name if ref_owner else (u.matched_student if (ref_id and statuses["analysis_status"] == "Completed") else None)),
        "reference_section_name": (ref_obj.section_name or (ref_owner.section_name if ref_owner else None) or "N/A") if ref_obj else None,
        "reference_file_name": ref_obj.file_name if ref_obj else None,
        "has_matched_reference": bool(ref_obj or (ref_id and statuses["analysis_status"] == "Completed")),
        "evidence_count": getattr(u, "evidence_count", 0) or 0,
        "is_duplicate": bool(statuses["analysis_status"] == "Completed" and (sim_score or 0.0) >= HIGH_SIMILARITY_THRESHOLD),
        "is_late": bool(u.is_late),
        "version": u.version or 1,
        "parent_upload_id": u.parent_upload_id,
        "is_latest_version": (u.id in latest_ids) if latest_ids is not None else True,
        "evaluation_status": eval_st,
        "combined_status": combined_status,
        "marks": eval_record.marks if eval_record else None,
        "max_marks": max_marks,
        "decision": eval_record.decision if eval_record else None,
        "comments": eval_record.comments if eval_record else None,
        "evaluator_id": eval_record.evaluator_id if eval_record else None,
        "evaluator_name": (eval_record.evaluator.name if (eval_record and getattr(eval_record, "evaluator", None)) else None),
        "evaluated_at": format_datetime_ist(eval_record.updated_at or eval_record.created_at) if (eval_record and (eval_record.updated_at or eval_record.created_at)) else None,
        "evaluated_at_iso": to_utc_iso(eval_record.updated_at or eval_record.created_at) if (eval_record and (eval_record.updated_at or eval_record.created_at)) else None,
    }







EMAIL_REGEX = r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$'







# --- Schemas ---



class UserCreate(BaseModel):



    name: str



    email: str



    password: str



    registration_number: Optional[str] = None



    confirm_password: Optional[str] = None



    department: Optional[str] = "Computer Science"



    role: Optional[str] = "student"







class UserLogin(BaseModel):



    email: str



    password: str



    role: Optional[str] = None







class Token(BaseModel):



    access_token: str



    token_type: str



    role: str



    user: Optional[dict] = None







class VerifyEmailRequest(BaseModel):



    token: str







class ResendVerificationRequest(BaseModel):



    email: str







class RoleUpdate(BaseModel):



    role: str



    department: Optional[str] = None







class SectionCreate(BaseModel):



    name: str



    department: Optional[str] = "Computer Science"







class SectionResponse(BaseModel):



    id: int



    name: str



    department: Optional[str] = None







class EvaluatorSectionCreate(BaseModel):



    evaluator_id: int



    section_id: int







class EvaluationSubmit(BaseModel):



    marks: Optional[float] = None



    max_marks: Optional[float] = 100.0



    status: str



    decision: Optional[str] = None



    comments: Optional[str] = None







class AnalyticsResponse(BaseModel):



    total_uploads: int



    duplicate_uploads: int



    file_type_stats: dict



    recent_uploads: list



    duplicate_records: list = []



    section_stats: dict = {}



    assignment_stats: dict = {}



    top_copied_assignments: list = []



    most_flagged_students: list = []



    section_plagiarism_stats: dict = {}



    duplicate_trends: dict = {}
    exact_duplicates_count: int = 0
    potential_matches_count: int = 0
    moderate_overlap_count: int = 0
    clean_count: int = 0
    pending_analysis_count: int = 0
    analysis_failed_count: int = 0
    severity_distribution: dict = {}







# --- Auth Utilities ---



def get_password_hash(password):



    return hashlib.sha256(password.encode()).hexdigest()







def verify_password(plain_password, hashed_password):



    return hashlib.sha256(plain_password.encode()).hexdigest() == hashed_password







def create_access_token(data: dict, expires_delta: Optional[timedelta] = None):



    to_encode = data.copy()



    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)



    to_encode.update({"exp": expire})



    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)



    return encoded_jwt







# Dependency to get current user



from fastapi.security import OAuth2PasswordBearer



oauth2_scheme = OAuth2PasswordBearer(tokenUrl="login")







def normalize_role(role: Optional[str]) -> str:



    if not role or role in ["user", "student"]:



        return "student"



    return role.lower()







def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)):



    credentials_exception = HTTPException(



        status_code=status.HTTP_401_UNAUTHORIZED,



        detail="Could not validate credentials",



        headers={"WWW-Authenticate": "Bearer"},



    )



    try:



        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])



        user_id: str = payload.get("sub")



        if user_id is None:



            raise credentials_exception



    except JWTError:



        raise credentials_exception



    try:
        user = db.query(models.User).filter(models.User.id == int(user_id)).first()
    except (ValueError, TypeError):
        user = db.query(models.User).filter(models.User.email == str(user_id)).first()



    if user is None:



        raise credentials_exception



    if getattr(user, "is_deleted", False) or getattr(user, "is_active", True) is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account is deactivated or archived. Please contact administration."
        )

    if not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email not verified. Please verify your email before accessing this service."
        )

    return user







def require_roles(*allowed_roles: str):



    def role_checker(current_user: models.User = Depends(get_current_user)):



        user_role = normalize_role(current_user.role)



        normalized_allowed = [normalize_role(r) for r in allowed_roles]



        if user_role not in normalized_allowed:



            raise HTTPException(



                status_code=status.HTTP_403_FORBIDDEN,



                detail=f"Access denied: required role in {allowed_roles}"



            )



        return current_user



    return role_checker







def get_admin_user(current_user: models.User = Depends(get_current_user)):



    if normalize_role(current_user.role) != "admin":



        raise HTTPException(



            status_code=status.HTTP_403_FORBIDDEN,



            detail="Access denied: Admin privileges required"



        )



    return current_user







def get_evaluator_assigned_section_names(evaluator_id: int, db: Session) -> list[str]:



    mappings = db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == evaluator_id).all()



    section_ids = [m.section_id for m in mappings]



    if not section_ids:



        return []



    sections = db.query(models.Section).filter(models.Section.id.in_(section_ids)).all()



    return [s.name for s in sections]







# --- Auth Endpoints ---







RESEND_COOLDOWN_SECONDS = 60



resend_cooldowns: dict[str, datetime] = {}







@router.post("/signup")



def signup(user: UserCreate, db: Session = Depends(get_db)):



    name = (user.name or "").strip()



    email = (user.email or "").strip().lower()



    password = user.password or ""



    confirm_password = (user.confirm_password or "").strip()



    reg_number = (user.registration_number or "").strip().upper()



    requested_role = (user.role or "student").strip().lower()



    if requested_role in ["admin", "hod", "evaluator"]:



        raise HTTPException(status_code=400, detail="Public registration is only permitted for Student and Faculty roles. Evaluator and HOD/Admin accounts must be assigned by administration.")



    if requested_role not in ["student", "faculty"]:



        requested_role = "student" 







    if not name or len(name) < 2:



        raise HTTPException(status_code=400, detail="Full Name must be at least 2 characters long")







    if not reg_number:



        raise HTTPException(status_code=400, detail="Registration Number is required")







    if not re.match(r'^[A-Za-z0-9\-_/]+$', reg_number):



        raise HTTPException(status_code=400, detail="Registration Number can only contain letters, numbers, hyphens, and slashes")







    if not email or not re.match(EMAIL_REGEX, email):



        raise HTTPException(status_code=400, detail="Invalid email format")







    if len(password) < 6:



        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long")







    if not confirm_password:



        raise HTTPException(status_code=400, detail="Confirm Password is required")







    if user.confirm_password != password:



        raise HTTPException(status_code=400, detail="Passwords do not match")







    db_user_email = db.query(models.User).filter(models.User.email == email).first()



    if db_user_email:



        raise HTTPException(status_code=400, detail="Email already registered")







    db_user_reg = db.query(models.User).filter(models.User.registration_number == reg_number).first()



    if db_user_reg:



        raise HTTPException(status_code=400, detail="Registration number already registered")







    raw_token, token_hash, expires_at = generate_verification_token()



    hashed_password = get_password_hash(password)







    new_user = models.User(



        name=name,



        email=email,



        password_hash=hashed_password,



        role=requested_role,



        registration_number=reg_number,



        department=user.department or "Computer Science",



        is_verified=False,



        verification_token=token_hash,



        verification_token_expires=expires_at



    )



    db.add(new_user)



    db.commit()



    db.refresh(new_user)







    email_res = send_verification_email(new_user.email, new_user.name, raw_token)



    sent = email_res.get("sent", False)







    return {



        "success": True,



        "message": (



            "Registration successful! A verification link has been sent to your email. Please verify your email to log in."



            if sent else



            f"Registration completed. {email_res.get('message', 'Please check your email.')}"



        ),



        "email": new_user.email,



        "is_verified": False,



        "email_sent": sent,



        "smtp_configured": email_res.get("method") == "smtp" or sent,



        "verification_url": email_res.get("verification_url")



    }







@router.post("/verify-email")



def verify_email(data: VerifyEmailRequest, db: Session = Depends(get_db)):



    if not data.token:



        raise HTTPException(status_code=400, detail="Verification token is required")



    token_hash = hash_token(data.token.strip())



    user = db.query(models.User).filter(models.User.verification_token == token_hash).first()



    if not user:



        raise HTTPException(status_code=400, detail="Invalid or already used verification token")



    if user.verification_token_expires and to_utc_aware(user.verification_token_expires) < datetime.now(timezone.utc):



        raise HTTPException(status_code=400, detail="Verification token has expired. Please request a new one.")



    



    user.is_verified = True



    user.verification_token = None



    user.verification_token_expires = None



    db.commit()



    return {"success": True, "message": "Email verified successfully! You can now log in."}







@router.get("/verify-email")



def verify_email_get(token: str = Query(...), db: Session = Depends(get_db)):



    return verify_email(VerifyEmailRequest(token=token), db)







@router.post("/resend-verification")



def resend_verification(data: ResendVerificationRequest, db: Session = Depends(get_db)):



    email = data.email.strip().lower()



    if not email:



        raise HTTPException(status_code=400, detail="Email is required")







    now = datetime.utcnow()



    if email in resend_cooldowns:



        elapsed = (now - resend_cooldowns[email]).total_seconds()



        if elapsed < RESEND_COOLDOWN_SECONDS:



            remaining = int(RESEND_COOLDOWN_SECONDS - elapsed)



            raise HTTPException(



                status_code=status.HTTP_429_TOO_MANY_REQUESTS,



                detail=f"Please wait {remaining} seconds before requesting another verification email."



            )







    user = db.query(models.User).filter(models.User.email == email).first()



    if not user:



        return {"success": True, "message": "If this email is registered, a verification link has been sent."}



    if user.is_verified:



        return {"success": True, "message": "Account is already verified. You can log in directly."}



    



    raw_token, token_hash, expires_at = generate_verification_token()



    user.verification_token = token_hash



    user.verification_token_expires = expires_at



    db.commit()







    resend_cooldowns[email] = now



    email_res = send_verification_email(user.email, user.name, raw_token)



    sent = email_res.get("sent", False)



    return {



        "success": True,



        "message": (



            "Verification link has been resent to your email. Please check your inbox."



            if sent else



            f"Verification link generated. {email_res.get('message', 'Please check your email.')}"



        ),



        "email_sent": sent,



        "smtp_configured": email_res.get("method") == "smtp" or sent,



        "verification_url": email_res.get("verification_url")



    }







@router.get("/admin/smtp-status")



def get_smtp_status(current_user: models.User = Depends(get_admin_user)):



    is_valid, validation_msg = validate_smtp_config()



    cfg = get_smtp_config()



    if not is_valid:



        return {



            "configured": False,



            "status": "Incomplete Configuration",



            "message": validation_msg,



            "host": cfg.get("host"),



            "port": cfg.get("port"),



            "username_set": bool(cfg.get("user")),



            "password_set": bool(cfg.get("password")),



            "from_email": cfg.get("from_email"),



            "environment": cfg.get("environment")



        }



    



    conn_ok, conn_msg = verify_smtp_connection()



    return {



        "configured": True,



        "status": "Connected" if conn_ok else "Authentication/Connection Error",



        "message": conn_msg,



        "host": cfg.get("host"),



        "port": cfg.get("port"),



        "username_set": bool(cfg.get("user")),



        "password_set": bool(cfg.get("password")),



        "from_email": cfg.get("from_email"),



        "environment": cfg.get("environment")



    }







@router.post("/login", response_model=Token)



def login(user: UserLogin, db: Session = Depends(get_db)):



    email = user.email.strip().lower()



    db_user = db.query(models.User).filter(models.User.email == email).first()



    if not db_user or not verify_password(user.password, db_user.password_hash):



        raise HTTPException(



            status_code=status.HTTP_401_UNAUTHORIZED,



            detail="Incorrect email or password",



            headers={"WWW-Authenticate": "Bearer"},



        )



        



    if getattr(db_user, "is_deleted", False) or getattr(db_user, "is_active", True) is False:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account has been deactivated or archived. Please contact administration.",
        )

    if not db_user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email not verified. Please check your inbox or request a new verification link.",
        )







    user_role = normalize_role(db_user.role)



    # Validate selected role against actual database role if provided

    if user.role:

        selected_role = normalize_role(user.role)

        if selected_role in ["hod", "admin", "hod_admin"]:

            if user_role not in ["hod", "admin"]:

                raise HTTPException(

                    status_code=status.HTTP_401_UNAUTHORIZED,

                    detail=f"Access denied: Account '{email}' is registered as '{user_role.capitalize()}', not HOD/Admin. Please select your assigned role.",

                    headers={"WWW-Authenticate": "Bearer"},

                )

        elif selected_role != user_role:

            raise HTTPException(

                status_code=status.HTTP_401_UNAUTHORIZED,

                detail=f"Access denied: Account '{email}' is registered as '{user_role.capitalize()}', not '{user.role.capitalize()}'. Please select your assigned role.",

                headers={"WWW-Authenticate": "Bearer"},

            )



    access_token_expires = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)



    access_token = create_access_token(



        data={"sub": str(db_user.id), "role": user_role}, expires_delta=access_token_expires



    )



    return {



        "access_token": access_token,



        "token_type": "bearer",



        "role": user_role,



        "user": {



            "id": db_user.id,



            "name": db_user.name,



            "email": db_user.email,



            "role": user_role,



            "department": db_user.department,



            "registration_number": db_user.registration_number,
            "section_name": db_user.section_name
        }



    }















@router.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    section_name: str = Form(None),
    assignment_title: str = Form(None),
    assignment_id: Optional[int] = Form(None),
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not file or not file.filename:
        raise HTTPException(status_code=400, detail="No file selected for upload.")

    user_role = normalize_role(current_user.role)
    global_max_mb = float(os.getenv("MAX_UPLOAD_SIZE_MB", 50))
    effective_max_mb = global_max_mb
    ext = os.path.splitext(file.filename)[1].lower()
    now_utc = datetime.now(timezone.utc)

    # 1. Validate assignment availability, section allocation, format, and deadline BEFORE writing file
    is_late_submission = False
    assigned_obj = None
    if assignment_id is not None:
        assigned_obj = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
        if not assigned_obj:
            raise HTTPException(status_code=404, detail="Assignment not found.")

        if user_role == "student":
            student_sec = (current_user.section_name or "").strip()
            if not student_sec:
                raise HTTPException(status_code=403, detail="Your account is not assigned to any section. Please contact administration.")
            availability = compute_assignment_availability(assigned_obj, student_sec, now_utc, db)
            if not availability["is_allocated"]:
                raise HTTPException(status_code=403, detail=availability["block_reason"])
            if not availability["is_available"]:
                raise HTTPException(status_code=400, detail=availability["block_reason"])
            is_late_submission = bool(availability["is_past_due"] and availability["is_late_allowed"])
        else:
            if assigned_obj.status in ("Draft", "Archived", "Closed", "Inactive", "Disabled", "Paused"):
                raise HTTPException(status_code=400, detail=f"Assignment is not currently active for submissions (Status: {assigned_obj.status}).")
            start_dt = to_utc_aware(assigned_obj.start_date)
            due_dt = to_utc_aware(assigned_obj.due_date)
            late_dt = to_utc_aware(assigned_obj.late_deadline)
            if start_dt and now_utc < start_dt:
                raise HTTPException(status_code=400, detail=f"Assignment submissions are not open yet. Opens at {format_datetime_ist(start_dt)}.")
            if due_dt and now_utc > due_dt:
                if not assigned_obj.allow_late_submissions:
                    raise HTTPException(status_code=400, detail="Submission deadline has passed. Late submissions are not accepted.")
                if late_dt and now_utc > late_dt:
                    raise HTTPException(status_code=400, detail=f"Late submission window closed at {format_datetime_ist(late_dt)}.")
                is_late_submission = True

        if assigned_obj.allowed_formats:
            allowed = [
                (fmt.strip().lower() if fmt.strip().startswith(".") else "." + fmt.strip().lower())
                for fmt in assigned_obj.allowed_formats.split(",") if fmt.strip()
            ]
            if allowed and ext not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file format '{ext or 'unknown'}'. Permitted formats: {assigned_obj.allowed_formats}"
                )

        if assigned_obj.max_file_size_mb:
            effective_max_mb = min(global_max_mb, float(assigned_obj.max_file_size_mb))

        if not assignment_title or not assignment_title.strip():
            assignment_title = assigned_obj.title

    # Derive authoritative section_name (prevent students from spoofing another section)
    if user_role == "student" and current_user.section_name:
        effective_section = current_user.section_name.strip()
    else:
        effective_section = (section_name or "").strip() or current_user.section_name

    # 2. Stream file to disk enforcing size limit immediately
    unique_filename = f"{uuid.uuid4()}{ext}"
    file_path = os.path.join(UPLOAD_DIR, unique_filename)
    max_bytes = int(effective_max_mb * 1024 * 1024)
    total_written = 0
    try:
        with open(file_path, "wb") as buffer:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > max_bytes:
                    raise HTTPException(
                        status_code=400,
                        detail=f"File exceeds the maximum permitted size of {effective_max_mb:g} MB."
                    )
                buffer.write(chunk)
        if total_written == 0:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    except HTTPException:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass
        raise
    except Exception as e:
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass
        logger.exception(f"Server-side file save failure: {e}")
        raise HTTPException(status_code=500, detail="Server-side upload failure: could not store uploaded file.")

    # 3. Determine file type, hash, and version lineage, then COMMIT submission FIRST
    mime_type, _ = mimetypes.guess_type(file_path)
    file_type = mime_type or file.content_type or "application/octet-stream"
    exact_hash = get_exact_hash(file_path)

    parent_sub = (
        db.query(models.Upload)
        .filter(
            models.Upload.user_id == current_user.id,
            models.Upload.assignment_id == assignment_id,
            models.Upload.is_deleted == False,
        )
        .order_by(models.Upload.version.desc(), models.Upload.id.desc())
        .first()
        if assignment_id is not None else None
    )
    prev_versions = (parent_sub.version or 1) if parent_sub else 0
    parent_upload_id = parent_sub.id if parent_sub else None

    new_upload = models.Upload(
        user_id=current_user.id,
        assignment_id=assignment_id,
        parent_upload_id=parent_upload_id,
        is_late=is_late_submission,
        version=prev_versions + 1,
        file_name=file.filename,
        file_type=file_type,
        hash=exact_hash,
        file_path=file_path,
        upload_time=now_utc,
        similarity_score=None,
        metadata_json={"processing_status": "processing", "size_bytes": total_written},
        section_name=effective_section,
        assignment_title=(assignment_title or "").strip() or None,
        duplicate_type=None,
        similarity_status="Processing",
        analysis_status="Processing",
        is_deleted=False,
        extracted_text=None,
        cleaned_text=None,
    )
    try:
        db.add(new_upload)
        db.commit()
        db.refresh(new_upload)
    except Exception as e:
        db.rollback()
        if os.path.exists(file_path):
            try:
                os.remove(file_path)
            except Exception:
                pass
        logger.exception(f"Database submission creation failed: {e}")
        raise HTTPException(status_code=500, detail="Server-side upload failure: could not save submission record.")

    # 4. Separate analysis stage: any failure here NEVER loses or rolls back the saved submission
    analysis_warning = None
    public_metadata: dict = {"size_bytes": total_written, "size_mb": round(total_written / (1024 * 1024), 2)}
    embedding = None

    try:
        metadata_json = extract_metadata(file_path, file_type) or {}
        metadata_json["size_bytes"] = total_written
        metadata_json["size_mb"] = round(total_written / (1024 * 1024), 2)

        original_text, cleaned_text, pages_text = "", "", []
        if ext in [".pdf", ".docx", ".txt"] or "text" in file_type:
            original_text, cleaned_text, pages_text, structure = extract_and_clean(file_path, file_type)
            metadata_json["extracted_text"] = bool(original_text)
            metadata_json["pages_text"] = pages_text
            metadata_json["document_structure"] = structure
            if cleaned_text and cleaned_text.strip():
                try:
                    embedding = generate_text_embedding(cleaned_text[:2000])
                except Exception as emb_err:
                    logger.warning(f"Embedding generation skipped for upload {new_upload.id}: {emb_err}")
                    embedding = None
        elif "image" in file_type.lower():
            phash = get_image_phash(file_path)
            if phash:
                metadata_json["phash"] = phash

        new_upload.extracted_text = original_text
        new_upload.cleaned_text = cleaned_text
        new_upload.metadata_json = metadata_json
        db.commit()
        db.refresh(new_upload)

        run_upload_analysis(new_upload, db, embedding=embedding)

        if embedding is not None:
            try:
                add_to_chroma(unique_filename, embedding, {
                    "file_name": file.filename,
                    "file_path": file_path,
                    "upload_id": new_upload.id,
                    "section_name": effective_section or "",
                    "assignment_title": (assignment_title or "").strip() or "",
                })
            except Exception as chroma_err:
                logger.warning(f"ChromaDB index warning for upload {new_upload.id}: {chroma_err}")

        # Build safe metadata payload without exposing internal peer-reference fields to submitters
        public_metadata = {
            k: v for k, v in (new_upload.metadata_json or {}).items()
            if k not in ("pages_text", "document_structure", "matched_upload_id", "reference_upload_id", "reference_upload_timestamp", "direction", "analysis_error")
        }
    except Exception as e:
        db.rollback()
        logger.exception(f"Plagiarism analysis failed for saved upload {new_upload.id}: {e}")
        try:
            saved_up = db.query(models.Upload).filter(models.Upload.id == new_upload.id).first()
            if saved_up:
                err_meta = dict(saved_up.metadata_json) if isinstance(saved_up.metadata_json, dict) else {}
                err_meta["processing_status"] = "failed"
                err_meta["analysis_error"] = str(e)[:500]
                saved_up.metadata_json = err_meta
                saved_up.analysis_status = "Analysis Failed"
                saved_up.similarity_status = "Analysis Failed"
                saved_up.similarity_score = None
                saved_up.duplicate_type = None
                db.commit()
                db.refresh(saved_up)
                new_upload = saved_up
        except Exception as inner_err:
            db.rollback()
            logger.exception(f"Could not mark upload {new_upload.id} as Analysis Failed: {inner_err}")
        analysis_warning = "Your file was submitted and saved successfully, but automated plagiarism analysis failed and is queued for reprocessing."

    # 5. Send submission receipt notification (best-effort)
    if assignment_id is not None:
        try:
            sub_title = "Assignment Submitted" if new_upload.version == 1 else f"Revision Submitted (v{new_upload.version})"
            notification_service.create_notification(
                db=db,
                user_id=current_user.id,
                title=sub_title,
                message=f"Your submission for '{assignment_title or file.filename}' (v{new_upload.version}) was received successfully.",
                type="submission_received",
                link="/user-dashboard",
                send_email_notification=True
            )
        except Exception as e:
            logger.warning(f"Could not send submission notification: {e}")

    statuses = derive_submission_statuses(new_upload, None)
    return {
        "success": True,
        "message": (
            "File submitted successfully, but plagiarism analysis could not complete right now."
            if analysis_warning else "File uploaded successfully"
        ),
        "upload_id": new_upload.id,
        "assignment_id": new_upload.assignment_id,
        "file_name": new_upload.file_name,
        "section_name": new_upload.section_name,
        "upload_time": format_datetime_ist(new_upload.upload_time),
        "upload_time_iso": to_utc_iso(new_upload.upload_time),
        "is_late": bool(new_upload.is_late),
        "version": new_upload.version or 1,
        "parent_upload_id": new_upload.parent_upload_id,
        "submission_status": statuses["submission_status"],
        "analysis_status": statuses["analysis_status"],
        "analysis_warning": analysis_warning,
        "metadata": public_metadata,
    }


@router.get("/uploads")
def get_uploads(current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    uploads = (
        db.query(models.Upload)
        .filter(models.Upload.user_id == current_user.id, models.Upload.is_deleted == False)
        .order_by(models.Upload.upload_time.desc(), models.Upload.id.desc())
        .all()
    )
    latest_ids = get_latest_version_ids(uploads)
    upload_ids = [u.id for u in uploads]
    eval_map = {
        e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_(upload_ids)).all()
    } if upload_ids else {}
    evaluator_ids = {e.evaluator_id for e in eval_map.values() if e.evaluator_id}
    evaluator_name_map = {
        ev.id: ev.name for ev in db.query(models.User).filter(models.User.id.in_(list(evaluator_ids))).all()
    } if evaluator_ids else {}
    result = []
    for u in uploads:
        eval_record = eval_map.get(u.id)
        statuses = derive_submission_statuses(u, eval_record)
        assign_obj = u.assignment
        max_marks = eval_record.max_marks if (eval_record and eval_record.max_marks is not None) else (assign_obj.max_marks if assign_obj else 100.0)
        ev_ts = (eval_record.updated_at or eval_record.created_at) if eval_record else None
        result.append({
            "id": u.id,
            "assignment_id": u.assignment_id,
            "file_name": u.file_name,
            "file_type": u.file_type,
            "section_name": u.section_name or current_user.section_name or "N/A",
            "assignment_title": u.assignment_title or (assign_obj.title if assign_obj else None) or "N/A",
            "upload_time": format_datetime_ist(u.upload_time),
            "upload_time_iso": to_utc_iso(u.upload_time),
            "is_late": bool(u.is_late),
            "version": u.version or 1,
            "parent_upload_id": u.parent_upload_id,
            "is_latest_version": u.id in latest_ids,
            "submission_status": statuses["submission_status"],
            "analysis_status": statuses["analysis_status"],
            "similarity_status": statuses["similarity_status"],
            "similarity_score": statuses["similarity_score"],
            "duplicate_type": statuses["duplicate_type"],
            "evaluation_status": statuses["evaluation_status"],
            "marks": eval_record.marks if eval_record else None,
            "max_marks": max_marks,
            "decision": eval_record.decision if eval_record else None,
            "comments": eval_record.comments if eval_record else None,
            "evaluator_name": evaluator_name_map.get(eval_record.evaluator_id) if (eval_record and eval_record.evaluator_id) else None,
            "evaluated_at": format_datetime_ist(ev_ts) if ev_ts else None,
            "evaluated_at_iso": to_utc_iso(ev_ts) if ev_ts else None,
        })
    return result


@router.get("/duplicates")
def get_duplicates(current_user: models.User = Depends(get_admin_user), db: Session = Depends(get_db)):
    duplicates = (
        db.query(models.Upload)
        .filter(
            models.Upload.is_deleted == False,
            models.Upload.analysis_status == "Completed",
            models.Upload.similarity_score >= HIGH_SIMILARITY_THRESHOLD,
        )
        .order_by(models.Upload.upload_time.desc(), models.Upload.id.desc())
        .all()
    )
    eval_map = {e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_([d.id for d in duplicates])).all()} if duplicates else {}
    return [serialize_staff_submission(d, eval_map.get(d.id)) for d in duplicates]


@router.get("/analytics", response_model=AnalyticsResponse)
def get_analytics(current_user: models.User = Depends(get_admin_user), db: Session = Depends(get_db)):
    all_rows = (
        db.query(models.Upload, models.User)
        .join(models.User, models.Upload.user_id == models.User.id)
        .filter(models.Upload.is_deleted == False)
        .order_by(models.Upload.upload_time.desc(), models.Upload.id.desc())
        .all()
    )
    total = len(all_rows)
    file_type_stats = {"PDF": 0, "DOCX": 0, "TXT": 0, "Other": 0}
    section_stats = {}
    assignment_stats = {}
    top_copied_assignments_dict = {}
    most_flagged_students_dict = {}
    section_plagiarism_sum = {}
    section_plagiarism_count = {}
    duplicate_trends = {}

    exact_dupes = 0
    potential_matches = 0
    moderate_overlap = 0
    clean_count = 0
    pending_count = 0
    failed_count = 0

    duplicate_records = []
    # Deduplicate aggregate counts on latest versions per (user_id, assignment_id)
    uploads_only = [u for u, _ in all_rows]
    latest_ids = get_latest_version_ids(uploads_only)

    for u, user in all_rows:
        ft_lower = (u.file_type or "").lower()
        if "pdf" in ft_lower:
            file_type_stats["PDF"] += 1
        elif "word" in ft_lower or "officedocument" in ft_lower or "docx" in ft_lower:
            file_type_stats["DOCX"] += 1
        elif "text/plain" in ft_lower or "txt" in ft_lower:
            file_type_stats["TXT"] += 1
        else:
            file_type_stats["Other"] += 1

        s = u.section_name or user.section_name or "Unknown"
        a = u.assignment_title or (u.assignment.title if u.assignment else None) or "Unknown"
        section_stats[s] = section_stats.get(s, 0) + 1
        assignment_stats[a] = assignment_stats.get(a, 0) + 1

        statuses = derive_submission_statuses(u, None)
        a_status = statuses["analysis_status"]
        sim_status = statuses["similarity_status"]
        sim_score = statuses["similarity_score"]

        if a_status == "Analysis Failed":
            failed_count += 1
            continue
        if a_status != "Completed":
            pending_count += 1
            continue

        # Completed analysis only
        if u.id in latest_ids:
            section_plagiarism_sum[s] = section_plagiarism_sum.get(s, 0.0) + (sim_score or 0.0)
            section_plagiarism_count[s] = section_plagiarism_count.get(s, 0) + 1

        if sim_status == "Exact Duplicate":
            exact_dupes += 1
        elif sim_status == "Potential Match":
            potential_matches += 1
        elif sim_status == "Moderate Overlap":
            moderate_overlap += 1
        else:
            clean_count += 1

        is_high = sim_status in ("Exact Duplicate", "Potential Match")
        if is_high:
            if u.id in latest_ids:
                top_copied_assignments_dict[a] = top_copied_assignments_dict.get(a, 0) + 1
                most_flagged_students_dict[user.name] = most_flagged_students_dict.get(user.name, 0) + 1
            if u.upload_time:
                date_str = to_utc_aware(u.upload_time).astimezone(IST_ZONE).strftime("%Y-%m-%d")
                duplicate_trends[date_str] = duplicate_trends.get(date_str, 0) + 1

            if len(duplicate_records) < 50:
                ref_id = getattr(u, "reference_upload_id", None)
                if not ref_id and isinstance(u.metadata_json, dict):
                    ref_id = u.metadata_json.get("reference_upload_id") or u.metadata_json.get("matched_upload_id")
                ref_upload = db.query(models.Upload).filter(models.Upload.id == int(ref_id)).first() if ref_id else None
                if ref_upload and not is_eligible_predecessor(ref_upload, u):
                    ref_upload = None
                    ref_id = None
                if not ref_upload:
                    ref_cand, _, _ = resolve_authoritative_reference(u, db)
                    if ref_cand:
                        ref_upload = ref_cand
                        ref_id = ref_cand.id
                ref_user = ref_upload.owner if ref_upload else None

                duplicate_records.append({
                    "id": u.id,
                    "new_upload_id": u.id,
                    "comparison_id": f"comp_{u.id}_{ref_id}" if ref_id else f"comp_{u.id}",
                    "comparison_timestamp": format_datetime_ist(getattr(u, "comparison_timestamp", None) or u.upload_time),
                    "direction": "NEW_SUBMISSION -> EXISTING_REFERENCE" if ref_id else "FLAGGED",
                    "uploaded_by": user.email,
                    "uploaded_by_name": user.name,
                    "section_name": s,
                    "assignment_title": a if a != "Unknown" else u.file_name,
                    "file_name": u.file_name,
                    "similarity_score": sim_score,
                    "similarity_status": sim_status,
                    "duplicate_type": statuses["duplicate_type"] or sim_status,
                    "upload_time": format_datetime_ist(u.upload_time),
                    "reference_upload_id": ref_id,
                    "reference_student_name": ref_user.name if ref_user else (u.matched_student or "Unavailable"),
                    "reference_student_email": ref_user.email if ref_user else "N/A",
                    "reference_section_name": (ref_upload.section_name or (ref_user.section_name if ref_user else None) or "N/A") if ref_upload else "N/A",
                    "reference_assignment_title": (ref_upload.assignment_title or ref_upload.file_name) if ref_upload else "N/A",
                    "reference_file_name": ref_upload.file_name if ref_upload else "Unavailable",
                    "reference_upload_time": format_datetime_ist(ref_upload.upload_time) if ref_upload else "N/A",
                    "matched_with": ref_user.name if ref_user else (u.matched_student or "Unavailable"),
                })

    dupes = exact_dupes + potential_matches
    section_plagiarism_stats = {
        s: round(section_plagiarism_sum[s] / section_plagiarism_count[s], 1)
        for s in section_plagiarism_sum if section_plagiarism_count[s] > 0
    }
    top_copied_assignments = sorted([{"name": k, "count": v} for k, v in top_copied_assignments_dict.items()], key=lambda x: x["count"], reverse=True)[:5]
    most_flagged_students = sorted([{"name": k, "count": v} for k, v in most_flagged_students_dict.items()], key=lambda x: x["count"], reverse=True)[:5]

    severity_distribution = {
        "Exact (100%)": exact_dupes,
        "High (80-99%)": potential_matches,
        "Moderate (30-79%)": moderate_overlap,
        "Clean (<30%)": clean_count,
        "Pending/Failed": pending_count + failed_count,
    }

    recent = []
    for u, _ in all_rows[:10]:
        st = derive_submission_statuses(u, None)
        recent.append({
            "id": u.id,
            "file_name": u.file_name,
            "upload_time": format_datetime_ist(u.upload_time),
            "similarity_score": st["similarity_score"],
            "similarity_status": st["similarity_status"],
            "analysis_status": st["analysis_status"],
            "is_duplicate": st["similarity_status"] in ("Exact Duplicate", "Potential Match"),
        })

    return AnalyticsResponse(
        total_uploads=total,
        duplicate_uploads=dupes,
        file_type_stats=file_type_stats,
        recent_uploads=recent,
        duplicate_records=duplicate_records,
        section_stats=section_stats,
        assignment_stats=assignment_stats,
        top_copied_assignments=top_copied_assignments,
        most_flagged_students=most_flagged_students,
        section_plagiarism_stats=section_plagiarism_stats,
        duplicate_trends=duplicate_trends,
        exact_duplicates_count=exact_dupes,
        potential_matches_count=potential_matches,
        moderate_overlap_count=moderate_overlap,
        clean_count=clean_count,
        pending_analysis_count=pending_count,
        analysis_failed_count=failed_count,
        severity_distribution=severity_distribution,
    )


class PasswordChange(BaseModel):



    old_password: str



    new_password: str







@router.post("/change-password")



def change_password(data: PasswordChange, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):



    if not verify_password(data.old_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Incorrect old password")

    if not data.new_password or len(data.new_password) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters long")

    current_user.password_hash = get_password_hash(data.new_password)



    db.commit()



    return {"message": "Password updated successfully"}







class ProfileUpdate(BaseModel):



    name: Optional[str] = None



    email: Optional[str] = None







@router.get("/profile")



def get_profile(current_user: models.User = Depends(get_current_user)):



    return {



        "id": current_user.id,



        "name": current_user.name,



        "email": current_user.email,



        "role": normalize_role(current_user.role),



        "registration_number": current_user.registration_number,



        "department": current_user.department,
        "section_name": current_user.section_name,
        "is_verified": bool(current_user.is_verified)



    }







@router.put("/update-profile")



def update_profile(data: ProfileUpdate, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):



    if data.name:



        current_user.name = data.name.strip()



    if data.email and data.email != current_user.email:



        clean_email = data.email.strip().lower()



        if not re.match(EMAIL_REGEX, clean_email):



            raise HTTPException(status_code=400, detail="Invalid email format")



        existing = db.query(models.User).filter(models.User.email == clean_email).first()



        if existing and existing.id != current_user.id:



            raise HTTPException(status_code=400, detail="Email already taken")



        current_user.email = clean_email



    db.commit()



    db.refresh(current_user)



    return {



        "success": True, 



        "message": "Profile updated successfully",



        "user": {



            "id": current_user.id,



            "name": current_user.name,



            "email": current_user.email,



            "role": normalize_role(current_user.role),



            "registration_number": current_user.registration_number,



            "department": current_user.department,
            "section_name": current_user.section_name,
            "is_verified": bool(current_user.is_verified)



        }



    }







# --- User & Role Management (Admin / HOD) ---







@router.get("/admin/users")
def get_users_list(
    current_user: models.User = Depends(require_roles("admin", "hod")), 
    db: Session = Depends(get_db)
):
    """
    Roster of users for Administrator and HOD.
    Includes active counts: submissions, created assignments, and evaluations.
    """
    query = db.query(models.User).filter(models.User.is_deleted == False)

    if normalize_role(current_user.role) == "hod":
        dept = current_user.department or "Computer Science"
        query = query.filter(models.User.department == dept)

    users = query.all()

    results = []
    for u in users:
        sub_count = db.query(models.Upload).filter(
            models.Upload.user_id == u.id,
            models.Upload.is_deleted == False
        ).count()
        assign_count = db.query(models.Assignment).filter(models.Assignment.creator_id == u.id).count()
        eval_count = db.query(models.Evaluation).filter(models.Evaluation.evaluator_id == u.id).count()

        results.append({
            "id": u.id,
            "name": u.name,
            "email": u.email,
            "role": normalize_role(u.role),
            "registration_number": u.registration_number or "—",
            "department": u.department or "Computer Science",
            "section_name": u.section_name or "N/A",
            "is_verified": bool(u.is_verified),
            "is_active": bool(getattr(u, "is_active", True)),
            "submissions_count": sub_count,
            "assignments_created_count": assign_count,
            "evaluations_count": eval_count
        })

    return results



@router.put("/admin/users/{user_id}/role")



def update_user_role(user_id: int, data: RoleUpdate, current_user: models.User = Depends(get_admin_user), db: Session = Depends(get_db)):



    user = db.query(models.User).filter(models.User.id == user_id).first()



    if not user:



        raise HTTPException(status_code=404, detail="User not found")



    valid_roles = ["student", "faculty", "evaluator", "hod", "admin"]



    new_role = data.role.lower()



    if new_role not in valid_roles:



        raise HTTPException(status_code=400, detail=f"Invalid role. Must be one of {valid_roles}")



    



    if user.id == current_user.id and new_role != "admin":



        raise HTTPException(status_code=400, detail="Cannot demote your own admin account")







    old_role = user.role
    user.role = new_role

    if data.department:
        user.department = data.department.strip()

    db.add(models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="ROLE_CHANGE",
        target_id=str(user.id),
        target_type="User",
        details={"email": user.email, "previous_role": old_role, "new_role": new_role, "department": user.department},
        timestamp=datetime.now(timezone.utc),
    ))
    db.commit()



    return {"success": True, "message": f"User role updated to {user.role}", "role": user.role}







# --- Sections Management ---







@router.get("/sections")



def get_sections(current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):



    return db.query(models.Section).all()







@router.post("/sections")



def create_section(section: SectionCreate, current_user: models.User = Depends(require_roles("admin", "hod")), db: Session = Depends(get_db)):



    dept = current_user.department if normalize_role(current_user.role) == "hod" else (section.department or "Computer Science")



    existing = db.query(models.Section).filter(models.Section.name == section.name.strip()).first()



    if existing:



        raise HTTPException(status_code=400, detail="Section already exists")



    new_sec = models.Section(name=section.name.strip(), department=dept)



    db.add(new_sec)



    db.commit()



    db.refresh(new_sec)



    return new_sec







@router.delete("/sections/{section_id}")



def delete_section(section_id: int, current_user: models.User = Depends(require_roles("admin", "hod")), db: Session = Depends(get_db)):



    section = db.query(models.Section).filter(models.Section.id == section_id).first()



    if not section:



        raise HTTPException(status_code=404, detail="Section not found")



    if normalize_role(current_user.role) == "hod" and section.department != current_user.department:



        raise HTTPException(status_code=403, detail="Cannot delete section outside your department")



    db.delete(section)



    db.commit()



    return {"message": "Section deleted"}







# --- Evaluator-to-Section Assignment Endpoints ---







@router.get("/evaluators")



def get_evaluators(current_user: models.User = Depends(require_roles("admin", "hod")), db: Session = Depends(get_db)):



    query = db.query(models.User).filter(models.User.role.in_(["evaluator", "teacher"]))



    if normalize_role(current_user.role) == "hod":



        dept = current_user.department or "Computer Science"



        query = query.filter(models.User.department == dept)



    evaluators = query.all()



    return [



        {



            "id": e.id,



            "name": e.name,



            "email": e.email,



            "department": e.department or "Computer Science"



        }



        for e in evaluators



    ]







@router.get("/evaluator-sections")



def get_evaluator_sections(current_user: models.User = Depends(require_roles("admin", "hod", "evaluator")), db: Session = Depends(get_db)):



    user_role = normalize_role(current_user.role)



    query = db.query(models.EvaluatorSection)



    



    if user_role == "evaluator":



        query = query.filter(models.EvaluatorSection.evaluator_id == current_user.id)



    elif user_role in ["hod", "faculty"]:



        dept = current_user.department or "Computer Science"



        section_ids = [s.id for s in db.query(models.Section).filter(models.Section.department == dept).all()]



        query = query.filter(models.EvaluatorSection.section_id.in_(section_ids))



        



    mappings = query.all()



    results = []



    for m in mappings:



        evaluator = db.query(models.User).filter(models.User.id == m.evaluator_id).first()



        section = db.query(models.Section).filter(models.Section.id == m.section_id).first()



        results.append({



            "id": m.id,



            "evaluator_id": m.evaluator_id,



            "evaluator_name": evaluator.name if evaluator else "Unknown",



            "evaluator_email": evaluator.email if evaluator else "",



            "section_id": m.section_id,



            "section_name": section.name if section else "Unknown",



            "department": section.department if section else "General",



            "assigned_at": m.assigned_at.strftime("%d-%m-%Y | %I:%M %p IST") if m.assigned_at else ""



        })



    return results







@router.post("/evaluator-sections")



def assign_evaluator_to_section(data: EvaluatorSectionCreate, current_user: models.User = Depends(require_roles("admin", "hod")), db: Session = Depends(get_db)):



    evaluator = db.query(models.User).filter(models.User.id == data.evaluator_id).first()



    if not evaluator:



        raise HTTPException(status_code=404, detail="Evaluator user not found")



    if normalize_role(evaluator.role) != "evaluator":



        raise HTTPException(status_code=400, detail="Selected user is not an evaluator")



        



    section = db.query(models.Section).filter(models.Section.id == data.section_id).first()



    if not section:



        raise HTTPException(status_code=404, detail="Section not found")



        



    if normalize_role(current_user.role) == "hod":



        if section.department != current_user.department:



            raise HTTPException(status_code=403, detail="Cannot assign section outside your department")







    existing = db.query(models.EvaluatorSection).filter(



        models.EvaluatorSection.evaluator_id == data.evaluator_id,



        models.EvaluatorSection.section_id == data.section_id



    ).first()



    if existing:



        raise HTTPException(status_code=400, detail="Evaluator is already assigned to this section")







    new_mapping = models.EvaluatorSection(



        evaluator_id=data.evaluator_id,



        section_id=data.section_id,



        assigned_by_id=current_user.id



    )



    db.add(new_mapping)



    db.commit()



    db.refresh(new_mapping)



    return {"success": True, "message": f"Assigned {evaluator.name} to section {section.name}"}







@router.delete("/evaluator-sections/{evaluator_id}/{section_id}")



def remove_evaluator_section(evaluator_id: int, section_id: int, current_user: models.User = Depends(require_roles("admin", "hod")), db: Session = Depends(get_db)):



    mapping = db.query(models.EvaluatorSection).filter(



        models.EvaluatorSection.evaluator_id == evaluator_id,



        models.EvaluatorSection.section_id == section_id



    ).first()



    if not mapping:
        raise HTTPException(status_code=404, detail="Assignment not found")

    if normalize_role(current_user.role) == "hod":
        sec = db.query(models.Section).filter(models.Section.id == section_id).first()
        if sec and sec.department != current_user.department:
            raise HTTPException(status_code=403, detail="Cannot remove section assignment outside your department")

    db.delete(mapping)



    db.commit()



    return {"success": True, "message": "Assignment removed successfully"}







@router.get("/evaluator/sections")



def get_evaluator_own_sections(current_user: models.User = Depends(require_roles("evaluator", "admin")), db: Session = Depends(get_db)):



    user_role = normalize_role(current_user.role)



    if user_role == "admin":



        return db.query(models.Section).all()



    assigned_section_names = set(get_evaluator_assigned_section_names(current_user.id, db))
    owned_assign_ids = [
        a[0] for a in db.query(models.Assignment.id).filter(models.Assignment.creator_id == current_user.id).all()
    ]
    if owned_assign_ids:
        owned_sec_names = {
            r[0] for r in db.query(models.AssignmentSection.section_name).filter(models.AssignmentSection.assignment_id.in_(owned_assign_ids)).all()
            if r[0]
        }
        assigned_section_names |= owned_sec_names
    if not assigned_section_names:
        return []
    return db.query(models.Section).filter(models.Section.name.in_(list(assigned_section_names))).all()







@router.get("/evaluator/submissions")
def get_evaluator_submissions(
    search: Optional[str] = Query(None),
    section: Optional[str] = Query(None),
    assignment_id: Optional[int] = Query(None),
    submission_status: Optional[str] = Query(None),
    plagiarism_status: Optional[str] = Query(None),
    evaluation_status: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    sort_by: str = Query("newest"),
    paginated: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: models.User = Depends(require_roles("evaluator", "admin")),
    db: Session = Depends(get_db),
):
    """
    Authorized submissions workspace for Evaluators (and Admin preview).
    Strictly scoped to the evaluator's assigned sections. Never exposes unrelated sections or admin actions.
    Returns plain list by default for backward compatibility, or paginated envelope when paginated=true.
    """
    user_role = normalize_role(current_user.role)
    base_q = db.query(models.Upload).filter(models.Upload.is_deleted == False)

    if user_role == "admin":
        if section and section.strip():
            base_q = base_q.filter(models.Upload.section_name == section.strip())
    else:
        # Strict ownership enforcement: evaluator sees ONLY submissions for assignments they created!
        owned_assignments = db.query(models.Assignment).filter(models.Assignment.creator_id == current_user.id).all()
        owned_assign_ids = {a.id for a in owned_assignments}
        owned_section_names = {s.section_name for a in owned_assignments for s in a.sections if s.section_name}

        # Explicit check when caller specifies assignment_id to prevent ID manipulation
        if assignment_id is not None:
            target_assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
            if not target_assign:
                raise HTTPException(status_code=404, detail="Assignment not found.")
            if not is_assignment_owner(target_assign, current_user):
                raise HTTPException(
                    status_code=403,
                    detail="Access denied: only the creator/owner of this assignment or an Administrator can view its submissions."
                )

        if section and section.strip():
            req_sec = section.strip()
            if req_sec not in owned_section_names:
                raise HTTPException(status_code=403, detail="Access denied: requested section does not belong to any assignment you own.")
            base_q = base_q.filter(
                models.Upload.assignment_id.in_(list(owned_assign_ids)),
                models.Upload.section_name == req_sec,
            )
        elif not owned_assign_ids:
            if paginated:
                return {"items": [], "total": 0, "page": page, "page_size": page_size, "total_pages": 1, "summary": {"total": 0, "pending": 0, "evaluated": 0, "resubmission_requested": 0, "flagged": 0, "failed_or_pending_analysis": 0, "severity_distribution": {}, "assignments": []}}
            return []
        else:
            base_q = base_q.filter(models.Upload.assignment_id.in_(list(owned_assign_ids)))

    uploads = base_q.order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
    latest_ids = get_latest_version_ids(uploads)
    upload_ids = [u.id for u in uploads]
    eval_map = {
        e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_(upload_ids)).all()
    } if upload_ids else {}
    ref_ids = {u.reference_upload_id for u in uploads if getattr(u, "reference_upload_id", None)}
    ref_map = {
        r.id: r for r in db.query(models.Upload).filter(models.Upload.id.in_(list(ref_ids))).all()
    } if ref_ids else {}

    serialized = [
        serialize_staff_submission(u, eval_map.get(u.id), latest_ids, ref_map=ref_map, viewer_user=current_user)
        for u in uploads
    ]

    # Collect summary across the evaluator's full authorized scope before table filters
    summary_assignments_map = {}
    pending_total = 0
    evaluated_total = 0
    resub_total = 0
    flagged_total = 0
    unavailable_total = 0
    severity_dist = {"Exact (100%)": 0, "High (80-99%)": 0, "Moderate (30-79%)": 0, "Clean (<30%)": 0, "Pending/Failed": 0}
    latest_serialized = [item for item in serialized if item.get("is_latest_version", True)]
    for item in latest_serialized:
        if item["assignment_id"]:
            summary_assignments_map[item["assignment_id"]] = item["assignment_title"]
        ev_s = item["evaluation_status"]
        if ev_s == "Evaluation Completed":
            evaluated_total += 1
        elif ev_s == "Resubmission Requested":
            resub_total += 1
        else:
            pending_total += 1
        a_s = item["analysis_status"]
        sim_s = item["similarity_status"]
        if a_s != "Completed":
            unavailable_total += 1
            severity_dist["Pending/Failed"] += 1
        elif sim_s == "Exact Duplicate":
            flagged_total += 1
            severity_dist["Exact (100%)"] += 1
        elif sim_s == "Potential Match":
            flagged_total += 1
            severity_dist["High (80-99%)"] += 1
        elif sim_s == "Moderate Overlap":
            severity_dist["Moderate (30-79%)"] += 1
        else:
            severity_dist["Clean (<30%)"] += 1

    # Apply query filters on serialized authoritative rows
    filtered = serialized
    if search and search.strip():
        q = search.strip().lower()
        filtered = [
            x for x in filtered
            if q in (x.get("student_name") or "").lower()
            or q in (x.get("student_email") or "").lower()
            or q in (x.get("registration_number") or "").lower()
            or q in (x.get("file_name") or "").lower()
            or q in (x.get("assignment_title") or "").lower()
            or (x.get("assignment_id") is not None and q == str(x.get("assignment_id")))
        ]
    if assignment_id is not None:
        filtered = [x for x in filtered if x.get("assignment_id") == assignment_id]
    if submission_status and submission_status.strip():
        ss = submission_status.strip().lower()
        if ss == "resubmitted":
            filtered = [x for x in filtered if (x.get("version") or 1) > 1]
        elif ss == "late":
            filtered = [x for x in filtered if x.get("is_late")]
        elif ss == "on_time":
            filtered = [x for x in filtered if not x.get("is_late")]
        else:
            filtered = [x for x in filtered if (x.get("submission_status") or "").lower() == ss]
    if plagiarism_status and plagiarism_status.strip():
        ps = plagiarism_status.strip().lower()
        if ps == "exact":
            filtered = [x for x in filtered if x.get("analysis_status") == "Completed" and x.get("similarity_status") == "Exact Duplicate"]
        elif ps == "high":
            filtered = [x for x in filtered if x.get("analysis_status") == "Completed" and x.get("similarity_status") in ("Exact Duplicate", "Potential Match")]
        elif ps == "moderate":
            filtered = [x for x in filtered if x.get("analysis_status") == "Completed" and x.get("similarity_status") == "Moderate Overlap"]
        elif ps == "clean":
            filtered = [x for x in filtered if x.get("analysis_status") == "Completed" and x.get("similarity_status") == "Clean"]
        elif ps == "failed":
            filtered = [x for x in filtered if x.get("analysis_status") == "Analysis Failed"]
        elif ps == "pending":
            filtered = [x for x in filtered if x.get("analysis_status") in ("Pending Analysis", "Processing")]
    if evaluation_status and evaluation_status.strip():
        es = evaluation_status.strip().lower()
        if es == "pending":
            filtered = [x for x in filtered if x.get("evaluation_status") != "Evaluation Completed"]
        elif es == "evaluated":
            filtered = [x for x in filtered if x.get("evaluation_status") == "Evaluation Completed"]
        else:
            filtered = [x for x in filtered if (x.get("evaluation_status") or "").lower() == es]

    # Date filtering in IST (YYYY-MM-DD)
    if date_from and date_from.strip():
        try:
            d_from = datetime.strptime(date_from.strip(), "%Y-%m-%d").date()
            filtered = [
                x for x in filtered
                if x.get("upload_time_iso") and to_utc_aware(datetime.fromisoformat(x["upload_time_iso"].replace("Z", "+00:00"))).astimezone(IST_ZONE).date() >= d_from
            ]
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date_from format. Use YYYY-MM-DD.")
    if date_to and date_to.strip():
        try:
            d_to = datetime.strptime(date_to.strip(), "%Y-%m-%d").date()
            filtered = [
                x for x in filtered
                if x.get("upload_time_iso") and to_utc_aware(datetime.fromisoformat(x["upload_time_iso"].replace("Z", "+00:00"))).astimezone(IST_ZONE).date() <= d_to
            ]
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid date_to format. Use YYYY-MM-DD.")

    # Sorting
    sort_key = (sort_by or "newest").strip().lower()
    if sort_key == "oldest":
        filtered.sort(key=lambda x: (x.get("upload_time_iso") or "", x["id"]))
    elif sort_key == "similarity_desc":
        filtered.sort(key=lambda x: (1 if x.get("analysis_status") == "Completed" else 0, x.get("similarity_score") or -1.0, x["id"]), reverse=True)
    elif sort_key == "pending_first":
        filtered.sort(key=lambda x: (0 if x.get("evaluation_status") != "Evaluation Completed" else 1, -(x["id"])))
    elif sort_key == "evaluated":
        filtered.sort(key=lambda x: (0 if x.get("evaluation_status") == "Evaluation Completed" else 1, -(x["id"])))
    else:  # newest
        filtered.sort(key=lambda x: (x.get("upload_time_iso") or "", x["id"]), reverse=True)

    if not paginated:
        return filtered

    total = len(filtered)
    total_pages = max(1, (total + page_size - 1) // page_size)
    safe_page = min(max(1, page), total_pages)
    start = (safe_page - 1) * page_size
    page_items = filtered[start:start + page_size]

    return {
        "items": page_items,
        "total": total,
        "page": safe_page,
        "page_size": page_size,
        "total_pages": total_pages,
        "summary": {
            "total": len(latest_serialized),
            "total_all_versions": len(serialized),
            "pending": pending_total,
            "evaluated": evaluated_total,
            "resubmission_requested": resub_total,
            "flagged": flagged_total,
            "failed_or_pending_analysis": unavailable_total,
            "severity_distribution": severity_dist,
            "assignments": [{"id": aid, "title": title} for aid, title in summary_assignments_map.items()],
        },
    }


@router.get("/evaluator/submissions/{upload_id}/history")
def get_submission_history(
    upload_id: int,
    current_user: models.User = Depends(require_roles("evaluator", "hod", "faculty", "admin")),
    db: Session = Depends(get_db),
):
    """Return version lineage for an authorized submission (strictly scoped to same student & assignment)."""
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Submission not found.")
    if not check_upload_staff_access(upload, current_user, db):
        raise HTTPException(status_code=403, detail="Access denied: submission is outside your authorized scope.")

    if upload.assignment_id is not None:
        versions = (
            db.query(models.Upload)
            .filter(
                models.Upload.user_id == upload.user_id,
                models.Upload.assignment_id == upload.assignment_id,
                models.Upload.is_deleted == False,
            )
            .order_by(models.Upload.version.desc(), models.Upload.id.desc())
            .all()
        )
    else:
        # Trace parent_upload_id chain for non-assignment uploads
        root = upload
        seen = {root.id}
        while root.parent_upload_id and root.parent_upload_id not in seen:
            parent = db.query(models.Upload).filter(models.Upload.id == root.parent_upload_id, models.Upload.is_deleted == False).first()
            if not parent:
                break
            root = parent
            seen.add(root.id)
        chain_ids = [root.id]
        queue = [root.id]
        while queue:
            cur = queue.pop(0)
            children = db.query(models.Upload).filter(models.Upload.parent_upload_id == cur, models.Upload.is_deleted == False).all()
            for ch in children:
                if ch.id not in chain_ids:
                    chain_ids.append(ch.id)
                    queue.append(ch.id)
        versions = (
            db.query(models.Upload)
            .filter(models.Upload.id.in_(chain_ids))
            .order_by(models.Upload.version.desc(), models.Upload.id.desc())
            .all()
        )

    latest_ids = get_latest_version_ids(versions)
    v_ids = [v.id for v in versions]
    eval_map = {
        e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_(v_ids)).all()
    } if v_ids else {}
    return {
        "upload_id": upload.id,
        "assignment_id": upload.assignment_id,
        "student_name": upload.owner.name if upload.owner else "Unknown",
        "versions": [serialize_staff_submission(v, eval_map.get(v.id), latest_ids, viewer_user=current_user) for v in versions],
    }


# --- HOD Department & Section Analytics ---







@router.get("/hod/analytics")
def get_hod_analytics(current_user: models.User = Depends(require_roles("hod", "admin")), db: Session = Depends(get_db)):
    dept = current_user.department or "Computer Science"
    user_role = normalize_role(current_user.role)

    if user_role == "admin":
        sections = db.query(models.Section).all()
        students_query = db.query(models.User).filter(models.User.role.in_(["student", "user"]), models.User.is_deleted == False, models.User.is_active == True)
        evaluators_query = db.query(models.User).filter(models.User.role.in_(["evaluator", "teacher"]), models.User.is_deleted == False, models.User.is_active == True)
        uploads = db.query(models.Upload).filter(models.Upload.is_deleted == False).all()
    else:
        sections = db.query(models.Section).filter(models.Section.department == dept).all()
        students_query = db.query(models.User).filter(models.User.role.in_(["student", "user"]), models.User.department == dept, models.User.is_deleted == False, models.User.is_active == True)
        evaluators_query = db.query(models.User).filter(models.User.role.in_(["evaluator", "teacher"]), models.User.department == dept, models.User.is_deleted == False, models.User.is_active == True)
        section_names = [s.name for s in sections]
        uploads = db.query(models.Upload).filter(models.Upload.section_name.in_(section_names), models.Upload.is_deleted == False).all() if section_names else []

    total_students = students_query.count()
    total_evaluators = evaluators_query.count()
    latest_ids = get_latest_version_ids(uploads)
    latest_uploads = [u for u in uploads if u.id in latest_ids]

    total_submissions = len(latest_uploads)
    completed_scores = []
    high_similarity_count = 0
    pending_analysis_count = 0
    analysis_failed_count = 0
    for u in latest_uploads:
        st = derive_submission_statuses(u, None)
        if st["analysis_status"] == "Analysis Failed":
            analysis_failed_count += 1
        elif st["analysis_status"] != "Completed":
            pending_analysis_count += 1
        else:
            completed_scores.append(st["similarity_score"] or 0.0)
            if st["similarity_status"] in ("Exact Duplicate", "Potential Match"):
                high_similarity_count += 1

    avg_similarity = round(sum(completed_scores) / len(completed_scores), 1) if completed_scores else None

    latest_upload_ids = [u.id for u in latest_uploads]
    evaluations = db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_(latest_upload_ids)).all() if latest_upload_ids else []
    eval_by_upload = {e.upload_id: e for e in evaluations}
    completed_evals = sum(1 for e in evaluations if e.status == "Evaluation Completed")
    resub_evals = sum(1 for e in evaluations if e.status == "Resubmission Requested")
    pending_evals = max(0, total_submissions - completed_evals)

    section_stats = []
    for s in sections:
        sec_uploads = [u for u in latest_uploads if u.section_name == s.name]
        sec_upload_ids = {u.id for u in sec_uploads}
        sec_evals = [e for e in evaluations if e.upload_id in sec_upload_ids]
        sec_completed = sum(1 for e in sec_evals if e.status == "Evaluation Completed")
        sec_scores = []
        for u in sec_uploads:
            st = derive_submission_statuses(u, None)
            if st["analysis_status"] == "Completed":
                sec_scores.append(st["similarity_score"] or 0.0)
        sec_avg_sim = round(sum(sec_scores) / len(sec_scores), 1) if sec_scores else None
        section_stats.append({
            "section_id": s.id,
            "section_name": s.name,
            "department": s.department,
            "total_submissions": len(sec_uploads),
            "completed_evaluations": sec_completed,
            "pending_evaluations": max(0, len(sec_uploads) - sec_completed),
            "average_similarity": sec_avg_sim,
        })

    evaluators = evaluators_query.all()
    evaluator_workload = []
    for ev in evaluators:
        owned_assigns = db.query(models.Assignment).filter(models.Assignment.creator_id == ev.id).all()
        owned_assign_ids = {a.id for a in owned_assigns}
        assigned_sec_names = sorted(set(get_evaluator_assigned_section_names(ev.id, db)) | {
            s.section_name for a in owned_assigns for s in a.sections if s.section_name
        })
        # Strictly credit submissions from evaluator's OWNED assignments (matching strict ownership policy)
        ev_uploads = [u for u in latest_uploads if u.assignment_id in owned_assign_ids]
        ev_completed = sum(1 for u in ev_uploads if (eval_by_upload.get(u.id) and eval_by_upload[u.id].status == "Evaluation Completed"))
        ev_resub = sum(1 for u in ev_uploads if (eval_by_upload.get(u.id) and eval_by_upload[u.id].status == "Resubmission Requested"))
        evaluator_workload.append({
            "evaluator_id": ev.id,
            "evaluator_name": ev.name,
            "evaluator_email": ev.email,
            "assigned_sections": assigned_sec_names,
            "owned_assignments_count": len(owned_assign_ids),
            "total_submissions": len(ev_uploads),
            "completed": ev_completed,
            "resubmission_requested": ev_resub,
            "pending": max(0, len(ev_uploads) - ev_completed),
        })

    return {
        "department": dept,
        "total_students": total_students,
        "total_evaluators": total_evaluators,
        "total_sections": len(sections),
        "total_submissions": total_submissions,
        "completed_evaluations": completed_evals,
        "resubmission_requested_count": resub_evals,
        "pending_evaluations": pending_evals,
        "average_similarity": avg_similarity,
        "high_similarity_count": high_similarity_count,
        "pending_analysis_count": pending_analysis_count,
        "analysis_failed_count": analysis_failed_count,
        "section_stats": section_stats,
        "evaluator_workload": evaluator_workload,
    }


@router.get("/hod/submissions")
def get_hod_submissions(current_user: models.User = Depends(require_roles("hod", "admin")), db: Session = Depends(get_db)):
    dept = current_user.department or "Computer Science"
    user_role = normalize_role(current_user.role)
    base_q = db.query(models.Upload).filter(models.Upload.is_deleted == False)
    if user_role == "admin":
        uploads = base_q.order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
    else:
        sections = db.query(models.Section).filter(models.Section.department == dept).all()
        section_names = [s.name for s in sections]
        uploads = base_q.filter(models.Upload.section_name.in_(section_names)).order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all() if section_names else []

    latest_ids = get_latest_version_ids(uploads)
    eval_map = {
        e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_([u.id for u in uploads])).all()
    } if uploads else {}
    ref_ids = {u.reference_upload_id for u in uploads if getattr(u, "reference_upload_id", None)}
    ref_map = {
        r.id: r for r in db.query(models.Upload).filter(models.Upload.id.in_(list(ref_ids))).all()
    } if ref_ids else {}
    return [serialize_staff_submission(u, eval_map.get(u.id), latest_ids, ref_map=ref_map, viewer_user=current_user) for u in uploads]


# --- Academic Evaluation Workflow Endpoints ---







@router.get("/evaluations/{upload_id}")
def get_evaluation(upload_id: int, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")

    if not check_upload_staff_access(upload, current_user, db):
        raise HTTPException(status_code=403, detail="Access denied")

    can_eval, _ = can_evaluate_upload(upload, current_user, db)
    owner_id = upload.assignment.creator_id if upload.assignment else None
    is_owner = bool(upload.assignment and is_assignment_owner(upload.assignment, current_user))
    eval_record = db.query(models.Evaluation).filter(models.Evaluation.upload_id == upload_id).first()
    default_max = upload.assignment.max_marks if upload.assignment else 100.0
    if not eval_record:
        return {
            "upload_id": upload_id,
            "status": "Pending Evaluation",
            "marks": None,
            "max_marks": default_max,
            "decision": None,
            "comments": None,
            "evaluator_name": None,
            "updated_at": None,
            "can_evaluate": can_eval,
            "assignment_owner_id": owner_id,
            "is_assignment_owner": is_owner,
        }

    evaluator = db.query(models.User).filter(models.User.id == eval_record.evaluator_id).first() if eval_record.evaluator_id else None
    return {
        "upload_id": upload_id,
        "status": eval_record.status,
        "marks": eval_record.marks,
        "max_marks": eval_record.max_marks if eval_record.max_marks is not None else default_max,
        "decision": eval_record.decision,
        "comments": eval_record.comments,
        "evaluator_name": evaluator.name if evaluator else "Staff Evaluator",
        "updated_at": format_datetime_ist(eval_record.updated_at or eval_record.created_at),
        "updated_at_iso": to_utc_iso(eval_record.updated_at or eval_record.created_at),
        "can_evaluate": can_eval,
        "assignment_owner_id": owner_id,
        "is_assignment_owner": is_owner,
    }


@router.post("/evaluations/{upload_id}")
def submit_evaluation(upload_id: int, data: EvaluationSubmit, current_user: models.User = Depends(require_roles("evaluator", "hod", "admin", "faculty")), db: Session = Depends(get_db)):
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")

    can_eval, eval_err = can_evaluate_upload(upload, current_user, db)
    if not can_eval:
        raise HTTPException(status_code=403, detail=eval_err)

    user_role = normalize_role(current_user.role)
    existing_eval = db.query(models.Evaluation).filter(models.Evaluation.upload_id == upload_id).first()

    # For non-assignment legacy uploads, faculty still cannot assign final marks
    if user_role == "faculty" and upload.assignment_id is None:
        if existing_eval and existing_eval.marks is not None and data.marks is not None and data.marks != existing_eval.marks:
            raise HTTPException(status_code=403, detail="Faculty cannot override evaluator marks. You may submit remarks and recommendations in comments.")
        if (not existing_eval or existing_eval.marks is None) and data.marks is not None:
            raise HTTPException(status_code=403, detail="Faculty cannot assign final marks. You may submit remarks and recommendations in comments.")

    default_max = upload.assignment.max_marks if (upload.assignment and upload.assignment.max_marks) else 100.0
    max_m = float(data.max_marks) if data.max_marks is not None else float(default_max)
    if max_m <= 0:
        raise HTTPException(status_code=400, detail="Maximum marks must be greater than zero.")
    if upload.assignment and upload.assignment.max_marks and max_m > upload.assignment.max_marks:
        max_m = float(upload.assignment.max_marks)

    if data.marks is not None and (data.marks < 0 or data.marks > max_m):
        raise HTTPException(status_code=400, detail=f"Marks must be between 0 and {max_m}")

    normalized_status = normalize_evaluation_status(data.status)
    if normalized_status not in VALID_EVALUATION_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid evaluation status '{data.status}'. Allowed: {sorted(VALID_EVALUATION_STATUSES)}"
        )

    # Prevent accidental Pending Evaluation when marks are explicitly saved
    final_marks = data.marks if data.marks is not None else (existing_eval.marks if existing_eval else None)
    if final_marks is not None and normalized_status in ("Pending Evaluation", "Ready for Review"):
        if data.decision == "Needs Revision":
            normalized_status = "Resubmission Requested"
        else:
            normalized_status = "Evaluation Completed"

    now_utc = datetime.now(timezone.utc)
    try:
        if not existing_eval:
            eval_record = models.Evaluation(
                upload_id=upload_id,
                evaluator_id=current_user.id,
                marks=data.marks,
                max_marks=max_m,
                status=normalized_status,
                decision=data.decision,
                comments=data.comments,
                created_at=now_utc,
                updated_at=now_utc,
            )
            db.add(eval_record)
        else:
            eval_record = existing_eval
            eval_record.evaluator_id = current_user.id
            if data.marks is not None:
                eval_record.marks = data.marks
            eval_record.max_marks = max_m
            eval_record.status = normalized_status
            eval_record.decision = data.decision
            eval_record.comments = data.comments
            eval_record.updated_at = now_utc

        db.commit()
        db.refresh(eval_record)
    except Exception as e:
        db.rollback()
        logger.exception(f"Database failure saving evaluation for upload {upload_id}: {e}")
        raise HTTPException(status_code=500, detail="Database error: could not save evaluation record.")

    # Notify student on evaluation completion or resubmission request
    if normalized_status in ("Evaluation Completed", "Resubmission Requested", "Requires Further Review") or data.decision == "Needs Revision":
        try:
            is_resub = normalized_status == "Resubmission Requested" or data.decision == "Needs Revision"
            notif_title = (
                f"Resubmission Requested: {upload.assignment_title or upload.file_name}"
                if is_resub else
                f"Evaluation Completed: {upload.assignment_title or upload.file_name}"
            )
            notif_msg = (
                f"Your evaluator requested a revision for '{upload.assignment_title or upload.file_name}'. Feedback: {data.comments or 'Please check your dashboard.'}"
                if is_resub else
                f"Your submission '{upload.assignment_title or upload.file_name}' has been evaluated ({eval_record.marks if eval_record.marks is not None else 'Reviewed'} / {eval_record.max_marks})."
            )
            notification_service.create_notification(
                db=db,
                user_id=upload.user_id,
                title=notif_title,
                message=notif_msg,
                type="resubmission_requested" if is_resub else "evaluation_completed",
                link="/user-dashboard",
                send_email_notification=True,
            )
        except Exception as e:
            logger.warning(f"Could not send evaluation notification: {e}")

    statuses = derive_submission_statuses(upload, eval_record)
    sub_base = "Resubmitted" if (upload.version or 1) > 1 else "Submitted"
    combined_status = (
        f"{sub_base} — Evaluated" if normalized_status == "Evaluation Completed"
        else f"{sub_base} — {normalized_status}"
    )
    ev_ts = eval_record.updated_at or eval_record.created_at
    return {
        "success": True,
        "message": "Evaluation saved successfully",
        "evaluation": {
            "upload_id": upload_id,
            "status": eval_record.status,
            "evaluation_status": statuses["evaluation_status"],
            "submission_status": statuses["submission_status"],
            "combined_status": combined_status,
            "marks": eval_record.marks,
            "max_marks": eval_record.max_marks,
            "decision": eval_record.decision,
            "comments": eval_record.comments,
            "evaluator_id": current_user.id,
            "evaluator_name": current_user.name,
            "evaluated_at": format_datetime_ist(ev_ts),
            "evaluated_at_iso": to_utc_iso(ev_ts),
        }
    }


# --- Comparison & Highlights with Scoped Authorization ---







@router.get("/compare/{upload_id}")
def compare_uploads(
    upload_id: int,
    current_user: models.User = Depends(require_roles("admin", "hod", "evaluator", "faculty")),
    db: Session = Depends(get_db)
):
    """
    Authoritative document comparison endpoint.
    Reads from the single authoritative comparison snapshot and never invents Clean (0%) for failed/pending analysis.
    """
    upload = db.query(models.Upload).filter(
        models.Upload.id == upload_id,
        models.Upload.is_deleted == False
    ).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found or has been deleted.")

    if not check_upload_staff_access(upload, current_user, db):
        raise HTTPException(status_code=403, detail="Access denied: upload is outside your department/assigned sections")

    owner = upload.owner
    assign_obj = upload.assignment
    upload_pages = upload.metadata_json.get("pages_text", []) if isinstance(upload.metadata_json, dict) else []
    analysis_status = get_authoritative_analysis_status(upload)
    max_marks = assign_obj.max_marks if assign_obj else 100.0

    base_uploaded_doc = {
        "id": upload.id,
        "file_name": upload.file_name,
        "file_type": upload.file_type,
        "section_name": upload.section_name or (owner.section_name if owner else None) or "N/A",
        "assignment_id": upload.assignment_id,
        "assignment_title": upload.assignment_title or (assign_obj.title if assign_obj else None) or "N/A",
        "upload_time": format_datetime_ist(upload.upload_time),
        "upload_time_iso": to_utc_iso(upload.upload_time),
        "uploaded_by_name": owner.name if owner else "N/A",
        "student_name": owner.name if owner else "N/A",
        "uploaded_by_email": owner.email if owner else "N/A",
        "assignment_owner_id": assign_obj.creator_id if assign_obj else None,
        "can_evaluate": can_evaluate_upload(upload, current_user, db)[0],
        "max_marks": max_marks,
    }

    # Explicit non-Clean response for Analysis Failed or Pending Analysis
    if analysis_status in ("Analysis Failed", "Pending Analysis", "Processing"):
        err_msg = (upload.metadata_json or {}).get("analysis_error") if isinstance(upload.metadata_json, dict) else None
        status_note = (
            f"Analysis failed: {err_msg or 'An unexpected error occurred during processing.'} Reprocess to retry."
            if analysis_status == "Analysis Failed" else
            "Plagiarism analysis is currently pending or in progress."
        )
        return {
            "upload_id": upload.id,
            "reference_upload_id": None,
            "comparison_id": f"comp_{analysis_status.lower().replace(' ', '_')}_{upload.id}",
            "direction": "UNAVAILABLE",
            "analysis_status": analysis_status,
            "similarity_status": analysis_status,
            "overall_similarity": None,
            "duplicate_type": analysis_status,
            "exact_hash_match": False,
            "detection_method": analysis_status.lower().replace(" ", "_"),
            "evidence_count": 0,
            "comparison_timestamp": format_datetime_ist(getattr(upload, "comparison_timestamp", None)) if getattr(upload, "comparison_timestamp", None) else None,
            "uploaded_document": base_uploaded_doc,
            "reference_document": None,
            "uploaded_highlighted": [],
            "matched_highlighted": [],
            "ai_summary": {
                "copied": [],
                "similar": [],
                "unique": [],
                "notes": status_note,
            },
            "page_heatmap": [],
            "breakdown": {
                "Exact Match": -1.0,
                "Normalized Content": -1.0,
                "Lexical Similarity": -1.0,
                "Semantic Similarity": -1.0,
                "Sentence Similarity": -1.0,
                "Paragraph Similarity": -1.0,
            },
            "match_statistics": {
                "Total Sentences": 0,
                "Matched Sentences": 0,
                "Total Paragraphs": 0,
                "Matched Paragraphs": 0,
                "Total Pages": len(upload_pages) if upload_pages else 1,
                "Matched Pages": 0,
            },
            "evidence_records": [],
        }

    # Resolve authoritative predecessor reference
    matched_upload = None
    is_hash_exact = bool(getattr(upload, "exact_hash_match", False))
    ref_id = getattr(upload, "reference_upload_id", None)
    if ref_id:
        cand = db.query(models.Upload).filter(models.Upload.id == ref_id).first()
        if is_eligible_predecessor(cand, upload):
            matched_upload = cand
            if upload.hash and matched_upload.hash and upload.hash == matched_upload.hash:
                is_hash_exact = True

    if not matched_upload and (upload.similarity_score is not None and upload.similarity_score >= MODERATE_SIMILARITY_THRESHOLD or upload.duplicate_type):
        cand, cand_exact, _ = resolve_authoritative_reference(upload, db)
        if cand:
            matched_upload = cand
            is_hash_exact = cand_exact

    if not matched_upload:
        return {
            "upload_id": upload.id,
            "reference_upload_id": None,
            "comparison_id": f"comp_clean_{upload.id}",
            "direction": "ORIGINAL_SUBMISSION",
            "analysis_status": "Completed",
            "similarity_status": "Clean",
            "overall_similarity": 0.0,
            "duplicate_type": "Clean",
            "exact_hash_match": False,
            "detection_method": "clean_verified",
            "evidence_count": 0,
            "comparison_timestamp": format_datetime_ist(getattr(upload, "comparison_timestamp", None) or upload.upload_time),
            "uploaded_document": base_uploaded_doc,
            "reference_document": None,
            "uploaded_highlighted": [],
            "matched_highlighted": [],
            "ai_summary": {
                "copied": [],
                "similar": [],
                "unique": ["All content in this submission is original. No matching predecessor exists in the repository."],
                "notes": "Verified Clean: Analysis completed. No qualifying duplicate predecessor was detected.",
            },
            "page_heatmap": [],
            "breakdown": {
                "Exact Match": 0.0,
                "Normalized Content": 0.0,
                "Lexical Similarity": 0.0,
                "Semantic Similarity": -1.0,
                "Sentence Similarity": 0.0,
                "Paragraph Similarity": 0.0,
            },
            "match_statistics": {
                "Total Sentences": 0,
                "Matched Sentences": 0,
                "Total Paragraphs": 0,
                "Matched Paragraphs": 0,
                "Total Pages": len(upload_pages) if upload_pages else 1,
                "Matched Pages": 0,
            },
            "evidence_records": [],
        }

    # Authoritative comparison against genuine historical predecessor
    matched_owner = matched_upload.owner
    matched_pages = matched_upload.metadata_json.get("pages_text", []) if isinstance(matched_upload.metadata_json, dict) else []
    hashes_identical = bool(upload.hash and matched_upload.hash and upload.hash == matched_upload.hash and upload.id != matched_upload.id)
    is_file_exact = hashes_identical or is_hash_exact

    if upload.file_type and "image" in upload.file_type.lower() and not is_file_exact:
        phash_a = (upload.metadata_json or {}).get("phash") if isinstance(upload.metadata_json, dict) else None
        phash_b = (matched_upload.metadata_json or {}).get("phash") if isinstance(matched_upload.metadata_json, dict) else None
        sim_val = calculate_phash_similarity(phash_a, phash_b) if (phash_a and phash_b) else float(upload.similarity_score or 0.0)
        sim_status, dup_type = classify_similarity(sim_val, exact_hash_match=False, analysis_status="Completed")
        return {
            "upload_id": upload.id,
            "reference_upload_id": matched_upload.id,
            "comparison_id": f"comp_{upload.id}_{matched_upload.id}",
            "direction": "NEW_SUBMISSION -> EXISTING_REFERENCE",
            "analysis_status": "Completed",
            "similarity_status": sim_status,
            "overall_similarity": round(sim_val, 2),
            "duplicate_type": dup_type or sim_status,
            "exact_hash_match": False,
            "detection_method": "image_phash",
            "evidence_count": 0,
            "comparison_timestamp": format_datetime_ist(getattr(upload, "comparison_timestamp", None) or upload.upload_time),
            "uploaded_document": base_uploaded_doc,
            "reference_document": {
                "id": matched_upload.id,
                "file_name": matched_upload.file_name,
                "section_name": matched_upload.section_name or (matched_owner.section_name if matched_owner else None) or "N/A",
                "assignment_title": matched_upload.assignment_title or (matched_upload.assignment.title if matched_upload.assignment else None) or "N/A",
                "matched_student": matched_owner.name if matched_owner else "Historical Reference",
                "student_email": matched_owner.email if matched_owner else "N/A",
                "upload_time": format_datetime_ist(matched_upload.upload_time),
            },
            "uploaded_highlighted": [],
            "matched_highlighted": [],
            "ai_summary": {"copied": [], "similar": ["Image perceptual hash match"], "unique": []},
            "page_heatmap": [],
            "breakdown": {
                "Exact Match": 0.0,
                "Normalized Content": round(sim_val, 2),
                "Lexical Similarity": -1.0,
                "Semantic Similarity": -1.0,
                "Sentence Similarity": -1.0,
                "Paragraph Similarity": -1.0,
            },
            "match_statistics": {
                "Total Sentences": 0,
                "Matched Sentences": 0,
                "Total Paragraphs": 0,
                "Matched Paragraphs": 0,
                "Total Pages": 1,
                "Matched Pages": 1 if sim_val >= HIGH_SIMILARITY_THRESHOLD else 0,
            },
            "evidence_records": [],
        }

    comparison_data = compare_texts(
        upload.extracted_text or "",
        matched_upload.extracted_text or "",
        upload_pages=upload_pages,
        matched_pages=matched_pages,
        is_file_exact=is_file_exact,
    )

    computed_similarity = comparison_data.get("overall_similarity")
    if is_file_exact:
        authoritative_similarity = 100.0
        detection_method = "exact_hash" if hashes_identical else "exact_content"
    elif upload.similarity_score is not None and upload.reference_upload_id == matched_upload.id:
        authoritative_similarity = round(float(upload.similarity_score), 2)
        detection_method = getattr(upload, "detection_method", None) or comparison_data.get("detection_method", "hybrid_st_tfidf")
    else:
        authoritative_similarity = round(float(computed_similarity or 0.0), 2)
        detection_method = comparison_data.get("detection_method", "hybrid_st_tfidf")

    sim_status, dup_type = classify_similarity(authoritative_similarity, exact_hash_match=hashes_identical, analysis_status="Completed")
    ev_records = comparison_data.get("evidence_records", []) or []

    # Persist evidence records only if missing for this authoritative match
    try:
        existing_ev_count = db.query(models.SubmissionEvidence).filter(
            models.SubmissionEvidence.upload_id == upload.id,
            models.SubmissionEvidence.reference_upload_id == matched_upload.id,
        ).count()
        if existing_ev_count == 0 and ev_records:
            for ev in ev_records:
                db.add(models.SubmissionEvidence(
                    upload_id=upload.id,
                    reference_upload_id=matched_upload.id,
                    matched_sentence=ev.get("matched_sentence"),
                    reference_sentence=ev.get("reference_sentence"),
                    uploaded_page=ev.get("uploaded_page"),
                    reference_page=ev.get("reference_page"),
                    start_offset=ev.get("start_offset"),
                    end_offset=ev.get("end_offset"),
                    ref_start_offset=ev.get("ref_start_offset"),
                    ref_end_offset=ev.get("ref_end_offset"),
                    sentence_index=ev.get("sentence_index"),
                    paragraph_index=ev.get("paragraph_index"),
                    match_type=ev.get("match_type"),
                    similarity_score=ev.get("score"),
                    color=ev.get("color", "red"),
                    location_status=ev.get("location_status", "mapped"),
                ))
            db.commit()
    except Exception:
        db.rollback()

    return {
        "upload_id": upload.id,
        "reference_upload_id": matched_upload.id,
        "comparison_id": f"comp_{upload.id}_{matched_upload.id}",
        "direction": "NEW_SUBMISSION -> EXISTING_REFERENCE",
        "analysis_status": "Completed",
        "similarity_status": sim_status,
        "overall_similarity": authoritative_similarity,
        "duplicate_type": dup_type or sim_status,
        "exact_hash_match": hashes_identical,
        "detection_method": detection_method,
        "evidence_count": len(ev_records),
        "comparison_timestamp": format_datetime_ist(getattr(upload, "comparison_timestamp", None) or upload.upload_time),
        "uploaded_document": base_uploaded_doc,
        "reference_document": {
            "id": matched_upload.id,
            "file_name": matched_upload.file_name,
            "section_name": matched_upload.section_name or (matched_owner.section_name if matched_owner else None) or "N/A",
            "assignment_title": matched_upload.assignment_title or (matched_upload.assignment.title if matched_upload.assignment else None) or "N/A",
            "matched_student": matched_owner.name if matched_owner else (upload.matched_student or "Historical Reference"),
            "student_email": matched_owner.email if matched_owner else "N/A",
            "upload_time": format_datetime_ist(matched_upload.upload_time),
        },
        "uploaded_highlighted": comparison_data["uploaded_highlighted"],
        "matched_highlighted": comparison_data["matched_highlighted"],
        "ai_summary": comparison_data.get("ai_summary", {}),
        "page_heatmap": comparison_data.get("page_heatmap", []),
        "breakdown": comparison_data.get("breakdown", {}),
        "match_statistics": comparison_data.get("match_statistics", {}),
        "evidence_records": ev_records,
    }


_HIGHLIGHT_PDF_CACHE: "OrderedDict[tuple, tuple[bytes, int, bool]]" = OrderedDict()
_HIGHLIGHT_PDF_CACHE_LOCK = threading.Lock()
_HIGHLIGHT_PDF_CACHE_MAX = 16


def _detect_doc_format(upload: models.Upload, resolved_path: Optional[str]) -> str:
    name_lower = (upload.file_name or "").lower()
    path_lower = (resolved_path or "").lower()
    mime_lower = (upload.file_type or "").lower()
    if path_lower.endswith(".pdf") or name_lower.endswith(".pdf") or "pdf" in mime_lower:
        return "pdf"
    if path_lower.endswith(".docx") or name_lower.endswith(".docx") or "wordprocessingml" in mime_lower:
        return "docx"
    if path_lower.endswith(".txt") or name_lower.endswith(".txt") or mime_lower.startswith("text/"):
        return "txt"
    if any(name_lower.endswith(ext) or path_lower.endswith(ext) for ext in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")) or mime_lower.startswith("image/"):
        return "image"
    return "unsupported"


def _resolve_comparison_pair(
    upload_id: int,
    target_type: str,
    current_user: models.User,
    db: Session,
):
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found or has been deleted.")
    if not check_upload_staff_access(upload, current_user, db):
        raise HTTPException(status_code=403, detail="Access denied: upload is outside your authorized scope.")

    matched_upload = None
    ref_id = getattr(upload, "reference_upload_id", None)
    if ref_id:
        cand = db.query(models.Upload).filter(models.Upload.id == ref_id).first()
        if is_eligible_predecessor(cand, upload):
            matched_upload = cand
    if not matched_upload and get_authoritative_analysis_status(upload) == "Completed":
        cand, _, _ = resolve_authoritative_reference(upload, db)
        if cand:
            matched_upload = cand

    target_upload = upload if target_type == "uploaded" else matched_upload
    if not target_upload:
        raise HTTPException(status_code=404, detail="Reference document not found for this comparison.")
    return upload, matched_upload, target_upload


def _get_or_build_highlighted_pdf(
    upload: models.Upload,
    matched_upload: Optional[models.Upload],
    target_upload: models.Upload,
    target_path: str,
    target_type: str,
    db: Session,
) -> tuple[bytes, int, bool]:
    """Return (pdf_bytes, highlight_count, highlighting_applied) from bounded LRU cache. Never mutates disk."""
    from highlighter import annotate_pdf_with_evidence
    import fitz

    mtime = 0
    try:
        mtime = int(os.path.getmtime(target_path))
    except Exception:
        pass
    cache_key = (
        upload.id,
        matched_upload.id if matched_upload else None,
        target_upload.id,
        target_type,
        mtime,
    )
    with _HIGHLIGHT_PDF_CACHE_LOCK:
        cached = _HIGHLIGHT_PDF_CACHE.get(cache_key)
        if cached is not None:
            _HIGHLIGHT_PDF_CACHE.move_to_end(cache_key)
            return cached

    # Validate the PDF can actually be opened before running annotation
    try:
        probe = fitz.open(target_path)
        if probe.page_count <= 0:
            probe.close()
            raise ValueError("PDF contains zero pages.")
        probe.close()
    except Exception as e:
        logger.warning(f"Corrupted or unreadable PDF {target_upload.id}: {e}")
        raise HTTPException(status_code=422, detail="Document file is corrupted or unreadable as a PDF.")

    evidence_records = []
    if matched_upload:
        persisted = (
            db.query(models.SubmissionEvidence)
            .filter(
                models.SubmissionEvidence.upload_id == upload.id,
                models.SubmissionEvidence.reference_upload_id == matched_upload.id,
            )
            .all()
        )
        if persisted:
            evidence_records = [
                {
                    "matched_sentence": ev.matched_sentence,
                    "reference_sentence": ev.reference_sentence,
                    "uploaded_page": ev.uploaded_page,
                    "reference_page": ev.reference_page,
                    "score": ev.similarity_score if ev.similarity_score is not None else 1.0,
                    "match_type": ev.match_type or "Match",
                    "color": ev.color or "red",
                }
                for ev in persisted
            ]
        else:
            original_text = upload.extracted_text or ""
            matched_text = matched_upload.extracted_text or ""
            upload_pages = upload.metadata_json.get("pages_text", []) if isinstance(upload.metadata_json, dict) else []
            matched_pages = matched_upload.metadata_json.get("pages_text", []) if isinstance(matched_upload.metadata_json, dict) else []
            is_exact = bool(getattr(upload, "exact_hash_match", False)) or bool(
                upload.hash and matched_upload.hash and upload.hash == matched_upload.hash
            )
            comparison_data = compare_texts(original_text, matched_text, upload_pages, matched_pages, is_file_exact=is_exact)
            evidence_records = comparison_data.get("evidence_records", [])

    highlighting_applied = False
    if evidence_records:
        try:
            pdf_bytes = annotate_pdf_with_evidence(target_path, evidence_records, target_type=target_type)
            highlighting_applied = True
        except Exception as e:
            logger.warning(f"PDF annotation fallback for upload {upload.id}: {e}")
            with open(target_path, "rb") as f:
                pdf_bytes = f.read()
    else:
        with open(target_path, "rb") as f:
            pdf_bytes = f.read()

    result = (pdf_bytes, len(evidence_records), highlighting_applied)
    with _HIGHLIGHT_PDF_CACHE_LOCK:
        _HIGHLIGHT_PDF_CACHE[cache_key] = result
        _HIGHLIGHT_PDF_CACHE.move_to_end(cache_key)
        while len(_HIGHLIGHT_PDF_CACHE) > _HIGHLIGHT_PDF_CACHE_MAX:
            _HIGHLIGHT_PDF_CACHE.popitem(last=False)
    return result


@router.get("/admin/download/highlighted/{upload_id}")
def download_highlighted_pdf(
    upload_id: int,
    type: str = "uploaded",
    current_user: models.User = Depends(require_roles("admin", "hod", "evaluator", "faculty")),
    db: Session = Depends(get_db)
):
    safe_type = "matched" if type == "matched" else "uploaded"
    upload, matched_upload, target_upload = _resolve_comparison_pair(upload_id, safe_type, current_user, db)
    target_path = resolve_upload_file_path(target_upload.file_path)
    if not target_path:
        raise HTTPException(status_code=404, detail="Target document file is missing from storage.")
    if _detect_doc_format(target_upload, target_path) != "pdf":
        raise HTTPException(status_code=415, detail="Highlighted PDF preview is only available for PDF documents.")

    pdf_bytes, _, _ = _get_or_build_highlighted_pdf(upload, matched_upload, target_upload, target_path, safe_type, db)
    safe_name = os.path.basename(target_upload.file_name or "document.pdf").replace('"', "")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="highlighted_{safe_name}"',
            "Cache-Control": "private, max-age=120",
        },
    )


@router.get("/documents/{upload_id}/pages")
def get_document_pages_info(
    upload_id: int,
    comparison_upload_id: Optional[int] = Query(None),
    target_type: str = Query("uploaded"),
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return page count, dimensions, and highlighting status for Split Document Viewer."""
    import fitz

    user_role = normalize_role(current_user.role)
    safe_type = "matched" if target_type == "matched" else "uploaded"
    matched_upload = None
    comp_upload = None

    if comparison_upload_id is not None:
        if user_role == "student":
            raise HTTPException(status_code=403, detail="Access denied: comparison previews are restricted to academic staff.")
        comp_upload, matched_upload, target_upload = _resolve_comparison_pair(comparison_upload_id, safe_type, current_user, db)
        if safe_type == "uploaded" and target_upload.id != upload_id:
            raise HTTPException(status_code=400, detail="Mismatched upload_id for comparison preview.")
    else:
        target_upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
        if not target_upload:
            raise HTTPException(status_code=404, detail="Document not found.")
        if not check_upload_staff_access(target_upload, current_user, db, allow_referenced=True):
            raise HTTPException(status_code=403, detail="Access denied: document is outside your authorized scope.")

    resolved_path = resolve_upload_file_path(target_upload.file_path)
    doc_fmt = _detect_doc_format(target_upload, resolved_path)
    if not resolved_path:
        raise HTTPException(status_code=404, detail="Original document file is missing from storage.")

    if doc_fmt != "pdf":
        notice = (
            "Perceptual image document — inline text highlighting is unavailable."
            if doc_fmt == "image" else
            "Text/DOCX document — rendered using extracted content preview."
            if doc_fmt in ("docx", "txt") else
            "Preview is unavailable for this file format. You can download the original file."
        )
        return {
            "upload_id": target_upload.id,
            "file_name": target_upload.file_name,
            "file_type": target_upload.file_type,
            "format": doc_fmt,
            "total_pages": 1,
            "dimensions": [],
            "highlighting_supported": doc_fmt in ("docx", "txt") and bool(matched_upload),
            "highlight_count": 0,
            "notice": notice,
        }

    highlight_count = 0
    highlighting_applied = False
    if comp_upload is not None:
        pdf_bytes, highlight_count, highlighting_applied = _get_or_build_highlighted_pdf(
            comp_upload, matched_upload, target_upload, resolved_path, safe_type, db
        )
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    else:
        try:
            doc = fitz.open(resolved_path)
        except Exception as e:
            logger.warning(f"Corrupted PDF {target_upload.id}: {e}")
            raise HTTPException(status_code=422, detail="Document file is corrupted or unreadable as a PDF.")

    try:
        if doc.page_count <= 0:
            raise HTTPException(status_code=422, detail="PDF contains zero pages.")
        dims = [
            {"page": idx + 1, "width": round(page.rect.width, 1), "height": round(page.rect.height, 1)}
            for idx, page in enumerate(doc)
        ]
        total_pages = doc.page_count
    finally:
        doc.close()

    notice = None
    if comp_upload is not None and not matched_upload:
        notice = "No matched reference document — displaying original unhighlighted submission."
    elif comp_upload is not None and matched_upload and highlight_count == 0:
        notice = "No mapped sentence evidence available for PDF overlay — displaying original document."

    return {
        "upload_id": target_upload.id,
        "file_name": target_upload.file_name,
        "file_type": target_upload.file_type,
        "format": "pdf",
        "total_pages": total_pages,
        "dimensions": dims,
        "highlighting_supported": True,
        "highlighting_applied": highlighting_applied,
        "highlight_count": highlight_count,
        "notice": notice,
    }


@router.get("/documents/{upload_id}/page/{page_num}")
def render_document_page(
    upload_id: int,
    page_num: int,
    comparison_upload_id: Optional[int] = Query(None),
    target_type: str = Query("uploaded"),
    scale: float = Query(1.5, ge=0.5, le=3.0),
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Render a single PDF page (1-based) to crisp PNG on demand without modifying original files."""
    import fitz

    user_role = normalize_role(current_user.role)
    safe_type = "matched" if target_type == "matched" else "uploaded"
    matched_upload = None
    comp_upload = None

    if comparison_upload_id is not None:
        if user_role == "student":
            raise HTTPException(status_code=403, detail="Access denied: comparison previews are restricted to academic staff.")
        comp_upload, matched_upload, target_upload = _resolve_comparison_pair(comparison_upload_id, safe_type, current_user, db)
    else:
        target_upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
        if not target_upload:
            raise HTTPException(status_code=404, detail="Document not found.")
        if not check_upload_staff_access(target_upload, current_user, db, allow_referenced=True):
            raise HTTPException(status_code=403, detail="Access denied: document is outside your authorized scope.")

    resolved_path = resolve_upload_file_path(target_upload.file_path)
    if not resolved_path:
        raise HTTPException(status_code=404, detail="Original document file is missing from storage.")
    if _detect_doc_format(target_upload, resolved_path) != "pdf":
        raise HTTPException(status_code=415, detail="Page image rendering is only supported for PDF documents.")

    if comp_upload is not None:
        pdf_bytes, _, _ = _get_or_build_highlighted_pdf(
            comp_upload, matched_upload, target_upload, resolved_path, safe_type, db
        )
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    else:
        try:
            doc = fitz.open(resolved_path)
        except Exception as e:
            logger.warning(f"Corrupted PDF {target_upload.id}: {e}")
            raise HTTPException(status_code=422, detail="Document file is corrupted or unreadable as a PDF.")

    try:
        if page_num < 1 or page_num > doc.page_count:
            raise HTTPException(status_code=404, detail=f"Page {page_num} out of range (1..{doc.page_count}).")
        page = doc[page_num - 1]
        # Clamp max rendered pixel dimension for memory safety on unusually huge pages
        max_dim = max(page.rect.width, page.rect.height)
        effective_scale = min(scale, 2600.0 / max_dim) if max_dim > 0 else scale
        pix = page.get_pixmap(matrix=fitz.Matrix(effective_scale, effective_scale), alpha=False)
        png_bytes = pix.tobytes("png")
    finally:
        doc.close()

    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "private, max-age=300"},
    )


@router.get("/admin/uploads")
def get_all_uploads(
    current_user: models.User = Depends(require_roles("admin", "hod")),
    db: Session = Depends(get_db)
):
    query = db.query(models.Upload).filter(models.Upload.is_deleted == False)
    if normalize_role(current_user.role) == "hod":
        dept = current_user.department or "Computer Science"
        sections = db.query(models.Section).filter(models.Section.department == dept).all()
        sec_names = [s.name for s in sections]
        query = query.filter(models.Upload.section_name.in_(sec_names)) if sec_names else query.filter(False)

    uploads = query.order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
    latest_ids = get_latest_version_ids(uploads)
    eval_map = {
        e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_([u.id for u in uploads])).all()
    } if uploads else {}
    ref_ids = {u.reference_upload_id for u in uploads if getattr(u, "reference_upload_id", None)}
    ref_map = {
        r.id: r for r in db.query(models.Upload).filter(models.Upload.id.in_(list(ref_ids))).all()
    } if ref_ids else {}
    return [serialize_staff_submission(u, eval_map.get(u.id), latest_ids, ref_map=ref_map, viewer_user=current_user) for u in uploads]


@router.get("/admin/uploads/{upload_id}/text")
def get_upload_extracted_text(
    upload_id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Return extracted text for document preview modal (DOCX/TXT/PDF fallback)."""
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Upload not found")
    if not check_upload_staff_access(upload, current_user, db, allow_referenced=True):
        raise HTTPException(status_code=403, detail="Access denied")
    return {
        "upload_id": upload.id,
        "file_name": upload.file_name,
        "extracted_text": upload.extracted_text or "",
    }


@router.get("/admin/download/{upload_id}")
def download_upload(upload_id: int, current_user: models.User = Depends(get_current_user), db: Session = Depends(get_db)):
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id, models.Upload.is_deleted == False).first()
    if not upload or not upload.file_path:
        raise HTTPException(status_code=404, detail="File not found")

    if not check_upload_staff_access(upload, current_user, db, allow_referenced=True):
        raise HTTPException(status_code=403, detail="Access denied: document is outside your authorized scope")

    resolved = resolve_upload_file_path(upload.file_path)
    if not resolved:
        raise HTTPException(status_code=404, detail="Original file missing from disk")

    return FileResponse(resolved, filename=upload.file_name, media_type=upload.file_type or "application/octet-stream")


@router.post("/admin/reprocess_uploads")
def reprocess_uploads(
    only_inconsistent: bool = Query(False),
    current_user: models.User = Depends(get_admin_user),
    db: Session = Depends(get_db)
):
    """
    Reconcile uploads chronologically (lowest ID first) using the single authoritative analysis engine.
    Preserves original upload_time timestamps and never compares an upload against itself or future records.
    """
    all_uploads = (
        db.query(models.Upload)
        .filter(models.Upload.is_deleted == False)
        .order_by(models.Upload.id.asc())
        .all()
    )
    processed_count = 0
    reconciled_count = 0
    skipped_count = 0
    failed_count = 0
    errors = []

    for upload in all_uploads:
        resolved_path = resolve_upload_file_path(upload.file_path)
        meta = dict(upload.metadata_json) if isinstance(upload.metadata_json, dict) else {}
        is_failed_legacy = meta.get("processing_status") == "failed"

        if only_inconsistent and not is_failed_legacy:
            # Skip only records that already have authoritative snapshot AND valid reference
            has_valid_ref = True
            if getattr(upload, "reference_upload_id", None):
                ref_row = db.query(models.Upload).filter(models.Upload.id == upload.reference_upload_id).first()
                has_valid_ref = is_eligible_predecessor(ref_row, upload)
            if (
                getattr(upload, "analysis_status", None) == "Completed"
                and getattr(upload, "comparison_timestamp", None) is not None
                and has_valid_ref
            ):
                skipped_count += 1
                continue

        try:
            embedding = None
            if resolved_path:
                ext = os.path.splitext(resolved_path)[1].lower()
                if ext in (".pdf", ".docx", ".txt") or (upload.file_type and "text" in upload.file_type.lower()):
                    if not upload.extracted_text or is_failed_legacy:
                        orig_text, cln_text, pages_text, structure = extract_and_clean(resolved_path, upload.file_type or "")
                        upload.extracted_text = orig_text
                        upload.cleaned_text = cln_text
                        meta["extracted_text"] = bool(orig_text)
                        meta["pages_text"] = pages_text
                        meta["document_structure"] = structure
                        upload.metadata_json = meta
                    text_content = upload.cleaned_text or upload.extracted_text or ""
                    if text_content.strip():
                        try:
                            embedding = generate_text_embedding(text_content[:2000])
                        except Exception:
                            embedding = None
                elif upload.file_type and "image" in upload.file_type.lower() and not meta.get("phash"):
                    meta["phash"] = get_image_phash(resolved_path)
                    upload.metadata_json = meta
                db.commit()
            elif is_failed_legacy and not upload.extracted_text:
                # Missing file + previously failed
                skipped_count += 1
                continue

            old_score = upload.similarity_score
            old_status = upload.similarity_status
            res = run_upload_analysis(upload, db, embedding=embedding)
            if old_score != res.get("overall_similarity") or old_status != res.get("similarity_status"):
                reconciled_count += 1

            if embedding is not None and resolved_path:
                try:
                    add_to_chroma(os.path.basename(resolved_path), embedding, {
                        "file_name": upload.file_name,
                        "file_path": upload.file_path,
                        "upload_id": upload.id,
                        "section_name": upload.section_name or "",
                        "assignment_title": upload.assignment_title or "",
                    })
                except Exception as ce:
                    logger.warning(f"ChromaDB upsert warning for upload {upload.id}: {ce}")

            processed_count += 1
        except Exception as e:
            db.rollback()
            failed_count += 1
            errors.append({"upload_id": upload.id, "error": str(e)[:200]})
            logger.exception(f"Reprocess failed for upload {upload.id}: {e}")

    db.add(models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="REPROCESS_UPLOADS",
        target_id="ALL",
        target_type="Upload",
        details={
            "only_inconsistent": only_inconsistent,
            "processed": processed_count,
            "reconciled": reconciled_count,
            "skipped": skipped_count,
            "failed": failed_count,
        },
        timestamp=datetime.now(timezone.utc),
    ))
    db.commit()

    return {
        "success": True,
        "message": f"Reprocessed {processed_count} uploads ({reconciled_count} reconciled, {skipped_count} skipped, {failed_count} failed).",
        "processed": processed_count,
        "reconciled": reconciled_count,
        "skipped": skipped_count,
        "failed": failed_count,
        "errors": errors[:10],
    }


# ─────────────────────────────────────────────────────────────────────────────



# Online Source Discovery endpoints



# ─────────────────────────────────────────────────────────────────────────────







@router.post("/submissions/{upload_id}/source-discovery")



def start_source_discovery(



    upload_id: int,



    force: bool = False,



    current_user: models.User = Depends(require_roles("admin", "hod", "evaluator", "faculty")),



    db: Session = Depends(get_db),



):



    """Trigger online source discovery for a submission. Evaluator/HOD/admin only."""



    upload = db.query(models.Upload).filter(models.Upload.id == upload_id).first()



    if not upload:



        raise HTTPException(status_code=404, detail="Upload not found")







    user_role = normalize_role(current_user.role)



    if user_role == "evaluator":
        if not check_upload_staff_access(upload, current_user, db):
            raise HTTPException(
                status_code=403,
                detail="Access denied: only the assignment owner or an Administrator can run source discovery on this submission",
            )
    elif user_role in ["hod", "faculty"]:



        sec = db.query(models.Section).filter(



            models.Section.name == upload.section_name



        ).first()



        assigned_sections = get_evaluator_assigned_section_names(current_user.id, db)



        user_dept = (current_user.department or "").strip()
        target_dept = (
            (sec.department if (sec and sec.department) else None)
            or (upload.assignment.department if (upload.assignment and upload.assignment.department) else None)
            or (upload.owner.department if (upload.owner and upload.owner.department) else None)
        )
        is_same_dept = bool(user_dept and target_dept and target_dept.strip() == user_dept)



        if not is_assignment_owner(upload.assignment, current_user) and not is_same_dept and upload.section_name not in assigned_sections:



            raise HTTPException(



                status_code=403,



                detail="Access denied: upload is outside your department/assigned sections",



            )







    from source_discovery.service import run_source_discovery



    return run_source_discovery(upload_id, db, force_refresh=force)











@router.get("/submissions/{upload_id}/source-discovery")



def get_source_discovery(



    upload_id: int,



    current_user: models.User = Depends(require_roles("admin", "hod", "evaluator", "faculty")),



    db: Session = Depends(get_db),



):



    """Get the latest source discovery results for a submission."""



    upload = db.query(models.Upload).filter(models.Upload.id == upload_id).first()



    if not upload:



        raise HTTPException(status_code=404, detail="Upload not found")







    user_role = normalize_role(current_user.role)



    if user_role == "evaluator":
        if not check_upload_staff_access(upload, current_user, db):
            raise HTTPException(
                status_code=403,
                detail="Access denied: only the assignment owner or an Administrator can view source discovery for this submission",
            )
    elif user_role in ("hod", "faculty"):
        if not check_upload_staff_access(upload, current_user, db):
            raise HTTPException(
                status_code=403,
                detail="Access denied: upload is outside your department/assigned sections",
            )







    # Get the most recent job



    job = (



        db.query(models.OnlineSourceJob)



        .filter(models.OnlineSourceJob.upload_id == upload_id)



        .order_by(models.OnlineSourceJob.created_at.desc())



        .first()



    )



    if not job:



        return {"status": "not_started", "job_id": None, "results": []}







    results = (



        db.query(models.OnlineSourceResult)



        .filter(models.OnlineSourceResult.job_id == job.id)



        .all()



    )



    return {



        "status": job.status,



        "job_id": job.id,



        "queries_sent": job.queries_sent,



        "error_message": job.error_message,



        "created_at": job.created_at.isoformat() if job.created_at else None,



        "results": [



            {



                "id": r.id,



                "source_url": r.source_url,



                "source_title": r.source_title,



                "source_domain": r.source_domain,



                "matched_assignment_excerpt": r.matched_assignment_excerpt,



                "matched_source_excerpt": r.matched_source_excerpt,



                "match_method": r.match_method,



                "similarity_score": r.similarity_score,



                "source_published_date": r.source_published_date,



                "searched_at": r.searched_at.isoformat() if r.searched_at else None,



            }



            for r in results



        ],



    }





# ─────────────────────────────────────────────────────────────────────────────

# Faculty Dashboard Endpoints

# ─────────────────────────────────────────────────────────────────────────────



@router.get("/faculty/submissions")
def get_faculty_submissions(current_user: models.User = Depends(require_roles("faculty", "admin")), db: Session = Depends(get_db)):
    """Retrieve submissions for the faculty member's department and assigned sections."""
    dept = current_user.department or "Computer Science"
    user_role = normalize_role(current_user.role)
    base_q = db.query(models.Upload).filter(models.Upload.is_deleted == False)

    if user_role == "admin":
        uploads = base_q.order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
    else:
        sections = db.query(models.Section).filter(models.Section.department == dept).all()
        dept_section_names = [s.name for s in sections]
        assigned = get_evaluator_assigned_section_names(current_user.id, db)
        allowed_sections = list(set(dept_section_names + assigned))
        owned_assign_ids = [a[0] for a in db.query(models.Assignment.id).filter(models.Assignment.creator_id == current_user.id).all()]
        if allowed_sections and owned_assign_ids:
            uploads = base_q.filter((models.Upload.section_name.in_(allowed_sections)) | (models.Upload.assignment_id.in_(owned_assign_ids))).order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
        elif owned_assign_ids:
            uploads = base_q.filter(models.Upload.assignment_id.in_(owned_assign_ids)).order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
        elif allowed_sections:
            uploads = base_q.filter(models.Upload.section_name.in_(allowed_sections)).order_by(models.Upload.upload_time.desc(), models.Upload.id.desc()).all()
        else:
            uploads = []

    latest_ids = get_latest_version_ids(uploads)
    eval_map = {
        e.upload_id: e for e in db.query(models.Evaluation).filter(models.Evaluation.upload_id.in_([u.id for u in uploads])).all()
    } if uploads else {}
    ref_ids = {u.reference_upload_id for u in uploads if getattr(u, "reference_upload_id", None)}
    ref_map = {
        r.id: r for r in db.query(models.Upload).filter(models.Upload.id.in_(list(ref_ids))).all()
    } if ref_ids else {}
    return [serialize_staff_submission(u, eval_map.get(u.id), latest_ids, ref_map=ref_map, viewer_user=current_user) for u in uploads]


@router.get("/faculty/analytics")
def get_faculty_analytics(current_user: models.User = Depends(require_roles("faculty", "admin")), db: Session = Depends(get_db)):
    """Department and assignment-level summary analytics for faculty."""
    dept = current_user.department or "Computer Science"
    user_role = normalize_role(current_user.role)
    base_q = db.query(models.Upload).filter(models.Upload.is_deleted == False)

    if user_role == "admin":
        uploads = base_q.all()
    else:
        sections = db.query(models.Section).filter(models.Section.department == dept).all()
        dept_section_names = [s.name for s in sections]
        assigned = get_evaluator_assigned_section_names(current_user.id, db)
        allowed_sections = list(set(dept_section_names + assigned))
        owned_assign_ids = [a[0] for a in db.query(models.Assignment.id).filter(models.Assignment.creator_id == current_user.id).all()]
        if allowed_sections and owned_assign_ids:
            uploads = base_q.filter((models.Upload.section_name.in_(allowed_sections)) | (models.Upload.assignment_id.in_(owned_assign_ids))).all()
        elif owned_assign_ids:
            uploads = base_q.filter(models.Upload.assignment_id.in_(owned_assign_ids)).all()
        elif allowed_sections:
            uploads = base_q.filter(models.Upload.section_name.in_(allowed_sections)).all()
        else:
            uploads = []

    latest_ids = get_latest_version_ids(uploads)
    latest_uploads = [u for u in uploads if u.id in latest_ids]
    latest_upload_ids = [u.id for u in latest_uploads]
    evaluated_count = (
        db.query(models.Evaluation)
        .filter(
            models.Evaluation.upload_id.in_(latest_upload_ids),
            models.Evaluation.status == "Evaluation Completed",
        )
        .count()
        if latest_upload_ids else 0
    )

    flagged_submissions = 0
    moderate_submissions = 0
    clean_submissions = 0
    pending_analysis_count = 0
    analysis_failed_count = 0
    assignment_map = {}
    section_map = {}

    for u in latest_uploads:
        st = derive_submission_statuses(u, None)
        if st["analysis_status"] == "Analysis Failed":
            analysis_failed_count += 1
        elif st["analysis_status"] != "Completed":
            pending_analysis_count += 1
        elif st["similarity_status"] in ("Exact Duplicate", "Potential Match"):
            flagged_submissions += 1
        elif st["similarity_status"] == "Moderate Overlap":
            moderate_submissions += 1
        else:
            clean_submissions += 1

        asgn = u.assignment_title or (u.assignment.title if u.assignment else None) or "Unassigned"
        assignment_map[asgn] = assignment_map.get(asgn, 0) + 1
        sec = u.section_name or "Unassigned"
        section_map[sec] = section_map.get(sec, 0) + 1

    return {
        "department": dept,
        "total_submissions": len(latest_uploads),
        "flagged_submissions": flagged_submissions,
        "moderate_submissions": moderate_submissions,
        "clean_submissions": clean_submissions,
        "pending_analysis_count": pending_analysis_count,
        "analysis_failed_count": analysis_failed_count,
        "evaluated_count": evaluated_count,
        "assignment_stats": assignment_map,
        "section_stats": section_map,
    }


# =====================================================================
# ASSIGNMENT CREATION, SCHEDULING, AND MANAGEMENT ENDPOINTS
# =====================================================================

class AssignmentCreate(BaseModel):
    title: str
    subject: Optional[str] = None
    description: Optional[str] = None
    instructions: Optional[str] = None
    category: Optional[str] = "Assignment"
    department: Optional[str] = "Computer Science"
    start_date: Optional[str] = None
    due_date: str
    allow_late_submissions: Optional[bool] = True
    late_deadline: Optional[str] = None
    max_marks: Optional[float] = 100.0
    allowed_formats: Optional[str] = ".pdf,.docx,.txt"
    max_file_size_mb: Optional[float] = 50.0
    section_ids: List[int] = []
    status: Optional[str] = "Active"

class AssignmentUpdate(BaseModel):
    title: Optional[str] = None
    subject: Optional[str] = None
    description: Optional[str] = None
    instructions: Optional[str] = None
    category: Optional[str] = None
    department: Optional[str] = None
    start_date: Optional[str] = None
    due_date: Optional[str] = None
    allow_late_submissions: Optional[bool] = None
    late_deadline: Optional[str] = None
    max_marks: Optional[float] = None
    allowed_formats: Optional[str] = None
    max_file_size_mb: Optional[float] = None
    section_ids: Optional[List[int]] = None
    status: Optional[str] = None

class AssignmentStatusUpdate(BaseModel):
    status: str


def format_datetime_ist(dt) -> str:
    """Formats any timestamp consistently to Institutional Timezone Asia/Kolkata (IST)."""
    if not dt:
        return "N/A"
    try:
        if isinstance(dt, str):
            if "IST" in dt:
                return dt
            dt = parse_date_str(dt) or dt
            if isinstance(dt, str):
                return dt
        aware_utc = to_utc_aware(dt)
        ist_dt = aware_utc.astimezone(IST_ZONE)
        return ist_dt.strftime("%d-%m-%Y | %I:%M %p IST")
    except Exception:
        return str(dt)


def parse_date_str(d_str: Optional[str]) -> Optional[datetime]:
    """Parse ISO-8601 (with or without timezone offset) or YYYY-MM-DD HH:MM into UTC-aware datetime."""
    if not d_str:
        return None
    cleaned = str(d_str).strip()
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except Exception:
        pass
    cleaned_fmt = cleaned.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned_fmt, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


@router.post("/assignments")
def create_assignment(
    data: AssignmentCreate,
    current_user: models.User = Depends(require_roles("faculty", "evaluator", "hod", "admin")),
    db: Session = Depends(get_db)
):
    """Create a new assignment and assign it to target sections."""
    if not data.title or not data.title.strip():
        raise HTTPException(status_code=400, detail="Assignment title is required.")

    due_dt = parse_date_str(data.due_date)
    if not due_dt:
        raise HTTPException(status_code=400, detail="Invalid due_date format. Please use ISO-8601 or YYYY-MM-DD HH:MM.")

    now_utc = datetime.now(timezone.utc)
    start_dt = parse_date_str(data.start_date) or now_utc
    late_dt = parse_date_str(data.late_deadline)

    if due_dt <= start_dt:
        raise HTTPException(status_code=400, detail="Due date must be after the start date.")
    if late_dt and late_dt <= due_dt:
        raise HTTPException(status_code=400, detail="Late submission deadline must be after the due date.")

    if data.max_marks is not None and data.max_marks <= 0:
        raise HTTPException(status_code=400, detail="Maximum marks must be greater than zero.")
    if data.max_file_size_mb is not None and data.max_file_size_mb <= 0:
        raise HTTPException(status_code=400, detail="Maximum file size must be greater than zero.")

    valid_statuses = ["Draft", "Scheduled", "Published", "Active", "Closed", "Archived"]
    init_status = data.status or "Active"
    if init_status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status. Choose from: {valid_statuses}")

    dept = current_user.department or data.department or "Computer Science"
    unique_sec_ids = list(dict.fromkeys(data.section_ids or []))
    if not unique_sec_ids:
        raise HTTPException(status_code=400, detail="At least one target section must be selected.")

    sections = db.query(models.Section).filter(models.Section.id.in_(unique_sec_ids)).all()
    if len(sections) != len(unique_sec_ids):
        raise HTTPException(status_code=400, detail="One or more selected sections do not exist.")

    user_role = normalize_role(current_user.role)
    if user_role in ("faculty", "evaluator"):
        assigned_ids = set(get_evaluator_assigned_section_ids(current_user.id, db))
        dept_sec_ids = {s.id for s in db.query(models.Section).filter(models.Section.department == dept).all()}
        allowed_ids = dept_sec_ids | assigned_ids
        for sid in unique_sec_ids:
            if sid not in allowed_ids:
                raise HTTPException(status_code=403, detail="Cannot assign sections outside your department or assigned purview.")

    new_assign = models.Assignment(
        title=data.title.strip(),
        subject=data.subject.strip() if data.subject else None,
        description=data.description,
        instructions=data.instructions,
        category=data.category or "Assignment",
        creator_id=current_user.id,
        department=dept,
        start_date=start_dt,
        due_date=due_dt,
        allow_late_submissions=bool(data.allow_late_submissions),
        late_deadline=late_dt if data.allow_late_submissions else None,
        max_marks=data.max_marks or 100.0,
        allowed_formats=data.allowed_formats or ".pdf,.docx,.txt",
        max_file_size_mb=data.max_file_size_mb or 50.0,
        status=init_status,
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(new_assign)
    db.flush()

    for sec in sections:
        db.add(models.AssignmentSection(
            assignment_id=new_assign.id,
            section_id=sec.id,
            section_name=sec.name,
            is_active=True,
            assigned_at=now_utc,
        ))

    db.commit()
    db.refresh(new_assign)

    try:
        if new_assign.status in ("Active", "Published", "Scheduled"):
            sec_names = [s.name for s in sections]
            notification_service.notify_section_students(
                db=db,
                section_names=sec_names,
                title=f"New Assignment: {new_assign.title}",
                message=f"A new assignment '{new_assign.title}' ({new_assign.subject or 'Coursework'}) has been posted for your section. Due date: {format_datetime_ist(new_assign.due_date)}.",
                type="assignment_published",
                link="/user-dashboard"
            )
    except Exception as e:
        logger.warning(f"Could not send assignment publication notifications: {e}")

    return {
        "message": "Assignment created successfully",
        "assignment_id": new_assign.id,
        "title": new_assign.title,
        "sections": [s.name for s in sections],
        "start_date": to_utc_iso(new_assign.start_date),
        "due_date": to_utc_iso(new_assign.due_date),
        "late_deadline": to_utc_iso(new_assign.late_deadline),
        "status": new_assign.status,
    }


@router.get("/assignments")
def list_assignments(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    user_role = normalize_role(current_user.role)
    now_utc = datetime.now(timezone.utc)

    if user_role == "student":
        student_section = (current_user.section_name or "").strip()
        if not student_section:
            return []

        assigned_sec_records = (
            db.query(models.AssignmentSection)
            .filter(models.AssignmentSection.section_name == student_section)
            .all()
        )
        target_assignment_ids = list({r.assignment_id for r in assigned_sec_records if r.assignment_id})
        if not target_assignment_ids:
            return []

        assignments = (
            db.query(models.Assignment)
            .filter(
                models.Assignment.id.in_(target_assignment_ids),
                models.Assignment.status.in_(["Active", "Published", "Scheduled", "Closed", "Archived"]),
            )
            .order_by(models.Assignment.due_date.asc())
            .all()
        )

        result = []
        for a in assignments:
            availability = compute_assignment_availability(a, student_section, now_utc, db)
            my_sub = (
                db.query(models.Upload)
                .filter(
                    models.Upload.user_id == current_user.id,
                    models.Upload.assignment_id == a.id,
                    models.Upload.is_deleted == False,
                )
                .order_by(models.Upload.version.desc(), models.Upload.id.desc())
                .first()
            )
            # Hide Archived assignments if student never submitted
            if a.status == "Archived" and not my_sub:
                continue

            eval_record = db.query(models.Evaluation).filter(models.Evaluation.upload_id == my_sub.id).first() if my_sub else None
            is_submitted = bool(my_sub)

            if is_submitted:
                statuses = derive_submission_statuses(my_sub, eval_record)
                sub_status = statuses["submission_status"]
                analysis_status = statuses["analysis_status"]
                eval_status = statuses["evaluation_status"]
                sim_status = statuses["similarity_status"]
                sim_score = statuses["similarity_score"]
            else:
                state = availability["availability_state"]
                sub_status = {
                    "deactivated": "Temporarily Unavailable",
                    "section_deactivated": "Temporarily Unavailable",
                    "scheduled": "Scheduled",
                    "deadline_closed": "Deadline Closed",
                    "late_open": "Late Submissions Allowed",
                    "live": "Pending Submission",
                }.get(state, "Not Submitted")
                analysis_status = "Not Submitted"
                eval_status = "Not Submitted"
                sim_status = None
                sim_score = None

            result.append({
                "id": a.id,
                "title": a.title,
                "subject": a.subject,
                "description": a.description,
                "instructions": a.instructions,
                "category": a.category,
                "department": a.department,
                "creator_name": a.creator.name if a.creator else "Faculty",
                "start_date": to_utc_iso(a.start_date),
                "due_date": to_utc_iso(a.due_date),
                "allow_late_submissions": bool(a.allow_late_submissions),
                "late_deadline": to_utc_iso(a.late_deadline),
                "max_marks": a.max_marks,
                "allowed_formats": a.allowed_formats,
                "max_file_size_mb": a.max_file_size_mb,
                "status": a.status,
                "section_name": student_section,
                "section_is_active": availability["section_is_active"],
                "is_available": availability["is_available"],
                "availability_state": availability["availability_state"],
                "block_reason": availability["block_reason"],
                "is_submitted": is_submitted,
                "submission_status": sub_status,
                "analysis_status": analysis_status,
                "evaluation_status": eval_status,
                "similarity_status": sim_status,
                "similarity_score": sim_score,
                "is_late": bool(my_sub.is_late) if my_sub else False,
                "marks_awarded": eval_record.marks if eval_record else None,
                "evaluation_feedback": eval_record.comments if eval_record else None,
                "evaluation_decision": eval_record.decision if eval_record else None,
                "evaluator_name": eval_record.evaluator.name if (eval_record and getattr(eval_record, "evaluator", None)) else None,
                "evaluated_at": format_datetime_ist(eval_record.updated_at or eval_record.created_at) if (eval_record and (eval_record.updated_at or eval_record.created_at)) else None,
                "evaluated_at_iso": to_utc_iso(eval_record.updated_at or eval_record.created_at) if (eval_record and (eval_record.updated_at or eval_record.created_at)) else None,
                "my_submission": {
                    "id": my_sub.id,
                    "assignment_id": my_sub.assignment_id,
                    "file_name": my_sub.file_name,
                    "upload_time": format_datetime_ist(my_sub.upload_time),
                    "upload_time_iso": to_utc_iso(my_sub.upload_time),
                    "similarity_score": sim_score,
                    "similarity_status": sim_status,
                    "analysis_status": analysis_status,
                    "submission_status": sub_status,
                    "is_late": bool(my_sub.is_late),
                    "version": my_sub.version or 1,
                    "evaluation_status": eval_status,
                    "marks": eval_record.marks if eval_record else None,
                    "max_marks": eval_record.max_marks if (eval_record and eval_record.max_marks is not None) else a.max_marks,
                    "comments": eval_record.comments if eval_record else None,
                    "decision": eval_record.decision if eval_record else None,
                    "evaluator_name": eval_record.evaluator.name if (eval_record and getattr(eval_record, "evaluator", None)) else None,
                    "evaluated_at": format_datetime_ist(eval_record.updated_at or eval_record.created_at) if (eval_record and (eval_record.updated_at or eval_record.created_at)) else None,
                    "evaluated_at_iso": to_utc_iso(eval_record.updated_at or eval_record.created_at) if (eval_record and (eval_record.updated_at or eval_record.created_at)) else None,
                } if my_sub else None,
            })
        return result

    # Faculty / Evaluator / HOD / Admin view
    query = db.query(models.Assignment)
    if user_role == "evaluator":
        # Strict assignment ownership: evaluators see ONLY assignments they created/assigned
        query = query.filter(models.Assignment.creator_id == current_user.id)
    elif user_role == "faculty":
        dept = current_user.department or "Computer Science"
        query = query.filter(
            (models.Assignment.creator_id == current_user.id) |
            (models.Assignment.department == dept)
        )
    elif user_role == "hod":
        dept = current_user.department or "Computer Science"
        query = query.filter(models.Assignment.department == dept)

    assignments = query.order_by(models.Assignment.created_at.desc(), models.Assignment.id.desc()).all()

    output = []
    for a in assignments:
        sec_details = [
            {
                "id": s.section_id,
                "name": s.section_name,
                "is_active": True if getattr(s, "is_active", None) is None else bool(s.is_active),
            }
            for s in a.sections
        ]
        sec_names = [s["name"] for s in sec_details]
        can_manage_global, manageable_sec_ids = check_assignment_manage_permission(a, current_user, db)

        eligible_students_count = (
            db.query(models.User)
            .filter(
                models.User.role.in_(["student", "user"]),
                models.User.is_deleted == False,
                models.User.is_active == True,
                models.User.section_name.in_(sec_names),
            )
            .count()
            if sec_names else 0
        )

        latest_subs = get_latest_submissions_for_assignment(a.id, db)
        submissions_count = len(latest_subs)
        late_count = sum(1 for s in latest_subs if s.is_late)
        flagged_count = 0
        failed_count = 0
        pending_analysis_count = 0
        for s in latest_subs:
            st = derive_submission_statuses(s, None)
            if st["analysis_status"] == "Analysis Failed":
                failed_count += 1
            elif st["analysis_status"] != "Completed":
                pending_analysis_count += 1
            elif st["similarity_status"] in ("Exact Duplicate", "Potential Match"):
                flagged_count += 1

        latest_ids = [s.id for s in latest_subs]
        evaluated_count = (
            db.query(models.Evaluation)
            .filter(
                models.Evaluation.upload_id.in_(latest_ids),
                models.Evaluation.status == "Evaluation Completed",
            )
            .count()
            if latest_ids else 0
        )
        pending_evaluations_count = max(0, submissions_count - evaluated_count)
        pending_count = max(0, eligible_students_count - submissions_count)
        is_owner_flag = is_assignment_owner(a, current_user)
        can_eval_flag = user_role == "admin" or is_owner_flag

        output.append({
            "id": a.id,
            "title": a.title,
            "subject": a.subject,
            "description": a.description,
            "instructions": a.instructions,
            "category": a.category,
            "creator_id": a.creator_id,
            "assigned_by_user_id": a.creator_id,
            "creator_name": a.creator.name if a.creator else "Unassigned Owner",
            "is_owner": is_owner_flag,
            "can_evaluate": can_eval_flag,
            "needs_owner_review": a.creator_id is None,
            "department": a.department,
            "start_date": to_utc_iso(a.start_date),
            "due_date": to_utc_iso(a.due_date),
            "allow_late_submissions": bool(a.allow_late_submissions),
            "late_deadline": to_utc_iso(a.late_deadline),
            "max_marks": a.max_marks,
            "allowed_formats": a.allowed_formats,
            "max_file_size_mb": a.max_file_size_mb,
            "status": a.status,
            "sections": sec_details,
            "section_names": sec_names,
            "section_ids": [s.section_id for s in a.sections],
            "can_manage_status": can_manage_global,
            "manageable_section_ids": manageable_sec_ids,
            "eligible_students": eligible_students_count,
            "eligible_students_count": eligible_students_count,
            "submissions_count": submissions_count,
            "total_submissions_received": submissions_count,
            "pending_count": pending_count,
            "pending_submissions_count": pending_count,
            "pending_evaluations_count": pending_evaluations_count,
            "late_count": late_count,
            "late_submissions_count": late_count,
            "evaluated_count": evaluated_count,
            "evaluated_submissions_count": evaluated_count,
            "flagged_submissions_count": flagged_count,
            "pending_analysis_count": pending_analysis_count,
            "analysis_failed_count": failed_count,
            "completion_rate": round((submissions_count / eligible_students_count) * 100, 1) if eligible_students_count > 0 else 0.0,
            "created_at": to_utc_iso(a.created_at),
        })

    return output


@router.get("/assignments/{assignment_id}")
def get_assignment(
    assignment_id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    sec_names = [s.section_name for s in assign.sections]
    user_role = normalize_role(current_user.role)

    if user_role == "student":
        student_sec = (current_user.section_name or "").strip()
        if not student_sec or student_sec not in sec_names:
            raise HTTPException(status_code=403, detail="Access denied: assignment is not assigned to your section")
        avail = compute_assignment_availability(assign, student_sec, datetime.now(timezone.utc), db)
    elif user_role == "evaluator":
        if not is_assignment_owner(assign, current_user):
            raise HTTPException(status_code=403, detail="Access denied: only the creator/owner of this assignment or an Administrator can view it.")
        avail = None
    elif user_role in ("hod", "faculty"):
        if assign.creator_id != current_user.id and (assign.department or "Computer Science") != (current_user.department or "Computer Science"):
            raise HTTPException(status_code=403, detail="Access denied: assignment is outside your department")
        avail = None
    else:
        avail = None

    resp = {
        "id": assign.id,
        "title": assign.title,
        "subject": assign.subject,
        "description": assign.description,
        "instructions": assign.instructions,
        "category": assign.category,
        "creator_id": assign.creator_id,
        "creator_name": assign.creator.name if assign.creator else "Faculty",
        "department": assign.department,
        "start_date": to_utc_iso(assign.start_date),
        "due_date": to_utc_iso(assign.due_date),
        "allow_late_submissions": bool(assign.allow_late_submissions),
        "late_deadline": to_utc_iso(assign.late_deadline),
        "max_marks": assign.max_marks,
        "allowed_formats": assign.allowed_formats,
        "max_file_size_mb": assign.max_file_size_mb,
        "status": assign.status,
        "sections": sec_names,
        "section_ids": [s.section_id for s in assign.sections],
    }
    if avail is not None:
        resp.update({
            "is_available": avail["is_available"],
            "availability_state": avail["availability_state"],
            "block_reason": avail["block_reason"],
        })
    return resp


@router.put("/assignments/{assignment_id}")
def update_assignment(
    assignment_id: int,
    data: AssignmentUpdate,
    current_user: models.User = Depends(require_roles("faculty", "evaluator", "hod", "admin")),
    db: Session = Depends(get_db)
):
    assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    can_global, _ = check_assignment_manage_permission(assign, current_user, db)
    if not can_global:
        raise HTTPException(status_code=403, detail="Access denied: you are not authorized to modify this assignment.")

    if data.title is not None:
        assign.title = data.title.strip()
    if data.subject is not None:
        assign.subject = data.subject.strip()
    if data.description is not None:
        assign.description = data.description
    if data.instructions is not None:
        assign.instructions = data.instructions
    if data.category is not None:
        assign.category = data.category
    if data.due_date is not None:
        d = parse_date_str(data.due_date)
        if not d:
            raise HTTPException(status_code=400, detail="Invalid due_date format.")
        assign.due_date = d
    if data.start_date is not None:
        s = parse_date_str(data.start_date)
        if not s:
            raise HTTPException(status_code=400, detail="Invalid start_date format.")
        assign.start_date = s
    if data.allow_late_submissions is not None:
        assign.allow_late_submissions = data.allow_late_submissions
    if data.late_deadline is not None:
        assign.late_deadline = parse_date_str(data.late_deadline) if data.late_deadline else None
    if data.max_marks is not None:
        if data.max_marks <= 0:
            raise HTTPException(status_code=400, detail="Maximum marks must be greater than zero.")
        assign.max_marks = data.max_marks
    if data.allowed_formats is not None:
        assign.allowed_formats = data.allowed_formats
    if data.max_file_size_mb is not None:
        if data.max_file_size_mb <= 0:
            raise HTTPException(status_code=400, detail="Maximum file size must be greater than zero.")
        assign.max_file_size_mb = data.max_file_size_mb
    if data.status is not None:
        valid_statuses = ["Draft", "Published", "Scheduled", "Active", "Closed", "Archived"]
        if data.status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status. Choose from: {valid_statuses}")
        assign.status = data.status

    if assign.start_date and assign.due_date and to_utc_aware(assign.due_date) <= to_utc_aware(assign.start_date):
        raise HTTPException(status_code=400, detail="Due date must be after the start date.")

    if data.section_ids is not None:
        unique_ids = list(dict.fromkeys(data.section_ids))
        if not unique_ids:
            raise HTTPException(status_code=400, detail="At least one section must remain assigned.")
        sections = db.query(models.Section).filter(models.Section.id.in_(unique_ids)).all()
        if len(sections) != len(unique_ids):
            raise HTTPException(status_code=400, detail="One or more selected sections do not exist.")
        u_role = normalize_role(current_user.role)
        if u_role in ("faculty", "evaluator"):
            dept = current_user.department or assign.department or "Computer Science"
            assigned_ids = set(get_evaluator_assigned_section_ids(current_user.id, db))
            dept_sec_ids = {sec_row.id for sec_row in db.query(models.Section).filter(models.Section.department == dept).all()}
            allowed_ids = dept_sec_ids | assigned_ids
            for sid in unique_ids:
                if sid not in allowed_ids:
                    raise HTTPException(status_code=403, detail="Cannot assign sections outside your department or assigned purview.")
        existing_active_map = {s.section_id: (True if getattr(s, "is_active", None) is None else bool(s.is_active)) for s in assign.sections}
        db.query(models.AssignmentSection).filter(models.AssignmentSection.assignment_id == assign.id).delete()
        now_utc = datetime.now(timezone.utc)
        for sec in sections:
            db.add(models.AssignmentSection(
                assignment_id=assign.id,
                section_id=sec.id,
                section_name=sec.name,
                is_active=existing_active_map.get(sec.id, True),
                assigned_at=now_utc,
            ))

    assign.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"message": "Assignment updated successfully"}


@router.patch("/assignments/{assignment_id}/status")
def update_assignment_status(
    assignment_id: int,
    data: AssignmentStatusUpdate,
    current_user: models.User = Depends(require_roles("faculty", "evaluator", "hod", "admin")),
    db: Session = Depends(get_db)
):
    valid_statuses = ["Draft", "Published", "Scheduled", "Active", "Closed", "Archived"]
    if data.status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status. Choose from: {valid_statuses}")

    assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    can_global, _ = check_assignment_manage_permission(assign, current_user, db)
    if not can_global:
        raise HTTPException(
            status_code=403,
            detail="Access denied: you can only activate or deactivate assignments within your authorized scope."
        )

    old_status = assign.status
    assign.status = data.status
    assign.updated_at = datetime.now(timezone.utc)

    action = (
        "ASSIGNMENT_ACTIVATED" if data.status in ("Active", "Published") and old_status not in ("Active", "Published")
        else "ASSIGNMENT_DEACTIVATED" if data.status in ("Closed", "Archived", "Draft") and old_status in ("Active", "Published", "Scheduled")
        else "ASSIGNMENT_STATUS_UPDATED"
    )
    db.add(models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type=action,
        target_id=str(assign.id),
        target_type="Assignment",
        details={
            "title": assign.title,
            "previous_status": old_status,
            "new_status": data.status,
            "sections": [s.section_name for s in assign.sections],
        },
        timestamp=datetime.now(timezone.utc),
    ))
    db.commit()
    return {"success": True, "status": assign.status, "message": f"Assignment status updated to {data.status}"}


class SectionAvailabilityUpdate(BaseModel):
    is_active: bool


@router.patch("/assignments/{assignment_id}/sections/{section_id}/availability")
def update_assignment_section_availability(
    assignment_id: int,
    section_id: int,
    data: SectionAvailabilityUpdate,
    current_user: models.User = Depends(require_roles("faculty", "evaluator", "hod", "admin")),
    db: Session = Depends(get_db)
):
    """Toggle assignment availability for a specific section (safe for multi-section assignments)."""
    assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    mapping = (
        db.query(models.AssignmentSection)
        .filter(
            models.AssignmentSection.assignment_id == assignment_id,
            models.AssignmentSection.section_id == section_id,
        )
        .first()
    )
    if not mapping:
        raise HTTPException(status_code=404, detail="Section is not allocated to this assignment")

    can_global, manageable_sec_ids = check_assignment_manage_permission(assign, current_user, db)
    if not can_global and section_id not in manageable_sec_ids:
        raise HTTPException(
            status_code=403,
            detail="Access denied: you are not authorized to control availability for this section."
        )

    old_val = True if getattr(mapping, "is_active", None) is None else bool(mapping.is_active)
    mapping.is_active = bool(data.is_active)
    db.add(models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="ASSIGNMENT_SECTION_ACTIVATED" if data.is_active else "ASSIGNMENT_SECTION_DEACTIVATED",
        target_id=f"{assign.id}:{section_id}",
        target_type="AssignmentSection",
        details={
            "assignment_title": assign.title,
            "section_name": mapping.section_name,
            "previous_is_active": old_val,
            "new_is_active": bool(data.is_active),
        },
        timestamp=datetime.now(timezone.utc),
    ))
    db.commit()
    return {
        "success": True,
        "assignment_id": assignment_id,
        "section_id": section_id,
        "section_name": mapping.section_name,
        "is_active": mapping.is_active,
        "message": f"Section {mapping.section_name} {'activated' if mapping.is_active else 'deactivated'} for '{assign.title}'.",
    }


@router.delete("/assignments/{assignment_id}")
def delete_assignment(
    assignment_id: int,
    current_user: models.User = Depends(require_roles("faculty", "evaluator", "hod", "admin")),
    db: Session = Depends(get_db)
):
    assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    can_global, _ = check_assignment_manage_permission(assign, current_user, db)
    if not can_global:
        raise HTTPException(status_code=403, detail="Cannot delete assignments outside your authorized scope.")

    db.delete(assign)
    db.commit()
    return {"message": "Assignment deleted successfully"}


@router.get("/assignments/{assignment_id}/analytics")
def get_assignment_analytics(
    assignment_id: int,
    current_user: models.User = Depends(require_roles("faculty", "evaluator", "hod", "admin")),
    db: Session = Depends(get_db)
):
    """Compute authoritative assignment-level analytics from latest completed submission per student."""
    assign = db.query(models.Assignment).filter(models.Assignment.id == assignment_id).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    user_role = normalize_role(current_user.role)
    if user_role == "evaluator":
        if not is_assignment_owner(assign, current_user):
            raise HTTPException(status_code=403, detail="Access denied: only the creator/owner of this assignment or an Administrator can view its analytics.")
    elif user_role in ("hod", "faculty"):
        if assign.creator_id != current_user.id and (assign.department or "Computer Science") != (current_user.department or "Computer Science"):
            raise HTTPException(status_code=403, detail="Access denied: assignment outside your department")

    sec_names = [s.section_name for s in assign.sections]
    total_eligible = (
        db.query(models.User)
        .filter(
            models.User.role.in_(["student", "user"]),
            models.User.is_deleted == False,
            models.User.is_active == True,
            models.User.section_name.in_(sec_names),
        )
        .count()
        if sec_names else 0
    )

    submissions = get_latest_submissions_for_assignment(assign.id, db)
    total_subs = len(submissions)
    late_subs = sum(1 for s in submissions if s.is_late)
    on_time_subs = total_subs - late_subs

    exact_duplicate_count = 0
    flagged_similarity = 0
    moderate_similarity = 0
    clean_submissions = 0
    pending_analysis_count = 0
    analysis_failed_count = 0
    completed_scores = []

    for s in submissions:
        st = derive_submission_statuses(s, None)
        if st["analysis_status"] == "Analysis Failed":
            analysis_failed_count += 1
        elif st["analysis_status"] != "Completed":
            pending_analysis_count += 1
        else:
            completed_scores.append(st["similarity_score"] or 0.0)
            if st["similarity_status"] == "Exact Duplicate":
                exact_duplicate_count += 1
                flagged_similarity += 1
            elif st["similarity_status"] == "Potential Match":
                flagged_similarity += 1
            elif st["similarity_status"] == "Moderate Overlap":
                moderate_similarity += 1
            else:
                clean_submissions += 1

    if total_subs == 0:
        plagiarism_summary_status = "No Submissions"
    elif flagged_similarity > 0:
        plagiarism_summary_status = "Overlap Detected"
    elif pending_analysis_count > 0 or analysis_failed_count > 0:
        plagiarism_summary_status = "Pending / Unavailable"
    elif moderate_similarity > 0:
        plagiarism_summary_status = "Moderate Overlap"
    else:
        plagiarism_summary_status = "Clean"

    sub_ids = [s.id for s in submissions]
    evaluations = (
        db.query(models.Evaluation)
        .filter(
            models.Evaluation.upload_id.in_(sub_ids),
            models.Evaluation.status == "Evaluation Completed",
        )
        .all()
        if sub_ids else []
    )
    evaluated_count = len(evaluations)
    graded_marks = [e.marks for e in evaluations if e.marks is not None]
    avg_marks = round(sum(graded_marks) / len(graded_marks), 1) if graded_marks else None
    completion_rate = round((total_subs / total_eligible) * 100, 1) if total_eligible > 0 else 0.0

    return {
        "assignment_id": assign.id,
        "title": assign.title,
        "assignment_title": assign.title,
        "department": assign.department,
        "status": assign.status,
        "subject": assign.subject,
        "due_date": to_utc_iso(assign.due_date),
        "sections": sec_names,
        "total_eligible_students": total_eligible,
        "total_submissions": total_subs,
        "pending_submissions": max(0, total_eligible - total_subs),
        "on_time_submissions": on_time_subs,
        "late_submissions": late_subs,
        "completion_rate": completion_rate,
        "evaluated_count": evaluated_count,
        "evaluated_submissions": evaluated_count,
        "average_marks": avg_marks,
        "exact_duplicate_count": exact_duplicate_count,
        "high_similarity_count": flagged_similarity,
        "flagged_similarity_count": flagged_similarity,
        "moderate_similarity_count": moderate_similarity,
        "clean_submissions_count": clean_submissions,
        "pending_analysis_count": pending_analysis_count,
        "analysis_failed_count": analysis_failed_count,
        "average_similarity": round(sum(completed_scores) / len(completed_scores), 1) if completed_scores else None,
        "plagiarism_summary_status": plagiarism_summary_status,
        "max_marks": assign.max_marks,
    }


# ==========================================
# NOTIFICATION ENDPOINTS
# ==========================================
@router.get("/notifications")
def get_user_notifications(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    notifs = (
        db.query(models.Notification)
        .filter(models.Notification.user_id == current_user.id)
        .order_by(models.Notification.created_at.desc())
        .limit(30)
        .all()
    )
    unread_count = db.query(models.Notification).filter(
        models.Notification.user_id == current_user.id,
        models.Notification.is_read == False
    ).count()

    return {
        "notifications": [
            {
                "id": n.id,
                "title": n.title,
                "message": n.message,
                "type": n.type,
                "link": n.link,
                "is_read": n.is_read,
                "created_at": n.created_at.strftime("%d-%m-%Y %I:%M %p") if n.created_at else ""
            }
            for n in notifs
        ],
        "unread_count": unread_count
    }

@router.patch("/notifications/{notif_id}/read")
def mark_notification_read(
    notif_id: int,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    notif = db.query(models.Notification).filter(
        models.Notification.id == notif_id,
        models.Notification.user_id == current_user.id
    ).first()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    notif.is_read = True
    db.commit()
    return {"status": "success"}

@router.post("/notifications/read-all")
def mark_all_notifications_read(
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    db.query(models.Notification).filter(
        models.Notification.user_id == current_user.id,
        models.Notification.is_read == False
    ).update({"is_read": True})
    db.commit()
    return {"status": "success"}



# =========================================================================
# ADMINISTRATOR STORAGE, SUBMISSION DELETION & AUDIT LOGGING ENDPOINTS
# =========================================================================

class BulkUploadDeleteRequest(BaseModel):
    upload_ids: List[int]
    permanent: bool = True

class DeleteAllSubmissionsRequest(BaseModel):
    confirmation_phrase: str

class BulkUserDeleteRequest(BaseModel):
    user_ids: List[int]
    preserve_academic_records: bool = True

class DeleteAllUsersRequest(BaseModel):
    confirmation_phrase: str
    preserve_academic_records: bool = True

@router.get("/admin/storage-stats")
def get_storage_stats(
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """Computes real-time physical disk storage used by submissions and identifies orphaned files."""
    uploads = db.query(models.Upload).filter(models.Upload.is_deleted == False).all()
    total_count = len(uploads)
    total_bytes = 0
    tracked_file_paths = set()

    for u in uploads:
        resolved = resolve_upload_file_path(u.file_path)
        if resolved:
            try:
                sz = os.path.getsize(resolved)
                norm_p = os.path.abspath(resolved)
                if norm_p not in tracked_file_paths:
                    total_bytes += sz
                    tracked_file_paths.add(norm_p)
            except Exception:
                pass

    orphaned_bytes = 0
    orphaned_count = 0
    if os.path.exists(UPLOAD_DIR):
        for fname in os.listdir(UPLOAD_DIR):
            fpath = os.path.abspath(os.path.join(UPLOAD_DIR, fname))
            if os.path.isfile(fpath) and fpath not in tracked_file_paths:
                try:
                    orphaned_bytes += os.path.getsize(fpath)
                    orphaned_count += 1
                except Exception:
                    pass

    return {
        "total_submissions": total_count,
        "total_storage_bytes": total_bytes,
        "total_storage_mb": round(total_bytes / (1024 * 1024), 2),
        "orphaned_count": orphaned_count,
        "orphaned_files_count": orphaned_count,
        "orphaned_storage_bytes": orphaned_bytes,
        "orphaned_files_bytes": orphaned_bytes,
        "orphaned_storage_mb": round(orphaned_bytes / (1024 * 1024), 2),
        "orphaned_files_mb": round(orphaned_bytes / (1024 * 1024), 2)
    }

@router.delete("/admin/uploads/{upload_id}")
def delete_individual_upload(
    upload_id: int,
    permanent: bool = Query(True),
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """Deletes an individual submission, cleans physical files if unreferenced, cleans ChromaDB, and logs audit record."""
    upload = db.query(models.Upload).filter(models.Upload.id == upload_id).first()
    if not upload:
        raise HTTPException(status_code=404, detail="Submission not found")

    bytes_reclaimed = 0
    file_path = upload.file_path
    file_name = upload.file_name
    student_name = upload.owner.name if upload.owner else "Unknown"

    from ai_engine import delete_from_chroma
    resolved_fp = resolve_upload_file_path(file_path)
    chroma_keys = [str(upload.id)]
    if file_path:
        chroma_keys.append(os.path.basename(file_path))
    try:
        delete_from_chroma(chroma_keys)
    except Exception as e:
        logger.warning(f"ChromaDB deletion error: {e}")

    db.query(models.SubmissionEvidence).filter(
        (models.SubmissionEvidence.upload_id == upload.id) |
        (models.SubmissionEvidence.reference_upload_id == upload.id)
    ).delete(synchronize_session=False)
    db.query(models.SimilarityMatch).filter(
        (models.SimilarityMatch.source_upload_id == upload.id) |
        (models.SimilarityMatch.target_upload_id == upload.id)
    ).delete(synchronize_session=False)
    db.query(models.DocumentSegment).filter(models.DocumentSegment.upload_id == upload.id).delete(synchronize_session=False)
    db.query(models.PlagiarismCase).filter(models.PlagiarismCase.upload_id == upload.id).delete(synchronize_session=False)
    db.query(models.Evaluation).filter(models.Evaluation.upload_id == upload.id).delete(synchronize_session=False)
    db.query(models.OnlineSourceResult).filter(models.OnlineSourceResult.upload_id == upload.id).delete(synchronize_session=False)
    db.query(models.OnlineSourceJob).filter(models.OnlineSourceJob.upload_id == upload.id).delete(synchronize_session=False)
    db.query(models.Upload).filter(models.Upload.parent_upload_id == upload.id).update({"parent_upload_id": None})
    db.query(models.Upload).filter(models.Upload.reference_upload_id == upload.id).update({"reference_upload_id": None})

    # Physical file cleanup only if no other upload references the same physical file
    if resolved_fp:
        base_name = os.path.basename(resolved_fp)
        other_refs = db.query(models.Upload).filter(
            models.Upload.file_path.like(f"%{base_name}"),
            models.Upload.id != upload.id
        ).count()
        if other_refs == 0:
            try:
                bytes_reclaimed = os.path.getsize(resolved_fp)
                os.remove(resolved_fp)
            except Exception as e:
                logger.warning(f"File removal error: {e}")

    db.delete(upload)

    audit = models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="DELETE_SUBMISSION",
        target_id=str(upload_id),
        target_type="Upload",
        details={
            "file_name": file_name,
            "student_name": student_name,
            "bytes_reclaimed": bytes_reclaimed
        },
        timestamp=datetime.now(timezone.utc)
    )
    db.add(audit)
    db.commit()

    return {
        "success": True,
        "deleted_upload_id": upload_id,
        "message": f"Submission '{file_name}' deleted successfully",
        "bytes_reclaimed": bytes_reclaimed
    }

@router.post("/admin/uploads/bulk-delete")
def bulk_delete_uploads(
    data: BulkUploadDeleteRequest,
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """Deletes multiple selected submissions in a batch transaction."""
    if not data.upload_ids:
        raise HTTPException(status_code=400, detail="No submission IDs provided for deletion")

    deleted_count = 0
    total_bytes_reclaimed = 0
    failed_ids = []

    from ai_engine import delete_from_chroma

    for uid in data.upload_ids:
        upload = db.query(models.Upload).filter(models.Upload.id == uid).first()
        if not upload:
            failed_ids.append(uid)
            continue

        file_path = upload.file_path
        resolved_fp = resolve_upload_file_path(file_path)
        chroma_keys = [str(upload.id)]
        if file_path:
            chroma_keys.append(os.path.basename(file_path))
        try:
            delete_from_chroma(chroma_keys)
        except Exception:
            pass

        db.query(models.SubmissionEvidence).filter(
            (models.SubmissionEvidence.upload_id == upload.id) |
            (models.SubmissionEvidence.reference_upload_id == upload.id)
        ).delete(synchronize_session=False)
        db.query(models.SimilarityMatch).filter(
            (models.SimilarityMatch.source_upload_id == upload.id) |
            (models.SimilarityMatch.target_upload_id == upload.id)
        ).delete(synchronize_session=False)
        db.query(models.DocumentSegment).filter(models.DocumentSegment.upload_id == upload.id).delete(synchronize_session=False)
        db.query(models.PlagiarismCase).filter(models.PlagiarismCase.upload_id == upload.id).delete(synchronize_session=False)
        db.query(models.Evaluation).filter(models.Evaluation.upload_id == upload.id).delete(synchronize_session=False)
        db.query(models.OnlineSourceResult).filter(models.OnlineSourceResult.upload_id == upload.id).delete(synchronize_session=False)
        db.query(models.OnlineSourceJob).filter(models.OnlineSourceJob.upload_id == upload.id).delete(synchronize_session=False)
        db.query(models.Upload).filter(models.Upload.parent_upload_id == upload.id).update({"parent_upload_id": None})
        db.query(models.Upload).filter(models.Upload.reference_upload_id == upload.id).update({"reference_upload_id": None})

        if resolved_fp:
            base_name = os.path.basename(resolved_fp)
            other_refs = db.query(models.Upload).filter(
                models.Upload.file_path.like(f"%{base_name}"),
                models.Upload.id != upload.id
            ).count()
            if other_refs == 0:
                try:
                    total_bytes_reclaimed += os.path.getsize(resolved_fp)
                    os.remove(resolved_fp)
                except Exception:
                    pass

        db.delete(upload)
        deleted_count += 1

    audit = models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="BULK_DELETE_SUBMISSIONS",
        target_id=str(data.upload_ids),
        target_type="Upload",
        details={
            "deleted_count": deleted_count,
            "total_bytes_reclaimed": total_bytes_reclaimed,
            "failed_ids": failed_ids
        },
        timestamp=datetime.now(timezone.utc)
    )
    db.add(audit)
    db.commit()

    return {
        "success": True,
        "deleted_count": deleted_count,
        "total_bytes_reclaimed": total_bytes_reclaimed,
        "failed_ids": failed_ids
    }

@router.post("/admin/uploads/delete-all")
def delete_all_submissions(
    data: DeleteAllSubmissionsRequest,
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """High-risk workflow: Deletes all submissions while preserving assignments, sections, and users."""
    if data.confirmation_phrase.strip().upper() != "DELETE ALL SUBMISSIONS":
        raise HTTPException(
            status_code=400, 
            detail="Confirmation phrase mismatch. Please type exactly 'DELETE ALL SUBMISSIONS' to authorize."
        )

    uploads = db.query(models.Upload).all()
    deleted_count = len(uploads)
    total_bytes_reclaimed = 0

    from ai_engine import delete_from_chroma
    chroma_keys = []
    for u in uploads:
        chroma_keys.append(str(u.id))
        if u.file_path:
            chroma_keys.append(os.path.basename(u.file_path))
    try:
        delete_from_chroma(chroma_keys)
    except Exception:
        pass
    db.query(models.SubmissionEvidence).delete(synchronize_session=False)
    db.query(models.SimilarityMatch).delete(synchronize_session=False)
    db.query(models.DocumentSegment).delete(synchronize_session=False)
    db.query(models.PlagiarismCase).delete(synchronize_session=False)
    db.query(models.Evaluation).delete(synchronize_session=False)
    db.query(models.OnlineSourceResult).delete(synchronize_session=False)
    db.query(models.OnlineSourceJob).delete(synchronize_session=False)

    if os.path.exists(UPLOAD_DIR):
        for fname in os.listdir(UPLOAD_DIR):
            fpath = os.path.join(UPLOAD_DIR, fname)
            if os.path.isfile(fpath):
                try:
                    total_bytes_reclaimed += os.path.getsize(fpath)
                    os.remove(fpath)
                except Exception:
                    pass

    db.query(models.Upload).delete(synchronize_session=False)

    audit = models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="DELETE_ALL_SUBMISSIONS",
        target_id="ALL",
        target_type="Upload",
        details={
            "deleted_count": deleted_count,
            "total_bytes_reclaimed": total_bytes_reclaimed
        },
        timestamp=datetime.now(timezone.utc)
    )
    db.add(audit)
    db.commit()

    return {
        "success": True,
        "deleted_count": deleted_count,
        "total_bytes_reclaimed": total_bytes_reclaimed,
        "message": f"Successfully deleted all {deleted_count} submissions and reclaimed {round(total_bytes_reclaimed / (1024*1024), 2)} MB of storage."
    }

# =========================================================================
# ADMINISTRATOR USER MANAGEMENT & DELETION ENDPOINTS
# =========================================================================

def _purge_user_uploads(user_id: int, db: Session):
    from ai_engine import delete_from_chroma
    ups = db.query(models.Upload).filter(models.Upload.user_id == user_id).all()
    chroma_keys = []
    for up in ups:
        chroma_keys.append(str(up.id))
        if up.file_path:
            chroma_keys.append(os.path.basename(up.file_path))
    if chroma_keys:
        try:
            delete_from_chroma(chroma_keys)
        except Exception:
            pass
    for up in ups:
        resolved_fp = resolve_upload_file_path(up.file_path)
        if resolved_fp:
            base_name = os.path.basename(resolved_fp)
            other_refs = db.query(models.Upload).filter(
                models.Upload.file_path.like(f"%{base_name}"),
                models.Upload.id != up.id,
            ).count()
            if other_refs == 0:
                try:
                    os.remove(resolved_fp)
                except Exception:
                    pass
        db.query(models.SubmissionEvidence).filter(
            (models.SubmissionEvidence.upload_id == up.id) |
            (models.SubmissionEvidence.reference_upload_id == up.id)
        ).delete(synchronize_session=False)
        db.query(models.SimilarityMatch).filter(
            (models.SimilarityMatch.source_upload_id == up.id) |
            (models.SimilarityMatch.target_upload_id == up.id)
        ).delete(synchronize_session=False)
        db.query(models.DocumentSegment).filter(models.DocumentSegment.upload_id == up.id).delete(synchronize_session=False)
        db.query(models.PlagiarismCase).filter(models.PlagiarismCase.upload_id == up.id).delete(synchronize_session=False)
        db.query(models.Evaluation).filter(models.Evaluation.upload_id == up.id).delete(synchronize_session=False)
        db.query(models.OnlineSourceResult).filter(models.OnlineSourceResult.upload_id == up.id).delete(synchronize_session=False)
        db.query(models.OnlineSourceJob).filter(models.OnlineSourceJob.upload_id == up.id).delete(synchronize_session=False)
        db.query(models.Upload).filter(models.Upload.parent_upload_id == up.id).update({"parent_upload_id": None})
        db.query(models.Upload).filter(models.Upload.reference_upload_id == up.id).update({"reference_upload_id": None})
        db.delete(up)


@router.delete("/admin/users/{user_id}")
def delete_user(
    user_id: int,
    preserve_academic_records: bool = Query(True),
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """Deletes or archives a user account with strict safeguards protecting administrators and academic records."""
    if user_id == current_user.id:
        raise HTTPException(status_code=400, detail="Cannot delete your own administrator account.")

    user = db.query(models.User).filter(models.User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User account not found")

    if user.role == "admin":
        active_admins = db.query(models.User).filter(
            models.User.role == "admin",
            models.User.is_deleted == False
        ).count()
        if active_admins <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last active Administrator account. The system requires at least one active administrator.")

    user_email = user.email
    user_role = user.role
    user_name = user.name

    if preserve_academic_records:
        user.is_active = False
        user.is_deleted = True
        user.name = f"{user_name} [Archived]"
        db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == user.id).delete(synchronize_session=False)
        db.query(models.Notification).filter(models.Notification.user_id == user.id).delete(synchronize_session=False)
    else:
        _purge_user_uploads(user.id, db)

        db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == user.id).delete(synchronize_session=False)
        db.query(models.Notification).filter(models.Notification.user_id == user.id).delete(synchronize_session=False)
        db.delete(user)

    audit = models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="DELETE_USER",
        target_id=str(user_id),
        target_type="User",
        details={
            "name": user_name,
            "email": user_email,
            "role": user_role,
            "preserved_academic_records": preserve_academic_records
        },
        timestamp=datetime.now(timezone.utc)
    )
    db.add(audit)
    db.commit()

    return {
        "success": True,
        "status": "archived" if preserve_academic_records else "deleted",
        "message": f"User '{user_email}' ({user_role}) {'archived and academic records preserved' if preserve_academic_records else 'permanently removed'} successfully."
    }

@router.post("/admin/users/bulk-delete")
def bulk_delete_users(
    data: BulkUserDeleteRequest,
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """Bulk deletes selected users with administrator protection."""
    if not data.user_ids:
        raise HTTPException(status_code=400, detail="No user IDs provided")

    target_ids = [uid for uid in data.user_ids if uid != current_user.id]
    if not target_ids:
        raise HTTPException(status_code=400, detail="Cannot delete your own administrator account.")

    deleted_count = 0
    for uid in target_ids:
        u = db.query(models.User).filter(models.User.id == uid).first()
        if not u:
            continue
        if u.role == "admin":
            active_admins = db.query(models.User).filter(
                models.User.role == "admin",
                models.User.is_deleted == False
            ).count()
            if active_admins <= 1:
                continue

        if data.preserve_academic_records:
            u.is_active = False
            u.is_deleted = True
            u.name = f"{u.name} [Archived]"
            db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == u.id).delete(synchronize_session=False)
            db.query(models.Notification).filter(models.Notification.user_id == u.id).delete(synchronize_session=False)
        else:
            _purge_user_uploads(u.id, db)
            db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == u.id).delete(synchronize_session=False)
            db.query(models.Notification).filter(models.Notification.user_id == u.id).delete(synchronize_session=False)
            db.delete(u)

        deleted_count += 1

    audit = models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="BULK_DELETE_USERS",
        target_id=str(target_ids),
        target_type="User",
        details={
            "deleted_count": deleted_count,
            "preserved_records": data.preserve_academic_records
        },
        timestamp=datetime.now(timezone.utc)
    )
    db.add(audit)
    db.commit()

    return {"success": True, "deleted_count": deleted_count}

@router.post("/admin/users/delete-all")
def delete_all_users(
    data: DeleteAllUsersRequest,
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """High-risk action: Deletes all user accounts while permanently protecting the active administrator."""
    if data.confirmation_phrase.strip().upper() != "DELETE ALL USERS":
        raise HTTPException(
            status_code=400, 
            detail="Confirmation phrase mismatch. Please type exactly 'DELETE ALL USERS' to authorize."
        )

    other_users = db.query(models.User).filter(models.User.id != current_user.id).all()
    deleted_count = len(other_users)

    for u in other_users:
        if data.preserve_academic_records:
            u.is_active = False
            u.is_deleted = True
            u.name = f"{u.name} [Archived]"
            db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == u.id).delete(synchronize_session=False)
            db.query(models.Notification).filter(models.Notification.user_id == u.id).delete(synchronize_session=False)
        else:
            _purge_user_uploads(u.id, db)
            db.query(models.EvaluatorSection).filter(models.EvaluatorSection.evaluator_id == u.id).delete(synchronize_session=False)
            db.query(models.Notification).filter(models.Notification.user_id == u.id).delete(synchronize_session=False)
            db.delete(u)

    audit = models.AuditLog(
        admin_id=current_user.id,
        admin_email=current_user.email,
        action_type="DELETE_ALL_USERS",
        target_id="ALL_EXCEPT_CURRENT_ADMIN",
        target_type="User",
        details={
            "deleted_count": deleted_count,
            "protected_admin": current_user.email
        },
        timestamp=datetime.now(timezone.utc)
    )
    db.add(audit)
    db.commit()

    return {
        "success": True,
        "deleted_count": deleted_count,
        "message": f"Successfully processed {deleted_count} user accounts. The active administrator account ({current_user.email}) remains protected and active."
    }

@router.get("/admin/audit-logs")
def get_audit_logs(
    limit: int = 50,
    current_user: models.User = Depends(require_roles("admin")),
    db: Session = Depends(get_db)
):
    """Retrieves immutable audit trail of administrative destructive actions and role modifications."""
    logs = db.query(models.AuditLog).order_by(models.AuditLog.timestamp.desc()).limit(limit).all()
    return [
        {
            "id": l.id,
            "admin_id": l.admin_id,
            "admin_email": l.admin_email,
            "admin_name": l.admin_email,
            "action_type": l.action_type,
            "target_id": l.target_id,
            "target_name": (l.details.get("file_name") or l.details.get("email") or l.details.get("title") or l.details.get("assignment_title")) if isinstance(l.details, dict) else None,
            "target_type": l.target_type,
            "details": (", ".join(f"{k}: {v}" for k, v in l.details.items())) if isinstance(l.details, dict) else (str(l.details) if l.details else ""),
            "timestamp": format_datetime_ist(l.timestamp)
        }
        for l in logs
    ]
