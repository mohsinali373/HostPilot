"""Where each transferred account lands on the destination - shared by the WHM and the SSH transfer.

cPanel cuts user names to 16 letters, so two different sites on two servers can carry the same name
(brightsmilestudio.com and brightsmilestudio.co are both "brightsmilestudi").  An account on the destination
only counts as "the same account" when name AND main domain match.  Otherwise the destination's account belongs
to another site: it is never overwritten, and the incoming one is restored under a free name instead (what
WHM's own Transfer Tool offers as "username on destination").
"""
import re

MAX_USER = 16


class Plan:
    """local_user: name on the destination; exists: the same account is already there; renamed_from: the
    source name when local_user differs; clash: why it must not be transferred at all (else None)."""

    def __init__(self, local_user, exists=False, renamed_from=None, clash=None):
        self.local_user, self.exists, self.renamed_from, self.clash = local_user, exists, renamed_from, clash


def base_name(domain):
    base = re.sub(r"[^a-z0-9]", "", (domain or "").lower())
    if not base or not base[0].isalpha():
        base = "a" + base
    return base


def free_username(domain, taken, is_free=None):
    """A user name like cPanel makes from the domain, that is not in taken and (when is_free is given) that
    the destination itself accepts.  is_free(name) -> True / False, or None when the destination cannot be
    asked (then the search stops at once).  Returns (name or None, reason when None)."""
    base = base_name(domain)
    taken = {t.lower() for t in taken}
    for n in range(1, 100):
        suffix = str(n)
        cand = base[:MAX_USER - len(suffix)] + suffix
        if cand in taken:
            continue
        verdict = True if is_free is None else is_free(cand)
        if verdict is None:
            return None, "the destination could not be asked whether a new name is free"
        if verdict:
            return cand, ""
    return None, "no free name was found"


def plan_account(user, domain, dest_accounts, site_domains, dest_owner, is_free=None, reserved=()):
    """dest_accounts: {user: main domain} on the destination; site_domains: every domain of the source account;
    dest_owner: {domain: user} on the destination; reserved: names this run already uses (other source
    accounts and names already planned), never picked as a new name."""
    users = {u.lower(): (d or "").lower() for u, d in dest_accounts.items()}
    domain = (domain or "").lower()
    local, exists, renamed = user, False, None
    if user.lower() in users:
        if users[user.lower()] == domain:
            exists = True
        else:
            local, why = free_username(domain, set(users) | {r.lower() for r in reserved}, is_free)
            renamed = user
            if not local:
                return Plan(user, clash="The name %s is used on the destination by %s, and %s. Nothing was copied."
                                        % (user, users[user.lower()], why))
    clash = sorted("%s (account %s)" % (d, dest_owner[d]) for d in (site_domains or {domain})
                   if dest_owner.get(d) and dest_owner[d].lower() != local.lower())
    if clash:
        return Plan(local, exists, renamed, "Domain already on the destination under another account: "
                    + ", ".join(clash) + ". Nothing was copied.")
    return Plan(local, exists, renamed)


def plan_all(accounts, dest_accounts, src_domains, dest_owner, is_free=None):
    """{source user: Plan} for a run; no two accounts get the same new name, and no new name equals another
    source account of the run."""
    reserved = {a["user"].lower() for a in accounts}
    plans = {}
    for acc in accounts:
        plan = plan_account(acc["user"], acc["domain"], dest_accounts, src_domains.get(acc["user"]), dest_owner,
                            is_free, reserved)
        if plan.renamed_from and not plan.clash:
            reserved.add(plan.local_user.lower())
        plans[acc["user"]] = plan
    return plans


def rename_note(plan, dest_accounts):
    if not plan.renamed_from:
        return ""
    other = {u.lower(): d for u, d in dest_accounts.items()}.get(plan.renamed_from.lower(), "")
    return ("the name %s is used on the destination by another site (%s), so this site is restored as %s; "
            "that other site was not touched" % (plan.renamed_from, other, plan.local_user))


def whm_failure(contents):
    """The failure text of a WHM transfer log entry, '' when the entry is not a failure."""
    if not isinstance(contents, dict):
        return ""
    act = str(contents.get("action") or "").lower()
    msg = contents.get("msg")
    text = msg.get("failure") if isinstance(msg, dict) else ""
    if act in ("fail", "failed-item", "error", "error-item") or text:
        return str(text or (msg if isinstance(msg, str) else "") or act)
    return ""
