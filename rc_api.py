"""ResellerCenter (license.cheap) reseller API client and product catalog.

Sources (checked 2026-11-14):
- Documented API v2 (docs.license.cheap/api.php): license.php, ReNew.php, ChangeIp.php, ChangeCore.php,
  each called with token + ip (+ type / newip / core). Answers are JSON {"ok": "True"|"False", "message": ...}.
- Bundles: the provider's WHMCS module orders and renews a bundle by sending the bundle name as the product
  to https://api.resellercenter.ir/rc/ (action=license / action=ReNew); bundle.php lists the bundles.
- Product keys and prices: the reseller panel's own "Add bundle" form and "Your price list" page.
- Longer periods: the provider's WHMCS module sends billingcycle = 1, 3, 6, 12, 24 or 36 (months) with
  action=license / action=ReNew to https://api.resellercenter.ir/rc/, naming products as in RC_NAMES below.
  No API lists durations or single-product prices; the price list is only on the panel page (captcha login).
- Account status: the official addon shows https://resellercenter.ir/api/rc/status.php?token= as "Reseller Status".
- Balance and level: the provider's official WHMCS addon (mirror.resellercenter.ir/licensing.zip) reads
  https://resellercenter.ir/api/rc/CheckBalance and CheckLevel.php with ?token=. With the account's token
  they answered JSON strings "$2.5" and "Bronze" on 2026-11-14.
The token is never logged or returned to a page.
"""
import html
import re

import requests

API_BASE = "https://api.resellercenter.ir/rc/"
ACCOUNT_BASE = "https://resellercenter.ir/api/rc/"
TIMEOUT = 40

# Product key -> image name in static/img/products/ (<name>.webp for pages, pdf/<name>.jpg for invoices).
# Images come from the reseller panel's price list (panel.resellercenter.ir/images/), converted to webp.
IMAGES = {
    "cpanel": "cpanel", "cpaneldedicated": "cpanel-dedicated", "litespeed": "litespeed", "litespeed4core": "litespeed",
    "litespeed8core": "litespeed", "litespeedxcore": "litespeed", "cloudlinux": "cloudlinux", "imunify360": "imunify360",
    "softaculous": "softaculous", "sitepad": "sitepad", "plesk": "plesk", "pleskdedicated": "plesk",
    "virtualizor": "virtualizor", "jetbackup": "jetbackup", "whmreseller": "whmreseller", "virtfusion": "virtfusion",
    "backuply": "backuply", "webuzo": "webuzo", "kernelcare": "kernelcare", "whmsonic": "whmsonic",
    "directadmin": "directadmin", "dareseller": "dareseller", "osm": "osm", "cxs": "cxs", "cpguard": "cpguard",
    "whmcs": "whmcs", "wp2": "wp2", "lslb": "litespeed-adc",
}


def image(key):
    return IMAGES.get(key, "")

# key -> (label, monthly price in USD on 2026-11-14, install keyword, check command)
# Install keyword / check command come from docs.license.cheap ("Installation"); None = not documented there.
CATALOG = {
    "cpanel":          ("cPanel (VPS)", 3.0, "cPanel", "RcLicenseCP"),
    "cpaneldedicated": ("cPanel Dedicated", 4.0, "cPanel", "RcLicenseCP"),
    "litespeed":       ("LiteSpeed (2 cores)", 4.0, "liteSpeed", "RcLicenseLSWS"),
    "litespeed4core":  ("LiteSpeed (4 cores)", 4.0, "liteSpeed", "RcLicenseLSWS"),
    "litespeed8core":  ("LiteSpeed (8 cores)", 4.0, "liteSpeed", "RcLicenseLSWS"),
    "litespeedxcore":  ("LiteSpeed (X cores)", 4.0, "liteSpeed", "RcLicenseLSWS"),
    "cloudlinux":      ("CloudLinux", 4.0, "CloudLinux", "RcLicenseCLN"),
    "imunify360":      ("Imunify360", 1.5, "Imunify360", "RcLicenseImunify360"),
    "softaculous":     ("Softaculous", 1.0, "Softaculous", "RcLicenseSoftaculous"),
    "sitepad":         ("SitePad", 1.5, "Sitepad", "RcLicenseSitepad"),
    "plesk":           ("Plesk (VPS)", 2.0, "Plesk", "RcLicensePlesk"),
    "pleskdedicated":  ("Plesk Dedicated", 3.0, "Plesk", "RcLicensePlesk"),
    "virtualizor":     ("Virtualizor", 3.0, "Virtualizor", "RcLicenseVirtualizor"),
    "jetbackup":       ("JetBackup", 1.0, "JetBackup", "RcLicenseJetBackup"),
    "whmreseller":     ("WHMReseller", 1.0, "WHMReseller", "RcLicenseWHMReseller"),
    "virtfusion":      ("VirtFusion", 3.0, "Virtfusion", "RcLicenseVirtfusion"),
    "backuply":        ("Backuply", 1.0, "Backuply", "RcLicenseBackuply"),
    "webuzo":          ("Webuzo", 2.0, "Webuzo", "RcLicenseWebuzo"),
    "kernelcare":      ("KernelCare", 1.0, "KernelCare", "RcLicenseKernelCare"),
    "whmsonic":        ("WHMSonic", 1.0, "WHMSonic", "RcLicenseWHMSonic"),
    "directadmin":     ("DirectAdmin", 1.0, "DirectAdmin", "RcLicenseDA"),
    "dareseller":      ("DA Reseller", 1.0, "DAReseller", "RcLicenseDAReseller"),
    "osm":             ("OSM (Outgoing Spam Monitor)", 1.0, "OSM", "RcLicenseOSM"),
    "cxs":             ("CXS", 2.0, "CXS", "RcLicenseCXS"),
    "cpguard":         ("CPGuard", 1.5, "CPGuard", "RcLicenseCPGuard"),
    "whmcs":           ("WHMCS", 1.0, None, None),
    "wp2":             ("WP Squared", 3.0, "wp2", "RcLicenseWP"),
    "lslb":            ("LiteSpeed ADC", 3.5, None, None),
}
# The provider adds these free with a cPanel licence on the same IP; they renew with it and cost nothing.
INCLUDED_WITH_CPANEL = {"softaculous", "sitepad"}
CPANEL_PRODUCTS = ("cpaneldedicated", "cpanel")
# Only these accept ChangeCore.php (core = 2, 4, 8 or 9 for X-core).
CORE_PRODUCTS = {"litespeed", "litespeed4core", "litespeed8core", "litespeedxcore"}
CORE_CHOICES = (2, 4, 8, 9)
MIRROR = "https://mirror.resellercenter.ir"
# Periods the provider's own WHMCS module can send as billingcycle (rclicensing.php: Monthly .. 36 months).
BILLING_CYCLES = (1, 3, 6, 12, 24, 36)
# Product key -> product name the provider's /rc/ endpoint expects (rclicensing.php $rep list).
RC_NAMES = {
    "cpanel": "Cpanel", "cpaneldedicated": "CpanelDedicated", "cloudlinux": "CloudLinux", "litespeed": "LiteSpeed",
    "lslb": "LiteSpeedAdc", "cxs": "Cxs", "whmreseller": "WHMreseller", "jetbackup": "JetBackup",
    "imunify360": "imunify360", "plesk": "PleskLinuxVPS", "pleskdedicated": "PleskLinuxDedicated",
    "directadmin": "directadmin", "dareseller": "dareseller", "whmsonic": "whmsonic", "osm": "osm",
    "softaculous": "softaculous", "virtualizor": "virtualizor", "whmcs": "whmcs", "sitepad": "sitepad",
    "cpguard": "CPGuard", "litespeed4core": "litespeed4core", "litespeed8core": "litespeed8core",
    "litespeedxcore": "litespeedxcore", "wp2": "wp2", "webuzo": "webuzo", "backuply": "backuply",
    "kernelcare": "kernelcare", "virtfusion": "virtfusion",
}


def valid_months(value):
    try:
        months = int(value)
    except (TypeError, ValueError):
        months = 0
    if months not in BILLING_CYCLES:
        raise ValueError("Choose a period of %s months." % ", ".join(map(str, BILLING_CYCLES)))
    return months
IP_RE = re.compile(r"^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$")
BUNDLE_RE = re.compile(r"^[A-Z0-9]{3}-[A-Z0-9]{4}-[0-9]{3,8}$")


class ApiError(Exception):
    """The provider refused or answered something we do not understand. str() is safe to show."""


class UnknownResult(ApiError):
    """No answer arrived (timeout / connection cut). The order may or may not have gone through."""


def label(key):
    return CATALOG.get(key, (key,))[0]


def commands(key):
    """Install / check commands for a product, only where the provider documents them."""
    item = CATALOG.get(key)
    if not item or not item[2]:
        return {}
    keyword, check = item[2], item[3]
    return {"install": "bash <( curl %s/pre.sh ) %s; %s" % (MIRROR, keyword, check), "check": check}


def valid_ip(value):
    value = str(value or "").strip()
    if not IP_RE.match(value):
        raise ValueError("Enter a valid IPv4 address, for example 203.0.113.10.")
    return value


def _answer(resp):
    try:
        data = resp.json()
    except ValueError:
        raise ApiError("The provider answered with something that is not JSON (HTTP %s)." % resp.status_code)
    if not isinstance(data, dict) or "ok" not in data:
        raise ApiError("The provider answered in an unknown format.")
    message = html.unescape(str(data.get("message") or "")).strip()[:300]
    if str(data.get("ok")).lower() != "true":
        raise ApiError(message or "The provider refused the request.")
    return message or "Done."


class Client:
    def __init__(self, token, session=None):
        if not token:
            raise ApiError("No reseller token is saved. Add it in Settings.")
        self._token = token
        self._http = session or requests.Session()

    def _call(self, url, params, money=False, post=False):
        payload = dict(params, token=self._token)
        try:
            if post:
                resp = self._http.post(url, data=payload, timeout=TIMEOUT, headers={"User-Agent": "ResellerCenter"})
            else:
                resp = self._http.get(url, params=payload, timeout=TIMEOUT)
        except (requests.Timeout, requests.ConnectionError) as e:
            if money:
                # Never retry an order on our own: the first one may have been charged.
                raise UnknownResult("No answer from the provider (%s). Check the panel before trying again." % type(e).__name__)
            raise ApiError("Could not reach the provider (%s)." % type(e).__name__)
        if resp.status_code >= 500:
            raise (UnknownResult if money else ApiError)("The provider had an error (HTTP %s)." % resp.status_code)
        return resp

    # --- documented v2 calls (1 month); longer periods go through /rc/ like the provider's WHMCS module ----
    def _cycle(self, action, product, ip, months):
        name = RC_NAMES.get(product)
        if not name:
            raise ApiError("This product cannot be ordered for more than 1 month here.")
        return _answer(self._call(API_BASE, {"action": action, "Product": name, "Ip": valid_ip(ip),
                                             "billingcycle": valid_months(months)}, money=True, post=True))

    def register(self, product, ip, months=1):
        if valid_months(months) > 1:
            return self._cycle("license", product, ip, months)
        return _answer(self._call(API_BASE + "license.php", {"ip": valid_ip(ip), "type": product}, money=True))

    def renew(self, product, ip, months=1):
        if valid_months(months) > 1:
            return self._cycle("ReNew", product, ip, months)
        return _answer(self._call(API_BASE + "ReNew.php", {"ip": valid_ip(ip), "type": product}, money=True))

    def change_ip(self, product, ip, new_ip):
        return _answer(self._call(API_BASE + "ChangeIp.php", {"ip": valid_ip(ip), "type": product, "newip": valid_ip(new_ip)}, money=True))

    def change_core(self, ip, core):
        if int(core) not in CORE_CHOICES:
            raise ValueError("Cores must be 2, 4, 8 or 9 (X-core).")
        return _answer(self._call(API_BASE + "ChangeCore.php", {"ip": valid_ip(ip), "core": int(core)}, money=True))

    # --- bundles (as the provider's WHMCS module does it) ----------------------------------
    def register_bundle(self, bundle, ip, months=1):
        return _answer(self._call(API_BASE, {"action": "license", "Product": bundle, "Ip": valid_ip(ip),
                                             "billingcycle": valid_months(months)}, money=True, post=True))

    def renew_bundle(self, bundle, ip, months=1):
        return _answer(self._call(API_BASE, {"action": "ReNew", "Product": bundle, "Ip": valid_ip(ip),
                                             "billingcycle": valid_months(months)}, money=True, post=True))

    def bundles(self):
        """Bundle list (may be empty). Also proves the token works ("Access Denied." when it does not).
        Raises ApiError when the answer is not a list, so an odd reply never wipes the known bundles."""
        resp = self._call(API_BASE + "bundle.php", {}, post=True)
        try:
            data = resp.json()
        except ValueError:
            raise ApiError("The bundle list was not JSON (HTTP %s)." % resp.status_code)
        if isinstance(data, dict):
            if str(data.get("ok", "")).lower() == "false":
                raise ApiError(html.unescape(str(data.get("message") or "The provider refused the token.")))
            data = data.get("data") if isinstance(data.get("data"), list) else data.get("bundles")
        if not isinstance(data, list):
            raise ApiError("The bundle list came in an unknown format.")
        return parse_bundles(data)

    def _account(self, path):
        resp = self._call(ACCOUNT_BASE + path, {})
        if resp.status_code != 200:
            raise ApiError("%s answered HTTP %s." % (path, resp.status_code))
        try:
            data = resp.json()
        except ValueError:
            # Seen live on 2026-11-15: the body is plain text ("$2.5", "Bronze") although the header says JSON.
            data = resp.text
        if isinstance(data, dict):
            raise ApiError(html.unescape(str(data.get("message") or "The provider refused the request.")))
        return html.unescape(str(data)).strip()

    def balance(self):
        """Reseller balance in USD, e.g. "$2.5" -> 2.5."""
        text = self._account("CheckBalance")
        m = re.fullmatch(r"\$?\s*(-?\d+(?:\.\d+)?)", text.replace(",", ""))
        if not m:
            raise ApiError("The balance answer was not a number.")
        return round(float(m.group(1)), 2)

    def level(self):
        text = self._account("CheckLevel.php")
        return text[:40] if re.fullmatch(r"[A-Za-z0-9 _-]{1,40}", text) else ""

    def status(self):
        """Reseller account status as the provider words it (status.php; HTML is reduced to plain text)."""
        resp = self._call(ACCOUNT_BASE + "status.php", {})
        if resp.status_code != 200:
            raise ApiError("status.php answered HTTP %s." % resp.status_code)
        text = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", resp.text or "", flags=re.I)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
        out = "\n".join(ln for ln in lines if ln)[:600]
        if not out:
            raise ApiError("The account status answer was empty.")
        return out

    def licence_list(self):
        resp = self._call(API_BASE + "list.php", {})
        return parse_list(resp.text)


def parse_bundles(data):
    out = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not BUNDLE_RE.match(name):
            continue
        products = item.get("products") or item.get("licenses") or item.get("items") or []
        if isinstance(products, str):
            products = [p for p in re.split(r"[,\s|]+", products) if p]
        price = item.get("price") or item.get("monthly")
        try:
            price = round(float(str(price).replace("$", "")), 2) if price not in (None, "") else None
        except ValueError:
            price = None
        out.append({"name": name, "products": [str(p).lower() for p in products if str(p).lower() in CATALOG], "monthly": price})
    return out


_FIELD = re.compile(r"(Product|Type|IP|Ip|Expire|Expiry|Status|Bundle|Code|ID)\s*:\s*", re.I)
_DATE = re.compile(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})")


def parse_list(text):
    """Read list.php. Real answer (seen with the account's token on 2026-11-14, digits changed):
    '<font size=2 >Total number of license is 1 </font><br><br><font size=2 color=red>1. 203.0.113.5
    Product : litespeed Expire : 2026/12/14</font><br>' - the IP follows the number without a label.
    An "IP :" field is accepted too.

    Returns {"total": int|None, "rows": [{"product", "ip", "expires_on", "raw_expire", "bundle"}]}.
    Rows without a product key and an IPv4 address are skipped: they cannot be matched safely."""
    plain = html.unescape(re.sub(r"<br\s*/?>", "\n", str(text or ""), flags=re.I))
    plain = re.sub(r"<[^>]+>", " ", plain)
    plain = re.sub(r"[ \t\r\f\v]+", " ", plain)
    total = re.search(r"Total number of licen[cs]es? is\s*(\d+)", plain, re.I)
    rows = []
    for line in [l.strip() for l in plain.split("\n") if l.strip()]:
        m = re.match(r"^\d+\.\s*(.*)$", line)
        if not m:
            continue
        parts = _FIELD.split(m.group(1))
        fields = {}
        for i in range(1, len(parts) - 1, 2):
            fields[parts[i].lower()] = parts[i + 1].strip()
        product = (fields.get("product") or fields.get("type") or "").strip().lower()
        ip = (fields.get("ip") or parts[0]).strip()
        raw_exp = (fields.get("expire") or fields.get("expiry") or "").strip()
        d = _DATE.search(raw_exp)
        if not product or not IP_RE.match(ip):
            continue
        bundle = (fields.get("bundle") or "").strip()
        rows.append({"product": product, "ip": ip, "raw_expire": raw_exp[:60],
                     "expires_on": "%04d-%02d-%02d" % tuple(int(x) for x in d.groups()) if d else None,
                     "bundle": bundle if BUNDLE_RE.match(bundle) else ""})
    return {"total": int(total.group(1)) if total else None, "rows": rows}
