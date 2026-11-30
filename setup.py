#!/usr/bin/env python3
import os
import sys
import time
import json
import socket
import shutil
import signal
import argparse
import subprocess
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
APP_LOG = os.path.join(LOG_DIR, "app.log")
PID_FILE = os.path.join(BASE_DIR, "app.pid")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
HTACCESS_FILE = os.path.join(BASE_DIR, ".htaccess")
REQ_FILE = os.path.join(BASE_DIR, "requirements.txt")
IS_WIN = sys.platform.startswith("win")

def banner():
    print("=" * 68)
    print("   HOSTPILOT - ONE-CLICK AUTO SETUP")
    print("=" * 68)
    print(f"[*] Working Directory : {BASE_DIR}")
    print(f"[*] Platform          : {sys.platform}")
    print(f"[*] Python Version    : {sys.version.split()[0]}")
    print("=" * 68)

def log(msg, level="INFO"):
    prefixes = {"INFO": "[*]", "OK": "[+]", "WARN": "[!]", "ERR": "[-]"}
    print(f"{prefixes.get(level, '[*]')} {msg}")

def is_port_in_use(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.8)
        try:
            s.connect((host, port))
            return True
        except Exception:
            return False

def stop_owned_app():
    """Stop only the exact app recorded by this installation."""
    if not os.path.exists(PID_FILE):
        return
    try:
        with open(PID_FILE) as f:
            pid = int(f.read().strip())
        if pid <= 1 or pid == os.getpid():
            raise RuntimeError("Invalid app.pid")
        if IS_WIN:
            command = subprocess.check_output([
                "powershell", "-NoProfile", "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').CommandLine"
            ], text=True).strip()
        else:
            command = subprocess.check_output(["ps", "-p", str(pid), "-o", "args="], text=True).strip()
        expected = os.path.normcase(os.path.join(BASE_DIR, "web_app.py"))
        if expected not in os.path.normcase(command):
            raise RuntimeError("app.pid does not identify this installation; stop its process manually")
        os.kill(pid, signal.SIGTERM)
        for _ in range(30):
            if IS_WIN:
                alive = subprocess.check_output([
                    "powershell", "-NoProfile", "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId = {pid}').ProcessId"
                ], text=True).strip()
                if not alive:
                    os.remove(PID_FILE)
                    return
            else:
                try:
                    os.kill(pid, 0)
                except OSError:
                    os.remove(PID_FILE)
                    return
            time.sleep(0.2)
        raise RuntimeError("App has not stopped yet; retry after it exits")
    except (ProcessLookupError, subprocess.CalledProcessError):
        os.remove(PID_FILE)

def ensure_dirs():
    os.makedirs(LOG_DIR, exist_ok=True)
    os.makedirs(os.path.join(BASE_DIR, "Sites SSL Data"), exist_ok=True)
    os.makedirs(os.path.join(BASE_DIR, "tmp"), exist_ok=True)

def update_config_paths():
    log("Configuring dynamic output paths in config.json...", "INFO")
    if not os.path.exists(CONFIG_FILE) and os.path.exists(os.path.join(BASE_DIR, "config.example.json")):
        try:
            shutil.copyfile(os.path.join(BASE_DIR, "config.example.json"), CONFIG_FILE)
            log("Created config.json from config.example.json", "OK")
        except Exception as e:
            log(f"Could not copy config.example.json: {e}", "WARN")
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            cfg.setdefault("settings", {})["output_dir"] = BASE_DIR
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
            log(f"Updated config.json output_dir -> {BASE_DIR}", "OK")
        except Exception as e:
            log(f"Could not update config.json: {e}", "WARN")

def update_htaccess(port):
    log(f"Updating .htaccess reverse proxy to port {port}...", "INFO")
    content = f"""RewriteEngine On
RewriteRule ^index\\.php$ http://127.0.0.1:{port}/ [P,L]
RewriteCond %{{REQUEST_URI}} !^/\\.well-known
RewriteRule ^(.*)$ http://127.0.0.1:{port}/$1 [P,L]
<FilesMatch "\\.(json|db|sql|sqlite|sqlite-journal|txt|py|pyc|sh|bat|pem|key|log|md|tmpl|conf|pid)$">
  Require all denied
</FilesMatch>
"""
    try:
        with open(HTACCESS_FILE, "w", encoding="utf-8") as f:
            f.write(content)
        # Web servers must be able to read rewrite rules even with a restrictive umask.
        # Only this public server configuration gets 0644; secrets stay private.
        os.chmod(HTACCESS_FILE, 0o644)
        log(f".htaccess successfully pointed to 127.0.0.1:{port}", "OK")
    except Exception as e:
        log(f"Could not write .htaccess: {e}", "WARN")

def setup_virtualenv():
    venv_dir = os.path.join(BASE_DIR, "venv")
    py_exec = sys.executable

    # Check if existing venv is from another OS (e.g. Linux venv on Windows or vice versa)
    if os.path.exists(venv_dir):
        bin_dir = os.path.join(venv_dir, "Scripts" if IS_WIN else "bin")
        venv_py = os.path.join(bin_dir, "python.exe" if IS_WIN else "python")
        if not os.path.exists(venv_py):
            log("Existing venv was created on a different OS! Rebuilding clean virtualenv...", "WARN")
            try:
                shutil.rmtree(venv_dir, ignore_errors=True)
            except Exception:
                pass

    if not os.path.exists(venv_dir):
        log("Creating fresh virtual environment in ./venv...", "INFO")
        res = subprocess.run([py_exec, "-m", "venv", venv_dir])
        if res.returncode != 0:
            raise RuntimeError("Virtualenv creation failed; install Python venv support")

    bin_dir = os.path.join(venv_dir, "Scripts" if IS_WIN else "bin")
    venv_py = os.path.join(bin_dir, "python.exe" if IS_WIN else "python")
    if os.path.exists(venv_py):
        log(f"Virtualenv ready: {venv_py}", "OK")
        return venv_py
    return py_exec

def install_dependencies(py_bin):
    if not os.path.exists(REQ_FILE):
        raise RuntimeError("requirements.txt is missing")
    log("Installing / verifying dependencies from requirements.txt...", "INFO")
    cmd = [py_bin, "-m", "pip", "install", "-r", REQ_FILE, "--quiet"]
    res = subprocess.run(cmd)
    if res.returncode == 0:
        log("All dependencies installed and up to date.", "OK")
    else:
        raise RuntimeError("Dependency installation failed; setup stopped")

def init_database(py_bin, create_admin=False):
    # Never auto-import a historical dump or silently change configured MySQL to SQLite.
    script = r"""
import auth, json, os, sys, getpass
if os.path.exists(auth.DB_CFG_FILE):
    with open(auth.DB_CFG_FILE, encoding='utf-8') as f:
        cfg = json.load(f)
    if cfg.get('type') != 'mysql':
        raise RuntimeError('auth_db.json must configure MySQL; remove it to use SQLite')
    auth._db_engine = 'mysql'
auth.ensure_seed()
users = auth.list_users(include_admin=True)
if not users:
    if sys.argv[1] != 'yes':
        raise RuntimeError('No users exist. Run setup.py --create-admin for first installation, or restore your database.')
    name = input('First admin username: ').strip()
    password = getpass.getpass('First admin password (12+ characters): ')
    confirm = getpass.getpass('Confirm password: ')
    if len(password) < 12 or password != confirm:
        raise RuntimeError('Passwords must match and have at least 12 characters')
    ok, message = auth.create_user(name, password, [], role='admin')
    if not ok:
        raise RuntimeError(message)
# Validate the encryption key before starting the service.
import web_app
print('[+] Database and encryption verified; existing users preserved.')
"""
    subprocess.run([py_bin, "-c", script, "yes" if create_admin else "no"], cwd=BASE_DIR, check=True)
    return "MySQL" if os.path.exists(os.path.join(BASE_DIR, "auth_db.json")) else "SQLite"

def start_server(py_bin, port, host="127.0.0.1"):
    log(f"Starting web_app.py on {host}:{port}...", "INFO")
    env = dict(os.environ)
    env["PORT"] = str(port)
    env["HOST"] = str(host)

    log_fd = open(APP_LOG, "a", encoding="utf-8")
    log_fd.write(f"\n=== App started by setup on {time.ctime()} (port {port}) ===\n")
    log_fd.flush()

    try:
        os.makedirs(os.path.join(BASE_DIR, "tmp"), exist_ok=True)
        with open(os.path.join(BASE_DIR, "tmp", "restart.txt"), "w") as rf:
            rf.write(str(time.time()))
    except Exception:
        pass

    flags = 0
    if IS_WIN:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    p = subprocess.Popen(
        [py_bin, os.path.join(BASE_DIR, "web_app.py")],
        cwd=BASE_DIR,
        env=env,
        stdout=log_fd,
        stderr=subprocess.STDOUT,
        creationflags=flags,
        start_new_session=not IS_WIN,
        close_fds=not IS_WIN
    )
    log_fd.close()
    pid = p.pid

    with open(PID_FILE, "w") as f:
        f.write(str(pid))
    log(f"Application spawned in background (PID: {pid})", "OK")
    return pid

def verify_health(port, max_seconds=40, host="127.0.0.1"):
    url = f"http://{host}:{port}/login"
    log(f"Verifying live response from {url}...", "INFO")

    start_time = time.time()
    while time.time() - start_time < max_seconds:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "SetupHealthCheck/1.0"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                if resp.status in (200, 302):
                    log(f"HEALTH CHECK PASSED! Server returned HTTP {resp.status}", "OK")
                    return True
        except Exception:
            time.sleep(0.8)

    log("Health check timed out waiting for server response!", "ERR")
    if os.path.exists(APP_LOG):
        log("Last 20 lines of app.log:", "WARN")
        try:
            with open(APP_LOG, "r", encoding="utf-8", errors="ignore") as f:
                lines = f.readlines()[-20:]
                print("".join(lines))
        except Exception:
            pass
    return False

def show_completion(port, pid, db_mode):
    print("\n" + "=" * 68)
    print("               SETUP COMPLETED SUCCESSFULLY!")
    print("=" * 68)
    print(f" [*] Local App URL     : http://127.0.0.1:{port}")
    print(" [*] Live Domain       : Configure and verify your HTTPS reverse proxy separately")
    print(f" [*] Process PID       : {pid}")
    print(f" [*] Log Output        : {APP_LOG}")
    print("--------------------------------------------------------------------")
    print(" [DATABASE & AUTHENTICATION]")
    print(f" [*] Database Mode     : {db_mode}")
    print(" [*] User Accounts     : Using your existing database users & passwords")
    print(" [*] Note              : Existing credentials are preserved; first admin is opt-in.")
    print("=" * 68 + "\n")

def main():
    parser = argparse.ArgumentParser(description="Automated Setup for HostPilot")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "5005")), help="Port to run on (default: 5005)")
    parser.add_argument("--host", type=str, default=os.environ.get("HOST", "127.0.0.1"), help="Host to bind (default: 127.0.0.1)")
    parser.add_argument("--no-start", action="store_true", help="Install and verify configuration/database without stopping or launching")
    parser.add_argument("--create-admin", action="store_true", help="Prompt for first admin only when database is empty")
    parser.add_argument("--restart", action="store_true", help="Stop only this installation using its verified app.pid")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    if sys.version_info < (3, 10):
        parser.error("Python 3.10 or newer is required")

    banner()
    ensure_dirs()
    update_config_paths()
    update_htaccess(args.port)

    py_bin = setup_virtualenv()
    install_dependencies(py_bin)
    db_mode = init_database(py_bin, args.create_admin)
    if not db_mode:
        log("Database initialization failed. Please resolve MySQL configuration in auth_db.json.", "ERR")
        sys.exit(1)

    if args.no_start:
        log("Setup completed with --no-start. Server not launched.", "OK")
        return

    if args.restart:
        stop_owned_app()
    probe_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    if is_port_in_use(args.port, probe_host):
        raise RuntimeError(f"Port {args.port} is occupied; no unrelated process was stopped")
    pid = start_server(py_bin, args.port, args.host)
    if verify_health(args.port, host=probe_host):
        show_completion(args.port, pid, db_mode)
    else:
        log("Setup completed, but health check failed. Review logs/app.log.", "ERR")
        sys.exit(1)

if __name__ == "__main__":
    main()
