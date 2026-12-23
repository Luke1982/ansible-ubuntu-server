"""domainctl nextcloud end to end, against a temporary server: nothing here runs as root, runs PHP, touches MariaDB
or reaches Scaleway. Nextcloud's occ is a stand-in that remembers what it was told."""

import grp
import json
import os
import stat
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from typer.testing import CliRunner

from domainctl import cli, session
from domainctl.core import nchosting, ncimport, nextcloud, s3, scaleway
from domainctl.core.nchosting import Nextcloud
from serverctl import certbot, mariadb, openlitespeed, serving, system, users
from serverctl.errors import CtlError

HERE = {ip_address("81.4.127.10")}
ADMIN = scaleway.Admin("SCWADMINAAAAAAAAAAAA", "11111111-2222-4333-8444-555555555555", "org-1")


class _Resolver:
    answers = {"cloud.example.nl": HERE, "nc.example.nl": HERE}

    def addresses(self, name):
        return set(self.answers.get(name, set()))

    def txt(self, name): return []
    def mx(self, name): return []
    def srv(self, name): return []
    def ptr(self, address): return []


class _Occ:
    """Nextcloud as occ shows it: its settings, whether it is set up, and the commands it was given."""

    def __init__(self):
        self.installed = False
        self.system: dict = {}
        self.core: dict = {}
        self.maintenance = False
        self.calls: list[tuple[str, ...]] = []
        self.deleted: set[str] = set()
        self.bigint = "All tables already up to date!"
        self.apps = {"files": "enabled", "dav": "enabled"}
        self.app_settings: dict[str, dict] = {}

    def __call__(self, config, found, *args):
        self.calls.append(args)
        command = args[0] if args else ""
        if command == "status":
            return "Some warning first\n" + json.dumps({"installed": self.installed, "versionstring": "35.0.2",
                                                        "maintenance": self.maintenance})
        if command == "maintenance:install":
            self.installed = True
        elif command == "app:list":
            return json.dumps({state: {name: "1.0" for name, now in self.apps.items() if now == state}
                               for state in ("enabled", "disabled")})
        elif command in ("app:install", "app:enable"):
            self.apps[args[1]] = "enabled"
        elif command == "app:disable":
            self.apps[args[1]] = "disabled"
        elif command == "app:remove":
            self.apps.pop(args[1], None)
        elif command == "config:list" and len(args) > 1 and args[1] != "system":
            return json.dumps({"apps": {args[1]: self.app_settings.get(args[1], {})}})
        elif command == "config:app:set":
            self.app_settings.setdefault(args[1], {})[args[2]] = args[3].split("=", 1)[1]
        elif command == "config:list":
            # What its settings file holds, with what occ set over it, as Nextcloud reads them together.
            path = config.docroot_of(found.user) / "config" / "config.php"
            written = json.loads(path.read_text()) if path.is_file() else {}
            merged = {**written, **self.system}
            return json.dumps({"system": {key: value for key, value in merged.items() if key not in self.deleted}})
        elif command == "config:system:delete":
            self.deleted.add(args[1])
            self.system.pop(args[1], None)
        elif command == "db:convert-filecache-bigint":
            return self.bigint
        elif command == "config:system:set":
            keys, value = args[1:-2], args[-1].split("=", 1)[1]
            kind = args[-2].split("=", 1)[1]
            typed = int(value) if kind == "integer" else value == "true" if kind == "boolean" else value
            self.deleted.discard(keys[0])
            place = self.system
            for key in keys[:-1]:
                place = place.setdefault(key, {})
            place[keys[-1]] = typed
        elif command == "config:app:get":
            if args[2] not in self.core:
                raise CtlError("not set")
            return str(self.core[args[2]])
        elif command == "background:cron":
            self.core["backgroundjobs_mode"] = "cron"
        elif command == "maintenance:mode":
            self.maintenance = args[1] == "--on"
        return ""

    def ran(self, command: str) -> bool:
        return any(call and call[0] == command for call in self.calls)


@pytest.fixture
def occ():
    return _Occ()


class _Scaleway:
    """Scaleway's API as domainctl uses it: what it was asked to make, and what it says about the server's key."""

    def __init__(self):
        self.projects: list[dict] = [{"id": "p-default", "name": "default"}]
        self.applications: list[dict] = [{"id": "a-admin", "name": "domainctl", "organization_id": "org-1"}]
        self.policies: list[dict] = []
        self.keys: list[dict] = []
        self.refuse: dict[str, tuple[int, dict]] = {}  # path -> what Scaleway answers instead

    def __call__(self, method, url, headers, body):
        address = urlparse(url)
        path, query = address.path, parse_qs(address.query)
        sent = json.loads(body) if body else {}
        if path in self.refuse:
            status, answer = self.refuse[path]
            return status, json.dumps(answer).encode()
        if headers.get("X-Auth-Token") != ADMIN.secret_key:
            return 401, b'{"message": "authentication is denied", "type": "denied_authentication"}'
        number = len(self.projects) + len(self.applications) + len(self.policies) + len(self.keys)
        if (method, path) == ("GET", f"/iam/v1alpha1/api-keys/{ADMIN.access_key}"):
            return 200, json.dumps({"access_key": ADMIN.access_key, "application_id": "a-admin"}).encode()
        if (method, path) == ("GET", "/iam/v1alpha1/applications/a-admin"):
            return 200, json.dumps(self.applications[0]).encode()
        if path == "/account/v3/projects":
            if method == "POST":
                self.projects.append({"id": f"p-{number}", **sent})
                return 200, json.dumps(self.projects[-1]).encode()
            named = [each for each in self.projects if each["name"].startswith(query.get("name", [""])[0])]
            return 200, json.dumps({"projects": named}).encode()
        if path == "/iam/v1alpha1/applications":
            if method == "POST":
                self.applications.append({"id": f"a-{number}", **sent})
                return 200, json.dumps(self.applications[-1]).encode()
            named = [each for each in self.applications if each["name"].startswith(query.get("name", [""])[0])]
            return 200, json.dumps({"applications": named}).encode()
        if path == "/iam/v1alpha1/policies":
            if method == "POST":
                self.policies.append({"id": f"pol-{number}", **sent})
                return 200, json.dumps(self.policies[-1]).encode()
            wanted = query.get("application_ids", [])
            found = [each for each in self.policies if not wanted or each["application_id"] in wanted]
            return 200, json.dumps({"policies": found}).encode()
        if (method, path) == ("POST", "/iam/v1alpha1/api-keys"):
            self.keys.append({"access_key": f"SCWNEXTCLOUD{len(self.keys):08d}", "secret_key": f"secret-{number}",
                              **sent})
            return 200, json.dumps(self.keys[-1]).encode()
        return 404, b'{"message": "not found"}'


@pytest.fixture
def scw(monkeypatch):
    fake = _Scaleway()
    monkeypatch.setattr(scaleway, "_send", fake)
    return fake


@pytest.fixture
def made():
    """What was made in MariaDB and at Scaleway."""
    return {"databases": {}, "buckets": {}, "copied": [], "uploaded": [], "sql": [], "compressed": [],
            "utf8mb4": []}


@pytest.fixture
def server(config, tmp_path, monkeypatch, occ, made, scw):
    config = replace(config, web_user=config.ols_user, web_group=grp.getgrgid(os.getgid()).gr_name,
                     cron_dir=tmp_path / "cron.d", scaleway_settings=tmp_path / "scaleway.json",
                     scaleway_made=tmp_path / "nextcloud", ols_root=config.ols_root)
    php = config.php()
    php.parent.mkdir(parents=True)
    php.write_text("")
    config.lsphp().write_text("")
    settings = tmp_path / "config.json"
    settings.write_text(json.dumps({key: str(value) for key, value in asdict(config).items()}))
    monkeypatch.setenv("DOMAINCTL_CONFIG", str(settings))
    monkeypatch.setattr(system, "require_root", lambda tool: None)
    monkeypatch.setattr(system, "server_ips", lambda: HERE)
    monkeypatch.setattr(session.Session, "resolver", property(lambda self: _Resolver()))
    monkeypatch.setattr(openlitespeed, "restart", lambda root: None)
    people = set()
    monkeypatch.setattr(users, "exists", lambda name: name in people)
    monkeypatch.setattr(users, "create", lambda name, home, shell: (people.add(name), home.mkdir(parents=True)))
    monkeypatch.setattr(users, "delete", lambda name, remove_home: people.discard(name))
    monkeypatch.setattr(nchosting, "own", lambda path, user, group: None)
    monkeypatch.setattr(nchosting, "apply_permissions", lambda config, user: False)
    monkeypatch.setattr(nchosting, "stop_pool", lambda config, user: 0)
    monkeypatch.setattr(nextcloud, "occ", occ)
    monkeypatch.setattr(nextcloud, "occ_whatever_it_says", lambda config, found, *args: "{}")
    monkeypatch.setattr(nextcloud, "releases", lambda config: [(34, 0, 9), (35, 0, 2)])
    monkeypatch.setattr(nextcloud, "put_code_in_place", _unpack)
    # The settings file as JSON instead of PHP: what goes in is what comes out.
    monkeypatch.setattr(nextcloud, "settings_file_text", lambda config, values: json.dumps(values))
    monkeypatch.setattr(nextcloud, "read_settings", lambda config, directory, merged=True: json.loads(
        (directory / "config.php").read_text()) if (directory / "config.php").is_file() else _no_settings(directory))
    monkeypatch.setattr(mariadb, "database_taken", lambda name: f"a database {name}" if name in made["databases"]
                        else None)
    monkeypatch.setattr(mariadb, "create_database", lambda name, password: made["databases"].__setitem__(name,
                                                                                                         password))
    monkeypatch.setattr(mariadb, "drop_database", lambda name: made["databases"].pop(name, None))
    monkeypatch.setattr(mariadb, "set_password", lambda name, password: made["databases"].__setitem__(name,
                                                                                                      password))
    monkeypatch.setattr(mariadb, "copy_database", lambda old, new: made["copied"].append((old, new)))
    monkeypatch.setattr(mariadb, "table_exists", lambda database, table: False)
    monkeypatch.setattr(mariadb, "compressed_tables", lambda database: list(made["compressed"]))
    monkeypatch.setattr(mariadb, "uncompress_table", lambda database, table: made["compressed"].remove(table))
    monkeypatch.setattr(mariadb, "use_utf8mb4", lambda database: made["utf8mb4"].append(database))
    monkeypatch.setattr(s3, "client", lambda config, credentials, host=None: ("client", credentials, host))
    monkeypatch.setattr(s3, "check", lambda connection: None)
    monkeypatch.setattr(s3, "state", lambda connection, bucket: made["buckets"].get(bucket, s3.Bucket.MISSING))
    monkeypatch.setattr(s3, "create", lambda connection, bucket, region: made["buckets"].__setitem__(
        bucket, s3.Bucket.EMPTY))
    monkeypatch.setattr(serving, "wait_until_served", lambda docroot, name, addresses, timeout=0: [])
    monkeypatch.setattr(certbot, "obtain", _certify)
    monkeypatch.setattr(certbot, "read", lambda path: certbot.Certificate(
        tuple(path.read_text().split()), datetime.now(UTC) + timedelta(days=60)))
    monkeypatch.setattr(certbot, "delete", lambda letsencrypt_dir, name: system.remove_tree(
        certbot.live(letsencrypt_dir, name)) or True)
    scaleway.save(config, ADMIN)
    return config


def _no_settings(directory):
    raise CtlError(f"There is no {directory}/config.php.")


def _unpack(config, found, release, progress=None):
    docroot = config.docroot_of(found.user)
    (docroot / "apps" / "files").mkdir(parents=True, exist_ok=True)
    (docroot / "occ").write_text("")
    (docroot / "version.php").write_text(f"$OC_VersionString = '{nextcloud.shown(release)}';")
    nchosting.create(config, found.user)
    return nextcloud.shown(release)


def _certify(letsencrypt_dir, email, cert_name, webroot, names, dry_run=False):
    if not dry_run:
        live = letsencrypt_dir / "live" / cert_name
        live.mkdir(parents=True, exist_ok=True)
        (live / "fullchain.pem").write_text(" ".join(names))
        (live / "privkey.pem").write_text("key")


def run(*args, input=None):
    result = CliRunner().invoke(cli.app, list(args), input=input)
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result


def _settings(config, user):
    return json.loads((config.docroot_of(user) / "config" / "config.php").read_text())


# --- add ---------------------------------------------------------------------------------------------------------

def test_add_sets_up_a_nextcloud_with_its_files_in_a_bucket_of_its_own(server, occ, made, scw):
    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    found = Nextcloud("cloudexample", "cloud.example.nl")
    assert nchosting.all_nextclouds(server) == [found]
    assert made["buckets"] == {"nextcloud-cloud-example-nl": s3.Bucket.EMPTY}
    assert "cloudexample" in made["databases"]
    store = _settings(server, "cloudexample")["objectstore"]["arguments"]
    assert store["bucket"] == "nextcloud-cloud-example-nl" and store["key"] == scw.keys[0]["access_key"]
    assert occ.installed and occ.core["backgroundjobs_mode"] == "cron"
    assert occ.system["trusted_domains"]["0"] == "cloud.example.nl"
    assert occ.system["memcache.locking"] == "\\OC\\Memcache\\Redis"
    assert occ.ran("maintenance:update:htaccess") and occ.ran("db:add-missing-indices")
    lines = openlitespeed.read(server.ols_root)
    assert openlitespeed.maps(lines, "https")["cloudexample"] == ["cloud.example.nl"]
    assert "vhssl" in nchosting.site_file(server, "cloudexample").read_text()
    assert (server.cron_dir / "nextcloud-cloudexample").is_file()
    assert "memory_limit = 512M" in nchosting.php_settings_path(server, "cloudexample").read_text()
    assert "password" in result.output and "https://cloud.example.nl is ready" in result.output


def test_add_again_puts_its_settings_back_and_makes_nothing_twice(server, occ, made):
    run("nextcloud", "add", "cloud.example.nl")
    occ.system["memcache.locking"] = "\\OC\\Memcache\\APCu"
    installs = sum(call[0] == "maintenance:install" for call in occ.calls)

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    assert sum(call[0] == "maintenance:install" for call in occ.calls) == installs
    assert occ.system["memcache.locking"] == "\\OC\\Memcache\\Redis"
    assert "has its certificate already" in result.output
    assert "password" not in result.output


def test_a_bucket_with_files_in_it_is_refused_for_a_new_nextcloud(server, made, occ):
    made["buckets"]["nextcloud-cloud-example-nl"] = s3.Bucket.USED

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 1
    assert "already has files in it" in result.output
    assert not occ.installed and "cloudexample" not in made["databases"]


def test_a_domain_that_points_elsewhere_makes_nothing(server, monkeypatch):
    monkeypatch.setattr(_Resolver, "answers", {"cloud.example.nl": {ip_address("192.0.2.1")}})

    result = run("nextcloud", "add", "cloud.example.nl", "--no-dns")

    assert result.exit_code == 1
    assert not server.home("cloudexample").exists()


def test_a_domain_a_site_serves_is_refused(server, monkeypatch):
    from domainctl.core import sites
    from domainctl.core.sites import Site

    monkeypatch.setattr(sites, "list_sites", lambda config, lines=None: [Site("cloud", "cloud.example.nl")])
    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 1 and "already served by the site cloud" in result.output


def test_without_the_php_it_says_how_to_get_it(server):
    server.lsphp().unlink()
    result = run("nextcloud", "add", "cloud.example.nl")
    assert result.exit_code == 1 and "web_nextcloud: true" in result.output


def test_a_site_can_not_be_added_for_a_nextclouds_domain(server):
    run("nextcloud", "add", "cloud.example.nl")
    result = run("add", "cloud.example.nl", "--user", "other")
    assert result.exit_code == 1 and "is already the Nextcloud cloudexample" in result.output


def test_deleting_a_site_by_a_nextclouds_name_is_refused(server):
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "delete", "cloud.example.nl", "--yes")
    result = run("delete", "cloudexample", "--yes")
    assert result.exit_code == 1 and "is a Nextcloud" in result.output
    assert server.home("cloudexample").exists()


# --- Scaleway ----------------------------------------------------------------------------------------------------

def test_a_new_nextcloud_gets_a_project_and_a_key_that_may_only_use_that_project(server, scw, made):
    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    project = scw.projects[-1]
    application = scw.applications[-1]
    assert project["name"] == application["name"] == "nextcloud-cloud.example.nl"
    assert project["organization_id"] == application["organization_id"] == "org-1"
    [policy] = scw.policies
    assert policy["application_id"] == application["id"]
    assert policy["rules"] == [{"permission_set_names": ["ObjectStorageFullAccess"], "project_ids": [project["id"]]}]
    [key] = scw.keys
    assert key["application_id"] == application["id"] and key["default_project_id"] == project["id"]
    store = _settings(server, "cloudexample")["objectstore"]["arguments"]
    assert (store["key"], store["secret"]) == (key["access_key"], key["secret_key"])
    assert ADMIN.secret_key not in (server.docroot_of("cloudexample") / "config" / "config.php").read_text()
    kept = server.scaleway_made / "cloudexample.json"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert scaleway.made_for(server, "cloudexample").project_id == project["id"]
    assert "Made the project nextcloud-cloud.example.nl" in result.output


def test_a_run_that_stopped_after_the_key_was_made_uses_that_key_again(server, scw, made):
    made["buckets"]["nextcloud-cloud-example-nl"] = s3.Bucket.USED
    assert run("nextcloud", "add", "cloud.example.nl").exit_code == 1

    result = run("nextcloud", "add", "cloud.example.nl", "--bucket", "cloud-example")

    assert result.exit_code == 0, result.output
    assert len(scw.projects) == 2 and len(scw.applications) == 2 and len(scw.keys) == 1
    assert _settings(server, "cloudexample")["objectstore"]["arguments"]["key"] == scw.keys[0]["access_key"]
    assert "has a project of its own at Scaleway" in result.output


def test_a_project_and_application_a_run_before_made_are_used_again(server, scw):
    scw.projects.append({"id": "p-old", "name": "nextcloud-cloud.example.nl"})
    scw.applications.append({"id": "a-old", "name": "nextcloud-cloud.example.nl"})
    scw.policies.append({"id": "pol-old", "application_id": "a-old"})

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    assert len(scw.projects) == 2 and len(scw.applications) == 2 and len(scw.policies) == 1
    assert scw.keys[0]["application_id"] == "a-old" and scw.keys[0]["default_project_id"] == "p-old"


def test_a_key_that_may_not_make_projects_says_what_right_it_needs(server, scw, occ):
    scw.refuse["/account/v3/projects"] = (403, {"message": "insufficient permissions", "type": "permissions_denied"})

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 1
    assert "insufficient permissions" in result.output and "IAMManager" in result.output
    assert not occ.installed


def test_without_the_servers_key_and_a_terminal_it_says_how_to_enter_it(server):
    server.scaleway_settings.unlink()
    result = run("nextcloud", "add", "cloud.example.nl")
    assert result.exit_code == 1 and "domainctl nextcloud credentials" in result.output


def test_credentials_saves_the_key_with_its_organization_for_root_alone(server, scw):
    server.scaleway_settings.unlink()

    result = run("nextcloud", "credentials", "--access-key", ADMIN.access_key, "--secret-stdin",
                 input=ADMIN.secret_key + "\n")

    assert result.exit_code == 0, result.output
    assert scaleway.saved(server) == ADMIN
    assert stat.S_IMODE(server.scaleway_settings.stat().st_mode) == 0o600


def test_credentials_scaleway_refuses_are_not_saved(server, scw):
    server.scaleway_settings.unlink()

    result = run("nextcloud", "credentials", "--access-key", ADMIN.access_key, "--secret-stdin",
                 input="99999999-2222-4333-8444-555555555555\n")

    assert result.exit_code == 1 and "refused the key" in result.output
    assert not server.scaleway_settings.exists()


def test_a_delete_says_which_project_the_bucket_is_in(server):
    run("nextcloud", "add", "cloud.example.nl")
    result = run("nextcloud", "delete", "cloud.example.nl", "--yes")
    assert "nextcloud-cloud-example-nl in the project nextcloud-cloud.example.nl" in " ".join(result.output.split())


# --- delete ------------------------------------------------------------------------------------------------------

def test_delete_takes_it_off_the_server_and_leaves_its_files_and_bucket(server, made):
    run("nextcloud", "add", "cloud.example.nl")

    result = run("nextcloud", "delete", "cloud.example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert nchosting.all_nextclouds(server) == []
    assert not (server.cron_dir / "nextcloud-cloudexample").exists()
    assert "cloudexample" in made["databases"] and server.home("cloudexample").exists()
    assert "nextcloud-cloud-example-nl" in result.output


def test_purge_takes_its_database_and_user_too(server, made):
    run("nextcloud", "add", "cloud.example.nl")
    result = run("nextcloud", "delete", "cloudexample", "--purge", "--yes")
    assert result.exit_code == 0, result.output
    assert "cloudexample" not in made["databases"]


# --- sync --------------------------------------------------------------------------------------------------------

def test_sync_writes_what_domainctl_keeps_for_a_nextcloud_again(server):
    run("nextcloud", "add", "cloud.example.nl")
    nchosting.php_settings_path(server, "cloudexample").write_text("changed by hand")
    (server.cron_dir / "nextcloud-cloudexample").unlink()

    result = run("sync")

    assert result.exit_code == 0, result.output
    assert "memory_limit" in nchosting.php_settings_path(server, "cloudexample").read_text()
    assert (server.cron_dir / "nextcloud-cloudexample").is_file()


def test_a_nextcloud_is_not_listed_as_a_site_waiting_for_its_dns(server):
    run("nextcloud", "add", "cloud.example.nl")
    result = run("list")
    assert "waiting for the DNS" not in result.output


# --- import ------------------------------------------------------------------------------------------------------

def _old_nextcloud(tmp_path, **settings) -> Path:
    directory = tmp_path / "old" / "nextcloud"
    (directory / "config").mkdir(parents=True)
    (directory / "occ").write_text("")
    for root, app in (("apps", "files"), ("apps", "deck")):
        (directory / root / app / "appinfo").mkdir(parents=True)
        (directory / root / app / "appinfo" / "info.xml").write_text("<version>1.0</version>")
    data = tmp_path / "old" / "data"
    (data / "alice" / "files").mkdir(parents=True)
    (data / ".ncdata").write_text("# Nextcloud data directory\n")
    (data / "alice" / "files" / "a.txt").write_text("hello")
    values = {"installed": True, "dbtype": "mysql", "version": "35.0.2.2", "dbname": "oldcloud",
              "dbhost": "localhost", "instanceid": "ocabc", "passwordsalt": "salt", "secret": "secret",
              "datadirectory": "/var/www/nextcloud/data", "trusted_domains": ["nc.example.nl"], **settings}
    (directory / "config" / "config.php").write_text(json.dumps(values))
    return directory


def test_import_brings_a_nextcloud_on_this_server_in_and_copies_its_files_into_a_bucket(
        server, tmp_path, occ, made, monkeypatch):
    old = _old_nextcloud(tmp_path)
    data = tmp_path / "old" / "data"
    monkeypatch.setattr(ncimport, "encrypted", lambda found, source: False)
    monkeypatch.setattr(ncimport, "storages", lambda found, source: [
        (1, "home::alice"), (2, "local::/var/www/nextcloud/data/")])
    monkeypatch.setattr(ncimport, "files_of", lambda found, source, move: [(10, 5, "files/a.txt")]
                        if move.number == 1 else [])
    monkeypatch.setattr(s3, "objects", lambda connection, bucket, prefix: {})
    monkeypatch.setattr(s3, "upload", lambda connection, bucket, key, path, size: made["uploaded"].append(
        (bucket, key, path.read_text())))
    monkeypatch.setattr(ncimport, "point_at_bucket", lambda found, source, work, resized: made["sql"].append(
        [move.new_id for move in work]))

    result = run("nextcloud", "import", "cloud.example.nl", "--from", str(old), "--data", str(data), "--yes")

    assert result.exit_code == 0, result.output
    assert json.loads((old / "config" / "config.php").read_text())["maintenance"] is True
    assert made["copied"] == [("oldcloud", "cloudexample")]
    settings = _settings(server, "cloudexample")
    assert settings["instanceid"] == "ocabc" and settings["dbname"] == "cloudexample"
    assert settings["dbpassword"] == made["databases"]["cloudexample"]
    assert settings["objectstore"]["arguments"]["bucket"] == "nextcloud-cloud-example-nl"
    assert made["uploaded"] == [("nextcloud-cloud-example-nl", "urn:oid:10", "hello")]
    assert made["sql"] == [["object::user:alice", "object::store:amazon::nextcloud-cloud-example-nl"]]
    assert (server.docroot_of("cloudexample") / "custom_apps" / "deck").is_dir()
    assert not (server.docroot_of("cloudexample") / "custom_apps" / "files").exists()
    assert (server.data_of("cloudexample") / ".ncdata").is_file()
    assert occ.maintenance is False and occ.core["backgroundjobs_mode"] == "cron"
    assert nchosting.all_nextclouds(server) == [Nextcloud("cloudexample", "cloud.example.nl")]
    assert "stays in maintenance mode" in result.output


def test_import_of_a_nextcloud_in_a_bucket_keeps_its_bucket_and_copies_no_files(server, tmp_path, made, monkeypatch):
    theirs = {"class": "\\OC\\Files\\ObjectStore\\S3", "arguments": {
        "bucket": "example-nextcloud", "hostname": "s3.nl-ams.scw.cloud", "region": "nl-ams", "key": "K",
        "secret": "S", "use_path_style": True}}
    old = _old_nextcloud(tmp_path, objectstore=theirs, maintenance=True)
    made["buckets"]["example-nextcloud"] = s3.Bucket.USED
    dump = tmp_path / "dump.sql"
    dump.write_text("")
    monkeypatch.setattr(ncimport, "read_dump", lambda database, path: made["copied"].append((str(path), database)))
    monkeypatch.setattr(s3, "upload", lambda *args: pytest.fail("nothing is uploaded"))

    result = run("nextcloud", "import", "cloud.example.nl", "--from", str(old), "--dump", str(dump), "--yes")

    assert result.exit_code == 0, result.output
    assert made["copied"] == [(str(dump), "cloudexample")]
    assert _settings(server, "cloudexample")["objectstore"] == theirs
    assert "nextcloud-cloud-example-nl" not in made["buckets"]


def test_import_takes_the_domain_over_from_the_nextcloud_set_up_by_hand(server, tmp_path, made, monkeypatch):
    theirs = {"class": "\\OC\\Files\\ObjectStore\\S3", "arguments": {"bucket": "b", "region": "nl-ams"}}
    old = _old_nextcloud(tmp_path, objectstore=theirs, maintenance=True)
    made["buckets"]["b"] = s3.Bucket.USED
    lines = openlitespeed.read(server.ols_root)
    for listener in ("http", "https"):
        lines = openlitespeed.with_map(lines, listener, "handmade", "nc.example.nl", "www.nc.example.nl")
    openlitespeed.write(server.ols_root, lines)

    result = run("nextcloud", "import", "nc.example.nl", "--from", str(old), "--user", "ncexample", "--yes")

    assert result.exit_code == 0, result.output
    lines = openlitespeed.read(server.ols_root)
    assert openlitespeed.maps(lines, "http")["handmade"] == ["www.nc.example.nl"]
    assert openlitespeed.maps(lines, "https")["ncexample"] == ["nc.example.nl"]


def test_a_copy_that_was_not_in_maintenance_mode_is_only_imported_when_that_is_confirmed(server, tmp_path):
    old = _old_nextcloud(tmp_path)
    dump = tmp_path / "dump.sql"
    dump.write_text("")
    result = run("nextcloud", "import", "cloud.example.nl", "--from", str(old), "--dump", str(dump),
                 "--data", str(tmp_path / "old" / "data"), input="n\n")
    assert result.exit_code == 1
    assert not server.home("cloudexample").exists()


def test_a_nextcloud_on_sqlite_is_refused(server, tmp_path):
    old = _old_nextcloud(tmp_path, dbtype="sqlite3")
    result = run("nextcloud", "import", "cloud.example.nl", "--from", str(old), "--yes")
    assert result.exit_code == 1 and "sqlite3" in result.output


def test_a_data_directory_that_is_not_one_is_refused(server, tmp_path):
    old = _old_nextcloud(tmp_path)
    result = run("nextcloud", "import", "cloud.example.nl", "--from", str(old), "--data", str(tmp_path), "--yes")
    assert result.exit_code == 1 and "isn't a Nextcloud data directory" in result.output


def test_a_run_that_stopped_halfway_is_picked_up_again(server, occ, monkeypatch):
    def broken(config, found, release, progress=None):
        raise CtlError("Can't download it.")

    monkeypatch.setattr(nextcloud, "put_code_in_place", broken)
    assert run("nextcloud", "add", "cloud.example.nl").exit_code == 1
    assert server.home("cloudexample").exists()
    monkeypatch.setattr(nextcloud, "put_code_in_place", _unpack)

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    assert occ.installed


def test_a_linux_user_with_a_nextcloud_set_up_by_hand_is_not_taken_over(server, monkeypatch):
    home = server.home("cloudexample")
    (home / "public_html" / "www" / "custom_apps").mkdir(parents=True)
    (home / "data").mkdir()
    monkeypatch.setattr(users, "exists", lambda name: name == "cloudexample")

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 1 and "isn't a Nextcloud domainctl made" in result.output


# --- What it brought from its old server -------------------------------------------------------------------------

def _imported(server, tmp_path, made, monkeypatch, **settings):
    """A Nextcloud with its files in a bucket, imported from a dump, with these in its old settings."""
    theirs = {"class": "\\OC\\Files\\ObjectStore\\S3", "arguments": {"bucket": "b", "region": "nl-ams"}}
    old = _old_nextcloud(tmp_path, objectstore=theirs, maintenance=True, **settings)
    made["buckets"]["b"] = s3.Bucket.USED
    dump = tmp_path / "dump.sql"
    dump.write_text("")
    monkeypatch.setattr(ncimport, "read_dump", lambda database, path: None)
    return run("nextcloud", "import", "cloud.example.nl", "--from", str(old), "--dump", str(dump), "--yes")


def test_an_import_puts_right_what_it_brought_from_its_old_server(server, tmp_path, occ, made, monkeypatch):
    made["compressed"] = ["oc_filecache", "oc_activity"]
    occ.bigint = "Following columns will be updated: oc_filecache.fileid"

    result = _imported(server, tmp_path, made, monkeypatch, trusted_proxies=["10.0.0.1"], debug=True)

    assert result.exit_code == 0, result.output
    settings = json.loads(occ(server, Nextcloud("cloudexample", "cloud.example.nl"), "config:list"))["system"]
    assert "trusted_proxies" not in settings and "debug" not in settings
    assert settings["mysql.utf8mb4"] is True and made["utf8mb4"] == ["cloudexample"]
    assert made["compressed"] == []
    commands = [call[0] for call in occ.calls]
    repair = commands.index("maintenance:repair")
    assert ("maintenance:mode", "--on") in occ.calls[:repair] and occ.ran("db:convert-filecache-bigint")
    assert ("maintenance:mode", "--off") in occ.calls[repair:] and occ.maintenance is False
    output = " ".join(result.output.split())
    assert "trusted_proxies, debug" in output and "2 tables" in output and "big numbers" in output


def test_an_import_that_needs_nothing_put_right_says_only_the_repair(server, tmp_path, occ, made, monkeypatch):
    result = _imported(server, tmp_path, made, monkeypatch, **{"mysql.utf8mb4": True})

    assert result.exit_code == 0, result.output
    assert made["utf8mb4"] == [] and "big numbers" not in result.output and "old server out of" not in result.output
    assert occ.ran("maintenance:repair")


def test_optimize_puts_an_existing_one_right_in_maintenance_mode(server, occ, made):
    run("nextcloud", "add", "cloud.example.nl")
    occ.system["debug"] = True
    made["compressed"] = ["oc_jobs"]
    occ.calls.clear()

    result = run("nextcloud", "optimize", "cloud.example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert occ.calls.index(("maintenance:mode", "--on")) < occ.calls.index(("config:system:delete", "debug"))
    assert occ.maintenance is False
    assert "debug" not in occ.system and made["compressed"] == []
    assert occ.ran("maintenance:repair") and "find nothing wrong" in result.output


def test_optimize_twice_changes_the_database_once(server, occ, made):
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "optimize", "cloud.example.nl", "--yes")

    result = run("nextcloud", "optimize", "cloud.example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert made["utf8mb4"] == ["cloudexample"]
    output = " ".join(result.output.split())
    assert "Its database is as Nextcloud wants it" in output and "Nothing of its old server is left" in output
    assert "Its apps all run on Nextcloud 35" in output
    assert "cron runs its background jobs every 5 minutes (" in output and "nextcloud-cloudexample" in output


def test_optimize_removes_the_apps_that_cant_run_on_its_release(server, occ):
    run("nextcloud", "add", "cloud.example.nl")
    apps = server.docroot_of("cloudexample") / "custom_apps"
    for name, limits in (("ransomware_protection", 'min-version="23" max-version="25"'),
                         ("calendar", 'min-version="34" max-version="35"'),
                         ("files_rightclick", 'min-version="14" max-version="17"')):
        (apps / name / "appinfo").mkdir(parents=True)
        (apps / name / "appinfo" / "info.xml").write_text(f"<info><dependencies><nextcloud {limits} />"
                                                          f"</dependencies></info>")
        occ.apps[name] = "enabled" if name == "calendar" else "disabled"

    result = run("nextcloud", "optimize", "cloud.example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert ("app:remove", "--keep-data", "files_rightclick") in occ.calls
    assert ("app:remove", "--keep-data", "ransomware_protection") in occ.calls
    assert "calendar" in occ.apps
    assert "ransomware_protection (Nextcloud 23 to 25)" in " ".join(result.output.split())


def test_optimize_shows_the_errors_its_log_has_this_week(server, occ, monkeypatch):
    run("nextcloud", "add", "cloud.example.nl")
    now = datetime.now(UTC)
    log = server.data_of("cloudexample") / "nextcloud.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    knock = {"Exception": "OCA\\DAV\\Exception\\ServerMaintenanceMode", "Message": "Systeem in onderhoudsmodus."}
    entries = [{"level": 3, "time": (now - timedelta(hours=2)).isoformat(), "url": "/remote.php/dav/files/alice/",
                "method": "PROPFIND", "exception": knock},
               {"level": 3, "time": (now - timedelta(hours=1)).isoformat(), "url": "/remote.php/dav/files/other/",
                "method": "PROPFIND", "exception": knock},
               {"level": 3, "time": (now - timedelta(hours=3)).isoformat(), "app": "core", "url": "--",
                "exception": {"Exception": "Exception", "Message": "App cannot be installed"}},
               {"level": 3, "time": (now - timedelta(days=30)).isoformat(), "message": "Long ago"},
               {"level": 1, "time": now.isoformat(), "message": "Only information"}]
    log.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    monkeypatch.setattr(nextcloud, "occ_whatever_it_says", lambda config, found, *args: json.dumps(
        {"system": {"LogErrors": {"severity": "warning", "name": "Errors in the log", "description": "2 errors"}}}))

    result = run("nextcloud", "optimize", "cloud.example.nl", "--yes")

    output = " ".join(result.output.split())
    assert "Errors in the log: 2 errors" in output
    assert "2× " in output and "asked for files while it was in maintenance mode. That is harmless." in output
    assert "1× " in output and "App cannot be installed" in output and "onderhoudsmodus" not in output
    assert "Long ago" not in output and "Only information" not in output


def test_its_workers_never_hold_every_php_process_and_it_restarts_with_a_changed_virtual_host(server, monkeypatch):
    httpd_config = server.ols_root / "conf" / "httpd_config.conf"
    httpd_config.write_text("httpdWorkers              8\n" + httpd_config.read_text())
    run("nextcloud", "add", "cloud.example.nl")
    text = nchosting.site_file(server, "cloudexample").read_text()
    # 8 workers with 6 connections each hold 48 of the 50 processes at most, and an idle one is closed.
    assert "maxConns                6\n" in text and "PHP_LSAPI_CHILDREN=50" in text
    assert "pcKeepAliveTimeout      10\n" in text
    stopped = []
    monkeypatch.setattr(nchosting, "stop_pool", lambda config, user: stopped.append(user) or 1)
    nchosting.site_file(server, "cloudexample").write_text(text.replace("PHP_LSAPI_CHILDREN=50", "PHP_LSAPI_CHILDREN=10"))

    result = run("sync")

    assert result.exit_code == 0, result.output
    assert "PHP_LSAPI_CHILDREN=50" in nchosting.site_file(server, "cloudexample").read_text()
    assert stopped == ["cloudexample"]
