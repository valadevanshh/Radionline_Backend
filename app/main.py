import logging
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import engine, SessionLocal
from app.seed import seed_db
from app.routers import auth, reports, doctors, centers, templates, approvals, invoices, case_thread, study_reports, files
from app.routers import public_reports
from app.routers import notifications as notifications_router
from app.routers import center_users, annotations
from app.routers import admin_users
from app.routers import payees as payees_router
from app.routers import referrals as referrals_router
from app.routers import wallet as wallet_router

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__) # reload config

# NOTE: No tables or columns are automatically created by SQLAlchemy.
# All schema creation and DDL changes must be executed via migrations/ SQL scripts.

# Optionally seed initial data if tables already exist
db_session = SessionLocal()
try:
    seed_db(db_session)
except Exception as e:
    logger.info(f"Database seed skipped or pending migration: {e}")
finally:
    db_session.close()

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    openapi_url="/api/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
)

try:
    from app.security import decode_access_token
except ImportError:
    from app.security import decode_access_token

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Ensure billing tables exist on both Postgres and SQLite fallback
try:
    from app.billing import ensure_billing_tables
except ImportError:
    from app.billing import ensure_billing_tables
try:
    ensure_billing_tables(engine)
except Exception as e:
    logger.warning(f"Billing table ensure skipped: {e}")

try:
    from app.routers.case_thread import ensure_report_comment_tables
except ImportError:
    from app.routers.case_thread import ensure_report_comment_tables
try:
    ensure_report_comment_tables(engine)
except Exception as e:
    logger.warning(f"Report comments table ensure skipped: {e}")


# Postpaid columns before soft-delete (startup order: freeze cols first).
try:
    from app.postpaid import ensure_postpaid_columns, start_daily_scheduler
except ImportError:
    from app.postpaid import ensure_postpaid_columns, start_daily_scheduler
try:
    ensure_postpaid_columns()  # no bind — sets module _ensured
except Exception as e:
    logger.warning(f"Postpaid columns ensure skipped: {e}")

try:
    from app.soft_delete import ensure_soft_delete_columns
except ImportError:
    from app.soft_delete import ensure_soft_delete_columns
try:
    ensure_soft_delete_columns(engine)
except Exception as e:
    logger.warning(f"Soft-delete columns ensure skipped: {e}")

try:
    from app.entity_lifecycle import ensure_freeze_and_audit_tables
except ImportError:
    from app.entity_lifecycle import ensure_freeze_and_audit_tables
try:
    ensure_freeze_and_audit_tables(engine)
except Exception as e:
    logger.warning(f"Freeze/audit tables ensure skipped: {e}")


try:
    from app.report_links import ensure_report_link_tables
except ImportError:
    from app.report_links import ensure_report_link_tables
try:
    ensure_report_link_tables(engine)
except Exception as e:
    logger.warning(f"Report public link table ensure skipped: {e}")

try:
    from app.notifications import ensure_user_notification_tables
except ImportError:
    from app.notifications import ensure_user_notification_tables
try:
    ensure_user_notification_tables(engine)
except Exception as e:
    logger.warning(f"User notifications table ensure skipped: {e}")


# Multi-centre access links (+ backfill of existing centre logins) and PACS image marks
try:
    from app.access import ensure_access_tables
except ImportError:
    from app.access import ensure_access_tables
try:
    ensure_access_tables(engine)
except Exception as e:
    logger.warning(f"Centre access / image annotation table ensure skipped: {e}")

# Schema ensures at startup only (never ALTER/CREATE INDEX inside a request).
try:
    from app.routers.wallet import ensure_wallet_tables
except ImportError:
    from app.routers.wallet import ensure_wallet_tables
try:
    ensure_wallet_tables()  # no bind — sets module _ensured
except Exception as e:
    logger.warning(f"Wallet tables ensure skipped: {e}")

try:
    from app.referrals import ensure_referral_tables
except ImportError:
    from app.referrals import ensure_referral_tables
try:
    ensure_referral_tables(engine)
except Exception as e:
    logger.warning(f"Referral tables ensure skipped: {e}")
try:
    start_daily_scheduler()
except Exception as e:
    logger.warning(f"Postpaid daily scheduler skipped: {e}")


# Mount Routers
app.include_router(auth.router, prefix=settings.API_PREFIX)
app.include_router(study_reports.router, prefix=settings.API_PREFIX)
app.include_router(reports.router, prefix=settings.API_PREFIX)
app.include_router(doctors.router, prefix=settings.API_PREFIX)
app.include_router(centers.router, prefix=settings.API_PREFIX)
app.include_router(templates.router, prefix=settings.API_PREFIX)
app.include_router(approvals.router, prefix=settings.API_PREFIX)
app.include_router(invoices.router, prefix=settings.API_PREFIX)
app.include_router(invoices.billing_router, prefix=settings.API_PREFIX)
app.include_router(case_thread.router, prefix=settings.API_PREFIX)
app.include_router(files.router, prefix=settings.API_PREFIX)
app.include_router(public_reports.router, prefix=settings.API_PREFIX)
app.include_router(notifications_router.router, prefix=settings.API_PREFIX)
app.include_router(center_users.router, prefix=settings.API_PREFIX)
app.include_router(annotations.router, prefix=settings.API_PREFIX)
app.include_router(admin_users.router, prefix=settings.API_PREFIX)
from app.routers import managers as managers_router
app.include_router(managers_router.router, prefix=settings.API_PREFIX)
app.include_router(payees_router.router, prefix=settings.API_PREFIX)
app.include_router(referrals_router.router, prefix=settings.API_PREFIX)
app.include_router(wallet_router.router, prefix=settings.API_PREFIX)
try:
    from app.routers import audit_log as audit_log_router
except ImportError:
    from app.routers import audit_log as audit_log_router
app.include_router(audit_log_router.router, prefix=settings.API_PREFIX)


from fastapi import WebSocket, WebSocketDisconnect, Query
from typing import Optional
try:
    from app.websocket import manager
except ImportError:
    from app.websocket import manager

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: Optional[str] = Query(None)):
    if token:
        try:
            payload = decode_access_token(token)
            if not payload:
                await websocket.close(code=1008)
                return
            ws_user_id = payload.get("sub")
        except Exception:
            await websocket.close(code=1008)
            return
    else:
        await websocket.close(code=1008)
        return

    user_details = {
        "userId": str(ws_user_id),
        "role": payload.get("role"),
        "email": payload.get("email"),
    }
    try:
        from app.database import SessionLocal
        with SessionLocal() as db:
            from app.models import UserDB
            u = db.query(UserDB).filter(UserDB.id == int(ws_user_id)).first() if ws_user_id and str(ws_user_id).isdigit() else None
            if u:
                user_details["role"] = u.role
                user_details["email"] = u.email
                meta = u.metadata_ or {}
                user_details["doctorId"] = meta.get("doctorId")
                if u.role == "CENTER":
                    from app import access as access_svc
                    user_details["centerIds"] = set(access_svc.linked_center_ids(db, u) or [])
                elif u.role == "DOCTOR":
                    from app.routers.reports import _doctor_claim_identity_keys
                    try:
                        user_details["doctorKeys"] = {str(k) for k in _doctor_claim_identity_keys(db, u)}
                    except Exception:
                        user_details["doctorKeys"] = {str(meta.get("doctorId") or "")}
    except Exception as e:
        logger.warning(f"Could not build websocket user details: {e}")

    await manager.connect(websocket, ws_user_id, user_details)
    try:
        while True:
            # Keep connection open and receive optional messages
            data = await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:
        logger.warning(f"WebSocket error: {e}")
        manager.disconnect(websocket)

@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "service": settings.PROJECT_NAME,
        "database": engine.dialect.name,
        "fileStorageRoot": settings.FILE_STORAGE_ROOT,
    }
