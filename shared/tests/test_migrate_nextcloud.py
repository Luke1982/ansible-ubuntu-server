"""Moving a Nextcloud: found by occ and its settings in a web root, and brought across with domainctl nextcloud import
on the new server, its files staying in the bucket they are in."""

import json
import os

import pytest

from migrate import migrate, migratectl

SETTINGS = {"installed": True, "dbtype": "mysql", "dbname": "nextcloud", "dbhost": "localhost", "version": "30.0.4.1",
            "datadirectory": "/var/www/nextcloud/data", "maintenance": False,
            "objectstore": {"class": "\\OC\\Files\\ObjectStore\\S3",
                            "arguments": {"bucket": "cbx-nextcloud", "region": "nl-ams", "key": "K", "secret": "S"}}}


def _apache_view(conf, name):
    return ("VirtualHost configuration:\n"
            "*:443                  is a NameVirtualHost\n"
            "         default server %s (%s:1)\n"
            "         port 443 namevhost %s (%s:1)\n" % (name, conf, name, conf))


@pytest.fixture
def old_server(tmp_path):
    """Apache with a Nextcloud at cloud.cbx-nederland.nl, its own redirects for calendars and contacts in its
    configuration."""
    docroot = tmp_path / "nextcloud"
    (docroot / "config").mkdir(parents=True)
    (docroot / "occ").write_text("<?php")
    (docroot / "config" / "config.php").write_text("<?php $CONFIG = [];")
    sites = tmp_path / "sites-enabled"
    sites.mkdir()
    conf = sites / "cloud.conf"
    conf.write_text("<VirtualHost *:443>\n    ServerName cloud.cbx-nederland.nl\n    DocumentRoot %s\n"
                    "    Redirect 301 /.well-known/carddav /remote.php/dav\n</VirtualHost>\n" % docroot)
    return {"sites": str(sites), "conf": str(conf), "docroot": str(docroot)}


def _sites(old_server):
    def server(*args, **named):
        return _apache_view(old_server["conf"], "cloud.cbx-nederland.nl") if args[0] == "apache2ctl" else ""
    return migrate.sites(server, sites_dir=old_server["sites"], sizes={}, nginx_dir=old_server["sites"],
                         lsws_root=old_server["sites"], signage={})


def _item(old_server):
    item, = migrate.site_items(_sites(old_server))
    return item


def _there(item):
    return {item["id"]: {"state": "exists", "detail": "The Nextcloud of cloud.cbx-nederland.nl is already here."}}


# ---- What it is found as ----------------------------------------------------

def test_a_web_root_with_occ_and_its_settings_is_a_nextcloud(old_server):
    site, = _sites(old_server)
    assert site["nextcloud"] is True and site["wordpress"] is False
    # Its redirects for calendars and contacts are the new server's virtual host's, not work by hand.
    assert site["redirect"] is None and site["problem"] is None


def test_its_item_says_what_moves_it_and_it_is_not_files_to_copy(old_server):
    item = _item(old_server)
    assert item["nextcloud"] is True and item["other"] is False
    assert "Type n" in item["problem"] and "wp-config.php" not in item["problem"]
    assert item["leftover"] is None
    assert migrate.other_sites(migrate.customers([item], {})[0]) == []


def test_a_site_without_occ_is_no_nextcloud(old_server):
    os.unlink(os.path.join(old_server["docroot"], "occ"))
    assert _sites(old_server)[0]["nextcloud"] is False


def test_the_board_says_nextcloud_until_it_is_across(old_server):
    item = _item(old_server)
    row = migrate.customers([item], {})[0]
    assert row.word("site") == migrate.NEXTCLOUD
    assert migrate.next_step(row)[1] == "move the Nextcloud"
    assert "type n" in migrate.inside(row, {}, new_server="web03.majorlabel.nl")
    assert migrate.customers([item], _there(item))[0].word("site") == migrate.DONE


def test_the_customer_screen_offers_n_and_not_the_website_copy(old_server):
    item = _item(old_server)
    row = migrate.customers([item], {})[0]
    keys = dict((key, what) for key, what, _note in migrate.customer_menu(row))
    assert "Nextcloud" in keys["n"] and "2" not in keys and "f" not in keys
    assert migrate.customer_action(row, "n")[1] == "nextcloud"
    assert "type n to move it" in migrate.why_nothing(row, "2")
    screen = migrate.customer_screen(row, {}, new_server="web03.majorlabel.nl")
    assert "Nextcloud" in next(line for line in screen.splitlines() if line.strip().startswith("Website"))


def test_its_cron_job_is_said_and_not_moved(old_server):
    item = _item(old_server)
    job = {"user": "www-data", "line": "*/5 * * * * php -f %s/cron.php" % old_server["docroot"],
           "command": "php -f %s/cron.php" % old_server["docroot"], "site": item["name"], "interpreter": "php",
           "settings": [], "problem": None}
    cron, = migrate.cron_items([job], [item])
    assert "domainctl gives the new one its own" in cron["problem"]
    row = migrate.customers([item, cron], {})[0]
    assert row.word("cron") == migrate.NONE and not row.to_move("cron")


def test_another_job_of_the_nextcloud_is_work_by_hand_with_the_command_it_becomes(old_server):
    item = _item(old_server)
    command = "sudo -u www-data php %s/occ preview:pre-generate > /dev/null 2>&1" % old_server["docroot"]
    job = {"user": "root", "line": "*/10 * * * * " + command, "command": command, "site": item["name"],
           "interpreter": "php", "settings": [], "problem": None}
    cron, = migrate.cron_items([job], [item])
    assert "domainctl nextcloud occ cloud.cbx-nederland.nl preview:pre-generate." in cron["problem"]
    assert not cron.get("nextcloud_job")
    assert migrate.customers([item, cron], {})[0].word("cron") == migrate.BY_HAND


# ---- Moving it --------------------------------------------------------------

class Connection(object):
    user, host = "ansible", "web03.example.nl"

    def __init__(self, dns=None):
        self.requests, self.dns = [], dns or {"ok": True}

    def options(self):
        return ["-i", "key"]

    def command(self, *words):
        return ["ssh", "new", "sudo", "-n"] + list(words)

    def ask(self, request, timeout=None):
        self.requests.append(request)
        return self.dns


ITEM = {"name": "cloud.cbx-nederland.nl", "user": "cloudcbxnederland", "docroot": "/var/www/nextcloud",
        "nextcloud": True}


def _move(monkeypatch, settings=None, answers=("yes", "yes"), code=0, connection=None):
    """Moves ITEM with everything a command does written down instead of done."""
    ran, sent = [], []
    replies = list(answers)
    monkeypatch.setattr(migrate.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(migrate, "_owner_of", lambda path: "www-data")
    monkeypatch.setattr(migrate.os, "unlink", lambda path: None)

    def run(*args, **named):
        ran.append(args)
        return json.dumps(SETTINGS if settings is None else settings) if "-r" in args else ""

    connection = connection or Connection()
    steps = migrate.move_nextcloud(connection, ITEM, lambda question: replies.pop(0), run=run,
                                   runner=lambda *args: sent.append(args) or (code if args[4] == "domainctl" else 0),
                                   dump=lambda database, user, name: "/var/tmp/migrate-nextcloud/%s.sql" % user,
                                   say=lambda text: None)
    return steps, ran, sent, connection


def test_a_move_puts_it_in_maintenance_copies_it_and_imports_it_there(monkeypatch):
    steps, ran, sent, connection = _move(monkeypatch)

    occ = next(args for args in ran if "maintenance:mode" in args)
    assert occ[:4] == ("runuser", "-u", "www-data", "--") and occ[-3:] == ("/var/www/nextcloud/occ",
                                                                            "maintenance:mode", "--on")
    assert ("ssh", "new", "sudo", "-n", "install", "-d", "-m", "0700",
            "/var/lib/migrate/nextcloud/cloudcbxnederland") in ran
    directory, dump, imported = sent
    assert directory[0] == "rsync" and "--exclude=/data/" in directory
    assert directory[-2:] == ("/var/www/nextcloud/",
                              "ansible@web03.example.nl:/var/lib/migrate/nextcloud/cloudcbxnederland/nextcloud/")
    assert dump[-2:] == ("/var/tmp/migrate-nextcloud/cloudcbxnederland.sql",
                         "ansible@web03.example.nl:/var/lib/migrate/nextcloud/cloudcbxnederland/")
    assert imported[4:] == ("domainctl", "nextcloud", "import", "cloud.cbx-nederland.nl",
                            "--from", "/var/lib/migrate/nextcloud/cloudcbxnederland/nextcloud",
                            "--dump", "/var/lib/migrate/nextcloud/cloudcbxnederland/cloudcbxnederland.sql",
                            "--user", "cloudcbxnederland", "--no-dns", "--yes")
    assert connection.requests == [{"request": "point_dns", "domain": "cloud.cbx-nederland.nl", "nextcloud": True}]
    assert "bucket cbx-nextcloud" in " ".join(steps) and "over HTTPS" in steps[-1]


def test_without_a_yes_nothing_happens_at_all(monkeypatch):
    steps, ran, sent, connection = _move(monkeypatch, answers=("no",))
    assert steps == [] and sent == [] and connection.requests == []
    assert not any("maintenance:mode" in args for args in ran)


def test_one_in_maintenance_already_is_not_asked_about_it(monkeypatch):
    steps, ran, _, _ = _move(monkeypatch, settings=dict(SETTINGS, maintenance=True), answers=("no",))
    assert not any("maintenance:mode" in args for args in ran)
    assert "maintenance mode already" in steps[0] and "Number 6" in steps[-1]


def test_one_with_its_files_on_disk_is_sent_to_the_readme(monkeypatch):
    with pytest.raises(migrate.MoveFailed) as failed:
        _move(monkeypatch, settings=dict(SETTINGS, objectstore=None))
    assert "Bringing in an existing Nextcloud" in failed.value.message


def test_one_whose_database_is_elsewhere_is_not_moved(monkeypatch):
    with pytest.raises(migrate.MoveFailed) as failed:
        _move(monkeypatch, settings=dict(SETTINGS, dbhost="db.cbx-nederland.nl"))
    assert "on db.cbx-nederland.nl" in failed.value.message


def test_an_import_that_fails_says_the_old_one_stays_in_maintenance(monkeypatch):
    with pytest.raises(migrate.MoveFailed) as failed:
        _move(monkeypatch, code=1)
    assert "stays in maintenance mode" in failed.value.message and "type n again" in failed.value.message


def test_a_dns_move_that_fails_says_number_6_tries_again(monkeypatch):
    said = []
    monkeypatch.setattr(migrate, "fail", lambda text, say=None: said.append(text))
    steps, _, _, _ = _move(monkeypatch, connection=Connection(dns={"ok": False, "error": "not in TransIP."}))
    assert steps == [] and "Number 6 tries again" in said[0]


def test_the_dns_is_not_moved_before_the_nextcloud_is(old_server):
    item = _item(old_server)
    said = []
    migrate._point_dns(None, migrate.customers([item], {})[0], ask=lambda question: "no", say=said.append)
    assert "Type n here first" in " ".join(" ".join(said).split())


def test_its_dns_is_finished_as_a_nextcloud(old_server):
    item = _item(old_server)
    connection = Connection()
    migrate._point_dns(connection, migrate.customers([item], _there(item))[0], ask=lambda question: "yes",
                       say=lambda text: None)
    assert connection.requests == [{"request": "point_dns", "domain": "cloud.cbx-nederland.nl", "nextcloud": True}]


# ---- The new server's half --------------------------------------------------

NEXTCLOUD_LIST = """ Name               Domain                   Nextcloud   Certificate
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
 cloudcbxnederland  cloud.cbx-nederland.nl   30.0.4      none
"""


class Done(object):
    def __init__(self, stdout, returncode=0):
        self.stdout, self.stderr, self.returncode = stdout, "", returncode


def test_the_new_server_knows_a_nextcloud_from_its_own_list(monkeypatch):
    monkeypatch.setattr(migratectl.shutil, "which", lambda name: "/usr/local/bin/" + name)
    listed = {"text": "There are no Nextclouds on this server yet. Add one with: domainctl nextcloud add DOMAIN\n"}
    monkeypatch.setattr(migratectl.subprocess, "run", lambda command, **named: Done(
        listed["text"] if command[:3] == ["domainctl", "nextcloud", "list"] else ""))
    item = {"id": "site:cloud.cbx-nederland.nl", "kind": "site", "name": "cloud.cbx-nederland.nl",
            "user": "cloudcbxnederland", "nextcloud": True}

    assert migratectl.answer({"request": "status", "items": [item]})["items"][item["id"]]["state"] == "new"
    listed["text"] = NEXTCLOUD_LIST
    assert migratectl.answer({"request": "status", "items": [item]})["items"][item["id"]]["state"] == "exists"


def test_the_dns_of_a_nextcloud_is_moved_by_its_own_command(monkeypatch):
    ran = []
    monkeypatch.setattr(migratectl, "_run", lambda command, what, **named: ran.append(command) or
                        "✓ cloud.cbx-nederland.nl points to this server.")
    answer = migratectl.answer({"request": "point_dns", "domain": "cloud.cbx-nederland.nl", "nextcloud": True})
    assert ran == [["domainctl", "nextcloud", "add", "cloud.cbx-nederland.nl", "--yes"]]
    assert answer["ok"] is True


def test_a_dump_that_fails_says_to_type_n_again_and_leaves_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(migrate, "NEXTCLOUD_DUMPS", str(tmp_path))

    def failing(path, *args):
        open(path, "w").close()  # mysqldump got as far as making the file
        return 2

    with pytest.raises(migrate.MoveFailed) as failed:
        migrate._dump_nextcloud("nc_cloud", "cloud", "cloud.example.nl", runner=failing)
    assert "type n again" in failed.value.message and "maintenance mode" in failed.value.message
    assert "f again" not in failed.value.message
    assert list(tmp_path.iterdir()) == []
