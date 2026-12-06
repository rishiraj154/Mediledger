import csv, hmac, io, json, os, queue, random, re, sqlite3, threading, time
from datetime import datetime, timedelta
from flask import Blueprint, Response, render_template, request, session, redirect, jsonify, stream_with_context
from werkzeug.security import check_password_hash, generate_password_hash
from . import database as db, blockchain as bc, services as sv
from .auth import login_required, allowed_patients, get_csrf_token

bp = Blueprint("main", __name__)
SENSOR_KEY = os.getenv("SENSOR_API_KEY", "sensor-secret-key")

_rate_lock = threading.Lock()
_login_failures = {}


def my_ids():
    return allowed_patients(session["user"], session["role"])


def marks(ids):
    return ",".join("?" * len(ids))


def _row_to_reading(row):
    d = dict(row)
    try:
        d["ecg"] = json.loads(d.get("ecg_waveform") or "[]")
    except Exception:
        d["ecg"] = []
    return d


@bp.after_app_request
def no_cache_html(resp):
    if resp.mimetype == "text/html":
        resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.before_app_request
def enforce_csrf():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if request.path == "/api/ingest":
        return None
    expected = session.get("csrf_token")
    if request.path in ("/login", "/register"):
        provided = request.form.get("csrf_token", "")
    else:
        provided = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
    if not expected or not hmac.compare_digest(str(provided), str(expected)):
        if request.path.startswith("/api"):
            return jsonify(error="invalid or missing CSRF token"), 403
        return "Invalid CSRF token", 403
    return None


def _is_rate_limited(key):
    now = time.monotonic()
    with _rate_lock:
        recent = [t for t in _login_failures.get(key, []) if now - t < 300]
        _login_failures[key] = recent
        return len(recent) >= 10


def _record_login_failure(key):
    now = time.monotonic()
    with _rate_lock:
        recent = [t for t in _login_failures.get(key, []) if now - t < 300]
        recent.append(now)
        _login_failures[key] = recent


@bp.route("/login", methods=["GET", "POST"])
def login():
    err = None
    csrf = get_csrf_token()
    if request.method == "POST":
        uname = request.form.get("username", "").strip()
        rate_key = f"{request.remote_addr}:{uname}"
        if _is_rate_limited(rate_key):
            return render_template("login.html", error="Too many failed login attempts. Try again in 5 minutes.", csrf_token=csrf), 429
        u = db.q("SELECT * FROM users WHERE username=?", (uname,), one=True)
        if not u:
            pending = db.q("SELECT 1 FROM registration_requests WHERE username=? AND status='pending'", (uname,), one=True)
            if pending:
                err = "Your account request is awaiting admin verification"
            else:
                _record_login_failure(rate_key)
                err = "Invalid username or password"
        elif not u["active"]:
            err = "This account has been deactivated"
        elif check_password_hash(u["password_hash"], request.form.get("password", "")):
            with _rate_lock:
                _login_failures.pop(rate_key, None)
            session.clear()
            session.update(user=u["username"], role=u["role"], name=u["full_name"])
            get_csrf_token()
            sv.log_event("ACCESS", "-", f"{u['full_name']} ({u['role']}) logged in",
                         {"user": u["username"], "action": "login", "ts": sv.now()})
            return redirect("/")
        else:
            _record_login_failure(rate_key)
            err = "Invalid username or password"
    return render_template("login.html", error=err, csrf_token=csrf)


@bp.route("/register", methods=["GET", "POST"])
def register():
    err = None
    ok_msg = None
    csrf = get_csrf_token()
    if request.method == "POST":
        uname = request.form.get("username", "").strip()
        full_name = request.form.get("full_name", "").strip()
        pwd = request.form.get("password", "")
        role = request.form.get("role", "").strip()

        if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", uname):
            err = "Username must be 3-32 characters (letters, numbers, _, ., -)"
        elif not full_name:
            err = "Full name is required"
        elif len(pwd) < 4:
            err = "Password must be at least 4 characters"
        elif role not in ("Doctor", "Nurse"):
            err = "Self-registration is only available for Doctor or Nurse roles"
        elif db.q("SELECT 1 FROM users WHERE username=?", (uname,), one=True):
            err = "Username is already registered"
        elif db.q("SELECT 1 FROM registration_requests WHERE username=? AND status='pending'", (uname,), one=True):
            err = "An account request for this username is already pending admin verification"
        else:
            db.q(
                "INSERT INTO registration_requests(username,password_hash,full_name,role,status,requested_at)"
                " VALUES(?,?,?,?, 'pending', ?)",
                (uname, generate_password_hash(pwd), full_name, role, sv.now()),
                commit=True,
            )
            sv.publish_event("registration", {"username": uname, "role": role})
            ok_msg = f"Request submitted for {full_name} ({role}). An administrator must verify and approve it before you can sign in."

    return render_template("register.html", error=err, success=ok_msg, csrf_token=csrf)


@bp.route("/logout", methods=["POST", "GET"])
def logout():
    session.clear()
    return redirect("/login")


@bp.route("/")
@login_required()
def dashboard():
    return render_template("dashboard.html", name=session["name"], role=session["role"], csrf_token=get_csrf_token())


@bp.route("/api/csrf")
@login_required()
def refresh_csrf():
    return jsonify(csrf_token=get_csrf_token())


@bp.route("/api/status")
@login_required()
def system_status():
    return jsonify(blockchain=bc.status(), server_time=sv.now(), demo_mode=(os.getenv("DEMO_MODE", "1") == "1"))


@bp.route("/api/stream")
@login_required()
def event_stream():
    q = sv.subscribe_events()

    def gen():
        try:
            yield "event: connected\ndata: {}\n\n"
            while True:
                try:
                    msg = q.get(timeout=15)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'])}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            sv.unsubscribe_events(q)

    return Response(
        stream_with_context(gen()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@bp.route("/api/ingest/patients", methods=["GET"])
def ingest_patients():
    """Return all currently Admitted patient IDs for the sensor simulator."""
    provided = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(provided, SENSOR_KEY):
        return jsonify(error="bad api key"), 401
    rows = db.q("SELECT id FROM patients WHERE COALESCE(admission_status,'Admitted')='Admitted' ORDER BY id")
    return jsonify(patients=[r["id"] for r in rows])


@bp.route("/api/ingest", methods=["POST"])
def ingest_http():
    provided = request.headers.get("X-API-Key", "")
    if not hmac.compare_digest(provided, SENSOR_KEY):
        return jsonify(error="bad api key"), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="JSON object required"), 400
    try:
        rid = sv.ingest(payload)
        if rid is None:
            return jsonify(skipped=True, reason="patient discharged")
        return jsonify(id=rid)
    except Exception as e:
        return jsonify(error=str(e)), 400


@bp.route("/api/summary")
@login_required()
def summary():
    ids = my_ids()
    if not ids:
        return jsonify(patients=0, devices=0, readings=0, alerts=0)
    m = marks(ids)
    admitted = [
        r["id"] for r in db.q(
            f"SELECT id FROM patients WHERE id IN ({m}) AND COALESCE(admission_status,'Admitted')='Admitted'",
            ids,
        )
    ]
    recent = (datetime.now() - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S")
    today = datetime.now().strftime("%Y-%m-%d") + "%"
    active_m = marks(admitted) if admitted else ""
    return jsonify(
        patients=len(admitted),
        devices=db.q(f"SELECT COUNT(DISTINCT patient_id) c FROM readings WHERE ts>=? AND patient_id IN ({active_m})", [recent] + admitted, one=True)["c"] if admitted else 0,
        readings=db.q(f"SELECT COUNT(*) c FROM readings WHERE ts LIKE ? AND patient_id IN ({m})", [today] + ids, one=True)["c"],
        alerts=db.q(f"SELECT COUNT(*) c FROM alerts WHERE acknowledged=0 AND patient_id IN ({m})", ids, one=True)["c"],
    )


@bp.route("/api/live")
@login_required()
def live():
    ids = my_ids()
    if not ids:
        return jsonify([])
    out = []
    for p in db.q(f"SELECT * FROM patients WHERE id IN ({marks(ids)}) ORDER BY id", ids):
        rs = [_row_to_reading(r) for r in db.q("SELECT * FROM readings WHERE patient_id=? ORDER BY id DESC LIMIT 20", (p["id"],))][::-1]
        shifts = [
            dict(s) for s in db.q(
                "SELECT s.id, s.username, u.full_name, u.role, s.shift_type, s.shift_date "
                "FROM shifts s JOIN users u ON u.username=s.username "
                "WHERE s.patient_id=? ORDER BY s.shift_date DESC, s.id DESC LIMIT 5",
                (p["id"],),
            )
        ]
        assigned_staff = [
            dict(u) for u in db.q(
                "SELECT u.username, u.full_name, u.role "
                "FROM assignments a JOIN users u ON u.username=a.username "
                "WHERE a.patient_id=? AND COALESCE(u.active,1)=1 ORDER BY u.role, u.full_name",
                (p["id"],),
            )
        ]
        out.append({**dict(p), "latest": rs[-1] if rs else None, "series": rs, "shifts": shifts, "assigned_staff": assigned_staff})
    return jsonify(out)


@bp.route("/api/staff/active", methods=["GET"])
@login_required("Admin")
def active_staff():
    """Return all active Doctors and Nurses for assignment dropdowns and checklists."""
    rows = db.q(
        "SELECT username, full_name, role FROM users "
        "WHERE COALESCE(active,1)=1 AND role IN ('Doctor','Nurse') ORDER BY role, full_name"
    )
    return jsonify([dict(r) for r in rows])


@bp.route("/api/patients/<pid>/staff", methods=["GET", "PUT"])
@login_required("Admin")
def patient_staff(pid):
    """Get or update all Doctors and Nurses assigned to a particular patient."""
    pid = pid.strip().upper()
    if not db.q("SELECT 1 FROM patients WHERE id=?", (pid,), one=True):
        return jsonify(error="patient not found"), 404
    if request.method == "PUT":
        d = request.get_json(silent=True) or {}
        staff = d.get("staff", [])
        if not isinstance(staff, list):
            return jsonify(error="staff must be a list of usernames"), 400
        valid = {
            r["username"] for r in db.q(
                "SELECT username FROM users WHERE COALESCE(active,1)=1 AND role IN ('Doctor','Nurse')"
            )
        }
        clean = []
        for u in staff:
            uname = str(u).strip()
            if uname and uname not in valid:
                return jsonify(error=f"active doctor/nurse not found: {uname}"), 400
            if uname and uname not in clean:
                clean.append(uname)
        db.q("DELETE FROM assignments WHERE patient_id=?", (pid,), commit=True)
        for uname in clean:
            db.q("INSERT OR IGNORE INTO assignments VALUES(?,?)", (uname, pid), commit=True)
        sv.log_event(
            "ACCESS", pid,
            f"{session['name']} updated assigned staff for {pid}: {', '.join(clean) or 'none'}",
            {"admin": session["user"], "patient_id": pid, "staff": clean, "ts": sv.now()},
        )
        sv.publish_event("reading", {"patient_id": pid})
        return jsonify(ok=True, staff=clean)
    rows = db.q(
        "SELECT u.username, u.full_name, u.role FROM assignments a "
        "JOIN users u ON u.username=a.username WHERE a.patient_id=? AND COALESCE(u.active,1)=1",
        (pid,),
    )
    return jsonify([dict(r) for r in rows])


@bp.route("/api/patients", methods=["POST"])
@login_required("Admin")
def add_patient():
    d = request.get_json(silent=True) or {}
    pid = str(d.get("id", "")).strip().upper()
    name = str(d.get("name", "")).strip()
    if not pid or not name:
        return jsonify(error="Patient ID and name are required"), 400
    age = int(d["age"]) if str(d.get("age", "")).strip().isdigit() else None
    gender = str(d.get("gender") or "").strip() or None
    blood_group = str(d.get("blood_group") or "").strip() or None
    allergies = str(d.get("allergies") or "None").strip()
    diagnoses = str(d.get("diagnoses") or "None").strip()
    medications = str(d.get("medications") or "None").strip()
    staff = d.get("staff", [])
    if not isinstance(staff, list):
        return jsonify(error="staff must be a list of usernames"), 400

    ts = sv.now()
    try:
        db.q(
            "INSERT INTO patients(id,name,age,gender,blood_group,allergies,diagnoses,medications,admission_status,admitted_at)"
            " VALUES(?,?,?,?,?,?,?,?,'Admitted',?)",
            (pid, name, age, gender, blood_group, allergies, diagnoses, medications, ts),
            commit=True,
        )
    except sqlite3.IntegrityError:
        return jsonify(error=f"Patient {pid} already exists"), 400

    for uname in staff:
        u = str(uname).strip()
        if u and db.q("SELECT 1 FROM users WHERE username=?", (u,), one=True):
            db.q("INSERT OR IGNORE INTO assignments VALUES(?,?)", (u, pid), commit=True)

    db.q(
        "INSERT INTO medical_history(patient_id,entry_type,title,details,recorded_by,role,entry_date,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (pid, "Admission", f"Admitted: {name}", f"Diagnoses: {diagnoses} | Allergies: {allergies}", session["name"], session["role"], ts[:10], ts),
        commit=True,
    )
    sv.log_event("ACCESS", pid, f"{session['name']} registered patient {pid} ({name})",
                 {"admin": session["user"], "patient_id": pid, "name": name, "staff": staff, "ts": ts})
    sv.publish_event("reading", {"patient_id": pid})
    return jsonify(ok=True, id=pid, name=name)


@bp.route("/api/patients/<pid>", methods=["PUT"])
@login_required("Admin", "Doctor", "Nurse")
def update_patient(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    existing = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not existing:
        return jsonify(error="patient not found"), 404
    d = request.get_json(silent=True) or {}
    name = str(d.get("name", existing["name"])).strip() or existing["name"]
    raw_age = str(d.get("age", existing["age"] if existing["age"] is not None else "")).strip()
    age = int(raw_age) if raw_age.isdigit() else None
    gender = str(d.get("gender", existing["gender"] or "")).strip() or None
    blood_group = str(d.get("blood_group", existing["blood_group"] or "")).strip() or None
    allergies = str(d.get("allergies", existing["allergies"] or "None")).strip() or "None"
    diagnoses = str(d.get("diagnoses", existing["diagnoses"] or "None")).strip() or "None"
    medications = str(d.get("medications", existing["medications"] or "None")).strip() or "None"

    db.q(
        "UPDATE patients SET name=?, age=?, gender=?, blood_group=?, allergies=?, diagnoses=?, medications=? WHERE id=?",
        (name, age, gender, blood_group, allergies, diagnoses, medications, pid),
        commit=True,
    )
    sv.log_event(
        "ACCESS", pid,
        f"{session['name']} ({session['role']}) updated patient record for {pid}",
        {"user": session["user"], "patient_id": pid, "allergies": allergies, "diagnoses": diagnoses, "medications": medications, "ts": sv.now()},
    )
    sv.publish_event("reading", {"patient_id": pid})
    return jsonify(ok=True)


@bp.route("/api/patients/<pid>/discharge", methods=["POST"])
@login_required("Admin", "Doctor")
def discharge_patient(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    p = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not p:
        return jsonify(error="patient not found"), 404
    if (p["admission_status"] or "Admitted") == "Discharged":
        return jsonify(error="patient is already discharged"), 400

    d = request.get_json(silent=True) or {}
    summary = str(d.get("discharge_summary", "")).strip() or "Clinically stable for discharge."
    ts = sv.now()

    db.q(
        "UPDATE patients SET admission_status='Discharged', discharged_at=?, discharged_by=?, discharge_summary=? WHERE id=?",
        (ts, session["name"], summary, pid),
        commit=True,
    )
    db.q("UPDATE alerts SET acknowledged=1 WHERE patient_id=? AND acknowledged=0", (pid,), commit=True)
    db.q(
        "INSERT INTO medical_history(patient_id,entry_type,title,details,recorded_by,role,entry_date,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (pid, "Discharge", "Discharged from hospital", summary, session["name"], session["role"], ts[:10], ts),
        commit=True,
    )
    sv.log_event(
        "ACCESS", pid,
        f"{session['name']} ({session['role']}) discharged patient {pid}",
        {"user": session["user"], "patient_id": pid, "action": "discharge", "summary": summary, "ts": ts},
    )
    sv.publish_event("reading", {"patient_id": pid})
    return jsonify(ok=True)


@bp.route("/api/patients/<pid>/readmit", methods=["POST"])
@login_required("Admin", "Doctor")
def readmit_patient(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    p = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not p:
        return jsonify(error="patient not found"), 404
    ts = sv.now()
    db.q(
        "UPDATE patients SET admission_status='Admitted', admitted_at=?, discharged_at=NULL, discharged_by=NULL, discharge_summary=NULL WHERE id=?",
        (ts, pid),
        commit=True,
    )
    db.q(
        "INSERT INTO medical_history(patient_id,entry_type,title,details,recorded_by,role,entry_date,created_at)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (pid, "Admission", "Re-admitted to hospital", f"Re-admitted by {session['name']}", session["name"], session["role"], ts[:10], ts),
        commit=True,
    )
    sv.log_event("ACCESS", pid, f"{session['name']} re-admitted patient {pid}", {"user": session["user"], "patient_id": pid, "ts": ts})
    sv.publish_event("reading", {"patient_id": pid})
    return jsonify(ok=True)


@bp.route("/api/patients/<pid>/vitals", methods=["POST"])
@login_required("Admin", "Doctor", "Nurse")
def record_manual_vitals(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    p = db.q("SELECT admission_status FROM patients WHERE id=?", (pid,), one=True)
    if not p:
        return jsonify(error="patient not found"), 404
    if (p["admission_status"] or "Admitted") == "Discharged":
        return jsonify(error="cannot record live vitals for a discharged patient; re-admit first"), 400
    d = request.get_json(silent=True) or {}
    try:
        hr = int(d["heart_rate"])
        temp = round(float(d["temperature"]), 1)
        spo2 = int(d.get("spo2", 98))
        sys_bp = int(d.get("bp_systolic", 120))
        dia_bp = int(d.get("bp_diastolic", 80))
        sugar = round(float(d.get("blood_sugar", 100.0)), 1)
        rr = int(d.get("respiratory_rate", 16))
        activity = str(d.get("activity_status") or "Resting").strip()
        fall = 1 if int(d.get("fall_detected", 0)) or activity.lower() == "fall detected" else 0
    except (KeyError, TypeError, ValueError):
        return jsonify(error="valid vital sign values are required"), 400

    rid = sv.ingest({
        "patient_id": pid,
        "heart_rate": hr,
        "temperature": temp,
        "spo2": spo2,
        "bp_systolic": sys_bp,
        "bp_diastolic": dia_bp,
        "blood_sugar": sugar,
        "respiratory_rate": rr,
        "activity_status": activity,
        "fall_detected": fall,
        "ecg_waveform": sv.generate_ecg(hr),
    }, immediate_alert=bool(fall))
    sv.log_event(
        "ACCESS", pid,
        f"{session['name']} ({session['role']}) recorded manual vitals for {pid}",
        {"user": session["user"], "patient_id": pid, "reading_id": rid, "ts": sv.now()},
    )
    return jsonify(ok=True, id=rid)


@bp.route("/api/patients/<pid>/thresholds", methods=["PUT"])
@login_required("Admin", "Doctor")
def update_thresholds(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    existing = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not existing:
        return jsonify(error="patient not found"), 404
    d = request.get_json(silent=True) or {}
    try:
        vals = {
            "hr_min": int(d.get("hr_min", existing["hr_min"] or 60)),
            "hr_max": int(d.get("hr_max", existing["hr_max"] or 100)),
            "spo2_min": int(d.get("spo2_min", existing["spo2_min"] or 95)),
            "bp_sys_max": int(d.get("bp_sys_max", existing["bp_sys_max"] or 129)),
            "temp_min": round(float(d.get("temp_min", existing["temp_min"] or 36.1)), 1),
            "temp_max": round(float(d.get("temp_max", existing["temp_max"] or 37.5)), 1),
            "sugar_max": round(float(d.get("sugar_max", existing["sugar_max"] or 140.0)), 1),
            "rr_min": int(d.get("rr_min", existing["rr_min"] or 12)),
            "rr_max": int(d.get("rr_max", existing["rr_max"] or 20)),
        }
    except (TypeError, ValueError):
        return jsonify(error="invalid numeric threshold"), 400

    db.q(
        "UPDATE patients SET hr_min=?, hr_max=?, spo2_min=?, bp_sys_max=?, temp_min=?, temp_max=?, sugar_max=?, rr_min=?, rr_max=? WHERE id=?",
        (*vals.values(), pid),
        commit=True,
    )
    sv.log_event(
        "ACCESS", pid,
        f"{session['name']} updated alert thresholds for {pid}",
        {"user": session["user"], "patient_id": pid, "thresholds": vals, "ts": sv.now()},
    )
    return jsonify(ok=True, thresholds=vals)


@bp.route("/api/patients/<pid>/medical-history", methods=["GET", "POST"])
@login_required()
def patient_medical_history(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    if not db.q("SELECT 1 FROM patients WHERE id=?", (pid,), one=True):
        return jsonify(error="patient not found"), 404
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        entry_type = str(d.get("entry_type", "Progress Note")).strip() or "Progress Note"
        title = str(d.get("title", "")).strip()
        details = str(d.get("details", "")).strip()
        entry_date = str(d.get("entry_date") or sv.now()[:10]).strip()
        if not title:
            return jsonify(error="title is required"), 400
        ts = sv.now()
        hid = db.q(
            "INSERT INTO medical_history(patient_id,entry_type,title,details,recorded_by,role,entry_date,created_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (pid, entry_type, title, details, session["name"], session["role"], entry_date, ts),
            commit=True,
        )
        sv.log_event(
            "ACCESS", pid,
            f"{session['name']} ({session['role']}) added {entry_type} to {pid} history: {title}",
            {"user": session["user"], "patient_id": pid, "history_id": hid, "entry_type": entry_type, "title": title, "ts": ts},
            ref=hid,
        )
        sv.publish_event("history", {"patient_id": pid, "id": hid})
        return jsonify(ok=True, id=hid)
    rows = db.q("SELECT * FROM medical_history WHERE patient_id=? ORDER BY entry_date DESC, id DESC LIMIT 100", (pid,))
    return jsonify([dict(r) for r in rows])


@bp.route("/api/patients/<pid>/notes", methods=["GET", "POST"])
@login_required()
def patient_notes(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        note = str(d.get("note", "")).strip()
        if not note:
            return jsonify(error="note text required"), 400
        ts = sv.now()
        nid = db.q(
            "INSERT INTO patient_notes(patient_id,author,role,note,ts) VALUES(?,?,?,?,?)",
            (pid, session["name"], session["role"], note, ts),
            commit=True,
        )
        sv.log_event(
            "ACCESS", pid,
            f"{session['name']} ({session['role']}) added clinical note #{nid} for {pid}",
            {"user": session["user"], "patient_id": pid, "note_id": nid, "note": note, "ts": ts},
            ref=nid,
        )
        sv.publish_event("note", {"patient_id": pid, "id": nid})
        return jsonify(ok=True, id=nid)
    rows = db.q("SELECT * FROM patient_notes WHERE patient_id=? ORDER BY id DESC LIMIT 30", (pid,))
    return jsonify([dict(r) for r in rows])


@bp.route("/api/patients/<pid>/history")
@login_required()
def history(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    patient = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not patient:
        return jsonify(error="patient not found"), 404
    sv.log_event("ACCESS", pid, f"{session['name']} ({session['role']}) accessed {pid} data",
                 {"user": session["user"], "patient": pid, "ts": sv.now()})
    rows = [_row_to_reading(r) for r in db.q("SELECT * FROM readings WHERE patient_id=? ORDER BY id DESC LIMIT 50", (pid,))]
    notes = [dict(n) for n in db.q("SELECT * FROM patient_notes WHERE patient_id=? ORDER BY id DESC LIMIT 20", (pid,))]
    med_hist = [dict(h) for h in db.q("SELECT * FROM medical_history WHERE patient_id=? ORDER BY entry_date DESC, id DESC LIMIT 50", (pid,))]
    shifts = [
        dict(s) for s in db.q(
            "SELECT s.*, u.full_name, u.role FROM shifts s JOIN users u ON u.username=s.username "
            "WHERE s.patient_id=? ORDER BY s.shift_date DESC, s.id DESC LIMIT 20",
            (pid,),
        )
    ]
    alerts_list = [dict(a) for a in db.q("SELECT * FROM alerts WHERE patient_id=? ORDER BY id DESC LIMIT 20", (pid,))]
    assigned_staff = [
        dict(u) for u in db.q(
            "SELECT u.username, u.full_name, u.role FROM assignments a JOIN users u ON u.username=a.username "
            "WHERE a.patient_id=? AND COALESCE(u.active,1)=1 ORDER BY u.role, u.full_name",
            (pid,),
        )
    ]
    return jsonify(patient=dict(patient), readings=rows, notes=notes, medical_history=med_hist, shifts=shifts, alerts=alerts_list, assigned_staff=assigned_staff)


@bp.route("/api/patients/<pid>/export")
@login_required()
def export_csv(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    p = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not p:
        return jsonify(error="patient not found"), 404
    rows = db.q("SELECT * FROM readings WHERE patient_id=? ORDER BY id DESC LIMIT 500", (pid,))
    sv.log_event("ACCESS", pid, f"{session['name']} ({session['role']}) exported CSV report for {pid}",
                 {"user": session["user"], "patient_id": pid, "action": "export_csv", "ts": sv.now()})

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Patient ID", p["id"], "Name", p["name"], "Age", p["age"], "Gender", p["gender"], "Blood Group", p["blood_group"], "Admission Status", p["admission_status"]])
    w.writerow(["Allergies", p["allergies"], "Diagnoses", p["diagnoses"], "Medications", p["medications"]])
    w.writerow([])
    w.writerow(["Timestamp", "Heart Rate (bpm)", "BP Systolic", "BP Diastolic", "SpO2 (%)", "Glucose (mg/dL)", "Temp (C)", "Resp Rate", "Activity", "Fall", "NEWS2 Score", "NEWS2 Risk", "Status"])
    for r in rows:
        w.writerow([r["ts"], r["heart_rate"], r["bp_systolic"], r["bp_diastolic"], r["spo2"], r["blood_sugar"],
                    r["temperature"], r["respiratory_rate"], r["activity_status"], r["fall_detected"],
                    r["news2_score"], r["news2_risk"], r["status"]])

    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=patient_{pid}_report.csv"},
    )


@bp.route("/api/shifts", methods=["GET", "POST"])
@login_required()
def shifts():
    if request.method == "POST":
        if session["role"] != "Admin":
            return jsonify(error="forbidden for your role"), 403
        d = request.get_json(silent=True) or {}
        pid = str(d.get("patient_id", "")).strip().upper()
        uname = str(d.get("username", "")).strip()
        shift_type = str(d.get("shift_type", "")).strip()
        shift_date = str(d.get("shift_date") or sv.now()[:10]).strip()
        notes = str(d.get("notes", "")).strip()

        if not pid or not uname or not shift_type:
            return jsonify(error="patient, staff user, and shift type are required"), 400
        if not db.q("SELECT 1 FROM patients WHERE id=?", (pid,), one=True):
            return jsonify(error=f"unknown patient {pid}"), 400
        staff = db.q("SELECT username, full_name, role, active FROM users WHERE username=?", (uname,), one=True)
        if not staff or not staff["active"]:
            return jsonify(error=f"active staff user {uname} not found"), 400

        ts = sv.now()
        sid = db.q(
            "INSERT INTO shifts(patient_id,username,shift_type,shift_date,notes,assigned_by,created_at) VALUES(?,?,?,?,?,?,?)",
            (pid, uname, shift_type, shift_date, notes, session["user"], ts),
            commit=True,
        )
        # Ensure assigned staff member can view this patient
        db.q("INSERT OR IGNORE INTO assignments VALUES(?,?)", (uname, pid), commit=True)
        sv.log_event(
            "ACCESS", pid,
            f"{session['name']} assigned {staff['full_name']} ({staff['role']}) {shift_type} shift on {shift_date} for {pid}",
            {"admin": session["user"], "patient_id": pid, "username": uname, "shift_type": shift_type, "shift_date": shift_date, "ts": ts},
        )
        sv.publish_event("shift", {"patient_id": pid, "username": uname})
        return jsonify(ok=True, id=sid)

    ids = my_ids()
    if session["role"] == "Admin":
        rows = db.q(
            "SELECT s.*, p.name AS patient_name, u.full_name, u.role "
            "FROM shifts s JOIN patients p ON p.id=s.patient_id JOIN users u ON u.username=s.username "
            "ORDER BY s.shift_date DESC, s.id DESC LIMIT 100"
        )
    else:
        if not ids:
            return jsonify([])
        rows = db.q(
            f"SELECT s.*, p.name AS patient_name, u.full_name, u.role "
            f"FROM shifts s JOIN patients p ON p.id=s.patient_id JOIN users u ON u.username=s.username "
            f"WHERE s.patient_id IN ({marks(ids)}) OR s.username=? "
            f"ORDER BY s.shift_date DESC, s.id DESC LIMIT 100",
            ids + [session["user"]],
        )
    return jsonify([dict(r) for r in rows])


@bp.route("/api/shifts/<int:sid>", methods=["DELETE"])
@login_required("Admin")
def delete_shift(sid):
    s = db.q("SELECT * FROM shifts WHERE id=?", (sid,), one=True)
    if not s:
        return jsonify(error="shift not found"), 404
    db.q("DELETE FROM shifts WHERE id=?", (sid,), commit=True)
    sv.log_event("ACCESS", s["patient_id"], f"{session['name']} removed shift #{sid} for {s['username']}", {"admin": session["user"], "shift_id": sid, "ts": sv.now()})
    return jsonify(ok=True)


@bp.route("/api/alerts")
@login_required()
def alerts():
    ids = my_ids()
    if not ids:
        return jsonify([])
    return jsonify([dict(r) for r in db.q(f"SELECT * FROM alerts WHERE patient_id IN ({marks(ids)}) ORDER BY id DESC LIMIT 40", ids)])


@bp.route("/api/alerts/<int:aid>/ack", methods=["POST"])
@login_required("Admin", "Doctor")
def ack(aid):
    a = db.q("SELECT * FROM alerts WHERE id=?", (aid,), one=True)
    if not a:
        return jsonify(error="alert not found"), 404
    if a["patient_id"] not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    db.q("UPDATE alerts SET acknowledged=1 WHERE id=?", (aid,), commit=True)
    sv.log_event("ACCESS", a["patient_id"], f"{session['name']} acknowledged alert #{aid}",
                 {"user": session["user"], "alert_id": aid, "ts": sv.now()})
    sv.publish_event("alert_ack", {"id": aid, "patient_id": a["patient_id"]})
    return jsonify(ok=True)


@bp.route("/api/blockchain/events")
@login_required("Admin")
def events():
    t = request.args.get("type")
    sql, args = "SELECT * FROM chain_events", []
    if t:
        sql, args = sql + " WHERE event_type=?", [t]
    return jsonify([dict(r) for r in db.q(sql + " ORDER BY id DESC LIMIT 60", args)])


@bp.route("/api/blockchain/sync", methods=["POST"])
@login_required("Admin")
def sync_chain():
    anchored = bc.sync_pending(limit=50)
    return jsonify(ok=True, anchored=anchored)


@bp.route("/api/blockchain/verify/<int:eid>")
@login_required("Admin")
def verify(eid):
    e = db.q("SELECT * FROM chain_events WHERE id=?", (eid,), one=True)
    if not e:
        return jsonify(error="not found"), 404
    chain = bc.get_event(e["chain_id"]) if e["chain_id"] is not None else None
    if not chain:
        return jsonify(
            status="NOT ANCHORED",
            db_hash=e["data_hash"],
            patient_ref=e["patient_ref"] or bc.patient_ref_hex(e["patient_id"]),
            event_type=e["event_type"],
            patient_id=e["patient_id"],
            description=e["description"],
        )

    local = e["data_hash"]
    missing = False
    if e["event_type"] == "DATA":
        r = db.q("SELECT * FROM readings WHERE id=?", (e["ref_id"],), one=True)
        if not r:
            missing = True
        else:
            local = bc.sha(sv.reading_payload(r))
    elif e["event_type"] == "ALERT" and e["ref_id"] is not None:
        a = db.q("SELECT * FROM alerts WHERE id=?", (e["ref_id"],), one=True)
        if not a:
            missing = True
        else:
            local = bc.sha({"patient_id": a["patient_id"], "message": a["message"], "timestamp": a["ts"]})

    expected_pref = bc.patient_ref_hex(e["patient_id"])
    if missing:
        status = "TAMPERED"
    elif chain["dataHash"] == local and chain["eventType"] == e["event_type"] and chain["patientRef"] == expected_pref:
        status = "VERIFIED"
    else:
        status = "TAMPERED"

    return jsonify(
        status=status,
        chain_hash=chain["dataHash"],
        db_hash=local,
        chain_patient_ref=chain["patientRef"],
        expected_patient_ref=expected_pref,
        tx=e["tx_hash"],
        chain_id=e["chain_id"],
        performed_by=chain["performedBy"],
        chain_timestamp=chain["timestamp"],
        event_type=e["event_type"],
        patient_id=e["patient_id"],
        description=e["description"],
        missing_record=missing,
    )


@bp.route("/api/demo/tamper/<int:rid>", methods=["POST"])
@login_required("Admin")
def tamper(rid):
    if os.getenv("DEMO_MODE", "1") != "1":
        return jsonify(error="demo tamper disabled"), 403
    r = db.q("SELECT id FROM readings WHERE id=?", (rid,), one=True)
    if not r:
        return jsonify(error="reading not found"), 404
    db.q("UPDATE readings SET heart_rate=heart_rate+40, spo2=MAX(70, COALESCE(spo2,98)-12) WHERE id=?", (rid,), commit=True)
    return jsonify(ok=True)


@bp.route("/api/demo/pulse/<pid>", methods=["POST"])
@login_required("Admin", "Doctor")
def demo_pulse(pid):
    pid = pid.strip().upper()
    if pid not in my_ids():
        return jsonify(error="not assigned to this patient"), 403
    p = db.q("SELECT admission_status FROM patients WHERE id=?", (pid,), one=True)
    if p and (p["admission_status"] or "Admitted") == "Discharged":
        return jsonify(error="patient is discharged"), 400
    d = request.get_json(silent=True) or {}
    mode = d.get("mode", "spike")
    if mode == "normal":
        hr, temp, spo2 = random.randint(68, 86), round(random.uniform(36.4, 37.1), 1), random.randint(96, 99)
        sys_bp, dia_bp, sugar, rr = random.randint(110, 124), random.randint(70, 80), round(random.uniform(88, 118), 1), random.randint(14, 18)
        activity, fall = random.choice(["Resting", "Walking"]), 0
    elif mode == "fall":
        hr, temp, spo2 = random.randint(118, 138), round(random.uniform(37.2, 38.0), 1), random.randint(86, 91)
        sys_bp, dia_bp, sugar, rr = random.randint(145, 168), random.randint(90, 104), round(random.uniform(135, 195), 1), random.randint(24, 30)
        activity, fall = "Fall Detected", 1
    else:
        hr, temp, spo2 = random.randint(112, 134), round(random.uniform(38.0, 39.2), 1), random.randint(89, 94)
        sys_bp, dia_bp, sugar, rr = random.randint(148, 172), random.randint(92, 106), round(random.uniform(185, 265), 1), random.randint(22, 29)
        activity, fall = "Active", 0

    rid = sv.ingest({
        "patient_id": pid,
        "heart_rate": hr,
        "temperature": temp,
        "spo2": spo2,
        "bp_systolic": sys_bp,
        "bp_diastolic": dia_bp,
        "blood_sugar": sugar,
        "respiratory_rate": rr,
        "activity_status": activity,
        "fall_detected": fall,
        "ecg_waveform": sv.generate_ecg(hr),
    }, immediate_alert=(mode != "normal"))
    return jsonify(ok=True, id=rid, heart_rate=hr, temperature=temp, spo2=spo2, bp=f"{sys_bp}/{dia_bp}", blood_sugar=sugar, respiratory_rate=rr, activity=activity)


def _validate_patient_list(patients):
    if not isinstance(patients, list):
        raise ValueError("patients must be a list of IDs")
    valid_pids = {r["id"] for r in db.q("SELECT id FROM patients")}
    clean = []
    for pid in patients:
        p = str(pid).strip().upper()
        if p and p not in valid_pids:
            raise ValueError(f"unknown patient ID: {p}")
        if p and p not in clean:
            clean.append(p)
    return clean


@bp.route("/api/registrations", methods=["GET"])
@login_required("Admin")
def list_registrations():
    rows = db.q(
        "SELECT id, username, full_name, role, status, requested_at, reviewed_by, reviewed_at "
        "FROM registration_requests ORDER BY CASE WHEN status='pending' THEN 0 ELSE 1 END, id DESC LIMIT 50"
    )
    return jsonify([dict(r) for r in rows])


@bp.route("/api/registrations/<int:req_id>/approve", methods=["POST"])
@login_required("Admin")
def approve_registration(req_id):
    req = db.q("SELECT * FROM registration_requests WHERE id=?", (req_id,), one=True)
    if not req:
        return jsonify(error="registration request not found"), 404
    if req["status"] != "pending":
        return jsonify(error=f"request already {req['status']}"), 400
    d = request.get_json(silent=True) or {}
    try:
        clean_pids = _validate_patient_list(d.get("patients", []))
    except ValueError as e:
        return jsonify(error=str(e)), 400

    try:
        db.q(
            "INSERT INTO users(username,password_hash,full_name,role,active) VALUES(?,?,?,?,1)",
            (req["username"], req["password_hash"], req["full_name"], req["role"]),
            commit=True,
        )
    except sqlite3.IntegrityError:
        return jsonify(error="username already exists in users"), 400

    for pid in clean_pids:
        db.q("INSERT OR IGNORE INTO assignments VALUES(?,?)", (req["username"], pid), commit=True)

    ts = sv.now()
    db.q(
        "UPDATE registration_requests SET status='approved', reviewed_by=?, reviewed_at=? WHERE id=?",
        (session["user"], ts, req_id),
        commit=True,
    )
    sv.log_event(
        "ACCESS", "-",
        f"{session['name']} verified & approved account {req['username']} ({req['role']})",
        {"admin": session["user"], "approved_user": req["username"], "role": req["role"], "patients": clean_pids, "ts": ts},
    )
    return jsonify(ok=True, username=req["username"])


@bp.route("/api/registrations/<int:req_id>/reject", methods=["POST"])
@login_required("Admin")
def reject_registration(req_id):
    req = db.q("SELECT * FROM registration_requests WHERE id=?", (req_id,), one=True)
    if not req:
        return jsonify(error="registration request not found"), 404
    if req["status"] != "pending":
        return jsonify(error=f"request already {req['status']}"), 400
    ts = sv.now()
    db.q(
        "UPDATE registration_requests SET status='rejected', reviewed_by=?, reviewed_at=? WHERE id=?",
        (session["user"], ts, req_id),
        commit=True,
    )
    sv.log_event(
        "ACCESS", "-",
        f"{session['name']} rejected account request {req['username']} ({req['role']})",
        {"admin": session["user"], "rejected_user": req["username"], "ts": ts},
    )
    return jsonify(ok=True)


@bp.route("/api/users", methods=["GET", "POST"])
@login_required("Admin")
def users():
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        uname = str(d.get("username", "")).strip()
        pwd = str(d.get("password", ""))
        role = d.get("role")
        if not uname or not pwd or role not in ("Admin", "Doctor", "Nurse"):
            return jsonify(error="username, password and a valid role are required"), 400
        try:
            clean_pids = _validate_patient_list(d.get("patients", []))
        except ValueError as e:
            return jsonify(error=str(e)), 400
        try:
            db.q("INSERT INTO users(username,password_hash,full_name,role,active) VALUES(?,?,?,?,1)",
                 (uname, generate_password_hash(pwd), str(d.get("full_name") or uname).strip(), role), commit=True)
        except sqlite3.IntegrityError:
            return jsonify(error="username already exists"), 400
        for pid in clean_pids:
            db.q("INSERT OR IGNORE INTO assignments VALUES(?,?)", (uname, pid), commit=True)
        sv.log_event("ACCESS", "-", f"{session['name']} created user {uname} ({role})",
                     {"admin": session["user"], "new_user": uname, "ts": sv.now()})
        return jsonify(ok=True)
    rows = db.q("SELECT u.username, u.full_name, u.role, COALESCE(u.active, 1) AS active, "
                "(SELECT group_concat(patient_id) FROM assignments a WHERE a.username=u.username) patients FROM users u")
    return jsonify([dict(r) for r in rows])


@bp.route("/api/users/<uname>", methods=["PUT"])
@login_required("Admin")
def update_user(uname):
    uname = uname.strip()
    existing = db.q("SELECT * FROM users WHERE username=?", (uname,), one=True)
    if not existing:
        return jsonify(error="user not found"), 404
    d = request.get_json(silent=True) or {}

    role = d.get("role", existing["role"])
    if role not in ("Admin", "Doctor", "Nurse"):
        return jsonify(error="invalid role"), 400

    active = int(bool(d.get("active", existing["active"])))
    if uname == session["user"] and not active:
        return jsonify(error="cannot deactivate your own account"), 400

    full_name = str(d.get("full_name", existing["full_name"])).strip() or existing["full_name"]
    pwd_hash = existing["password_hash"]
    if d.get("password"):
        pwd_hash = generate_password_hash(str(d["password"]))

    if "patients" in d:
        try:
            clean_pids = _validate_patient_list(d["patients"])
        except ValueError as e:
            return jsonify(error=str(e)), 400
        db.q("DELETE FROM assignments WHERE username=?", (uname,), commit=True)
        for pid in clean_pids:
            db.q("INSERT OR IGNORE INTO assignments VALUES(?,?)", (uname, pid), commit=True)

    db.q(
        "UPDATE users SET full_name=?, role=?, active=?, password_hash=? WHERE username=?",
        (full_name, role, active, pwd_hash, uname),
        commit=True,
    )
    sv.log_event(
        "ACCESS", "-",
        f"{session['name']} updated staff account {uname} ({role}, active={active})",
        {"admin": session["user"], "target_user": uname, "role": role, "active": active, "ts": sv.now()},
    )
    return jsonify(ok=True)
