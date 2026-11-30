"""License Manager tests: API parsing, money safety rules, balance/invoices, sync, routes and the PDF.

No network: the provider client is replaced by a fake. Run: venv/Scripts/python.exe -m unittest test_license_manager
"""
import functools
import tempfile
import types
import re
import unittest
from datetime import datetime, date, timedelta
from pathlib import Path
from unittest.mock import patch

import requests
from flask import Flask, jsonify

import rc_api
import rc_commands
import rc_licences as lm
import rc_pdf
import rc_routes
import rc_store as st

FAKE_SECRETS = types.SimpleNamespace(encrypt=lambda v: "enc1:" + v, decrypt=lambda v: v[5:] if v.startswith("enc1:") else v)


REAL_CLIENT = rc_api.Client


class FakeClient:
    """Stands in for rc_api.Client. Records calls; behaviour set per test."""
    calls = []
    fail = None
    listing = {"total": 0, "rows": []}
    found_bundles = []

    def __init__(self, token, session=None):
        if not token:
            raise rc_api.ApiError("No reseller token is saved. Add it in Settings.")

    def _do(self, name, *a):
        FakeClient.calls.append((name,) + a)
        if FakeClient.fail:
            raise FakeClient.fail
        return "OK from provider"

    def renew(self, product, ip, months=1): return self._do("renew", product, ip, *([months] if months != 1 else []))
    def renew_bundle(self, bundle, ip, months=1): return self._do("renew_bundle", bundle, ip, *([months] if months != 1 else []))
    def register(self, product, ip, months=1): return self._do("register", product, ip, *([months] if months != 1 else []))
    def register_bundle(self, bundle, ip, months=1): return self._do("register_bundle", bundle, ip, *([months] if months != 1 else []))
    def status(self): return "Active"
    def change_ip(self, product, ip, new): return self._do("change_ip", product, ip, new)
    def change_core(self, ip, core): return self._do("change_core", ip, core)
    def licence_list(self): return FakeClient.listing

    def bundles(self):
        if FakeClient.found_bundles is None:
            raise rc_api.ApiError("bundle list unavailable")
        return FakeClient.found_bundles

    def balance(self):
        if FakeClient.balance_value is None:
            raise rc_api.ApiError("balance unavailable")
        return FakeClient.balance_value

    def level(self): return "Bronze"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [patch.object(st, "DB_PATH", Path(self.tmp.name) / "lm.sqlite"),
                        patch.object(st, "secret_store", FAKE_SECRETS),
                        patch.object(rc_api, "Client", FakeClient)]
        for p in self.patches:
            p.start()
        FakeClient.calls, FakeClient.fail = [], None
        FakeClient.listing, FakeClient.found_bundles, FakeClient.balance_value = {"total": 0, "rows": []}, None, None
        self.today = st.today()

    def set_balance(self, value):
        with st.db() as c:
            st.sync_balance(c, value)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def configure(self, **settings):
        with st.db() as c:
            st.set_token(c, "tok123456789")
            st.meta_set(c, "settings", dict(st.SETTINGS_DEFAULTS, **settings))

    def licence(self, days=10, product="litespeed", ip="203.0.113.5", **kw):
        lid = lm.save_licence("admin", dict(product=product, ip=ip, expires_on=(self.today + timedelta(days=days)).isoformat(), **kw))
        with st.db() as c:
            return lm.get_licence(c, lid)

    def events(self, lid=None):
        with st.db() as c:
            q = "SELECT kind FROM lm_events" + (" WHERE licence_id=%d" % lid if lid else "") + " ORDER BY id"
            return [r[0] for r in c.execute(q)]


class ApiParsing(unittest.TestCase):
    def test_list_lines_are_read_into_rows(self):
        html = ("<font size=2>Total number of license is 2 </font><br><br><font size=2 color=red>1. Product : litespeed IP : 203.0.113.10 "
                "Expire : 2026/12/14</font><br><font size=2>2. Product : cpanel IP : 203.0.113.9 Expire : 2027/1/5 Bundle : RWS-KYLN-95437</font><br>")
        out = rc_api.parse_list(html)
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["rows"][0], {"product": "litespeed", "ip": "203.0.113.10", "raw_expire": "2026/12/14", "expires_on": "2026-12-14", "bundle": ""})
        self.assertEqual(out["rows"][1]["expires_on"], "2027-01-05")
        self.assertEqual(out["rows"][1]["bundle"], "RWS-KYLN-95437")

    def test_real_list_format_ip_without_label(self):
        # Exact shape of the provider's answer on 2026-11-14 (documentation IP instead of the real one).
        html = ("<font size=2 >Total number of license is 1 </font><br><br><font size=2 color=red>1. 203.0.113.5 "
                "Product : litespeed Expire : 2026/12/14</font><br>")
        out = rc_api.parse_list(html)
        self.assertEqual(out, {"total": 1, "rows": [{"product": "litespeed", "ip": "203.0.113.5", "raw_expire": "2026/12/14",
                                                     "expires_on": "2026-12-14", "bundle": ""}]})

    def test_list_rows_without_ip_are_skipped(self):
        out = rc_api.parse_list("Total number of license is 1<br>1. Product :  Expire : valid temporary license")
        self.assertEqual(out, {"total": 1, "rows": []})

    def test_answer_refusal_and_success(self):
        ok = types.SimpleNamespace(json=lambda: {"ok": "True", "message": "Renewed"}, status_code=200)
        bad = types.SimpleNamespace(json=lambda: {"ok": "False", "message": "invalid token."}, status_code=200)
        self.assertEqual(rc_api._answer(ok), "Renewed")
        with self.assertRaisesRegex(rc_api.ApiError, "invalid token"):
            rc_api._answer(bad)

    def test_money_call_without_answer_is_unknown_not_retried(self):
        def boom(*a, **k):
            raise requests.Timeout()
        sess = types.SimpleNamespace(get=boom)
        with self.assertRaises(rc_api.UnknownResult):
            rc_api.Client("t", sess).renew("litespeed", "203.0.113.5")

    def test_balance_and_level_read_plain_text_answers(self):
        def get(url, params=None, timeout=None):
            body = "$2.5" if url.endswith("CheckBalance") else "Bronze"
            def bad():
                raise ValueError("not json")
            return types.SimpleNamespace(status_code=200, text=body, json=bad)
        cl = rc_api.Client("t", types.SimpleNamespace(get=get))
        self.assertEqual(cl.balance(), 2.5)
        self.assertEqual(cl.level(), "Bronze")

    def test_invalid_ip_never_reaches_provider(self):
        with self.assertRaises(ValueError):
            rc_api.valid_ip("999.1.1.1")

    def test_bundles_are_parsed_and_unknown_products_dropped(self):
        out = rc_api.parse_bundles([{"name": "ABC-DEFG-12345", "products": "cpaneldedicated,litespeed,nope", "price": "$6.80"}, {"name": "bad"}])
        self.assertEqual(out, [{"name": "ABC-DEFG-12345", "products": ["cpaneldedicated", "litespeed"], "monthly": 6.8}])

    def test_commands_only_where_documented(self):
        self.assertEqual(rc_api.commands("litespeed")["check"], "RcLicenseLSWS")
        self.assertNotIn("cores", rc_api.commands("litespeed"))      # "-update-core" is not in the provider docs
        self.assertEqual(rc_api.commands("whmcs"), {})

    def test_catalog_prices_match_the_panel(self):
        self.assertEqual(rc_api.CATALOG["cpaneldedicated"][1], 4.0)
        self.assertEqual(rc_api.CATALOG["imunify360"][1], 1.5)
        self.assertEqual(len(rc_api.CATALOG), 28)


class Store(Base):
    def test_add_month_clamps_to_month_end(self):
        self.assertEqual(st.add_month(date(2026, 1, 31)), date(2026, 2, 28))
        self.assertEqual(st.add_month(date(2026, 12, 14)), date(2027, 1, 14))

    def test_token_is_stored_encrypted(self):
        self.configure()
        with st.db() as c:
            raw = c.execute("SELECT value FROM lm_meta WHERE key='token'").fetchone()[0]
            self.assertIn("enc1:", raw)
            self.assertEqual(st.token(c), "tok123456789")

    def test_provider_balance_sync_logs_every_change(self):
        self.set_balance(2.5)
        self.set_balance(9.0)       # added in the panel
        self.set_balance(9.0)       # unchanged: no new row
        self.set_balance(5.0)       # spent in the panel
        lic = self.licence()
        with st.db() as c:
            kinds = [(r["kind"], r["amount"], r["balance_after"]) for r in c.execute("SELECT * FROM lm_ledger ORDER BY id")]
            self.assertEqual(kinds, [("set", 2.5, 2.5), ("topup", 6.5, 9.0), ("panel", -4.0, 5.0)])
            st.add_invoice(c, "admin", "renewal", "Renewal", 4.0, lic, ("2026-12-14", "2027-01-14"))
            self.assertEqual(st.balance(c)["value"], 1.0)
            inv = c.execute("SELECT * FROM lm_invoices").fetchone()
            self.assertEqual((inv["balance_before"], inv["balance_after"]), (5.0, 1.0))
            self.assertTrue(inv["number"].startswith("LM-"))
            self.assertEqual(st.month_spend(c), 4.0)

    def test_old_test_mode_and_price_settings_are_ignored(self):
        with st.db() as c:
            st.meta_set(c, "settings", {"test_mode": True, "prices": {"litespeed": 99}, "renew_days": 5})
            s = st.settings(c)
        self.assertNotIn("test_mode", s)
        self.assertNotIn("prices", s)
        self.assertEqual(s["renew_days"], 5)


class MoneyRules(Base):
    def test_renew_is_real_even_if_old_test_mode_was_saved(self):
        self.configure(test_mode=True)
        lic = self.licence()
        lm.renew(lic["id"], "admin")
        self.assertEqual(FakeClient.calls, [("renew", "litespeed", "203.0.113.5")])

    def test_real_renew_charges_once_and_moves_expiry(self):
        self.configure()
        self.set_balance(10)
        lic = self.licence(days=2)
        res = lm.renew(lic["id"], "admin")
        self.assertEqual(FakeClient.calls, [("renew", "litespeed", "203.0.113.5")])
        self.assertEqual(res["price"], 4.0)
        with st.db() as c:
            row = lm.get_licence(c, lic["id"])
            self.assertEqual(row["expires_on"], st.add_month(self.today + timedelta(days=2)).isoformat())
            self.assertEqual(row["expiry_confirmed"], 0)
            self.assertEqual(st.balance(c)["value"], 6.0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM lm_invoices").fetchone()[0], 1)

    def test_no_answer_marks_pending_and_blocks_next_try(self):
        self.configure(test_mode=False)
        lic = self.licence()
        FakeClient.fail = rc_api.UnknownResult("No answer")
        with self.assertRaises(rc_api.UnknownResult):
            lm.renew(lic["id"], "admin")
        FakeClient.fail = None
        with self.assertRaisesRegex(lm.Refused, "no answer"):
            lm.renew(lic["id"], "admin")
        with st.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM lm_invoices").fetchone()[0], 0)
        lm.clear_pending(lic["id"], "admin")
        lm.renew(lic["id"], "admin")
        self.assertEqual(len(FakeClient.calls), 2)

    def test_provider_refusal_records_no_invoice(self):
        self.configure(test_mode=False)
        lic = self.licence()
        FakeClient.fail = rc_api.ApiError("Not enough credit")
        with self.assertRaisesRegex(rc_api.ApiError, "credit"):
            lm.renew(lic["id"], "admin")
        with st.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM lm_invoices").fetchone()[0], 0)
        self.assertIn("renew failed", self.events(lic["id"]))

    def test_bundle_licence_uses_bundle_renewal_and_bundle_price(self):
        self.configure(test_mode=False)
        lic = self.licence(product="cpaneldedicated", bundle="FBI-IMZR-12082")
        res = lm.renew(lic["id"], "admin")
        self.assertEqual(FakeClient.calls, [("renew_bundle", "FBI-IMZR-12082", "203.0.113.5")])
        self.assertEqual(res["price"], 6.8)

    def test_auto_renew_runs_once_per_period(self):
        self.configure(test_mode=False, auto_renew=True, renew_days=3)
        lic = self.licence(days=2)
        lm.set_auto_renew(lic["id"], "admin", True)
        lm._auto_renew()
        lm._auto_renew()
        self.assertEqual(len(FakeClient.calls), 1)

    def test_auto_renew_respects_master_switch_and_window(self):
        self.configure(test_mode=False, auto_renew=False)
        lic = self.licence(days=2)
        lm.set_auto_renew(lic["id"], "admin", True)
        lm._auto_renew()
        self.configure(test_mode=False, auto_renew=True, renew_days=3)
        far = self.licence(days=20, ip="203.0.113.6")
        lm.set_auto_renew(far["id"], "admin", True)
        lm._auto_renew()
        self.assertEqual(FakeClient.calls, [("renew", "litespeed", "203.0.113.5")])

    def test_auto_renew_held_by_monthly_limit_and_low_balance(self):
        self.configure(test_mode=False, auto_renew=True, monthly_limit=3.0)
        lic = self.licence(days=1)
        lm.set_auto_renew(lic["id"], "admin", True)
        lm._auto_renew()
        self.assertEqual(FakeClient.calls, [])
        self.assertIn("auto-renew held", self.events(lic["id"]))
        self.configure(test_mode=False, auto_renew=True, monthly_limit=50)
        self.set_balance(1.0)
        other = self.licence(days=1, ip="203.0.113.7")
        lm.set_auto_renew(other["id"], "admin", True)
        lm._auto_renew()
        self.assertEqual(FakeClient.calls, [])

    def test_cancel_stops_renewal_and_ends_after_expiry(self):
        self.configure(test_mode=False, auto_renew=True)
        lic = self.licence(days=1)
        lm.set_auto_renew(lic["id"], "admin", True)
        lm.cancel(lic["id"], "admin")
        with self.assertRaises(lm.Refused):
            lm.set_auto_renew(lic["id"], "admin", True)
        lm._auto_renew()
        self.assertEqual(FakeClient.calls, [])
        with st.db() as c:
            c.execute("UPDATE lm_licences SET expires_on=? WHERE id=?", ((self.today - timedelta(days=1)).isoformat(), lic["id"]))
        lm.tick()
        with st.db() as c:
            self.assertEqual(lm.get_licence(c, lic["id"])["cancelled_on"], self.today.isoformat())
        with self.assertRaises(lm.Refused):
            lm.renew(lic["id"], "admin")

    def test_undo_cancel_before_expiry(self):
        self.configure()
        lic = self.licence(days=5)
        lm.cancel(lic["id"], "admin")
        lm.cancel(lic["id"], "admin", undo=True)
        with st.db() as c:
            self.assertEqual(lm.get_licence(c, lic["id"])["cancel_at_end"], 0)

    def test_buy_single_records_licence_and_invoice(self):
        self.configure(test_mode=False)
        res = lm.buy("admin", "203.0.113.8", product="cloudlinux", auto_renew=True)
        self.assertEqual(FakeClient.calls, [("register", "cloudlinux", "203.0.113.8")])
        with st.db() as c:
            row = lm.get_licence(c, res["licence_id"])
            self.assertEqual((row["product"], row["auto_renew"], row["source"]), ("cloudlinux", 1, "tool"))
            self.assertEqual(c.execute("SELECT kind FROM lm_invoices").fetchone()[0], "purchase")
        with self.assertRaises(lm.Refused):
            lm.buy("admin", "203.0.113.8", product="cloudlinux")

    def test_buy_bundle_uses_bundle_call(self):
        self.configure(test_mode=False)
        lm.buy("admin", "203.0.113.9", bundle="RWS-KYLN-95437")
        self.assertEqual(FakeClient.calls, [("register_bundle", "RWS-KYLN-95437", "203.0.113.9")])

    def test_no_token_refuses_money_actions(self):
        lic = self.licence()
        with self.assertRaisesRegex(lm.Refused, "token"):
            lm.renew(lic["id"], "admin")

    def test_change_core_only_for_litespeed(self):
        self.configure(test_mode=False)
        cp = self.licence(product="cpanel")
        with self.assertRaises(lm.Refused):
            lm.change_core(cp["id"], "admin", 4)
        ls = self.licence(ip="203.0.113.10")
        lm.change_core(ls["id"], "admin", 8)
        self.assertEqual(FakeClient.calls, [("change_core", "203.0.113.10", 8)])

    def test_change_ip_updates_record(self):
        self.configure(test_mode=False)
        lic = self.licence()
        lm.change_ip(lic["id"], "admin", "203.0.113.20")
        with st.db() as c:
            self.assertEqual(lm.get_licence(c, lic["id"])["ip"], "203.0.113.20")


class Periods(Base):
    def test_renew_for_several_months_charges_and_extends_that_long(self):
        self.configure()
        lic = self.licence(days=10)
        res = lm.renew(lic["id"], "admin", months=3)
        self.assertEqual(res["price"], 12.0)
        self.assertEqual(FakeClient.calls[-1], ("renew", "litespeed", lic["ip"], 3))
        with st.db() as c:
            row = lm.get_licence(c, lic["id"])
            inv = c.execute("SELECT * FROM lm_invoices").fetchone()
        self.assertEqual(row["expires_on"], st.add_months(self.today + timedelta(days=10), 3).isoformat())
        self.assertIn("3 months", inv["description"])

    def test_buy_bundle_for_twelve_months(self):
        self.configure()
        res = lm.buy("admin", "203.0.113.9", bundle="RWS-KYLN-95437", months=12)
        self.assertEqual(res["price"], round(9.6 * 12, 2))
        self.assertEqual(FakeClient.calls[-1], ("register_bundle", "RWS-KYLN-95437", "203.0.113.9", 12))

    def test_unknown_period_is_refused_before_any_call(self):
        self.configure()
        lic = self.licence()
        FakeClient.calls = []
        with self.assertRaises(ValueError):
            lm.renew(lic["id"], "admin", months=5)
        self.assertEqual(FakeClient.calls, [])

    def test_client_uses_official_names_and_billingcycle_for_long_periods(self):
        sent = {}

        class Http:
            def post(self, url, data, timeout, headers):
                sent.update(url=url, data=data)
                return type("R", (), {"status_code": 200, "json": lambda self: {"ok": "True", "message": "done"}})()
        REAL_CLIENT("t0k", session=Http()).renew("cpaneldedicated", "203.0.113.4", 6)
        self.assertEqual(sent["url"], rc_api.API_BASE)
        self.assertEqual((sent["data"]["action"], sent["data"]["Product"], sent["data"]["billingcycle"]), ("ReNew", "CpanelDedicated", 6))
        self.assertTrue(set(rc_api.CATALOG) <= set(rc_api.RC_NAMES))


class Sync(Base):
    ROW = {"product": "litespeed", "ip": "203.0.113.10", "expires_on": "2026-12-14", "raw_expire": "2026/12/14", "bundle": ""}

    def invoices(self):
        with st.db() as c:
            return [(r["kind"], r["amount"], r["note"][:8]) for r in c.execute("SELECT * FROM lm_invoices ORDER BY id")]

    def test_first_sync_imports_with_invoice_then_detects_panel_renewal(self):
        self.configure()
        FakeClient.listing = {"total": 1, "rows": [dict(self.ROW)]}
        FakeClient.balance_value = 2.5
        res = lm.sync("automatic")
        self.assertEqual(len(res["new"]), 1)
        self.assertEqual(self.invoices(), [("purchase", 4.0, "Detected")])
        with st.db() as c:
            inv = c.execute("SELECT * FROM lm_invoices").fetchone()
            self.assertEqual((inv["period_from"], inv["period_to"]), ("2026-11-14", self.ROW["expires_on"]))
            ev = c.execute("SELECT amount FROM lm_events WHERE kind='imported from panel'").fetchone()
            self.assertEqual(ev["amount"], -4.0)
        with st.db() as c:
            self.assertEqual(st.balance(c)["value"], 2.5)
            self.assertEqual(st.meta_get(c, "level"), "Bronze")
        FakeClient.listing["rows"][0]["expires_on"] = "2027-02-14"     # renewed 2 months in the panel
        FakeClient.balance_value = 0.5
        res = lm.sync("automatic")
        self.assertEqual(res["changed"], 1)
        self.assertEqual(self.invoices(), [("purchase", 4.0, "Detected"), ("renewal", 8.0, "Detected")])
        with st.db() as c:
            row = c.execute("SELECT * FROM lm_licences").fetchone()
            self.assertEqual((row["expires_on"], row["expiry_confirmed"], row["source"]), ("2027-02-14", 1, "panel"))
            self.assertEqual([r["kind"] for r in c.execute("SELECT kind FROM lm_ledger ORDER BY id")], ["set", "panel"])

    def test_new_licence_after_first_sync_gets_detected_purchase_invoice(self):
        self.configure()
        lm.sync("automatic")
        FakeClient.listing = {"total": 1, "rows": [dict(self.ROW, product="cloudlinux")]}
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("purchase", 4.0, "Detected")])

    def test_renewal_made_here_is_confirmed_without_second_invoice(self):
        self.configure()
        FakeClient.listing = {"total": 1, "rows": [dict(self.ROW, expires_on=(self.today + timedelta(days=2)).isoformat())]}
        lm.sync("automatic")
        with st.db() as c:
            lid = c.execute("SELECT id FROM lm_licences").fetchone()[0]
        FakeClient.listing = {"total": 1, "rows": [dict(self.ROW, expires_on=st.add_month(self.today + timedelta(days=2)).isoformat())]}
        lm.renew(lid, "admin")
        self.assertEqual([k for k, _, _ in self.invoices()], ["purchase", "renewal"])     # import + the renewal, no third
        with st.db() as c:
            self.assertEqual(lm.get_licence(c, lid)["expiry_confirmed"], 1)

    def test_old_import_without_invoice_is_backfilled_once(self):
        self.configure()
        FakeClient.listing = {"total": 1, "rows": [dict(self.ROW)]}
        lm.sync("automatic")
        with st.db() as c:      # as the live data looked before this fix
            c.execute("DELETE FROM lm_invoices")
            c.execute("UPDATE lm_events SET amount=NULL")
            st.meta_set(c, "import_invoices_done", False)
        lm.sync("automatic")
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("purchase", 4.0, "Detected")])
        with st.db() as c:
            self.assertEqual(c.execute("SELECT amount FROM lm_events WHERE kind='imported from panel'").fetchone()[0], -4.0)

    def test_bundles_follow_the_panel_exactly(self):
        self.configure()
        FakeClient.found_bundles = [{"name": "NEW-BUND-11111", "products": ["litespeed"], "monthly": 3.5}]
        lm.sync("automatic")
        with st.db() as c:
            self.assertEqual([b["name"] for b in lm.bundles(c)], ["NEW-BUND-11111"])
        FakeClient.found_bundles = []          # all bundles removed in the panel
        lm.refresh_bundles()
        with st.db() as c:
            self.assertEqual(lm.bundles(c), [])

    def test_unknown_bundle_answer_keeps_known_bundles(self):
        self.configure()
        FakeClient.found_bundles = None
        lm.sync("automatic")
        with st.db() as c:
            self.assertEqual(next(b for b in lm.bundles(c) if b["name"] == "FBI-IMZR-12082")["monthly"], 6.8)

    def test_safe_sync_records_failure_and_never_raises(self):
        self.configure()
        FakeClient.listing = {"total": 2, "rows": []}
        self.assertFalse(lm.safe_sync())
        with st.db() as c:
            self.assertFalse(st.meta_get(c, "last_sync")["ok"])

    def test_unreadable_list_changes_nothing(self):
        self.configure()
        self.licence()
        FakeClient.listing = {"total": 3, "rows": []}
        with self.assertRaises(rc_api.ApiError):
            lm.sync("admin")
        with st.db() as c:
            self.assertEqual(c.execute("SELECT missing FROM lm_licences").fetchone()[0], 0)

    def test_panel_licence_gone_is_marked_missing_not_deleted(self):
        self.configure()
        FakeClient.listing = {"total": 1, "rows": [{"product": "cpanel", "ip": "203.0.113.1", "expires_on": "2026-12-01", "raw_expire": "", "bundle": ""}]}
        lm.sync("admin")
        FakeClient.listing = {"total": 0, "rows": []}
        lm.sync("automatic")
        with st.db() as c:
            self.assertEqual(c.execute("SELECT missing FROM lm_licences").fetchone()[0], 1)

    def test_panel_licence_cannot_be_removed(self):
        self.configure()
        FakeClient.listing = {"total": 1, "rows": [{"product": "cpanel", "ip": "203.0.113.1", "expires_on": "2026-12-01", "raw_expire": "", "bundle": ""}]}
        lm.sync("admin")
        with st.db() as c:
            lid = c.execute("SELECT id FROM lm_licences").fetchone()[0]
        with self.assertRaises(lm.Refused):
            lm.delete_licence(lid, "admin")


class Pdf(unittest.TestCase):
    def test_invoice_pdf_structure(self):
        pdf = rc_pdf.invoice({"number": "LM-202611-0001", "issued": "2026-11-14 21:00 PKT", "status": "Paid", "kind_label": "Renewal",
                              "items": [("Renewal - LiteSpeed (paren) test", "IP 203.0.113.5", 4.0)], "total": 4.0,
                              "balance_before": 9.0, "balance_after": 5.0, "reference": "OK", "note": "ünïcode → ok"}, "SEO Masters")
        self.assertTrue(pdf.startswith(b"%PDF-1.4"))
        self.assertTrue(pdf.rstrip().endswith(b"%%EOF"))
        self.assertNotIn(b"Note:", pdf)        # notes stay in the tool; the PDF shows type, supplier, reference
        self.assertIn(b"LM-202611-0001", pdf)
        self.assertIn(b"\\(paren\\)", pdf)
        xref = int(pdf.rsplit(b"startxref\n", 1)[1].split(b"\n")[0])
        self.assertTrue(pdf[xref:].startswith(b"xref"))
        # every object offset in the xref table must point at "N 0 obj"
        entries = pdf[xref:].split(b"\n")[3:9]
        for n, line in enumerate(entries, 1):
            off = int(line[:10])
            self.assertTrue(pdf[off:].startswith(b"%d 0 obj" % n))

    def test_invoice_pdf_embeds_product_logo(self):
        with open(Path(rc_routes.IMG_DIR) / "pdf" / "litespeed.jpg", "rb") as f:
            jpg = f.read()
        self.assertEqual(rc_pdf.jpeg_size(jpg), (320, 80))
        pdf = rc_pdf.invoice({"number": "LM-1", "issued": "x", "status": "Paid", "kind_label": "Renewal",
                              "items": [("Renewal", "IP 203.0.113.5", 4.0)], "total": 4.0, "balance_before": None,
                              "balance_after": None, "reference": "", "note": ""}, "", [jpg])
        self.assertIn(b"/XObject << /Im0 7 0 R >>", pdf)
        self.assertIn(b"/Filter /DCTDecode", pdf)
        self.assertIn(b"/Im0 Do", pdf)
        # beside the details block (below the header band), right-aligned
        x, y = (float(v) for v in pdf.split(b" cm /Im0 Do")[0].rsplit(b" ", 2)[1:])
        self.assertLess(y, rc_pdf.PAGE_H - 110)
        self.assertNotIn(b"paid from reseller balance", pdf)

    def test_invoice_pdf_text_stops_before_bundle_logos(self):
        with open(Path(rc_routes.IMG_DIR) / "pdf" / "litespeed.jpg", "rb") as f:
            jpg = f.read()
        long_ref = "Provider answer: " + "x" * 120
        pdf = rc_pdf.invoice({"number": "LM-2", "issued": "x", "status": "Paid", "kind_label": "New licence",
                              "items": [("Bundle", "IP 203.0.113.5", 9.6)], "total": 9.6, "balance_before": None,
                              "balance_after": None, "reference": long_ref, "note": ""}, "", [jpg, jpg, jpg])
        xs = [float(v) for v in re.findall(rb"q [\d.]+ 0 0 [\d.]+ ([\d.]+) [\d.]+ cm", pdf)]
        self.assertGreaterEqual(min(xs), rc_pdf.RIGHT - 200 - 0.5)          # the group fits its room
        self.assertIn(b"...", pdf)                                          # the long reference was cut
        self.assertNotIn(long_ref.encode(), pdf)
        self.assertIsNone(rc_pdf.jpeg_size(b"not a jpeg"))


class Catalog(unittest.TestCase):
    def test_every_product_has_an_existing_webp_and_pdf_image(self):
        for key in rc_api.CATALOG:
            name = rc_api.image(key)
            self.assertTrue(name, key)
            self.assertTrue((Path(rc_routes.IMG_DIR) / (name + ".webp")).is_file(), name)
            self.assertTrue((Path(rc_routes.IMG_DIR) / "pdf" / (name + ".jpg")).is_file(), name)

    def test_commands_cover_every_documented_product_and_invent_nothing(self):
        groups = rc_commands.groups(rc_api.image)
        text = "\n".join(c["command"] for g in groups for c in g["commands"])
        for key, item in rc_api.CATALOG.items():
            if item[3]:
                self.assertIn(item[3], text, key)
        self.assertNotIn("-update-core", text)
        adc = next(g for g in groups if g["title"] == "LiteSpeed ADC")
        self.assertEqual(adc["commands"], [])
        self.assertIn("no command", adc["note"])


class Routes(Base):
    def setUp(self):
        super().setUp()
        app = Flask(__name__)
        app.secret_key = "test"
        self.role = "admin"

        def tool_required(_):
            def deco(fn):
                return fn
            return deco

        def admin_required(fn):
            @functools.wraps(fn)
            def wrap(*a, **k):
                if self.role != "admin":
                    return jsonify(ok=False, error="Admin access required."), 403
                return fn(*a, **k)
            return wrap
        rc_routes.register(app, lambda: [{"id": 1, "name": "Kids", "host": "203.0.113.5"}],
                           lambda: {"username": "tester", "role": self.role}, tool_required, admin_required, lambda *a: None)
        self.c = app.test_client()
        # The page-load sync runs in a background thread; tests call sync directly instead.
        self.stale = patch.object(lm, "sync_if_stale", lambda *a, **k: None)
        self.stale.start()
        self.addCleanup(self.stale.stop)

    def test_state_has_images_level_commands_and_bundle_details(self):
        self.configure()
        with st.db() as c:
            st.meta_set(c, "level", "Bronze")
        self.licence(product="cpaneldedicated", bundle="FBI-IMZR-12082")
        d = self.c.get("/api/lm/state").get_json()
        self.assertEqual(d["level"], "Bronze")
        self.assertEqual(d["licences"][0]["images"], ["cpanel-dedicated", "litespeed"])
        self.assertEqual(next(x for x in d["catalog"] if x["key"] == "wp2")["image"], "wp2")
        b = next(x for x in d["bundles"] if x["name"] == "FBI-IMZR-12082")
        self.assertEqual(b["product_labels"], ["cPanel Dedicated", "LiteSpeed (2 cores)"])
        self.assertTrue(any(g["title"] == "LiteSpeed" for g in d["commands"]))
        self.assertNotIn("test_mode", d["settings"])

    def test_history_row_delete_and_clear_all(self):
        self.licence()
        rows = self.c.get("/api/lm/history").get_json()["rows"]
        self.assertTrue(rows)
        first = rows[0]["id"]
        self.assertTrue(self.c.post("/api/lm/history/delete", json={"id": first}).get_json()["ok"])
        self.assertNotIn(first, [r["id"] for r in self.c.get("/api/lm/history").get_json()["rows"]])
        self.assertEqual(self.c.post("/api/lm/history/delete", json={"id": first}).status_code, 404)
        self.assertEqual(self.c.post("/api/lm/history/delete", json={"id": "1"}).status_code, 400)
        self.licence(ip="203.0.113.77")
        self.assertGreaterEqual(self.c.post("/api/lm/history/clear", json={}).get_json()["removed"], 1)
        self.assertEqual(self.c.get("/api/lm/history").get_json()["rows"], [])

    def test_history_delete_is_admin_only(self):
        self.licence()
        self.role = "user"
        self.assertEqual(self.c.post("/api/lm/history/clear", json={}).status_code, 403)
        self.assertEqual(self.c.post("/api/lm/history/delete", json={"id": 1}).status_code, 403)

    def test_account_status_route_reads_provider(self):
        self.configure()
        d = self.c.get("/api/lm/account_status").get_json()
        self.assertEqual((d["status"], d["level"]), ("Active", "Bronze"))
        self.assertEqual(self.c.get("/api/lm/state").get_json()["periods"], [1, 3, 6, 12, 24, 36])

    def test_account_status_falls_back_when_status_php_is_gone(self):
        self.configure()

        def gone(self):
            raise rc_api.ApiError("status.php answered HTTP 404.")
        FakeClient.balance_value = 2.5
        with patch.object(FakeClient, "status", gone):
            d = self.c.get("/api/lm/account_status").get_json()
        self.assertTrue(d["status"].startswith("Active"))
        self.assertEqual(d["status_source"], "derived")
        FakeClient.balance_value = None      # nothing readable: an error, never a made-up "Active"
        with patch.object(FakeClient, "status", gone):
            self.assertEqual(self.c.get("/api/lm/account_status").status_code, 424)

    def test_account_status_uses_fresh_sync_values_when_the_provider_skips_a_call(self):
        self.configure()
        FakeClient.balance_value = 2.5
        FakeClient.listing = {"total": 0, "rows": []}
        lm.sync("automatic")                     # stores balance 2.5 and level Bronze, last_sync ok now
        FakeClient.balance_value = None          # the extra live balance call fails this time

        def gone(self):
            raise rc_api.ApiError("status.php answered HTTP 404.")
        with patch.object(FakeClient, "status", gone):
            d = self.c.get("/api/lm/account_status").get_json()
        self.assertEqual((d["balance"], d["balance_source"]), (2.5, "last sync"))
        self.assertTrue(d["status"].startswith("Active"))

    def test_command_lists_show_one_logo_each(self):
        groups = rc_commands.groups(rc_api.image)
        self.assertTrue(all(len(g["images"]) <= 1 for g in groups))
        self.assertEqual(next(g for g in groups if g["title"].startswith("cPanel (VPS"))["images"], ["cpanel"])

    def test_bundles_route_reloads_from_provider(self):
        self.configure()
        FakeClient.found_bundles = [{"name": "ABC-DEFG-12345", "products": ["cloudlinux"], "monthly": 4.0}]
        d = self.c.post("/api/lm/bundles", json={}).get_json()
        self.assertEqual([b["name"] for b in d["bundles"]], ["ABC-DEFG-12345"])
        self.assertEqual(d["bundles"][0]["images"], ["cloudlinux"])

    def test_state_hides_admin_settings_from_users(self):
        self.configure(alert_emails=["a@example.com"])
        self.licence()
        self.role = "user"
        d = self.c.get("/api/lm/state").get_json()
        self.assertFalse(d["admin"])
        self.assertNotIn("alert_emails", d["settings"])
        self.assertEqual(d["licences"][0]["server_name"], "Kids")
        # a user the admin granted the tool may act; the history shows that user's name
        lid = d["licences"][0]["id"]
        self.assertTrue(d["can_act"])
        self.assertEqual(self.c.post("/api/lm/licence/%d/renew" % lid, json={}).status_code, 200)
        self.assertEqual(self.c.get("/api/lm/state").get_json()["last_event"]["actor"], "tester")
        # admin-only: token / automation settings and deleting history
        self.assertEqual(self.c.post("/api/lm/settings", json={"auto_renew": True}).status_code, 403)
        self.assertEqual(self.c.post("/api/lm/history/clear", json={}).status_code, 403)

    def test_monthly_spend_by_year(self):
        self.configure()
        lic = self.licence()
        lm.renew(lic["id"], "admin", months=3)
        d = self.c.get("/api/lm/spend").get_json()
        now = datetime.now(st.PKT)
        self.assertEqual(d["year"], now.year)
        self.assertEqual(len(d["months"]), now.month)          # January .. this month
        self.assertEqual(d["months"][now.month - 1]["amount"], 12.0)
        self.assertEqual(d["total"], 12.0)
        past = self.c.get("/api/lm/spend?year=%d" % (now.year - 1)).get_json()
        self.assertEqual((len(past["months"]), past["total"]), (12, 0))

    def test_token_never_returned(self):
        r = self.c.post("/api/lm/settings", json={"token": "abcdEFGH1234"})
        self.assertNotIn("abcdEFGH1234", r.get_data(as_text=True))
        self.assertTrue(r.get_json()["settings"]["has_token"])
        self.assertNotIn("abcdEFGH1234", self.c.get("/api/lm/state").get_data(as_text=True))

    def test_settings_validation(self):
        self.assertEqual(self.c.post("/api/lm/settings", json={"renew_days": 99}).status_code, 400)
        self.assertEqual(self.c.post("/api/lm/settings", json={"alert_emails": "not-an-email"}).status_code, 400)
        self.assertEqual(self.c.post("/api/lm/settings", json={"auto_renew": "no"}).status_code, 400)
        ok = self.c.post("/api/lm/settings", json={"prices": {"litespeed": 4.5}, "test_mode": True, "alert_emails": "a@b.co, c@d.co"}).get_json()
        self.assertNotIn("prices", ok["settings"])
        self.assertNotIn("test_mode", ok["settings"])
        self.assertEqual(ok["settings"]["alert_emails"], ["a@b.co", "c@d.co"])

    def test_csv_export_guards_formulas(self):
        self.configure()
        self.licence(note="=HYPERLINK(1)")
        body = self.c.get("/api/lm/export?what=licences").get_data(as_text=True)
        self.assertIn("'=HYPERLINK(1)", body)

    def test_invoice_pdf_route(self):
        self.configure(test_mode=False)
        lic = self.licence()
        lm.renew(lic["id"], "admin")
        inv = self.c.get("/api/lm/invoices").get_json()["rows"][0]
        self.assertEqual((inv["images"], inv["product_text"]), (["litespeed"], "LiteSpeed (2 cores)"))
        r = self.c.get("/api/lm/invoices/%d/pdf" % inv["id"])
        self.assertEqual(r.mimetype, "application/pdf")
        self.assertTrue(r.data.startswith(b"%PDF"))
        self.assertIn(b"/DCTDecode", r.data)
        self.assertNotIn(b"Server Kids", r.data)      # details are product, IP and period only
        self.assertIn(b"IP 203.0.113.5", r.data)
        self.assertEqual(len(self.c.get("/api/lm/invoices?kind=purchase").get_json()["rows"]), 0)

    def test_refused_and_provider_errors_have_clear_codes(self):
        lic = self.licence()
        self.assertEqual(self.c.post("/api/lm/licence/%d/renew" % lic["id"], json={}).status_code, 409)
        self.configure(test_mode=False)
        FakeClient.fail = rc_api.UnknownResult("No answer")
        r = self.c.post("/api/lm/licence/%d/renew" % lic["id"], json={})
        self.assertEqual(r.status_code, 424)
        self.assertTrue(r.get_json()["unknown"])

    def test_reminders_and_snooze(self):
        lic = self.licence(days=2)
        self.assertEqual(len(self.c.get("/api/lm/reminders").get_json()["rows"]), 1)
        self.c.post("/api/lm/snooze", json={"id": lic["id"]})
        self.assertEqual(self.c.get("/api/lm/reminders").get_json()["rows"], [])


class IncludedAddons(Base):
    """Softaculous and SitePad come free with a cPanel licence on the same IP: no price, no invoice, no paid action."""
    IP = "192.0.2.30"

    def row(self, product, ip=None, expires_on="2026-12-23", bundle=""):
        return {"product": product, "ip": ip or self.IP, "expires_on": expires_on, "raw_expire": expires_on, "bundle": bundle}

    def listing(self, *rows):
        FakeClient.listing = {"total": len(rows), "rows": [dict(r) for r in rows]}

    def invoices(self):
        with st.db() as c:
            return [(r["product"], r["amount"]) for r in c.execute("SELECT * FROM lm_invoices ORDER BY id")]

    def rows(self):
        with st.db() as c:
            return {(r["product"], r["ip"]): r for r in lm.licences(c, [])}

    def by_product(self):
        return {p: r for (p, _), r in self.rows().items()}

    def import_amounts(self):
        with st.db() as c:
            return [r[0] for r in c.execute("SELECT amount FROM lm_events WHERE kind='imported from panel' ORDER BY id")]

    def test_addons_found_with_cpanel_are_included_without_invoice(self):
        self.configure()
        self.listing(self.row("cpaneldedicated"), self.row("sitepad"), self.row("softaculous"))
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("cpaneldedicated", 4.0)])
        rows = self.by_product()
        for key in ("sitepad", "softaculous"):
            self.assertEqual(rows[key]["included_with"], "cpaneldedicated")
            self.assertEqual(rows[key]["price"], 0.0)
            self.assertIsNone(rows[key]["auto_renew_on"])
        self.assertEqual(rows["cpaneldedicated"]["included_with"], "")
        self.assertEqual(self.import_amounts(), [-4.0, None, None])

    def test_addon_appearing_after_a_cpanel_order_made_here_is_included(self):
        self.configure()
        lm.buy("admin", self.IP, product="cpaneldedicated")
        self.listing(self.row("cpaneldedicated"), self.row("sitepad"), self.row("softaculous"))
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("cpaneldedicated", 4.0)])
        self.assertEqual(self.by_product()["sitepad"]["included_with"], "cpaneldedicated")

    def test_cpanel_inside_a_bundle_also_includes_addons(self):
        self.configure()
        FakeClient.found_bundles = [{"name": "FBI-IMZR-12082", "products": ["cpaneldedicated", "litespeed"], "monthly": 6.8}]
        self.listing(self.row("litespeed", bundle="FBI-IMZR-12082"), self.row("softaculous"))
        lm.sync("automatic")
        self.assertEqual(self.by_product()["softaculous"]["included_with"], "cpaneldedicated")

    def test_panel_renewal_of_included_addon_writes_no_invoice(self):
        self.configure()
        self.listing(self.row("cpaneldedicated"), self.row("sitepad"))
        lm.sync("automatic")
        self.listing(self.row("cpaneldedicated", expires_on="2027-01-23"), self.row("sitepad", expires_on="2027-01-23"))
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("cpaneldedicated", 4.0), ("cpaneldedicated", 4.0)])

    def test_addon_on_ip_without_cpanel_is_a_normal_paid_licence(self):
        self.configure()
        self.listing(self.row("softaculous", ip="198.51.100.7"))
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("softaculous", 1.0)])
        row = self.by_product()["softaculous"]
        self.assertEqual((row["included_with"], row["price"]), ("", 1.0))

    def test_paid_actions_are_refused_on_included_addons(self):
        self.configure()
        self.listing(self.row("cpaneldedicated"), self.row("sitepad"))
        lm.sync("automatic")
        lid = self.by_product()["sitepad"]["id"]
        FakeClient.calls = []
        for action in (lambda: lm.renew(lid, "admin"), lambda: lm.change_ip(lid, "admin", "198.51.100.9"),
                       lambda: lm.cancel(lid, "admin"), lambda: lm.set_auto_renew(lid, "admin", True)):
            with self.assertRaises(lm.Refused):
                action()
        self.assertEqual(FakeClient.calls, [])
        lm.set_auto_renew(lid, "admin", False)      # turning it off stays allowed

    def test_buying_an_addon_where_cpanel_already_gives_it_is_refused(self):
        self.configure()
        self.listing(self.row("cpaneldedicated"))
        lm.sync("automatic")
        FakeClient.calls = []
        with self.assertRaises(lm.Refused):
            lm.buy("admin", self.IP, product="softaculous")
        self.assertEqual(FakeClient.calls, [])
        lm.buy("admin", "198.51.100.7", product="softaculous")
        self.assertEqual(FakeClient.calls, [("register", "softaculous", "198.51.100.7")])
        self.listing(self.row("cpaneldedicated"), self.row("softaculous", ip="198.51.100.7"))
        lm.sync("automatic")
        self.assertEqual(self.by_product()["softaculous"]["included_with"], "")
        self.assertEqual(self.by_product()["softaculous"]["price"], 1.0)

    def test_old_wrong_addon_invoices_are_cleaned_once(self):
        self.configure()
        self.listing(self.row("cpaneldedicated"), self.row("sitepad"), self.row("softaculous"),
                     self.row("softaculous", ip="198.51.100.7"))
        with patch.object(lm, "_included_host", lambda *a, **k: ""):     # how the code before this fix behaved
            lm.sync("automatic")
        with st.db() as c:
            st.meta_set(c, "included_addons_fixed", False)
        self.assertEqual(len(self.invoices()), 4)
        lm.sync("automatic")
        lm.sync("automatic")
        self.assertEqual(self.invoices(), [("cpaneldedicated", 4.0), ("softaculous", 1.0)])
        rows = self.rows()
        self.assertEqual(rows[("sitepad", self.IP)]["included_with"], "cpaneldedicated")
        self.assertEqual(rows[("softaculous", self.IP)]["included_with"], "cpaneldedicated")
        self.assertEqual(rows[("softaculous", "198.51.100.7")]["included_with"], "")
        self.assertEqual(self.import_amounts(), [-4.0, None, None, -1.0])

    def test_included_addons_never_show_in_reminders(self):
        self.configure()
        soon = (self.today + timedelta(days=2)).isoformat()
        self.listing(self.row("cpaneldedicated", expires_on=soon), self.row("sitepad", expires_on=soon))
        lm.sync("automatic")
        with st.db() as c:
            rows = lm.licences(c, [])
        self.assertEqual([r["product"] for r in rows if lm.needs_reminder(r)], ["cpaneldedicated"])


class ExtrasPacing(Base):
    """Balance, level and bundles: at most once a minute from the live loop, at once for a full sync."""

    def setUp(self):
        super().setUp()
        self.configure()
        lm._extra.update(next=0.0, gap=lm.EXTRA_EVERY, want=False)
        self.addCleanup(lm._extra.update, next=0.0, gap=lm.EXTRA_EVERY, want=False)
        FakeClient.found_bundles, FakeClient.balance_value = [], 5.0
        self.reads = 0
        real = FakeClient.balance

        def counted(this):
            self.reads += 1
            return real(this)
        p = patch.object(FakeClient, "balance", counted)
        p.start()
        self.addCleanup(p.stop)

    def test_live_sync_reads_balance_once_a_minute(self):
        lm.sync("automatic", full=False)
        lm.sync("automatic", full=False)
        lm.sync("automatic", full=False)
        self.assertEqual(self.reads, 1)
        lm._extra["next"] = 0.0          # a minute later
        lm.sync("automatic", full=False)
        self.assertEqual(self.reads, 2)

    def test_full_sync_reads_balance_at_once(self):
        lm.sync("automatic", full=False)
        lm.sync("admin")                 # Sync button, page open, after an order
        self.assertEqual(self.reads, 2)

    def test_failed_balance_backs_off_and_recovers(self):
        FakeClient.balance_value = None
        lm.sync("automatic", full=False)
        self.assertEqual(lm._extra["gap"], lm.EXTRA_EVERY * 2)
        lm._extra["next"] = 0.0
        lm.sync("automatic", full=False)
        self.assertEqual(lm._extra["gap"], lm.EXTRA_EVERY * 4)
        FakeClient.balance_value = 7.0
        lm._extra["next"] = 0.0
        lm.sync("automatic", full=False)
        self.assertEqual(lm._extra["gap"], lm.EXTRA_EVERY)
        with st.db() as c:
            self.assertEqual(st.balance(c)["value"], 7.0)

    def test_full_request_while_busy_is_kept_for_the_next_sync(self):
        lm.sync("automatic", full=False)
        with lm._sync_lock:
            self.assertIsNone(lm.safe_sync("automatic", full=True))
        self.assertTrue(lm._extra["want"])
        lm.sync("automatic", full=False)
        self.assertEqual(self.reads, 2)
        self.assertFalse(lm._extra["want"])

    def test_order_reads_balance_right_after(self):
        lm.sync("automatic", full=False)
        lm.buy("admin", "203.0.113.20", product="cloudlinux")
        self.assertEqual(self.reads, 2)


class Recharges(Routes):
    def test_recharge_has_invoice_pdf_and_month_link(self):
        self.configure()
        self.set_balance(5.0)
        self.set_balance(18.0)          # 13 added in the panel
        rows = self.c.get("/api/lm/invoices").get_json()["rows"]
        rec = [r for r in rows if r["kind"] == "recharge"]
        self.assertEqual(len(rec), 1)
        r0 = rec[0]
        self.assertEqual((r0["amount"], r0["kind_label"], r0["balance_before"], r0["balance_after"]), (13.0, "Recharge", 5.0, 18.0))
        self.assertTrue(re.fullmatch(r"LM-R-\d{6}-\d{4}", r0["number"]))
        pdf = self.c.get(r0["pdf"])
        self.assertEqual(pdf.mimetype, "application/pdf")
        self.assertTrue(pdf.data.startswith(b"%PDF"))
        self.assertIn(r0["number"].encode(), pdf.data)
        self.assertIn(b"Balance recharge", pdf.data)
        self.assertEqual(self.c.get("/api/lm/recharges/999/pdf").status_code, 404)
        self.assertEqual([r["kind"] for r in self.c.get("/api/lm/invoices?kind=recharge").get_json()["rows"]], ["recharge"])
        now = datetime.now(st.PKT)
        m = self.c.get("/api/lm/spend/month?year=%d&month=%d" % (now.year, now.month)).get_json()
        items = [t for d in m["days"] for t in d["items"]]
        dep = next(t for t in items if t["kind"] == "deposit")
        self.assertEqual((dep["pdf"], dep["number"]), (r0["pdf"], r0["number"]))

    def test_month_items_link_to_order_invoices(self):
        self.configure()
        lic = self.licence()
        lm.renew(lic["id"], "admin")
        inv = self.c.get("/api/lm/invoices").get_json()["rows"][0]
        now = datetime.now(st.PKT)
        m = self.c.get("/api/lm/spend/month?year=%d&month=%d" % (now.year, now.month)).get_json()
        spend = next(t for d in m["days"] for t in d["items"] if t["kind"] == "spend")
        self.assertEqual(spend["pdf"], "/api/lm/invoices/%d/pdf" % inv["id"])
        self.assertTrue(self.c.get(spend["pdf"]).data.startswith(b"%PDF"))

    def test_recharges_are_not_counted_as_spend(self):
        self.configure()
        self.set_balance(5.0)
        self.set_balance(18.0)
        self.assertEqual(self.c.get("/api/lm/spend").get_json()["total"], 0)


class CommandRemoval(unittest.TestCase):
    def test_every_licence_says_how_to_remove_it_without_a_made_up_command(self):
        groups = rc_commands.groups(rc_api.image)
        for g in groups:
            if g["title"] in ("Before you start",) or g["title"] in rc_commands.NOT_A_LICENCE:
                self.assertEqual(g["remove"], "", g["title"])
            else:
                self.assertIn("no command that removes only this licence", g["remove"], g["title"])
        text = " ".join(c["command"] for g in groups for c in g["commands"])
        for flag in ("-uninstall", "-remove", "-delete"):
            self.assertNotIn(flag, text)


if __name__ == "__main__":
    unittest.main()
