"""License Manager money view: recharges found by the balance sync, real charges, and month-by-month balances."""
import unittest
from datetime import datetime

import rc_licences as lm
import rc_spend
import rc_store as st
from tests import test_license_manager as T
from tests.test_license_manager import Base, FakeClient

ROW = {"product": "litespeed", "ip": "203.0.113.10", "expires_on": "2026-12-14", "raw_expire": "2026/12/14", "bundle": ""}


class Money(Base):
    def kinds(self):
        with st.db() as c:
            return [r[0] for r in c.execute("SELECT kind FROM lm_ledger ORDER BY id")]

    def month(self):
        now = datetime.now(st.PKT)
        with st.db() as c:
            return rc_spend.month_view(c, now.year, now.month)

    def test_recharge_in_panel_is_a_deposit(self):
        self.set_balance(10)
        self.set_balance(25)
        m = self.month()
        self.assertEqual(self.kinds(), ["set", "topup"])
        self.assertEqual((m["opening"], m["deposit"], m["spend"], m["closing"]), (10, 15, 0, 25))
        self.assertEqual(len(m["days"]), 1)
        self.assertEqual(m["days"][0]["items"][0]["label"], "Balance added (recharge)")

    def test_order_here_takes_the_real_charge_not_a_recharge(self):
        self.configure()
        lic = self.licence()
        self.set_balance(20)
        FakeClient.balance_value = 16.5           # the provider took 3.50, the price list says 4.00
        lm.renew(lic["id"], "admin")
        with st.db() as c:
            self.assertEqual(c.execute("SELECT amount FROM lm_invoices").fetchone()[0], 3.5)
            self.assertEqual(c.execute("SELECT amount FROM lm_events WHERE kind='renewed'").fetchone()[0], -3.5)
        self.assertEqual(self.kinds(), ["set", "spend", "adjust"])
        m = self.month()
        self.assertEqual((m["opening"], m["deposit"], m["spend"], m["closing"]), (20, 0, 3.5, 16.5))

    def test_recharge_bigger_than_the_order_stays_a_recharge(self):
        self.configure()
        lic = self.licence()
        self.set_balance(20)
        FakeClient.balance_value = 66.0           # 4.00 order, then 50.00 added in the panel
        lm.renew(lic["id"], "admin")
        self.assertEqual(self.kinds(), ["set", "spend", "topup"])
        m = self.month()
        self.assertEqual((m["opening"], m["deposit"], m["spend"], m["closing"]), (20, 50, 4, 66))
        self.assertEqual([len(d["items"]) for d in m["days"]], [2])

    def test_panel_order_gets_the_real_charge_once(self):
        self.configure()
        self.set_balance(20)
        FakeClient.listing = {"total": 1, "rows": [dict(ROW)]}
        FakeClient.balance_value = 16.2
        lm.sync("automatic")
        with st.db() as c:
            self.assertEqual(c.execute("SELECT amount FROM lm_invoices").fetchone()[0], 3.8)
        m = self.month()
        self.assertEqual((m["opening"], m["spend"], m["closing"]), (20, 3.8, 16.2))

    def test_balance_read_during_an_order_is_not_applied(self):
        self.configure()
        self.set_balance(20)
        real = FakeClient.balance

        def during_order(this):
            lm._money_gen[0] += 2                # an order started and finished while this sync read
            return 99.0
        FakeClient.balance = during_order
        try:
            lm.sync("automatic")
        finally:
            FakeClient.balance = real
        with st.db() as c:
            self.assertEqual(st.balance(c)["value"], 20)

    def test_months_before_tracking_have_no_balance(self):
        self.set_balance(10)
        with st.db() as c:
            v = rc_spend.year_view(c, datetime.now(st.PKT).year - 1)
        self.assertEqual(len(v["months"]), 12)
        self.assertTrue(all(m["opening"] is None and m["closing"] is None for m in v["months"]))


class MoneyRoutes(T.Routes):
    """Uses the route test app; only the test below runs here (see load_tests)."""

    def test_month_route(self):
        self.set_balance(10)
        self.set_balance(12)
        now = datetime.now(st.PKT)
        d = self.c.get("/api/lm/spend/month?year=%d&month=%d" % (now.year, now.month)).get_json()
        self.assertEqual((d["opening"], d["deposit"], d["closing"]), (10, 2, 12))
        y = self.c.get("/api/lm/spend").get_json()
        self.assertEqual(y["months"][-1]["deposit"], 2)
        self.assertEqual(self.c.get("/api/lm/spend/month?year=%d&month=13" % now.year).status_code, 400)
        self.assertEqual(self.c.get("/api/lm/spend?year=%d" % (now.year + 1)).status_code, 400)


def load_tests(loader, tests, pattern):
    suite = loader.loadTestsFromTestCase(Money)
    suite.addTest(MoneyRoutes("test_month_route"))
    return suite


if __name__ == "__main__":
    unittest.main()
