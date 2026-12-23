"""TransIP's REST API (https://api.transip.nl/rest/docs.html): a domain's DNS entries and nameservers, and the
login and key mailctl uses for it."""

import base64
import http.client
import json
import os
import re
import secrets
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace
from ipaddress import ip_address
from pathlib import Path

import dns.exception
import dns.message
import dns.query
import dns.rdatatype
import dns.resolver

from . import system
from .config import Config
from .errors import MailctlError
from .zone import Entry

API = "https://api.transip.nl/v6"
TIMEOUT = 30  # seconds
# TransIP answers 409 while it's still saving the previous change to a zone. Reading is tried again; saving isn't,
# since the zone mailctl would save was read before that change.
BUSY_RETRIES = 3
BUSY_WAIT = 2  # seconds
_NAMESERVER_DOMAINS = ("transip.net", "transip.nl", "transip.eu")
_ENTER_AGAIN = "Enter the login and key again with: mailctl dns credentials"
_REFUSED_HINT = ("Check the login and the key, and that this server's addresses are on the API whitelist in TransIP's "
                 f"control panel. {_ENTER_AGAIN}")
_PEM = re.compile(r"-----BEGIN ((?:RSA )?PRIVATE KEY)-----(.*?)-----END \1-----", re.DOTALL)
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

# (method, url, headers, body) -> (HTTP status, response body)
Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]


@dataclass(frozen=True)
class Credentials:
    login: str
    key: Path
    # Tokens that work from any address, for a key made without "only accept IP addresses from the whitelist".
    global_key: bool = False

    @property
    def settings(self) -> Path:
        """The file next to the key that holds the login."""
        return self.key.with_suffix(".json")


class NotInAccount(MailctlError):
    """The domain isn't in the TransIP account."""


class LoginRefused(MailctlError):
    """TransIP refused the login and key."""


def saved_credentials(config: Config) -> Credentials | None:
    """The first login and key saved on this server, or None before one is entered."""
    return _read(config.transip_settings, config.transip_key)


def accounts_directory(config: Config) -> Path:
    """Where the logins of further TransIP accounts are kept, next to the first: a domain can belong to another
    account. domainctl and officectl use the same files."""
    return config.transip_settings.parent / "accounts"


def saved_accounts(config: Config) -> list[Credentials]:
    """Every login saved on this server: the first one, then those of the other accounts by name."""
    found = [saved_credentials(config)]
    directory = accounts_directory(config)
    if directory.is_dir():
        found += [_read(settings, settings.with_suffix(".key")) for settings in sorted(directory.glob("*.json"))]
    logins: set[str] = set()
    accounts = []
    for credentials in found:
        if credentials and credentials.login not in logins:
            logins.add(credentials.login)
            accounts.append(credentials)
    return accounts


def _read(settings_path: Path, key: Path) -> Credentials | None:
    if not settings_path.exists() or not key.exists():
        return None
    try:
        settings = json.loads(settings_path.read_text())
    except (OSError, ValueError) as error:
        raise MailctlError(f"Can't read {settings_path}: {error}.", hint=_ENTER_AGAIN) from None
    login, global_key = (settings.get(name) if isinstance(settings, dict) else None for name in ("login", "global_key"))
    if not isinstance(login, str) or not isinstance(global_key, bool):
        raise MailctlError(f"{settings_path} isn't what was saved there.", hint=_ENTER_AGAIN)
    return Credentials(login, key, global_key)


def login_name(value: str) -> str:
    """A TransIP login as it is typed, checked: it names the files its key is kept in."""
    login = value.strip()
    if not _LOGIN.fullmatch(login):
        raise MailctlError(f"'{login}' isn't a TransIP login.",
                           hint="It is the account name you log in to TransIP's control panel with.")
    return login


def save_credentials(config: Config, login: str, key: str, send: Send | None = None) -> Credentials:
    """Saves the login and key once TransIP accepts them: in the first place when there is no login yet or it is
    the first one's, and next to it as another account when it isn't.

    Tokens that only work from the addresses on the API whitelist are tried first, as in TransIP's own library; a
    key made without that requirement needs tokens that work from anywhere, so those are tried next."""
    login = login_name(login)
    try:
        first = saved_credentials(config)
    except MailctlError:
        first = None  # unreadable: what is entered now replaces it
    if first is None or first.login == login:
        settings_path, key_path = config.transip_settings, config.transip_key
    else:
        directory = accounts_directory(config)
        settings_path, key_path = directory / f"{login}.json", directory / f"{login}.key"
    directory = key_path.parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    candidate = _write_private(directory, normalise_key(key))
    try:
        system.run("openssl", "pkey", "-in", str(candidate), "-noout")
        accepted = _accepted(Credentials(login, candidate), config.hostname, send)
        os.replace(candidate, key_path)
    finally:
        candidate.unlink(missing_ok=True)
    settings = _write_private(directory, json.dumps({"login": login, "global_key": accepted.global_key}) + "\n")
    os.replace(settings, settings_path)
    return replace(accepted, key=key_path)


def normalise_key(text: str) -> str:
    """The private key the way openssl reads it, also when line breaks got lost or added in copying it."""
    found = _PEM.search(text)
    if not found or "ENCRYPTED" in found.group(2):
        raise MailctlError("That isn't a private key without a passphrase, like TransIP's control panel makes.",
                           hint="It starts with -----BEGIN PRIVATE KEY-----.")
    kind, body = found.group(1), "".join(found.group(2).split())
    lines = [body[start:start + 64] for start in range(0, len(body), 64)]
    return "\n".join([f"-----BEGIN {kind}-----", *lines, f"-----END {kind}-----"]) + "\n"


def _accepted(credentials: Credentials, hostname: str, send: Send | None) -> Credentials:
    first = None
    for candidate in (credentials, replace(credentials, global_key=True)):
        try:
            Client(candidate, hostname=hostname, read_only=True, send=send).check()
            return candidate
        except LoginRefused as refused:
            first = first or refused
    raise first


def _write_private(directory: Path, content: str) -> Path:
    """A new file only root can read, to rename into place."""
    descriptor, name = tempfile.mkstemp(dir=directory, prefix=".transip-")
    with os.fdopen(descriptor, "w") as file:
        file.write(content)
    return Path(name)


class Client:
    def __init__(self, credentials: Credentials, *, hostname: str, read_only: bool, send: Send | None = None) -> None:
        self._credentials = credentials
        self._hostname = hostname
        self._read_only = read_only
        self._send = send or _send
        self._token: str | None = None

    @property
    def login(self) -> str:
        return self._credentials.login

    @property
    def named(self) -> str:
        return f"the TransIP account {self.login}"

    def check(self) -> None:
        """Logs in and makes a request: TransIP may give out a token that only works from whitelisted addresses,
        and refuse it when it's used."""
        self._request("GET", "/api-test")

    def dns_entries(self, domain: str) -> list[Entry]:
        response = self._request("GET", f"/domains/{domain}/dns", domain=domain)
        try:
            entries = [
                Entry(entry["name"], int(entry["expire"]), entry["type"], entry["content"])
                for entry in response["dnsEntries"]
            ]
        except (KeyError, TypeError, ValueError):
            raise _not_understood() from None
        # The whole zone is sent back when it changes, so each entry must be read exactly.
        if not all(isinstance(value, str) for entry in entries for value in (entry.name, entry.type, entry.content)):
            raise _not_understood()
        return entries

    def replace_dns_entries(self, domain: str, entries: tuple[Entry, ...]) -> None:
        """Replaces the whole zone in one request, so a change is never half made."""
        body = {"dnsEntries": [_as_json(entry) for entry in entries]}
        self._request("PUT", f"/domains/{domain}/dns", body, domain=domain)

    def add_dns_entry(self, domain: str, entry: Entry) -> None:
        """Adds one entry and leaves the rest of the zone untouched, so nothing else can be lost with it."""
        self._request("POST", f"/domains/{domain}/dns", {"dnsEntry": _as_json(entry)}, domain=domain)

    def remove_dns_entry(self, domain: str, entry: Entry) -> None:
        """Removes exactly this entry; TransIP answers 404 when the zone doesn't hold it."""
        self._request("DELETE", f"/domains/{domain}/dns", {"dnsEntry": _as_json(entry)}, domain=domain)

    def nameservers(self, domain: str) -> list[str]:
        response = self._request("GET", f"/domains/{domain}/nameservers", domain=domain)
        try:
            return [str(nameserver["hostname"]) for nameserver in response["nameservers"]]
        except (KeyError, TypeError):
            raise _not_understood() from None

    def _request(self, method: str, path: str, body: dict | None = None, *, domain: str | None = None) -> dict:
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        for attempt in range(BUSY_RETRIES + 1):
            status, response = self._call(method, path, headers, body)
            if status != 409 or method != "GET" or attempt == BUSY_RETRIES:
                break
            time.sleep(BUSY_WAIT)
        if status in (401, 403):
            raise LoginRefused(f"TransIP refused a request from {self.login}: {_error(response, status)}",
                               hint=_REFUSED_HINT)
        if status == 404 and domain:
            raise NotInAccount(
                f"TransIP: {_error(response, status)}",
                hint=f"{domain} isn't in the TransIP account {self.login}. See the records to publish by hand with: "
                     f"mailctl dns show {domain}",
            )
        if status >= 400:
            raise _failure(status, response, method, path)
        # Only a GET answers with something to read. What TransIP sends back when it has saved a change isn't
        # JSON, and reading it as JSON turns a change it made into "an answer mailctl doesn't understand".
        return _json(response) if method == "GET" and response.strip() else {}

    def _access_token(self) -> str:
        """A token for this command, asked for on first use and signed with the private key."""
        if self._token is None:
            nonce = secrets.token_hex(16)
            body = {
                "login": self.login,
                "nonce": nonce,
                "read_only": self._read_only,
                "expiration_time": "30 minutes",
                "label": f"mailctl on {self._hostname} {nonce[:8]}",
                "global_key": self._credentials.global_key,
            }
            # The signature covers the exact bytes sent.
            payload = json.dumps(body).encode()
            key = str(self._credentials.key)
            signature = system.run_binary("openssl", "dgst", "-sha512", "-sign", key, stdin=payload)
            status, response = self._call("POST", "/auth", {"Signature": base64.b64encode(signature).decode()}, payload)
            if status in (400, 401, 403):
                raise LoginRefused(f"TransIP refused to log in as {self.login}: {_error(response, status)}",
                                   hint=_REFUSED_HINT)
            if status >= 400:
                raise _failure(status, response, "POST", "/auth")
            token = _json(response).get("token")
            if not isinstance(token, str):
                raise MailctlError("TransIP's answer to the login has no token.")
            self._token = token
        return self._token

    def _call(self, method: str, path: str, headers: dict[str, str], body: dict | bytes | None) -> tuple[int, bytes]:
        payload = json.dumps(body).encode() if isinstance(body, dict) else body
        headers = {**headers, "Content-Type": "application/json", "Accept": "application/json"}
        return self._send(method, API + path, headers, payload)


class Accounts:
    """Every TransIP account saved on this server, used as one: a domain's requests go to the account it is in.

    Which account that is, is found out by asking each in turn; TransIP answers 404 for a domain in another
    account. A login TransIP refuses doesn't stop the others from being asked, but it is what's said when no
    account has the domain, since the domain may well be in that one.
    """

    def __init__(self, clients: list[Client]) -> None:
        self._clients = clients
        self._holders: dict[str, Client] = {}

    @property
    def logins(self) -> tuple[str, ...]:
        return tuple(client.login for client in self._clients)

    @property
    def login(self) -> str:
        return " or ".join(self.logins)

    @property
    def named(self) -> str:
        if len(self._clients) == 1:
            return self._clients[0].named
        *most, last = self.logins
        return f"any of the TransIP accounts {', '.join(most)} and {last}"

    def dns_entries(self, domain: str) -> list[Entry]:
        return self._ask(domain, lambda client: client.dns_entries(domain))

    def replace_dns_entries(self, domain: str, entries: tuple[Entry, ...]) -> None:
        self._ask(domain, lambda client: client.replace_dns_entries(domain, entries))

    def add_dns_entry(self, domain: str, entry: Entry) -> None:
        self._ask(domain, lambda client: client.add_dns_entry(domain, entry))

    def remove_dns_entry(self, domain: str, entry: Entry) -> None:
        self._ask(domain, lambda client: client.remove_dns_entry(domain, entry))

    def nameservers(self, domain: str) -> list[str]:
        return self._ask(domain, lambda client: client.nameservers(domain))

    def _ask(self, domain: str, request):
        holder = self._holders.get(domain.lower())
        if holder:
            return request(holder)
        refused = None
        for client in self._clients:
            try:
                answer = request(client)
            except NotInAccount:
                continue
            except LoginRefused as problem:
                refused = refused or problem
                continue
            self._holders[domain.lower()] = client
            return answer
        if refused:
            raise refused
        raise NotInAccount(f"TransIP: {domain} isn't in {self.named}.",
                           hint=f"See the records to publish by hand with: mailctl dns show {domain}. If it is in "
                                f"another TransIP account, add that login with: mailctl dns credentials")


def accounts(config: Config, *, read_only: bool, send: Send | None = None) -> Accounts | None:
    """A client for every login saved on this server, or None before one is entered."""
    saved = saved_accounts(config)
    if not saved:
        return None
    return Accounts([Client(credentials, hostname=config.hostname, read_only=read_only, send=send)
                     for credentials in saved])


def _as_json(entry: Entry) -> dict:
    return {"name": entry.name, "expire": entry.expire, "type": entry.type, "content": entry.content}


def nameserver_addresses(zone: str, name: str, timeout: float = 5.0) -> list[set]:
    """The A and AAAA records each of the zone's nameservers gives for the name. They're asked directly, so no cache
    answers with what it saw before the record was published."""
    resolver = dns.resolver.Resolver()
    resolver.lifetime = timeout
    answers = []
    try:
        for nameserver in resolver.resolve(zone, "NS"):
            address = resolver.resolve(nameserver.target, "A")[0].address
            found = set()
            for kind in ("A", "AAAA"):
                response = dns.query.udp(dns.message.make_query(name, kind), address, timeout=timeout)
                found |= {ip_address(item.address) for rrset in response.answer
                          if rrset.rdtype in (dns.rdatatype.A, dns.rdatatype.AAAA) for item in rrset}
            answers.append(found)
    except (dns.exception.DNSException, OSError) as error:
        raise MailctlError(f"Couldn't ask the nameservers of {zone} about {name}: {error}") from None
    return answers


def uses_transip_nameservers(nameservers: list[str]) -> bool:
    """Whether the zone at TransIP is the one the internet sees."""
    return bool(nameservers) and all(
        name.lower().rstrip(".").endswith(tuple(f".{domain}" for domain in _NAMESERVER_DOMAINS)) for name in nameservers
    )


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        reason = getattr(error, "reason", error)
        raise MailctlError(f"Can't reach TransIP's API: {reason}.") from None


def _json(response: bytes) -> dict:
    try:
        data = json.loads(response)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise _not_understood()
    return data


def _not_understood() -> MailctlError:
    return MailctlError("TransIP's API gave an answer mailctl doesn't understand.")


def _error(response: bytes, status: int) -> str:
    """TransIP's explanation of a failed request."""
    try:
        message = json.loads(response).get("error")
    except (ValueError, AttributeError):
        message = None
    return str(message) if message else f"HTTP status {status}"


def _failure(status: int, response: bytes, method: str = "", path: str = "") -> MailctlError:
    if status == 429:
        return MailctlError("TransIP's rate limit is reached.", hint="Try again in 15 minutes.")
    if status == 409:
        return MailctlError(f"TransIP: {_error(response, status)}",
                            hint="TransIP is still saving an earlier change. Nothing was changed; try again in a minute.")
    if status >= 500:
        # On a bad day TransIP answers no more than "Internal error occurred, please contact our support", which
        # reads as if something here were wrong. Which request failed, and the status, say whose side it is, so
        # nobody goes looking through this server for a fault that is at TransIP.
        where = f"{method} {path}".strip() or "the request"
        return MailctlError(f"TransIP: {_error(response, status)} (HTTP {status} on {where})",
                            hint="TransIP's own API is failing, not this server, and nothing was changed. Try again "
                                 "later, and ask TransIP's support about it if it keeps failing.")
    return MailctlError(f"TransIP: {_error(response, status)}")
