#ifndef SECRETS_H
#define SECRETS_H

// Configuración de WiFi
#define WIFI_SSID       "MI_WIFI"               // Nombre de la red WiFi
#define WIFI_PASSWORD   "PASSWORD_WIFI"         // Contraseña de la red

// URL de la API del servidor (Cloudflare Tunnel - sin slash final)
#define SERVER_URL      "https://meteo.alvaro137.com"

// Token que valida la autenticación Bearer (coincide con API_TOKEN en FastAPI)
#define API_TOKEN_ESP   "TU_TOKEN_SECRETO"

// Versión de firmware para comprobación OTA
#define FIRMWARE_VERSION "2.2.0"

#endif // SECRETS_H
