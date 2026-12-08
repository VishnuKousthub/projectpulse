"""
Project Charter + Dashboard endpoints.

Kept in its own module so the main application stays readable.
Everything here is additive: it reads existing tables and uses the new
`deliverables` / `project_risks` tables and the new optional project columns.
"""
import json
from datetime import date, datetime
from app.database import get_attachments_dir

CHARTER_FIELDS = (
    "project_code", "cas_no", "customer_name", "chemist_name", "project_manager",
    "project_owner", "task_owner", "po_number", "po_value", "project_scope",
    "received_date", "delivery_date", "total_deliverable_quantity", "actual_deliverable_quantity",
    "project_budget", "tech_pack"
)

MAX_PROJECT_CHEMISTS = 5


def parse_chemist_names(raw):
    """Parse chemist names from a comma-separated string or list, deduplicated case-insensitively."""
    if not raw:
        return []
    items = raw if isinstance(raw, (list, tuple)) else str(raw).split(",")
    names = []
    seen = set()
    for item in items:
        cleaned = " ".join(str(item or "").strip().split())
        if not cleaned or cleaned == "__NEW__":
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            names.append(cleaned)
    return names


def format_chemist_names(raw):
    """Validate max 5 chemists and normalize to a comma-separated string (or None)."""
    names = parse_chemist_names(raw)
    if len(names) > MAX_PROJECT_CHEMISTS:
        raise ValueError(f"A maximum of {MAX_PROJECT_CHEMISTS} chemists can be assigned to a project.")
    return ", ".join(names) if names else None

IMPACTS = ("low", "medium", "high")
DELIVERABLE_STATUSES = ("backlog", "todo", "in_progress", "in_review", "done")
DONE_STATUSES = ("done", "completed")      # 'completed' comes from older builds
RISK_STATUSES = ("backlog", "todo", "in_progress", "in_review", "done")

ITEM_STATUS_MAP = {
    "backlog": "backlog",
    "todo": "todo",
    "in_progress": "in_progress",
    "in_review": "in_review",
    "done": "done",
    "pending": "todo",
    "open": "todo",
    "completed": "done",
    "closed": "done",
    "mitigated": "done",
}


def normalize_item_status(raw):
    """Map status string to one of: backlog, todo, in_progress, in_review, done."""
    s = str(raw or "").strip().lower()
    if s == "in progress":
        return "in_progress"
    if s == "in review":
        return "in_review"
    return ITEM_STATUS_MAP.get(s, "todo")


def _d(value):
    """Parse 'YYYY-MM-DD...' into a date, or None."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except Exception:
        return None


import re

def clean_assignee(name):
    """Imported sheets sometimes leave a date in the owner column; treat that as unassigned."""
    name = (name or "").strip()
    if not name or (len(name) >= 5 and name[:4].isdigit() and name[4:5] == "-"):
        return "Unassigned"
    cleaned = re.sub(r"\s*\((?:member|Member)\)", "", name, flags=re.IGNORECASE).strip()
    return cleaned or "Unassigned"


def task_type(tags_json):
    """'technical' | 'nontechnical' | 'both' | None, derived from the task's tags."""
    try:
        tags = json.loads(tags_json) if isinstance(tags_json, str) else (tags_json or [])
    except Exception:
        tags = []
    lowered = [str(t).strip().lower() for t in tags]
    if "both" in lowered:
        return "both"
    if "non-technical" in lowered or "nontechnical" in lowered:
        return "nontechnical"
    if "technical" in lowered:
        return "technical"
    return None


def table_columns(conn, table):
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


import re


def parse_quantity(qty_str):
    if not qty_str:
        return None
    s = str(qty_str).strip().lower().replace(" ", "")
    m = re.match(r"^([\d.]+)([a-z]+)$", s)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2)
    if unit in ("kg", "kgs", "kilo", "kilos", "kilogram", "kilograms"):
        return val * 1000, "g", "kg"
    elif unit in ("g", "gm", "gms", "gram", "grams"):
        return val, "g", "g"
    elif unit in ("mg", "mgs", "milligram", "milligrams"):
        return val / 1000, "g", "mg"
    elif unit in ("l", "ltr", "liters", "litres", "liter", "litre"):
        return val * 1000, "ml", "l"
    elif unit in ("ml", "mls", "milliliter", "millilitres"):
        return val, "ml", "ml"
    return val, unit, unit


def compute_total_quantity(quantities):
    parsed = []
    has_kg = False
    for q in quantities:
        p = parse_quantity(q)
        if p:
            val_base, base_unit, orig_unit = p
            if orig_unit == "kg":
                has_kg = True
            parsed.append((val_base, base_unit, orig_unit))
    if not parsed:
        return ""
    base_unit = parsed[0][1]
    total_base = sum(p[0] for p in parsed if p[1] == base_unit)
    if base_unit == "g":
        if has_kg or total_base >= 1000:
            val_kg = total_base / 1000
            val_str = f"{val_kg:g}" if round(val_kg, 4) == val_kg else f"{val_kg:.2f}"
            return f"{val_str} kg"
        else:
            val_str = f"{total_base:g}" if round(total_base, 4) == total_base else f"{total_base:.2f}"
            return f"{val_str} g"
    elif base_unit == "ml":
        if total_base >= 1000:
            val_l = total_base / 1000
            val_str = f"{val_l:g}" if round(val_l, 4) == val_l else f"{val_l:.2f}"
            return f"{val_str} L"
        else:
            val_str = f"{total_base:g}" if round(total_base, 4) == total_base else f"{total_base:.2f}"
            return f"{val_str} mL"
    else:
        return f"{total_base:g} {base_unit}"


def sync_project_total_quantity(conn, project_id):
    rows = conn.execute("SELECT quantity FROM deliverables WHERE project_id = ?", (project_id,)).fetchall()
    qtys = [r["quantity"] for r in rows if r["quantity"]]
    total_str = compute_total_quantity(qtys)
    conn.execute("UPDATE projects SET total_deliverable_quantity = ? WHERE id = ?", (total_str, project_id))
    return total_str


def build_charter_dict(conn, project_id):
    p = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
    if not p:
        return None
    deliverables = conn.execute(
        "SELECT * FROM deliverables WHERE project_id = ? ORDER BY COALESCE(due_date, '9999'), id",
        (project_id,)).fetchall()
    risks = conn.execute(
        "SELECT * FROM project_risks WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
    tasks = conn.execute("""
        SELECT t.id, t.title, t.start_date, t.due_date, t.status, t.tags,
               m.name AS assignee_name
        FROM tasks t LEFT JOIN members m ON t.assignee_id = m.id
        WHERE t.project_id = ? ORDER BY t.order_index ASC, t.id ASC
    """, (project_id,)).fetchall()
    members = conn.execute(
        "SELECT name FROM members WHERE project_id = ? ORDER BY name", (project_id,)).fetchall()

    milestones = []
    for t in tasks:
        td = dict(t)
        td["type"] = task_type(td.pop("tags", None))
        td["assignee_name"] = clean_assignee(td.get("assignee_name"))
        milestones.append(td)

    deliv_list = []
    for r in deliverables:
        d = dict(r)
        if not d.get("dispatch_date"):
            d["dispatch_date"] = d.get("due_date")
        deliv_list.append(d)

    p_dict = dict(p)
    owner_val = p_dict.get("project_owner") or p_dict.get("project_manager")
    mgr_val = p_dict.get("project_manager")
    p_dict["project_owner"] = owner_val
    p_dict["project_manager"] = mgr_val
    scope_val = p_dict.get("project_scope") or p_dict.get("description")
    p_dict["project_scope"] = scope_val
    p_dict["description"] = scope_val
    chemist_list = parse_chemist_names(p_dict.get("chemist_name"))
    p_dict["chemist_name"] = ", ".join(chemist_list) if chemist_list else None

    return {
        "project": {k: p_dict[k] for k in ("id", "name", "description", "color") if k in p_dict} |
                   {f: (p_dict.get(f)) for f in CHARTER_FIELDS} |
                   {"chemist_names": chemist_list},
        "deliverables": deliv_list,
        "risks": [dict(r) for r in risks],
        "milestones": milestones,
        "members": [re.sub(r"\s*\((?:member|Member)\)", "", r["name"], flags=re.IGNORECASE).strip() for r in members if r["name"]],
    }


def register(app, *, get_db, json_response, request, get_current_user,
             is_full_access, get_now_iso, record_activity, clean_text,
             sanitize_projects_for_user=None, user_can_access_project=None,
             check_project_owner_match=None, record_audit_log=None):

    def _audit(conn, action_type, entity_type, summary, **kwargs):
        if record_audit_log:
            record_audit_log(conn, action_type, entity_type, summary, **kwargs)

    def deny_if_not_pm():
        user = get_current_user()
        if not user:
            return json_response({"error": "Authentication required"}, status=401)
        if not is_full_access(user):
            return json_response(
                {"error": "Permission Denied: only PM and Admin can access the project charter."},
                status=403)
        return None

    def project_exists(conn, project_id):
        return conn.execute("SELECT id FROM projects WHERE id = ?", (project_id,)).fetchone()

    # ------------------------------------------------------------------ charter
    @app.get("/api/projects/<project_id:int>/charter")
    def get_charter(project_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        if user_can_access_project and not user_can_access_project(user, project_id):
            return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
        with get_db() as conn:
            charter = build_charter_dict(conn, project_id)
            if not charter:
                return json_response({"error": "Project not found"}, status=404)
            return json_response(charter)

    # ----------------------------------------------------------------- chemists
    @app.get("/api/chemists")
    def list_chemists():
        denied = deny_if_not_pm()
        if denied:
            return denied
        with get_db() as conn:
            rows = conn.execute("SELECT id, name, created_at FROM chemists ORDER BY name COLLATE NOCASE").fetchall()
            return json_response([dict(r) for r in rows])

    @app.post("/api/chemists")
    def create_chemist():
        denied = deny_if_not_pm()
        if denied:
            return denied
        data = request.json or {}
        name = clean_text(data.get("name"))
        if not name:
            return json_response({"error": "Chemist name is required"}, status=400)
        with get_db() as conn:
            existing = conn.execute("SELECT id, name FROM chemists WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
            if existing:
                return json_response({"error": f"Chemist '{name}' already exists"}, status=400)
            now_iso = get_now_iso()
            cur = conn.execute("INSERT INTO chemists (name, created_at) VALUES (?, ?)", (name, now_iso))
            created_row = conn.execute("SELECT id, name, created_at FROM chemists WHERE id = ?", (cur.lastrowid,)).fetchone()
            return json_response(dict(created_row), status=201)

    # -------------------------------------------------------------- deliverables
    @app.get("/api/projects/<project_id:int>/deliverables")
    def get_deliverables(project_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        if user_can_access_project and not user_can_access_project(user, project_id):
            return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
        with get_db() as conn:
            if not project_exists(conn, project_id):
                return json_response({"error": "Project not found"}, status=404)
            rows = conn.execute(
                "SELECT * FROM deliverables WHERE project_id = ? ORDER BY COALESCE(dispatch_date, due_date, '9999'), id",
                (project_id,)).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                if not d.get("dispatch_date"):
                    d["dispatch_date"] = d.get("due_date")
                result.append(d)
            return json_response(result)

    @app.post("/api/projects/<project_id:int>/deliverables")
    def add_deliverable(project_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        if user_can_access_project and not user_can_access_project(user, project_id):
            return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
        data = request.json or {}
        title = clean_text(data.get("title"))
        if not title:
            return json_response({"error": "Deliverable name is required"}, status=400)
        qty = clean_text(data.get("quantity"))
        if qty and not re.search(r"[a-zA-Z]", str(qty)):
            return json_response({"error": "Quantity must include a unit (e.g. g, kg, gm, mg, L, ml)"}, status=400)
        disp_date = clean_text(data.get("dispatch_date")) or clean_text(data.get("due_date")) or None
        with get_db() as conn:
            if not project_exists(conn, project_id):
                return json_response({"error": "Project not found"}, status=404)
            cols = ["project_id", "title", "quantity", "quality", "dispatch_date", "due_date", "created_at"]
            vals = [project_id, title, qty, clean_text(data.get("quality")),
                    disp_date, disp_date, get_now_iso()]
            if "updated_at" in table_columns(conn, "deliverables"):   # present in some older builds
                cols.append("updated_at")
                vals.append(get_now_iso())
            cur = conn.execute(
                f"INSERT INTO deliverables ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", vals)
            record_activity(conn, project_id, "User", "Deliverable Added", f'Added deliverable "{title}"')
            row = dict(conn.execute("SELECT * FROM deliverables WHERE id = ?", (cur.lastrowid,)).fetchone())
            _audit(conn, "CREATE", "deliverable", f'Added deliverable "{title}"',
                   user=user, entity_id=row["id"], entity_name=title, project_id=project_id,
                   changes=[{"field": "Deliverable", "old": None, "new": title},
                            {"field": "Quantity", "old": None, "new": qty},
                            {"field": "Dispatch Date", "old": None, "new": disp_date}])
            if not row.get("dispatch_date"):
                row["dispatch_date"] = row.get("due_date")
            return json_response(row, status=201)

    @app.put("/api/deliverables/<deliverable_id:int>")
    def update_deliverable(deliverable_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        data = request.json or {}
        with get_db() as conn:
            row = conn.execute("SELECT * FROM deliverables WHERE id = ?", (deliverable_id,)).fetchone()
            if not row:
                return json_response({"error": "Deliverable not found"}, status=404)
            if user_can_access_project and not user_can_access_project(user, row["project_id"], conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            title = clean_text(data["title"]) if "title" in data else row["title"]
            if not title:
                return json_response({"error": "Deliverable name is required"}, status=400)
            qty = clean_text(data["quantity"]) if "quantity" in data else row["quantity"]
            if qty and not re.search(r"[a-zA-Z]", str(qty)):
                return json_response({"error": "Quantity must include a unit (e.g. g, kg, gm, mg, L, ml)"}, status=400)
            disp_date = row["dispatch_date"] if "dispatch_date" in row.keys() else row["due_date"]
            if "dispatch_date" in data:
                disp_date = clean_text(data["dispatch_date"]) or None
            elif "due_date" in data:
                disp_date = clean_text(data["due_date"]) or None
            new_quality = clean_text(data["quality"]) if "quality" in data else row["quality"]
            conn.execute("""
                UPDATE deliverables SET title = ?, quantity = ?, quality = ?, dispatch_date = ?, due_date = ?
                WHERE id = ?
            """, (title, qty, new_quality, disp_date, disp_date, deliverable_id))
            d_changes = []
            for lbl, ov, nv in [
                ("Title", row["title"], title),
                ("Quantity", row["quantity"], qty),
                ("Quality", row["quality"], new_quality),
                ("Dispatch Date", row["dispatch_date"] if "dispatch_date" in row.keys() else row["due_date"], disp_date),
            ]:
                if (ov or "") != (nv or ""):
                    d_changes.append({"field": lbl, "old": ov, "new": nv})
            if d_changes:
                _audit(conn, "UPDATE", "deliverable", f'Updated deliverable "{title}"',
                       user=user, entity_id=deliverable_id, entity_name=title, project_id=row["project_id"],
                       changes=d_changes)
            updated_row = dict(conn.execute(
                "SELECT * FROM deliverables WHERE id = ?", (deliverable_id,)).fetchone())
            if not updated_row.get("dispatch_date"):
                updated_row["dispatch_date"] = updated_row.get("due_date")
            return json_response(updated_row)

    @app.delete("/api/deliverables/<deliverable_id:int>")
    def delete_deliverable(deliverable_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        with get_db() as conn:
            row = conn.execute("SELECT project_id, title FROM deliverables WHERE id = ?", (deliverable_id,)).fetchone()
            if row and user_can_access_project and not user_can_access_project(user, row["project_id"], conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            conn.execute("DELETE FROM deliverables WHERE id = ?", (deliverable_id,))
            if row:
                _audit(conn, "DELETE", "deliverable", f'Deleted deliverable "{row["title"]}"',
                       user=user, entity_id=deliverable_id, entity_name=row["title"], project_id=row["project_id"],
                       changes=[{"field": "Deliverable", "old": row["title"], "new": None}])
            return json_response({"success": True})

    # --------------------------------------------------------------------- risks
    @app.get("/api/tasks/<task_id:int>/risks")
    def get_task_risks(task_id):
        user = get_current_user()
        if not user:
            return json_response({"error": "Unauthorized"}, status=401)
        with get_db() as conn:
            task = conn.execute("SELECT id, project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not task:
                return json_response({"error": "Task not found"}, status=404)
            if user_can_access_project and not user_can_access_project(user, task["project_id"], conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            rows = conn.execute("SELECT * FROM project_risks WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
            return json_response([dict(r) for r in rows])

    @app.post("/api/tasks/<task_id:int>/risks")
    def add_task_risk(task_id):
        user = get_current_user()
        if not user:
            return json_response({"error": "Unauthorized"}, status=401)
        data = request.json or {}
        desc = clean_text(data.get("description"))
        if not desc:
            return json_response({"error": "Risk description is required"}, status=400)
        impact = str(data.get("impact", "medium")).lower()
        impact = impact if impact in IMPACTS else "medium"
        with get_db() as conn:
            task = conn.execute("SELECT id, project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not task:
                return json_response({"error": "Task not found"}, status=404)
            if user_can_access_project and not user_can_access_project(user, task["project_id"], conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            project_id = task["project_id"]
            code = clean_text(data.get("risk_code"))
            if not code:
                n = conn.execute("SELECT COUNT(*) AS c FROM project_risks WHERE project_id = ?",
                                 (project_id,)).fetchone()["c"]
                code = f"R{n + 1}"
            status = data.get("status") if data.get("status") in RISK_STATUSES else "todo"
            cur = conn.execute("""
                INSERT INTO project_risks (project_id, task_id, risk_code, description, impact, mitigation, owner, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (project_id, task_id, code, desc, impact, clean_text(data.get("mitigation")),
                  clean_text(data.get("owner")), status, get_now_iso()))
            record_activity(conn, project_id, user.get("username", "User"), "Risk Added", f'Added risk {code} for activity #{task_id}')
            _audit(conn, "CREATE", "risk", f'Added risk {code} for task #{task_id}',
                   user=user, entity_id=cur.lastrowid, entity_name=code, project_id=project_id, task_id=task_id,
                   changes=[{"field": "Risk Code", "old": None, "new": code},
                            {"field": "Description", "old": None, "new": desc},
                            {"field": "Impact", "old": None, "new": impact}])
            return json_response(dict(conn.execute(
                "SELECT * FROM project_risks WHERE id = ?", (cur.lastrowid,)).fetchone()), status=201)

    @app.get("/api/projects/<project_id:int>/risks")
    def get_risks(project_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        with get_db() as conn:
            if not project_exists(conn, project_id):
                return json_response({"error": "Project not found"}, status=404)
            if user_can_access_project and not user_can_access_project(user, project_id, conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            rows = conn.execute("SELECT * FROM project_risks WHERE project_id = ? ORDER BY id", (project_id,)).fetchall()
            return json_response([dict(r) for r in rows])

    @app.post("/api/projects/<project_id:int>/risks")
    def add_risk(project_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        data = request.json or {}
        desc = clean_text(data.get("description"))
        if not desc:
            return json_response({"error": "Risk description is required"}, status=400)
        impact = str(data.get("impact", "medium")).lower()
        impact = impact if impact in IMPACTS else "medium"
        with get_db() as conn:
            if not project_exists(conn, project_id):
                return json_response({"error": "Project not found"}, status=404)
            if user_can_access_project and not user_can_access_project(user, project_id, conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            code = clean_text(data.get("risk_code"))
            if not code:
                n = conn.execute("SELECT COUNT(*) AS c FROM project_risks WHERE project_id = ?",
                                 (project_id,)).fetchone()["c"]
                code = f"R{n + 1}"
            status = data.get("status") if data.get("status") in RISK_STATUSES else "todo"
            cur = conn.execute("""
                INSERT INTO project_risks (project_id, risk_code, description, impact, mitigation, owner, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (project_id, code, desc, impact, clean_text(data.get("mitigation")),
                  clean_text(data.get("owner")), status, get_now_iso()))
            record_activity(conn, project_id, "User", "Risk Added", f'Added risk {code}')
            _audit(conn, "CREATE", "risk", f'Added project risk {code}',
                   user=user, entity_id=cur.lastrowid, entity_name=code, project_id=project_id,
                   changes=[{"field": "Risk Code", "old": None, "new": code},
                            {"field": "Description", "old": None, "new": desc},
                            {"field": "Impact", "old": None, "new": impact}])
            return json_response(dict(conn.execute(
                "SELECT * FROM project_risks WHERE id = ?", (cur.lastrowid,)).fetchone()), status=201)

    @app.put("/api/risks/<risk_id:int>")
    def update_risk(risk_id):
        user = get_current_user()
        if not user:
            return json_response({"error": "Unauthorized"}, status=401)
        data = request.json or {}
        with get_db() as conn:
            row = conn.execute("SELECT * FROM project_risks WHERE id = ?", (risk_id,)).fetchone()
            if not row:
                return json_response({"error": "Risk not found"}, status=404)
            if user_can_access_project and not user_can_access_project(user, row["project_id"], conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            desc = clean_text(data["description"]) if "description" in data else row["description"]
            if not desc:
                return json_response({"error": "Risk description is required"}, status=400)
            impact = str(data.get("impact", row["impact"])).lower()
            impact = impact if impact in IMPACTS else row["impact"]
            status = data.get("status", row["status"])
            status = status if status in RISK_STATUSES else row["status"]
            new_code = clean_text(data["risk_code"]) if "risk_code" in data else row["risk_code"]
            new_mit = clean_text(data["mitigation"]) if "mitigation" in data else row["mitigation"]
            new_owner = clean_text(data["owner"]) if "owner" in data else row["owner"]
            conn.execute("""
                UPDATE project_risks SET risk_code = ?, description = ?, impact = ?, mitigation = ?, owner = ?, status = ?
                WHERE id = ?
            """, (new_code, desc, impact, new_mit, new_owner, status, risk_id))
            r_changes = []
            for lbl, ov, nv in [
                ("Risk Code", row["risk_code"], new_code),
                ("Description", row["description"], desc),
                ("Impact", row["impact"], impact),
                ("Mitigation", row["mitigation"], new_mit),
                ("Owner", row["owner"], new_owner),
                ("Status", row["status"], status),
            ]:
                if (ov or "") != (nv or ""):
                    r_changes.append({"field": lbl, "old": ov, "new": nv})
            if r_changes:
                _audit(conn, "UPDATE", "risk", f'Updated risk {new_code}',
                       user=user, entity_id=risk_id, entity_name=new_code,
                       project_id=row["project_id"], task_id=row["task_id"], changes=r_changes)
            return json_response(dict(conn.execute(
                "SELECT * FROM project_risks WHERE id = ?", (risk_id,)).fetchone()))

    @app.delete("/api/risks/<risk_id:int>")
    def delete_risk(risk_id):
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        with get_db() as conn:
            row = conn.execute("SELECT project_id, task_id, risk_code, description FROM project_risks WHERE id = ?", (risk_id,)).fetchone()
            if row and user_can_access_project and not user_can_access_project(user, row["project_id"], conn):
                return json_response({"error": "Forbidden: Access denied to this project. You are not the assigned Project Owner."}, status=403)
            # Delete attachments belonging to this risk and their files on disk
            try:
                folder = get_attachments_dir()
                att_rows = conn.execute("SELECT stored_name FROM attachments WHERE risk_id = ?", (risk_id,)).fetchall()
                for ar in att_rows:
                    fpath = folder / ar["stored_name"]
                    if fpath.exists():
                        fpath.unlink()
                conn.execute("DELETE FROM attachments WHERE risk_id = ?", (risk_id,))
            except Exception as e:
                print(f"[Attachment] Error cleaning risk attachments: {e}")
            conn.execute("DELETE FROM project_risks WHERE id = ?", (risk_id,))
            if row:
                _audit(conn, "DELETE", "risk", f'Deleted risk {row["risk_code"]}',
                       user=user, entity_id=risk_id, entity_name=row["risk_code"],
                       project_id=row["project_id"], task_id=row["task_id"],
                       changes=[{"field": "Risk", "old": f'{row["risk_code"]}: {row["description"]}', "new": None}])
            return json_response({"success": True})

    # ----------------------------------------------------------------- dashboard
    @app.get("/api/dashboard")
    def get_dashboard():
        denied = deny_if_not_pm()
        if denied:
            return denied
        user = get_current_user()
        today = date.today()
        with get_db() as conn:
            all_projects = conn.execute("SELECT * FROM projects ORDER BY name COLLATE NOCASE").fetchall()
            if user and user.get("role") != "admin" and user_can_access_project:
                projects = [p for p in all_projects if user_can_access_project(user, p["id"], conn)]
            else:
                projects = all_projects
            project_ids = [p["id"] for p in projects]
            if not project_ids:
                return json_response({
                    "today": today.isoformat(),
                    "kpis": {
                        "projects": 0, "overdue_tasks": 0, "due_this_week": 0,
                        "completion_pct": 0, "open_high_risks": 0, "total_tasks": 0,
                    },
                    "projects": [],
                    "overdue": [],
                    "overdue_total": 0,
                    "deliverables": [],
                    "high_risks": [],
                    "workload": [],
                })
            ph = ",".join("?" * len(project_ids))
            tasks = conn.execute(f"""
                SELECT t.id, t.project_id, t.title, t.status, t.priority, t.due_date, t.new_due_date, t.progress_pct,
                       m.name AS assignee_name
                FROM tasks t LEFT JOIN members m ON t.assignee_id = m.id
                WHERE t.project_id IN ({ph})
            """, project_ids).fetchall()
            risks = conn.execute(f"""
                SELECT r.*, p.name AS project_name, t.title AS task_title FROM project_risks r
                JOIN projects p ON p.id = r.project_id
                JOIN tasks t ON t.id = r.task_id
                WHERE r.task_id IS NOT NULL AND r.status != 'done' AND r.project_id IN ({ph})
            """, project_ids).fetchall()
            deliverables = conn.execute(f"""
                SELECT d.*, p.name AS project_name FROM deliverables d
                JOIN projects p ON p.id = d.project_id
                WHERE d.status != 'done' AND d.project_id IN ({ph})
            """, project_ids).fetchall()

        by_project = {}
        for t in tasks:
            by_project.setdefault(t["project_id"], []).append(t)
        risks_by_project = {}
        for r in risks:
            risks_by_project.setdefault(r["project_id"], []).append(r)

        project_rows = []
        overdue_list = []
        workload = {}
        due_this_week = 0
        tot_tasks = tot_done = tot_overdue = 0

        for p in projects:
            pts = by_project.get(p["id"], [])
            total = len(pts)
            done = 0
            overdue = 0
            in_progress = 0
            todo = 0
            started = False
            next_due = None
            for t in pts:
                st = (t["status"] or "todo").lower()
                pct_val = int(t["progress_pct"] or 0)
                eff_due_str = t["new_due_date"] if (t["new_due_date"] and str(t["new_due_date"]).strip() not in ("", "null", "undefined", "None")) else t["due_date"]
                dd = _d(eff_due_str)
                if st in ("done", "completed"):
                    done += 1
                    started = True
                    continue
                if st in ("in_progress", "in progress", "doing", "in_review", "in review") or pct_val > 0:
                    started = True
                name = clean_assignee(t["assignee_name"])
                w = workload.setdefault(name, {"name": name, "open": 0, "overdue": 0})
                w["open"] += 1
                if dd is not None and dd < today:
                    overdue += 1
                    w["overdue"] += 1
                    overdue_list.append({
                        "task_id": t["id"], "project_id": p["id"], "project_name": p["name"],
                        "title": t["title"], "assignee": name,
                        "due_date": str(eff_due_str)[:10], "days_late": (today - dd).days,
                    })
                else:
                    if st in ("in_progress", "in progress", "doing"):
                        in_progress += 1
                    else:
                        todo += 1
                    if dd is not None:
                        if (dd - today).days <= 7:
                            due_this_week += 1
                        if next_due is None or dd < next_due[0]:
                            next_due = (dd, t["title"])

            pct = round(done / total * 100) if total else 0
            delivery = _d(p["delivery_date"])
            days_left = (delivery - today).days if delivery else None
            open_high = sum(1 for r in risks_by_project.get(p["id"], []) if r["impact"] in ("high", "critical"))

            if total and done == total:
                health = "done"
                project_stage = "completed"
            else:
                project_stage = "running" if started else "not_started"
                if overdue > 0 or (days_left is not None and days_left < 0):
                    health = "delayed"
                elif open_high > 0 or (days_left is not None and days_left <= 14 and pct < 80):
                    health = "at_risk"
                else:
                    health = "on_track"

            tot_tasks += total
            tot_done += done
            tot_overdue += overdue
            project_rows.append({
                "id": p["id"], "name": p["name"], "color": p["color"],
                "project_code": p["project_code"], "project_manager": p["project_manager"],
                "delivery_date": p["delivery_date"], "days_left": days_left,
                "total_tasks": total, "done_tasks": done, "progress": pct,
                "overdue_tasks": overdue,
                "project_stage": project_stage,
                "status_counts": {
                    "done": done,
                    "in_progress": in_progress,
                    "todo": todo,
                    "overdue": overdue,
                },
                "next_due": ({"date": next_due[0].isoformat(), "title": next_due[1]} if next_due else None),
                "open_risks": len(risks_by_project.get(p["id"], [])), "open_high_risks": open_high,
                "health": health,
            })

        overdue_list.sort(key=lambda x: -x["days_late"])

        upcoming = []
        for d in deliverables:
            disp = d["dispatch_date"] if ("dispatch_date" in d.keys() and d["dispatch_date"]) else d.get("due_date")
            dd = _d(disp)
            if dd is not None and dd >= today:
                upcoming.append({
                    "id": d["id"], "project_id": d["project_id"], "project_name": d["project_name"],
                    "title": d["title"], "quantity": d["quantity"], "quality": d["quality"],
                    "dispatch_date": str(disp)[:10],
                    "due_date": str(disp)[:10],
                    "days_left": (dd - today).days,
                })
        upcoming.sort(key=lambda x: (x["dispatch_date"] is None, x["dispatch_date"] or ""))

        high_risks = [{
            "id": r["id"], "project_id": r["project_id"], "project_name": r["project_name"],
            "task_id": r["task_id"], "task_title": r["task_title"],
            "risk_code": r["risk_code"], "description": r["description"],
            "mitigation": r["mitigation"], "owner": r["owner"],
        } for r in risks if r["impact"] in ("high", "critical")]

        workload_rows = sorted(workload.values(), key=lambda w: (-w["open"], w["name"]))

        user = get_current_user()
        if sanitize_projects_for_user:
            project_rows = sanitize_projects_for_user(project_rows, user)
        elif user and not is_full_access(user):
            for row in project_rows:
                for k in ("project_code", "cas_no", "customer_name", "chemist_name",
                          "project_manager", "po_number", "received_date", "delivery_date",
                          "total_deliverable_quantity", "actual_deliverable_quantity",
                          "project_budget", "tech_pack"):
                    row.pop(k, None)

        return json_response({
            "today": today.isoformat(),
            "kpis": {
                "projects": len(project_rows),
                "overdue_tasks": tot_overdue,
                "due_this_week": due_this_week,
                "completion_pct": round(tot_done / tot_tasks * 100) if tot_tasks else 0,
                "open_high_risks": len(high_risks),
                "total_tasks": tot_tasks,
            },
            "projects": project_rows,
            "overdue": overdue_list[:10],
            "overdue_total": len(overdue_list),
            "deliverables": upcoming[:8],
            "high_risks": high_risks[:6],
            "workload": workload_rows[:8],
        })
