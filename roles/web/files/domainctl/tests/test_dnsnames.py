from ipaddress import ip_address
from pathlib import Path

import pytest

from serverctl import dnsnames
from serverctl.dnsnames import State
from serverctl import transip
from serverctl.dns import LookupFailed
from serverctl.errors import CtlError
from serverctl.transip import Entry

HERE = {ip_address("81.4.127.10"), ip_address("2a01:7c8:aab1::10")}
THERE = ip_address("45.87.2.9")


class FakeResolver:
    def __init__(self, answers):
        self._answers = answers

    def addresses(self, name):
        answer = self._answers.get(name, set())
        if isinstance(answer, Exception):
            raise answer
        return answer

    def txt(self, name): return []
    def mx(self, name): return []
    def srv(self, name): return []
    def ptr(self, address): return []


def test_a_name_pointing_only_here_is_ready():
    found = dnsnames.check(FakeResolver({"example.nl": HERE}), "example.nl", HERE)
    assert found.state is State.HERE and found.ready
    assert found.addresses == frozenset(HERE)


def test_a_name_with_no_record_is_missing():
    found = dnsnames.check(FakeResolver({}), "www.example.nl", HERE)
    assert found.state is State.MISSING
    assert "no A or AAAA record" in found.detail


def test_a_name_pointing_somewhere_else_is_not_taken_over():
    found = dnsnames.check(FakeResolver({"example.nl": {THERE}}), "example.nl", HERE)
    assert found.state is State.ELSEWHERE
    assert "45.87.2.9" in found.detail


def test_one_foreign_address_among_ours_is_still_not_ready():
    """Let's Encrypt may check any of them, so a stray AAAA elsewhere fails the whole request."""
    found = dnsnames.check(FakeResolver({"example.nl": {*HERE, THERE}}), "example.nl", HERE)
    assert found.state is State.ELSEWHERE
    assert "also points to" in found.detail


def test_a_failed_lookup_is_not_read_as_a_missing_record():
    resolver = FakeResolver({"example.nl": LookupFailed("the A lookup for example.nl failed: timed out")})
    found = dnsnames.check(resolver, "example.nl", HERE)
    assert found.state is State.UNKNOWN and not found.ready


def test_only_addresses_reachable_from_the_internet_are_published():
    ips = {ip_address("81.4.127.10"), ip_address("10.0.0.5"), ip_address("127.0.0.1")}
    assert dnsnames.publishable_ips(ips) == {ip_address("81.4.127.10")}


@pytest.mark.parametrize("zone, name, expected", [
    ("example.nl", "example.nl", "@"),
    ("example.nl", "www.example.nl", "www"),
    ("example.nl", "shop.example.nl", "shop"),
    ("example.nl", "www.shop.example.nl", "www.shop"),
    ("Example.NL", "WWW.example.nl", "www"),
])
def test_a_name_is_written_the_way_transip_writes_it(zone, name, expected):
    assert dnsnames.relative(zone, name) == expected


class FakeClient:
    login = "someone"
    named = "the TransIP account someone"

    def __init__(self, zones, nameservers=("ns0.transip.net", "ns1.transip.nl"), changed_to=None):
        self.zones = zones
        self._nameservers = list(nameservers)
        self.changed_to = changed_to  # what a second read gives back, as if someone else saved meanwhile
        self.reads = 0
        self.saved = None

    def dns_entries(self, zone):
        if zone not in self.zones:
            raise transip.NotInAccount(f"{zone} isn't in the account")
        self.reads += 1
        if self.changed_to is not None and self.reads > 1:
            return list(self.changed_to)
        return list(self.zones[zone])

    def nameservers(self, zone):
        return self._nameservers

    def replace_dns_entries(self, zone, entries):
        self.saved = (zone, tuple(entries))


def test_the_zone_is_the_nearest_parent_domain_in_the_account():
    client = FakeClient({"example.nl": []})
    assert dnsnames.find_zone(client, "www.shop.example.nl")[0] == "example.nl"


def test_a_domain_outside_the_account_says_where_to_publish_instead():
    with pytest.raises(transip.NotInAccount, match="isn't in the TransIP account"):
        dnsnames.find_zone(FakeClient({}), "example.nl")


def test_publishing_adds_an_a_and_an_aaaa_record_for_the_name():
    client = FakeClient({"example.nl": [Entry("@", 3600, "MX", "10 mail.example.nl.")]})
    zone, added = dnsnames.publish(client, "www.example.nl", HERE)
    assert zone == "example.nl"
    assert {(entry.name, entry.type, entry.content) for entry in added} == {
        ("www", "A", "81.4.127.10"), ("www", "AAAA", "2a01:7c8:aab1::10")}
    # The records that were already there are kept.
    assert client.saved[1][0].type == "MX"


def test_a_record_pointing_elsewhere_is_never_replaced():
    client = FakeClient({"example.nl": [Entry("www", 3600, "A", "45.87.2.9")]})
    with pytest.raises(CtlError, match="already has a record"):
        dnsnames.publish(client, "www.example.nl", HERE)
    assert client.saved is None


def test_a_cname_in_the_way_is_left_alone_too():
    client = FakeClient({"example.nl": [Entry("www", 3600, "CNAME", "elsewhere.example.com.")]})
    with pytest.raises(CtlError, match="already has a record"):
        dnsnames.publish(client, "www.example.nl", HERE)


def test_publishing_into_a_zone_the_internet_does_not_read_is_refused():
    client = FakeClient({"example.nl": []}, nameservers=("ns1.otherhost.com", "ns2.otherhost.com"))
    with pytest.raises(CtlError, match="doesn't use TransIP's nameservers"):
        dnsnames.publish(client, "example.nl", HERE)
    assert client.saved is None


def test_a_zone_changed_in_the_meantime_is_not_overwritten():
    """The whole zone is written back at once, so a change made in the control panel meanwhile would be lost."""
    client = FakeClient({"example.nl": [Entry("@", 3600, "A", "81.4.127.10")]},
                        changed_to=[Entry("@", 3600, "TXT", "someone else was here")])
    with pytest.raises(CtlError, match="changed in the meantime"):
        dnsnames.publish(client, "www.example.nl", HERE)
    assert client.saved is None


def test_waiting_stops_as_soon_as_the_name_resolves_here():
    resolver = FakeResolver({"example.nl": HERE})
    found = dnsnames.wait_until_resolving(resolver, "example.nl", HERE, wait=0, poll=0)
    assert found.ready


def test_waiting_gives_up_and_says_what_it_found():
    found = dnsnames.wait_until_resolving(FakeResolver({}), "example.nl", HERE, wait=0, poll=0)
    assert found.state is State.MISSING


# Domains in more than one TransIP account: each is changed with the account it is in.

class AccountClient:
    """One TransIP account, holding some zones; what it was asked is kept."""

    def __init__(self, login, zones, refused=False):
        self.login = login
        self.named = f"the TransIP account {login}"
        self.zones = zones
        self.refused = refused
        self.asked = []
        self.saved = None

    def dns_entries(self, zone):
        return self._answer(zone, lambda: list(self.zones[zone]))

    def nameservers(self, zone):
        return self._answer(zone, lambda: ["ns0.transip.net", "ns1.transip.nl"])

    def replace_dns_entries(self, zone, entries):
        self._answer(zone, lambda: None)
        self.saved = (zone, tuple(entries))

    def _answer(self, zone, answer):
        self.asked.append(zone)
        if self.refused:
            raise transip.LoginRefused(f"TransIP refused to log in as {self.login}")
        if zone not in self.zones:
            raise transip.NotInAccount(f"{zone} isn't in {self.login}")
        return answer()


ACCESS = transip.Access(Path("/etc/transip/transip.json"), Path("/etc/transip/transip.key"), "web02", "domainctl")


def test_a_domain_is_found_in_whichever_account_holds_it():
    first, second = AccountClient("main", {"example.nl": []}), AccountClient("customer", {"klant.nl": []})
    both = transip.Accounts([first, second], ACCESS)

    assert dnsnames.find_zone(both, "www.klant.nl")[0] == "klant.nl"
    assert dnsnames.find_zone(both, "www.example.nl")[0] == "example.nl"


def test_once_found_a_domain_is_only_asked_of_its_own_account():
    first, second = AccountClient("main", {}), AccountClient("customer", {"klant.nl": []})
    both = transip.Accounts([first, second], ACCESS)
    both.dns_entries("klant.nl")
    first.asked.clear()

    both.nameservers("klant.nl")
    both.replace_dns_entries("klant.nl", ())

    assert first.asked == [] and second.saved == ("klant.nl", ())


def test_publishing_writes_to_the_account_the_domain_is_in():
    first, second = AccountClient("main", {"example.nl": []}), AccountClient("customer", {"klant.nl": []})

    dnsnames.publish(transip.Accounts([first, second], ACCESS), "klant.nl", {ip_address("81.4.127.10")})

    assert first.saved is None
    assert second.saved == ("klant.nl", (Entry("@", 3600, "A", "81.4.127.10"),))


def test_a_refused_login_does_not_stop_the_other_accounts():
    refused, second = AccountClient("old", {}, refused=True), AccountClient("customer", {"klant.nl": []})

    assert transip.Accounts([refused, second], ACCESS).dns_entries("klant.nl") == []


def test_a_refused_login_is_what_is_said_when_no_account_has_the_domain():
    """The domain may well be in the account whose key is refused, so "it isn't in any account" would mislead."""
    refused, second = AccountClient("old", {}, refused=True), AccountClient("customer", {})

    with pytest.raises(transip.LoginRefused, match="old"):
        transip.Accounts([refused, second], ACCESS).dns_entries("klant.nl")


def test_a_domain_in_no_account_names_them_all_and_how_to_add_one():
    both = transip.Accounts([AccountClient("main", {}), AccountClient("customer", {})], ACCESS)

    with pytest.raises(transip.NotInAccount) as raised:
        dnsnames.find_zone(both, "www.elders.nl")

    assert "any of the TransIP accounts main and customer" in raised.value.message


def test_a_domain_in_no_account_says_how_to_add_the_one_it_is_in():
    both = transip.Accounts([AccountClient("main", {})], ACCESS)

    with pytest.raises(transip.NotInAccount) as raised:
        both.dns_entries("elders.nl")

    assert "the TransIP account main" in raised.value.message
    assert "domainctl dns credentials" in raised.value.hint


KEY = "-----BEGIN PRIVATE KEY-----\nMIIBVAIBADANBgkqhkiG9w0BAQEFAASCAT4wggE6AgEAAkEA\n-----END PRIVATE KEY-----\n"


@pytest.fixture
def access(tmp_path, monkeypatch):
    """A place for the logins, with TransIP accepting every key."""
    monkeypatch.setattr(transip.system, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(transip, "_accepted", lambda credentials, access, send: credentials)
    directory = tmp_path / "transip"
    return transip.Access(directory / "transip.json", directory / "transip.key", "web02", "domainctl")


def test_the_first_login_goes_where_it_always_went(access):
    saved = transip.save_credentials(access, "main", KEY)

    assert saved.key == access.key and access.settings.exists()
    assert [account.login for account in transip.saved_accounts(access)] == ["main"]


def test_another_accounts_login_is_kept_next_to_the_first(access):
    transip.save_credentials(access, "main", KEY)
    saved = transip.save_credentials(access, "customer", KEY)

    assert saved.key == access.accounts / "customer.key"
    assert transip.saved_credentials(access).login == "main"
    assert [account.login for account in transip.saved_accounts(access)] == ["main", "customer"]


def test_entering_a_saved_login_again_replaces_its_key(access):
    transip.save_credentials(access, "main", KEY)
    transip.save_credentials(access, "customer", KEY)
    transip.save_credentials(access, "customer", KEY)
    transip.save_credentials(access, "main", KEY)

    assert [account.login for account in transip.saved_accounts(access)] == ["main", "customer"]
    assert sorted(path.name for path in access.accounts.iterdir()) == ["customer.json", "customer.key"]


def test_forgetting_another_account_leaves_the_first(access):
    transip.save_credentials(access, "main", KEY)
    transip.save_credentials(access, "customer", KEY)

    transip.forget(access, "customer")

    assert [account.login for account in transip.saved_accounts(access)] == ["main"]


def test_forgetting_the_first_login_puts_the_next_in_its_place(access):
    transip.save_credentials(access, "main", KEY)
    transip.save_credentials(access, "customer", KEY)
    transip.save_credentials(access, "shop", KEY)

    transip.forget(access, "main")

    assert transip.saved_credentials(access).login == "customer"
    assert [account.login for account in transip.saved_accounts(access)] == ["customer", "shop"]


def test_forgetting_the_only_login_leaves_none(access):
    transip.save_credentials(access, "main", KEY)

    transip.forget(access, "main")

    assert transip.saved_accounts(access) == [] and transip.accounts(access, read_only=True) is None


def test_a_login_that_is_not_saved_cannot_be_forgotten(access):
    with pytest.raises(CtlError, match="no TransIP login nobody"):
        transip.forget(access, "nobody")


@pytest.mark.parametrize("login", ["../etc/passwd", "", "a b", ".hidden"])
def test_a_login_that_could_not_be_a_file_name_is_refused(access, login):
    with pytest.raises(CtlError, match="isn't a TransIP login"):
        transip.save_credentials(access, login, KEY)


def test_every_saved_login_becomes_a_client(access):
    transip.save_credentials(access, "main", KEY)
    transip.save_credentials(access, "customer", KEY)

    assert transip.accounts(access, read_only=True).logins == ("main", "customer")


# Moving a site: the name still points at the old server, and the DNS move is the last step.

def test_repointing_replaces_the_records_that_point_elsewhere():
    client = FakeClient({"example.nl": [Entry("@", 300, "A", "45.87.2.9"), Entry("@", 300, "AAAA", "2a02:2308::1"),
                                        Entry("@", 3600, "MX", "10 mail.example.nl.")]})

    zone, replaced, added = dnsnames.repoint(client, "example.nl", {ip_address("81.4.127.10")})

    assert zone == "example.nl"
    assert {(entry.type, entry.content) for entry in replaced} == {("A", "45.87.2.9"), ("AAAA", "2a02:2308::1")}
    assert [(entry.name, entry.type, entry.content) for entry in added] == [("@", "A", "81.4.127.10")]
    kept = [entry for entry in client.saved[1] if entry.type == "MX"]
    assert len(kept) == 1, "the other records of the zone stay"
    assert not [entry for entry in client.saved[1] if entry.content == "45.87.2.9"]


def test_repointing_takes_a_cname_away_too():
    client = FakeClient({"example.nl": [Entry("www", 300, "CNAME", "old-host.example.com.")]})

    _, replaced, added = dnsnames.repoint(client, "www.example.nl", {ip_address("81.4.127.10")})

    assert [entry.type for entry in replaced] == ["CNAME"]
    assert [entry.type for entry in added] == ["A"]


def test_repointing_into_a_zone_the_internet_does_not_read_is_refused():
    client = FakeClient({"example.nl": [Entry("@", 300, "A", "45.87.2.9")]},
                        nameservers=("ns1.otherhost.com", "ns2.otherhost.com"))

    with pytest.raises(CtlError, match="doesn't use TransIP's nameservers"):
        dnsnames.repoint(client, "example.nl", {ip_address("81.4.127.10")})
    assert client.saved is None


def test_repointing_notices_a_zone_changed_in_the_meantime():
    client = FakeClient({"example.nl": [Entry("@", 300, "A", "45.87.2.9")]},
                        changed_to=[Entry("@", 300, "TXT", "someone else was here")])

    with pytest.raises(CtlError, match="changed in the meantime"):
        dnsnames.repoint(client, "example.nl", {ip_address("81.4.127.10")})
    assert client.saved is None


def test_only_the_ipv4_address_is_published_unless_that_is_all_there_is():
    """OpenLiteSpeed listens on IPv4 as it comes, and a record nothing answers on costs every visitor a wait."""
    both = {ip_address("81.4.127.10"), ip_address("2a01:7c8:aab1::10")}

    assert dnsnames.publishable_ips(both) == {ip_address("81.4.127.10")}
    assert dnsnames.publishable_ips({ip_address("2a01:7c8:aab1::10")}) == {ip_address("2a01:7c8:aab1::10")}
    assert dnsnames.publishable_ips({ip_address("10.0.0.5")}) == set(), "a private address is no use to anyone"


class CachingResolver:
    """A resolver whose cache still holds the old answer, as this machine's does after a record is changed."""

    def __init__(self, cached, authoritative):
        self.cached, self.authoritative, self.asked = cached, authoritative, []

    def addresses(self, name):
        return set(self.cached.get(name, set()))

    def addresses_at_nameservers(self, name):
        self.asked.append(name)
        return set(self.authoritative.get(name, set()))


def test_a_name_the_cache_still_sends_elsewhere_is_checked_at_the_nameservers():
    """Right after the move the cache holds the old record; the nameservers of the zone decide."""
    resolver = CachingResolver({"example.nl": {ip_address("45.87.2.9")}}, {"example.nl": HERE})

    found = dnsnames.check(resolver, "example.nl", HERE)

    assert found.ready and found.state is State.HERE
    assert resolver.asked == ["example.nl"]


def test_a_name_that_really_points_elsewhere_still_says_so():
    resolver = CachingResolver({"example.nl": {ip_address("45.87.2.9")}}, {"example.nl": {ip_address("45.87.2.9")}})

    found = dnsnames.check(resolver, "example.nl", HERE)

    assert found.state is State.ELSEWHERE and "45.87.2.9" in found.detail


def test_a_name_that_points_here_is_not_asked_about_twice():
    resolver = CachingResolver({"example.nl": HERE}, {})

    assert dnsnames.check(resolver, "example.nl", HERE).ready
    assert resolver.asked == [], "the cache agrees, so the nameservers are left alone"


def test_a_name_with_no_record_in_the_cache_is_checked_at_the_nameservers_too():
    """A record published a moment ago, which the cache remembers as missing."""
    resolver = CachingResolver({}, {"example.nl": HERE})

    assert dnsnames.check(resolver, "example.nl", HERE).ready


def test_a_resolver_that_cant_ask_the_nameservers_is_used_as_it_is():
    class Plain:
        def addresses(self, name):
            return {ip_address("45.87.2.9")}

    assert dnsnames.check(Plain(), "example.nl", HERE).state is State.ELSEWHERE
