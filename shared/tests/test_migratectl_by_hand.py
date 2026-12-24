"""migratectl typed at a terminal: it says what it is and stops, instead of waiting for JSON."""

import io
import json
import os
import subprocess
import sys
import types

import pytest

from migrate import migratectl

SCRIPT = os.path.join(os.path.dirname(migratectl.__file__), "migratectl.py")


class _Terminal(io.BytesIO):
    def isatty(self):
        return True


def test_typed_at_a_terminal_it_says_what_it_is_and_stops(capsys, monkeypatch):
    monkeypatch.setattr(migratectl.sys, "stdin", types.SimpleNamespace(buffer=_Terminal(), isatty=lambda: True))
    with pytest.raises(SystemExit) as stopped:
        migratectl.main()
    assert stopped.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""  # standard output stays for JSON only
    assert "python3 migrate.py" in captured.err and "old server" in captured.err


def test_from_a_pipe_it_still_answers(capsys, monkeypatch):
    stdin = types.SimpleNamespace(buffer=io.BytesIO(b'{"request": "dance"}\n'), isatty=lambda: False)
    monkeypatch.setattr(migratectl.sys, "stdin", stdin)
    migratectl.main()
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_a_closed_or_odd_stdin_counts_as_no_terminal():
    assert migratectl._typed_by_hand(types.SimpleNamespace()) is False

    def closed():
        raise ValueError("I/O operation on closed file")

    assert migratectl._typed_by_hand(types.SimpleNamespace(isatty=closed)) is False


@pytest.mark.skipif(not hasattr(os, "openpty"), reason="needs a pseudo-terminal")
def test_the_real_command_at_a_terminal_ends_at_once_without_a_traceback():
    leader, follower = os.openpty()
    try:
        done = subprocess.run([sys.executable, SCRIPT], stdin=follower, capture_output=True, text=True, timeout=10)
    finally:
        os.close(leader)
        os.close(follower)
    assert done.returncode == 2
    assert "Traceback" not in done.stderr and "migrate.py" in done.stderr


def test_the_real_command_from_a_pipe_answers_hello():
    done = subprocess.run([sys.executable, SCRIPT], input='{"request": "hello"}\n', capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0
    assert json.loads(done.stdout)["ok"] is True
