import os, sqlite3
from werkzeug.security import generate_password_hash

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "mediledger.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    username TEXT PRIMARY KEY,
    password_hash TEXT,
    full_name TEXT,
    role TEXT,
    active INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS patients(
    id TEXT PRIMARY KEY,
    name TEXT,
    age INTEGER,
    gender TEXT,
    blood_group TEXT,
    allergies TEXT,
    diagnoses TEXT,
    medications TEXT,
    hr_min INTEGER DEFAULT 60,
    hr_max INTEGER DEFAULT 100,
    spo2_min INTEGER DEFAULT 95,
    bp_sys_max INTEGER DEFAULT 129,
    temp_min REAL DEFAULT 36.1,
    temp_max REAL DEFAULT 37.5,
    sugar_max REAL DEFAULT 140.0,
    rr_min INTEGER DEFAULT 12,
    rr_max INTEGER DEFAULT 20,
    admission_status TEXT DEFAULT 'Admitted',
    admitted_at TEXT,
    discharged_at TEXT,
    discharge_summary TEXT,
    discharged_by TEXT
);
CREATE TABLE IF NOT EXISTS assignments(
    username TEXT,
    patient_id TEXT,
    PRIMARY KEY(username, patient_id)
);
CREATE TABLE IF NOT EXISTS shifts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL,
    username TEXT NOT NULL,
    shift_type TEXT NOT NULL,
    shift_date TEXT NOT NULL,
    notes TEXT,
    assigned_by TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS medical_history(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT NOT NULL,
    entry_type TEXT NOT NULL,
    title TEXT NOT NULL,
    details TEXT,
    recorded_by TEXT,
    role TEXT,
    entry_date TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS readings(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT,
    heart_rate INTEGER,
    temperature REAL,
    spo2 INTEGER,
    bp_systolic INTEGER,
    bp_diastolic INTEGER,
    blood_sugar REAL,
    respiratory_rate INTEGER,
    activity_status TEXT,
    fall_detected INTEGER DEFAULT 0,
    ecg_waveform TEXT,
    news2_score INTEGER DEFAULT 0,
    news2_risk TEXT DEFAULT 'Low',
    status TEXT,
    ts TEXT
);
CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT,
    message TEXT,
    ts TEXT,
    acknowledged INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS patient_notes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id TEXT,
    author TEXT,
    role TEXT,
    note TEXT,
    ts TEXT
);
CREATE TABLE IF NOT EXISTS registration_requests(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    full_name TEXT NOT NULL,
    role TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    requested_at TEXT,
    reviewed_by TEXT,
    reviewed_at TEXT
);
CREATE TABLE IF NOT EXISTS chain_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT,
    patient_id TEXT,
    patient_ref TEXT,
    description TEXT,
    data_hash TEXT,
    tx_hash TEXT,
    chain_id INTEGER,
    ref_id INTEGER,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_readings_pid_id ON readings(patient_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts);
CREATE INDEX IF NOT EXISTS idx_alerts_pid_ack ON alerts(patient_id, acknowledged);
CREATE INDEX IF NOT EXISTS idx_notes_pid ON patient_notes(patient_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_history_pid ON medical_history(patient_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_shifts_pid ON shifts(patient_id, shift_date);
CREATE INDEX IF NOT EXISTS idx_chain_type ON chain_events(event_type, id DESC);
CREATE INDEX IF NOT EXISTS idx_chain_pending ON chain_events(tx_hash) WHERE tx_hash IS NULL;
"""

MIGRATIONS = {
    "users": [
        ("active", "INTEGER DEFAULT 1"),
    ],
    "patients": [
        ("age", "INTEGER"),
        ("gender", "TEXT"),
        ("blood_group", "TEXT"),
        ("allergies", "TEXT"),
        ("diagnoses", "TEXT"),
        ("medications", "TEXT"),
        ("hr_min", "INTEGER DEFAULT 60"),
        ("hr_max", "INTEGER DEFAULT 100"),
        ("spo2_min", "INTEGER DEFAULT 95"),
        ("bp_sys_max", "INTEGER DEFAULT 129"),
        ("temp_min", "REAL DEFAULT 36.1"),
        ("temp_max", "REAL DEFAULT 37.5"),
        ("sugar_max", "REAL DEFAULT 140.0"),
        ("rr_min", "INTEGER DEFAULT 12"),
        ("rr_max", "INTEGER DEFAULT 20"),
        ("admission_status", "TEXT DEFAULT 'Admitted'"),
        ("admitted_at", "TEXT"),
        ("discharged_at", "TEXT"),
        ("discharge_summary", "TEXT"),
        ("discharged_by", "TEXT"),
    ],
    "readings": [
        ("spo2", "INTEGER"),
        ("bp_systolic", "INTEGER"),
        ("bp_diastolic", "INTEGER"),
        ("blood_sugar", "REAL"),
        ("respiratory_rate", "INTEGER"),
        ("activity_status", "TEXT"),
        ("fall_detected", "INTEGER DEFAULT 0"),
        ("ecg_waveform", "TEXT"),
        ("news2_score", "INTEGER DEFAULT 0"),
        ("news2_risk", "TEXT DEFAULT 'Low'"),
    ],
    "chain_events": [
        ("patient_ref", "TEXT"),
    ],
}


def q(sql, args=(), one=False, commit=False):
    """Run one query on a fresh connection (safe across Flask, MQTT, and chain worker threads)."""
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        cur = c.execute(sql, args)
        if commit:
            c.commit()
            return cur.lastrowid
        rows = cur.fetchall()
        return (rows[0] if rows else None) if one else rows
    finally:
        c.close()


def _migrate_columns(c):
    for table, cols in MIGRATIONS.items():
        existing = {row[1] for row in c.execute(f"PRAGMA table_info({table})").fetchall()}
        for col, col_type in cols:
            if col not in existing:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")


def init_db():
    c = sqlite3.connect(DB_PATH, timeout=30)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        c.executescript(SCHEMA)
        _migrate_columns(c)
        if not c.execute("SELECT 1 FROM users").fetchone():
            users = [
                ("admin", "admin123", "Admin User", "Admin", 1),
                ("doctor1", "doc123", "Dr. Rahul", "Doctor", 1),
                ("nurse1", "nurse123", "Nurse Priya", "Nurse", 1),
            ]
            for u, p, n, r, a in users:
                c.execute("INSERT INTO users VALUES(?,?,?,?,?)", (u, generate_password_hash(p), n, r, a))
            patients = [
                ("P001", "Rohan", 54, "Male", "O+", "Penicillin", "Hypertension, Type 2 Diabetes", "Metformin 500mg, Amlodipine 5mg", 60, 100, 95, 135, 36.1, 37.5, 160.0, 12, 20, "Admitted", "2026-12-01 09:00:00"),
                ("P002", "Ananya", 38, "Female", "A+", "None", "Mild Asthma", "Albuterol Inhaler PRN", 60, 100, 95, 129, 36.1, 37.5, 140.0, 12, 20, "Admitted", "2026-12-03 14:30:00"),
                ("P003", "Vikram", 67, "Male", "B+", "Sulfa Drugs, Aspirin", "Atrial Fibrillation, COPD", "Apixaban 5mg, Tiotropium 18mcg", 55, 105, 88, 135, 36.1, 37.5, 140.0, 12, 22, "Admitted", "2026-12-02 11:15:00"),
            ]
            c.executemany(
                "INSERT INTO patients(id,name,age,gender,blood_group,allergies,diagnoses,medications,"
                "hr_min,hr_max,spo2_min,bp_sys_max,temp_min,temp_max,sugar_max,rr_min,rr_max,admission_status,admitted_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                patients,
            )
            for pid in ("P001", "P002", "P003"):
                c.execute("INSERT OR IGNORE INTO assignments VALUES('doctor1',?)", (pid,))
            for pid in ("P001", "P002"):
                c.execute("INSERT OR IGNORE INTO assignments VALUES('nurse1',?)", (pid,))

            hist_seed = [
                ("P001", "Diagnosis", "Hypertension & Type 2 Diabetes", "Long-standing essential hypertension and T2DM managed on oral therapy.", "Dr. Rahul", "Doctor", "2026-12-01", "2026-12-01 09:05:00"),
                ("P001", "Medication", "Metformin 500mg BD + Amlodipine 5mg OD", "Started inpatient glycemic and BP monitoring.", "Dr. Rahul", "Doctor", "2026-12-01", "2026-12-01 09:10:00"),
                ("P002", "Diagnosis", "Mild Persistent Asthma", "Admitted for nocturnal wheezing and peak flow monitoring.", "Dr. Rahul", "Doctor", "2026-12-03", "2026-12-03 14:40:00"),
                ("P003", "Diagnosis", "Atrial Fibrillation & COPD", "Baseline SpO2 target 88-92% due to chronic CO2 retention.", "Dr. Rahul", "Doctor", "2026-12-02", "2026-12-02 11:25:00"),
            ]
            c.executemany(
                "INSERT INTO medical_history(patient_id,entry_type,title,details,recorded_by,role,entry_date,created_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                hist_seed,
            )

            shifts_seed = [
                ("P001", "doctor1", "Morning (06:00-14:00)", "2026-12-06", "Primary ward round", "admin", "2026-12-06 06:00:00"),
                ("P001", "nurse1", "Morning (06:00-14:00)", "2026-12-06", "Vitals & medication pass", "admin", "2026-12-06 06:00:00"),
                ("P002", "doctor1", "Evening (14:00-22:00)", "2026-12-06", "Asthma monitoring", "admin", "2026-12-06 06:00:00"),
                ("P003", "doctor1", "Night (22:00-06:00)", "2026-12-06", "Telemetry & SpO2 watch", "admin", "2026-12-06 06:00:00"),
            ]
            c.executemany(
                "INSERT INTO shifts(patient_id,username,shift_type,shift_date,notes,assigned_by,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                shifts_seed,
            )
        c.commit()
    finally:
        c.close()
