import json, os
import paho.mqtt.client as mqtt
from .services import ingest

TOPIC = os.getenv("MQTT_TOPIC", "mediledger/readings")


def start():
    """Subscribe to sensor data with optional auth/TLS. Retries automatically if broker starts later."""
    def on_connect(client, userdata, flags, reason_code, properties=None):
        if getattr(reason_code, "is_failure", False):
            print("[MQTT] connect failed:", reason_code)
            return
        client.subscribe(TOPIC)
        print("[MQTT] connected, subscribed to", TOPIC)

    def on_message(client, userdata, msg):
        try:
            payload = json.loads(msg.payload)
            if not isinstance(payload, dict):
                raise ValueError("JSON object expected")
            ingest(payload)
        except Exception as e:
            print("[MQTT] bad message:", e)

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    user = os.getenv("MQTT_USERNAME")
    pwd = os.getenv("MQTT_PASSWORD")
    if user:
        c.username_pw_set(user, pwd or "")
    if os.getenv("MQTT_TLS", "0") == "1":
        ca = os.getenv("MQTT_CA_CERTS") or None
        c.tls_set(ca_certs=ca)
    c.on_connect, c.on_message = on_connect, on_message
    c.connect_async(os.getenv("MQTT_HOST", "localhost"), int(os.getenv("MQTT_PORT", "1883")), 60)
    c.loop_start()
    return c
