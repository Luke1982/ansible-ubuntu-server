"""The parts of domainctl nextcloud that decide things: which release comes next, which settings are wrong, what the
virtual host and PHP get, how an import's files and settings are worked out, and what goes to Scaleway."""

import grp
import hashlib
import io
import json
import os
import shutil
import stat
from dataclasses import asdict, replace

import pytest

from domainctl import config as configuration
from domainctl.core import nchosting, ncimport, nextcloud, s3, scaleway
from domainctl.core.nchosting import Nextcloud
from serverctl import mariadb, openlitespeed
from serverctl.errors import CtlError

CLOUD = Nextcloud("cloudexample", "cloud.example.nl")


@pytest.fixture
def config(config):
    return replace(config, web_user=config.ols_user, web_group=grp.getgrgid(os.getgid()).gr_name,
                   cron_dir=config.home_root.parent / "cron.d")


# --- Settings from Ansible ---------------------------------------------------------------------------------------

def test_numbers_written_as_text_by_ansible_are_read_as_numbers(config, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({key: str(value) for key, value in asdict(config).items()}))
    loaded = configuration.load(path)
    assert loaded.nextcloud_php_children == 50
    assert loaded.nextcloud_redis_database == 1


def test_a_number_that_is_not_one_is_refused(config, tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"hostname": "web02.example.nl", "nextcloud_php_children": "ten"}))
    with pytest.raises(CtlError, match="nextcloud_php_children"):
        configuration.load(path)


# --- Releases ----------------------------------------------------------------------------------------------------

def test_a_release_is_named_after_the_first_three_numbers_of_its_version():
    assert nextcloud.parse_version("35.0.2.2") == (35, 0, 2)
    assert nextcloud.parse_version("") is None


def test_an_update_goes_to_the_newest_release_of_its_own_major_version_first():
    found = [(34, 0, 1), (35, 0, 1), (35, 0, 3), (36, 0, 0), (36, 0, 2)]
    assert nextcloud.next_step((35, 0, 1), found) == (35, 0, 3)


def test_from_the_newest_of_its_major_version_it_goes_to_the_next_one_and_never_further():
    found = [(35, 0, 3), (36, 0, 0), (36, 0, 2), (37, 0, 0)]
    assert nextcloud.next_step((35, 0, 3), found) == (36, 0, 2)


def test_the_newest_release_has_no_next_step():
    assert nextcloud.next_step((36, 0, 2), [(35, 0, 3), (36, 0, 2)]) is None


def test_the_releases_are_read_from_the_download_servers_listing(config, monkeypatch):
    page = ('<a href="nextcloud-35.0.2.tar.bz2">x</a> <a href="nextcloud-35.0.2.tar.bz2.sha256">x</a> '
            '<a href="nextcloud-36.0.0rc1.tar.bz2">x</a> <a href="nextcloud-34.0.9.tar.bz2">x</a> '
            '<a href="latest.tar.bz2">x</a>')
    monkeypatch.setattr(nextcloud, "_fetch_text", lambda url, limit=None: page)
    assert nextcloud.releases(config) == [(34, 0, 9), (35, 0, 2)]
    assert nextcloud.archive_url(config, (35, 0, 2)).endswith("/nextcloud-35.0.2.tar.bz2")


# --- Nextcloud's own settings ------------------------------------------------------------------------------------

def test_the_settings_that_are_already_right_are_not_set_again(config):
    wanted = nextcloud.settings(config, CLOUD)
    current = {setting.keys[0]: setting.typed for setting in wanted if len(setting.keys) == 1}
    current["trusted_domains"] = ["cloud.example.nl", "old.example.nl"]
    current["redis"] = {"host": "localhost", "port": 6379, "dbindex": 1}
    docroot = str(config.docroot_of(CLOUD.user))
    current["apps_paths"] = [{"path": f"{docroot}/apps", "url": "/apps", "writable": False},
                             {"path": f"{docroot}/custom_apps", "url": "/custom_apps", "writable": True}]
    current["serverid"] = 7  # set once, and whatever it is now is left alone
    assert nextcloud.settings_to_change(wanted, current) == []


def test_a_wrong_or_missing_setting_is_set(config):
    wanted = nextcloud.settings(config, CLOUD)
    to_change = {".".join(setting.keys) for setting in nextcloud.settings_to_change(wanted, {})}
    assert {"trusted_domains.0", "memcache.locking", "apps_paths.1.writable", "serverid",
            "upgrade.disable-web"} <= to_change


def test_a_new_nextcloud_has_its_bucket_and_its_apps_in_its_settings_before_it_is_set_up(config):
    store = s3.objectstore(config, s3.Credentials("SCWAAAAAAAAAAAAAAAAA", "secret", "nl-ams"), "the-bucket")
    first = nextcloud.first_settings(config, CLOUD, store)
    assert first["objectstore"]["arguments"]["bucket"] == "the-bucket"
    assert first["objectstore"]["arguments"]["hostname"] == "s3.nl-ams.scw.cloud"
    assert [entry["writable"] for entry in first["apps_paths"]] == [False, True]


def test_the_setup_checks_report_warnings_and_errors_only(config, monkeypatch):
    found = {"system": {"A": {"name": "Cron", "severity": "error", "description": "Last job ran {link} ago.",
                              "descriptionParameters": {"link": {"name": "docs"}}},
                        "E": {"name": "Push", "severity": "warning", "description": "{notify_push} is missing.",
                              "descriptionParameters": {"notify_push": {"type": "app", "name": "Client Push"}}},
                        "B": {"name": "Fine", "severity": "success", "description": ""}},
             "php": {"C": {"name": "Memory", "severity": "warning", "description": "Too little."},
                     "D": {"name": "Info", "severity": "info", "description": "Something."}}}
    monkeypatch.setattr(nextcloud, "occ_whatever_it_says", lambda *args: "Warning: x\n" + json.dumps(found))
    assert nextcloud.setup_checks(config, CLOUD) == [("error", "Cron", "Last job ran ago."),
                                                    ("warning", "Push", "Client Push is missing."),
                                                    ("warning", "Memory", "Too little.")]


def test_the_cron_file_runs_cron_php_on_its_own_php_as_the_web_user(config):
    text = nextcloud.cron(config, CLOUD)
    assert f"PHP_INI_SCAN_DIR={nchosting.scan_dir(config, CLOUD.user)}" in text
    assert f"*/5 * * * * {config.web_user} {config.php()} -f {config.docroot_of(CLOUD.user)}/cron.php" in text


# --- Its virtual host --------------------------------------------------------------------------------------------

def test_a_saved_nextcloud_is_found_again_by_its_name_and_its_domain(config):
    assert nchosting.save(config, CLOUD, with_certificate=False)
    assert nchosting.all_nextclouds(config) == [CLOUD]
    assert nchosting.find(config, "cloud.example.nl") == CLOUD
    assert nchosting.find(config, "cloudexample") == CLOUD
    lines = openlitespeed.read(config.ols_root)
    http, https = openlitespeed.listeners(lines)
    assert openlitespeed.maps(lines, http[0])["cloudexample"] == ["cloud.example.nl"]
    assert "cloudexample" not in openlitespeed.maps(lines, https[0])
    assert not nchosting.save(config, CLOUD, with_certificate=False)


def test_with_its_certificate_it_is_served_over_https_with_it(config):
    nchosting.save(config, CLOUD, with_certificate=True)
    lines = openlitespeed.read(config.ols_root)
    _, https = openlitespeed.listeners(lines)
    assert openlitespeed.maps(lines, https[0])["cloudexample"] == ["cloud.example.nl"]
    text = nchosting.site_file(config, CLOUD.user).read_text()
    assert f"{config.letsencrypt_dir}/live/cloudexample/fullchain.pem" in text
    assert "extprocessor cloudexample-php" in text
    assert f"path                    {config.lsphp()}" in text
    assert "autoLoadHtaccess        1" in text


def test_a_domain_another_virtual_host_serves_is_not_taken(config):
    lines = openlitespeed.read(config.ols_root)
    http, _ = openlitespeed.listeners(lines)
    openlitespeed.write(config.ols_root, openlitespeed.with_map(lines, http[0], "handmade", "cloud.example.nl",
                                                                "www.cloud.example.nl"))
    with pytest.raises(CtlError, match="already served by handmade"):
        nchosting.save(config, CLOUD, with_certificate=False)


def test_an_import_takes_the_domain_off_the_nextcloud_it_replaces_and_leaves_it_the_rest(config):
    lines = openlitespeed.read(config.ols_root)
    http, _ = openlitespeed.listeners(lines)
    openlitespeed.write(config.ols_root, openlitespeed.with_map(lines, http[0], "handmade", "cloud.example.nl",
                                                                "www.cloud.example.nl"))
    nchosting.save(config, CLOUD, with_certificate=False, take_from="handmade")
    lines = openlitespeed.read(config.ols_root)
    assert openlitespeed.maps(lines, http[0])["handmade"] == ["www.cloud.example.nl"]
    assert openlitespeed.maps(lines, http[0])["cloudexample"] == ["cloud.example.nl"]


def test_removing_it_takes_the_virtual_host_and_its_settings_file_away(config):
    nchosting.save(config, CLOUD, with_certificate=True)
    assert nchosting.remove(config, CLOUD)
    assert nchosting.all_nextclouds(config) == []
    assert not nchosting.site_file(config, CLOUD.user).exists()


def test_its_php_gets_what_nextcloud_recommends(config):
    text = nchosting.php_settings(config, CLOUD.user, CLOUD.domain)
    for line in ("memory_limit = 512M", "output_buffering = 0", "opcache.save_comments = 1",
                 "opcache.interned_strings_buffer = 64", "apc.enable_cli = 1", "upload_max_filesize = 16G",
                 f"upload_tmp_dir = {config.tmp_of(CLOUD.user)}"):
        assert line in text


def test_its_directories_are_root_s_where_it_only_reads(config, monkeypatch):
    owned = {}
    monkeypatch.setattr(nchosting, "own", lambda path, user, group: owned.__setitem__(path, user))
    config.home(CLOUD.user).mkdir()
    nchosting.create(config, CLOUD.user)
    docroot = config.docroot_of(CLOUD.user)
    assert owned[docroot] == "root"
    assert owned[docroot / "config"] == config.web_user
    assert owned[docroot / "custom_apps"] == config.web_user
    assert owned[config.data_of(CLOUD.user)] == config.web_user
    assert stat.S_IMODE(config.tmp_of(CLOUD.user).stat().st_mode) == 0o700


# --- An import ---------------------------------------------------------------------------------------------------

def _source(tmp_path, **settings) -> ncimport.Source:
    directory = tmp_path / "old"
    directory.mkdir(exist_ok=True)
    values = {"installed": True, "dbtype": "mysql", "version": "35.0.2.2", "dbname": "nextcloud",
              "instanceid": "ocabc123", "passwordsalt": "salt", "secret": "secret",
              "datadirectory": "/var/www/nextcloud/data", "dbhost": "localhost", "trusted_domains": ["old.nl"],
              "redis": {"host": "/run/redis.sock"}, "mail_smtphost": "mail.example.nl", **settings}
    return ncimport.Source(directory, values)


def test_the_new_settings_keep_the_old_ones_identity_and_get_this_servers_places(config, tmp_path):
    old = _source(tmp_path)
    store = {"class": "\\OC\\Files\\ObjectStore\\S3", "arguments": {"bucket": "new"}}
    values = ncimport.settings_for(config, CLOUD, old, "dbpass", store)
    assert values["instanceid"] == "ocabc123" and values["passwordsalt"] == "salt" and values["secret"] == "secret"
    assert values["mail_smtphost"] == "mail.example.nl"
    assert values["dbname"] == values["dbuser"] == "cloudexample" and values["dbpassword"] == "dbpass"
    assert values["datadirectory"] == str(config.data_of(CLOUD.user))
    assert values["trusted_domains"] == ["cloud.example.nl"]
    assert values["maintenance"] is True
    assert values["objectstore"] == store
    assert "redis" not in values


def test_a_nextcloud_in_a_bucket_keeps_its_own_bucket(config, tmp_path):
    theirs = {"class": "OC\\Files\\ObjectStore\\S3", "arguments": {"bucket": "theirs", "key": "k"}}
    old = _source(tmp_path, objectstore=theirs)
    assert ncimport.settings_for(config, CLOUD, old, "dbpass", None)["objectstore"] == theirs


def test_what_cannot_be_imported_is_said(tmp_path):
    assert ncimport.refusals(_source(tmp_path)) == []
    found = ncimport.refusals(_source(tmp_path, dbtype="sqlite3", installed=False))
    assert any("sqlite3" in reason for reason in found) and any("never set up" in reason for reason in found)


def test_the_homes_and_the_root_of_the_data_directory_move_and_other_storages_stay(tmp_path):
    rows = [(1, "home::alice"), (2, "local::/var/www/nextcloud/data/"), (3, "local::/mnt/archive/"),
            (4, "object::user:bob")]
    found, others = ncimport.moves(rows, "/var/www/nextcloud/data", tmp_path, "the-bucket", "ocabc123")
    assert [(move.number, move.new_id, move.base) for move in found] == [
        (1, "object::user:alice", tmp_path / "alice"),
        (2, "object::store:amazon::the-bucket", tmp_path)]
    assert found[1].left_out == "appdata_ocabc123/preview"
    assert others == ["local::/mnt/archive/"]


def test_a_storage_id_too_long_for_its_column_is_its_md5():
    long_root = "/srv/" + "x" * 80
    rows = [(9, hashlib.md5(f"local::{long_root}/".encode()).hexdigest())]
    found, _ = ncimport.moves(rows, long_root, ncimport.Path("/data"), "b", "")
    assert [move.number for move in found] == [9]


def test_the_files_of_a_storage_are_read_without_its_folders_and_old_previews(monkeypatch):
    move = ncimport.Move(2, "local::/d/", "object::store:amazon::b", ncimport.Path("/d"), "appdata_x/preview")
    answers = iter(["7\n", "\n".join(f"{number}\t{size}\t{path.encode().hex()}" for number, size, path in [
        (10, 5, "appdata_x/preview/1/2/3.png"), (11, 6, "appdata_x/theming/logo"), (12, 0, "files/ä b.txt")])])
    asked = []
    monkeypatch.setattr(mariadb, "sql", lambda text: asked.append(text) or next(answers))
    rows = ncimport.files_of(CLOUD, ncimport.Source(ncimport.Path("/old"), {}), move)
    assert rows == [(11, 6, "appdata_x/theming/logo"), (12, 0, "files/ä b.txt")]
    assert "mimetype <> 7" in asked[1]


def test_the_copy_puts_each_file_in_the_bucket_under_its_number_and_skips_what_is_there(tmp_path, monkeypatch):
    (tmp_path / "alice" / "files").mkdir(parents=True)
    (tmp_path / "alice" / "files" / "a.txt").write_text("hello")
    (tmp_path / "alice" / "files" / "b.txt").write_text("there")
    move = ncimport.Move(1, "home::alice", "object::user:alice", tmp_path / "alice")
    rows = [(10, 5, "files/a.txt"), (11, 3, "files/b.txt"), (12, 1, "files/gone.txt")]
    uploaded = []
    monkeypatch.setattr(s3, "objects", lambda connection, bucket, prefix: {"urn:oid:10": 5})
    monkeypatch.setattr(s3, "upload", lambda connection, bucket, key, path, size: uploaded.append((key, size)))
    moved = ncimport.copy_files(object(), "b", [(move, rows)])
    assert uploaded == [("urn:oid:11", 5)]
    assert (moved.copied, moved.already) == (1, 1)
    assert moved.missing == [str(tmp_path / "alice" / "files" / "gone.txt")]
    assert moved.resized == [(11, 5)]


def test_a_file_that_fails_to_upload_is_reported_and_the_rest_go_on(tmp_path, monkeypatch):
    (tmp_path / "f").write_text("x")
    move = ncimport.Move(1, "home::a", "object::user:a", tmp_path)
    monkeypatch.setattr(s3, "objects", lambda *args: {})

    def refuse(connection, bucket, key, path, size):
        raise CtlError("Scaleway said no")

    monkeypatch.setattr(s3, "upload", refuse)
    moved = ncimport.copy_files(object(), "b", [(move, [(1, 1, "f")])])
    assert moved.copied == 0 and "Scaleway said no" in moved.failed[0]


def test_the_database_is_told_where_the_files_are_in_one_transaction(monkeypatch):
    statements = []
    monkeypatch.setattr(mariadb, "sql", statements.append)
    monkeypatch.setattr(mariadb, "table_exists", lambda database, table: table == "oc_previews")
    work = [ncimport.Move(1, "home::alice", "object::user:alice", ncimport.Path("/d/alice")),
            ncimport.Move(2, "local::/d/", "object::store:amazon::b", ncimport.Path("/d"), "appdata_x/preview")]
    ncimport.point_at_bucket(CLOUD, ncimport.Source(ncimport.Path("/old"), {}), work, [(11, 5)])
    text = statements[0]
    assert text.startswith("START TRANSACTION;") and text.rstrip().endswith("COMMIT;")
    assert "SET id = 'object::user:alice' WHERE numeric_id = 1;" in text
    assert "SET id = 'object::store:amazon::b' WHERE numeric_id = 2;" in text
    assert "LIKE 'appdata\\\\_x/preview/%'" in text
    assert "ObjectHomeMountProvider" in text
    assert "SET size = 5 WHERE fileid = 11;" in text
    assert "DELETE FROM `cloudexample`.`oc_previews`;" in text
    assert "oc_preview_versions" not in text


def test_the_apps_it_installed_itself_are_copied_and_its_releases_own_are_not(config, tmp_path):
    old = _source(tmp_path)
    for root, app, version in ((old.directory / "apps", "files", "3.0"), (old.directory / "apps", "calendar", "5.1"),
                               (old.directory / "custom_apps", "calendar", "5.3"),
                               (old.directory / "custom_apps", "deck", "1.0")):
        (root / app / "appinfo").mkdir(parents=True)
        (root / app / "appinfo" / "info.xml").write_text(f"<info><version>{version}</version></info>")
    old = replace(old, settings={**old.settings, "apps_paths": [
        {"path": "/var/www/nextcloud/apps", "writable": False},
        {"path": "/var/www/nextcloud/custom_apps", "writable": True}]})
    (config.docroot_of(CLOUD.user) / "apps" / "files").mkdir(parents=True)
    (config.docroot_of(CLOUD.user) / "custom_apps").mkdir()
    assert ncimport.copy_apps(config, CLOUD, old) == ["calendar", "deck"]
    copied = config.docroot_of(CLOUD.user) / "custom_apps" / "calendar" / "appinfo" / "info.xml"
    assert "5.3" in copied.read_text()


# --- Scaleway ----------------------------------------------------------------------------------------------------

def test_a_bucket_is_named_after_the_domain_unless_told_otherwise():
    assert s3.default_bucket("cloud.example.nl") == "nextcloud-cloud-example-nl"
    assert len(s3.default_bucket("a" * 60 + ".example.nl")) <= 63
    with pytest.raises(CtlError):
        s3.bucket_name("Not_A_Bucket")


def test_the_servers_key_is_saved_for_root_alone_and_read_back(config, tmp_path):
    config = replace(config, scaleway_settings=tmp_path / "domainctl" / "scaleway.json")
    admin = scaleway.Admin("SCWAAAAAAAAAAAAAAAAA", "11111111-2222-4333-8444-555555555555", "org-1")
    assert scaleway.saved(config) is None
    scaleway.save(config, admin)
    assert stat.S_IMODE(config.scaleway_settings.stat().st_mode) == 0o600
    assert scaleway.saved(config) == admin


def test_a_damaged_key_file_says_how_to_enter_it_again(config, tmp_path):
    config = replace(config, scaleway_settings=tmp_path / "scaleway.json")
    config.scaleway_settings.write_text('{"access_key": "SCWAAAAAAAAAAAAAAAAA"}')
    with pytest.raises(CtlError) as damaged:
        scaleway.saved(config)
    assert "domainctl nextcloud credentials" in damaged.value.hint


def test_a_secret_key_has_to_look_like_scaleways():
    assert scaleway.secret_key(" 11111111-2222-4333-8444-55555555555A\n") == "11111111-2222-4333-8444-55555555555a"
    with pytest.raises(CtlError):
        scaleway.secret_key("")


def test_a_project_name_fits_scaleways_64_characters():
    assert scaleway.name_for("cloud.example.nl") == "nextcloud-cloud.example.nl"
    assert len(scaleway.name_for("a" * 60 + ".example.nl")) == 64


def test_an_access_key_has_to_look_like_scaleways():
    assert s3.access_key(" SCWAAAAAAAAAAAAAAAAA ") == "SCWAAAAAAAAAAAAAAAAA"
    with pytest.raises(CtlError):
        s3.access_key("AKIAIOSFODNN7EXAMPLE")


def test_the_key_bucket_and_address_are_read_back_from_a_nextclouds_settings(config):
    store = s3.objectstore(config, s3.Credentials("SCWAAAAAAAAAAAAAAAAA", "secret", "fr-par"), "b")
    assert s3.from_objectstore(store) == (s3.Credentials("SCWAAAAAAAAAAAAAAAAA", "secret", "fr-par"), "b",
                                          "s3.fr-par.scw.cloud")
    assert s3.from_objectstore({"class": "OC\\Files\\ObjectStore\\Swift"}) is None


# --- Talking to Scaleway, against botocore's own stand-in for S3 -------------------------------------------------

@pytest.fixture
def stubbed(config):
    pytest.importorskip("boto3")
    from botocore.stub import Stubber

    connection = s3.client(config, s3.Credentials("SCWAAAAAAAAAAAAAAAAA", "secret", "nl-ams"))
    with Stubber(connection) as stub:
        yield connection, stub
        stub.assert_no_pending_responses()


def test_the_client_talks_to_the_regions_endpoint_by_path(stubbed):
    connection, _ = stubbed
    assert connection.meta.endpoint_url == "https://s3.nl-ams.scw.cloud"
    assert connection.meta.config.s3["addressing_style"] == "path"


def test_a_bucket_nobody_has_is_missing(stubbed):
    connection, stub = stubbed
    stub.add_client_error("head_bucket", "404", http_status_code=404)
    assert s3.state(connection, "b") is s3.Bucket.MISSING


def test_a_bucket_this_key_may_not_use_is_somebody_elses(stubbed):
    connection, stub = stubbed
    stub.add_client_error("head_bucket", "403", http_status_code=403)
    assert s3.state(connection, "b") is s3.Bucket.NOT_OURS


def test_a_bucket_is_empty_or_used(stubbed):
    connection, stub = stubbed
    stub.add_response("head_bucket", {}, {"Bucket": "b"})
    stub.add_response("list_objects_v2", {"KeyCount": 0}, {"Bucket": "b", "MaxKeys": 1})
    stub.add_response("head_bucket", {}, {"Bucket": "b"})
    stub.add_response("list_objects_v2", {"KeyCount": 1, "Contents": [{"Key": "urn:oid:1"}]},
                      {"Bucket": "b", "MaxKeys": 1})
    assert s3.state(connection, "b") is s3.Bucket.EMPTY
    assert s3.state(connection, "b") is s3.Bucket.USED


def test_a_bucket_name_somebody_else_has_is_said_so(stubbed):
    connection, stub = stubbed
    stub.add_client_error("create_bucket", "BucketAlreadyExists", http_status_code=409)
    with pytest.raises(CtlError, match="Somebody else"):
        s3.create(connection, "b", "nl-ams")


def test_a_bucket_is_made_in_the_keys_region(stubbed):
    connection, stub = stubbed
    stub.add_response("create_bucket", {}, {"Bucket": "b", "CreateBucketConfiguration": {
        "LocationConstraint": "nl-ams"}})
    s3.create(connection, "b", "nl-ams")


def test_a_refused_key_says_where_to_look_it_up(stubbed):
    connection, stub = stubbed
    stub.add_client_error("list_buckets", "InvalidAccessKeyId", "The key is unknown.", http_status_code=403)
    with pytest.raises(CtlError, match="refused the access key") as refused:
        s3.check(connection)
    assert "IAM" in refused.value.hint


def test_a_new_key_is_asked_for_again_until_object_storage_accepts_it(stubbed):
    connection, stub = stubbed
    stub.add_client_error("list_buckets", "InvalidAccessKeyId", http_status_code=403)
    stub.add_client_error("list_buckets", "AccessDenied", http_status_code=403)
    stub.add_response("list_buckets", {"Buckets": []})
    s3.wait_until_accepted(connection, wait=60, poll=0)


def test_a_new_key_that_is_never_accepted_is_said_so(stubbed):
    connection, stub = stubbed
    stub.add_client_error("list_buckets", "AccessDenied", http_status_code=403)
    with pytest.raises(CtlError, match="refused the access key"):
        s3.wait_until_accepted(connection, wait=0, poll=0)


def test_every_page_of_objects_is_read(stubbed):
    connection, stub = stubbed
    stub.add_response("list_objects_v2", {"IsTruncated": True, "NextContinuationToken": "t", "Contents": [
        {"Key": "urn:oid:1", "Size": 5}]}, {"Bucket": "b", "Prefix": "urn:oid:"})
    stub.add_response("list_objects_v2", {"IsTruncated": False, "Contents": [{"Key": "urn:oid:2", "Size": 0}]},
                      {"Bucket": "b", "Prefix": "urn:oid:", "ContinuationToken": "t"})
    assert s3.objects(connection, "b", "urn:oid:") == {"urn:oid:1": 5, "urn:oid:2": 0}


def test_a_big_file_is_cut_in_parts_big_enough_for_scaleways_thousand(tmp_path):
    pytest.importorskip("boto3")
    sent = {}

    class Connection:
        def upload_file(self, path, bucket, key, Config):
            sent.update(path=path, key=key, part=Config.multipart_chunksize)

    (tmp_path / "f").write_text("x")
    size = 200 * 1024 ** 3
    s3.upload(Connection(), "b", "urn:oid:7", tmp_path / "f", size)
    assert sent["key"] == "urn:oid:7" and sent["part"] * s3.MAX_PARTS >= size
    s3.upload(Connection(), "b", "urn:oid:8", tmp_path / "f", 1)
    assert sent["part"] == s3.LEAST_PART


# --- Nextcloud's settings file, through PHP itself ---------------------------------------------------------------

@pytest.fixture
def with_php(config, tmp_path):
    php = shutil.which("php")
    if not php:
        pytest.skip("no PHP here")
    config.php().parent.mkdir(parents=True)
    config.php().symlink_to(php)
    return config


def test_the_settings_are_read_the_way_nextcloud_reads_them(with_php, tmp_path):
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "config.php").write_text("<?php\n$CONFIG = array('instanceid' => 'oc1', 'dbname' => 'a', "
                                          "'trusted_domains' => array(0 => 'x.nl'), 'redis' => ['timeout' => 1.0]);\n")
    (directory / "s3.config.php").write_text("<?php\n$CONFIG = ['dbname' => 'b'];\n")
    assert nextcloud.read_settings(with_php, directory) == {
        "instanceid": "oc1", "dbname": "b", "trusted_domains": ["x.nl"], "redis": {"timeout": 1.0}}
    assert nextcloud.read_settings(with_php, directory, merged=False)["dbname"] == "a"


def test_what_is_written_reads_back_the_same(with_php, tmp_path):
    values = {"maintenance": True, "version": "35.0.2.2", "trusted_domains": ["a.nl"], "port": 443,
              "objectstore": {"class": "\\OC\\Files\\ObjectStore\\S3", "arguments": {"secret": "it's"}},
              "apps_paths": [{"path": "/x", "writable": False}], "empty": [], "ratio": 1.5}
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "config.php").write_text(nextcloud.settings_file_text(with_php, values))
    assert nextcloud.read_settings(with_php, directory) == values


def test_a_download_says_how_far_it_is(tmp_path, monkeypatch):
    class Answer(io.BytesIO):
        headers = {"Content-Length": str(3 << 20)}

        def __enter__(self):
            return self

    monkeypatch.setattr(nextcloud.urllib.request, "urlopen", lambda url, timeout: Answer(b"x" * (3 << 20)))
    said = []
    nextcloud._fetch("https://download.example/nextcloud.tar.bz2", tmp_path / "n.tar.bz2",
                     lambda done, total: said.append((done, total)))
    assert said == [(1 << 20, 3 << 20), (2 << 20, 3 << 20), (3 << 20, 3 << 20)]
    assert (tmp_path / "n.tar.bz2").stat().st_size == 3 << 20


HTACCESS = """<IfModule mod_rewrite.c>
  RewriteEngine on
</IfModule>
#### DO NOT CHANGE ANYTHING ABOVE THIS LINE ####

ErrorDocument 404 /index.php/error/404
<IfModule mod_rewrite.c>
  Options -MultiViews
  RewriteRule ^core/js/oc.js$ index.php [PT,E=PATH_INFO:$1]
  RewriteCond %{REQUEST_FILENAME} !/(ocs-provider|updater)/
  RewriteRule . index.php [PT,E=PATH_INFO:$1]
</IfModule>
"""


def test_the_htaccess_lets_ocs_provider_through_under_openlitespeed(config):
    docroot = config.docroot_of(CLOUD.user)
    docroot.mkdir(parents=True)
    (docroot / ".htaccess").write_text(HTACCESS)

    assert nextcloud._fix_htaccess(config, CLOUD) is True
    lines = (docroot / ".htaccess").read_text().splitlines()
    rule = lines.index("  RewriteRule ^(ocs-provider|updater)/?$ - [L]")
    assert lines[rule - 3] == "  Options -MultiViews" and "oc.js" in lines[rule + 1]
    assert lines.index("  RewriteEngine on") < lines.index("#### DO NOT CHANGE ANYTHING ABOVE THIS LINE ####")
    assert nextcloud._fix_htaccess(config, CLOUD) is False


def test_tidy_says_nothing_about_a_htaccess_that_ends_up_as_it_was(config, monkeypatch):
    """Nextcloud writes its part of the file again on every run and takes domainctl's line out; putting that line
    back is no change, so it is neither said nor a reason to restart OpenLiteSpeed."""
    docroot = config.docroot_of(CLOUD.user)
    docroot.mkdir(parents=True)
    (docroot / ".htaccess").write_text(HTACCESS)
    nextcloud._fix_htaccess(config, CLOUD)
    fixed = (docroot / ".htaccess").read_text()
    restarts = []
    monkeypatch.setattr(nextcloud.openlitespeed, "restart", lambda root: restarts.append(root))
    monkeypatch.setattr(nextcloud, "background_mode", lambda config, found: "cron")
    monkeypatch.setattr(nextcloud, "occ", lambda config, found, *args: (docroot / ".htaccess").write_text(HTACCESS)
                        if args[0] == "maintenance:update:htaccess" else "")

    assert nextcloud.tidy(config, CLOUD) == []
    assert (docroot / ".htaccess").read_text() == fixed and restarts == []
