"""
Comprehensive module-by-module test suite covering every backend module in app/:
  1. app.database
  2. app.models
  3. app.gantt_parser
  4. app.notifier
  5. app.users
  6. app.charter
  7. app.seed
  8. app.main (auth, tasks CRUD + deletion with relations, audit)
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

_OWN_DB = os.path.join(os.path.dirname(__file__), "test_all_modules.db")
_CREATED_OWN_DB = "PROJECT_PULSE_DB" not in os.environ
if _CREATED_OWN_DB:
    os.environ["PROJECT_PULSE_DB"] = _OWN_DB

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app.database as db
import app.gantt_parser as gantt_parser
import app.notifier as notifier
import app.charter as charter
from app.seed import seed_database
from app.main import app as bottle_app


def call(path, method="GET", body=None, token=None):
    raw = json.dumps(body).encode() if body is not None else b""
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(raw)),
        "CONTENT_TYPE": "application/json",
        "wsgi.input": io.BytesIO(raw),
    }
    if token:
        env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    holder = []
    out = b"".join(bottle_app(env, lambda s, h, e=None: holder.append(s)))
    return int(holder[0].split()[0]), json.loads(out.decode() or "null")


def login(user, pwd):
    t0 = time.perf_counter()
    code, data = call("/api/auth/login", "POST", {"username": user, "password": pwd})
    elapsed = time.perf_counter() - t0
    assert code == 200, f"Login failed for {user}: {code} {data}"
    return data.get("token"), data, elapsed


class TestAllModules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        db.init_db()
        seed_database()
        cls.admin_token, _, _ = login("admin", "admin123")
        cls.pm_token, _, _ = login("pm", "pm123")
        cls.lead_token, _, _ = login("lead", "lead123")
        cls.assignee_token, _, _ = login("assignee", "assignee123")
        _, projects = call("/api/projects", token=cls.pm_token)
        cls.pid = projects[0]["id"]

    @classmethod
    def tearDownClass(cls):
        if not _CREATED_OWN_DB:
            return
        p = os.environ.get("PROJECT_PULSE_DB", "")
        for suffix in ("", "-wal", "-shm"):
            if p.endswith("test_all_modules.db") and os.path.exists(p + suffix):
                try:
                    os.remove(p + suffix)
                except Exception:
                    pass

    # 1. app.database
    def test_01_database_crypto_and_sync(self):
        pw = "P@ssw0rd'\"!#"
        hashed = db.hash_password(pw)
        self.assertTrue(db.verify_password(pw, hashed))
        self.assertFalse(db.verify_password("wrong", hashed))

        enc = db.encrypt_secret(pw)
        self.assertEqual(db.decrypt_secret(enc), pw)

        # Verify persistent <-> active DB sync (staging via copyfile + atomic replace)
        orig_pers = db._PERSISTENT_STORAGE_PATH
        orig_act = db._ACTIVE_DB_PATH
        orig_sig = db._last_synced_storage_sig
        orig_ts = db._last_stat_check_ts
        try:
            with tempfile.TemporaryDirectory() as td:
                pers = os.path.join(td, "persistent.db")
                act = os.path.join(td, "active.db")
                db._PERSISTENT_STORAGE_PATH = pers
                db._ACTIVE_DB_PATH = act
                db._last_synced_storage_sig = None
                db._last_stat_check_ts = 0.0

                with db.get_db() as c:
                    c.execute("CREATE TABLE sync_test (v TEXT)")
                    c.execute("INSERT INTO sync_test VALUES (?)", ("inst_a",))
                # Debounced sync: not written immediately on request path, marked dirty
                self.assertTrue(db._dirty_writes)
                # Explicit flush (e.g. timer fire or SIGTERM) persists to storage
                db.flush_storage_sync()
                self.assertFalse(db._dirty_writes)
                self.assertTrue(os.path.exists(pers))

                # Simulate another instance writing to persistent DB
                c2 = sqlite3.connect(pers)
                c2.execute("INSERT INTO sync_test VALUES (?)", ("inst_b",))
                c2.commit()
                c2.close()

                # Force stat check window expiry and verify read pulls inst_b without overwriting
                db._last_stat_check_ts = 0.0
                with db.get_db() as c:
                    vals = [r["v"] for r in c.execute("SELECT v FROM sync_test").fetchall()]
                self.assertEqual(vals, ["inst_a", "inst_b"])
        finally:
            db._PERSISTENT_STORAGE_PATH = orig_pers
            db._ACTIVE_DB_PATH = orig_act
            db._last_synced_storage_sig = orig_sig
            db._last_stat_check_ts = orig_ts

    # 2. app.models (unused legacy Pydantic schemas; verify valid Python syntax)
    def test_02_models_syntax(self):
        import ast
        models_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "models.py")
        with open(models_path, "r", encoding="utf-8-sig") as f:
            ast.parse(f.read(), filename=models_path)

    # 3. app.gantt_parser
    def test_03_gantt_parser(self):
        self.assertEqual(gantt_parser.normalize_status("Completed"), "done")
        self.assertEqual(gantt_parser.normalize_status("WIP"), "in_progress")
        self.assertEqual(gantt_parser.parse_date_value("2026-12-15"), "2026-12-15")
        self.assertEqual(gantt_parser.normalize_estimated_hours("8h"), 8.0)

        sample_csv = gantt_parser.generate_sample_gantt_csv()
        parsed = gantt_parser.parse_gantt_file(sample_csv.encode("utf-8"), "sample.csv")
        self.assertIn("tasks", parsed)
        self.assertGreater(len(parsed["tasks"]), 0)

    # 4. app.notifier
    def test_04_notifier_simulation(self):
        with db.get_db() as conn:
            settings = notifier.get_settings(conn)
            self.assertIn("smtp_host", settings)
            html = notifier.render_html_email(
                "Test Headline",
                "Test Subject",
                ["Paragraph 1"],
                {"title": "Sample Task", "status": "todo", "tags": '["qc"]'},
                {"name": "Sample Project"},
            )
            self.assertIn("Sample Task", html)
            res = notifier.send_test_email(conn, "qa@example.com")
            self.assertTrue(res.get("success"))

    # 5. app.users
    def test_05_users_module(self):
        code, users = call("/api/users", token=self.admin_token)
        self.assertEqual(code, 200)
        self.assertTrue(any(u["username"] == "admin" and u.get("password_preview") == "admin123" for u in users))
        code_pm, _ = call("/api/users", token=self.pm_token)
        self.assertEqual(code_pm, 403)

    # 6. app.charter
    def test_06_charter_module(self):
        self.assertEqual(charter.clean_assignee("Gowri (member)"), "Gowri")
        self.assertEqual(charter.clean_assignee("2026-01-01"), "Unassigned")
        code, c = call(f"/api/projects/{self.pid}/charter", token=self.pm_token)
        self.assertEqual(code, 200)
        self.assertIn("project", c)
        self.assertIn("deliverables", c)
        self.assertIn("milestones", c)

    # 7. app.seed
    def test_07_seed_idempotent(self):
        _, before = call("/api/projects", token=self.admin_token)
        seed_database()
        _, after = call("/api/projects", token=self.admin_token)
        self.assertEqual(len(before), len(after))

    # 8. app.main (auth speed, task creation, deletion with child records, audit log)
    def test_08_main_login_and_task_create_update_delete(self):
        _, boot, elapsed = login("pm", "pm123")
        self.assertLess(elapsed, 2.0, f"Login took too long locally: {elapsed:.2f}s")
        self.assertIn("projects", boot)

        # Create a task
        code_c, created = call(f"/api/projects/{self.pid}/tasks", "POST", {
            "title": "Audit Delete Test Task",
            "status": "in_progress",
            "due_date": "2026-12-20",
            "subtasks": ["Subtask A", "Subtask B"],
        }, self.pm_token)
        self.assertIn(code_c, (200, 201))
        tid = created["id"]

        # Add a risk linked to this task
        code_r, _ = call(f"/api/projects/{self.pid}/risks", "POST", {
            "task_id": tid,
            "description": "Linked risk",
            "impact": "high",
        }, self.pm_token)
        self.assertEqual(code_r, 201)

        # Update the task
        code_u, updated = call(f"/api/tasks/{tid}", "PUT", {
            "status": "in_review",
            "progress_pct": 80,
        }, self.pm_token)
        self.assertEqual(code_u, 200)
        self.assertEqual(updated["status"], "in_review")

        # Delete the created task (must cleanly cascade/delete subtasks, risks, etc.)
        code_d, del_res = call(f"/api/tasks/{tid}", "DELETE", None, self.pm_token)
        self.assertEqual(code_d, 200)
        self.assertTrue(del_res.get("success"))

        # Deleting again returns 404 cleanly (not 500)
        code_d2, _ = call(f"/api/tasks/{tid}", "DELETE", None, self.pm_token)
        self.assertEqual(code_d2, 404)


if __name__ == "__main__":
    unittest.main()
