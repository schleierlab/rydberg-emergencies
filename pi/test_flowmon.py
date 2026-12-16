"""Offline test of the alarm logic: drives Monitor on a fake clock. Run: python3 test_flowmon.py"""
import configparser, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import flowmon

cfg = configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)
cfg.read(HERE / "config.example.ini")
cfg["general"]["log_dir"] = tempfile.mkdtemp()

class FakeNotifier:
    def __init__(self): self.sent = []
    def send(self, subject, body): self.sent.append((T, subject, body))

notif = FakeNotifier()
T = 1_000_000.0
m = flowmon.Monitor(cfg, notif)
m.started = T
PPL = 1260

def run(seconds, q_in, q_out, offline=False):
    global T
    for _ in range(int(seconds)):
        T += 1
        if not offline and q_in is not None:
            m.add_sample(flowmon.Sample(T, 1.0, round(q_in * PPL / 60), round(q_out * PPL / 60)))
        m.tick(T)

def subjects(): return [s for _, s, _ in notif.sent]

assert flowmon.parse_line("D,5,1000,42,40", 0).inlet == 42
assert flowmon.parse_line("garbage", 0) is None and flowmon.parse_line("D,1,0,1,1", 0) is None

run(120, 3.0, 2.95);                           assert subjects() == [], subjects()
q = m.flows(T); assert abs(q[0] - 3.0) < 0.05, q
# short glitch (< alert_delay 30 s): no alert
run(20, 0.0, 0.0); run(30, 3.0, 3.0);         assert subjects() == [], subjects()
# real flow loss
run(40, 0.0, 0.0)
assert len(subjects()) == 1 and subjects()[0].startswith("ALERT"), subjects()
print("ALERT email body:\n" + notif.sent[0][2])
# persists 61 min -> one reminder
run(61 * 60, 0.0, 0.0)
assert sum(s.startswith("REMINDER") for s in subjects()) == 1, subjects()
# recovers -> RESOLVED after clear_delay (60 s)
run(90, 3.0, 3.0);                             assert subjects()[-1].startswith("RESOLVED"), subjects()
n = len(subjects())
# leak: outlet 30% low
run(45, 3.0, 2.1);                             assert "mismatch" in subjects()[-1].lower() or "ALERT" in subjects()[-1], subjects()[n:]
assert len(subjects()) == n + 1
print("Mismatch subject:", subjects()[-1])
run(90, 3.0, 3.0);                             assert subjects()[-1].startswith("RESOLVED")
# within tolerance (10%) -> nothing
n = len(subjects()); run(120, 3.0, 2.75);      assert len(subjects()) == n, subjects()[n:]
# Arduino goes silent
run(50, None, None, offline=True)
assert subjects()[-1].startswith("ALERT") and "Arduino" in notif.sent[-1][2], subjects()[-1]
print("Offline subject:", subjects()[-1])
run(90, 3.0, 3.0);                             assert subjects()[-1].startswith("RESOLVED")
# snooze: no alert while snoozed, alert once snooze ends
m.snooze(10, "tester")   # uses real time.time() for snooze_until; emulate via fake clock below
m.snooze_until = T + 600
n = len(subjects()); run(300, 0.0, 0.0)
assert len(subjects()) == n, subjects()[n:]
assert m.snoozed(T) and m.messages
run(310, 0.0, 0.0);                            assert subjects()[-1].startswith("ALERT"), subjects()[n:]
print("\nAll subjects in order:")
for s in subjects(): print("  ", s)
print("\nALL TESTS PASSED")
