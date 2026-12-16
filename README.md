# Cooling-loop flow monitor

An Arduino counts pulses from two GR-301 flow sensors, one on the inlet and one on the
outlet of the cooling loop. A Raspberry Pi turns the counts into flow in L/min, sends an
alert when something is wrong, and serves a live status page.

```
GR-301 inlet  ──┐                 USB                          email / Slack
GR-301 outlet ──┴─► Arduino ───────────────► Raspberry Pi ───► alerts
                    (counts pulses)         (flowmon.py)  ───► status page :8080
```

**Alerts are sent when:**

| Problem | Condition (defaults, all set in `config.ini`) |
|---|---|
| Low flow | inlet or outlet flow below `min_flow_lpm` (0.5 L/min) |
| Mismatch / leak | the inlet and outlet flows differ by more than max(0.3 L/min, 15%) |
| Arduino not responding | no data for 15 s (USB unplugged, Arduino crashed) |

A problem has to last 30 s before an alert goes out. A reminder is sent every 60 min while
it lasts, and an all-clear is sent once it has been gone for 60 s. The Pi also sends an
email when it restarts, which flags a reboot or power cut.

## 1. Arduino

Wiring (identical for both sensors):

| Sensor wire | Arduino |
|---|---|
| red | 5V |
| black | GND |
| yellow, **inlet** sensor | pin **2** |
| yellow, **outlet** sensor | pin **3** |

Check the arrows on the sensors: water has to flow in the direction the arrow points.

Upload `arduino/flow_monitor/flow_monitor.ino` with the Arduino IDE (Board: *Arduino Mega
or Mega 2560*; the sketch also runs on an Uno or Nano). Open the Serial Monitor at
**115200 baud** and check that you see one line per second like `D,12,1000,63,61`. The
last two numbers are the inlet and outlet pulse counts; 21 pulses per second is
1 L/min.

The on-board LED stays solid while both sensors see flow and blinks when either one
doesn't. It works without the Pi, so it's handy for checking the wiring.

> Connect the Arduino to the Pi with a **USB cable**. The old setup used the Pi's
> GPIO serial pins. The Mega outputs 5 V logic and the Pi's GPIO pins are 3.3 V, so
> without a level shifter that wiring can damage the Pi.

## 2. Raspberry Pi

```bash
sudo apt install python3-serial          # the only dependency
mkdir -p ~/flowmon && cp -r pi/* ~/flowmon/
cd ~/flowmon
cp config.example.ini config.ini
nano config.ini                           # email settings, recipients, name
python3 test_flowmon.py                   # offline logic test: should print ALL TESTS PASSED
python3 flowmon.py --test-alert           # sends a test email: check that it arrives
python3 flowmon.py                        # run in the foreground, Ctrl-C to stop
```

Then open `http://<pi-hostname>.local:8080/` (or `http://<pi-ip>:8080/`) from a computer
on the same network.

To run it automatically at boot and restart it if it crashes:

```bash
sudo cp flowmon.service /etc/systemd/system/
# if your Pi user isn't "pi", edit User= and the paths in the service file first
sudo systemctl daemon-reload
sudo systemctl enable --now flowmon
journalctl -u flowmon -f                  # live log
```

### Email setup (Gmail)

The simplest option is a dedicated Gmail account with an **App password**: turn on
2-Step Verification, then go to Google Account → Security → App passwords. Put the
account in `username`/`from_addr` and the 16-character app password in `password`.

This replaces the old Gmail API / `token.json` OAuth approach. That approach needs a
browser to re-authorize, and its refresh tokens expire after 7 days if the Google Cloud
app is in "testing" mode, which is a common way for alerts to stop silently. Any other
SMTP server works too (set `smtp_host`, `smtp_port`, `security`).

To get texts, add a Slack webhook in `[webhook]` and turn on Slack mobile notifications.
Carrier email-to-SMS gateways are unreliable; T-Mobile's `tmomail.net` has shut down.

### What if the Pi itself dies?

The monitor can't send an email about its own death, power loss or network loss. For
that, create a free check at a "dead man's switch" service such as healthchecks.io and
put its ping URL in `[heartbeat] url`. The Pi pings it every minute, and the service
emails you if the pings stop.

## 3. Tuning

1. Let the loop run normally and read the flow on the status page.
2. Set `min_flow_lpm` to about 70% of the normal flow.
3. **Calibrate the outlet against the inlet:** two sensors in series on a loop with no
   leak should read the same, but individual GR-301s differ by about 5–10%. The page
   shows the outlet/inlet ratio. If it reads, say, 0.94 under normal flow, set
   `outlet_pulses_per_liter = 1260 * 0.94 = 1184`. After that, tighten `mismatch_rel`
   (10% is reasonable after calibrating).
4. Restart: `sudo systemctl restart flowmon`.

Snooze alerts from the status page during planned maintenance. Everyone on the list is
emailed when someone snoozes. Set `snooze_pin` if the page is reachable by people who
shouldn't be able to snooze.

## Files

| File | Purpose |
|---|---|
| `arduino/flow_monitor/flow_monitor.ino` | pulse counting and serial reports |
| `pi/flowmon.py` | serial reader, alarm logic, CSV log, web server |
| `pi/notify.py` | email (SMTP) and webhook delivery with retries |
| `pi/web/index.html` | status page |
| `pi/config.example.ini` | all settings, with comments |
| `pi/flowmon.service` | systemd unit |
| `pi/test_flowmon.py` | offline test of the alarm logic |

To try the whole Pi side without hardware, run `python3 flowmon.py --simulate`. It
generates fake data that cycles through normal flow, a leak, no flow and the Arduino
going offline. Turn email off (`[email] enabled = no`) unless you want the alerts.
