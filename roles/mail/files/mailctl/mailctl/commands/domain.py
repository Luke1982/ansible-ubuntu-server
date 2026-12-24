"""mailctl domain: add, list and delete mail domains."""

from .. import ui
from ..core import addresses, autodiscover, dkim, domains, forwards, mailbox, overview, ownlimits, sogo, webmail
from ..core.errors import MailctlError
from ..session import Session, open_session
from .checks import offer_the_certificate
from .shared import (
    AsJson, DeleteMail, Domain, Yes, ask_domain, attempt, decide_mail, group, how_full, recommended_records,
    warn_about_incoming_forwards,
)

app = group("Add, list and delete mail domains.")

SHOWN_ADDRESSES = 10


@app.command()
def add(domain: Domain = None) -> None:
    """Add a domain, create its DKIM key and show the DNS records to publish.

    [dim]Example:[/] mailctl domain add example.nl
    """
    with open_session() as session:
        create(session, ask_domain(domain))


def create(session: Session, domain: str) -> None:
    """Adds the domain, signs its mail and shows the records to publish. Also used by 'address add'."""
    domains.add(session.db, domain)
    problems: list[str] = []
    attempt(problems, "Couldn't create the DKIM key", lambda: dkim.create_key(session.config, domain))
    attempt(problems, "Couldn't update OpenDKIM", lambda: dkim.update_opendkim(session.config))
    records = recommended_records(session, domain, problems)
    ui.success(f"Added {domain}. Publish these DNS records for it:")
    ui.records(records)
    for problem in problems:
        ui.warn(problem)
    if not dkim.has_key(session.config, domain):
        ui.note(f"Create the DKIM key later with: mailctl dkim create {domain}")
    if session.config.transip_settings.exists():
        ui.note(f"Publish them at TransIP with: mailctl dns publish {domain}")
    ui.note(f"Once {webmail.host(domain)} points to this server, give it webmail with: mailctl webmail sync")
    offer_the_certificate(session, domain)
    ui.note(f"Check the domain's setup with: mailctl doctor {domain}")


@app.command(name="list")
def list_domains(as_json: AsJson = False) -> None:
    """List the domains with their number of addresses and forwards, disk usage and DKIM key.

    With --json each domain comes with everything 'mailctl domain show --json' gives.

    [dim]Example:[/] mailctl domain list
    """
    with open_session() as session:
        if as_json:
            ui.data(overview.of(session.config, session.db))
            return
        rows = domains.list_domains(session.db)
        keys = set(dkim.key_domains(session.config))
        usage = {row.name: mailbox.disk_usage(mailbox.domain_dir(session.config, row.name)) for row in rows}
    if not rows:
        ui.note("There are no domains yet. Add one with: mailctl domain add")
        return
    table = ui.table("Domain", ("Addresses", "right"), ("Forwards", "right"), ("Disk usage", "right"), "DKIM key")
    for row in rows:
        ui.add_row(table, row.name, str(row.addresses), str(row.forwards), ui.size(usage[row.name]), ui.yes_no(row.name in keys))
    ui.console.print(table)


@app.command()
def show(domain: Domain = None, as_json: AsJson = False) -> None:
    """Show one domain: its accounts with how full they are, and its forwards.

    With --json a domain that isn't on this server is an answer too, and not an error.

    [dim]Example:[/] mailctl domain show example.nl
    """
    with open_session() as session:
        domain = ask_domain(domain)
        if as_json and not domains.exists(session.db, domain):
            ui.data({"domain": domain, "here": False})
            return
        domains.require(session.db, domain)
        if as_json:
            ui.data(overview.of(session.config, session.db, domain)[0])
            return
        accounts = [(address, _held(session, address)) for address in addresses.list_addresses(session.db, domain)]
        rows = forwards.list_forwards(session.db, domain)
        has_key = dkim.has_key(session.config, domain)
    ui.heading(domain)
    for address, held in accounts:
        ui.line(address, "  ", ui.dim(how_full(held)), indent=2)
    for row in rows:
        ui.line(f"{row.source} → {row.destination}", indent=2)
    if not accounts and not rows:
        ui.note("It has no accounts and no forwards yet.", indent=2)
    if not has_key:
        ui.note(f"It has no DKIM key yet. Create it with: mailctl dkim create {domain}", indent=2)


def _held(session: Session, address: str) -> mailbox.Quota:
    """What the mailbox holds as Dovecot counts it, or else what its files take up."""
    try:
        found = mailbox.quota(address)
    except MailctlError:
        found = None
    return found or mailbox.Quota(mailbox.disk_usage(mailbox.home_dir(session.config, address)))


@app.command()
def delete(domain: Domain = None, delete_mail: DeleteMail = None, yes: Yes = False) -> None:
    """Delete a domain with its addresses, forwards and DKIM key.

    Asks you to type the domain to confirm, and whether to delete its stored mail too.

    [dim]Example:[/] mailctl domain delete example.nl --yes --keep-mail
    """
    with open_session() as session:
        domain = ask_domain(domain)
        forward_count = domains.get(session.db, domain).forwards
        accounts = addresses.list_addresses(session.db, domain)
        _announce(domain, accounts, forward_count)
        ui.confirm_by_typing(domain, f"Delete {domain}?", yes)
        mail = mailbox.domain_dir(session.config, domain)
        delete_mail = decide_mail(mail, delete_mail)
        incoming = forwards.to_domain(session.db, domain)

        with session.db.transaction():
            for account in accounts:
                addresses.delete(session.db, account)
            domains.delete(session.db, domain)
        for account in accounts:
            mailbox.kick(account)
        problems: list[str] = []
        webmail_data = 0
        if delete_mail:
            attempt(problems, "Couldn't delete the mail", lambda: mailbox.delete_mail(session.config, mail))
            for account in accounts:
                # Webmail keeps calendars, address books and filters of its own, outside the mail directory.
                removed = attempt(problems, f"Couldn't delete what webmail keeps for {account}",
                                  lambda account=account: sogo.remove_user(session.db, account))
                webmail_data += bool(removed and (removed.folders or removed.settings))
        attempt(problems, "Couldn't forget its sending limits",
                lambda: ownlimits.unset(session.config, domain, *accounts))
        attempt(problems, "Couldn't delete the DKIM key", lambda: dkim.delete_key(session.config, domain))
        attempt(problems, "Couldn't update OpenDKIM", lambda: dkim.update_opendkim(session.config))
        had_site = attempt(problems, "Couldn't remove the autodiscover site",
                           lambda: autodiscover.remove(session.config, domain))
        had_webmail = attempt(problems, "Couldn't remove the webmail site",
                              lambda: webmail.remove(session.config, domain))
    ui.success(f"Deleted {domain}.")
    if had_site:
        site = autodiscover.names(domain)[0]
        ui.note(f"Removed its site {site}. Its certificate stays; delete it with: certbot delete --cert-name {site}")
    if had_webmail:
        ui.note(f"Removed its webmail site {webmail.host(domain)}, with that site's certificate.")
    if webmail_data:
        ui.note(f"Webmail lost the calendars, address books and filters of {ui.plural(webmail_data, 'account')} too.")
    if mail.exists() and not delete_mail:
        ui.note(f"Its mail is kept in {mail}.")
    for problem in problems:
        ui.warn(problem)
    warn_about_incoming_forwards(incoming)


def _announce(domain: str, accounts: list[str], forward_count: int) -> None:
    """Shows what goes along with the domain."""
    parts = []
    if accounts:
        parts.append(ui.plural(len(accounts), "address", "addresses"))
    if forward_count:
        parts.append(ui.plural(forward_count, "forward"))
    if not parts:
        return
    ui.warn(f"This also deletes {' and '.join(parts)} of {domain}.")
    for account in accounts[:SHOWN_ADDRESSES]:
        ui.note(account, indent=4)
    if len(accounts) > SHOWN_ADDRESSES:
        ui.note(f"and {len(accounts) - SHOWN_ADDRESSES} more", indent=4)
