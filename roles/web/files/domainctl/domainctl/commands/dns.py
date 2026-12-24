"""domainctl dns: the records of a domain at TransIP, and the logins domainctl changes them with, one per account."""

import sys
import time
from dataclasses import asdict
from typing import Annotated, Optional

import typer

from serverctl import system, transip, ui
from serverctl.errors import CtlError
from serverctl.transip import Entry

from ..session import Session, open_session
from .shared import AsJson, ask_domain, group

app = group("The DNS records of a domain at TransIP, and the TransIP logins to change them with.")

Login = Annotated[Optional[str], typer.Option(
    "--login", help="The TransIP account name. Asked for when left out.", show_default=False)]
KeyStdin = Annotated[bool, typer.Option(
    "--key-stdin", help="Read the private key from standard input, for scripts. In a terminal it's asked for.")]


Domain = Annotated[Optional[str], typer.Argument(
    metavar="[DOMAIN]", help="The domain, or a site's name. Asked for when left out.", show_default=False)]
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")]
Zone = Annotated[str, typer.Argument(metavar="DOMAIN", help="A domain in one of this server's TransIP accounts.",
                                     show_default=False)]
Name = Annotated[str, typer.Argument(metavar="NAME", help="The name inside the domain, like www, or @ for the "
                                                          "domain itself.", show_default=False)]
Type = Annotated[str, typer.Argument(metavar="TYPE", help="The type, like A, CNAME or TXT.", show_default=False)]
Content = Annotated[str, typer.Argument(metavar="CONTENT", help="The value, as TransIP writes it.",
                                        show_default=False)]
WithExpire = Annotated[Optional[int], typer.Option(
    "--expire", help="Its expire in seconds, to tell it from another record that is otherwise the same.",
    show_default=False)]
NewExpire = Annotated[Optional[int], typer.Option(
    "--expire", help="How long others may remember it, in seconds. What the name's other records of this type have "
                     "when left out, or an hour.", show_default=False)]

# TransIP's expire for a record that says nothing about it, in seconds.
EXPIRE = 3600
TYPES = ("A", "AAAA", "CNAME", "MX", "TXT", "SRV", "CAA", "NS", "TLSA", "SSHFP", "NAPTR", "DS", "ALIAS")


@app.command(name="list")
def list_records(domain: Zone, as_json: AsJson = False) -> None:
    """List the DNS records a domain has at TransIP.

    [dim]Example:[/] domainctl dns list example.nl
    """
    with open_session() as session:
        domain = ask_domain(domain)
        entries = client(session, read_only=True).dns_entries(domain)
    if as_json:
        ui.data([asdict(entry) for entry in entries])
        return
    for entry in sorted(entries, key=lambda entry: (entry.name != "@", entry.name, entry.type, entry.content)):
        ui.line(ui.text(entry.type, "bold"), " ", ui.text(entry.name, "cyan"), " ", ui.dim(f"{entry.expire}s"))
        ui.line(ui.text(entry.content, "green"), indent=2)


@app.command(name="add")
def add_record(domain: Zone, name: Name, record_type: Type, content: Content, expire: NewExpire = None) -> None:
    """Add one DNS record at TransIP. The domain's other records are left alone.

    [dim]Example:[/] domainctl dns add example.nl www A 192.0.2.1
    [dim]A value that starts with a dash:[/] domainctl dns add example.nl @ TXT -- -value
    """
    with open_session() as session:
        domain = ask_domain(domain)
        at_transip = client(session, read_only=False)
        entries = at_transip.dns_entries(domain)
        kind = _type(record_type)
        same_set = (entry.expire for entry in entries if _is(entry, name, kind))
        entry = Entry(name.strip(), expire if expire is not None else next(same_set, EXPIRE), kind, content)
        if any(_is(found, name, kind) and found.content == content for found in entries):
            raise CtlError(f"{domain} has that record already.")
        at_transip.add_dns_entry(domain, entry)
    ui.success(f"Added to {domain}: {_said(entry)}")


@app.command(name="change")
def change_record(domain: Zone, name: Name, record_type: Type, content: Content, expire: WithExpire = None,
                  new_name: Annotated[Optional[str], typer.Option("--new-name", show_default=False)] = None,
                  new_type: Annotated[Optional[str], typer.Option("--new-type", show_default=False)] = None,
                  new_content: Annotated[Optional[str], typer.Option("--new-content", show_default=False)] = None,
                  new_expire: Annotated[Optional[int], typer.Option("--new-expire", show_default=False)] = None,
                  ) -> None:
    """Change one DNS record at TransIP, named by what it is now. What isn't given stays as it is.

    It is one request, so there is no moment without the record.

    [dim]Example:[/] domainctl dns change example.nl www A 192.0.2.1 --new-content 192.0.2.9
    """
    with open_session() as session:
        domain = ask_domain(domain)
        at_transip = client(session, read_only=False)
        for attempt in range(transip.BUSY_RETRIES + 1):
            entries = at_transip.dns_entries(domain)
            old = _find(domain, entries, name, record_type, content, expire)
            new = Entry(old.name if new_name is None else new_name.strip(),
                        old.expire if new_expire is None else new_expire,
                        old.type if new_type is None else _type(new_type),
                        old.content if new_content is None else new_content)
            if new == old:
                ui.note("Nothing changed.")
                return
            try:
                at_transip.replace_dns_entries(domain, tuple(new if entry is old else entry for entry in entries))
                break
            except transip.Busy:
                # The zone is read again too: what was read before may be from before the change it is saving.
                if attempt == transip.BUSY_RETRIES:
                    raise
                time.sleep(transip.BUSY_WAIT)
    ui.success(f"Changed in {domain}: {_said(old)} is now {_said(new)}")


@app.command(name="remove")
def remove_record(domain: Zone, name: Name, record_type: Type, content: Content, expire: WithExpire = None,
                  yes: Yes = False) -> None:
    """Remove one DNS record at TransIP. The domain's other records are left alone.

    [dim]Example:[/] domainctl dns remove example.nl www A 192.0.2.1
    """
    with open_session() as session:
        domain = ask_domain(domain)
        at_transip = client(session, read_only=False)
        entry = _find(domain, at_transip.dns_entries(domain), name, record_type, content, expire)
        ui.confirm(f"Remove from {domain}: {_said(entry)}?", yes)
        at_transip.remove_dns_entry(domain, entry)
    ui.success(f"Removed from {domain}: {_said(entry)}")


def _type(given: str) -> str:
    kind = given.strip().upper()
    if kind not in TYPES:
        raise CtlError(f"{given} isn't a type of DNS record TransIP has.", hint=f"One of: {', '.join(TYPES)}.")
    return kind


def _is(entry: Entry, name: str, kind: str) -> bool:
    return entry.name.lower() == name.strip().lower() and entry.type == kind


def _find(domain: str, entries: list[Entry], name: str, record_type: str, content: str, expire: int | None) -> Entry:
    """The one record that is meant. Anything else changes nothing, since the zone isn't what was thought."""
    found = [entry for entry in entries if _is(entry, name, _type(record_type)) and entry.content == content
             and expire in (None, entry.expire)]
    if len(found) == 1:
        return found[0]
    raise CtlError(f"{domain} has that record more than once. Nothing was changed." if found else
                   f"{domain} doesn't have that record at TransIP. Nothing was changed.",
                   hint=f"See its records with: domainctl dns list {domain}")


def _said(entry: Entry) -> str:
    return f"{entry.name} {entry.type} {entry.content} ({entry.expire}s)"


@app.command()
def publish(domain: Domain = None, yes: Yes = False) -> None:
    """Point a domain and its www name at this server at TransIP.

    Publishes a record for a name that has none, and offers to move one that still points at the old server,
    naming what it takes away. Its zone has to be in one of this server's TransIP accounts.

    "domainctl add" and "domainctl repair" do this as part of setting a site up; this is the same thing on its
    own, for a domain whose site isn't ready yet.

    [dim]Example:[/] domainctl dns publish example.nl
    """
    from .site import publish_names  # here: site.py takes the credentials from this module

    with open_session() as session:
        publish_names(session, domain, yes)


@app.command()
def credentials(login: Login = None, key_stdin: KeyStdin = False) -> None:
    """Enter a TransIP login and key: the first one, another account's, or a new key for one already saved.

    Make a key pair in TransIP's control panel, under the API settings of the account, and put this server's
    addresses on its whitelist. The key is checked with TransIP before it is saved, readable only by root.
    A domain in another TransIP account needs that account's login too: each domain is published with the
    account it is in. mailctl and officectl on this server use the same logins, so each is entered once.

    [dim]Example:[/] domainctl dns credentials
    [dim]In a script:[/] domainctl dns credentials --login myaccount --key-stdin < transip.key
    """
    with open_session() as session:
        enter(session, login, key_stdin)


@app.command(name="accounts")
def list_accounts() -> None:
    """List the TransIP logins on this server, and whether TransIP accepts each.

    [dim]Example:[/] domainctl dns accounts
    """
    with open_session() as session:
        access = session.config.transip_access()
        saved = transip.saved_accounts(access)
        if not saved:
            ui.note("There is no TransIP login on this server yet. Enter one with: domainctl dns credentials")
            return
        table = ui.table("Login", "TransIP")
        for account in saved:
            try:
                with ui.console.status(f"Logging in to TransIP as {account.login}…"):
                    transip.Client(account, access=access, read_only=True).check()
                answer = ui.text("accepts it", "green")
            except CtlError as problem:
                answer = ui.text(problem.message, "red")
            ui.add_row(table, account.login, answer)
        ui.console.print(table)


@app.command()
def forget(login: Annotated[str, typer.Argument(help="The TransIP login to remove.", show_default=False)],
           yes: Yes = False) -> None:
    """Remove a TransIP login and its key from this server.

    Its domains can't be published here any more until it is entered again. Nothing changes at TransIP: delete
    the key pair in its control panel too if nothing else uses it.

    [dim]Example:[/] domainctl dns forget oldaccount
    """
    with open_session() as session:
        access = session.config.transip_access()
        if login not in [account.login for account in transip.saved_accounts(access)]:
            raise CtlError(f"There is no TransIP login {login} on this server.",
                           hint="See the logins with: domainctl dns accounts")
        if not ui.decide(f"Remove the TransIP login {login} from this server?", True if yes else None, "--yes",
                         default=False):
            ui.note("Nothing was removed.")
            return
        transip.forget(access, login)
        ui.success(f"Removed the TransIP login {login}.")


def saved_or_asked(session: Session) -> list[transip.Credentials]:
    """The saved TransIP logins and keys; in a terminal one is asked for when there are none yet."""
    saved = transip.saved_accounts(session.config.transip_access())
    if saved:
        return saved
    if not ui.interactive():
        raise CtlError("There is no TransIP login and key on this server yet.",
                       hint="Enter them with: domainctl dns credentials --login LOGIN --key-stdin < transip.key")
    ui.warn("There is no TransIP login and key on this server yet.")
    return [enter(session, None, False)]


def client(session: Session, read_only: bool) -> transip.Accounts:
    """Every TransIP account on this server as one: each domain is changed with the account it is in."""
    access = session.config.transip_access()
    return transip.Accounts([transip.Client(saved, access=access, read_only=read_only)
                             for saved in saved_or_asked(session)], access)


def enter(session: Session, login: str | None, key_stdin: bool) -> transip.Credentials:
    access = session.config.transip_access()
    before = [account.login for account in transip.saved_accounts(access)]
    if ui.interactive():
        _explain_key_pair()
    login = transip.login_name(ui.ask("TransIP login", login, "--login"))
    if ui.interactive():
        key = ui.ask_secret_lines("Paste the private key (it isn't shown):", "-----END")
    elif key_stdin:
        key = sys.stdin.read()
    else:
        raise CtlError("The private key is missing.",
                       hint="Pipe it in with --key-stdin, or run domainctl in a terminal to be asked.")
    with ui.console.status("Logging in to TransIP…"):
        saved = transip.save_credentials(access, login, key)
    if login in before:
        ui.success(f"TransIP accepts the key. It replaces the one {login} had.")
    elif before:
        ui.success(f"TransIP accepts the key. The domains in the account {login} are published with it from now on.")
    else:
        ui.success(f"TransIP accepts the key. domainctl logs in as {login} from now on.")
    if saved.global_key:
        ui.note("The key isn't limited to the addresses on the whitelist, so tokens that work anywhere are used.")
    return saved


def _explain_key_pair() -> None:
    try:
        ips = sorted(system.server_ips(), key=lambda ip: (ip.version, ip))
    except CtlError:
        ips = []
    ui.note("Make a key pair in TransIP's control panel, under the API settings of your account.")
    if ips:
        ui.note(f"Put this server's addresses on its whitelist: {', '.join(map(str, ips))}.")
