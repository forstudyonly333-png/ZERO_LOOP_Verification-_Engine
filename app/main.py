"""Main FastAPI entry point for Renaissance '27 Cash Verification & Pass System."""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import get_settings
from app.database import close_db, connect_db, get_db_error, is_db_connected
from app.routers import admin, admin_verify, auth, gate, public, teacher
from app.security import set_csrf_cookie
from app.templates_env import render

logger = logging.getLogger("ren27")
BASE_DIR = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await connect_db()
        logger.info("MongoDB connected and indexes verified.")
    except Exception as exc:
        # Keep the web service alive so /health and error pages explain the missing
        # MONGODB_URI or Atlas Network Access block instead of crashing in a boot loop.
        logger.error("MongoDB startup connection failed: %s", exc)
    yield
    await close_db()


settings = get_settings()
app = FastAPI(title=f"{settings.event_name} — Cash Verification & Pass System", lifespan=lifespan)

# Mount plain CSS and tiny JS static assets
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.middleware("http")
async def csrf_cookie_middleware(request: Request, call_next):
    """Ensure every browser session has a CSRF cookie and add basic security headers."""
    response = await call_next(request)
    new_token = getattr(request.state, "new_csrf_token", None)
    if new_token:
        set_csrf_cookie(response, new_token)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    return response


@app.exception_handler(RuntimeError)
async def runtime_error_handler(request: Request, exc: RuntimeError):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": str(exc)}, status_code=503)
    return render(
        request,
        "error.html",
        {"status_code": 503, "detail": str(exc)},
        status_code=503,
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code == 303 and exc.headers and exc.headers.get("Location"):
        return RedirectResponse(url=exc.headers["Location"], status_code=303)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    return render(
        request,
        "error.html",
        {"status_code": exc.status_code, "detail": exc.detail},
        status_code=exc.status_code,
    )


@app.get("/health")
async def health_check():
    connected = is_db_connected()
    return {
        "status": "ok" if connected else "degraded",
        "event": settings.event_name,
        "database": "connected" if connected else "disconnected",
        "error": None if connected else get_db_error(),
    }


# Wire all routers
app.include_router(public.router)
app.include_router(auth.router)
app.include_router(teacher.router)
app.include_router(admin_verify.router)
app.include_router(gate.router)
app.include_router(admin.router)
