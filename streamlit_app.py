"""
Hosted entry point for Streamlit Community Cloud.

Community Cloud runs only a Streamlit script, so this file starts the FastAPI
backend as a background process on first load (migrations first), then runs
the normal UI. Local development keeps using:
    streamlit run frontend/streamlit_app.py

Configuration comes from the app's Secrets in the Community Cloud dashboard
(see docs/DEPLOYMENT.md). Required: DATABASE_URL, GROQ_API_KEY, ADMIN_PASSWORD.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import uuid
import runpy
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import streamlit as st

ROOT_DIR = Path(__file__).resolve().parent
API_HOST = "127.0.0.1"
STARTUP_TIMEOUT_SECONDS = 300
API_LOG_PATH = Path(tempfile.gettempdir()) / "investigator-api.log"

HOSTED_DEFAULTS = {
    "VECTOR_BACKEND": "pgvector",  # the container disk is not persistent
    "DEMO_MODE": "true",
}
REQUIRED = ("DATABASE_URL", "GROQ_API_KEY", "ADMIN_PASSWORD")


def _load_secrets_into_env() -> None:
    """Expose top-level string secrets as environment variables for both processes."""
    try:
        items = dict(st.secrets)
    except Exception:  # no secrets file (e.g. a local run)
        items = {}
    for key, value in items.items():
        if isinstance(value, (str, int, float, bool)):
            os.environ.setdefault(key, str(value))
    for key, value in HOSTED_DEFAULTS.items():
        os.environ.setdefault(key, value)


def _backend_version() -> str:
    # Cloud can refresh the checkout without restarting its Python process.
    digest = hashlib.sha256()
    for path in sorted((ROOT_DIR / "backend").rglob("*.py")):
        digest.update(path.relative_to(ROOT_DIR).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _api_healthy(process: subprocess.Popen, url: str, instance: str) -> bool:
    if process.poll() is not None:
        return False
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=3) as response:
            return json.load(response).get("instance") == instance
    except (OSError, ValueError):
        return False


def _release_backend(resource: tuple[subprocess.Popen, str]) -> None:
    process, _ = resource
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@st.cache_resource(
    show_spinner="Starting the investigation API...", max_entries=1, on_release=_release_backend,
    validate=lambda resource: resource[0].poll() is None,
)
def _start_backend(version: str) -> tuple[subprocess.Popen, str]:
    # A replacement can start while the previous worker finishes its requests.
    with socket.socket() as listener:
        listener.bind((API_HOST, 0))
        port = listener.getsockname()[1]
    url = f"http://{API_HOST}:{port}"
    migrate = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT_DIR, capture_output=True, text=True,
    )
    if migrate.returncode != 0:
        raise RuntimeError(f"Database migration failed:\n{migrate.stderr[-3000:]}")

    log_file = open(API_LOG_PATH, "w", encoding="utf-8", errors="replace")
    instance = uuid.uuid4().hex
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.app.main:app",
         "--host", API_HOST, "--port", str(port), "--workers", "1"],
        cwd=ROOT_DIR, stdout=log_file, stderr=subprocess.STDOUT,
        env={**os.environ, "INVESTIGATOR_INSTANCE": instance},
    )
    deadline = time.time() + STARTUP_TIMEOUT_SECONDS
    while time.time() < deadline:
        if process.poll() is not None:
            log_file.flush()
            output = API_LOG_PATH.read_text(encoding="utf-8", errors="replace")[-3000:]
            print(output, file=sys.stderr)  # keep it in the Community Cloud logs too
            raise RuntimeError(f"The API process exited during startup:\n{output}")
        if _api_healthy(process, url, instance):
            return process, url
        time.sleep(2)
    _release_backend((process, url))
    raise RuntimeError("The API did not become healthy within 5 minutes.")


def ensure_backend() -> None:
    _, url = _start_backend(_backend_version())
    os.environ["API_BASE_URL"] = url


def _fail(title: str, error: BaseException | str, hint: str) -> None:
    """Show a startup failure inline and as an error pop-up, then stop this run."""
    from frontend.utils.errors import render_error_dialog, report_error

    st.error(f"**{title}.** {error}")
    report_error(title, error, hint=hint, key=f"startup:{title}")
    render_error_dialog()
    st.stop()


_load_secrets_into_env()
missing = [name for name in REQUIRED if not os.environ.get(name)]
if missing:
    _fail(
        "The app is missing required secrets",
        f"Not set: {', '.join(missing)}.",
        "Add them under the app's Settings → Secrets on share.streamlit.io; the app restarts on save.",
    )

try:
    ensure_backend()
except RuntimeError as error:
    _fail(
        "The backend couldn't start",
        error,
        "Refresh the page to try again. If it keeps failing, open Manage app → logs and check DATABASE_URL.",
    )

runpy.run_path(str(ROOT_DIR / "frontend" / "streamlit_app.py"), run_name="__main__")
