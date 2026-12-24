"""domainctl dns list, add, change and remove, against a pretend TransIP."""

import json

import pytest

from domainctl.commands import dns as dns_commands
from serverctl import transip
from serverctl.transip import Entry
from test_cli import run, server  # noqa: F401

APEX = Entry("@", 300, "A", "192.0.2.1")
FIRST = Entry("@", 300, "MX", "10 mx1.example.com.")
SECOND = Entry("@", 300, "MX", "20 mx2.example.com.")


class _Zone:
    """One domain at TransIP. busy is how many changes it refuses before it takes one."""

    def __init__(self):
        self.entries = [APEX, FIRST, SECOND]
        self.busy = 0
        self.replaced = 0

    def dns_entries(self, domain):
        if domain != "example.nl":
            raise transip.NotInAccount(f"TransIP: {domain} isn't in the TransIP account major.")
        return list(self.entries)

    def add_dns_entry(self, domain, entry):
        self.entries.append(entry)

    def remove_dns_entry(self, domain, entry):
        self.entries.remove(entry)

    def replace_dns_entries(self, domain, entries):
        if self.busy:
            self.busy -= 1
            raise transip.Busy("TransIP: DNS Entries are currently being saved")
        self.replaced += 1
        self.entries = list(entries)


@pytest.fixture
def zone(server, monkeypatch):  # noqa: F811
    found = _Zone()
    monkeypatch.setattr(dns_commands, "client", lambda session, read_only: found)
    monkeypatch.setattr(transip, "BUSY_WAIT", 0)
    return found


def test_the_records_are_listed(zone):
    output = run("dns", "list", "example.nl").output

    assert "192.0.2.1" in output and "20 mx2.example.com." in output
    assert json.loads(run("dns", "list", "example.nl", "--json").output)[0] == {
        "name": "@", "expire": 300, "type": "A", "content": "192.0.2.1"}


def test_a_record_is_added_with_the_expire_of_its_set(zone):
    assert run("dns", "add", "example.nl", "@", "mx", "30 mx3.example.com.").exit_code == 0
    assert run("dns", "add", "example.nl", "www", "A", "192.0.2.1").exit_code == 0
    assert run("dns", "add", "--expire", "60", "--", "example.nl", "x", "TXT", "-dash").exit_code == 0

    assert zone.entries[3:] == [Entry("@", 300, "MX", "30 mx3.example.com."), Entry("www", 3600, "A", "192.0.2.1"),
                                Entry("x", 60, "TXT", "-dash")]
    assert "already" in run("dns", "add", "example.nl", "www", "A", "192.0.2.1").output
    assert "isn't a type" in run("dns", "add", "example.nl", "www", "SPF", "x").output
    assert len(zone.entries) == 6


def test_a_record_is_changed_in_its_place_and_the_others_stay(zone):
    result = run("dns", "change", "example.nl", "@", "MX", "20 mx2.example.com.", "--new-content", "5 mx9.example.com.")

    assert result.exit_code == 0, result.output
    assert zone.entries == [APEX, FIRST, Entry("@", 300, "MX", "5 mx9.example.com.")]
    assert "Nothing changed" in run("dns", "change", "example.nl", "@", "A", "192.0.2.1", "--new-expire", "300").output
    assert zone.replaced == 1


def test_a_change_waits_while_transip_is_saving_an_earlier_one(zone):
    zone.busy = 2
    assert run("dns", "change", "example.nl", "@", "A", "192.0.2.1", "--new-content", "192.0.2.9").exit_code == 0
    assert zone.entries[0].content == "192.0.2.9"

    zone.busy = transip.BUSY_RETRIES + 1
    assert run("dns", "change", "example.nl", "@", "A", "192.0.2.9", "--new-content", "192.0.2.1").exit_code == 1
    assert zone.entries[0].content == "192.0.2.9"


def test_a_record_is_removed(zone):
    assert "--yes" in run("dns", "remove", "example.nl", "@", "A", "192.0.2.1").output, "it asks first"
    assert run("dns", "remove", "example.nl", "@", "A", "192.0.2.1", "--yes").exit_code == 0
    assert zone.entries == [FIRST, SECOND]


@pytest.mark.parametrize("command", [("change", "--new-content", "x"), ("remove", "--yes")])
def test_a_record_that_is_something_else_by_now_is_left_alone(zone, command):
    name, *options = command
    for expire in ([], ["--expire", "3600"]):
        content = "192.0.2.1" if expire else "192.0.2.7"
        result = run("dns", name, *options, *expire, "--", "example.nl", "@", "A", content)
        assert result.exit_code == 1 and "Nothing was changed" in result.output
    assert zone.entries == [APEX, FIRST, SECOND]


def test_a_domain_in_no_account_is_said_so(zone):
    result = run("dns", "add", "example.com", "www", "A", "192.0.2.1")

    assert result.exit_code == 1 and "isn't in the TransIP account" in result.output


def test_adding_waits_for_transip_and_replacing_the_zone_does_not(monkeypatch, tmp_path):
    """What would replace the zone was read before the change TransIP is still saving."""
    monkeypatch.setattr(transip, "BUSY_WAIT", 0)
    asked = []

    def send(method, url, headers, body):
        asked.append(method)
        return (409, b'{"error": "DNS Entries are currently being saved"}') if len(asked) < 3 else (201, b"")

    access = transip.Access(tmp_path / "a.json", tmp_path / "a.key", "web02", "domainctl")
    client = transip.Client(transip.Credentials("major", access.key), access=access, read_only=False, send=send)
    client._token = "TOKEN"
    client.add_dns_entry("example.nl", APEX)
    assert asked == ["POST"] * 3

    asked.clear()
    with pytest.raises(transip.Busy):
        client.replace_dns_entries("example.nl", (APEX,))
    assert asked == ["PUT"]


def test_sites_and_checks_as_json(server, monkeypatch):  # noqa: F811
    from serverctl import certbot

    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    assert json.loads(run("list", "--json").output) == []
    run("add", "example.nl", "--no-dns")

    assert json.loads(run("list", "--json").output) == [{
        "user": "example", "domain": "example.nl", "aliases": ["www.example.nl"],
        "folder": str(server.docroot_of("example")), "certificate": "none"}]
    checks = json.loads(run("doctor", "example", "--json").output)
    assert {"site": "example", "name": "example.nl", "status": "ok", "detail": "example.nl points to this server."} in checks
    assert [check["status"] for check in checks if check["name"] == "Certificate"] == ["problem"]
