"""Alert delivery: email over SMTP and an optional Slack-compatible webhook.

Messages are queued and sent from a background thread with retries, so a slow or
unreachable mail server never blocks the monitoring loop.
"""

import json
import logging
import queue
import smtplib
import ssl
import threading
import time
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate

log = logging.getLogger("flowmon.notify")

RETRY_DELAYS_S = [10, 30, 60, 120, 300]  # then give up on that message


class Notifier:
    def __init__(self, cfg, on_event=None):
        self.prefix = cfg.get("general", "name", fallback="Cooling loop")

        self.email_enabled = cfg.getboolean("email", "enabled", fallback=False)
        self.smtp_host = cfg.get("email", "smtp_host", fallback="smtp.gmail.com")
        self.smtp_port = cfg.getint("email", "smtp_port", fallback=587)
        self.security = cfg.get("email", "security", fallback="starttls").lower()
        self.username = cfg.get("email", "username", fallback="")
        self.password = cfg.get("email", "password", fallback="")
        self.from_addr = cfg.get("email", "from_addr", fallback=self.username)
        to = cfg.get("email", "to", fallback="").replace("\n", ",")
        self.recipients = [a.strip() for a in to.split(",") if a.strip()]

        self.webhook_url = cfg.get("webhook", "url", fallback="").strip()

        self.on_event = on_event or (lambda kind, text: None)
        self._q = queue.Queue()
        threading.Thread(target=self._worker, daemon=True, name="notify").start()

        if self.email_enabled and not self.recipients:
            log.warning("Email enabled but no recipients in [email] to =")
        if not self.channels():
            log.warning("No notification channel configured - alerts will only be logged!")

    # -- public -------------------------------------------------------------

    def channels(self):
        out = []
        if self.email_enabled and self.recipients:
            out.append(("email", self._send_email))
        if self.webhook_url:
            out.append(("webhook", self._send_webhook))
        return out

    def send(self, subject, body):
        """Queue a message for all channels (non-blocking)."""
        log.info("Queueing notification: %s", subject)
        self._q.put((subject, body))

    def send_now(self, subject, body):
        """Send synchronously, raising on the first failure. Used by --test-alert."""
        chans = self.channels()
        if not chans:
            raise RuntimeError("No notification channel configured (see [email] / [webhook])")
        for name, fn in chans:
            fn(subject, body)
            print(f"  {name}: sent")

    # -- internals ------------------------------------------------------------

    def _worker(self):
        while True:
            subject, body = self._q.get()
            for name, fn in self.channels():
                for attempt in range(len(RETRY_DELAYS_S) + 1):
                    try:
                        fn(subject, body)
                        self.on_event("sent", f"{name}: {subject}")
                        break
                    except Exception as e:  # network, auth, DNS, ...
                        log.warning("%s send failed (attempt %d): %s", name, attempt + 1, e)
                        if attempt == len(RETRY_DELAYS_S):
                            self.on_event("error", f"{name} failed, gave up: {subject} ({e})")
                        else:
                            time.sleep(RETRY_DELAYS_S[attempt])

    def _send_email(self, subject, body):
        msg = EmailMessage()
        msg["Subject"] = f"[{self.prefix}] {subject}"
        msg["From"] = self.from_addr
        msg["To"] = ", ".join(self.recipients)
        msg["Date"] = formatdate(localtime=True)
        msg.set_content(body)

        ctx = ssl.create_default_context()
        if self.security == "ssl":
            smtp = smtplib.SMTP_SSL(self.smtp_host, self.smtp_port, timeout=30, context=ctx)
        else:
            smtp = smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30)
        with smtp:
            if self.security == "starttls":
                smtp.starttls(context=ctx)
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)

    def _send_webhook(self, subject, body):
        payload = json.dumps({"text": f"*[{self.prefix}] {subject}*\n{body}"}).encode()
        req = urllib.request.Request(
            self.webhook_url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
