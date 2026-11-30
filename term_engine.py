"""Server Terminal: an interactive root shell on a saved WHM server over its SSH key, shown in the browser.

How it works
- One paramiko SSH connection per open terminal, a pty and an interactive bash. A reader thread keeps the
  output in a buffer; the page asks for new output with a long poll and sends key presses as they are typed.
- Command capture: before the shell starts, a small rc file (~/.suite_term_rc, 0600) is written. It loads the
  usual profile files, then adds a PROMPT_COMMAND hook that prints an invisible marker after every command:
  ESC ] 777 ; suite ; <exit code> ; <history number> ; <command in base64> BEL. The marker is removed from what
  the browser shows; the command, its exit code and the output printed since the previous prompt are saved.
  So the log has the command exactly as bash ran it (after editing, history or tab completion), not a guess
  rebuilt from key presses.
- A session the page stops asking for (tab closed, network gone) is closed after IDLE_SECONDS.
"""
import base64
import codecs
import io
import re
import secrets
import socket
import threading
import time

RC_FILE = "~/.suite_term_rc"
RC_SCRIPT = r"""# HostPilot - Server Terminal. Loads the normal profile, then logs each command for the audit trail.
[ -f /etc/profile ] && . /etc/profile
if [ -f ~/.bash_profile ]; then . ~/.bash_profile; elif [ -f ~/.bashrc ]; then . ~/.bashrc; fi
HISTCONTROL=
__suite_hist() { HISTTIMEFORMAT= history 1; }
__suite_last=
__suite_ready=
__suite_mark() {
  local ec=$? n c
  n=$(__suite_hist | awk '{print $1}')
  # bash loads the saved history after this file, so the first prompt only notes where history ends
  if [ -z "$__suite_ready" ]; then __suite_ready=1; __suite_last=$n; return $ec; fi
  if [ -n "$n" ] && [ "$n" != "$__suite_last" ]; then
    __suite_last=$n
    c=$(__suite_hist | sed -e 's/^ *[0-9][0-9]* *//' | base64 | tr -d '\n')
    printf '\033]777;suite;%s;%s;%s\007' "$ec" "$n" "$c"
  fi
  return $ec
}
PROMPT_COMMAND="__suite_mark${PROMPT_COMMAND:+; $PROMPT_COMMAND}"
"""
SHELL_COMMAND = "exec bash --rcfile %s -i" % RC_FILE

MARK_PREFIX = "\x1b]777;suite;"
MARK_RE = re.compile(r"\x1b\]777;suite;(-?\d+);(\d+);([A-Za-z0-9+/=]*)\x07")
BUFFER_LIMIT = 1_000_000          # characters of screen output kept for (re)attaching pages
MAX_WAIT = 20                     # seconds a long poll may wait for output
IDLE_SECONDS = 180                # no poll for this long: the page is gone, close the session
# No limit per user. MAX_TOTAL only protects the app: every open terminal keeps one web worker busy in its
# long poll, and the app has a fixed number of them (THREADS, 256 by default).
MAX_TOTAL = 150
INPUT_LIMIT = 64 * 1024
SEQ_GAP_SECONDS = 3
SEQ_HELD_MAX = 500
ECHO_WAIT = 0.12          # a key press answer waits this long for the shell's echo, so it comes back in the same reply

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[@-Z\\-_=>]")


class TermError(Exception):
    """Shown to the user as is."""


def plain(text):
    """Screen output as readable text: colours and cursor codes removed, carriage returns and backspaces applied."""
    text = _ANSI.sub("", text or "").replace("\r\n", "\n")
    lines = []
    for line in text.split("\n"):
        line = line.split("\r")[-1] if "\r" in line.rstrip("\r") else line.rstrip("\r")
        while "\b" in line:
            i = line.index("\b")
            line = line[:max(i - 1, 0)] + line[i + 1:]
        lines.append(line)
    return "\n".join(lines)


def command_output(segment, command):
    """Output of one command from the screen text printed since the previous prompt: the prompt line that
    shows the typed command (and anything before it, e.g. a login banner) is left out."""
    lines = plain(segment).split("\n")
    first = command.split("\n", 1)[0].strip()
    cut = 1
    if first:
        for i, line in enumerate(lines):
            if line.rstrip().endswith(first):
                cut = i + 1 + command.count("\n")
                break
    return "\n".join(lines[cut:]).strip("\n").rstrip()


def _load_key(priv, phrase):
    import paramiko
    err = "the private key could not be read"
    for cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            return cls.from_private_key(io.StringIO(priv), password=phrase or None)
        except paramiko.PasswordRequiredException:
            err = "the private key needs a passphrase (or the saved passphrase is wrong)"
        except Exception:      # noqa - another key type: try the next one
            continue
    raise TermError("SSH key problem: %s. Fix it in WHM Server Settings." % err)


def connect(server):
    """Logged-in paramiko client for a saved server, or TermError with the reason."""
    import paramiko
    if not server.get("ssh_enabled"):
        raise TermError("SSH is not turned on for this server. Turn it on in WHM Server Settings.")
    priv = (server.get("ssh_priv_key") or "").strip()
    if not priv:
        raise TermError("SSH is on, but no private key is saved for this server.")
    host, port, user = server.get("host", "").strip(), int(server.get("ssh_port") or 22), server.get("ssh_user") or "root"
    pkey = _load_key(priv, server.get("ssh_passphrase"))
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(host, port=port, username=user, pkey=pkey, timeout=12, banner_timeout=15, auth_timeout=15,
                       allow_agent=False, look_for_keys=False)
    except paramiko.AuthenticationException:
        raise TermError("SSH login rejected for %s@%s:%d - the saved key is not authorized on the server." % (user, host, port))
    except (socket.timeout, TimeoutError):
        raise TermError("SSH timed out (%s:%d) - the server is unreachable or the port is blocked." % (host, port))
    except (ConnectionRefusedError, paramiko.ssh_exception.NoValidConnectionsError):
        raise TermError("SSH connection refused (%s:%d) - sshd is not listening on this port." % (host, port))
    except Exception as e:
        raise TermError("SSH failed: %s: %s" % (type(e).__name__, str(e)[:160]))
    return client


class Session:
    def __init__(self, owner, role, server, on_command=None, on_close=None):
        self.id = secrets.token_hex(12)
        self.owner, self.role = owner, role
        self.server = {"id": server.get("id"), "name": server.get("name") or server.get("host"), "host": server.get("host")}
        self.on_command, self.on_close = on_command, on_close
        self._conn = server                    # full server row (with the key) until the shell is up
        self.client = self.chan = None
        self.opened = time.time()
        self.seen = time.time()
        self.closed, self.reason = False, ""
        self.commands = 0
        self._cond = threading.Condition()
        self._buf, self._base = "", 0          # screen text kept, and the offset of its first character
        self._segment = ""                     # screen text since the last command marker (for the log)
        self._hold = ""                        # start of a marker split across two reads
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        # key presses arrive as separate requests that may overtake each other: each carries a sequence number
        # and is written to the shell in that order (a missing one is waited for at most SEQ_GAP_SECONDS)
        self._wlock = threading.Lock()
        self._seq_next, self._held = 0, {}

    # ---- life cycle -------------------------------------------------------------------------------------
    def start(self, cols=120, rows=32, client=None):
        conn, self._conn = self._conn, None
        self.client = client or connect(conn)
        try:
            _in, out, _err = self.client.exec_command("umask 077; cat > %s" % RC_FILE, timeout=20)
            _in.write(RC_SCRIPT)
            _in.channel.shutdown_write()
            out.channel.recv_exit_status()
            self.client.get_transport().set_keepalive(30)
            chan = self.client.get_transport().open_session()
            chan.get_pty(term="xterm-256color", width=int(cols), height=int(rows))
            chan.exec_command(SHELL_COMMAND)
            self.chan = chan
        except Exception as e:
            self.client.close()
            raise TermError("The shell could not be started: %s: %s" % (type(e).__name__, str(e)[:160]))
        threading.Thread(target=self._reader, name="term-" + self.id[:6], daemon=True).start()

    def _reader(self):
        reason = "The server ended the session."
        try:
            while True:
                data = self.chan.recv(32768)
                if not data:
                    break
                self._feed(self._decoder.decode(data))
        except Exception as e:      # noqa - connection lost
            reason = "Connection lost (%s)." % type(e).__name__
        self._feed(self._decoder.decode(b"", final=True))
        self.close(reason)

    def _feed(self, text):
        """Screen output: markers are taken out (and turned into log entries), the rest is kept for the page."""
        text = self._hold + text
        self._hold = ""
        i = text.rfind("\x1b")
        if i >= 0 and "\x07" not in text[i:] and len(text) - i < 8000 and \
                (MARK_PREFIX.startswith(text[i:]) or text[i:].startswith(MARK_PREFIX)):
            text, self._hold = text[:i], text[i:]
        pos, shown = 0, []
        for m in MARK_RE.finditer(text):
            piece = text[pos:m.start()]
            shown.append(piece)
            self._segment += piece
            try:
                cmd = base64.b64decode(m.group(3)).decode("utf-8", "replace").rstrip("\n")
            except Exception:      # noqa
                cmd = ""
            self._record(cmd, int(m.group(1)))
            pos = m.end()
        rest = text[pos:]
        shown.append(rest)
        self._segment = (self._segment + rest)[-400_000:]
        out = "".join(shown)
        if out:
            with self._cond:
                self._buf += out
                if len(self._buf) > BUFFER_LIMIT:
                    drop = len(self._buf) - BUFFER_LIMIT
                    self._buf, self._base = self._buf[drop:], self._base + drop
                self._cond.notify_all()

    def _record(self, cmd, exit_code):
        segment, self._segment = self._segment, ""
        if not cmd.strip():
            return
        self.commands += 1
        if self.on_command:
            try:
                self.on_command(self, cmd, exit_code, command_output(segment, cmd))
            except Exception:      # noqa - logging must never stop the terminal
                pass

    def close(self, reason="Closed."):
        with self._cond:
            if self.closed:
                return
            self.closed, self.reason = True, reason
            self._cond.notify_all()
        for x in (self.chan, self.client):
            try:
                if x:
                    x.close()
            except Exception:      # noqa
                pass
        if self.on_close:
            try:
                self.on_close(self, reason)
            except Exception:      # noqa
                pass

    # ---- page side --------------------------------------------------------------------------------------
    def read(self, since, wait=MAX_WAIT):
        """New screen text after offset `since` (waits up to `wait` seconds). Text dropped from the buffer
        because it grew too large starts from the oldest kept character."""
        self.seen = time.time()
        end = time.time() + max(0, min(wait, MAX_WAIT))
        with self._cond:
            while not self.closed and self._base + len(self._buf) <= since:
                left = end - time.time()
                if left <= 0:
                    break
                self._cond.wait(left)
            total = self._base + len(self._buf)
            start = max(since, self._base)
            return {"data": self._buf[start - self._base:] if start < total else "", "start": start, "next": total,
                    "closed": self.closed, "reason": self.reason}

    def write(self, data, seq=None):
        """Send key presses. With seq (0, 1, 2, ...) out-of-order requests are put back in order; a repeated seq
        (a retried request) is ignored."""
        self.seen = time.time()
        if self.closed:
            raise TermError("This terminal is closed.")
        if len(data) > INPUT_LIMIT:
            raise TermError("Too much input at once.")
        if seq is None:
            self.chan.sendall(data.encode("utf-8"))
            return
        with self._wlock:
            if seq < self._seq_next or seq in self._held:
                return
            self._held[seq] = (data, time.time())
            if len(self._held) > SEQ_HELD_MAX:
                raise TermError("Too many key presses are waiting. Reload the page.")
            while self._held:
                if self._seq_next in self._held:
                    self.chan.sendall(self._held.pop(self._seq_next)[0].encode("utf-8"))
                    self._seq_next += 1
                elif time.time() - min(t for _, t in self._held.values()) > SEQ_GAP_SECONDS:
                    self._seq_next = min(self._held)      # a request was lost: do not block the rest for ever
                else:
                    break

    def resize(self, cols, rows):
        self.seen = time.time()
        if not self.closed:
            self.chan.resize_pty(width=max(20, min(int(cols), 500)), height=max(5, min(int(rows), 200)))

    def public(self):
        return {"id": self.id, "server_id": self.server["id"], "server": self.server["name"], "host": self.server["host"],
                "opened": int(self.opened), "closed": self.closed, "reason": self.reason, "commands": self.commands,
                "seq": self._seq_next + len(self._held)}


class Manager:
    def __init__(self):
        self._lock = threading.Lock()
        self.sessions = {}
        self._reaper = None

    def open(self, owner, role, server, cols, rows, on_command=None, on_close=None, client=None):
        with self._lock:
            live = [s for s in self.sessions.values() if not s.closed]
            if len(live) >= MAX_TOTAL:
                raise TermError("%d terminals are open on this app right now (the most it can serve at once). "
                                "Close some, then try again." % MAX_TOTAL)
        s = Session(owner, role, server, on_command, on_close)
        s.start(cols, rows, client)
        with self._lock:
            self.sessions[s.id] = s
        self._start_reaper()
        return s

    def get(self, sid, owner):
        s = self.sessions.get(sid)
        if not s or s.owner != owner:
            raise LookupError("This terminal is not open (it may have been closed or the app restarted).")
        return s

    def mine(self, owner):
        return [s for s in self.sessions.values() if s.owner == owner and not s.closed]

    def reap(self, now=None):
        now = now or time.time()
        with self._lock:
            items = list(self.sessions.items())
        for sid, s in items:
            if not s.closed and now - s.seen > IDLE_SECONDS:
                s.close("Closed: the page stopped using it for %d minutes." % (IDLE_SECONDS // 60))
            if s.closed and now - s.seen > 600:
                with self._lock:
                    self.sessions.pop(sid, None)

    def _start_reaper(self):
        if self._reaper:
            return

        def loop():
            while True:
                time.sleep(30)
                try:
                    self.reap()
                except Exception:      # noqa
                    pass
        self._reaper = threading.Thread(target=loop, name="term-reaper", daemon=True)
        self._reaper.start()


MANAGER = Manager()
