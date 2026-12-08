"""Tests for the Project Charter (deliverables, risks, header fields) and the Dashboard."""
import io
import json
import os
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
os.environ.setdefault("PROJECT_PULSE_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_charter.db"))

from app.database import init_db, get_db
from app.seed import seed_database
from app.main import app


def call(path, method="GET", body=None, token=None):
    data = json.dumps(body).encode() if body is not None else b""
    env = {
        "REQUEST_METHOD": method, "PATH_INFO": path, "SCRIPT_NAME": "", "SERVER_NAME": "localhost",
        "SERVER_PORT": "8000", "wsgi.version": (1, 0), "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(data), "CONTENT_LENGTH": str(len(data)), "CONTENT_TYPE": "application/json",
        "QUERY_STRING": "", "wsgi.errors": io.StringIO(), "wsgi.multithread": False,
        "wsgi.multiprocess": False, "wsgi.run_once": False,
    }
    if token:
        env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    holder = []
    out = b"".join(app(env, lambda s, h, e=None: holder.append(s)))
    return int(holder[0].split()[0]), json.loads(out.decode() or "null")


def login(user, pwd):
    code, data = call("/api/auth/login", "POST", {"identifier": user, "username": user, "password": pwd})
    assert code == 200, data
    return data.get("token") or data.get("access_token")


class TestCharter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        seed_database()
        _, projects = call("/api/projects")
        cls.pid = projects[0]["id"]
        cls.pm = login("pm", "pm123")
        cls.assignee = login("assignee", "assignee123")

    def test_01_header_fields_round_trip(self):
        with get_db() as conn:
            conn.execute("UPDATE projects SET project_manager = NULL, project_owner = NULL WHERE id = ?", (self.pid,))
        code, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_code": "CCS079", "cas_no": "123-45-6", "project_manager": "Rajagopal",
            "received_date": "2026-04-09", "delivery_date": "2026-12-15", "tech_pack": "TP-1"}, self.pm)
        self.assertEqual(code, 200)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        p = c["project"]
        self.assertEqual((p["project_code"], p["cas_no"], p["project_manager"]), ("CCS079", "123-45-6", "Rajagopal"))
        self.assertEqual((p["received_date"], p["delivery_date"], p["tech_pack"]), ("2026-04-09", "2026-12-15", "TP-1"))

    def test_02_update_without_charter_fields_keeps_them(self):
        call(f"/api/projects/{self.pid}", "PUT", {"description": "new scope"}, self.pm)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(c["project"]["project_code"], "CCS079")
        self.assertEqual(c["project"]["description"], "new scope")

    def test_03_deliverable_crud(self):
        code, d = call(f"/api/projects/{self.pid}/deliverables", "POST",
                       {"title": "AZADOL 1 kg", "quantity": "1 kg", "quality": "99%", "dispatch_date": "2026-12-10"}, self.pm)
        self.assertEqual(code, 201)
        self.assertEqual(d["dispatch_date"], "2026-12-10")
        self.assertEqual(d["quantity"], "1 kg")
        self.assertEqual(d["quality"], "99%")
        code, d2 = call(f"/api/deliverables/{d['id']}", "PUT", {"quantity": "2 kg", "dispatch_date": "2026-12-15"}, self.pm)
        self.assertEqual((code, d2["quantity"], d2["dispatch_date"]), (200, "2 kg", "2026-12-15"))
        code, _ = call(f"/api/projects/{self.pid}/deliverables", "POST", {"title": "  "}, self.pm)
        self.assertEqual(code, 400)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertTrue(any(x["id"] == d["id"] for x in c["deliverables"]))
        self.assertEqual(call(f"/api/deliverables/{d['id']}", "DELETE", None, self.pm)[0], 200)

    def test_04_risk_crud_and_auto_code(self):
        code, r1 = call(f"/api/projects/{self.pid}/risks", "POST", {"description": "Raw material delay", "impact": "high"}, self.pm)
        self.assertEqual(code, 201)
        self.assertEqual(r1["status"], "todo")
        _, r2 = call(f"/api/projects/{self.pid}/risks", "POST", {"description": "Low yield", "impact": "bogus"}, self.pm)
        self.assertNotEqual(r1["risk_code"], r2["risk_code"])
        self.assertEqual(r2["impact"], "medium")           # invalid impact falls back
        _, upd = call(f"/api/risks/{r1['id']}", "PUT", {"status": "done"}, self.pm)
        self.assertEqual(upd["status"], "done")
        _, upd2 = call(f"/api/risks/{r1['id']}", "PUT", {"status": "in_review"}, self.pm)
        self.assertEqual(upd2["status"], "in_review")
        self.assertEqual(call(f"/api/projects/{self.pid}/risks", "POST", {"description": ""}, self.pm)[0], 400)

    def test_05_restricted_roles_cannot_access_charter(self):
        self.assertEqual(call(f"/api/projects/{self.pid}/deliverables", "POST", {"title": "x"}, self.assignee)[0], 403)
        self.assertEqual(call(f"/api/projects/{self.pid}/risks", "POST", {"description": "x"}, self.assignee)[0], 403)
        self.assertEqual(call(f"/api/projects/{self.pid}/charter", "GET", None, self.assignee)[0], 403)
        self.assertEqual(call("/api/dashboard", "GET", None, self.assignee)[0], 403)
        # Unauthenticated calls return 401
        self.assertEqual(call(f"/api/projects/{self.pid}/charter", "GET", None)[0], 401)
        self.assertEqual(call("/api/dashboard", "GET", None)[0], 401)

    def test_06_task_type_comes_from_tags(self):
        _, tasks = call(f"/api/projects/{self.pid}/tasks")
        tid = tasks[0]["id"]
        call(f"/api/tasks/{tid}", "PUT", {"tags": ["pm", "Technical"]}, self.pm)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(next(t for t in c["milestones"] if t["id"] == tid)["type"], "technical")
        call(f"/api/tasks/{tid}", "PUT", {"tags": ["Both"]}, self.pm)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(next(t for t in c["milestones"] if t["id"] == tid)["type"], "both")
        call(f"/api/tasks/{tid}", "PUT", {"tags": ["Non-technical"]}, self.pm)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(next(t for t in c["milestones"] if t["id"] == tid)["type"], "nontechnical")

    def test_07_dashboard_shape_and_counts(self):
        _, tasks = call(f"/api/projects/{self.pid}/tasks")
        tid = tasks[0]["id"]
        call(f"/api/tasks/{tid}/risks", "POST", {"description": "Equipment down", "impact": "high"}, self.pm)
        code, d = call("/api/dashboard", token=self.pm)
        self.assertEqual(code, 200)
        for key in ("kpis", "projects", "overdue", "deliverables", "high_risks", "workload"):
            self.assertIn(key, d)
        row = next(p for p in d["projects"] if p["id"] == self.pid)
        self.assertEqual(row["project_code"], "CCS079")
        self.assertIsNotNone(row["days_left"])
        self.assertGreaterEqual(d["kpis"]["open_high_risks"], 1)
        self.assertEqual(d["kpis"]["projects"], len(d["projects"]))
        self.assertTrue(any(r.get("task_id") == tid for r in d.get("high_risks", [])))

    def test_08_migration_converts_old_statuses(self):
        with get_db() as conn:
            conn.execute("INSERT INTO deliverables (project_id, title, due_date, status, created_at) VALUES (?, 'Old Due Date', '2026-11-20', 'pending', '2026-01-01')", (self.pid,))
            conn.execute("INSERT INTO deliverables (project_id, title, status, created_at) VALUES (?, 'Old Completed', 'completed', '2026-01-01')", (self.pid,))
            conn.execute("INSERT INTO project_risks (project_id, description, status, created_at) VALUES (?, 'Old Open', 'open', '2026-01-01')", (self.pid,))
            conn.execute("INSERT INTO project_risks (project_id, description, status, created_at) VALUES (?, 'Old Closed', 'closed', '2026-01-01')", (self.pid,))
        init_db()
        with get_db() as conn:
            d_p = conn.execute("SELECT status, dispatch_date FROM deliverables WHERE title = 'Old Due Date'").fetchone()
            d_c = conn.execute("SELECT status FROM deliverables WHERE title = 'Old Completed'").fetchone()["status"]
            r_o = conn.execute("SELECT status FROM project_risks WHERE description = 'Old Open'").fetchone()["status"]
            r_c = conn.execute("SELECT status FROM project_risks WHERE description = 'Old Closed'").fetchone()["status"]
        self.assertEqual(d_p["status"], "todo")
        self.assertEqual(d_p["dispatch_date"], "2026-11-20")
        self.assertEqual(d_c, "done")
        self.assertEqual(r_o, "todo")
        self.assertEqual(r_c, "done")

    def test_09_chemists_endpoints_and_permissions(self):
        # pm can list chemists
        code, chemists = call("/api/chemists", "GET", None, self.pm)
        self.assertEqual(code, 200)
        names = [c["name"] for c in chemists]
        self.assertIn("Dr. A. Sharma", names)
        self.assertIn("R. Patel", names)

        # assignee is forbidden
        code, _ = call("/api/chemists", "GET", None, self.assignee)
        self.assertEqual(code, 403)
        code, _ = call("/api/chemists", "POST", {"name": "Test Chemist"}, self.assignee)
        self.assertEqual(code, 403)

        # pm can create chemist
        code, created = call("/api/chemists", "POST", {"name": "Dr. Marie Curie"}, self.pm)
        self.assertEqual(code, 201)
        self.assertEqual(created["name"], "Dr. Marie Curie")

        # duplicate name rejected
        code, err = call("/api/chemists", "POST", {"name": "dr. marie curie"}, self.pm)
        self.assertEqual(code, 400)

        # empty name rejected
        code, err = call("/api/chemists", "POST", {"name": "   "}, self.pm)
        self.assertEqual(code, 400)

    def test_10_new_charter_fields_and_validation(self):
        # valid update with customer, chemist, qty, and budget
        code, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "customer_name": "Acme Pharma",
            "chemist_name": "Dr. Marie Curie",
            "total_deliverable_quantity": "50 kg",
            "project_budget": 1250000,
            "received_date": "2026-05-01",
            "delivery_date": "2026-10-01"
        }, self.pm)
        self.assertEqual(code, 200)

        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        p = c["project"]
        self.assertEqual(p["customer_name"], "Acme Pharma")
        self.assertEqual(p["chemist_name"], "Dr. Marie Curie")
        self.assertEqual(p["total_deliverable_quantity"], "50 kg")
        self.assertEqual(p["project_budget"], 1250000.0)

        # negative budget rejected
        code, _ = call(f"/api/projects/{self.pid}", "PUT", {"project_budget": -100}, self.pm)
        self.assertEqual(code, 400)

        # delivery date earlier than received date rejected
        code, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "received_date": "2026-06-01",
            "delivery_date": "2026-05-01"
        }, self.pm)
        self.assertEqual(code, 400)

    def test_11_upcoming_dispatches_on_dashboard(self):
        # add deliverable with future dispatch date and past dispatch date
        future_date = (date.today() + timedelta(days=5)).isoformat()
        past_date = (date.today() - timedelta(days=5)).isoformat()
        code, d_fut = call(f"/api/projects/{self.pid}/deliverables", "POST",
                           {"title": "Future Batch", "quantity": "10 kg", "dispatch_date": future_date}, self.pm)
        self.assertEqual(code, 201)
        code, d_past = call(f"/api/projects/{self.pid}/deliverables", "POST",
                            {"title": "Past Batch", "quantity": "5 kg", "dispatch_date": past_date}, self.pm)
        self.assertEqual(code, 201)

        code, dash = call("/api/dashboard", "GET", None, self.pm)
        self.assertEqual(code, 200)
        upcoming = dash.get("deliverables", [])
        # upcoming should contain the future deliverable but not the past one
        fut_ids = [x["id"] for x in upcoming]
        self.assertIn(d_fut["id"], fut_ids)
        self.assertNotIn(d_past["id"], fut_ids)
        # verify quantity and dispatch_date are returned
        fut_item = next(x for x in upcoming if x["id"] == d_fut["id"])
        self.assertEqual(fut_item["quantity"], "10 kg")
        self.assertEqual(fut_item["dispatch_date"], future_date)

    def test_12_task_risks(self):
        _, tasks = call(f"/api/projects/{self.pid}/tasks")
        tid = tasks[0]["id"]

        # PM creates task risk
        code, r1 = call(f"/api/tasks/{tid}/risks", "POST", {
            "description": "High temperature reaction", "impact": "high", "mitigation": "Cooling jacket",
            "owner": "Alice", "status": "todo"
        }, self.pm)
        self.assertEqual(code, 201)
        self.assertEqual(r1["task_id"], tid)
        self.assertEqual(r1["impact"], "high")

        # Assignee creates task risk
        code, r2 = call(f"/api/tasks/{tid}/risks", "POST", {
            "description": "Low reagent purity", "impact": "medium", "status": "in_progress"
        }, self.assignee)
        self.assertEqual(code, 201)
        self.assertEqual(r2["task_id"], tid)

        # GET /api/tasks/<id>/risks
        code, t_risks = call(f"/api/tasks/{tid}/risks", "GET", None, self.assignee)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(t_risks), 2)

        # GET /api/projects/<pid>/tasks includes risk_count and has_high_risk
        _, p_tasks = call(f"/api/projects/{self.pid}/tasks")
        task_row = next(t for t in p_tasks if t["id"] == tid)
        self.assertGreaterEqual(task_row["risk_count"], 2)
        self.assertTrue(task_row["has_high_risk"])

        # Assignee can update risk
        code, upd = call(f"/api/risks/{r1['id']}", "PUT", {"status": "done"}, self.assignee)
        self.assertEqual(code, 200)
        self.assertEqual(upd["status"], "done")

        # Assignee CANNOT delete risk (403)
        code, _ = call(f"/api/risks/{r1['id']}", "DELETE", None, self.assignee)
        self.assertEqual(code, 403)

        # PM CAN delete risk (200)
        code, _ = call(f"/api/risks/{r1['id']}", "DELETE", None, self.pm)
        self.assertEqual(code, 200)

        # Delete task cascades to its risks
        with get_db() as conn:
            conn.execute("INSERT INTO project_risks (project_id, task_id, description, created_at) VALUES (?, ?, 'Cascade Risk', '2026-01-01')", (self.pid, tid))
        call(f"/api/tasks/{tid}", "DELETE", None, self.pm)
        with get_db() as conn:
            remaining = conn.execute("SELECT COUNT(*) AS c FROM project_risks WHERE task_id = ?", (tid,)).fetchone()["c"]
        self.assertEqual(remaining, 0)

    def test_13_independent_deliverable_quantities(self):
        # 1. Validation rejects missing unit on individual deliverables
        code, err = call(f"/api/projects/{self.pid}/deliverables", "POST",
                         {"title": "No Unit Batch", "quantity": "100"}, self.pm)
        self.assertEqual(code, 400)
        self.assertIn("unit", err["error"].lower())

        # 2. Set independent total_deliverable_quantity and actual_deliverable_quantity on Charter
        code_put, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "total_deliverable_quantity": "250 kg",
            "actual_deliverable_quantity": "242.5 kg",
        }, self.pm)
        self.assertEqual(code_put, 200)

        # 3. Adding, updating, and deleting deliverables MUST NOT overwrite total_deliverable_quantity
        with get_db() as conn:
            conn.execute("DELETE FROM deliverables WHERE project_id = ?", (self.pid,))

        _, d1 = call(f"/api/projects/{self.pid}/deliverables", "POST", {"title": "Batch A", "quantity": "10g"}, self.pm)
        _, d2 = call(f"/api/projects/{self.pid}/deliverables", "POST", {"title": "Batch B", "quantity": "20g"}, self.pm)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(c["project"]["total_deliverable_quantity"], "250 kg")
        self.assertEqual(c["project"]["actual_deliverable_quantity"], "242.5 kg")

        call(f"/api/deliverables/{d1['id']}", "PUT", {"title": "Batch A", "quantity": "55kg"}, self.pm)
        call(f"/api/deliverables/{d2['id']}", "DELETE", None, self.pm)
        _, c_after = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(c_after["project"]["total_deliverable_quantity"], "250 kg")
        self.assertEqual(c_after["project"]["actual_deliverable_quantity"], "242.5 kg")

        # 4. Verify actual_deliverable_quantity is stripped for restricted roles
        with get_db() as conn:
            conn.execute("UPDATE projects SET project_owner = 'pm, assignee' WHERE id = ?", (self.pid,))
        code_asg, proj_asg = call(f"/api/projects/{self.pid}", "GET", None, self.assignee)
        self.assertEqual(code_asg, 200)
        self.assertNotIn("actual_deliverable_quantity", proj_asg)

    def test_14_project_owner_task_owner_po_value_and_scope(self):
        with get_db() as conn:
            conn.execute("UPDATE projects SET project_owner = NULL, project_manager = NULL WHERE id = ?", (self.pid,))
        # Update using project_owner, task_owner, po_value, and project_scope
        code, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_owner": "Dr. Sarah Connor, pm",
            "task_owner": "John Doe",
            "po_value": "5000000",
            "project_scope": "Full synthesis of AZADOL batch with strict purity >= 99.5% and 3 staged delivery milestones."
        }, self.pm)
        self.assertEqual(code, 200)

        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        p = c["project"]
        self.assertEqual(p["project_owner"], "Dr. Sarah Connor, pm")
        self.assertEqual(p["project_manager"], "Dr. Sarah Connor, pm")  # synced
        self.assertEqual(p["task_owner"], "John Doe")
        self.assertEqual(p["po_value"], "5000000")
        self.assertEqual(p["project_scope"], "Full synthesis of AZADOL batch with strict purity >= 99.5% and 3 staged delivery milestones.")
        self.assertEqual(p["description"], "Full synthesis of AZADOL batch with strict purity >= 99.5% and 3 staged delivery milestones.")  # synced

        # Verify sensitive fields stripped for restricted role
        with get_db() as conn:
            conn.execute("UPDATE projects SET project_owner = 'Dr. Sarah Connor, pm, assignee' WHERE id = ?", (self.pid,))
        code, proj_assignee = call(f"/api/projects/{self.pid}", "GET", None, self.assignee)
        self.assertEqual(code, 200)
        self.assertNotIn("project_owner", proj_assignee)
        self.assertNotIn("task_owner", proj_assignee)
        self.assertNotIn("po_value", proj_assignee)

    def test_15_project_manager_po_number_and_multiple_chemists(self):
        with get_db() as conn:
            conn.execute("UPDATE projects SET project_owner = NULL, project_manager = NULL WHERE id = ?", (self.pid,))
        # Update with distinct project_owner, project_manager, po_number, and 5 chemists
        chemists_5 = "Dr. A. Curie, Dr. R. Franklin, Dr. A. Zewail, Dr. F. Sanger, Dr. L. Pauling"
        code, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_owner": "pm, Owner Name",
            "project_manager": "Rajesh Kumar",
            "po_number": "PO-2026-9981",
            "chemist_name": chemists_5,
        }, self.pm)
        self.assertEqual(code, 200)

        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        p = c["project"]
        self.assertEqual(p["project_owner"], "pm, Owner Name")
        self.assertEqual(p["project_manager"], "Rajesh Kumar")
        self.assertEqual(p["po_number"], "PO-2026-9981")
        self.assertEqual(p["chemist_name"], chemists_5)
        self.assertEqual(len(p["chemist_names"]), 5)

        # Verify po_number is stripped for restricted assignee role
        with get_db() as conn:
            conn.execute("UPDATE projects SET project_owner = 'pm, assignee' WHERE id = ?", (self.pid,))
        code_asg, proj_asg = call(f"/api/projects/{self.pid}", "GET", None, self.assignee)
        self.assertEqual(code_asg, 200)
        self.assertNotIn("po_number", proj_asg)

        # Verify 6 chemists is rejected with 400 Bad Request
        chemists_6 = "Chemist 1, Chemist 2, Chemist 3, Chemist 4, Chemist 5, Chemist 6"
        code_6, err_6 = call(f"/api/projects/{self.pid}", "PUT", {
            "chemist_name": chemists_6,
        }, self.pm)
        self.assertEqual(code_6, 400)
        self.assertIn("maximum of 5", err_6.get("error", "").lower())

        # Verify list input with duplicate names deduplicates cleanly (<= 5 passes)
        code_dup, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "chemist_names": ["Dr. One", "dr. one", "Dr. Two", "Dr. Three", "Dr. Four", "Dr. Five"],
        }, self.pm)
        self.assertEqual(code_dup, 200)
        _, c_dup = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(c_dup["project"]["chemist_names"], ["Dr. One", "Dr. Two", "Dr. Three", "Dr. Four", "Dr. Five"])

    def test_16_project_manager_locked_only_for_nirupma(self):
        # 1. Other project_manager values remain editable -> 200 OK
        code1, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_manager": "Dr. Initial Manager",
        }, self.pm)
        self.assertEqual(code1, 200)

        code2, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_manager": "Nirupma",
        }, self.pm)
        self.assertEqual(code2, 200)

        # 2. Once set to Nirupma (case-insensitive), changing or clearing returns 403 Forbidden
        code3, err3 = call(f"/api/projects/{self.pid}", "PUT", {
            "project_manager": "Someone Else",
        }, self.pm)
        self.assertEqual(code3, 403)
        self.assertIn("locked", err3.get("error", "").lower())

        code4, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_manager": "",
        }, self.pm)
        self.assertEqual(code4, 403)

        # 3. Updating other fields while keeping Nirupma unchanged succeeds
        code5, _ = call(f"/api/projects/{self.pid}", "PUT", {
            "project_owner": "Updated Owner",
            "project_manager": "Nirupma",
            "po_number": "PO-9999",
        }, self.pm)
        self.assertEqual(code5, 200)
        _, c = call(f"/api/projects/{self.pid}/charter", token=self.pm)
        self.assertEqual(c["project"]["project_manager"], "Nirupma")
        self.assertEqual(c["project"]["project_owner"], "Updated Owner")

        # 4. Also verify lowercase 'nirupma' and uppercase 'NIRUPMA' are locked
        for variant in ("nirupma", "NIRUPMA"):
            with get_db() as conn:
                conn.execute("UPDATE projects SET project_manager = ? WHERE id = ?", (variant, self.pid))
            code_v, _ = call(f"/api/projects/{self.pid}", "PUT", {
                "project_manager": "Other Manager",
            }, self.pm)
            self.assertEqual(code_v, 403)

    def test_17_dashboard_project_stage_classification(self):
        # Create 3 dedicated projects: not_started, running, completed
        _, p_ns = call("/api/projects", "POST", {"name": "Stage Not Started"}, self.pm)
        _, p_run = call("/api/projects", "POST", {"name": "Stage Running"}, self.pm)
        _, p_done = call("/api/projects", "POST", {"name": "Stage Completed"}, self.pm)

        call(f"/api/projects/{p_ns['id']}/tasks", "POST", {"title": "Todo Task", "status": "todo"}, self.pm)
        call(f"/api/projects/{p_run['id']}/tasks", "POST", {"title": "Active Task", "status": "in_progress"}, self.pm)
        call(f"/api/projects/{p_done['id']}/tasks", "POST", {"title": "Finished Task", "status": "done"}, self.pm)

        code, dash = call("/api/dashboard", token=self.pm)
        self.assertEqual(code, 200)
        by_id = {p["id"]: p for p in dash["projects"]}
        self.assertEqual(by_id[p_ns["id"]]["project_stage"], "not_started")
        self.assertEqual(by_id[p_run["id"]]["project_stage"], "running")
        self.assertEqual(by_id[p_done["id"]]["project_stage"], "completed")

    @classmethod
    def tearDownClass(cls):
        p = os.environ.get("PROJECT_PULSE_DB", "")
        if p.endswith("test_charter.db") and os.path.exists(p):
            os.remove(p)


if __name__ == "__main__":
    unittest.main()

