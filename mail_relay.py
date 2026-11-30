"""Outgoing email through an SMTP relay (for example Brevo on port 587).

The managed servers hand their mail to their own exim, and some hosting providers block outbound port 25,
so those reports never leave the server.  When a relay is saved here the tool itself sends the Update Center
emails through it instead.  The settings are shared by the whole installation (admin only) and live in the
database; the password is stored encrypted with secret_store (never in config.json or the browser).
"""
import json
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import auth
import secret_store

META_KEY = "smtp_relay"
SMTP_TIMEOUT = 30
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
HOST_RE = re.compile(r"[A-Za-z0-9.-]{1,253}")
FIELDS = ("host", "port", "username", "password", "from_email", "from_name")


class RelayError(Exception):
    """Settings are missing / invalid, or the relay refused the message."""


def _load_raw():
    row = auth._exec("SELECT `value` AS v FROM meta WHERE `key`=?", (META_KEY,), "one")
    try:
        data = json.loads(row["v"]) if row and row.get("v") else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def settings():
    """The saved relay with the password decrypted (for sending only - never return it to a page)."""
    raw = _load_raw()
    out = {k: raw.get(k, "") for k in FIELDS}
    out["password"] = secret_store.decrypt(out["password"]).strip() if out["password"] else ""
    return out


def public_settings():
    """What a page may see: everything except the password, plus whether one is stored."""
    raw = _load_raw()
    out = {k: raw.get(k, "") for k in FIELDS if k != "password"}
    out["has_password"] = bool(raw.get("password"))
    out["configured"] = is_configured()
    return out


def is_configured():
    s = _load_raw()
    return bool(s.get("host") and s.get("port") and s.get("username") and s.get("password") and s.get("from_email"))


def save(data):
    """Validate and store.  An empty password keeps the stored one; clear=True removes the whole relay."""
    data = data if isinstance(data, dict) else {}
    if data.get("clear"):
        auth._upsert_meta(META_KEY, json.dumps({}))
        return public_settings()
    host = str(data.get("host") or "").strip()
    if not HOST_RE.fullmatch(host):
        raise RelayError("Enter the SMTP server name, for example smtp-relay.brevo.com.")
    try:
        port = int(data.get("port") or 587)
    except (TypeError, ValueError):
        raise RelayError("The port must be a number (587 is usual).")
    if not 1 <= port <= 65535:
        raise RelayError("The port must be between 1 and 65535.")
    username = str(data.get("username") or "").strip()
    if not username or len(username) > 254:
        raise RelayError("Enter the SMTP login.")
    from_email = str(data.get("from_email") or "").strip()
    if not EMAIL_RE.fullmatch(from_email):
        raise RelayError("Enter the sender address that is verified in the relay (for example in Brevo > Senders).")
    from_name = re.sub(r"[\r\n]+", " ", str(data.get("from_name") or "").strip())[:80]
    old = _load_raw()
    password = str(data.get("password") or "").strip()      # a pasted key often carries a space / newline
    stored_pw = secret_store.encrypt(password) if password else old.get("password", "")
    if not stored_pw:
        raise RelayError("Enter the SMTP password / key.")
    auth._upsert_meta(META_KEY, json.dumps({"host": host, "port": port, "username": username, "password": stored_pw,
                                            "from_email": from_email, "from_name": from_name}))
    return public_settings()


def _open(cfg):
    ctx = ssl.create_default_context()
    if int(cfg["port"]) == 465:
        return smtplib.SMTP_SSL(cfg["host"], int(cfg["port"]), timeout=SMTP_TIMEOUT, context=ctx)
    conn = smtplib.SMTP(cfg["host"], int(cfg["port"]), timeout=SMTP_TIMEOUT)
    conn.ehlo()
    conn.starttls(context=ctx)
    conn.ehlo()
    return conn


def send(to_list, subject, text, body_html=None):
    """Send one message to every address in to_list.  Returns "sent"; raises RelayError with the relay's reason."""
    to_list = [t for t in (to_list or []) if EMAIL_RE.fullmatch(str(t))]
    if not to_list:
        raise RelayError("no valid recipient")
    if not is_configured():
        raise RelayError("no email relay is saved")
    cfg = settings()
    msg = EmailMessage()
    msg["Subject"] = re.sub(r"[\r\n]+", " ", subject)[:250]
    msg["From"] = formataddr((cfg["from_name"] or "Update Center", cfg["from_email"]))
    msg["To"] = ", ".join(to_list)
    msg["Message-ID"] = make_msgid(domain=cfg["from_email"].split("@", 1)[1])
    msg.set_content(text or "")
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    try:
        with _open(cfg) as conn:
            conn.login(cfg["username"], cfg["password"])
            refused = conn.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        raise RelayError("the relay rejected the login / password (%s %s)" % (e.smtp_code, _text(e.smtp_error)))
    except smtplib.SMTPResponseException as e:
        raise RelayError("the relay refused the message: %s %s" % (e.smtp_code, _text(e.smtp_error)))
    except (smtplib.SMTPException, OSError) as e:
        raise RelayError("could not reach the relay: %s" % (str(e) or type(e).__name__)[:200])
    if refused:
        raise RelayError("refused for: %s" % ", ".join(sorted(refused))[:200])
    return "sent"


def _text(v):
    return (v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v))[:200]
