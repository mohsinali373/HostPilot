import os
import json
import ssl
import base64
import secrets
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import whm_domains

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

RUNNER_PHP = r"""<?php
error_reporting(0);
header('Content-Type: application/json');
$root = __DIR__;
if (!file_exists($root.'/wp-config.php')) { echo json_encode(array('success'=>false,'skip'=>true,'reason'=>'No WordPress here')); exit; }
define('WP_USE_THEMES', false);
require_once $root.'/wp-load.php';
if (!function_exists('wp_set_password')) { require_once ABSPATH.'wp-includes/pluggable.php'; }
global $wpdb;
$OP = '__OP__';
$P = json_decode(base64_decode('__PARAMS_B64__'), true);
$out = array('success'=>true, 'op'=>$OP);
try {
  if ($OP === 'list') {
    $users = get_users(array('orderby'=>'ID','order'=>'ASC'));
    $arr = array();
    foreach ($users as $u) {
      $arr[] = array(
        'id'      => (int)$u->ID,
        'login'   => $u->user_login,
        'display' => $u->display_name,
        'email'   => $u->user_email,
        'roles'   => array_values($u->roles)
      );
    }
    $out['users'] = $arr; $out['count'] = count($arr);
  } else {
    $ids = isset($P['ids']) ? array_map('intval', $P['ids']) : array();
    if (empty($ids)) { $out = array('success'=>false,'reason'=>'No user IDs targeted'); }
    else {
      $done = array(); $errors = array();
      foreach ($ids as $id) {
        $u = get_user_by('id', $id);
        if (!$u) { $errors[] = "ID $id not found"; continue; }
        if ($OP === 'password') {
          try {
            wp_set_password($P['value'], $id);
            // Read from the database instead of the cached WP_User object.
            $hash = $wpdb->get_var($wpdb->prepare("SELECT user_pass FROM {$wpdb->users} WHERE ID = %d", $id));
            if (is_string($hash) && $hash !== '' && wp_check_password($P['value'], $hash)) {
              $done[] = $id;
            } else {
              $errors[] = "ID $id: could not verify the new password in the database";
            }
          } catch (Throwable $e) {
            $errors[] = "ID $id: password update or verification failed";
          }
        } elseif ($OP === 'display') {
          wp_update_user(array('ID'=>$id,'display_name'=>$P['value']));
          update_user_meta($id, 'nickname', $P['value']); $done[] = $id;
        } elseif ($OP === 'email' && !is_email($P['value'])) {
          $errors[] = "ID $id: '".$P['value']."' is not a valid email address";
        } elseif ($OP === 'email') {
          $r = wp_update_user(array('ID'=>$id,'user_email'=>$P['value']));
          if (is_wp_error($r)) { $errors[] = "ID $id: ".$r->get_error_message(); } else { $done[] = $id; }
        } elseif ($OP === 'username') {
          if (get_user_by('login', $P['value'])) { $errors[] = "ID $id: username '".$P['value']."' already exists"; }
          else {
            $pre = $wpdb->users;
            $wpdb->query($wpdb->prepare("UPDATE $pre SET user_login=%s WHERE ID=%d", $P['value'], $id));
            clean_user_cache($id); $done[] = $id;
          }
        } elseif ($OP === 'delete') {
          if (!function_exists('wp_delete_user')) { require_once ABSPATH.'wp-admin/includes/user.php'; }
          if (wp_delete_user($id)) { $done[] = $id; } else { $errors[] = "ID $id: delete failed"; }
        } else { $errors[] = 'unknown op'; }
      }
      $out['done'] = $done; $out['errors'] = $errors; $out['count'] = count($done);
      if (empty($done) && !empty($errors)) { $out['success'] = false; $out['reason'] = implode('; ', $errors); }
    }
  }
} catch (Exception $e) { $out = array('success'=>false,'reason'=>$e->getMessage()); }
echo json_encode($out);
"""

def normalize_domain(d):
    d = (d or "").strip().lower()
    if "://" in d:
        d = d.split("://", 1)[1]
    return d.split("/")[0].split(":")[0].strip()

def list_accounts(host, token, skip_suspended=True):
    url = f"https://{host}:2087/json-api/listaccts?api.version=1"
    req = urllib.request.Request(url, headers={"Authorization": f"whm root:{token.strip()}"})
    with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
        data = json.loads(resp.read().decode())
    out = []
    for a in data.get("data", {}).get("acct", []):
        if skip_suspended and str(a.get("suspended", "0")) == "1":
            continue
        if a.get("user"):
            out.append({"user": a.get("user"), "domain": (a.get("domain") or "").strip().lower()})
    return out

def _run_on_site(host, port, token, user, domain, op, params, log, reldir="public_html"):
    reldir = (reldir or "public_html").strip("/") or "public_html"
    php = RUNNER_PHP.replace("__OP__", op).replace(
        "__PARAMS_B64__", base64.b64encode(json.dumps(params).encode()).decode())
    fname = "wp_mgmt_" + secrets.token_hex(6) + ".php"

    up_url = (f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}"
              f"&cpanel_jsonapi_apiversion=3&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=save_file_content")
    post = urllib.parse.urlencode({"dir": reldir, "file": fname, "content": php}).encode()
    req = urllib.request.Request(up_url, data=post, headers={"Authorization": f"whm root:{token}"})
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            ur = json.loads(r.read().decode())
            if not ur.get("result", {}).get("status"):
                return {"success": False, "reason": "Could not write runner to public_html"}
    except Exception as e:
        return {"success": False, "reason": f"Upload error: {e}"}

    result = None
    tried = []
    ua = {"User-Agent": "Mozilla/5.0 (compatible; WP-Manager/1.0)"}
    for url, extra in [
        (f"http://{host}/{fname}", {"Host": domain}),
        (f"https://{domain}/{fname}", {}),
        (f"http://{domain}/{fname}", {}),
        (f"https://{host}/{fname}", {"Host": domain}),
    ]:
        headers = dict(ua)
        headers.update(extra)
        tried.append(url)
        try:
            rr = requests.get(url, headers=headers, verify=False, timeout=15, allow_redirects=True)
            body = (rr.text or "").strip()
            if rr.status_code == 200 and body.startswith("{"):
                result = rr.json()
                break
        except Exception:
            continue

    try:
        del_url = (f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}"
                   f"&cpanel_jsonapi_apiversion=2&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=fileop"
                   f"&op=unlink&sourcefiles={urllib.parse.quote(reldir + '/' + fname)}")
        req = urllib.request.Request(del_url, headers={"Authorization": f"whm root:{token}"})
        urllib.request.urlopen(req, timeout=10, context=ctx)
    except Exception:
        pass

    if result is None:
        return {"success": False, "reason": "Runner unreachable over HTTP/HTTPS (tried: " + ", ".join(tried)
                + "). The live server could not open the site; check firewall/CSF egress and Cloudflare."}
    return result

def _accounts_for(host, token, sites, port=2087):
    domains = whm_domains.get_all_domains(host, token, port=port, skip_suspended=True, include_docroot=True)
    if sites:
        wanted = set(normalize_domain(s) for s in sites if s and s.strip())
        domains = [d for d in domains if d["domain"] in wanted]
    seen = set()
    uniq = []
    for d in domains:
        key = (d["user"], d.get("reldir", "public_html"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(d)
    return uniq

def scan_users(host, token, sites=None, port=2087, log_cb=None, row_cb=None, progress_cb=None):
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    if not host or not token:
        return {"rows": [], "sites": 0, "accounts": 0, "error": "WHM server host/token not configured."}
    try:
        accounts = _accounts_for(host, token, sites, port)
    except Exception as e:
        return {"rows": [], "sites": 0, "accounts": 0, "error": f"Could not list accounts from WHM: {e}"}
    if sites and not accounts:
        return {"rows": [], "sites": 0, "accounts": 0, "error": "None of the pasted sites were found on this server."}

    total = len(accounts)
    log(f"Scanning {total} site(s) (incl. subdomains) for WordPress users (parallel)...", "INFO")
    if progress_cb:
        progress_cb(0, total)

    def scan_one(a):
        return a, _run_on_site(host, port, token, a["user"], a["domain"], "list", {}, log, reldir=a.get("reldir", "public_html"))

    rows = []
    scanned = 0
    done = 0
    with ThreadPoolExecutor(max_workers=10) as ex:
        futs = [ex.submit(scan_one, a) for a in accounts]
        for fut in as_completed(futs):
            a, r = fut.result()
            done += 1
            if r.get("skip"):
                log(f"[{a['domain']}] No WordPress — skipped.", "WARN")
            elif r.get("users") is not None:
                scanned += 1
                for u in r["users"]:
                    row = {
                        "domain": a["domain"], "cpanel_user": a["user"],
                        "id": u.get("id"), "login": u.get("login", ""),
                        "display": u.get("display", ""), "email": u.get("email", ""),
                        "roles": u.get("roles", []),
                    }
                    rows.append(row)
                    if row_cb:
                        row_cb(row)
                log(f"[{a['domain']}] {r.get('count', 0)} user(s) found.", "SUCCESS")
            else:
                log(f"[{a['domain']}] Could not reach site: {r.get('reason', 'unknown')}", "ERROR")
            if progress_cb:
                progress_cb(done, total)

    accounts_count = len(set(r["cpanel_user"] for r in rows))
    log(f"Scan complete: {len(rows)} user(s) across {scanned} WordPress site(s) in {accounts_count} account(s).", "INFO")
    return {"rows": rows, "sites": scanned, "accounts": accounts_count}

def apply_to_users(host, token, op, value, targets, port=2087, log_cb=None, row_cb=None, progress_cb=None, site_done=None):
    def log(msg, level="INFO"):
        (log_cb or (lambda m, l="INFO": print(m)))(msg, level)

    try:
        dmap = {d["domain"]: d for d in whm_domains.get_all_domains(host, token, port=port, skip_suspended=True, include_docroot=True)}
    except Exception as e:
        return {"results": [], "ok": 0, "fail": 0, "total": 0, "error": f"Could not list accounts: {e}"}

    ok_label = {"delete": "deleted", "password": "password updated and verified"}.get(op, f"{op} updated")
    total = sum(len(t["ids"]) for t in targets if isinstance(t.get("ids"), list))
    log(f"Applying '{op}' to {total} user(s) across {len(targets)} site(s)...", "INFO")
    if progress_cb:
        progress_cb(0, total)

    def apply_site(t):
        domain = t.get("domain")
        ids = []
        for x in (t.get("ids") if isinstance(t.get("ids"), list) else []):
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                pass                                    # a user id that is not a number is skipped
        if not ids:
            return []
        info = dmap.get(domain)
        if not info:
            return [{"domain": domain, "id": _id, "status": "FAILED", "detail": "cPanel account not found"} for _id in ids]
        r = _run_on_site(host, port, token, info["user"], domain, op, {"ids": ids, "value": value}, log, reldir=info.get("reldir", "public_html"))
        done_ids = set(r.get("done", []) or [])
        err_text = "; ".join(r.get("errors", []) or []) or r.get("reason", "Failed")
        out = []
        for _id in ids:
            if _id in done_ids:
                out.append({"domain": domain, "id": _id, "status": "SUCCESS", "detail": ok_label})
            else:
                specific = next((e for e in (r.get("errors", []) or []) if f"ID {_id}" in e), None)
                out.append({"domain": domain, "id": _id, "status": "FAILED", "detail": specific or err_text})
        log(f"[{domain}] {op}: {len(done_ids)} ok, {len(ids) - len(done_ids)} failed.", "SUCCESS" if done_ids else "ERROR")
        return out

    results = []
    ok = fail = 0
    done = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(apply_site, t): t for t in targets}
        for fut in as_completed(futs):
            rows = fut.result()
            if site_done:
                site_done(futs[fut])
            for row in rows:
                results.append(row)
                if row["status"] == "SUCCESS":
                    ok += 1
                else:
                    fail += 1
                if row_cb:
                    row_cb(row)
                done += 1
                if progress_cb:
                    progress_cb(done, total)

    log(f"Done. {ok} updated, {fail} failed.", "INFO")
    return {"results": results, "ok": ok, "fail": fail, "total": total}
