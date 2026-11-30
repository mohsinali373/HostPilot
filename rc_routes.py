"""HTTP routes for the License Manager (tool id "licences"). Money and settings need an admin."""
import csv
import io
import os
import re
from datetime import datetime

from flask import Blueprint, Response, jsonify, request

import rc_api
import rc_commands
import rc_licences as lm
import rc_pdf
import rc_spend
import rc_store as st

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
KIND_LABELS = {"purchase": "New licence", "renewal": "Renewal", "recharge": "Recharge"}


def _csv(rows, fields, name):
    out = io.StringIO(newline="")
    w = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        # Spreadsheet formula injection guard.
        w.writerow({k: ("'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v) for k, v in r.items()})
    return Response("﻿" + out.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=%s.csv" % name})


def _when(ts):
    return datetime.fromtimestamp(ts, st.PKT).strftime("%Y-%m-%d %H:%M") if ts else ""


def _public_settings(c):
    s = st.settings(c)
    return dict(s, has_token=bool(st.token(c)))


IMG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "img", "products")


def _item(c, product, bundle):
    """(images, product text) for an invoice row: the bundle's products or the single product."""
    if bundle:
        b = next((x for x in lm.bundles(c) if x["name"] == bundle), None)
        keys = b["products"] if b else []
        return lm.bundle_images(b) if b else [], " + ".join(rc_api.label(k) for k in keys) or bundle
    img = rc_api.image(product) if product else ""
    return [img] if img else [], rc_api.label(product) if product else ""


def _pdf_images(names):
    out = []
    for n in names[:3]:
        p = os.path.join(IMG_DIR, "pdf", n + ".jpg")
        if os.path.isfile(p):
            with open(p, "rb") as f:
                out.append(f.read())
    return out


def _clean_settings(data, current):
    s = dict(current)
    for key in ("auto_renew",):
        if key in data:
            if not isinstance(data[key], bool):
                raise ValueError("%s must be on or off." % key.replace("_", " ").capitalize())
            s[key] = data[key]
    for key, low, high in (("renew_days", 0, 30), ("monthly_limit", 0, 10000), ("low_balance", 0, 100000)):
        if key in data:
            try:
                value = float(data[key])
            except (TypeError, ValueError):
                raise ValueError("%s must be a number." % key.replace("_", " ").capitalize())
            if not low <= value <= high:
                raise ValueError("%s must be between %s and %s." % (key.replace("_", " ").capitalize(), low, high))
            s[key] = int(value) if key == "renew_days" else round(value, 2)
    if "alert_emails" in data:
        raw = data["alert_emails"]
        items = raw if isinstance(raw, list) else re.split(r"[,\s;]+", str(raw or ""))
        items = [i.strip() for i in items if i.strip()]
        if len(items) > 10 or any(not EMAIL_RE.match(i) or len(i) > 190 for i in items):
            raise ValueError("Enter up to 10 valid email addresses, separated by commas.")
        s["alert_emails"] = items
    if "business" in data:
        s["business"] = str(data["business"] or "").strip()[:100]
    return s


def _filter_dates(rows, args, key="at"):
    for arg, cmp in (("from", lambda a, b: a >= b), ("to", lambda a, b: a <= b)):
        value = args.get(arg)
        if value:
            day = st.valid_date(value)
            rows = [r for r in rows if cmp(_when(r[key])[:10], day)]
    return rows


def _search(rows, q, fields):
    terms = str(q or "").lower().split()
    if not terms:
        return rows
    return [r for r in rows if all(t in " ".join(str(r.get(f) or "") for f in fields).lower() for t in terms)]


def register(app, get_servers, current_user, tool_required, admin_required, audit):
    bp = Blueprint("license_manager", __name__)
    user = lambda: current_user()["username"]       # noqa: E731
    is_admin = lambda: current_user().get("role") == "admin"     # noqa: E731

    @bp.before_request
    @tool_required("licences")
    def allowed():
        return None

    @bp.errorhandler(ValueError)
    def bad(e):
        return jsonify(ok=False, error=str(e)), 400

    @bp.errorhandler(LookupError)
    def missing(e):
        return jsonify(ok=False, error=str(e)), 404

    @bp.errorhandler(lm.Refused)
    def refused(e):
        return jsonify(ok=False, error=str(e)), 409

    @bp.errorhandler(rc_api.ApiError)
    def provider(e):
        # 424, not 502: Cloudflare replaces 502/503/504 bodies with its own page, hiding the provider's message.
        return jsonify(ok=False, error=str(e), unknown=isinstance(e, rc_api.UnknownResult)), 424

    def _last_event(c):
        r = c.execute("""SELECT e.id, e.actor, e.kind, e.detail, l.product, l.bundle, l.ip FROM lm_events e
                         LEFT JOIN lm_licences l ON l.id=e.licence_id ORDER BY e.id DESC LIMIT 1""").fetchone()
        if not r:
            return None
        label = r["bundle"] or (rc_api.label(r["product"]) if r["product"] else "")
        return {"id": r["id"], "actor": r["actor"], "kind": r["kind"], "label": label, "ip": r["ip"] or ""}

    def _year_month(args, need_month=False):
        now = datetime.now(st.PKT)
        try:
            year = int(args.get("year") or now.year)
            month = int(args.get("month") or 0)
        except ValueError:
            raise ValueError("Choose a year and month.")
        if not 2000 <= year <= now.year or (need_month and not 1 <= month <= 12) or (year, month) > (now.year, now.month):
            raise ValueError("Choose a year and month up to now.")
        return year, month

    @bp.get("/api/lm/spend")
    def spend():
        """Per PKT month of one year: balance at the start, recharges, spend (all invoices) and balance at the end."""
        year, _ = _year_month(request.args)
        with st.db() as c:
            v = rc_spend.year_view(c, year)
        for m in v["months"]:
            m["amount"] = m["spend"]
        return jsonify(ok=True, total=v["spend"], **v)

    @bp.get("/api/lm/spend/month")
    def spend_month():
        """One month, day by day: only the days with a recharge or a payment."""
        year, month = _year_month(request.args, need_month=True)
        with st.db() as c:
            return jsonify(ok=True, **rc_spend.month_view(c, year, month))

    @bp.get("/api/lm/state")
    def state():
        # fresh provider data without a button; runs in the background. The page's 1-second poll sends live=1
        # (licence list only); opening the page reads balance, level and bundles too.
        lm.sync_if_stale(full=not request.args.get("live"))
        p = st.prefs(user())
        with st.db() as c:
            rows = lm.licences(c, get_servers(), p["reminder_days"])
            s = _public_settings(c)
            if not is_admin():
                s = {k: s[k] for k in ("auto_renew", "renew_days", "has_token")}
            data = dict(
                ok=True, admin=is_admin(), prefs=p, settings=s, licences=rows, balance=st.balance(c),
                month_spend=st.month_spend(c), level=st.meta_get(c, "level", ""),
                bundles=[dict(b, images=lm.bundle_images(b), product_labels=[rc_api.label(k) for k in b["products"]])
                         for b in lm.bundles(c)],
                last_sync=st.meta_get(c, "last_sync"), token_ok=st.meta_get(c, "token_ok"),
                catalog=[{"key": k, "label": v[0], "price": v[1], "image": rc_api.image(k)} for k, v in rc_api.CATALOG.items()],
                commands=rc_commands.groups(rc_api.image),
                core_choices=list(rc_api.CORE_CHOICES), periods=list(rc_api.BILLING_CYCLES),
                # every user the admin granted this tool may order, renew and manage licences (shared data);
                # token, automation settings and deleting history stay with admins
                can_act=True, user=user(), last_event=_last_event(c))
        live = [r for r in rows if r["status"] not in ("cancelled", "missing")]
        data["stats"] = {
            "active": sum(r["status"] in ("active", "expiring") for r in rows),
            "expiring": sum(r["status"] == "expiring" for r in rows),
            "expired": sum(r["status"] == "expired" for r in rows),
            "auto": sum(bool(r["auto_renew_on"]) for r in rows),
            "monthly": round(sum(r["price"] or 0 for r in live if not r["cancel_at_end"]), 2),
            "due_30": round(sum(r["price"] or 0 for r in live if r["remaining_days"] is not None and r["remaining_days"] <= 30
                                and not r["cancel_at_end"]), 2),
        }
        return jsonify(data)

    @bp.post("/api/lm/settings")
    @admin_required
    def save_settings():
        data = request.get_json() or {}
        with st.db() as c:
            s = _clean_settings(data, st.settings(c))
            st.meta_set(c, "settings", s)
            if data.get("clear_token"):
                st.set_token(c, "")
            elif data.get("token"):
                tok = str(data["token"]).strip()
                if len(tok) > 300 or not re.fullmatch(r"[A-Za-z0-9_\-]{8,300}", tok):
                    raise ValueError("That does not look like a reseller token.")
                st.set_token(c, tok)
                st.meta_set(c, "token_ok", None)
            out = _public_settings(c)
        audit("licences", "license manager settings", "token %s" % ("removed" if data.get("clear_token") else "changed" if data.get("token") else "kept"))
        return jsonify(ok=True, settings=out)

    @bp.post("/api/lm/prefs")
    def save_prefs():
        return jsonify(ok=True, prefs=st.save_prefs(user(), request.get_json() or {}))

    @bp.post("/api/lm/test")
    @admin_required
    def test():
        found = lm.test_connection(user())
        audit("licences", "test reseller token", "%d bundle(s)" % len(found))
        return jsonify(ok=True, bundles=found)

    @bp.get("/api/lm/account_status")
    def account_status():
        """Live from the provider: status.php, balance and level (nothing here is cached)."""
        with st.db() as c:
            cl = lm.client(c)
        out = {}
        for name, fn in (("status", cl.status), ("balance", cl.balance), ("level", cl.level)):
            try:
                out[name] = fn()
            except rc_api.ApiError as e:
                out[name + "_error"] = str(e)
        # The live sync reads balance and level every second, so the provider sometimes skips an extra call made at
        # the same moment. A value that sync read less than 2 minutes ago is used then, and labelled as such.
        with st.db() as c:
            bal, level, last = st.balance(c), st.meta_get(c, "level", ""), st.meta_get(c, "last_sync") or {}
        fresh = last.get("ok") and st.now() - int(last.get("at") or 0) <= 120
        if "balance" not in out and fresh and bal.get("value") is not None:
            out["balance"], out["balance_source"] = bal["value"], "last sync"
            out.pop("balance_error", None)
        if "level" not in out and fresh and level:
            out["level"], out["level_source"] = level, "last sync"
            out.pop("level_error", None)
        if "status" not in out and "balance" not in out:
            raise rc_api.ApiError(out.get("status_error") or "The provider did not answer.")
        if "status" not in out:
            # status.php (named in the provider's WHMCS addon) answered 404 on 2026-11-15. The account API
            # still accepting the token and returning balance and level is the live sign the account is active.
            out["status"] = "Active - the reseller API accepts the token and returns balance and level"
            out["status_source"] = "derived"
        out["checked_at"] = st.now()
        return jsonify(ok=True, **out)

    @bp.post("/api/lm/sync")
    def do_sync():
        res = lm.sync(user())
        audit("licences", "sync licences from panel", "%d listed, %d new" % (res["count"], len(res["new"])))
        return jsonify(ok=True, **res)

    @bp.post("/api/lm/bundles")
    def reload_bundles():
        found = lm.refresh_bundles()
        return jsonify(ok=True, bundles=[dict(b, images=lm.bundle_images(b), product_labels=[rc_api.label(k) for k in b["products"]])
                                         for b in found])

    @bp.post("/api/lm/licence")
    def add_licence():
        lid = lm.save_licence(user(), request.get_json() or {})
        audit("licences", "add licence by hand", str(lid))
        return jsonify(ok=True, id=lid)

    @bp.post("/api/lm/licence/<int:lid>")
    def edit_licence(lid):
        lm.save_licence(user(), request.get_json() or {}, lid)
        audit("licences", "edit licence", str(lid))
        return jsonify(ok=True)

    @bp.post("/api/lm/licence/<int:lid>/delete")
    def remove_licence(lid):
        lm.delete_licence(lid, user())
        audit("licences", "remove licence from tool", str(lid))
        return jsonify(ok=True)

    @bp.post("/api/lm/licence/<int:lid>/<action>")
    def act(lid, action):
        data = request.get_json() or {}
        if action == "autorenew":
            lm.set_auto_renew(lid, user(), bool(data.get("on")))
            res = {}
        elif action == "cancel":
            lm.cancel(lid, user(), bool(data.get("undo")))
            res = {}
        elif action == "clear":
            lm.clear_pending(lid, user())
            res = {}
        elif action == "renew":
            res = lm.renew(lid, user(), months=data.get("months", 1))
        elif action == "ip":
            res = lm.change_ip(lid, user(), data.get("new_ip"))
        elif action == "core":
            res = lm.change_core(lid, user(), data.get("core"))
        else:
            raise LookupError("Unknown action.")
        audit("licences", "licence " + action, str(lid))
        return jsonify(ok=True, **res)

    @bp.post("/api/lm/buy")
    def buy():
        data = request.get_json() or {}
        res = lm.buy(user(), data.get("ip"), str(data.get("product") or ""), str(data.get("bundle") or ""), bool(data.get("auto_renew")),
                     months=data.get("months", 1))
        audit("licences", "order licence", "%s %s" % (data.get("bundle") or data.get("product"), data.get("ip")))
        return jsonify(ok=True, **res)

    def _events(args):
        with st.db() as c:
            q = "SELECT e.*, l.product, l.ip, l.bundle FROM lm_events e LEFT JOIN lm_licences l ON l.id=e.licence_id"
            params = []
            if args.get("licence"):
                q += " WHERE e.licence_id=?"
                params.append(int(args["licence"]))
            rows = [dict(r) for r in c.execute(q + " ORDER BY e.id DESC LIMIT 5000", params)]
        for r in rows:
            r["when"] = _when(r["at"])
            r["label"] = (r["bundle"] + " (bundle)") if r["bundle"] else rc_api.label(r["product"]) if r["product"] else ""
        rows = _filter_dates(rows, args)
        return _search(rows, args.get("q"), ("when", "label", "ip", "kind", "detail", "actor"))

    def _invoices(args):
        """Invoices for charges (orders, renewals) and for balance recharges, newest first. Each row has its PDF link."""
        with st.db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM lm_invoices ORDER BY id DESC")]
            for r in rows:
                r["images"], r["product_text"] = _item(c, r["product"], r["bundle"])
                r["pdf"] = "/api/lm/invoices/%d/pdf" % r["id"]
            for r in st.recharges(c):
                rows.append(dict(r, images=[], product_text="", pdf="/api/lm/recharges/%d/pdf" % r["id"]))
        rows.sort(key=lambda r: r["at"], reverse=True)
        for r in rows:
            r["when"] = _when(r["at"])
            r["kind_label"] = KIND_LABELS.get(r["kind"], r["kind"])
        if args.get("kind"):
            rows = [r for r in rows if r["kind"] == args["kind"]]
        rows = _filter_dates(rows, args)
        return _search(rows, args.get("q"), ("number", "when", "description", "ip", "bundle", "product", "reference", "actor"))

    def _ledger(args):
        with st.db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM lm_ledger ORDER BY id DESC LIMIT 5000")]
        for r in rows:
            r["when"] = _when(r["at"])
        if args.get("kind"):
            rows = [r for r in rows if r["kind"] == args["kind"]]
        rows = _filter_dates(rows, args)
        return _search(rows, args.get("q"), ("when", "kind", "note", "actor"))

    @bp.get("/api/lm/history")
    def history():
        return jsonify(ok=True, rows=_events(request.args)[:1000])

    @bp.post("/api/lm/history/delete")
    @admin_required
    def history_delete():
        eid = (request.get_json(silent=True) or {}).get("id")
        if not isinstance(eid, int) or isinstance(eid, bool):
            raise ValueError("Choose a history row.")
        with st.db() as c:
            if not st.delete_event(c, eid):
                raise LookupError("That history row no longer exists.")
        audit("licences", "delete history row", str(eid))
        return jsonify(ok=True)

    @bp.post("/api/lm/history/clear")
    @admin_required
    def history_clear():
        with st.db() as c:
            n = st.clear_events(c)
        audit("licences", "clear licence history", "%d row(s)" % n)
        return jsonify(ok=True, removed=n)

    @bp.get("/api/lm/invoices")
    def invoices():
        return jsonify(ok=True, rows=_invoices(request.args))

    @bp.get("/api/lm/ledger")
    def ledger():
        return jsonify(ok=True, rows=_ledger(request.args)[:1000])

    @bp.get("/api/lm/invoices/<int:iid>/pdf")
    def invoice_pdf(iid):
        with st.db() as c:
            r = c.execute("SELECT * FROM lm_invoices WHERE id=?", (iid,)).fetchone()
            business = st.settings(c)["business"]
            if not r:
                raise LookupError("Invoice not found.")
            r = dict(r)
            images, product_text = _item(c, r["product"], r["bundle"])
        if r["period_from"]:
            period = "Period %s to %s" % (r["period_from"], r["period_to"])
        else:
            period = "Paid until %s" % r["period_to"] if r["period_to"] else ""
        detail = " | ".join(x for x in ("Product: " + product_text if product_text else "", r["ip"] and "IP " + r["ip"],
                                        period) if x)
        pdf = rc_pdf.invoice({
            "number": r["number"], "issued": _when(r["at"]) + " PKT", "status": "Paid",
            "kind_label": KIND_LABELS.get(r["kind"], r["kind"]), "items": [(r["description"], detail, r["amount"])],
            "total": r["amount"], "balance_before": r["balance_before"], "balance_after": r["balance_after"],
            "reference": r["reference"], "note": r["note"]}, business, _pdf_images(images))
        audit("licences", "download invoice", r["number"])
        return Response(pdf, mimetype="application/pdf",
                        headers={"Content-Disposition": "attachment; filename=%s.pdf" % r["number"]})

    @bp.get("/api/lm/recharges/<int:lid>/pdf")
    def recharge_pdf(lid):
        with st.db() as c:
            r = st.recharge(c, lid)
            business = st.settings(c)["business"]
        if not r:
            raise LookupError("Recharge not found.")
        pdf = rc_pdf.invoice({
            "number": r["number"], "issued": _when(r["at"]) + " PKT", "status": "Paid", "kind_label": "Balance recharge",
            "items": [("Balance recharge", "Reseller account balance | Added in the reseller panel", r["amount"])],
            "total": r["amount"], "balance_before": r["balance_before"], "balance_after": r["balance_after"],
            "reference": r["reference"]}, business)
        audit("licences", "download invoice", r["number"])
        return Response(pdf, mimetype="application/pdf",
                        headers={"Content-Disposition": "attachment; filename=%s.pdf" % r["number"]})

    @bp.get("/api/lm/export")
    def export():
        what = request.args.get("what")
        if what == "licences":
            p = st.prefs(user())
            with st.db() as c:
                rows = lm.licences(c, get_servers(), p["reminder_days"])
            ids = {i for i in (request.args.get("ids") or "").split(",") if i}
            if ids:
                rows = [r for r in rows if str(r["id"]) in ids]
            fields = ["id", "label", "product", "bundle", "ip", "server_name", "status", "expires_on", "expiry_confirmed",
                      "remaining_days", "price", "auto_renew", "auto_renew_on", "cancel_at_end", "cancelled_on", "source", "note"]
        elif what == "invoices":
            rows = _invoices(request.args)
            fields = ["number", "when", "kind", "description", "product", "bundle", "ip", "period_from", "period_to",
                      "amount", "balance_before", "balance_after", "reference", "actor", "note"]
        elif what == "ledger":
            rows = _ledger(request.args)
            fields = ["when", "kind", "amount", "balance_after", "note", "licence_id", "invoice_id", "actor"]
        elif what == "history":
            rows = _events(request.args)
            fields = ["when", "label", "ip", "kind", "detail", "amount", "actor"]
        else:
            raise ValueError("Choose what to export.")
        audit("licences", "export " + what, "%d row(s)" % len(rows))
        return _csv(rows, fields, "license-manager-" + what)

    @bp.get("/api/lm/reminders")
    def reminders():
        p = st.prefs(user())
        if not p["notifications"]:
            return jsonify(ok=True, rows=[], prefs=p)
        with st.db() as c:
            rows = lm.licences(c, get_servers(), p["reminder_days"])
            hidden = {r["licence_id"]: r for r in c.execute("SELECT * FROM lm_snooze WHERE username=?", (user(),))}
        out = []
        for r in rows:
            if not lm.needs_reminder(r):
                continue
            h = hidden.get(r["id"])
            if h and h["until_at"] > st.now() and h["fingerprint"] == "%s:%s" % (r["expires_on"], r["status"]):
                continue
            out.append(r)
        return jsonify(ok=True, rows=out, prefs=p)

    @bp.post("/api/lm/snooze")
    def snooze():
        lid = int((request.get_json() or {}).get("id") or 0)
        p = st.prefs(user())
        with st.db() as c:
            row = next((r for r in lm.licences(c, get_servers(), p["reminder_days"]) if r["id"] == lid), None)
            if not row:
                raise LookupError("Licence not found.")
            c.execute("INSERT OR REPLACE INTO lm_snooze VALUES (?,?,?,?)",
                      (user(), lid, st.now() + 86400, "%s:%s" % (row["expires_on"], row["status"])))
        return jsonify(ok=True)

    app.register_blueprint(bp)
