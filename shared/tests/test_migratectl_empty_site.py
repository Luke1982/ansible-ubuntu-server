"""A site that was set up on the new server by hand before it was moved is there, but empty: it is still to be
moved, not done."""

from migrate import migratectl

from test_migratectl import lists, site  # noqa: F401 - the fixture and the helper of the status tests


def _web_root(tmp_path, monkeypatch, *files):
    monkeypatch.setattr(migratectl, "HOMES", str(tmp_path))
    docroot = tmp_path / "example" / "public_html" / "www"
    (docroot / ".well-known" / "acme-challenge").mkdir(parents=True)
    (docroot / "index.html").write_text("<p>This site is set up and waiting for its files.</p>\n"
                                        "<!-- put here by domainctl; it goes when the site's own files arrive -->\n")
    for name in files:
        (docroot / name).write_text("<?php // the site")
    return docroot


def test_a_site_with_only_domainctls_placeholder_is_still_to_move(lists, tmp_path, monkeypatch):
    _web_root(tmp_path, monkeypatch)
    answer = site("example.nl", "example")
    assert answer["state"] == "new" and "empty" in answer["detail"]


def test_a_site_with_files_of_its_own_is_there(lists, tmp_path, monkeypatch):
    _web_root(tmp_path, monkeypatch, "index.php")
    assert site("example.nl", "example")["state"] == "exists"
