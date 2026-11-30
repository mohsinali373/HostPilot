"""License Manager monthly money view: recharges, spend and the balance at the start and end of each month.

Transactions are the invoices (spend, made here or found in the panel), recharges (balance added in the panel)
and money that left the balance in the panel without a detected order. Balances are counted back from the
real provider balance now, so the latest month always ends on the real figure. Months before the first
record have no known balance (None)."""
from datetime import datetime

import rc_store as st

MATCH_SECONDS = 300     # a panel balance drop this close to a detected panel order is that order's payment


def _ts(year, month):
    return int(datetime(year, month, 1, tzinfo=st.PKT).timestamp())


def _next(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def transactions(c):
    """All money moves, oldest first: {at, kind: deposit|spend, amount (>0), label, sub, actor, pdf, number}.
    pdf is the invoice download link (none for money spent in the panel without a detected order)."""
    out = [{"at": r["at"], "kind": "spend", "amount": round(r["amount"], 2), "label": r["description"],
            "sub": " · ".join(x for x in (r["ip"], r["number"]) if x), "actor": r["actor"],
            "pdf": "/api/lm/invoices/%d/pdf" % r["id"], "number": r["number"]}
           for r in c.execute("SELECT * FROM lm_invoices")]
    panel_orders = [r[0] for r in c.execute("SELECT at FROM lm_invoices WHERE reference=?", (st.PANEL_REF,))]
    for r in c.execute("SELECT * FROM lm_ledger WHERE kind IN ('topup','panel')"):
        if r["kind"] == "topup":
            number = st.recharge_number(r)
            out.append({"at": r["at"], "kind": "deposit", "amount": round(r["amount"], 2),
                        "label": "Balance added (recharge)", "sub": number, "actor": r["actor"],
                        "pdf": "/api/lm/recharges/%d/pdf" % r["id"], "number": number})
        elif not r["invoice_id"] and not any(abs(r["at"] - t) <= MATCH_SECONDS for t in panel_orders):
            out.append({"at": r["at"], "kind": "spend", "amount": round(-r["amount"], 2),
                        "label": "Spent in the reseller panel", "sub": "", "actor": r["actor"]})
    return sorted(out, key=lambda t: t["at"])


def _net(rows):
    return sum(t["amount"] if t["kind"] == "deposit" else -t["amount"] for t in rows)


def _first_month(c, txns):
    row = c.execute("SELECT MIN(at) FROM lm_ledger").fetchone()
    starts = [x for x in (row[0] if row else None, txns[0]["at"] if txns else None) if x]
    if not starts:
        return None
    d = datetime.fromtimestamp(min(starts), st.PKT)
    return d.year, d.month


def _month(txns, current, first, year, month, now_ts):
    start, end = _ts(year, month), _ts(*_next(year, month))
    inside = [t for t in txns if start <= t["at"] < end]
    deposit = round(sum(t["amount"] for t in inside if t["kind"] == "deposit"), 2)
    spend = round(sum(t["amount"] for t in inside if t["kind"] == "spend"), 2)
    opening = closing = None
    if current is not None and first and (year, month) >= first:
        closing = round(current - _net([t for t in txns if t["at"] >= end]), 2)
        opening = round(closing - deposit + spend, 2)
    return {"month": month, "opening": opening, "deposit": deposit, "spend": spend, "closing": closing,
            "count": len(inside), "current": start <= now_ts < end, "rows": inside}


def year_view(c, year, now=None):
    now = now or datetime.now(st.PKT)
    txns = transactions(c)
    current, first = st.balance(c)["value"], _first_month(c, txns)
    last = now.month if year == now.year else 12
    months = []
    if year <= now.year:
        for m in range(1, last + 1):
            row = _month(txns, current, first, year, m, int(now.timestamp()))
            row.pop("rows")
            months.append(row)
    years = sorted({datetime.fromtimestamp(t["at"], st.PKT).year for t in txns} | {now.year}, reverse=True)
    return {"year": year, "years": years, "months": months,
            "deposit": round(sum(m["deposit"] for m in months), 2), "spend": round(sum(m["spend"] for m in months), 2)}


def month_view(c, year, month, now=None):
    """One month for the popup: balance at the start, each day that had money moves, balance at the end."""
    now = now or datetime.now(st.PKT)
    txns = transactions(c)
    m = _month(txns, st.balance(c)["value"], _first_month(c, txns), year, month, int(now.timestamp()))
    days = {}
    for t in m.pop("rows"):
        d = datetime.fromtimestamp(t["at"], st.PKT)
        day = days.setdefault(d.date().isoformat(), {"date": d.date().isoformat(), "items": [], "deposit": 0.0, "spend": 0.0})
        day["items"].append(dict(t, time=d.strftime("%H:%M")))
        day[t["kind"]] = round(day[t["kind"]] + t["amount"], 2)
    return dict(m, year=year, days=list(days.values()))
