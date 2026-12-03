"""Sends the few e-mails the server needs (password reset codes) over SMTP.

Configured from the environment:

    SMTP_HOST        mail server; e-mail is off while this is empty
    SMTP_PORT        default 587 (465 with SMTP_SECURITY=ssl)
    SMTP_SECURITY    starttls (default), ssl, or none
    SMTP_USER        login, if the server needs one
    SMTP_PASSWORD
    SMTP_FROM        sender address; defaults to SMTP_USER
"""
import logging
import os
import smtplib
import ssl
from email.message import EmailMessage

logger = logging.getLogger("VaultSync")


def _config() -> dict:
    security = os.environ.get("SMTP_SECURITY", "starttls").strip().lower()
    default_port = "465" if security == "ssl" else "587"
    user = os.environ.get("SMTP_USER", "").strip()
    return {
        "host": os.environ.get("SMTP_HOST", "").strip(),
        "port": int(os.environ.get("SMTP_PORT", default_port) or default_port),
        "security": security,
        "user": user,
        "password": os.environ.get("SMTP_PASSWORD", ""),
        "sender": os.environ.get("SMTP_FROM", "").strip() or user,
    }


def is_configured() -> bool:
    cfg = _config()
    return bool(cfg["host"] and cfg["sender"])


def send_mail(to: str, subject: str, body: str) -> None:
    """Sends a plain-text e-mail. Raises on failure; callers decide what to do."""
    cfg = _config()
    if not (cfg["host"] and cfg["sender"]):
        raise RuntimeError("SMTP is not configured")

    msg = EmailMessage()
    msg["From"] = cfg["sender"]
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    context = ssl.create_default_context()
    if cfg["security"] == "ssl":
        server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=context, timeout=20)
    else:
        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
    try:
        if cfg["security"] == "starttls":
            server.starttls(context=context)
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


def send_mail_logged(to: str, subject: str, body: str) -> None:
    """send_mail for background tasks: logs a failure instead of raising."""
    try:
        send_mail(to, subject, body)
        logger.info("📧 MAIL: sent '%s'", subject)
    except Exception as e:
        logger.error("❌ MAIL: could not send '%s': %s", subject, e)
