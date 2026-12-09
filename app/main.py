import gzip
import json
import os
import re
import sqlite3
import secrets
import threading
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone, timedelta
from bottle import Bottle, request, response, static_file, run

from app.database import (
    get_db, init_db, hash_password, verify_password, encrypt_secret, decrypt_secret,
    normalize_project_task_order, get_attachments_dir,
    reset_request_perf, get_request_perf, emit_structured_log
)
from app.seed import seed_database
from app import charter as charter_module
from app import users as users_module
from app.gantt_parser import (
    parse_gantt_file, generate_sample_gantt_csv, generate_sample_gantt_excel, AVATAR_COLORS
)
from app.notifier import (
    notify_task_assigned, notify_task_completed, run_all_due_date_checks,
    send_test_email, get_settings, start_background_scheduler
)

app = Bottle()

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATIC_DIR = os.path.join(BASE_DIR, "static")

def get_now_iso():
    return datetime.now(timezone.utc).isoformat()

def json_serial_default(obj):
    if isinstance(obj, sqlite3.Row):
        return dict(obj)
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    try:
        return dict(obj)
    except Exception:
        return str(obj)

def json_response(data, status=200):
    response.status = status
    response.content_type = "application/json"
    raw = json.dumps(data, default=json_serial_default).encode("utf-8")
    if len(raw) > 1024 and "gzip" in (request.headers.get("Accept-Encoding") or "").lower():
        response.set_header("Content-Encoding", "gzip")
        response.set_header("Vary", "Accept-Encoding")
        return gzip.compress(raw, compresslevel=5)
    return raw

import math

def safe_float(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        f = float(val)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except (ValueError, TypeError):
        return default

def safe_int(val, default=None):
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default

def clean_text(val):
    if val is None:
        return ""
    return " ".join(str(val).strip().split())

def clean_assignee_name(name):
    if not name:
        return name
    return re.sub(r'\s*\((member|Member)\)', '', str(name), flags=re.I).strip()

def compute_task_status_flag(t_dict, today_str=None):
    if not today_str:
        today_str = datetime.now().strftime("%Y-%m-%d")
    status = str(t_dict.get("status") or "").lower()
    if status == "done":
        return "On Track"
    new_due = str(t_dict.get("new_due_date") or "").strip()[:10]
    actual_due = str(t_dict.get("due_date") or "").strip()[:10]
    if new_due and new_due not in ("", "none", "null", "undefined", "None"):
        if new_due < today_str:
            return "Overdue"
        return "On Track"
    if actual_due and actual_due not in ("", "none", "null", "undefined", "None"):
        if actual_due < today_str:
            return "Overdue"
        return "On Track"
    return "On Track"

def _fmt_audit_val(val):
    if val is None or val == "":
        return "—"
    if isinstance(val, bool):
        return "Yes" if val else "No"
    if isinstance(val, (list, tuple)):
        return ", ".join(str(x) for x in val) if val else "—"
    s = str(val).strip()
    return s if s else "—"

def record_activity(conn, project_id, user_name, action, details, task_id=None):
    if user_name in ("User", "System", "Admin", "Manager", "Lead", None, ""):
        u = get_current_user()
        if u:
            user_name = u.get("full_name") or u.get("username") or user_name
    now_str = get_now_iso()
    conn.execute("""
        INSERT INTO activity_logs (project_id, task_id, user_name, action, details, timestamp)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (project_id, task_id, user_name or "User", action, details, now_str))

def record_audit_log(
    conn,
    action_type,
    entity_type,
    summary,
    *,
    user=None,
    entity_id=None,
    entity_name=None,
    project_id=None,
    project_name=None,
    task_id=None,
    changes=None,
):
    """
    Record an immutable audit entry in `audit_logs` capturing actor, action,
    entity metadata, and structured field-level old -> new diffs.
    """
    try:
        if user is None:
            user = get_current_user()
        user_id = user.get("user_id") if user else None
        username = (user.get("username") if user else None) or "System"
        full_name = (user.get("full_name") if user else None) or username
        user_role = (user.get("role") if user else None) or "system"

        if project_id and not project_name:
            try:
                p_row = conn.execute("SELECT name FROM projects WHERE id = ?", (project_id,)).fetchone()
                if p_row:
                    project_name = p_row["name"]
            except Exception:
                pass

        clean_changes = []
        if changes:
            for ch in changes:
                if isinstance(ch, dict):
                    clean_changes.append({
                        "field": str(ch.get("field") or ""),
                        "old": _fmt_audit_val(ch.get("old")),
                        "new": _fmt_audit_val(ch.get("new")),
                    })

        now_str = get_now_iso()
        conn.execute("""
            INSERT INTO audit_logs (
                user_id, username, full_name, user_role,
                action_type, entity_type, entity_id, entity_name,
                project_id, project_name, task_id,
                summary, changes_json, timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id, username, full_name, user_role,
            str(action_type or "UPDATE").upper(), str(entity_type or "system").lower(),
            entity_id, entity_name,
            project_id, project_name, task_id,
            summary, json.dumps(clean_changes), now_str
        ))
    except Exception as e:
        print(f"[AuditLog] Warning: failed to record audit log: {e}")

@app.hook("before_request")
def start_perf_timer():
    path = request.path or ""
    if path.startswith("/api/auth/login") or path.startswith("/api/tasks") or path.startswith("/api/projects"):
        request._perf_start = time.perf_counter()
        reset_request_perf()

@app.hook("after_request")
def enable_cors():
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Origin, Accept, Content-Type, X-Requested-With, X-CSRF-Token, Authorization"
    t0 = getattr(request, "_perf_start", None)
    if t0 is not None and request.method != "OPTIONS":
        total_ms = round((time.perf_counter() - t0) * 1000, 2)
        metrics = get_request_perf()
        emit_structured_log(
            "perf_timing",
            method=request.method,
            path=request.path,
            status=response.status_code,
            total_ms=total_ms,
            **metrics,
        )

@app.route("/<:re:.*>", method="OPTIONS")
def enable_cors_generic_route():
    return ""

# ==================== STATIC FILES ====================

@app.get("/")
def serve_index():
    response.set_header("Cache-Control", "no-cache, no-store, must-revalidate")
    return static_file("index.html", root=STATIC_DIR)

@app.get("/static/<filepath:path>")
def serve_static(filepath):
    if request.query.get("v"):
        response.set_header("Cache-Control", "public, max-age=31536000, immutable")
    else:
        response.set_header("Cache-Control", "no-cache, no-store, must-revalidate")
    if filepath.endswith((".js", ".css")) and "gzip" in (request.headers.get("Accept-Encoding") or "").lower():
        full_path = os.path.abspath(os.path.join(STATIC_DIR, filepath))
        if full_path.startswith(os.path.abspath(STATIC_DIR)) and os.path.isfile(full_path):
            with open(full_path, "rb") as f:
                raw = f.read()
            if len(raw) > 1024:
                response.content_type = "application/javascript; charset=utf-8" if filepath.endswith(".js") else "text/css; charset=utf-8"
                response.set_header("Content-Encoding", "gzip")
                response.set_header("Vary", "Accept-Encoding")
                return gzip.compress(raw, compresslevel=5)
    return static_file(filepath, root=STATIC_DIR)

@app.get("/favicon.ico")
def serve_favicon():
    return ""

@app.get("/health")
@app.get("/_health")
@app.get("/api/health")
def health_check():
    return json_response({"status": "healthy", "service": "ProjectPulse", "timestamp": get_now_iso()})

# ==================== AUTHENTICATION & ROLE PERMISSIONS ====================

_SESSION_CACHE = {}
_SESSION_CACHE_LOCK = threading.Lock()
_SESSION_CACHE_TTL_SEC = 30.0

def invalidate_session_cache(token=None, user_id=None):
    with _SESSION_CACHE_LOCK:
        if token is not None:
            _SESSION_CACHE.pop(token, None)
        elif user_id is not None:
            to_del = [k for k, (u, _) in _SESSION_CACHE.items() if u and u.get("user_id") == user_id]
            for k in to_del:
                _SESSION_CACHE.pop(k, None)
        else:
            _SESSION_CACHE.clear()

def get_current_user():
    auth_header = request.headers.get("Authorization", "")
    token = None
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.get_cookie("pp_token")
    if not token:
        token = request.query.get("token")
    
    if not token:
        return None

    now_mono = time.monotonic()
    with _SESSION_CACHE_LOCK:
        cached = _SESSION_CACHE.get(token)
        if cached and cached[1] > now_mono:
            return dict(cached[0])
    
    with get_db() as conn:
        session = conn.execute("""
            SELECT s.*, u.id as user_id, u.username, u.email, u.full_name, u.role, u.avatar_color,
                   COALESCE(u.is_active, 1) as is_active,
                   COALESCE(u.must_reset_password, 0) as must_reset_password
            FROM sessions s
            JOIN users u ON s.user_id = u.id
            WHERE s.token = ? AND s.expires_at > datetime('now')
        """, (token,)).fetchone()
        if not session or session.get("is_active") == 0:
            invalidate_session_cache(token=token)
            return None
        with _SESSION_CACHE_LOCK:
            if len(_SESSION_CACHE) > 512:
                _SESSION_CACHE.clear()
            _SESSION_CACHE[token] = (dict(session), now_mono + _SESSION_CACHE_TTL_SEC)
        return session

def get_user_role(user=None):
    if user is None:
        user = get_current_user()
    if not user:
        return "admin"  # Default fallback for unauthenticated test requests or scripts
    return str(user.get("role", "admin")).strip().lower()

def is_full_access(user=None):
    role = get_user_role(user)
    return role in ("admin", "pm", "manager", "project manager")

def is_progress_only(user=None):
    role = get_user_role(user)
    return role in ("assignee", "member", "viewer")

CHARTER_STRIP_FIELDS = {
    "project_code", "cas_no", "customer_name", "chemist_name", "project_manager",
    "project_owner", "task_owner", "po_number", "po_value", "project_scope",
    "received_date", "delivery_date", "total_deliverable_quantity", "actual_deliverable_quantity", "tech_pack"
}

def sanitize_project_for_user(proj, user=None):
    if not proj:
        return proj
    if user is None:
        user = get_current_user()
    if user and not is_full_access(user):
        if isinstance(proj, dict):
            return {k: v for k, v in proj.items() if k not in CHARTER_STRIP_FIELDS}
        elif hasattr(proj, "keys"):
            return {k: proj[k] for k in proj.keys() if k not in CHARTER_STRIP_FIELDS}
    return dict(proj) if not isinstance(proj, dict) else proj

def sanitize_projects_for_user(projects, user=None):
    if projects is None:
        return projects
    if user is None:
        user = get_current_user()
    if user and not is_full_access(user):
        if isinstance(projects, list):
            return [sanitize_project_for_user(p, user) for p in projects]
        return sanitize_project_for_user(projects, user)
    if isinstance(projects, list):
        return [dict(p) if not isinstance(p, dict) else p for p in projects]
    return dict(projects) if not isinstance(projects, dict) else projects

def check_project_owner_match(owner_str, user):
    """
    Checks if owner_str (from project_owner or project_manager in Project Charter)
    matches the given user's username (case-insensitive, ignoring leading/trailing whitespace).
    """
    if not owner_str or not user:
        return False
    u_name = (user.get("username") or "").strip().lower()
    if not u_name:
        return False
    clean_owner = owner_str.strip().lower()
    if clean_owner == u_name:
        return True
    parts = [p.strip().lower() for p in re.split(r'[,/;|]', owner_str) if p.strip()]
    if u_name in parts:
        return True
    u_full = (user.get("full_name") or "").strip().lower()
    if u_full and (clean_owner == u_full or u_full in parts):
        return True
    return False

def user_has_assigned_projects(conn, user):
    """
    Checks if a user is assigned as Project Owner (or manager) to at least one project.
    """
    if not user:
        return False
    u_name = (user.get("username") or "").strip().lower()
    u_full = (user.get("full_name") or "").strip().lower()
    if not u_name:
        return False
    row = conn.execute("""
        SELECT id FROM projects
        WHERE LOWER(TRIM(COALESCE(project_owner, project_manager, ''))) = ?
           OR (',' || REPLACE(REPLACE(LOWER(COALESCE(project_owner, project_manager, '')), ', ', ','), ' ,', ',') || ',') LIKE ('%,' || ? || ',%')
           OR (? != '' AND LOWER(TRIM(COALESCE(project_owner, project_manager, ''))) = ?)
           OR (? != '' AND (',' || REPLACE(REPLACE(LOWER(COALESCE(project_owner, project_manager, '')), ', ', ','), ' ,', ',') || ',') LIKE ('%,' || ? || ',%'))
        LIMIT 1
    """, (u_name, u_name, u_full, u_full, u_full, u_full)).fetchone()
    return row is not None

def user_can_access_project(user, project_id, conn=None):
    """
    Enforces project-level access control based on the Project Owner field in the Project Charter:
    - Administrators (role='admin') retain unrestricted access to all projects.
    - Unauthenticated internal requests (where role defaults to 'admin') retain access.
    - For lead users, assignees, and members: if they are not assigned with any project,
      they have access to all projects listed as usual. If assigned to specific projects,
      they are restricted to their assigned projects.
    - Project owners (e.g. PMs) only have access if their username matches the project's
      Project Charter 'project_owner' (or 'project_manager').
    """
    if not user:
        return True
    role = get_user_role(user)
    if role == "admin" or is_full_access(user):
        return True

    def _eval(c):
        # If user is a lead, assignee, or member and not assigned with any project, grant access to all projects as usual
        if role in ("lead", "assignee", "member", "viewer", "team lead") and not user_has_assigned_projects(c, user):
            return True

        p = c.execute("SELECT id, project_owner, project_manager FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not p:
            return False
        owner_val = p["project_owner"] or p["project_manager"] or ""
        return check_project_owner_match(owner_val, user)

    if conn:
        return _eval(conn)
    else:
        with get_db() as c:
            return _eval(c)

def verify_project_access(project_id, user=None, conn=None):
    if user is None:
        user = get_current_user()
    if not user_can_access_project(user, project_id, conn):
        return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
    return None

def get_all_projects_aggregated(conn, user=None):
    if user is None:
        user = get_current_user()
    role = get_user_role(user) if user else "admin"

    if is_full_access(user) or (role in ("lead", "assignee", "member", "viewer", "team lead") and not user_has_assigned_projects(conn, user)):
        return conn.execute("""
            SELECT
                p.*,
                COUNT(t.id) as total_tasks,
                SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END) as completed_tasks,
                SUM(CASE WHEN t.status != 'done' AND COALESCE(NULLIF(t.new_due_date, ''), t.due_date) < date('now') AND COALESCE(NULLIF(t.new_due_date, ''), t.due_date) IS NOT NULL AND COALESCE(NULLIF(t.new_due_date, ''), t.due_date) != '' THEN 1 ELSE 0 END) as overdue_tasks,
                COALESCE(SUM(t.actual_hours), 0) as total_actual_hours,
                COALESCE(SUM(t.estimated_hours), 0) as total_estimated_hours
            FROM projects p
            LEFT JOIN tasks t ON t.project_id = p.id
            GROUP BY p.id
            ORDER BY p.updated_at DESC
        """).fetchall()
    else:
        u_name = (user.get("username") or "").strip().lower()
        u_full = (user.get("full_name") or "").strip().lower()
        return conn.execute("""
            SELECT
                p.*,
                COUNT(t.id) as total_tasks,
                SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END) as completed_tasks,
                SUM(CASE WHEN t.status != 'done' AND COALESCE(NULLIF(t.new_due_date, ''), t.due_date) < date('now') AND COALESCE(NULLIF(t.new_due_date, ''), t.due_date) IS NOT NULL AND COALESCE(NULLIF(t.new_due_date, ''), t.due_date) != '' THEN 1 ELSE 0 END) as overdue_tasks,
                COALESCE(SUM(t.actual_hours), 0) as total_actual_hours,
                COALESCE(SUM(t.estimated_hours), 0) as total_estimated_hours
            FROM projects p
            LEFT JOIN tasks t ON t.project_id = p.id
            WHERE LOWER(TRIM(COALESCE(p.project_owner, p.project_manager, ''))) = ?
               OR (',' || REPLACE(REPLACE(LOWER(COALESCE(p.project_owner, p.project_manager, '')), ', ', ','), ' ,', ',') || ',') LIKE ('%,' || ? || ',%')
               OR (? != '' AND LOWER(TRIM(COALESCE(p.project_owner, p.project_manager, ''))) = ?)
               OR (? != '' AND (',' || REPLACE(REPLACE(LOWER(COALESCE(p.project_owner, p.project_manager, '')), ', ', ','), ' ,', ',') || ',') LIKE ('%,' || ? || ',%'))
            GROUP BY p.id
            ORDER BY p.updated_at DESC
        """, (u_name, u_name, u_full, u_full, u_full, u_full)).fetchall()

def get_bootstrap_payload(conn, user_id=None, active_project_id=None):
    req_user = None
    if user_id:
        req_user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not req_user:
        req_user = get_current_user()

    projects = get_all_projects_aggregated(conn, req_user)

    if not projects:
        return {
            "projects": [],
            "current_project": None,
            "tasks": [],
            "charter": None
        }

    target_id = active_project_id
    if not target_id or not any(p["id"] == target_id for p in projects):
        target_id = projects[0]["id"]

    project = conn.execute("SELECT * FROM projects WHERE id = ?", (target_id,)).fetchone()
    members = conn.execute("SELECT * FROM members WHERE project_id = ? ORDER BY name", (target_id,)).fetchall()
    sprints = conn.execute("SELECT * FROM sprints WHERE project_id = ? ORDER BY start_date DESC", (target_id,)).fetchall()
    milestones = conn.execute("SELECT * FROM milestones WHERE project_id = ? ORDER BY due_date ASC", (target_id,)).fetchall()

    current_project = dict(project) if project else None
    if current_project:
        current_project["members"] = members
        current_project["sprints"] = sprints
        current_project["milestones"] = milestones

    tasks_raw = conn.execute("""
        SELECT t.*,
            m.name as assignee_name, m.avatar_color as assignee_avatar, m.role as assignee_role,
            s.name as sprint_name
        FROM tasks t
        LEFT JOIN members m ON t.assignee_id = m.id
        LEFT JOIN sprints s ON t.sprint_id = s.id
        WHERE t.project_id = ?
        ORDER BY t.order_index ASC, t.id ASC
    """, (target_id,)).fetchall()

    subtasks_raw = conn.execute("""
        SELECT s.* FROM subtasks s 
        JOIN tasks t ON s.task_id = t.id 
        WHERE t.project_id = ? 
        ORDER BY s.order_index ASC
    """, (target_id,)).fetchall()

    subtasks_by_task = {}
    for s in subtasks_raw:
        subtasks_by_task.setdefault(s["task_id"], []).append(dict(s))

    timelogs_raw = conn.execute("""
        SELECT tl.task_id, COALESCE(SUM(tl.hours), 0) as total_logged_hours
        FROM timelogs tl
        JOIN tasks t ON tl.task_id = t.id
        WHERE t.project_id = ?
        GROUP BY tl.task_id
    """, (target_id,)).fetchall()
    logged_hours_by_task = {row["task_id"]: row["total_logged_hours"] for row in timelogs_raw}

    tasks = []
    for t in tasks_raw:
        t_dict = dict(t)
        try:
            t_dict["tags"] = json.loads(t_dict["tags"]) if t_dict.get("tags") else []
        except Exception:
            t_dict["tags"] = []
        
        t_subtasks = subtasks_by_task.get(t["id"], [])
        t_dict["subtasks_list"] = t_subtasks
        t_dict["subtask_count"] = len(t_subtasks)
        t_dict["subtask_completed_count"] = sum(1 for s in t_subtasks if s.get("completed"))
        t_dict["logged_hours_sum"] = safe_float(logged_hours_by_task.get(t["id"], 0.0))
        tasks.append(t_dict)

    charter_data = None
    if target_id and is_full_access(req_user):
        try:
            charter_data = charter_module.build_charter_dict(conn, target_id)
        except Exception as ex:
            charter_data = None

    return {
        "projects": sanitize_projects_for_user(projects, req_user),
        "current_project": sanitize_project_for_user(current_project, req_user),
        "tasks": tasks,
        "charter": charter_data
    }

@app.post("/api/auth/login")
def auth_login():
    data = request.json or {}
    identifier = (data.get("username") or data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    remember = bool(data.get("remember", True))
    active_p_id = data.get("active_project_id")
    active_p_id = int(active_p_id) if active_p_id and str(active_p_id).isdigit() else None

    if not identifier or not password:
        return json_response({"error": "Please enter your username/email and password"}, status=400)

    with get_db() as conn:
        user = conn.execute("""
            SELECT * FROM users
            WHERE LOWER(username) = ? OR LOWER(email) = ?
        """, (identifier, identifier)).fetchone()

        if not user or not verify_password(password, user["password_hash"]):
            return json_response({"error": "Invalid username or password"}, status=401)

        is_active = user["is_active"] if "is_active" in user.keys() and user["is_active"] is not None else 1
        if is_active == 0:
            return json_response({"error": "This account has been disabled"}, status=403)

        token = secrets.token_hex(32)
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.isoformat()
        expires_dt = now_dt + timedelta(days=30 if remember else 1)
        expires_str = expires_dt.isoformat()

        conn.execute("""
            INSERT INTO sessions (token, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (token, user["id"], now_str, expires_str))

        conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (now_str, user["id"]))

        user_dict = {
            "id": user["id"],
            "username": user["username"],
            "email": user["email"],
            "full_name": user["full_name"],
            "role": user["role"],
            "avatar_color": user["avatar_color"],
            "must_reset_password": bool(user.get("must_reset_password")),
            "is_full_access": is_full_access(user),
            "is_progress_only": is_progress_only(user)
        }

        # Precompute full bootstrap payload for instant 0ms landing
        bootstrap = get_bootstrap_payload(conn, user["id"], active_p_id)

        # Set session cookie
        max_age = 30 * 86400 if remember else 86400
        response.set_cookie("pp_token", token, path="/", max_age=max_age, httponly=False, samesite="Lax")

        return json_response({
            "success": True,
            "token": token,
            "user": user_dict,
            "projects": bootstrap["projects"],
            "current_project": bootstrap["current_project"],
            "tasks": bootstrap["tasks"],
            "charter": bootstrap.get("charter")
        })

@app.post("/api/auth/register")
def auth_register():
    data = request.json or {}
    full_name = (data.get("full_name") or "").strip()
    username = (data.get("username") or "").strip().lower()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    if not full_name:
        return json_response({"error": "Full name is required"}, status=400)
    if not username or len(username) < 3:
        return json_response({"error": "Username must be at least 3 characters"}, status=400)
    if not email or "@" not in email:
        return json_response({"error": "Please provide a valid email address"}, status=400)
    if not password or len(password) < 6:
        return json_response({"error": "Password must be at least 6 characters"}, status=400)

    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.isoformat()
    pwd_hash = hash_password(password)

    avatar_colors = ["#3B82F6", "#8B5CF6", "#EC4899", "#10B981", "#F59E0B", "#06B6D4", "#6366F1"]
    avatar_color = avatar_colors[len(username) % len(avatar_colors)]

    with get_db() as conn:
        existing = conn.execute("""
            SELECT username, email FROM users
            WHERE LOWER(username) = ? OR LOWER(email) = ?
        """, (username, email)).fetchone()

        if existing:
            if existing["username"].lower() == username:
                return json_response({"error": "This username is already registered"}, status=400)
            else:
                return json_response({"error": "An account with this email already exists"}, status=400)

        requested_role = (data.get("role") or "assignee").strip().lower()
        if requested_role in ("admin", "pm", "project manager", "manager"):
            return json_response({"error": "Self-registration cannot create a PM or Admin account"}, status=403)
        if requested_role not in ("assignee", "lead"):
            requested_role = "assignee"
        assigned_role = requested_role

        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO users (username, email, password_hash, clear_secret, must_reset_password, full_name, role, avatar_color, created_at, last_login)
            VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
        """, (username, email, pwd_hash, encrypt_secret(password), full_name, assigned_role, avatar_color, now_str, now_str))
        user_id = cursor.lastrowid

        token = secrets.token_hex(32)
        expires_str = (now_dt + timedelta(days=30)).isoformat()
        cursor.execute("""
            INSERT INTO sessions (token, user_id, created_at, expires_at)
            VALUES (?, ?, ?, ?)
        """, (token, user_id, now_str, expires_str))

        user_dict = {
            "id": user_id,
            "username": username,
            "email": email,
            "full_name": full_name,
            "role": assigned_role,
            "avatar_color": avatar_color,
            "must_reset_password": False,
            "is_full_access": is_full_access({"role": assigned_role}),
            "is_progress_only": is_progress_only({"role": assigned_role})
        }

        bootstrap = get_bootstrap_payload(conn, user_id)
        response.set_cookie("pp_token", token, path="/", max_age=30*86400, httponly=False, samesite="Lax")

        return json_response({
            "success": True,
            "token": token,
            "user": user_dict,
            "projects": bootstrap["projects"],
            "current_project": bootstrap["current_project"],
            "tasks": bootstrap["tasks"],
            "charter": bootstrap.get("charter")
        }, status=201)

@app.get("/api/auth/me")
def auth_me():
    user = get_current_user()
    if not user:
        return json_response({"authenticated": False}, status=401)
    
    active_p_id = request.query.get("active_project_id")
    active_p_id = int(active_p_id) if active_p_id and str(active_p_id).isdigit() else None

    with get_db() as conn:
        bootstrap = get_bootstrap_payload(conn, user["user_id"], active_p_id)

    return json_response({
        "authenticated": True,
        "role": user["role"],
        "is_full_access": is_full_access(user),
        "is_progress_only": is_progress_only(user),
        "user": {
            "id": user["user_id"],
            "username": user["username"],
            "email": user["email"],
            "full_name": user["full_name"],
            "role": user["role"],
            "avatar_color": user["avatar_color"],
            "must_reset_password": bool(user.get("must_reset_password")),
            "is_full_access": is_full_access(user),
            "is_progress_only": is_progress_only(user)
        },
        "projects": bootstrap["projects"],
        "current_project": bootstrap["current_project"],
        "tasks": bootstrap["tasks"],
        "charter": bootstrap.get("charter")
    })

@app.post("/api/auth/first_login_reset")
@app.post("/api/auth/reset_my_password")
def auth_first_login_reset():
    user = get_current_user()
    if not user:
        return json_response({"error": "Authentication required"}, status=401)

    data = request.json or {}
    new_password = data.get("new_password") or ""
    if not new_password or len(new_password) < 8:
        return json_response({"error": "New password must be at least 8 characters"}, status=400)

    with get_db() as conn:
        pwd_hash = hash_password(new_password)
        enc_secret = encrypt_secret(new_password)
        conn.execute("""
            UPDATE users
            SET password_hash = ?, clear_secret = ?, must_reset_password = 0
            WHERE id = ?
        """, (pwd_hash, enc_secret, user["user_id"]))
        invalidate_session_cache(user_id=user["user_id"])

    return json_response({
        "success": True,
        "message": "Password updated successfully"
    })

@app.get("/api/bootstrap")
def api_bootstrap():
    user = get_current_user()
    active_p_id = request.query.get("active_project_id")
    active_p_id = int(active_p_id) if active_p_id and str(active_p_id).isdigit() else None
    with get_db() as conn:
        bootstrap = get_bootstrap_payload(conn, user["user_id"] if user else None, active_p_id)
        return json_response(bootstrap)

@app.post("/api/auth/logout")
def auth_logout():
    auth_header = request.headers.get("Authorization", "")
    token = None
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.get_cookie("pp_token")
    
    if token:
        invalidate_session_cache(token=token)
        with get_db() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
    
    response.delete_cookie("pp_token", path="/")
    return json_response({"success": True})

# ==================== PROJECTS ====================

@app.get("/api/projects")
def get_projects():
    user = get_current_user()
    with get_db() as conn:
        projects = get_all_projects_aggregated(conn, user)
        return json_response(sanitize_projects_for_user(projects, user))

@app.post("/api/projects")
def create_project():
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot create projects. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    name = data.get("name", "").strip()
    if not name:
        return json_response({"error": "Project name is required"}, status=400)
    
    desc = data.get("description", "")
    color = data.get("color", "#3B82F6")
    now_str = get_now_iso()

    po_val = clean_text(data.get("project_owner") or data.get("project_manager"))
    if not po_val and user:
        po_val = user.get("username")

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO projects (name, description, color, project_owner, project_manager, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (name, desc, color, po_val, po_val, now_str, now_str))
        p_id = cursor.lastrowid

        cursor.execute("""
            INSERT INTO members (project_id, name, email, role, avatar_color)
            VALUES (?, ?, ?, ?, ?)
        """, (p_id, "Project Lead", "lead@company.internal", "Owner", color))

        record_activity(conn, p_id, "System", "Project Created", f'Created project "{name}"')
        record_audit_log(
            conn,
            "CREATE",
            "project",
            f'Created project "{name}"',
            user=user,
            entity_id=p_id,
            entity_name=name,
            project_id=p_id,
            project_name=name,
            changes=[
                {"field": "Project Name", "old": None, "new": name},
                {"field": "Project Owner", "old": None, "new": po_val},
            ],
        )
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (p_id,)).fetchone()
        members = conn.execute("SELECT * FROM members WHERE project_id = ?", (p_id,)).fetchall()
        
        proj_dict = dict(project)
        proj_dict["members"] = members
        proj_dict["sprints"] = []
        proj_dict["milestones"] = []
        proj_dict["total_tasks"] = 0
        proj_dict["completed_tasks"] = 0
        proj_dict["overdue_tasks"] = 0
        proj_dict["total_actual_hours"] = 0
        proj_dict["total_estimated_hours"] = 0
        return json_response(proj_dict, status=201)

def deduplicate_project_members(conn, project_id):
    """
    Ensures no duplicate members with matching normalized names exist per project.
    Reassigns any tasks from duplicate IDs to the canonical ID, then removes duplicate records.
    """
    rows = conn.execute(
        "SELECT id, name FROM members WHERE project_id = ? ORDER BY id ASC",
        (project_id,)
    ).fetchall()
    seen = {}
    for r in rows:
        clean_name = " ".join(r["name"].strip().split()).lower()
        if not clean_name:
            continue
        if clean_name in seen:
            canonical_id = seen[clean_name]
            dup_id = r["id"]
            conn.execute(
                "UPDATE tasks SET assignee_id = ? WHERE project_id = ? AND assignee_id = ?",
                (canonical_id, project_id, dup_id)
            )
            conn.execute("DELETE FROM members WHERE id = ?", (dup_id,))
        else:
            seen[clean_name] = r["id"]

@app.get("/api/projects/<project_id:int>")
def get_project(project_id):
    user = get_current_user()
    with get_db() as conn:
        err = verify_project_access(project_id, user, conn)
        if err:
            return err
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project:
            return json_response({"error": "Project not found"}, status=404)
        
        deduplicate_project_members(conn, project_id)
        members_raw = conn.execute("SELECT * FROM members WHERE project_id = ? ORDER BY name", (project_id,)).fetchall()
        members = []
        for m in members_raw:
            md = dict(m)
            md["name"] = clean_assignee_name(md.get("name"))
            members.append(md)
        sprints = conn.execute("SELECT * FROM sprints WHERE project_id = ? ORDER BY start_date DESC", (project_id,)).fetchall()
        milestones = conn.execute("SELECT * FROM milestones WHERE project_id = ? ORDER BY due_date ASC", (project_id,)).fetchall()
        
        result = sanitize_project_for_user(project, user)
        result["members"] = members
        result["sprints"] = sprints
        result["milestones"] = milestones
        return json_response(result)

@app.put("/api/projects/<project_id:int>")
def update_project(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot edit projects. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    with get_db() as conn:
        err = verify_project_access(project_id, user, conn)
        if err:
            return err
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project:
            return json_response({"error": "Project not found"}, status=404)
        
        # Validate project_budget if passed
        if "project_budget" in data and data["project_budget"] is not None and data["project_budget"] != "":
            try:
                b_val = float(data["project_budget"])
                if b_val < 0:
                    return json_response({"error": "Project budget must be a non-negative number"}, status=400)
            except (ValueError, TypeError):
                return json_response({"error": "Project budget must be a valid number"}, status=400)

        # Validate delivery_date >= received_date when both are present
        rec_val = data["received_date"] if "received_date" in data else project["received_date"]
        del_val = data["delivery_date"] if "delivery_date" in data else project["delivery_date"]
        if rec_val and del_val:
            try:
                r_date = datetime.fromisoformat(str(rec_val)[:10]).date()
                d_date = datetime.fromisoformat(str(del_val)[:10]).date()
                if d_date < r_date:
                    return json_response({"error": "Delivery date must be on or after received date"}, status=400)
            except Exception:
                pass

        # Validate chemist_name / chemist_names (max 5 chemists)
        chemist_input_present = ("chemist_name" in data) or ("chemist_names" in data)
        chemist_normalized = None
        if chemist_input_present:
            raw_chem = data["chemist_names"] if "chemist_names" in data else data["chemist_name"]
            try:
                chemist_normalized = charter_module.format_chemist_names(raw_chem)
            except ValueError as ve:
                return json_response({"error": str(ve)}, status=400)

        name = data.get("name", project["name"])
        desc = data.get("description", project["description"])
        color = data.get("color", project["color"])
        now_str = get_now_iso()

        existing_manager = clean_text(project["project_manager"]) if project and "project_manager" in project.keys() else ""
        manager_locked = existing_manager.lower() == "nirupma"
        if manager_locked and "project_manager" in data:
            incoming_manager = clean_text(data.get("project_manager")) or ""
            if incoming_manager != existing_manager:
                return json_response({"error": "Project manager is locked when set to Nirupma and cannot be changed."}, status=403)

        conn.execute("""
            UPDATE projects SET name = ?, description = ?, color = ?, updated_at = ?
            WHERE id = ?
        """, (name, desc, color, now_str, project_id))

        # Charter fields (optional; only touched when sent)
        for field in charter_module.CHARTER_FIELDS:
            if field in data:
                if field == "project_manager" and manager_locked:
                    continue
                val = data[field]
                if field == "project_budget":
                    b_num = float(val) if val is not None and val != "" else 0.0
                    conn.execute(f"UPDATE projects SET {field} = ? WHERE id = ?", (b_num, project_id))
                elif field == "chemist_name":
                    conn.execute("UPDATE projects SET chemist_name = ? WHERE id = ?", (chemist_normalized, project_id))
                else:
                    conn.execute(f"UPDATE projects SET {field} = ? WHERE id = ?",
                                 (clean_text(val) or None, project_id))

        if "chemist_names" in data and "chemist_name" not in data:
            conn.execute("UPDATE projects SET chemist_name = ? WHERE id = ?", (chemist_normalized, project_id))

        # Keep project_owner and project_manager independent when both are provided,
        # while maintaining backward-compatible sync when only one is sent.
        # Lock project_manager when it is set to Nirupma (case-insensitive).
        if manager_locked:
            if "project_owner" in data:
                po_val = clean_text(data["project_owner"]) or None
                conn.execute("UPDATE projects SET project_owner = ? WHERE id = ?", (po_val, project_id))
        elif "project_owner" in data and "project_manager" in data:
            po_val = clean_text(data["project_owner"]) or None
            pm_val = clean_text(data["project_manager"]) or None
            conn.execute("UPDATE projects SET project_owner = ?, project_manager = ? WHERE id = ?", (po_val, pm_val, project_id))
        elif "project_owner" in data:
            po_val = clean_text(data["project_owner"]) or None
            conn.execute("UPDATE projects SET project_owner = ?, project_manager = ? WHERE id = ?", (po_val, po_val, project_id))
        elif "project_manager" in data:
            pm_val = clean_text(data["project_manager"]) or None
            curr_owner = project["project_owner"] if project and "project_owner" in project.keys() else None
            if not curr_owner:
                conn.execute("UPDATE projects SET project_owner = ?, project_manager = ? WHERE id = ?", (pm_val, pm_val, project_id))
            else:
                conn.execute("UPDATE projects SET project_manager = ? WHERE id = ?", (pm_val, project_id))

        # Keep project_scope and description synchronized
        if "project_scope" in data:
            ps_val = clean_text(data["project_scope"]) or None
            conn.execute("UPDATE projects SET project_scope = ?, description = ? WHERE id = ?", (ps_val, ps_val, project_id))
        elif "description" in data:
            ds_val = clean_text(data["description"]) or None
            conn.execute("UPDATE projects SET project_scope = ?, description = ? WHERE id = ?", (ds_val, ds_val, project_id))

        updated = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        old_p = dict(project)
        new_p = dict(updated)
        proj_track_fields = ("name", "color") + tuple(charter_module.CHARTER_FIELDS)
        proj_changes = []
        for pf in proj_track_fields:
            ov = old_p.get(pf)
            nv = new_p.get(pf)
            if (ov or "") != (nv or ""):
                label = pf.replace("_", " ").title()
                proj_changes.append({"field": label, "old": ov, "new": nv})
        if proj_changes:
            record_activity(conn, project_id, "User", "Project Updated", f"Updated {', '.join(c['field'] for c in proj_changes)}")
            record_audit_log(
                conn,
                "UPDATE",
                "project",
                f'Updated project/charter "{new_p.get("name")}" ({len(proj_changes)} field{"s" if len(proj_changes) != 1 else ""})',
                user=user,
                entity_id=project_id,
                entity_name=new_p.get("name"),
                project_id=project_id,
                project_name=new_p.get("name"),
                changes=proj_changes,
            )
        else:
            record_activity(conn, project_id, "User", "Project Updated", "Updated project settings")
        return json_response(updated)

@app.delete("/api/projects/<project_id:int>")
def delete_project(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot delete projects. Only PM and Admin have full access control."}, status=403)

    with get_db() as conn:
        err = verify_project_access(project_id, user, conn)
        if err:
            return err
        project = conn.execute("SELECT id, name FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project:
            return json_response({"error": "Project not found"}, status=404)
        proj_name = project["name"]
        # Cleanup project attachments and files on disk
        folder = get_attachments_dir()
        att_rows = conn.execute("SELECT stored_name FROM attachments WHERE project_id = ?", (project_id,)).fetchall()
        for ar in att_rows:
            try:
                fpath = folder / ar["stored_name"]
                if fpath.exists():
                    fpath.unlink()
            except Exception:
                pass
        conn.execute("DELETE FROM attachments WHERE project_id = ?", (project_id,))

        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        record_audit_log(
            conn,
            "DELETE",
            "project",
            f'Deleted project "{proj_name}" (#{project_id})',
            user=user,
            entity_id=project_id,
            entity_name=proj_name,
            project_id=project_id,
            project_name=proj_name,
            changes=[{"field": "Project Name", "old": proj_name, "new": None}],
        )
        return json_response({
            "success": True,
            "message": "Project deleted",
            "deleted_id": project_id
        })

# ==================== PROJECT CLONING / TEMPLATE COPY ====================

def shift_iso_date(date_str, delta_days):
    if not date_str or delta_days is None:
        return date_str
    try:
        clean_d = str(date_str).strip()[:10]
        dt = datetime.strptime(clean_d, "%Y-%m-%d")
        new_dt = dt + timedelta(days=delta_days)
        return new_dt.strftime("%Y-%m-%d")
    except Exception:
        return date_str

def execute_clone_project(conn, source_id, data, user):
    try:
        source_project = conn.execute("SELECT * FROM projects WHERE id = ?", (source_id,)).fetchone()
        if not source_project:
            return None, "Source project not found", 404

        target_name = clean_text(data.get("name"))
        if not target_name:
            target_name = f"{source_project['name']} (Template Copy)"

        description = data.get("description")
        if description is None:
            description = source_project.get("description", "")
        
        color = data.get("color") or source_project.get("color") or "#3B82F6"
        
        reset_progress = bool(data.get("reset_progress", True))
        copy_members = bool(data.get("copy_members", True))
        copy_sprints = bool(data.get("copy_sprints", True))
        copy_milestones = bool(data.get("copy_milestones", True))
        copy_resources = bool(data.get("copy_resources", True))
        
        new_start_date = data.get("new_start_date")
        new_start_date = str(new_start_date).strip() if new_start_date and str(new_start_date).strip() not in ("", "null", "undefined", "None") else None
        
        delta_days = None
        if new_start_date:
            try:
                target_start_dt = datetime.strptime(new_start_date[:10], "%Y-%m-%d")
                # Find earliest date in source tasks or sprints
                min_row = conn.execute("""
                    SELECT MIN(start_date) as min_start FROM tasks 
                    WHERE project_id = ? AND start_date IS NOT NULL AND start_date != ''
                """, (source_id,)).fetchone()
                earliest_str = min_row["min_start"] if (min_row and min_row["min_start"]) else None
                
                if not earliest_str:
                    sprint_min = conn.execute("""
                        SELECT MIN(start_date) as min_start FROM sprints 
                        WHERE project_id = ? AND start_date IS NOT NULL AND start_date != ''
                    """, (source_id,)).fetchone()
                    earliest_str = sprint_min["min_start"] if (sprint_min and sprint_min["min_start"]) else None
                
                if earliest_str:
                    source_start_dt = datetime.strptime(str(earliest_str).strip()[:10], "%Y-%m-%d")
                    delta_days = (target_start_dt - source_start_dt).days
            except Exception as ex:
                print(f"[ProjectPulse Clone] Date shift calculation warning: {ex}")
                delta_days = None

        now_str = get_now_iso()
        cursor = conn.cursor()
        
        # 1. Create target project
        cursor.execute("""
            INSERT INTO projects (name, description, color, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
        """, (target_name, description, color, now_str, now_str))
        new_project_id = cursor.lastrowid

        # 2. Members
        member_map = {}
        if copy_members:
            source_members = conn.execute("SELECT * FROM members WHERE project_id = ?", (source_id,)).fetchall()
            for m in source_members:
                cursor.execute("""
                    INSERT INTO members (project_id, name, email, role, avatar_color)
                    VALUES (?, ?, ?, ?, ?)
                """, (new_project_id, m["name"], m["email"], m["role"], m["avatar_color"]))
                member_map[m["id"]] = cursor.lastrowid
        
        if not member_map:
            cursor.execute("""
                INSERT INTO members (project_id, name, email, role, avatar_color)
                VALUES (?, ?, ?, ?, ?)
            """, (new_project_id, "Project Lead", "lead@company.internal", "Owner", color))
            default_lead_id = cursor.lastrowid
            member_map[None] = default_lead_id

        # 3. Sprints
        sprint_map = {}
        if copy_sprints:
            source_sprints = conn.execute("SELECT * FROM sprints WHERE project_id = ? ORDER BY start_date ASC, id ASC", (source_id,)).fetchall()
            for s in source_sprints:
                s_start = shift_iso_date(s["start_date"], delta_days)
                s_end = shift_iso_date(s["end_date"], delta_days)
                s_status = "planning" if reset_progress else s["status"]
                cursor.execute("""
                    INSERT INTO sprints (project_id, name, goal, start_date, end_date, status)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (new_project_id, s["name"], s["goal"], s_start, s_end, s_status))
                sprint_map[s["id"]] = cursor.lastrowid

        # 4. Milestones
        source_milestones = []
        if copy_milestones:
            source_milestones = conn.execute("SELECT * FROM milestones WHERE project_id = ? ORDER BY due_date ASC, id ASC", (source_id,)).fetchall()
            for m in source_milestones:
                m_due = shift_iso_date(m["due_date"], delta_days) or now_str[:10]
                m_status = "pending" if reset_progress else m["status"]
                cursor.execute("""
                    INSERT INTO milestones (project_id, title, due_date, status)
                    VALUES (?, ?, ?, ?)
                """, (new_project_id, m["title"], m_due, m_status))

        # 5. Tasks & Subtasks
        task_map = {}
        source_tasks = conn.execute("SELECT * FROM tasks WHERE project_id = ? ORDER BY order_index ASC, id ASC", (source_id,)).fetchall()
        for t in source_tasks:
            t_sprint_id = sprint_map.get(t["sprint_id"]) if (t["sprint_id"] and copy_sprints) else None
            t_assignee_id = member_map.get(t["assignee_id"]) if (t["assignee_id"] and copy_members) else None
            t_status = "todo" if reset_progress else (t["status"] or "todo")
            t_progress = 0 if reset_progress else (t["progress_pct"] or 0)
            t_actual_hours = 0.0 if reset_progress else (t["actual_hours"] or 0.0)
            t_start = shift_iso_date(t["start_date"], delta_days)
            t_due = shift_iso_date(t["due_date"], delta_days)
            
            cursor.execute("""
                INSERT INTO tasks (
                    project_id, sprint_id, title, description, status, priority,
                    order_index, start_date, due_date, estimated_hours, actual_hours,
                    progress_pct, assignee_id, tags, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                new_project_id, t_sprint_id, t["title"], t["description"], t_status, t["priority"],
                t["order_index"], t_start, t_due, t["estimated_hours"], t_actual_hours,
                t_progress, t_assignee_id, t["tags"] or "[]", now_str, now_str
            ))
            new_task_id = cursor.lastrowid
            task_map[t["id"]] = new_task_id

            # Copy subtasks
            source_subtasks = conn.execute("SELECT * FROM subtasks WHERE task_id = ? ORDER BY order_index ASC, id ASC", (t["id"],)).fetchall()
            for sub in source_subtasks:
                sub_comp = 0 if reset_progress else (sub["completed"] or 0)
                cursor.execute("""
                    INSERT INTO subtasks (task_id, title, completed, order_index)
                    VALUES (?, ?, ?, ?)
                """, (new_task_id, sub["title"], sub_comp, sub["order_index"]))

        # 6. Project Resources & Task Resources
        source_prs = []
        if copy_resources:
            source_prs = conn.execute("""
                SELECT pr.* FROM project_resources pr
                JOIN resources r ON pr.resource_id = r.id
                WHERE pr.project_id = ?
            """, (source_id,)).fetchall()
            for pr in source_prs:
                pr_start = shift_iso_date(pr["start_date"], delta_days)
                pr_end = shift_iso_date(pr["end_date"], delta_days)
                cursor.execute("""
                    INSERT OR IGNORE INTO project_resources (
                        project_id, resource_id, role, allocation_pct,
                        start_date, end_date, responsibility, status, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    new_project_id, pr["resource_id"], pr["role"], pr["allocation_pct"],
                    pr_start, pr_end, pr["responsibility"], pr["status"], pr["notes"], now_str, now_str
                ))

            source_trs = conn.execute("""
                SELECT tr.* FROM task_resources tr
                JOIN resources r ON tr.resource_id = r.id
                WHERE tr.project_id = ?
            """, (source_id,)).fetchall()
            for tr in source_trs:
                mapped_t_id = task_map.get(tr["task_id"])
                if mapped_t_id:
                    cursor.execute("""
                        INSERT OR IGNORE INTO task_resources (
                            task_id, resource_id, project_id, role,
                            responsibility, allocation_pct, notes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        mapped_t_id, tr["resource_id"], new_project_id, tr["role"],
                        tr["responsibility"], tr["allocation_pct"], tr["notes"], now_str
                    ))

        # Activity log
        user_name = user.get("full_name") if user else "Project Manager"
        record_activity(
            conn, new_project_id, user_name, "Project Template Cloned",
            f'Cloned template from "{source_project["name"]}" with {len(source_tasks)} activities and {len(member_map)} members'
        )

        # Normalize tasks order on cloned project
        normalize_project_task_order(conn, new_project_id)

        # Fetch created project
        created_proj = conn.execute("SELECT * FROM projects WHERE id = ?", (new_project_id,)).fetchone()
        members_list = conn.execute("SELECT * FROM members WHERE project_id = ?", (new_project_id,)).fetchall()
        sprints_list = conn.execute("SELECT * FROM sprints WHERE project_id = ?", (new_project_id,)).fetchall()
        milestones_list = conn.execute("SELECT * FROM milestones WHERE project_id = ?", (new_project_id,)).fetchall()
        
        proj_dict = dict(created_proj)
        proj_dict["members"] = members_list
        proj_dict["sprints"] = sprints_list
        proj_dict["milestones"] = milestones_list
        proj_dict["total_tasks"] = len(source_tasks)
        proj_dict["completed_tasks"] = 0 if reset_progress else sum(1 for t in source_tasks if t.get("status") == "done")
        proj_dict["overdue_tasks"] = 0
        proj_dict["total_actual_hours"] = 0.0 if reset_progress else sum(t.get("actual_hours", 0) for t in source_tasks)
        proj_dict["total_estimated_hours"] = sum(t.get("estimated_hours", 0) for t in source_tasks)

        # Return full bootstrap for instant client hydration
        bootstrap = get_bootstrap_payload(conn, user["user_id"] if user else None, new_project_id)

        return {
            "success": True,
            "message": f"Successfully created template copy '{target_name}' with {len(source_tasks)} activities",
            "project": proj_dict,
            "source_project_id": source_id,
            "source_project_name": source_project["name"],
            "cloned_counts": {
                "activities": len(source_tasks),
                "members": len(member_map),
                "sprints": len(sprint_map),
                "milestones": len(source_milestones),
                "project_resources": len(source_prs)
            },
            "bootstrap": bootstrap
        }, None, 201
    except Exception as ex:
        import traceback
        traceback.print_exc()
        return None, f"Cloning execution error: {str(ex)}", 500

@app.post("/api/projects/<project_id:int>/clone")
def clone_project_by_id(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot clone projects or templates. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    with get_db() as conn:
        result, err_msg, status_code = execute_clone_project(conn, project_id, data, user)
        if err_msg:
            return json_response({"error": err_msg}, status=status_code)
        return json_response(result, status=status_code)

@app.post("/api/projects/clone")
def clone_project_generic():
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot clone projects or templates. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    source_id = safe_int(data.get("source_project_id") or data.get("project_id"))
    if not source_id:
        return json_response({"error": "source_project_id is required"}, status=400)
    denied = verify_project_access(source_id, user)
    if denied:
        return denied

    with get_db() as conn:
        result, err_msg, status_code = execute_clone_project(conn, source_id, data, user)
        if err_msg:
            return json_response({"error": err_msg}, status=status_code)
        return json_response(result, status=status_code)

# ==================== MEMBERS ====================

@app.get("/api/projects/<project_id:int>/members")
def get_members(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    with get_db() as conn:
        deduplicate_project_members(conn, project_id)
        members_raw = conn.execute("SELECT * FROM members WHERE project_id = ? ORDER BY name", (project_id,)).fetchall()
        members = []
        for m in members_raw:
            md = dict(m)
            md["name"] = clean_assignee_name(md.get("name"))
            members.append(md)
        return json_response(members)

@app.post("/api/projects/<project_id:int>/members")
def add_member(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot add members. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    name = clean_assignee_name(" ".join(data.get("name", "").strip().split()))
    if not name:
        return json_response({"error": "Name is required"}, status=400)
    
    email = data.get("email", "").strip()
    role = data.get("role", "Member")
    avatar_color = data.get("avatar_color", "#6366F1")

    with get_db() as conn:
        cursor = conn.cursor()
        existing = conn.execute(
            "SELECT * FROM members WHERE project_id = ? AND LOWER(TRIM(name)) = LOWER(TRIM(?))",
            (project_id, name)
        ).fetchone()
        if existing:
            return json_response(dict(existing), status=200)

        cursor.execute("""
            INSERT INTO members (project_id, name, email, role, avatar_color)
            VALUES (?, ?, ?, ?, ?)
        """, (project_id, name, email, role, avatar_color))
        m_id = cursor.lastrowid
        record_activity(conn, project_id, "Admin", "Member Added", f'Added member "{name}" ({role})')
        member = conn.execute("SELECT * FROM members WHERE id = ?", (m_id,)).fetchone()
        return json_response(dict(member), status=201)

@app.delete("/api/projects/<project_id:int>/members/<member_id:int>")
def delete_member(project_id, member_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot remove members. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    with get_db() as conn:
        member = conn.execute("SELECT name FROM members WHERE id = ? AND project_id = ?", (member_id, project_id)).fetchone()
        if member:
            target_name = member["name"].strip()
            # Clean up all duplicate records with same name (case-insensitive & trimmed)
            matched_members = conn.execute(
                "SELECT id FROM members WHERE project_id = ? AND (id = ? OR LOWER(TRIM(name)) = LOWER(TRIM(?)))",
                (project_id, member_id, target_name)
            ).fetchall()
            all_ids = [m["id"] for m in matched_members] or [member_id]
            
            placeholders = ",".join("?" * len(all_ids))
            conn.execute(f"UPDATE tasks SET assignee_id = NULL WHERE project_id = ? AND assignee_id IN ({placeholders})", [project_id] + all_ids)
            conn.execute(f"DELETE FROM members WHERE project_id = ? AND id IN ({placeholders})", [project_id] + all_ids)
            record_activity(conn, project_id, "Admin", "Member Removed", f'Removed member "{target_name}"')
            return json_response({"success": True, "deleted_member_id": member_id, "deleted_ids": all_ids, "deleted_name": target_name})
        else:
            conn.execute("UPDATE tasks SET assignee_id = NULL WHERE project_id = ? AND assignee_id = ?", (project_id, member_id))
            conn.execute("DELETE FROM members WHERE id = ? AND project_id = ?", (member_id, project_id))
            return json_response({"success": True, "deleted_member_id": member_id})

@app.delete("/api/members/<member_id:int>")
def delete_member_direct(member_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot remove members. Only PM and Admin have full access control."}, status=403)

    with get_db() as conn:
        member = conn.execute("SELECT project_id, name FROM members WHERE id = ?", (member_id,)).fetchone()
        if not member:
            return json_response({"error": "Member not found"}, status=404)
        project_id = member["project_id"]
        denied = verify_project_access(project_id, user, conn)
        if denied:
            return denied
        project_id = member["project_id"]
        target_name = member["name"].strip()
        matched_members = conn.execute(
            "SELECT id FROM members WHERE project_id = ? AND (id = ? OR LOWER(TRIM(name)) = LOWER(TRIM(?)))",
            (project_id, member_id, target_name)
        ).fetchall()
        all_ids = [m["id"] for m in matched_members] or [member_id]
        
        placeholders = ",".join("?" * len(all_ids))
        conn.execute(f"UPDATE tasks SET assignee_id = NULL WHERE project_id = ? AND assignee_id IN ({placeholders})", [project_id] + all_ids)
        conn.execute(f"DELETE FROM members WHERE project_id = ? AND id IN ({placeholders})", [project_id] + all_ids)
        record_activity(conn, project_id, "Admin", "Member Removed", f'Removed member "{target_name}"')
        return json_response({"success": True, "deleted_member_id": member_id, "deleted_ids": all_ids, "deleted_name": target_name})

# ==================== SPRINTS ====================

@app.get("/api/projects/<project_id:int>/sprints")
def get_sprints(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    with get_db() as conn:
        sprints = conn.execute("""
            SELECT s.*,
                (SELECT COUNT(*) FROM tasks WHERE sprint_id = s.id) as total_tasks,
                (SELECT COUNT(*) FROM tasks WHERE sprint_id = s.id AND status = 'done') as completed_tasks,
                (SELECT COALESCE(SUM(estimated_hours), 0) FROM tasks WHERE sprint_id = s.id) as total_estimated_hours,
                (SELECT COALESCE(SUM(actual_hours), 0) FROM tasks WHERE sprint_id = s.id) as total_actual_hours
            FROM sprints s
            WHERE s.project_id = ?
            ORDER BY s.start_date DESC
        """, (project_id,)).fetchall()
        return json_response(sprints)

@app.post("/api/projects/<project_id:int>/sprints")
def create_sprint(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot create sprints. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    name = data.get("name", "").strip()
    if not name:
        return json_response({"error": "Sprint name is required"}, status=400)
    
    goal = data.get("goal", "")
    start_date = data.get("start_date")
    end_date = data.get("end_date")
    status = data.get("status", "planning")

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO sprints (project_id, name, goal, start_date, end_date, status)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (project_id, name, goal, start_date, end_date, status))
        s_id = cursor.lastrowid
        record_activity(conn, project_id, "Manager", "Sprint Created", f'Created sprint "{name}"')
        sprint = conn.execute("SELECT * FROM sprints WHERE id = ?", (s_id,)).fetchone()
        return json_response(sprint, status=201)

@app.put("/api/projects/<project_id:int>/sprints/<sprint_id:int>")
def update_sprint(project_id, sprint_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot update sprints. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    with get_db() as conn:
        sprint = conn.execute("SELECT * FROM sprints WHERE id = ? AND project_id = ?", (sprint_id, project_id)).fetchone()
        if not sprint:
            return json_response({"error": "Sprint not found"}, status=404)
        
        name = data.get("name", sprint["name"])
        goal = data.get("goal", sprint["goal"])
        start_date = data.get("start_date", sprint["start_date"])
        end_date = data.get("end_date", sprint["end_date"])
        status = data.get("status", sprint["status"])

        if status == "active" and sprint["status"] != "active":
            conn.execute("UPDATE sprints SET status = 'planning' WHERE project_id = ? AND status = 'active'", (project_id,))

        conn.execute("""
            UPDATE sprints SET name = ?, goal = ?, start_date = ?, end_date = ?, status = ?
            WHERE id = ?
        """, (name, goal, start_date, end_date, status, sprint_id))

        record_activity(conn, project_id, "Manager", "Sprint Updated", f'Updated sprint "{name}" ({status})')
        updated = conn.execute("SELECT * FROM sprints WHERE id = ?", (sprint_id,)).fetchone()
        return json_response(updated)

@app.delete("/api/projects/<project_id:int>/sprints/<sprint_id:int>")
def delete_sprint(project_id, sprint_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot delete sprints. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    with get_db() as conn:
        conn.execute("DELETE FROM sprints WHERE id = ? AND project_id = ?", (sprint_id, project_id))
        return json_response({"success": True})

# ==================== MILESTONES ====================

@app.get("/api/projects/<project_id:int>/milestones")
def get_milestones(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    with get_db() as conn:
        milestones = conn.execute("SELECT * FROM milestones WHERE project_id = ? ORDER BY due_date ASC", (project_id,)).fetchall()
        return json_response(milestones)

@app.post("/api/projects/<project_id:int>/milestones")
def create_milestone(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot create milestones. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    title = data.get("title", "").strip()
    due_date = data.get("due_date", "").strip()
    if not title or not due_date:
        return json_response({"error": "Title and due date are required"}, status=400)
    
    status = data.get("status", "pending")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO milestones (project_id, title, due_date, status)
            VALUES (?, ?, ?, ?)
        """, (project_id, title, due_date, status))
        m_id = cursor.lastrowid
        record_activity(conn, project_id, "Lead", "Milestone Added", f'Added milestone "{title}"')
        m = conn.execute("SELECT * FROM milestones WHERE id = ?", (m_id,)).fetchone()
        return json_response(m, status=201)

@app.put("/api/projects/<project_id:int>/milestones/<milestone_id:int>")
def update_milestone(project_id, milestone_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot update milestones. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    with get_db() as conn:
        m = conn.execute("SELECT * FROM milestones WHERE id = ? AND project_id = ?", (milestone_id, project_id)).fetchone()
        if not m:
            return json_response({"error": "Milestone not found"}, status=404)
        
        title = data.get("title", m["title"])
        due_date = data.get("due_date", m["due_date"])
        status = data.get("status", m["status"])

        conn.execute("UPDATE milestones SET title = ?, due_date = ?, status = ? WHERE id = ?", (title, due_date, status, milestone_id))
        updated = conn.execute("SELECT * FROM milestones WHERE id = ?", (milestone_id,)).fetchone()
        return json_response(updated)

@app.delete("/api/projects/<project_id:int>/milestones/<milestone_id:int>")
def delete_milestone(project_id, milestone_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    with get_db() as conn:
        conn.execute("DELETE FROM milestones WHERE id = ? AND project_id = ?", (milestone_id, project_id))
        return json_response({"success": True})

# ==================== TASKS ====================

@app.get("/api/projects/<project_id:int>/tasks")
def get_tasks(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    sprint_id = request.query.get("sprint_id")
    status = request.query.get("status")
    priority = request.query.get("priority")
    assignee_id = request.query.get("assignee_id")
    search = request.query.get("search")

    with get_db() as conn:
        query = """
            SELECT t.*,
                m.name as assignee_name, m.avatar_color as assignee_avatar, m.role as assignee_role,
                s.name as sprint_name
            FROM tasks t
            LEFT JOIN members m ON t.assignee_id = m.id
            LEFT JOIN sprints s ON t.sprint_id = s.id
            WHERE t.project_id = ?
        """
        params = [project_id]

        if sprint_id:
            if sprint_id == "backlog":
                query += " AND t.sprint_id IS NULL"
            elif sprint_id.isdigit():
                query += " AND t.sprint_id = ?"
                params.append(int(sprint_id))

        if status:
            query += " AND t.status = ?"
            params.append(status)

        if priority:
            query += " AND t.priority = ?"
            params.append(priority)

        if assignee_id and assignee_id.isdigit():
            query += " AND t.assignee_id = ?"
            params.append(int(assignee_id))

        if search:
            query += " AND (t.title LIKE ? OR t.description LIKE ? OR t.tags LIKE ?)"
            s_param = f"%{search}%"
            params.extend([s_param, s_param, s_param])

        query += " ORDER BY t.order_index ASC, t.id ASC"
        tasks = conn.execute(query, params).fetchall()

        # Batch fetch all subtasks for this project in 1 single query (eliminates N+1 latency)
        subtasks_raw = conn.execute("""
            SELECT s.* FROM subtasks s 
            JOIN tasks t ON s.task_id = t.id 
            WHERE t.project_id = ? 
            ORDER BY s.order_index ASC
        """, (project_id,)).fetchall()
        
        subtasks_by_task = {}
        for s in subtasks_raw:
            subtasks_by_task.setdefault(s["task_id"], []).append(dict(s))

        # Batch fetch all timelogs in 1 single query
        timelogs_raw = conn.execute("""
            SELECT tl.task_id, COALESCE(SUM(tl.hours), 0) as total_logged_hours
            FROM timelogs tl
            JOIN tasks t ON tl.task_id = t.id
            WHERE t.project_id = ?
            GROUP BY tl.task_id
        """, (project_id,)).fetchall()
        logged_hours_by_task = {row["task_id"]: row["total_logged_hours"] for row in timelogs_raw}

        # Batch fetch all task resources in 1 single query
        resources_raw = conn.execute("""
            SELECT tr.id as task_resource_id, r.id, tr.resource_id, tr.task_id, tr.role, tr.responsibility,
                   r.resource_code, r.name, r.name as resource_name, r.type, r.type as resource_type,
                   r.category, r.category as resource_category, r.department, r.department as resource_department
            FROM task_resources tr
            JOIN resources r ON tr.resource_id = r.id
            WHERE tr.project_id = ?
            ORDER BY r.name ASC
        """, (project_id,)).fetchall()
        resources_by_task = {}
        for r in resources_raw:
            resources_by_task.setdefault(r["task_id"], []).append(dict(r))

        # Batch fetch all task risks in 1 single query
        risks_raw = conn.execute("""
            SELECT id, project_id, task_id, risk_code, description, impact, mitigation, owner, status
            FROM project_risks
            WHERE project_id = ? AND task_id IS NOT NULL
        """, (project_id,)).fetchall()
        risks_by_task = {}
        for r in risks_raw:
            risks_by_task.setdefault(r["task_id"], []).append(dict(r))

        # Batch fetch all task attachment counts
        att_counts_raw = conn.execute("""
            SELECT task_id, COUNT(*) as c
            FROM attachments
            WHERE project_id = ?
            GROUP BY task_id
        """, (project_id,)).fetchall()
        attachments_by_task = {a["task_id"]: a["c"] for a in att_counts_raw}

        result = []
        for t in tasks:
            t_dict = dict(t)
            try:
                t_dict["tags"] = json.loads(t_dict["tags"]) if t_dict["tags"] else []
            except Exception:
                t_dict["tags"] = []
            
            t_subtasks = subtasks_by_task.get(t["id"], [])
            t_dict["subtasks_list"] = t_subtasks
            t_dict["subtask_count"] = len(t_subtasks)
            t_dict["subtask_completed_count"] = sum(1 for s in t_subtasks if s.get("completed"))
            t_dict["logged_hours_sum"] = safe_float(logged_hours_by_task.get(t["id"], 0.0))
            t_dict["resources"] = resources_by_task.get(t["id"], [])
            t_risks = risks_by_task.get(t["id"], [])
            t_dict["risks"] = t_risks
            t_dict["risk_count"] = len(t_risks)
            t_dict["has_high_risk"] = any(r.get("impact") in ("high", "critical") and r.get("status") != "done" for r in t_risks)
            t_dict["attachment_count"] = attachments_by_task.get(t["id"], 0)

            if t_dict.get("progress_pct") is None:
                if t_dict.get("status") == "done":
                    t_dict["progress_pct"] = 100
                elif t_dict.get("status") == "in_review":
                    t_dict["progress_pct"] = 85
                elif t_dict.get("status") == "in_progress":
                    st_cnt = t_dict["subtask_count"]
                    st_done = t_dict["subtask_completed_count"]
                    t_dict["progress_pct"] = max(10, int((st_done / st_cnt) * 100)) if st_cnt > 0 else 50
                else:
                    t_dict["progress_pct"] = 0

            t_dict["status_flag"] = compute_task_status_flag(t_dict)
            if t_dict.get("assignee_name"):
                t_dict["assignee_name"] = clean_assignee_name(t_dict["assignee_name"])

            result.append(t_dict)

        return json_response(result)

@app.post("/api/projects/<project_id:int>/tasks")
def create_task(project_id):
    user = get_current_user()
    user_role = get_user_role(user)
    if user and not is_full_access(user) and user_role not in ("lead", "team lead"):
        return json_response({
            "error": f"Permission Denied: User role '{user.get('role')}' cannot create new activities. Only PM, Admin, and Lead have permission."
        }, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    try:
        data = request.json or {}
    except Exception:
        data = {}
        
    title = clean_text(data.get("title"))
    if not title:
        return json_response({"error": "Task title is required"}, status=400)
    
    desc = str(data.get("description") or "")
    status = str(data.get("status") or "todo")
    priority = str(data.get("priority") or "medium")
    
    sprint_val = data.get("sprint_id")
    sprint_id = safe_int(sprint_val)
    if sprint_id is not None and sprint_id <= 0:
        sprint_id = None
        
    start_date = data.get("start_date")
    start_date = str(start_date).strip() if start_date and str(start_date).strip() not in ("", "null", "undefined", "None") else None
    
    due_date = data.get("due_date")
    due_date = str(due_date).strip() if due_date and str(due_date).strip() not in ("", "null", "undefined", "None") else None

    new_due_raw = data.get("new_due_date")
    new_due_date = str(new_due_raw).strip() if new_due_raw and str(new_due_raw).strip() not in ("", "null", "undefined", "None") else None
    new_due_reason = clean_text(data.get("new_due_date_reason")) or None
    if new_due_date:
        try:
            datetime.strptime(new_due_date[:10], "%Y-%m-%d")
        except ValueError:
            return json_response({"error": "Invalid New Due Date format. Must be YYYY-MM-DD."}, status=400)
        if not new_due_reason:
            return json_response({"error": "Reason for New Due Date is required when setting a New Due Date."}, status=400)
    
    est_hours = safe_float(data.get("estimated_hours"), 0.0)
    act_hours = safe_float(data.get("actual_hours"), 0.0)
    
    raw_tags = data.get("tags", [])
    if isinstance(raw_tags, list):
        tags_list = [str(t).strip().lstrip('#') for t in raw_tags if str(t).strip()]
    elif isinstance(raw_tags, str):
        tags_list = [t.strip().lstrip('#') for t in raw_tags.split(',') if t.strip()]
    else:
        tags_list = []
    tags_json = json.dumps(tags_list)
    
    subtasks = data.get("subtasks", [])
    now_str = get_now_iso()

    position = data.get("position")  # "end", "start", "after_<id>", "before_<id>"
    insert_after_id = safe_int(data.get("insert_after_id"))
    insert_before_id = safe_int(data.get("insert_before_id"))
    custom_order_index = safe_int(data.get("order_index"))

    if position and isinstance(position, str):
        if position.startswith("after_"):
            try:
                insert_after_id = int(position.split("_")[1])
            except ValueError:
                pass
        elif position.startswith("before_"):
            try:
                insert_before_id = int(position.split("_")[1])
            except ValueError:
                pass

    with get_db() as conn:
        cursor = conn.cursor()

        # Handle assignee resolution with high reliability
        assignee_id = None
        assignee_name_input = clean_assignee_name(clean_text(data.get("assignee_name") or data.get("new_assignee_name")))
        raw_assignee_id = data.get("assignee_id")
        
        if assignee_name_input:
            existing_m = conn.execute(
                "SELECT id FROM members WHERE project_id = ? AND LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY id ASC LIMIT 1",
                (project_id, assignee_name_input)
            ).fetchone()
            if existing_m:
                assignee_id = existing_m["id"]
            else:
                avatar_colors = ["#3B82F6", "#6366F1", "#8B5CF6", "#EC4899", "#10B981", "#F59E0B", "#14B8A6", "#F97316"]
                import random
                color = random.choice(avatar_colors)
                cursor.execute("""
                    INSERT INTO members (project_id, name, email, role, avatar_color)
                    VALUES (?, ?, ?, ?, ?)
                """, (project_id, assignee_name_input, "", "Member", color))
                assignee_id = cursor.lastrowid
                record_activity(conn, project_id, "User", "Member Added", f'Added member "{assignee_name_input}"')
        elif raw_assignee_id is not None:
            parsed_aid = safe_int(raw_assignee_id)
            if parsed_aid and parsed_aid > 0:
                m_check = conn.execute("SELECT id FROM members WHERE id = ? AND project_id = ?", (parsed_aid, project_id)).fetchone()
                if m_check:
                    assignee_id = m_check["id"]
        
        # Ensure project has contiguous 0-indexed order before calculating insertion index
        normalize_project_task_order(conn, project_id)

        existing_tasks = conn.execute(
            "SELECT id, order_index FROM tasks WHERE project_id = ? ORDER BY order_index ASC, id ASC",
            (project_id,)
        ).fetchall()
        existing_ids = [t["id"] for t in existing_tasks]
        total_existing = len(existing_ids)

        target_order = None
        if insert_after_id and insert_after_id in existing_ids:
            idx = existing_ids.index(insert_after_id)
            target_order = idx + 1
        elif insert_before_id and insert_before_id in existing_ids:
            idx = existing_ids.index(insert_before_id)
            target_order = idx
        elif position == "start":
            target_order = 0
        elif position == "end":
            target_order = total_existing
        elif custom_order_index is not None:
            target_order = max(0, min(total_existing, custom_order_index))

        if target_order is None:
            target_order = total_existing

        # Shift all tasks at or after target_order up by 1
        conn.execute(
            "UPDATE tasks SET order_index = order_index + 1 WHERE project_id = ? AND order_index >= ?",
            (project_id, target_order)
        )

        progress_pct = safe_int(data.get("progress_pct"), 0)
        if progress_pct is not None:
            progress_pct = max(0, min(100, progress_pct))
        else:
            progress_pct = 0

        cursor.execute("""
            INSERT INTO tasks (
                project_id, sprint_id, title, description, status, priority,
                order_index, start_date, due_date, new_due_date, new_due_date_reason,
                estimated_hours, actual_hours,
                progress_pct, assignee_id, tags, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            project_id, sprint_id, title, desc, status, priority,
            target_order, start_date, due_date, new_due_date, new_due_reason,
            est_hours, act_hours,
            progress_pct, assignee_id, tags_json, now_str, now_str
        ))
        t_id = cursor.lastrowid

        if isinstance(subtasks, list):
            for idx, sub_title in enumerate(subtasks):
                if isinstance(sub_title, str) and sub_title.strip():
                    cursor.execute("""
                        INSERT INTO subtasks (task_id, title, completed, order_index)
                        VALUES (?, ?, 0, ?)
                    """, (t_id, sub_title.strip(), idx))

        # Mapped Resources if provided
        raw_res_ids = data.get("resource_ids")
        if isinstance(raw_res_ids, list):
            for r_id in raw_res_ids:
                try:
                    r_int = int(r_id)
                    cursor.execute("""
                        INSERT OR IGNORE INTO task_resources (task_id, resource_id, project_id, created_at)
                        VALUES (?, ?, ?, ?)
                    """, (t_id, r_int, project_id, now_str))
                except Exception:
                    pass

        record_activity(conn, project_id, "User", "Task Created", f'Created task "{title}"', task_id=t_id)
        create_changes = [
            {"field": "Title", "old": None, "new": title},
            {"field": "Status", "old": None, "new": status},
            {"field": "Priority", "old": None, "new": priority},
        ]
        if start_date:
            create_changes.append({"field": "Start Date", "old": None, "new": start_date})
        if due_date:
            create_changes.append({"field": "Due Date", "old": None, "new": due_date})
        if est_hours:
            create_changes.append({"field": "Est. Hours", "old": None, "new": est_hours})
        if assignee_id:
            m_row = conn.execute("SELECT name FROM members WHERE id = ?", (assignee_id,)).fetchone()
            if m_row:
                create_changes.append({"field": "Assignee", "old": None, "new": m_row["name"]})
        record_audit_log(
            conn,
            "CREATE",
            "task",
            f'Created task "{title}"',
            user=user,
            entity_id=t_id,
            entity_name=title,
            project_id=project_id,
            task_id=t_id,
            changes=create_changes,
        )

        if assignee_id:
            try:
                notify_task_assigned(conn, t_id)
            except Exception as e:
                print(f"[Notifier] Error sending assignment notification: {e}")

        normalize_project_task_order(conn, project_id)
        task_res = get_task_dict(conn, t_id)
        return json_response(task_res)

def get_task_dict(conn, task_id: int):
    task = conn.execute("""
        SELECT t.*,
            m.name as assignee_name, m.avatar_color as assignee_avatar, m.role as assignee_role,
            s.name as sprint_name,
            p.name as project_name, p.color as project_color
        FROM tasks t
        LEFT JOIN members m ON t.assignee_id = m.id
        LEFT JOIN sprints s ON t.sprint_id = s.id
        LEFT JOIN projects p ON t.project_id = p.id
        WHERE t.id = ?
    """, (task_id,)).fetchone()

    if not task:
        return None

    t_dict = dict(task)
    try:
        t_dict["tags"] = json.loads(t_dict["tags"]) if t_dict["tags"] else []
    except Exception:
        t_dict["tags"] = []

    subtasks_list = [dict(s) for s in conn.execute("SELECT * FROM subtasks WHERE task_id = ? ORDER BY order_index ASC", (task_id,)).fetchall()]
    timelogs_list = [dict(tl) for tl in conn.execute("""
        SELECT tl.*, m.name as member_name, m.avatar_color as member_avatar
        FROM timelogs tl
        LEFT JOIN members m ON tl.member_id = m.id
        WHERE tl.task_id = ?
        ORDER BY tl.logged_date DESC, tl.id DESC
    """, (task_id,)).fetchall()]

    task_resources_list = [dict(tr) for tr in conn.execute("""
        SELECT tr.id as task_resource_id, r.id, tr.resource_id, tr.task_id, tr.role, tr.responsibility,
               r.resource_code, r.name, r.name as resource_name, r.type, r.type as resource_type,
               r.category, r.category as resource_category, r.department, r.department as resource_department
        FROM task_resources tr
        JOIN resources r ON tr.resource_id = r.id
        WHERE tr.task_id = ?
        ORDER BY r.name ASC
    """, (task_id,)).fetchall()]

    t_dict["subtasks"] = subtasks_list
    t_dict["subtasks_list"] = subtasks_list
    t_dict["subtask_count"] = len(subtasks_list)
    t_dict["subtask_completed_count"] = sum(1 for s in subtasks_list if s.get("completed") == 1)
    t_dict["timelogs"] = timelogs_list
    t_dict["logged_hours_sum"] = sum(safe_float(tl.get("hours"), 0.0) for tl in timelogs_list)
    t_dict["resources"] = task_resources_list
    t_dict["activities"] = [dict(a) for a in conn.execute("SELECT * FROM activity_logs WHERE task_id = ? ORDER BY timestamp DESC LIMIT 20", (task_id,)).fetchall()]
    task_risks_list = [dict(r) for r in conn.execute("SELECT * FROM project_risks WHERE task_id = ? ORDER BY id ASC", (task_id,)).fetchall()]
    t_dict["risks"] = task_risks_list
    t_dict["risk_count"] = len(task_risks_list)
    t_dict["has_high_risk"] = any(r.get("impact") in ("high", "critical") and r.get("status") != "done" for r in task_risks_list)
    att_cnt = conn.execute("SELECT COUNT(*) as c FROM attachments WHERE task_id = ?", (task_id,)).fetchone()
    t_dict["attachment_count"] = att_cnt["c"] if att_cnt else 0

    if t_dict.get("progress_pct") is None:
        if t_dict.get("status") == "done":
            t_dict["progress_pct"] = 100
        elif t_dict.get("status") == "in_review":
            t_dict["progress_pct"] = 85
        elif t_dict.get("status") == "in_progress":
            st_cnt = t_dict["subtask_count"]
            st_done = t_dict["subtask_completed_count"]
            t_dict["progress_pct"] = max(10, int((st_done / st_cnt) * 100)) if st_cnt > 0 else 50
        else:
            t_dict["progress_pct"] = 0

    t_dict["new_due_date"] = task["new_due_date"] if "new_due_date" in task.keys() else None
    t_dict["new_due_date_reason"] = task["new_due_date_reason"] if "new_due_date_reason" in task.keys() else None
    t_dict["status_flag"] = compute_task_status_flag(t_dict)
    if t_dict.get("assignee_name"):
        t_dict["assignee_name"] = clean_assignee_name(t_dict["assignee_name"])

    return t_dict

@app.get("/api/tasks/<task_id:int>")
def get_task(task_id):
    user = get_current_user()
    with get_db() as conn:
        task_dict = get_task_dict(conn, task_id)
        if not task_dict:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task_dict["project_id"], user, conn)
        if denied:
            return denied
        return json_response(task_dict)

@app.put("/api/tasks/<task_id:int>")
def update_task(task_id):
    user = get_current_user()
    try:
        data = request.json or {}
    except Exception:
        data = {}
        
    with get_db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)

        project_id = task["project_id"]
        denied = verify_project_access(project_id, user, conn)
        if denied:
            return denied

        # Enforce due_date immutability for Lead / Assignee (PM & Admin can always edit due_date)
        if user and not is_full_access(user):
            existing_due_raw = str(task["due_date"] or "").strip()
            existing_due = existing_due_raw[:10] if existing_due_raw not in ("", "null", "undefined", "None") else None
            if existing_due and ("due_date" in data or "end_date" in data):
                incoming_raw = data.get("due_date") if "due_date" in data else data.get("end_date")
                incoming_str = str(incoming_raw).strip() if incoming_raw is not None else ""
                incoming_due = incoming_str[:10] if incoming_str not in ("", "null", "undefined", "None") else None
                if incoming_due != existing_due:
                    return json_response({"error": "Actual Due Date is locked once set for Lead/Assignee. Only PM and Admin can modify it."}, status=403)

        cursor = conn.cursor()
        now_str = get_now_iso()

        # Check for restricted role (Assignee / Member)
        if user and not is_full_access(user):
            user_role = (user.get("role") or "").strip().lower()
            is_lead = user_role in ("lead", "team lead")

            # Lead users can edit all fields inside the task activity dialog!
            # For other restricted roles (Assignee / Member), enforce field restrictions:
            if not is_lead:
                ALLOWED_KEYS = {
                    "progress_pct", "progress",
                    "status",
                    "assignee_id", "assignee_name", "new_assignee_name",
                    "start_date", "end_date", "due_date",
                    "new_due_date", "new_due_date_reason",
                    "estimated_hours",
                    "actual_hours",
                    "id", "task_id",
                }

                forbidden_attempted = False

                # Check title change (never allowed for Assignee)
                if "title" in data and clean_text(data["title"]) and clean_text(data["title"]) != task["title"]:
                    forbidden_attempted = True
                # Check description change (forbidden for Assignee)
                if "description" in data and data["description"] is not None and str(data["description"]).strip() != str(task["description"] or "").strip():
                    forbidden_attempted = True
                # Check priority change
                if "priority" in data and data["priority"] and str(data["priority"]).strip() != str(task["priority"]).strip():
                    forbidden_attempted = True
                # Check sprint_id change
                if "sprint_id" in data:
                    sp = safe_int(data["sprint_id"])
                    sp = sp if (sp and sp > 0) else None
                    if sp != task["sprint_id"]:
                        forbidden_attempted = True
                # Check resource_ids change
                if "resource_ids" in data and isinstance(data["resource_ids"], list):
                    curr_res = sorted([r["resource_id"] for r in conn.execute("SELECT resource_id FROM task_resources WHERE task_id = ?", (task_id,)).fetchall()])
                    new_res = sorted([int(r) for r in data["resource_ids"] if str(r).isdigit()])
                    if curr_res != new_res:
                        forbidden_attempted = True
                # Check tags change (forbidden for Assignee)
                if "tags" in data:
                    try:
                        curr_tags = json.loads(task["tags"]) if task["tags"] else []
                    except Exception:
                        curr_tags = []
                    raw_tags = data["tags"]
                    if isinstance(raw_tags, list):
                        new_tags = [str(t).strip().lstrip('#') for t in raw_tags if str(t).strip()]
                    elif isinstance(raw_tags, str):
                        new_tags = [t.strip().lstrip('#') for t in raw_tags.split(',') if t.strip()]
                    else:
                        new_tags = []
                    if sorted([t.lower() for t in curr_tags]) != sorted([t.lower() for t in new_tags]):
                        forbidden_attempted = True
                # Check subtasks change (forbidden for Assignee)
                if "subtasks" in data and data["subtasks"]:
                    forbidden_attempted = True
                # Check order_index change
                if "order_index" in data and safe_int(data["order_index"]) != task["order_index"]:
                    forbidden_attempted = True
                # Check any other keys in data
                for k in data.keys():
                    if k not in ALLOWED_KEYS and data[k] is not None:
                        if k in task.keys() and data[k] != task[k]:
                            forbidden_attempted = True
                        elif k not in task.keys():
                            forbidden_attempted = True

                if forbidden_attempted:
                    return json_response({"error": f"Permission Denied: User role '{user.get('role')}' can only edit progress %, status, assignee, start date, end date, estimated hours, and actual hours."}, status=403)

            # Assignee validation for restricted roles: must be an existing member of that project or empty (never create a new member)
            if data.get("assignee_name") or data.get("new_assignee_name"):
                aname = clean_text(data.get("assignee_name") or data.get("new_assignee_name"))
                if aname:
                    m_row = conn.execute("SELECT id FROM members WHERE project_id = ? AND LOWER(TRIM(name)) = LOWER(TRIM(?))", (project_id, aname)).fetchone()
                    if not m_row:
                        return json_response({"error": f"Assignee '{aname}' is not an existing member of this project."}, status=400)
                    data["assignee_id"] = m_row["id"]
                    data.pop("assignee_name", None)
                    data.pop("new_assignee_name", None)
                else:
                    data["assignee_id"] = None
            if "assignee_id" in data:
                aid_val = safe_int(data["assignee_id"])
                if aid_val and aid_val > 0:
                    m_row = conn.execute("SELECT id FROM members WHERE id = ? AND project_id = ?", (aid_val, project_id)).fetchone()
                    if not m_row:
                        return json_response({"error": "Assignee must be an existing member of this project."}, status=400)

            # Status validation
            if "status" in data and data["status"]:
                st_val = str(data["status"]).strip().lower()
                if st_val not in ("backlog", "todo", "in_progress", "in_review", "done"):
                    return json_response({"error": f"Invalid status '{data['status']}'. Must be backlog, todo, in_progress, in_review, or done."}, status=400)

            # Dates validation: start <= end
            sd_check = data["start_date"] if "start_date" in data else task["start_date"]
            sd_clean = str(sd_check).strip() if sd_check and str(sd_check).strip() not in ("", "null", "undefined", "None") else None
            dd_check = data.get("due_date", data.get("end_date")) if ("due_date" in data or "end_date" in data) else task["due_date"]
            dd_clean = str(dd_check).strip() if dd_check and str(dd_check).strip() not in ("", "null", "undefined", "None") else None

            if "start_date" in data and sd_clean:
                try:
                    datetime.strptime(sd_clean[:10], "%Y-%m-%d")
                except ValueError:
                    return json_response({"error": "Invalid start date format. Must be YYYY-MM-DD."}, status=400)
            if ("due_date" in data or "end_date" in data) and dd_clean:
                try:
                    datetime.strptime(dd_clean[:10], "%Y-%m-%d")
                except ValueError:
                    return json_response({"error": "Invalid end date format. Must be YYYY-MM-DD."}, status=400)

            if sd_clean and dd_clean and dd_clean[:10] < sd_clean[:10]:
                return json_response({"error": "End date cannot be earlier than start date."}, status=400)

            # Hours validation
            if "estimated_hours" in data and data["estimated_hours"] is not None:
                try:
                    if float(data["estimated_hours"]) < 0:
                        return json_response({"error": "Estimated hours must be greater than or equal to 0."}, status=400)
                except (ValueError, TypeError):
                    return json_response({"error": "Estimated hours must be a valid number."}, status=400)

            if "actual_hours" in data and data["actual_hours"] is not None:
                try:
                    if float(data["actual_hours"]) < 0:
                        return json_response({"error": "Actual hours must be greater than or equal to 0."}, status=400)
                except (ValueError, TypeError):
                    return json_response({"error": "Actual hours must be a valid number."}, status=400)

            # Progress validation
            if ("progress_pct" in data and data["progress_pct"] is not None) or ("progress" in data and data["progress"] is not None):
                raw_p = data.get("progress_pct") if "progress_pct" in data else data.get("progress")
                try:
                    p_num = int(raw_p)
                    if p_num < 0 or p_num > 100:
                        return json_response({"error": "Progress percentage must be between 0 and 100."}, status=400)
                except (ValueError, TypeError):
                    return json_response({"error": "Progress percentage must be a valid number between 0 and 100."}, status=400)

        # 1. Text & Enum fields
        title = clean_text(data["title"]) if "title" in data and clean_text(data["title"]) else task["title"]
        desc = str(data["description"]) if "description" in data and data["description"] is not None else task["description"]
        status = str(data["status"]) if "status" in data and data["status"] else task["status"]
        priority = str(data["priority"]) if "priority" in data and data["priority"] else task["priority"]
        
        # 2. Sprint ID
        if "sprint_id" in data:
            sprint_val = data["sprint_id"]
            parsed_sprint = safe_int(sprint_val)
            sprint_id = parsed_sprint if (parsed_sprint and parsed_sprint > 0) else None
        else:
            sprint_id = task["sprint_id"]

        # 3. Assignee resolution (handles custom name input, dropdown id, and unassignment)
        assignee_id = task["assignee_id"]
        assignee_name_input = clean_assignee_name(clean_text(data.get("assignee_name") or data.get("new_assignee_name")))
        
        if assignee_name_input:
            existing_m = conn.execute(
                "SELECT id FROM members WHERE project_id = ? AND LOWER(TRIM(name)) = LOWER(TRIM(?)) ORDER BY id ASC LIMIT 1",
                (project_id, assignee_name_input)
            ).fetchone()
            if existing_m:
                assignee_id = existing_m["id"]
            else:
                avatar_colors = ["#3B82F6", "#6366F1", "#8B5CF6", "#EC4899", "#10B981", "#F59E0B", "#14B8A6", "#F97316"]
                import random
                color = random.choice(avatar_colors)
                cursor.execute("""
                    INSERT INTO members (project_id, name, email, role, avatar_color)
                    VALUES (?, ?, ?, ?, ?)
                """, (project_id, assignee_name_input, "", "Member", color))
                assignee_id = cursor.lastrowid
                record_activity(conn, project_id, "User", "Member Added", f'Added member "{assignee_name_input}"')
        elif "assignee_id" in data:
            assignee_val = data["assignee_id"]
            parsed_aid = safe_int(assignee_val)
            if parsed_aid and parsed_aid > 0:
                m_check = conn.execute("SELECT id FROM members WHERE id = ? AND project_id = ?", (parsed_aid, project_id)).fetchone()
                if m_check:
                    assignee_id = m_check["id"]
                else:
                    assignee_id = None
            else:
                assignee_id = None
        
        # 4. Dates
        if "start_date" in data:
            sd = data["start_date"]
            start_date = str(sd).strip() if sd and str(sd).strip() not in ("", "null", "undefined", "None") else None
        else:
            start_date = task["start_date"]

        if "due_date" in data or "end_date" in data:
            dd = data.get("due_date", data.get("end_date"))
            due_date = str(dd).strip() if dd and str(dd).strip() not in ("", "null", "undefined", "None") else None
        else:
            due_date = task["due_date"]

        if "new_due_date" in data:
            nd_raw = data["new_due_date"]
            new_due_date = str(nd_raw).strip() if nd_raw and str(nd_raw).strip() not in ("", "null", "undefined", "None") else None
        else:
            new_due_date = task["new_due_date"] if "new_due_date" in task.keys() else None

        if "new_due_date_reason" in data:
            new_due_date_reason = clean_text(data["new_due_date_reason"]) or None
        else:
            new_due_date_reason = task["new_due_date_reason"] if "new_due_date_reason" in task.keys() else None

        if new_due_date:
            try:
                datetime.strptime(new_due_date[:10], "%Y-%m-%d")
            except ValueError:
                return json_response({"error": "Invalid New Due Date format. Must be YYYY-MM-DD."}, status=400)
            if not new_due_date_reason:
                return json_response({"error": "Reason for New Due Date is required when setting a New Due Date."}, status=400)

        # 5. Hours & Order Index
        if "order_index" in data:
            order_index = safe_int(data["order_index"], task["order_index"])
        else:
            order_index = task["order_index"]

        if "estimated_hours" in data:
            est_hours = safe_float(data["estimated_hours"], safe_float(task["estimated_hours"], 0.0))
        else:
            est_hours = safe_float(task["estimated_hours"], 0.0)

        if "actual_hours" in data:
            act_hours = safe_float(data["actual_hours"], safe_float(task["actual_hours"], 0.0))
        else:
            act_hours = safe_float(task["actual_hours"], 0.0)

        # Progress %
        progress_pct = safe_int(data.get("progress_pct", data.get("progress")), task["progress_pct"] if "progress_pct" in task.keys() else 0)
        if progress_pct is not None:
            progress_pct = max(0, min(100, progress_pct))
        else:
            progress_pct = task["progress_pct"] if "progress_pct" in task.keys() else 0

        if status == "done" and "progress_pct" not in data and "progress" not in data:
            progress_pct = 100
        elif progress_pct == 100 and "status" not in data:
            status = "done"

        # 6. Tags
        if "tags" in data:
            raw_tags = data["tags"]
            if isinstance(raw_tags, list):
                tags_list = [str(t).strip().lstrip('#') for t in raw_tags if str(t).strip()]
            elif isinstance(raw_tags, str):
                tags_list = [t.strip().lstrip('#') for t in raw_tags.split(',') if t.strip()]
            else:
                tags_list = []
            tags_json = json.dumps(tags_list)
        else:
            tags_json = task["tags"] or "[]"

        conn.execute("""
            UPDATE tasks SET
                title = ?, description = ?, status = ?, priority = ?, sprint_id = ?,
                assignee_id = ?, order_index = ?, start_date = ?, due_date = ?,
                new_due_date = ?, new_due_date_reason = ?,
                estimated_hours = ?, actual_hours = ?, progress_pct = ?, tags = ?, updated_at = ?
            WHERE id = ?
        """, (
            title, desc, status, priority, sprint_id,
            assignee_id, order_index, start_date, due_date,
            new_due_date, new_due_date_reason,
            est_hours, act_hours, progress_pct, tags_json, now_str, task_id
        ))

        # 7. Subtasks if provided
        added_subtasks = []
        if isinstance(data.get("subtasks"), list):
            sub_row = conn.execute("SELECT COUNT(*) as cnt FROM subtasks WHERE task_id = ?", (task_id,)).fetchone()
            sub_count = sub_row["cnt"] if sub_row else 0
            for idx, sub_title in enumerate(data["subtasks"]):
                if isinstance(sub_title, str) and sub_title.strip():
                    cursor.execute("""
                        INSERT INTO subtasks (task_id, title, completed, order_index)
                        VALUES (?, ?, 0, ?)
                    """, (task_id, sub_title.strip(), sub_count + idx))
                    added_subtasks.append(sub_title.strip())

        # 8. Mapped Resources if provided
        old_res_names = []
        new_res_names = []
        res_changed = False
        if "resource_ids" in data and isinstance(data["resource_ids"], list):
            old_res_rows = conn.execute("""
                SELECT r.id, r.name FROM task_resources tr
                JOIN resources r ON tr.resource_id = r.id
                WHERE tr.task_id = ? ORDER BY r.name ASC
            """, (task_id,)).fetchall()
            old_res_ids = sorted([r["id"] for r in old_res_rows])
            old_res_names = [r["name"] for r in old_res_rows]
            conn.execute("DELETE FROM task_resources WHERE task_id = ?", (task_id,))
            new_res_ids = []
            for r_id in data["resource_ids"]:
                try:
                    r_int = int(r_id)
                    cursor.execute("""
                        INSERT OR IGNORE INTO task_resources (task_id, resource_id, project_id, created_at)
                        VALUES (?, ?, ?, ?)
                    """, (task_id, r_int, project_id, now_str))
                    new_res_ids.append(r_int)
                except Exception:
                    pass
            if sorted(new_res_ids) != old_res_ids:
                res_changed = True
                if new_res_ids:
                    ph = ",".join("?" * len(new_res_ids))
                    new_res_rows = conn.execute(f"SELECT name FROM resources WHERE id IN ({ph}) ORDER BY name ASC", new_res_ids).fetchall()
                    new_res_names = [r["name"] for r in new_res_rows]

        # Build comprehensive field-level diffs
        audit_changes = []
        changes = []

        if title != (task["title"] or ""):
            audit_changes.append({"field": "Title", "old": task["title"], "new": title})
            changes.append(f'title: "{task["title"]}" -> "{title}"')
        if (desc or "") != (task["description"] or ""):
            audit_changes.append({"field": "Description", "old": task["description"] or "", "new": desc or ""})
            changes.append("description updated")
        if status != task["status"]:
            audit_changes.append({"field": "Status", "old": task["status"], "new": status})
            changes.append(f'status: {task["status"]} -> {status}')
        if priority != task["priority"]:
            audit_changes.append({"field": "Priority", "old": task["priority"], "new": priority})
            changes.append(f'priority: {task["priority"]} -> {priority}')
        if start_date != task["start_date"]:
            audit_changes.append({"field": "Start Date", "old": task["start_date"], "new": start_date})
            changes.append(f'start_date: {task["start_date"]} -> {start_date}')
        if due_date != task["due_date"]:
            audit_changes.append({"field": "Actual Due Date", "old": task["due_date"], "new": due_date})
            changes.append(f'due_date: {task["due_date"]} -> {due_date}')
        old_new_due = task["new_due_date"] if "new_due_date" in task.keys() else None
        if new_due_date != old_new_due:
            audit_changes.append({"field": "New Due Date", "old": old_new_due, "new": new_due_date})
            changes.append(f'new_due_date: {old_new_due} -> {new_due_date}')
        old_reason = task["new_due_date_reason"] if "new_due_date_reason" in task.keys() else None
        if new_due_date_reason != old_reason:
            audit_changes.append({"field": "Reason for New Due Date", "old": old_reason, "new": new_due_date_reason})
            changes.append(f'new_due_date_reason: "{old_reason}" -> "{new_due_date_reason}"')

        old_prog = task["progress_pct"] if "progress_pct" in task.keys() and task["progress_pct"] is not None else 0
        if progress_pct != old_prog:
            audit_changes.append({"field": "Progress %", "old": f"{old_prog}%", "new": f"{progress_pct}%"})
            changes.append(f'progress: {old_prog}% -> {progress_pct}%')

        old_est = safe_float(task["estimated_hours"], 0.0)
        if est_hours != old_est:
            audit_changes.append({"field": "Est. Hours", "old": old_est, "new": est_hours})
            changes.append(f'est_hours: {old_est} -> {est_hours}')

        old_act = safe_float(task["actual_hours"], 0.0)
        if act_hours != old_act:
            audit_changes.append({"field": "Act. Hours", "old": old_act, "new": act_hours})
            changes.append(f'actual_hours: {old_act} -> {act_hours}')

        if assignee_id != task["assignee_id"]:
            old_m = conn.execute("SELECT name FROM members WHERE id = ?", (task["assignee_id"],)).fetchone() if task["assignee_id"] else None
            new_m = conn.execute("SELECT name FROM members WHERE id = ?", (assignee_id,)).fetchone() if assignee_id else None
            old_aname = old_m["name"] if old_m else "Unassigned"
            new_aname = new_m["name"] if new_m else "Unassigned"
            audit_changes.append({"field": "Assignee", "old": old_aname, "new": new_aname})
            changes.append(f'assignee: {old_aname} -> {new_aname}')

        if sprint_id != task["sprint_id"]:
            old_sp = conn.execute("SELECT name FROM sprints WHERE id = ?", (task["sprint_id"],)).fetchone() if task["sprint_id"] else None
            new_sp = conn.execute("SELECT name FROM sprints WHERE id = ?", (sprint_id,)).fetchone() if sprint_id else None
            audit_changes.append({"field": "Sprint", "old": old_sp["name"] if old_sp else "None", "new": new_sp["name"] if new_sp else "None"})
            changes.append("sprint updated")

        try:
            old_tags = json.loads(task["tags"]) if task["tags"] else []
        except Exception:
            old_tags = []
        try:
            new_tags = json.loads(tags_json) if tags_json else []
        except Exception:
            new_tags = []
        if old_tags != new_tags:
            audit_changes.append({"field": "Tags", "old": ", ".join(old_tags) or "None", "new": ", ".join(new_tags) or "None"})
            changes.append("tags updated")

        if added_subtasks:
            audit_changes.append({"field": "Subtasks Added", "old": "—", "new": ", ".join(added_subtasks)})
            changes.append(f"added {len(added_subtasks)} subtask(s)")

        if res_changed:
            audit_changes.append({"field": "Resources", "old": ", ".join(old_res_names) or "None", "new": ", ".join(new_res_names) or "None"})
            changes.append("resources updated")

        details = ", ".join(changes) if changes else "Updated task fields"
        actor_name = user.get("full_name") or user.get("username") or user.get("role", "User") if user else "User"
        record_activity(conn, project_id, actor_name, "Task Updated", f'Task "{title}": {details}', task_id=task_id)
        if audit_changes:
            record_audit_log(
                conn,
                "UPDATE",
                "task",
                f'Updated task "{title}" ({len(audit_changes)} field{"s" if len(audit_changes) != 1 else ""})',
                user=user,
                entity_id=task_id,
                entity_name=title,
                project_id=project_id,
                task_id=task_id,
                changes=audit_changes,
            )

        # Trigger Action 4 (Task Assignment) if assignee changed
        if assignee_id and assignee_id != task["assignee_id"]:
            try:
                notify_task_assigned(conn, task_id, previous_assignee_id=task["assignee_id"])
            except Exception as e:
                print(f"[Notifier] Error sending assignment notification: {e}")

        # Trigger Action 5 (Task Completed) if status changed to done
        if status == "done" and task["status"] != "done":
            try:
                notify_task_completed(conn, task_id, actor_name=actor_name)
            except Exception as e:
                print(f"[Notifier] Error sending completion notification: {e}")

        task_res = get_task_dict(conn, task_id)
        return json_response(task_res)

@app.post("/api/tasks/reorder")
def reorder_tasks():
    user = get_current_user()
    user_role = get_user_role(user)
    if user and not is_full_access(user) and user_role not in ("lead", "team lead"):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot reorder activities. Only PM, Admin, and Lead have permission."}, status=403)

    items = request.json or []
    if isinstance(items, dict) and "task_ids" in items:
        p_id = items.get("project_id")
        if p_id:
            return reorder_project_tasks(int(p_id))

    if not isinstance(items, list):
        return json_response({"error": "Expected array of items"}, status=400)
    
    with get_db() as conn:
        affected_projects = set()
        for item in items:
            t_id = item.get("task_id")
            if t_id:
                prev_task = conn.execute("SELECT status, project_id FROM tasks WHERE id = ?", (t_id,)).fetchone()
                if prev_task:
                    if not user_can_access_project(user, prev_task["project_id"], conn):
                        return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
                    affected_projects.add(prev_task["project_id"])
                    status = item.get("status")
                    order_idx = safe_int(item.get("new_order_index", item.get("order_index", 0)))
                    if status:
                        conn.execute("""
                            UPDATE tasks SET status = ?, order_index = ?, updated_at = ?
                            WHERE id = ?
                        """, (status, order_idx, get_now_iso(), t_id))
                        if status == "done" and prev_task["status"] != "done":
                            try:
                                notify_task_completed(conn, t_id, actor_name="User")
                            except Exception as e:
                                print(f"[Notifier] Error sending completion notification: {e}")
                    else:
                        conn.execute("""
                            UPDATE tasks SET order_index = ?, updated_at = ?
                            WHERE id = ?
                        """, (order_idx, get_now_iso(), t_id))
        for p_id in affected_projects:
            normalize_project_task_order(conn, p_id)
        return json_response({"success": True})

@app.post("/api/projects/<project_id:int>/tasks/reorder")
def reorder_project_tasks(project_id):
    user = get_current_user()
    user_role = get_user_role(user)
    if user and not is_full_access(user) and user_role not in ("lead", "team lead"):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot reorder activities. Only PM, Admin, and Lead have permission."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    task_ids = data.get("task_ids")
    if not task_ids and isinstance(data, list):
        task_ids = [item.get("task_id") if isinstance(item, dict) else item for item in data]
    
    if not isinstance(task_ids, list):
        return json_response({"error": "Expected task_ids array"}, status=400)

    with get_db() as conn:
        now_str = get_now_iso()
        for idx, t_id in enumerate(task_ids):
            try:
                conn.execute(
                    "UPDATE tasks SET order_index = ?, updated_at = ? WHERE id = ? AND project_id = ?",
                    (idx, now_str, int(t_id), project_id)
                )
            except (ValueError, TypeError):
                pass
        normalize_project_task_order(conn, project_id)
        bootstrap = get_bootstrap_payload(conn, active_project_id=project_id)
        return json_response({
            "success": True,
            "tasks": bootstrap["tasks"]
        })

@app.post("/api/tasks/<task_id:int>/move")
def move_task(task_id):
    user = get_current_user()
    user_role = get_user_role(user)
    if user and not is_full_access(user) and user_role not in ("lead", "team lead"):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot move activities. Only PM, Admin, and Lead have permission."}, status=403)

    data = request.json or {}
    direction = data.get("direction", "down")  # "up" or "down"
    
    with get_db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        
        project_id = task["project_id"]
        denied = verify_project_access(project_id, user, conn)
        if denied:
            return denied
        normalize_project_task_order(conn, project_id)
        tasks = conn.execute(
            "SELECT id, order_index FROM tasks WHERE project_id = ? ORDER BY order_index ASC, id ASC",
            (project_id,)
        ).fetchall()
        
        task_list = [dict(t) for t in tasks]
        idx = next((i for i, t in enumerate(task_list) if t["id"] == task_id), None)
        if idx is None:
            return json_response({"error": "Task not found in project"}, status=404)
        
        target_idx = idx - 1 if direction == "up" else idx + 1
        if 0 <= target_idx < len(task_list):
            task_list[idx], task_list[target_idx] = task_list[target_idx], task_list[idx]
            now_str = get_now_iso()
            for i, t in enumerate(task_list):
                conn.execute("UPDATE tasks SET order_index = ?, updated_at = ? WHERE id = ?", (i, now_str, t["id"]))
        
        normalize_project_task_order(conn, project_id)
        bootstrap = get_bootstrap_payload(conn, active_project_id=project_id)
        return json_response({
            "success": True,
            "tasks": bootstrap["tasks"],
            "current_project": bootstrap["current_project"]
        })

@app.delete("/api/tasks/<task_id:int>")
def delete_task(task_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot delete activities. Only PM and Admin have full access control."}, status=403)

    with get_db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        project_id = task["project_id"]
        denied = verify_project_access(project_id, user, conn)
        if denied:
            return denied
        record_activity(conn, project_id, "User", "Task Deleted", f'Deleted task "{task["title"]}"')
        record_audit_log(
            conn,
            "DELETE",
            "task",
            f'Deleted task "{task["title"]}" (#{task_id})',
            user=user,
            entity_id=task_id,
            entity_name=task["title"],
            project_id=project_id,
            task_id=task_id,
            changes=[
                {"field": "Title", "old": task["title"], "new": None},
                {"field": "Status", "old": task["status"], "new": None},
                {"field": "Due Date", "old": task["due_date"], "new": None},
            ],
        )
        try:
            folder = get_attachments_dir()
            att_rows = conn.execute("SELECT stored_name FROM attachments WHERE task_id = ?", (task_id,)).fetchall()
            for ar in att_rows:
                fpath = folder / ar["stored_name"]
                if fpath.exists():
                    fpath.unlink()
            conn.execute("DELETE FROM attachments WHERE task_id = ?", (task_id,))
        except Exception as e:
            print(f"[Attachment] Error cleaning task attachments: {e}")
        conn.execute("DELETE FROM project_risks WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        normalize_project_task_order(conn, project_id)
        return json_response({"success": True})

# ==================== SUBTASKS ====================

@app.post("/api/tasks/<task_id:int>/subtasks")
def add_subtask(task_id):
    user = get_current_user()
    data = request.json or {}
    title = data.get("title", "").strip()
    if not title:
        return json_response({"error": "Subtask title is required"}, status=400)
    
    completed = 1 if data.get("completed") else 0
    with get_db() as conn:
        task = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task["project_id"], user, conn)
        if denied:
            return denied
        
        max_idx = conn.execute("SELECT COALESCE(MAX(order_index), -1) as m FROM subtasks WHERE task_id = ?", (task_id,)).fetchone()["m"]
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO subtasks (task_id, title, completed, order_index)
            VALUES (?, ?, ?, ?)
        """, (task_id, title, completed, max_idx + 1))
        s_id = cursor.lastrowid
        subtask = conn.execute("SELECT * FROM subtasks WHERE id = ?", (s_id,)).fetchone()
        t_row = conn.execute("SELECT title FROM tasks WHERE id = ?", (task_id,)).fetchone()
        t_title = t_row["title"] if t_row else f"Task #{task_id}"
        record_audit_log(
            conn,
            "CREATE",
            "subtask",
            f'Added subtask "{title}" to task "{t_title}"',
            user=user,
            entity_id=s_id,
            entity_name=title,
            project_id=task["project_id"],
            task_id=task_id,
            changes=[{"field": "Subtask Title", "old": None, "new": title}],
        )
        return json_response(subtask, status=201)

@app.put("/api/subtasks/<subtask_id:int>")
def update_subtask(subtask_id):
    user = get_current_user()
    data = request.json or {}
    with get_db() as conn:
        sub = conn.execute("""
            SELECT s.*, t.project_id, t.title as task_title FROM subtasks s
            JOIN tasks t ON s.task_id = t.id
            WHERE s.id = ?
        """, (subtask_id,)).fetchone()
        if not sub:
            return json_response({"error": "Subtask not found"}, status=404)
        denied = verify_project_access(sub["project_id"], user, conn)
        if denied:
            return denied
        
        title = data.get("title", sub["title"])
        completed = (1 if data.get("completed") else 0) if "completed" in data else sub["completed"]

        conn.execute("UPDATE subtasks SET title = ?, completed = ? WHERE id = ?", (title, completed, subtask_id))
        updated = conn.execute("SELECT * FROM subtasks WHERE id = ?", (subtask_id,)).fetchone()
        sub_changes = []
        if title != sub["title"]:
            sub_changes.append({"field": "Subtask Title", "old": sub["title"], "new": title})
        if completed != sub["completed"]:
            sub_changes.append({"field": "Completed", "old": bool(sub["completed"]), "new": bool(completed)})
        if sub_changes:
            record_audit_log(
                conn,
                "UPDATE",
                "subtask",
                f'Updated subtask "{title}" on task "{sub["task_title"]}"',
                user=user,
                entity_id=subtask_id,
                entity_name=title,
                project_id=sub["project_id"],
                task_id=sub["task_id"],
                changes=sub_changes,
            )
        return json_response(updated)

@app.delete("/api/subtasks/<subtask_id:int>")
def delete_subtask(subtask_id):
    user = get_current_user()
    with get_db() as conn:
        sub = conn.execute("""
            SELECT s.*, t.project_id, t.title as task_title FROM subtasks s
            JOIN tasks t ON s.task_id = t.id
            WHERE s.id = ?
        """, (subtask_id,)).fetchone()
        if not sub:
            return json_response({"error": "Subtask not found"}, status=404)
        denied = verify_project_access(sub["project_id"], user, conn)
        if denied:
            return denied
        conn.execute("DELETE FROM subtasks WHERE id = ?", (subtask_id,))
        record_audit_log(
            conn,
            "DELETE",
            "subtask",
            f'Deleted subtask "{sub["title"]}" from task "{sub["task_title"]}"',
            user=user,
            entity_id=subtask_id,
            entity_name=sub["title"],
            project_id=sub["project_id"],
            task_id=sub["task_id"],
            changes=[{"field": "Subtask Title", "old": sub["title"], "new": None}],
        )
        return json_response({"success": True})

# ==================== TIME LOGS ====================

@app.post("/api/tasks/<task_id:int>/timelogs")
def add_timelog(task_id):
    user = get_current_user()
    data = request.json or {}
    hours = float(data.get("hours") or 0.0)
    if hours <= 0:
        return json_response({"error": "Valid hours required"}, status=400)
    
    member_id = data.get("member_id")
    desc = data.get("description", "")
    logged_date = data.get("logged_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now_str = get_now_iso()

    with get_db() as conn:
        task = conn.execute("SELECT project_id, title, assignee_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task["project_id"], user, conn)
        if denied:
            return denied
        
        if not member_id:
            if task["assignee_id"]:
                member_id = task["assignee_id"]
            else:
                first_m = conn.execute("SELECT id FROM members WHERE project_id = ? LIMIT 1", (task["project_id"],)).fetchone()
                if first_m:
                    member_id = first_m["id"]

        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO timelogs (task_id, member_id, hours, description, logged_date, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (task_id, member_id, hours, desc, logged_date, now_str))
        log_id = cursor.lastrowid

        total_hours = conn.execute("SELECT COALESCE(SUM(hours), 0) as s FROM timelogs WHERE task_id = ?", (task_id,)).fetchone()["s"]
        conn.execute("UPDATE tasks SET actual_hours = ?, updated_at = ? WHERE id = ?", (total_hours, now_str, task_id))

        record_activity(conn, task["project_id"], "User", "Time Logged", f'Logged {hours}h on "{task["title"]}"', task_id=task_id)
        record_audit_log(
            conn,
            "CREATE",
            "timelog",
            f'Logged {hours}h on task "{task["title"]}"',
            user=user,
            entity_id=log_id,
            entity_name=task["title"],
            project_id=task["project_id"],
            task_id=task_id,
            changes=[
                {"field": "Logged Hours", "old": None, "new": hours},
                {"field": "Total Actual Hours", "old": None, "new": total_hours},
            ],
        )

        log_row = conn.execute("""
            SELECT tl.*, m.name as member_name, m.avatar_color as member_avatar
            FROM timelogs tl
            LEFT JOIN members m ON tl.member_id = m.id
            WHERE tl.id = ?
        """, (log_id,)).fetchone()
        return json_response(log_row, status=201)

@app.delete("/api/timelogs/<log_id:int>")
def delete_timelog(log_id):
    user = get_current_user()
    with get_db() as conn:
        log = conn.execute("""
            SELECT tl.*, t.project_id, t.title as task_title FROM timelogs tl
            JOIN tasks t ON tl.task_id = t.id
            WHERE tl.id = ?
        """, (log_id,)).fetchone()
        if not log:
            return json_response({"error": "Time log not found"}, status=404)
        denied = verify_project_access(log["project_id"], user, conn)
        if denied:
            return denied
        
        task_id = log["task_id"]
        conn.execute("DELETE FROM timelogs WHERE id = ?", (log_id,))
        
        total_hours = conn.execute("SELECT COALESCE(SUM(hours), 0) as s FROM timelogs WHERE task_id = ?", (task_id,)).fetchone()["s"]
        conn.execute("UPDATE tasks SET actual_hours = ?, updated_at = ? WHERE id = ?", (total_hours, get_now_iso(), task_id))
        record_audit_log(
            conn,
            "DELETE",
            "timelog",
            f'Deleted time log ({log["hours"]}h) from task "{log["task_title"]}"',
            user=user,
            entity_id=log_id,
            entity_name=log["task_title"],
            project_id=log["project_id"],
            task_id=task_id,
            changes=[{"field": "Logged Hours", "old": log["hours"], "new": None}],
        )
        return json_response({"success": True})

@app.get("/api/projects/<project_id:int>/timelogs")
def get_project_timelogs(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    with get_db() as conn:
        logs = conn.execute("""
            SELECT tl.*, t.title as task_title, t.priority as task_priority, m.name as member_name, m.avatar_color as member_avatar
            FROM timelogs tl
            JOIN tasks t ON tl.task_id = t.id
            LEFT JOIN members m ON tl.member_id = m.id
            WHERE t.project_id = ?
            ORDER BY tl.logged_date DESC, tl.id DESC
        """, (project_id,)).fetchall()
        return json_response(logs)

# ==================== ANALYTICS ====================

@app.get("/api/portfolio/analytics")
@app.get("/api/analytics/portfolio")
def get_portfolio_analytics():
    user = get_current_user()
    role = get_user_role(user) if user else "admin"
    with get_db() as conn:
        projects = get_all_projects_aggregated(conn, user)

        projects_list = []
        tot_tasks = 0
        tot_done = 0
        tot_inprogress = 0
        tot_overdue = 0
        tot_est_hours = 0.0
        tot_act_hours = 0.0

        for p in projects:
            p_dict = dict(p)
            p_tot = p_dict["total_tasks"] or 0
            p_done = p_dict.get("completed_tasks", p_dict.get("done_tasks", 0)) or 0
            p_overdue = p_dict["overdue_tasks"] or 0
            p_rate = round((p_done / p_tot * 100), 1) if p_tot > 0 else 0.0
            p_dict["completion_rate"] = p_rate
            
            # Delivery health classification
            if p_overdue > 0:
                p_dict["health_status"] = "overdue"
            elif p_rate < 30 and p_tot > 5:
                p_dict["health_status"] = "at_risk"
            else:
                p_dict["health_status"] = "on_track"

            projects_list.append(p_dict)

            tot_tasks += p_tot
            tot_done += p_done
            tot_inprogress += (p_dict.get("in_progress_tasks") or 0)
            tot_overdue += p_overdue
            tot_est_hours += float(p_dict.get("total_actual_hours", p_dict.get("total_est_hours", 0.0)) or 0.0)
            tot_act_hours += float(p_dict.get("total_estimated_hours", p_dict.get("total_act_hours", 0.0)) or 0.0)

        overall_completion_rate = round((tot_done / tot_tasks * 100), 1) if tot_tasks > 0 else 0.0

        p_ids = [p["id"] for p in projects]
        if role == "admin" or not user:
            where_clause = ""
            where_params = []
            where_proj_clause = ""
            where_proj_params = []
        else:
            if not p_ids:
                return json_response({
                    "kpis": {
                        "total_projects": 0, "total_tasks": 0, "done_tasks": 0,
                        "in_progress_tasks": 0, "overdue_tasks": 0, "completion_rate": 0.0,
                        "total_est_hours": 0.0, "total_act_hours": 0.0
                    },
                    "projects": [],
                    "status_distribution": [],
                    "priority_distribution": [],
                    "workload": [],
                    "activities": []
                })
            ph = ",".join("?" * len(p_ids))
            where_clause = f" WHERE project_id IN ({ph})"
            where_params = list(p_ids)
            where_proj_clause = f" WHERE a.project_id IN ({ph})"
            where_proj_params = list(p_ids)

        # Global status distribution
        status_counts = conn.execute(f"""
            SELECT status, COUNT(*) as count, COALESCE(SUM(estimated_hours), 0) as est_hours, COALESCE(SUM(actual_hours), 0) as act_hours
            FROM tasks
            {where_clause}
            GROUP BY status
        """, where_params).fetchall()

        # Global priority distribution
        priority_counts = conn.execute(f"""
            SELECT priority, COUNT(*) as count
            FROM tasks
            {where_clause}
            GROUP BY priority
        """, where_params).fetchall()

        # Cross-project team workload
        w_where = f" WHERE t.project_id IN ({ph})" if (role != "admin" and user) else ""
        workload_rows = conn.execute(f"""
            SELECT 
                COALESCE(NULLIF(TRIM(m.name), ''), 'Unassigned') as name,
                COALESCE(NULLIF(TRIM(m.role), ''), 'Team Member') as role,
                COALESCE(m.avatar_color, '#3B82F6') as avatar_color,
                COUNT(t.id) as assigned_tasks,
                COUNT(CASE WHEN t.status = 'done' THEN 1 END) as completed_tasks,
                COALESCE(SUM(t.estimated_hours), 0) as total_est_hours,
                COALESCE(SUM(t.actual_hours), 0) as total_act_hours
            FROM tasks t
            LEFT JOIN members m ON t.assignee_id = m.id
            {w_where}
            GROUP BY LOWER(TRIM(COALESCE(m.name, 'Unassigned')))
            ORDER BY assigned_tasks DESC
        """, where_params).fetchall()
        workload = [dict(r) for r in workload_rows]

        # Recent activities across all projects
        acts = conn.execute(f"""
            SELECT a.*, p.name as project_name, t.title as task_title
            FROM activity_logs a
            LEFT JOIN projects p ON a.project_id = p.id
            LEFT JOIN tasks t ON a.task_id = t.id
            {where_proj_clause}
            ORDER BY a.timestamp DESC
            LIMIT 25
        """, where_proj_params).fetchall()

        result = {
            "kpis": {
                "total_projects": len(projects_list),
                "total_tasks": tot_tasks,
                "done_tasks": tot_done,
                "in_progress_tasks": tot_inprogress,
                "overdue_tasks": tot_overdue,
                "completion_rate": overall_completion_rate,
                "total_est_hours": tot_est_hours,
                "total_act_hours": tot_act_hours
            },
            "projects": projects_list,
            "status_distribution": [dict(r) for r in status_counts],
            "priority_distribution": [dict(r) for r in priority_counts],
            "workload": workload,
            "activities": [dict(r) for r in acts]
        }
        return json_response(result)

@app.get("/api/projects/<project_id:int>/analytics")
def get_analytics(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    sprint_id = request.query.get("sprint_id")
    with get_db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project:
            return json_response({"error": "Project not found"}, status=404)

        if sprint_id and sprint_id.isdigit():
            sprint = conn.execute("SELECT * FROM sprints WHERE id = ? AND project_id = ?", (int(sprint_id), project_id)).fetchone()
        else:
            sprint = conn.execute("SELECT * FROM sprints WHERE project_id = ? AND status = 'active' ORDER BY start_date DESC LIMIT 1", (project_id,)).fetchone()
            if not sprint:
                sprint = conn.execute("SELECT * FROM sprints WHERE project_id = ? ORDER BY start_date DESC LIMIT 1", (project_id,)).fetchone()

        status_counts = conn.execute("""
            SELECT status, COUNT(*) as count, COALESCE(SUM(estimated_hours), 0) as est_hours, COALESCE(SUM(actual_hours), 0) as act_hours
            FROM tasks
            WHERE project_id = ?
            GROUP BY status
        """, (project_id,)).fetchall()

        priority_counts = conn.execute("""
            SELECT priority, COUNT(*) as count
            FROM tasks
            WHERE project_id = ?
            GROUP BY priority
        """, (project_id,)).fetchall()

        workload = conn.execute("""
            SELECT m.id, m.name, m.role, m.avatar_color,
                COUNT(t.id) as assigned_tasks,
                COUNT(CASE WHEN t.status = 'done' THEN 1 END) as completed_tasks,
                COALESCE(SUM(t.estimated_hours), 0) as total_est_hours,
                COALESCE(SUM(t.actual_hours), 0) as total_act_hours
            FROM members m
            LEFT JOIN tasks t ON m.id = t.assignee_id AND t.project_id = ?
            WHERE m.project_id = ?
            GROUP BY m.id
            ORDER BY assigned_tasks DESC
        """, (project_id, project_id)).fetchall()

        if not workload:
            workload_rows = conn.execute("""
                SELECT 
                    COALESCE(m.id, 0) as id,
                    COALESCE(m.name, 'Unassigned') as name,
                    COALESCE(m.role, 'Team Member') as role,
                    COALESCE(m.avatar_color, '#3B82F6') as avatar_color,
                    COUNT(t.id) as assigned_tasks,
                    COUNT(CASE WHEN t.status = 'done' THEN 1 END) as completed_tasks,
                    COALESCE(SUM(t.estimated_hours), 0) as total_est_hours,
                    COALESCE(SUM(t.actual_hours), 0) as total_act_hours
                FROM tasks t
                LEFT JOIN members m ON t.assignee_id = m.id
                WHERE t.project_id = ?
                GROUP BY COALESCE(m.id, 0)
                ORDER BY assigned_tasks DESC
            """, (project_id,)).fetchall()
            workload = [dict(r) for r in workload_rows]
        else:
            workload = [dict(r) for r in workload]

        kpi_row = conn.execute("""
            SELECT
                COUNT(*) as total_tasks,
                COUNT(CASE WHEN status = 'done' THEN 1 END) as done_tasks,
                COUNT(CASE WHEN status = 'in_progress' THEN 1 END) as in_progress_tasks,
                COUNT(CASE WHEN status != 'done' AND COALESCE(NULLIF(new_due_date, ''), due_date) < date('now') AND COALESCE(NULLIF(new_due_date, ''), due_date) IS NOT NULL THEN 1 END) as overdue_tasks,
                COALESCE(SUM(estimated_hours), 0) as total_est_hours,
                COALESCE(SUM(actual_hours), 0) as total_act_hours
            FROM tasks
            WHERE project_id = ?
        """, (project_id,)).fetchone()

        total = kpi_row["total_tasks"] or 0
        done = kpi_row["done_tasks"] or 0
        completion_rate = round((done / total * 100), 1) if total > 0 else 0

        burndown_data = {"labels": [], "ideal": [], "actual": [], "sprint_name": sprint["name"] if sprint else "Project Timeline"}

        if sprint and sprint["start_date"] and sprint["end_date"]:
            try:
                start = datetime.strptime(sprint["start_date"][:10], "%Y-%m-%d")
                end = datetime.strptime(sprint["end_date"][:10], "%Y-%m-%d")
                days_total = max((end - start).days, 1)
                
                sprint_tasks_total_est = conn.execute(
                    "SELECT COALESCE(SUM(estimated_hours), 0) as s FROM tasks WHERE sprint_id = ?",
                    (sprint["id"],)
                ).fetchone()["s"] or 40.0

                labels = []
                ideal = []
                actual = []
                today = datetime.now()

                for i in range(days_total + 1):
                    day_dt = start + timedelta(days=i)
                    labels.append(day_dt.strftime("%b %d"))
                    
                    ideal_val = round(sprint_tasks_total_est * (1 - (i / days_total)), 1)
                    ideal.append(max(ideal_val, 0))

                    if day_dt.date() <= (today + timedelta(days=1)).date():
                        completed_by_day = conn.execute("""
                            SELECT COALESCE(SUM(hours), 0) as s FROM timelogs tl
                            JOIN tasks t ON tl.task_id = t.id
                            WHERE t.sprint_id = ? AND tl.logged_date <= ?
                        """, (sprint["id"], day_dt.strftime("%Y-%m-%d"))).fetchone()["s"]
                        actual_val = max(round(sprint_tasks_total_est - completed_by_day, 1), 0)
                        actual.append(actual_val)

                burndown_data = {
                    "labels": labels,
                    "ideal": ideal,
                    "actual": actual,
                    "sprint_name": sprint["name"]
                }
            except Exception:
                pass

        if not burndown_data["labels"]:
            dates_row = conn.execute("""
                SELECT MIN(start_date) as min_start, MAX(due_date) as max_due,
                       COALESCE(SUM(estimated_hours), 0) as total_est,
                       COALESCE(SUM(actual_hours), 0) as total_act
                FROM tasks
                WHERE project_id = ? AND start_date IS NOT NULL
            """, (project_id,)).fetchone()
            
            if dates_row and dates_row["min_start"] and dates_row["max_due"]:
                try:
                    start = datetime.strptime(dates_row["min_start"][:10], "%Y-%m-%d")
                    end = datetime.strptime(dates_row["max_due"][:10], "%Y-%m-%d")
                    total_est = float(dates_row["total_est"] or 40.0)
                    days_total = max((end - start).days, 1)
                    step_days = max(days_total // 7, 1)
                    
                    labels = []
                    ideal = []
                    actual = []
                    today = datetime.now()
                    num_steps = max(days_total // step_days, 1)
                    
                    for i in range(num_steps + 1):
                        day_dt = start + timedelta(days=min(i * step_days, days_total))
                        labels.append(day_dt.strftime("%b %d"))
                        ideal_val = round(total_est * (1 - (min(i * step_days, days_total) / days_total)), 1)
                        ideal.append(max(ideal_val, 0))
                        
                        if day_dt.date() <= (today + timedelta(days=1)).date():
                            completed_sum = conn.execute("""
                                SELECT COALESCE(SUM(estimated_hours), 0) as s FROM tasks
                                WHERE project_id = ? AND status = 'done' AND (due_date <= ? OR start_date <= ?)
                            """, (project_id, day_dt.strftime("%Y-%m-%d"), day_dt.strftime("%Y-%m-%d"))).fetchone()["s"]
                            actual.append(max(round(total_est - completed_sum, 1), 0))
                    
                    burndown_data = {
                        "labels": labels,
                        "ideal": ideal,
                        "actual": actual,
                        "sprint_name": "Project Lifecycle Progress"
                    }
                except Exception:
                    pass

        dept_counts = conn.execute("""
            SELECT 
                COALESCE(NULLIF(TRIM(m.role), ''), 'Unassigned') as department,
                COUNT(t.id) as count,
                COALESCE(SUM(t.estimated_hours), 0) as est_hours,
                COUNT(CASE WHEN t.status = 'done' THEN 1 END) as completed_count
            FROM tasks t
            LEFT JOIN members m ON t.assignee_id = m.id
            WHERE t.project_id = ?
            GROUP BY department
            ORDER BY count DESC
        """, (project_id,)).fetchall()

        result = {
            "kpis": {
                **dict(kpi_row),
                "completion_rate": completion_rate,
                "sprint_name": sprint["name"] if sprint else "Project Lifecycle"
            },
            "status_distribution": [dict(r) for r in status_counts],
            "priority_distribution": [dict(r) for r in priority_counts],
            "department_distribution": [dict(r) for r in dept_counts],
            "workload": workload,
            "burndown": burndown_data
        }
        return json_response(result)

@app.get("/api/projects/<project_id:int>/activity")
def get_activity(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    with get_db() as conn:
        acts = conn.execute("""
            SELECT a.*, t.title as task_title
            FROM activity_logs a
            LEFT JOIN tasks t ON a.task_id = t.id
            WHERE a.project_id = ?
            ORDER BY a.timestamp DESC
            LIMIT 40
        """, (project_id,)).fetchall()
        return json_response(acts)

# ==================== CUMULATIVE PROJECT ACTIVITY REPORT ====================

def build_cumulative_project_report(conn, project_id, current_user=None):
    project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not project:
        return None

    # Fetch all activities with assignee, sprint, subtasks, timelogs
    raw_tasks = conn.execute("""
        SELECT t.*,
               m.name as assignee_name, m.role as assignee_role, m.avatar_color as assignee_avatar, m.email as assignee_email,
               s.name as sprint_name
        FROM tasks t
        LEFT JOIN members m ON t.assignee_id = m.id
        LEFT JOIN sprints s ON t.sprint_id = s.id
        WHERE t.project_id = ?
        ORDER BY t.order_index ASC, t.id ASC
    """, (project_id,)).fetchall()

    members = conn.execute("SELECT * FROM members WHERE project_id = ? ORDER BY name ASC", (project_id,)).fetchall()
    milestones = conn.execute("SELECT * FROM milestones WHERE project_id = ? ORDER BY due_date ASC", (project_id,)).fetchall()
    sprints = conn.execute("SELECT * FROM sprints WHERE project_id = ? ORDER BY start_date ASC", (project_id,)).fetchall()

    # Subtasks
    subtasks_raw = conn.execute("""
        SELECT st.*
        FROM subtasks st
        JOIN tasks t ON st.task_id = t.id
        WHERE t.project_id = ?
        ORDER BY st.task_id, st.order_index ASC, st.id ASC
    """, (project_id,)).fetchall()
    subtasks_by_task = {}
    for st in subtasks_raw:
        tid = st["task_id"]
        subtasks_by_task.setdefault(tid, []).append({
            "id": st["id"],
            "title": st["title"],
            "completed": bool(st["completed"]),
            "order_index": st["order_index"]
        })

    # Timelogs
    timelogs_raw = conn.execute("""
        SELECT tl.*, m.name as member_name
        FROM timelogs tl
        JOIN tasks t ON tl.task_id = t.id
        LEFT JOIN members m ON tl.member_id = m.id
        WHERE t.project_id = ?
        ORDER BY tl.logged_date DESC
    """, (project_id,)).fetchall()
    timelogs_by_task = {}
    for tl in timelogs_raw:
        tid = tl["task_id"]
        timelogs_by_task.setdefault(tid, []).append({
            "id": tl["id"],
            "member_id": tl["member_id"],
            "member_name": tl["member_name"] or "Team Member",
            "hours": safe_float(tl["hours"]),
            "description": tl["description"] or "",
            "logged_date": tl["logged_date"]
        })

    # Activity Logs
    activity_logs_raw = conn.execute("""
        SELECT * FROM activity_logs
        WHERE project_id = ?
        ORDER BY timestamp DESC
    """, (project_id,)).fetchall()
    activity_by_task = {}
    for al in activity_logs_raw:
        tid = al["task_id"]
        if tid:
            activity_by_task.setdefault(tid, []).append({
                "id": al["id"],
                "user_name": al["user_name"],
                "action": al["action"],
                "details": al["details"] or "",
                "timestamp": al["timestamp"]
            })

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    total_activities = len(raw_tasks)
    completed_count = 0
    in_progress_count = 0
    todo_count = 0
    in_review_count = 0
    backlog_count = 0
    overdue_count = 0
    urgent_high_count = 0
    total_est_hours = 0.0
    total_act_hours = 0.0
    with_dates_count = 0
    unassigned_count = 0

    status_counts = {"done": 0, "in_progress": 0, "todo": 0, "in_review": 0, "backlog": 0}
    priority_counts = {"urgent": 0, "high": 0, "medium": 0, "low": 0}

    assignee_stats = {}
    for m in members:
        assignee_stats[m["id"]] = {
            "id": m["id"],
            "name": m["name"],
            "role": m["role"] or "Member",
            "email": m["email"] or "",
            "avatar_color": m["avatar_color"] or "#6366F1",
            "total": 0,
            "completed": 0,
            "in_progress": 0,
            "pending": 0,
            "overdue": 0,
            "total_est_hours": 0.0,
            "total_act_hours": 0.0
        }
    unassigned_stats = {
        "id": None,
        "name": "Unassigned",
        "role": "Not Assigned",
        "email": "",
        "avatar_color": "#94A3B8",
        "total": 0,
        "completed": 0,
        "in_progress": 0,
        "pending": 0,
        "overdue": 0,
        "total_est_hours": 0.0,
        "total_act_hours": 0.0
    }

    overdue_list = []
    urgent_high_pending_list = []
    missing_dates_list = []
    unassigned_list = []
    tasks_output = []

    for idx, t in enumerate(raw_tasks):
        tid = t["id"]
        status = t["status"] or "todo"
        priority = t["priority"] or "medium"
        est_h = safe_float(t["estimated_hours"])
        act_h = safe_float(t["actual_hours"])
        total_est_hours += est_h
        total_act_hours += act_h

        tags_list = []
        if t["tags"]:
            try:
                tags_list = json.loads(t["tags"]) if isinstance(t["tags"], str) else t["tags"]
                if not isinstance(tags_list, list):
                    tags_list = [str(tags_list)]
            except Exception:
                tags_list = [tag.strip() for tag in str(t["tags"]).split(",") if tag.strip()]

        subtasks = subtasks_by_task.get(tid, [])
        st_completed = sum(1 for s in subtasks if s["completed"])
        st_count = len(subtasks)

        if status == "done":
            progress_pct = 100
        elif status == "in_review":
            progress_pct = 85
        elif status == "in_progress":
            progress_pct = max(10, int((st_completed / st_count) * 100)) if st_count > 0 else 50
        else:
            progress_pct = 0

        start_d = t["start_date"]
        raw_new_due = t["new_due_date"] if "new_due_date" in t.keys() else None
        due_d = raw_new_due if (raw_new_due and str(raw_new_due).strip() not in ("", "null", "undefined", "None")) else t["due_date"]
        actual_due_d = t["due_date"]
        duration_days = None
        is_overdue = False
        delay_days = 0

        if start_d and due_d:
            try:
                d1 = datetime.strptime(start_d, "%Y-%m-%d")
                d2 = datetime.strptime(due_d, "%Y-%m-%d")
                duration_days = max(1, (d2 - d1).days + 1)
            except Exception:
                pass

        if due_d:
            with_dates_count += 1
            if status != "done" and due_d < today_str:
                is_overdue = True
                overdue_count += 1
                try:
                    due_obj = datetime.strptime(due_d, "%Y-%m-%d")
                    now_obj = datetime.strptime(today_str, "%Y-%m-%d")
                    delay_days = max(1, (now_obj - due_obj).days)
                except Exception:
                    delay_days = 1
        else:
            if not start_d and not due_d:
                missing_dates_list.append({
                    "id": tid,
                    "seq_num": idx + 1,
                    "title": t["title"],
                    "assignee_name": t["assignee_name"] or "Unassigned",
                    "status": status,
                    "priority": priority
                })

        if status == "done":
            completed_count += 1
            status_counts["done"] = status_counts.get("done", 0) + 1
        elif status == "in_progress":
            in_progress_count += 1
            status_counts["in_progress"] = status_counts.get("in_progress", 0) + 1
        elif status == "in_review":
            in_review_count += 1
            status_counts["in_review"] = status_counts.get("in_review", 0) + 1
        elif status == "backlog":
            backlog_count += 1
            status_counts["backlog"] = status_counts.get("backlog", 0) + 1
        else:
            todo_count += 1
            status_counts["todo"] = status_counts.get("todo", 0) + 1

        priority_counts[priority] = priority_counts.get(priority, 0) + 1
        if priority in ("urgent", "high"):
            urgent_high_count += 1
            if status != "done":
                urgent_high_pending_list.append({
                    "id": tid,
                    "seq_num": idx + 1,
                    "title": t["title"],
                    "priority": priority,
                    "status": status,
                    "assignee_name": t["assignee_name"] or "Unassigned",
                    "due_date": due_d or "Not Declared"
                })

        if is_overdue:
            overdue_list.append({
                "id": tid,
                "seq_num": idx + 1,
                "title": t["title"],
                "due_date": due_d,
                "delay_days": delay_days,
                "assignee_name": t["assignee_name"] or "Unassigned",
                "priority": priority,
                "status": status
            })

        aid = t["assignee_id"]
        if aid and aid in assignee_stats:
            astat = assignee_stats[aid]
            astat["total"] += 1
            astat["total_est_hours"] += est_h
            astat["total_act_hours"] += act_h
            if status == "done":
                astat["completed"] += 1
            elif status == "in_progress":
                astat["in_progress"] += 1
            else:
                astat["pending"] += 1
            if is_overdue:
                astat["overdue"] += 1
        else:
            unassigned_count += 1
            unassigned_stats["total"] += 1
            unassigned_stats["total_est_hours"] += est_h
            unassigned_stats["total_act_hours"] += act_h
            if status == "done":
                unassigned_stats["completed"] += 1
            elif status == "in_progress":
                unassigned_stats["in_progress"] += 1
            else:
                unassigned_stats["pending"] += 1
            if is_overdue:
                unassigned_stats["overdue"] += 1
            unassigned_list.append({
                "id": tid,
                "seq_num": idx + 1,
                "title": t["title"],
                "status": status,
                "priority": priority,
                "due_date": due_d or "Not Declared"
            })

        deliverables_text = None
        if t["description"] and "deliverable" in t["description"].lower():
            deliverables_text = t["description"]
        elif tags_list:
            deliverables_text = f"Activity Deliverables Tagged: {', '.join(tags_list)}"

        depends_on = []
        blocks = []
        if idx > 0:
            prev_t = raw_tasks[idx - 1]
            depends_on.append({
                "id": prev_t["id"],
                "seq_num": idx,
                "title": prev_t["title"],
                "status": prev_t["status"]
            })
        if idx < len(raw_tasks) - 1:
            next_t = raw_tasks[idx + 1]
            blocks.append({
                "id": next_t["id"],
                "seq_num": idx + 2,
                "title": next_t["title"],
                "status": next_t["status"]
            })

        tasks_output.append({
            "id": tid,
            "seq_num": idx + 1,
            "title": t["title"],
            "description": t["description"] or "",
            "status": status,
            "priority": priority,
            "order_index": t["order_index"],
            "start_date": start_d,
            "due_date": due_d,
            "duration_days": duration_days,
            "is_overdue": is_overdue,
            "delay_days": delay_days,
            "estimated_hours": est_h,
            "actual_hours": act_h,
            "progress_pct": progress_pct,
            "assignee_id": aid,
            "assignee_name": t["assignee_name"] or "Unassigned",
            "assignee_role": t["assignee_role"] or "Not Set",
            "assignee_avatar": t["assignee_avatar"] or "#94A3B8",
            "assignee_email": t["assignee_email"] or "",
            "sprint_id": t["sprint_id"],
            "sprint_name": t["sprint_name"] or "Standard Phase",
            "tags": tags_list,
            "subtasks": subtasks,
            "subtask_count": st_count,
            "subtask_completed_count": st_completed,
            "timelogs": timelogs_by_task.get(tid, []),
            "activity_history": activity_by_task.get(tid, []),
            "deliverables": deliverables_text or "",
            "dependencies": {
                "depends_on": depends_on,
                "blocks": blocks
            },
            "created_at": t["created_at"],
            "updated_at": t["updated_at"]
        })

    completion_pct = round((completed_count / total_activities * 100), 1) if total_activities > 0 else 0.0

    assignee_summary_list = []
    for uid, s in assignee_stats.items():
        if s["total"] > 0:
            s["completion_pct"] = round((s["completed"] / s["total"] * 100), 1)
            assignee_summary_list.append(s)
    if unassigned_stats["total"] > 0:
        unassigned_stats["completion_pct"] = round((unassigned_stats["completed"] / unassigned_stats["total"] * 100), 1)
        assignee_summary_list.append(unassigned_stats)

    assignee_summary_list.sort(key=lambda x: x["total"], reverse=True)

    gen_by = "System Administrator"
    if current_user and isinstance(current_user, dict) and current_user.get("full_name"):
        gen_by = current_user["full_name"]

    first_start = next((t["start_date"] for t in tasks_output if t["start_date"]), "Project Inception")
    last_due = next((t["due_date"] for t in reversed(tasks_output) if t["due_date"]), "Current Date")

    now_iso = get_now_iso()
    period_str = f"{first_start} to {last_due}"

    curr_u = current_user or get_current_user()
    is_full = is_full_access(curr_u)

    proj_dict = {
        "id": project["id"],
        "name": project["name"],
        "description": project["description"] or "",
        "created_at": project["created_at"],
        "updated_at": project["updated_at"],
    }
    if is_full:
        for k in ("project_code", "cas_no", "project_manager", "project_owner", "task_owner", "po_number", "po_value", "project_scope",
                  "received_date", "delivery_date", "tech_pack",
                  "customer_name", "chemist_name", "total_deliverable_quantity", "actual_deliverable_quantity", "project_budget"):
            if k in project.keys():
                proj_dict[k] = project[k]

    report_payload = {
        "project": proj_dict,
        "metadata": {
            "generated_at": now_iso,
            "generated_by": gen_by,
            "reporting_period": period_str,
            "project_name": project["name"],
            "project_id": project["id"]
        },
        "generated_at": now_iso,
        "generated_by": gen_by,
        "reporting_period": period_str,
        "kpis": {
            "total_activities": total_activities,
            "completed": completed_count,
            "in_progress": in_progress_count,
            "to_do": todo_count,
            "in_review": in_review_count,
            "backlog": backlog_count,
            "overdue": overdue_count,
            "urgent_high": urgent_high_count,
            "completion_pct": completion_pct,
            "total_estimated_hours": total_est_hours,
            "total_actual_hours": total_act_hours,
            "activities_with_dates": with_dates_count,
            "activities_without_dates": total_activities - with_dates_count,
            "unassigned_activities": unassigned_count
        },
        "status_breakdown": status_counts,
        "priority_breakdown": priority_counts,
        "assignee_summary": assignee_summary_list,
        "workload": assignee_summary_list,
        "milestones": [dict(m) for m in milestones],
        "sprints": [dict(s) for s in sprints],
        "attention_required": {
            "overdue": overdue_list,
            "urgent_high_pending": urgent_high_pending_list,
            "missing_dates": missing_dates_list,
            "unassigned": unassigned_list
        },
        "activities": tasks_output
    }
    if is_full:
        report_payload["charter"] = {
            "deliverables": [dict(r) for r in conn.execute(
                "SELECT * FROM deliverables WHERE project_id = ? ORDER BY COALESCE(due_date, '9999'), id",
                (project_id,)).fetchall()],
            "risks": [dict(r) for r in conn.execute(
                "SELECT * FROM project_risks WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()],
        }
    return report_payload

def generate_cumulative_project_excel(report):
    import io
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()

    navy_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    blue_header_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    accent_fill = PatternFill(start_color="3B82F6", end_color="3B82F6", fill_type="solid")
    light_blue_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    status_done_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    status_prog_fill = PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid")
    prio_urgent_fill = PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid")
    prio_high_fill = PatternFill(start_color="FFEDD5", end_color="FFEDD5", fill_type="solid")

    title_font = Font(name="Calibri", size=15, bold=True, color="FFFFFF")
    section_font = Font(name="Calibri", size=12, bold=True, color="FFFFFF")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    bold_font = Font(name="Calibri", size=11, bold=True, color="0F172A")
    regular_font = Font(name="Calibri", size=10, color="334155")
    small_italic_font = Font(name="Calibri", size=9, italic=True, color="64748B")

    thin_border = Border(
        left=Side(style='thin', color='CBD5E1'),
        right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'),
        bottom=Side(style='thin', color='CBD5E1')
    )

    # 1. Executive Summary Sheet
    ws1 = wb.active
    ws1.title = "Executive Summary"
    ws1.views.sheetView[0].showGridLines = True

    ws1.merge_cells("A1:G2")
    ws1["A1"] = f"ProjectPulse — Cumulative Project Activity Report\n{report['project']['name']} (ID: #{report['project']['id']})"
    ws1["A1"].font = title_font
    ws1["A1"].fill = navy_fill
    ws1["A1"].alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    ws1["A3"] = f"Generated: {report['generated_at'][:19].replace('T', ' ')} UTC | Generated By: {report['generated_by']} | Period: {report.get('reporting_period', 'All')}"
    ws1["A3"].font = small_italic_font
    ws1.merge_cells("A3:G3")

    ws1["A5"] = "1. Executive Key Performance Indicators (KPIs)"
    ws1["A5"].font = section_font
    ws1["A5"].fill = accent_fill
    ws1.merge_cells("A5:G5")

    kpi_items = [
        ("Total Activities", report["kpis"]["total_activities"], "Completed Activities", report["kpis"]["completed"]),
        ("In Progress Activities", report["kpis"]["in_progress"], "Pending / To Do", report["kpis"]["to_do"]),
        ("Overdue Activities", report["kpis"]["overdue"], "Urgent & High Priority", report["kpis"]["urgent_high"]),
        ("Overall Completion Rate", f"{report['kpis']['completion_pct']}%", "Activities with Dates", report["kpis"]["activities_with_dates"]),
        ("Total Estimated Hours", f"{report['kpis']['total_estimated_hours']} hrs", "Total Actual Hours Logged", f"{report['kpis']['total_actual_hours']} hrs"),
    ]

    r_idx = 6
    for left_label, left_val, right_label, right_val in kpi_items:
        ws1.cell(row=r_idx, column=1, value=left_label).font = bold_font
        ws1.cell(row=r_idx, column=2, value=left_val).font = bold_font
        ws1.cell(row=r_idx, column=4, value=right_label).font = bold_font
        ws1.cell(row=r_idx, column=5, value=right_val).font = bold_font
        for c in [1, 2, 4, 5]:
            ws1.cell(row=r_idx, column=c).border = thin_border
            if c in [1, 4]:
                ws1.cell(row=r_idx, column=c).fill = light_blue_fill
        r_idx += 1

    r_idx += 2
    ws1.cell(row=r_idx, column=1, value="2. Team Resource Workload & Delivery Summary").font = section_font
    ws1.cell(row=r_idx, column=1).fill = accent_fill
    ws1.merge_cells(start_row=r_idx, start_column=1, end_row=r_idx, end_column=7)
    r_idx += 1

    team_headers = ["Assignee Name", "Role", "Assigned Activities", "Completed", "In Progress", "Overdue", "Completion %"]
    for col_idx, h in enumerate(team_headers, 1):
        cell = ws1.cell(row=r_idx, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = blue_header_fill
        cell.alignment = Alignment(horizontal="center" if col_idx > 2 else "left")
        cell.border = thin_border
    r_idx += 1

    for row_data in report.get("assignee_summary", []):
        ws1.cell(row=r_idx, column=1, value=row_data["name"]).font = bold_font
        ws1.cell(row=r_idx, column=2, value=row_data["role"]).font = regular_font
        ws1.cell(row=r_idx, column=3, value=row_data["total"]).alignment = Alignment(horizontal="center")
        ws1.cell(row=r_idx, column=4, value=row_data["completed"]).alignment = Alignment(horizontal="center")
        ws1.cell(row=r_idx, column=5, value=row_data["in_progress"]).alignment = Alignment(horizontal="center")
        ws1.cell(row=r_idx, column=6, value=row_data["overdue"]).alignment = Alignment(horizontal="center")
        ws1.cell(row=r_idx, column=7, value=f"{row_data.get('completion_pct', 0)}%").alignment = Alignment(horizontal="center")
        for c in range(1, 8):
            ws1.cell(row=r_idx, column=c).border = thin_border
        r_idx += 1

    for col in ws1.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws1.column_dimensions[col_letter].width = max(max_len + 3, 14)

    # 2. Activity Register Sheet
    ws2 = wb.create_sheet(title="Activity Register")
    ws2.views.sheetView[0].showGridLines = True

    act_headers = [
        "Seq #", "ID", "Activity Title", "Status",
        "Owner", "Role", "Start Date", "End Date", "Duration (Days)",
        "Progress %", "Subtasks (Done/Total)",
        "Tags", "Description", "Deliverables", "Dependencies (Depends On)", "Dependencies (Blocks)"
    ]

    for col_idx, h in enumerate(act_headers, 1):
        cell = ws2.cell(row=1, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = blue_header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = thin_border
    ws2.row_dimensions[1].height = 28

    r_idx = 2
    for t in report.get("activities", []):
        subtasks_str = f"{t.get('subtask_completed_count', 0)} / {t.get('subtask_count', 0)}" if t.get('subtask_count', 0) > 0 else "None"
        tags_str = ", ".join(t.get("tags", [])) if t.get("tags") else "None"
        depends_on_str = ", ".join([f"#{d['seq_num']} {d['title']}" for d in t.get("dependencies", {}).get("depends_on", [])]) or "None"
        blocks_str = ", ".join([f"#{b['seq_num']} {b['title']}" for b in t.get("dependencies", {}).get("blocks", [])]) or "None"

        ws2.cell(row=r_idx, column=1, value=f"#{t['seq_num']:02d}").alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=2, value=t["id"]).alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=3, value=t["title"]).font = bold_font
        
        status_cell = ws2.cell(row=r_idx, column=4, value=t["status"].upper().replace("_", " "))
        status_cell.alignment = Alignment(horizontal="center")
        if t["status"] == "done":
            status_cell.fill = status_done_fill
        elif t["status"] == "in_progress":
            status_cell.fill = status_prog_fill

        ws2.cell(row=r_idx, column=5, value=t["assignee_name"])
        ws2.cell(row=r_idx, column=6, value=t["assignee_role"])
        ws2.cell(row=r_idx, column=7, value=t["start_date"] or "Not Set").alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=8, value=t["due_date"] or "Not Set").alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=9, value=t["duration_days"] or "N/A").alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=10, value=f"{t['progress_pct']}%").alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=11, value=subtasks_str).alignment = Alignment(horizontal="center")
        ws2.cell(row=r_idx, column=12, value=tags_str)
        ws2.cell(row=r_idx, column=13, value=t["description"] or "Not Available")
        ws2.cell(row=r_idx, column=14, value=t["deliverables"] or "Not Available")
        ws2.cell(row=r_idx, column=15, value=depends_on_str)
        ws2.cell(row=r_idx, column=16, value=blocks_str)

        for c in range(1, 17):
            ws2.cell(row=r_idx, column=c).border = thin_border
            if c != 3:
                ws2.cell(row=r_idx, column=c).font = regular_font
        r_idx += 1

    for col in ws2.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws2.column_dimensions[col_letter].width = min(max(max_len + 3, 12), 40)

    # 3. Attention Required Sheet
    ws3 = wb.create_sheet(title="Attention Required")
    ws3.views.sheetView[0].showGridLines = True

    ws3["A1"] = "Critical Attention Required — Overdue & High Priority Items"
    ws3["A1"].font = section_font
    ws3["A1"].fill = PatternFill(start_color="DC2626", end_color="DC2626", fill_type="solid")
    ws3.merge_cells("A1:F1")

    risk_headers = ["Category", "Activity #", "Activity Title", "Assignee", "Due Date", "Status / Delay"]
    for col_idx, h in enumerate(risk_headers, 1):
        cell = ws3.cell(row=2, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = blue_header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = thin_border

    r_idx = 3
    for o in report.get("attention_required", {}).get("overdue", []):
        ws3.cell(row=r_idx, column=1, value="OVERDUE").fill = prio_urgent_fill
        ws3.cell(row=r_idx, column=2, value=f"#{o['seq_num']:02d}").alignment = Alignment(horizontal="center")
        ws3.cell(row=r_idx, column=3, value=o["title"]).font = bold_font
        ws3.cell(row=r_idx, column=4, value=o["assignee_name"])
        ws3.cell(row=r_idx, column=5, value=o["due_date"]).alignment = Alignment(horizontal="center")
        ws3.cell(row=r_idx, column=6, value=f"Overdue by {o.get('delay_days', 1)} day(s)").font = Font(color="DC2626", bold=True)
        for c in range(1, 7):
            ws3.cell(row=r_idx, column=c).border = thin_border
        r_idx += 1

    for u in report.get("attention_required", {}).get("urgent_high_pending", []):
        ws3.cell(row=r_idx, column=1, value=f"PENDING ({u['priority'].upper()})").fill = prio_high_fill
        ws3.cell(row=r_idx, column=2, value=f"#{u['seq_num']:02d}").alignment = Alignment(horizontal="center")
        ws3.cell(row=r_idx, column=3, value=u["title"]).font = bold_font
        ws3.cell(row=r_idx, column=4, value=u["assignee_name"])
        ws3.cell(row=r_idx, column=5, value=u["due_date"]).alignment = Alignment(horizontal="center")
        ws3.cell(row=r_idx, column=6, value=u["status"].upper())
        for c in range(1, 7):
            ws3.cell(row=r_idx, column=c).border = thin_border
        r_idx += 1

    for col in ws3.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws3.column_dimensions[col_letter].width = max(max_len + 3, 14)

    # 4. Milestones Sheet
    ws4 = wb.create_sheet(title="Milestones Roadmap")
    ws4.views.sheetView[0].showGridLines = True

    ws4["A1"] = "Project Milestones & Deliverables Roadmap"
    ws4["A1"].font = section_font
    ws4["A1"].fill = accent_fill
    ws4.merge_cells("A1:D1")

    m_headers = ["Milestone ID", "Milestone Title", "Target Due Date", "Status"]
    for col_idx, h in enumerate(m_headers, 1):
        cell = ws4.cell(row=2, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = blue_header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = thin_border

    r_idx = 3
    for m in report.get("milestones", []):
        ws4.cell(row=r_idx, column=1, value=f"#{m['id']}").alignment = Alignment(horizontal="center")
        ws4.cell(row=r_idx, column=2, value=m["title"]).font = bold_font
        ws4.cell(row=r_idx, column=3, value=m["due_date"]).alignment = Alignment(horizontal="center")
        ws4.cell(row=r_idx, column=4, value=m["status"].upper()).alignment = Alignment(horizontal="center")
        for c in range(1, 5):
            ws4.cell(row=r_idx, column=c).border = thin_border
        r_idx += 1

    for col in ws4.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = get_column_letter(col[0].column)
        ws4.column_dimensions[col_letter].width = max(max_len + 3, 16)

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output.getvalue()

@app.get("/api/projects/<project_id:int>/cumulative-report")
def get_cumulative_report_endpoint(project_id):
    curr_user = get_current_user()
    denied = verify_project_access(project_id, curr_user)
    if denied:
        return denied
    with get_db() as conn:
        report_data = build_cumulative_project_report(conn, project_id, current_user=curr_user)
        if not report_data:
            return json_response({"error": "Project not found"}, status=404)
        return json_response(report_data)

@app.get("/api/projects/<project_id:int>/cumulative-report/export")
def export_cumulative_report_endpoint(project_id):
    curr_user = get_current_user()
    denied = verify_project_access(project_id, curr_user)
    if denied:
        return denied
    with get_db() as conn:
        report_data = build_cumulative_project_report(conn, project_id, current_user=curr_user)
        if not report_data:
            return json_response({"error": "Project not found"}, status=404)
        
        excel_bytes = generate_cumulative_project_excel(report_data)
        safe_name = re.sub(r'[^a-zA-Z0-9_\-]', '_', report_data['project']['name'])
        filename = f"{safe_name}_Cumulative_Activity_Report.xlsx"

        response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        response.set_header("Content-Disposition", f'attachment; filename="{filename}"')
        return excel_bytes

@app.get("/api/projects/<project_id:int>/report")
def get_report_endpoint_alias(project_id):
    return get_cumulative_report_endpoint(project_id)

# ==================== PROJECT CHARTER & DASHBOARD ====================

charter_module.register(
    app,
    get_db=get_db, json_response=json_response, request=request,
    get_current_user=get_current_user, is_full_access=is_full_access,
    get_now_iso=get_now_iso, record_activity=record_activity, clean_text=clean_text,
    sanitize_projects_for_user=sanitize_projects_for_user,
    user_can_access_project=user_can_access_project,
    check_project_owner_match=check_project_owner_match,
    record_audit_log=record_audit_log,
)

# ==================== USER MANAGEMENT (ADMIN ONLY) ====================

users_module.register(
    app,
    get_db=get_db, json_response=json_response, request=request,
    get_current_user=get_current_user, clean_text=clean_text, get_now_iso=get_now_iso,
    record_audit_log=record_audit_log, invalidate_session_cache=invalidate_session_cache,
)

# ==================== AUDIT LOG TRACKER (ADMIN ONLY) ====================

def _require_admin_audit():
    user = get_current_user()
    if not user:
        return None, json_response({"error": "Authentication required"}, status=401)
    if get_user_role(user) != "admin":
        return None, json_response({"error": "Forbidden: Administrator access required for Audit Log."}, status=403)
    return user, None

def _build_audit_where():
    clauses = []
    params = []

    search = (request.query.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        clauses.append("(LOWER(summary) LIKE LOWER(?) OR LOWER(username) LIKE LOWER(?) OR LOWER(COALESCE(full_name,'')) LIKE LOWER(?) OR LOWER(COALESCE(entity_name,'')) LIKE LOWER(?) OR LOWER(COALESCE(project_name,'')) LIKE LOWER(?) OR LOWER(COALESCE(changes_json,'')) LIKE LOWER(?))")
        params.extend([like, like, like, like, like, like])

    uname = (request.query.get("username") or "").strip().lower()
    if uname:
        clauses.append("LOWER(username) = ?")
        params.append(uname)

    action_type = (request.query.get("action_type") or "").strip().upper()
    if action_type:
        clauses.append("UPPER(action_type) = ?")
        params.append(action_type)

    entity_type = (request.query.get("entity_type") or "").strip().lower()
    if entity_type:
        clauses.append("LOWER(entity_type) = ?")
        params.append(entity_type)

    proj_id = safe_int(request.query.get("project_id"))
    if proj_id and proj_id > 0:
        clauses.append("project_id = ?")
        params.append(proj_id)

    date_from = (request.query.get("date_from") or "").strip()[:10]
    if date_from:
        clauses.append("SUBSTR(timestamp, 1, 10) >= ?")
        params.append(date_from)

    date_to = (request.query.get("date_to") or "").strip()[:10]
    if date_to:
        clauses.append("SUBSTR(timestamp, 1, 10) <= ?")
        params.append(date_to)

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where_sql, params

@app.get("/api/admin/audit-logs")
def get_admin_audit_logs():
    _, err = _require_admin_audit()
    if err:
        return err

    limit = max(1, min(500, safe_int(request.query.get("limit"), 100)))
    offset = max(0, safe_int(request.query.get("offset"), 0))
    where_sql, params = _build_audit_where()

    with get_db() as conn:
        total = conn.execute(f"SELECT COUNT(*) as c FROM audit_logs {where_sql}", params).fetchone()["c"]
        rows = conn.execute(
            f"SELECT * FROM audit_logs {where_sql} ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
            params + [limit, offset]
        ).fetchall()

        logs = []
        for r in rows:
            d = dict(r)
            try:
                d["changes"] = json.loads(d.get("changes_json") or "[]")
            except Exception:
                d["changes"] = []
            logs.append(d)

        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        kpi_row = conn.execute("""
            SELECT
                COUNT(*) AS total_events,
                SUM(CASE WHEN UPPER(action_type) IN ('CREATE', 'UPLOAD', 'IMPORT') THEN 1 ELSE 0 END) AS creates,
                SUM(CASE WHEN UPPER(action_type) = 'UPDATE' THEN 1 ELSE 0 END) AS updates,
                SUM(CASE WHEN UPPER(action_type) = 'DELETE' THEN 1 ELSE 0 END) AS deletes,
                COUNT(DISTINCT LOWER(username)) AS active_users,
                SUM(CASE WHEN SUBSTR(timestamp, 1, 10) = ? THEN 1 ELSE 0 END) AS today_events
            FROM audit_logs
        """, (today_prefix,)).fetchone()

        users_filter = conn.execute("""
            SELECT LOWER(username) as username,
                   MAX(COALESCE(full_name, username)) as full_name,
                   MAX(COALESCE(user_role, '')) as role
            FROM audit_logs
            GROUP BY LOWER(username)
            ORDER BY full_name ASC
        """).fetchall()

        projects_filter = conn.execute("""
            SELECT DISTINCT project_id as id, project_name as name
            FROM audit_logs
            WHERE project_id IS NOT NULL AND project_name IS NOT NULL AND project_name != ''
            ORDER BY project_name ASC
        """).fetchall()

        entity_types = [r["entity_type"] for r in conn.execute("SELECT DISTINCT LOWER(entity_type) as entity_type FROM audit_logs ORDER BY entity_type ASC").fetchall()]
        action_types = [r["action_type"] for r in conn.execute("SELECT DISTINCT UPPER(action_type) as action_type FROM audit_logs ORDER BY action_type ASC").fetchall()]

        return json_response({
            "logs": logs,
            "total": total,
            "limit": limit,
            "offset": offset,
            "kpis": {
                "total_events": kpi_row["total_events"] or 0,
                "creates": kpi_row["creates"] or 0,
                "updates": kpi_row["updates"] or 0,
                "deletes": kpi_row["deletes"] or 0,
                "active_users": kpi_row["active_users"] or 0,
                "today_events": kpi_row["today_events"] or 0,
            },
            "filters": {
                "users": [dict(u) for u in users_filter],
                "projects": [dict(p) for p in projects_filter],
                "entity_types": entity_types,
                "action_types": action_types,
            }
        })

@app.get("/api/admin/audit-logs/export")
def export_admin_audit_logs():
    _, err = _require_admin_audit()
    if err:
        return err

    where_sql, params = _build_audit_where()
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT * FROM audit_logs {where_sql} ORDER BY timestamp DESC, id DESC LIMIT 2000",
            params
        ).fetchall()

    import io
    import csv
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Timestamp", "Username", "Full Name", "Role", "Action", "Entity Type", "Entity Name", "Project", "Summary", "Field Changes"])
    for r in rows:
        try:
            changes = json.loads(r["changes_json"] or "[]")
            changes_str = "; ".join(f'{c.get("field")}: {c.get("old")} -> {c.get("new")}' for c in changes)
        except Exception:
            changes_str = ""
        writer.writerow([
            r["timestamp"], r["username"], r["full_name"] or "", r["user_role"] or "",
            r["action_type"], r["entity_type"], r["entity_name"] or "",
            r["project_name"] or "", r["summary"], changes_str
        ])

    response.content_type = "text/csv; charset=utf-8"
    response.set_header("Content-Disposition", 'attachment; filename="projectpulse_audit_logs.csv"')
    return buf.getvalue()

# ==================== EXPORT & IMPORT ====================

@app.get("/api/projects/<project_id:int>/export")
def export_project(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    with get_db() as conn:
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not project:
            return json_response({"error": "Project not found"}, status=404)
        
        members = [dict(m) for m in conn.execute("SELECT * FROM members WHERE project_id = ?", (project_id,)).fetchall()]
        sprints = [dict(s) for s in conn.execute("SELECT * FROM sprints WHERE project_id = ?", (project_id,)).fetchall()]
        milestones = [dict(m) for m in conn.execute("SELECT * FROM milestones WHERE project_id = ?", (project_id,)).fetchall()]
        tasks = conn.execute("SELECT * FROM tasks WHERE project_id = ?", (project_id,)).fetchall()

        all_tasks = []
        for t in tasks:
            t_dict = dict(t)
            t_dict["subtasks"] = [dict(s) for s in conn.execute("SELECT * FROM subtasks WHERE task_id = ?", (t["id"],)).fetchall()]
            t_dict["timelogs"] = [dict(tl) for tl in conn.execute("SELECT * FROM timelogs WHERE task_id = ?", (t["id"],)).fetchall()]
            all_tasks.append(t_dict)

        export_data = {
            "version": "1.0",
            "exported_at": get_now_iso(),
            "project": sanitize_project_for_user(project),
            "members": members,
            "sprints": sprints,
            "milestones": milestones,
            "tasks": all_tasks
        }
        return json_response(export_data)

@app.post("/api/projects/import")
def import_project():
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot import projects. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    p_data = data.get("project", {})
    if not p_data or "name" not in p_data:
        return json_response({"error": "Invalid project import structure"}, status=400)

    now_str = get_now_iso()
    owner_val = p_data.get("project_owner") or p_data.get("project_manager")
    if not owner_val and user:
        owner_val = user.get("username")
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO projects (name, description, color, project_owner, project_manager, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            p_data.get("name") + " (Imported)",
            p_data.get("description", ""),
            p_data.get("color", "#3B82F6"),
            owner_val,
            owner_val,
            now_str,
            now_str
        ))
        new_p_id = cursor.lastrowid

        member_map = {}
        for m in data.get("members", []):
            cursor.execute("""
                INSERT INTO members (project_id, name, email, role, avatar_color)
                VALUES (?, ?, ?, ?, ?)
            """, (new_p_id, m["name"], m.get("email", ""), m.get("role", "Member"), m.get("avatar_color", "#6366F1")))
            member_map[m["id"]] = cursor.lastrowid

        sprint_map = {}
        for s in data.get("sprints", []):
            cursor.execute("""
                INSERT INTO sprints (project_id, name, goal, start_date, end_date, status)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (new_p_id, s["name"], s.get("goal", ""), s.get("start_date"), s.get("end_date"), s.get("status", "planning")))
            sprint_map[s["id"]] = cursor.lastrowid

        for m in data.get("milestones", []):
            cursor.execute("""
                INSERT INTO milestones (project_id, title, due_date, status)
                VALUES (?, ?, ?, ?)
            """, (new_p_id, m["title"], m["due_date"], m.get("status", "pending")))

        for t in data.get("tasks", []):
            new_sprint_id = sprint_map.get(t.get("sprint_id"))
            new_assignee_id = member_map.get(t.get("assignee_id"))
            cursor.execute("""
                INSERT INTO tasks (
                    project_id, sprint_id, title, description, status, priority,
                    order_index, start_date, due_date, estimated_hours, actual_hours,
                    assignee_id, tags, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                new_p_id, new_sprint_id, t["title"], t.get("description", ""),
                t.get("status", "todo"), t.get("priority", "medium"), t.get("order_index", 0),
                t.get("start_date"), t.get("due_date"), t.get("estimated_hours", 0.0),
                t.get("actual_hours", 0.0), new_assignee_id, json.dumps(t.get("tags", [])),
                now_str, now_str
            ))
            new_t_id = cursor.lastrowid

            for sub in t.get("subtasks", []):
                cursor.execute("""
                    INSERT INTO subtasks (task_id, title, completed, order_index)
                    VALUES (?, ?, ?, ?)
                """, (new_t_id, sub["title"], sub.get("completed", 0), sub.get("order_index", 0)))

            for tl in t.get("timelogs", []):
                new_m_id = member_map.get(tl.get("member_id"))
                cursor.execute("""
                    INSERT INTO timelogs (task_id, member_id, hours, description, logged_date, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (new_t_id, new_m_id, tl["hours"], tl.get("description", ""), tl.get("logged_date", now_str[:10]), now_str))

        record_activity(conn, new_p_id, "System", "Project Imported", "Imported project backup")
        bootstrap = get_bootstrap_payload(conn, active_project_id=new_p_id)
        return json_response({
            "success": True,
            "project_id": new_p_id,
            "projects": bootstrap["projects"],
            "current_project": bootstrap["current_project"],
            "tasks": bootstrap["tasks"]
        })

# ==================== GANTT EXCEL / CSV UPLOAD ====================

@app.get("/api/gantt/sample_csv")
def get_sample_gantt_csv():
    response.content_type = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = "attachment; filename=\"sample_gantt_schedule.csv\""
    return generate_sample_gantt_csv()

@app.get("/api/gantt/sample_xlsx")
def get_sample_gantt_xlsx():
    response.content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response.headers["Content-Disposition"] = "attachment; filename=\"sample_gantt_schedule.xlsx\""
    return generate_sample_gantt_excel()

@app.post("/api/projects/<project_id:int>/upload_gantt")
def upload_gantt_file(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot upload Gantt files. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    upload = request.files.get("file")
    if not upload:
        return json_response({"error": "No file uploaded"}, status=400)

    filename = upload.filename or "gantt.xlsx"
    file_bytes = upload.file.read()
    
    new_project_name = request.forms.get("new_project_name", "").strip()
    mode = request.forms.get("mode", "append")

    try:
        parsed = parse_gantt_file(file_bytes, filename)
    except Exception as err:
        return json_response({"error": f"Failed to parse Gantt file: {str(err)}"}, status=400)

    tasks_data = parsed["tasks"]
    if not tasks_data:
        return json_response({"error": "No valid task rows found in uploaded file"}, status=400)

    now_str = get_now_iso()

    with get_db() as conn:
        cursor = conn.cursor()
        
        target_p_id = project_id
        if new_project_name:
            cursor.execute("""
                INSERT INTO projects (name, description, color, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
            """, (new_project_name, f"Imported from {filename}", "#3B82F6", now_str, now_str))
            target_p_id = cursor.lastrowid
        else:
            project = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
            if not project:
                return json_response({"error": "Project not found"}, status=404)
            if mode == "replace":
                conn.execute("DELETE FROM tasks WHERE project_id = ?", (project_id,))

        # Match or create members
        existing_members = conn.execute("SELECT id, name FROM members WHERE project_id = ?", (target_p_id,)).fetchall()
        member_map = {m["name"].lower(): m["id"] for m in existing_members}
        new_members_count = 0

        for idx, m_name in enumerate(parsed["members_found"]):
            if m_name.lower() not in member_map:
                color = AVATAR_COLORS[idx % len(AVATAR_COLORS)]
                cursor.execute("""
                    INSERT INTO members (project_id, name, email, role, avatar_color)
                    VALUES (?, ?, ?, ?, ?)
                """, (target_p_id, m_name, f"{m_name.lower().replace(' ', '.')}@company.internal", "Contributor", color))
                new_m_id = cursor.lastrowid
                member_map[m_name.lower()] = new_m_id
                new_members_count += 1

        # Match or create sprints / phases
        existing_sprints = conn.execute("SELECT id, name FROM sprints WHERE project_id = ?", (target_p_id,)).fetchall()
        sprint_map = {s["name"].lower(): s["id"] for s in existing_sprints}
        new_sprints_count = 0

        for s_name in parsed["sprints_found"]:
            if s_name.lower() not in sprint_map:
                s_tasks = [t for t in tasks_data if t.get("sprint_name") == s_name]
                starts = [t["start_date"] for t in s_tasks if t.get("start_date")]
                ends = [t["due_date"] for t in s_tasks if t.get("due_date")]
                min_s = min(starts) if starts else now_str[:10]
                max_e = max(ends) if ends else (datetime.now() + timedelta(days=14)).strftime("%Y-%m-%d")

                cursor.execute("""
                    INSERT INTO sprints (project_id, name, goal, start_date, end_date, status)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (target_p_id, s_name, f"Phase goals for {s_name}", min_s, max_e, "active" if new_sprints_count == 0 else "planning"))
                new_s_id = cursor.lastrowid
                sprint_map[s_name.lower()] = new_s_id
                new_sprints_count += 1

        # Insert tasks
        max_order = conn.execute(
            "SELECT COALESCE(MAX(order_index), -1) as m FROM tasks WHERE project_id = ?",
            (target_p_id,)
        ).fetchone()["m"]

        task_rows = []
        for idx, t in enumerate(tasks_data):
            assignee_id = member_map.get(t["assignee_name"].lower()) if t.get("assignee_name") else None
            sprint_id = sprint_map.get(t["sprint_name"].lower()) if t.get("sprint_name") else None
            tags_json = json.dumps(t.get("tags") or [])
            task_rows.append((
                target_p_id, sprint_id, t["title"], t.get("description", ""),
                t.get("status", "todo"), t.get("priority", "medium"),
                max_order + idx + 1, t.get("start_date"), t.get("due_date"),
                float(t.get("estimated_hours") or 0.0), 0.0,
                assignee_id, tags_json, now_str, now_str
            ))

        cursor.executemany("""
            INSERT INTO tasks (
                project_id, sprint_id, title, description, status, priority,
                order_index, start_date, due_date, estimated_hours, actual_hours,
                assignee_id, tags, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, task_rows)

        normalize_project_task_order(conn, target_p_id)

        record_activity(
            conn, target_p_id, "User", "Gantt Upload",
            f"Imported {len(tasks_data)} tasks with {len(parsed['members_found'])} assigned members from '{filename}'"
        )

        bootstrap = get_bootstrap_payload(conn, active_project_id=target_p_id)

        return json_response({
            "success": True,
            "tasks_imported": len(tasks_data),
            "members_added": new_members_count,
            "sprints_added": new_sprints_count,
            "project_id": target_p_id,
            "projects": bootstrap["projects"],
            "current_project": bootstrap["current_project"],
            "tasks": bootstrap["tasks"],
            "message": f"Successfully imported {len(tasks_data)} tasks with assigned members!"
        })

@app.post("/api/seed/reset")
def reset_database():
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot reset database. Only PM and Admin have full access control."}, status=403)

    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("DROP TABLE IF EXISTS activity_logs")
        cursor.execute("DROP TABLE IF EXISTS timelogs")
        cursor.execute("DROP TABLE IF EXISTS subtasks")
        cursor.execute("DROP TABLE IF EXISTS tasks")
        cursor.execute("DROP TABLE IF EXISTS milestones")
        cursor.execute("DROP TABLE IF EXISTS sprints")
        cursor.execute("DROP TABLE IF EXISTS members")
        cursor.execute("DROP TABLE IF EXISTS projects")
        cursor.execute("DROP TABLE IF EXISTS notification_dispatches")
        cursor.execute("DROP TABLE IF EXISTS email_logs")
        cursor.execute("DROP TABLE IF EXISTS email_settings")
    init_db()
    seed_database()
    return json_response({"success": True, "message": "Database reset and demo data loaded"})

# ==================== NOTIFICATIONS & OUTLOOK INTEGRATION ====================

@app.get("/api/notifications/settings")
def get_notification_settings():
    with get_db() as conn:
        settings = get_settings(conn)
        masked = dict(settings)
        if masked.get("smtp_pass"):
            masked["has_password"] = True
            masked["smtp_pass"] = "••••••••"
        else:
            masked["has_password"] = False
        return json_response(masked)

@app.put("/api/notifications/settings")
def update_notification_settings():
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot modify notification settings. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    with get_db() as conn:
        current = get_settings(conn)
        
        provider = data.get("smtp_provider", current.get("smtp_provider", "outlook"))
        host = data.get("smtp_host", current.get("smtp_host", "smtp.office365.com"))
        port = int(data.get("smtp_port", current.get("smtp_port", 587)))
        user = data.get("smtp_user", current.get("smtp_user", ""))
        
        new_pass = data.get("smtp_pass")
        if new_pass is None or new_pass == "••••••••" or new_pass == "":
            password = current.get("smtp_pass", "")
        else:
            password = new_pass
            
        sender_name = data.get("sender_name", current.get("sender_name", "ProjectPulse Notifications"))
        use_tls = int(data.get("use_tls", current.get("use_tls", 1)))
        is_enabled = int(data.get("is_enabled", current.get("is_enabled", 1)))
        simulation_mode = int(data.get("simulation_mode", current.get("simulation_mode", 1)))
        notify_due_soon = int(data.get("notify_due_soon", current.get("notify_due_soon", 1)))
        notify_due_today = int(data.get("notify_due_today", current.get("notify_due_today", 1)))
        notify_overdue = int(data.get("notify_overdue", current.get("notify_overdue", 1)))
        recurring_day = data.get("recurring_day", current.get("recurring_day", "monday")).lower()
        notify_assigned = int(data.get("notify_assigned", current.get("notify_assigned", 1)))
        notify_completed = int(data.get("notify_completed", current.get("notify_completed", 1)))
        now_str = get_now_iso()

        conn.execute("""
            UPDATE email_settings SET
                smtp_provider = ?, smtp_host = ?, smtp_port = ?, smtp_user = ?,
                smtp_pass = ?, sender_name = ?, use_tls = ?, is_enabled = ?,
                simulation_mode = ?, notify_due_soon = ?, notify_due_today = ?,
                notify_overdue = ?, recurring_day = ?, notify_assigned = ?,
                notify_completed = ?, updated_at = ?
            WHERE id = 1
        """, (
            provider, host, port, user, password, sender_name, use_tls,
            is_enabled, simulation_mode, notify_due_soon, notify_due_today,
            notify_overdue, recurring_day, notify_assigned, notify_completed, now_str
        ))

        updated = get_settings(conn)
        masked = dict(updated)
        if masked.get("smtp_pass"):
            masked["has_password"] = True
            masked["smtp_pass"] = "••••••••"
        else:
            masked["has_password"] = False
        return json_response(masked)

@app.post("/api/notifications/test_email")
def test_email_endpoint():
    data = request.json or {}
    email = data.get("email", "").strip()
    if not email or "@" not in email:
        return json_response({"error": "Valid email address is required"}, status=400)

    with get_db() as conn:
        result = send_test_email(conn, email)
        return json_response(result)

@app.post("/api/notifications/run_checks")
def run_due_date_checks_endpoint():
    data = request.json or {}
    ref_date = data.get("reference_date")
    with get_db() as conn:
        dispatched = run_all_due_date_checks(conn, reference_date_str=ref_date)
        return json_response({
            "success": True,
            "checks_run_at": get_now_iso(),
            "notifications_dispatched": len(dispatched),
            "details": dispatched
        })

@app.get("/api/notifications/logs")
def get_notification_logs():
    limit = int(request.query.get("limit", 50))
    with get_db() as conn:
        logs = conn.execute("""
            SELECT l.id, l.project_id, l.task_id, l.recipient_email, l.recipient_name,
                   l.subject, l.trigger_type, l.status, l.error_message, l.sent_at,
                   p.name as project_name, t.title as task_title
            FROM email_logs l
            LEFT JOIN projects p ON l.project_id = p.id
            LEFT JOIN tasks t ON l.task_id = t.id
            ORDER BY l.sent_at DESC, l.id DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return json_response(logs)

@app.get("/api/notifications/logs/<log_id:int>")
def get_notification_log_detail(log_id):
    with get_db() as conn:
        log = conn.execute("""
            SELECT l.*, p.name as project_name, t.title as task_title
            FROM email_logs l
            LEFT JOIN projects p ON l.project_id = p.id
            LEFT JOIN tasks t ON l.task_id = t.id
            WHERE l.id = ?
        """, (log_id,)).fetchone()
        if not log:
            return json_response({"error": "Log not found"}, status=404)
        return json_response(dict(log))

# ==================== RESOURCE MANAGEMENT & RESOURCE MAPPING ====================

def compute_resource_availability(total_alloc: float, status: str = "active") -> str:
    if status != "active":
        return "unavailable"
    if total_alloc <= 0:
        return "available"
    elif total_alloc < 100:
        return "partially_allocated"
    elif total_alloc == 100:
        return "fully_allocated"
    else:
        return "overallocated"

def get_resource_dict(conn, resource_id: int):
    r = conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
    if not r:
        return None
    
    r_dict = dict(r)
    try:
        r_dict["skills"] = json.loads(r_dict["skills"]) if r_dict.get("skills") else []
    except Exception:
        r_dict["skills"] = []

    # Total allocation across all active project mappings
    alloc_row = conn.execute("""
        SELECT COALESCE(SUM(allocation_pct), 0) as total_alloc
        FROM project_resources
        WHERE resource_id = ? AND status = 'active'
    """, (resource_id,)).fetchone()
    total_alloc = safe_float(alloc_row["total_alloc"] if alloc_row else 0.0)
    r_dict["total_allocation_pct"] = total_alloc
    r_dict["computed_availability_status"] = compute_resource_availability(total_alloc, r_dict.get("status", "active"))
    r_dict["computed_availability"] = r_dict["computed_availability_status"]
    r_dict["cost_per_hour"] = safe_float(r_dict.get("cost_rate", 0.0))
    r_dict["currency"] = r_dict.get("cost_unit", "USD")
    r_dict["availability_status"] = r_dict.get("availability", "available")
    r_dict["phone"] = r_dict.get("contact_phone", "")

    # Project mappings
    proj_mappings = conn.execute("""
        SELECT pr.*, pr.role as project_role, pr.allocation_pct as allocation_percentage,
               p.name as project_name, p.color as project_color
        FROM project_resources pr
        JOIN projects p ON pr.project_id = p.id
        WHERE pr.resource_id = ?
        ORDER BY pr.id DESC
    """, (resource_id,)).fetchall()
    r_dict["project_mappings"] = [dict(pm) for pm in proj_mappings]
    r_dict["project_mappings_count"] = len(r_dict["project_mappings"])
    r_dict["mapped_project_count"] = len(r_dict["project_mappings"])

    # Task assignments
    task_mappings = conn.execute("""
        SELECT tr.*, t.title as task_title, t.status as task_status, t.priority as task_priority,
               t.due_date as task_due_date, p.name as project_name, p.color as project_color
        FROM task_resources tr
        JOIN tasks t ON tr.task_id = t.id
        JOIN projects p ON tr.project_id = p.id
        WHERE tr.resource_id = ?
        ORDER BY tr.id DESC
    """, (resource_id,)).fetchall()
    r_dict["task_mappings"] = [dict(tm) for tm in task_mappings]
    r_dict["assigned_tasks_count"] = len(r_dict["task_mappings"])
    r_dict["assigned_task_count"] = len(r_dict["task_mappings"])
    r_dict["assigned_tasks"] = [
        {
            "id": tm["task_id"],
            "title": tm.get("task_title", ""),
            "project_name": tm.get("project_name", ""),
            "status": tm.get("task_status", ""),
            "priority": tm.get("task_priority", ""),
            "due_date": tm.get("task_due_date", "")
        }
        for tm in r_dict["task_mappings"]
    ]

    return r_dict

@app.get("/api/resources")
def get_resources():
    res_type = request.query.get("type")
    category = request.query.get("category")
    department = request.query.get("department")
    status = request.query.get("status")
    search = request.query.get("search")
    availability_filter = request.query.get("availability")

    with get_db() as conn:
        query = "SELECT * FROM resources WHERE 1=1"
        params = []

        if res_type:
            query += " AND type = ?"
            params.append(res_type)
        if category:
            query += " AND category = ?"
            params.append(category)
        if department:
            query += " AND department = ?"
            params.append(department)
        if status:
            query += " AND status = ?"
            params.append(status)
        if search:
            query += " AND (name LIKE ? OR resource_code LIKE ? OR role LIKE ? OR skills LIKE ? OR department LIKE ?)"
            s_param = f"%{search}%"
            params.extend([s_param, s_param, s_param, s_param, s_param])

        query += " ORDER BY name ASC"
        rows = conn.execute(query, params).fetchall()

        # Batch compute allocation & counts
        alloc_rows = conn.execute("""
            SELECT resource_id, COALESCE(SUM(allocation_pct), 0) as total_alloc, COUNT(DISTINCT project_id) as proj_cnt
            FROM project_resources
            WHERE status = 'active'
            GROUP BY resource_id
        """).fetchall()
        alloc_map = {row["resource_id"]: (safe_float(row["total_alloc"]), row["proj_cnt"]) for row in alloc_rows}

        task_cnt_rows = conn.execute("""
            SELECT resource_id, COUNT(DISTINCT task_id) as task_cnt
            FROM task_resources
            GROUP BY resource_id
        """).fetchall()
        task_cnt_map = {row["resource_id"]: row["task_cnt"] for row in task_cnt_rows}

        results = []
        for r in rows:
            r_dict = dict(r)
            try:
                r_dict["skills"] = json.loads(r_dict["skills"]) if r_dict.get("skills") else []
            except Exception:
                r_dict["skills"] = []

            total_alloc, proj_cnt = alloc_map.get(r["id"], (0.0, 0))
            r_dict["total_allocation_pct"] = total_alloc
            comp_avail = compute_resource_availability(total_alloc, r_dict.get("status", "active"))
            r_dict["computed_availability_status"] = comp_avail
            r_dict["computed_availability"] = comp_avail
            r_dict["cost_per_hour"] = safe_float(r_dict.get("cost_rate", 0.0))
            r_dict["currency"] = r_dict.get("cost_unit", "USD")
            r_dict["availability_status"] = r_dict.get("availability", "available")
            r_dict["phone"] = r_dict.get("contact_phone", "")
            r_dict["project_mappings_count"] = proj_cnt
            r_dict["mapped_project_count"] = proj_cnt
            r_dict["assigned_tasks_count"] = task_cnt_map.get(r["id"], 0)
            r_dict["assigned_task_count"] = task_cnt_map.get(r["id"], 0)

            if availability_filter and comp_avail != availability_filter:
                continue

            results.append(r_dict)

        return json_response(results)

@app.post("/api/resources")
def create_resource():
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot create resources. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    name = clean_text(data.get("name"))
    res_type = clean_text(data.get("type") or "Employee")
    
    if not name:
        return json_response({"error": "Resource name is required"}, status=400)

    category = clean_text(data.get("category") or "Internal")
    department = clean_text(data.get("department") or "Engineering")
    role = clean_text(data.get("role") or "")
    status = clean_text(data.get("status") or "active")
    availability = clean_text(data.get("availability_status") or data.get("availability") or "available")
    description = clean_text(data.get("description") or "")
    contact_email = clean_text(data.get("contact_email") or "")
    contact_phone = clean_text(data.get("contact_phone") or data.get("phone") or "")
    location = clean_text(data.get("location") or "")
    cost_rate = safe_float(data.get("cost_per_hour") if data.get("cost_per_hour") is not None else data.get("cost_rate"), 0.0)
    cost_unit = clean_text(data.get("currency") or data.get("cost_unit") or "USD")
    notes = clean_text(data.get("notes") or "")

    raw_skills = data.get("skills", [])
    if isinstance(raw_skills, list):
        skills_list = [str(s).strip() for s in raw_skills if str(s).strip()]
    elif isinstance(raw_skills, str):
        skills_list = [s.strip() for s in raw_skills.split(',') if s.strip()]
    else:
        skills_list = []
    skills_json = json.dumps(skills_list)

    now_str = get_now_iso()

    with get_db() as conn:
        cursor = conn.cursor()
        
        # Auto-generate resource code if not provided
        resource_code = clean_text(data.get("resource_code"))
        if not resource_code:
            prefix_map = {
                "Employee": "EMP",
                "Contractor": "CTR",
                "Equipment": "EQP",
                "Laboratory Equipment": "LAB",
                "Software": "SFT",
                "Vendor": "VND",
                "External Resource": "EXT",
                "Material": "MAT",
                "Facility": "FAC"
            }
            pfx = prefix_map.get(res_type, "RES")
            count_row = conn.execute("SELECT COUNT(*) as cnt FROM resources WHERE type = ?", (res_type,)).fetchone()
            next_num = (count_row["cnt"] if count_row else 0) + 101
            resource_code = f"{pfx}-{next_num:03d}"
            
            # Ensure unique
            dup = conn.execute("SELECT id FROM resources WHERE resource_code = ?", (resource_code,)).fetchone()
            if dup:
                import random
                resource_code = f"{pfx}-{random.randint(1000, 9999)}"

        try:
            cursor.execute("""
                INSERT INTO resources (
                    resource_code, name, type, category, department, role, skills,
                    description, availability, status, contact_email, contact_phone, location,
                    cost_rate, cost_unit, notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                resource_code, name, res_type, category, department, role, skills_json,
                description, availability, status, contact_email, contact_phone, location,
                cost_rate, cost_unit, notes, now_str, now_str
            ))
            r_id = cursor.lastrowid
            
            # Record activity on first project if available
            p_first = conn.execute("SELECT id FROM projects ORDER BY id ASC LIMIT 1").fetchone()
            if p_first:
                record_activity(conn, p_first["id"], "Manager", "Resource Created", f'Created resource "{name}" ({resource_code})')

            return json_response(get_resource_dict(conn, r_id), status=201)
        except sqlite3.IntegrityError as e:
            return json_response({"error": f"Resource code or name already exists: {e}"}, status=400)

@app.get("/api/resources/summary")
def get_resources_summary():
    with get_db() as conn:
        all_resources = conn.execute("SELECT * FROM resources").fetchall()
        total_count = len(all_resources)
        active_count = sum(1 for r in all_resources if r["status"] == "active")

        # Allocations
        alloc_rows = conn.execute("""
            SELECT resource_id, COALESCE(SUM(allocation_pct), 0) as total_alloc
            FROM project_resources
            WHERE status = 'active'
            GROUP BY resource_id
        """).fetchall()
        alloc_map = {row["resource_id"]: safe_float(row["total_alloc"]) for row in alloc_rows}

        by_type = {}
        by_dept = {}
        by_avail = {
            "available": 0,
            "partially_allocated": 0,
            "fully_allocated": 0,
            "overallocated": 0,
            "unavailable": 0
        }

        total_alloc_sum = 0.0
        for r in all_resources:
            t = r["type"] or "Other"
            by_type[t] = by_type.get(t, 0) + 1

            d = r["department"] or "General"
            by_dept[d] = by_dept.get(d, 0) + 1

            alloc = alloc_map.get(r["id"], 0.0)
            total_alloc_sum += alloc
            avail = compute_resource_availability(alloc, r.get("status", "active"))
            by_avail[avail] = by_avail.get(avail, 0) + 1

        avg_alloc = (total_alloc_sum / total_count) if total_count > 0 else 0.0

        proj_res_count = conn.execute("SELECT COUNT(*) as cnt FROM project_resources").fetchone()["cnt"]
        task_res_count = conn.execute("SELECT COUNT(*) as cnt FROM task_resources").fetchone()["cnt"]

        return json_response({
            "total_resources": total_count,
            "active_resources": active_count,
            "avg_allocation_pct": round(avg_alloc, 1),
            "average_allocation_pct": round(avg_alloc, 1),
            "total_project_mappings": proj_res_count,
            "total_assigned_tasks": task_res_count,
            "total_task_assignments": task_res_count,
            "by_type": by_type,
            "by_department": by_dept,
            "by_availability": by_avail
        })

@app.get("/api/resources/<resource_id:int>")
def get_resource_detail(resource_id):
    with get_db() as conn:
        r_dict = get_resource_dict(conn, resource_id)
        if not r_dict:
            return json_response({"error": "Resource not found"}, status=404)
        return json_response(r_dict)

@app.put("/api/resources/<resource_id:int>")
def update_resource(resource_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot edit resources. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        if not existing:
            return json_response({"error": "Resource not found"}, status=404)

        name = clean_text(data.get("name", existing["name"]))
        resource_code = clean_text(data.get("resource_code", existing["resource_code"]))
        res_type = clean_text(data.get("type", existing["type"]))
        category = clean_text(data.get("category", existing["category"]))
        department = clean_text(data.get("department", existing["department"]))
        role = clean_text(data.get("role", existing["role"]))
        status = clean_text(data.get("status", existing["status"]))
        availability = clean_text(data.get("availability_status", data.get("availability", existing["availability"])))
        description = clean_text(data.get("description", existing["description"]))
        contact_email = clean_text(data.get("contact_email", existing["contact_email"]))
        contact_phone = clean_text(data.get("contact_phone", data.get("phone", existing["contact_phone"])))
        location = clean_text(data.get("location", existing["location"]))
        cost_rate = safe_float(data.get("cost_per_hour") if data.get("cost_per_hour") is not None else data.get("cost_rate", existing["cost_rate"]))
        cost_unit = clean_text(data.get("currency", data.get("cost_unit", existing["cost_unit"])))
        notes = clean_text(data.get("notes", existing["notes"]))

        if "skills" in data:
            raw_skills = data["skills"]
            if isinstance(raw_skills, list):
                skills_list = [str(s).strip() for s in raw_skills if str(s).strip()]
            elif isinstance(raw_skills, str):
                skills_list = [s.strip() for s in raw_skills.split(',') if s.strip()]
            else:
                skills_list = []
            skills_json = json.dumps(skills_list)
        else:
            skills_json = existing["skills"] or "[]"

        now_str = get_now_iso()

        conn.execute("""
            UPDATE resources SET
                resource_code = ?, name = ?, type = ?, category = ?, department = ?,
                role = ?, skills = ?, description = ?, availability = ?, status = ?,
                contact_email = ?, contact_phone = ?, location = ?, cost_rate = ?,
                cost_unit = ?, notes = ?, updated_at = ?
            WHERE id = ?
        """, (
            resource_code, name, res_type, category, department,
            role, skills_json, description, availability, status,
            contact_email, contact_phone, location, cost_rate,
            cost_unit, notes, now_str, resource_id
        ))

        return json_response(get_resource_dict(conn, resource_id))

@app.delete("/api/resources/<resource_id:int>")
def delete_resource(resource_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot delete resources. Only PM and Admin have full access control."}, status=403)

    with get_db() as conn:
        conn.execute("DELETE FROM task_resources WHERE resource_id = ?", (resource_id,))
        conn.execute("DELETE FROM project_resources WHERE resource_id = ?", (resource_id,))
        conn.execute("DELETE FROM resources WHERE id = ?", (resource_id,))
        return json_response({"success": True})

# ==================== PROJECT RESOURCE MAPPING ====================

@app.get("/api/projects/<project_id:int>/resources")
def get_project_resources(project_id):
    user = get_current_user()
    denied = verify_project_access(project_id, user)
    if denied:
        return denied
    with get_db() as conn:
        mappings = conn.execute("""
            SELECT pr.id as mapping_id, r.id as id, pr.project_id, pr.resource_id, pr.role, pr.role as project_role,
                   pr.allocation_pct, pr.allocation_pct as allocation_percentage,
                   pr.start_date, pr.start_date as mapping_start_date,
                   pr.end_date, pr.end_date as mapping_end_date,
                   pr.responsibility, pr.status, pr.status as mapping_status,
                   pr.created_at as mapping_created_at,
                   r.resource_code, r.name, r.type, r.category, r.department,
                   r.role as primary_role, r.skills, r.availability as availability_status,
                   r.status as resource_status, r.contact_email, r.contact_phone, r.contact_phone as phone,
                   r.location, r.cost_rate as cost_per_hour, r.cost_unit as currency
            FROM project_resources pr
            JOIN resources r ON pr.resource_id = r.id
            WHERE pr.project_id = ?
            ORDER BY r.name ASC
        """, (project_id,)).fetchall()

        # Get global allocation for each resource across ALL active projects
        alloc_rows = conn.execute("""
            SELECT resource_id, COALESCE(SUM(allocation_pct), 0) as total_alloc
            FROM project_resources
            WHERE status = 'active'
            GROUP BY resource_id
        """).fetchall()
        alloc_map = {row["resource_id"]: safe_float(row["total_alloc"]) for row in alloc_rows}

        # Count assigned tasks in this project
        task_cnt_rows = conn.execute("""
            SELECT resource_id, COUNT(DISTINCT task_id) as task_cnt
            FROM task_resources
            WHERE project_id = ?
            GROUP BY resource_id
        """, (project_id,)).fetchall()
        task_cnt_map = {row["resource_id"]: row["task_cnt"] for row in task_cnt_rows}

        results = []
        for m in mappings:
            m_dict = dict(m)
            try:
                m_dict["skills"] = json.loads(m_dict["skills"]) if m_dict.get("skills") else []
            except Exception:
                m_dict["skills"] = []
            
            total_alloc = alloc_map.get(m["resource_id"], 0.0)
            m_dict["total_allocation_pct"] = total_alloc
            m_dict["global_allocation_pct"] = total_alloc
            m_dict["computed_availability_status"] = compute_resource_availability(total_alloc, m_dict.get("resource_status", "active"))
            m_dict["computed_availability"] = m_dict["computed_availability_status"]
            m_dict["project_tasks_count"] = task_cnt_map.get(m["resource_id"], 0)
            results.append(m_dict)

        return json_response(results)

@app.post("/api/projects/<project_id:int>/resources")
def map_project_resource(project_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot map project resources. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    resource_id = safe_int(data.get("resource_id"))
    if not resource_id:
        return json_response({"error": "Resource ID is required"}, status=400)

    project_role = clean_text(data.get("project_role") or data.get("role") or "")
    allocation_pct = safe_float(data.get("allocation_pct") if data.get("allocation_pct") is not None else data.get("allocation_percentage"), 100.0)
    start_date = data.get("start_date")
    start_date = str(start_date).strip() if start_date and str(start_date).strip() not in ("", "null", "undefined", "None") else None
    end_date = data.get("end_date")
    end_date = str(end_date).strip() if end_date and str(end_date).strip() not in ("", "null", "undefined", "None") else None
    responsibility = clean_text(data.get("responsibility") or "")
    status = clean_text(data.get("status") or "active")
    now_str = get_now_iso()

    with get_db() as conn:
        # Check resource exists
        r = conn.execute("SELECT * FROM resources WHERE id = ?", (resource_id,)).fetchone()
        if not r:
            return json_response({"error": "Resource not found"}, status=404)

        if not project_role:
            project_role = r["role"] or r["type"]

        cursor = conn.cursor()
        existing_map = conn.execute(
            "SELECT id FROM project_resources WHERE project_id = ? AND resource_id = ?",
            (project_id, resource_id)
        ).fetchone()

        if existing_map:
            cursor.execute("""
                UPDATE project_resources SET
                    role = ?, allocation_pct = ?, start_date = ?,
                    end_date = ?, responsibility = ?, status = ?, updated_at = ?
                WHERE id = ?
            """, (project_role, allocation_pct, start_date, end_date, responsibility, status, now_str, existing_map["id"]))
            mapping_id = existing_map["id"]
        else:
            cursor.execute("""
                INSERT INTO project_resources (
                    project_id, resource_id, role, allocation_pct,
                    start_date, end_date, responsibility, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (project_id, resource_id, project_role, allocation_pct, start_date, end_date, responsibility, status, now_str, now_str))
            mapping_id = cursor.lastrowid

        record_activity(conn, project_id, "Manager", "Resource Mapped", f'Mapped resource "{r["name"]}" as {project_role} ({allocation_pct}%)')

        mapping = conn.execute("""
            SELECT pr.id, pr.id as mapping_id, pr.project_id, pr.resource_id, pr.role, pr.role as project_role,
                   pr.allocation_pct, pr.allocation_pct as allocation_percentage,
                   pr.start_date, pr.start_date as mapping_start_date,
                   pr.end_date, pr.end_date as mapping_end_date,
                   pr.responsibility, pr.status, pr.status as mapping_status,
                   r.resource_code, r.name, r.type, r.department
            FROM project_resources pr
            JOIN resources r ON pr.resource_id = r.id
            WHERE pr.id = ?
        """, (mapping_id,)).fetchone()

        return json_response(dict(mapping), status=201)

@app.put("/api/projects/<project_id:int>/resources/<mapping_id:int>")
def update_project_resource_mapping(project_id, mapping_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot edit project resource mappings. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    data = request.json or {}
    with get_db() as conn:
        existing = conn.execute("SELECT * FROM project_resources WHERE id = ? AND project_id = ?", (mapping_id, project_id)).fetchone()
        if not existing:
            return json_response({"error": "Project resource mapping not found"}, status=404)

        project_role = clean_text(data.get("project_role", data.get("role", existing["role"])))
        allocation_pct = safe_float(data.get("allocation_pct", data.get("allocation_percentage", existing["allocation_pct"])))
        start_date = data.get("start_date", existing["start_date"])
        start_date = str(start_date).strip() if start_date and str(start_date).strip() not in ("", "null", "undefined", "None") else None
        end_date = data.get("end_date", existing["end_date"])
        end_date = str(end_date).strip() if end_date and str(end_date).strip() not in ("", "null", "undefined", "None") else None
        responsibility = clean_text(data.get("responsibility", existing["responsibility"]))
        status = clean_text(data.get("status", existing["status"]))
        now_str = get_now_iso()

        conn.execute("""
            UPDATE project_resources SET
                role = ?, allocation_pct = ?, start_date = ?,
                end_date = ?, responsibility = ?, status = ?, updated_at = ?
            WHERE id = ?
        """, (project_role, allocation_pct, start_date, end_date, responsibility, status, now_str, mapping_id))

        mapping = conn.execute("""
            SELECT pr.id, pr.id as mapping_id, pr.project_id, pr.resource_id, pr.role, pr.role as project_role,
                   pr.allocation_pct, pr.allocation_pct as allocation_percentage,
                   pr.start_date, pr.start_date as mapping_start_date,
                   pr.end_date, pr.end_date as mapping_end_date,
                   pr.responsibility, pr.status, pr.status as mapping_status,
                   r.resource_code, r.name, r.type, r.department
            FROM project_resources pr
            JOIN resources r ON pr.resource_id = r.id
            WHERE pr.id = ?
        """, (mapping_id,)).fetchone()

        return json_response(dict(mapping))

@app.delete("/api/projects/<project_id:int>/resources/<resource_or_mapping_id:int>")
def unmap_project_resource(project_id, resource_or_mapping_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot unmap project resources. Only PM and Admin have full access control."}, status=403)
    denied = verify_project_access(project_id, user)
    if denied:
        return denied

    with get_db() as conn:
        mapping = conn.execute(
            "SELECT * FROM project_resources WHERE (id = ? OR resource_id = ?) AND project_id = ?",
            (resource_or_mapping_id, resource_or_mapping_id, project_id)
        ).fetchone()
        if not mapping:
            return json_response({"error": "Project resource mapping not found"}, status=404)

        r = conn.execute("SELECT name FROM resources WHERE id = ?", (mapping["resource_id"],)).fetchone()
        r_name = r["name"] if r else "Resource"

        # Remove task resource assignments for this resource within this project
        conn.execute("DELETE FROM task_resources WHERE resource_id = ? AND project_id = ?", (mapping["resource_id"], project_id))
        conn.execute("DELETE FROM project_resources WHERE id = ?", (mapping["id"],))

        record_activity(conn, project_id, "Manager", "Resource Unmapped", f'Removed resource "{r_name}" from project')
        return json_response({"success": True})

# ==================== TASK RESOURCE MAPPING ====================

@app.get("/api/tasks/<task_id:int>/resources")
def get_task_resources(task_id):
    user = get_current_user()
    with get_db() as conn:
        task = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task["project_id"], user, conn)
        if denied:
            return denied

        trs = conn.execute("""
            SELECT tr.*, r.id as resource_id, r.id, r.resource_code, r.name as resource_name, r.name,
                   r.type as resource_type, r.type, r.category as resource_category, r.department as resource_department
            FROM task_resources tr
            JOIN resources r ON tr.resource_id = r.id
            WHERE tr.task_id = ?
            ORDER BY r.name ASC
        """, (task_id,)).fetchall()
        return json_response([dict(t) for t in trs])

@app.post("/api/tasks/<task_id:int>/resources")
def map_task_resource(task_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot map activity resources. Only PM and Admin have full access control."}, status=403)

    data = request.json or {}
    resource_id = safe_int(data.get("resource_id"))
    if not resource_id:
        return json_response({"error": "Resource ID is required"}, status=400)

    with get_db() as conn:
        task = conn.execute("SELECT project_id, title FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task["project_id"], user, conn)
        if denied:
            return denied

        role = clean_text(data.get("role") or "")
        responsibility = clean_text(data.get("responsibility") or "")
        now_str = get_now_iso()

        conn.execute("""
            INSERT OR REPLACE INTO task_resources (task_id, resource_id, project_id, role, responsibility, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (task_id, resource_id, task["project_id"], role, responsibility, now_str))

        record_activity(conn, task["project_id"], "User", "Resource Assigned", f'Assigned resource to task "{task["title"]}"', task_id=task_id)
        return json_response({"success": True})

@app.delete("/api/tasks/<task_id:int>/resources/<resource_id:int>")
def unmap_task_resource(task_id, resource_id):
    user = get_current_user()
    if user and not is_full_access(user):
        return json_response({"error": f"Permission Denied: User role '{user.get('role')}' cannot unmap activity resources. Only PM and Admin have full access control."}, status=403)

    with get_db() as conn:
        task = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if task:
            denied = verify_project_access(task["project_id"], user, conn)
            if denied:
                return denied
        conn.execute("DELETE FROM task_resources WHERE task_id = ? AND resource_id = ?", (task_id, resource_id))
        return json_response({"success": True})

# ==================== TASK & RISK ATTACHMENTS ====================

ALLOWED_ATTACHMENT_EXTENSIONS = {
    "pdf", "doc", "docx", "xls", "xlsx", "csv", "ppt", "pptx", "txt", "png", "jpg", "jpeg", "zip"
}
MAX_ATTACHMENT_SIZE = 15 * 1024 * 1024  # 15 MB

def secure_filename(filename):
    if not filename:
        return "file"
    name = Path(filename).name
    cleaned = re.sub(r'[^a-zA-Z0-9_.-]', '_', name)
    cleaned = cleaned.strip('._')
    return cleaned or "file"

@app.get("/api/tasks/<task_id:int>/attachments")
def get_task_attachments(task_id):
    user = get_current_user()
    risk_id_param = request.query.get("risk_id")
    with get_db() as conn:
        task = conn.execute("SELECT id, project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task["project_id"], user, conn)
        if denied:
            return denied

        if risk_id_param is not None and risk_id_param != "":
            if risk_id_param.lower() in ("null", "none"):
                rows = conn.execute("""
                    SELECT * FROM attachments
                    WHERE task_id = ? AND risk_id IS NULL
                    ORDER BY id DESC
                """, (task_id,)).fetchall()
            else:
                risk_id = safe_int(risk_id_param)
                rows = conn.execute("""
                    SELECT * FROM attachments
                    WHERE task_id = ? AND risk_id = ?
                    ORDER BY id DESC
                """, (task_id, risk_id)).fetchall()
        else:
            rows = conn.execute("""
                SELECT * FROM attachments
                WHERE task_id = ?
                ORDER BY id DESC
            """, (task_id,)).fetchall()

        return json_response([dict(r) for r in rows])

@app.post("/api/tasks/<task_id:int>/attachments")
def upload_task_attachment(task_id):
    user = get_current_user()

    upload = request.files.get("file") or request.files.get("attachment")
    if not upload:
        return json_response({"error": "No file uploaded"}, status=400)

    orig_filename = upload.filename or "file"
    ext = orig_filename.rsplit(".", 1)[-1].lower() if "." in orig_filename else ""
    if ext not in ALLOWED_ATTACHMENT_EXTENSIONS:
        return json_response({
            "error": f"File type '.{ext}' is not allowed. Allowed types: {', '.join(sorted(ALLOWED_ATTACHMENT_EXTENSIONS))}"
        }, status=400)

    try:
        content = upload.file.read()
    except Exception as e:
        return json_response({"error": f"Failed to read file: {e}"}, status=400)

    file_size = len(content)
    if file_size == 0:
        return json_response({"error": "Uploaded file is empty"}, status=400)
    if file_size > MAX_ATTACHMENT_SIZE:
        return json_response({"error": "File size exceeds maximum allowed size of 15 MB"}, status=400)

    risk_id_raw = request.forms.get("risk_id") or request.params.get("risk_id")
    risk_id = safe_int(risk_id_raw) if (risk_id_raw is not None and str(risk_id_raw).strip() != "") else None

    with get_db() as conn:
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not task:
            return json_response({"error": "Task not found"}, status=404)
        denied = verify_project_access(task["project_id"], user, conn)
        if denied:
            return denied

        risk = None
        if risk_id is not None:
            risk = conn.execute("SELECT * FROM project_risks WHERE id = ?", (risk_id,)).fetchone()
            if not risk:
                return json_response({"error": "Risk not found"}, status=404)
            if risk["task_id"] != task_id:
                return json_response({"error": "Risk does not belong to the specified task"}, status=400)

        # Role checks:
        # PM and Admin can attach to activity or risk.
        # Lead can also attach directly to activity or risk!
        # Assignee and other restricted roles can attach ONLY to a risk.
        if user and not is_full_access(user):
            user_role = (user.get("role") or "").strip().lower()
            if user_role == "viewer":
                return json_response({"error": "Permission Denied: Viewers cannot upload attachments."}, status=403)
            is_lead = user_role in ("lead", "team lead")
            if not is_lead and not risk_id:
                return json_response({
                    "error": f"Permission Denied: User role '{user.get('role')}' can only upload attachments to specific risks, not directly to the activity."
                }, status=403)

        folder = get_attachments_dir()
        safe_name = secure_filename(orig_filename)
        stored_name = f"{uuid.uuid4().hex}_{safe_name}"
        fpath = folder / stored_name
        with open(fpath, "wb") as f:
            f.write(content)

        user_name = (user.get("full_name") or user.get("username") or "User") if user else "User"
        now_str = get_now_iso()
        mime_type = upload.content_type or "application/octet-stream"

        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO attachments (project_id, task_id, risk_id, original_name, stored_name, size, mime, uploaded_by, uploaded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (task["project_id"], task_id, risk_id, orig_filename, stored_name, file_size, mime_type, user_name, now_str))
        att_id = cursor.lastrowid
        new_att = conn.execute("SELECT * FROM attachments WHERE id = ?", (att_id,)).fetchone()

        target_desc = f'risk "{risk["description"][:30]}"' if risk else f'task "{task["title"]}"'
        record_activity(conn, task["project_id"], user_name, "Document Uploaded", f'Uploaded attachment "{orig_filename}" to {target_desc}', task_id=task_id)
        record_audit_log(
            conn,
            "UPLOAD",
            "attachment",
            f'Uploaded attachment "{orig_filename}" to {target_desc}',
            user=user,
            entity_id=att_id,
            entity_name=orig_filename,
            project_id=task["project_id"],
            task_id=task_id,
            changes=[{"field": "Attachment", "old": None, "new": orig_filename}],
        )

        return json_response(dict(new_att), status=201)

@app.get("/api/attachments/<attachment_id:int>/download")
def download_attachment(attachment_id):
    user = get_current_user()
    with get_db() as conn:
        att = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        if not att:
            return json_response({"error": "Attachment not found"}, status=404)
        denied = verify_project_access(att["project_id"], user, conn)
        if denied:
            return denied

        folder = get_attachments_dir()
        fpath = folder / att["stored_name"]
        if not fpath.exists():
            return json_response({"error": "File not found on disk"}, status=404)

        res = static_file(att["stored_name"], root=str(folder), download=att["original_name"], mimetype=att["mime"] or "application/octet-stream")
        res.set_header("X-Content-Type-Options", "nosniff")
        return res

@app.delete("/api/attachments/<attachment_id:int>")
def delete_attachment(attachment_id):
    user = get_current_user()
    with get_db() as conn:
        att = conn.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
        if not att:
            return json_response({"error": "Attachment not found"}, status=404)
        denied = verify_project_access(att["project_id"], user, conn)
        if denied:
            return denied

        # Check permissions:
        # Full access (PM/Admin) can delete any attachment.
        # Lead can delete activity-level attachments they uploaded, or any attachment they uploaded.
        # Restricted roles (Assignee/Member) can only delete if:
        # 1. Attachment is tied to a risk (att['risk_id'] is not None)
        # 2. Attachment was uploaded by the user
        if user and not is_full_access(user):
            user_role = (user.get("role") or "").strip().lower()
            if user_role == "viewer":
                return json_response({"error": "Permission Denied: Viewers cannot delete attachments."}, status=403)
            is_lead = user_role in ("lead", "team lead")
            if not is_lead and not att["risk_id"]:
                return json_response({
                    "error": f"Permission Denied: User role '{user.get('role')}' cannot delete activity-level attachments."
                }, status=403)

            user_identifiers = {
                (user.get("full_name") or "").strip().lower(),
                (user.get("username") or "").strip().lower(),
            }
            user_identifiers.discard("")
            uploader = (att["uploaded_by"] or "").strip().lower()

            if not uploader or uploader not in user_identifiers:
                return json_response({
                    "error": "Permission Denied: You can only delete attachments that you uploaded."
                }, status=403)

        # Delete file on disk
        folder = get_attachments_dir()
        fpath = folder / att["stored_name"]
        try:
            if fpath.exists():
                fpath.unlink()
        except Exception as e:
            print(f"[Attachment] Error deleting file {fpath}: {e}")

        conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
        task = conn.execute("SELECT project_id, title FROM tasks WHERE id = ?", (att["task_id"],)).fetchone()
        if task:
            user_name = (user.get("full_name") or user.get("username") or "User") if user else "User"
            record_activity(conn, task["project_id"], user_name, "Document Deleted", f'Deleted attachment "{att["original_name"]}"', task_id=att["task_id"])
            record_audit_log(
                conn,
                "DELETE",
                "attachment",
                f'Deleted attachment "{att["original_name"]}" from task "{task["title"]}"',
                user=user,
                entity_id=attachment_id,
                entity_name=att["original_name"],
                project_id=task["project_id"],
                task_id=att["task_id"],
                changes=[{"field": "Attachment", "old": att["original_name"], "new": None}],
            )

        return json_response({"success": True})

# ==================== GLOBAL JSON ERROR HANDLERS ====================

@app.error(400)
def error_400(error):
    response.content_type = "application/json"
    msg = str(error.body) if (error.body and not str(error.body).startswith("<!DOCTYPE")) else "Bad Request"
    return json.dumps({"error": msg, "status": 400})

@app.error(404)
def error_404(error):
    response.content_type = "application/json"
    msg = str(error.body) if (error.body and not str(error.body).startswith("<!DOCTYPE")) else "Resource not found"
    return json.dumps({"error": msg, "status": 404})

@app.error(405)
def error_405(error):
    response.content_type = "application/json"
    return json.dumps({"error": "Method Not Allowed", "status": 405})

@app.error(500)
def error_500(error):
    response.content_type = "application/json"
    if getattr(error, 'exception', None):
        import traceback
        traceback.print_exception(error.exception)
    msg = str(error.exception) if getattr(error, 'exception', None) else (str(error.body) if (error.body and not str(error.body).startswith("<!DOCTYPE")) else "Internal Server Error")
    return json.dumps({"error": msg, "status": 500})

def init_app():
    try:
        init_db()
        seed_database()
        start_background_scheduler()
    except Exception as e:
        print(f"[ProjectPulse Warning] Background initialization non-fatal error: {e}")

# Auto-initialize on module load (WSGI / Gunicorn / Bottle)
_initialized = False
if not _initialized:
    init_app()
    _initialized = True

def main():
    port = int(os.environ.get("PORT", 8080))
    host = os.environ.get("HOST", "0.0.0.0")
    print(f"============================================================")
    print(f"  ProjectPulse Production Server (Multi-threaded)")
    print(f"  Listening on: http://{host}:{port}")
    print(f"  -> Local access: http://localhost:{port}")
    print(f"============================================================")
    try:
        from waitress import serve
        if port != 8000:
            import threading
            def run_port_8000():
                try:
                    serve(app, host=host, port=8000, threads=4)
                except Exception as ex:
                    print(f"Dual-port binding on 8000 skipped: {ex}")
            threading.Thread(target=run_port_8000, daemon=True).start()
            print(f"  -> Dual local access also active on: http://localhost:8000")
        serve(app, host=host, port=port, threads=8)
    except ImportError:
        run(app, host=host, port=port, reloader=False)

if __name__ == "__main__":
    main()

