"""Send mail via mailing-service (/send, type 2 = markdown) with direct SMTP fallback."""
from __future__ import annotations

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import requests

from . import config

log = logging.getLogger("kma.mail")


def _via_service(to: str, subject: str, md: str) -> bool:
    if not config.MAILING_SERVICE_URL:
        return False
    try:
        r = requests.post(f"{config.MAILING_SERVICE_URL}/send",
                          json={"type": "2", "title": subject, "student_mail": to, "body": md}, timeout=15)
        if 200 <= r.status_code < 300:
            log.info("queued mail to %s via mailing-service", to)
            return True
        log.warning("mailing-service returned %s: %s", r.status_code, r.text[:200])
    except requests.RequestException as e:
        log.warning("mailing-service unreachable (%s)", e)
    return False


def _via_smtp(to: str, subject: str, md: str) -> bool:
    host, user, pw = config.env("SMTP_HOST"), config.env("SMTP_USER"), config.env("SMTP_PASS")
    if not (host and user and pw):
        log.error("SMTP fallback not configured (SMTP_HOST/SMTP_USER/SMTP_PASS)")
        return False
    try:
        import markdown as mdlib
        html = mdlib.markdown(md, extensions=["extra", "sane_lists"])
    except ImportError:
        html = "<pre>" + md + "</pre>"
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, config.env("MAIL_FROM", user), to
    msg.attach(MIMEText(md, "plain", "utf-8"))
    msg.attach(MIMEText(f"<div style='font-family:system-ui,sans-serif;max-width:640px'>{html}</div>", "html", "utf-8"))
    try:
        with smtplib.SMTP(host, config.env_int("SMTP_PORT", 587), timeout=30) as s:
            s.starttls()
            s.login(user, pw)
            s.sendmail(msg["From"], [to], msg.as_string())
        log.info("sent mail to %s via SMTP", to)
        return True
    except Exception as e:
        log.error("SMTP send to %s failed: %s", to, e)
        return False


def send(subject: str, md: str, recipients: list[str] | None = None) -> bool:
    recipients = recipients if recipients is not None else config.MAIL_TO
    if not recipients:
        log.warning("MAIL_TO is empty; not sending '%s'", subject)
        return False
    ok = True
    for to in recipients:
        if not (_via_service(to, subject, md) or _via_smtp(to, subject, md)):
            ok = False
    return ok


def article_mail(meta: dict) -> tuple[str, str]:
    url = f"{config.PUBLIC_BASE_URL}/articles/{meta['slug']}"
    cats = ", ".join(meta.get("categories", [])) or "technical deep dive"
    srcs = "\n".join(f"- [{s['domain']}]({s['url']})" for s in meta.get("sources", []))
    subject = f"This week: {meta['title']}"
    md = f"""# {meta['title']}

**{meta['week_label']}** · {meta.get('read_time_minutes', 10)} min read · {cats}

{meta.get('excerpt', '')}

## [Read it here →]({url})

Built from these sources:
{srcs}

---
At the end of the post you can **rate it** and **suggest next week's topic**.
If nobody suggests one, I'll pick a good random topic, leaning towards what you rated highly.
"""
    return subject, md


def alert(subject: str, body: str) -> None:
    send(f"[KMA alert] {subject}", body, config.ALERT_TO)
