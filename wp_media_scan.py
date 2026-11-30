#!/usr/bin/env python3
"""Runs on the OLD server, next to wp_clean_engine.py.

Two jobs, both over the extracted wp-content - never over the live site:

  --mode media   scan the database dump for every media file the site actually
                 references, move the unreferenced ones out of uploads, then
                 delete the folders that are left empty.
  --mode virus   scan wp-content for backdoors / injections / executables that
                 do not belong, and write a plain-text report next to it.

Only empty folders are ever deleted. Files are moved, never removed.
"""

import os
import re
import sys
import json
import time
import shutil
import argparse
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wp_clean_engine as ce

LOG = []


def work_reporter(label, unit):
    """Flush measured work while it happens, bounded to four updates/second."""
    last = [0.0]
    def emit(done, total):
        now = time.monotonic()
        if now - last[0] < 0.25 and done != total:
            return
        last[0] = now
        print("::WORK::" + json.dumps({"label": label, "unit": unit,
                                      "done": done, "total": total}), flush=True)
    return emit


def log(msg, level="INFO"):
    LOG.append({"level": level, "msg": str(msg)})
    print(f"::LOG::{level}::{msg}", flush=True)


def report_out(data):
    print("::REPORT::" + json.dumps(data), flush=True)


# --------------------------------------------------------------------------
# media
# --------------------------------------------------------------------------

def drop_empty_dirs(root):
    """Delete folders that hold nothing at all. Repeats until nothing changes."""
    removed = []
    while True:
        gone = 0
        for cur, dirs, files in os.walk(root, topdown=False):
            if cur == root:
                continue
            try:
                if not os.listdir(cur):
                    os.rmdir(cur)
                    removed.append(os.path.relpath(cur, root).replace("\\", "/"))
                    gone += 1
            except OSError:
                pass
        if not gone:
            return removed


def run_media(content, sql_path, out_dir):
    uploads = os.path.join(content, "uploads")
    if not os.path.isdir(uploads):
        raise SystemExit("::ERROR::uploads folder not found in the extracted wp-content")
    if not os.path.isfile(sql_path):
        raise SystemExit(f"::ERROR::database dump not found: {sql_path}")

    log(f"Reading {os.path.basename(sql_path)} "
        f"({ce.human(os.path.getsize(sql_path))}) to list every referenced file...")
    t0 = time.time()
    _analysis, media = ce.analyze_sql(sql_path, collect_media=True, log=lambda m, l="INFO": None,
                                    progress=work_reporter("Reading media references", "bytes"))
    refs = ce.MediaRefs(media)
    # images a theme or a page builder's CSS points at directly, not through the database
    refs.add(ce.media_refs_in_files(os.path.join(content, "themes")))
    refs.add(ce.media_refs_in_files(uploads))
    log(f"The site references {len(media)} distinct media name(s) in the database and "
        f"{len(refs) - len(media) if len(refs) > len(media) else 0} more in theme / uploads files. "
        f"({time.time() - t0:.0f}s)", "SUCCESS")

    # only the YYYY year folders hold the media library
    years = sorted(d for d in os.listdir(uploads)
                   if ce.YEAR_DIR_RE.match(d) and os.path.isdir(os.path.join(uploads, d)))
    log(f"Scanning year folder(s): {', '.join(years) or '(none)'}")

    moved, kept, skipped = [], 0, 0
    total_files = sum(len(files) for year in years for _cur, _dirs, files
                      in os.walk(os.path.join(uploads, year)))
    scanned = 0
    progress = work_reporter("Checking media files", "files")
    moved_bytes = 0
    for year in years:
        ydir = os.path.join(uploads, year)
        for cur, dirs, files in os.walk(ydir):
            for name in files:
                progress(scanned, max(total_files, scanned + 1))
                scanned += 1
                full = os.path.join(cur, name)
                low = name.lower()
                ext = os.path.splitext(low)[1]
                if ext not in ce.PRUNABLE_MEDIA_EXT:
                    skipped += 1          # never touch anything that is not media
                    continue
                if refs.used(low):           # the name, its original, or the image it is a size / copy of
                    kept += 1
                    continue
                rel = os.path.relpath(full, uploads).replace("\\", "/")
                dest = os.path.join(out_dir, rel)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                shutil.move(full, dest)
                moved.append({"path": rel, "bytes": size})
                moved_bytes += size

    progress(scanned, max(total_files, scanned))
    log(f"{kept} file(s) are in use and stay. {len(moved)} unreferenced file(s) "
        f"({ce.human(moved_bytes)}) moved out. {skipped} non-media file(s) left alone.",
        "SUCCESS" if moved else "INFO")

    empties = drop_empty_dirs(uploads)
    if empties:
        log(f"{len(empties)} empty folder(s) deleted from uploads: "
            f"{', '.join(empties[:8])}{' ...' if len(empties) > 8 else ''}", "SUCCESS")
    else:
        log("No empty folders were left in uploads.", "INFO")

    report_out({"ok": True, "mode": "media",
                "referenced": len(media), "kept": kept, "skipped_non_media": skipped,
                "moved": len(moved), "moved_bytes": moved_bytes,
                "moved_sample": moved[:100],
                "empty_dirs_removed": empties,
                "uploads_bytes": ce.dir_size(uploads)})


def run_upload_entries(content, sql_path):
    """The top-level folders / files of uploads/ the database points at - they stay when uploads is stripped."""
    if not os.path.isfile(sql_path):
        raise SystemExit(f"::ERROR::database dump not found: {sql_path}")
    analysis, _media = ce.analyze_sql(sql_path, collect_media=True, log=lambda m, l="INFO": None,
                                      progress=work_reporter("Reading uploads references", "bytes"))
    entries = analysis.get("upload_refs") or []
    log(f"The database points at {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} of uploads/.")
    report_out({"ok": True, "mode": "uploadrefs", "entries": entries})


# --------------------------------------------------------------------------
# virus
# --------------------------------------------------------------------------

def run_virus(content, report_path, domain, quarantine_dir=""):
    log(f"Scanning {content} for backdoors, injections and files that do not belong...")
    t0 = time.time()
    rep = ce.CleanReport()
    total_files = sum(len(files) for _cur, _dirs, files in os.walk(content))
    progress = work_reporter("Scanning files for malware", "files")
    ce.scan_malware(content, rep, quarantine_dir="", auto_quarantine=False,
                    log=lambda m, l="INFO": None,
                    progress=lambda done, _path: progress(done, max(total_files, done)))
    findings = rep.get("malware", []) or []
    high = [f for f in findings if f.get("severity") == "HIGH"]
    review = [f for f in findings if f.get("severity") != "HIGH"]

    # Anything rated HIGH can take the site over, so it comes out of wp-content
    # straight away - moved into quarantine, never deleted, so it can still be
    # looked at. REVIEW findings are left alone: those are usually a security
    # plugin's own obfuscated code, and removing them would break the plugin.
    if high and quarantine_dir:
        log(f"{len(high)} HIGH risk file(s) found - removing them from wp-content now...",
            "WARN")
        for f in high:
            full = os.path.join(content, f["path"].replace("/", os.sep))
            if not os.path.isfile(full):
                f["action"] = "already gone"
                continue
            dest = ce.move_to_quarantine(full, content, quarantine_dir)
            if dest:
                f["action"] = "removed"
                f["quarantined_to"] = dest
                log(f"  removed: {f['path']}  ({', '.join(f.get('hits') or [])}) "
                    f"-> quarantine/{os.path.basename(dest)}", "WARN")
            else:
                f["action"] = "could not remove"
                log(f"  COULD NOT remove {f['path']} - do it by hand", "ERROR")
    removed = [f for f in high if f.get("action") == "removed"]

    lines = [
        "WordPress Migration & Cleanup - virus / malware scan",
        "=" * 62,
        f"Site       : {domain}",
        f"Scanned    : {content}",
        f"Generated  : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Findings   : {len(findings)} total - {len(high)} HIGH, {len(review)} REVIEW",
        f"Action     : {len(removed)} HIGH risk file(s) removed from wp-content "
        f"and put in quarantine/",
        "",
    ]
    if not findings:
        lines.append("Nothing suspicious was found. The files are clean.")
    else:
        if removed:
            lines.append("HIGH risk files were removed from the site as soon as they were "
                         "found. They are not deleted - each one is in the quarantine "
                         "folder so it can still be examined.")
        lines.append("REVIEW findings are left in place: they are usually a security "
                     "plugin's own obfuscated code, and removing them would break it.")
        lines.append("")
        for label, group in (("HIGH RISK - REMOVED", high), ("REVIEW - left in place", review)):
            if not group:
                continue
            lines.append(f"--- {label} ({len(group)}) " + "-" * max(4, 40 - len(label)))
            for f in group:
                mark = f"  [{f.get('action', 'flagged')}] " if f.get("action") else "  "
                lines.append(f"{mark}{f['path']}")
                lines.append(f"      {', '.join(f.get('hits') or [])}")
                if f.get("quarantined_to"):
                    lines.append(f"      -> {f['quarantined_to']}")
            lines.append("")
    body = "\n".join(lines) + "\n"
    os.makedirs(os.path.dirname(report_path) or ".", exist_ok=True)
    with open(report_path, "w", encoding="utf-8", errors="replace") as f:
        f.write(body)

    for f in review[:10]:
        log(f"  review (left in place)  {f['path']}  ({', '.join(f.get('hits') or [])})", "INFO")
    if not findings:
        log("Nothing suspicious found in wp-content.", "SUCCESS")
    elif removed:
        log(f"{len(removed)} threat(s) removed from the site and quarantined.", "SUCCESS")
    log(f"Scan report written to {report_path} ({time.time() - t0:.0f}s)", "SUCCESS")

    report_out({"ok": True, "mode": "virus", "report": report_path,
                "total": len(findings), "high": len(high), "review": len(review),
                "removed": len(removed), "quarantine": quarantine_dir,
                "findings": findings[:200]})


# --------------------------------------------------------------------------
# sql cleaning
# --------------------------------------------------------------------------

def run_sqlclean(content, sql_path, out_sql, keep_unknown, keep_foreign):
    """WordPress' own tables stay. Tables belonging to plugins that are still
    installed stay. Everything a removed plugin left behind goes, and cache
    tables and rows go whether their plugin is installed or not."""
    if not os.path.isfile(sql_path):
        raise SystemExit(f"::ERROR::database dump not found: {sql_path}")

    plugins = ce.list_plugin_slugs(os.path.join(content, "plugins"))
    log(f"{len(plugins)} plugin(s) are installed on the site: "
        f"{', '.join(plugins[:10])}{' ...' if len(plugins) > 10 else ''}")

    log(f"Reading {os.path.basename(sql_path)} ({ce.human(os.path.getsize(sql_path))})...")
    analysis, _media = ce.analyze_sql(sql_path, installed_plugins=plugins,
                                      collect_media=False, log=lambda m, l="INFO": None,
                                      progress=work_reporter("Reading database dump", "bytes"))
    counts = {k: len(analysis.get(k, [])) for k in
              ("core", "plugin", "cache", "orphan", "unknown", "foreign_prefix")}
    log(f"prefix {analysis.get('prefix') or '?'} - tables: "
        + ", ".join(f"{k} {v}" for k, v in counts.items() if v), "SUCCESS")
    # the tables that stay are one line; only what leaves (or might) is listed
    log(f"  kept: {counts['core']} WordPress table(s) and {counts['plugin']} table(s) of "
        f"plugins that are still installed", "INFO")
    for key, why in (("cache", "cache plugin - always dropped"),
                     ("orphan", "plugin no longer installed - dropped")):
        for t in analysis.get(key, [])[:25]:
            log(f"  {t['table']}  ({why})", "WARN")
    unknown = [{"table": t["table"], "rows": t.get("rows", 0), "size_h": t.get("size_h", "")}
               for t in analysis.get("unknown", [])]
    for t in unknown:
        log(f"  {t['table']}  (not recognised, {t['rows']} row(s), {t['size_h']} - "
            f"{'KEPT' if keep_unknown else 'DROPPED: its data is only in the full backup'})", "WARN")

    opts = {
        "drop_cache_tables": True,      # cache goes, installed or not
        "drop_cache_rows": True,        # transients / cache rows in options
        "drop_orphan_tables": True,     # a removed plugin's leftovers
        "drop_unknown_tables": not keep_unknown,
        "drop_foreign_tables": not keep_foreign,
    }
    rep = ce.clean_sql(sql_path, out_sql, analysis, opts, log=lambda m, l="INFO": None,
                       progress=work_reporter("Cleaning database dump", "bytes"))
    log(f"{len(rep['dropped'])} table(s) dropped, {len(rep['kept'])} kept, "
        f"{rep['option_rows_removed']} cache/transient option row(s) removed, "
        f"{ce.human(rep['bytes_freed'])} saved "
        f"({ce.human(rep['bytes_before'])} -> {ce.human(rep['bytes_after'])})", "SUCCESS")
    if rep["dropped"]:
        log("dropped: " + ", ".join(rep["dropped"][:20])
            + (" ..." if len(rep["dropped"]) > 20 else ""), "WARN")

    report_out({"ok": True, "mode": "sqlclean", "out": out_sql,
                "prefix": analysis.get("prefix", ""), "counts": counts,
                "installed_plugins": plugins,
                "unknown_tables": unknown, "unknown_dropped": not keep_unknown,
                "dropped": rep["dropped"], "kept": rep["kept"],
                "option_rows_removed": rep["option_rows_removed"],
                "rows_removed": rep.get("rows_removed", 0),
                "bytes_before": rep["bytes_before"], "bytes_after": rep["bytes_after"],
                "bytes_freed": rep["bytes_freed"]})


def strip_infected_rows(sql_path):
    """Rewrite the dump without the individual rows that carry injected code.

    Only the offending row is dropped, never the table, and only when a row
    actually matches a backdoor pattern - so a clean post next to an infected
    one is untouched."""
    out_path = sql_path + ".clean"
    dropped = {}
    cur_table = ""
    with open(out_path, "w", encoding=ce.SQL_ENCODING, errors="surrogateescape",
              newline="") as out:
        for stmt in ce.iter_statements(sql_path):
            m = ce.TABLE_RE.search(stmt[:400])
            if m:
                cur_table = m.group(1)
            hm = ce.INSERT_HEAD_RE.match(stmt)
            low = stmt.lower()
            if not hm or not any(tok in low for tok in
                                 ("eval(", "base64_decode", "gzinflate", "<script",
                                  "shell_exec", "str_rot13", "assert(", "create_function")):
                out.write(stmt)
                continue
            kept, gone = [], 0
            for tup in ce.split_value_tuples(stmt[hm.end():]):
                if ce.scan_text_for_malware(tup):
                    gone += 1
                    continue
                kept.append(tup)
            if not gone:
                out.write(stmt)
                continue
            dropped[cur_table] = dropped.get(cur_table, 0) + gone
            if kept:
                explicit = hm.group(4)
                out.write(f"INSERT INTO `{hm.group(2)}` "
                          + (f"({explicit.strip()}) " if explicit else "")
                          + "VALUES " + ",".join(kept) + ";\n")
    if dropped:
        os.replace(out_path, sql_path)
    else:
        os.remove(out_path)
    return dropped


def run_sqlvirus(sql_path, report_path, domain, remove=True):
    """Read every statement of the cleaned dump looking for injected code, and
    take the infected rows out before the dump ever reaches the new server."""
    if not os.path.isfile(sql_path):
        raise SystemExit(f"::ERROR::cleaned dump not found: {sql_path}")
    log(f"Scanning {os.path.basename(sql_path)} "
        f"({ce.human(os.path.getsize(sql_path))}) table by table...")
    t0 = time.time()
    analysis, _m = ce.analyze_sql(sql_path, collect_media=False, log=lambda m, l="INFO": None)
    findings = analysis.get("malware", []) or []
    tables = analysis.get("tables", []) or []
    rows = sum((analysis.get("table_rows") or {}).values())

    dropped = {}
    if findings and remove:
        log(f"{len(findings)} infected entr(y/ies) found - taking those rows out of the "
            f"dump before it reaches the new server...", "WARN")
        before = os.path.getsize(sql_path)
        dropped = strip_infected_rows(sql_path)
        for table, n in sorted(dropped.items()):
            log(f"  removed {n} infected row(s) from {table}", "WARN")
        if dropped:
            log(f"dump {ce.human(before)} -> {ce.human(os.path.getsize(sql_path))} "
                f"after removing {sum(dropped.values())} row(s)", "SUCCESS")
        else:
            log("The patterns were in statements that hold no row data - nothing to remove.",
                "INFO")

    lines = [
        "WordPress Migration & Cleanup - database virus / malware scan",
        "=" * 62,
        f"Site       : {domain}",
        f"Scanned    : {sql_path}",
        f"Generated  : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Coverage   : {len(tables)} table(s), {rows} row(s)",
        f"Findings   : {len(findings)}",
        f"Action     : {sum(dropped.values())} infected row(s) removed from "
        f"{len(dropped)} table(s)",
        "",
    ]
    if not findings:
        lines.append("No injected code was found in any table or row.")
    else:
        if dropped:
            lines.append("The infected rows were removed from the dump as soon as they were "
                         "found, so they never reached the new site. Only those rows went - "
                         "the tables and every clean row around them are intact.")
            for table, n in sorted(dropped.items()):
                lines.append(f"    {table}: {n} row(s) removed")
        else:
            lines.append("The patterns were not inside row data, so nothing needed removing.")
        lines.append("")
        for f in findings:
            lines.append(f"  table: {f.get('table') or '(unknown)'}   -   {f.get('pattern', '?')}")
            if f.get("snippet"):
                lines.append(f"      ...{f['snippet']}...")
        lines.append("")
    body = "\n".join(lines) + "\n"
    os.makedirs(os.path.dirname(report_path) or ".", exist_ok=True)
    with open(report_path, "w", encoding="utf-8", errors="replace") as f:
        f.write(body)

    for f in findings[:12]:
        log(f"  suspicious in {f.get('table') or '(unknown)'}: {f.get('pattern', '?')}", "WARN")
    if not findings:
        log(f"Clean - nothing suspicious across {len(tables)} table(s) / {rows} row(s).",
            "SUCCESS")
    log(f"Scan report written to {report_path} ({time.time() - t0:.0f}s)", "SUCCESS")
    report_out({"ok": True, "mode": "sqlvirus", "report": report_path,
                "tables": len(tables), "rows": rows,
                "total": len(findings), "findings": findings[:200],
                "rows_removed": sum(dropped.values()), "dropped_per_table": dropped})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True,
                    choices=("media", "uploadrefs", "virus", "sqlclean", "sqlvirus"))
    ap.add_argument("--content", default="")
    ap.add_argument("--sql", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--report", default="")
    ap.add_argument("--domain", default="")
    ap.add_argument("--keep-unknown", action="store_true")
    ap.add_argument("--keep-foreign", action="store_true")
    ap.add_argument("--quarantine", default="")
    ap.add_argument("--report-only", action="store_true")
    a = ap.parse_args()
    if a.mode == "media":
        run_media(a.content, a.sql, a.out)
    elif a.mode == "uploadrefs":
        run_upload_entries(a.content, a.sql)
    elif a.mode == "virus":
        run_virus(a.content, a.report, a.domain or "(site)", a.quarantine)
    elif a.mode == "sqlclean":
        run_sqlclean(a.content, a.sql, a.out, a.keep_unknown, a.keep_foreign)
    else:
        run_sqlvirus(a.sql, a.report, a.domain or "(site)", remove=not a.report_only)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        print(f"::ERROR::{type(e).__name__}: {e}", flush=True)
        sys.exit(1)
