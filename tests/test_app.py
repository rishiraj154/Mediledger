import os
import re
import sys
import time

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(ROOT, "backend"))
sys.path.insert(0, os.path.join(ROOT, "sensors"))

from app import create_app, blockchain as bc, database as db, services as sv


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db.DB_PATH = str(tmp_path / "test_mediledger.db")
    sv._alert_state.clear()
    monkeypatch.setenv("ALERT_MIN_STREAK", "3")
    monkeypatch.setenv("ALERT_MIN_SECONDS", "0.2")
    monkeypatch.setenv("ALERT_COOLDOWN_SECONDS", "30")
    sv.ALERT_MIN_STREAK = 3
    sv.ALERT_MIN_SECONDS = 0.2
    sv.ALERT_COOLDOWN_SECONDS = 30.0
    app = create_app(start_background=False)
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c


def login_as(c, username, password):
    page = c.get("/login").data.decode()
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', page)
    assert m, "missing csrf_token on login form"
    res = c.post("/login", data={"username": username, "password": password, "csrf_token": m.group(1)})
    assert res.status_code == 302
    dash = c.get("/").data.decode()
    m2 = re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', dash)
    assert m2, "missing csrf-token meta on dashboard"
    return {"X-CSRF-Token": m2.group(1)}


def test_rbac_and_idor(client):
    hdrs = login_as(client, "nurse1", "nurse123")
    assert client.get("/api/patients/P001/history").status_code == 200
    # P003 is not assigned to nurse1
    assert client.get("/api/patients/P003/history").status_code == 403
    assert client.get("/api/users").status_code == 403
    assert client.get("/api/blockchain/events").status_code == 403
    assert client.post("/api/demo/pulse/P001", json={"mode": "spike"}, headers=hdrs).status_code == 403


def test_csrf_enforced_and_ingest_uses_api_key(client):
    login_as(client, "admin", "admin123")
    assert client.post("/api/demo/pulse/P001", json={"mode": "spike"}).status_code == 403

    assert client.post("/api/ingest", json={"patient_id": "P001", "heart_rate": 75, "temperature": 36.7}).status_code == 401
    res = client.post(
        "/api/ingest",
        headers={"X-API-Key": "sensor-secret-key"},
        json={"patient_id": "P001", "heart_rate": 75, "temperature": 36.7, "spo2": 98},
    )
    assert res.status_code == 200


def test_news2_and_custom_thresholds(client):
    score_low, risk_low = sv.compute_news2(74, 36.8, 98, 118, 16)
    assert score_low == 0 and risk_low == "Low"

    score_high, risk_high = sv.compute_news2(134, 39.2, 89, 88, 26)
    assert score_high >= 7 and risk_high == "High"

    # P003 (COPD) has seeded spo2_min=88 -> SpO2=89 is Normal unless critical/HR abnormal
    sv.ingest({"patient_id": "P003", "heart_rate": 78, "temperature": 36.8, "spo2": 89, "bp_systolic": 120, "bp_diastolic": 78, "blood_sugar": 105, "respiratory_rate": 16})
    p3 = db.q("SELECT status FROM readings WHERE patient_id='P003' ORDER BY id DESC LIMIT 1", one=True)
    assert p3["status"] == "Normal"

    # Update P001 custom thresholds via API
    hdrs = login_as(client, "doctor1", "doc123")
    r = client.put("/api/patients/P001/thresholds", json={"spo2_min": 92}, headers=hdrs)
    assert r.status_code == 200


def test_sustained_alert_hysteresis_and_cooldown(client):
    login_as(client, "admin", "admin123")
    # Single transient reading does not emit alert
    sv.ingest({"patient_id": "P001", "heart_rate": 115, "temperature": 38.0, "spo2": 93})
    assert len(client.get("/api/alerts").get_json()) == 0

    # Reset via normal reading, then sustain >= 3 abnormal readings over >= 0.2s
    sv.ingest({"patient_id": "P001", "heart_rate": 74, "temperature": 36.7, "spo2": 98})
    sv.ingest({"patient_id": "P001", "heart_rate": 115, "temperature": 38.0, "spo2": 93})
    sv.ingest({"patient_id": "P001", "heart_rate": 117, "temperature": 38.1, "spo2": 93})
    time.sleep(0.25)
    sv.ingest({"patient_id": "P001", "heart_rate": 118, "temperature": 38.2, "spo2": 93})

    alerts = client.get("/api/alerts").get_json()
    assert len(alerts) == 1
    assert "Sustained" in alerts[0]["message"]

    # Cooldown prevents duplicate alert spam
    sv.ingest({"patient_id": "P001", "heart_rate": 119, "temperature": 38.2, "spo2": 93})
    assert len(client.get("/api/alerts").get_json()) == 1


def test_clinical_notes_csv_export_and_staff_update(client):
    hdrs = login_as(client, "admin", "admin123")
    sv.ingest({"patient_id": "P001", "heart_rate": 76, "temperature": 36.8, "spo2": 98})

    assert client.post("/api/patients/P001/notes", json={"note": "Started oral fluids"}, headers=hdrs).status_code == 200
    notes = client.get("/api/patients/P001/notes").get_json()
    assert notes and notes[0]["note"] == "Started oral fluids"

    csv_res = client.get("/api/patients/P001/export")
    assert csv_res.status_code == 200
    assert b"NEWS2 Score" in csv_res.data

    # Deactivate nurse1 and confirm session is invalidated
    assert client.put("/api/users/nurse1", json={"active": False, "patients": ["P001"]}, headers=hdrs).status_code == 200
    nurse_page = client.get("/login").data.decode()
    csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', nurse_page).group(1)
    denied = client.post("/login", data={"username": "nurse1", "password": "nurse123", "csrf_token": csrf})
    assert b"deactivated" in denied.data


def test_blockchain_verify_detects_tampering(client, monkeypatch):
    hdrs = login_as(client, "admin", "admin123")
    rid = sv.ingest({"patient_id": "P001", "heart_rate": 75, "temperature": 36.7, "spo2": 98})
    ev = db.q("SELECT * FROM chain_events WHERE event_type='DATA' AND ref_id=?", (rid,), one=True)
    db.q("UPDATE chain_events SET tx_hash='0xabc', chain_id=0 WHERE id=?", (ev["id"],), commit=True)

    fake_chain = {
        0: {
            "id": 0,
            "eventType": "DATA",
            "patientRef": bc.patient_ref_hex("P001"),
            "dataHash": ev["data_hash"],
            "performedBy": "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
            "timestamp": 1700000000,
        }
    }
    monkeypatch.setattr(bc, "get_event", lambda cid: fake_chain.get(cid))

    v1 = client.get(f"/api/blockchain/verify/{ev['id']}").get_json()
    assert v1["status"] == "VERIFIED"

    assert client.post(f"/api/demo/tamper/{rid}", headers=hdrs).status_code == 200
    v2 = client.get(f"/api/blockchain/verify/{ev['id']}").get_json()
    assert v2["status"] == "TAMPERED"


def test_registration_requires_admin_verification(client):
    reg_page = client.get("/register").data.decode()
    csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', reg_page).group(1)

    # Cannot self-register as Admin
    bad = client.post("/register", data={
        "full_name": "Bad Admin", "username": "eviladmin", "password": "secret", "role": "Admin", "csrf_token": csrf
    })
    assert b"only available for Doctor or Nurse" in bad.data

    # Register as Doctor -> pending only, not yet in users
    ok = client.post("/register", data={
        "full_name": "Dr. Maya", "username": "doctor2", "password": "maya123", "role": "Doctor", "csrf_token": csrf
    })
    assert ok.status_code == 200
    assert b"must verify and approve" in ok.data
    assert db.q("SELECT 1 FROM users WHERE username='doctor2'", one=True) is None

    # Login blocked while pending
    login_page = client.get("/login").data.decode()
    lcsrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page).group(1)
    denied = client.post("/login", data={"username": "doctor2", "password": "maya123", "csrf_token": lcsrf})
    assert b"awaiting admin verification" in denied.data

    # Admin approves request and assigns P001
    hdrs = login_as(client, "admin", "admin123")
    regs = client.get("/api/registrations", headers=hdrs).get_json()
    req_id = regs[0]["id"]
    app_res = client.post(f"/api/registrations/{req_id}/approve", json={"patients": ["P001"]}, headers=hdrs)
    assert app_res.status_code == 200

    # Now doctor2 can log in and see P001 (and not P002)
    doc2_hdrs = login_as(client, "doctor2", "maya123")
    assert doc2_hdrs
    assert client.get("/api/patients/P001/history").status_code == 200
    assert client.get("/api/patients/P002/history").status_code == 403


def test_nurse_and_doctor_manual_patient_updates_and_hidden_chain_ui(client):
    # Nurse can manually update assigned patient profile and record vitals
    nhdrs = login_as(client, "nurse1", "nurse123")
    assert client.put("/api/patients/P001", json={"allergies": "Penicillin, Latex"}, headers=nhdrs).status_code == 200
    assert client.post("/api/patients/P001/vitals", json={
        "heart_rate": 80, "temperature": 36.9, "spo2": 97, "bp_systolic": 122, "bp_diastolic": 78, "blood_sugar": 108, "respiratory_rate": 16
    }, headers=nhdrs).status_code == 200
    # Unassigned patient still blocked for nurse
    assert client.post("/api/patients/P003/vitals", json={"heart_rate": 80, "temperature": 36.9}, headers=nhdrs).status_code == 403

    # Doctor can manually record vitals and edit profile
    dhdrs = login_as(client, "doctor1", "doc123")
    assert client.post("/api/patients/P003/vitals", json={"heart_rate": 82, "temperature": 36.8, "spo2": 90}, headers=dhdrs).status_code == 200

    # Admin dashboard hides Chain Audit UI
    login_as(client, "admin", "admin123")
    dash_res = client.get("/")
    assert "no-store" in dash_res.headers.get("Cache-Control", "")
    html = dash_res.data.decode()
    assert "Chain Audit" not in html
    assert "chain-widget" not in html
    assert client.get("/api/csrf").get_json()["csrf_token"]


def test_patient_creation_staff_assignment_shifts_history_and_discharge(client):
    ahdrs = login_as(client, "admin", "admin123")

    # Admin creates new patient P004 and assigns directly to nurse1
    p4 = client.post("/api/patients", json={
        "id": "P004", "name": "Meera", "age": "31", "gender": "Female", "blood_group": "O+",
        "allergies": "None", "diagnoses": "Pneumonia", "medications": "Azithromycin",
        "staff": ["nurse1"],
    }, headers=ahdrs)
    assert p4.status_code == 200

    # Admin assigns doctor1 shift to P004 (which also grants assignment)
    sh = client.post("/api/shifts", json={
        "patient_id": "P004", "username": "doctor1",
        "shift_type": "Morning (06:00-14:00)", "shift_date": "2026-12-06", "notes": "Morning chest check",
    }, headers=ahdrs)
    assert sh.status_code == 200
    shift_id = sh.get_json()["id"]
    assert any(s["patient_id"] == "P004" and s["username"] == "doctor1" for s in client.get("/api/shifts").get_json())

    # Doctor sees P004 medical history and adds a new entry
    dhdrs = login_as(client, "doctor1", "doc123")
    add_mh = client.post("/api/patients/P004/medical-history", json={
        "entry_type": "Lab / Imaging", "title": "Chest X-Ray", "details": "Mild right lower lobe opacity", "entry_date": "2026-12-06",
    }, headers=dhdrs)
    assert add_mh.status_code == 200
    hist = client.get("/api/patients/P004/history").get_json()
    assert any(h["title"] == "Chest X-Ray" for h in hist["medical_history"])

    # Doctor discharges P004 from hospital
    dis = client.post("/api/patients/P004/discharge", json={"discharge_summary": "Afebrile 48h, discharge home"}, headers=dhdrs)
    assert dis.status_code == 200

    # Sensor ingest skips discharged patient cleanly
    ing = client.post(
        "/api/ingest",
        headers={"X-API-Key": "sensor-secret-key"},
        json={"patient_id": "P004", "heart_rate": 88, "temperature": 37.0},
    )
    assert ing.status_code == 200 and ing.get_json().get("skipped") is True

    # Re-admit works and admin can remove shift
    assert client.post("/api/patients/P004/readmit", headers=dhdrs).status_code == 200
    ahdrs = login_as(client, "admin", "admin123")
    assert client.delete(f"/api/shifts/{shift_id}", headers=ahdrs).status_code == 200


def test_persistent_db_active_staff_and_simulator_patients(tmp_path):
    db_file = str(tmp_path / "persistent.db")
    db.DB_PATH = db_file
    app1 = create_app(start_background=False)
    with app1.test_client() as c1:
        ahdrs = login_as(c1, "admin", "admin123")
        assert c1.post("/api/users", json={
            "username": "doc_new", "password": "pw12", "full_name": "Dr. New", "role": "Doctor", "patients": []
        }, headers=ahdrs).status_code == 200
        assert c1.post("/api/patients", json={"id": "P005", "name": "Kiran"}, headers=ahdrs).status_code == 200
        assert c1.put("/api/patients/P005/staff", json={"staff": ["doc_new", "nurse1"]}, headers=ahdrs).status_code == 200

        staff = c1.get("/api/staff/active").get_json()
        assert any(s["username"] == "doc_new" and s["role"] == "Doctor" for s in staff)
        assert any(s["username"] == "nurse1" and s["role"] == "Nurse" for s in staff)

        sim_pts = c1.get("/api/ingest/patients", headers={"X-API-Key": "sensor-secret-key"}).get_json()["patients"]
        assert "P005" in sim_pts

    # Simulate app restart against same DB file -> data persists
    app2 = create_app(start_background=False)
    with app2.test_client() as c2:
        login_as(c2, "doc_new", "pw12")
        live = c2.get("/api/live").get_json()
        assert [p["id"] for p in live] == ["P005"]
