"""domainctl dns: the TransIP logins domainctl uses to publish a missing record, one per account."""

import sys
from typing import Annotated, Optional

import typer

from serverctl import system, transip, ui
from serverctl.errors import CtlError

from ..session import Session, open_session
from .shared import group

app = group("The TransIP logins used to publish a site's DNS records.")

Login = Annotated[Optional[str], typer.Option(
    "--login", help="The TransIP account name. Asked for when left out.", show_default=False)]
KeyStdin = Annotated[bool, typer.Option(
    "--key-stdin", help="Read the private key from standard input, for scripts. In a terminal it's asked for.")]


Domain = Annotated[Optional[str], typer.Argument(
    metavar="[DOMAIN]", help="The domain, or a site's name. Asked for when left out.", show_default=False)]
Yes = Annotated[bool, typer.Option("--yes", "-y", help="Don't ask for confirmation.")]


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
