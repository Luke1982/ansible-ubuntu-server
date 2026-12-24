"""What the server holds for its domains, as data for another program: the CRM keeps a copy of it."""

from collections import defaultdict
from collections.abc import Mapping

from . import activity, addresses, dkim, domains, forwards, mailbox, names, ownlimits, spam
from .config import Config
from .db import Database
from .errors import MailctlError


def of(config: Config, db: Database, only: str | None = None) -> list[dict]:
    """Every domain, or only one, with its accounts, forwards, spam settings and sending limits."""
    wanted = [only] if only else [domain.name for domain in domains.list_domains(db)]
    keys = set(dkim.key_domains(config))
    accounts = _accounts(config, db, only)
    forwarded = defaultdict(list)
    for row in forwards.list_forwards(db, only):
        forwarded[names.split(row.source)[1].lower()].append(
            {"source": row.source, "destination": row.destination, "send_as": row.send_as})
    rules, own = _spam(db), ownlimits.read(config)
    return [
        {
            "domain": domain, "here": True, "dkim": domain in keys,
            "addresses": [{**account, "spam": rules[account["address"].lower()],
                           "sending": _sending(config, account["address"].lower(), own)}
                          for account in accounts[domain.lower()]],
            "forwards": forwarded[domain.lower()],
            "spam": rules[domain.lower()], "server_spam": rules[spam.SERVER],
            "sending": _sending(config, domain.lower(), own),
        }
        for domain in wanted
    ]


def _accounts(config: Config, db: Database, only: str | None) -> dict[str, list[dict]]:
    """The accounts per domain, with how full they are and when somebody last read their mail."""
    logins = activity.last_login_per_address(db, only)
    limits = {row["email"]: row["quota"] for row in db.rows("SELECT email, quota FROM virtual_users")}
    listed = addresses.list_addresses(db, only)
    held = _held(listed, everything=only is None)
    found = defaultdict(list)
    for address in listed:
        # What Dovecot counts, or else what the files take up.
        quota = held.get(address) or mailbox.Quota(mailbox.disk_usage(mailbox.home_dir(config, address)))
        found[names.split(address)[1].lower()].append({
            "address": address, "used": quota.used, "limit": quota.limit, "own_limit": limits.get(address),
            "last_login": logins[address].isoformat() if address in logins else None,
        })
    return found


def _held(listed: list[str], everything: bool) -> Mapping[str, mailbox.Quota | None]:
    try:
        return mailbox.quotas() if everything else {address: mailbox.quota(address) for address in listed}
    except MailctlError:
        return {}


def _spam(db: Database) -> dict[str, list[dict]]:
    """The spam settings by what they are set for: an address, a domain or 'server'."""
    found = defaultdict(list)
    for row in db.rows("SELECT username, preference, value FROM spamassassin.userpref ORDER BY preference, prefid"):
        found[spam.target_of(row["username"]).lower()].append({"setting": row["preference"], "value": row["value"]})
    return found


def _sending(config: Config, target: str, own: Mapping[str, ownlimits.Limits]) -> dict:
    applied = ownlimits.applied(config, target, own)
    return {"source": applied.source,
            "limits": [{"recipients": limit.recipients, "seconds": limit.seconds} for limit in applied.limits]}
