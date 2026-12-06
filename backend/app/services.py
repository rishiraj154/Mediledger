import json, math, os, queue, random, threading, time
from datetime import datetime
from . import database as db, blockchain as bc

ALERT_MIN_STREAK = int(os.getenv("ALERT_MIN_STREAK", "3"))
ALERT_MIN_SECONDS = float(os.getenv("ALERT_MIN_SECONDS", "8"))
ALERT_COOLDOWN_SECONDS = float(os.getenv("ALERT_COOLDOWN_SECONDS", "60"))

_alert_lock = threading.Lock()
_alert_state = {}

_sse_lock = threading.Lock()
_sse_clients = set()


def subscribe_events():
    q = queue.Queue(maxsize=32)
    with _sse_lock:
        _sse_clients.add(q)
    return q


def unsubscribe_events(q):
    with _sse_lock:
        _sse_clients.discard(q)


def publish_event(event_name, data=None):
    msg = {"event": event_name, "data": data or {}}
    with _sse_lock:
        for q in list(_sse_clients):
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def generate_ecg(heart_rate, samples=48):
    """Generate a synthetic PQRST ECG trace (in mV) scaled gently by heart rate."""
    cycles = max(1.0, heart_rate / 65.0)
    out = []
    for i in range(samples):
        phase = ((i / samples) * cycles) % 1.0
        v = random.uniform(-0.025, 0.025)
        v += 0.14 * math.exp(-((phase - 0.16) / 0.035) ** 2)
        v -= 0.16 * math.exp(-((phase - 0.32) / 0.014) ** 2)
        v += 1.15 * math.exp(-((phase - 0.36) / 0.016) ** 2)
        v -= 0.28 * math.exp(-((phase - 0.40) / 0.016) ** 2)
        v += 0.28 * math.exp(-((phase - 0.60) / 0.055) ** 2)
        out.append(round(v, 3))
    return out


def _clean_ecg(raw, hr):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = None
    if isinstance(raw, list) and raw:
        vals = [round(float(x), 3) for x in raw[:64]]
    else:
        vals = generate_ecg(hr)
    return json.dumps(vals)


def compute_news2(hr, temp, spo2, sys_bp, rr):
    """Compute Royal College of Physicians NEWS2 score & clinical risk band."""
    scores = []

    # Respiratory rate
    if rr <= 8 or rr >= 25:
        scores.append(3)
    elif rr >= 21:
        scores.append(2)
    elif rr <= 11:
        scores.append(1)
    else:
        scores.append(0)

    # SpO2 (Scale 1)
    if spo2 <= 91:
        scores.append(3)
    elif spo2 <= 93:
        scores.append(2)
    elif spo2 <= 95:
        scores.append(1)
    else:
        scores.append(0)

    # Systolic BP
    if sys_bp <= 90 or sys_bp >= 220:
        scores.append(3)
    elif sys_bp <= 100:
        scores.append(2)
    elif sys_bp <= 110:
        scores.append(1)
    else:
        scores.append(0)

    # Heart rate
    if hr <= 40 or hr >= 131:
        scores.append(3)
    elif hr >= 111:
        scores.append(2)
    elif hr <= 50 or hr >= 91:
        scores.append(1)
    else:
        scores.append(0)

    # Temperature
    if temp <= 35.0:
        scores.append(3)
    elif temp >= 39.1:
        scores.append(2)
    elif temp <= 36.0 or temp >= 38.1:
        scores.append(1)
    else:
        scores.append(0)

    total = sum(scores)
    if total >= 7:
        risk = "High"
    elif total >= 5:
        risk = "Medium"
    elif 3 in scores:
        risk = "Low-Medium"
    else:
        risk = "Low"
    return total, risk


def reading_payload(r):
    return {
        "patient_id": str(r["patient_id"]),
        "heart_rate": int(r["heart_rate"]),
        "temperature": float(r["temperature"]),
        "spo2": int(r["spo2"] if r["spo2"] is not None else 98),
        "bp_systolic": int(r["bp_systolic"] if r["bp_systolic"] is not None else 120),
        "bp_diastolic": int(r["bp_diastolic"] if r["bp_diastolic"] is not None else 80),
        "blood_sugar": float(r["blood_sugar"] if r["blood_sugar"] is not None else 100.0),
        "respiratory_rate": int(r["respiratory_rate"] if r["respiratory_rate"] is not None else 16),
        "activity_status": str(r["activity_status"] or "Resting"),
        "fall_detected": int(r["fall_detected"] or 0),
        "ecg_waveform": str(r["ecg_waveform"] or "[]"),
        "news2_score": int(r["news2_score"] if r["news2_score"] is not None else 0),
        "news2_risk": str(r["news2_risk"] or "Low"),
        "status": str(r["status"]),
        "timestamp": str(r["ts"]),
    }


def evaluate_vitals(hr, temp, spo2, sys_bp, dia_bp, sugar, rr, fall, thresholds=None):
    """Evaluate vitals against patient-specific thresholds and critical safety bounds."""
    t = thresholds or {}
    hr_min = int(t.get("hr_min") or 60)
    hr_max = int(t.get("hr_max") or 100)
    spo2_min = int(t.get("spo2_min") or 95)
    bp_sys_max = int(t.get("bp_sys_max") or 129)
    temp_min = float(t.get("temp_min") or 36.1)
    temp_max = float(t.get("temp_max") or 37.5)
    sugar_max = float(t.get("sugar_max") or 140.0)
    rr_min = int(t.get("rr_min") or 12)
    rr_max = int(t.get("rr_max") or 20)

    reasons = []
    critical = False

    if fall:
        reasons.append("FALL DETECTED")
        critical = True
    if hr < 50 or hr > 130:
        reasons.append(f"Critical HR {hr} bpm")
        critical = True
    elif hr < hr_min or hr > hr_max:
        reasons.append(f"HR {hr} bpm")

    if temp <= 35.0 or temp >= 39.0:
        reasons.append(f"Critical Temp {temp} C")
        critical = True
    elif temp < temp_min or temp > temp_max:
        reasons.append(f"Temp {temp} C")

    if spo2 < min(88, spo2_min):
        reasons.append(f"Critical SpO2 {spo2}%")
        critical = True
    elif spo2 < spo2_min:
        reasons.append(f"Low SpO2 {spo2}%")

    if sys_bp >= 160 or dia_bp >= 100 or sys_bp < 80:
        reasons.append(f"Critical BP {sys_bp}/{dia_bp}")
        critical = True
    elif sys_bp > bp_sys_max or sys_bp < 90 or dia_bp > 84 or dia_bp < 60:
        reasons.append(f"BP {sys_bp}/{dia_bp}")

    if sugar < 55 or sugar >= 250:
        reasons.append(f"Critical Sugar {sugar} mg/dL")
        critical = True
    elif sugar < 70 or sugar > sugar_max:
        reasons.append(f"Sugar {sugar} mg/dL")

    if rr < 8 or rr >= 28:
        reasons.append(f"Critical RR {rr}/min")
        critical = True
    elif rr < rr_min or rr > rr_max:
        reasons.append(f"RR {rr}/min")

    if critical:
        return "Critical", reasons
    if reasons:
        return "Elevated", reasons
    return "Normal", []


def _should_emit_alert(pid, status, immediate=False):
    now_mono = time.monotonic()
    with _alert_lock:
        st = _alert_state.setdefault(pid, {
            "count": 0,
            "first_at": None,
            "last_alert_at": 0.0,
            "last_alert_status": None,
        })
        if status == "Normal":
            st["count"] = 0
            st["first_at"] = None
            st["last_alert_status"] = None
            return False, 0

        st["count"] += 1
        if st["first_at"] is None:
            st["first_at"] = now_mono
        elapsed = now_mono - st["first_at"]

        if immediate:
            st["last_alert_at"] = now_mono
            st["last_alert_status"] = status
            return True, round(elapsed)

        if st["count"] < ALERT_MIN_STREAK or elapsed < ALERT_MIN_SECONDS:
            return False, round(elapsed)

        since_last = now_mono - st["last_alert_at"]
        escalated = (st["last_alert_status"] == "Elevated" and status == "Critical")
        if since_last < ALERT_COOLDOWN_SECONDS and not escalated:
            return False, round(elapsed)

        st["last_alert_at"] = now_mono
        st["last_alert_status"] = status
        return True, round(elapsed)


def log_event(event_type, patient_id, description, payload, ref=None, sync_now=False):
    """Hash payload, queue local chain_events row, and wake background anchor worker."""
    h = bc.sha(payload)
    pref = bc.patient_ref_hex(patient_id)
    eid = db.q(
        "INSERT INTO chain_events(event_type,patient_id,patient_ref,description,data_hash,tx_hash,chain_id,ref_id,created_at)"
        " VALUES(?,?,?,?,?,NULL,NULL,?,?)",
        (event_type, patient_id, pref, description, h, ref, now()),
        commit=True,
    )
    if sync_now:
        bc.sync_pending(limit=25)
    else:
        bc.enqueue_sync()
    return eid


def ingest(d, immediate_alert=False):
    pid = str(d["patient_id"]).strip().upper()
    patient = db.q("SELECT * FROM patients WHERE id=?", (pid,), one=True)
    if not patient:
        raise ValueError("unknown patient " + pid)
    if (patient["admission_status"] or "Admitted") == "Discharged":
        return None

    hr = int(d["heart_rate"])
    temp = round(float(d["temperature"]), 1)
    spo2 = int(d.get("spo2", 98))
    sys_bp = int(d.get("bp_systolic", 120))
    dia_bp = int(d.get("bp_diastolic", 80))
    sugar = round(float(d.get("blood_sugar", 102.0)), 1)
    rr = int(d.get("respiratory_rate", 16))
    fall = 1 if (int(d.get("fall_detected", 0)) or str(d.get("activity_status", "")).lower() == "fall detected") else 0
    activity = "Fall Detected" if fall else str(d.get("activity_status") or "Resting")
    ecg_json = _clean_ecg(d.get("ecg_waveform"), hr)
    ts = str(d.get("timestamp") or now())

    for val in (temp, sugar):
        if not math.isfinite(val):
            raise ValueError("invalid non-finite measurement")

    news2_score, news2_risk = compute_news2(hr, temp, spo2, sys_bp, rr)
    status, reasons = evaluate_vitals(hr, temp, spo2, sys_bp, dia_bp, sugar, rr, fall, dict(patient))
    if news2_risk == "High" and status == "Normal":
        status = "Elevated"

    rid = db.q(
        "INSERT INTO readings(patient_id,heart_rate,temperature,spo2,bp_systolic,bp_diastolic,"
        "blood_sugar,respiratory_rate,activity_status,fall_detected,ecg_waveform,news2_score,news2_risk,status,ts)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, hr, temp, spo2, sys_bp, dia_bp, sugar, rr, activity, fall, ecg_json, news2_score, news2_risk, status, ts),
        commit=True,
    )

    payload = reading_payload({
        "patient_id": pid, "heart_rate": hr, "temperature": temp, "spo2": spo2,
        "bp_systolic": sys_bp, "bp_diastolic": dia_bp, "blood_sugar": sugar,
        "respiratory_rate": rr, "activity_status": activity, "fall_detected": fall,
        "ecg_waveform": ecg_json, "news2_score": news2_score, "news2_risk": news2_risk,
        "status": status, "ts": ts,
    })
    desc = f"Vitals: {hr} bpm, {sys_bp}/{dia_bp} mmHg, SpO2 {spo2}%, {sugar} mg/dL, {temp} C, RR {rr}/m (NEWS2 {news2_score})"
    log_event("DATA", pid, desc, payload, rid)

    emit, dur = _should_emit_alert(pid, status, immediate=immediate_alert)
    if emit:
        prefix = f"Sustained {status} ({dur}s)" if not immediate_alert else status
        msg = f"{prefix} [NEWS2 {news2_score}]: " + " | ".join(reasons or [f"NEWS2 {news2_risk}"])
        aid = db.q("INSERT INTO alerts(patient_id,message,ts) VALUES(?,?,?)", (pid, msg, ts), commit=True)
        log_event("ALERT", pid, msg, {"patient_id": pid, "message": msg, "timestamp": ts}, aid)
        publish_event("alert", {"patient_id": pid, "id": aid, "message": msg})

    publish_event("reading", {"patient_id": pid, "status": status, "news2_score": news2_score})
    return rid
