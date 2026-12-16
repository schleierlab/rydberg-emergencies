/*
  Cooling-loop flow monitor - Arduino side.

  Counts pulses from two hall-effect flow sensors (GREDIA GR-301, F[Hz] = 21 * Q[L/min])
  and reports raw counts to the Raspberry Pi over USB serial once per second.
  All alert logic and thresholds live on the Pi, so tuning never needs a reflash.

  Wiring (both sensors):
    red    -> 5V
    black  -> GND
    yellow -> INLET_PIN / OUTLET_PIN   (internal pull-up enabled)

  Works on Mega 2560 and Uno/Nano: pins 2 and 3 are interrupt-capable on all of them.
  (Other Mega interrupt pins: 18, 19, 20, 21.)

  Serial output, 115200 baud, one line per report:
    D,<seq>,<interval_ms>,<inlet_pulses>,<outlet_pulses>
  Lines starting with '#' are informational (boot banner etc.) and ignored by the Pi.

  The on-board LED (pin 13) gives a local indication independent of the Pi:
    solid on   = both sensors see at least LED_MIN_PULSES per second
    blinking   = at least one sensor is below that
*/

const uint8_t INLET_PIN  = 2;
const uint8_t OUTLET_PIN = 3;
const uint8_t LED_PIN    = LED_BUILTIN;

const unsigned long REPORT_INTERVAL_MS = 1000;
// 21 pulses/s = 1 L/min. 10 pulses/s ~ 0.5 L/min. Only affects the LED, not alerts.
const unsigned long LED_MIN_PULSES = 10;

volatile unsigned long inletCount  = 0;
volatile unsigned long outletCount = 0;

void onInletPulse()  { inletCount++; }
void onOutletPulse() { outletCount++; }

unsigned long lastReport = 0;
unsigned long seq = 0;
bool flowOk = false;

void setup() {
  Serial.begin(115200);
  pinMode(INLET_PIN, INPUT_PULLUP);
  pinMode(OUTLET_PIN, INPUT_PULLUP);
  pinMode(LED_PIN, OUTPUT);
  attachInterrupt(digitalPinToInterrupt(INLET_PIN),  onInletPulse,  FALLING);
  attachInterrupt(digitalPinToInterrupt(OUTLET_PIN), onOutletPulse, FALLING);
  Serial.println(F("# flowmon v1 ready: D,seq,interval_ms,inlet_pulses,outlet_pulses"));
  lastReport = millis();
}

void loop() {
  unsigned long now = millis();
  unsigned long elapsed = now - lastReport;   // unsigned math handles millis() rollover

  if (elapsed >= REPORT_INTERVAL_MS) {
    noInterrupts();
    unsigned long inlet  = inletCount;
    unsigned long outlet = outletCount;
    inletCount  = 0;
    outletCount = 0;
    interrupts();
    lastReport = now;

    Serial.print(F("D,"));
    Serial.print(seq++);
    Serial.print(',');
    Serial.print(elapsed);
    Serial.print(',');
    Serial.print(inlet);
    Serial.print(',');
    Serial.println(outlet);

    // Scale threshold to actual interval so the LED test is per-second.
    unsigned long minPulses = LED_MIN_PULSES * elapsed / 1000;
    flowOk = (inlet >= minPulses) && (outlet >= minPulses);
  }

  // LED: solid when flowing, 2 Hz blink otherwise
  digitalWrite(LED_PIN, flowOk ? HIGH : ((now / 250) % 2));
}
