"""cPanel-down fallback: whm_offline_agent answers from cPanel's files; whm_fallback sends WHM calls over SSH
when the WHM API does not answer (expired licence), and leaves every other request alone."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

import uc_runner
import whm_fallback

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # the project root
AGENT = os.path.join(HERE, "whm_offline_agent.py")

FILES = {
    "etc/userdatadomains":
        "alpha.test: alpha==root==main==alpha.test==/home/alpha/public_html==1.2.3.4:80==1.2.3.4:443====0==ea-php85\n"
        "shop.test: alpha==root==addon==alpha.test==/home/alpha/shop.test==1.2.3.4:80==1.2.3.4:443====0==ea-php82\n"
        "blog.alpha.test: alpha==root==sub==alpha.test==/home/alpha/blog==1.2.3.4:80==1.2.3.4:443====0==\n"
        "beta.test: beta==root==main==beta.test==/home/beta/public_html==1.2.3.4:80==1.2.3.4:443====0==ea-php85\n",
    "etc/trueuserdomains": "alpha.test: alpha\nbeta.test: beta\n",
    "etc/passwd": "root:x:0:0:root:/root:/bin/bash\nalpha:x:1001:1001::/home/alpha:/bin/bash\n"
                  "beta:x:1002:1002::/home/beta:/bin/bash\n",
    "var/cpanel/users/alpha": "IP=1.2.3.4\nOWNER=root\nPLAN=default\nCONTACTEMAIL=a@example.test\nSTARTDATE=1700000000\n",
    "var/cpanel/users/beta": "IP=1.2.3.4\nOWNER=root\nPLAN=gold\n",
    "var/cpanel/suspended/beta": "unpaid\n",
    "var/cpanel/userdata/alpha/alpha.test":
        "---\ndocumentroot: /home/alpha/public_html\nhomedir: /home/alpha\nip: 1.2.3.4\nphpversion: ea-php85\n"
        "serveralias: www.alpha.test mail.alpha.test\nservername: alpha.test\nssl_redirect: '1'\nuser: alpha\n"
        "scriptalias:\n  -\n    path: /x\n",
    "var/cpanel/userdata/alpha/shop.alpha.test":
        "documentroot: /home/alpha/shop.test\nservername: shop.alpha.test\nserveralias: shop.test www.shop.test\n"
        "user: alpha\n",
    "home/alpha/public_html/wp-config.php": "<?php\n",
    "home/alpha/public_html/.lscache/x": "cache",
}


def make_tree(root):
    for rel, text in FILES.items():
        path = os.path.join(root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)


def agent(root, req, env_extra=None):
    env = dict(os.environ, WHM_OFFLINE_ROOT=root.replace("\\", "/"), **(env_extra or {}))
    proc = subprocess.run([sys.executable, AGENT], input=json.dumps(req), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env, universal_newlines=True, timeout=60)
    return json.loads(proc.stdout)


class OfflineAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name.replace("\\", "/")
        make_tree(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_listaccts_lists_accounts_with_suspension_from_files(self):
        res = agent(self.root, {"kind": "whm", "func": "listaccts", "params": []})
        accts = {a["user"]: a for a in res["data"]["acct"]}
        self.assertEqual(res["metadata"]["result"], 1)
        self.assertEqual(set(accts), {"alpha", "beta"})
        self.assertEqual(accts["alpha"]["domain"], "alpha.test")
        self.assertEqual(accts["alpha"]["suspended"], 0)
        self.assertEqual(accts["beta"]["suspended"], 1)
        self.assertEqual(accts["beta"]["suspendreason"], "unpaid")
        self.assertEqual(accts["alpha"]["plan"], "default")

    def test_listaccts_search_by_user(self):
        res = agent(self.root, {"kind": "whm", "func": "listaccts",
                                "params": [["searchtype", "user"], ["search", "^beta$"]]})
        self.assertEqual([a["user"] for a in res["data"]["acct"]], ["beta"])

    def test_get_domain_info_has_every_domain_type_and_docroot(self):
        res = agent(self.root, {"kind": "whm", "func": "get_domain_info", "params": []})
        doms = {d["domain"]: d for d in res["data"]["domains"]}
        self.assertEqual(doms["shop.test"]["domain_type"], "addon")
        self.assertEqual(doms["blog.alpha.test"]["docroot"], "/home/alpha/blog")
        self.assertEqual(doms["alpha.test"]["user"], "alpha")
        self.assertEqual(doms["alpha.test"]["ipv4"], "1.2.3.4")

    def test_domainuserdata_finds_addon_by_alias_and_owner(self):
        res = agent(self.root, {"kind": "whm", "func": "domainuserdata", "params": [["domain", "shop.test"]]})
        self.assertEqual(res["data"]["userdata"]["documentroot"], "/home/alpha/shop.test")
        owner = agent(self.root, {"kind": "whm", "func": "getdomainowner", "params": [["domain", "beta.test"]]})
        self.assertEqual(owner["data"]["user"], "beta")
        missing = agent(self.root, {"kind": "whm", "func": "getdomainowner", "params": [["domain", "nope.test"]]})
        self.assertEqual(missing["metadata"]["result"], 0)

    def test_domains_data_list_has_ssl_redirect_and_types(self):
        res = agent(self.root, {"kind": "uapi", "module": "DomainInfo", "func": "domains_data", "user": "alpha",
                                "params": [["format", "list"]]})
        data = {d["domain"]: d for d in res["result"]["data"]}
        self.assertEqual(data["alpha.test"]["ssl_redirect"], "1")
        self.assertEqual(data["alpha.test"]["type"], "main_domain")
        self.assertEqual(data["shop.test"]["type"], "addon_domain")

    def test_fileman_save_list_and_unlink_stay_inside_home(self):
        saved = agent(self.root, {"kind": "uapi", "module": "Fileman", "func": "save_file_content", "user": "alpha",
                                  "params": [["dir", "public_html"], ["file", "r.php"], ["content", "<?php echo 1;"]]})
        self.assertEqual(saved["result"]["status"], 1)
        with open(os.path.join(self.root, "home/alpha/public_html/r.php"), encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "<?php echo 1;")
        files = agent(self.root, {"kind": "api2", "module": "Fileman", "func": "listfiles", "user": "alpha",
                                  "params": [["dir", "public_html"]]})
        self.assertIn("wp-config.php", [f["file"] for f in files["cpanelresult"]["data"]])
        gone = agent(self.root, {"kind": "api2", "module": "Fileman", "func": "fileop", "user": "alpha",
                                 "params": [["op", "unlink"],
                                            ["sourcefiles", "public_html/r.php,public_html/.lscache"]]})
        self.assertEqual(gone["cpanelresult"]["event"]["result"], 1)
        self.assertFalse(os.path.exists(os.path.join(self.root, "home/alpha/public_html/r.php")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "home/alpha/public_html/.lscache")))

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_saving_an_existing_file_keeps_its_permissions(self):
        target = os.path.join(self.root, "home/alpha/public_html/wp-config.php")
        os.chmod(target, 0o600)
        agent(self.root, {"kind": "uapi", "module": "Fileman", "func": "save_file_content", "user": "alpha",
                          "params": [["dir", "public_html"], ["file", "wp-config.php"], ["content", "<?php //"]]})
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o600)

    def test_fileman_refuses_paths_outside_home(self):
        for dir_ in ("../beta/public_html", "/home/beta/public_html", "/etc"):
            res = agent(self.root, {"kind": "uapi", "module": "Fileman", "func": "save_file_content",
                                    "user": "alpha", "params": [["dir", dir_], ["file", "x.php"], ["content", "x"]]})
            self.assertEqual(res["result"]["status"], 0, dir_)
        bad = agent(self.root, {"kind": "api2", "module": "Fileman", "func": "fileop", "user": "alpha",
                                "params": [["op", "unlink"], ["sourcefiles", "public_html/../../beta"]]})
        self.assertEqual(bad["cpanelresult"]["event"]["result"], 0)
        self.assertTrue(os.path.isdir(os.path.join(self.root, "home/alpha")))
        nouser = agent(self.root, {"kind": "uapi", "module": "Fileman", "func": "save_file_content", "user": "root",
                                   "params": [["dir", "/root"], ["file", "x"], ["content", "x"]]})
        self.assertEqual(nouser["result"]["status"], 0)

    def test_action_that_needs_cpanel_gives_clear_error(self):
        res = agent(self.root, {"kind": "whm", "func": "suspendacct", "params": [["user", "alpha"]]},
                    env_extra={"PATH": self.root})
        self.assertEqual(res["metadata"]["result"], 0)
        self.assertIn("needs cPanel", res["metadata"]["reason"])


class _FakeResp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FallbackTests(unittest.TestCase):
    SERVER = {"id": "whm_9", "host": "9.9.9.9", "ssh_enabled": True, "ssh_priv_key": "k"}

    def setUp(self):
        whm_fallback._down.clear()
        whm_fallback._cache.clear()
        self.http = []
        self.ssh = []

        def fake_http(url, data=None, timeout=None, *a, **k):
            self.http.append(url.full_url if isinstance(url, urllib.request.Request) else url)
            return self.http_answer(url)

        def fake_ssh(server, call):
            self.ssh.append((call.kind, call.module, call.func, call.user, call.params))
            return {"metadata": {"result": 1, "offline": 1}, "data": {"acct": [{"user": "alpha"}]}}

        self.http_answer = lambda url: _FakeResp(b'{"metadata":{"result":1},"data":{"acct":[]}}')
        patches = [patch.object(whm_fallback, "_original_urlopen", fake_http),
                   patch.object(whm_fallback, "_lookup", lambda h: self.SERVER if h == "9.9.9.9" else None),
                   patch.object(whm_fallback, "run_over_ssh", fake_ssh)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(whm_fallback._down.clear)
        self.addCleanup(whm_fallback._cache.clear)

    def whm(self, func, host="9.9.9.9", query=""):
        req = urllib.request.Request(f"https://{host}:2087/json-api/{func}?api.version=1{query}",
                                     headers={"Authorization": "whm root:TOKEN"})
        with whm_fallback.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())

    def test_working_whm_is_used_and_ssh_is_not(self):
        self.assertEqual(self.whm("listaccts")["data"]["acct"], [])
        self.assertEqual(self.ssh, [])

    def test_licence_page_switches_to_ssh_and_stays_there(self):
        self.http_answer = lambda url: _FakeResp(b"<html>cPanel License Error: invalid license file</html>")
        self.assertEqual(self.whm("listaccts")["data"]["acct"][0]["user"], "alpha")
        self.assertEqual(self.whm("get_domain_info")["metadata"]["offline"], 1)
        self.assertEqual(len(self.http), 1)          # second call went straight to SSH
        self.assertIn("9.9.9.9", whm_fallback.status())

    def test_connection_refused_and_401_switch_to_ssh(self):
        def refused(url):
            raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        self.http_answer = refused
        self.whm("listaccts")
        whm_fallback._down.clear()

        def denied(url):
            raise urllib.error.HTTPError("u", 401, "denied", {}, io.BytesIO(b"Access denied"))
        self.http_answer = denied
        self.whm("get_domain_info")
        self.assertEqual(len(self.ssh), 2)

    def test_json_licence_error_switches_to_ssh(self):
        self.http_answer = lambda url: _FakeResp(b'{"metadata":{"result":0,"reason":"Cannot Read License File"}}')
        self.assertEqual(self.whm("listaccts")["metadata"]["offline"], 1)

    def test_ordinary_api_error_is_returned_untouched(self):
        self.http_answer = lambda url: _FakeResp(b'{"metadata":{"result":0,"reason":"User does not exist"}}')
        self.assertEqual(self.whm("suspendacct", query="&user=x")["metadata"]["reason"], "User does not exist")
        self.assertEqual(self.ssh, [])

    def test_change_is_not_repeated_after_a_timeout(self):
        def slow(url):
            raise urllib.error.URLError(TimeoutError("timed out"))
        self.http_answer = slow
        with self.assertRaises(urllib.error.URLError):
            self.whm("removeacct", query="&user=x")
        self.assertEqual(self.ssh, [])

    def test_other_hosts_version_check_and_non_whm_urls_pass_through(self):
        self.http_answer = lambda url: _FakeResp(b"not json")
        self.assertEqual(whm_fallback.urlopen("https://api.cloudflare.com/client/v4/zones", timeout=5).read(),
                         b"not json")
        for url in ("https://8.8.8.8:2087/json-api/listaccts", "https://9.9.9.9:2087/json-api/version"):
            whm_fallback.urlopen(urllib.request.Request(url, headers={"Authorization": "whm root:T"})).read()
        self.assertEqual(self.ssh, [])

    def test_cpanel_uapi_call_is_parsed_with_user_module_and_post_body(self):
        call = whm_fallback.parse_call(urllib.request.Request(
            "https://9.9.9.9:2087/json-api/cpanel?cpanel_jsonapi_user=alpha&cpanel_jsonapi_apiversion=3"
            "&cpanel_jsonapi_module=Fileman&cpanel_jsonapi_func=save_file_content",
            data=b"dir=public_html&file=r.php&content=%3C%3Fphp", headers={"Authorization": "whm root:T"}))
        self.assertEqual((call.kind, call.module, call.func, call.user),
                         ("uapi", "Fileman", "save_file_content", "alpha"))
        self.assertIn(("content", "<?php"), call.params)
        api2 = whm_fallback.parse_call("https://9.9.9.9:2087/json-api/cpanel?cpanel_jsonapi_user=a"
                                       "&cpanel_jsonapi_apiversion=2&cpanel_jsonapi_module=Fileman"
                                       "&cpanel_jsonapi_func=listfiles&dir=public_html")
        self.assertEqual(api2.kind, "api2")

    def test_write_goes_to_ssh_only_when_whm_surely_did_not_get_it(self):
        def reset(url):
            raise urllib.error.URLError(ConnectionResetError(104, "reset by peer"))
        self.http_answer = reset
        with self.assertRaises(urllib.error.URLError):
            self.whm("suspendacct", query="&user=x")
        self.assertEqual(self.ssh, [])

        def refused(url):
            raise urllib.error.URLError(ConnectionRefusedError(111, "refused"))
        self.http_answer = refused
        self.whm("suspendacct", query="&user=x")
        self.assertEqual(len(self.ssh), 1)

    def test_write_with_licence_words_in_json_is_never_sent_again(self):
        self.http_answer = lambda url: _FakeResp(b'{"metadata":{"result":0,"reason":"Invalid license file"}}')
        self.assertEqual(self.whm("suspendacct", query="&user=x")["metadata"]["result"], 0)
        self.assertEqual(self.ssh, [])

    def test_word_licence_in_a_normal_error_is_not_a_licence_failure(self):
        self.http_answer = lambda url: _FakeResp(
            b'{"metadata":{"result":0,"reason":"No user owns mylicense.com"}}')
        self.assertEqual(self.whm("getdomainowner", query="&domain=mylicense.com")["metadata"]["result"], 0)
        self.assertEqual(self.ssh, [])
        self.assertEqual(whm_fallback.status(), {})

    def test_401_on_a_write_stays_a_token_error_and_server_stays_on_whm(self):
        def denied(url):
            raise urllib.error.HTTPError("u", 401, "denied", {}, io.BytesIO(b'{"cpanelresult":{"error":"Access denied"}}'))
        self.http_answer = denied
        with self.assertRaises(urllib.error.HTTPError):
            self.whm("installssl")
        self.assertEqual(self.ssh, [])
        self.assertEqual(whm_fallback.status(), {})

    def test_after_the_down_time_one_call_probes_whm_and_success_clears_it(self):
        whm_fallback.mark_down("9.9.9.9", "test")
        whm_fallback._down["9.9.9.9"]["until"] = 0
        self.assertFalse(whm_fallback.use_ssh("9.9.9.9"))     # this caller probes
        self.assertTrue(whm_fallback.use_ssh("9.9.9.9"))      # others wait on SSH
        whm_fallback._down["9.9.9.9"]["probe"] = 0
        self.whm("listaccts")                                 # WHM answers again
        self.assertEqual(whm_fallback.status(), {})

    def test_read_answers_are_cached_briefly(self):
        whm_fallback.mark_down("9.9.9.9", "test")
        self.whm("listaccts")
        self.whm("listaccts")
        self.assertEqual(len(self.ssh), 1)


class RunnerOfflineTests(unittest.TestCase):
    def test_whm_php_falls_back_to_files_when_whmapi1_refuses(self):
        rows = [("alpha.test", "alpha", "/home/alpha/public_html", "ea-php85")]
        with patch.object(uc_runner, "sh", return_value=(1, "Cannot Read License File")), \
                patch.object(uc_runner, "_userdatadomains", return_value=rows), \
                patch.object(uc_runner, "_userdata_file", return_value={"documentroot": "/home/alpha/public_html",
                                                                        "ip": "1.2.3.4"}):
            self.assertEqual(uc_runner.whm_php("php_get_vhost_versions")["versions"][0]["version"], "ea-php85")
            self.assertEqual(uc_runner.whm_php("domainuserdata", domain="alpha.test")["userdata"]["ip"], "1.2.3.4")
            with self.assertRaises(RuntimeError):
                uc_runner.whm_php("php_set_vhost_versions", version="ea-php85")


if __name__ == "__main__":
    unittest.main()
