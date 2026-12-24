"""Sending limits set with mailctl limit, and the postfwd rules made of them."""

import json
from dataclasses import replace

import pytest
from conftest import PASSWORD

from mailctl.core import ownlimits
from mailctl.core.config import SendLimit
from mailctl.core.errors import MailctlError

NEWS = (SendLimit(500, 3600), SendLimit(2000, 86400))


@pytest.fixture
def systemctl(fake_command):
    return fake_command("systemctl")


@pytest.fixture
def account(mailctl):
    mailctl.ok("domain", "add", "example.nl")
    mailctl.ok("address", "add", "info@example.nl", "--password-stdin", stdin=f"{PASSWORD}\n")
    return "info@example.nl"


def test_what_is_left_out_stays_as_it_was(config, systemctl):
    assert ownlimits.set_limits(config, "info@example.nl", hour=500)
    assert ownlimits.applied(config, "info@example.nl") == ownlimits.Applied((SendLimit(500, 3600), SendLimit(1000, 86400)), "own")

    assert ownlimits.set_limits(config, "info@example.nl", day=700)
    assert ownlimits.read(config) == {"info@example.nl": (SendLimit(500, 3600), SendLimit(700, 86400))}
    assert not ownlimits.set_limits(config, "info@example.nl", hour=500, day=700)
    assert systemctl.calls == [["try-reload-or-restart", "postfwd"]] * 2


def test_whose_limits_count(config, systemctl):
    config = replace(config, send_limits_by_account={"news@example.nl": NEWS, "free@example.nl": ()})

    assert ownlimits.applied(config, "news@example.nl") == ownlimits.Applied(NEWS, "playbook")
    assert ownlimits.applied(config, "free@example.nl") == ownlimits.Applied((), "playbook")
    assert ownlimits.applied(config, "info@example.nl") == ownlimits.Applied(config.send_limits, "default")
    assert ownlimits.applied(config, "example.nl") == ownlimits.Applied(config.domain_send_limits, "default")
    ownlimits.set_limits(config, "news@example.nl", 5, 50)
    assert ownlimits.applied(config, "news@example.nl").source == "own"
    assert ownlimits.unset(config, "news@example.nl")
    assert ownlimits.applied(config, "news@example.nl").source == "playbook"
    assert not ownlimits.unset(config, "news@example.nl")


@pytest.mark.parametrize("hour, day, message", [
    (0, None, "0 isn't a sending limit"), (None, 1_000_001, "1000001 isn't a sending limit"),
    (5000, None, "5000 an hour is more than the 1000 a day"),
])
def test_limits_that_make_no_sense(config, systemctl, hour, day, message):
    with pytest.raises(MailctlError, match=message):
        ownlimits.set_limits(config, "info@example.nl", hour, day)
    assert not config.own_send_limits.exists()


def test_the_rules_have_accounts_first_and_the_playbooks_accounts_of_the_same_domain(config):
    config = replace(config, send_limits=(SendLimit(30, 3600),),
                     send_limits_by_account={"free@example.nl": (), "news@other.nl": NEWS})

    rules = ownlimits.rules(config, {"example.nl": (SendLimit(9, 3600),), "info@shop.nl": (SendLimit(5, 86400),)})

    # Word for word: postfwd reads these, and limits.py finds the refusals in the mail log.
    assert rules.splitlines()[1:] == [
        "id=OWN_ACCOUNT1_DONE; sasl_username==free@example.nl; action=DUNNO",
        "id=OWN_ACCOUNT2_LIMIT1; sasl_username==info@shop.nl; action=rate(sasl_username/5/86400/450 4.7.1 Sending limit "
        "reached: 5 recipients per 86400 seconds. Try again later.)",
        "id=OWN_ACCOUNT2_DONE; sasl_username==info@shop.nl; action=DUNNO",
        "id=OWN_DOMAIN1_LIMIT1; sasl_username=.; sender_domain==example.nl; action=rate(sasl_username/30/3600/450 4.7.1 "
        "Sending limit reached: 30 recipients per 3600 seconds. Try again later.)",
        "id=OWN_DOMAIN1_LIMIT2; sasl_username=.; sender_domain==example.nl; action=rate(sender_domain/9/3600/450 4.7.1 "
        "Sending limit reached for your domain: 9 recipients per 3600 seconds. Try again later.)",
        "id=OWN_DOMAIN1_DONE; sasl_username=.; sender_domain==example.nl; action=DUNNO",
    ]


def test_nothing_changes_when_postfwd_refuses(config, fake_command):
    fake_command("systemctl")
    ownlimits.set_limits(config, "info@example.nl", 5, 50)
    before = config.own_send_limits.read_text(), config.own_send_limit_rules.read_text()
    fake_command("systemctl", "echo broken >&2; exit 1")

    for change in (lambda: ownlimits.set_limits(config, "info@example.nl", 6), lambda: ownlimits.unset(config, "info@example.nl")):
        with pytest.raises(MailctlError, match="broken"):
            change()
        assert (config.own_send_limits.read_text(), config.own_send_limit_rules.read_text()) == before


def test_a_broken_file_says_so_and_is_not_overwritten(config, systemctl):
    config.own_send_limits.parent.mkdir()
    for content in ("nonsense", "[]", '{"info@example.nl": [{"recipients": "5", "seconds": 3600}]}', '{"-x": []}'):
        config.own_send_limits.write_text(content)
        with pytest.raises(MailctlError, match="isn't a list of sending limits any more"):
            ownlimits.set_limits(config, "info@example.nl", 5)
        assert config.own_send_limits.read_text() == content


def test_the_commands(mailctl, account, db_config):
    assert "info@example.nl may send to 500 recipients an hour and 1000 a day." in mailctl.ok("limit", "set", account, "--hour", "500")
    assert "already may send" in mailctl.ok("limit", "set", account, "--hour", "500")
    assert "example.nl, all its accounts together, may send to 9 recipients an hour" in mailctl.ok(
        "limit", "set", "Example.nl", "--hour", "9")

    shown = mailctl.ok("limit", "show")
    assert [line.split("  ")[0].strip() for line in shown.splitlines()[3:7]] == [
        "every account", "every domain, its accounts together", "example.nl", "info@example.nl"]
    assert "500 recipients an hour" in mailctl.ok("limit", "show", account)
    assert "Last hour: 0 of 500" in mailctl.ok("status", account)
    assert "the playbook's limits again: 300 recipients an hour and 1000 a day" in mailctl.ok("limit", "unset", account)
    assert "no sending limits of its own" in mailctl.ok("limit", "unset", account)
    assert "isn't an account" in mailctl.fails("limit", "set", "gone@example.nl", "--hour", "5")
    assert "The new limit is missing" in mailctl.fails("limit", "set", account)


def test_sync_writes_the_rules_once(mailctl, account, db_config):
    assert "Wrote" in mailctl.ok("limit", "sync")
    assert "up to date" in mailctl.ok("limit", "sync")
    assert db_config.own_send_limit_rules.read_text().startswith("#")


def test_limits_go_along_with_what_is_deleted(mailctl, account, db_config):
    for target in (account, "example.nl"):
        mailctl.ok("limit", "set", target, "--hour", "9")
    mailctl.ok("address", "delete", account, "--yes", "--keep-mail")
    assert list(json.loads(db_config.own_send_limits.read_text())) == ["example.nl"]
    mailctl.ok("address", "add", account, "--password-stdin", stdin=f"{PASSWORD}\n")
    mailctl.ok("limit", "set", account, "--hour", "9")
    mailctl.ok("domain", "delete", "example.nl", "--yes", "--keep-mail")
    assert json.loads(db_config.own_send_limits.read_text()) == {}


def test_export_and_import_carry_them(mailctl, account, db_config, tmp_path):
    path = tmp_path / "server.json"
    mailctl.ok("export", str(path))
    assert "limits" not in json.loads(path.read_text()), "a mailctl without limits can read a file without any"
    mailctl.ok("limit", "set", account, "--hour", "9")
    assert "2 sending limits" in mailctl.ok("export", str(path), "--yes")
    mailctl.ok("domain", "delete", "example.nl", "--yes", "--keep-mail")

    assert "1 own sending limit" in mailctl.ok("import", str(path), "--yes")

    assert json.loads(db_config.own_send_limits.read_text()) == {
        account: [{"recipients": 9, "seconds": 3600}, {"recipients": 1000, "seconds": 86400}]}
    data = json.loads(path.read_text())
    data["limits"][0]["seconds"] = "3600"
    path.write_text(json.dumps(data))
    assert '"seconds" in entry 1 of "limits" should be a whole number' in mailctl.fails("import", str(path), "--yes")


def test_the_overview_for_the_crm(mailctl, account, fake_command):
    fake_command("doveadm", "[ \"$5\" = -A ] || exit 1\n"
                            "printf 'Username\\tQuota name\\tType\\tValue\\tLimit\\t%%\\n"
                            "info@example.nl\\tUser quota\\tSTORAGE\\t2\\t10\\t20\\n'")
    mailctl.ok("domain", "add", "empty.nl")
    mailctl.ok("forward", "add", "post@example.nl", account, "--send-as")
    mailctl.ok("spam", "set", "server", "required_score", "6")
    mailctl.ok("spam", "set", "example.nl", "welcomelist_from", "*@partner.nl")
    mailctl.ok("spam", "set", account, "required_score", "4")
    mailctl.ok("limit", "set", account, "--hour", "9", "--day", "90")

    empty, example = json.loads(mailctl.ok("domain", "list", "--json"))

    limits = [{"recipients": 600, "seconds": 3600}, {"recipients": 2000, "seconds": 86400}]
    assert empty == {"domain": "empty.nl", "here": True, "dkim": True, "addresses": [], "forwards": [], "spam": [],
                     "server_spam": [{"setting": "required_score", "value": "6"}],
                     "sending": {"source": "default", "limits": limits}}
    assert example["addresses"] == [{
        "address": account, "used": 2048, "limit": 10240, "own_limit": None, "last_login": None,
        "spam": [{"setting": "required_score", "value": "4"}],
        "sending": {"source": "own", "limits": [{"recipients": 9, "seconds": 3600}, {"recipients": 90, "seconds": 86400}]}}]
    assert example["forwards"] == [{"source": "post@example.nl", "destination": account, "send_as": True}]
    assert example["spam"] == [{"setting": "welcomelist_from", "value": "*@partner.nl"}]
    # One domain comes in the same shape; without an answer from Dovecot the files are counted.
    shown = json.loads(mailctl.ok("domain", "show", "example.nl", "--json"))
    assert shown == {**example, "addresses": [{**example["addresses"][0], "used": 0, "limit": None}]}
    assert json.loads(mailctl.ok("address", "list", "--json")) == example["addresses"]
    assert json.loads(mailctl.ok("address", "list", "empty.nl", "--json")) == []
