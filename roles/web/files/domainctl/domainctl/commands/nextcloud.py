"""domainctl nextcloud: Nextclouds, each at a domain of its own, keeping the files people put in them in a bucket at
Scaleway."""

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Optional

import typer

from serverctl import certbot, dnsnames, mariadb, names, openlitespeed, passwords, serving, system, ui, users
from serverctl.dns import Check, Status
from serverctl.dnsnames import NameCheck, State
from serverctl.errors import CtlError

from ..config import Config
from ..core import collabora, nchosting, ncimport, nextcloud, s3, scaleway, signage, sites
from ..core.nchosting import Nextcloud
from ..session import Session, open_session
from . import site
from .shared import AsJson, Domain, NoDns, Yes, ask_domain, group

app = group("Nextclouds: each at a domain of its own, with its files in a bucket at Scaleway.")

UserOption = Annotated[Optional[str], typer.Option(
    "--user", "-u", show_default=False,
    help="The Linux user to make for the Nextcloud, which its database is named after too. Taken from the domain "
         "when left out.")]
NameArgument = Annotated[Optional[str], typer.Argument(
    metavar="[NAME]", help="The Nextcloud's name or its domain. Asked for when left out.", show_default=False)]
NameFilter = Annotated[Optional[str], typer.Argument(
    metavar="[NAME]", help="Only this Nextcloud, by its name or its domain.", show_default=False)]
BucketOption = Annotated[Optional[str], typer.Option(
    "--bucket", show_default=False,
    help="The bucket at Scaleway its files go in. nextcloud-DOMAIN, with hyphens for dots, when left out.")]
Admin = Annotated[str, typer.Option("--admin", help="The name of the first administrator.")]
From = Annotated[Path, typer.Option(
    "--from", show_default=False,
    help="The old Nextcloud's directory, the one with occ and config/config.php in it: on this server, or a copy "
         "of it brought here.")]
Dump = Annotated[Optional[Path], typer.Option(
    "--dump", show_default=False,
    help="A dump of its database (.sql or .sql.gz). Leave it out for a Nextcloud whose database is on this server: "
         "that one is copied.")]
Data = Annotated[Optional[Path], typer.Option(
    "--data", show_default=False,
    help="Where its data directory is on this server, when that isn't where its settings say: a copy brought "
         "from the old server.")]
Purge = Annotated[bool, typer.Option(
    "--purge", help="Also delete its database, its Linux user and its home directory. The bucket is left alone.")]
AccessKey = Annotated[Optional[str], typer.Option(
    "--access-key", show_default=False, help="The access key, SCW and 17 more. Asked for when left out.")]
SecretStdin = Annotated[bool, typer.Option(
    "--secret-stdin", help="Read the secret key from standard input, for scripts. In a terminal it is asked for.")]
# How long ago the background jobs may last have run before it is worth saying so: Nextcloud asks for them every
# five minutes, and says so itself on its overview page after an hour.
CRON_OVERDUE = 3600
LOG_ERRORS = 5  # the errors of the last week shown under Nextcloud's own check, which only counts them
POSTFIX = Path("/usr/sbin/postfix")


@app.command()
def add(domain: Domain = None, user: UserOption = None, bucket: BucketOption = None, admin: Admin = "admin",
        no_dns: NoDns = False, yes: Yes = False) -> None:
    """Set up a Nextcloud at a domain of its own, with its files in a bucket at Scaleway.

    It gets a Linux user and a home directory of its own, a database, a pool of PHP only it uses, a virtual host
    with a Let's Encrypt certificate, the background jobs Nextcloud needs, and an empty bucket of its own at
    Scaleway, made for it when it isn't there, in a project of its own with a key that may use nothing else. Its
    settings are the ones Nextcloud's administration manual recommends: Redis and APCu for its cache and its
    locks, cron for its jobs, addresses without index.php, and PHP with room for big uploads and long jobs.

    The domain has to point here first: Let's Encrypt checks it. A name with no record at all is offered to
    TransIP. The Scaleway key its project and key are made with is asked for the first time, and kept for the
    next one.

    Run it again for the same domain to finish or repair it: it only ever does what isn't there yet, and puts
    domainctl's settings back. That is also how an imported Nextcloud gets its certificate once its domain has
    moved here.

    [dim]Example:[/] domainctl nextcloud add cloud.example.nl
    [dim]Another bucket:[/] domainctl nextcloud add cloud.example.nl --bucket example-cloud
    """
    with open_session() as session:
        config = session.config
        _require_php(config)
        domain = ask_domain(domain)
        found_nextcloud = _nextcloud_for(config, domain, user)
        others = nchosting.other_hosts(found_nextcloud, nchosting.read(config))
        if others:
            raise CtlError(f"{domain} is already served by {', '.join(others)}.",
                           hint="Remove it first, or bring that Nextcloud in with: domainctl nextcloud import")
        found = site._resolve(session, domain, no_dns, yes)
        if found.state is State.UNKNOWN:
            raise CtlError(f"Can't tell where {domain} points: {found.detail}", hint="Try again when DNS answers.")
        ready = nextcloud.code_here(config, found_nextcloud.user) and users.exists(found_nextcloud.user) and \
            nextcloud.installed(config, found_nextcloud)
        if not found.ready and not ready:
            raise CtlError(f"{found.detail} Let's Encrypt checks the same thing.",
                           hint=f"Point {domain} at {site._addresses(session)} and run this again.")
        if found.ready:
            ui.success(f"{domain} points to this server.")
        _make_room(config, found_nextcloud)
        password = ""
        if not nextcloud.code_here(config, found_nextcloud.user):
            with ui.console.status("Downloading Nextcloud…") as status:
                release = nextcloud.newest(nextcloud.releases(config))
                done = nextcloud.put_code_in_place(config, found_nextcloud, release,
                                                   _progress(status, f"Nextcloud {nextcloud.shown(release)}"))
            ui.success(f"Nextcloud {done} is in {config.docroot_of(found_nextcloud.user)}.")
        if nextcloud.installed(config, found_nextcloud):
            if bucket:
                ui.warn("--bucket is for a new Nextcloud; this one keeps its files where they are.")
        else:
            password = _install(session, found_nextcloud, bucket, admin, yes)
        _finish(config, found_nextcloud)
        live = _serve(session, found_nextcloud, found)
        if live:
            ui.success(f"{found_nextcloud.url} is ready.")
        if password:
            ui.console.print(f"\n  address   {found_nextcloud.url}\n  user      {admin}\n  password  {password}\n")
            ui.note("Write the password down: it is not stored anywhere else and this is the only time it is shown. "
                    "It can be changed in Nextcloud itself.")


@app.command(name="import")
def import_nextcloud(domain: Domain = None, source: From = ..., dump: Dump = None, data: Data = None,
                     user: UserOption = None, bucket: BucketOption = None, no_dns: NoDns = False,
                     yes: Yes = False) -> None:
    """Bring in a Nextcloud from another server, or one set up by hand on this one, at the domain given.

    It becomes a Nextcloud like the ones "domainctl nextcloud add" makes, with the same users, files, shares and
    apps, on the release it had: "domainctl nextcloud update" takes it on from there.

    --from is the old Nextcloud's directory, with occ and config/config.php in it. Its database comes from --dump,
    or, for a Nextcloud on this server, from its own database, which is copied. Before it is copied, a Nextcloud on
    this server is put in maintenance mode, and it stays there: the new one takes its place, and its domain too.

    A Nextcloud that keeps its files in an S3 bucket keeps that bucket, and nothing is copied. One that keeps them
    in its data directory has them copied into a bucket of its own at Scaleway: --data says where that directory is
    on this server, when it isn't where the old settings say. That copy can take hours; run the same command again
    if it stops, and it goes on with what is still missing.

    [dim]From this server:[/] domainctl nextcloud import nc.example.nl --from /home/ncexample/public_html/www --user cloudexample
    [dim]From a copy:[/] domainctl nextcloud import cloud.example.nl --from /root/import/nextcloud --dump /root/import/nextcloud.sql --data /root/import/data
    """
    with open_session() as session:
        config = session.config
        _require_php(config)
        domain = ask_domain(domain)
        old = ncimport.read_source(config, source)
        refused = ncimport.refusals(old)
        if refused:
            raise CtlError(f"The Nextcloud in {old.directory} can't be imported. {' '.join(refused)}")
        found_nextcloud = _nextcloud_for(config, domain, user)
        take_from = _host_to_take_over(config, found_nextcloud, yes)
        ui.success(f"Nextcloud {old.settings.get('version')} is in {old.directory}.")
        data_here = _where_the_files_are(config, old, data, bucket)
        _quiet(config, old, dump, yes)
        _make_room(config, found_nextcloud)
        if not nextcloud.code_here(config, found_nextcloud.user):
            with ui.console.status(f"Downloading Nextcloud {nextcloud.shown(old.version)}…") as status:
                done = nextcloud.put_code_in_place(config, found_nextcloud, old.version,
                                                   _progress(status, f"Nextcloud {nextcloud.shown(old.version)}"))
            ui.success(f"Nextcloud {done} is in {config.docroot_of(found_nextcloud.user)}, the release it had.")
        copied = ncimport.copy_apps(config, found_nextcloud, old)
        nchosting.create(config, found_nextcloud.user)
        if copied:
            ui.success(f"Copied the {ui.plural(len(copied), 'app')} it installed itself: {', '.join(copied)}.")
        # The settings file is written right after the database is read in, so one that is there says the
        # database is whole: a run that stopped halfway through reading it in reads it in again.
        if ncimport.settings_in_place(config, found_nextcloud):
            ui.success("Its database and its settings are in place from an earlier run.")
        else:
            db_password = _read_database_in(config, found_nextcloud, old, dump, yes)
            if not old.in_bucket and ncimport.encrypted(found_nextcloud, old):
                raise CtlError("Its server-side encryption is on, and this import doesn't move the keys that go "
                               "with its files.",
                               hint="Decrypt them on the old server first (occ encryption:decrypt-all).")
            _write_imported_settings(config, found_nextcloud, old, db_password, data_here, bucket)
        if not old.in_bucket:
            _copy_files(config, found_nextcloud, old, data_here)
        if nextcloud.needs_upgrade(config, found_nextcloud):
            with ui.console.status("Bringing its database up to date…"):
                nextcloud.upgrade(config, found_nextcloud)
            ui.success("Brought its database up to date.")
        # Still in maintenance mode, since its tables may be changed: an upgrade takes it out of it at the end.
        nextcloud.occ(config, found_nextcloud, "maintenance:mode", "--on")
        _optimize(config, found_nextcloud)
        nextcloud.occ(config, found_nextcloud, "maintenance:mode", "--off")
        _finish(config, found_nextcloud)
        found = site._resolve(session, domain, no_dns, yes)
        if found.state is State.UNKNOWN:
            ui.warn(f"Can't tell where {domain} points: {found.detail}")
        elif found.ready:
            ui.success(f"{domain} points to this server.")
        live = _serve(session, found_nextcloud, found, take_from)
        ui.success(f"The Nextcloud from {old.directory} is {found_nextcloud.user} now"
                   f"{f', at {found_nextcloud.url}' if live else ''}.")
        if dump is None:
            ui.note(f"The old one in {old.directory} stays in maintenance mode, with its database "
                    f"{old.database}. Remove both once the new one has been used for a while.")


@app.command(name="list")
def list_nextclouds(as_json: AsJson = False) -> None:
    """List the Nextclouds on this server, with their version and certificate.

    With --json also whether Collabora lets each in: null on a server without Collabora.

    [dim]Example:[/] domainctl nextcloud list
    """
    with open_session() as session:
        config = session.config
        found = nchosting.all_nextclouds(config)
        if as_json:
            now, office = datetime.now(UTC), collabora.present(config)
            ui.data([{"name": each.user, "domain": each.domain, "version": nextcloud.version(config, each.user),
                      "certificate": _certificate(config, each, now),
                      "office": collabora.lets_in(config, each.domain) if office else None} for each in found])
            return
        if not found:
            ui.note("There are no Nextclouds on this server yet. Add one with: domainctl nextcloud add DOMAIN")
            return
        now = datetime.now(UTC)
        table = ui.table("Name", "Domain", "Nextcloud", "Certificate")
        for each in found:
            ui.add_row(table, each.user, each.domain, nextcloud.version(config, each.user) or "–",
                       _certificate(config, each, now))
        ui.console.print(table)


@app.command()
def doctor(name: NameFilter = None, as_json: AsJson = False) -> None:
    """Say how each Nextcloud is doing: its name, certificate, settings, jobs and bucket, and what Nextcloud's own
    checks find, the ones its overview page shows.

    [dim]Example:[/] domainctl nextcloud doctor
    [dim]One of them:[/] domainctl nextcloud doctor cloud.example.nl
    """
    with open_session() as session:
        config = session.config
        found = [each for each in nchosting.all_nextclouds(config) if name in (None, each.user, each.domain)]
        now = datetime.now(UTC)
        if as_json:
            ui.data([{"nextcloud": each.domain, "name": result.name, "status": result.status.value,
                      "detail": result.detail} for each in found for result in _checks(session, each, now)])
            return
        if not found:
            ui.note("There are no Nextclouds on this server yet." if name is None
                    else f"There is no Nextcloud {name}.")
            return
        for each in found:
            ui.heading(f"{each.user} — {each.domain}")
            for result in _checks(session, each, now):
                ui.line(ui.mark(result.status), " ", result.detail, indent=1)


@app.command(name="occ", context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def run_occ(context: typer.Context, name: NameArgument = None) -> None:
    """Run Nextcloud's own occ command for one of them, as the user its PHP runs as.

    Everything after the name is handed to occ as it is. Run it without arguments to see what occ can do.

    [dim]Example:[/] domainctl nextcloud occ cloud.example.nl status
    [dim]A new password:[/] domainctl nextcloud occ cloud.example.nl user:resetpassword admin
    """
    with open_session() as session:
        config = session.config
        found = _find(config, ui.ask("Nextcloud", name, "NAME"))
        if not nextcloud.code_here(config, found.user):
            raise CtlError(f"There are no Nextcloud files in {config.docroot_of(found.user)}.",
                           hint=f"Set it up again with: domainctl nextcloud add {found.domain}")
        # occ itself, with the terminal: this is that command, not a report about it, and some of its commands
        # ask questions.
        status = nextcloud.occ_in_terminal(config, found, *context.args)
    if status:
        raise typer.Exit(status)


@app.command()
def update(name: NameFilter = None, yes: Yes = False) -> None:
    """Put the next Nextcloud release in place and bring its database up to date.

    One step per run: the newest release of the major version it has, and from there the newest of the next one.
    Nextcloud never skips a major version. The files of a Nextcloud are root's and it may only read them, so it
    can't update itself: this lays out the release with its own settings and apps in it, swaps the two, and runs
    the upgrade. The old files are kept beside it, so a release that turns out to be wrong can be put back.

    It is in maintenance mode while that runs, which is a minute or two.

    [dim]Example:[/] domainctl nextcloud update cloud.example.nl
    [dim]All of them:[/] domainctl nextcloud update
    """
    with open_session() as session:
        config = session.config
        found = [each for each in nchosting.all_nextclouds(config) if name in (None, each.user, each.domain)]
        if not found:
            raise _not_found(config, name) if name else CtlError(
                "There are no Nextclouds on this server yet.", hint="Add one with: domainctl nextcloud add DOMAIN")
        with ui.console.status("Looking up Nextcloud's releases…"):
            available = nextcloud.releases(config)
        for each in found:
            ui.heading(f"{each.user} — {each.domain}")
            if not nextcloud.installed(config, each):
                ui.warn("It isn't set up, so there is nothing to update. Leaving it as it is.")
                continue
            here = nextcloud.parse_version(nextcloud.version(config, each.user))
            target = nextcloud.next_step(here, available) if here else None
            if target is None:
                ui.success(f"Nextcloud {nextcloud.version(config, each.user)} is the newest there is for it.")
                continue
            ui.confirm(f"Update the Nextcloud at {each.domain} from {nextcloud.shown(here)} to "
                       f"{nextcloud.shown(target)}?", yes)
            nextcloud.occ(config, each, "maintenance:mode", "--on")
            try:
                with ui.console.status(f"Fetching Nextcloud {nextcloud.shown(target)}…") as status:
                    kept = nextcloud.replace_code(config, each, target,
                                                  _progress(status, f"Nextcloud {nextcloud.shown(target)}"))
                ui.success(f"Nextcloud {nextcloud.shown(target)} is in place; the files of "
                           f"{nextcloud.shown(here)} are in {kept}.")
                with ui.console.status("Bringing its database up to date…"):
                    nextcloud.upgrade(config, each)
            finally:
                nextcloud.occ(config, each, "maintenance:mode", "--off")
            _finish(config, each)
            ui.success(f"{each.url} runs Nextcloud {nextcloud.version(config, each.user)}.")
            after = nextcloud.next_step(target, available)
            if after:
                ui.note(f"Nextcloud {nextcloud.shown(after)} is out too: run the same command again to go on to it.")
            ui.note(f"Delete {kept} once the new release has been used for a few days.")


@app.command()
def optimize(name: NameArgument = None, yes: Yes = False) -> None:
    """Put right what a Nextcloud brought from another server, and what Nextcloud's own checks ask of its database.

    An import does this by itself; this is for a Nextcloud that came here before that, or one whose checks
    complain. It is in maintenance mode while its tables are changed, which on a big one takes minutes:

    - the settings that only belonged to its old server go: the proxies in front of it, and debug mode;
    - tables an old MySQL stored compressed are stored as Nextcloud wants them;
    - its database is made to take 4-byte characters, like emoji in file names, when it doesn't yet;
    - the file ids that are still small numbers become big ones;
    - Nextcloud's own repair steps run, the slow ones too, for its mimetypes and its tags;
    - and domainctl's own settings are put back, as add does.

    What Nextcloud's own checks still find is said at the end.

    [dim]Example:[/] domainctl nextcloud optimize cloud.example.nl
    """
    with open_session() as session:
        config = session.config
        found = _find(config, ui.ask("Nextcloud", name, "NAME"))
        if not nextcloud.installed(config, found):
            raise CtlError(f"The Nextcloud at {found.domain} isn't set up, so there is nothing to put right.",
                           hint=f"Set it up with: domainctl nextcloud add {found.domain}")
        ui.confirm(f"Put the Nextcloud at {found.domain} in maintenance mode while this runs? Nobody can use it "
                   f"until it is done.", yes)
        nextcloud.occ(config, found, "maintenance:mode", "--on")
        try:
            _optimize(config, found)
        finally:
            nextcloud.occ(config, found, "maintenance:mode", "--off")
        _finish(config, found)
        _cron_said(config, found)
        problems = nextcloud.setup_checks(config, found)
        for _severity, check, description in problems:
            ui.warn(f"{check}: {description}")
        for count, when, what in nextcloud.log_errors(config, found)[:LOG_ERRORS]:
            ui.line(f"{count}× {when}  {what}", indent=1)
        if not problems:
            ui.success("Nextcloud's own checks find nothing wrong.")


Off = Annotated[bool, typer.Option("--off", help="Take Office away: Collabora no longer lets it in.")]


@app.command()
def office(name: NameArgument = None, off: Off = False, yes: Yes = False) -> None:
    """Give a Nextcloud Office, in the Collabora of this server, or take it away again with --off.

    No Nextcloud has it until this is run for it. With it, Nextcloud Office is switched on and opens documents in
    the Collabora at the name this server's settings give, and Collabora lets the Nextcloud in. --off takes it out
    of Collabora and switches Nextcloud Office off. Collabora is restarted either way, which closes the documents
    open in it, so it asks first.

    [dim]Example:[/] domainctl nextcloud office cloud.example.nl
    [dim]Take it away:[/] domainctl nextcloud office cloud.example.nl --off
    """
    with open_session() as session:
        config = session.config
        found = _find(config, ui.ask("Nextcloud", name, "NAME"))
        if not collabora.present(config):
            raise CtlError("This server has no Collabora for its Nextclouds.",
                           hint="Set nextcloud_office_host in this server's playbook to the name of the Collabora "
                                "here, and run it.")
        if off:
            if collabora.lets_in(config, found.domain):
                ui.confirm(f"Take Office away from {found.domain}? Collabora is restarted, which closes the documents "
                           f"open in it.", yes)
                collabora.disallow(config, found.domain)
                collabora.restart(config)
                ui.success(f"Collabora no longer lets {found.domain} in.")
            for line in nextcloud.disconnect_office(config, found):
                ui.success(line)
            return
        if not collabora.lets_in(config, found.domain):
            ui.confirm(f"Give {found.domain} Office in the Collabora at {config.office_host}? Collabora is restarted, "
                       f"which closes the documents open in it.", yes)
        for line in nextcloud.remove_built_in_office(config, found):
            ui.success(line)
        for line in nextcloud.connect_office(config, found, _wopi_addresses()):
            ui.success(line)
        if collabora.allow(config, found.domain):
            collabora.restart(config)
            ui.success(f"Collabora lets {found.domain} in now.")
        else:
            ui.success(f"{found.domain} has Office in the Collabora at {config.office_host}.")


@app.command()
def delete(name: NameArgument = None, purge: Purge = False, yes: Yes = False) -> None:
    """Take a Nextcloud off this server: its virtual host, its certificate, its PHP settings and its jobs.

    Its home directory and its database are kept unless you add --purge, so the same command that made it can set
    it up again. The bucket with the files people keep in it is never deleted here: that is done in Scaleway's
    console, once you are sure.

    [dim]Example:[/] domainctl nextcloud delete cloud.example.nl
    [dim]Database and home directory too:[/] domainctl nextcloud delete cloud.example.nl --purge
    """
    with open_session() as session:
        config = session.config
        given = ui.ask("Nextcloud", name, "NAME")
        found = nchosting.find(config, given)
        if not found:
            _delete_leftover(config, given, yes)
            return
        where = _bucket_of(config, found)
        if purge:
            ui.warn(f"--purge deletes the database {found.user} and {config.home(found.user)} with everything in "
                    f"it. This cannot be undone.")
            ui.confirm_by_typing(found.user, f"Delete the Nextcloud at {found.domain}, its database and its home?",
                                 yes)
        else:
            ui.confirm(f"Take the Nextcloud at {found.domain} off this server?", yes)
        if nchosting.remove(config, found):
            openlitespeed.restart(config.ols_root)
            ui.success(f"OpenLiteSpeed no longer serves {found.domain}.")
        if certbot.delete(config.letsencrypt_dir, found.user):
            ui.success(f"Removed the certificate for {found.domain}.")
        if nextcloud.remove_cron(config, found):
            ui.success("Stopped its background jobs.")
        if nchosting.remove_php_settings(config, found.user):
            ui.success("Removed the settings of its PHP.")
        if collabora.present(config) and collabora.disallow(config, found.domain):
            collabora.restart(config)
            ui.success(f"Collabora no longer lets {found.domain} in.")
        if purge:
            mariadb.drop_database(found.user)
            ui.success(f"Removed the database {found.user} and its MariaDB user.")
            users.delete(found.user, remove_home=True)
            ui.success(f"Removed the Linux user {found.user} and {config.home(found.user)}.")
        else:
            ui.note(f"{config.home(found.user)}, the database {found.user} and the Linux user are still there. "
                    f"Remove them with: domainctl nextcloud delete {found.user} --purge")
        if where:
            ui.note(f"Its files are still in the bucket {where}{_project_of(config, found)} at Scaleway. Delete "
                    f"that in Scaleway's console once you are sure nothing in it is needed.")


@app.command()
def credentials(access_key: AccessKey = None, secret_stdin: SecretStdin = False) -> None:
    """Enter the Scaleway key each Nextcloud's project, key and bucket are made with, or replace it.

    Make it in Scaleway's console, under IAM: an application with a policy that gives it the permission set
    IAMManager for the whole organization, and an API key of that application. It needs no preferred project. The
    key is checked with Scaleway before it is saved, readable only by root. It never goes into a Nextcloud: each one
    gets a key of its own, which may only use the project its bucket is in.

    [dim]Example:[/] domainctl nextcloud credentials
    [dim]In a script:[/] domainctl nextcloud credentials --access-key SCWXXXXXXXXXXXXXXXXX --secret-stdin < secret
    """
    with open_session() as session:
        _enter_credentials(session.config, access_key, secret_stdin)


# --- Steps shared by add and import --------------------------------------------------------------------------

def _progress(status, what: str):
    """What the line under a download says as it comes in, and once it is all there, that it is unpacked."""
    def said(done: int, total: int) -> None:
        if total and done >= total:
            status.update(f"Unpacking {what}…")
        else:
            status.update(f"Downloading {what}: {ui.size(done)}{f' of {ui.size(total)}' if total else ''}…")
    return said


def _require_php(config: Config) -> None:
    if not nchosting.php_installed(config):
        raise CtlError(f"{config.lsphp()} isn't there, so there is no PHP to run Nextcloud on.",
                       hint="Set web_nextcloud: true in this server's playbook and run it: that installs it.")


def _nextcloud_for(config: Config, domain: str, user: str | None) -> Nextcloud:
    """The Nextcloud for the domain: the one it is already, or a new one, after making sure nothing else on this
    server has its domain or its name."""
    lines = nchosting.read(config)
    existing = nchosting.find(config, domain, lines)
    if existing and user and names.user_name(user) != existing.user:
        raise CtlError(f"{domain} is already the Nextcloud {existing.user}.",
                       hint=f"Leave --user out to work on it: domainctl nextcloud add {domain}")
    name = names.user_name(user) if user else existing.user if existing else names.user_name_for(domain)
    mine = nchosting.find(config, name, lines)
    if mine and mine.domain != domain:
        raise CtlError(f"The Nextcloud {name} is already {mine.domain}'s.", hint="Choose another name with --user.")
    for each in sites.list_sites(config, lines):
        if domain in each.names:
            raise CtlError(f"{domain} is already served by the site {each.user}.",
                           hint=f"Remove it first with: domainctl delete {each.user}")
        if each.user == name:
            raise CtlError(f"{name} is already the site for {each.domain}.", hint="Choose another name with --user.")
    clash = signage.serving(config, (domain,))
    if clash:
        raise CtlError(clash, hint="Remove it first, or choose another domain.")
    hosts = openlitespeed.virtual_hosts(lines)
    if name in hosts and hosts[name] != nchosting.NOTE + domain:
        raise CtlError(f"OpenLiteSpeed already has a virtual host named {name}, which isn't this Nextcloud.",
                       hint="Choose another name with --user.")
    if not existing and users.exists(name) and not nchosting.made_here(config, name):
        raise CtlError(f"There is already a Linux user {name} on this server, which isn't a Nextcloud domainctl "
                       f"made.", hint="Choose another name with --user.")
    return existing or Nextcloud(name, domain)


def _make_room(config: Config, found: Nextcloud) -> None:
    """The Linux user, the directories, the permissions and the PHP settings of one Nextcloud."""
    if not users.exists(found.user):
        users.create(found.user, config.home(found.user), config.user_shell)
        ui.success(f"Made the user {found.user} with {config.home(found.user)}, without a password.")
    nchosting.create(config, found.user)
    if nchosting.apply_permissions(config, found.user):
        ui.success(f"{config.web_user} may read {config.docroot_of(found.user)} and write in "
                   f"{config.logs_of(found.user)}.")
    if nchosting.write_php_settings(config, found.user, found.domain):
        nchosting.stop_pool(config, found.user)
        ui.success(f"Wrote the settings of its own PHP in {nchosting.php_settings_path(config, found.user)}.")


def _install(session: Session, found: Nextcloud, bucket: str | None, admin: str, yes: bool) -> str:
    """Its bucket, its database and Nextcloud's own setup. Returns the administrator's password."""
    config = session.config
    name = s3.bucket_name(bucket) if bucket else s3.default_bucket(found.domain)
    credentials_ = _bucket_ready(config, found, name)
    nextcloud.write_settings_file(config, found.user,
                                  nextcloud.first_settings(config, found, s3.objectstore(config, credentials_, name)))
    db_password = _empty_database(config, found, yes)
    password = passwords.new_password()
    with ui.console.status("Setting Nextcloud up…"):
        nextcloud.install(config, found, db_password, admin, password)
    ui.success(f"Nextcloud {nextcloud.version(config, found.user)} is set up in the database {found.user}, with "
               f"its files in the bucket {name}.")
    if POSTFIX.exists():
        nextcloud.apply_settings(config, found, nextcloud.mail_settings(config))
        ui.success(f"It sends its mail through this server, as {config.nextcloud_mail_from}@{config.hostname}.")
    else:
        ui.note("This server has no Postfix: set up how it sends mail in Nextcloud's administration settings.")
    return password


def _bucket_ready(config: Config, found: Nextcloud, name: str) -> s3.Credentials:
    """Its project and key at Scaleway, and its bucket: made, or checked that the one that is there may be used. That
    one has to be empty, unless an earlier run for this same Nextcloud put files in it before it stopped. Returns the
    key."""
    credentials_ = _key_for(config, found)
    connection = s3.client(config, credentials_)
    with ui.console.status("Waiting until Scaleway's object storage accepts its key…"):
        s3.wait_until_accepted(connection)
    with ui.console.status(f"Looking for the bucket {name}…"):
        state = s3.state(connection, name)
    if state is s3.Bucket.MISSING:
        s3.create(connection, name, credentials_.region)
        ui.success(f"Made the bucket {name} at Scaleway, in {credentials_.region}.")
    elif state is s3.Bucket.NOT_OURS:
        raise CtlError(f"There is a bucket {name} at Scaleway that its key may not use: somebody else's, or one in "
                       f"another project.", hint="Choose another name with --bucket.")
    elif state is s3.Bucket.USED and not _bucket_was_ours(config, found, name):
        raise CtlError(f"The bucket {name} already has files in it. Nextcloud names its files after numbers in its "
                       f"own database, so a new one would write over them.",
                       hint="Choose another name with --bucket, or empty that bucket first.")
    else:
        ui.success(f"The bucket {name} is there, and may be used.")
    return credentials_


def _bucket_was_ours(config: Config, found: Nextcloud, name: str) -> bool:
    """Whether this Nextcloud's own settings file names the bucket already, from a run that stopped."""
    directory = config.docroot_of(found.user) / "config"
    if not (directory / nextcloud.SETTINGS_FILE).is_file():
        return False
    try:
        store = nextcloud.read_settings(config, directory).get("objectstore")
    except CtlError:
        return False
    named = s3.from_objectstore(store)
    return bool(named) and named[1] == name


def _empty_database(config: Config, found: Nextcloud, yes: bool) -> str:
    """A new database and MariaDB user for the Nextcloud. Returns the password it was given."""
    taken = mariadb.database_taken(found.user)
    if taken:
        ui.warn(f"There is already {taken} in MariaDB, and no Nextcloud is set up in it.")
        ui.confirm("Empty it and set this Nextcloud up in it?", yes)
        mariadb.drop_database(found.user)
    password = passwords.new_password()
    mariadb.create_database(found.user, password)
    ui.success(f"Made the database {found.user}, with a MariaDB user of the same name.")
    return password


def _optimize(config: Config, found: Nextcloud) -> None:
    """What it brought from another server put right, in maintenance mode."""
    with ui.console.status("Putting right what it brought from its old server: its settings and its database…"):
        done = nextcloud.optimize(config, found)
    for line in done:
        ui.success(line)


def _finish(config: Config, found: Nextcloud) -> None:
    """domainctl's settings, the steps Nextcloud asks for after a setup, and the background jobs."""
    to_change = nextcloud.settings_to_change(nextcloud.settings(config, found),
                                             nextcloud.current_settings(config, found))
    if to_change:
        nextcloud.apply_settings(config, found, to_change)
        ui.success(f"Brought {ui.plural(len(to_change), 'setting')} of it up to date: "
                   f"{', '.join('.'.join(setting.keys) for setting in to_change)}.")
    for line in nextcloud.remove_built_in_office(config, found):
        ui.success(line)
    _office(config, found)
    for line in nextcloud.tidy(config, found):
        ui.success(line)
    if nextcloud.write_cron(config, found):
        ui.success(f"cron runs its background jobs every {ui.plural(config.nextcloud_cron_minutes, 'minute')}.")


def _office(config: Config, found: Nextcloud) -> None:
    """For a Nextcloud that has Office (domainctl nextcloud office), its settings put right. One that hasn't is left
    alone: Office is something a customer gets, not something every Nextcloud has."""
    if not collabora.present(config) or not collabora.lets_in(config, found.domain):
        return
    try:
        for line in nextcloud.connect_office(config, found, _wopi_addresses()):
            ui.success(line)
    except CtlError as problem:
        ui.warn(f"Nextcloud Office isn't set up right: {problem.message}")


def _cron_said(config: Config, found: Nextcloud) -> None:
    """Where its background jobs stand: domainctl's cron file runs them, and when they last ran."""
    last = nextcloud.last_cron(config, found)
    when = ui.moment(datetime.fromtimestamp(last, UTC), datetime.now(UTC)) if last else "never yet"
    line = (f"cron runs its background jobs every {ui.plural(config.nextcloud_cron_minutes, 'minute')} "
            f"({nextcloud.cron_path(config, found)}); they last ran {when}.")
    if nextcloud.background_mode(config, found) == "cron" and last:
        ui.success(line)
    else:
        ui.warn(line)


def _wopi_addresses() -> list[str]:
    """The addresses Collabora comes from when it asks a Nextcloud for a document: this server's own, since it goes
    out to the internet and back in, and the loopback."""
    try:
        own = system.server_ips()
    except CtlError:
        own = set()
    return sorted(str(ip) for ip in own) + ["127.0.0.1"]


def _restart(config: Config, *found: Nextcloud) -> None:
    """OpenLiteSpeed restarted for a virtual host that changed, and the PHP of these Nextclouds stopped after it, so
    the next request starts it with the settings of the virtual host as they are now. A graceful restart leaves the
    PHP that is running alone, and that keeps what it started with: its number of processes too."""
    openlitespeed.restart(config.ols_root)
    for each in found:
        nchosting.stop_pool(config, each.user)


def _serve(session: Session, found: Nextcloud, check: NameCheck, take_from: str | None = None) -> bool:
    """The virtual host and the certificate, so the Nextcloud is reached over HTTPS. Returns whether it is."""
    config = session.config
    certified = nchosting.certified(config, found)
    if nchosting.save(config, found, certified, take_from if check.ready else None):
        _restart(config, found)
        ui.success(f"OpenLiteSpeed serves {found.domain}"
                   f"{f', which {take_from} no longer does' if take_from and check.ready else ''}.")
    if not check.ready:
        ui.warn(f"{check.detail} Let's Encrypt checks the same thing, so there is no certificate yet.")
        ui.note(f"Point {found.domain} at {site._addresses(session)} and run: domainctl nextcloud add "
                f"{found.domain}")
        return False
    if certified and certbot.covers(certbot.read(nchosting.certificate_path(config, found)), found.domain):
        ui.success(f"{found.domain} has its certificate already.")
        return True
    with ui.console.status("Checking that OpenLiteSpeed serves it…"):
        unanswered = serving.wait_until_served(config.docroot_of(found.user), found.domain, set(check.addresses))
    for line in unanswered:
        ui.note(line)
    try:
        with ui.console.status("Asking Let's Encrypt for a certificate…"):
            nchosting.obtain(config, found)
    except CtlError as problem:
        ui.warn(problem.message)
        ui.note(f"It is served over HTTP for now. Fix the reason above and run: domainctl nextcloud add "
                f"{found.domain}")
        return False
    if nchosting.save(config, found, True):
        _restart(config, found)
    ui.success(f"{found.url} has a Let's Encrypt certificate.")
    return True


# --- Steps of an import --------------------------------------------------------------------------------------

def _host_to_take_over(config: Config, found: Nextcloud, yes: bool) -> str | None:
    """The virtual host that serves the domain now, a Nextcloud set up by hand that this one replaces, once the
    user says the domain may be taken off it. Sites and piSignage servers are domainctl's own and are never taken
    over: they are removed with their own command first."""
    others = nchosting.other_hosts(found, nchosting.read(config))
    if not others:
        return None
    if len(others) > 1:
        raise CtlError(f"{found.domain} is served by {', '.join(others)}.", hint="Take it off all but one of them.")
    host = next(iter(others))
    ui.warn(f"{found.domain} is served by the virtual host {host} now, which domainctl didn't make. Once the new "
            f"Nextcloud is ready, the name is taken off {host}; everything else about it stays as it is.")
    ui.confirm(f"Take {found.domain} over from {host}?", yes)
    return host


def _where_the_files_are(config: Config, old: ncimport.Source, data: Path | None, bucket: str | None) -> Path:
    """Says where the old Nextcloud's files are and where they will be, and checks that they can be reached.
    Returns its data directory on this server."""
    data_here = (data or Path(old.data_directory)).resolve()
    if old.in_bucket:
        key, name, host = s3.from_objectstore(old.settings["objectstore"])
        with ui.console.status(f"Looking for the bucket {name}…"):
            state = s3.state(s3.client(config, key, host), name)
        if state not in (s3.Bucket.USED, s3.Bucket.EMPTY):
            raise CtlError(f"Its files are in the bucket {name} at {host}, and the key in its settings can't reach "
                           f"that bucket from here: it is {state.value}.")
        ui.success(f"Its files are in the bucket {name} at {host}, and the new one keeps them there.")
        if bucket:
            ui.warn("--bucket is left out of it: the files stay in the bucket they are in.")
        return data_here
    if not ncimport.is_data_directory(data_here):
        raise CtlError(f"{data_here} isn't a Nextcloud data directory: there is no {nextcloud.DATA_MARKER} in it.",
                       hint="Say where the copy of its data directory is with --data DIR.")
    if bucket:
        s3.bucket_name(bucket)  # a name that can't be one is better said now than after the database is copied
    ui.success(f"Its files are in {data_here}; they are copied into a bucket of its own at Scaleway.")
    return data_here


def _quiet(config: Config, old: ncimport.Source, dump: Path | None, yes: bool) -> None:
    """Makes sure the old Nextcloud doesn't change while it is copied: one on this server is put in maintenance
    mode, and of one that was copied it is said when its settings don't show it was in maintenance mode."""
    if dump is None:
        if not old.database_here:
            raise CtlError(f"Its database is on {old.settings.get('dbhost')}, not on this server.",
                           hint="Give a dump of it with --dump FILE.")
        if old.in_maintenance:
            ui.success("It is in maintenance mode, so nothing in it changes while it is copied.")
            return
        ui.warn(f"The Nextcloud in {old.directory} is in use. It goes into maintenance mode now, so nothing changes "
                f"while it is copied, and it stays there: the new one takes its place.")
        ui.confirm("Put it in maintenance mode?", yes)
        ncimport.set_maintenance(config, old)
        ui.success("It is in maintenance mode.")
        return
    if old.in_maintenance:
        return
    shared = " It also keeps writing in the bucket the new one uses, if it is still running." if old.in_bucket else ""
    ui.warn(f"The settings in {old.directory} don't say it was in maintenance mode, so it may have been copied while "
            f"it was in use: what changed since is not in the copy.{shared}")
    ui.note("Put the old one in maintenance mode (occ maintenance:mode --on) before copying it.")
    ui.confirm("Import this copy all the same?", yes)


def _read_database_in(config: Config, found: Nextcloud, old: ncimport.Source, dump: Path | None, yes: bool) -> str:
    """The new database, with the old Nextcloud in it. Returns its password."""
    password = _empty_database(config, found, yes)
    if dump is not None:
        with ui.console.status(f"Reading {dump} in…"):
            ncimport.read_dump(found.user, dump)
        ui.success(f"Read {dump} into the database {found.user}.")
    else:
        with ui.console.status(f"Copying the database {old.database}…"):
            mariadb.copy_database(old.database, found.user)
        ui.success(f"Copied the database {old.database} into {found.user}; {old.database} itself is unchanged.")
    return password


def _write_imported_settings(config: Config, found: Nextcloud, old: ncimport.Source, db_password: str,
                             data_here: Path, bucket: str | None) -> None:
    """The new Nextcloud's settings file, with the old one's identity in it and this server's places."""
    if not db_password:
        db_password = passwords.new_password()
        mariadb.set_password(found.user, db_password)
    store = None
    if not old.in_bucket:
        name = s3.bucket_name(bucket) if bucket else s3.default_bucket(found.domain)
        credentials_ = _bucket_ready(config, found, name)
        store = s3.objectstore(config, credentials_, name)
    nextcloud.write_settings_file(config, found.user, ncimport.settings_for(config, found, old, db_password, store))
    nextcloud.write_data_marker(config, found.user, ncimport.data_marker(data_here))
    ui.success(f"Wrote its settings: the old one's, with this server's places and the database {found.user}.")


def _copy_files(config: Config, found: Nextcloud, old: ncimport.Source, data_here: Path) -> None:
    """Copies the files from the old data directory into the bucket, and tells the database they are there."""
    current = nextcloud.read_settings(config, config.docroot_of(found.user) / "config")
    key, name, host = s3.from_objectstore(current["objectstore"])
    work, others = ncimport.moves(ncimport.storages(found, old), old.data_directory, data_here, name,
                                  str(old.settings.get("instanceid") or ""))
    if others:
        ui.note(f"Left as {'they are' if len(others) > 1 else 'it is'}: {', '.join(others)}. Storages of another "
                f"kind, like an external storage on the old server's own disk, are not moved.")
    if not work:
        ui.success(f"Its files are in the bucket {name} already.")
        return
    with ui.console.status("Listing its files…"):
        planned = [(move, ncimport.files_of(found, old, move)) for move in work]
    total = sum(len(rows) for _, rows in planned)
    connection = s3.client(config, key, host)
    with ui.console.status(f"Copying {ui.plural(total, 'file')} into the bucket {name}…") as status:
        moved = ncimport.copy_files(connection, name, planned, lambda done, todo: status.update(
            f"Copying files into the bucket {name}: {done.copied} of {todo}, {ui.size(done.copied_bytes)}…"))
    ui.success(f"Copied {ui.plural(moved.copied, 'file')} ({ui.size(moved.copied_bytes)}) into the bucket {name}"
               f"{f'; {moved.already} were there already' if moved.already else ''}.")
    if moved.missing:
        listing = config.home(found.user) / "import-missing.txt"
        listing.write_text("".join(f"{path}\n" for path in moved.missing))
        verb = "isn't" if len(moved.missing) == 1 else "aren't"
        ui.warn(f"{ui.plural(len(moved.missing), 'file')} in its database {verb} in {data_here}, and can't be "
                f"opened in the new one either. They are listed in {listing}.")
    if moved.failed:
        raise CtlError(f"{ui.plural(len(moved.failed), 'file')} couldn't be copied, like {moved.failed[0]}",
                       hint="Run the same command again: it copies what is still missing.")
    ncimport.point_at_bucket(found, old, work, moved.resized)
    ui.success("Its database knows the files are in the bucket now. Previews are made again as they are looked at.")


# --- Scaleway ------------------------------------------------------------------------------------------------

def _key_for(config: Config, found: Nextcloud) -> s3.Credentials:
    """The key of the Nextcloud's own project at Scaleway: the one made for it before, or one made now."""
    made = scaleway.made_for(config, found.user)
    if made:
        ui.success(f"It has a project of its own at Scaleway, {made.project}, with a key for it.")
        return made.credentials
    admin = _admin(config)
    with ui.console.status("Making a project and a key for it at Scaleway…"):
        made = scaleway.provide(config, admin, found.user, found.domain)
    ui.success(f"Made the project {made.project} at Scaleway, with a key that may only use the object storage in "
               f"it.")
    return made.credentials


def _admin(config: Config) -> scaleway.Admin:
    """The saved Scaleway key projects and keys are made with; in a terminal it is asked for when there is none."""
    saved = scaleway.saved(config)
    if saved:
        return saved
    if not ui.interactive():
        raise CtlError("There is no Scaleway key on this server yet to make projects and keys with.",
                       hint="Enter it with: domainctl nextcloud credentials --access-key KEY --secret-stdin < secret")
    ui.warn("There is no Scaleway key on this server yet to make projects and keys with.")
    return _enter_credentials(config, None, False)


def _enter_credentials(config: Config, access_key: str | None, secret_stdin: bool) -> scaleway.Admin:
    key = s3.access_key(ui.ask("Access key", access_key, "--access-key"))
    secret = scaleway.secret_key(sys.stdin.readline() if secret_stdin else ui.ask_secret("Secret key"))
    with ui.console.status("Checking the key with Scaleway…"):
        admin = scaleway.check(config, key, secret)
    scaleway.save(config, admin)
    ui.success(f"Scaleway accepts the key. It is saved in {config.scaleway_settings}, readable only by root.")
    return admin


def _project_of(config: Config, found: Nextcloud) -> str:
    """", in the project NAME", when domainctl made one for the Nextcloud."""
    try:
        made = scaleway.made_for(config, found.user)
    except CtlError:
        return ""
    return f" in the project {made.project}" if made else ""


# --- What the doctor looks at --------------------------------------------------------------------------------

def _checks(session: Session, found: Nextcloud, now: datetime):
    config = session.config
    where = dnsnames.check(session.resolver, found.domain, session.server_ips)
    status = Status.OK if where.ready else (Status.WARN if where.state is State.UNKNOWN else Status.FAIL)
    yield Check(found.domain, status, f"{found.domain} points to this server." if where.ready else where.detail)
    if not nchosting.certified(config, found):
        yield Check("Certificate", Status.FAIL, f"There is no certificate, so {found.domain} is only served over "
                                                f"HTTP. Get one with: domainctl nextcloud add {found.domain}")
    else:
        invalid = certbot.problem(nchosting.certificate_path(config, found), [found.domain], now)
        if invalid:
            yield Check("Certificate", Status.FAIL, f"{invalid} Renew it with: certbot renew")
        else:
            expires = certbot.read(nchosting.certificate_path(config, found)).expires
            yield Check("Certificate", Status.OK, f"The certificate is valid until {expires:%Y-%m-%d}.")
    wrong = nchosting.missing_permissions(config, found.user)
    if wrong:
        yield Check("Permissions", Status.FAIL,
                    f"{config.web_user} can't reach its files the way it should: "
                    f"{', '.join(str(path) for path in wrong)}. Correct it with: domainctl sync")
    else:
        yield Check("Permissions", Status.OK, f"{config.web_user} may read its files.")
    state = nextcloud.status(config, found)
    if not state:
        yield Check("Nextcloud", Status.FAIL,
                    f"Nextcloud doesn't answer. Look at: domainctl nextcloud occ {found.domain} status")
        return
    if not state.get("installed"):
        yield Check("Nextcloud", Status.FAIL, f"Its files are there but it isn't set up. Finish it with: "
                                              f"domainctl nextcloud add {found.domain}")
        return
    if state.get("needsDbUpgrade"):
        yield Check("Nextcloud", Status.FAIL, f"Its files are newer than its database. Bring it up to date with: "
                                              f"domainctl nextcloud occ {found.domain} upgrade")
    elif state.get("maintenance"):
        yield Check("Nextcloud", Status.WARN, f"It is in maintenance mode, so nobody can use it. Switch that off "
                                              f"with: domainctl nextcloud occ {found.domain} maintenance:mode --off")
    else:
        yield Check("Nextcloud", Status.OK, f"Nextcloud {state.get('versionstring', '')} answers.")
    current = nextcloud.current_settings(config, found)
    to_change = nextcloud.settings_to_change(nextcloud.settings(config, found), current)
    if to_change:
        yield Check("Settings", Status.FAIL,
                    f"{ui.plural(len(to_change), 'setting')} of it isn't what it should be: "
                    f"{', '.join('.'.join(setting.keys) for setting in to_change)}. Put it right with: "
                    f"domainctl nextcloud add {found.domain}")
    else:
        yield Check("Settings", Status.OK, "Its settings are the ones domainctl keeps.")
    yield _bucket_check(config, current.get("objectstore"))
    if nextcloud.built_in_office(config, found):
        yield Check("Built-in Office", Status.FAIL,
                    f"Collabora's built-in CODE server is installed. Its virtual host doesn't let it run; take it out "
                    f"with: domainctl nextcloud add {found.domain}")
    if collabora.present(config) and collabora.lets_in(config, found.domain):
        yield _office_check(config, found)
    if nextcloud.background_mode(config, found) != "cron":
        yield Check("Jobs", Status.FAIL, f"Its background jobs aren't run by cron. Put it right with: "
                                         f"domainctl nextcloud add {found.domain}")
    else:
        last = nextcloud.last_cron(config, found)
        if not last:
            yield Check("Jobs", Status.FAIL, f"Its background jobs have never run. Look at: "
                                             f"{nextcloud.cron_path(config, found)}")
        elif now.timestamp() - last > CRON_OVERDUE:
            yield Check("Jobs", Status.WARN,
                        f"Its background jobs last ran {ui.moment(datetime.fromtimestamp(last, UTC), now)}, longer "
                        f"ago than they should have. Look at: {nextcloud.cron_path(config, found)}")
        else:
            yield Check("Jobs", Status.OK,
                        f"Its background jobs ran {ui.moment(datetime.fromtimestamp(last, UTC), now)}.")
    problems = nextcloud.setup_checks(config, found)
    errors = nextcloud.log_errors(config, found)[:LOG_ERRORS] if problems else []
    for severity, name, description in problems:
        yield Check(name, Status.FAIL if severity == "error" else Status.WARN,
                    f"Nextcloud's own check, {name}: {description}")
    for count, when, what in errors:
        yield Check("Log", Status.WARN, f"In its log: {count}× {when}, {what}")
    if not problems:
        yield Check("Overview", Status.OK, "Nextcloud's own checks find nothing wrong.")


def _bucket_check(config: Config, store) -> Check:
    named = s3.from_objectstore(store)
    if not named:
        return Check("Bucket", Status.FAIL, "It keeps its files on this server's disk, not in a bucket.")
    key, name, host = named
    try:
        state = s3.state(s3.client(config, key, host), name)
    except CtlError as problem:
        return Check("Bucket", Status.FAIL, f"The bucket {name} at {host} can't be reached: {problem.message}")
    if state in (s3.Bucket.USED, s3.Bucket.EMPTY):
        return Check("Bucket", Status.OK, f"Its files are in the bucket {name} at {host}, which answers.")
    return Check("Bucket", Status.FAIL, f"The bucket {name} at {host} is {state.value}.")


def _office_check(config: Config, found: Nextcloud) -> Check:
    try:
        enabled = nextcloud.apps(config, found).get(nextcloud.OFFICE_APP) == "enabled"
        url = nextcloud.office_app_settings(config, found).get("wopi_url") if enabled else None
        allowed = collabora.lets_in(config, found.domain)
    except CtlError as problem:
        return Check("Office", Status.FAIL, f"Whether Nextcloud Office works can't be told: {problem.message}")
    wanted = f"https://{config.office_host}"
    if enabled and url == wanted and allowed:
        return Check("Office", Status.OK, f"Nextcloud Office opens documents in the Collabora at {config.office_host}.")
    wrong = ("Nextcloud Office is off" if not enabled else
             f"Nextcloud Office opens documents at {url or 'nowhere'}" if url != wanted else
             "Collabora doesn't let it in")
    return Check("Office", Status.FAIL, f"{wrong}. Put it right with: domainctl nextcloud office {found.domain}")


def _certificate(config: Config, found: Nextcloud, now: datetime) -> str:
    if not nchosting.certified(config, found):
        return "none"
    path = nchosting.certificate_path(config, found)
    if certbot.problem(path, [found.domain], now):
        return "problem"
    return f"until {certbot.read(path).expires:%Y-%m-%d}"


# --- Finding one ---------------------------------------------------------------------------------------------

def _find(config: Config, name: str) -> Nextcloud:
    found = nchosting.find(config, name.strip().lower())
    if not found:
        raise _not_found(config, name)
    return found


def _not_found(config: Config, name: str) -> CtlError:
    known = ", ".join(f"{each.user} ({each.domain})" for each in nchosting.all_nextclouds(config))
    return CtlError(f"There is no Nextcloud {name} on this server.",
                    hint=f"There is: {known}." if known else "Add one with: domainctl nextcloud add DOMAIN")


def _bucket_of(config: Config, found: Nextcloud) -> str:
    try:
        named = s3.from_objectstore(nextcloud.current_settings(config, found).get("objectstore"))
    except CtlError:
        return ""
    return named[1] if named else ""


def _delete_leftover(config: Config, given: str, yes: bool) -> None:
    """A Nextcloud taken off before is only its user, its home and its database, so deleting it deletes those."""
    name = given.strip().lower()
    if "." in name or not users.exists(name) or not nchosting.made_here(config, name):
        raise _not_found(config, given)
    ui.warn(f"{name} is no Nextcloud on this server any more, only its Linux user, {config.home(name)} and the "
            f"database {name}, so those are deleted. This cannot be undone. Its bucket at Scaleway is left alone.")
    ui.confirm_by_typing(name, f"Delete the user {name}, its home directory and its database?", yes)
    mariadb.drop_database(name)
    users.delete(name, remove_home=True)
    ui.success(f"Removed the database {name}, the user {name} and {config.home(name)}.")


# --- domainctl sync ------------------------------------------------------------------------------------------

def sync_all(config: Config) -> bool:
    """Writes everything domainctl keeps for each Nextcloud again -- its virtual host, its PHP settings, its jobs,
    its permissions -- and says what changed. Nextcloud's own settings are left alone: those are add's to put
    right, with someone there to read what it says. Returns whether anything changed."""
    changed, rewritten = False, []
    for found in nchosting.all_nextclouds(config):
        try:
            if nchosting.save(config, found, nchosting.certified(config, found)):
                ui.success(f"Wrote the virtual host of the Nextcloud {found.user} again.")
                changed = True
                rewritten.append(found)
        except CtlError as problem:
            ui.warn(problem.message)
        if nchosting.apply_permissions(config, found.user):
            ui.success(f"Corrected the file permissions of the Nextcloud {found.user}.")
            changed = True
        if nchosting.write_php_settings(config, found.user, found.domain):
            nchosting.stop_pool(config, found.user)
            ui.success(f"Wrote the PHP settings of the Nextcloud {found.user} again.")
            changed = True
        if nextcloud.write_cron(config, found):
            ui.success(f"Wrote the background jobs of the Nextcloud {found.user} again.")
            changed = True
    if rewritten:
        _restart(config, *rewritten)
    return changed
