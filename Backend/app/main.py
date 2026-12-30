from fastapi import FastAPI, Request, Response, HTTPException, APIRouter, Depends
from pydantic import BaseModel
from app.utils.timezone import now_ist_aware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from starlette.exceptions import HTTPException as StarletteHTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.db.database import engine, SessionLocal, Base
from app.realtime.socketio_app import socket_app
from app.dependencies import get_tenant_scope
from app.routes.livekit_webhook_routes import router as livekit_webhook_router
import asyncio
from app.services.call_reliability import cleanup_retry_loop
from app.services.meeting_reminder_service import meeting_reminder_loop

# Import models so SQLAlchemy knows about all tables before create_all
from app.db.models import (  # noqa: F401
    user,
    attendance,
    leave,
    task,
    department,
    shift,
    notification,
    office_timing,
    online_status,
    task_comment,
    hiring,
    interview,
    leave_config,
    salary,  # Salary models for salary slip and increment letter
    interview_feedback,
    project,
    project_member,
    meeting,
    call,
    company,
    company_branch,
    branch_admin_assignment,
    expense,
    vendor,
    expense_document,
    task_comment,
    task_attachment,
)
from app.db.models import call_reliability
from app.db.models.vendor import Vendor
from app.db.models.expense_document import ExpenseDocument

from app.routes import (
    user_routes,
    attendance_routes,
    leave_routes,
    expense_routes,
    vendor_routes,
    expense_document_routes,
    leave_calendar_routes,
    task_routes,
    task_comment_routes,
    auth_routes,
    dashboard_routes,
    hiring_routes,
    interview_routes,
    shift_routes,
    department_routes,
    report_routes,
    super_admin_routes,
    subscription_routes,
    company_routes,
    company_salary_structure_routes,
    company_branch_routes,
    branch_admin_assignment_routes,
    chat_routes,
    call_routes,
    wfh_routes,
    salary_routes,  # Salary slip and increment letter routes
    interview_feedback_routes,
    project_routes,
    meeting_routes,
    project_meeting_routes,
    task_attachment_routes,
)
from app.db.models.super_admin import SuperAdmin
from app.core.config import settings
import os


# Create all database tables
try:
    Base.metadata.create_all(bind=engine)
    print("✅ Database tables created/verified successfully")
except Exception as e:
    print(f"⚠️ Warning: Could not create database tables: {e}")

# Lightweight schema safeguard for new columns (MySQL)
try:
    with engine.begin() as conn:
        # Check if 'leave_type' exists on 'leaves' table; if not, add it
        result = conn.execute(
            text(
                """
                SELECT COUNT(*) AS cnt
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'leaves'
                  AND COLUMN_NAME = 'leave_type'
                """
            )
        )
        row = result.first()
        has_leave_type = bool(row[0] if row else 0)
        if not has_leave_type:
            conn.execute(
                text("ALTER TABLE leaves ADD COLUMN leave_type VARCHAR(50) NOT NULL DEFAULT 'annual'")
            )

        for col_name, col_ddl in (
            ("duration_days", "ALTER TABLE leaves ADD COLUMN duration_days DECIMAL(3,1) NOT NULL DEFAULT 1.0"),
            ("leave_session", "ALTER TABLE leaves ADD COLUMN leave_session VARCHAR(20) NULL"),
        ):
            col_result = conn.execute(
                text(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = 'leaves'
                      AND COLUMN_NAME = :col
                    """
                ),
                {"col": col_name},
            )
            col_row = col_result.first()
            if not bool(col_row[0] if col_row else 0):
                conn.execute(text(col_ddl))
        
        # Check if 'work_location' exists on 'attendances' table; if not, add it
        result = conn.execute(
            text(
                """
                SELECT COUNT(*) AS cnt
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'attendances'
                  AND COLUMN_NAME = 'work_location'
                """
            )
        )
        row = result.first()
        has_work_location = bool(row[0] if row else 0)
        if not has_work_location:
            conn.execute(
                text("ALTER TABLE attendances ADD COLUMN work_location VARCHAR(50) DEFAULT 'office'")
            )
            # Update existing records to have 'office' as default
            conn.execute(
                text("UPDATE attendances SET work_location = 'office' WHERE work_location IS NULL")
            )

        # Check if 'project_id' exists on 'meetings' table; if not, add it
        for col_name, col_ddl in (
            ("project_id", "ALTER TABLE meetings ADD COLUMN project_id INT NULL"),
            ("reminder_minutes", "ALTER TABLE meetings ADD COLUMN reminder_minutes INT NULL"),
            ("reminder_sent_at", "ALTER TABLE meetings ADD COLUMN reminder_sent_at DATETIME NULL"),
        ):
            result = conn.execute(
                text(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = 'meetings'
                      AND COLUMN_NAME = :col
                    """
                ),
                {"col": col_name},
            )
            row = result.first()
            if not bool(row[0] if row else 0):
                conn.execute(text(col_ddl))

        # Check if 'company_slug' exists on 'companies' table; if not, add it
        result = conn.execute(
            text(
                """
                SELECT COUNT(*) AS cnt
                FROM information_schema.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE()
                  AND TABLE_NAME = 'companies'
                  AND COLUMN_NAME = 'company_slug'
                """
            )
        )
        row = result.first()
        has_company_slug = bool(row[0] if row else 0)
        if not has_company_slug:
            conn.execute(
                text("ALTER TABLE companies ADD COLUMN company_slug VARCHAR(128) NULL")
            )

        for col_name, col_ddl in (
            ("alternate_phone", "ALTER TABLE users ADD COLUMN alternate_phone VARCHAR(20) NULL"),
            ("pin_hash", "ALTER TABLE users ADD COLUMN pin_hash VARCHAR(255) NULL"),
            ("is_pin_set", "ALTER TABLE users ADD COLUMN is_pin_set TINYINT(1) NOT NULL DEFAULT 0"),
            ("pin_set_at", "ALTER TABLE users ADD COLUMN pin_set_at DATETIME NULL"),
            ("pin_failed_attempts", "ALTER TABLE users ADD COLUMN pin_failed_attempts INT NOT NULL DEFAULT 0"),
            ("pin_locked_until", "ALTER TABLE users ADD COLUMN pin_locked_until DATETIME NULL"),
        ):
            col_result = conn.execute(
                text(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = 'users'
                      AND COLUMN_NAME = :col
                    """
                ),
                {"col": col_name},
            )
            col_row = col_result.first()
            if not bool(col_row[0] if col_row else 0):
                conn.execute(text(col_ddl))

        for table_name, col_name, col_ddl in (
            ("calls", "presenter_user_id", "ALTER TABLE calls ADD COLUMN presenter_user_id INT NULL"),
            ("calls", "screen_share_generation", "ALTER TABLE calls ADD COLUMN screen_share_generation INT NOT NULL DEFAULT 0"),
            ("call_participants", "deleted_at", "ALTER TABLE call_participants ADD COLUMN deleted_at DATETIME NULL"),
            ("call_participants", "intentional_leave", "ALTER TABLE call_participants ADD COLUMN intentional_leave TINYINT(1) NOT NULL DEFAULT 0"),
            ("chat_messages", "message_type", "ALTER TABLE chat_messages ADD COLUMN message_type VARCHAR(30) NOT NULL DEFAULT 'text'"),
            ("chat_messages", "is_system_message", "ALTER TABLE chat_messages ADD COLUMN is_system_message TINYINT(1) NOT NULL DEFAULT 0"),
            ("chat_messages", "call_id", "ALTER TABLE chat_messages ADD COLUMN call_id INT NULL"),
        ):
            col_result = conn.execute(
                text(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = :tbl
                      AND COLUMN_NAME = :col
                    """
                ),
                {"tbl": table_name, "col": col_name},
            )
            col_row = col_result.first()
            if not bool(col_row[0] if col_row else 0):
                conn.execute(text(col_ddl))
except Exception as _e:
    # Fail-soft: app will still boot; detailed error returned via middleware if used
    pass

# Populate missing `company_slug` values (best-effort).
try:
    from app.db.models.company import Company
    from app.utils.slug import generate_unique_company_slug

    with SessionLocal() as db:
        # Only update rows with missing/empty slug to avoid unnecessary collisions.
        companies = db.query(Company).all()
        updated_any = False
        for c in companies:
            if getattr(c, "company_slug", None):
                continue
            c.company_slug = generate_unique_company_slug(
                db, c.company_name, exclude_company_id=int(c.company_id)
            )
            updated_any = True
        if updated_any:
            db.commit()
except Exception:
    # Fail-soft; slug-based routing might 404 until slugs are present.
    pass

# Initialize FastAPI
app = FastAPI(
    title="Testing Employee Management System",
    version="1.0"
)

app.mount("/socket.io", socket_app)

# Note: If you get 413 Payload Too Large errors, configure your web server:
# - nginx: client_max_body_size 50M;
# - Apache: LimitRequestBody 52428800
# - Gunicorn: --limit-request-line 8190 --limit-request-field_size 8190

@app.on_event("startup")
def create_initial_super_admin():
    db: Session = SessionLocal()
    try:
        # Check if any SuperAdmin exists
        existing = db.query(SuperAdmin).first()
        if existing:
            return

        # Create default Super Admin
        default_admin = SuperAdmin(
            name="Default Super Admin",
            email="superadmin@example.com",
            contact_no="9999999999",
            # if you add a password field later, set hashed_password here
        )
        db.add(default_admin)
        db.commit()
        db.refresh(default_admin)
        print("✅ Initial Super Admin created:", default_admin.email)
    except Exception as e:
        print("⚠️ Could not create initial Super Admin:", e)
    finally:
        db.close()

# -------------------------------------------------
# Call background workers
# -------------------------------------------------

_call_timeout_recovery_task = None
_call_cleanup_retry_task = None
_meeting_reminder_task = None


@app.on_event("startup")
async def start_call_background_workers():
    global _call_timeout_recovery_task
    global _call_cleanup_retry_task
    global _meeting_reminder_task

    # Call timeout recovery worker
    if (
        _call_timeout_recovery_task is None
        or _call_timeout_recovery_task.done()
    ):
        _call_timeout_recovery_task = asyncio.create_task(
            call_routes.call_timeout_recovery_loop()
        )

    # LiveKit cleanup retry worker
    if (
        _call_cleanup_retry_task is None
        or _call_cleanup_retry_task.done()
    ):
        _call_cleanup_retry_task = asyncio.create_task(
            cleanup_retry_loop()
        )

    # Meeting reminder scheduler worker
    if (
        _meeting_reminder_task is None
        or _meeting_reminder_task.done()
    ):
        _meeting_reminder_task = asyncio.create_task(
            meeting_reminder_loop()
        )

    print("✅ Call timeout recovery worker started")
    print("✅ LiveKit cleanup retry worker started")
    print("✅ Meeting reminder scheduler started")


@app.on_event("shutdown")
async def stop_call_background_workers():
    global _call_timeout_recovery_task
    global _call_cleanup_retry_task
    global _meeting_reminder_task

    tasks = [
        _call_timeout_recovery_task,
        _call_cleanup_retry_task,
        _meeting_reminder_task,
    ]

    for task in tasks:
        if task is not None and not task.done():
            task.cancel()

            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                print("Call background worker shutdown error:", repr(exc))

    _call_timeout_recovery_task = None
    _call_cleanup_retry_task = None
    _meeting_reminder_task = None

    print("✅ Call timeout recovery worker stopped")
    print("✅ LiveKit cleanup retry worker stopped")
    print("✅ Meeting reminder scheduler stopped")

    
# ✅ Serve static files (profile photos, selfies, etc.)
os.makedirs("static", exist_ok=True)
os.makedirs("static/profile_photos", exist_ok=True)
os.makedirs("static/selfies", exist_ok=True)
app.mount("/static", StaticFiles(directory="static"), name="static")
# --------------------------
# CORS (for React dev server)
# --------------------------
# --------------------------
# ✅ CORS Configuration
# --------------------------

# Allowed origins for CORS
origins = [
    # "https://staffly.space",    # Direct backend access
    # "https://www.staffly.space",
    # "https://stafflyhrms.netlify.app",  # Production deployment
    # "https://api.staffly.space",
    "https://testing.staffly.space",           # Frontend (new custom domain on Netlify)
    "https://api-testing.staffly.space",    # Optional: backend domain (Swagger/tests)
    "https://stafflysuperadmin.netlify.app"     # Super Admin frontend
]
if not settings.is_production:
    origins.extend([
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ])

# Configure CORS middleware with detailed settings
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,  # Allow all origins for development
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
    allow_headers=["*"],
    expose_headers=["*"],
    max_age=600
)


# -------------------------------------------------------------------
# Platform routers (no company_slug) — auth, companies, super-admin, etc.
# -------------------------------------------------------------------
app.include_router(livekit_webhook_router)
app.include_router(auth_routes.router)
app.include_router(super_admin_routes.router)
app.include_router(subscription_routes.router)
app.include_router(company_routes.router)
app.include_router(company_salary_structure_routes.router)
app.include_router(company_branch_routes.router)
app.include_router(branch_admin_assignment_routes.router)

# -------------------------------------------------------------------
# Tenant routing only: /{company_slug}/<tenant-endpoint>
# -------------------------------------------------------------------
# All company-scoped APIs are reachable only via company_slug.
# get_tenant_scope() resolves slug -> company_id and checks access.
tenant_router = APIRouter(
    prefix="/{company_slug}",
    dependencies=[Depends(get_tenant_scope)],
)

tenant_router.include_router(user_routes.router)
tenant_router.include_router(attendance_routes.router)
tenant_router.include_router(leave_routes.router)
tenant_router.include_router(expense_routes.router)
tenant_router.include_router(vendor_routes.router)
tenant_router.include_router(expense_document_routes.router)
tenant_router.include_router(leave_calendar_routes.router)
tenant_router.include_router(task_routes.router)
tenant_router.include_router(task_comment_routes.router)
tenant_router.include_router(task_attachment_routes.router)
tenant_router.include_router(dashboard_routes.router)
tenant_router.include_router(hiring_routes.router)
tenant_router.include_router(interview_routes.router)
tenant_router.include_router(shift_routes.router)
tenant_router.include_router(department_routes.router)
tenant_router.include_router(report_routes.router)
tenant_router.include_router(chat_routes.router)
tenant_router.include_router(call_routes.router)
tenant_router.include_router(wfh_routes.router)
tenant_router.include_router(salary_routes.router)
tenant_router.include_router(interview_feedback_routes.router)
tenant_router.include_router(project_routes.router)
tenant_router.include_router(meeting_routes.router)
tenant_router.include_router(project_meeting_routes.router)

app.include_router(tenant_router)

def _apply_cors_headers(request: Request, response: JSONResponse) -> JSONResponse:
    """Attach valid CORS headers matching CORSMiddleware rules on error responses."""
    request_origin = request.headers.get("origin")
    if request_origin and request_origin in origins:
        response.headers["Access-Control-Allow-Origin"] = request_origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Vary"] = "Origin"
    else:
        response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS, PATCH"
    response.headers["Access-Control-Allow-Headers"] = "*"
    return response


# Global exception handlers to ensure CORS headers are always included
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    response = JSONResponse(
        status_code=exc.status_code,
        content=jsonable_encoder({"detail": exc.detail}),
    )
    return _apply_cors_headers(request, response)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # Make validation errors JSON-safe (ctx.error can be an Exception)
    safe_errors = []
    for err in exc.errors():
        ctx = err.get("ctx")
        if ctx and isinstance(ctx.get("error"), Exception):
            ctx = {**ctx, "error": str(ctx["error"])}
            err = {**err, "ctx": ctx}
        safe_errors.append(err)

    content = jsonable_encoder({"detail": safe_errors, "body": exc.body})
    response = JSONResponse(status_code=422, content=content)
    return _apply_cors_headers(request, response)


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    response = JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "error": str(exc)},
    )
    return _apply_cors_headers(request, response)

@app.get("/")
async def home():
    return {"message": "Testing Employee Management System API is running"}

@app.get("/test-cors", tags=["Test"], include_in_schema=False)
async def test_cors():
    """
    Test endpoint to verify CORS is working correctly
    """
    return {
        "status": "success",
        "message": "CORS is working! If you can see this, your frontend can communicate with the backend.",
        "timestamp": "2024-01-01T00:00:00Z",
        "endpoints_tested": [
            "/tasks/notifications",
            "/shift/notifications"
        ]
    }

@app.options("/tasks/notifications", tags=["Test"], include_in_schema=False)
async def test_task_notifications_cors():
    """Preflight handler for task notifications"""
    return {"message": "CORS preflight successful for task notifications"}

@app.options("/shift/notifications", tags=["Test"], include_in_schema=False)
async def test_shift_notifications_cors():
    """Preflight handler for shift notifications"""
    return {"message": "CORS preflight successful for shift notifications"}


class ServerTimeResponse(BaseModel):
    server_time: str
    timezone: str
    offset: str


@app.get(
    "/server-time",
    response_model=ServerTimeResponse,
    tags=["Time"],
    summary="Get authoritative server time in IST",
)
async def get_server_time(response: Response):
    """Return current server time in Asia/Kolkata (+05:30) without caching."""
    response.headers["Cache-Control"] = "no-store"
    return {
        "server_time": now_ist_aware().isoformat(timespec="seconds"),
        "timezone": "Asia/Kolkata",
        "offset": "+05:30",
    }
