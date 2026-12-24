"""The gateway the CRM asks its questions through: what it runs for each, and what it refuses."""

import importlib.machinery
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "crm-gateway"
RECORD = {"name": "www", "type": "A", "content": "192.0.2.1", "expire": 300}


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    """The script with pretend tools, which print how they were called."""
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    loader = importlib.machinery.SourceFileLoader("crm_gateway", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("crm_gateway", loader))
    loader.exec_module(module)
    for tool in ("domainctl", "mailctl", "officectl"):
        path = tmp_path / tool
        path.write_text(f"#!{sys.executable} -I\nimport json, sys\n"
                        "said = {'called': sys.argv[1:], 'stdin': sys.stdin.read()}\n"
                        "if 'broken.nl' in sys.argv: sys.exit('It broke.')\nprint(json.dumps(said))\n")
        path.chmod(0o755)
    monkeypatch.setattr(module, "BIN", tmp_path)
    return module


def called(gateway, **asked):
    said = gateway.answer(asked)
    assert said["ok"], said
    return json.loads(said["output"]) if said["data"] is None else said["data"]


@pytest.mark.parametrize("asked, command", [
    ({"action": "dns.list", "domain": "example.nl"}, "dns list --json -- example.nl"),
    ({"action": "dns.add", "domain": "example.nl", "record": RECORD},
     "dns add --expire 300 -- example.nl www A 192.0.2.1"),
    ({"action": "dns.change", "domain": "example.nl", "old": RECORD, "new": {**RECORD, "content": "-x"}},
     "dns change --expire 300 --new-name=www --new-type=A --new-content=-x --new-expire=300 -- example.nl www A 192.0.2.1"),
    ({"action": "dns.remove", "domain": "example.nl", "record": RECORD},
     "dns remove --yes --expire 300 -- example.nl www A 192.0.2.1"),
    ({"action": "site.list"}, "list --json"),
    ({"action": "site.check", "user": "example"}, "doctor --json -- example"),
    ({"action": "site.add", "domain": "example.nl"}, "add --no-dns --no-www -- example.nl"),
    ({"action": "site.repair", "domain": "example.nl", "www": True, "move_dns": True}, "repair --yes -- example.nl"),
    ({"action": "nextcloud.list"}, "nextcloud list --json"),
    ({"action": "nextcloud.check", "domain": "cloud.example.nl"}, "nextcloud doctor --json -- cloud.example.nl"),
    ({"action": "nextcloud.office", "domain": "cloud.example.nl", "on": True},
     "nextcloud office --yes -- cloud.example.nl"),
    ({"action": "nextcloud.office", "domain": "cloud.example.nl", "on": False},
     "nextcloud office --yes --off -- cloud.example.nl"),
    ({"action": "office.list"}, "list --json"),
    ({"action": "office.check", "domain": "a.office.example.nl"}, "doctor --json -- a.office.example.nl"),
    ({"action": "mail.list"}, "domain list --json"),
    ({"action": "mail.show", "domain": "example.nl"}, "domain show --json -- example.nl"),
    ({"action": "mail.check", "domain": "example.nl"}, "doctor --json -- example.nl"),
    ({"action": "mail.add", "domain": "example.nl"}, "domain add -- example.nl"),
    ({"action": "mail.dns-preview", "domain": "example.nl"}, "dns publish --dry-run -- example.nl"),
    ({"action": "mail.dns-publish", "domain": "example.nl"}, "dns publish --yes -- example.nl"),
    ({"action": "address.quota", "address": "info@example.nl", "quota": "90G"}, "address quota -- info@example.nl 90G"),
    ({"action": "address.delete", "address": "info@example.nl"}, "address delete --yes --keep-mail -- info@example.nl"),
    ({"action": "forward.add", "source": "a@example.nl", "destination": "b@example.com"},
     "forward add --no-send-as -- a@example.nl b@example.com"),
    ({"action": "forward.delete", "source": "a@example.nl", "destination": "b@example.com"},
     "forward delete -- a@example.nl b@example.com"),
    ({"action": "spam.set", "domain": "example.nl", "setting": "required_score", "value": "-1.5"},
     "spam set -- example.nl required_score -1.5"),
    ({"action": "spam.set", "domain": "example.nl", "address": "info@example.nl", "setting": "blocklist_from",
      "value": "*@spam.nl"}, "spam set -- info@example.nl blocklist_from *@spam.nl"),
    ({"action": "spam.unset", "domain": "example.nl", "setting": "welcomelist_from", "value": "*@partner.nl"},
     "spam unset --yes -- example.nl welcomelist_from *@partner.nl"),
    ({"action": "spam.unset", "address": "info@example.nl", "setting": "required_score"},
     "spam unset --yes -- info@example.nl required_score"),
    ({"action": "spam.unset", "address": "info@example.nl", "setting": "whitelist_auth", "value": "*@partner.nl"},
     "spam unset --yes -- info@example.nl whitelist_auth *@partner.nl"),
    ({"action": "limit.set", "address": "info@example.nl", "hour": 200, "day": 2000},
     "limit set --hour 200 --day 2000 -- info@example.nl"),
    ({"action": "limit.unset", "domain": "example.nl"}, "limit unset -- example.nl"),
])
def test_every_action_runs_its_command(gateway, asked, command):
    assert " ".join(called(gateway, **asked)["called"]) == command


def test_a_password_goes_through_standard_input(gateway):
    said = called(gateway, action="address.add", address="info@example.nl", password="s3cret pass", quota="5G")

    assert said == {"called": ["address", "add", "--password-stdin", "--quota", "5G", "--", "info@example.nl"],
                    "stdin": "s3cret pass\n"}


@pytest.mark.parametrize("asked", [
    [], {}, {"action": "domain.delete", "domain": "example.nl"}, {"action": ["dns.list"]},
    {"action": "dns.list"}, {"action": "dns.list", "domain": "--help"}, {"action": "dns.list", "domain": "a b.nl"},
    {"action": "dns.list", "domain": "example.nl\n"}, {"action": "dns.list", "domain": ["example.nl"]},
    {"action": "dns.add", "domain": "example.nl", "record": {**RECORD, "content": "a\nb"}},
    {"action": "dns.add", "domain": "example.nl", "record": {**RECORD, "expire": "300"}},
    {"action": "dns.add", "domain": "example.nl", "record": {**RECORD, "expire": True}},
    {"action": "site.check", "user": "../root"}, {"action": "site.add", "domain": "example.nl", "move_dns": "no"},
    {"action": "nextcloud.office", "domain": "cloud.example.nl", "on": "yes"}, {"action": "nextcloud.office", "on": True},
    {"action": "nextcloud.delete", "domain": "cloud.example.nl"},
    {"action": "address.add", "address": "info@example.nl"},
    {"action": "address.add", "address": "info@example.nl", "password": "one\ntwo"},
    {"action": "address.quota", "address": "info@example.nl", "quota": "lots"},
    {"action": "spam.set", "domain": "server", "setting": "required_score", "value": "5"},
    {"action": "spam.set", "domain": "example.nl", "setting": "use_bayes", "value": "0"},
    {"action": "spam.unset", "domain": "example.nl", "setting": "use_bayes", "value": "0"},
    {"action": "spam.set", "domain": "example.nl", "setting": "whitelist_auth", "value": "*@partner.nl"},
    {"action": "spam.set", "domain": "example.nl", "setting": "blocklist_from", "value": "a@b.nl c@d.nl"},
    {"action": "spam.set", "domain": "example.nl", "setting": "blocklist_from"},
    {"action": "limit.set", "domain": "example.nl", "hour": 200}, {"action": "limit.unset"},
    {"action": "limit.set", "domain": "example.nl", "hour": 0, "day": 5},
    {"action": "limit.set", "domain": "example.nl", "hour": "5", "day": True},
])
def test_anything_else_is_refused(gateway, asked):
    with pytest.raises(gateway.Refused):
        gateway.answer(asked)


def test_what_goes_wrong_is_passed_on(gateway):
    said = gateway.answer({"action": "mail.add", "domain": "broken.nl"})

    assert (said["ok"], said["error"]) == (False, "It broke.")


def test_a_tool_that_does_not_know_the_command_yet(gateway):
    (gateway.BIN / "officectl").write_text("#!/bin/sh\necho 'No such option: --json' >&2\nexit 2\n")

    with pytest.raises(gateway.Refused, match="officectl on this server is older"):
        gateway.answer({"action": "office.list"})


def test_it_says_which_tools_there_are(gateway):
    (gateway.BIN / "officectl").unlink()

    assert gateway.answer({"action": "about"})["data"] == {
        "domainctl": True, "mailctl": True, "officectl": False, "nextcloud": True, "maillist": True}


def test_the_script_answers_with_json_whatever_it_is_asked():
    for question, ok in (('{"action": "about"}', True), ("nonsense", False), ('{"action": "x"}', False)):
        done = subprocess.run([sys.executable, "-I", str(SCRIPT)], input=question, capture_output=True, text=True)
        assert (done.returncode, json.loads(done.stdout)["ok"]) == (0, ok)
