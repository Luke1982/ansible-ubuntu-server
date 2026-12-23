"""Nextcloud itself: its releases, its files, its own occ command, its settings and its background jobs.

occ runs as the user PHP runs as, on the same PHP with the same settings as the pages, so what it does to the cache
the pages see is what they see. It is never run as root: a Nextcloud's code is root's and is only read, so nothing
Nextcloud does can change the program it is. What it does write -- its settings, the apps it installs from the app
store, its temporary files -- is set up by core/nchosting.py.

The files come from Nextcloud's own download server, checked against the checksum published next to them. A new
Nextcloud gets the newest release; one that is imported gets the release it had, since Nextcloud only ever moves
one major version at a time, and "domainctl nextcloud update" takes it on from there, one step per run.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from serverctl import files, mariadb, openlitespeed, system, ui
from serverctl.errors import CtlError

from ..config import Config
from . import nchosting
from .nchosting import Nextcloud

# Nextcloud reaches MariaDB over the local socket, named here because PHP looks for it elsewhere than the command
# line client does.
DB_HOST = "localhost:/run/mysqld/mysqld.sock"
DOWNLOAD_TIMEOUT = 600  # seconds; a release is a few hundred megabytes
ARCHIVE_DIRECTORY = "nextcloud"  # what the archive holds it all in
_VERSION = re.compile(r"\$OC_VersionString\s*=\s*'([^']+)'")
_RELEASE = re.compile(r'href="nextcloud-(\d+)\.(\d+)\.(\d+)\.tar\.bz2"')
CONFIG = "config"
APPS = "apps"
CUSTOM_APPS = nchosting.CUSTOM_APPS
SETTINGS_FILE = "config.php"
# The marker Nextcloud looks for in its data directory before it uses it.
DATA_MARKER = ".ncdata"
DATA_MARKER_TEXT = "# Nextcloud data directory\n"

Version = tuple[int, int, int]
# Told how far a download is: the bytes there so far, and how many it has in all (0 when the server doesn't say).
Progress = Callable[[int, int], None]


@dataclass(frozen=True)
class Setting:
    """One of Nextcloud's own settings, as occ reads and writes it."""
    keys: tuple[str, ...]
    value: str
    kind: str = "string"  # what occ calls it: string, integer or boolean
    # Set once, when it is missing, and left to whoever runs the Nextcloud after that.
    only_when_missing: bool = False

    @property
    def typed(self):
        """The value as occ gives it back, so what is there can be compared with what is wanted."""
        if self.kind == "integer":
            return int(self.value)
        if self.kind == "boolean":
            return self.value == "true"
        return self.value


# --- Releases ------------------------------------------------------------------------------------------------

def parse_version(text: str) -> Version | None:
    """The first three numbers of a version, the ones a release is named after: 35.0.2.2 is release 35.0.2."""
    found = re.match(r"(\d+)\.(\d+)\.(\d+)", text.strip())
    return tuple(int(part) for part in found.groups()) if found else None


def shown(version: Version) -> str:
    return ".".join(str(part) for part in version)


def releases(config: Config) -> list[Version]:
    """Every release on the download server, oldest first. Release candidates are left out."""
    page = _fetch_text(f"{config.nextcloud_releases}/", limit=None)
    return sorted({tuple(int(part) for part in found) for found in _RELEASE.findall(page)})


def newest(found: list[Version]) -> Version:
    if not found:
        raise CtlError("The download server lists no Nextcloud releases.", hint="Try again later.")
    return max(found)


def next_step(current: Version, found: list[Version]) -> Version | None:
    """Where an update goes from here: the newest release of this major version first, and from its newest the
    newest of the next one. Nextcloud refuses to skip a major version, so it is never more than one."""
    same = [release for release in found if release[0] == current[0] and release > current]
    if same:
        return max(same)
    following = [release for release in found if release[0] == current[0] + 1]
    return max(following) if following else None


def archive_url(config: Config, version: Version) -> str:
    return f"{config.nextcloud_releases}/nextcloud-{shown(version)}.tar.bz2"


# --- What is on this server ----------------------------------------------------------------------------------

def code_here(config: Config, user: str) -> bool:
    """Whether Nextcloud's files are in the web root."""
    return (config.docroot_of(user) / "occ").is_file()


def version(config: Config, user: str) -> str:
    """Which Nextcloud the files are, read from the files themselves: no PHP needed, and it answers for a
    Nextcloud that is too broken to run."""
    return version_in(config.docroot_of(user))


def version_in(tree: Path) -> str:
    found = _VERSION.search(files.read(tree / "version.php") or "")
    return found.group(1) if found else ""


# --- occ -----------------------------------------------------------------------------------------------------

def _occ_command(config: Config, nextcloud: Nextcloud, args: tuple[str, ...]) -> list[str]:
    """runuser keeps nothing of root's environment, so the PHP settings of this Nextcloud and a home directory it
    may write in are given here: a program that finds no home directory writes its files where it stands."""
    user = nextcloud.user
    return ["runuser", "-u", config.web_user, "--", "env", f"--chdir={config.docroot_of(user)}",
            f"HOME={config.tmp_of(user)}", f"PHP_INI_SCAN_DIR={nchosting.scan_dir(config, user)}",
            str(config.php()), "occ", "--no-warnings", *args]


def occ(config: Config, nextcloud: Nextcloud, *args: str) -> str:
    """Nextcloud's own command, run as the user its PHP runs as, from its own directory."""
    return system.run(*_occ_command(config, nextcloud, args))


def occ_in_terminal(config: Config, nextcloud: Nextcloud, *args: str) -> int:
    """occ with the terminal as its own, for a person at it: a command that asks something, like a new password,
    can ask. Returns its exit status."""
    try:
        return subprocess.run(_occ_command(config, nextcloud, args), check=False).returncode
    except FileNotFoundError:
        raise CtlError("runuser isn't installed.") from None


def occ_whatever_it_says(config: Config, nextcloud: Nextcloud, *args: str) -> str:
    """occ's output for a command whose exit status is part of the answer, like setupchecks: it ends with 1 when
    something it checks is wrong, and that is what was asked."""
    try:
        result = subprocess.run(_occ_command(config, nextcloud, args), capture_output=True, text=True,
                                errors="replace", check=False)
    except FileNotFoundError:
        raise CtlError("runuser isn't installed.") from None
    return result.stdout


def status(config: Config, nextcloud: Nextcloud) -> dict:
    """What occ says about this Nextcloud, or nothing at all when it can't answer."""
    try:
        return _json(occ(config, nextcloud, "status", "--output=json"))
    except CtlError:
        return {}


def installed(config: Config, nextcloud: Nextcloud) -> bool:
    return bool(status(config, nextcloud).get("installed"))


def install(config: Config, nextcloud: Nextcloud, db_password: str, admin: str, password: str) -> None:
    """Sets a fresh Nextcloud up in its database, with the first administrator.

    Its settings file already holds the bucket, so the files of the first administrator go there from the start:
    Nextcloud can't be moved to a bucket once it has files of its own. The two passwords are given as options,
    the way Nextcloud's own documentation does it: occ has no way to be handed them that doesn't show them, and
    both are in its settings file a moment later anyway.
    """
    user = nextcloud.user
    occ(config, nextcloud, "maintenance:install", "--database=mysql", f"--database-name={user}",
        f"--database-host={DB_HOST}", f"--database-user={user}", f"--database-pass={db_password}",
        f"--admin-user={admin}", f"--admin-pass={password}", f"--data-dir={config.data_of(user)}")


# --- Its settings --------------------------------------------------------------------------------------------

def settings(config: Config, nextcloud: Nextcloud) -> list[Setting]:
    """The settings domainctl keeps: where it is reached, what it caches with, where its apps go, and the rest of
    what Nextcloud's own administration manual recommends for a server like this.

    The apps it ships with are root's and only read; the ones installed from the app store go in custom_apps,
    which is its own, so the app store works and an update can tell the two apart. Nextcloud's own web updater
    is switched off: it rewrites the files it runs from, which here it may not.
    """
    user = nextcloud.user
    docroot = config.docroot_of(user)
    return [
        Setting(("trusted_domains", "0"), nextcloud.domain),
        Setting(("overwrite.cli.url",), nextcloud.url),
        # PHP is told the request came in over HTTPS, but Nextcloud also builds addresses for mails and jobs
        # that run without a request at all.
        Setting(("overwriteprotocol",), "https"),
        # Addresses without index.php in them: OpenLiteSpeed reads Nextcloud's .htaccess, which occ writes the
        # rules into ("maintenance:update:htaccess").
        Setting(("htaccess.RewriteBase",), "/"),
        Setting(("memcache.local",), "\\OC\\Memcache\\APCu"),
        Setting(("memcache.distributed",), "\\OC\\Memcache\\Redis"),
        # The lock that keeps two requests from writing one file at once. It has to be somewhere both see, so
        # it is Redis and not APCu.
        Setting(("memcache.locking",), "\\OC\\Memcache\\Redis"),
        Setting(("redis", "host"), config.nextcloud_redis_host),
        Setting(("redis", "port"), str(config.nextcloud_redis_port), "integer"),
        Setting(("redis", "dbindex"), str(config.nextcloud_redis_database), "integer"),
        Setting(("default_phone_region",), config.nextcloud_phone_region),
        # Nextcloud does its heavy nightly work in the four hours after this one, in UTC.
        Setting(("maintenance_window_start",), "1", "integer"),
        Setting(("tempdirectory",), str(config.tmp_of(user))),
        Setting(("upgrade.disable-web",), "true", "boolean"),
        Setting(("apps_paths", "0", "path"), str(docroot / APPS)),
        Setting(("apps_paths", "0", "url"), "/apps"),
        Setting(("apps_paths", "0", "writable"), "false", "boolean"),
        Setting(("apps_paths", "1", "path"), str(docroot / CUSTOM_APPS)),
        Setting(("apps_paths", "1", "url"), "/" + CUSTOM_APPS),
        Setting(("apps_paths", "1", "writable"), "true", "boolean"),
        # One server, so one number: it goes into the ids Nextcloud makes up, which only have to differ between
        # servers that share a database.
        Setting(("serverid",), "0", "integer", only_when_missing=True),
    ]


def first_settings(config: Config, nextcloud: Nextcloud, objectstore: dict) -> dict:
    """What its settings file holds before it is set up: the bucket and the place of its apps, which have to be
    there when Nextcloud makes its first files and enables its first apps."""
    docroot = config.docroot_of(nextcloud.user)
    return {
        "objectstore": objectstore,
        "apps_paths": [
            {"path": str(docroot / APPS), "url": "/apps", "writable": False},
            {"path": str(docroot / CUSTOM_APPS), "url": "/" + CUSTOM_APPS, "writable": True},
        ],
        "tempdirectory": str(config.tmp_of(nextcloud.user)),
        "htaccess.RewriteBase": "/",
    }


def mail_settings(config: Config) -> list[Setting]:
    """How a new Nextcloud sends its mail: over SMTP to this server's own Postfix, as nextcloud@HOSTNAME. Only
    set when it is installed, so it can be changed in Nextcloud itself afterwards."""
    return [
        Setting(("mail_smtpmode",), "smtp"),
        Setting(("mail_smtphost",), config.nextcloud_mail_host),
        Setting(("mail_smtpport",), str(config.nextcloud_mail_port), "integer"),
        Setting(("mail_from_address",), config.nextcloud_mail_from),
        Setting(("mail_domain",), config.hostname),
    ]


def current_settings(config: Config, nextcloud: Nextcloud) -> dict:
    """Every setting this Nextcloud has now, secrets included."""
    return _json(occ(config, nextcloud, "config:list", "system", "--private", "--output=json")).get("system", {})


def settings_to_change(wanted: list[Setting], current: dict) -> list[Setting]:
    """The settings that aren't what they should be, so a run that changes nothing says so."""
    return [setting for setting in wanted
            if (_value_at(current, setting.keys) is None if setting.only_when_missing
                else _value_at(current, setting.keys) != setting.typed)]


def apply_settings(config: Config, nextcloud: Nextcloud, to_change: list[Setting]) -> None:
    for setting in to_change:
        occ(config, nextcloud, "config:system:set", *setting.keys, f"--type={setting.kind}",
            f"--value={setting.value}")


def background_mode(config: Config, nextcloud: Nextcloud) -> str:
    try:
        return occ(config, nextcloud, "config:app:get", "core", "backgroundjobs_mode").strip()
    except CtlError:
        return ""


def tidy(config: Config, nextcloud: Nextcloud) -> list[str]:
    """What Nextcloud's overview page asks for after a setup, an import or an update. Returns what it did.

    The background jobs are run by cron, not by visitors' browsers; the rules for addresses without index.php
    are written into its .htaccess; and the indices, columns and keys a release adds are added to its database,
    which an upgrade leaves for later.
    """
    done = []
    if background_mode(config, nextcloud) != "cron":
        occ(config, nextcloud, "background:cron")
        done.append("Its background jobs are run by cron.")
    htaccess = config.docroot_of(nextcloud.user) / ".htaccess"
    before = files.read(htaccess)
    # Nextcloud writes its part of the file again each time, and takes domainctl's line out with it: only a file
    # that differs from what it was before is a change.
    occ(config, nextcloud, "maintenance:update:htaccess")
    _fix_htaccess(config, nextcloud)
    if files.read(htaccess) != before:
        done.append("Wrote its .htaccess again, with the rules of this release.")
        # OpenLiteSpeed reads a .htaccess once and keeps it: a changed one only counts after a restart.
        openlitespeed.restart(config.ols_root)
    for missing in ("db:add-missing-columns", "db:add-missing-indices", "db:add-missing-primary-keys"):
        occ(config, nextcloud, missing)
    return done


# What a Nextcloud brings from the server it ran on that has no place here: the addresses of the proxies in front
# of that server, which this one serves without, and debug mode, which is for developing Nextcloud itself.
LEFTOVERS = ("trusted_proxies", "forwarded_for_headers", "debug")
# What occ says when no column of the file tables is left to convert.
_BIGINT_DONE = "already up to date"


def optimize(config: Config, nextcloud: Nextcloud) -> list[str]:
    """Puts right what a Nextcloud brings from another server: the settings that belonged to that server, and what
    Nextcloud's own checks ask of its database. Tables are changed, so it runs in maintenance mode, and on a big
    Nextcloud it takes minutes. Each step only does something when there is something to do. Returns what it did.

    - The leftovers of its old server (LEFTOVERS) are taken out of its settings.
    - Tables an old MySQL stored compressed are stored as DYNAMIC, which is what Nextcloud wants.
    - A database that doesn't take 4-byte characters (emoji, in file names and chats) is made to; Nextcloud's own
      repair converts its tables once it is told it may.
    - The file ids that are still small numbers become big ones (db:convert-filecache-bigint).
    - Nextcloud's own repair steps run, the slow ones too: they bring its mimetypes and its tags up to date.
    """
    done = []
    current = current_settings(config, nextcloud)
    gone = [key for key in LEFTOVERS if key in current]
    for key in gone:
        occ(config, nextcloud, "config:system:delete", key)
    done.append(f"Took what only belonged to its old server out of its settings: {', '.join(gone)}." if gone else
                "Nothing of its old server is left in its settings.")
    database = str(current.get("dbname") or nextcloud.user)
    changed = []
    compressed = mariadb.compressed_tables(database)
    for table in compressed:
        mariadb.uncompress_table(database, table)
    if compressed:
        changed.append(f"stored {ui.plural(len(compressed), 'table')} uncompressed")
    if current.get("mysql.utf8mb4") is not True:
        mariadb.use_utf8mb4(database)
        occ(config, nextcloud, "config:system:set", "mysql.utf8mb4", "--type=boolean", "--value=true")
        changed.append("made it take 4-byte characters, like emoji in file names")
    if _BIGINT_DONE not in occ(config, nextcloud, "db:convert-filecache-bigint", "--no-interaction").lower():
        changed.append("made its file ids big numbers")
    done.append(f"Its database: {'; '.join(changed)}." if changed else
                "Its database is as Nextcloud wants it: no compressed tables, 4-byte characters, big file ids.")
    release = (parse_version(version(config, nextcloud.user)) or (0,))[0]
    old = incompatible_apps(config, nextcloud)
    for name, _ in old:
        occ(config, nextcloud, "app:remove", "--keep-data", name)
    done.append(f"Removed {ui.plural(len(old), 'app')} that can't run on Nextcloud {release} and fail every update: "
                f"{', '.join(f'{name} ({works})' for name, works in old)}. Their data stays in its database." if old else
                f"Its apps all run on Nextcloud {release}.")
    occ(config, nextcloud, "maintenance:repair", "--include-expensive")
    done.append("Ran Nextcloud's own repair steps, the slow ones too: its mimetypes and tags are up to date.")
    return done


_NEXTCLOUD_RANGE = re.compile(r"<nextcloud\b[^>]*>")
_VERSION_ATTRIBUTE = re.compile(r'(min|max)-version="(\d+)')


def incompatible_apps(config: Config, nextcloud: Nextcloud) -> list[tuple[str, str]]:
    """The apps it installed itself that can't run on the release it has, with the releases they do run on. They
    are switched off, since Nextcloud doesn't run them, but they stay, and every update tries to update them again
    and fails. An app that is on is never one of them."""
    release = (parse_version(version(config, nextcloud.user)) or (0,))[0]
    root = config.docroot_of(nextcloud.user) / CUSTOM_APPS
    if not release or not root.is_dir():
        return []
    enabled = {name for name, state in apps(config, nextcloud).items() if state == "enabled"}
    found = []
    for app in sorted(root.iterdir()):
        info = files.read(app / "appinfo" / "info.xml") if (app / "appinfo" / "info.xml").is_file() else None
        tag = _NEXTCLOUD_RANGE.search(info or "")
        if app.name in enabled or not tag:
            continue
        limits = dict(_VERSION_ATTRIBUTE.findall(tag.group(0)))
        low, high = int(limits.get("min", 0)), int(limits.get("max", 0))
        if (high and release > high) or (low and release < low):
            found.append((app.name, f"Nextcloud {low or '?'} to {high or '?'}"))
    return found


MAINTENANCE_KNOCK = "A sync client asked for files while it was in maintenance mode. That is harmless."


def log_errors(config: Config, nextcloud: Nextcloud, days: int = 7) -> list[tuple[int, str, str]]:
    """The errors in its log of the last week, each the same once: (how often, when last, what), the latest first.
    Nextcloud's own check only counts them."""
    path = config.data_of(nextcloud.user) / "nextcloud.log"
    since = datetime.now(UTC) - timedelta(days=days)
    seen: dict[str, list] = {}
    try:
        lines = path.open(errors="replace")
    except OSError:
        return []
    with lines:
        for line in lines:
            try:
                entry = json.loads(line)
                when = datetime.fromisoformat(str(entry.get("time")))
            except (ValueError, TypeError):
                continue
            if not isinstance(entry, dict) or int(entry.get("level") or 0) < 3 or when < since:
                continue
            exception = entry.get("exception")
            kind = str(exception.get("Exception") or "") if isinstance(exception, dict) else ""
            what = str((exception.get("Message") if isinstance(exception, dict) else None) or entry.get("message"))
            if kind.endswith("ServerMaintenanceMode"):
                # Every maintenance window makes these, one per sync client that knocks during it.
                what = MAINTENANCE_KNOCK
            elif entry.get("url") and entry.get("url") != "--":
                what += f" ({entry['method']} {entry['url']})" if entry.get("method") else f" ({entry['url']})"
            found = seen.setdefault(what, [0, when])
            found[0] += 1
            found[1] = max(found[1], when)
    return sorted(((count, f"{when:%Y-%m-%d %H:%M}", what) for what, (count, when) in seen.items()),
                  key=lambda error: error[1], reverse=True)


# --- Nextcloud Office -----------------------------------------------------------------------------------------

OFFICE_APP = "richdocuments"  # Nextcloud Office: the app that opens documents in Collabora's editor


def apps(config: Config, nextcloud: Nextcloud) -> dict[str, str]:
    """Every app of this Nextcloud, with "enabled" or "disabled" against it."""
    found = _json(occ(config, nextcloud, "app:list", "--output=json"))
    return {**{name: "disabled" for name in found.get("disabled", {})},
            **{name: "enabled" for name in found.get("enabled", {})}}


def office_settings(config: Config, addresses: list[str]) -> dict[str, str]:
    """What Nextcloud Office has to know: where Collabora is, and the addresses that may call back into Nextcloud
    as Collabora. That is this server's own, since Collabora reaches the Nextcloud by its name, over the internet."""
    return {
        "wopi_url": f"https://{config.office_host}",
        "public_wopi_url": f"https://{config.office_host}",
        "wopi_allowlist": ",".join(addresses),
    }


def office_app_settings(config: Config, nextcloud: Nextcloud) -> dict[str, str]:
    found = _json(occ(config, nextcloud, "config:list", OFFICE_APP, "--private", "--output=json"))
    return {key: str(value) for key, value in found.get("apps", {}).get(OFFICE_APP, {}).items()}


def connect_office(config: Config, nextcloud: Nextcloud, addresses: list[str]) -> list[str]:
    """Nextcloud Office switched on and pointed at this server's Collabora. Returns what it did."""
    done = []
    present = apps(config, nextcloud)
    if present.get(OFFICE_APP) != "enabled":
        occ(config, nextcloud, "app:enable" if OFFICE_APP in present else "app:install", OFFICE_APP)
        occ(config, nextcloud, "db:add-missing-indices")  # the tables the app brings want theirs
        done.append("Switched Nextcloud Office on.")
    current = office_app_settings(config, nextcloud)
    to_change = {key: value for key, value in office_settings(config, addresses).items() if current.get(key) != value}
    for key, value in to_change.items():
        occ(config, nextcloud, "config:app:set", OFFICE_APP, key, f"--value={value}")
    if to_change:
        # It asks Collabora what it can do and keeps the answer; without this the editor stays as it was.
        occ(config, nextcloud, f"{OFFICE_APP}:activate-config")
        done.append(f"Nextcloud Office opens documents in the Collabora at {config.office_host}.")
    return done


def disconnect_office(config: Config, nextcloud: Nextcloud) -> list[str]:
    """Nextcloud Office switched off. Returns what it did."""
    if apps(config, nextcloud).get(OFFICE_APP) != "enabled":
        return []
    occ(config, nextcloud, "app:disable", OFFICE_APP)
    return ["Switched Nextcloud Office off."]


def built_in_office(config: Config, nextcloud: Nextcloud) -> list[str]:
    """The apps of Collabora's built-in CODE server this Nextcloud has, on or off."""
    present = apps(config, nextcloud)
    return [name for name in nchosting.BUILT_IN_OFFICE if name in present]


def remove_built_in_office(config: Config, nextcloud: Nextcloud) -> list[str]:
    """Takes Collabora's built-in CODE server out: it runs a copy of Collabora inside the Nextcloud's own PHP, on
    this server's resources. Its virtual host doesn't let it run either way. Returns what it did."""
    found = built_in_office(config, nextcloud)
    for name in found:
        occ(config, nextcloud, "app:remove", name)
    return ["Removed Collabora's built-in CODE server: it doesn't run on this server."] if found else []


# OpenLiteSpeed gives a directory without its slash, so the condition in Nextcloud's own rules that lets
# /ocs-provider/ and /updater/ through never matches, and both end up at index.php, which knows neither.
HTACCESS_FIX = ("  # Written by domainctl: OpenLiteSpeed gives a directory without its slash, so the condition about\n"
                "  # ocs-provider and updater below never matches it.\n"
                "  RewriteRule ^(ocs-provider|updater)/?$ - [L]\n")
_GENERATED = "#### DO NOT CHANGE ANYTHING ABOVE THIS LINE ####"


def _fix_htaccess(config: Config, nextcloud: Nextcloud) -> bool:
    """Puts HTACCESS_FIX at the top of the rules Nextcloud writes into its .htaccess, before the one that sends
    everything else to index.php. Nextcloud writes that part again on every update, so this runs after each time.
    Returns whether the file changed."""
    path = config.docroot_of(nextcloud.user) / ".htaccess"
    text = files.read(path) if path.is_file() else None
    if not text or HTACCESS_FIX.splitlines()[-1] in text or _GENERATED not in text:
        return False
    head, _, rules = text.partition(_GENERATED)
    lines = rules.splitlines(keepends=True)
    start = next((number for number, line in enumerate(lines) if line.strip() == "<IfModule mod_rewrite.c>"), None)
    if start is None:
        return False
    after = start + 1
    if after < len(lines) and lines[after].strip() == "Options -MultiViews":
        after += 1
    lines.insert(after, HTACCESS_FIX)
    return files.replace_keeping_owner(path, head + _GENERATED + "".join(lines))


def setup_checks(config: Config, nextcloud: Nextcloud) -> list[tuple[str, str, str]]:
    """What Nextcloud's own checks find wrong: the warnings and errors of its overview page, as severity, name
    and description. These are what the administration manual recommends, checked by Nextcloud itself."""
    found = _json(occ_whatever_it_says(config, nextcloud, "setupchecks", "--output=json"))
    problems = []
    for checks in found.values():
        if not isinstance(checks, dict):
            continue
        for check in checks.values():
            if isinstance(check, dict) and check.get("severity") in ("warning", "error"):
                problems.append((check["severity"], str(check.get("name") or ""),
                                 _described(check).split("\n", 1)[0].strip()))
    return problems


def _described(check: dict) -> str:
    """A check's description with its placeholders filled in, the way the overview page shows it: {notify_push}
    is the name of that app. A link has no name worth showing, so it is left out."""
    parameters = check.get("descriptionParameters") or {}

    def name_of(found: re.Match) -> str:
        value = parameters.get(found.group(1)) if isinstance(parameters, dict) else None
        return f" {value['name']}" if isinstance(value, dict) and value.get("name") and found.group(1) != "link" \
            else ""

    return re.sub(r"\s*\{([a-z_-]+)\}", name_of, str(check.get("description") or "")).strip()


# --- Its background jobs -------------------------------------------------------------------------------------

def cron_path(config: Config, nextcloud: Nextcloud) -> Path:
    return config.cron_dir / f"nextcloud-{nextcloud.user}"


def cron(config: Config, nextcloud: Nextcloud) -> str:
    """The cron file of this Nextcloud's background jobs. Nextcloud expects them every five minutes: it takes the
    time of the last run as a sign that it is alive, and says so on its own settings page when it isn't."""
    user = nextcloud.user
    return f"""# Written by domainctl. Changes are overwritten.
# The background jobs of the Nextcloud at {nextcloud.domain}, on its own PHP and its own settings, as the user its
# pages run as.
PHP_INI_SCAN_DIR={nchosting.scan_dir(config, user)}
*/{config.nextcloud_cron_minutes} * * * * {config.web_user} {config.php()} -f {config.docroot_of(user)}/cron.php >/dev/null 2>&1
"""


def last_cron(config: Config, nextcloud: Nextcloud) -> int:
    """When the background jobs last ran, as seconds since 1970, or 0 when they never have."""
    try:
        return int(occ(config, nextcloud, "config:app:get", "core", "lastcron").strip())
    except (CtlError, ValueError):
        return 0


def write_cron(config: Config, nextcloud: Nextcloud) -> bool:
    return files.replace(cron_path(config, nextcloud), cron(config, nextcloud))


def remove_cron(config: Config, nextcloud: Nextcloud) -> bool:
    return files.remove(cron_path(config, nextcloud))


# --- Its settings file ---------------------------------------------------------------------------------------

# Nextcloud reads config.php and then every *.config.php beside it, each one's values over the last's.
_READ_SETTINGS = r"""
$merged = [];
foreach (array_slice($argv, 1) as $file) {
    $CONFIG = [];
    include $file;
    if (is_array($CONFIG)) { $merged = array_merge($merged, $CONFIG); }
}
echo json_encode($merged, JSON_THROW_ON_ERROR | JSON_PRESERVE_ZERO_FRACTION | JSON_UNESCAPED_SLASHES);
"""
# var_export is how Nextcloud writes the file itself.
_WRITE_SETTINGS = r"""
$values = json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR);
echo "<?php\n\$CONFIG = " . var_export($values, true) . ";\n";
"""


def read_settings(config: Config, directory: Path, merged: bool = True) -> dict:
    """A Nextcloud's settings as it reads them itself, from its config directory: config.php, and the other
    *.config.php files over it unless only config.php is asked for. PHP reads them, since they are PHP."""
    paths = [directory / SETTINGS_FILE]
    if merged:
        paths += sorted(path for path in directory.glob("*.config.php") if path.name != SETTINGS_FILE)
    if not paths[0].is_file():
        raise CtlError(f"There is no {paths[0]}.", hint="Give the directory Nextcloud is in, the one with occ.")
    found = system.run(str(config.php()), "-r", _READ_SETTINGS, "--", *(str(path) for path in paths))
    try:
        values = json.loads(found)
    except ValueError:
        raise CtlError(f"Can't read the settings in {directory}: PHP said {found.strip()[:200]}") from None
    return values if isinstance(values, dict) else {}


def settings_file_text(config: Config, values: dict) -> str:
    return system.run(str(config.php()), "-r", _WRITE_SETTINGS, stdin=json.dumps(values))


def write_settings_file(config: Config, user: str, values: dict) -> None:
    """Writes config.php as Nextcloud's own: the user its PHP runs as owns it, since occ refuses to run as
    anyone else, and nobody else may read the passwords in it."""
    path = config.docroot_of(user) / CONFIG / SETTINGS_FILE
    files.replace(path, settings_file_text(config, values))
    nchosting.own(path, config.web_user, config.web_group)
    path.chmod(0o640)


def write_data_marker(config: Config, user: str, text: str = DATA_MARKER_TEXT) -> None:
    marker = config.data_of(user) / DATA_MARKER
    if not marker.exists():
        marker.write_text(text)
        nchosting.own(marker, config.web_user, config.web_group)


# --- The files themselves ------------------------------------------------------------------------------------

def put_code_in_place(config: Config, nextcloud: Nextcloud, release: Version, progress: Progress | None = None) -> str:
    """Fetches that release and puts it in the web root, next to what is already there. Returns the version.

    For a Nextcloud that has none yet: the web root holds nothing but the challenge folder, and the files are
    simply added to it.
    """
    with _fetched(config, nextcloud, release, progress) as tree:
        shutil.copytree(tree, config.docroot_of(nextcloud.user), dirs_exist_ok=True)
    nchosting.create(config, nextcloud.user)
    return version(config, nextcloud.user)


def replace_code(config: Config, nextcloud: Nextcloud, release: Version, progress: Progress | None = None) -> Path:
    """Puts that release in the place of the one that is there. Returns where the old files were kept.

    Nextcloud's own updater rewrites the files it runs from, which it can't here: the code is root's and Nextcloud
    may only read it. So the new release is laid out beside the old one with this Nextcloud's own settings and its
    own apps in it, and then the two are swapped. The old files stay behind, so a release that turns out to be
    wrong can be put back by hand.
    """
    docroot = config.docroot_of(nextcloud.user)
    with _fetched(config, nextcloud, release, progress) as tree:
        _carry_over(docroot, tree)
        kept = config.home(nextcloud.user) / f"previous-{version(config, nextcloud.user) or 'nextcloud'}"
        system.remove_tree(kept)
        docroot.rename(kept)
        try:
            tree.rename(docroot)
        except OSError as error:
            kept.rename(docroot)  # the old Nextcloud goes back: a server without one is worse than an old one
            raise CtlError(f"Can't put the new Nextcloud in {docroot}: {error.strerror}.") from None
    nchosting.create(config, nextcloud.user)
    return kept


def needs_upgrade(config: Config, nextcloud: Nextcloud) -> bool:
    """Whether the files are newer than what is in the database, so Nextcloud won't serve a page until occ has
    brought the database up to date."""
    return bool(status(config, nextcloud).get("needsDbUpgrade"))


def upgrade(config: Config, nextcloud: Nextcloud) -> None:
    """Brings the database up to the version the files are, and the apps from the app store up to date with it."""
    occ(config, nextcloud, "upgrade")
    try:
        occ(config, nextcloud, "app:update", "--all")
    except CtlError:
        pass  # the app store is somebody else's server: an app that can't be updated now is updated next time


def _carry_over(docroot: Path, tree: Path) -> None:
    """Puts this Nextcloud's own settings and its own apps in the new release, so the swap keeps them."""
    for settings_file in sorted((docroot / CONFIG).glob("*.php")):
        if settings_file.name != "config.sample.php":
            shutil.copy2(settings_file, tree / CONFIG / settings_file.name)
    if (docroot / CUSTOM_APPS).is_dir():
        shutil.copytree(docroot / CUSTOM_APPS, tree / CUSTOM_APPS, symlinks=True, dirs_exist_ok=True)
    for app in sorted((docroot / APPS).iterdir()) if (docroot / APPS).is_dir() else []:
        # An app that the release brings itself is the release's own; one that isn't in it was put there by hand.
        if app.is_dir() and not (tree / APPS / app.name).exists():
            shutil.copytree(app, tree / APPS / app.name, symlinks=True)
    # Let's Encrypt's challenge folder is served from the web root, so it goes along.
    if (docroot / ".well-known").is_dir():
        shutil.copytree(docroot / ".well-known", tree / ".well-known", dirs_exist_ok=True)


def shipped_apps(config: Config, user: str) -> set[str]:
    """The apps the release in place brings itself."""
    apps = config.docroot_of(user) / APPS
    return {app.name for app in apps.iterdir() if app.is_dir()} if apps.is_dir() else set()


class _fetched:
    """A release, unpacked in a directory of its own next to the web root, cleaned up afterwards.

    Next to the web root, and not in /tmp: it is the same filesystem, so putting a release in place is a rename
    and not a copy of a few hundred megabytes.
    """

    def __init__(self, config: Config, nextcloud: Nextcloud, release: Version, progress: Progress | None = None) -> None:
        self._url = archive_url(config, release)
        self._home = config.home(nextcloud.user)
        self._progress = progress

    def __enter__(self) -> Path:
        self._workspace = Path(tempfile.mkdtemp(dir=self._home, prefix=".nextcloud-"))
        try:
            return _unpack(_download(self._url, self._workspace, self._progress), self._workspace)
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, kind, value, traceback) -> bool:
        system.remove_tree(self._workspace)
        return False


def _download(url: str, into: Path, progress: Progress | None = None) -> Path:
    """The archive, checked against the checksum published next to it: a download that was cut short or tampered
    with is not unpacked."""
    archive = into / url.rsplit("/", 1)[-1]
    _fetch(url, archive, progress)
    published = _fetch_text(f"{url}.sha256").split()
    if not published:
        raise CtlError(f"{url}.sha256 holds no checksum.")
    found = _sha256(archive)
    if found != published[0]:
        raise CtlError(f"The download from {url} isn't what it should be: its checksum is {found} and Nextcloud "
                       f"publishes {published[0]}.",
                       hint="Try again; if it happens twice, something is interfering with the download.")
    return archive


def _unpack(archive: Path, into: Path) -> Path:
    """Unpacks the archive and returns the directory Nextcloud is in. Nothing is let out of that directory: the
    archive is read with Python's own "data" rules, which refuse a name or a link that points outside it."""
    try:
        with tarfile.open(archive) as unpacked:
            unpacked.extractall(into, filter="data")
    except (OSError, tarfile.TarError) as error:
        raise CtlError(f"Can't unpack {archive.name}: {error}.") from None
    tree = into / ARCHIVE_DIRECTORY
    if not (tree / "occ").is_file():
        raise CtlError(f"{archive.name} doesn't hold a Nextcloud: there is no {ARCHIVE_DIRECTORY}/occ in it.")
    archive.unlink()
    return tree


def _fetch(url: str, path: Path, progress: Progress | None = None) -> None:
    """The file at the address, written to the path. A release is a quarter of a gigabyte, and Nextcloud's own
    server can send it slowly, so how far it is is told as it comes in: a screen that doesn't move for ten minutes
    looks like a program that has hung."""
    try:
        with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as answer, path.open("wb") as file:
            total, done = int(answer.headers.get("Content-Length") or 0), 0
            while chunk := answer.read(1 << 20):
                file.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    except (OSError, urllib.error.URLError) as error:
        raise CtlError(f"Can't download {url}: {getattr(error, 'reason', error)}.") from None


def _fetch_text(url: str, limit: int | None = 4096) -> str:
    try:
        with urllib.request.urlopen(url, timeout=DOWNLOAD_TIMEOUT) as answer:
            return answer.read(limit).decode(errors="replace")
    except (OSError, urllib.error.URLError) as error:
        raise CtlError(f"Can't download {url}: {getattr(error, 'reason', error)}.") from None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _json(text: str) -> dict:
    """The JSON in what occ printed. A warning or a notice in front of it is stepped over, since one line of PHP's
    own output would otherwise make everything unreadable."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return {}
    try:
        found = json.loads(text[start:end + 1])
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _value_at(values: dict, keys: tuple[str, ...]):
    """The value these keys lead to, or None when the path isn't there.

    A number is a place in a list as well as a key in an object: occ takes "trusted_domains 0" for the first of the
    trusted domains, and gives that setting back as a list.
    """
    found = values
    for key in keys:
        if isinstance(found, dict) and key in found:
            found = found[key]
        elif isinstance(found, list) and key.isdigit() and int(key) < len(found):
            found = found[int(key)]
        else:
            return None
    return found
