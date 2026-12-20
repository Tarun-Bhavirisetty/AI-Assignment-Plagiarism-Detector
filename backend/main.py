import os
import logging
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from database import engine, Base, SessionLocal
import models
from routes import router, get_password_hash

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Create database tables if missing
Base.metadata.create_all(bind=engine)


def ensure_schema_migrations(db):
    """Safely apply backward-compatible SQLite schema additions without data loss."""
    def get_cols(table_name: str) -> set[str]:
        rows = db.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
        return {r[1] for r in rows}

    migrations = {
        "users": [
            ("role", "VARCHAR DEFAULT 'student'"),
            ("section_name", "VARCHAR DEFAULT 'CSE-A'"),
            ("is_active", "BOOLEAN DEFAULT 1"),
            ("is_deleted", "BOOLEAN DEFAULT 0"),
        ],
        "assignment_sections": [
            ("is_active", "BOOLEAN DEFAULT 1"),
        ],
        "uploads": [
            ("is_deleted", "BOOLEAN DEFAULT 0"),
            ("similarity_status", "VARCHAR DEFAULT 'Pending Analysis'"),
            ("analysis_status", "VARCHAR DEFAULT 'Pending Analysis'"),
            ("reference_upload_id", "INTEGER REFERENCES uploads(id)"),
            ("comparison_timestamp", "DATETIME"),
            ("detection_method", "VARCHAR"),
            ("exact_hash_match", "BOOLEAN DEFAULT 0"),
            ("normalized_similarity", "FLOAT"),
            ("lexical_similarity", "FLOAT"),
            ("semantic_similarity", "FLOAT"),
            ("sentence_similarity", "FLOAT"),
            ("paragraph_similarity", "FLOAT"),
            ("page_similarity", "FLOAT"),
            ("evidence_count", "INTEGER DEFAULT 0"),
        ],
    }

    for table, cols in migrations.items():
        try:
            existing = get_cols(table)
        except Exception:
            continue
        for col_name, col_def in cols:
            if col_name not in existing:
                try:
                    db.execute(text(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}"))
                    db.commit()
                    logger.info(f"Migration: added {table}.{col_name}")
                except Exception as e:
                    db.rollback()
                    logger.warning(f"Migration warning adding {table}.{col_name}: {e}")

    # One-time safe conversion of legacy IST-naive assignment timestamps to UTC
    try:
        flag = db.query(models.DetectionConfiguration).filter(
            models.DetectionConfiguration.key == "assignments_ist_to_utc_v1"
        ).first()
        if not flag:
            ist_offset = timedelta(hours=5, minutes=30)
            assigns = db.query(models.Assignment).all()
            for a in assigns:
                # Only shift assignments created before our UTC switch (verified via naive IST storage)
                # Double-check against matching assignment_published notification if present
                if a.created_at is not None and a.created_at.tzinfo is None:
                    notif = db.query(models.Notification).filter(
                        models.Notification.type == "assignment_published",
                        models.Notification.title == f"New Assignment: {a.title}",
                    ).order_by(models.Notification.id.asc()).all()
                    should_shift = False
                    if notif:
                        for n in notif:
                            if n.created_at is not None:
                                diff_sec = (a.created_at - n.created_at).total_seconds()
                                # IST stored naively is +19800s ahead of UTC notification timestamp
                                if 18000 <= diff_sec <= 21600:
                                    should_shift = True
                                    break
                    else:
                        # Legacy assignments created before 2026-12-20 without notifications used IST default
                        should_shift = True

                    if should_shift:
                        if a.start_date and a.start_date.tzinfo is None:
                            a.start_date = (a.start_date - ist_offset).replace(tzinfo=timezone.utc)
                        if a.due_date and a.due_date.tzinfo is None:
                            a.due_date = (a.due_date - ist_offset).replace(tzinfo=timezone.utc)
                        if a.late_deadline and a.late_deadline.tzinfo is None:
                            a.late_deadline = (a.late_deadline - ist_offset).replace(tzinfo=timezone.utc)
                        if a.created_at and a.created_at.tzinfo is None:
                            a.created_at = (a.created_at - ist_offset).replace(tzinfo=timezone.utc)
                        if a.updated_at and a.updated_at.tzinfo is None:
                            a.updated_at = (a.updated_at - ist_offset).replace(tzinfo=timezone.utc)
            db.add(models.DetectionConfiguration(
                key="assignments_ist_to_utc_v1",
                value_string=datetime.now(timezone.utc).isoformat()
            ))
            db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"Assignment timezone migration skipped: {e}")

    # One-time safe sync for evaluation records where marks were saved while status stayed Pending Evaluation
    try:
        sync_flag = db.query(models.DetectionConfiguration).filter(
            models.DetectionConfiguration.key == "evaluations_marks_status_sync_v1"
        ).first()
        if not sync_flag:
            stuck_evals = (
                db.query(models.Evaluation)
                .filter(
                    models.Evaluation.marks != None,
                    models.Evaluation.status.in_(["Pending Evaluation", "Submitted", "Ready for Review"]),
                )
                .all()
            )
            repaired_ids = []
            for ev in stuck_evals:
                ev.status = "Resubmission Requested" if ev.decision == "Needs Revision" else "Evaluation Completed"
                repaired_ids.append(ev.id)
            db.add(models.DetectionConfiguration(
                key="evaluations_marks_status_sync_v1",
                value_string=f"{datetime.now(timezone.utc).isoformat()}|repaired={repaired_ids}",
            ))
            db.commit()
            if repaired_ids:
                logger.info(f"Migration: synchronized evaluation status for IDs {repaired_ids}")
    except Exception as e:
        db.rollback()
        logger.warning(f"Evaluation status sync migration skipped: {e}")


app = FastAPI(
    title="MetaGuard API",
    description="AI-Based Upload Monitoring, Academic Integrity & Plagiarism Detection Platform",
    version="2.0.0"
)

# Configure CORS
frontend_url = os.getenv("FRONTEND_URL", "http://localhost:3000").strip().rstrip("/")
origins = list({
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    frontend_url,
})

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routes
app.include_router(router)


@app.on_event("startup")
def startup_event():
    db = SessionLocal()
    try:
        ensure_schema_migrations(db)

        admin_email = "admin@metaguard.com"
        admin = db.query(models.User).filter(models.User.email == admin_email).first()
        if not admin:
            hashed_password = get_password_hash("admin123")
            new_admin = models.User(
                name="Admin",
                email=admin_email,
                password_hash=hashed_password,
                role="admin",
                is_verified=True,
                is_active=True,
                is_deleted=False,
            )
            db.add(new_admin)
            db.commit()
    finally:
        db.close()


@app.get("/")
def read_root():
    return {"message": "Welcome to MetaGuard API. Go to /docs for Swagger UI."}
