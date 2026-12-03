"""FastAPI application entry point."""

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

SECRET_KEY = os.getenv("SECRET_KEY", "").strip()
if not SECRET_KEY:
    raise RuntimeError("SECRET_KEY must be configured in the local .env file.")

from app.database import init_db
from app.routes.auth import router as auth_router
from app.routes.admin_features import router as admin_features_router
from app.routes.openwa import router as openwa_router
from app.session import SignedSessionMiddleware


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Rental Property Verification and Management System", lifespan=lifespan)
app.add_middleware(
    SignedSessionMiddleware,
    secret_key=SECRET_KEY,
    cookie_name="rental_admin_session",
    max_age=3600,
)
app.mount("/static", StaticFiles(directory=PROJECT_ROOT / "app" / "static"), name="static")
app.include_router(auth_router)
app.include_router(admin_features_router)
app.include_router(openwa_router)

@app.get("/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}
