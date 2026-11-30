"""Server Terminal storage: every terminal session and every command run in it, with its output.

One SQLite file under "Terminal Data/" (gitignored, 0600), next to the other per-tool data folders. The
Activity Logs keep one line per command that points here ("[ref term:<session id>]"), so the full output
can be opened from the log without putting large outputs into the shared log table.
"""
import hashlib
import hmac
import json
import os
import secrets
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "Terminal Data" / "terminal.sqlite"
OUTPUT_LIMIT = 100_000          # characters of output kept per command (the start and the end are kept)

SCHEMA = """
CREATE TABLE IF NOT EXISTS term_sessions (
  id TEXT PRIMARY KEY, username TEXT NOT NULL, role TEXT NOT NULL, server_id TEXT NOT NULL DEFAULT '',
  server_name TEXT NOT NULL DEFAULT '', host TEXT NOT NULL DEFAULT '', opened_at INTEGER NOT NULL,
  closed_at INTEGER, close_reason TEXT NOT NULL DEFAULT '', commands INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS term_commands (
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, at INTEGER NOT NULL, username TEXT NOT NULL,
  command TEXT NOT NULL, exit_code INTEGER, output TEXT NOT NULL DEFAULT '', truncated INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS term_commands_session ON term_commands(session_id, id);
CREATE INDEX IF NOT EXISTS term_sessions_user ON term_sessions(username, opened_at);
CREATE TABLE IF NOT EXISTS term_prefs (username TEXT PRIMARY KEY, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS term_auth (username TEXT PRIMARY KEY, hash TEXT NOT NULL DEFAULT '', changed_at INTEGER,
  failed INTEGER NOT NULL DEFAULT 0, locked_until INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS term_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    fresh = not DB_PATH.exists()
    c = sqlite3.connect(str(DB_PATH), timeout=30)
    c.row_factory = sqlite3.Row
    try:
        if fresh:
            try:
                os.chmod(DB_PATH, 0o600)
            except OSError:
                pass
        c.executescript(SCHEMA)
        yield c
        c.commit()
    finally:
        c.close()


def now():
    return int(time.time())


def clip(text, limit=OUTPUT_LIMIT):
    """(text, truncated): long output keeps its first and last part, the middle is marked as cut."""
    text = text or ""
    if len(text) <= limit:
        return text, False
    half = limit // 2
    return text[:half] + "\n\n... [%d characters not kept] ...\n\n" % (len(text) - 2 * half) + text[-half:], True


def open_session(sid, username, role, server):
    with db() as c:
        c.execute("INSERT INTO term_sessions(id,username,role,server_id,server_name,host,opened_at) VALUES (?,?,?,?,?,?,?)",
                  (sid, username, role, str(server.get("id") or ""), server.get("name") or "", server.get("host") or "", now()))


def close_session(sid, reason):
    with db() as c:
        c.execute("UPDATE term_sessions SET closed_at=?, close_reason=? WHERE id=? AND closed_at IS NULL", (now(), reason[:200], sid))


def close_all_open(reason):
    """At start-up: sessions of the previous run of the app ended with it."""
    with db() as c:
        return c.execute("UPDATE term_sessions SET closed_at=?, close_reason=? WHERE closed_at IS NULL", (now(), reason)).rowcount


def add_command(sid, username, command, exit_code, output):
    output, cut = clip(output)
    with db() as c:
        cur = c.execute("INSERT INTO term_commands(session_id,at,username,command,exit_code,output,truncated) VALUES (?,?,?,?,?,?,?)",
                        (sid, now(), username, command[:4000], exit_code, output, int(cut)))
        c.execute("UPDATE term_sessions SET commands=commands+1 WHERE id=?", (sid,))
        return cur.lastrowid


def session(sid):
    with db() as c:
        r = c.execute("SELECT * FROM term_sessions WHERE id=?", (sid,)).fetchone()
        return dict(r) if r else None


def commands(sid):
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM term_commands WHERE session_id=? ORDER BY id", (sid,))]


# ---- per-user terminal settings (font size and keyboard shortcuts) ------------------------------------------
# action -> (label, default key). Keys are written like "Ctrl+Shift+C", "Alt+ArrowLeft" or "F2".
SHORTCUTS = {
    "copy": ("Copy the selected text", "Ctrl+Shift+C"),
    "paste": ("Paste", "Ctrl+Shift+V"),
    "duplicate": ("New terminal on the same server", "Ctrl+Shift+D"),
    "close_tab": ("Close this terminal", "Ctrl+Shift+W"),
    "next_tab": ("Next terminal", "Ctrl+Shift+ArrowRight"),
    "prev_tab": ("Previous terminal", "Ctrl+Shift+ArrowLeft"),
    "font_up": ("Bigger text", "Ctrl+Shift+ArrowUp"),
    "font_down": ("Smaller text", "Ctrl+Shift+ArrowDown"),
    "clear": ("Clear the screen", "Ctrl+Shift+K"),
    "full_screen": ("Full screen on / off", "Ctrl+Shift+F"),
}
FONT_MIN, FONT_MAX, FONT_DEFAULT = 10, 24, 14
_KEY_RE = re.compile(r"^(Ctrl\+)?(Alt\+)?(Shift\+)?(Meta\+)?([A-Z0-9]|F([1-9]|1[0-2])|Arrow(Up|Down|Left|Right)|Page(Up|Down)|Home|End|Insert|Delete|Tab|Enter|Space|Escape|Backspace|[-=\[\];',./`\\])$")


def default_prefs():
    return {"font_size": FONT_DEFAULT, "shortcuts": {k: v[1] for k, v in SHORTCUTS.items()}}


def clean_prefs(data):
    """Checked settings (ValueError with a readable message when something is wrong)."""
    out = default_prefs()
    if not isinstance(data, dict):
        raise ValueError("Settings must be an object.")
    if "font_size" in data:
        try:
            size = int(data["font_size"])
        except (TypeError, ValueError):
            raise ValueError("Text size must be a number.")
        out["font_size"] = max(FONT_MIN, min(FONT_MAX, size))
    keys = data.get("shortcuts") or {}
    if not isinstance(keys, dict):
        raise ValueError("Shortcuts must be an object.")
    used = {}
    for action, combo in keys.items():
        if action not in SHORTCUTS:
            continue
        combo = str(combo or "").strip()
        if combo == "":
            out["shortcuts"][action] = ""          # turned off
            continue
        if not _KEY_RE.match(combo) or not re.match(r"^(Ctrl|Alt|Meta)\+", combo) and not re.match(r"^F\d", combo):
            raise ValueError("%s: use a key with Ctrl, Alt or Meta (or F1-F12), for example Ctrl+Shift+C." % SHORTCUTS[action][0])
        out["shortcuts"][action] = combo
    for action, combo in out["shortcuts"].items():
        if combo and combo in used:
            raise ValueError("%s is used twice (%s and %s)." % (combo, SHORTCUTS[used[combo]][0], SHORTCUTS[action][0]))
        used[combo] = action
    return out


def get_prefs(username):
    with db() as c:
        r = c.execute("SELECT settings FROM term_prefs WHERE username=?", (username,)).fetchone()
    try:
        return clean_prefs(json.loads(r["settings"])) if r else default_prefs()
    except ValueError:
        return default_prefs()


def save_prefs(username, data):
    prefs = clean_prefs(data)
    with db() as c:
        c.execute("INSERT OR REPLACE INTO term_prefs(username, settings) VALUES (?,?)", (username, json.dumps(prefs)))
    return prefs


# ---- terminal password (a second lock in front of the root shells) ------------------------------------------
# Each user unlocks the terminal with a password: their own one when they set it, else the default one an admin
# set. Only salted PBKDF2 hashes are stored. Five wrong tries lock that user out for LOCKOUT_SECONDS.
PBKDF_ROUNDS = 200_000
PASSWORD_MIN, PASSWORD_MAX = 8, 128
MAX_FAILS, LOCKOUT_SECONDS = 5, 300


def _hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF_ROUNDS).hex()
    return "pbkdf2$%d$%s$%s" % (PBKDF_ROUNDS, salt, digest)


def _verify(password, stored):
    try:
        _algo, rounds, salt, digest = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(rounds)).hex()
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(got, digest)


def check_new_password(password):
    if not isinstance(password, str) or not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise ValueError("The terminal password must be %d to %d characters." % (PASSWORD_MIN, PASSWORD_MAX))
    return password


def _row(c, username):
    return c.execute("SELECT * FROM term_auth WHERE username=?", (username,)).fetchone()


def lock_state(username):
    """{"own": has own password, "default": a default exists, "locked_until": ts or 0}"""
    with db() as c:
        r = _row(c, username)
        d = c.execute("SELECT value FROM term_meta WHERE key='default_hash'").fetchone()
    return {"own": bool(r and r["hash"]), "default": bool(d and d["value"]),
            "locked_until": r["locked_until"] if r and r["locked_until"] > now() else 0}


def verify_password(username, password):
    """True when right. Raises PermissionError while locked out (message says for how long)."""
    with db() as c:
        r = _row(c, username)
        if r and r["locked_until"] > now():
            raise PermissionError("Too many wrong passwords. Try again in %d minute(s)." % ((r["locked_until"] - now()) // 60 + 1))
        stored = r["hash"] if r and r["hash"] else ""
        if not stored:
            d = c.execute("SELECT value FROM term_meta WHERE key='default_hash'").fetchone()
            stored = d["value"] if d else ""
        if not stored:
            raise PermissionError("No terminal password is set yet. An admin has to set it first.")
        ok = isinstance(password, str) and _verify(password, stored)
        c.execute("INSERT OR IGNORE INTO term_auth(username) VALUES (?)", (username,))
        if ok:
            c.execute("UPDATE term_auth SET failed=0, locked_until=0 WHERE username=?", (username,))
        else:
            failed = (r["failed"] if r else 0) + 1
            until = now() + LOCKOUT_SECONDS if failed >= MAX_FAILS else 0
            c.execute("UPDATE term_auth SET failed=?, locked_until=? WHERE username=?",
                      (0 if until else failed, until, username))
        return ok


def set_own_password(username, password):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO term_auth(username) VALUES (?)", (username,))
        c.execute("UPDATE term_auth SET hash=?, changed_at=?, failed=0, locked_until=0 WHERE username=?",
                  (_hash(check_new_password(password)), now(), username))


def clear_own_password(username):
    """Back to the default password (admin reset)."""
    with db() as c:
        return c.execute("UPDATE term_auth SET hash='', failed=0, locked_until=0 WHERE username=?", (username,)).rowcount


def set_default_password(password):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO term_meta(key, value) VALUES ('default_hash', ?)", (_hash(check_new_password(password)),))
