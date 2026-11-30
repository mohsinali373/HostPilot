"""License Manager: the reseller licences you own (ResellerCenter / License.Cheap).

Money rules:
- Every paid call goes through one lock; an auto-renew is reserved per (licence, expiry) first, so it can
  never run twice for the same period, even after a restart.
- A call with no answer is never retried; the licence is marked "check the panel" until a sync or an admin clears it.
- "Cancel" never calls the provider: it stops renewals and the licence ends at its paid-until date.
Data rules:
- The provider is the source of truth. A sync (every second, backing off when the provider fails) reads the licence
  list; the balance, the level and the bundles are read once a minute, and at once after any action or page open.
  New licences are imported; renewals and orders made in the panel
  are written as "detected" invoices; every balance change is written to the balance history.
"""
import logging
import threading
import time
from contextlib import contextmanager
from datetime import date

import mail_relay
import rc_api
import rc_store as st

log = logging.getLogger(__name__)
_money_lock = threading.Lock()
_money_gen = [0]              # bumped when a money action starts and ends; a sync that overlapped one skips the balance
_sync_lock = threading.Lock()
_started = False
SYNC_EVERY = 15 * 60          # fallback inside tick() if the live loop has stopped
LIVE_SYNC_SECONDS = 1         # the user's choice: read the reseller account every second
LIVE_BACKOFF_MAX = 120        # after failures the gap doubles up to this, so a provider outage is not hammered
PAGE_SYNC_AFTER = 1           # opening the page re-reads data older than this (seconds)
# Balance, level and bundles are read at most once a minute by the live loop (the provider answers HTTP 404
# when they are asked every second). Opening the page, the Sync button and every order / renewal / IP or core
# change read them at once. After a failed read the gap doubles up to EXTRA_BACKOFF_MAX.
EXTRA_EVERY = 60
EXTRA_BACKOFF_MAX = 600
_extra = {"next": 0.0, "gap": EXTRA_EVERY, "want": False}
TICK_SECONDS = 300
AUTO_GRACE_DAYS = 7          # an expired licence may still be auto-renewed for this many days


class Refused(Exception):
    """A rule of ours stopped the action (not the provider). str() is safe to show."""


# ---- reading ----------------------------------------------------------------------------------
# This account's bundles as the reseller panel's "Bundle list" showed them on 2026-11-14. Used only until
# bundle.php has been read once; after that the provider's list (even an empty one) is what is shown.
BUNDLE_SEED = [
    {"name": "RWS-KYLN-95437", "products": ["cpaneldedicated", "litespeed", "cloudlinux"], "monthly": 9.60},
    {"name": "SZE-IPTN-60787", "products": ["cpaneldedicated", "cloudlinux"], "monthly": 7.20},
    {"name": "WFS-WRML-44648", "products": ["litespeed", "cloudlinux"], "monthly": 7.20},
    {"name": "FBI-IMZR-12082", "products": ["cpaneldedicated", "litespeed"], "monthly": 6.80},
]


def bundles(c):
    return st.meta_get(c, "bundles", BUNDLE_SEED)


def _store_bundles(c, found):
    """Save the provider's bundle list exactly (bundles removed in the panel disappear here too).
    A price the provider leaves out is taken from the last known list."""
    known = {b["name"]: b for b in bundles(c) + BUNDLE_SEED}
    out = []
    for b in found:
        old = known.get(b["name"], {})
        out.append({"name": b["name"], "products": b["products"] or old.get("products", []),
                    "monthly": b["monthly"] if b["monthly"] is not None else old.get("monthly")})
    st.meta_set(c, "bundles", out)
    return out


def _included_host(c, ip, product, bundle_list, listed=()):
    """Product key of the cPanel licence on this IP that gives `product` for free ('' when it is a paid one).
    `listed` = the provider rows of the sync in progress, so a cPanel found in the same list counts too."""
    if product not in rc_api.INCLUDED_WITH_CPANEL:
        return ""
    on_ip = [dict(r) for r in c.execute("SELECT product, bundle FROM lm_licences WHERE ip=? AND cancelled_on IS NULL AND missing=0",
                                         (ip,))]
    on_ip += [r for r in listed if r["ip"] == ip]
    keys = set()
    for r in on_ip:
        keys.add(r["product"])
        b = next((x for x in bundle_list if x["name"] == r.get("bundle")), None) if r.get("bundle") else None
        keys.update(b["products"] if b else [])
    return next((k for k in rc_api.CPANEL_PRODUCTS if k in keys), "")


def _refuse_if_included(lic):
    if lic.get("included_with"):
        raise Refused("%s comes free with the %s licence on %s and renews with it. There is nothing to pay or change here."
                      % (rc_api.label(lic["product"]), rc_api.label(lic["included_with"]), lic["ip"]))


def needs_reminder(r):
    """An expiring or expired licence the admin has to act on (free cPanel add-ons follow their cPanel)."""
    return r["status"] in ("expiring", "expired") and not r["cancel_at_end"] and not r["included_with"]


def price_of(row, bundle_list):
    if dict(row).get("included_with"):
        return 0.0
    if row["bundle"]:
        b = next((b for b in bundle_list if b["name"] == row["bundle"]), None)
        return b["monthly"] if b else None
    item = rc_api.CATALOG.get(row["product"])
    return item[1] if item else None


def bundle_images(b):
    return list(dict.fromkeys(rc_api.image(k) for k in b.get("products", []) if rc_api.image(k)))


def _host(server):
    h = str(server.get("host") or "").strip().lower()
    for p in ("https://", "http://"):
        h = h.removeprefix(p)
    return h.split("/")[0].split(":")[0]


def materialize(row, s, bundle_list, servers, reminder_days=5):
    r = dict(row)
    r["label"] = r["bundle"] + " (bundle)" if r["bundle"] else rc_api.label(r["product"])
    r["product_label"] = rc_api.label(r["product"])
    r["price"] = price_of(row, bundle_list)
    b = next((x for x in bundle_list if x["name"] == r["bundle"]), None) if r["bundle"] else None
    r["images"] = bundle_images(b) if b else [i for i in [rc_api.image(r["product"])] if i]
    r["commands"] = rc_api.commands(r["product"])
    r["can_core"] = r["product"] in rc_api.CORE_PRODUCTS and not r["bundle"]
    r["server_name"] = next((sv.get("name") for sv in servers if _host(sv) == r["ip"]), "")
    r["remaining_days"] = (date.fromisoformat(r["expires_on"]) - st.today()).days if r["expires_on"] else None
    if r["cancelled_on"]:
        status = "cancelled"
    elif r["missing"]:
        status = "missing"
    elif r["remaining_days"] is None:
        status = "unknown"
    elif r["remaining_days"] < 0:
        status = "expired"
    elif r["remaining_days"] <= reminder_days:
        status = "expiring"
    else:
        status = "active"
    r["status"] = status
    r["included_label"] = "Free with " + rc_api.label(r["included_with"]) if r["included_with"] else ""
    r["auto_renew_on"] = None
    if (r["auto_renew"] and not r["included_with"] and not r["cancel_at_end"] and r["expires_on"]
            and status not in ("cancelled", "missing")):
        r["auto_renew_on"] = date.fromordinal(date.fromisoformat(r["expires_on"]).toordinal() - s["renew_days"]).isoformat()
    return r


def licences(c, servers, reminder_days=5):
    s, b = st.settings(c), bundles(c)
    rows = c.execute("SELECT * FROM lm_licences ORDER BY expires_on IS NULL, expires_on, product").fetchall()
    return [materialize(r, s, b, servers, reminder_days) for r in rows]


def get_licence(c, lid):
    row = c.execute("SELECT * FROM lm_licences WHERE id=?", (int(lid),)).fetchone()
    if not row:
        raise LookupError("Licence not found.")
    return dict(row)


# ---- provider sync ------------------------------------------------------------------------------
def client(c):
    return rc_api.Client(st.token(c))


def test_connection(actor):
    with st.db() as c:
        cl = client(c)
    found = cl.bundles()
    with st.db() as c:
        kept = _store_bundles(c, found)
        st.meta_set(c, "token_ok", {"at": st.now(), "bundles": len(found)})
        st.event(c, None, actor, "connection test", "Token accepted; %d bundle(s) read." % len(found))
    return kept


def refresh_bundles():
    with st.db() as c:
        cl = client(c)
    found = cl.bundles()
    with st.db() as c:
        return _store_bundles(c, found)


def _months_between(old, new):
    return max(1, round((date.fromisoformat(new) - date.fromisoformat(old)).days / 30.4))


def _detected_invoice(c, actor, lic, kind, old_exp, new_exp, bundle_list):
    """An order or renewal made in the reseller panel. Amount = price list x months; marked as detected.
    A licence found in the panel without a known start counts as 1 month ending on its expiry date."""
    price = price_of(lic, bundle_list)
    if price is None:
        return None
    if kind == "purchase" and not old_exp and new_exp:
        old_exp = st.sub_month(date.fromisoformat(new_exp)).isoformat()
    months = _months_between(old_exp, new_exp) if old_exp and new_exp else 1
    what = lic["bundle"] or rc_api.label(lic["product"])
    desc = ("Renewal - %s (%d month%s)" if kind == "renewal" else "New licence - %s (%d month%s)") % (what, months, "" if months == 1 else "s")
    st.add_invoice(c, actor, kind, desc, round(price * months, 2), lic, (old_exp, new_exp), st.PANEL_REF,
                   "Detected by the automatic sync; amount from the price list.", ledger=False)
    return round(price * months, 2)


def _backfill_imports(c, actor, bundle_list):
    """Licences imported before invoices were written for them get their invoice and history amount once."""
    if st.meta_get(c, "import_invoices_done", False):
        return
    for lic in c.execute("SELECT * FROM lm_licences WHERE source='panel'").fetchall():
        lic = dict(lic)
        if lic["included_with"] or c.execute("SELECT 1 FROM lm_invoices WHERE licence_id=?", (lic["id"],)).fetchone():
            continue
        amount = _detected_invoice(c, actor, lic, "purchase", None, lic["expires_on"], bundle_list)
        if amount is not None:
            c.execute("UPDATE lm_events SET amount=? WHERE licence_id=? AND kind='imported from panel' AND amount IS NULL",
                      (-amount, lic["id"]))
    st.meta_set(c, "import_invoices_done", True)


def _fix_included_addons(c, actor, bundle_list):
    """Once: free cPanel add-ons imported before they were recognised lose the invoices the sync wrote for them.
    An add-on with an invoice made here (bought through this tool) stays a paid licence."""
    if st.meta_get(c, "included_addons_fixed", False):
        return
    marks = ",".join("?" * len(rc_api.INCLUDED_WITH_CPANEL))
    for lic in c.execute("SELECT * FROM lm_licences WHERE included_with='' AND cancelled_on IS NULL AND product IN (%s)" % marks,
                         sorted(rc_api.INCLUDED_WITH_CPANEL)).fetchall():
        if c.execute("SELECT 1 FROM lm_invoices WHERE licence_id=? AND reference<>?", (lic["id"], st.PANEL_REF)).fetchone():
            continue
        host = _included_host(c, lic["ip"], lic["product"], bundle_list)
        if not host:
            continue
        wrong = [r[0] for r in c.execute("SELECT id FROM lm_invoices WHERE licence_id=? AND reference=?", (lic["id"], st.PANEL_REF))]
        c.executemany("UPDATE lm_ledger SET invoice_id=NULL WHERE invoice_id=?", [(i,) for i in wrong])
        c.executemany("DELETE FROM lm_invoices WHERE id=?", [(i,) for i in wrong])
        c.execute("UPDATE lm_events SET amount=NULL WHERE licence_id=? AND kind='imported from panel'", (lic["id"],))
        c.execute("UPDATE lm_licences SET included_with=?, auto_renew=0, updated_at=? WHERE id=?", (host, st.now(), lic["id"]))
        st.event(c, lic["id"], actor, "marked free with cPanel",
                 "Comes free with %s; %d wrong invoice(s) removed." % (rc_api.label(host), len(wrong)))
    st.meta_set(c, "included_addons_fixed", True)


def _extras_due(full):
    """True when this sync should also read bundles, balance and level; a waiting full-read request is then served."""
    if not (full or _extra["want"] or time.time() >= _extra["next"]):
        return False
    _extra["want"] = False
    return True


def _extras_done(failed):
    _extra["gap"] = min(EXTRA_BACKOFF_MAX, _extra["gap"] * 2) if failed else EXTRA_EVERY
    _extra["next"] = time.time() + _extra["gap"]


def sync(actor, full=True):
    """Read the provider: licences, balance, level, bundles. Nothing is changed when the licence list
    cannot be read completely. full=False (the live loop) reads balance, level and bundles only when due."""
    with st.db() as c:
        cl = client(c)
    data = cl.licence_list()
    rows = data["rows"]
    if data["total"] and not rows:
        raise rc_api.ApiError("The provider list said %d licence(s) but none could be read. Nothing was changed." % data["total"])
    if data["total"] is not None and data["total"] != len(rows):
        raise rc_api.ApiError("The provider list said %d licence(s) but %d were readable. Nothing was changed."
                              % (data["total"], len(rows)))
    gen = _money_gen[0]
    extra = {}
    if _extras_due(full):
        failed = False
        for name, fn in (("bundles", cl.bundles), ("balance", cl.balance), ("level", cl.level)):
            try:
                extra[name] = fn()
            except rc_api.ApiError as e:
                failed = True
                log.warning("License Manager could not read %s: %s", name, e)
        _extras_done(failed)
    new, changed = [], 0
    with st.db() as c:
        if "bundles" in extra:
            _store_bundles(c, extra["bundles"])
        blist = bundles(c)
        first_inv = c.execute("SELECT COALESCE(MAX(id),0) FROM lm_invoices").fetchone()[0]
        seen = set()
        for item in rows:
            old = c.execute("SELECT * FROM lm_licences WHERE product=? AND ip=?", (item["product"], item["ip"])).fetchone()
            if not old:
                new.append(item)
                host = _included_host(c, item["ip"], item["product"], blist, rows)
                lid = c.execute("""INSERT INTO lm_licences(product,ip,bundle,expires_on,expiry_confirmed,source,first_seen,updated_at,
                                   seen_at,included_with) VALUES (?,?,?,?,1,'panel',?,?,?,?)""",
                                (item["product"], item["ip"], item["bundle"], item["expires_on"], st.now(), st.now(), st.now(),
                                 host)).lastrowid
                seen.add(lid)
                detail = "Expires %s" % (item["expires_on"] or item["raw_expire"])
                if host:
                    st.event(c, lid, actor, "imported from panel", detail + ". Free with " + rc_api.label(host))
                    continue
                amount = _detected_invoice(c, actor, get_licence(c, lid), "purchase", None, item["expires_on"], blist)
                st.event(c, lid, actor, "imported from panel", detail, -amount if amount is not None else None)
                continue
            seen.add(old["id"])
            moved = item["expires_on"] and item["expires_on"] != old["expires_on"]
            if moved:
                st.event(c, old["id"], actor, "expiry updated from panel", "%s -> %s" % (old["expires_on"], item["expires_on"]))
                changed += 1
                # A renewal this tool made is waiting for confirmation (expiry_confirmed=0): no second invoice.
                # A free cPanel add-on renews with its cPanel: no invoice.
                if (old["expiry_confirmed"] and not old["included_with"] and old["expires_on"]
                        and item["expires_on"] > old["expires_on"]):
                    _detected_invoice(c, actor, dict(old), "renewal", old["expires_on"], item["expires_on"], blist)
            c.execute("""UPDATE lm_licences SET expires_on=COALESCE(?,expires_on), expiry_confirmed=1, bundle=?, source='panel',
                         seen_at=?, missing=0, pending=CASE WHEN ? THEN '' ELSE pending END, updated_at=? WHERE id=?""",
                      (item["expires_on"], item["bundle"] or old["bundle"], st.now(), 1 if moved else 0, st.now(), old["id"]))
        for old in c.execute("SELECT id,missing FROM lm_licences WHERE source='panel' AND cancelled_on IS NULL").fetchall():
            if old["id"] not in seen and not old["missing"]:
                c.execute("UPDATE lm_licences SET missing=1, updated_at=? WHERE id=?", (st.now(), old["id"]))
                st.event(c, old["id"], actor, "not in panel list", "The provider list no longer shows this licence.")
        if "balance" in extra and (gen != _money_gen[0] or _money_lock.locked()):
            del extra["balance"]
            _extra["want"] = True       # read again on the next sync, after the order
        if "balance" in extra:
            detected = [r[0] for r in c.execute("SELECT id FROM lm_invoices WHERE id>? AND reference=?",
                                                 (first_inv, st.PANEL_REF))]
            st.sync_balance(c, extra["balance"], actor, detected)
        if extra.get("level"):
            st.meta_set(c, "level", extra["level"])
        _backfill_imports(c, actor, blist)
        _fix_included_addons(c, actor, blist)
        st.meta_set(c, "synced_once", True)
        st.meta_set(c, "last_sync", {"at": st.now(), "ok": True, "count": len(rows), "new": len(new), "changed": changed,
                                     "balance": "balance" in extra})
    return {"count": len(rows), "new": new, "changed": changed}


def safe_sync(actor="automatic", full=True):
    """Sync unless one is already running (then None); a failure is recorded, never raised (then False).
    A full sync that finds one running asks the next sync to read balance, level and bundles."""
    if not _sync_lock.acquire(blocking=False):
        if full:
            _extra["want"] = True
        return None
    try:
        with st.db() as c:
            if not st.token(c):
                return False
            st.meta_set(c, "last_auto_sync", st.now())
        sync(actor, full)
        return True
    except Exception as e:      # noqa - background work must not break the page
        with st.db() as c:
            st.meta_set(c, "last_sync", {"at": st.now(), "ok": False, "error": str(e)[:200]})
        log.warning("License Manager sync failed: %s", type(e).__name__)
        return False
    finally:
        _sync_lock.release()


def sync_if_stale(max_age=PAGE_SYNC_AFTER, full=True):
    """Called when the page loads (full) or polls (not full): refresh in the background when the data is
    older than max_age."""
    with st.db() as c:
        last = st.meta_get(c, "last_auto_sync", 0)
    if time.time() - last >= max_age:
        threading.Thread(target=safe_sync, args=("automatic", full), name="license-manager-sync", daemon=True).start()
    elif full:
        _extra["want"] = True


# ---- money actions ----------------------------------------------------------------------------
def _check_ready(c, lic=None):
    if not st.token(c):
        raise Refused("No reseller token is saved. Add it in Settings first.")
    if lic and lic["pending"]:
        raise Refused("The last order for this licence got no answer. Check the panel, then press Clear on this licence.")


@contextmanager
def _money():
    """One order / renewal / IP or core change at a time. The provider's balance read by a sync that ran
    during one is not applied (it could be from before or after the charge); the sync right after applies it."""
    with _money_lock:
        _money_gen[0] += 1
        try:
            yield
        finally:
            _money_gen[0] += 1


def renew(lid, actor, auto=False, months=1):
    months = rc_api.valid_months(months)
    with _money():
        with st.db() as c:
            lic = get_licence(c, lid)
            _refuse_if_included(lic)
            _check_ready(c, lic)
            if lic["cancelled_on"]:
                raise Refused("This licence is cancelled.")
            price = price_of(lic, bundles(c))
            if price is None:
                raise Refused("No price is known for this licence.")
            price = round(price * months, 2)
            target = lic["expires_on"] or "none"
            if auto:
                c.execute("BEGIN IMMEDIATE")
                if c.execute("SELECT 1 FROM lm_attempts WHERE licence_id=? AND target=?", (lid, target)).fetchone():
                    return {"skipped": True}
                c.execute("INSERT INTO lm_attempts VALUES (?,?,?,?)", (lid, target, st.now(), "started"))
            cl = client(c)
        try:
            msg = cl.renew_bundle(lic["bundle"], lic["ip"], months) if lic["bundle"] else cl.renew(lic["product"], lic["ip"], months)
        except rc_api.UnknownResult as e:
            with st.db() as c:
                c.execute("UPDATE lm_licences SET pending=?, updated_at=? WHERE id=?", (str(e), st.now(), lid))
                c.execute("UPDATE lm_attempts SET result='unknown' WHERE licence_id=? AND target=?", (lid, target))
                st.event(c, lid, actor, "renew - no answer", str(e))
            raise
        except rc_api.ApiError as e:
            with st.db() as c:
                c.execute("UPDATE lm_attempts SET result='failed' WHERE licence_id=? AND target=?", (lid, target))
                st.event(c, lid, actor, "renew failed", str(e))
            raise
        start = max(date.fromisoformat(lic["expires_on"]), st.today()) if lic["expires_on"] else st.today()
        end = st.add_months(start, months)
        with st.db() as c:
            inv = st.add_invoice(c, actor, "renewal", "Renewal - %s (%s)" % (lic["bundle"] or rc_api.label(lic["product"]), _period(months)),
                                 price, lic, (start.isoformat(), end.isoformat()), msg, "Automatic renewal" if auto else "")
            c.execute("UPDATE lm_licences SET expires_on=?, expiry_confirmed=0, updated_at=? WHERE id=?", (end.isoformat(), st.now(), lid))
            c.execute("UPDATE lm_attempts SET result='done' WHERE licence_id=? AND target=?", (lid, target))
            st.event(c, lid, actor, "renewed" + (" (auto)" if auto else ""), msg, -price)
    safe_sync(actor)
    return {"invoice_id": inv, "message": msg, "price": price}


def _period(months):
    return "1 month" if months == 1 else "%d months" % months


def buy(actor, ip, product="", bundle="", auto_renew=False, months=1):
    ip = rc_api.valid_ip(ip)
    months = rc_api.valid_months(months)
    with _money():
        with st.db() as c:
            _check_ready(c)
            blist = bundles(c)
            if bundle:
                b = next((x for x in blist if x["name"] == bundle), None)
                if not b:
                    raise Refused("Unknown bundle. Open Buy Licence again to reload your bundles.")
                key, price = (b["products"][0] if b["products"] else "bundle"), b["monthly"]
            else:
                if product not in rc_api.CATALOG:
                    raise Refused("Choose a product from the list.")
                host = _included_host(c, ip, product, blist)
                if host:
                    raise Refused("%s already comes free with the %s licence on %s. Nothing was ordered."
                                  % (rc_api.label(product), rc_api.label(host), ip))
                key, price = product, price_of({"bundle": "", "product": product}, blist)
            if price is None:
                raise Refused("No price is known for this item.")
            price = round(price * months, 2)
            if c.execute("SELECT 1 FROM lm_licences WHERE product=? AND ip=? AND cancelled_on IS NULL", (key, ip)).fetchone():
                raise Refused("This product is already registered on %s in the tool." % ip)
            what = bundle or rc_api.label(product)
            cl = client(c)
        try:
            msg = cl.register_bundle(bundle, ip, months) if bundle else cl.register(product, ip, months)
        except rc_api.UnknownResult as e:
            with st.db() as c:
                st.event(c, None, actor, "order - no answer", "%s on %s: %s" % (what, ip, e))
            raise
        except rc_api.ApiError as e:
            with st.db() as c:
                st.event(c, None, actor, "order failed", "%s on %s: %s" % (what, ip, e))
            raise
        end = st.add_months(st.today(), months)
        with st.db() as c:
            old = c.execute("SELECT id FROM lm_licences WHERE product=? AND ip=?", (key, ip)).fetchone()
            if old:
                c.execute("""UPDATE lm_licences SET bundle=?, expires_on=?, expiry_confirmed=0, source='tool', auto_renew=?,
                             cancel_at_end=0, cancelled_on=NULL, missing=0, pending='', updated_at=? WHERE id=?""",
                          (bundle, end.isoformat(), int(bool(auto_renew)), st.now(), old["id"]))
                lid = old["id"]
            else:
                lid = c.execute("""INSERT INTO lm_licences(product,ip,bundle,expires_on,expiry_confirmed,source,auto_renew,first_seen,updated_at)
                                   VALUES (?,?,?,?,0,'tool',?,?,?)""", (key, ip, bundle, end.isoformat(), int(bool(auto_renew)),
                                                                      st.now(), st.now())).lastrowid
            lic = get_licence(c, lid)
            inv = st.add_invoice(c, actor, "purchase", "New licence - %s (%s)" % (what, _period(months)), price, lic,
                                 (st.today().isoformat(), end.isoformat()), msg)
            st.event(c, lid, actor, "ordered", "%s on %s. %s" % (what, ip, msg), -price)
    safe_sync(actor)
    return {"invoice_id": inv, "licence_id": lid, "message": msg, "price": price, "months": months}


def change_ip(lid, actor, new_ip):
    new_ip = rc_api.valid_ip(new_ip)
    with _money():
        with st.db() as c:
            lic = get_licence(c, lid)
            _refuse_if_included(lic)
            _check_ready(c, lic)
            if lic["bundle"]:
                raise Refused("IP change for bundle licences is not in the provider's API documentation. Use the panel.")
            if new_ip == lic["ip"]:
                raise Refused("That is already the licence IP.")
            if c.execute("SELECT 1 FROM lm_licences WHERE product=? AND ip=?", (lic["product"], new_ip)).fetchone():
                raise Refused("The tool already has this product on %s." % new_ip)
            cl = client(c)
        try:
            msg = cl.change_ip(lic["product"], lic["ip"], new_ip)
        except rc_api.ApiError as e:
            with st.db() as c:
                st.event(c, lid, actor, "change IP failed", str(e))
            raise
        with st.db() as c:
            c.execute("UPDATE lm_licences SET ip=?, updated_at=? WHERE id=?", (new_ip, st.now(), lid))
            st.event(c, lid, actor, "IP changed", "%s -> %s. %s" % (lic["ip"], new_ip, msg))
    safe_sync(actor)
    return {"message": msg}


def change_core(lid, actor, core):
    core = int(core)
    with _money():
        with st.db() as c:
            lic = get_licence(c, lid)
            _check_ready(c, lic)
            if lic["product"] not in rc_api.CORE_PRODUCTS or lic["bundle"]:
                raise Refused("Only single LiteSpeed licences have a core count.")
            if core not in rc_api.CORE_CHOICES:
                raise Refused("Cores must be 2, 4, 8 or X.")
            cl = client(c)
        try:
            msg = cl.change_core(lic["ip"], core)
        except rc_api.ApiError as e:
            with st.db() as c:
                st.event(c, lid, actor, "change cores failed", str(e))
            raise
        with st.db() as c:
            st.event(c, lid, actor, "cores changed", "to %s. %s" % ("X" if core == 9 else core, msg))
    safe_sync(actor)
    return {"message": msg}


# ---- free actions --------------------------------------------------------------------------------
def set_auto_renew(lid, actor, on):
    with st.db() as c:
        lic = get_licence(c, lid)
        if on:
            _refuse_if_included(lic)
        if on and (lic["cancel_at_end"] or lic["cancelled_on"]):
            raise Refused("Undo the cancellation first.")
        c.execute("UPDATE lm_licences SET auto_renew=?, updated_at=? WHERE id=?", (int(bool(on)), st.now(), lid))
        st.event(c, lid, actor, "auto-renew " + ("on" if on else "off"))


def cancel(lid, actor, undo=False):
    with st.db() as c:
        lic = get_licence(c, lid)
        _refuse_if_included(lic)
        if lic["cancelled_on"]:
            raise Refused("This licence has already ended.")
        if undo:
            c.execute("UPDATE lm_licences SET cancel_at_end=0, updated_at=? WHERE id=?", (st.now(), lid))
            st.event(c, lid, actor, "cancellation undone", "Turn auto-renew back on if you want it renewed.")
        else:
            c.execute("UPDATE lm_licences SET cancel_at_end=1, auto_renew=0, updated_at=? WHERE id=?", (st.now(), lid))
            st.event(c, lid, actor, "cancelled", "Runs until %s, then ends. Nothing was sent to the provider." % (lic["expires_on"] or "its expiry"))


def clear_pending(lid, actor):
    with st.db() as c:
        get_licence(c, lid)
        c.execute("UPDATE lm_licences SET pending='', updated_at=? WHERE id=?", (st.now(), lid))
        st.event(c, lid, actor, "no-answer warning cleared", "Checked in the panel by the admin.")


def save_licence(actor, data, lid=None):
    """Add a licence by hand (one the panel list does not show) or correct its expiry / note."""
    exp = st.valid_date(data.get("expires_on"))
    note = str(data.get("note") or "")[:300]
    with st.db() as c:
        if lid:
            lic = get_licence(c, lid)
            c.execute("UPDATE lm_licences SET expires_on=?, expiry_confirmed=1, note=?, updated_at=? WHERE id=?", (exp, note, st.now(), lid))
            st.event(c, lid, actor, "edited", "Expiry %s -> %s" % (lic["expires_on"], exp))
            return lid
        product = str(data.get("product") or "")
        bundle = str(data.get("bundle") or "").strip().upper()
        if product not in rc_api.CATALOG:
            raise ValueError("Choose a product.")
        if bundle and not rc_api.BUNDLE_RE.match(bundle):
            raise ValueError("Bundle names look like ABC-DEFG-12345.")
        ip = rc_api.valid_ip(data.get("ip"))
        if c.execute("SELECT 1 FROM lm_licences WHERE product=? AND ip=?", (product, ip)).fetchone():
            raise ValueError("This product is already listed for %s." % ip)
        lid = c.execute("""INSERT INTO lm_licences(product,ip,bundle,expires_on,expiry_confirmed,source,note,first_seen,updated_at)
                           VALUES (?,?,?,?,1,'manual',?,?,?)""", (product, ip, bundle, exp, note, st.now(), st.now())).lastrowid
        st.event(c, lid, actor, "added by hand", "Expires %s" % exp)
        return lid


def delete_licence(lid, actor):
    with st.db() as c:
        lic = get_licence(c, lid)
        if lic["source"] == "panel" and not lic["missing"] and not lic["cancelled_on"]:
            raise Refused("Licences the panel still lists cannot be removed. Cancel it instead.")
        c.execute("DELETE FROM lm_licences WHERE id=?", (lid,))
        st.event(c, None, actor, "removed from the tool", "%s on %s (history and invoices are kept)" % (rc_api.label(lic["product"]), lic["ip"]))


# ---- background work ------------------------------------------------------------------------------
def _alert(c, key, subject, text):
    """Email once per key per day, when an email relay and alert addresses exist."""
    s = st.settings(c)
    stamp = st.today().isoformat()
    if not s["alert_emails"] or not mail_relay.is_configured() or st.meta_get(c, "alerted:" + key) == stamp:
        return
    try:
        mail_relay.send(s["alert_emails"], "[License Manager] " + subject, text)
        st.meta_set(c, "alerted:" + key, stamp)
    except mail_relay.RelayError as e:
        log.warning("License Manager email failed: %s", e)


def tick(servers=()):
    """Runs every few minutes: end cancelled licences, sync with the provider, auto-renew, alerts."""
    with st.db() as c:
        for r in c.execute("SELECT * FROM lm_licences WHERE cancel_at_end=1 AND cancelled_on IS NULL AND expires_on<?",
                           (st.today().isoformat(),)).fetchall():
            c.execute("UPDATE lm_licences SET cancelled_on=?, updated_at=? WHERE id=?", (st.today().isoformat(), st.now(), r["id"]))
            st.event(c, r["id"], "automatic", "ended (cancelled)", "Its paid period finished on %s." % r["expires_on"])
        last = st.meta_get(c, "last_auto_sync", 0)
    if time.time() - last >= SYNC_EVERY:
        safe_sync("automatic")
    _auto_renew()
    _daily_alerts(servers)


def _auto_renew():
    with st.db() as c:
        s = st.settings(c)
        if not s["auto_renew"] or not st.token(c):
            return
        rows = licences(c, [])
        spent = st.month_spend(c)
        bal = st.balance(c)["value"]
    for r in rows:
        if not r["auto_renew_on"] or r["pending"] or r["remaining_days"] is None:
            continue
        if not -AUTO_GRACE_DAYS <= r["remaining_days"] <= s["renew_days"]:
            continue
        with st.db() as c:
            if c.execute("SELECT 1 FROM lm_attempts WHERE licence_id=? AND target=?", (r["id"], r["expires_on"])).fetchone():
                continue
            price = r["price"]
            why = None
            if price is None:
                why = "no price is known"
            elif spent + price > s["monthly_limit"]:
                why = "the monthly limit of $%.2f would be passed" % s["monthly_limit"]
            elif bal is not None and bal < price:
                why = "the reseller balance ($%.2f) is below the price ($%.2f)" % (bal, price)
            if why:
                st.event(c, r["id"], "automatic", "auto-renew held", why)
                c.execute("INSERT OR IGNORE INTO lm_attempts VALUES (?,?,?,?)", (r["id"], r["expires_on"], st.now(), "held"))
                _alert(c, "held:%s:%s" % (r["id"], r["expires_on"]), "Auto-renew held for %s" % r["label"],
                       "%s on %s expires %s. It was not renewed because %s." % (r["label"], r["ip"], r["expires_on"], why))
                continue
        try:
            res = renew(r["id"], "automatic", auto=True)
            if res.get("skipped"):
                continue
            spent += price
            bal = None if bal is None else bal - price
            with st.db() as c:
                _alert(c, "renewed:%s:%s" % (r["id"], r["expires_on"]), "Renewed %s" % r["label"],
                       "%s on %s was renewed for 1 month ($%.2f). %s" % (r["label"], r["ip"], price, res.get("message", "")))
        except (rc_api.ApiError, Refused) as e:
            with st.db() as c:
                _alert(c, "failed:%s:%s" % (r["id"], r["expires_on"]), "Auto-renew FAILED for %s" % r["label"],
                       "%s on %s expires %s. The provider said: %s" % (r["label"], r["ip"], r["expires_on"], e))


def _daily_alerts(servers):
    with st.db() as c:
        s = st.settings(c)
        bal = st.balance(c)["value"]
        if bal is not None and bal < s["low_balance"]:
            _alert(c, "low-balance", "Low balance: $%.2f" % bal,
                   "The reseller balance is $%.2f (warning level $%.2f). Add balance in the reseller panel."
                   % (bal, s["low_balance"]))
        soon = [r for r in licences(c, servers) if needs_reminder(r) and not r["auto_renew_on"]]
        if soon:
            _alert(c, "expiring", "%d licence(s) need attention" % len(soon), "\n".join(
                "%s on %s: %s %s" % (r["label"], r["ip"], "expired" if r["status"] == "expired" else "expires", r["expires_on"]) for r in soon))


def start(get_servers):
    global _started
    if _started:
        return
    _started = True

    def loop():
        time.sleep(30)
        while True:
            try:
                tick(get_servers())
            except Exception:
                log.exception("License Manager background check failed")
            time.sleep(TICK_SECONDS)
    threading.Thread(target=loop, name="license-manager", daemon=True).start()
    threading.Thread(target=_live_loop, name="license-manager-live", daemon=True).start()


def _live_loop():
    """Read the reseller account every LIVE_SYNC_SECONDS. Failures (or no token yet) double the gap up to
    LIVE_BACKOFF_MAX; the first good sync brings it back to every second."""
    gap = LIVE_SYNC_SECONDS
    while True:
        try:
            ok = safe_sync("automatic", full=False)
        except Exception:       # noqa - this loop must never die
            log.exception("License Manager live sync failed")
            ok = False
        gap = LIVE_SYNC_SECONDS if ok or ok is None else min(LIVE_BACKOFF_MAX, max(gap, 1) * 2)
        time.sleep(gap)
