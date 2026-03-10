#include <Arduino.h>
#include <WiFi.h>
#include <Preferences.h>

const char* ssid = "ESP32_FLEX";
const char* password = "12345678";

WiFiServer server(5000);

#define MAX_CLIENTS 4
WiFiClient clients[MAX_CLIENTS];

Preferences prefs;

// ===== SENSORES =====
const int NUM_SENSORES = 14;
const int pinesSensores[NUM_SENSORES] = {4,5,6,7,15,16,17,18,8,3,9,10,11,12};

const float V_IN  = 3.30f;
const float R_DIV = 10000.0f;

#define DIVISOR_FLEX_A_3V3  0
const int N_MUESTRAS = 16;

#if DIVISOR_FLEX_A_3V3
  const float V_DESC = 0.08f;
#else
  const float V_DESC = 3.15f;
#endif

// ===== EDGE COMPUTING (FILTROS Y MATEMÁTICAS) =====
const float ALPHA_EMA = 0.2f; // Filtro suave (0.0 a 1.0)
float ema_raw[NUM_SENSORES] = {0};
float ema_res[NUM_SENSORES] = {0};

// ===== CALIBRACIÓN BÁSICA (Mínimos y Máximos) =====
int calib_min[NUM_SENSORES];
int calib_max[NUM_SENSORES];
unsigned long calib_version = 0;
String calib_timestamp = "Nunca";

// ===== CALIBRACIÓN AVANZADA (Polinomio Mínimos Cuadrados) =====
float c0[NUM_SENSORES] = {0};
float c1[NUM_SENSORES] = {0};
float c2[NUM_SENSORES] = {0};

// ===== FUNCIONES =====
static int leerADCpromedio(int pin) {
  long acc = 0;
  for (int i=0;i<N_MUESTRAS;i++){
    acc += analogRead(pin);
    delayMicroseconds(200);
  }
  return acc / N_MUESTRAS;
}

String generarLinea() {
  String linea;
  linea.reserve(500); // Buffer más grande para 5 variables por sensor

  for (int i = 0; i < NUM_SENSORES; i++) {
    if (i > 0) linea += ",";

    int raw = leerADCpromedio(pinesSensores[i]);
    
    // 1. APLICAR FILTRO EMA EN LA ESP32
    if (ema_raw[i] == 0) ema_raw[i] = raw; // Inicializar en el primer ciclo
    else ema_raw[i] = (ALPHA_EMA * raw) + ((1.0f - ALPHA_EMA) * ema_raw[i]);
    
    int raw_filtered = (int)ema_raw[i];
    float vOut = (raw_filtered * V_IN) / 4095.0f;

    // Calcular Resistencia
    float rSensor = 0.0f;
#if DIVISOR_FLEX_A_3V3
    if (vOut >= V_DESC) { rSensor = R_DIV * ((V_IN / vOut) - 1.0f); }
#else
    if (vOut <= V_DESC) { rSensor = R_DIV * (vOut / (V_IN - vOut)); }
#endif

    // Filtro EMA para la resistencia también
    if (ema_res[i] == 0) ema_res[i] = rSensor;
    else ema_res[i] = (ALPHA_EMA * rSensor) + ((1.0f - ALPHA_EMA) * ema_res[i]);
    
    float kohm_filtered = ema_res[i] / 1000.0f;

    // 2. CÁLCULO DE NORMALIZACIÓN (Mapa de Calor %)
    float perc = 0.0f;
    int min_v = calib_min[i];
    int max_v = calib_max[i];
    if (max_v - min_v >= 5) { // Evitar división por 0
      perc = (float)(raw_filtered - min_v) / (float)(max_v - min_v) * 100.0f;
      if (perc < 0) perc = 0; // Limitar límite inferior
    } else {
      perc = (raw_filtered / 4095.0f) * 100.0f; // Fallback sin calibrar
    }

    // 3. EVALUACIÓN DEL POLINOMIO DE MÍNIMOS CUADRADOS (Estimación de Peso en Kg)
    // Formula: peso = c0 + (c1 * raw) + (c2 * raw^2)
    float peso_est = (c0[i] * raw_filtered * raw_filtered) + (c1[i] * raw_filtered) + c2[i];
    if (peso_est < 0) peso_est = 0.0f; // El peso no puede ser negativo

    // ENSAMBLAR PAQUETE: S_ID, RAW, kOhm, %, Peso_Kg
    linea += "S" + String(i+1) + ",";
    linea += String(raw_filtered) + ",";
    linea += String(kohm_filtered, 2) + ",";
    linea += String(perc, 1) + ",";
    linea += String(peso_est, 2);
  }

  return linea;
}

void enviarCalibracion(WiFiClient &client) {
  String resp = "CALIB," + String(calib_version) + "," + calib_timestamp;
  for(int j=0;j<NUM_SENSORES;j++){
    resp += "," + String(calib_min[j]) + "," + String(calib_max[j]);
  }
  client.println(resp);
}

void setup() {
  Serial.begin(115200);
  analogReadResolution(12);
  analogSetAttenuation(ADC_11db);

  WiFi.mode(WIFI_AP);
  WiFi.softAP(ssid, password);

  server.begin();
  server.setNoDelay(true);

  prefs.begin("calib", false);

  for(int i=0;i<NUM_SENSORES;i++){
    calib_min[i] = prefs.getInt(("min"+String(i)).c_str(), 4095);
    calib_max[i] = prefs.getInt(("max"+String(i)).c_str(), 0);
    
    // Cargar coeficientes LS desde memoria
    c0[i] = prefs.getFloat(("c0_"+String(i)).c_str(), 0.0f);
    c1[i] = prefs.getFloat(("c1_"+String(i)).c_str(), 0.0f);
    c2[i] = prefs.getFloat(("c2_"+String(i)).c_str(), 0.0f);
  }

  calib_version = prefs.getULong("version", 0);
  calib_timestamp = prefs.getString("timestamp", "Nunca");

  Serial.println("ESP32 Edge Computing lista.");
}

void loop() {
  WiFiClient newClient = server.available();
  if (newClient) {
    for (int i = 0; i < MAX_CLIENTS; i++) {
      if (!clients[i] || !clients[i].connected()) {
        clients[i] = newClient;
        enviarCalibracion(clients[i]);
        break;
      }
    }
  }

  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (clients[i] && !clients[i].connected()) {
      clients[i].stop();
    }
  }

  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (clients[i] && clients[i].connected() && clients[i].available()) {
      String cmd = clients[i].readStringUntil('\n');
      cmd.trim();

      // Recibir Calibración de Mínimos/Máximos
      if (cmd.startsWith("SET_CALIB")) {
        cmd.remove(0,10);
        int firstComma = cmd.indexOf(',');
        calib_timestamp = cmd.substring(0, firstComma);
        cmd.remove(0, firstComma + 1);

        for(int j=0;j<NUM_SENSORES;j++){
          int comma = cmd.indexOf(',');
          calib_min[j] = cmd.substring(0,comma).toInt();
          cmd.remove(0,comma+1);
          comma = cmd.indexOf(',');
          calib_max[j] = cmd.substring(0,comma).toInt();
          if(j < NUM_SENSORES-1) cmd.remove(0,comma+1);

          prefs.putInt(("min"+String(j)).c_str(), calib_min[j]);
          prefs.putInt(("max"+String(j)).c_str(), calib_max[j]);
        }
        calib_version++;
        prefs.putULong("version", calib_version);
        prefs.putString("timestamp", calib_timestamp);
      }
      
      // NUEVO: Recibir Coeficientes del Polinomio (Mínimos Cuadrados)
      // Formato: SET_LS_CALIB,id_sensor,c0,c1,c2
      else if (cmd.startsWith("SET_LS_CALIB")) {
        cmd.remove(0, 13);
        
        int idx = cmd.indexOf(',');
        int sid = cmd.substring(0, idx).toInt() - 1; // 0 indexado internamente
        cmd.remove(0, idx + 1);
        
        idx = cmd.indexOf(',');
        float val_c0 = cmd.substring(0, idx).toFloat();
        cmd.remove(0, idx + 1);
        
        idx = cmd.indexOf(',');
        float val_c1 = cmd.substring(0, idx).toFloat();
        cmd.remove(0, idx + 1);
        
        float val_c2 = cmd.toFloat();

        if (sid >= 0 && sid < NUM_SENSORES) {
            c0[sid] = val_c0;
            c1[sid] = val_c1;
            c2[sid] = val_c2;
            prefs.putFloat(("c0_"+String(sid)).c_str(), val_c0);
            prefs.putFloat(("c1_"+String(sid)).c_str(), val_c1);
            prefs.putFloat(("c2_"+String(sid)).c_str(), val_c2);
            Serial.printf("LS_CALIB guardado S%d: c0=%.4f, c1=%.4f, c2=%.4f\n", sid+1, val_c0, val_c1, val_c2);
        }
      }
    }
  }

  String linea = generarLinea();

  for (int i = 0; i < MAX_CLIENTS; i++) {
    if (clients[i] && clients[i].connected()) {
      clients[i].println(linea);
    }
  }

  delay(50);
}


