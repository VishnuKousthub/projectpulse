import sqlite3
import os
import re
import hashlib
import secrets
import base64
from datetime import datetime, timezone, timedelta
from contextlib import contextmanager

import atexit
import json
import shutil
import signal
import threading
import time
from pathlib import Path

_ACTIVE_DB_PATH = None
_PERSISTENT_STORAGE_PATH = None
_last_synced_storage_sig = None
_last_stat_check_ts = 0.0
_sync_lock = threading.RLock()
_sync_timer = None
_dirty_writes = False
_req_perf = threading.local()

SYNC_DEBOUNCE_SECONDS = float(os.environ.get("PROJECT_PULSE_SYNC_DEBOUNCE_SEC", "15.0"))


def reset_request_perf():
    _req_perf.metrics = {"db_ms": 0.0, "gcs_sync_ms": 0.0, "hash_ms": 0.0, "email_ms": 0.0}


def add_perf_metric(key: str, ms: float):
    metrics = getattr(_req_perf, "metrics", None)
    if metrics is not None and key in metrics:
        metrics[key] = round(metrics[key] + float(ms), 2)


def get_request_perf() -> dict:
    metrics = getattr(_req_perf, "metrics", None)
    return dict(metrics) if metrics is not None else {}


def emit_structured_log(event: str, **fields):
    try:
        payload = {"event": event, "timestamp": datetime.now(timezone.utc).isoformat(), **fields}
        print(json.dumps(payload, default=str), flush=True)
    except Exception:
        pass

def get_attachments_dir():
    env_dir = os.environ.get("PROJECT_PULSE_ATTACHMENTS_DIR") or os.environ.get("PROJECT_PULSE_UPLOADS")
    if env_dir:
        folder = Path(env_dir)
    else:
        db_path = get_db_path()
        if db_path:
            folder = Path(db_path).resolve().parent / "attachments"
        else:
            folder = Path(__file__).resolve().parent.parent / "attachments"
    folder.mkdir(parents=True, exist_ok=True)
    return folder

def get_db_path():
    global _ACTIVE_DB_PATH, _PERSISTENT_STORAGE_PATH, _last_synced_storage_sig
    if _ACTIVE_DB_PATH:
        return _ACTIVE_DB_PATH

    raw_path = os.environ.get("PROJECT_PULSE_DB")
    if raw_path:
        try:
            d = os.path.dirname(os.path.abspath(raw_path))
            if d:
                os.makedirs(d, exist_ok=True)
            _PERSISTENT_STORAGE_PATH = os.path.abspath(raw_path)
        except Exception as e:
            print(f"[ProjectPulse DB Warning] Configured path '{raw_path}' not accessible: {e}")

    # For Linux/Docker/Cloud Run containers with network mounts (e.g. GCS FUSE /app/data),
    # run the active DB on high-speed local NVMe/RAM (/tmp) for sub-millisecond query execution,
    # and sync to persistent cloud storage in a non-blocking background thread.
    if _PERSISTENT_STORAGE_PATH:
        if os.path.exists("/tmp") and "/tmp" not in _PERSISTENT_STORAGE_PATH:
            _ACTIVE_DB_PATH = "/tmp/project_pulse.db"
            if os.path.exists(_PERSISTENT_STORAGE_PATH) and os.path.getsize(_PERSISTENT_STORAGE_PATH) > 0:
                if not os.path.exists(_ACTIVE_DB_PATH) or os.path.getsize(_ACTIVE_DB_PATH) == 0:
                    try:
                        shutil.copy2(_PERSISTENT_STORAGE_PATH, _ACTIVE_DB_PATH)
                        _last_synced_storage_sig = _get_file_sig(_PERSISTENT_STORAGE_PATH)
                        print(f"[ProjectPulse DB] Restored active local database from persistent storage ({_PERSISTENT_STORAGE_PATH})")
                    except Exception as ex:
                        print(f"[ProjectPulse DB Warning] Could not copy from storage: {ex}")
            return _ACTIVE_DB_PATH
        else:
            _ACTIVE_DB_PATH = _PERSISTENT_STORAGE_PATH
            return _ACTIVE_DB_PATH

    # Fallback 1: Project root directory
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    local_path = os.path.join(base_dir, "project_pulse.db")
    try:
        d = os.path.dirname(os.path.abspath(local_path))
        if d:
            os.makedirs(d, exist_ok=True)
        _ACTIVE_DB_PATH = local_path
        _PERSISTENT_STORAGE_PATH = local_path
        return _ACTIVE_DB_PATH
    except Exception:
        pass

    # Fallback 2: System /tmp directory
    tmp_dir = "/tmp" if os.path.exists("/tmp") else os.environ.get("TEMP", os.getcwd())
    _ACTIVE_DB_PATH = os.path.join(tmp_dir, "project_pulse.db")
    _PERSISTENT_STORAGE_PATH = _ACTIVE_DB_PATH
    return _ACTIVE_DB_PATH

DB_PATH = get_db_path()

def _get_file_sig(path):
    try:
        st = os.stat(path)
        return (getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)), st.st_size)
    except Exception:
        return None

def _sync_from_persistent_if_newer():
    global _PERSISTENT_STORAGE_PATH, _ACTIVE_DB_PATH, _last_synced_storage_sig, _last_stat_check_ts
    if not _PERSISTENT_STORAGE_PATH or not _ACTIVE_DB_PATH or _ACTIVE_DB_PATH == _PERSISTENT_STORAGE_PATH:
        return
    now_ts = time.monotonic()
    if _last_synced_storage_sig is not None and os.path.exists(_ACTIVE_DB_PATH) and (now_ts - _last_stat_check_ts) < 2.0:
        return
    with _sync_lock:
        _last_stat_check_ts = time.monotonic()
        sig = _get_file_sig(_PERSISTENT_STORAGE_PATH)
        if not sig or sig[1] <= 0:
            return
        if _last_synced_storage_sig is not None and sig == _last_synced_storage_sig and os.path.exists(_ACTIVE_DB_PATH):
            return
        stage_in = _ACTIVE_DB_PATH + ".in_stage"
        try:
            shutil.copyfile(_PERSISTENT_STORAGE_PATH, stage_in)
            src_conn = sqlite3.connect(stage_in, timeout=10.0)
            dst_conn = sqlite3.connect(_ACTIVE_DB_PATH, timeout=10.0)
            with dst_conn:
                src_conn.backup(dst_conn)
            dst_conn.close()
            src_conn.close()
            _last_synced_storage_sig = sig
        except Exception as e:
            print(f"[ProjectPulse DB Sync Error] Could not refresh from persistent storage: {e}")
        finally:
            try:
                if os.path.exists(stage_in):
                    os.remove(stage_in)
            except Exception:
                pass

def _perform_storage_sync():
    global _PERSISTENT_STORAGE_PATH, _ACTIVE_DB_PATH, _last_synced_storage_sig, _last_stat_check_ts
    if not _PERSISTENT_STORAGE_PATH or not _ACTIVE_DB_PATH or _ACTIVE_DB_PATH == _PERSISTENT_STORAGE_PATH:
        return
    if not os.path.exists(_ACTIVE_DB_PATH):
        return
    t0 = time.perf_counter()
    with _sync_lock:
        stage_out = _ACTIVE_DB_PATH + ".out_stage"
        pers_tmp = _PERSISTENT_STORAGE_PATH + ".tmp"
        try:
            src_conn = sqlite3.connect(_ACTIVE_DB_PATH, timeout=5.0)
            stage_conn = sqlite3.connect(stage_out, timeout=5.0)
            with stage_conn:
                src_conn.backup(stage_conn)
            stage_conn.close()
            src_conn.close()
            shutil.copyfile(stage_out, pers_tmp)
            os.replace(pers_tmp, _PERSISTENT_STORAGE_PATH)
            _last_synced_storage_sig = _get_file_sig(_PERSISTENT_STORAGE_PATH)
            _last_stat_check_ts = time.monotonic()
            dur_ms = round((time.perf_counter() - t0) * 1000, 2)
            add_perf_metric("gcs_sync_ms", dur_ms)
            emit_structured_log("gcs_sync", status="ok", duration_ms=dur_ms)
        except Exception as e:
            dur_ms = round((time.perf_counter() - t0) * 1000, 2)
            emit_structured_log("gcs_sync", status="error", duration_ms=dur_ms, error=str(e))
        finally:
            for p in (stage_out, pers_tmp):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass

def _debounced_sync_worker():
    global _sync_timer, _dirty_writes
    with _sync_lock:
        _sync_timer = None
        if not _dirty_writes:
            return
        _dirty_writes = False
    _perform_storage_sync()

def schedule_storage_sync():
    global _sync_timer, _dirty_writes, _PERSISTENT_STORAGE_PATH, _ACTIVE_DB_PATH
    if not _PERSISTENT_STORAGE_PATH or not _ACTIVE_DB_PATH or _ACTIVE_DB_PATH == _PERSISTENT_STORAGE_PATH:
        return
    with _sync_lock:
        _dirty_writes = True
        if _sync_timer is not None and _sync_timer.is_alive():
            return
        _sync_timer = threading.Timer(SYNC_DEBOUNCE_SECONDS, _debounced_sync_worker)
        _sync_timer.daemon = True
        _sync_timer.start()

def flush_storage_sync():
    global _sync_timer, _dirty_writes
    with _sync_lock:
        if _sync_timer is not None:
            _sync_timer.cancel()
            _sync_timer = None
        if not _dirty_writes:
            return
        _dirty_writes = False
    _perform_storage_sync()

atexit.register(flush_storage_sync)

def _handle_shutdown_signal(signum, frame):
    flush_storage_sync()
    raise SystemExit(0)

if threading.current_thread() is threading.main_thread():
    try:
        signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    except Exception:
        pass

def dict_factory(cursor, row):
    d = {}
    for idx, col in enumerate(cursor.description):
        d[col[0]] = row[idx]
    return d

@contextmanager
def get_db():
    t0 = time.perf_counter()
    target_path = get_db_path()
    _sync_from_persistent_if_newer()
    try:
        conn = sqlite3.connect(target_path, timeout=5.0)
    except Exception:
        tmp_dir = "/tmp" if os.path.exists("/tmp") else os.getcwd()
        fallback_path = os.path.join(tmp_dir, "project_pulse.db")
        conn = sqlite3.connect(fallback_path, timeout=5.0)
    conn.row_factory = dict_factory
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -64000")
        conn.execute("PRAGMA mmap_size = 268435456")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
    except Exception:
        pass
    did_write = False
    try:
        initial_changes = conn.total_changes
        yield conn
        conn.commit()
        did_write = (conn.total_changes > initial_changes)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        add_perf_metric("db_ms", (time.perf_counter() - t0) * 1000)
    if did_write:
        schedule_storage_sync()

def hash_password(password: str, salt: str = None) -> str:
    t0 = time.perf_counter()
    if not salt:
        salt = secrets.token_hex(16)
    pw_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex()
    add_perf_metric("hash_ms", (time.perf_counter() - t0) * 1000)
    return f"{salt}${pw_hash}"

def verify_password(password: str, stored_hash: str) -> bool:
    t0 = time.perf_counter()
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, hash_val = stored_hash.split("$", 1)
    computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100000).hex()
    ok = secrets.compare_digest(computed, hash_val)
    add_perf_metric("hash_ms", (time.perf_counter() - t0) * 1000)
    return ok

_ENCRYPTION_SECRET = os.environ.get("PROJECTPULSE_SECRET_KEY", "projectpulse_admin_secret_key_v1_secure_2026")

def encrypt_secret(plain_text: str) -> str:
    if not plain_text:
        return ""
    salt = secrets.token_bytes(16)
    key = hashlib.sha256(salt + _ENCRYPTION_SECRET.encode("utf-8")).digest()
    data = plain_text.encode("utf-8")
    keystream = bytearray()
    counter = 0
    while len(keystream) < len(data):
        keystream.extend(hashlib.sha256(key + counter.to_bytes(4, "big")).digest())
        counter += 1
    cipher = bytes(b ^ k for b, k in zip(data, keystream))
    return base64.b64encode(salt + cipher).decode("ascii")

def decrypt_secret(cipher_text: str) -> str:
    if not cipher_text:
        return ""
    try:
        raw = base64.b64decode(cipher_text.encode("ascii"))
        if len(raw) <= 16:
            return ""
        salt, cipher = raw[:16], raw[16:]
        key = hashlib.sha256(salt + _ENCRYPTION_SECRET.encode("utf-8")).digest()
        keystream = bytearray()
        counter = 0
        while len(keystream) < len(cipher):
            keystream.extend(hashlib.sha256(key + counter.to_bytes(4, "big")).digest())
            counter += 1
        data = bytes(b ^ k for b, k in zip(cipher, keystream))
        return data.decode("utf-8")
    except Exception:
        return ""

def seed_default_users(cursor):
    now_str = datetime.now(timezone.utc).isoformat()
    default_users = [
        ("admin", "admin@company.internal", "admin123", "System Administrator", "admin", "#3B82F6"),
        ("pm", "pm@company.internal", "pm123", "Project Manager", "pm", "#6366F1"),
        ("lead", "lead@company.internal", "lead123", "Project Lead", "lead", "#8B5CF6"),
        ("assignee", "assignee@company.internal", "assignee123", "Task Assignee", "assignee", "#10B981"),
        ("vishnu", "srivishnu@chemtatva.com", "chemtatva123", "Sri Vishnu", "pm", "#6366F1"),
        ("alex", "alex.morgan@company.internal", "alex123", "Alex Morgan", "assignee", "#10B981")
    ]
    for username, email, pwd, full_name, role, color in default_users:
        existing = cursor.execute("SELECT id, clear_secret FROM users WHERE LOWER(username) = ?", (username.lower(),)).fetchone()
        if not existing:
            cursor.execute("""
                INSERT INTO users (username, email, password_hash, clear_secret, must_reset_password, full_name, role, avatar_color, created_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)
            """, (username, email, hash_password(pwd), encrypt_secret(pwd), full_name, role, color, now_str))
        else:
            if not existing.get("clear_secret"):
                cursor.execute("""
                    UPDATE users SET clear_secret = ? WHERE LOWER(username) = ?
                """, (encrypt_secret(pwd), username.lower()))
            if username.lower() == "admin":
                # Ensure the admin account always has a known working password, clear_secret, and active status on startup
                cursor.execute("""
                    UPDATE users
                    SET password_hash = ?, clear_secret = ?, is_active = 1, role = 'admin'
                    WHERE LOWER(username) = 'admin'
                """, (hash_password("admin123"), encrypt_secret("admin123")))

def init_db():
    with get_db() as conn:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        except Exception:
            pass
        cursor = conn.cursor()
        
        # User accounts table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            full_name TEXT NOT NULL,
            role TEXT DEFAULT 'manager', -- 'admin', 'manager', 'member', 'viewer'
            avatar_color TEXT DEFAULT '#3B82F6',
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL,
            last_login TEXT
        )
        """)

        # User sessions table
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            description TEXT,
            color TEXT DEFAULT '#3B82F6',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            email TEXT,
            role TEXT DEFAULT 'Member',
            avatar_color TEXT DEFAULT '#6366F1',
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS sprints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            goal TEXT,
            start_date TEXT,
            end_date TEXT,
            status TEXT DEFAULT 'planning', -- 'planning', 'active', 'completed'
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS milestones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            due_date TEXT NOT NULL,
            status TEXT DEFAULT 'pending', -- 'pending', 'completed'
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            sprint_id INTEGER,
            title TEXT NOT NULL,
            description TEXT,
            status TEXT DEFAULT 'todo', -- 'backlog', 'todo', 'in_progress', 'in_review', 'done'
            priority TEXT DEFAULT 'medium', -- 'low', 'medium', 'high', 'urgent'
            order_index INTEGER DEFAULT 0,
            start_date TEXT,
            due_date TEXT,
            new_due_date TEXT,
            new_due_date_reason TEXT,
            estimated_hours REAL DEFAULT 0,
            actual_hours REAL DEFAULT 0,
            progress_pct INTEGER DEFAULT 0,
            assignee_id INTEGER,
            tags TEXT DEFAULT '[]', -- JSON string array of tags
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE,
            FOREIGN KEY (sprint_id) REFERENCES sprints (id) ON DELETE SET NULL,
            FOREIGN KEY (assignee_id) REFERENCES members (id) ON DELETE SET NULL
        )
        """)

        # Migration: ensure progress_pct, new_due_date, new_due_date_reason exist on existing tasks table
        try:
            cursor.execute("ALTER TABLE tasks ADD COLUMN progress_pct INTEGER DEFAULT 0")
        except Exception:
            pass

        for col, col_type in (
            ("new_due_date", "TEXT"),
            ("new_due_date_reason", "TEXT"),
        ):
            try:
                cursor.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_type}")
            except Exception:
                pass

        # Cleanup any "(member)" suffix that might have been stored in members, tasks, or users tables
        try:
            m_rows = cursor.execute("SELECT id, name FROM members WHERE name LIKE '%(member)%' OR name LIKE '%(Member)%'").fetchall()
            for m in m_rows:
                cleaned = re.sub(r'\s*\((member|Member)\)', '', m['name'], flags=re.I).strip()
                cursor.execute("UPDATE members SET name = ? WHERE id = ?", (cleaned, m['id']))
        except Exception:
            pass

        try:
            t_rows = cursor.execute("SELECT id, assignee_name FROM tasks WHERE assignee_name LIKE '%(member)%' OR assignee_name LIKE '%(Member)%'").fetchall()
            for tr in t_rows:
                cleaned = re.sub(r'\s*\((member|Member)\)', '', tr['assignee_name'], flags=re.I).strip()
                cursor.execute("UPDATE tasks SET assignee_name = ? WHERE id = ?", (cleaned, tr['id']))
        except Exception:
            pass

        try:
            u_rows = cursor.execute("SELECT id, full_name FROM users WHERE full_name LIKE '%(member)%' OR full_name LIKE '%(Member)%'").fetchall()
            for ur in u_rows:
                cleaned = re.sub(r'\s*\((member|Member)\)', '', ur['full_name'], flags=re.I).strip()
                cursor.execute("UPDATE users SET full_name = ? WHERE id = ?", (cleaned, ur['id']))
        except Exception:
            pass

        # ---- Project Charter (additive only; nothing is auto-filled) ----
        for col, col_type in (
            ("project_code", "TEXT"),
            ("cas_no", "TEXT"),
            ("project_manager", "TEXT"),
            ("project_owner", "TEXT"),
            ("task_owner", "TEXT"),
            ("po_number", "TEXT"),
            ("po_value", "TEXT"),
            ("project_scope", "TEXT"),
            ("received_date", "TEXT"),
            ("delivery_date", "TEXT"),
            ("tech_pack", "TEXT"),
            ("customer_name", "TEXT"),
            ("chemist_name", "TEXT"),
            ("total_deliverable_quantity", "TEXT"),
            ("actual_deliverable_quantity", "TEXT"),
            ("project_budget", "REAL DEFAULT 0"),
        ):
            try:
                cursor.execute(f"ALTER TABLE projects ADD COLUMN {col} {col_type}")
            except Exception:
                pass

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS chemists (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE COLLATE NOCASE,
            created_at TEXT
        )
        """)
        try:
            c_row = cursor.execute("SELECT COUNT(*) AS c FROM chemists").fetchone()
            if c_row and c_row["c"] == 0:
                now_iso = datetime.now(timezone.utc).isoformat()
                for ch_name in ("Dr. A. Sharma", "R. Patel", "V. Iyer", "S. Nair"):
                    cursor.execute("INSERT OR IGNORE INTO chemists (name, created_at) VALUES (?, ?)", (ch_name, now_iso))
        except Exception:
            pass

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS deliverables (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            quality TEXT,
            quantity TEXT,
            due_date TEXT,
            dispatch_date TEXT,
            status TEXT DEFAULT 'todo', -- 'backlog', 'todo', 'in_progress', 'in_review', 'done'
            created_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS project_risks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            task_id INTEGER,
            risk_code TEXT,
            description TEXT NOT NULL,
            impact TEXT DEFAULT 'medium', -- 'low', 'medium', 'high'
            mitigation TEXT,
            owner TEXT,
            status TEXT DEFAULT 'todo', -- 'backlog', 'todo', 'in_progress', 'in_review', 'done'
            created_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE
        )
        """)
        # Databases that already hold a `deliverables` / `project_risks` table from another
        # build are upgraded in place (columns added only when missing).
        for table, col, ddl in (
            ("deliverables", "quality", "TEXT"),
            ("deliverables", "quantity", "TEXT"),
            ("project_risks", "task_id", "INTEGER"),
            ("project_risks", "risk_code", "TEXT"),
            ("project_risks", "mitigation", "TEXT"),
            ("project_risks", "owner", "TEXT"),
        ):
            try:
                cursor.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            except Exception:
                pass

        # Idempotent migration for deliverables and risks statuses:
        # pending -> todo, completed -> done
        # open -> todo, closed -> done, mitigated -> done
        # Rows already in ('backlog', 'todo', 'in_progress', 'in_review', 'done') are untouched.
        try:
            cursor.execute("UPDATE deliverables SET status = 'todo' WHERE status = 'pending'")
            cursor.execute("UPDATE deliverables SET status = 'done' WHERE status = 'completed'")
            cursor.execute("UPDATE project_risks SET status = 'todo' WHERE status = 'open'")
            cursor.execute("UPDATE project_risks SET status = 'done' WHERE status IN ('closed', 'mitigated')")
        except Exception:
            pass

        # Additive migration: deliverables.dispatch_date TEXT (copy existing due_date into it once)
        try:
            cursor.execute("ALTER TABLE deliverables ADD COLUMN dispatch_date TEXT")
        except Exception:
            pass
        try:
            cursor.execute("UPDATE deliverables SET dispatch_date = due_date WHERE dispatch_date IS NULL AND due_date IS NOT NULL")
        except Exception:
            pass

        # Additive migration: users.is_active INTEGER DEFAULT 1 (add column only if missing; existing users stay active)
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN is_active INTEGER DEFAULT 1")
        except Exception:
            pass
        try:
            cursor.execute("UPDATE users SET is_active = 1 WHERE is_active IS NULL")
        except Exception:
            pass

        # Additive migration: users.must_reset_password INTEGER DEFAULT 0
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN must_reset_password INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            cursor.execute("UPDATE users SET must_reset_password = 0 WHERE must_reset_password IS NULL")
        except Exception:
            pass

        # Additive migration: users.clear_secret TEXT (encrypted secret retrievable by admin)
        try:
            cursor.execute("ALTER TABLE users ADD COLUMN clear_secret TEXT")
        except Exception:
            pass

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_deliverables_proj ON deliverables(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_risks_proj ON project_risks(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_risks_task ON project_risks(task_id)")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS subtasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            completed INTEGER DEFAULT 0,
            order_index INTEGER DEFAULT 0,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS timelogs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            member_id INTEGER NOT NULL,
            hours REAL NOT NULL,
            description TEXT,
            logged_date TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE,
            FOREIGN KEY (member_id) REFERENCES members (id) ON DELETE CASCADE
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS activity_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            task_id INTEGER,
            user_name TEXT NOT NULL,
            action TEXT NOT NULL,
            details TEXT,
            timestamp TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE SET NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            username TEXT NOT NULL DEFAULT 'System',
            full_name TEXT,
            user_role TEXT,
            action_type TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id INTEGER,
            entity_name TEXT,
            project_id INTEGER,
            project_name TEXT,
            task_id INTEGER,
            summary TEXT NOT NULL,
            changes_json TEXT DEFAULT '[]',
            timestamp TEXT NOT NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            task_id INTEGER NOT NULL,
            risk_id INTEGER,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            size INTEGER NOT NULL,
            mime TEXT,
            uploaded_by TEXT,
            uploaded_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE,
            FOREIGN KEY (risk_id) REFERENCES project_risks (id) ON DELETE CASCADE
        )
        """)
        for col, col_type in (
            ("project_id", "INTEGER NOT NULL DEFAULT 1"),
            ("task_id", "INTEGER NOT NULL DEFAULT 1"),
            ("risk_id", "INTEGER"),
            ("original_name", "TEXT NOT NULL DEFAULT ''"),
            ("stored_name", "TEXT NOT NULL DEFAULT ''"),
            ("size", "INTEGER NOT NULL DEFAULT 0"),
            ("mime", "TEXT"),
            ("uploaded_by", "TEXT"),
            ("uploaded_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            try:
                cursor.execute(f"ALTER TABLE attachments ADD COLUMN {col} {col_type}")
            except Exception:
                pass

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_attachments_proj ON attachments(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_attachments_task ON attachments(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_attachments_risk ON attachments(risk_id)")

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS email_settings (
            id INTEGER PRIMARY KEY,
            smtp_provider TEXT DEFAULT 'outlook',
            smtp_host TEXT DEFAULT 'smtp.office365.com',
            smtp_port INTEGER DEFAULT 587,
            smtp_user TEXT DEFAULT '',
            smtp_pass TEXT DEFAULT '',
            sender_name TEXT DEFAULT 'ProjectPulse Notifications',
            use_tls INTEGER DEFAULT 1,
            is_enabled INTEGER DEFAULT 1,
            simulation_mode INTEGER DEFAULT 1,
            notify_due_soon INTEGER DEFAULT 1,
            notify_due_today INTEGER DEFAULT 1,
            notify_overdue INTEGER DEFAULT 1,
            recurring_day TEXT DEFAULT 'monday',
            notify_assigned INTEGER DEFAULT 1,
            notify_completed INTEGER DEFAULT 1,
            updated_at TEXT NOT NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS email_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER,
            task_id INTEGER,
            recipient_email TEXT NOT NULL,
            recipient_name TEXT,
            subject TEXT NOT NULL,
            body_html TEXT NOT NULL,
            trigger_type TEXT NOT NULL,
            status TEXT NOT NULL,
            error_message TEXT,
            sent_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE SET NULL,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE SET NULL
        )
        """)

        cursor.execute("""
        CREATE TABLE IF NOT EXISTS notification_dispatches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            trigger_type TEXT NOT NULL,
            dispatch_date TEXT NOT NULL,
            recipient_email TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE
        )
        """)

        # Central Resource Management & Library
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            resource_code TEXT UNIQUE NOT NULL,
            name TEXT NOT NULL,
            type TEXT NOT NULL, -- 'Employee', 'Contractor', 'Equipment', 'Laboratory Equipment', 'Software', 'Vendor', 'External Resource', 'Material', 'Other'
            category TEXT DEFAULT 'General', -- 'R&D', 'QC/QA', 'Engineering', 'Operations', 'IT & Systems', 'Procurement', etc.
            department TEXT DEFAULT 'General',
            role TEXT DEFAULT 'Resource',
            skills TEXT DEFAULT '[]', -- JSON array of tags/skills
            description TEXT,
            availability TEXT DEFAULT 'available', -- 'available', 'partially_allocated', 'fully_allocated', 'unavailable'
            status TEXT DEFAULT 'active', -- 'active', 'inactive', 'archived'
            contact_email TEXT,
            contact_phone TEXT,
            location TEXT,
            cost_rate REAL DEFAULT 0.0,
            cost_unit TEXT DEFAULT 'hr', -- 'hr', 'day', 'month', 'fixed'
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        # Project Resource Mapping
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS project_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            resource_id INTEGER NOT NULL,
            role TEXT DEFAULT 'Member',
            allocation_pct REAL DEFAULT 100.0,
            start_date TEXT,
            end_date TEXT,
            responsibility TEXT,
            status TEXT DEFAULT 'active', -- 'active', 'planned', 'completed', 'released'
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE,
            FOREIGN KEY (resource_id) REFERENCES resources (id) ON DELETE CASCADE,
            UNIQUE(project_id, resource_id)
        )
        """)

        # Task/Activity Resource Mapping
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS task_resources (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            resource_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            role TEXT,
            responsibility TEXT,
            allocation_pct REAL DEFAULT 100.0,
            notes TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (task_id) REFERENCES tasks (id) ON DELETE CASCADE,
            FOREIGN KEY (resource_id) REFERENCES resources (id) ON DELETE CASCADE,
            FOREIGN KEY (project_id) REFERENCES projects (id) ON DELETE CASCADE,
            UNIQUE(task_id, resource_id)
        )
        """)

        # Ensure default settings row exists
        existing_settings = cursor.execute("SELECT id FROM email_settings WHERE id = 1").fetchone()
        if not existing_settings:
            cursor.execute("""
                INSERT INTO email_settings (
                    id, smtp_provider, smtp_host, smtp_port, smtp_user, smtp_pass,
                    sender_name, use_tls, is_enabled, simulation_mode,
                    notify_due_soon, notify_due_today, notify_overdue, recurring_day,
                    notify_assigned, notify_completed, updated_at
                )
                VALUES (
                    1, 'outlook', 'smtp.office365.com', 587, '', '',
                    'ProjectPulse Notifications', 1, 1, 1,
                    1, 1, 1, 'monday', 1, 1, datetime('now')
                )
            """)

        # Seed default users
        seed_default_users(cursor)

        # Indexes for fast querying
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_token ON sessions(token)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project_status ON tasks(project_id, status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project_due ON tasks(project_id, due_date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_sprint ON tasks(sprint_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_subtasks_task ON subtasks(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_subtasks_task_completed ON subtasks(task_id, completed)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_timelogs_task ON timelogs(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_timelogs_task_hours ON timelogs(task_id, hours)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_project ON activity_logs(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_logs(timestamp)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_username ON audit_logs(username)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_logs(entity_type, action_type)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_project ON audit_logs(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_email_logs_project ON email_logs(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_email_logs_task ON email_logs(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_email_logs_sent ON email_logs(sent_at)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_dispatches_lookup ON notification_dispatches(task_id, trigger_type, dispatch_date)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_resources_code ON resources(resource_code)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_resources_type ON resources(type)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_resources_status ON resources(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_resources_dept ON resources(department)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_proj_res_proj ON project_resources(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_proj_res_res ON project_resources(resource_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_res_task ON task_resources(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_res_res ON task_resources(resource_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_res_proj ON task_resources(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_project_order ON tasks(project_id, order_index)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_tasks_assignee_id ON tasks(assignee_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_members_project ON members(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sprints_project ON sprints(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_milestones_project ON milestones(project_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_sessions_token_expires ON sessions(token, expires_at)")

        # Normalize task sequence ordering across all existing projects to ensure clean 0, 1, ..., N-1 ordering
        normalize_all_projects_task_order(conn)
    
    # Immediately flush initial database structure to persistent storage if needed
    _perform_storage_sync()

def normalize_project_task_order(conn, project_id: int):
    """
    Guarantees that every task in the project has a strictly unique,
    gapless sequence index: 0, 1, 2, ..., N-1.
    Sorts by (order_index ASC, id ASC) to establish the canonical sequence,
    then updates order_index = 0, 1, 2, ...
    """
    tasks = conn.execute(
        "SELECT id, order_index FROM tasks WHERE project_id = ? ORDER BY order_index ASC, id ASC",
        (project_id,)
    ).fetchall()
    now_str = datetime.now().isoformat()
    for idx, t in enumerate(tasks):
        if t["order_index"] != idx:
            conn.execute(
                "UPDATE tasks SET order_index = ?, updated_at = ? WHERE id = ?",
                (idx, now_str, t["id"])
            )

def normalize_all_projects_task_order(conn):
    try:
        projects = conn.execute("SELECT id FROM projects").fetchall()
        for p in projects:
            normalize_project_task_order(conn, p["id"])
    except Exception as e:
        print(f"[Database] Notice: skipped task order normalization: {e}")

