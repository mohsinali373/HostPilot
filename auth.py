import os
import json
import hmac
import time
import hashlib
import secrets
import string
import threading

import secret_store

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_CFG_FILE = os.path.join(BASE_DIR, "auth_db.json")
LEGACY_JSON = os.path.join(BASE_DIR, "users.json")

ALL_TOOLS = ["ssl", "cf_setup", "whm_db", "site_builder", "migrator", "purge", "dns_manager", "wp", "wp_migrate", "wp_rebuild", "redirect", "suspend", "transfer", "cf", "whm", "licences", "terminal", "updates"]
TOOL_LABELS = {
    "ssl": "Bulk SSL Manager",
    "cf_setup": "Cloudflare Domain Setup",
    "whm_db": "WHM Database Creator",
    "site_builder": "WP Site Builder",
    "migrator": "Cloudflare IP Replacer",
    "purge": "Cloudflare Cache Purger",
    "dns_manager": "DNS & Zone Manager",
    "wp": "WordPress Manage",
    "wp_migrate": "WP Migration & Cleanup",
    "wp_rebuild": "WP Rebuild & Clean",
    "redirect": "HTTPS Redirect Manager",
    "suspend": "Account Suspend / Unsuspend",
    "transfer": "WHM Transfer Tool",
    "cf": "Cloudflare Accounts",
    "whm": "WHM Server Settings",
    "licences": "License Manager",
    "terminal": "Server Terminal",
    "updates": "Update Center",
}

SESSION_HOURS = 12
_lock = threading.Lock()
PBKDF_ROUNDS = 200_000

USING_MYSQL = True

def _mysql_cfg():
    if os.path.exists(DB_CFG_FILE):
        try:
            with open(DB_CFG_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return None

_db_engine = None

def _connect():
    """MySQL when auth_db.json names one, else the local SQLite file.

    The choice is made once: if MySQL cannot be reached the first time, the
    app runs on SQLite (a test copy on a PC). Once MySQL has answered, a later
    hiccup is retried and then raised - never quietly switched to SQLite,
    which would split users and logs across two databases until a restart.
    """
    global _db_engine
    if _db_engine == "sqlite":
        import sqlite3
        db_path = os.path.join(BASE_DIR, "auth_local.sqlite")
        conn = sqlite3.connect(db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn, "sqlite"

    cfg = _mysql_cfg()
    if cfg and cfg.get("type") == "mysql":
        import pymysql
        tries = 3 if _db_engine == "mysql" else 1
        last = None
        for attempt in range(tries):
            try:
                conn = pymysql.connect(
                    host=cfg.get("host", "localhost"),
                    port=int(cfg.get("port", 3306)),
                    user=cfg.get("user", "root"),
                    password=cfg.get("password", ""),
                    database=cfg.get("database", ""),
                    charset="utf8mb4",
                    autocommit=False,
                    cursorclass=pymysql.cursors.DictCursor,
                    connect_timeout=5
                )
                _db_engine = "mysql"
                return conn, "mysql"
            except Exception as e:
                last = e
                if attempt < tries - 1:
                    time.sleep(0.5 * (attempt + 1))
        if _db_engine == "mysql":
            raise last
        print(f"[auth] MySQL not reachable ({last}) - using the local SQLite database instead.", flush=True)
        _db_engine = "sqlite"

    import sqlite3
    db_path = os.path.join(BASE_DIR, "auth_local.sqlite")
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn, "sqlite"

def _exec(sql, args=(), fetch=None):
    conn, engine = _connect()
    try:
        cur = conn.cursor()
        if engine == "mysql":
            cur.execute(sql.replace("?", "%s"), args)
        else:
            cur.execute(sql, args)
        if fetch == "one":
            row = cur.fetchone()
            out = dict(row) if row else None
        elif fetch == "all":
            out = [dict(r) for r in cur.fetchall()]
        else:
            out = cur.rowcount
        conn.commit()
        return out
    finally:
        conn.close()

def _exec_script(statements):
    conn, engine = _connect()
    try:
        cur = conn.cursor()
        for sql, args in statements:
            if engine == "mysql":
                cur.execute(sql.replace("?", "%s"), args)
            else:
                cur.execute(sql, args)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

def _hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF_ROUNDS).hex()

def _new_salt():
    return secrets.token_hex(16)

def _init_db():
    conn, engine = _connect()
    auto_inc = "AUTO_INCREMENT" if engine == "mysql" else "AUTOINCREMENT"
    conn.close()
    _exec("CREATE TABLE IF NOT EXISTS meta (`key` VARCHAR(191) PRIMARY KEY, `value` TEXT)")
    _exec("""CREATE TABLE IF NOT EXISTS users (
        username VARCHAR(191) PRIMARY KEY, salt TEXT NOT NULL, hash TEXT NOT NULL,
        role VARCHAR(20) NOT NULL DEFAULT 'user', tools TEXT NOT NULL, enabled TINYINT NOT NULL DEFAULT 1,
        created_at BIGINT DEFAULT NULL)""")
    _exec(f"""CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY {auto_inc}, ts BIGINT NOT NULL, username VARCHAR(191),
        role VARCHAR(20), tool VARCHAR(40), action VARCHAR(120), detail TEXT)""")
    _exec(f"""CREATE TABLE IF NOT EXISTS password_history (
        id INTEGER PRIMARY KEY {auto_inc}, username VARCHAR(191) NOT NULL, changed_at BIGINT NOT NULL,
        changed_by VARCHAR(191), method VARCHAR(40), salt TEXT, hash TEXT)""")
    _exec("""CREATE TABLE IF NOT EXISTS whm_servers (
        id VARCHAR(40) PRIMARY KEY, name VARCHAR(191), host VARCHAR(191), port INT DEFAULT 2087,
        token TEXT, username VARCHAR(64) DEFAULT 'root', active TINYINT DEFAULT 0,
        ssh_enabled TINYINT DEFAULT 0, ssh_port INT DEFAULT 22, ssh_key_name VARCHAR(120),
        ssh_pub_key TEXT, ssh_priv_key TEXT, ssh_passphrase TEXT)""")
    for col, col_def in [("ssh_enabled", "TINYINT DEFAULT 0"), ("ssh_port", "INT DEFAULT 22"),
                         ("ssh_key_name", "VARCHAR(120)"), ("ssh_pub_key", "TEXT"),
                         ("ssh_priv_key", "TEXT"), ("ssh_passphrase", "TEXT")]:
        try:
            _exec(f"ALTER TABLE whm_servers ADD COLUMN {col} {col_def}")
        except Exception:
            pass
    _exec(f"""CREATE TABLE IF NOT EXISTS cf_accounts (
        id INTEGER PRIMARY KEY {auto_inc}, name VARCHAR(191), email VARCHAR(191), token TEXT, api_key TEXT)""")
    _exec("""CREATE TABLE IF NOT EXISTS sessions (
        sid VARCHAR(64) PRIMARY KEY, username VARCHAR(191) NOT NULL, created_at BIGINT NOT NULL)""")
    try:
        _exec("CREATE INDEX idx_sessions_user ON sessions(username)")
    except Exception:
        pass
    try:
        _exec("CREATE INDEX idx_audit_ts ON audit(ts)")
    except Exception:
        pass
    try:
        _exec("CREATE INDEX idx_pwh_user ON password_history(username)")
    except Exception:
        pass
    # Users live in the database only (add the first admin with `python create_admin.py`). No account
    # and no secret is written from this source file.
    if _exec("SELECT COUNT(*) AS n FROM users", (), "one")["n"] == 0:
        print("[auth] The users table is empty, so nobody can sign in yet. "
              "Add the first admin with:  python create_admin.py", flush=True)

def _get_meta(key, default=None):
    row = _exec("SELECT `value` AS v FROM meta WHERE `key`=?", (key,), "one")
    return row["v"] if row else default

def _set_meta(key, value):
    if _exec("SELECT 1 AS x FROM meta WHERE `key`=?", (key,), "one"):
        _exec("UPDATE meta SET `value`=? WHERE `key`=?", (value, key))
    else:
        _exec("INSERT INTO meta (`key`, `value`) VALUES (?, ?)", (key, value))

def _migrate_legacy():
    if not os.path.exists(LEGACY_JSON):
        return
    try:
        with open(LEGACY_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    if data.get("secret") and not _get_meta("secret"):
        _set_meta("secret", data["secret"])
    for u in data.get("users", []):
        try:
            if not _exec("SELECT 1 AS x FROM users WHERE username=?", (u["username"],), "one"):
                _exec("INSERT INTO users (username,salt,hash,role,tools,enabled) VALUES (?,?,?,?,?,1)",
                      (u["username"], u.get("salt", ""), u.get("hash", ""),
                       u.get("role", "user"), json.dumps(u.get("tools", []))))
        except Exception:
            pass
    try:
        os.rename(LEGACY_JSON, LEGACY_JSON + ".migrated")
    except Exception:
        pass

def ensure_seed():
    with _lock:
        _init_db()
        _migrate_legacy()
        if not _get_meta("secret"):
            _set_meta("secret", secrets.token_hex(32))
        return _get_meta("secret", "change-me")

def _row_to_user(row):
    return {"username": row["username"], "role": row["role"],
            "tools": json.loads(row["tools"] or "[]"), "enabled": bool(row["enabled"])}

# Wrong-password throttle, per username (not per IP: behind the .htaccess proxy every request comes
# from 127.0.0.1). Unknown names are counted too, so the answer never reveals whether a user exists.
LOGIN_MAX_FAILS = 10          # wrong passwords inside LOGIN_WINDOW ...
LOGIN_WINDOW = 10 * 60
LOGIN_LOCK = 60               # ... lock that username for this many seconds
_FAILS = {}                   # name -> [count, window_start, locked_until]
_DUMMY_SALT = "00" * 16

def login_wait(username):
    """Seconds the name must still wait before it may try again (0 = free to try)."""
    key = (username or "").strip().lower()
    with _lock:
        rec = _FAILS.get(key)
        return max(0, int(rec[2] - time.time()) + 1) if rec and rec[2] > time.time() else 0

def login_failed(username):
    key = (username or "").strip().lower()
    now = time.time()
    with _lock:
        if len(_FAILS) > 5000:
            for k in [k for k, v in _FAILS.items() if v[2] < now and now - v[1] > LOGIN_WINDOW]:
                del _FAILS[k]
        rec = _FAILS.get(key)
        if not rec or now - rec[1] > LOGIN_WINDOW:
            rec = _FAILS[key] = [0, now, 0.0]
        rec[0] += 1
        if rec[0] >= LOGIN_MAX_FAILS:
            rec[0], rec[1], rec[2] = 0, now, now + LOGIN_LOCK
            return True                     # this failure started a lock
    return False

# A real (non-admin) account is switched OFF after ACCOUNT_MAX_FAILS wrong passwords in a row and stays off until an
# administrator turns it back on in Users & Access. The admin account is never locked, however many times it is tried.
ACCOUNT_MAX_FAILS = 3
ACCOUNT_FAIL_WINDOW = 30 * 60
_ACCT_FAILS = {}                      # lower-case username -> [wrong passwords, time of the first one]

def account_failed(username):
    key = (username or "").strip().lower()
    now = time.time()
    with _lock:
        rec = _ACCT_FAILS.get(key)
        if not rec or now - rec[1] > ACCOUNT_FAIL_WINDOW:
            rec = [0, now]
        rec[0] += 1
        _ACCT_FAILS[key] = rec
        return rec[0]

def account_ok(username):
    with _lock:
        _ACCT_FAILS.pop((username or "").strip().lower(), None)

def lock_account(username):
    """Switch the account off because of wrong passwords (the Users page shows it OFF)."""
    with _lock:
        row = _exec("SELECT role FROM users WHERE username=?", (username,), "one")
        if not row or row["role"] == "admin":
            return False
        _exec("UPDATE users SET enabled=0 WHERE username=?", (username,))
        _ACCT_FAILS.pop((username or "").strip().lower(), None)
    _set_meta("locked:" + username.strip().lower(), "1")
    return True

def is_locked(username):
    return _get_meta("locked:" + (username or "").strip().lower()) == "1"

def login_ok(username):
    with _lock:
        _FAILS.pop((username or "").strip().lower(), None)

# Server-side sessions: the cookie only carries a random sid, and a request is accepted only while that
# sid is in the table. Logout and password changes delete rows, so a copied cookie stops working.
def new_session(username):
    now = int(time.time())
    sid = secrets.token_urlsafe(32)
    try:
        _exec("DELETE FROM sessions WHERE created_at<?", (now - SESSION_HOURS * 3600,))     # expired ones
    except Exception:
        pass
    _exec("INSERT INTO sessions (sid, username, created_at) VALUES (?, ?, ?)", (sid, username, now))
    return sid

def session_valid(sid, username):
    if not sid:
        return False
    row = _exec("SELECT username FROM sessions WHERE sid=?", (str(sid),), "one")
    return bool(row and str(row["username"]).lower() == str(username or "").lower())

def end_session(sid):
    if sid:
        _exec("DELETE FROM sessions WHERE sid=?", (str(sid),))

def end_user_sessions(username, keep_sid=None):
    """Sign a user out everywhere, except the session named in keep_sid."""
    if keep_sid:
        _exec("DELETE FROM sessions WHERE LOWER(username)=LOWER(?) AND sid<>?", (username, str(keep_sid)))
    else:
        _exec("DELETE FROM sessions WHERE LOWER(username)=LOWER(?)", (username,))

def verify(username, password):
    u_clean = (username or "").strip().lower()
    # only real usernames sign in ("admin" / "root" used to stand for the first admin account)
    row = _exec("SELECT * FROM users WHERE LOWER(username)=?", (u_clean,), "one")
    if not row:
        _hash(password, _DUMMY_SALT)        # same cost as a real check, so timing does not reveal the name
        return ("invalid", None)
    valid = False
    # (typing the stored hash itself used to be accepted as the password -
    # anyone holding the SQL dump could log in that way)
    stored = row["hash"].lower().encode("utf-8")
    if hmac.compare_digest(_hash(password, row["salt"]).encode("utf-8"), row["hash"].encode("utf-8")):
        valid = True
    elif hmac.compare_digest(hashlib.md5(password.encode("utf-8")).hexdigest().encode("utf-8"), stored):
        valid = True
    elif hmac.compare_digest(hashlib.sha256(password.encode("utf-8")).hexdigest().encode("utf-8"), stored):
        valid = True
    if not valid:
        return ("invalid", None)
    if not row["enabled"]:
        return ("disabled", None)
    return ("ok", _row_to_user(row))

def get_user(username):
    u_clean = (username or "").strip().lower()
    row = _exec("SELECT * FROM users WHERE LOWER(username)=?", (u_clean,), "one")
    return _row_to_user(row) if row else None

def list_users(include_admin=False):
    rows = _exec("SELECT * FROM users ORDER BY role DESC, username ASC", (), "all")
    users = [_row_to_user(r) for r in rows]
    if not include_admin:
        users = [u for u in users if u["role"] != "admin"]
    return users

def create_user(username, password, tools, role="user"):
    username = (username or "").strip()
    if not username or not password:
        return False, "Username and password are required."
    if not username.replace("_", "").replace("-", "").replace(".", "").isalnum():
        return False, "Username may contain only letters, digits, _ - . characters."
    with _lock:
        if _exec("SELECT 1 AS x FROM users WHERE LOWER(username)=LOWER(?)", (username,), "one"):
            return False, "That username already exists."
        salt = _new_salt()
        h = _hash(password, salt)
        role = role if role in ("admin", "user") else "user"
        tool_list = ALL_TOOLS if role == "admin" else [t for t in (tools or []) if t in ALL_TOOLS]
        _exec("INSERT INTO users (username,salt,hash,role,tools,enabled) VALUES (?,?,?,?,?,1)",
              (username, salt, h, role, json.dumps(tool_list)))
        _record_pw(username, salt, h, "admin", "created")
    return True, "User created."

def rename_user(old, new):
    new = (new or "").strip()
    if not new:
        return False, "New username is required."
    if not new.replace("_", "").replace("-", "").replace(".", "").isalnum():
        return False, "Username may contain only letters, digits, _ - . characters."
    with _lock:
        if not _exec("SELECT 1 AS x FROM users WHERE username=?", (old,), "one"):
            return False, "User not found."
        if old.lower() != new.lower() and _exec("SELECT 1 AS x FROM users WHERE LOWER(username)=LOWER(?)", (new,), "one"):
            return False, "That username already exists."
        _exec("UPDATE users SET username=? WHERE username=?", (new, old))
        _exec("UPDATE sessions SET username=? WHERE username=?", (new, old))
        _exec("UPDATE password_history SET username=? WHERE username=?", (new, old))   # the history moves with it
        # the Working Servers choice and the dashboard settings are kept under the name, so they move with it
        for keyf in (_scope_key, _prefs_key):
            if keyf(old) != keyf(new):
                _exec("DELETE FROM meta WHERE `key`=?", (keyf(new),))
                _exec("UPDATE meta SET `key`=? WHERE `key`=?", (keyf(new), keyf(old)))
    return True, "Username updated."

def _record_pw(username, salt, h, changed_by, method):
    try:
        _exec("INSERT INTO password_history (username,changed_at,changed_by,method,salt,hash) VALUES (?,?,?,?,?,?)",
              (username, int(time.time()), changed_by or username, method, salt, h))
    except Exception:
        pass

def set_password(username, password, changed_by=None, method="reset", keep_sid=None):
    """keep_sid: the session of whoever is changing their own password - every other session of this user ends."""
    if not password:
        return False, "Password cannot be empty."
    with _lock:
        if not _exec("SELECT 1 AS x FROM users WHERE username=?", (username,), "one"):
            return False, "User not found."
        salt = _new_salt()
        h = _hash(password, salt)
        _exec("UPDATE users SET salt=?, hash=? WHERE username=?", (salt, h, username))
        _record_pw(username, salt, h, changed_by, method)
        _exec("DELETE FROM sessions WHERE LOWER(username)=LOWER(?) AND sid<>?", (username, str(keep_sid or "")))
    return True, "Password updated."

def change_own_password(username, current, new, keep_sid=None):
    status, _ = verify(username, current)
    if status == "invalid":
        return False, "Your current password is incorrect."
    if len((new or "")) < 4:
        return False, "New password must be at least 4 characters."
    return set_password(username, new, changed_by=username, method="self", keep_sid=keep_sid)

def get_password_history(username=None, limit=500):
    if username:
        return _exec("SELECT id,username,changed_at,changed_by,method FROM password_history WHERE username=? ORDER BY changed_at DESC LIMIT ?",
                     (username, int(limit)), "all")
    return _exec("SELECT id,username,changed_at,changed_by,method FROM password_history ORDER BY changed_at DESC LIMIT ?",
                 (int(limit),), "all")

def set_tools(username, tools):
    with _lock:
        row = _exec("SELECT role FROM users WHERE username=?", (username,), "one")
        if not row:
            return False, "User not found."
        if row["role"] == "admin":
            return False, "Admin already has access to all tools."
        _exec("UPDATE users SET tools=? WHERE username=?",
              (json.dumps([t for t in (tools or []) if t in ALL_TOOLS]), username))
    return True, "Access updated."

def set_enabled(username, enabled):
    with _lock:
        row = _exec("SELECT role FROM users WHERE username=?", (username,), "one")
        if not row:
            return False, "User not found."
        if row["role"] == "admin":
            return False, "The admin account cannot be disabled."
        _exec("UPDATE users SET enabled=? WHERE username=?", (1 if enabled else 0, username))
        _ACCT_FAILS.pop((username or "").strip().lower(), None)      # turning it back on starts the count again
    _set_meta("locked:" + (username or "").strip().lower(), "")       # no longer 'locked', just on or off
    return True, "Enabled." if enabled else "Disabled."

def delete_user(username):
    with _lock:
        row = _exec("SELECT role FROM users WHERE username=?", (username,), "one")
        if not row:
            return False, "User not found."
        if row["role"] == "admin":
            n = _exec("SELECT COUNT(*) AS n FROM users WHERE role='admin'", (), "one")["n"]
            if n <= 1:
                return False, "Cannot delete the only admin account."
        _exec("DELETE FROM users WHERE username=?", (username,))
        _exec("DELETE FROM sessions WHERE LOWER(username)=LOWER(?)", (username,))
        _exec("DELETE FROM meta WHERE `key` IN (?, ?)", (_scope_key(username), _prefs_key(username)))
    return True, "User deleted."

def log_action(username, role, tool, action, detail=""):
    try:
        with _lock:
            _exec("INSERT INTO audit (ts,username,role,tool,action,detail) VALUES (?,?,?,?,?,?)",
                  (int(time.time()), username or "-", role or "-", tool or "-",
                   action or "-", (detail or "")[:2000]))
    except Exception:
        pass

def query_logs(user=None, tool=None, ts_from=None, ts_to=None, limit=1000):
    sql = "SELECT * FROM audit WHERE 1=1"
    args = []
    if user:
        sql += " AND username=?"; args.append(user)
    if tool:
        sql += " AND tool=?"; args.append(tool)
    if ts_from:
        sql += " AND ts>=?"; args.append(int(ts_from))
    if ts_to:
        sql += " AND ts<=?"; args.append(int(ts_to))
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(int(limit))
    return _exec(sql, tuple(args), "all")

def log_filter_values():
    users = [r["username"] for r in _exec("SELECT DISTINCT username FROM audit ORDER BY username", (), "all")]
    tools = [r["tool"] for r in _exec("SELECT DISTINCT tool FROM audit ORDER BY tool", (), "all")]
    return users, tools

def clear_logs():
    n = _exec("DELETE FROM audit")
    return True, f"Cleared {n if isinstance(n, int) and n >= 0 else 'all'} log entries."

def save_servers(servers):
    stmts = [("DELETE FROM whm_servers", ())]
    for s in (servers or []):
        try:
            port = int(s.get("port", 2087) or 2087)
        except Exception:
            port = 2087
        try:
            sport = int(s.get("ssh_port", 22) or 22)
        except Exception:
            sport = 22
        sid = str(s.get("id") or f"whm_{secrets.token_hex(4)}")
        stmts.append(("INSERT INTO whm_servers (id,name,host,port,token,username,active,ssh_enabled,ssh_port,ssh_key_name,ssh_pub_key,ssh_priv_key,ssh_passphrase) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (sid, s.get("name", ""), s.get("host", ""), port,
                       secret_store.encrypt(s.get("token", "")), s.get("username", "root"), 1 if s.get("active") else 0,
                       1 if s.get("ssh_enabled") else 0, sport, s.get("ssh_key_name", ""),
                       s.get("ssh_pub_key", ""), secret_store.encrypt(s.get("ssh_priv_key", "")),
                       secret_store.encrypt(s.get("ssh_passphrase", "")))))
    with _lock:
        _exec_script(stmts)

def load_servers():
    rows = _exec("SELECT id,name,host,port,token,username,active,ssh_enabled,ssh_port,ssh_key_name,ssh_pub_key,ssh_priv_key,ssh_passphrase FROM whm_servers", (), "all") or []
    return [{"id": r["id"], "name": r["name"], "host": r["host"], "port": r["port"],
             "token": secret_store.decrypt(r["token"]), "username": r["username"] or "root", "active": bool(r["active"]),
             "ssh_enabled": bool(r.get("ssh_enabled")), "ssh_port": int(r.get("ssh_port") or 22),
             "ssh_key_name": r.get("ssh_key_name") or "",
             "ssh_pub_key": r.get("ssh_pub_key") or "",
             "ssh_priv_key": secret_store.decrypt(r.get("ssh_priv_key") or ""),
             "ssh_passphrase": secret_store.decrypt(r.get("ssh_passphrase") or "")} for r in rows]

def save_cf_accounts(accounts):
    stmts = [("DELETE FROM cf_accounts", ())]
    for a in (accounts or []):
        key = a.get("key") or a.get("api_key") or ""
        stmts.append(("INSERT INTO cf_accounts (name,email,token,api_key) VALUES (?,?,?,?)",
                      (a.get("name", ""), a.get("email", ""), secret_store.encrypt(a.get("token", "")),
                       secret_store.encrypt(key))))
    with _lock:
        _exec_script(stmts)

def load_cf_accounts():
    rows = _exec("SELECT name,email,token,api_key FROM cf_accounts", (), "all") or []
    return [{"name": r["name"], "email": r["email"], "token": secret_store.decrypt(r["token"]),
             "key": secret_store.decrypt(r["api_key"])} for r in rows]


def stored_secrets_encrypted():
    """True when any credential in the database is already encrypted (then secret.key is required)."""
    for sql in ("SELECT token AS v FROM whm_servers", "SELECT ssh_priv_key AS v FROM whm_servers",
                "SELECT token AS v FROM cf_accounts", "SELECT api_key AS v FROM cf_accounts"):
        for r in _exec(sql, (), "all") or []:
            if secret_store.is_encrypted(r.get("v")):
                return True
    return False



SCOPE_ALL = "*"     # stored instead of a list when a user picked every server: servers added later count too


def _scope_key(username):
    return f"scope_{username.strip().lower()}"


def get_user_server_scope(username):
    """The server IDs this user ticked under Working Servers, SCOPE_ALL for "every server", or None if never set."""
    if not username:
        return None
    r = _exec("SELECT value FROM meta WHERE `key`=?", (_scope_key(username),), "one")
    if r and r.get("value") is not None:
        try:
            val = json.loads(r["value"])
        except Exception:
            return None
        return val if val == SCOPE_ALL or isinstance(val, list) else None
    return None


def _prefs_key(username):
    return f"prefs_{username.strip().lower()}"


USER_PREFS = {"theme": ("Light", "Dark")}


def get_user_prefs(username):
    """This user's own dashboard settings (theme, design) - they follow the account to any browser."""
    if not username:
        return {}
    r = _exec("SELECT `value` AS v FROM meta WHERE `key`=?", (_prefs_key(username),), "one")
    try:
        prefs = json.loads(r["v"]) if r and r.get("v") else {}
    except ValueError:
        prefs = {}
    return {k: v for k, v in (prefs if isinstance(prefs, dict) else {}).items()
            if k in USER_PREFS and v in USER_PREFS[k]}


def set_user_pref(username, key, value):
    if not username or key not in USER_PREFS or value not in USER_PREFS[key]:
        return False
    with _lock:
        prefs = get_user_prefs(username)
        prefs[key] = value
        _upsert_meta(_prefs_key(username), json.dumps(prefs))
    return True


def _upsert_meta(key, val):
    conn, engine = _connect()
    try:
        cur = conn.cursor()
        if engine == "mysql":
            cur.execute("INSERT INTO meta (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=%s", (key, val, val))
        else:
            cur.execute("INSERT OR REPLACE INTO meta (`key`, `value`) VALUES (?, ?)", (key, val))
        conn.commit()
    finally:
        conn.close()


def instance_id():
    """A random name for this installation (kept in its own database). Temporary SSH keys carry it, so two
    installations working on the same servers (e.g. a PC copy and the live app) never remove each other's."""
    v = _get_meta("instance_id")
    if not v:
        v = secrets.token_hex(3)
        _upsert_meta("instance_id", v)
    return v


def set_user_server_scope(username, server_ids):
    """Saves what this user ticked: a list of server IDs, or SCOPE_ALL."""
    if not username:
        return
    val = json.dumps(SCOPE_ALL if server_ids == SCOPE_ALL else list(server_ids))
    key = _scope_key(username)
    with _lock:
        conn, engine = _connect()
        try:
            cur = conn.cursor()
            if engine == "mysql":
                cur.execute("INSERT INTO meta (`key`, `value`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `value`=%s", (key, val, val))
            else:
                cur.execute("INSERT OR REPLACE INTO meta (`key`, `value`) VALUES (?, ?)", (key, val))
            conn.commit()
        finally:
            conn.close()
