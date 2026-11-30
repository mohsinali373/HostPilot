"""Local cleanup engine for the WordPress Migration & Cleanup tool.

Everything in this module is offline / pure-python: it extracts a cPanel home
backup, strips public_html down to the files a migration actually needs,
cleans wp-content (plugins / themes / uploads), scans for malicious files and
analyses + rewrites the exported SQL dump (orphan tables, cache-plugin junk,
transients and injected payloads).

No network, no server access -- so it is fully unit-testable and every path it
touches stays inside the working directory it is given (never C:\\temp).
"""

import io
import os
import re
import csv
import json
import shutil
import string
import tarfile
import zipfile
from datetime import datetime
from urllib.parse import unquote

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

WP_CORE_TABLES = {
    "commentmeta", "comments", "links", "options", "postmeta", "posts",
    "term_relationships", "term_taxonomy", "termmeta", "terms", "usermeta", "users",
    # multisite
    "blogs", "blog_versions", "blogmeta", "registration_log", "signups", "site", "sitemeta",
}

# wp-content children that survive the cleanup
WP_CONTENT_KEEP = {"plugins", "themes", "uploads"}

# public_html files that survive the cleanup
PUBLIC_HTML_KEEP_FILES = {"wp-config.php", "robots.txt", "llms.txt"}

# folders kept inside uploads/ besides the YYYY year folders (everything else
# in uploads/ is plugin-generated and is removed)
DEFAULT_UPLOADS_KEEP = ["elementor"]

# legacy keep-list, still used when plugin-folder removal is switched off
UPLOADS_KEEP_DIRS = {
    "elementor", "fonts", "font", "woocommerce_uploads", "wpforms", "sites",
    "essential-addons-elementor", "wp-fonts",
}

# uploads/ children that are always dropped (regenerable caches / plugin junk)
UPLOADS_DROP_DIRS = {
    "cache", "wp-cache", "et-cache", "smush-webp", "webp-express", "uploads-webpc",
    "litespeed", "ewww", "shortpixel-backups", "bb-plugin-cache", "elementor-cache",
    "backup", "backups", "ai1wm-backups", "updraft", "duplicator", "wpvivid",
    "backwpup", "siteground-optimizer-assets", "breeze-cache", "wphb-cache",
}

# wp-content children that are cache / backup / log junk (reported as such)
WP_CONTENT_JUNK = {
    "cache", "wflogs", "wfcache", "backups-dup-pro", "backups-dup-lite", "ai1wm-backups",
    "updraft", "upgrade", "upgrade-temp-backup", "litespeed", "uploads-webpc", "et-cache",
    "w3tc-config", "wp-rocket-config", "advanced-cache.php", "object-cache.php",
    "db.php", "maintenance", "maintenance.php", "debug.log", "backup", "backups",
    "wpvivid_backup", "old-cache", "tmp", "temp", "wphb-cache", "breeze-cache",
    "endurance-page-cache", "mu-plugins", "languages", "plugins-old", "themes-old",
}

# table-name token -> plugin slug that owns it
PLUGIN_TABLE_SIGNATURES = [
    ("wf", "wordfence"), ("wfls", "wordfence"),
    ("duplicator", "duplicator-pro"), ("dup_", "duplicator-pro"),
    ("yoast", "wordpress-seo"), ("wpseo", "wordpress-seo"),
    ("e_", "elementor"), ("elementor", "elementor"),
    ("litespeed", "litespeed-cache"),
    ("wc_", "woocommerce"), ("woocommerce", "woocommerce"),
    ("rank_math", "seo-by-rank-math"), ("rankmath", "seo-by-rank-math"),
    ("aioseo", "all-in-one-seo-pack"),
    ("wpforms", "wpforms-lite"), ("frm_", "formidable"), ("gf_", "gravityforms"),
    ("cf7", "contact-form-7"), ("cf7dbplugin", "contact-form-7"),
    ("wpmailsmtp", "wp-mail-smtp"), ("mailpoet", "mailpoet"),
    ("jetpack", "jetpack"), ("actionscheduler", "woocommerce"),
    ("redirection", "redirection"), ("wp_rocket", "wp-rocket"), ("wpr_", "wp-rocket"),
    ("w3tc", "w3-total-cache"), ("wpfc", "wp-fastest-cache"),
    ("swift", "swift-performance"), ("hummingbird", "hummingbird-performance"),
    ("breeze", "breeze"), ("autoptimize", "autoptimize"),
    ("nextend", "smart-slider-3"), ("revslider", "revslider"), ("layerslider", "LayerSlider"),
    ("wpml", "sitepress-multilingual-cms"), ("icl_", "sitepress-multilingual-cms"),
    ("polylang", "polylang"), ("tm_taskmeta", "woocommerce"),
    ("um_", "ultimate-member"), ("learndash", "sfwd-lms"), ("tutor", "tutor"),
    ("bp_", "buddypress"), ("bbp_", "bbpress"),
    ("wpo_", "wp-optimize"), ("wp_optimize", "wp-optimize"),
    ("updraft", "updraftplus"), ("wpvivid", "wpvivid-backuprestore"),
    ("aiowps", "all-in-one-wp-security-and-firewall"),
    ("ithemes", "better-wp-security"), ("itsec", "better-wp-security"),
    ("smush", "wp-smushit"), ("ewww", "ewww-image-optimizer"),
    ("shortpixel", "shortpixel-image-optimiser"),
    ("statistics", "wp-statistics"), ("slim_", "slimstat-analytics"),
    ("popup", "popup-maker"), ("pum_", "popup-maker"),
    ("mc4wp", "mailchimp-for-wp"), ("newsletter", "newsletter"),
    ("wpdatatable", "wpdatatables"), ("tablepress", "tablepress"),
    ("nf3_", "ninja-forms"), ("ninja_forms", "ninja-forms"),
    ("gtranslate", "gtranslate"), ("weglot", "weglot"),
    ("wplc_", "wp-live-chat-support"), ("wpcf7", "contact-form-7"),
]

# tables that are pure cache / speed junk -- always safe to drop
CACHE_TABLE_TOKENS = [
    "litespeed", "wpr_", "wp_rocket", "rocket_cache", "w3tc", "wpfc", "wp_fastest",
    "swift_performance", "hummingbird", "breeze", "autoptimize", "cachify",
    "comet_cache", "nitropack", "powered_cache", "docket_cache", "redis_cache",
    "object_cache", "page_cache", "sg_cachepress", "wpo_cache", "borlabs_cache",
]

# option_name prefixes removed from the options table (cache / transient junk)
CACHE_OPTION_PREFIXES = [
    "_transient_", "_site_transient_", "_wc_session_",
    "litespeed.", "litespeed_", "wpr_", "rocket_", "wp_rocket_",
    "w3tc_", "wpfc_", "wp_fastest_cache", "autoptimize_", "swift_performance",
    "wphb_", "wp-hummingbird", "breeze_", "cache_", "sg_cachepress_",
    "nitropack_", "powered_cache_", "docket_cache_", "comet_cache",
    "_wp_session_", "wpsc_", "wp_super_cache", "et_core_cache",
]

# whole option names dropped from the options table
CACHE_OPTION_EXACT = {
    "cron", "rewrite_rules", "wordfence_scanTime", "wordfence_lastScanCompleted",
    "litespeed.conf.cache", "wp_rocket_hide_deprecated", "autoptimize_ccss_queue",
}

# suspicious code patterns (files + sql)
MALWARE_PATTERNS = [
    (r"eval\s*\(\s*(?:base64_decode|gzinflate|str_rot13|gzuncompress)", "eval(obfuscated payload)"),
    (r"(?:base64_decode|gzinflate|str_rot13|gzuncompress)\s*\(\s*(?:base64_decode|gzinflate|str_rot13)", "nested obfuscation"),
    (r"\$\{?\s*\$\{?\s*['\"]?_?(?:GET|POST|REQUEST|COOKIE)", "variable-variable superglobal shell"),
    (r"(?:assert|create_function|preg_replace)\s*\(\s*(['\"])\s*([/#~!|])(?:(?!\2).)*\2[a-df-z]*e[a-df-z]*\1", "preg_replace /e backdoor"),
    (r"(?:system|shell_exec|passthru|popen|proc_open)\s*\(\s*\$_(?:GET|POST|REQUEST|COOKIE)", "command exec from request"),
    (r"move_uploaded_file\s*\(\s*\$_FILES", "unauthenticated file uploader"),
    (r"\b(?:FilesMan|IndoXploit|b374k|c99shell|r57shell|WSOshell|alfashell|Alfa\s?Team\s?Shell|priv8\s?shell)\b", "known web-shell signature"),
    (r"@?(?:include|require)(?:_once)?\s*\(\s*['\"]?(?:https?|ftp|php)://", "remote file include"),
    (r"<\?php\s+/\*[a-z0-9]{12,}\*/\s*@?eval", "injected eval loader"),
    (r"(?:\\x[0-9a-f]{2}){12,}", "hex-encoded payload"),
    (r"document\.write\s*\(\s*unescape\s*\(", "js unescape injection"),
    (r"<script[^>]{0,200}?src=\\{0,2}[\"']?https?://(?:[a-z0-9\-]+\.)*(?:xyz|top|club|tk|ml|ga|cf|gq|ru|su|cn|pw|icu|buzz|monster)[/\\\"']", "foreign script injection"),
]

# pre-compiled for speed: one pass over the file with a cheap token prefilter
MALWARE_COMPILED = [(re.compile(pat, re.I), label) for pat, label in MALWARE_PATTERNS]
SCAN_PREFILTER = (
    "eval", "base64", "gzinflate", "gzuncompress", "str_rot13", "$_get", "$_post",
    "$_request", "$_cookie", "$_files", "shell_exec", "system(", "passthru", "popen(",
    "proc_open", "assert(", "create_function", "preg_replace", "<script", "unescape",
    "filesman", "indoxploit", "b374k", "c99shell", "r57shell", "priv8", "alfa team",
    "\\x", "include(", "require(", "include_once", "require_once", "wp_insert_user",
    "wp_create_user", "move_uploaded_file",
)


# rules that only mean something together with executable context
CONTEXT_RULES = {
    "hex-encoded payload": re.compile(
        r"eval\s*\(|assert\s*\(|create_function|base64_decode|gzinflate|gzuncompress|"
        r"shell_exec|passthru|system\s*\(|\$_(?:GET|POST|REQUEST|COOKIE)", re.I),
}


def scan_text_for_malware(data):
    """Return the labels of every malware rule that matches this text."""
    low = data.lower()
    if not any(tok in low for tok in SCAN_PREFILTER):
        return []
    hits = []
    for rx, label in MALWARE_COMPILED:
        if not rx.search(data):
            continue
        need = CONTEXT_RULES.get(label)
        if need and not need.search(data):
            continue
        hits.append(label)
    return hits


# file extensions that must never appear inside uploads/
UPLOADS_BAD_EXT = {
    ".php", ".php3", ".php4", ".php5", ".php7", ".phtml", ".phar", ".pht",
    ".cgi", ".pl", ".py", ".sh", ".exe", ".dll", ".so", ".jsp", ".asp", ".aspx",
    ".htaccess", ".shtml", ".suspected", ".ico.php",
}

# byte-transparent codec used for every SQL read/write (see iter_statements)
SQL_ENCODING = "latin-1"


def to_display(value):
    """Turn latin-1-read SQL text back into readable unicode when possible."""
    if not isinstance(value, str):
        return value
    try:
        return value.encode("latin-1", "ignore").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return value


MEDIA_EXT_RE = (
    r"jpe?g|png|gif|webp|avif|svg|ico|bmp|tiff?|heic|"
    r"mp4|m4v|mov|avi|wmv|webm|mkv|mp3|wav|ogg|oga|m4a|flac|"
    r"pdf|docx?|xlsx?|pptx?|odt|ods|csv|txt|zip|rar|7z|"
    r"woff2?|ttf|eot|otf|css|js|json|xml|vtt|srt"
)
MEDIA_NAME_RE = re.compile(r"([A-Za-z0-9\u00c0-\u024f%@()\[\]',+\-_. ]{1,180}?\.(?:" + MEDIA_EXT_RE + r"))", re.I)

# only these extensions may ever be pruned as "unused media"
PRUNABLE_MEDIA_EXT = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif", ".bmp", ".tif", ".tiff",
    ".heic", ".ico", ".svg", ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".webm",
    ".mkv", ".mp3", ".wav", ".ogg", ".m4a", ".flac", ".pdf", ".doc", ".docx",
    ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".psd", ".ai",
}
SIZE_SUFFIX_RE = re.compile(r"^(.*?)[-_]\d{2,5}x\d{2,5}(@2x)?$", re.I)
YEAR_DIR_RE = re.compile(r"^(19|20)\d{2}$")

TEXT_SCAN_EXT = {
    ".php", ".php5", ".phtml", ".inc", ".js", ".html", ".htm", ".txt", ".ini",
    ".htaccess", ".json", ".xml", ".css", ".py", ".pl", ".sh", ".suspected",
}
MAX_SCAN_BYTES = 3 * 1024 * 1024


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def human(n):
    try:
        n = float(n)
    except Exception:
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} TB"


def dir_size(path):
    total = 0
    for root, dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def count_entries(path):
    files = dirs = 0
    for _root, ds, fs in os.walk(path):
        dirs += len(ds)
        files += len(fs)
    return files, dirs


def _safe_rmtree(path):
    def onerr(func, p, exc):
        try:
            os.chmod(p, 0o700)
            func(p)
        except Exception:
            pass
    shutil.rmtree(path, onerror=onerr)


def remove_path(path):
    """Delete a file or directory, returning (bytes_freed, entries)."""
    if not os.path.exists(path) and not os.path.islink(path):
        return 0, 0
    if os.path.isdir(path) and not os.path.islink(path):
        size = dir_size(path)
        files, dirs = count_entries(path)
        _safe_rmtree(path)
        return size, files + dirs + 1
    try:
        size = os.path.getsize(path)
    except OSError:
        size = 0
    try:
        os.remove(path)
    except OSError:
        try:
            os.chmod(path, 0o600)
            os.remove(path)
        except Exception:
            return 0, 0
    return size, 1


def move_to_quarantine(path, base_root, quarantine_dir):
    """Move a suspicious file into the job's quarantine folder (recoverable)."""
    rel = os.path.relpath(path, base_root).replace("\\", "/")
    dest = os.path.join(quarantine_dir, rel.replace("/", "__"))
    os.makedirs(quarantine_dir, exist_ok=True)
    root, ext = os.path.splitext(dest)
    i = 1
    while os.path.exists(dest):
        dest = f"{root}_{i}{ext}"
        i += 1
    try:
        shutil.move(path, dest)
        return dest
    except Exception:
        try:
            shutil.copy2(path, dest)
            os.remove(path)
            return dest
        except Exception:
            return ""


def _noop_log(msg, level="INFO"):
    pass


def shell_quote(s):
    """POSIX single-quote a value (the remote driver runs shell commands)."""
    return "'" + str(s).replace("'", "'\\''") + "'"


def remove_empty_dirs(root, keep_root=True):
    """Delete every empty folder under root (deepest first)."""
    removed = 0
    for cur, dirs, files in os.walk(root, topdown=False):
        if keep_root and os.path.abspath(cur) == os.path.abspath(root):
            continue
        try:
            if not os.listdir(cur):
                os.rmdir(cur)
                removed += 1
        except OSError:
            pass
    return removed


# --------------------------------------------------------------------------
# Archive extraction
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# wp-config.php
# --------------------------------------------------------------------------

_SAFE_IDENT_RE = re.compile(r"[A-Za-z0-9_\-]*")


def is_safe_ident(value):
    """True when a DB / table name or prefix is only letters, digits, '_' and '-',
    so it can go into a root shell command without being able to break out of it."""
    return bool(_SAFE_IDENT_RE.fullmatch(value or ""))


class UnsafeConfigError(ValueError):
    """A wp-config.php value that must never be pasted into a shell command."""


def parse_wp_config(text):
    """Pull the connection values out of a wp-config.php file."""
    out = {"DB_NAME": "", "DB_USER": "", "DB_PASSWORD": "", "DB_HOST": "",
           "DB_CHARSET": "", "DB_COLLATE": "", "table_prefix": ""}
    for key in ("DB_NAME", "DB_USER", "DB_PASSWORD", "DB_HOST", "DB_CHARSET", "DB_COLLATE"):
        m = re.search(r"define\s*\(\s*['\"]" + key + r"['\"]\s*,\s*(['\"])(.*?)\1\s*\)", text, re.S)
        if m:
            out[key] = m.group(2)
    m = re.search(r"\$table_prefix\s*=\s*(['\"])(.*?)\1", text)
    if m:
        out["table_prefix"] = m.group(2)
    # both end up inside `mysql -e "..."` on the servers, so refuse anything odd here
    for key in ("DB_NAME", "table_prefix"):
        if not is_safe_ident(out[key]):
            raise UnsafeConfigError(
                f"wp-config.php {key} ({out[key][:60]!r}) has characters other than letters, "
                f"digits, '_' and '-'. It was not used, because it could run commands on the server.")
    return out


WP_CONFIG_TEMPLATE = """<?php
/**
 * WordPress configuration - generated by the Migration & Cleanup tool
 * {stamp}
 */

define( 'DB_NAME', '{db_name}' );
define( 'DB_USER', '{db_user}' );
define( 'DB_PASSWORD', '{db_pass}' );
define( 'DB_HOST', '{db_host}' );
define( 'DB_CHARSET', '{db_charset}' );
define( 'DB_COLLATE', '{db_collate}' );

{salts}

$table_prefix = '{prefix}';

define( 'WP_DEBUG', false );
define( 'WP_AUTO_UPDATE_CORE', 'minor' );
define( 'DISALLOW_FILE_EDIT', true );
define( 'WP_MEMORY_LIMIT', '256M' );

if ( ! defined( 'ABSPATH' ) ) {{
\tdefine( 'ABSPATH', __DIR__ . '/' );
}}

require_once ABSPATH . 'wp-settings.php';
"""

SALT_KEYS = ["AUTH_KEY", "SECURE_AUTH_KEY", "LOGGED_IN_KEY", "NONCE_KEY",
             "AUTH_SALT", "SECURE_AUTH_SALT", "LOGGED_IN_SALT", "NONCE_SALT"]


def generate_salts():
    import secrets
    chars = string.ascii_letters + string.digits + "!@#$%^&*()-_ []{}<>~`+=,.;:/?|"
    lines = []
    for k in SALT_KEYS:
        val = "".join(secrets.choice(chars) for _ in range(64)).replace("'", "|").replace("\\", "/")
        lines.append(f"define( '{k}', '{val}' );")
    return "\n".join(lines)


SALT_DEFINE_RE = re.compile(
    r"^[ \t]*define\(\s*(['\"])(?:AUTH_KEY|SECURE_AUTH_KEY|LOGGED_IN_KEY|NONCE_KEY|"
    r"AUTH_SALT|SECURE_AUTH_SALT|LOGGED_IN_SALT|NONCE_SALT)\1\s*,.*?\);[ \t]*\r?\n?", re.M)


def php_escape(value):
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _replace_define(text, key, value):
    rx = re.compile(r"^([ \t]*)define\(\s*(['\"])" + re.escape(key) + r"\2\s*,.*?\);[ \t]*$", re.M)
    new, n = rx.subn(lambda m: f"{m.group(1)}define( '{key}', '{php_escape(value)}' );", text, count=1)
    if n:
        return new
    anchor = re.search(r"^[ \t]*\$table_prefix\s*=", text, re.M)
    line = f"define( '{key}', '{php_escape(value)}' );\n"
    if anchor:
        return text[:anchor.start()] + line + text[anchor.start():]
    return text.replace("<?php", "<?php\n" + line, 1)


def fill_wp_config(template, db_name, db_user, db_pass, db_host, db_charset="utf8mb4",
                   db_collate="", prefix="wp_", salts=""):
    """Fill the customer's own wp-config template; fall back to a generated one."""
    if not template or "wp-settings.php" not in template:
        return build_wp_config(db_name, db_user, db_pass, db_host, db_charset, prefix,
                               db_collate, salts)
    text = template.replace("\r\n", "\n")
    for key, val in (("DB_NAME", db_name), ("DB_USER", db_user), ("DB_PASSWORD", db_pass),
                     ("DB_HOST", db_host or "localhost"),
                     ("DB_CHARSET", db_charset or "utf8mb4"), ("DB_COLLATE", db_collate or "")):
        text = _replace_define(text, key, val)

    new_prefix = f"$table_prefix = '{php_escape(prefix or 'wp_')}';"
    text, n = re.subn(r"^[ \t]*\$table_prefix\s*=.*?;[ \t]*$", new_prefix, text, count=1, flags=re.M)
    if not n:
        m = re.search(r"^[ \t]*require_once", text, re.M)
        text = (text[:m.start()] + new_prefix + "\n\n" + text[m.start():]) if m else text + "\n" + new_prefix + "\n"

    salt_block = (salts or "").strip() or generate_salts()
    first = SALT_DEFINE_RE.search(text)
    text = SALT_DEFINE_RE.sub("", text)
    insert_at = first.start() if first else None
    if insert_at is None:
        m = re.search(r"^[ \t]*\$table_prefix\s*=", text, re.M)
        insert_at = m.start() if m else len(text)
    text = text[:insert_at] + salt_block.rstrip() + "\n\n" + text[insert_at:]
    return text


def build_wp_config(db_name, db_user, db_pass, db_host, db_charset, prefix,
                    db_collate="", salts=""):
    return WP_CONFIG_TEMPLATE.format(
        stamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        db_name=db_name, db_user=db_user, db_pass=db_pass,
        db_host=db_host or "localhost", db_charset=db_charset or "utf8mb4",
        db_collate=db_collate or "", prefix=prefix or "wp_",
        salts=salts or generate_salts(),
    )


# --------------------------------------------------------------------------
# File cleanup
# --------------------------------------------------------------------------

class CleanReport(dict):
    """Plain dict with helper accumulators so it JSON-serialises directly."""

    def __init__(self):
        super().__init__()
        self.update({
            "removed": [], "kept": [], "malware": [], "warnings": [],
            "unused_media": [], "bytes_before": 0, "bytes_after": 0,
            "bytes_freed": 0, "entries_removed": 0, "active_theme": "",
            "parent_theme": "", "plugins": [], "themes": [], "uploads_dirs": [],
        })

    def drop(self, kind, path, reason, size=0, entries=0):
        self["removed"].append({"kind": kind, "path": path, "reason": reason,
                                "size": size, "size_h": human(size)})
        self["bytes_freed"] += size
        self["entries_removed"] += entries


def clean_wp_content(wp_content, report, log=None):
    """Keep only plugins / themes / uploads."""
    log = log or _noop_log
    if not os.path.isdir(wp_content):
        report["warnings"].append("wp-content folder not found")
        return report
    for name in sorted(os.listdir(wp_content)):
        path = os.path.join(wp_content, name)
        low = name.lower()
        if low in WP_CONTENT_KEEP and os.path.isdir(path):
            continue
        reason = "cache / backup / log junk" if low in WP_CONTENT_JUNK else "not plugins/themes/uploads"
        size, entries = remove_path(path)
        report.drop("wp-content", f"wp-content/{name}", reason, size, entries)
    for must in ("plugins", "themes", "uploads"):
        p = os.path.join(wp_content, must)
        if not os.path.isdir(p):
            os.makedirs(p, exist_ok=True)
            report["warnings"].append(f"wp-content/{must} was missing - created empty")
    log("wp-content reduced to plugins / themes / uploads", "SUCCESS")
    return report


def list_plugin_slugs(plugins_dir):
    if not os.path.isdir(plugins_dir):
        return []
    return sorted([d for d in os.listdir(plugins_dir)
                   if os.path.isdir(os.path.join(plugins_dir, d))])


def read_theme_parent(theme_dir):
    """Return the Template: (parent) header of a theme, if any."""
    css = os.path.join(theme_dir, "style.css")
    if not os.path.isfile(css):
        return ""
    try:
        with open(css, "r", encoding="utf-8", errors="ignore") as f:
            head = f.read(4096)
    except Exception:
        return ""
    m = re.search(r"^[ \t/*#@]*Template:\s*(.+)$", head, re.I | re.M)
    return m.group(1).strip() if m else ""


def clean_themes(themes_dir, active_template, active_stylesheet, report, log=None):
    """Keep the active theme (and its parent when it is a child theme)."""
    log = log or _noop_log
    if not os.path.isdir(themes_dir):
        report["warnings"].append("themes folder missing")
        return report
    present = sorted([d for d in os.listdir(themes_dir)
                      if os.path.isdir(os.path.join(themes_dir, d))])
    report["themes"] = present
    keep = {x for x in (active_template, active_stylesheet) if x}
    if not keep:
        if len(present) == 1:
            keep = set(present)
            report["warnings"].append(
                f"Active theme unknown - kept the only theme present ({present[0]})")
        else:
            report["warnings"].append(
                "Active theme could not be detected - all themes kept for safety")
            report["active_theme"] = ""
            return report
    # a child theme needs its parent
    for slug in list(keep):
        d = os.path.join(themes_dir, slug)
        parent = read_theme_parent(d)
        if parent:
            keep.add(parent)
            report["parent_theme"] = parent
    report["active_theme"] = active_stylesheet or active_template or ""
    for name in present:
        if name in keep:
            continue
        size, entries = remove_path(os.path.join(themes_dir, name))
        report.drop("theme", f"wp-content/themes/{name}", "inactive theme", size, entries)
    for f in os.listdir(themes_dir):
        p = os.path.join(themes_dir, f)
        if os.path.isfile(p) and f.lower() not in ("index.php",):
            size, entries = remove_path(p)
            report.drop("theme", f"wp-content/themes/{f}", "stray file", size, entries)
    log(f"themes kept: {', '.join(sorted(keep))}", "SUCCESS")
    return report


def base_without_size(name):
    stem, ext = os.path.splitext(name)
    m = SIZE_SUFFIX_RE.match(stem)
    if m:
        return (m.group(1) + ext).lower()
    return name.lower()


# --------------------------------------------------------------------------
# Which media the site uses. A file counts as used when its name - or the name of the image it was made
# from (a size, a -scaled / -rotated / edited copy, a .webp / .avif copy) - appears anywhere the site keeps
# references: the database and the text files of the kept themes and uploads. When in doubt it is used.
# --------------------------------------------------------------------------
_U_ESC_RE = re.compile(r"\\u([0-9a-fA-F]{4})")
# a name that runs up to the nearest separator (quote, comma, space, slash, bracket ...), any script
MEDIA_TOKEN_RE = re.compile(r"([^\s\"'<>()\[\]{},;=|\\/*?#&`]+\.(?:" + MEDIA_EXT_RE + r"))(?![a-z0-9])", re.I)
# the first folder (or file) under uploads/ that a URL or path names
UPLOAD_ENTRY_RE = re.compile(r"uploads/+([^/\s\"'<>()\[\]{},;|\\*?#&`]+)", re.I)
_REF_EDGE = " '\",;()[]{}+"
_SIZE_TAIL_RE = re.compile(r"[-_]\d{2,5}x\d{2,5}(?:@2x)?$")
_EDIT_TAIL_RE = re.compile(r"-(?:scaled|rotated|e\d{10,})$")
_IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".heic"}


def _unescape_refs(text):
    """JSON-escaped slashes and \\uXXXX escapes, as page builders store their data."""
    text = text.replace("\\/", "/")
    return _U_ESC_RE.sub(lambda m: chr(int(m.group(1), 16)), text) if "\\u" in text else text


def _clean_ref(token):
    """One referenced name as it is on disk: basename, UTF-8 read byte-for-byte from a dump, %-encoding undone."""
    name = token.split("/")[-1].split("\\")[-1].strip(_REF_EDGE)
    if any(ord(c) > 127 for c in name):
        try:
            name = name.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    if "%" in name:
        name = unquote(name)
    name = name.strip(_REF_EDGE).lower()
    return name if 0 < len(name) < 190 else ""


def media_refs(text):
    """Every media file name a piece of text (a dump statement, a CSS / PHP / JSON file) mentions."""
    text = _unescape_refs(text or "")
    out = set()
    for rx in (MEDIA_TOKEN_RE, MEDIA_NAME_RE):      # the second also catches names that contain spaces
        for m in rx.finditer(text):
            name = _clean_ref(m.group(1))
            if name:
                out.add(name)
    return out


def upload_entries(text):
    """The top-level folders / files of uploads/ that a piece of text points at (uploads/revslider/... -> revslider)."""
    text = _unescape_refs(text or "")
    out = set()
    for m in UPLOAD_ENTRY_RE.finditer(text):
        name = _clean_ref(m.group(1))
        if name:
            out.add(name)
    return out


def media_stem(name):
    """photo-scaled-300x200.jpg, photo-e1612345678901.jpg, photo.jpg.webp, photo.avif ... -> photo."""
    stem, ext = os.path.splitext((name or "").lower())
    if ext in (".webp", ".avif"):
        inner, inner_ext = os.path.splitext(stem)
        if inner_ext in _IMAGE_EXT:
            stem = inner
    while True:
        new = _EDIT_TAIL_RE.sub("", _SIZE_TAIL_RE.sub("", stem))
        if new == stem or not new:
            return stem
        stem = new


class MediaRefs:
    """The media names a site references, and the originals they come from."""

    def __init__(self, names=()):
        self.names, self.stems = set(), set()
        self.add(names)

    def add(self, names):
        for n in names:
            low = n.lower()
            self.names.add(low)
            self.stems.add(media_stem(low))

    def __len__(self):
        return len(self.names)

    def used(self, name):
        low = name.lower()
        return low in self.names or base_without_size(low) in self.names or media_stem(low) in self.stems


def media_refs_in_files(root):
    """Media names mentioned by the text files under root (theme CSS / PHP, page-builder CSS in uploads ...)."""
    refs = set()
    if not os.path.isdir(root):
        return refs
    for cur, _dirs, files in os.walk(root):
        for f in files:
            if os.path.splitext(f.lower())[1] not in TEXT_SCAN_EXT:
                continue
            path = os.path.join(cur, f)
            try:
                if os.path.getsize(path) > MAX_SCAN_BYTES:
                    continue
                with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                    refs |= media_refs(fh.read())
            except OSError:
                continue
    return refs


def clean_uploads(uploads_dir, report, used_media=None, remove_unused=False,
                  quarantine_dir="", log=None, keep_dirs=None, drop_plugin_dirs=True,
                  remove_empty=True, used_entries=None):
    """uploads/ keeps the year folders and the folders you list, nothing else.

    Every other folder in uploads/ is created by a plugin (cache, webp copies,
    form uploads, exports...) and is dropped when ``drop_plugin_dirs`` is on.
    Empty folders are removed afterwards.
    """
    log = log or _noop_log
    if not os.path.isdir(uploads_dir):
        report["warnings"].append("uploads folder missing")
        return report
    refs = used_media if isinstance(used_media, MediaRefs) else MediaRefs(used_media or ())
    used_entries = {str(x).lower() for x in (used_entries or ())}
    keep = {str(x).strip().lower() for x in (keep_dirs if keep_dirs is not None
                                             else DEFAULT_UPLOADS_KEEP) if str(x).strip()}

    def is_kept(low):
        if YEAR_DIR_RE.match(low) or low in keep:
            return True
        # elementor writes several folders (elementor, elementor/css, elementor-...)
        return any(low == k or low.startswith(k + "-") or low.startswith(k + "_")
                   for k in keep)

    for name in sorted(os.listdir(uploads_dir)):
        path = os.path.join(uploads_dir, name)
        low = name.lower()
        if os.path.isdir(path):
            if is_kept(low) or (low in used_entries and low not in UPLOADS_DROP_DIRS):
                report["uploads_dirs"].append(name)     # a year folder, the keep list, or one the site uses
                continue
            if drop_plugin_dirs or low in UPLOADS_DROP_DIRS:
                reason = ("regenerable cache folder" if low in UPLOADS_DROP_DIRS
                          else "plugin folder inside uploads")
                size, entries = remove_path(path)
                report.drop("uploads", f"uploads/{name}", reason, size, entries)
                continue
            report["uploads_dirs"].append(name)
            continue
        if low in ("index.php", "index.html", ".htaccess"):
            continue
        ext = os.path.splitext(low)[1]
        if ext in UPLOADS_BAD_EXT:
            continue  # handled by the malware scan
        if MEDIA_NAME_RE.match(low):
            continue
        size, entries = remove_path(path)
        report.drop("uploads", f"uploads/{name}", "stray non-media file", size, entries)

    if refs:
        unused = []
        for root, dirs, files in os.walk(uploads_dir):
            rel_root = os.path.relpath(root, uploads_dir).replace("\\", "/")
            top = rel_root.split("/")[0].lower()
            # only year folders are pruned - plugin folders hold generated assets
            # that are referenced from code, not from the database
            if not YEAR_DIR_RE.match(top):
                continue
            for f in files:
                low = f.lower()
                if low in ("index.php", "index.html", ".htaccess", "web.config"):
                    continue
                if refs.used(low):
                    continue
                if os.path.splitext(low)[1] not in PRUNABLE_MEDIA_EXT:
                    continue  # never prune code/fonts/data files by database usage
                full = os.path.join(root, f)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                rel = os.path.relpath(full, uploads_dir).replace("\\", "/")
                unused.append({"path": f"uploads/{rel}", "size": size, "size_h": human(size),
                               "full": full})
        report["unused_media"] = [{k: v for k, v in u.items() if k != "full"} for u in unused]
        if remove_unused and unused:
            for u in unused:
                if quarantine_dir:
                    dest = move_to_quarantine(u["full"], os.path.dirname(uploads_dir), quarantine_dir)
                    if dest:
                        report["bytes_freed"] += u["size"]
                        report["entries_removed"] += 1
                        report["removed"].append({"kind": "unused-media", "path": u["path"],
                                                  "reason": "not referenced in the database",
                                                  "size": u["size"], "size_h": u["size_h"]})
                else:
                    size, entries = remove_path(u["full"])
                    report.drop("unused-media", u["path"], "not referenced in the database", size, entries)
            log(f"{len(unused)} unused media file(s) moved out of uploads", "WARN")
        elif unused:
            log(f"{len(unused)} unused media file(s) detected (reported only, nothing deleted)", "INFO")

    if remove_empty:
        gone = remove_empty_dirs(uploads_dir)
        if gone:
            report["entries_removed"] += gone
            report["removed"].append({"kind": "uploads", "path": f"uploads/ ({gone} empty folders)",
                                      "reason": "empty folder", "size": 0, "size_h": "0 B"})
            log(f"{gone} empty folder(s) removed from uploads", "INFO")
    return report


# --------------------------------------------------------------------------
# Malware scan
# --------------------------------------------------------------------------

# a long hex run inside a bundled crypto/vendor library is not an indicator
LOW_SIGNAL_LABELS = {"hex-encoded payload", "js unescape injection"}
VENDOR_PATH_RE = re.compile(
    r"(?:^|/)(?:vendor|vendor-prefixed|third-party|third_party|node_modules|phpseclib|"
    r"composer|guzzle|symfony|monolog|wf-waf)(?:/|$)", re.I)


def scan_malware(root, report, quarantine_dir="", auto_quarantine=True, log=None,
                 progress=None):
    """Scan the cleaned tree for PHP/JS backdoors and uploads executables."""
    log = log or _noop_log
    findings = []
    scanned = 0
    for cur, dirs, files in os.walk(root):
        rel_dir = os.path.relpath(cur, root).replace("\\", "/")
        in_uploads = rel_dir == "uploads" or rel_dir.startswith("uploads/")
        for name in files:
            full = os.path.join(cur, name)
            low = name.lower()
            ext = os.path.splitext(low)[1]
            rel = os.path.relpath(full, root).replace("\\", "/")
            hits = []
            severity = ""
            if in_uploads and ext in UPLOADS_BAD_EXT:
                hits.append("executable file inside uploads/")
                severity = "HIGH"
            if ext in TEXT_SCAN_EXT or (in_uploads and ext in UPLOADS_BAD_EXT):
                try:
                    if os.path.getsize(full) <= MAX_SCAN_BYTES:
                        with open(full, "r", encoding="utf-8", errors="ignore") as f:
                            data = f.read()
                        for label in scan_text_for_malware(data):
                            hits.append(label)
                            severity = severity or ("HIGH" if in_uploads else "REVIEW")
                except OSError:
                    pass
            scanned += 1
            if progress:
                progress(scanned, rel)
            if hits and set(hits) <= LOW_SIGNAL_LABELS and VENDOR_PATH_RE.search(rel):
                hits = []  # bundled library, not an injection
            if not hits:
                continue
            action = "flagged"
            if auto_quarantine and (in_uploads and ext in UPLOADS_BAD_EXT):
                dest = move_to_quarantine(full, root, quarantine_dir) if quarantine_dir else ""
                if dest:
                    action = "quarantined"
                else:
                    size, entries = remove_path(full)
                    report["bytes_freed"] += size
                    report["entries_removed"] += entries
                    action = "removed"
            findings.append({"path": rel, "hits": sorted(set(hits)),
                             "severity": severity or "REVIEW", "action": action})
    report["malware"] = findings
    high = [f for f in findings if f["severity"] == "HIGH"]
    if findings:
        log(f"Malware scan: {len(findings)} suspicious file(s), {len(high)} high risk", "WARN")
    else:
        log("Malware scan: nothing suspicious found in the cleaned files", "SUCCESS")
    return report


# --------------------------------------------------------------------------
# SQL parsing helpers
# --------------------------------------------------------------------------

TABLE_RE = re.compile(
    r"(?:CREATE\s+TABLE(?:\s+IF\s+NOT\s+EXISTS)?|DROP\s+TABLE(?:\s+IF\s+EXISTS)?|"
    r"INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO|LOCK\s+TABLES|ALTER\s+TABLE|"
    r"TRUNCATE\s+TABLE|--\s+Table structure for table|--\s+Dumping data for table)\s+"
    r"[`\"]?([A-Za-z0-9_$\-]+)[`\"]?", re.I)

INSERT_HEAD_RE = re.compile(
    r"^\s*(INSERT\s+(?:IGNORE\s+)?INTO|REPLACE\s+INTO)\s+[`\"]?([A-Za-z0-9_$\-]+)[`\"]?\s*"
    r"(\(([^)]*)\)\s*)?VALUES\s*", re.I)


def split_value_tuples(text):
    """Split `(a,b),(c,d)` into ['(a,b)', '(c,d)'] respecting quotes/escapes."""
    rows = []
    depth = 0
    in_str = False
    quote = ""
    esc = False
    start = None
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in ("'", '"'):
            in_str = True
            quote = ch
            continue
        if ch == "(":
            if depth == 0:
                start = i
            depth += 1
            continue
        if ch == ")":
            depth -= 1
            if depth == 0 and start is not None:
                rows.append(text[start:i + 1])
                start = None
            continue
    return rows


def split_tuple_columns(tup):
    """Split one `(a,'b',NULL)` tuple into raw column values."""
    inner = tup.strip()
    if inner.startswith("("):
        inner = inner[1:]
    if inner.endswith(")"):
        inner = inner[:-1]
    out = []
    buf = []
    in_str = False
    quote = ""
    esc = False
    for ch in inner:
        if in_str:
            buf.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in ("'", '"'):
            in_str = True
            quote = ch
            buf.append(ch)
            continue
        if ch == ",":
            out.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    out.append("".join(buf).strip())
    return out


def unquote_sql(val):
    v = val.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        v = v[1:-1]
        return v.replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")
    return v


def parse_create_columns(create_sql):
    """Column names, in order, from a CREATE TABLE statement."""
    cols = []
    body = create_sql
    m = re.search(r"\((.*)\)", create_sql, re.S)
    if m:
        body = m.group(1)
    for line in body.splitlines():
        line = line.strip()
        cm = re.match(r"[`\"]([A-Za-z0-9_$\-]+)[`\"]\s+\S+", line)
        if cm:
            cols.append(cm.group(1))
    return cols


def _line_quote_state(line, in_str, quote, esc):
    for ch in line:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch in ("'", '"'):
            in_str = True
            quote = ch
            esc = False
    return in_str, quote, esc


def iter_statements(path, encoding=SQL_ENCODING, progress=None):
    """Yield complete SQL statements (quote-aware) from a dump file.

    latin-1 is byte transparent: every byte maps to one character and back,
    so a dump in any charset (utf8mb4, latin1, binary blobs) round-trips
    untouched through the cleaner.
    """
    buf = []
    in_str = False
    quote = ""
    esc = False
    read_bytes = 0
    total_bytes = os.path.getsize(path) if progress else 0
    with open(path, "r", encoding=encoding, errors="surrogateescape", newline="") as f:
        for line in f:
            if progress:
                read_bytes += len(line.encode(encoding, errors="surrogateescape"))
                progress(read_bytes, total_bytes)
            buf.append(line)
            in_str, quote, esc = _line_quote_state(line, in_str, quote, esc)
            if not in_str and line.rstrip().endswith(";"):
                yield "".join(buf)
                buf = []
    if buf:
        yield "".join(buf)


# --------------------------------------------------------------------------
# SQL analysis + rewrite
# --------------------------------------------------------------------------

class SqlReport(dict):
    def __init__(self):
        super().__init__()
        self.update({
            "prefix": "", "tables": [], "core": [], "plugin": [], "orphan": [],
            "cache": [], "unknown": [], "foreign_prefix": [], "dropped": [],
            "kept": [], "malware": [], "admins": [], "option_rows_removed": 0,
            "bytes_before": 0, "bytes_after": 0, "rows_removed": 0,
            "active_template": "", "active_stylesheet": "", "siteurl": "", "home": "",
            "warnings": [], "used_media_count": 0, "charset": "", "table_rows": {},
        })


def detect_prefix(tables):
    """Find the WordPress table prefix from the table list."""
    best = ""
    for t in tables:
        for core in ("options", "posts", "users"):
            if t.endswith(core):
                cand = t[: -len(core)]
                if cand and (not best or len(cand) < len(best)):
                    # confirm with a second core table
                    others = sum(1 for c in ("options", "posts", "users", "postmeta", "terms")
                                 if cand + c in tables)
                    if others >= 2:
                        best = cand
    return best


def classify_table(table, prefix, installed_plugins):
    """-> (category, owner) where category is core|cache|plugin|orphan|unknown|foreign."""
    low = table.lower()
    plow = (prefix or "").lower()
    if plow and not low.startswith(plow):
        return "foreign", ""
    rest = low[len(plow):] if plow else low
    if rest in WP_CORE_TABLES:
        return "core", "wordpress"
    for token in CACHE_TABLE_TOKENS:
        if rest.startswith(token) or token in rest:
            return "cache", token
    installed = {p.lower() for p in (installed_plugins or [])}
    for token, slug in PLUGIN_TABLE_SIGNATURES:
        if rest.startswith(token):
            if not installed:
                return "plugin", slug
            if slug.lower() in installed:
                return "plugin", slug
            # some plugin folders are named differently across versions
            base = slug.split("-")[0].lower()
            if any(p.startswith(base) for p in installed):
                return "plugin", slug
            return "orphan", slug
    if installed:
        head = rest.split("_")[0]
        if head and any(p.replace("-", "_").startswith(head) for p in installed):
            return "plugin", head
    return "unknown", ""


def is_cache_option(option_name):
    low = (option_name or "").lower()
    if not low:
        return False
    if low in CACHE_OPTION_EXACT:
        return True
    for p in CACHE_OPTION_PREFIXES:
        if low.startswith(p.lower()):
            return True
    return False


def analyze_sql(sql_path, installed_plugins=None, collect_media=True, log=None, progress=None):
    """First pass: inventory the dump (tables, rows, options, malware, media)."""
    log = log or _noop_log
    rep = SqlReport()
    try:
        rep["bytes_before"] = os.path.getsize(sql_path)
    except OSError:
        rep["bytes_before"] = 0

    tables = {}
    creates = {}
    media = set()
    entries = set()                    # uploads/<entry> the site points at
    malware = []
    cur_table = ""
    for stmt in iter_statements(sql_path, progress=progress):
        head = stmt[:400]
        m = TABLE_RE.search(head)
        if m:
            cur_table = m.group(1)
            tables.setdefault(cur_table, {"bytes": 0, "rows": 0})
        if cur_table:
            tables[cur_table]["bytes"] += len(stmt)
        up = head.lstrip()[:12].upper()
        if up.startswith("CREATE TABL") and cur_table:
            creates[cur_table] = stmt
        if up.startswith(("INSERT", "REPLACE")) and cur_table:
            hm = INSERT_HEAD_RE.match(stmt)
            if hm:
                vals = stmt[hm.end():]
                rows = split_value_tuples(vals)
                tables[cur_table]["rows"] += len(rows)
        if collect_media and ("INSERT" in up or "REPLACE" in up):
            media |= media_refs(stmt)
            if "uploads" in stmt or "UPLOADS" in stmt or "Uploads" in stmt:
                entries |= upload_entries(stmt)
        low_stmt = stmt.lower()
        if any(tok in low_stmt for tok in ("eval(", "base64_decode", "gzinflate", "<script", "shell_exec", "str_rot13")):
            for pat, label in MALWARE_PATTERNS:
                if label == "user creation code":
                    continue
                mm = re.search(pat, stmt, re.I)
                if mm:
                    snippet = stmt[max(0, mm.start() - 60): mm.start() + 140]
                    malware.append({"table": cur_table, "pattern": label,
                                    "snippet": re.sub(r"\s+", " ", snippet)[:220]})
                    break

    rep["tables"] = sorted(tables.keys())
    rep["table_rows"] = {k: v["rows"] for k, v in tables.items()}
    rep["prefix"] = detect_prefix(set(tables.keys()))
    rep["malware"] = malware[:200]
    rep["used_media_count"] = len(media)
    rep["upload_refs"] = sorted(entries)

    # options / users detail pass on the two interesting tables
    prefix = rep["prefix"]
    if prefix:
        opt_table = prefix + "options"
        rep["_option_cols"] = parse_create_columns(creates.get(opt_table, "")) or []
        rep.update(_scan_options(sql_path, opt_table, creates.get(opt_table, "")))
        rep["admins"] = _scan_admins(sql_path, prefix, creates)

    installed = installed_plugins or []
    for t in rep["tables"]:
        cat, owner = classify_table(t, prefix, installed)
        entry = {"table": t, "rows": tables[t]["rows"], "bytes": tables[t]["bytes"],
                 "size_h": human(tables[t]["bytes"]), "owner": owner, "category": cat}
        if cat == "core":
            rep["core"].append(entry)
        elif cat == "cache":
            rep["cache"].append(entry)
        elif cat == "plugin":
            rep["plugin"].append(entry)
        elif cat == "orphan":
            rep["orphan"].append(entry)
        elif cat == "foreign":
            rep["foreign_prefix"].append(entry)
        else:
            rep["unknown"].append(entry)

    log(f"SQL analysed: {len(rep['tables'])} tables, prefix '{prefix or '?'}', "
        f"{len(rep['cache'])} cache, {len(rep['orphan'])} orphan, {len(rep['unknown'])} unknown", "INFO")
    return rep, media


def _scan_options(sql_path, opt_table, create_stmt):
    """Read siteurl/home/template/stylesheet and count cache rows."""
    out = {"siteurl": "", "home": "", "active_template": "", "active_stylesheet": "",
           "cache_option_rows": 0}
    cols = parse_create_columns(create_stmt) if create_stmt else []
    try:
        name_idx = cols.index("option_name")
        val_idx = cols.index("option_value")
    except ValueError:
        name_idx, val_idx = 1, 2
    wanted = {"siteurl": "siteurl", "home": "home", "template": "active_template",
              "stylesheet": "active_stylesheet"}
    for stmt in iter_statements(sql_path):
        hm = INSERT_HEAD_RE.match(stmt)
        if not hm or hm.group(2).lower() != opt_table.lower():
            continue
        explicit = hm.group(4)
        if explicit:
            ecols = [c.strip().strip("`\"") for c in explicit.split(",")]
            try:
                n_i, v_i = ecols.index("option_name"), ecols.index("option_value")
            except ValueError:
                n_i, v_i = name_idx, val_idx
        else:
            n_i, v_i = name_idx, val_idx
        for tup in split_value_tuples(stmt[hm.end():]):
            vals = split_tuple_columns(tup)
            if len(vals) <= max(n_i, v_i):
                continue
            oname = unquote_sql(vals[n_i])
            if is_cache_option(oname):
                out["cache_option_rows"] += 1
            key = wanted.get(oname)
            if key:
                out[key] = to_display(unquote_sql(vals[v_i]))
    return out


def _scan_admins(sql_path, prefix, creates):
    """List users that carry an administrator capability."""
    users = {}
    utable = prefix + "users"
    mtable = prefix + "usermeta"
    ucols = parse_create_columns(creates.get(utable, "")) or []
    try:
        uid_i = ucols.index("ID")
    except ValueError:
        uid_i = 0
    try:
        login_i = ucols.index("user_login")
        email_i = ucols.index("user_email")
    except ValueError:
        login_i, email_i = 1, 4
    for stmt in iter_statements(sql_path):
        hm = INSERT_HEAD_RE.match(stmt)
        if not hm:
            continue
        tname = hm.group(2).lower()
        if tname == utable.lower():
            for tup in split_value_tuples(stmt[hm.end():]):
                vals = split_tuple_columns(tup)
                if len(vals) <= max(uid_i, login_i, email_i):
                    continue
                uid = unquote_sql(vals[uid_i])
                # usermeta is dumped before users, so keep a role we already know
                prev_role = users.get(uid, {}).get("role", "")
                users[uid] = {"id": uid, "login": to_display(unquote_sql(vals[login_i])),
                              "email": to_display(unquote_sql(vals[email_i])), "role": prev_role}
        elif tname == mtable.lower():
            for tup in split_value_tuples(stmt[hm.end():]):
                vals = split_tuple_columns(tup)
                if len(vals) < 4:
                    continue
                key = unquote_sql(vals[2])
                if not key.endswith("capabilities"):
                    continue
                uid = unquote_sql(vals[1])
                val = unquote_sql(vals[3]).lower()
                role = "administrator" if "administrator" in val else (
                    "editor" if "editor" in val else "")
                if uid in users:
                    users[uid]["role"] = role or users[uid]["role"]
                else:
                    users[uid] = {"id": uid, "login": "", "email": "", "role": role}
    return [u for u in users.values() if u.get("role") == "administrator"]


def clean_sql(sql_path, out_path, analysis, options=None, log=None, progress=None):
    """Second pass: write a cleaned dump without the dropped tables / rows."""
    log = log or _noop_log
    options = options or {}
    drop_cache_tables = options.get("drop_cache_tables", True)
    drop_orphan_tables = options.get("drop_orphan_tables", True)
    drop_foreign_tables = options.get("drop_foreign_tables", True)
    drop_unknown_tables = options.get("drop_unknown_tables", False)
    drop_cache_rows = options.get("drop_cache_rows", True)
    keep_tables = {t.lower() for t in options.get("keep_tables", [])}
    force_drop = {t.lower() for t in options.get("drop_tables", [])}

    drop = set()
    for key, enabled in (("cache", drop_cache_tables), ("orphan", drop_orphan_tables),
                         ("foreign_prefix", drop_foreign_tables), ("unknown", drop_unknown_tables)):
        if not enabled:
            continue
        for entry in analysis.get(key, []):
            drop.add(entry["table"].lower())
    drop |= force_drop
    drop -= keep_tables
    for entry in analysis.get("core", []):
        drop.discard(entry["table"].lower())

    prefix = analysis.get("prefix", "")
    opt_table = (prefix + "options").lower() if prefix else ""
    opt_cols = []
    rows_removed = 0
    option_rows_removed = 0
    dropped_tables = []
    kept_tables = []
    cur_table = ""

    with open(out_path, "w", encoding=SQL_ENCODING, errors="surrogateescape", newline="") as out:
        out.write(f"-- Cleaned by WordPress Migration & Cleanup tool on "
                  f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        out.write(f"-- Source dump: {os.path.basename(sql_path)}\n")
        out.write("SET SQL_MODE='NO_AUTO_VALUE_ON_ZERO';\nSET FOREIGN_KEY_CHECKS=0;\n\n")
        for stmt in iter_statements(sql_path, progress=progress):
            head = stmt[:400]
            m = TABLE_RE.search(head)
            if m:
                cur_table = m.group(1)
            table_low = (cur_table or "").lower()
            if table_low and table_low in drop:
                if cur_table not in dropped_tables:
                    dropped_tables.append(cur_table)
                continue
            if table_low and cur_table not in kept_tables and m:
                kept_tables.append(cur_table)

            hm = INSERT_HEAD_RE.match(stmt)
            if hm and drop_cache_rows and opt_table and hm.group(2).lower() == opt_table:
                if not opt_cols:
                    opt_cols = list(analysis.get("_option_cols") or
                                    ["option_id", "option_name", "option_value", "autoload"])
                explicit = hm.group(4)
                if explicit:
                    ecols = [c.strip().strip("`\"") for c in explicit.split(",")]
                else:
                    ecols = opt_cols
                try:
                    n_i = ecols.index("option_name")
                except ValueError:
                    n_i = 1
                kept_rows = []
                for tup in split_value_tuples(stmt[hm.end():]):
                    vals = split_tuple_columns(tup)
                    if len(vals) > n_i and is_cache_option(unquote_sql(vals[n_i])):
                        option_rows_removed += 1
                        rows_removed += 1
                        continue
                    kept_rows.append(tup)
                if not kept_rows:
                    continue
                out.write(f"INSERT INTO `{hm.group(2)}` "
                          + (f"({explicit.strip()}) " if explicit else "")
                          + "VALUES " + ",".join(kept_rows) + ";\n")
                continue
            out.write(stmt)
        out.write("\nSET FOREIGN_KEY_CHECKS=1;\n")

    rep = {
        "dropped": dropped_tables,
        "kept": [t for t in kept_tables if t.lower() not in drop],
        "option_rows_removed": option_rows_removed,
        "rows_removed": rows_removed,
        "bytes_before": analysis.get("bytes_before", 0),
        "bytes_after": os.path.getsize(out_path) if os.path.exists(out_path) else 0,
    }
    rep["bytes_freed"] = max(0, rep["bytes_before"] - rep["bytes_after"])
    log(f"SQL cleaned: dropped {len(dropped_tables)} table(s), "
        f"{option_rows_removed} cache/transient option row(s), "
        f"saved {human(rep['bytes_freed'])}", "SUCCESS")
    return rep


# --------------------------------------------------------------------------
# Packaging
# --------------------------------------------------------------------------

def zip_directory(src_dir, out_zip, arc_root=None, log=None):
    """Zip a folder; arc_root controls the top-level folder name in the zip."""
    log = log or _noop_log
    arc_root = arc_root if arc_root is not None else os.path.basename(src_dir.rstrip("/\\"))
    total = 0
    os.makedirs(os.path.dirname(out_zip) or ".", exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for cur, dirs, files in os.walk(src_dir):
            rel_dir = os.path.relpath(cur, src_dir)
            if rel_dir == ".":
                rel_dir = ""
            if not files and not dirs:
                arc = os.path.join(arc_root, rel_dir).replace("\\", "/").rstrip("/") + "/"
                zf.writestr(arc, "")
            for f in files:
                full = os.path.join(cur, f)
                arc = os.path.join(arc_root, rel_dir, f).replace("\\", "/")
                try:
                    zf.write(full, arc)
                    total += 1
                except Exception as e:
                    log(f"Zip skipped {arc}: {e}", "WARN")
    size = os.path.getsize(out_zip)
    log(f"Packaged {total} file(s) -> {os.path.basename(out_zip)} ({human(size)})", "SUCCESS")
    return {"files": total, "bytes": size, "path": out_zip}

