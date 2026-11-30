import requests
import json
import urllib.request
import urllib.parse
import ssl
import time

BASE_URL = "https://api.cloudflare.com/client/v4"

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def fetch_domains_from_whm(server_ip, whm_token, skip_suspended=True):
    url = f"https://{server_ip}:2087/json-api/listaccts?api.version=1"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"whm root:{whm_token.strip()}")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
            data = json.loads(resp.read().decode())
            accts = data.get("data", {}).get("acct", [])
            domains = []
            for a in accts:
                if skip_suspended and str(a.get("suspended", "0")) == "1":
                    continue
                d = a.get("domain", "").strip().lower()
                if d and d not in domains:
                    domains.append(d)
            return domains
    except Exception as e:
        raise RuntimeError(f"Could not fetch domains from WHM server ({server_ip}): {e}")

def get_cf_headers(email="", key_or_token=""):
    key_or_token = (key_or_token or "").strip()
    email = (email or "").strip()
    if key_or_token.startswith("Bearer ") or (len(key_or_token) == 40 and not key_or_token.startswith("cfk_") and not email):
        token = key_or_token.replace("Bearer ", "").strip()
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    elif key_or_token.startswith("cfut_"):
        return {"Authorization": f"Bearer {key_or_token}", "Content-Type": "application/json"}
    else:
        return {"X-Auth-Key": key_or_token, "X-Auth-Email": email, "Content-Type": "application/json"}

def _candidate_zone_names(domain):
    parts = [p for p in domain.split(".") if p]
    names = []
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand not in names:
            names.append(cand)
    return names or [domain]

def _search_zone_name(name, cf_accounts):
    active_matches = []
    other_matches = []
    for acc in cf_accounts:
        tok = acc.get("token") or acc.get("key", "")
        email = acc.get("email", "")
        headers = get_cf_headers(email, tok)
        try:
            r = requests.get(f"{BASE_URL}/zones?name={name}&status=active", headers=headers, timeout=12)
            res = r.json()
            if res.get("success") and res.get("result"):
                for z in res["result"]:
                    active_matches.append((z["id"], acc, headers, z.get("status", "active")))
                continue

            r2 = requests.get(f"{BASE_URL}/zones?name={name}", headers=headers, timeout=12)
            res2 = r2.json()
            if res2.get("success") and res2.get("result"):
                for z in res2["result"]:
                    if z.get("status") == "active":
                        active_matches.append((z["id"], acc, headers, "active"))
                    else:
                        other_matches.append((z["id"], acc, headers, z.get("status", "unknown")))
        except Exception:
            continue
    return active_matches, other_matches

def find_all_zones_for_domain(domain, cf_accounts):
    domain = domain.strip().lower()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    domain = domain.split("/")[0].strip()

    for name in _candidate_zone_names(domain):
        active_matches, other_matches = _search_zone_name(name, cf_accounts)
        if active_matches or other_matches:
            return active_matches + other_matches
    return []

def purge_cache_by_zone_id(zone_id, headers, log_cb=None, entity_name=""):
    def log(msg, level="INFO"):
        if log_cb: log_cb(msg, level)
        else: print(f"[{level}] {msg}")

    url = f"{BASE_URL}/zones/{zone_id}/purge_cache"
    payload = {"purge_everything": True}

    try:
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        res = r.json()
        if res.get("success"):
            log(f"Cache purged successfully for {entity_name or zone_id}", "SUCCESS")
            return True, "Purged everything successfully"
        else:
            errors = res.get("errors", [{}])
            err_msg = errors[0].get("message", "Purge cache failed") if errors else "Purge cache failed"
            log(f"Cache purge failed for {entity_name or zone_id}: {err_msg}", "ERROR")
            return False, err_msg
    except Exception as e:
        log(f"Network error purging cache for {entity_name or zone_id}: {e}", "ERROR")
        return False, str(e)

def purge_single_domain_cache(domain, cf_accounts, log_cb=None):
    def log(msg, level="INFO"):
        if log_cb: log_cb(msg, level)
        else: print(f"[{level}] {msg}")

    domain = domain.strip().lower()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    domain = domain.split("/")[0].strip()

    log(f"Locating Cloudflare Zone for: {domain}...", "INFO")
    candidates = find_all_zones_for_domain(domain, cf_accounts)

    if not candidates:
        log(f"No matching Cloudflare account found for {domain} across {len(cf_accounts)} account(s).", "ERROR")
        return {
            "domain": domain,
            "zone_id": "-",
            "cf_account": "-",
            "status": "FAILED",
            "message": "Zone not found in configured accounts"
        }

    last_err = "Unauthorized or purge failed"
    for zone_id, acc, headers, z_status in candidates:
        acc_name = acc.get("name") or acc.get("email") or "Cloudflare Account"
        log(f"Zone matched in [{acc_name}] (Zone ID: {zone_id}, Status: {z_status}). Attempting cache purge...", "INFO")

        ok, msg = purge_cache_by_zone_id(zone_id, headers, log_cb=None, entity_name=domain)
        if ok:
            log(f"Cache purged successfully for {domain} in [{acc_name}] (Zone ID: {zone_id})!", "SUCCESS")
            return {
                "domain": domain,
                "zone_id": zone_id,
                "cf_account": acc_name,
                "status": "SUCCESS",
                "message": "Purged everything successfully"
            }
        else:
            last_err = msg
            log(f"Purge failed in [{acc_name}] ({msg}). Checking remaining accounts...", "WARN")

    log(f"Cache purge failed for {domain} across all matching accounts: {last_err}", "ERROR")
    return {
        "domain": domain,
        "zone_id": candidates[0][0] if candidates else "-",
        "cf_account": candidates[0][1].get("name", "-") if candidates else "-",
        "status": "FAILED",
        "message": last_err
    }

def fetch_all_zones_for_account(acc):
    tok = acc.get("token") or acc.get("key", "")
    email = acc.get("email", "")
    headers = get_cf_headers(email, tok)
    zones = []
    page = 1

    while True:
        try:
            r = requests.get(f"{BASE_URL}/zones?per_page=50&page={page}&status=active", headers=headers, timeout=20)
            res = r.json()
            if not res.get("success"):
                break
            result = res.get("result", [])
            if not result:
                break
            for z in result:
                zones.append({
                    "id": z["id"],
                    "name": z["name"],
                    "status": z.get("status", "active")
                })
            info = res.get("result_info", {})
            total_pages = info.get("total_pages", page)
            if page >= total_pages:
                break
            page += 1
        except Exception:
            break

    return zones, headers

def deep_clean_site_and_server(domain, whm_config, log_cb=None):
    def log(msg, level="INFO"):
        if log_cb: log_cb(msg, level)
        else: print(f"[{level}] {msg}")

    host = whm_config.get("host", "").strip()
    try:
        port = int(whm_config.get("port", 2087))
    except Exception:
        port = 2087
    token = whm_config.get("token", "").strip()

    if not host or not token:
        log("  [Server Clean] WHM Server host/token not configured. Skipping server-side clean.", "WARN")
        return False, "WHM not configured"

    domain = domain.strip().lower()
    if "://" in domain:
        domain = domain.split("://", 1)[1]
    domain = domain.split("/")[0].strip()

    log(f"  [Server Clean] Resolving WHM cPanel account for: {domain}...", "INFO")

    wanted = domain[4:] if domain.startswith("www.") else domain
    whm_url = (f"https://{host}:{port}/json-api/listaccts?api.version=1"
               f"&search={urllib.parse.quote(wanted, safe='')}&searchtype=domain")
    req = urllib.request.Request(whm_url, headers={"Authorization": f"whm root:{token}"})
    try:
        with urllib.request.urlopen(req, timeout=12, context=ctx) as resp:
            data = json.loads(resp.read().decode())
            accts = data.get("data", {}).get("acct", [])
            if not accts:
                log(f"  [Server Clean] No WHM cPanel account found for '{domain}'. Skipping server clean.", "WARN")
                return False, "cPanel account not found"
            # WHM's search is a substring match ('ample.com' also finds 'example.com'), so only an
            # account whose own domain is exactly this one may be cleaned
            acct = next((a for a in accts if str(a.get("domain", "")).strip().lower() == wanted), None)
            if not acct:
                near = ", ".join(str(a.get("domain", "")) for a in accts[:5])
                log(f"  [Server Clean] No account has exactly '{wanted}' as its domain (WHM found similar: {near}). "
                    f"Skipping server clean so nothing is cleaned on the wrong account.", "WARN")
                return False, "cPanel account not found (exact domain)"
            if str(acct.get("suspended", "0")) == "1":
                log(f"  [Server Clean] Account for '{domain}' is SUSPENDED on WHM. Skipping.", "WARN")
                return False, "Account suspended"
            user = acct.get("user")
            log(f"  [Server Clean] Found cPanel user: '{user}' on WHM server.", "SUCCESS")
    except Exception as e:
        log(f"  [Server Clean] WHM connection failed: {e}", "ERROR")
        return False, str(e)

    try:
        del_url = f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}&cpanel_jsonapi_apiversion=2&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=fileop&op=unlink&sourcefiles=.lscache"
        req_del = urllib.request.Request(del_url, headers={"Authorization": f"whm root:{token}"})
        urllib.request.urlopen(req_del, timeout=10, context=ctx)
        log("  [cPanel Clean] Cleared server LiteSpeed .lscache folder.", "SUCCESS")
    except Exception:
        pass

    try:
        del_cpanel = f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}&cpanel_jsonapi_apiversion=2&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=fileop&op=unlink&sourcefiles=.cpanel/caches"
        req_cp = urllib.request.Request(del_cpanel, headers={"Authorization": f"whm root:{token}"})
        urllib.request.urlopen(req_cp, timeout=10, context=ctx)
        log("  [cPanel Clean] Cleared cPanel internal dashboard caches.", "SUCCESS")
    except Exception:
        pass

    check_url = f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}&cpanel_jsonapi_apiversion=2&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=listfiles&dir=public_html"
    req_chk = urllib.request.Request(check_url, headers={"Authorization": f"whm root:{token}"})
    has_wp = False
    try:
        with urllib.request.urlopen(req_chk, timeout=10, context=ctx) as r:
            f_data = json.loads(r.read().decode())
            files = [f.get("file") for f in f_data.get("cpanelresult", {}).get("data", [])]
            if "wp-config.php" in files:
                has_wp = True
    except Exception:
        pass

    if not has_wp:
        log(f"  [WP Clean] No WordPress installation in public_html for '{domain}'.", "INFO")
        return True, "cPanel cache cleaned (not WordPress)"

    log(f"  [WP Clean] WordPress detected. Running DB optimization & cache wipe...", "INFO")

    php_script = """<?php
error_reporting(0);
require_once __DIR__ . '/wp-config.php';
require_once ABSPATH . 'wp-admin/includes/upgrade.php';
require_once ABSPATH . 'wp-admin/includes/plugin.php';

global $wpdb;

if (function_exists('litespeed_purge_all')) {
    @litespeed_purge_all();
}
@wp_cache_flush();
if (function_exists('opcache_reset')) {
    @opcache_reset();
}

// ---- any cache plugin on this site: found from what the site itself says, no plugin names listed ----
function suite_wipe_dir($dir) {
    $n = 0;
    if (!is_dir($dir) || is_link($dir)) { return 0; }
    $it = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($dir, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::CHILD_FIRST);
    foreach ($it as $file) {
        if ($file->isLink()) { if (@unlink($file->getPathname())) { $n++; } continue; }
        if ($file->isDir()) { @rmdir($file->getRealPath()); }
        else { if (@unlink($file->getRealPath())) { $n++; } }
    }
    return $n;
}

$cache_report = ['plugins' => [], 'functions' => [], 'folders' => [], 'dropins' => []];
$cache_roots = [];
$active_list = (array) get_option('active_plugins', []);
if (is_multisite()) { $active_list = array_merge($active_list, array_keys((array) get_site_option('active_sitewide_plugins', []))); }
$all_plugins = get_plugins();
foreach ($active_list as $pf) {
    if (!isset($all_plugins[$pf])) { continue; }
    $says = $all_plugins[$pf]['Name'] . ' ' . $all_plugins[$pf]['Description'];
    if (preg_match('~cach|speed|perform|optimi|minif|accelerat~i', $says)) {
        $cache_report['plugins'][] = $all_plugins[$pf]['Name'];
        $cache_roots[] = (dirname($pf) === '.') ? WP_PLUGIN_DIR . '/' . $pf : WP_PLUGIN_DIR . '/' . dirname($pf) . '/';
    }
}
if (function_exists('get_mu_plugins')) {
    foreach (get_mu_plugins() as $mf => $mdata) {
        if (preg_match('~cach|speed|perform|optimi|minif|accelerat~i', $mdata['Name'] . ' ' . $mdata['Description'])) {
            $cache_report['plugins'][] = $mdata['Name'];
            $cache_roots[] = WPMU_PLUGIN_DIR . '/' . $mf;
        }
    }
}
$cache_roots = array_map(function ($p) { return strtr($p, DIRECTORY_SEPARATOR, '/'); }, $cache_roots);
$fn_want = '~(purge|clear|flush|clean)_?(all|domain|cache|site|everything)|cache_?(purge|clear|flush|clean)~i';
$fn_skip = '~delete|remove|uninstall|activate|install|reset|import|export|migrat|wipe|drop|truncate|setting|option|backup|restore|log|test|notice|schedule|cron|hook|ajax|render|print|display|button|link|url|menu~i';
$fn_done = 0;
if ($cache_roots) {
    $defined = get_defined_functions();
    foreach ($defined['user'] as $fn) {
        if ($fn_done >= 25) { break; }
        if (!preg_match($fn_want, $fn) || preg_match($fn_skip, $fn)) { continue; }
        $lvl = ob_get_level();
        try {
            $rf = new ReflectionFunction($fn);
            if ($rf->getNumberOfRequiredParameters() > 0) { continue; }
            $src = strtr((string) $rf->getFileName(), DIRECTORY_SEPARATOR, '/');
            $mine = false;
            foreach ($cache_roots as $cr) { if (strpos($src, $cr) === 0) { $mine = true; break; } }
            if (!$mine) { continue; }
            ob_start();
            @call_user_func($fn);
            while (ob_get_level() > $lvl) { @ob_end_clean(); }
            $cache_report['functions'][] = $fn;
            $fn_done++;
        } catch (Throwable $e) {
            while (ob_get_level() > $lvl) { @ob_end_clean(); }
        }
    }
}
$up_dir = wp_upload_dir();
foreach ([WP_CONTENT_DIR, $up_dir['basedir']] as $croot) {
    foreach ((array) glob($croot . '/*', GLOB_ONLYDIR) as $cd) {
        $cb = basename($cd);
        if (is_link($cd) || !preg_match('~cache~i', $cb) || preg_match('~config|backup~i', $cb)) { continue; }
        if (realpath($cd) === realpath(WP_CONTENT_DIR . '/cache')) { continue; }
        $cache_report['folders'][] = $cb . ' (' . suite_wipe_dir($cd) . ' files)';
    }
}
foreach (['advanced-cache.php', 'object-cache.php'] as $di) {
    $dp = WP_CONTENT_DIR . '/' . $di;
    if (is_file($dp)) {
        $head = (string) @file_get_contents($dp, false, null, 0, 2000);
        $cache_report['dropins'][] = $di . ' = ' . (preg_match('~Plugin Name:[ ]*([^*]+)~i', $head, $dm) ? substr(trim($dm[1]), 0, 60) : 'no name in header');
    }
}

$folders_to_wipe = [
    WP_CONTENT_DIR . '/litespeed/css',
    WP_CONTENT_DIR . '/litespeed/js',
    WP_CONTENT_DIR . '/litespeed/ucss',
    WP_CONTENT_DIR . '/litespeed/avatar',
    WP_CONTENT_DIR . '/cache'
];
foreach ($folders_to_wipe as $fdir) {
    if (is_dir($fdir)) {
        $it = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($fdir, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::CHILD_FIRST);
        foreach ($it as $file) {
            if ($file->isDir()) { @rmdir($file->getRealPath()); }
            else { @unlink($file->getRealPath()); }
        }
    }
}

$del_trans = $wpdb->query("DELETE FROM {$wpdb->options} WHERE option_name LIKE '_transient_%' OR option_name LIKE '_site_transient_%'");
$del_rev = $wpdb->query("DELETE FROM {$wpdb->posts} WHERE post_type = 'revision'");
$del_drafts = $wpdb->query("DELETE FROM {$wpdb->posts} WHERE post_status = 'auto-draft'");
$del_trash = $wpdb->query("DELETE FROM {$wpdb->posts} WHERE post_status = 'trash'");

$all_tables = $wpdb->get_col('SHOW TABLES');
$installed = array_keys(get_plugins());

$sigs = [
    'cmplz_' => ['plugin' => 'complianz', 'folder' => 'complianz'],
    'duplicator_' => ['plugin' => 'duplicator', 'folder' => 'duplicator'],
    'mainwp_' => ['plugin' => 'mainwp', 'folder' => 'mainwp'],
    'revslider_' => ['plugin' => 'revslider', 'folder' => 'revslider'],
    'nextgen_' => ['plugin' => 'nextgen', 'folder' => 'ngg'],
    'rank_math_' => ['plugin' => 'rank-math', 'folder' => 'rank-math'],
    'redirection_' => ['plugin' => 'redirection', 'folder' => 'redirection'],
    'iwp_' => ['plugin' => 'infinitewp', 'folder' => 'iwp']
];

function check_plugin_exists($slug, $list) {
    foreach ($list as $p) {
        if (stripos($p, $slug) !== false) return true;
    }
    return false;
}

$dropped_tables = [];
$prefix = $wpdb->prefix;
foreach ($all_tables as $tbl) {
    if (in_array($tbl, ['_pantheon_heartbeat', '_pt_heartbeat'])) {
        $wpdb->query("DROP TABLE IF EXISTS `" . $tbl . "`");
        $dropped_tables[] = $tbl;
        continue;
    }
    $clean_tbl = str_replace($prefix, '', $tbl);
    foreach ($sigs as $sig => $info) {
        if (strpos($clean_tbl, $sig) === 0 && !check_plugin_exists($info['plugin'], $installed)) {
            $wpdb->query("DROP TABLE IF EXISTS `" . $tbl . "`");
            $dropped_tables[] = $tbl;
            break;
        }
    }
}

$up = wp_upload_dir();
$removed_folders = [];
foreach ($sigs as $sig => $info) {
    $target_f = $up['basedir'] . '/' . $info['folder'];
    if (is_dir($target_f) && !check_plugin_exists($info['plugin'], $installed)) {
        $it = new RecursiveIteratorIterator(new RecursiveDirectoryIterator($target_f, FilesystemIterator::SKIP_DOTS), RecursiveIteratorIterator::CHILD_FIRST);
        foreach ($it as $file) {
            if ($file->isDir()) { @rmdir($file->getRealPath()); }
            else { @unlink($file->getRealPath()); }
        }
        @rmdir($target_f);
        $removed_folders[] = $info['folder'];
    }
}

$remaining = $wpdb->get_col('SHOW TABLES');
foreach ($remaining as $rt) {
    $wpdb->query("OPTIMIZE TABLE `" . $rt . "`");
}

header('Content-Type: application/json');
echo json_encode([
    'success' => true,
    'transients_deleted' => (int)$del_trans,
    'revisions_deleted' => (int)$del_rev,
    'drafts_deleted' => (int)$del_drafts,
    'trash_deleted' => (int)$del_trash,
    'dropped_tables' => $dropped_tables,
    'removed_folders' => $removed_folders,
    'tables_optimized' => count($remaining),
    'cache' => $cache_report
]);
"""

    runner_file = "wp_suite_cleaner.php"
    upload_url = f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}&cpanel_jsonapi_apiversion=3&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=save_file_content"
    post_data = urllib.parse.urlencode({
        "dir": "public_html",
        "file": runner_file,
        "content": php_script
    }).encode()

    req_up = urllib.request.Request(upload_url, data=post_data, headers={"Authorization": f"whm root:{token}"})
    try:
        with urllib.request.urlopen(req_up, timeout=15, context=ctx) as r:
            up_res = json.loads(r.read().decode())
            if not up_res.get("result", {}).get("status"):
                log("  [WP Clean] Could not write cleaner script to server.", "ERROR")
                return False, "File write failed"
    except Exception as e:
        log(f"  [WP Clean] Upload error: {e}", "ERROR")
        return False, str(e)

    clean_stats = {}
    triggered = False
    why_not = "the site did not answer the cleaner"       # what the last attempt ran into

    for target_url, req_headers in [
        (f"http://{host}/{runner_file}", {"Host": domain}),
        (f"https://{domain}/{runner_file}", {}),
        (f"http://{domain}/{runner_file}", {}),
        (f"https://{host}/{runner_file}", {"Host": domain}),
    ]:
        try:
            r_run = requests.get(target_url, headers=req_headers, verify=False, timeout=20, allow_redirects=True)
            body = (r_run.text or "").strip()
            if r_run.status_code == 200 and body.startswith("{"):
                clean_stats = r_run.json()
                triggered = True
                break
            why_not = (f"HTTP {r_run.status_code} from the site" if r_run.status_code != 200
                       else "the site answered with a page instead of the cleaner's reply (cache/firewall/redirect?)")
        except Exception as e:
            why_not = f"{type(e).__name__} while calling the site"
            continue

    try:
        del_runner_url = f"https://{host}:{port}/json-api/cpanel?cpanel_jsonapi_user={user}&cpanel_jsonapi_apiversion=2&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=fileop&op=unlink&sourcefiles=public_html/{runner_file}"
        req_del = urllib.request.Request(del_runner_url, headers={"Authorization": f"whm root:{token}"})
        urllib.request.urlopen(req_del, timeout=10, context=ctx)
    except Exception:
        pass

    if triggered and clean_stats.get("success"):
        log("  [WP Clean] Purged WP & LiteSpeed Cache, Reset OPcache.", "SUCCESS")
        found = clean_stats.get("cache") or {}
        if found.get("plugins") or found.get("dropins") or found.get("folders") or found.get("functions"):
            log(f"  [Cache Detect] Cache/speed plugins on this site: {', '.join(found.get('plugins') or []) or 'none by header'}", "INFO")
            if found.get("dropins"):
                log(f"  [Cache Detect] Drop-ins: {'; '.join(found['dropins'])}", "INFO")
            if found.get("functions"):
                log(f"  [Cache Detect] Ran their purge function(s): {', '.join(found['functions'])}", "SUCCESS")
            if found.get("folders"):
                log(f"  [Cache Detect] Emptied cache folder(s): {', '.join(found['folders'])}", "SUCCESS")
        else:
            log("  [Cache Detect] No other cache plugin, drop-in or cache folder found on this site.", "INFO")
        log(f"  [WP Clean] Database: Deleted {clean_stats.get('transients_deleted', 0)} transients, {clean_stats.get('revisions_deleted', 0)} revisions.", "SUCCESS")
        if clean_stats.get("dropped_tables"):
            log(f"  [WP Clean] Dropped {len(clean_stats['dropped_tables'])} orphaned tables: {', '.join(clean_stats['dropped_tables'])}", "SUCCESS")
        if clean_stats.get("removed_folders"):
            log(f"  [WP Clean] Removed orphaned upload folders: {', '.join(clean_stats['removed_folders'])}", "SUCCESS")
        log(f"  [WP Clean] Optimized all {clean_stats.get('tables_optimized', 0)} active database tables.", "SUCCESS")
        return True, "Deep clean completed successfully"
    else:
        if triggered:
            why_not = "the cleaner ran but reported a failure"
        log(f"  [WP Clean] The WordPress cleaner did NOT run: {why_not}. Cloudflare and the cPanel caches were handled; "
            f"the WordPress cache, database and cleanup were not.", "WARN")
        return False, f"WP deep clean did not run: {why_not}"
