"""Who ran into a sending limit (templates/postfwd.cf.j2), and the warning about them.

Postfix logs a line for every recipient postfwd refuses. The text of the refusal tells which limit it was: an
account's, a domain's (all its accounts together), a website's, or that of all websites together.
"""

import json
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .activity import parse_line
from .config import Config

# A sender is warned about when it ran into its limit this recently: the check runs every 10 minutes.
# The warning's text says these three in words.
RECENT = timedelta(hours=1)
# How far back the warning counts the refused recipients.
COUNTED = timedelta(days=1)
# While a sender keeps running into its limit, the warning about it comes again after this.
WARN_AGAIN = timedelta(hours=4)

_REFUSED = re.compile(
    r"NOQUEUE: reject: .*Sending limit reached(?P<scope>[^:]*): (?P<recipients>\d+) recipients per "
    r"(?P<seconds>\d+) seconds.*?; from=<(?P<sender>[^>]*)>(?:.*? helo=<(?P<helo>[^>]*)>)?"
)
# The refusal's text in templates/postfwd.cf.j2, and what the warning calls such a sender.
_SCOPES = {
    "": "account",
    " for your domain": "domain",
    " for this website": "website",
    " for the websites on this server": "websites",
}


@dataclass(frozen=True)
class Hit:
    kind: str  # account, domain, website or websites
    name: str  # the address, the domain, the website's name; "" for all websites together
    refused: int  # recipients, in the last COUNTED
    limit: str  # the last limit it ran into, like "30 recipients an hour"
    last: datetime

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.name}"


def hits(lines: Iterable[str], hostname: str, now: datetime) -> list[Hit]:
    """Everyone the limits refused recipients of in the last COUNTED, most refused first."""
    found: dict[tuple[str, str], Hit] = {}
    for line in lines:
        if "Sending limit reached" not in line:
            continue
        parsed = parse_line(line, now)
        if parsed is None or now - parsed.when > COUNTED:
            continue
        refused = _REFUSED.search(parsed.message)
        if refused is None or refused["scope"] not in _SCOPES:
            continue
        kind = _SCOPES[refused["scope"]]
        name = _name(kind, refused["sender"].lower(), (refused["helo"] or "").lower(), hostname)
        limit = f"{refused['recipients']} recipients {_per(int(refused['seconds']))}"
        before = found.get((kind, name))
        found[(kind, name)] = Hit(kind, name, (before.refused if before else 0) + 1, limit, parsed.when)
    return sorted(found.values(), key=lambda hit: (-hit.refused, hit.key))


def to_warn(found: Sequence[Hit], warned: dict[str, datetime], now: datetime) -> list[Hit]:
    """The ones that ran into their limit recently, and weren't warned about in the last WARN_AGAIN."""
    return [
        hit for hit in found
        if now - hit.last <= RECENT and (hit.key not in warned or now - warned[hit.key] >= WARN_AGAIN)
    ]


def label(hit: Hit) -> str:
    if hit.kind == "account":
        return f"account {hit.name}"
    if hit.kind == "domain":
        return f"domain {hit.name} (all its accounts together)"
    if hit.kind == "website":
        return f"website {hit.name}"
    return "all websites on this server together"


def warning(config: Config, found: Sequence[Hit]) -> tuple[str, str]:
    """The subject and text of the warning mail."""
    labels = [label(hit) for hit in found]
    width = max(len(text) for text in labels)
    count_width = len(str(max(hit.refused for hit in found)))
    lines = [
        f"  {text:<{width}}  {hit.refused:>{count_width}} refused, limit {hit.limit}, last at {hit.last.astimezone():%H:%M}"
        for text, hit in zip(labels, found)
    ]
    names = ", ".join(hit.name or "all websites" for hit in found)
    subject = f"Sending limit reached on {config.hostname}: {names}"
    text = "\n".join([
        f"These ran into their sending limit on {config.hostname} in the last hour. "
        "Postfix told the sender to try the recipients over the limit again later. The number of recipients refused "
        f"in the last day:",
        "",
        *lines,
        "",
        "A person writing mail rarely gets there. Usually it is a mailing or newsletter sent from an ordinary "
        "account, or spam after a password was guessed or a website was broken into.",
        "",
        "On the server, mailctl status ADDRESS shows what an account sent and mailq lists the queue. An account that "
        "really needs more gets its own limits with mailctl limit set ADDRESS --hour NUMBER --day NUMBER.",
        "While a sender keeps running into its limit, this warning about it comes again every 4 hours.",
    ])
    return subject, text + "\n"


def last_warnings(state: Path) -> dict[str, datetime]:
    """When the warning about each sender last went out."""
    try:
        data = json.loads(state.read_text())["warned"]
        return {str(key): datetime.fromtimestamp(float(when), timezone.utc) for key, when in data.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def remember_warnings(warned: dict[str, datetime], now: datetime, state: Path) -> None:
    """Keeps the ones that still hold back a warning; older ones only make the file longer."""
    kept = {key: when.timestamp() for key, when in warned.items() if now - when < WARN_AGAIN}
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"warned": kept, "written": time.strftime("%Y-%m-%d %H:%M:%S")}) + "\n")


def _name(kind: str, sender: str, helo: str, hostname: str) -> str:
    if kind == "account":
        return sender
    if kind == "domain":
        return sender.rpartition("@")[2]
    if kind == "website":
        # site-sendmail greets with SITE.HOSTNAME (sitesendmail.py); a script that talks SMTP itself, with anything.
        return helo.removesuffix(f".{hostname}") if helo else sender
    return ""


def _per(seconds: int) -> str:
    return {3600: "an hour", 86400: "a day"}.get(seconds) or f"per {seconds} seconds"
