#!/usr/bin/env bash
# Bootstrap from distribution repositories; never replace the OS Python.
set -Eeuo pipefail
trap 'echo "[-] Setup failed at line $LINENO. Fix the error above and rerun bash setup.sh." >&2' ERR
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
PORT="${PORT:-5005}"
if [[ "${1:-}" =~ ^[0-9]+$ ]]; then PORT="$1"; shift; fi
HOST="${HOST:-127.0.0.1}"
if (( PORT < 1 || PORT > 65535 )); then echo '[-] Invalid port' >&2; exit 1; fi
PYTHON_BIN=""
find_python() {
    local candidate
    for candidate in python3.14 python3.13 python3.12 python3.11 python3.10 python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3,10))' 2>/dev/null; then
            PYTHON_BIN="$(command -v "$candidate")"; return 0
        fi
    done
    return 1
}
root_run() {
    if (( EUID == 0 )); then "$@"
    elif command -v sudo >/dev/null 2>&1; then sudo "$@"
    else echo '[-] Missing system packages require root or sudo. Run this script as a server administrator.' >&2; return 1
    fi
}
install_python() {
    echo '[*] Installing Python 3.10+ and venv/pip from system repositories...'
    if command -v apt-get >/dev/null 2>&1; then
        root_run apt-get update
        local version
        for version in 3.12 3.11 3.10 3.13 3.14; do
            if apt-cache show "python${version}" >/dev/null 2>&1 && apt-cache show "python${version}-venv" >/dev/null 2>&1; then
                root_run env DEBIAN_FRONTEND=noninteractive apt-get install -y "python${version}" "python${version}-venv" python3-pip ca-certificates
                find_python && return 0
            fi
        done
    elif command -v dnf >/dev/null 2>&1 || command -v yum >/dev/null 2>&1; then
        local manager=dnf version
        command -v dnf >/dev/null 2>&1 || manager=yum
        for version in 3.12 3.11; do
            if root_run "$manager" -y install "python${version}" "python${version}-pip" ca-certificates; then
                find_python && return 0
            fi
        done
    fi
    echo '[-] Enabled OS repositories do not provide supported Python. Update the OS/repositories (AlmaLinux/Rocky/RHEL 8.8+, Ubuntu 22.04+, Debian 12+ recommended). No system Python was replaced.' >&2
    return 1
}
ensure_venv() {
    local probe
    probe="$(mktemp -d)"
    if "$PYTHON_BIN" -m venv "$probe/check" >/dev/null 2>&1 && "$probe/check/bin/python" -m pip --version >/dev/null 2>&1; then
        rm -rf -- "$probe"; return 0
    fi
    rm -rf -- "$probe"
    local version
    version="$("$PYTHON_BIN" -c 'import sys; print("%s.%s" % sys.version_info[:2])')"
    if command -v apt-get >/dev/null 2>&1; then
        root_run apt-get update
        root_run env DEBIAN_FRONTEND=noninteractive apt-get install -y "python${version}-venv" python3-pip
    elif command -v dnf >/dev/null 2>&1; then
        root_run dnf -y install "python${version}-pip"
    elif command -v yum >/dev/null 2>&1; then
        root_run yum -y install "python${version}-pip"
    else echo '[-] Cannot install venv/pip on this OS.' >&2; return 1
    fi
}
main() {
    echo '===================================================================='
    echo '   HOSTPILOT - AUTOMATIC LINUX SETUP'
    echo "[*] Directory: $SCRIPT_DIR | Host: $HOST | Port: $PORT"
    echo '===================================================================='
    find_python || install_python
    ensure_venv
    echo "[+] Using $PYTHON_BIN ($("$PYTHON_BIN" --version))"
    # Empty databases prompt for an admin; existing users remain untouched.
    "$PYTHON_BIN" setup.py --port "$PORT" --host "$HOST" --create-admin "$@"
}
# Functions can be sourced by offline validation without installing packages.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
