"""The commands end to end, against a temporary server: nothing here runs as root or reaches the network."""

import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address

import pytest
from typer.testing import CliRunner

from domainctl import cli, session
from domainctl.core import certificates, layout, sites
from serverctl import acl, dnsnames, serving, users
from domainctl.core.sites import Site
from serverctl import certbot, openlitespeed, system, ui

HERE = {ip_address("81.4.127.10")}


@pytest.fixture
def server(config, tmp_path, monkeypatch):
    """A server domainctl can work on: no root, no restarts, no certbot, no DNS, no useradd."""
    settings = tmp_path / "config.json"
    settings.write_text(json.dumps({key: str(value) for key, value in asdict(config).items()}))
    monkeypatch.setenv("DOMAINCTL_CONFIG", str(settings))
    monkeypatch.setattr(system, "require_root", lambda tool: None)
    monkeypatch.setattr(openlitespeed, "restart", lambda root: None)
    monkeypatch.setattr(system, "server_ips", lambda: HERE)
    monkeypatch.setattr(session.Session, "resolver", property(lambda self: _Resolver()))
    monkeypatch.setattr(acl, "read", lambda path: {})
    monkeypatch.setattr(acl, "apply", lambda path, entries: True)
    monkeypatch.setattr(layout, "_own", lambda path, user: None)
    monkeypatch.setattr(users, "exists", lambda name: False)
    monkeypatch.setattr(users, "create", lambda name, home, shell: home.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(serving, "wait_until_served", lambda docroot, name, addresses, timeout=0: [])
    return config


class _Resolver:
    answers = {"example.nl": HERE, "www.example.nl": HERE}

    def addresses(self, name):
        return set(self.answers.get(name, set()))

    def txt(self, name): return []
    def mx(self, name): return []
    def srv(self, name): return []
    def ptr(self, address): return []


def run(*args):
    result = CliRunner().invoke(cli.app, list(args))
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result


def certificate(config, user, names, days=60):
    """A certbot-shaped certificate directory, so the commands find one without running certbot."""
    live = config.letsencrypt_dir / "live" / user
    live.mkdir(parents=True, exist_ok=True)
    (live / "fullchain.pem").write_text("certificate")
    (live / "privkey.pem").write_text("key")
    return certbot.Certificate(tuple(names), datetime.now(UTC) + timedelta(days=days))


def test_list_says_so_when_there_are_no_sites(server):
    result = run("list")
    assert result.exit_code == 0
    assert "no sites on this server yet" in result.output


def test_add_sets_a_site_up_and_gets_a_certificate(server, monkeypatch):
    obtained = []
    monkeypatch.setattr(certbot, "obtain",
                        lambda *args, **kwargs: obtained.append((args[2], tuple(args[4]), kwargs.get("dry_run"))))
    result = run("add", "example.nl")
    assert result.exit_code == 0, result.output
    assert sites.list_sites(server) == [Site("example", "example.nl", ("www.example.nl",))]
    assert server.docroot_of("example").is_dir() and server.logs_of("example").is_dir()
    assert [name for _, name, _ in obtained] == [("example.nl", "www.example.nl")] * 2
    assert "https://example.nl is live" in result.output


def test_add_leaves_www_out_when_it_does_not_point_here(server, monkeypatch):
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": HERE})
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    result = run("add", "example.nl", "--no-dns")
    assert result.exit_code == 0, result.output
    assert sites.find(server, "example").aliases == ()
    assert "www.example.nl has no A or AAAA record" in result.output


def test_add_makes_the_user_and_directories_before_the_domain_points_here(server, monkeypatch):
    """A site is moved by putting its files here first and moving the domain afterwards."""
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})

    result = run("add", "example.nl", "--no-dns")

    assert result.exit_code == 0, result.output
    assert "isn't this server" in result.output and "no certificate from it yet" in result.output
    assert f"Put the site's files in {server.docroot_of('example')}" in result.output
    assert server.docroot_of("example").is_dir() and server.logs_of("example").is_dir()
    # The whole site is here, not a Linux user and some directories nothing knows about: nothing can reach it
    # over that name until the DNS moves, so the certificate it is served with is one signed here.
    assert sites.list_sites(server) == [Site("example", "example.nl")]
    assert certbot.made_here(server.letsencrypt_dir, "example")
    assert "no browser trusts" in result.output


def test_add_finishes_the_site_once_the_domain_points_here(server, monkeypatch):
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})
    run("add", "example.nl", "--no-dns")
    monkeypatch.setattr(users, "exists", lambda name: name == "example")  # the user it made itself
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": HERE, "www.example.nl": HERE})
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)

    result = run("add", "example.nl", "--no-dns")

    assert result.exit_code == 0, result.output
    assert sites.list_sites(server) == [Site("example", "example.nl", ("www.example.nl",))]


def test_a_failed_certbot_leaves_the_site_up_over_http(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", _fails)
    result = run("add", "example.nl")
    assert result.exit_code == 0, result.output
    assert sites.find(server, "example") is not None
    assert "The site is up over HTTP" in result.output


def test_add_can_be_run_again_to_finish_what_failed(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", _fails)
    run("add", "example.nl")
    obtained = []
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: obtained.append(args[2]))
    result = run("add", "example.nl")
    assert result.exit_code == 0, result.output
    assert obtained == ["example", "example"]


def test_add_does_nothing_when_the_certificate_already_covers_everything(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    run("add", "example.nl")
    found = certificate(server, "example", ("example.nl", "www.example.nl"))
    monkeypatch.setattr(certbot, "read", lambda path: found)
    monkeypatch.setattr(certbot, "obtain", _fails)
    result = run("add", "example.nl")
    assert result.exit_code == 0, result.output
    assert "already covers" in result.output


def test_add_refuses_a_domain_another_site_already_serves(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    run("add", "example.nl")
    result = run("add", "example.nl", "--user", "second")
    assert result.exit_code == 1
    assert "already served by the site example" in result.output


def test_list_shows_the_domain_and_the_certificate(server, monkeypatch):
    sites.save(server, Site("example", "example.nl", ("www.example.nl",)))
    found = certificate(server, "example", ("example.nl", "www.example.nl"))
    monkeypatch.setattr(certbot, "read", lambda path: found)
    result = run("list")
    assert result.exit_code == 0, result.output
    assert "example.nl" in result.output and "until" in result.output


def test_list_says_a_site_has_no_certificate_yet(server):
    sites.save(server, Site("example", "example.nl"))
    assert "none" in run("list").output


def test_state_says_absent_when_nothing_of_the_site_is_here(server):
    result = run("state", "example")
    assert result.exit_code == 0, result.output
    assert result.output.split() == ["absent"]


def test_state_says_made_for_a_site_with_its_directories_and_no_virtual_host(server, monkeypatch):
    """What a migration needs to know. add writes the virtual host now, so this is a site from an older
    version, or one whose virtual host could not be written."""
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})
    run("add", "example.nl", "--no-dns")
    monkeypatch.setattr(users, "exists", lambda name: name == "example")
    sites.remove(server, "example")

    assert sites.list_sites(server) == []
    assert run("state", "example").output.split() == ["made"]


def test_state_says_served_once_the_site_has_a_virtual_host(server, monkeypatch):
    sites.save(server, Site("example", "example.nl"))
    monkeypatch.setattr(users, "exists", lambda name: name == "example")
    assert run("state", "example").output.split() == ["served"]


def test_state_says_absent_for_a_user_that_is_not_a_site_of_this_server(server, monkeypatch):
    """A Linux user that domainctl did not make a site for is not a site: its home has none of the directories."""
    monkeypatch.setattr(users, "exists", lambda name: name == "example")
    server.home("example").mkdir()
    assert run("state", "example").output.split() == ["absent"]


def test_state_refuses_a_name_that_is_not_a_user_name(server):
    result = run("state", "Not A User")
    assert result.exit_code == 1 and "made" not in result.output


def test_check_reports_a_site_without_a_certificate(server):
    sites.save(server, Site("example", "example.nl"))
    result = run("check")
    assert result.exit_code == 0, result.output
    assert "points to this server" in result.output
    assert "There is no certificate" in result.output


def test_check_reports_an_expired_certificate(server, monkeypatch):
    sites.save(server, Site("example", "example.nl"))
    found = certificate(server, "example", ("example.nl",), days=-1)
    monkeypatch.setattr(certbot, "read", lambda path: found)
    result = run("check")
    assert "expired" in result.output and "certbot renew" in result.output


def test_check_reports_a_name_that_stopped_pointing_here(server, monkeypatch):
    sites.save(server, Site("example", "example.nl"))
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})
    assert "isn't this server" in run("check").output


def test_sync_adds_the_template_block_and_reports_the_change(server):
    result = run("sync")
    assert result.exit_code == 0, result.output
    assert "Changed the web sites" in result.output
    assert run("sync").output.strip().endswith("Nothing changed.")


def test_sync_switches_a_redirect_that_was_left_off_back_on(server):
    from domainctl.core import template
    template.set_redirect(server, False)
    result = run("sync")
    assert "it is on again" in result.output
    assert template.redirect_is_on(template.read(server))


def test_sync_still_works_on_a_server_whose_listeners_are_not_set_up(server):
    path = server.ols_root / "conf" / "httpd_config.conf"
    path.write_text(path.read_text().replace("*:80", "*:8080"))
    result = run("sync")
    assert result.exit_code == 0, result.output
    assert "no HTTP listener" in result.output


def test_delete_removes_the_site_but_keeps_the_files(server, monkeypatch):
    sites.save(server, Site("example", "example.nl"))
    server.docroot_of("example").mkdir(parents=True)
    monkeypatch.setattr(certificates, "delete", lambda config, user: True)
    result = run("delete", "example", "--yes")
    assert result.exit_code == 0, result.output
    assert sites.list_sites(server) == []
    assert server.docroot_of("example").is_dir()
    assert "still there" in result.output


def test_delete_takes_the_domain_as_well(server, monkeypatch):
    sites.save(server, Site("example", "example.nl"))
    monkeypatch.setattr(certificates, "delete", lambda config, user: False)
    result = run("delete", "example.nl", "--yes")
    assert result.exit_code == 0, result.output
    assert sites.list_sites(server) == []


def _leftover(server, monkeypatch, name):
    """A user and its directories with no site for them: what add leaves when it stops at the DNS."""
    server.docroot_of(name).mkdir(parents=True)
    server.logs_of(name).mkdir(parents=True)
    monkeypatch.setattr(users, "exists", lambda user: user == name)
    deleted = []
    monkeypatch.setattr(users, "delete", lambda user, remove_home: deleted.append((user, remove_home)))
    return deleted


def test_delete_removes_the_user_of_a_site_that_stopped_before_its_virtual_host(server, monkeypatch):
    """add stopped at the DNS question: the user and its directories are all there is, so they go."""
    deleted = _leftover(server, monkeypatch, "example")
    result = run("delete", "example.nl", "--yes")
    assert result.exit_code == 0, result.output
    assert deleted == [("example", True)]


def test_delete_purge_of_a_site_that_stopped_before_its_virtual_host_does_the_same(server, monkeypatch):
    deleted = _leftover(server, monkeypatch, "example")
    result = run("delete", "example.nl", "--purge", "--yes")
    assert result.exit_code == 0, result.output
    assert deleted == [("example", True)]


def test_the_purge_delete_suggests_works(server, monkeypatch):
    deleted = _leftover(server, monkeypatch, "example")
    sites.save(server, Site("example", "example.nl"))
    monkeypatch.setattr(certificates, "delete", lambda config, user: False)
    assert "domainctl delete example --purge" in run("delete", "example", "--yes").output
    result = run("delete", "example", "--purge", "--yes")
    assert result.exit_code == 0, result.output
    assert deleted == [("example", True)]


def test_delete_leaves_a_site_alone_whose_name_another_domain_would_get(server, monkeypatch):
    """example.com would get the user example, but that is the site for example.nl."""
    deleted = _leftover(server, monkeypatch, "example")
    sites.save(server, Site("example", "example.nl"))
    result = run("delete", "example.com", "--purge", "--yes")
    assert result.exit_code == 1
    assert "no site example.com" in result.output
    assert deleted == [] and sites.list_sites(server) != []


def test_delete_says_which_sites_there_are_when_the_name_is_wrong(server):
    sites.save(server, Site("example", "example.nl"))
    result = run("delete", "typo", "--yes")
    assert result.exit_code == 1
    assert "no site typo" in result.output and "example" in result.output


def test_publishing_a_missing_record_is_offered_and_then_waited_for(server, monkeypatch):
    """The whole path: no record, publish at TransIP, wait for the nameservers, then certbot."""
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": HERE})
    published = []

    def publish(client, name, ips):
        published.append(name)
        _Resolver.answers = {**_Resolver.answers, name: HERE}
        return "example.nl", ()

    monkeypatch.setattr(dnsnames, "publish", publish)
    monkeypatch.setattr("domainctl.commands.dns.client", lambda session, read_only: object())
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    result = run("add", "example.nl", "--yes")
    assert result.exit_code == 0, result.output
    assert published == ["www.example.nl"]
    assert sites.find(server, "example").aliases == ("www.example.nl",)


def _fails(*args, **kwargs):
    from serverctl.errors import CtlError
    raise CtlError("Let's Encrypt refused it.")


def test_a_domain_that_still_points_at_the_old_server_is_offered_the_move(server, monkeypatch):
    """The DNS move of a site: it asks first, since it takes the old site off the internet."""
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")},
                                               "www.example.nl": {ip_address("45.87.2.9")}})
    moved = []

    def repoint(client, name, ips):
        moved.append(name)
        _Resolver.answers = {**_Resolver.answers, name: HERE}
        return "example.nl", (), ()

    monkeypatch.setattr(dnsnames, "repoint", repoint)
    monkeypatch.setattr("domainctl.commands.dns.client", lambda session, read_only: object())
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)

    result = run("add", "example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert moved == ["example.nl", "www.example.nl"]
    assert sites.find(server, "example").aliases == ("www.example.nl",)
    assert "https://example.nl is live" in result.output


def test_without_yes_and_without_a_terminal_the_move_is_only_named(server, monkeypatch):
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})
    monkeypatch.setattr(dnsnames, "repoint", _fails)

    result = run("add", "example.nl")

    assert result.exit_code == 0, result.output
    assert "Add --yes to move it at TransIP without being asked." in result.output
    assert "no certificate from it yet" in result.output
    assert server.docroot_of("example").is_dir(), "the directories are made all the same"
    assert sites.list_sites(server) == [Site("example", "example.nl")]


def test_repair_finishes_a_site_and_takes_its_name_as_well(server, monkeypatch):
    """The command people look for when something is missing; add is for making one."""
    obtained = []
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: obtained.append(args[2]))
    run("add", "example.nl", "--no-dns")

    result = run("repair", "example", "--no-dns")

    assert result.exit_code == 0, result.output
    assert set(obtained) == {"example"} and obtained, "the site's name was understood as its domain"
    assert "https://example.nl is live" in result.output


def test_what_is_missing_says_to_repair_it(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", _fails)
    run("add", "example.nl", "--no-dns")

    assert "domainctl repair example.nl" in run("add", "example.nl", "--no-dns").output
    assert "domainctl repair example.nl" in run("check").output


def test_doctor_is_what_check_used_to_be(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    run("add", "example.nl", "--no-dns")

    assert "example.nl points to this server" in run("doctor").output
    assert run("check").output == run("doctor").output, "the old name still works"
    assert "check" not in run("--help").output.split("Commands")[1], "and isn't offered any more"


def test_dns_publish_points_a_domain_here_without_setting_the_site_up(server, monkeypatch):
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")},
                                               "www.example.nl": {ip_address("45.87.2.9")}})
    moved = []

    def repoint(client, name, ips):
        moved.append(name)
        _Resolver.answers = {**_Resolver.answers, name: HERE}
        return "example.nl", (), ()

    monkeypatch.setattr(dnsnames, "repoint", repoint)
    monkeypatch.setattr("domainctl.commands.dns.client", lambda session, read_only: object())

    result = run("dns", "publish", "example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert moved == ["example.nl", "www.example.nl"]
    assert "Finish the site with: domainctl repair example.nl" in result.output
    assert sites.list_sites(server) == [], "it only touches the DNS"


def test_list_shows_a_site_that_has_its_directories_and_no_virtual_host(server, monkeypatch):
    """A site from an older version, or one whose virtual host could not be written: on the server and in no
    list, until this line."""
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})
    run("add", "example.nl", "--no-dns")
    sites.remove(server, "example")
    assert sites.list_sites(server) == []

    result = run("list")

    assert result.exit_code == 0, result.output
    assert "example" in result.output and "waiting for the DNS" in result.output
    assert "domainctl add DOMAIN" in result.output


def test_the_transip_login_is_asked_for_before_the_spinner_starts(server, monkeypatch):
    """A question underneath a spinner is one nobody can see: on a server with no TransIP key it looked like
    the tool had hung, while it was waiting for a login to be typed."""
    from domainctl.commands import dns as dns_commands
    from serverctl.errors import CtlError as _CtlError

    spinning = []

    class _Status:
        def __enter__(self):
            spinning.append(True)
            return self

        def __exit__(self, *rest):
            spinning.pop()
            return False

    monkeypatch.setattr(ui.console, "status", lambda *args, **kwargs: _Status())
    asked_while = []

    def fake_client(session, read_only):
        asked_while.append(list(spinning))
        raise _CtlError("There is no TransIP login and key on this server yet.")

    monkeypatch.setattr(dns_commands, "client", fake_client)
    monkeypatch.setattr(_Resolver, "answers", {"example.nl": {ip_address("45.87.2.9")}})

    run("add", "example.nl", "--yes")

    # Once per name that has no record yet, which is what matters: not one of them underneath a spinner.
    assert asked_while and not any(asked_while), "the login was asked for underneath a spinner"


def test_add_with_a_web_root_of_its_own_serves_the_site_from_there(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)

    result = run("add", "example.nl", "--webroot", "public_html/www/public")

    assert result.exit_code == 0, result.output
    assert sites.list_sites(server) == [Site("example", "example.nl", ("www.example.nl",), "public_html/www/public")]
    assert (server.home("example") / "public_html" / "www" / "public").is_dir()
    assert "by a virtual host of its own" in result.output
    assert openlitespeed.maps(sites.read(server), "http") == {"example": ["example.nl", "www.example.nl"]}


def test_the_whole_path_may_be_given_as_the_web_root(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)

    run("add", "example.nl", "--webroot", str(server.home("example") / "public_html/www/public"))

    assert sites.find(server, "example").webroot == "public_html/www/public"


def test_a_web_root_outside_the_home_directory_is_refused(server):
    result = run("add", "example.nl", "--webroot", "../../etc")

    assert result.exit_code == 1
    assert "inside" in result.output


def test_repair_keeps_the_web_root_the_site_has(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    run("add", "example.nl", "--webroot", "public_html/www/public")

    result = run("repair", "example.nl")

    assert result.exit_code == 0, result.output
    assert sites.find(server, "example").webroot == "public_html/www/public"


def test_repair_puts_a_site_back_in_the_template_when_it_is_given_the_usual_web_root(server, monkeypatch):
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    run("add", "example.nl", "--webroot", "public_html/www/public")

    result = run("repair", "example.nl", "--webroot", "public_html/www")

    assert result.exit_code == 0, result.output
    assert sites.find(server, "example").webroot == ""
    assert openlitespeed.members(sites.read(server), "webhosting") == ["example"]


def test_add_with_no_www_leaves_www_out_of_the_site_and_the_certificate(server, monkeypatch):
    obtained = []
    monkeypatch.setattr(certbot, "obtain",
                        lambda *args, **kwargs: obtained.append((tuple(args[4]), kwargs.get("force"))))

    result = run("add", "example.nl", "--no-www")

    assert result.exit_code == 0, result.output
    assert sites.find(server, "example").aliases == ()
    assert obtained == [(("example.nl",), False)] * 2
    assert "www.example.nl is left out, as asked" in result.output


def test_repair_with_no_www_asks_for_a_certificate_without_it(server, monkeypatch):
    """The name stays in the certificate otherwise, and certbot proves every name in it: the next renewal, two
    months on, would fail for a site nobody is watching."""
    monkeypatch.setattr(certbot, "obtain", lambda *args, **kwargs: None)
    run("add", "example.nl")
    found = certificate(server, "example", ("example.nl", "www.example.nl"))
    monkeypatch.setattr(certbot, "read", lambda path: found)
    obtained = []
    monkeypatch.setattr(certbot, "obtain",
                        lambda *args, **kwargs: obtained.append((tuple(args[4]), kwargs.get("force"))))

    result = run("repair", "example.nl", "--no-www")

    assert result.exit_code == 0, result.output
    assert sites.find(server, "example").aliases == ()
    assert obtained == [(("example.nl",), True)] * 2
    assert "doesn't serve any more" in result.output


def test_doctor_says_where_a_site_with_its_own_web_root_is_served_from(server, monkeypatch):
    sites.save(server, Site("app", "app.example.nl", (), "public_html/www/public"))
    found = certificate(server, "app", ("app.example.nl",))
    monkeypatch.setattr(certbot, "read", lambda path: found)

    result = run("doctor", "app")

    assert result.exit_code == 0, result.output
    assert "public_html/www/public" in result.output and "virtual host of its own" in result.output


def test_delete_takes_the_virtual_host_of_a_site_that_has_one(server, monkeypatch):
    monkeypatch.setattr(certbot, "delete", lambda directory, name: True)
    sites.save(server, Site("app", "app.example.nl", (), "public_html/www/public"))

    result = run("delete", "app", "--yes")

    assert result.exit_code == 0, result.output
    assert sites.list_sites(server) == []
    assert openlitespeed.virtual_hosts(sites.read(server)) == {}


# TransIP logins: one per account a domain can be in.

KEY = "-----BEGIN PRIVATE KEY-----\nMIIBVAIBADANBgkqhkiG9w0BAQEFAASCAT4wggE6AgEAAkEA\n-----END PRIVATE KEY-----\n"


@pytest.fixture
def logins(server, tmp_path, monkeypatch):
    """Two TransIP logins saved in a temporary place, with TransIP accepting every key."""
    import os
    from pathlib import Path

    from serverctl import transip

    directory = tmp_path / "transip"
    path = Path(os.environ["DOMAINCTL_CONFIG"])
    settings = json.loads(path.read_text())
    settings.update(transip_settings=str(directory / "transip.json"), transip_key=str(directory / "transip.key"))
    path.write_text(json.dumps(settings))
    monkeypatch.setattr(system, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(transip, "_accepted", lambda credentials, access, send: credentials)
    access = transip.Access(directory / "transip.json", directory / "transip.key", server.hostname, "domainctl")
    for login in ("main", "customer"):
        transip.save_credentials(access, login, KEY)
    return access


def test_the_logins_are_listed_with_what_transip_says_of_each(logins, monkeypatch):
    from serverctl import transip

    def check(client):
        if client.login == "customer":
            raise transip.LoginRefused("TransIP refused to log in as customer: Signature invalid")

    monkeypatch.setattr(transip.Client, "check", check)

    result = run("dns", "accounts")

    assert result.exit_code == 0, result.output
    assert "main" in result.output and "accepts it" in result.output
    assert "Signature invalid" in result.output


def test_another_accounts_login_is_added_next_to_the_first(logins):
    from serverctl import transip

    result = CliRunner().invoke(cli.app, ["dns", "credentials", "--login", "shop", "--key-stdin"], input=KEY)

    assert result.exit_code == 0, result.output
    assert "domains in the account shop" in result.output
    assert [account.login for account in transip.saved_accounts(logins)] == ["main", "customer", "shop"]


def test_a_login_is_forgotten(logins):
    from serverctl import transip

    result = run("dns", "forget", "customer", "--yes")

    assert result.exit_code == 0, result.output
    assert [account.login for account in transip.saved_accounts(logins)] == ["main"]


def test_a_login_that_is_not_there_is_not_forgotten(logins):
    result = run("dns", "forget", "nobody", "--yes")

    assert result.exit_code != 0
    assert "no TransIP login nobody" in result.output
