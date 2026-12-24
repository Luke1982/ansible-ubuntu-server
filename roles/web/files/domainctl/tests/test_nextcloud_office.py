"""Nextcloud Office and the Collabora on the same server: Collabora lets each Nextcloud domainctl keeps in, and
Nextcloud Office opens its documents there."""

import json
from dataclasses import asdict, replace
from ipaddress import ip_address

import pytest

from domainctl.core import collabora
from serverctl import system
from test_nextcloud_cli import (  # noqa: F401 - the fixtures of the Nextcloud tests
    HERE, _Resolver, made, occ, run, scw, server,
)

COOLWSD = """<!-- The settings of coolwsd, with a comment at the top. -->
<config>
\t<server_name type="string">office.example.nl</server_name>
\t<storage desc="Backend storage">
\t\t<filesystem allow="false"/>
\t\t<wopi allow="true" desc="Allow/deny wopi storage.">
\t\t\t<alias_groups desc="The WOPI hosts that may connect." mode="groups">
\t\t\t\t<!-- <group><host allow="true">https://cloud.example.com:443</host></group> -->
\t\t\t\t<group>
\t\t\t\t\t<host allow="true">https://nc\\.example\\.org:443</host>
\t\t\t\t</group>
\t\t\t</alias_groups>
\t\t</wopi>
\t</storage>
</config>
"""


@pytest.fixture
def office(server, tmp_path, monkeypatch):
    """The server, with Collabora on it at office.example.nl."""
    settings = tmp_path / "coolwsd.xml"
    settings.write_text(COOLWSD)
    restarts = []
    monkeypatch.setattr(collabora.shutil, "which", lambda name: "/usr/bin/coolwsd")
    monkeypatch.setattr(collabora, "restart", lambda config: restarts.append(config.coolwsd_service))
    monkeypatch.setattr(system, "server_ips", lambda: {ip_address("81.4.127.10")})
    config = replace(server, office_host="office.example.nl", coolwsd_config=settings)
    # Every command reads the server's settings from this file, as it does on a real server.
    (tmp_path / "office.json").write_text(json.dumps({key: str(value) for key, value in asdict(config).items()}))
    monkeypatch.setenv("DOMAINCTL_CONFIG", str(tmp_path / "office.json"))
    return config, settings, restarts


def test_collabora_lets_in_a_new_name_and_keeps_what_was_there(tmp_path, office):
    config, settings, _ = office
    assert collabora.allow(config, "cloud.example.nl") is True
    text = settings.read_text()
    assert text.startswith("<!-- The settings of coolwsd")
    assert "https://nc\\.example\\.org:443" in text and "cloud.example.com" in text
    assert collabora.allowed(collabora.read(settings)) == ["https://nc\\.example\\.org:443",
                                                          "https://cloud\\.example\\.nl:443"]
    assert collabora.allow(config, "cloud.example.nl") is False


def test_collabora_takes_out_only_the_name_it_is_told(office):
    config, settings, _ = office
    collabora.allow(config, "cloud.example.nl")
    assert collabora.disallow(config, "cloud.example.nl") is True
    assert collabora.allowed(collabora.read(settings)) == ["https://nc\\.example\\.org:443"]
    assert collabora.disallow(config, "cloud.example.nl") is False


def test_a_new_nextcloud_has_no_office_until_it_is_given_it(office, occ):
    config, _, restarts = office
    result = run("nextcloud", "add", "cloud.example.nl")
    assert result.exit_code == 0, result.output
    assert "richdocuments" not in occ.apps and not collabora.lets_in(config, "cloud.example.nl") and restarts == []


def test_office_gives_a_nextcloud_office_in_collabora(office, occ):
    config, _, restarts = office
    run("nextcloud", "add", "cloud.example.nl")
    occ.calls.clear()

    result = run("nextcloud", "office", "cloud.example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert occ.apps["richdocuments"] == "enabled" and occ.ran("app:install")
    assert occ.app_settings["richdocuments"] == {
        "wopi_url": "https://office.example.nl", "public_wopi_url": "https://office.example.nl",
        "wopi_allowlist": "81.4.127.10,127.0.0.1"}
    commands = [call[0] for call in occ.calls]
    assert commands.index("db:add-missing-indices") > commands.index("app:install")
    assert occ.ran("richdocuments:activate-config")
    assert collabora.lets_in(config, "cloud.example.nl") and restarts == ["coolwsd"]


def test_add_again_keeps_office_right_and_restarts_nothing(office, occ):
    _, _, restarts = office
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "office", "cloud.example.nl", "--yes")
    occ.app_settings["richdocuments"]["wopi_url"] = "https://elsewhere.example.nl"
    occ.calls.clear()

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    assert occ.app_settings["richdocuments"]["wopi_url"] == "https://office.example.nl"
    assert restarts == ["coolwsd"]


def test_office_off_takes_it_away_again(office, occ):
    config, _, restarts = office
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "office", "cloud.example.nl", "--yes")

    result = run("nextcloud", "office", "cloud.example.nl", "--off", "--yes")

    assert result.exit_code == 0, result.output
    assert not collabora.lets_in(config, "cloud.example.nl") and occ.apps["richdocuments"] == "disabled"
    assert restarts == ["coolwsd", "coolwsd"]


def test_delete_takes_the_nextcloud_out_of_collabora(office):
    config, _, restarts = office
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "office", "cloud.example.nl", "--yes")

    result = run("nextcloud", "delete", "cloud.example.nl", "--yes")

    assert result.exit_code == 0, result.output
    assert not collabora.lets_in(config, "cloud.example.nl") and restarts == ["coolwsd", "coolwsd"]


def test_office_on_a_server_without_collabora_says_how_to_get_one(server):
    run("nextcloud", "add", "cloud.example.nl")
    result = run("nextcloud", "office", "cloud.example.nl", "--yes")
    assert result.exit_code == 1 and "nextcloud_office_host" in result.output


def test_without_collabora_nothing_is_connected(server, occ):
    result = run("nextcloud", "add", "cloud.example.nl")
    assert result.exit_code == 0, result.output
    assert "richdocuments" not in occ.apps


def test_the_built_in_code_server_is_removed(office, occ):
    occ.apps.update(richdocuments="enabled", richdocumentscode="enabled")

    result = run("nextcloud", "add", "cloud.example.nl")

    assert result.exit_code == 0, result.output
    assert "richdocumentscode" not in occ.apps and not occ.ran("app:install")
    assert "Removed Collabora's built-in CODE server" in " ".join(result.output.split())


def test_the_built_in_code_server_is_removed_without_collabora_too(server, occ):
    occ.apps["richdocumentscode"] = "disabled"
    result = run("nextcloud", "add", "cloud.example.nl")
    assert result.exit_code == 0, result.output
    assert "richdocumentscode" not in occ.apps


def test_the_virtual_host_never_lets_the_built_in_code_server_run(server):
    from domainctl.core import nchosting
    from domainctl.core.nchosting import Nextcloud

    text = nchosting.settings(server, Nextcloud("cloudexample", "cloud.example.nl"), True)
    block = text.split("context /custom_apps/richdocumentscode/  {", 1)[1].split("}", 1)[0]
    assert "allowBrowse             0" in block and "{{" not in text
    assert "context /custom_apps/richdocumentscode_arm64/  {" in text


def test_doctor_says_when_the_built_in_code_server_came_back(server, occ):
    run("nextcloud", "add", "cloud.example.nl")
    occ.apps["richdocumentscode"] = "enabled"
    result = run("nextcloud", "doctor", "cloud.example.nl")
    assert "built-in CODE server is installed" in " ".join(result.output.split())


def test_list_as_json_says_which_have_office(office, monkeypatch):
    monkeypatch.setitem(_Resolver.answers, "files.example.nl", HERE)
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "add", "files.example.nl")
    run("nextcloud", "office", "cloud.example.nl", "--yes")

    result = run("nextcloud", "list", "--json")

    cloud, files = json.loads(result.stdout)
    assert (cloud["domain"], cloud["office"]) == ("cloud.example.nl", True)
    assert (files["domain"], files["office"]) == ("files.example.nl", False)
    assert set(cloud) == {"name", "domain", "version", "certificate", "office"} and cloud["version"]


def test_list_as_json_on_a_server_without_collabora(server):
    run("nextcloud", "add", "cloud.example.nl")
    assert json.loads(run("nextcloud", "list", "--json").stdout)[0]["office"] is None


def test_doctor_as_json(office, monkeypatch):
    monkeypatch.setitem(_Resolver.answers, "files.example.nl", HERE)
    run("nextcloud", "add", "cloud.example.nl")
    run("nextcloud", "add", "files.example.nl")

    checks = json.loads(run("nextcloud", "doctor", "cloud.example.nl", "--json").stdout)

    assert {each["nextcloud"] for each in checks} == {"cloud.example.nl"}
    assert all(set(each) == {"nextcloud", "name", "status", "detail"} for each in checks) and len(checks) > 3
