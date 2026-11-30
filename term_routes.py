"""Server Terminal routes (tool id "terminal"). The page lists the saved servers, opens a root shell on one over
its saved SSH key and talks to it with a long poll. Every command, its exit code and its output are saved
(term_store) and each command gets a line in the Activity Logs that opens the whole session."""
import functools
import secrets
import threading
import time

from flask import Blueprint, jsonify, request

import term_engine as te
import term_store as ts

TOOL = "terminal"
KEY_HEADER = "X-Term-Key"
KEY_IDLE_SECONDS = 10 * 60      # an unlock ends after 10 minutes without opening, typing or resizing


class Keys:
    """Unlock keys, kept in memory on the server (the page keeps its key across reloads): Lock, an app restart
    or 10 minutes without typing lock the terminal."""

    def __init__(self):
        self._lock = threading.Lock()
        self._keys = {}         # key -> {"user": username, "used": ts}

    def issue(self, user):
        key = secrets.token_urlsafe(32)
        with self._lock:
            self._keys = {k: v for k, v in self._keys.items() if time.time() - v["used"] < KEY_IDLE_SECONDS}
            self._keys[key] = {"user": user, "used": time.time()}
        return key

    def valid(self, key, user, touch=False):
        with self._lock:
            v = self._keys.get(key or "")
            if not v or v["user"] != user:
                return False
            if time.time() - v["used"] >= KEY_IDLE_SECONDS:
                self._keys.pop(key, None)
                return False
            if touch:
                v["used"] = time.time()
            return True

    def drop(self, key):
        with self._lock:
            self._keys.pop(key or "", None)

    def drop_user(self, user):
        with self._lock:
            self._keys = {k: v for k, v in self._keys.items() if v["user"] != user}


def _one_line(text, limit=300):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _ref(sid, command_id=None):
    """Tail of an Activity Logs line; the popup opens the session (and that command when one is named)."""
    return " [ref term:%s%s]" % (sid, "-%d" % command_id if command_id else "")


def server_choices(servers, active_ids=None):
    """(servers for the picker, servers left out with the reason). Only the user's active servers (WHM Server
    Settings / Working Servers) with SSH turned on and a key saved are listed."""
    shown, hidden = [], []
    active = None if active_ids is None else {str(x) for x in active_ids}
    for s in servers:
        if not s.get("host"):
            continue
        name = s.get("name") or s.get("host")
        why = ""
        if active is not None and str(s.get("id")) not in active:
            why = "not active in your Working Servers"
        elif not s.get("ssh_enabled"):
            why = "SSH is off (WHM Server Settings)"
        elif not (s.get("ssh_priv_key") or "").strip():
            why = "no SSH key saved"
        if why:
            hidden.append({"name": name, "why": why})
            continue
        shown.append({"id": s.get("id"), "name": name, "host": s.get("host"),
                      "port": int(s.get("ssh_port") or 22), "user": s.get("ssh_user") or "root"})
    return shown, hidden


def register(app, get_servers, current_user, tool_required, audit, log_action, manager=None, get_active_ids=None, keys=None,
             verify_login=None):
    bp = Blueprint("terminal", __name__)
    mgr = manager or te.MANAGER
    keys = keys or Keys()
    me = lambda: current_user() or {}       # noqa: E731

    def unlocked(touch=False):
        """Routes that reach a shell need the unlock key of this page (answer 423 "locked" otherwise).
        touch=True (open / type / resize) keeps the unlock alive; the background output poll does not."""
        def deco(fn):
            @functools.wraps(fn)
            def wrap(*a, **k):
                if not keys.valid(request.headers.get(KEY_HEADER), me().get("username"), touch):
                    return jsonify(ok=False, locked=True, error="The terminal is locked. Enter the terminal password."), 423
                return fn(*a, **k)
            return wrap
        return deco

    def is_admin():
        return me().get("role") == "admin"

    @bp.get("/api/term/lock")
    @tool_required(TOOL)
    def lock_status():
        st = ts.lock_state(me().get("username"))
        return jsonify(ok=True, unlocked=keys.valid(request.headers.get(KEY_HEADER), me().get("username")),
                       admin=is_admin(), **st)

    @bp.post("/api/term/unlock")
    @tool_required(TOOL)
    def unlock():
        user = me().get("username")
        password = (request.get_json(silent=True) or {}).get("password")
        try:
            ok = ts.verify_password(user, password)
        except PermissionError as e:
            return jsonify(ok=False, error=str(e)), 423
        if not ok:
            audit(TOOL, "unlock failed", "Wrong terminal password")
            return jsonify(ok=False, error="Wrong terminal password."), 403
        audit(TOOL, "unlock terminal", "")
        return jsonify(ok=True, key=keys.issue(user), idle_minutes=KEY_IDLE_SECONDS // 60)

    @bp.post("/api/term/relock")
    @tool_required(TOOL)
    def relock():
        keys.drop(request.headers.get(KEY_HEADER))
        return jsonify(ok=True)

    @bp.post("/api/term/password")
    @tool_required(TOOL)
    def change_password():
        """Change your own terminal password (the current one is needed)."""
        d = request.get_json(silent=True) or {}
        user = me().get("username")
        ts.check_new_password(d.get("new"))
        try:
            if not ts.verify_password(user, d.get("current")):
                return jsonify(ok=False, error="The current terminal password is wrong."), 403
        except PermissionError as e:
            return jsonify(ok=False, error=str(e)), 423
        ts.set_own_password(user, d.get("new"))
        keys.drop_user(user)
        audit(TOOL, "change terminal password", "own password changed")
        return jsonify(ok=True, key=keys.issue(user))

    @bp.post("/api/term/password/default")
    @tool_required(TOOL)
    def set_default_password():
        """Admin: the default password for users without their own. Once one exists, the admin's own current
        terminal password is needed to change it."""
        if not is_admin():
            return jsonify(ok=False, error="Admin access required."), 403
        d = request.get_json(silent=True) or {}
        ts.check_new_password(d.get("new"))
        if ts.lock_state(me().get("username"))["default"]:
            try:
                if not ts.verify_password(me().get("username"), d.get("current")):
                    return jsonify(ok=False, error="Your current terminal password is wrong."), 403
            except PermissionError as e:
                return jsonify(ok=False, error=str(e)), 423
        ts.set_default_password(d.get("new"))
        audit(TOOL, "set default terminal password", "default terminal password set")
        return jsonify(ok=True)

    @bp.post("/api/term/password/set")
    @tool_required(TOOL)
    def set_user_password():
        """Admin (Users & Access, Edit User): set a user's terminal password. Also used by an admin for their own
        first password, while they have none."""
        d = request.get_json(silent=True) or {}
        user = str(d.get("username") or "").strip()
        if not user:
            raise ValueError("Choose a user.")
        first_own = user == me().get("username") and not ts.lock_state(user)["own"] and not ts.lock_state(user)["default"]
        if not is_admin():
            return jsonify(ok=False, error="Only an admin sets terminal passwords."), 403
        ts.set_own_password(user, d.get("password"))
        keys.drop_user(user)
        audit(TOOL, "set terminal password", "%s%s" % (user, " (own first password)" if first_own else ""))
        return jsonify(ok=True)

    @bp.post("/api/term/password/forgot")
    @tool_required(TOOL)
    def forgot_password():
        """Admin who forgot their terminal password: proves it with their login password and sets a new one.
        Users ask an admin (Users & Access)."""
        if not is_admin() or not verify_login:
            return jsonify(ok=False, error="Ask an admin to set a new terminal password for you in Users & Access."), 403
        d = request.get_json(silent=True) or {}
        user = me().get("username")
        ts.check_new_password(d.get("new"))
        if not verify_login(user, d.get("login_password") or ""):
            audit(TOOL, "unlock failed", "Wrong login password for a terminal password reset")
            return jsonify(ok=False, error="Wrong login password."), 403
        ts.set_own_password(user, d.get("new"))
        keys.drop_user(user)
        audit(TOOL, "set terminal password", "%s reset own terminal password with the login password" % user)
        return jsonify(ok=True, key=keys.issue(user))

    @bp.post("/api/term/password/reset")
    @tool_required(TOOL)
    def reset_password():
        """Admin: a user's own terminal password is removed; they unlock with the default one again."""
        if not is_admin():
            return jsonify(ok=False, error="Admin access required."), 403
        user = str((request.get_json(silent=True) or {}).get("username") or "").strip()
        if not user:
            raise ValueError("Choose a user.")
        ts.clear_own_password(user)
        keys.drop_user(user)
        audit(TOOL, "reset terminal password", "%s now uses the default terminal password" % user)
        return jsonify(ok=True)

    @bp.errorhandler(te.TermError)
    def term_error(e):
        return jsonify(ok=False, error=str(e)), 409

    @bp.errorhandler(LookupError)
    def missing(e):
        return jsonify(ok=False, error=str(e), gone=True), 404

    @bp.errorhandler(ValueError)
    def bad(e):
        return jsonify(ok=False, error=str(e)), 400

    def on_command(s, cmd, exit_code, output):
        cid = ts.add_command(s.id, s.owner, cmd, exit_code, output)
        log_action(s.owner, s.role, TOOL, "command",
                   "%s: %s (exit %s)%s" % (s.server["name"], _one_line(cmd), exit_code, _ref(s.id, cid)))

    def on_close(s, reason):
        ts.close_session(s.id, reason)
        log_action(s.owner, s.role, TOOL, "close terminal",
                   "%s: %d command(s). %s%s" % (s.server["name"], s.commands, reason, _ref(s.id)))

    def choices():
        return server_choices(get_servers(), get_active_ids() if get_active_ids else None)

    @bp.get("/api/term/servers")
    @tool_required(TOOL)
    @unlocked()
    def servers():
        shown, hidden = choices()
        return jsonify(ok=True, servers=shown, hidden=hidden)

    @bp.get("/api/term/prefs")
    @tool_required(TOOL)
    def prefs():
        return jsonify(ok=True, prefs=ts.get_prefs(me().get("username")),
                       actions=[{"id": k, "label": v[0], "default": v[1]} for k, v in ts.SHORTCUTS.items()])

    @bp.post("/api/term/prefs")
    @tool_required(TOOL)
    def save_prefs():
        return jsonify(ok=True, prefs=ts.save_prefs(me().get("username"), request.get_json(silent=True) or {}))

    @bp.get("/api/term/sessions")
    @tool_required(TOOL)
    @unlocked()
    def sessions():
        return jsonify(ok=True, sessions=[s.public() for s in mgr.mine(me().get("username"))])

    @bp.post("/api/term/open")
    @tool_required(TOOL)
    @unlocked(touch=True)
    def open_terminal():
        d = request.get_json(silent=True) or {}
        sid = d.get("server_id")
        allowed = {str(x["id"]) for x in choices()[0]}
        server = next((s for s in get_servers() if str(s.get("id")) == str(sid)), None)
        if not server:
            raise ValueError("Choose a server.")
        if str(sid) not in allowed:
            raise ValueError("This server is not active in your Working Servers (or its SSH is not set up).")
        try:
            cols, rows = int(d.get("cols") or 120), int(d.get("rows") or 32)
        except (TypeError, ValueError):
            cols, rows = 120, 32
        u = me()
        s = mgr.open(u.get("username"), u.get("role"), server, max(20, min(cols, 500)), max(5, min(rows, 200)),
                     on_command=on_command, on_close=on_close)
        ts.open_session(s.id, s.owner, s.role, s.server)
        name, host = s.server["name"], s.server["host"]
        audit(TOOL, "open terminal", "%s%s%s" % (name, "" if host in name else " (%s)" % host, _ref(s.id)))
        return jsonify(ok=True, session=s.public())

    @bp.get("/api/term/<sid>/read")
    @tool_required(TOOL)
    @unlocked()
    def read(sid):
        s = mgr.get(sid, me().get("username"))
        try:
            since, wait = int(request.args.get("since") or 0), float(request.args.get("wait") or te.MAX_WAIT)
        except ValueError:
            raise ValueError("Bad read position.")
        return jsonify(ok=True, **s.read(since, wait))

    @bp.post("/api/term/<sid>/write")
    @tool_required(TOOL)
    @unlocked(touch=True)
    def write(sid):
        """Key presses. The reply carries the screen output after `since` (the shell's echo, waited for up to
        ECHO_WAIT), so typing shows up after one round trip instead of two."""
        d = request.get_json(silent=True) or {}
        data, seq, since = d.get("data"), d.get("seq"), d.get("since")
        if not isinstance(data, str):
            raise ValueError("Nothing to send.")
        if seq is not None and (not isinstance(seq, int) or isinstance(seq, bool) or seq < 0):
            raise ValueError("Bad sequence number.")
        s = mgr.get(sid, me().get("username"))
        s.write(data, seq)
        if isinstance(since, int) and not isinstance(since, bool) and since >= 0:
            return jsonify(ok=True, **s.read(since, te.ECHO_WAIT))
        return jsonify(ok=True)

    @bp.post("/api/term/<sid>/resize")
    @tool_required(TOOL)
    @unlocked(touch=True)
    def resize(sid):
        d = request.get_json(silent=True) or {}
        try:
            mgr.get(sid, me().get("username")).resize(int(d.get("cols")), int(d.get("rows")))
        except (TypeError, ValueError):
            raise ValueError("Bad terminal size.")
        return jsonify(ok=True)

    @bp.post("/api/term/<sid>/close")
    @tool_required(TOOL)
    @unlocked()
    def close(sid):
        mgr.get(sid, me().get("username")).close("Closed by the user.")
        return jsonify(ok=True)

    @bp.get("/api/term/log/<sid>")
    def log(sid):
        """One session with every command and its output, for the Activity Logs popup. Admins see every
        session; a user sees their own sessions while they have the Server Terminal tool."""
        u = me()
        admin = u.get("role") == "admin"
        if not admin and TOOL not in (u.get("tools") or []):
            return jsonify(ok=False, error="Server Terminal access is needed to see terminal output."), 403
        row = ts.session(sid)
        if not row or (not admin and row["username"] != u.get("username")):
            raise LookupError("This terminal session is not in the terminal log.")
        return jsonify(ok=True, session=row, commands=ts.commands(sid))

    app.register_blueprint(bp)
