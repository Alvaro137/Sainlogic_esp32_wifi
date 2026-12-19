#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <HTTPUpdate.h>
#include <esp_task_wdt.h>

#include "ring_buffer.h"
#include "ppm_tracker.h"
#include "data_decode.h"
#include "secrets.h"

// ================================================================
// CONFIGURACIÓN HARDWARE Y TIEMPOS
// ================================================================
#define PIN_RADIO_IN 4              // Pin de datos del receptor 433 MHz (GPIO 4)
#define LED_PIN 2                   // LED indicador integrado (GPIO 2)

// Configuración de Muestreo (40us para precisión en 433MHz)
#define SAMPLE_PERIOD_US 40
#define MIN_SAMPLES 4
#define MAX_SAMPLES 16

// Tiempos de Protección
#define WDT_TIMEOUT 120             // 2 min: Watchdog Hardware (bloqueo CPU)
#define UPLOAD_TIMEOUT 900000       // 15 min: Watchdog End-to-End (sin 200 OK -> restart)
#define RADIO_WARNING_TIME 300000   // 5 min: Alerta de silencio de radio válida
#define WIFI_CHECK_INTERVAL 15000   // 15 seg: Intervalo de chequeo y reconexión WiFi
#define HTTP_TIMEOUT 5000           // 5 seg: Timeout para peticiones HTTP/TLS

#define NSKIP 2                     // Enviar 1 de cada 3 paquetes válidos (~48 segundos)

// ================================================================
// OBJETOS Y VARIABLES GLOBALES
// ================================================================
hw_timer_t *timer = NULL;
BinaryPpmTracker tracker(MIN_SAMPLES, MAX_SAMPLES);

unsigned long boot_time = 0;
unsigned long last_radio_activity = 0;
unsigned long last_wifi_check = 0;
unsigned long last_successful_upload = 0;
int count_for_nskip = 0;
bool warning_sent = false;

#define LOG_ERROR(fmt, ...) Serial.printf("[ERROR] " fmt "\n", ##__VA_ARGS__)

void IRAM_ATTR onSampleTimer() {
    sample_input(NULL);
}

// ================================================================
// DIAGNÓSTICO DE REINICIO
// ================================================================
String getResetReasonString(esp_reset_reason_t reason) {
    switch (reason) {
        case ESP_RST_POWERON:   return "Power-on / Alimentacion inicial";
        case ESP_RST_SW:        return "Reinicio por Software (ESP.restart)";
        case ESP_RST_PANIC:     return "Excepcion Kernel / Core Panic";
        case ESP_RST_INT_WDT:   return "Watchdog de Interrupcion";
        case ESP_RST_TASK_WDT:  return "Task Watchdog (WDT Bloqueo)";
        case ESP_RST_WDT:       return "Watchdog General";
        case ESP_RST_DEEPSLEEP: return "Despertar Deep-sleep";
        case ESP_RST_BROWNOUT:  return "Caida de Tension (Brownout)";
        case ESP_RST_SDIO:      return "Reinicio SDIO";
        default:                return "Desconocido (" + String(reason) + ")";
    }
}

// ================================================================
// GESTIÓN WIFI
// ================================================================
void setupWiFi() {
    Serial.printf("[WIFI] Conectando a SSID: %s...\n", WIFI_SSID);
    WiFi.disconnect(true);
    WiFi.mode(WIFI_STA);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
}

void checkWiFi() {
    if (WiFi.status() != WL_CONNECTED) {
        unsigned long now = millis();
        if (now - last_wifi_check > WIFI_CHECK_INTERVAL) {
            last_wifi_check = now;
            Serial.printf("[WIFI] Conexion caida (status %d). Reconectando...\n", WiFi.status());
            WiFi.disconnect();
            WiFi.reconnect();
        }
    }
}

// ================================================================
// ENVÍO DE LOGS Y DIAGNÓSTICOS
// ================================================================
void sendErrorLog(String mensaje) {
    if (WiFi.status() != WL_CONNECTED) return;

    WiFiClientSecure client;
    client.setInsecure();
    client.setTimeout(HTTP_TIMEOUT);

    HTTPClient http;
    http.setConnectTimeout(HTTP_TIMEOUT);

    if (http.begin(client, String(SERVER_URL) + "/api/log-error")) {
        http.addHeader("Content-Type", "text/plain");
        http.addHeader("Authorization", String("Bearer ") + String(API_TOKEN_ESP));
        int code = http.POST(mensaje);
        if (code != 200) {
            Serial.printf("[LOG] Error enviando log (%d)\n", code);
        }
        http.end();
    }
}

void sendBootDiagnostics() {
    esp_reset_reason_t reason = esp_reset_reason();
    String msg = "[BOOT] ESP32 Firmware v" + String(FIRMWARE_VERSION) +
                 " iniciado. Motivo: " + getResetReasonString(reason) +
                 " | Free Heap: " + String(ESP.getFreeHeap()) + " B";
    Serial.println(msg);
    sendErrorLog(msg);
}

// ================================================================
// ACTUALIZACIÓN REMOTA OTA (PULL POR HTTPS)
// ================================================================
void checkAndPerformOTA() {
    Serial.println("[OTA] Comprobando actualizaciones remotas...");
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("[OTA] WiFi no disponible. Se omite comprobación.");
        return;
    }

    WiFiClientSecure client;
    client.setInsecure();
    client.setTimeout(HTTP_TIMEOUT);

    HTTPClient http;
    http.setConnectTimeout(HTTP_TIMEOUT);

    String url = String(SERVER_URL) + "/api/firmware/version?current=" + String(FIRMWARE_VERSION);
    if (!http.begin(client, url)) {
        Serial.println("[OTA] Error al inicializar conexion HTTP.");
        return;
    }

    http.addHeader("Authorization", String("Bearer ") + String(API_TOKEN_ESP));
    int httpCode = http.GET();

    if (httpCode == 200) {
        String payload = http.getString();
        http.end();

        // Si el servidor indica actualización disponible
        if (payload.indexOf("\"update_available\":true") >= 0 || payload.indexOf("\"update_available\": true") >= 0) {
            Serial.println("[OTA] Nueva version disponible. Iniciando descarga y flasheo...");
            String firmwareUrl = String(SERVER_URL) + "/api/firmware/latest.bin?token=" + String(API_TOKEN_ESP);

            httpUpdate.rebootOnUpdate(true);
            t_httpUpdate_return ret = httpUpdate.update(client, firmwareUrl);

            switch (ret) {
                case HTTP_UPDATE_FAILED:
                    Serial.printf("[OTA] Error de actualizacion (%d): %s\n",
                                  httpUpdate.getLastError(), httpUpdate.getLastErrorString().c_str());
                    sendErrorLog("[OTA] Error actualizando firmware: " + httpUpdate.getLastErrorString());
                    break;
                case HTTP_UPDATE_NO_UPDATES:
                    Serial.println("[OTA] No hay actualizaciones pendientes.");
                    break;
                case HTTP_UPDATE_OK:
                    Serial.println("[OTA] Actualizacion completada. Reiniciando...");
                    break;
            }
        } else {
            Serial.println("[OTA] Firmware actualizado.");
        }
    } else {
        Serial.printf("[OTA] Servidor respondio codigo %d. Se omite OTA.\n", httpCode);
        http.end();
    }
}

// ================================================================
// ENVÍO DE TELEMETRÍA (POST BINARIO)
// ================================================================
void sendRawData(const uint8_t *msg, size_t len) {
    if (WiFi.status() != WL_CONNECTED) return;

    WiFiClientSecure client;
    client.setInsecure();
    client.setTimeout(HTTP_TIMEOUT);

    HTTPClient http;
    http.setConnectTimeout(HTTP_TIMEOUT);

    if (!http.begin(client, String(SERVER_URL) + "/api/raw-data")) {
        return;
    }

    http.addHeader("Content-Type", "application/octet-stream");
    http.addHeader("Authorization", String("Bearer ") + String(API_TOKEN_ESP));

    // Telemetría de diagnóstico
    http.addHeader("X-ESP-RSSI", String(WiFi.RSSI()));
    http.addHeader("X-ESP-Uptime", String((millis() - boot_time) / 1000));
    http.addHeader("X-ESP-Heap", String(ESP.getFreeHeap()));

    int httpCode = http.POST((uint8_t*)msg, len);

    if (httpCode == 200) {
        last_successful_upload = millis();
        String response = http.getString();
        http.end();

        // Comprobar si el backend nos ordena un reinicio remoto
        if (response.indexOf("\"command\":\"restart\"") >= 0 || response.indexOf("\"command\": \"restart\"") >= 0) {
            Serial.println("[CMD] Orden de reinicio remoto recibida desde el servidor. Reiniciando en 1s...");
            sendErrorLog("[CMD] ESP32: Ejecutando reinicio remoto solicitado por el servidor");
            delay(1000);
            ESP.restart();
        }
    } else {
        Serial.printf("[HTTP] Error en envio: %d\n", httpCode);
        http.end();
    }
}

// ================================================================
// SETUP
// ================================================================
void setup() {
    Serial.begin(115200);
    delay(200);

    boot_time = millis();
    last_radio_activity = millis();
    last_successful_upload = millis();
    last_wifi_check = millis();

    Serial.println("\n=============================================");
    Serial.printf(" Estacion Meteorologica Sainlogic Bridge v%s\n", FIRMWARE_VERSION);
    Serial.println("=============================================");

    pinMode(PIN_RADIO_IN, INPUT);
    pinMode(LED_PIN, OUTPUT);
    digitalWrite(LED_PIN, LOW);
    set_sample_pin(PIN_RADIO_IN);

    // Watchdog Hardware (Protege contra bloqueos de CPU)
    esp_task_wdt_config_t twdt_config = {
        .timeout_ms = WDT_TIMEOUT * 1000,
        .idle_core_mask = 0,
        .trigger_panic = true
    };
    if (esp_task_wdt_reconfigure(&twdt_config) != ESP_OK) {
        esp_task_wdt_init(&twdt_config);
    }
    esp_task_wdt_add(NULL);

    setupWiFi();

    // Esperar conexión WiFi inicial hasta un máximo de 10 segundos para OTA y diagnóstico
    unsigned long start_conn = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - start_conn < 10000) {
        esp_task_wdt_reset();
        delay(250);
        Serial.print(".");
    }
    Serial.println();

    if (WiFi.status() == WL_CONNECTED) {
        Serial.printf("[WIFI] Conectado con IP: %s (RSSI: %d dBm)\n",
                      WiFi.localIP().toString().c_str(), WiFi.RSSI());
        sendBootDiagnostics();
        checkAndPerformOTA();
    } else {
        Serial.println("[WIFI] Conexion pendiente en segundo plano.");
    }

    // Inicializar muestreo de radio 433 MHz por timer nativo ESP32 (40 us)
    timer = timerBegin(1000000); // 1 MHz -> 1 us por tick
    if (timer == NULL) {
        LOG_ERROR("Fallo al inicializar hw_timer nativo.");
        while (true) delay(1000);
    }
    timerAttachInterrupt(timer, &onSampleTimer);
    timerAlarm(timer, SAMPLE_PERIOD_US, true, 0); // Dispara cada 40 us de forma periódica

    Serial.println("[RADIO] Receptor 433 MHz listo (muestreo a 40 us).");
}

// ================================================================
// LOOP PRINCIPAL
// ================================================================
void loop() {
    unsigned long now = millis();

    // 1. Alimentar Watchdog de Hardware
    esp_task_wdt_reset();

    // 2. Mantenimiento WiFi ágil
    checkWiFi();

    // 3. Watchdog End-to-End (15 minutos sin confirmación HTTP 200)
    if (now - last_successful_upload > UPLOAD_TIMEOUT) {
        LOG_ERROR("15 minutos sin subida confirmada. Reiniciando ESP32...");
        sendErrorLog("REINICIO FORZADO: Watchdog End-to-End cumplido (15 min sin 200 OK)");
        delay(500);
        ESP.restart();
    }

    // 4. Alerta de diagnóstico (5 minutos sin radio válida)
    if (now - last_radio_activity > RADIO_WARNING_TIME && !warning_sent) {
        Serial.println("[ALERTA] 5 minutos sin senal de radio valida.");
        sendErrorLog("ALERTA: 5 minutos sin recepcion de radio valida");
        warning_sent = true;
    }

    // 5. Procesamiento del búfer de radio
    size_t buffered_len = num_samples();

    if (buffered_len > 128 * 8) {
        reset_sampler();
        return;
    }

    for (size_t i = 0; i < buffered_len; i++) {
        tracker.process_sample(get_next_sample());

        if (tracker.cur_rx_len() == MSG_BYTES * 8) { // 128 bits
            const uint8_t *msg = tracker.get_msg();

            // Filtrado estricto: Preámbulo Sainlogic (0xFF 0xD4) y validación CRC-8
            bool valid_header = (msg[0] == 0xFF && msg[1] == 0xD4);
            bool valid_crc = check_crc(msg);

            if (valid_header && valid_crc) {
                last_radio_activity = now;
                warning_sent = false;

                digitalWrite(LED_PIN, HIGH);

                if (count_for_nskip == NSKIP) {
                    sendRawData(msg, MSG_BYTES);
                    count_for_nskip = 0;
                } else {
                    count_for_nskip++;
                }

                digitalWrite(LED_PIN, LOW);
            }

            reset_sampler();
            tracker.reset();
        }
    }

    delayMicroseconds(50);
}
