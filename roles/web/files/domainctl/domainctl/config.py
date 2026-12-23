"""Settings from /etc/domainctl/config.json, written by Ansible, plus system paths."""

import json
import os
from dataclasses import MISSING, dataclass, fields
from pathlib import Path

from serverctl.errors import CtlError
from serverctl.transip import Access

TOOL = "domainctl"
DEFAULT_PATH = Path("/etc/domainctl/config.json")


@dataclass(frozen=True)
class Config:
    # The server's own name, used to label the API tokens domainctl asks TransIP for.
    hostname: str
    # Where a site's Linux user gets its home directory, which is also the virtual host's root.
    home_root: Path = Path("/home")
    user_shell: str = "/bin/bash"  # so "su - USER" works; sshd's AllowUsers decides who may log in
    # The directories made inside a home directory, relative to it. The template serves the first one and
    # writes its logs in the second, through $VH_ROOT. A site whose pages live deeper -- the public folder of
    # a Laravel or Symfony application -- has a web root of its own instead, and a virtual host to serve it.
    docroot: str = "public_html/www"
    logs: str = "logs"
    # OpenLiteSpeed
    ols_root: Path = Path("/usr/local/lsws")
    ols_user: str = "lsadm"  # owns OpenLiteSpeed's config directory, and WebAdmin runs as it
    web_user: str = "nobody"  # the user OpenLiteSpeed serves and runs PHP as; the one the ACLs let in
    # What the template gives every site, and what a site with a virtual host of its own is given to match.
    admin_email: str = ""  # shown on OpenLiteSpeed's own error pages
    log_level: str = "ERROR"
    template: str = "webhosting"  # the vhTemplate in httpd_config.conf that the sites are members of
    template_file: str = "conf/templates/webhosting.conf"  # its settings, relative to ols_root
    # Let's Encrypt. A site's certificate is named after its user, because the template looks it up as $VH_NAME.
    letsencrypt_dir: Path = Path("/etc/letsencrypt")
    letsencrypt_email: str = ""  # for a new Let's Encrypt account; without it, one is made without an address
    # The TransIP login and key, shared with mailctl so they're entered once per server.
    transip_settings: Path = Path("/etc/transip/transip.json")
    transip_key: Path = Path("/etc/transip/transip.key")
    # piSignage (domainctl signage): where its code comes from, which branch, and where each server's port and
    # database are kept for systemd.
    signage_repo: str = "https://github.com/colloqi/pisignage-server.git"
    signage_version: str = "master"
    signage_settings: Path = Path("/etc/pisignage")
    # Nextcloud (domainctl nextcloud). The group of the user OpenLiteSpeed runs PHP as: what Nextcloud writes is
    # that user's, and its group's, so it stays readable to PHP.
    web_group: str = "nogroup"
    # The directories a Nextcloud has besides its web root and its logs: its data directory, which holds no more
    # than its log and a marker when the files are in a bucket, and its temporary files, where uploads are put
    # together before they go to the bucket.
    nextcloud_data: str = "data"
    nextcloud_tmp: str = "tmp"
    # LiteSpeed's PHP that runs Nextcloud: a version of its own, newer than the one the sites share. Each
    # Nextcloud has a pool of it that no other site reaches, with these settings.
    nextcloud_php_package: str = "lsphp85"
    nextcloud_php_version: str = "8.5"
    # The PHP processes one Nextcloud may have. Each OpenLiteSpeed worker may hold its share of them (maxConns),
    # worked out from the number of workers in httpd_config.conf.
    nextcloud_php_children: int = 50
    nextcloud_php_memory_mb: int = 512
    nextcloud_php_upload_gb: int = 16
    nextcloud_php_time_limit: int = 3600
    nextcloud_php_opcache_mb: int = 256
    nextcloud_php_opcache_files: int = 20000
    nextcloud_php_apcu_mb: int = 128
    # Where the releases are fetched from: every one is there, with its checksum next to it.
    nextcloud_releases: str = "https://download.nextcloud.com/server/releases"
    nextcloud_cron_minutes: int = 5
    cron_dir: Path = Path("/etc/cron.d")
    # Redis, installed with the web role: Nextcloud's cache and its file locking. Every Nextcloud may share one
    # database, because the keys it writes start with its own instance id; the WordPress sites use 0.
    nextcloud_redis_host: str = "localhost"
    nextcloud_redis_port: int = 6379
    nextcloud_redis_database: int = 1
    nextcloud_phone_region: str = "NL"
    # How a new Nextcloud sends its mail, when this server has Postfix: over SMTP to it, as this name at the
    # hostname. Only set when it is installed, so it can be changed in Nextcloud itself afterwards.
    nextcloud_mail_host: str = "localhost"
    nextcloud_mail_port: int = 25
    nextcloud_mail_from: str = "nextcloud"
    # The bucket a Nextcloud keeps its files in: Scaleway's object storage, one bucket per Nextcloud, in a project
    # of its own with a key of its own. The key those are made with is entered once per server with "domainctl
    # nextcloud credentials" and kept in scaleway_settings; what was made for each Nextcloud is kept in
    # scaleway_made. Both are readable by root alone.
    scaleway_settings: Path = Path("/etc/domainctl/scaleway.json")
    scaleway_made: Path = Path("/etc/domainctl/nextcloud")
    scaleway_api: str = "https://api.scaleway.com"
    s3_region: str = "nl-ams"  # Amsterdam; fr-par and pl-waw are Scaleway's others
    # The Collabora Online on this server, which its Nextclouds open documents in: the name it is reached at, or
    # nothing when this server has none. Each Nextcloud domainctl keeps is let into it and has Nextcloud Office
    # pointed at it.
    office_host: str = ""
    coolwsd_config: Path = Path("/etc/coolwsd/coolwsd.xml")
    coolwsd_service: str = "coolwsd"
    s3_endpoint: str = "s3.{region}.scw.cloud"
    s3_storage_class: str = "STANDARD"

    def home(self, user: str) -> Path:
        return self.home_root / user

    def docroot_of(self, user: str, webroot: str = "") -> Path:
        """Where a site's pages are: its own web root inside the home directory, or the one the template serves."""
        return self.home(user) / (webroot or self.docroot)

    def logs_of(self, user: str) -> Path:
        return self.home(user) / self.logs

    def template_path(self) -> Path:
        return self.ols_root / self.template_file

    def data_of(self, user: str) -> Path:
        """A Nextcloud's data directory. Deliberately not under the web root."""
        return self.home(user) / self.nextcloud_data

    def tmp_of(self, user: str) -> Path:
        return self.home(user) / self.nextcloud_tmp

    def nextcloud_php_root(self) -> Path:
        return self.ols_root / self.nextcloud_php_package

    def lsphp(self) -> Path:
        """The PHP OpenLiteSpeed runs a Nextcloud's pages on."""
        return self.nextcloud_php_root() / "bin" / "lsphp"

    def php(self) -> Path:
        """The same PHP on the command line, for occ and the background jobs."""
        return self.nextcloud_php_root() / "bin" / "php"

    def php_ini_dir(self) -> Path:
        return self.nextcloud_php_root() / "etc" / "php" / self.nextcloud_php_version

    def php_settings_dir(self, user: str) -> Path:
        """Where the settings of one Nextcloud's PHP go. PHP reads every .ini in it."""
        return self.php_ini_dir() / f"{user}.d"

    def s3_host(self, region: str) -> str:
        return self.s3_endpoint.format(region=region)

    def transip_access(self) -> Access:
        return Access(self.transip_settings, self.transip_key, self.hostname, TOOL)


def load(path: Path | None = None) -> Config:
    path = path or Path(os.environ.get("DOMAINCTL_CONFIG", DEFAULT_PATH))
    try:
        data = json.loads(path.read_text())
    except OSError as error:
        raise CtlError(f"Can't read {path}: {error.strerror}.",
                       hint="Run the Ansible playbook for this server.") from None
    except ValueError as error:  # invalid JSON or invalid UTF-8
        raise CtlError(f"{path} isn't valid JSON: {error}.") from None
    if not isinstance(data, dict):
        raise CtlError(f"{path} should hold a JSON object.")

    settings = {setting.name: setting for setting in fields(Config)}
    unknown = sorted(data.keys() - settings.keys())
    if unknown:
        raise CtlError(f"Unknown setting in {path}: {', '.join(unknown)}.")
    missing = [name for name, setting in settings.items()
               if setting.default is MISSING and setting.default_factory is MISSING and name not in data]
    if missing:
        raise CtlError(f"{path} is missing: {', '.join(missing)}.")

    values = {}
    for name, value in data.items():
        default = settings[name].default
        convert = _path if isinstance(default, Path) else _number if isinstance(default, int) else _text
        try:
            values[name] = convert(value)
        except (TypeError, ValueError):
            raise CtlError(f"Invalid value for {name} in {path}.") from None
    return Config(**values)


def _text(value) -> str:
    if not isinstance(value, str):
        raise TypeError(value)
    return value


def _path(value) -> Path:
    return Path(_text(value))


def _number(value) -> int:
    """A whole number, given as a number or as text: Ansible writes every value in config.json as text unless it
    is told otherwise, so a port read from there is "6379" and not 6379."""
    if isinstance(value, bool):
        raise TypeError(value)
    if isinstance(value, int):
        return value
    return int(_text(value).strip())
