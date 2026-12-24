"""Sending limits set with mailctl limit, for an account or a domain that needs others than the playbook's.

They are kept in own_send_limits, and written as postfwd rules to own_send_limit_rules. postfwd reads those before
the playbook's (templates/postfwd.cf.j2) and stops at the first rule that is over its limit or says DUNNO, so what
is set here goes first:

- An account with limits of its own has only those, and doesn't count toward its domain's.
- A domain with limits of its own has them in place of mail_domain_send_limits. Its accounts keep their own limit.

The refusals are worded exactly like the playbook's: limits.py and activity.py find them in the mail log.
"""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from . import files, names, system
from .config import Config, SendLimit
from .errors import MailctlError

HOUR, DAY = 3600, 86400
MAX_RECIPIENTS = 1_000_000

Limits = tuple[SendLimit, ...]


@dataclass(frozen=True)
class Applied:
    """The limits an account or domain has; none is no limit."""
    limits: Limits
    source: str  # own (mailctl limit), playbook (mail_send_limits_by_account) or default


def read(config: Config) -> dict[str, Limits]:
    """The limits set here, by address or domain."""
    path = config.own_send_limits
    text = files.read(path)
    if text is None:
        return {}
    try:
        return {
            _target(target): tuple(sorted((SendLimit(_count(limit["recipients"]), _count(limit["seconds"]))
                                           for limit in limits), key=lambda limit: limit.seconds))
            for target, limits in json.loads(text).items()
        }
    except (ValueError, KeyError, TypeError, AttributeError, MailctlError):
        raise MailctlError(f"{path} isn't a list of sending limits any more.",
                           hint="Correct it, or delete it to go back to the playbook's limits, and run: "
                                "mailctl limit sync") from None


def applied(config: Config, target: str, own: Mapping[str, Limits] | None = None) -> Applied:
    """What counts for an address or a domain. Pass what read() gave when asking about many."""
    own = read(config) if own is None else own
    if target in own:
        return Applied(own[target], "own")
    if not names.is_address(target):
        return Applied(config.domain_send_limits, "default")
    if target in config.send_limits_by_account:
        return Applied(config.send_limits_by_account[target], "playbook")
    return Applied(config.send_limits, "default")


def set_limits(config: Config, target: str, hour: int | None = None, day: int | None = None) -> bool:
    """Gives the address or domain limits of its own. What is left out stays as it was. Returns whether that changed
    anything."""
    own = read(config)
    limits = {limit.seconds: limit.recipients for limit in applied(config, target, own).limits}
    for seconds, recipients in ((HOUR, hour), (DAY, day)):
        if recipients is None:
            continue
        if not 1 <= recipients <= MAX_RECIPIENTS:
            raise MailctlError(f"{recipients} isn't a sending limit.",
                               hint=f"Use a number of recipients from 1 to {MAX_RECIPIENTS}.")
        limits[seconds] = recipients
    if HOUR in limits and DAY in limits and limits[HOUR] > limits[DAY]:
        raise MailctlError(f"{limits[HOUR]} an hour is more than the {limits[DAY]} a day that {target} may send.",
                           hint="Give both --hour and --day.")
    wanted = tuple(SendLimit(recipients, seconds) for seconds, recipients in sorted(limits.items()))
    if own.get(target) == wanted:
        return False
    _save(config, {**own, target: wanted})
    return True


def unset(config: Config, *targets: str) -> bool:
    """Puts them back on the playbook's limits. Returns whether any had limits of its own."""
    own = read(config)
    kept = {target: limits for target, limits in own.items() if target not in targets}
    if len(kept) == len(own):
        return False
    _save(config, kept)
    return True


def add(config: Config, more: Mapping[str, Limits]) -> None:
    """Limits from another server, for mailctl import. Those that are here already stay."""
    own = read(config)
    if more.keys() - own.keys():
        _save(config, {**more, **own})


def sync(config: Config) -> bool:
    """Writes the rules again, which hold some of the playbook's limits too. Returns whether they changed."""
    before = files.read(config.own_send_limit_rules)
    if not files.replace(config.own_send_limit_rules, rules(config, read(config))):
        return False
    _reload(lambda: files.restore(config.own_send_limit_rules, before))
    return True


def rules(config: Config, own: Mapping[str, Limits]) -> str:
    """The postfwd rules, in the order postfwd has to read them: the accounts first."""
    domains = {target: limits for target, limits in own.items() if not names.is_address(target)}
    # The playbook's rules for an account come too late when its domain is dealt with here, so they go along.
    accounts = {account: limits for account, limits in config.send_limits_by_account.items()
                if names.split(account)[1] in domains}
    accounts |= {target: limits for target, limits in own.items() if names.is_address(target)}
    lines = ["# Managed by mailctl limit: changes made here are lost. postfwd reads this before postfwd.cf."]
    for number, (account, limits) in enumerate(sorted(accounts.items()), start=1):
        lines += _block(f"OWN_ACCOUNT{number}", f"sasl_username=={account}", [("sasl_username", "", limits)])
    for number, (domain, limits) in enumerate(sorted(domains.items()), start=1):
        lines += _block(f"OWN_DOMAIN{number}", f"sasl_username=.; sender_domain=={domain}",
                        [("sasl_username", "", config.send_limits), ("sender_domain", " for your domain", limits)])
    return "\n".join(lines) + "\n"


def _block(name: str, match: str, counted: Iterable[tuple[str, str, Limits]]) -> list[str]:
    lines = []
    for key, whose, limits in counted:
        for limit in limits:
            per = f"{limit.recipients} recipients per {limit.seconds} seconds"
            lines.append(f"id={name}_LIMIT{len(lines) + 1}; {match}; action=rate({key}/{limit.recipients}/{limit.seconds}"
                         f"/450 4.7.1 Sending limit reached{whose}: {per}. Try again later.)")
    return [*lines, f"id={name}_DONE; {match}; action=DUNNO"]


def _save(config: Config, own: Mapping[str, Limits]) -> None:
    kept = [(path, files.read(path)) for path in (config.own_send_limits, config.own_send_limit_rules)]
    data = {target: [{"recipients": limit.recipients, "seconds": limit.seconds} for limit in limits]
            for target, limits in sorted(own.items())}
    files.replace(config.own_send_limits, json.dumps(data, indent=2) + "\n")
    if files.replace(config.own_send_limit_rules, rules(config, own)):
        _reload(lambda: [files.restore(path, content) for path, content in kept])


def _reload(undo) -> None:
    """Has postfwd read the rules again. It goes on counting where it was (--keep_rates). When it isn't running,
    it reads them when it starts."""
    try:
        system.run("systemctl", "try-reload-or-restart", "postfwd")
    except MailctlError:
        undo()
        raise


def _target(value: str) -> str:
    return names.address(value) if names.is_address(value) else names.domain(value)


def _count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(value)
    return value
