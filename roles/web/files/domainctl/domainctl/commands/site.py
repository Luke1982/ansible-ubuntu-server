"""domainctl's commands for the sites themselves: add, list, delete, check and sync."""

from datetime import UTC, datetime
from pathlib import PurePosixPath

from serverctl import certbot, dnsnames, names, openlitespeed, serving, ui, users
from serverctl.dns import Check, Status
from serverctl.dnsnames import NameCheck, State
from serverctl.errors import CtlError
from serverctl.transip import NotInAccount

from ..core import certificates, hostsite, layout, nchosting, signage, sites, template
from ..core.sites import Site
from ..session import Session, open_session
from . import dns
from .shared import (
    AsJson, Domain, ExistingUser, NoDns, NoWww, Purge, SiteName, User, UserFilter, UserOption, Webroot, Yes, ask_domain,
    ask_site, ask_user, no_site, www,
)


def add(domain: Domain = None, user: UserOption = None, webroot: Webroot = None, no_www: NoWww = False,
        no_dns: NoDns = False, existing_user: ExistingUser = False, yes: Yes = False) -> None:
    """Set up a site for a domain: a Linux user, its directories, a virtual host and a certificate.

    The user and its directories are made whatever the DNS says, so the site's files can be put there before the
    domain is moved. The virtual host and the certificate need the domain to point here, since Let's Encrypt
    checks that; www is included when it points here too, and left out when it doesn't, because one name that
    doesn't resolve here would fail the whole request. A name with no record at all is offered to TransIP, if the
    domain is in that account. --no-www leaves www out altogether.

    A site is served from public_html/www in its home directory. An application whose pages are in a folder of
    its own, like Laravel's public, is given that folder with --webroot, and gets a virtual host of its own
    instead of a place in the template every other site shares.

    Run it again for the same domain to pick up where it stopped: after the DNS is moved, or after fixing a
    record. It takes over the user and directories it made itself.

    [dim]Example:[/] domainctl add example.nl
    [dim]Another user name:[/] domainctl add example.nl --user examplesite
    [dim]An application in a folder of its own:[/] domainctl add app.example.nl --webroot public_html/www/public
    [dim]Without www:[/] domainctl add app.example.nl --no-www
    """
    with open_session() as session:
        config = session.config
        domain = ask_domain(domain)
        name = names.user_name(user) if user else _free_name(config, domain, existing_user)
        existing = sites.find(config, name)
        if existing and existing.domain != domain:
            raise CtlError(f"The site {name} already serves {existing.domain}.",
                           hint=f"Choose another user name with --user, or remove it with: domainctl delete {name}")
        root = _webroot(config, name, webroot, existing)
        _reserve(config, Site(name, domain, webroot=root), existing is not None, existing_user)
        _make_home(config, Site(name, domain, webroot=root), existing_user)
        checked = _check_names(session, domain, no_dns, yes, no_www)
        if not checked[0].ready:
            # The domain still points somewhere else, so Let's Encrypt cannot check it and there is no real
            # certificate yet. The site is made all the same, with one signed here: nothing can reach it over
            # that name until the DNS moves, and this way it is a whole site on this server rather than a
            # Linux user and some directories that nothing knows about.
            site = Site(name, domain, webroot=root)
            if not certificates.exists(config, name) or certbot.made_here(config.letsencrypt_dir, name):
                certbot.sign_here(config.letsencrypt_dir, name, [domain])
            if sites.save(config, site):
                openlitespeed.restart(config.ols_root)
            ui.warn(f"{checked[0].detail} Let's Encrypt checks the same thing, so there is no certificate from "
                    f"it yet.")
            ui.success(f"{domain} is set up and {_served_from(config, site)}, with a certificate "
                       f"signed here that no browser trusts.")
            ui.note(f"Put the site's files in {config.docroot_of(name, root)}. Point {domain} at "
                    f"{_addresses(session)} and run the same command again: it then gets its real "
                    f"certificate{'' if no_www else ' and takes www along'}.")
            return
        site = Site(name, domain, tuple(found.name for found in checked[1:] if found.ready), root)
        if sites.save(config, site):
            openlitespeed.restart(config.ols_root)
            ui.success(f"{domain} is {_served_from(config, site)}.")
        _certify(config, site, checked[0])


def _webroot(config, user: str, given: str | None, existing: Site | None) -> str:
    """The folder inside the home directory the site is served from, as the site keeps it: empty for the one
    the template serves, which is what a site has unless it was given a web root of its own."""
    if given is None:
        return existing.webroot if existing else ""
    wanted = given.strip()
    home = f"{config.home(user)}/"
    if wanted.startswith(home):  # the whole path, as it is printed everywhere
        wanted = wanted[len(home):]
    wanted = wanted.strip("/")
    if wanted in ("", config.docroot):
        return ""
    if wanted.startswith("/") or ".." in PurePosixPath(wanted).parts:
        raise CtlError(f"--webroot takes a folder inside {config.home(user)}, not {given}.",
                       hint=f"Like this: --webroot {config.docroot}/public")
    return wanted


def _served_from(config, site: Site) -> str:
    """How to say where a site is served from, and by what."""
    where = f"served from {config.docroot_of(site.user, site.webroot)}"
    return f"{where}, by a virtual host of its own" if site.own_host else where


def repair(domain: Domain = None, user: UserOption = None, webroot: Webroot = None, no_www: NoWww = False,
           no_dns: NoDns = False, existing_user: ExistingUser = False, yes: Yes = False) -> None:
    """Finish or repair a site: whatever it is missing.

    The same work as "domainctl add", which only ever does what isn't there yet: the Linux user and its
    directories, the DNS records at TransIP, the virtual host, the certificate. Use it after moving a domain
    here, after fixing a record, or when "domainctl doctor" reports something.

    Takes the site's name as well as its domain.

    [dim]Example:[/] domainctl repair example.nl
    [dim]By the site's name:[/] domainctl repair example
    [dim]Serve it from another folder:[/] domainctl repair app.example.nl --webroot public_html/www/public
    """
    add(_domain_of(domain), user, webroot, no_www, no_dns, existing_user, yes)


def _domain_of(given: str | None) -> str | None:
    """The domain, whether the site's name or its domain was given."""
    if not given or "." in given:
        return given
    with open_session() as session:
        site = sites.find(session.config, given)
    return site.domain if site else given


def list_sites(user: UserFilter = None, as_json: AsJson = False) -> None:
    """List the sites on this server with their domain, user and certificate.

    [dim]Example:[/] domainctl list
    """
    with open_session() as session:
        config = session.config
        found = [site for site in sites.list_sites(config) if user is None or site.user == user]
        waiting = [name for name in sites.waiting_for_dns(config) if user is None or name == user]
        if as_json:
            now = datetime.now(UTC)
            ui.data([{"user": site.user, "domain": site.domain, "aliases": list(site.aliases),
                      "folder": str(config.docroot_of(site.user, site.webroot)),
                      "certificate": _certificate(config, site, now)} for site in found])
            return
        _warn_about_twins(config)
        if not found and not waiting:
            ui.note("There are no sites on this server yet." if user is None else f"There is no site {user}.")
            return
        now = datetime.now(UTC)
        table = ui.table("Site", "Domain", "Also", "Certificate")
        for site in found:
            ui.add_row(table, site.user, site.domain, ", ".join(site.aliases) or "–", _certificate(config, site, now))
        # A site whose files are here while its domain still points elsewhere has no virtual host yet, so it
        # would otherwise be invisible: it is here, half made, and saying so is the whole point of this line.
        for name in waiting:
            ui.add_row(table, name, "–", "–", "waiting for the DNS")
        ui.console.print(table)
        if waiting:
            ui.note(f"{ui.plural(len(waiting), 'site')} here with no virtual host yet: the files are in place "
                    f"and the domain still points somewhere else. Once it points here, finish it with: "
                    f"domainctl add DOMAIN")


def state(user: User = None) -> None:
    """Say in one word how far a site is on this server: served, made or absent.

    For a program to read, not for a person: it prints one word and nothing else.

    served: the site has a virtual host and is being served.
    made: its Linux user and its directories are here, waiting for the domain to point at this server. That is
    where "domainctl add" stops while the DNS is still elsewhere, so a site whose files are already uploaded
    reads as made until the DNS moves.
    absent: there is nothing of this site here.

    It takes the site's name, which is its Linux user, and not its domain: a site waiting for its DNS has no
    domain on this server yet.

    [dim]Example:[/] domainctl state example
    """
    with open_session() as session:
        config = session.config
        name = ask_user(user)
        if sites.find(config, name):
            ui.line("served")
        elif users.exists(name) and layout.made_by_domainctl(config, name):
            ui.line("made")
        else:
            ui.line("absent")


def delete(name: SiteName = None, purge: Purge = False, yes: Yes = False) -> None:
    """Remove a site: its virtual host and its certificate.

    The Linux user and its home directory, with the site's files, are kept unless you add --purge. A site with no
    virtual host, because add stopped before the DNS pointed here or it was deleted before, is only its user and
    directories, so those are deleted.

    Takes the site's domain as well as its name.

    [dim]Example:[/] domainctl delete example
    [dim]By its domain:[/] domainctl delete example.nl
    [dim]Files and all:[/] domainctl delete example --purge
    """
    with open_session() as session:
        config = session.config
        given = ask_site(name)
        site = _site_of(config, given)
        if not site:
            _delete_leftover(config, _leftover(config, given), yes)
            return
        what = f"the site {site.user} ({site.domain}) and its certificate"
        if purge:
            ui.warn(f"--purge also deletes {config.home(site.user)} with everything in it. This cannot be undone.")
            ui.confirm_by_typing(site.user, f"Delete {what}, the Linux user and all its files?", yes)
        else:
            ui.confirm(f"Delete {what}?", yes)
        if sites.remove(config, site.user):
            openlitespeed.restart(config.ols_root)
        ui.success(f"Removed the site {site.user}.")
        if certificates.delete(config, site.user):
            ui.success(f"Removed the certificate for {', '.join(site.names)}.")
        if purge:
            users.delete(site.user, remove_home=True)
            ui.success(f"Removed the user {site.user} and {config.home(site.user)}.")
        else:
            ui.note(f"{config.home(site.user)} and the user {site.user} are still there. "
                    f"Remove them with: domainctl delete {site.user} --purge")


def _site_of(config, given: str) -> Site | None:
    """The site with this name, or for this domain."""
    if "." not in given:
        return sites.find(config, given)
    return next((site for site in sites.list_sites(config) if site.domain == given), None)


def _leftover(config, given: str) -> str:
    """The user of a site that has no virtual host, but the user and directories domainctl makes. For a domain,
    that is the user add makes for it by default, unless that one is the site of another domain."""
    name = names.user_name_for(given) if "." in given else given
    if nchosting.find(config, name) or nchosting.made_here(config, name):
        # Its home looks like a site's from the outside, and deleting it here would take people's Nextcloud.
        raise CtlError(f"{name} is a Nextcloud, not a site.", hint=f"Remove it with: domainctl nextcloud delete {name}")
    if sites.find(config, name) or not users.exists(name) or not layout.made_by_domainctl(config, name):
        raise no_site(config, given)
    return name


def _delete_leftover(config, name: str, yes: bool) -> None:
    """A site without a virtual host is only its user and directories, so deleting it deletes those."""
    ui.warn(f"{name} has no virtual host, only its Linux user and {config.home(name)}, so those are deleted, with "
            f"everything in them. This cannot be undone.")
    ui.confirm_by_typing(name, f"Delete the Linux user {name} and all its files?", yes)
    users.delete(name, remove_home=True)
    ui.success(f"Removed the user {name} and {config.home(name)}.")


def hostname(no_dns: NoDns = False, yes: Yes = False) -> None:
    """Give this server's own name a certificate, the one Postfix and Dovecot present.

    Makes a site for the hostname that serves nothing but Let's Encrypt's challenges, the virtual host Server, and
    gets the certificate through it, at /etc/letsencrypt/live/HOSTNAME where Postfix and Dovecot look for it. They
    read it again straight away, and certbot renews it by itself after that. On a mail server the certificate keeps
    the mail.DOMAIN names mailctl put in it.

    Run it again whenever you like: it only asks for a certificate when there is none, the hostname is missing from
    it, or it is about to expire.

    [dim]Example:[/] domainctl hostname
    """
    with open_session() as session:
        config = session.config
        name = config.hostname
        found = _resolve(session, name, no_dns, yes)
        if not found.ready:
            raise CtlError(f"{found.detail} Let's Encrypt checks the same thing, so there is no certificate.",
                           hint=f"Point {name} at {_addresses(session)} and run this again.")
        ui.success(f"{name} points to this server.")
        if hostsite.publish(config, hostsite.certified(config)):
            openlitespeed.restart(config.ols_root)
            ui.success(f"The site {hostsite.NAME} answers for {name}.")
        reason = hostsite.needs_certificate(config, datetime.now(UTC))
        if not reason:
            ui.success(f"{name} has its certificate already.")
            return
        ui.note(reason)
        with ui.console.status("Checking that OpenLiteSpeed serves the site…"):
            unanswered = serving.wait_until_served(hostsite.webroot(config), name, set(found.addresses))
        for line in unanswered:
            ui.note(line)
        with ui.console.status("Asking Let's Encrypt for a certificate…"):
            hostsite.obtain(config)
        if hostsite.publish(config, True):
            openlitespeed.restart(config.ols_root)
        ui.success(f"{name} has a Let's Encrypt certificate.")
        for program in hostsite.reload_mail():
            ui.success(f"{program} presents it now.")


def doctor(user: UserFilter = None, as_json: AsJson = False) -> None:
    """Say how each site is doing: its names, its file permissions and its certificate.

    The same question mailctl's doctor answers for mail. "domainctl check" is the older name for it.

    [dim]Example:[/] domainctl doctor
    [dim]One site:[/] domainctl doctor example
    """
    with open_session() as session:
        config = session.config
        found = [site for site in sites.list_sites(config) if user is None or site.user == user]
        now = datetime.now(UTC)
        if as_json:
            ui.data([{"site": site.user, "name": result.name, "status": result.status.value,
                      "detail": result.detail} for site in found for result in _checks(session, site, now)])
            return
        _warn_about_twins(config)
        if not found:
            ui.note("There are no sites on this server yet." if user is None else f"There is no site {user}.")
            return
        for site in found:
            ui.heading(f"{site.user} — {site.domain}")
            for result in _checks(session, site, now):
                ui.line(ui.mark(result.status), " ", result.detail, indent=1)


def sync() -> None:
    """Bring OpenLiteSpeed and the file permissions of every site up to date. Run by the playbook.

    It makes sure the template block is in OpenLiteSpeed's config with every listener, that the redirect to
    HTTPS is on, and that each site's directories still let OpenLiteSpeed in. It never adds or removes a site.

    [dim]Example:[/] domainctl sync
    """
    with open_session() as session:
        config = session.config
        changed = template.set_redirect(config, True)
        if changed:
            ui.warn("The redirect to HTTPS was switched off; it is on again.")
        try:
            changed |= sites.ensure_template(config)
        except CtlError as problem:
            # A server whose listeners aren't set up yet still gets its template and permissions in order, so
            # provisioning one doesn't stop here.
            ui.warn(problem.message)
            if problem.hint:
                ui.note(problem.hint)
        _warn_about_twins(config)
        for site in sites.list_sites(config):
            if layout.apply_permissions(config, site.user, site.webroot):
                ui.success(f"Corrected the file permissions of {site.user}.")
                changed = True
            # A site whose own files have arrived since keeps its placeholder in front of them otherwise.
            if (config.docroot_of(site.user, site.webroot) / "index.html").exists() and \
                    layout.remove_placeholder(config, site.user, site.webroot) and \
                    not (config.docroot_of(site.user, site.webroot) / "index.html").exists():
                ui.success(f"Took the placeholder page away from {site.user}: its own index is there now.")
                changed = True
        from .nextcloud import sync_all  # here: nextcloud.py takes the DNS steps from this module

        changed |= sync_all(config)
        if changed:
            openlitespeed.restart(config.ols_root)
        # Ansible reads this line to tell whether anything changed.
        if changed:
            ui.success("Changed the web sites.")
        else:
            ui.note("Nothing changed.")


def _warn_about_twins(config) -> None:
    """A template with the same name in another case holds sites domainctl says nothing about: OpenLiteSpeed keeps
    the two apart, so they are missing from every listing here, and from everything domainctl does."""
    lines = sites.read(config)
    others = sites.twins(config, lines)
    if not others:
        return
    ours = sites.managed(config, lines)
    ui.warn(f"OpenLiteSpeed has another template named {', '.join(others)}, which is {ours} in another case. "
            f"domainctl manages {ours}; the sites in the other one are left alone and are not listed here.")
    ui.note(f"Move its members into {ours}, or delete the empty template, in WebAdmin.")


def _free_name(config, domain: str, existing_user: bool) -> str:
    """The user name a domain gets by default, or an error naming what is in the way."""
    name = names.user_name_for(domain)
    site = sites.find(config, name)
    if site and site.domain == domain:
        return name  # the same site again: adding it once more picks up where it stopped
    if site:
        raise CtlError(f"The name {name}, taken from {domain}, is the site for {site.domain}.",
                       hint=f"Choose another one with --user, or remove that site with: domainctl delete {name}")
    if users.exists(name) and not existing_user and not layout.made_by_domainctl(config, name):
        # A server being moved to domainctl has the user and its files already; that is what --existing-user is for.
        raise CtlError(f"There is already a Linux user {name}, taken from {domain}, but no site for it.",
                       hint=f"Give it this site with: domainctl add {domain} --existing-user\n"
                            f"Or make a site under another name with --user.")
    return names.user_name(name)


def _check_names(session: Session, domain: str, no_dns: bool, yes: bool, no_www: bool = False) -> list[NameCheck]:
    """Where the domain and its www name point. The domain has to point here; www may be left out, and is left
    out altogether for a site that doesn't want it."""
    wanted = (domain,) if no_www else (domain, www(domain))
    found = [_resolve(session, name, no_dns, yes) for name in wanted]
    if found[0].state is State.UNKNOWN:
        raise CtlError(f"Can't tell where {domain} points: {found[0].detail}",
                       hint="Try again when DNS answers.")
    if not found[0].ready:
        return found  # the caller sets up what doesn't depend on the DNS and says what is left to do
    ui.success(f"{domain} points to this server.")
    if no_www:
        ui.note(f"{www(domain)} is left out, as asked.")
    elif found[1].ready:
        ui.success(f"{www(domain)} points here too, so it is included.")
    else:
        ui.warn(f"{found[1].detail} It is left out; run the command again once it points here.")
    return found


def publish_names(session: Session, domain: str | None, yes: bool) -> None:
    """Points the domain and its www name at this server at TransIP, for "domainctl dns publish"."""
    domain = _domain_of(ask_domain(domain))
    found = [_resolve(session, name, no_dns=False, yes=yes) for name in (domain, www(domain))]
    for check in found:
        if check.ready:
            ui.success(f"{check.name} points to this server.")
        else:
            ui.warn(check.detail)
    if found[0].ready:
        ui.note(f"Finish the site with: domainctl repair {domain}")


def _resolve(session: Session, name: str, no_dns: bool, yes: bool) -> NameCheck:
    """Looks the name up, and offers to put it right at TransIP: a record for a name that has none, or the move
    of a name that still points at the old server."""
    found = dnsnames.check(session.resolver, name, session.server_ips)
    if found.state not in (State.MISSING, State.ELSEWHERE) or no_dns:
        return found
    ips = dnsnames.publishable_ips(session.server_ips)
    if not ips:
        return found
    moving = found.state is State.ELSEWHERE
    where = ", ".join(str(ip) for ip in sorted(ips, key=lambda ip: (ip.version, ip)))
    question = (f"{found.detail} Move it to this server ({where}) at TransIP? Visitors go here once the old "
                f"record has expired." if moving else
                f"{name} has no DNS record. Publish one at TransIP, pointing here?")
    if not ui.interactive() and not yes:
        ui.note(f"{found.detail} Add --yes to {'move it' if moving else 'publish one'} at TransIP without being "
                f"asked.")
        return found
    # Moving a name takes a site that is live elsewhere off the internet, so it is never the default answer.
    if not ui.decide(question, True if yes else None, "--yes", default=not moving):
        return found
    try:
        # The login and key are asked for before the spinner starts: a question underneath it is one nobody
        # can see, so it looks like the tool has hung while it waits for an answer.
        client = dns.client(session, read_only=False)
        with ui.console.status(f"Changing {name} at TransIP…"):
            if moving:
                zone, replaced, added = dnsnames.repoint(client, name, ips)
            else:
                zone, added = dnsnames.publish(client, name, ips)
                replaced = ()
    except (CtlError, NotInAccount) as problem:
        ui.warn(f"Couldn't change {name}: {problem.message}")
        if problem.hint:
            ui.note(problem.hint)
        return found
    for entry in replaced:
        ui.note(f"Took away the {entry.type} record of {name}: {entry.content}")
    ui.success(f"Published {len(added)} record(s) for {name} in the zone {zone}.")
    with ui.console.status(f"Waiting until {name} resolves here…"):
        return dnsnames.wait_until_resolving(session.resolver, name, session.server_ips)


def _reserve(config, site: Site, is_retry: bool, existing_user: bool) -> None:
    """Checks that nothing else on this server already answers to the site's names."""
    lines = sites.read(config)
    clash = sites.taken_by_another(config, site.names, site.user, lines) or signage.serving(config, site.names) \
        or nchosting.serves_one_of(config, site.names, lines)
    if clash:
        raise CtlError(clash, hint="Remove it first, or choose another domain.")
    if is_retry or existing_user or not users.exists(site.user) or layout.made_by_domainctl(config, site.user):
        return
    raise CtlError(f"There is already a Linux user {site.user} on this server, but no site for it.",
                   hint="Add --existing-user to use it and its home directory, or another name with --user.")


def _make_home(config, site: Site, existing_user: bool) -> None:
    if not users.exists(site.user):
        users.create(site.user, config.home(site.user), config.user_shell)
        ui.success(f"Made the user {site.user} with {config.home(site.user)}, without a password.")
    docroot = config.docroot_of(site.user, site.webroot)
    had_placeholder = (docroot / "index.html").exists()
    layout.create(config, site.user, site.domain, site.webroot)
    if had_placeholder and not (docroot / "index.html").exists():
        ui.success(f"Took the placeholder page away: {site.domain} has an index of its own now.")
    if layout.apply_permissions(config, site.user, site.webroot):
        ui.success(f"{config.web_user} may read {docroot} and write in {config.logs_of(site.user)}.")


def _certify(config, site: Site, domain_check: NameCheck) -> None:
    """Gets the site's certificate, once OpenLiteSpeed really answers for it on port 80."""
    dropped = []
    if certificates.exists(config, site.user):
        found = certbot.read(certificates.path(config, site.user))
        missing = [name for name in site.names if not certbot.covers(found, name)]
        # A name the site doesn't serve any more has to come off the certificate: certbot proves every name in
        # it when it renews, and nothing here answers for that one, so every renewal from now on would fail.
        dropped = [name for name in found.names if name not in site.names]
        if not missing and not dropped:
            ui.success(f"The certificate already covers {', '.join(site.names)}.")
            return
        if missing:
            ui.note(f"The certificate doesn't cover {', '.join(missing)} yet, so it is extended.")
        if dropped:
            ui.note(f"The certificate still covers {', '.join(dropped)}, which the site doesn't serve any "
                    f"more, so a new one is asked for without it.")
    with ui.console.status("Checking that OpenLiteSpeed serves the site…"):
        unanswered = serving.wait_until_served(config.docroot_of(site.user, site.webroot), site.domain,
                                               set(domain_check.addresses))
    for line in unanswered:
        ui.note(line)
    try:
        with ui.console.status("Asking Let's Encrypt for a certificate…"):
            certificates.obtain(config, site, force=bool(dropped))
    except CtlError as problem:
        ui.warn(problem.message)
        ui.note(f"The site is up over HTTP. Fix the reason above and run: domainctl repair {site.domain}")
        return
    openlitespeed.restart(config.ols_root)
    ui.success(f"https://{site.domain} is live with a Let's Encrypt certificate.")


def _certificate(config, site: Site, now: datetime) -> str:
    path = certificates.path(config, site.user)
    if not certificates.exists(config, site.user):
        return "none"
    if certbot.problem(path, site.names, now):
        return "problem"
    return f"until {certbot.read(path).expires:%Y-%m-%d}"


def _checks(session: Session, site: Site, now: datetime):
    config = session.config
    for name in site.names:
        found = dnsnames.check(session.resolver, name, session.server_ips)
        status = Status.OK if found.ready else (Status.WARN if found.state is State.UNKNOWN else Status.FAIL)
        yield Check(name, status, f"{name} points to this server." if found.ready else found.detail)
    if site.own_host:
        yield Check("Web root", Status.OK,
                    f"Served from {config.docroot_of(site.user, site.webroot)}, by a virtual host of its own.")
    wrong = layout.missing_permissions(config, site.user, site.webroot)
    if wrong:
        paths = ", ".join(str(path) for path in wrong)
        yield Check("Permissions", Status.FAIL,
                    f"{config.web_user} can't reach the site's files the way it should: {paths}. "
                    f"Correct it with: domainctl sync")
    else:
        yield Check("Permissions", Status.OK, f"{config.web_user} may read the site's files.")
    if not certificates.exists(config, site.user):
        yield Check("Certificate", Status.FAIL,
                    f"There is no certificate, so {site.domain} is only served over HTTP. "
                    f"Get one with: domainctl repair {site.domain}")
        return
    invalid = certbot.problem(certificates.path(config, site.user), site.names, now)
    if invalid:
        yield Check("Certificate", Status.FAIL, f"{invalid} Renew it with: certbot renew")
    else:
        expires = certbot.read(certificates.path(config, site.user)).expires
        yield Check("Certificate", Status.OK, f"The certificate is valid until {expires:%Y-%m-%d}.")


def _addresses(session: Session) -> str:
    return ", ".join(str(ip) for ip in sorted(session.server_ips, key=lambda ip: (ip.version, ip)))
