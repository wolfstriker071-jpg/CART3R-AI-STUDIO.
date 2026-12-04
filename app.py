import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DATABASE_PATH", BASE_DIR / "data" / "studio.sqlite3"))
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
IMAGE_WORKFLOW = Path(os.getenv("IMAGE_WORKFLOW", BASE_DIR / "workflows" / "image_api.json"))
VIDEO_WORKFLOW = Path(os.getenv("VIDEO_WORKFLOW", BASE_DIR / "workflows" / "video_api.json"))
IMAGE_PROMPT_NODE = os.getenv("IMAGE_PROMPT_NODE", "6")
VIDEO_PROMPT_NODE = os.getenv("VIDEO_PROMPT_NODE", "6")

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 8,
    MAX_CONTENT_LENGTH=16 * 1024,
)

# This intentionally supports non-explicit creative work only. This is a basic
# blocklist, not a complete moderation system.
BLOCKED_TERMS = re.compile(
    r"\b(nude|nudes|nudity|porn|pornographic|sexually explicit|explicit sex|"
    r"genitals|sexual intercourse|erotic|fetish|underage|child sexual|"
    r"minor in sexual|teen sex)\b",
    re.IGNORECASE,
)
SAFE_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,180}$")
SAFE_SUBFOLDER = re.compile(r"^[A-Za-z0-9._/-]{0,240}$")
ALLOWED_ASSET_TYPES = {"output", "temp"}


def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prompt_id TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,
                prompt TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS login_attempts (
                remote_addr TEXT PRIMARY KEY,
                attempts INTEGER NOT NULL,
                window_started INTEGER NOT NULL,
                blocked_until INTEGER NOT NULL DEFAULT 0
            )
        """)


def logged_in():
    return session.get("authenticated") is True


def login_required(view):
    from functools import wraps

    @wraps(view)
    def wrapped(*args, **kwargs):
        if not logged_in():
            if request.path.startswith("/api/"):
                return jsonify(error="Please sign in first."), 401
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def safe_prompt(value):
    prompt = (value or "").strip()
    if not prompt:
        return None, "Enter a prompt first."
    if len(prompt) > 1200:
        return None, "Prompts must be 1,200 characters or fewer."
    if BLOCKED_TERMS.search(prompt):
        return None, "That prompt is not allowed. This studio supports non-explicit creative content only."
    return prompt, None


def safe_next_url(target):
    if not target:
        return url_for("index")
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or not target.startswith("/") or target.startswith("//"):
        return url_for("index")
    return target


def login_is_blocked(remote_addr, now=None):
    now = int(now or time.time())
    with db() as conn:
        row = conn.execute(
            "SELECT attempts, window_started, blocked_until FROM login_attempts WHERE remote_addr=?",
            (remote_addr,),
        ).fetchone()
        if row and row["blocked_until"] > now:
            return True
        if row and now - row["window_started"] > 15 * 60:
            conn.execute("DELETE FROM login_attempts WHERE remote_addr=?", (remote_addr,))
        return False


def record_login_failure(remote_addr, now=None):
    now = int(now or time.time())
    with db() as conn:
        row = conn.execute(
            "SELECT attempts, window_started FROM login_attempts WHERE remote_addr=?",
            (remote_addr,),
        ).fetchone()
        if row is None or now - row["window_started"] > 15 * 60:
            conn.execute(
                "INSERT OR REPLACE INTO login_attempts(remote_addr, attempts, window_started, blocked_until) VALUES(?,?,?,0)",
                (remote_addr, 1, now),
            )
            return
        attempts = row["attempts"] + 1
        blocked_until = now + 15 * 60 if attempts >= 8 else 0
        conn.execute(
            "UPDATE login_attempts SET attempts=?, blocked_until=? WHERE remote_addr=?",
            (attempts, blocked_until, remote_addr),
        )


def clear_login_failures(remote_addr):
    with db() as conn:
        conn.execute("DELETE FROM login_attempts WHERE remote_addr=?", (remote_addr,))


def load_workflow(path, prompt_node):
    if not path.exists():
        raise RuntimeError(f"Workflow file not found: {path.name}")
    workflow = json.loads(path.read_text(encoding="utf-8"))
    if prompt_node not in workflow:
        raise RuntimeError(f"Prompt node {prompt_node!r} is missing from {path.name}.")
    if "inputs" not in workflow[prompt_node] or "text" not in workflow[prompt_node]["inputs"]:
        raise RuntimeError("The configured prompt node must contain inputs.text.")
    return workflow


def submit_to_comfy(prompt, kind):
    workflow_path = IMAGE_WORKFLOW if kind == "image" else VIDEO_WORKFLOW
    prompt_node = IMAGE_PROMPT_NODE if kind == "image" else VIDEO_PROMPT_NODE
    workflow = load_workflow(workflow_path, prompt_node)
    workflow[prompt_node]["inputs"]["text"] = prompt
    response = requests.post(
        urljoin(COMFYUI_URL + "/", "prompt"),
        json={"prompt": workflow, "client_id": "cart3r-ai-studio"},
        timeout=(5, 30),
    )
    response.raise_for_status()
    data = response.json()
    if not data.get("prompt_id"):
        raise RuntimeError("The AI server did not return a job ID.")
    return data["prompt_id"]


def comfy_history(prompt_id):
    response = requests.get(
        urljoin(COMFYUI_URL + "/", f"history/{prompt_id}"),
        timeout=(5, 20),
    )
    response.raise_for_status()
    return response.json().get(prompt_id, {})


def outputs_from_history(history):
    assets = []
    for node in history.get("outputs", {}).values():
        for key in ("images", "gifs", "videos"):
            for item in node.get(key, []):
                filename = item.get("filename", "")
                subfolder = item.get("subfolder", "")
                file_type = item.get("type", "output")
                if (
                    filename
                    and SAFE_FILENAME.fullmatch(filename)
                    and SAFE_SUBFOLDER.fullmatch(subfolder)
                    and ".." not in subfolder.split("/")
                    and file_type in ALLOWED_ASSET_TYPES
                ):
                    assets.append({
                        "filename": filename,
                        "subfolder": subfolder,
                        "type": file_type,
                        "media": "video" if key in ("gifs", "videos") else "image",
                    })
    return assets


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; media-src 'self'; "
        "style-src 'self'; script-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    return response


@app.get("/")
@login_required
def index():
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    remote_addr = request.remote_addr or "unknown"
    if request.method == "POST":
        if login_is_blocked(remote_addr):
            flash("Too many sign-in attempts. Wait 15 minutes and try again.", "error")
            return render_template("login.html"), 429

        username = os.getenv("ADMIN_USERNAME", "admin")
        password_hash = os.getenv("ADMIN_PASSWORD_HASH", "")
        password = request.form.get("password", "")
        supplied_user = request.form.get("username", "")
        if not password_hash:
            flash("Server setup is incomplete: set ADMIN_PASSWORD_HASH in your .env file.", "error")
        elif secrets.compare_digest(supplied_user, username) and check_password_hash(password_hash, password):
            clear_login_failures(remote_addr)
            session.clear()
            session.permanent = True
            session["authenticated"] = True
            session["csrf_token"] = secrets.token_urlsafe(32)
            return redirect(safe_next_url(request.args.get("next")))
        else:
            record_login_failure(remote_addr)
            flash("Incorrect username or password.", "error")
    return render_template("login.html")


@app.post("/logout")
@login_required
def logout():
    if request.form.get("csrf_token") != session.get("csrf_token"):
        abort(400)
    session.clear()
    return redirect(url_for("login"))


@app.get("/api/csrf")
@login_required
def csrf():
    return jsonify(token=session.get("csrf_token"))


@app.post("/api/generate")
@login_required
def generate():
    if request.headers.get("X-CSRF-Token") != session.get("csrf_token"):
        return jsonify(error="Security token expired. Refresh the page and try again."), 400
    data = request.get_json(silent=True) or {}
    kind = data.get("kind", "image")
    if kind not in ("image", "video"):
        return jsonify(error="Choose image or video generation."), 400
    prompt, error = safe_prompt(data.get("prompt"))
    if error:
        return jsonify(error=error), 400
    try:
        prompt_id = submit_to_comfy(prompt, kind)
    except requests.RequestException:
        return jsonify(error="Could not reach the local AI server. Check that ComfyUI is running."), 502
    except (RuntimeError, ValueError, json.JSONDecodeError) as exc:
        return jsonify(error=str(exc)), 400
    with db() as conn:
        conn.execute(
            "INSERT INTO jobs(prompt_id, kind, prompt, status, created_at) VALUES(?,?,?,?,?)",
            (prompt_id, kind, prompt, "queued", int(time.time())),
        )
    return jsonify(prompt_id=prompt_id, status="queued")


@app.get("/api/jobs/<prompt_id>")
@login_required
def job_status(prompt_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", prompt_id):
        abort(404)
    with db() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE prompt_id=?", (prompt_id,)).fetchone()
    if row is None:
        abort(404)
    try:
        history = comfy_history(prompt_id)
        if not history:
            return jsonify(status="running", assets=[])
        status_info = history.get("status", {})
        status_text = status_info.get("status_str", "completed")
        assets = outputs_from_history(history)
        status = "completed" if assets else ("failed" if status_text == "error" else "running")
        with db() as conn:
            conn.execute("UPDATE jobs SET status=? WHERE prompt_id=?", (status, prompt_id))
        for asset in assets:
            asset["url"] = url_for(
                "comfy_asset",
                filename=asset["filename"],
                subfolder=asset["subfolder"],
                file_type=asset["type"],
            )
        return jsonify(status=status, assets=assets)
    except requests.RequestException:
        return jsonify(status="running", assets=[], note="Waiting for the AI server.")


@app.get("/asset")
@login_required
def comfy_asset():
    filename = request.args.get("filename", "")
    subfolder = request.args.get("subfolder", "")
    file_type = request.args.get("file_type", "output")
    if (
        not SAFE_FILENAME.fullmatch(filename)
        or not SAFE_SUBFOLDER.fullmatch(subfolder)
        or ".." in subfolder.split("/")
        or file_type not in ALLOWED_ASSET_TYPES
    ):
        abort(400)

    try:
        response = requests.get(
            urljoin(COMFYUI_URL + "/", "view"),
            params={"filename": filename, "subfolder": subfolder, "type": file_type},
            stream=True,
            timeout=(5, 60),
        )
        response.raise_for_status()
    except requests.RequestException:
        abort(502)

    content_type = response.headers.get("Content-Type", "application/octet-stream")
    if not (content_type.startswith("image/") or content_type.startswith("video/")):
        response.close()
        abort(415)
    return Response(
        response.iter_content(chunk_size=8192),
        content_type=content_type,
        headers={"Cache-Control": "private, max-age=300"},
    )


@app.errorhandler(404)
def not_found(_error):
    if request.path.startswith("/api/"):
        return jsonify(error="Not found."), 404
    return "Not found", 404


init_db()

if __name__ == "__main__":
    # Local development only. Use a production WSGI server for internet-facing deployment.
    app.run(host="127.0.0.1", port=5000, debug=False)
