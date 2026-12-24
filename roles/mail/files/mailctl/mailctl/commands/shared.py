"""Arguments, options and steps that several commands share."""

from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Optional

import typer

from .. import ui
from ..core import (
    addresses, autodiscover, dkim, dns_check, domains, mailbox, names, sieve, sogo, sogofilters, spam, system,
    transfer,
)
from ..core.dns_check import DnsRecord
from ..core.errors import MailctlError
from ..core.forwards import Forward
from ..session import Session

# Typer 0.9 (Ubuntu 24.04) needs Optional[...]: it doesn't understand "str | None" in command parameters.
# Metavars are in brackets, since mailctl asks for arguments that are left out.
Domain = Annotated[Optional[str], typer.Argument(
    metavar="[DOMAIN]", help="A domain, like example.nl. Asked for when left out.", show_default=False)]
DomainFilter = Annotated[Optional[str], typer.Argument(
    metavar="[DOMAIN]", help="Only show this domain.", show_default=False)]
Address = Annotated[Optional[str], typer.Argument(
    metavar="[ADDRESS]", help="An e-mail address, like info@example.nl. Asked for when left out.", show_default=False)]
AsJson = Annotated[bool, typer.Option("--json", help="Print it as JSON, for a program to read.")]
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")]
DeleteMail = Annotated[Optional[bool], typer.Option(
    "--delete-mail/--keep-mail", help="Delete or keep the stored mail. Asked for when left out.", show_default=False)]
PasswordStdin = Annotated[bool, typer.Option(
    "--password-stdin", help="Read the password from standard input, for scripts. In a terminal it's asked for.")]


def group(description: str) -> typer.Typer:
    return typer.Typer(help=description, no_args_is_help=True, rich_markup_mode="rich")


def ask_domain(value: str | None) -> str:
    return names.domain(ui.ask("Domain", value, "DOMAIN"))


def how_full(found: mailbox.Quota) -> str:
    """What the mailbox holds against what it may hold: "11.3 GB of 25 GB (43% full)"."""
    if found.limit is None:
        return f"{ui.size(found.used)}, with no limit"
    return f"{ui.size(found.used)} of {ui.size(found.limit)} ({found.percent}% full)"


def ask_address(value: str | None, prompt: str = "Address", argument: str = "ADDRESS") -> str:
    return names.address(ui.ask(prompt, value, argument))


def ask_target(session: Session, value: str | None, prompt: str, argument: str, allow_server: bool = False) -> str:
    """An account or a domain on this server, or 'server' when allowed."""
    target = ui.ask(prompt, value, argument).strip().lower()
    if allow_server and target == spam.SERVER:
        return target
    if names.is_address(target):
        target = names.address(target)
        addresses.require(session.db, target)
    else:
        target = names.domain(target)
        domains.require(session.db, target)
    return target


def domain_filter(session: Session, value: str | None) -> str | None:
    """The domain a listing is limited to, if any, after checking it's on this server."""
    if value is None:
        return None
    domain = names.domain(value)
    domains.require(session.db, domain)
    return domain


def decide_mail(mail: Path, choice: bool | None) -> bool:
    """Whether to delete the stored mail in a folder. Not asked when there is none."""
    return mail.exists() and ui.decide(f"Delete the stored mail in {mail} too?", choice, "--delete-mail or --keep-mail")


def attempt[T](problems: list[str], failure: str, step: Callable[[], T]) -> T | None:
    """Runs a step that follows a saved change. The change stands, so a failure is added to problems, to show as a
    warning, instead of stopping the command."""
    try:
        return step()
    except MailctlError as problem:
        problems.append(f"{failure}: {problem.message}")
        return None


def recommended_records(session: Session, domain: str, problems: list[str]) -> list[DnsRecord]:
    """The DNS records the domain needs. What can't be read is added to problems and its records left out."""
    dkim_value = (
        attempt(problems, "Couldn't read the DKIM key", lambda: dkim.record_value(session.config, domain))
        if dkim.has_key(session.config, domain) else None
    )
    server_ips = attempt(problems, "Couldn't read this server's addresses", system.server_ips) or set()
    records = dns_check.recommended_records(domain, server_ips, dkim_value)
    if attempt(problems, "Couldn't read OpenLiteSpeed's config", lambda: autodiscover.has_site(session.config, domain)):
        records += dns_check.autodetect_records(domain, server_ips)
    return records


def warn_about_incoming_forwards(incoming: list[Forward]) -> None:
    for forward in incoming:
        ui.warn(f"{forward.source} still forwards to {forward.destination}, which is no longer on this server.")


def into_webmail(session: Session, address: str, scripts: list) -> bool:
    """Puts the imported rules in webmail's filter list, where filters are edited. False when none of them fits,
    and the imported filter is left to run as it is."""
    adopted = sogofilters.adopt(session.db, address,
                                [(script.name, script.content, script.active) for script in scripts])
    for line in adopted.left:
        ui.warn(f"Not in webmail: {line}")
    if not adopted.added and adopted.vacation is None:
        # Nothing said and nothing to add: the scripts hold no rules at all, so there is nothing to run.
        return not adopted.left
    if adopted.added:
        ui.success(f"{ui.plural(len(adopted.added), 'rule')} of them "
                   f"{'is' if len(adopted.added) == 1 else 'are'} in webmail's filters now, which is where they are "
                   f"edited from now on. They run already.")
    if adopted.vacation is not None:
        tell_about_the_reply(adopted.vacation)
    if adopted.already:
        ui.note(f"Webmail already had {ui.plural(adopted.already, 'filter')} of the same name, left as "
                f"{'it was' if adopted.already == 1 else 'they were'}.")
    if adopted.left:
        ui.note("The rules it doesn't have stay in the imported filter, which doesn't run while webmail's filters "
                f"do. See them with: mailctl filters show {address}")
    return True


def tell_about_the_reply(vacation: dict[str, Any], indent: int = 0) -> None:
    """Where an imported out-of-office reply went, and whether it is on."""
    if vacation.get("enabled"):
        ui.success("The out-of-office reply is in webmail's out-of-office settings now, which is where it is edited "
                   "from now on. It runs already.", indent=indent)
        return
    ui.success("The out-of-office reply is in webmail's out-of-office settings now, switched off.", indent=indent)
    last = sogofilters.last_day(vacation)
    if last is not None and last < date.today():
        ui.note(f"Its last day, {last:%d-%m-%Y}, has passed.", indent=indent)
    else:
        ui.note("Its filter wasn't the one that ran on the other server.", indent=indent)


def would_be_in_webmail(scripts: list) -> None:
    for script in scripts:
        found = sogofilters.translate(script.content, script.name, getattr(script, "address", ""))
        ui.line(f"Would put {ui.plural(len(found.filters), 'rule')} of {script.name} in webmail's filters.",
                indent=2)
        if found.vacation is not None:
            ui.line(f"Would put the out-of-office reply of {script.name} in webmail's out-of-office settings.",
                    indent=2)
        for line in found.left:
            ui.warn(f"Not in webmail: {line}", indent=2)


# What webmail says about an account whose active filter isn't its own, and what its offer to take over does.
# It is said here because nothing else says it: the offer is one click, it empties the filter list of an account
# whose rules webmail never got, and the person who clicks it is not the person who imported them.
WEBMAIL_TAKES_OVER = (
    'Webmail shows "An external Sieve script is active" for this account, and offers to handle everything. '
    "Taking that offer switches %s off and puts webmail's own filters in its place, and webmail has none of "
    "these rules, so they stop sorting mail. Leave that offer alone, or put the rules in webmail's own filter "
    "editor first. The script itself stays either way: switch it back on with doveadm sieve activate -u %s %s")


def activate_imported(address: str, scripts: list, was_active: str | None) -> None:
    """When nothing went into webmail, the imported filter is the one that runs, as on the other server."""
    for script in scripts:
        if not script.active:
            continue
        mailbox.activate_sieve(address, script.name)
        ui.success(f"{script.name} is the active filter.")
        ui.warn(WEBMAIL_TAKES_OVER % (script.name, address, script.name))
        if was_active and was_active != script.name:
            # An account has one active filter, and webmail keeps its own in a filter of its own.
            ui.warn(f"{was_active} was the active filter and stops running: an account has one. Saving filters in "
                    f"webmail makes {was_active} the active one again, and then the imported filters stop instead.")


def tell_webmail_to_read_them(session: Session) -> None:
    """After changing what webmail keeps for an account. Webmail holds a copy of every account's settings while it
    runs and writes that copy back whenever anybody saves anything in it, so a change made here that it doesn't
    know about is undone the moment somebody saves."""
    if sogo.forget_cached_settings(session.config.sogo_cache):
        ui.note("Webmail reads its settings again; whoever is signed in to it signs in once more.")
        return
    ui.warn("Couldn't reach webmail's cache, so webmail may go on using the settings it already had, and write "
            "them back over these. Have it read them again with: systemctl restart sogo memcached")


def keep_readable_filters(filters: list[transfer.Filter]) -> list[transfer.Filter]:
    """The filters the server can read. Each one that it can't is named with the reason, since it has to be fixed
    by hand. They are checked one by one, as two accounts may have a filter of the same name."""
    readable = []
    for one in filters:
        problems = sieve.check([sieve.Script(one.name, one.content, one.active)])
        if not problems:
            readable.append(one)
            continue
        reason = problems[0].removeprefix(f"{one.name}: ")
        ui.warn(f"Left out the filter {one.name} of {one.address}: {reason}")
    return readable


def warn_no_filter_can_be_read() -> None:
    """Said once the whole file is known to have no readable filter, not per account: another account may have some."""
    ui.warn("None of the filters can be read, so none are imported. Fix them in the file and import them "
            "again with: mailctl filters import")
