"""License Manager storage: licences, events, balance ledger, invoices, settings and reminder prefs.

One SQLite file under "Licence Data/" (gitignored, 0600). It is separate from the WHM server rows, so
removing or editing a server never touches licence history or invoices.
"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import secret_store

BASE = Path(__file__).resolve().parent
DB_PATH = BASE / "Licence Data" / "license_manager.sqlite"
PKT = timezone(timedelta(hours=5))

SETTINGS_DEFAULTS = {
    "auto_renew": False,        # master switch: nothing is renewed automatically until an admin turns it on
    "renew_days": 3,            # auto-renew this many days before expiry
    "monthly_limit": 50.0,      # max automatic spend per calendar month (PKT)
    "low_balance": 10.0,        # warn when the reseller balance drops below this
    "alert_emails": [],
    "business": "",
}
PREF_DEFAULTS = {"reminder_days": 5, "toast_seconds": 0, "notifications": True}

SCHEMA = """
CREATE TABLE IF NOT EXISTS lm_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lm_licences (
  id INTEGER PRIMARY KEY AUTOINCREMENT, product TEXT NOT NULL, ip TEXT NOT NULL, bundle TEXT NOT NULL DEFAULT '',
  expires_on TEXT, expiry_confirmed INTEGER NOT NULL DEFAULT 1, source TEXT NOT NULL DEFAULT 'manual',
  auto_renew INTEGER NOT NULL DEFAULT 0, cancel_at_end INTEGER NOT NULL DEFAULT 0, cancelled_on TEXT,
  note TEXT NOT NULL DEFAULT '', first_seen INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  seen_at INTEGER, missing INTEGER NOT NULL DEFAULT 0, pending TEXT NOT NULL DEFAULT '',
  UNIQUE(product, ip));
CREATE TABLE IF NOT EXISTS lm_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, licence_id INTEGER, at INTEGER NOT NULL, actor TEXT NOT NULL,
  kind TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', amount REAL);
CREATE INDEX IF NOT EXISTS lm_events_licence ON lm_events(licence_id, at);
CREATE TABLE IF NOT EXISTS lm_ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
  amount REAL NOT NULL, balance_after REAL, licence_id INTEGER, invoice_id INTEGER, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS lm_invoices (
  id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL UNIQUE, at INTEGER NOT NULL, actor TEXT NOT NULL,
  kind TEXT NOT NULL, licence_id INTEGER, product TEXT NOT NULL DEFAULT '', ip TEXT NOT NULL DEFAULT '',
  bundle TEXT NOT NULL DEFAULT '', description TEXT NOT NULL, period_from TEXT, period_to TEXT,
  amount REAL NOT NULL, balance_before REAL, balance_after REAL, reference TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS lm_attempts (
  licence_id INTEGER NOT NULL, target TEXT NOT NULL, at INTEGER NOT NULL, result TEXT NOT NULL,
  PRIMARY KEY(licence_id, target));
CREATE TABLE IF NOT EXISTS lm_prefs (username TEXT PRIMARY KEY, settings TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lm_snooze (
  username TEXT NOT NULL, licence_id INTEGER NOT NULL, until_at INTEGER NOT NULL, fingerprint TEXT NOT NULL,
  PRIMARY KEY(username, licence_id));
"""


# Columns added after the first release: (table, column, definition). Old databases get them on first open.
LATER_COLUMNS = (
    # Product key of the cPanel licence on the same IP that gives this add-on for free ('' = a paid licence).
    ("lm_licences", "included_with", "TEXT NOT NULL DEFAULT ''"),
)


def _add_missing_columns(c):
    for table, column, definition in LATER_COLUMNS:
        if column in {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}:
            continue
        try:
            c.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, definition))
        except sqlite3.OperationalError as e:      # another thread added it a moment ago
            if "duplicate column" not in str(e).lower():
                raise


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    c = sqlite3.connect(str(DB_PATH), timeout=30)
    if os.name != "nt":
        os.chmod(DB_PATH, 0o600)
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    _add_missing_columns(c)
    try:
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def now():
    return int(time.time())


def today():
    return datetime.now(PKT).date()


def add_month(day):
    """Same day next month, clamped to the month's last day (Jan 31 -> Feb 28/29)."""
    y, m = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    for d in (day.day, 30, 29, 28):
        try:
            return date(y, m, d)
        except ValueError:
            continue


def add_months(day, months):
    for _ in range(int(months)):
        day = add_month(day)
    return day


def sub_month(day):
    """Same day last month, clamped to the month's last day."""
    y, m = (day.year - 1, 12) if day.month == 1 else (day.year, day.month - 1)
    for d in (day.day, 30, 29, 28):
        try:
            return date(y, m, d)
        except ValueError:
            continue


def valid_date(value):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValueError("Dates must use YYYY-MM-DD.")


# ---- meta / settings --------------------------------------------------------------------------
def meta_get(c, key, default=None):
    row = c.execute("SELECT value FROM lm_meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def meta_set(c, key, value):
    c.execute("INSERT OR REPLACE INTO lm_meta VALUES (?,?)", (key, json.dumps(value)))


def settings(c):
    saved = meta_get(c, "settings", {})
    # Test mode and price overrides were removed on 2026-11-14 at the user's request; ignore old saved values.
    return dict(SETTINGS_DEFAULTS, **{k: v for k, v in saved.items() if k in SETTINGS_DEFAULTS})


def token(c):
    enc = meta_get(c, "token", "")
    return secret_store.decrypt(enc).strip() if enc else ""


def set_token(c, value):
    meta_set(c, "token", secret_store.encrypt(value) if value else "")


def prefs(username):
    with db() as c:
        row = c.execute("SELECT settings FROM lm_prefs WHERE username=?", (username,)).fetchone()
    return dict(PREF_DEFAULTS, **(json.loads(row[0]) if row else {}))


def save_prefs(username, data):
    p = prefs(username)
    for key, top in (("reminder_days", 365), ("toast_seconds", 86400)):
        if key in data:
            try:
                n = int(data[key])
            except (TypeError, ValueError):
                raise ValueError("Reminder days and notification seconds must be whole numbers.")
            if not 0 <= n <= top:
                raise ValueError("%s must be between 0 and %d." % (key.replace("_", " ").capitalize(), top))
            p[key] = n
    if "notifications" in data:
        if not isinstance(data["notifications"], bool):
            raise ValueError("Notifications must be on or off.")
        p["notifications"] = data["notifications"]
    with db() as c:
        c.execute("INSERT OR REPLACE INTO lm_prefs VALUES (?,?)", (username, json.dumps(p)))
    return p


# ---- events / balance / invoices -----------------------------------------------------------------
def event(c, licence_id, actor, kind, detail="", amount=None):
    c.execute("INSERT INTO lm_events(licence_id,at,actor,kind,detail,amount) VALUES (?,?,?,?,?,?)",
              (licence_id, now(), actor, kind, str(detail)[:500], amount))


def delete_event(c, event_id):
    """Remove one history row. Returns True when it existed."""
    return c.execute("DELETE FROM lm_events WHERE id=?", (int(event_id),)).rowcount > 0


def clear_events(c):
    """Remove every history row. Returns how many were removed."""
    return c.execute("DELETE FROM lm_events").rowcount


def balance(c):
    """{"value": float|None, "set_at": ts|None}. None until an admin records the panel balance."""
    return meta_get(c, "balance", {"value": None, "set_at": None})


def ledger_add(c, actor, kind, amount, note="", licence_id=None, invoice_id=None):
    """Move the recorded balance. kind: topup (+), set (difference to the real panel balance), spend (-)."""
    bal = balance(c)
    before = bal["value"]
    after = round((before or 0.0) + amount, 2) if before is not None or kind != "spend" else None
    meta_set(c, "balance", {"value": after, "set_at": bal.get("set_at") if kind == "spend" else now()})
    c.execute("INSERT INTO lm_ledger(at,actor,kind,amount,balance_after,licence_id,invoice_id,note) VALUES (?,?,?,?,?,?,?,?)",
              (now(), actor, kind, round(amount, 2), after, licence_id, invoice_id, str(note)[:300]))
    return before, after


def next_invoice_number(c):
    prefix = "LM-%s-" % today().strftime("%Y%m")
    row = c.execute("SELECT number FROM lm_invoices WHERE number LIKE ? ORDER BY id DESC LIMIT 1", (prefix + "%",)).fetchone()
    seq = int(row[0].rsplit("-", 1)[1]) + 1 if row else 1
    return "%s%04d" % (prefix, seq)


PANEL_REF = "Made in the reseller panel"   # reference on invoices for orders found in the panel
REAL_CHARGE_SPREAD = 0.5     # a balance change is taken as an order's real charge only within +-50% of its listed price
ORDER_WINDOW = 120   # seconds after an order here in which a balance difference is that order's real charge


def set_invoice_amount(c, inv_id, amount):
    """Correct an invoice to the real charge; the licence history row of that charge follows."""
    inv = c.execute("SELECT amount, licence_id FROM lm_invoices WHERE id=?", (inv_id,)).fetchone()
    if not inv:
        return
    amount = round(amount, 2)
    c.execute("UPDATE lm_invoices SET amount=? WHERE id=?", (amount, inv_id))
    ev = c.execute("SELECT id FROM lm_events WHERE licence_id=? AND amount=? ORDER BY id DESC LIMIT 1",
                   (inv["licence_id"], -inv["amount"])).fetchone()
    if ev:
        c.execute("UPDATE lm_events SET amount=? WHERE id=?", (-amount, ev["id"]))


def _near(real, listed):
    return listed > 0 and abs(real - listed) <= listed * REAL_CHARGE_SPREAD


def _recent_order(c, now_ts):
    """The order made here just before this sync (newest ledger row, a spend, inside ORDER_WINDOW), else None."""
    r = c.execute("SELECT * FROM lm_ledger ORDER BY id DESC LIMIT 1").fetchone()
    if r and r["kind"] == "spend" and r["invoice_id"] and now_ts - r["at"] <= ORDER_WINDOW:
        return r
    return None


def sync_balance(c, value, actor="automatic", detected=()):
    """Match the recorded balance to the provider's. Every difference is written to the ledger, so the
    history shows top-ups (recharges) made in the panel and money spent outside this tool.
    detected: invoice ids this sync wrote for panel orders; one of them alone gets the real charge.
    A difference right after an order made here is that order's real charge, not a recharge."""
    bal = balance(c)
    before = bal["value"]
    now_ts = now()
    inv_id = None
    if before is None:
        kind, note, amount = "set", "Balance read from the reseller account", value
    elif abs(value - before) < 0.005:
        meta_set(c, "balance", {"value": value, "set_at": now_ts})
        return None
    else:
        amount = round(value - before, 2)
        order = _recent_order(c, now_ts)
        listed = c.execute("SELECT amount FROM lm_invoices WHERE id=?", (detected[0],)).fetchone()[0] if len(detected) == 1 else 0
        if amount < 0 and _near(-amount, listed):
            inv_id = detected[0]
            set_invoice_amount(c, inv_id, -amount)
            kind, note = "panel", "Paid in the reseller panel"
        elif order and _near(-order["amount"] - amount, -order["amount"]):
            inv_id = order["invoice_id"]
            set_invoice_amount(c, inv_id, -order["amount"] - amount)
            kind, note = "adjust", "Real charge of the last order"
        elif amount > 0:
            kind, note = "topup", "Balance added in the reseller panel"
        else:
            kind, note = "panel", "Spent in the reseller panel (not through this tool)"
    meta_set(c, "balance", {"value": value, "set_at": now_ts})
    c.execute("INSERT INTO lm_ledger(at,actor,kind,amount,balance_after,invoice_id,note) VALUES (?,?,?,?,?,?,?)",
              (now_ts, actor, kind, amount, value, inv_id, note))
    return kind


def add_invoice(c, actor, kind, description, amount, licence=None, period=(None, None), reference="", note="", ledger=True):
    """Record a charge as an invoice. ledger=True also takes it off the recorded balance (orders made here);
    False is for charges found in the panel, whose balance change the provider balance sync already logs."""
    number = next_invoice_number(c)
    bal_before = balance(c)["value"]
    cur = c.execute("""INSERT INTO lm_invoices(number,at,actor,kind,licence_id,product,ip,bundle,description,period_from,period_to,
                       amount,balance_before,balance_after,reference,note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (number, now(), actor, kind, licence["id"] if licence else None, licence["product"] if licence else "",
                     licence["ip"] if licence else "", licence["bundle"] if licence else "", description,
                     period[0], period[1], round(amount, 2), bal_before, None, str(reference)[:200], str(note)[:300]))
    inv_id = cur.lastrowid
    if ledger:
        _, after = ledger_add(c, actor, "spend", -amount, description, licence["id"] if licence else None, inv_id)
        c.execute("UPDATE lm_invoices SET balance_after=? WHERE id=?", (after, inv_id))
    return inv_id


def recharge_number(row):
    """Invoice number of a recharge (ledger row kind 'topup'): fixed by the row, e.g. LM-R-202611-0012."""
    return "LM-R-%s-%04d" % (datetime.fromtimestamp(row["at"], PKT).strftime("%Y%m"), row["id"])


def recharges(c):
    """Balance recharges (top-ups found in the reseller panel), newest first, as invoice-like dicts."""
    out = []
    for r in c.execute("SELECT * FROM lm_ledger WHERE kind='topup' ORDER BY id DESC"):
        after = r["balance_after"]
        out.append({"id": r["id"], "number": recharge_number(r), "at": r["at"], "actor": r["actor"], "kind": "recharge",
                    "description": "Balance recharge", "amount": round(r["amount"], 2), "balance_after": after,
                    "balance_before": round(after - r["amount"], 2) if after is not None else None,
                    "reference": "Added in the reseller panel", "note": r["note"], "licence_id": None,
                    "product": "", "ip": "", "bundle": "", "period_from": None, "period_to": None})
    return out


def recharge(c, ledger_id):
    return next((r for r in recharges(c) if r["id"] == ledger_id), None)


def month_spend(c):
    start = datetime(today().year, today().month, 1, tzinfo=PKT).timestamp()
    row = c.execute("SELECT COALESCE(SUM(-amount),0) FROM lm_ledger WHERE kind='spend' AND at>=?", (int(start),)).fetchone()
    return round(row[0], 2)
