"""Stateful wearable sensor simulator. Publishes over MQTT; falls back to HTTP if no broker is running."""
import json, math, os, random, time, urllib.request
from datetime import datetime
import paho.mqtt.client as mqtt

BROKER = os.getenv("MQTT_HOST", "localhost")
TOPIC = "mediledger/readings"
API_URL = os.getenv("INGEST_URL", "http://127.0.0.1:5000/api/ingest")
PATIENTS_URL = os.getenv("PATIENTS_URL", "http://127.0.0.1:5000/api/ingest/patients")
API_KEY = os.getenv("SENSOR_API_KEY", "sensor-secret-key")
DEFAULT_PATIENTS = ["P001", "P002", "P003"]


def fetch_active_patients():
    """Fetch all currently Admitted patient IDs from the backend DB."""
    try:
        req = urllib.request.Request(PATIENTS_URL, headers={"X-API-Key": API_KEY})
        with urllib.request.urlopen(req, timeout=3) as resp:
            data = json.loads(resp.read().decode())
            pids = data.get("patients")
            if isinstance(pids, list):
                return pids
    except Exception:
        pass
    return DEFAULT_PATIENTS

# Per-patient stateful physiological state so readings evolve smoothly instead of random alert spam
_STATE = {}


def generate_ecg(heart_rate, samples=48):
    cycles = max(1.0, heart_rate / 65.0)
    trace = []
    for i in range(samples):
        phase = ((i / samples) * cycles) % 1.0
        v = random.uniform(-0.025, 0.025)
        v += 0.14 * math.exp(-((phase - 0.16) / 0.035) ** 2)
        v -= 0.16 * math.exp(-((phase - 0.32) / 0.014) ** 2)
        v += 1.15 * math.exp(-((phase - 0.36) / 0.016) ** 2)
        v -= 0.28 * math.exp(-((phase - 0.40) / 0.016) ** 2)
        v += 0.28 * math.exp(-((phase - 0.60) / 0.055) ** 2)
        trace.append(round(v, 3))
    return trace


def _clamp(val, lo, hi):
    return max(lo, min(hi, val))


def make_reading(pid):
    st = _STATE.setdefault(pid, {
        "mode": "normal", "ticks_left": 0, "hr": 76, "temp": 36.8,
        "spo2": 98, "sys": 118, "dia": 76, "sugar": 102.0, "rr": 16,
    })

    if st["ticks_left"] > 0:
        st["ticks_left"] -= 1
        if st["ticks_left"] == 0:
            st["mode"] = "normal"
    else:
        roll = random.random()
        if roll < 0.03:
            # Brief 1-tick transient blip (tests alert-fatigue suppression!)
            st["mode"] = "elevated"
            st["ticks_left"] = 0
        elif roll < 0.05:
            # Sustained episode (4-6 ticks = 12-18s) -> triggers legitimate clinical alert
            st["mode"] = "critical" if random.random() < 0.45 else "elevated"
            st["ticks_left"] = random.randint(4, 6)
        else:
            st["mode"] = "normal"

    mode = st["mode"]
    fall = 0
    if mode == "normal":
        st["hr"] = int(_clamp(st["hr"] + random.randint(-2, 2), 64, 94))
        st["temp"] = round(_clamp(st["temp"] + random.uniform(-0.1, 0.1), 36.3, 37.3), 1)
        st["spo2"] = int(_clamp(st["spo2"] + random.randint(-1, 1), 96, 99))
        st["sys"] = int(_clamp(st["sys"] + random.randint(-2, 2), 108, 126))
        st["dia"] = int(_clamp(st["dia"] + random.randint(-2, 2), 68, 82))
        st["sugar"] = round(_clamp(st["sugar"] + random.uniform(-2.0, 2.0), 82.0, 128.0), 1)
        st["rr"] = int(_clamp(st["rr"] + random.randint(-1, 1), 13, 19))
        activity = random.choice(["Resting", "Resting", "Walking"])
    elif mode == "elevated":
        st["hr"] = random.randint(104, 118)
        st["temp"] = round(random.uniform(37.7, 38.3), 1)
        st["spo2"] = random.randint(92, 94)
        st["sys"] = random.randint(136, 152)
        st["dia"] = random.randint(86, 94)
        st["sugar"] = round(random.uniform(150, 198), 1)
        st["rr"] = random.randint(21, 24)
        activity = "Active"
    else:
        fall = 1 if random.random() < 0.4 else 0
        st["hr"] = random.randint(120, 138)
        st["temp"] = round(random.uniform(37.8, 39.1), 1)
        st["spo2"] = random.randint(86, 90)
        st["sys"] = random.randint(158, 174)
        st["dia"] = random.randint(96, 105)
        st["sugar"] = round(random.uniform(205, 265), 1)
        st["rr"] = random.randint(25, 30)
        activity = "Fall Detected" if fall else "Resting"

    # Reset transient 1-tick blip immediately back toward baseline
    hr, temp, spo2, sys_bp, dia_bp, sugar, rr = (
        st["hr"], st["temp"], st["spo2"], st["sys"], st["dia"], st["sugar"], st["rr"]
    )
    if mode != "normal" and st["ticks_left"] == 0:
        st["hr"], st["temp"], st["spo2"] = 78, 36.8, 98
        st["sys"], st["dia"], st["sugar"], st["rr"] = 118, 76, 105.0, 16

    return {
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
        "ecg_waveform": generate_ecg(hr),
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def connect_mqtt():
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    user = os.getenv("MQTT_USERNAME")
    pwd = os.getenv("MQTT_PASSWORD")
    if user:
        c.username_pw_set(user, pwd or "")
    if os.getenv("MQTT_TLS", "0") == "1":
        c.tls_set(ca_certs=os.getenv("MQTT_CA_CERTS") or None)
    try:
        c.connect(BROKER, int(os.getenv("MQTT_PORT", "1883")), 60)
        c.loop_start()
        return c
    except OSError:
        return None


def send_http(data):
    req = urllib.request.Request(
        API_URL,
        json.dumps(data).encode(),
        {"Content-Type": "application/json", "X-API-Key": API_KEY},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        resp.read()


if __name__ == "__main__":
    client = connect_mqtt()
    print("Mode:", "MQTT (broker on localhost)" if client else "HTTP fallback (no MQTT broker found)")
    while True:
        patients = fetch_active_patients()
        for pid in patients:
            data = make_reading(pid)
            try:
                if client:
                    client.publish(TOPIC, json.dumps(data))
                else:
                    send_http(data)
                print(
                    f"sent: {pid} HR={data['heart_rate']} BP={data['bp_systolic']}/{data['bp_diastolic']} "
                    f"SpO2={data['spo2']}% Sugar={data['blood_sugar']} Temp={data['temperature']}C "
                    f"RR={data['respiratory_rate']} ({data['activity_status']})"
                )
            except Exception as e:
                print("send failed:", e)
        time.sleep(3)
