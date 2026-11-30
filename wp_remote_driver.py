"""Runs ON the old server (python3) and does the whole cleanup there.

The orchestrator uploads this file together with wp_clean_engine.py, runs it
over SSH and reads the JSON report from stdout. Nothing is transferred to the
machine that runs the tool: the staging copy, the database dump and the
cleaned SQL all stay on the server until they are pushed straight to the new
server.

    python3 wp_remote_driver.py --plan /root/.wpmig/<user>.json

The plan file holds every option so nothing has to be quoted into a shell.
"""

import os
import sys
import json
import time
import shutil
import argparse
import subprocess

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import wp_clean_engine as ce  # noqa: E402

LOG = []


def log(msg, level="INFO"):
    LOG.append({"level": level, "msg": str(msg), "t": round(time.time(), 1)})
    print(f"::LOG::{level}::{msg}", flush=True)


def run(cmd, timeout=3600):
    p = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=timeout)
    return p.returncode, p.stdout.decode("utf-8", "ignore"), p.stderr.decode("utf-8", "ignore")


def build_stage(docroot, stage):
    """Hardlink copy of wp-content - instant and it costs no extra disk."""
    if os.path.isdir(stage):
        shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    src = os.path.join(docroot, "wp-content")
    dst = os.path.join(stage, "wp-content")
    rc, _o, err = run(f"cp -al {ce.shell_quote(src)} {ce.shell_quote(dst)}")
    if rc != 0 or not os.path.isdir(dst):
        log(f"hardlink copy not possible ({err.strip()[:120]}) - falling back to a real copy", "WARN")
        rc, _o, err = run(f"cp -a {ce.shell_quote(src)} {ce.shell_quote(dst)}")
        if rc != 0:
            raise RuntimeError(f"could not copy wp-content: {err.strip()[:200]}")
    return dst


def dump_database(db_name, charset, out_path):
    charset = charset or "utf8mb4"
    base = (f"mysqldump --single-transaction --quick --skip-lock-tables "
            f"--default-character-set={ce.shell_quote(charset)} {ce.shell_quote(db_name)}")
    rc, _o, err = run(f"{base} --routines --events --set-gtid-purged=OFF > {ce.shell_quote(out_path)} 2>/tmp/.wpmig_dump_err")
    if rc != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) < 512:
        rc, _o, err = run(f"{base} > {ce.shell_quote(out_path)} 2>/tmp/.wpmig_dump_err")
    if rc != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) < 512:
        detail = ""
        try:
            with open("/tmp/.wpmig_dump_err", "r", errors="ignore") as f:
                detail = f.read()[:300]
        except OSError:
            pass
        raise RuntimeError(f"mysqldump failed for {db_name}: {detail or err[:200]}")
    return os.path.getsize(out_path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", required=True)
    a = ap.parse_args()
    with open(a.plan, "r", encoding="utf-8") as f:
        plan = json.load(f)

    docroot = plan["docroot"]
    stage = plan["stage"]
    opts = plan.get("options", {})
    t0 = time.time()

    report = {"ok": False, "docroot": docroot, "stage": stage}
    quarantine = os.path.join(stage, "quarantine")
    os.makedirs(os.path.dirname(stage) or "/", exist_ok=True)

    # -- 1. config values --------------------------------------------------
    cfg_path = os.path.join(docroot, "wp-config.php")
    if not os.path.isfile(cfg_path):
        raise RuntimeError(f"wp-config.php not found in {docroot}")
    with open(cfg_path, "r", encoding="utf-8", errors="ignore") as f:
        cfg = ce.parse_wp_config(f.read())
    report["config"] = {"DB_HOST": cfg.get("DB_HOST") or "localhost",
                        "DB_CHARSET": cfg.get("DB_CHARSET") or "utf8mb4",
                        "DB_COLLATE": cfg.get("DB_COLLATE") or "",
                        "table_prefix": cfg.get("table_prefix") or "wp_"}
    report["db_name"] = cfg.get("DB_NAME", "")
    log(f"config: DB_HOST={report['config']['DB_HOST']}, DB_CHARSET={report['config']['DB_CHARSET']}, "
        f"prefix={report['config']['table_prefix']}")

    # -- 2. staging copy ---------------------------------------------------
    wc = build_stage(docroot, stage)
    size_before = ce.dir_size(wc)
    log(f"staging copy ready ({ce.human(size_before)})")

    # -- 3. database dump --------------------------------------------------
    raw_sql = os.path.join(stage, "site.sql")
    sql_bytes = dump_database(report["db_name"], report["config"]["DB_CHARSET"], raw_sql)
    log(f"database exported: {report['db_name']} ({ce.human(sql_bytes)})")

    # -- 4. analyse --------------------------------------------------------
    plugins = ce.list_plugin_slugs(os.path.join(wc, "plugins"))
    analysis, media = ce.analyze_sql(raw_sql, installed_plugins=plugins, log=log)
    report["analysis"] = {k: analysis.get(k) for k in
                          ("prefix", "siteurl", "home", "active_template", "active_stylesheet",
                           "admins", "malware", "tables")}
    report["tables"] = {k: [t["table"] for t in analysis.get(k, [])]
                        for k in ("core", "plugin", "cache", "orphan", "unknown", "foreign_prefix")}

    # -- 5. clean the staged copy -----------------------------------------
    clean = ce.CleanReport()
    clean["bytes_before"] = size_before
    ce.clean_wp_content(wc, clean, log)
    ce.clean_themes(os.path.join(wc, "themes"), analysis.get("active_template"),
                    analysis.get("active_stylesheet"), clean, log)
    refs = ce.MediaRefs(media)          # + images the kept theme or page-builder CSS points at directly
    refs.add(ce.media_refs_in_files(os.path.join(wc, "themes")))
    refs.add(ce.media_refs_in_files(os.path.join(wc, "uploads")))
    ce.clean_uploads(os.path.join(wc, "uploads"), clean, used_media=refs,
                     used_entries=analysis.get("upload_refs"),
                     remove_unused=bool(opts.get("remove_unused_media")),
                     quarantine_dir=quarantine, log=log,
                     keep_dirs=opts.get("uploads_keep_dirs"),
                     drop_plugin_dirs=opts.get("uploads_drop_plugin_dirs", True),
                     remove_empty=opts.get("remove_empty_dirs", True))
    if not opts.get("skip_file_scan"):
        ce.scan_malware(wc, clean, quarantine_dir=quarantine,
                        auto_quarantine=bool(opts.get("auto_quarantine", True)), log=log)
    clean["bytes_after"] = ce.dir_size(wc)
    report["clean"] = {k: clean.get(k) for k in
                       ("bytes_before", "bytes_after", "bytes_freed", "entries_removed",
                        "malware", "unused_media", "warnings", "active_theme", "themes")}
    report["clean"]["removed_sample"] = clean["removed"][:60]
    report["plugins"] = plugins
    report["themes_kept"] = sorted(d for d in os.listdir(os.path.join(wc, "themes"))
                                   if os.path.isdir(os.path.join(wc, "themes", d)))

    # -- 6. cleaned SQL ----------------------------------------------------
    cleaned_sql = os.path.join(stage, "cleaned-site.sql")
    sql_opts = {
        "drop_cache_tables": bool(opts.get("drop_cache_tables", True)),
        "drop_orphan_tables": bool(opts.get("drop_orphan_tables", True)),
        "drop_foreign_tables": bool(opts.get("drop_foreign_tables", True)),
        "drop_unknown_tables": bool(opts.get("drop_unknown_tables", False)),
        "drop_cache_rows": bool(opts.get("drop_cache_rows", True)),
    }
    sql_rep = ce.clean_sql(raw_sql, cleaned_sql, analysis, sql_opts, log)
    report["sql"] = sql_rep
    try:
        os.remove(raw_sql)
    except OSError:
        pass

    # -- 7. compress the SQL for the hop to the new server -----------------
    rc, _o, _e = run(f"(command -v pigz >/dev/null && pigz -f -3 {ce.shell_quote(cleaned_sql)}) "
                     f"|| gzip -f -3 {ce.shell_quote(cleaned_sql)}")
    gz = cleaned_sql + ".gz"
    report["cleaned_sql"] = gz if os.path.exists(gz) else cleaned_sql
    report["cleaned_sql_bytes"] = os.path.getsize(report["cleaned_sql"])

    report["wp_content"] = wc
    report["wp_content_bytes"] = clean["bytes_after"]
    report["seconds"] = round(time.time() - t0, 1)
    report["ok"] = True
    report["log"] = LOG

    with open(os.path.join(stage, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, default=str)
    print("::REPORT::" + json.dumps(report, default=str), flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # the orchestrator shows this verbatim
        print("::ERROR::" + f"{type(e).__name__}: {e}", flush=True)
        sys.exit(1)
