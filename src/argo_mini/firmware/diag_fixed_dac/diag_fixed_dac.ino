// DIAGNOSTIC ONLY - open-loop fixed throttle, no speed controller.
// "T <dacL> <dacR> <seconds>" drives toward the camera, then stops by itself.
// "S" stops. Reflash esp32_motor_controller afterwards.
#include "driver/dac.h"

#define THROTTLE_L DAC_CHAN_0   // GPIO25
#define THROTTLE_R DAC_CHAN_1   // GPIO26
#define DIR_R 2
#define DIR_L 4
#define DAC_MAX 135
#define MAX_SECONDS 4.0f
#define GLITCH_US 1000          // real edges on one wire are far further apart

const uint8_t PIN[6] = {32, 34, 35, 13, 14, 27};   // LA LB LC RA RB RC
volatile uint32_t cnt[6], glitch[6], lastUs[6];

void IRAM_ATTR isr(void *arg) {
  int i = (int)arg;
  uint32_t t = micros();
  if (lastUs[i] && t - lastUs[i] < GLITCH_US) glitch[i]++;
  lastUs[i] = t;
  cnt[i]++;
}

int tgtL = 0, tgtR = 0, outL = 0, outR = 0;
bool running = false;
uint32_t startMs = 0, runMs = 0;

void apply(int l, int r) {
  dac_output_voltage(THROTTLE_L, l);
  dac_output_voltage(THROTTLE_R, r);
}

void stopMotors(bool report) {
  bool was = running;
  running = false; tgtL = tgtR = outL = outR = 0;
  apply(0, 0);
  if (report && was) Serial.println("DONE");
}

void printCounts() {
  uint32_t c[6], g[6];
  noInterrupts();
  for (int i = 0; i < 6; i++) { c[i] = cnt[i]; g[i] = glitch[i]; }
  interrupts();
  Serial.printf("H %lu %u %u %u %u %u %u %u %u %u %u %u %u\n", millis() - startMs,
                c[0], c[1], c[2], c[3], c[4], c[5], g[0], g[1], g[2], g[3], g[4], g[5]);
}

void setup() {
  dac_output_enable(THROTTLE_L); dac_output_enable(THROTTLE_R);
  apply(0, 0);
  Serial.begin(115200); Serial.setTimeout(50);
  // Same direction pins the normal firmware uses for "toward the camera".
  pinMode(DIR_L, OUTPUT); digitalWrite(DIR_L, LOW);
  pinMode(DIR_R, OUTPUT); digitalWrite(DIR_R, HIGH);
  for (int i = 0; i < 6; i++) {
    pinMode(PIN[i], INPUT);
    attachInterruptArg(digitalPinToInterrupt(PIN[i]), isr, (void *)i, CHANGE);
  }
  Serial.println("DIAG FIXED DAC READY");
}

void loop() {
  if (Serial.available()) {
    String line = Serial.readStringUntil('\n'); line.trim();
    int l, r; float s;
    if (line == "S") stopMotors(true);
    else if (!running && sscanf(line.c_str(), "T %d %d %f", &l, &r, &s) == 3) {
      tgtL = constrain(l, 0, DAC_MAX); tgtR = constrain(r, 0, DAC_MAX);
      runMs = (uint32_t)(constrain(s, 0.5f, MAX_SECONDS) * 1000);
      noInterrupts();
      for (int i = 0; i < 6; i++) cnt[i] = glitch[i] = lastUs[i] = 0;
      interrupts();
      // start just under the motor deadband, then ramp up gently
      outL = min(tgtL, 100); outR = min(tgtR, 100);
      startMs = millis(); running = true;
      Serial.printf("GO %d %d %lu\n", tgtL, tgtR, runMs);
    }
  }
  static uint32_t lastRamp = 0, lastPrint = 0;
  uint32_t now = millis();
  if (running && now - startMs >= runMs) { printCounts(); stopMotors(true); }
  if (running && now - lastRamp >= 30) {
    lastRamp = now;
    if (outL < tgtL) outL++;
    if (outR < tgtR) outR++;
    apply(outL, outR);
  }
  if (running && now - lastPrint >= 250) { lastPrint = now; printCounts(); }
}
