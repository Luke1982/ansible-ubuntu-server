"""Where a Nextcloud lives on this server: its Linux user and directories, its own PHP, and its virtual host.

Each Nextcloud has a Linux user and a home directory of its own, like a site, and a virtual host of its own
named after that user: it needs a newer PHP than the sites share, more of it, and settings of its own, none of
which a member of the sites' template can have. The note on the virtual host says domainctl made it, and for
which domain, so OpenLiteSpeed's own config is the one list of which Nextclouds there are.

Nextcloud's own code is root's: the files it is made of are only read, never written, and a program that may
rewrite its own code can be made to run anything. What it does write belongs to the user PHP runs as: its settings
(config), the apps it installs from the app store (custom_apps), the .htaccess it writes its rules for addresses
into, and its temporary files. The files people keep in it are in its bucket, and its data directory, which only
holds its log, is deliberately not under the web root.

OpenLiteSpeed is let into the home directory by an access control list, the way the sites do it, since the home
directory itself belongs to the Nextcloud's own Linux user.
"""

import os
import signal
from dataclasses import dataclass
from pathlib import Path

from serverctl import acl, certbot, files, openlitespeed, serving, system
from serverctl.errors import CtlError
from serverctl.openlitespeed import VirtualHost

from ..config import TOOL, Config

NOTE = "Managed by domainctl: the Nextcloud at "  # and its domain
HEADER = "# Written by domainctl. Changes are overwritten.\n"
PHP_HEADER = "; Written by domainctl. Changes are overwritten.\n"
PHP_SETTINGS_FILE = "60-nextcloud.ini"
CUSTOM_APPS = "custom_apps"
# Collabora's built-in CODE server: a copy of Collabora that runs inside a Nextcloud's own PHP, through a script in
# its own folder. Documents are opened in the Collabora of this server, so these are never let run.
BUILT_IN_OFFICE = ("richdocumentscode", "richdocumentscode_arm64")
# The file in its home directory that says domainctl made it, and for which domain.
MARKER = ".domainctl-nextcloud"
# A Nextcloud runs PHP and is served by OpenLiteSpeed's own user, like the sites: it has a Linux user of its
# own, but nothing logs in as it.
VHOST_SETTINGS = (("allowSymbolLink", "1"), ("enableScript", "1"), ("restrained", "1"), ("setUIDMode", "0"))

HOME_MODE = 0o750  # the Nextcloud's own user; OpenLiteSpeed gets in through an access control list
CODE_MODE = 0o755  # the code, which anyone may read and root alone may write
WRITABLE_MODE = 0o770  # what Nextcloud writes and nobody else reads: its settings, its data directory
APPS_MODE = 0o755  # the apps it installs from the app store, which OpenLiteSpeed serves too
PRIVATE_MODE = 0o700  # its temporary files


@dataclass(frozen=True)
class Nextcloud:
    user: str  # its Linux user, its virtual host, its database and the name of its certificate
    domain: str

    @property
    def url(self) -> str:
        return f"https://{self.domain}"


# --- Which ones there are ------------------------------------------------------------------------------------

def read(config: Config) -> list[str]:
    return openlitespeed.read(config.ols_root)


def all_nextclouds(config: Config, lines: list[str] | None = None) -> list[Nextcloud]:
    lines = read(config) if lines is None else lines
    found = [Nextcloud(name, note[len(NOTE):]) for name, note in openlitespeed.virtual_hosts(lines).items()
             if (note or "").startswith(NOTE)]
    return sorted(found, key=lambda nextcloud: nextcloud.domain)


def find(config: Config, name: str, lines: list[str] | None = None) -> Nextcloud | None:
    """The Nextcloud with this user name or this domain, or None."""
    return next((found for found in all_nextclouds(config, lines) if name in (found.user, found.domain)), None)


def serves_one_of(config: Config, names: tuple[str, ...], lines: list[str] | None = None) -> str | None:
    """A name a Nextcloud already has, so "domainctl add" doesn't make a site for it too."""
    for nextcloud in all_nextclouds(config, lines):
        if nextcloud.domain in names:
            return f"{nextcloud.domain} is already the Nextcloud {nextcloud.user}."
    return None


def made_here(config: Config, user: str) -> bool:
    """Whether this Linux user holds a Nextcloud domainctl made: its home has domainctl's marker in it. One that
    stopped halfway, or was taken off the server without --purge, keeps its files, and adding its domain again
    takes them back up; a Nextcloud set up by hand never has the marker, so it is never taken for one."""
    return (config.home(user) / MARKER).is_file()


def other_hosts(nextcloud: Nextcloud, lines: list[str]) -> dict[str, list[str]]:
    """The virtual hosts other than this Nextcloud's own that answer to its domain, with the listeners they do it
    on."""
    found: dict[str, list[str]] = {}
    http, https = openlitespeed.listeners(lines)
    for listener in (*http, *https):
        for host, names in openlitespeed.maps(lines, listener).items():
            if host != nextcloud.user and nextcloud.domain in names:
                found.setdefault(host, []).append(listener)
    return found


# --- Its virtual host ----------------------------------------------------------------------------------------

def save(config: Config, nextcloud: Nextcloud, with_certificate: bool, take_from: str | None = None) -> bool:
    """Writes the Nextcloud's settings and puts its virtual host in OpenLiteSpeed's config, on port 80 and, once
    there is a certificate, on 443. Returns whether anything changed.

    take_from is a virtual host that answers to the domain now, a Nextcloud set up by hand that this one is
    imported from: the domain is taken off it, and nothing else of it changes.
    """
    with openlitespeed.locked():
        lines = read(config)
        http, https = openlitespeed.listeners(lines)
        if not http:
            raise CtlError("OpenLiteSpeed has no HTTP listener on port 80, where Let's Encrypt checks a name.",
                           hint="Add one in WebAdmin.")
        updated = lines
        for host, listeners in other_hosts(nextcloud, lines).items():
            if host != take_from:
                raise CtlError(f"{nextcloud.domain} is already served by {host}.",
                               hint="Remove it first, or choose another domain.")
            for listener in listeners:
                left = [name for name in openlitespeed.maps(updated, listener)[host] if name != nextcloud.domain]
                updated = (openlitespeed.with_map(updated, listener, host, *left) if left
                           else openlitespeed.without_map(updated, listener, host))
        with system.as_user(config.ols_user):
            site_file(config, nextcloud.user).parent.mkdir(parents=True, exist_ok=True)
            changed = files.replace(site_file(config, nextcloud.user), settings(config, nextcloud, with_certificate))
        host = VirtualHost(nextcloud.user, f"{config.home(nextcloud.user)}/",
                           f"$SERVER_ROOT/conf/vhosts/{nextcloud.user}/vhconf.conf", NOTE + nextcloud.domain,
                           VHOST_SETTINGS)
        updated = openlitespeed.with_virtual_host(updated, host)
        for listener in http:
            updated = openlitespeed.with_map(updated, listener, nextcloud.user, nextcloud.domain)
        for listener in https:
            if with_certificate:
                updated = openlitespeed.with_map(updated, listener, nextcloud.user, nextcloud.domain)
            else:
                updated = openlitespeed.without_map(updated, listener, nextcloud.user)
        if updated != lines:
            openlitespeed.write(config.ols_root, updated, TOOL)
            changed = True
    return changed


def remove(config: Config, nextcloud: Nextcloud) -> bool:
    """Takes the virtual host out of OpenLiteSpeed's config, and its settings file away. Returns whether anything
    changed."""
    with openlitespeed.locked():
        lines = read(config)
        updated = openlitespeed.without_virtual_host(lines, nextcloud.user)
        http, https = openlitespeed.listeners(lines)
        for listener in (*http, *https):
            updated = openlitespeed.without_map(updated, listener, nextcloud.user)
        changed = updated != lines
        if changed:
            openlitespeed.write(config.ols_root, updated, TOOL)
    path = site_file(config, nextcloud.user)
    if files.remove(path):
        changed = True
        if path.parent.is_dir() and not any(path.parent.iterdir()):
            path.parent.rmdir()
    return changed


def site_file(config: Config, user: str) -> Path:
    """Where WebAdmin keeps a virtual host's settings."""
    return config.ols_root / "conf" / "vhosts" / user / "vhconf.conf"


def certificate_path(config: Config, nextcloud: Nextcloud) -> Path:
    return certbot.live(config.letsencrypt_dir, nextcloud.user) / "fullchain.pem"


def certified(config: Config, nextcloud: Nextcloud) -> bool:
    return certbot.exists(config.letsencrypt_dir, nextcloud.user) and \
        not certbot.is_placeholder(config.letsencrypt_dir, nextcloud.user)


def obtain(config: Config, nextcloud: Nextcloud) -> None:
    """Gets the certificate, after a test run: a failed validation counts against Let's Encrypt's limits, a test
    run's doesn't. Raises CtlError with what Let's Encrypt said when it refuses.

    The virtual host never sends Let's Encrypt's challenges to HTTPS, so nothing is switched off for this.
    """
    for dry_run in (True, False):
        certbot.obtain(config.letsencrypt_dir, config.letsencrypt_email, nextcloud.user,
                       config.docroot_of(nextcloud.user), [nextcloud.domain], dry_run=dry_run)


def settings(config: Config, nextcloud: Nextcloud, with_certificate: bool) -> str:
    """The virtual host's own settings file, as WebAdmin would write it."""
    user, docroot = nextcloud.user, config.docroot_of(nextcloud.user)
    live = certbot.live(config.letsencrypt_dir, user)
    # The address on OpenLiteSpeed's own error pages. Left out when this server has none, rather than written as
    # an empty setting.
    admin = f"adminEmails               {config.admin_email}\n" if config.admin_email else ""
    ssl = f"""
# Its own certificate, which certbot got through this virtual host.
vhssl  {{
  keyFile                 {live}/privkey.pem
  certFile                {live}/fullchain.pem
  certChain               1
}}
""" if with_certificate else ""
    # Collabora's built-in CODE server runs through a script in its app's folder. Nobody may reach that folder, so
    # it can't run here even when somebody installs it again from the app store.
    built_in = "".join(f"""
context /{CUSTOM_APPS}/{app}/  {{
  location                {docroot}/{CUSTOM_APPS}/{app}/
  allowBrowse             0
}}
""" for app in BUILT_IN_OFFICE)
    return f"""{HEADER}# The Nextcloud at {nextcloud.domain}. A virtual host of its own, not a member of the sites'
# template: it needs a newer PHP than the sites share, more of it, and settings of its own.
docRoot                   {docroot}/
{admin}enableGzip                1
enableBr                  1
enableIpGeo               0

errorlog {config.logs_of(user)}/error.log  {{
  useServer               0
  logLevel                ERROR
  rollingSize             1M
  keepDays                30
  compressArchive         1
}}

accesslog {config.logs_of(user)}/access.log  {{
  useServer               0
  rollingSize             10M
  keepDays                30
  compressArchive         1
}}

index  {{
  useServer               0
  autoIndex               0
  indexFiles              index.php, index.html
}}

# The PHP of this Nextcloud alone: a pool only this virtual host reaches, with its own settings
# ({php_settings_path(config, user)}).
extprocessor {processor(user)}  {{
  type                    lsapi
  address                 {socket(user)}
  maxConns                {openlitespeed.connections_per_worker(config.nextcloud_php_children, read(config))}
  env                     PHP_LSAPI_CHILDREN={config.nextcloud_php_children}
  env                     PHP_INI_SCAN_DIR={scan_dir(config, user)}
  env                     LSAPI_AVOID_FORK=200M
  initTimeout             60
  retryTimeout            0
  persistConn             1
  pcKeepAliveTimeout      {openlitespeed.PHP_IDLE_SECONDS}
  respBuffer              0
  autoStart               1
  path                    {config.lsphp()}
  backlog                 100
  instances               1
  memSoftLimit            0
  memHardLimit            0
  procSoftLimit           400
  procHardLimit           500
}}

scripthandler  {{
  add                     lsapi:{processor(user)} php
}}
{ssl}
# Let's Encrypt asks for its challenge over plain HTTP. Serving it from a context of its own means the folder is
# reachable whatever Nextcloud's own .htaccess does with the rest.
context /{serving.CHALLENGES}/  {{
  location                {docroot}/{serving.CHALLENGES}/
  allowBrowse             1
}}

{built_in}
# OpenLiteSpeed reads the rules in Nextcloud's own .htaccess: the addresses calendars and address books are
# looked for at, the addresses without index.php, and the files nobody may fetch.
rewrite  {{
  enable                  1
  autoLoadHtaccess        1
  rules                   <<<END_rules
RewriteCond %{{REQUEST_URI}} !^/\\.well-known/acme-challenge/
RewriteCond %{{HTTPS}} off
RewriteRule .* https://%{{HTTP_HOST}}%{{REQUEST_URI}} [L,R=301]
  END_rules
}}

# The other security headers come from Nextcloud's PHP itself, which sends them when the web server doesn't.
context /  {{
  location                {docroot}/
  allowBrowse             1
  extraHeaders            <<<END_extraHeaders
Strict-Transport-Security: max-age=15552000; includeSubDomains
  END_extraHeaders
}}

# LiteSpeed's page cache stays off: one person's pages are never served to another.
module cache  {{
  ls_enabled              0
}}
"""


# --- Its directories -----------------------------------------------------------------------------------------

def directories(config: Config, user: str) -> dict[Path, tuple[str, int]]:
    """Every directory a Nextcloud has, with the user that owns it and its mode, outermost first. The group is the
    owner's own, except on what PHP writes: that gets PHP's group, so a file Nextcloud makes stays readable to it.
    """
    docroot = config.docroot_of(user)
    return {
        config.home(user): (user, HOME_MODE),
        **{parent: ("root", CODE_MODE) for parent in _between(config.home(user), docroot)},
        docroot: ("root", CODE_MODE),
        docroot / ".well-known": ("root", CODE_MODE),
        serving.challenge_dir(docroot): ("root", CODE_MODE),
        docroot / "config": (config.web_user, WRITABLE_MODE),
        docroot / CUSTOM_APPS: (config.web_user, APPS_MODE),
        config.data_of(user): (config.web_user, WRITABLE_MODE),
        config.tmp_of(user): (config.web_user, PRIVATE_MODE),
        config.logs_of(user): (user, CODE_MODE),
    }


def create(config: Config, user: str) -> None:
    """Makes the directories, each with its owner and mode. Anything already there stays where it is, with its
    owner and mode put right: a Nextcloud that is repaired keeps its files.

    What is in config and custom_apps is Nextcloud's own, all the way down: an app copied in by root, or a release
    laid out by root, would otherwise be one it can't update. The .htaccess is its own as well, so it can write
    its rules into it.
    """
    for path, (owner, mode) in directories(config, user).items():
        path.mkdir(parents=True, exist_ok=True)
        own(path, owner, config.web_group if owner == config.web_user else owner)
        path.chmod(mode)
    marker = config.home(user) / MARKER
    if not marker.exists():
        marker.write_text("A Nextcloud domainctl made. \"domainctl nextcloud list\" shows it.\n")
    docroot = config.docroot_of(user)
    for tree in (docroot / "config", docroot / CUSTOM_APPS):
        for path in tree.rglob("*"):
            if not path.is_symlink():
                own(path, config.web_user, config.web_group)
    htaccess = docroot / ".htaccess"
    if htaccess.is_file() and not htaccess.is_symlink():
        own(htaccess, config.web_user, config.web_group)


def permissions(config: Config, user: str) -> dict[Path, dict[str, str]]:
    """The access control entries each path should have, in the order they are applied. Only what OpenLiteSpeed
    reaches by itself needs one: the way into the home directory, the code it serves, and the logs."""
    home = config.home(user)
    return {
        home: acl.traversable_by(config.web_user),
        **{parent: acl.traversable_by(config.web_user) for parent in _between(home, config.docroot_of(user))},
        config.docroot_of(user): acl.readable_by(config.web_user),
        config.logs_of(user): acl.writable_by(config.web_user),
    }


def apply_permissions(config: Config, user: str) -> bool:
    """Sets the entries that aren't right yet. Returns whether anything changed."""
    return any([acl.apply(path, entries) for path, entries in permissions(config, user).items()])


def missing_permissions(config: Config, user: str) -> dict[Path, dict[str, str]]:
    found = {path: acl.missing(path, entries) for path, entries in permissions(config, user).items()}
    return {path: entries for path, entries in found.items() if entries}


def own(path: Path, user: str, group: str) -> None:
    passwd = system.find_user(user)
    gid = passwd.pw_gid if group == user else system.find_group(group).gr_gid
    os.chown(path, passwd.pw_uid, gid, follow_symlinks=False)


def _between(home: Path, docroot: Path) -> list[Path]:
    """The directories under the home directory on the way to the web root, nearest first."""
    return list(reversed(docroot.parents))[len(home.parts):]


# --- Its PHP -------------------------------------------------------------------------------------------------

def processor(user: str) -> str:
    """The name of the external application in the virtual host."""
    return f"{user}-php"


def socket(user: str) -> str:
    """Where OpenLiteSpeed talks to it. A socket, not a port: nothing outside this server reaches it."""
    return f"uds://tmp/lshttpd/{user}-php.sock"


def scan_dir(config: Config, user: str) -> str:
    """The directories PHP reads its .ini files from: the modules of this PHP, then this Nextcloud's settings."""
    return f"{config.php_ini_dir()}/mods-available:{config.php_settings_dir(user)}"


def php_settings_path(config: Config, user: str) -> Path:
    return config.php_settings_dir(user) / PHP_SETTINGS_FILE


def php_settings(config: Config, user: str, domain: str) -> str:
    """The .ini file of one Nextcloud's PHP, with what Nextcloud's administration manual recommends."""
    tmp = config.tmp_of(user)
    return f"""{PHP_HEADER}; The PHP of the Nextcloud at {domain}: a pool of its own ({processor(user)} in its virtual
; host), so nothing of this reaches the other sites on this server.
memory_limit = {config.nextcloud_php_memory_mb}M
; A browser that uploads a file in one piece is held to this; Nextcloud's own uploads are cut into chunks and are
; not.
upload_max_filesize = {config.nextcloud_php_upload_gb}G
post_max_size = {config.nextcloud_php_upload_gb}G
; occ and cron.php do work that takes minutes: an import, an upgrade, a big folder moved in the bucket.
max_input_time = {config.nextcloud_php_time_limit}
max_execution_time = {config.nextcloud_php_time_limit}
; Nextcloud writes downloads out as it reads them, so they are not held in memory first.
output_buffering = 0
default_charset = "UTF-8"
upload_tmp_dir = {tmp}
sys_temp_dir = {tmp}
; The compiled PHP of Nextcloud and its apps. save_comments stays on: Nextcloud reads the comments of its own code
; to find out what its classes do.
opcache.enable = 1
opcache.enable_cli = 1
opcache.save_comments = 1
opcache.memory_consumption = {config.nextcloud_php_opcache_mb}
opcache.interned_strings_buffer = 64
opcache.max_accelerated_files = {config.nextcloud_php_opcache_files}
opcache.revalidate_freq = 60
; Nextcloud's own cache (memcache.local). The command line gets it too, or occ and cron.php would each warm a cache
; of their own and leave the pages' cache as it was.
apc.enabled = 1
apc.shm_size = {config.nextcloud_php_apcu_mb}M
apc.enable_cli = 1
"""


def write_php_settings(config: Config, user: str, domain: str) -> bool:
    """Writes the .ini file. Returns whether it changed."""
    config.php_settings_dir(user).mkdir(parents=True, exist_ok=True)
    return files.replace(php_settings_path(config, user), php_settings(config, user, domain))


def remove_php_settings(config: Config, user: str) -> bool:
    removed = files.remove(php_settings_path(config, user))
    directory = config.php_settings_dir(user)
    if directory.is_dir() and not any(directory.iterdir()):
        directory.rmdir()
    return removed


def php_installed(config: Config) -> bool:
    """Whether the PHP Nextcloud runs on is on this server: the playbook installs it with web_nextcloud."""
    return config.lsphp().is_file() and config.php().is_file()


def stop_pool(config: Config, user: str) -> int:
    """Stops the PHP processes of one Nextcloud, so the next request starts them with its settings as they are now.
    Returns how many were stopped.

    OpenLiteSpeed's graceful restart leaves the PHP processes that are running in place, and those keep the
    settings they started with. A pool's processes are known by the settings directory in their environment.
    """
    wanted = f"PHP_INI_SCAN_DIR={scan_dir(config, user)}".encode()
    stopped = 0
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            if os.readlink(process / "exe") != str(config.lsphp()):
                continue
            if wanted not in (process / "environ").read_bytes().split(b"\0"):
                continue
            os.kill(int(process.name), signal.SIGTERM)
            stopped += 1
        except OSError:
            continue  # it ended while this ran, or it isn't ours to read
    return stopped
