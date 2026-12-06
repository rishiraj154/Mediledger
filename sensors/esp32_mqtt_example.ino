/*
 * MediLedger IoT — ESP32 Hardware Bridge Example
 * Hardware: ESP32 + MAX30102 (HR/SpO2) + DS18B20 (Temp) + MPU6050 (Fall Detection) + AD8232 (ECG)
 * Publishes JSON telemetry matching backend/app/services.py over MQTT (or HTTP fallback).
 */

#include <WiFi.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>

const char* WIFI_SSID = "YOUR_WIFI_SSID";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";
const char* MQTT_HOST = "192.168.1.100";
const int   MQTT_PORT = 1883;
const char* MQTT_USER = "";
const char* MQTT_PASS = "";
const char* PATIENT_ID = "P001";

WiFiClient wifiClient;
PubSubClient mqtt(wifiClient);

void setup() {
  Serial.begin(115200);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  while (WiFi.status() != WL_CONNECTED) delay(300);

  mqtt.setServer(MQTT_HOST, MQTT_PORT);
  mqtt.setBufferSize(1024);
}

void loop() {
  if (!mqtt.connected()) {
    if (strlen(MQTT_USER) > 0) mqtt.connect("esp32-p001", MQTT_USER, MQTT_PASS);
    else mqtt.connect("esp32-p001");
  }
  mqtt.loop();

  // Replace with sensor driver reads (MAX30102, DS18B20, MPU6050, AD8232 ADC)
  StaticJsonDocument<768> doc;
  doc["patient_id"] = PATIENT_ID;
  doc["heart_rate"] = 76;
  doc["temperature"] = 36.8;
  doc["spo2"] = 98;
  doc["bp_systolic"] = 118;
  doc["bp_diastolic"] = 76;
  doc["blood_sugar"] = 104.5;
  doc["respiratory_rate"] = 16;
  doc["activity_status"] = "Resting";
  doc["fall_detected"] = 0;

  JsonArray ecg = doc.createNestedArray("ecg_waveform");
  for (int i = 0; i < 24; i++) {
    // Sample AD8232 analog pin mapped to mV
    ecg.add(round((analogRead(34) - 2048) * 1000.0 / 2048.0) / 1000.0);
  }

  char payload[768];
  serializeJson(doc, payload);
  mqtt.publish("mediledger/readings", payload);
  delay(3000);
}
