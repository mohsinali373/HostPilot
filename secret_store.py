"""Encryption at rest for the stored credentials (WHM tokens, Cloudflare tokens / API keys,
SSH private keys and their passphrases).

They are written to the database and to config.json as "enc1:<Fernet token>". The key lives in
secret.key next to this file (or in the SUITE_SECRET_KEY environment variable) - never in the
database, so a copy of the database alone does not reveal anything. A value without the prefix is
still read as it is: data saved before encryption keeps working and is encrypted on the next save.

Lose secret.key and the stored credentials cannot be read any more - they have to be entered again.
"""
import os
import threading

from cryptography.fernet import Fernet, InvalidToken

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(BASE_DIR, "secret.key")
ENV_KEY = "SUITE_SECRET_KEY"
PREFIX = "enc1:"

_lock = threading.Lock()
_fernet = None


class SecretKeyError(RuntimeError):
    """secret.key is missing or does not match what the stored credentials were encrypted with."""


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def _read_key():
    env = (os.environ.get(ENV_KEY) or "").strip()
    if env:
        return env.encode()
    if os.path.isfile(KEY_FILE):
        with open(KEY_FILE, "rb") as f:
            return f.read().strip()
    return None


def _create_key():
    key = Fernet.generate_key()
    # readable by the owner only; O_EXCL so a key that appeared meanwhile is never overwritten
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key + b"\n")
    return key


def init(encrypted_data_exists):
    """Load the key. A new key is made only while nothing encrypted is stored yet - otherwise a
    missing key stops the app here, before anything could be saved with the wrong key."""
    global _fernet
    with _lock:
        if _fernet is not None:
            return
        key = _read_key()
        if key is None:
            if encrypted_data_exists:
                raise SecretKeyError(
                    f"The stored credentials are encrypted, but {KEY_FILE} is missing (and {ENV_KEY} is not set). "
                    f"Put the original secret.key back next to web_app.py - without it the WHM / Cloudflare "
                    f"tokens and SSH keys cannot be read.")
            key = _create_key()
            print(f"[secret_store] New encryption key written to {KEY_FILE} - back this file up.", flush=True)
        try:
            _fernet = Fernet(key)
        except (ValueError, TypeError):
            raise SecretKeyError(f"{KEY_FILE} does not hold a valid key.")


def _f():
    if _fernet is None:
        init(False)
    return _fernet


def encrypt(value):
    """"" and already encrypted values stay as they are."""
    if value is None or value == "" or is_encrypted(value):
        return value
    return PREFIX + _f().encrypt(str(value).encode("utf-8")).decode("ascii")


def decrypt(value):
    if not is_encrypted(value):
        return value
    try:
        return _f().decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise SecretKeyError("A stored credential could not be decrypted: secret.key is not the key it "
                             "was encrypted with. Put the original secret.key back.")


# the fields that hold a secret, per kind of record
SERVER_FIELDS = ("token", "ssh_priv_key", "ssh_passphrase")
CF_FIELDS = ("token", "key", "api_key")


def _map(record, fields, fn):
    if not isinstance(record, dict):
        return record
    out = dict(record)
    for k in fields:
        if k in out and isinstance(out[k], str):
            out[k] = fn(out[k])
    return out


def config_out(cfg):
    """config.json as it is written to disk: every secret encrypted."""
    return _config_map(cfg, encrypt)


def config_in(cfg):
    """config.json as read from disk: every secret decrypted (plain values pass through)."""
    return _config_map(cfg, decrypt)


def _config_map(cfg, fn):
    cfg = dict(cfg or {})
    if isinstance(cfg.get("whm_servers"), list):
        cfg["whm_servers"] = [_map(s, SERVER_FIELDS, fn) for s in cfg["whm_servers"]]
    if isinstance(cfg.get("cf_accounts"), list):
        cfg["cf_accounts"] = [_map(a, CF_FIELDS, fn) for a in cfg["cf_accounts"]]
    if isinstance(cfg.get("whm_config"), dict):
        cfg["whm_config"] = _map(cfg["whm_config"], ("token",), fn)
    return cfg
