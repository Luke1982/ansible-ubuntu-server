"""Scaleway's own API: a project of its own for each Nextcloud, with a key that may only use the object storage in it.

One key is entered per server, with "domainctl nextcloud credentials": a key of an application in Scaleway's IAM
with the permission set IAMManager, which may make projects, applications, policies and keys. That key never goes
into a Nextcloud. Each new Nextcloud gets:

- a project of its own, named after its domain;
- an application of the same name, with a policy that lets it use object storage in that project and nowhere else;
- a key of that application, whose preferred project is that one.

Its bucket is made with that last key, so the bucket lands in its project, and that key is the one in its settings.
A Nextcloud can reach its own bucket, and no other.

What was made for a Nextcloud is kept in /etc/domainctl/nextcloud/USER.json, readable by root alone, since Scaleway
shows a key's secret only once: a run that stops halfway goes on with what was made, rather than making it again.
"""

import json
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from serverctl.errors import CtlError

from ..config import Config
from . import s3

Send = Callable[[str, str, dict[str, str], bytes | None], tuple[int, bytes]]
TIMEOUT = 30  # seconds, for one request
# The rights a Nextcloud's application gets in its own project: everything about buckets and the files in them.
PERMISSIONS = ("ObjectStorageFullAccess",)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ENTER_AGAIN = "Enter it again with: domainctl nextcloud credentials"
RIGHTS = ("Give its application the permission set IAMManager for the whole organization: in Scaleway's console, "
          "under IAM, Policies.")


@dataclass(frozen=True)
class Admin:
    """The key domainctl makes projects and keys with, and the organization they are made in."""
    access_key: str
    secret_key: str
    organization_id: str


@dataclass(frozen=True)
class Made:
    """What was made at Scaleway for one Nextcloud."""
    project: str
    project_id: str
    application_id: str
    access_key: str
    secret_key: str
    region: str

    @property
    def credentials(self) -> s3.Credentials:
        return s3.Credentials(self.access_key, self.secret_key, self.region)


# --- The key of this server ------------------------------------------------------------------------------------

def saved(config: Config) -> Admin | None:
    """The key saved on this server, or None before it is entered."""
    values = _read(config.scaleway_settings, ENTER_AGAIN)
    if values is None:
        return None
    try:
        return Admin(**{name: _text(values, name) for name in ("access_key", "secret_key", "organization_id")})
    except (TypeError, ValueError):
        raise CtlError(f"{config.scaleway_settings} isn't what was saved there.", hint=ENTER_AGAIN) from None


def save(config: Config, admin: Admin) -> None:
    _write(config.scaleway_settings, asdict(admin))


def secret_key(value: str) -> str:
    secret = value.strip().lower()
    if not _UUID.fullmatch(secret):
        raise CtlError("That isn't a Scaleway secret key.",
                       hint="It is shown once, when the key is made, like 12345678-abcd-4ef0-9876-0123456789ab.")
    return secret


def check(config: Config, access_key: str, secret: str, send: Send | None = None) -> Admin:
    """Asks Scaleway whose key it is, and whether it may see the organization's projects and policies. Whether it may
    make them only shows when it does, the first time a Nextcloud is set up."""
    api = Api(config, access_key, secret, send)
    key = api.get(f"/iam/v1alpha1/api-keys/{access_key}", doing="look the key up")
    if key.get("application_id"):
        bearer = api.get(f"/iam/v1alpha1/applications/{key['application_id']}", doing="look its application up")
    elif key.get("user_id"):
        bearer = api.get(f"/iam/v1alpha1/users/{key['user_id']}", doing="look its user up")
    else:
        raise CtlError("Scaleway doesn't say whose key this is.", hint=ENTER_AGAIN)
    organization = str(bearer.get("organization_id") or "")
    if not organization:
        raise CtlError("Scaleway doesn't say which organization this key is in.", hint=ENTER_AGAIN)
    api.get("/account/v3/projects", doing="list the projects", organization_id=organization, page_size=1)
    api.get("/iam/v1alpha1/policies", doing="list the policies", organization_id=organization, page_size=1)
    return Admin(access_key, secret, organization)


# --- What a Nextcloud gets -------------------------------------------------------------------------------------

def name_for(domain: str) -> str:
    """The name of a Nextcloud's project, application and policy: Scaleway takes 64 characters for each."""
    return f"nextcloud-{domain}"[:64]


def made_for(config: Config, user: str) -> Made | None:
    """What was made at Scaleway for the Nextcloud, or None when nothing was."""
    path = config.scaleway_made / f"{user}.json"
    values = _read(path, f"Delete {path} and run the same command again: it makes a new key.")
    if values is None:
        return None
    try:
        return Made(**{name: _text(values, name) for name in Made.__dataclass_fields__})
    except (TypeError, ValueError):
        raise CtlError(f"{path} isn't what was saved there.",
                       hint="Delete it and run the same command again: it makes a new key.") from None


def provide(config: Config, admin: Admin, user: str, domain: str, send: Send | None = None) -> Made:
    """The project, the application, its policy and its key for one Nextcloud, saved before anything else happens:
    the secret of the key can't be asked for again. A project or an application by that name that a run before made
    is used again; a new key is made each time, since the secret of an older one is gone."""
    api = Api(config, admin.access_key, admin.secret_key, send)
    organization = admin.organization_id
    name = name_for(domain)
    project = _named(api.get("/account/v3/projects", doing="list the projects", organization_id=organization,
                             name=name).get("projects"), name) or \
        api.post("/account/v3/projects", doing=f"make the project {name}", organization_id=organization, name=name,
                 description=f"The Nextcloud at {domain}, on {config.hostname}. Made by domainctl.")
    application = _named(api.get("/iam/v1alpha1/applications", doing="list the applications",
                                 organization_id=organization, name=name).get("applications"), name) or \
        api.post("/iam/v1alpha1/applications", doing=f"make the application {name}", organization_id=organization,
                 name=name, description=f"The Nextcloud at {domain}, on {config.hostname}. Made by domainctl.")
    policies = api.get("/iam/v1alpha1/policies", doing="list the policies", organization_id=organization,
                       application_ids=application["id"]).get("policies")
    if not policies:
        api.post("/iam/v1alpha1/policies", doing=f"give {name} its rights", organization_id=organization, name=name,
                 application_id=application["id"],
                 description=f"Object storage in the project {name}, and nothing else.",
                 rules=[{"permission_set_names": list(PERMISSIONS), "project_ids": [project["id"]]}])
    key = api.post("/iam/v1alpha1/api-keys", doing=f"make a key for {name}", application_id=application["id"],
                   default_project_id=project["id"], description=f"Nextcloud {domain} on {config.hostname}")
    made = Made(name, str(project["id"]), str(application["id"]), str(key.get("access_key") or ""),
                str(key.get("secret_key") or ""), config.s3_region)
    if not made.access_key or not made.secret_key:
        raise CtlError(f"Scaleway made the key for {name}, but didn't send it back.",
                       hint="Run the same command again: it makes another one.")
    _write(config.scaleway_made / f"{user}.json", asdict(made))
    return made


def _named(found, name: str) -> dict | None:
    """The one with exactly this name: Scaleway's filter also finds the ones whose names only start with it."""
    return next((each for each in found or [] if isinstance(each, dict) and each.get("name") == name), None)


# --- Talking to it ---------------------------------------------------------------------------------------------

class Api:
    def __init__(self, config: Config, access_key: str, secret: str, send: Send | None = None) -> None:
        self.base = config.scaleway_api.rstrip("/")
        self.access_key, self.secret = access_key, secret
        self.send = send or _send

    def get(self, path: str, *, doing: str, **query) -> dict:
        address = f"{path}?{urllib.parse.urlencode(query, doseq=True)}" if query else path
        return self._request("GET", address, None, doing)

    def post(self, path: str, *, doing: str, **body) -> dict:
        return self._request("POST", path, body, doing)

    def _request(self, method: str, path: str, body: dict | None, doing: str) -> dict:
        headers = {"X-Auth-Token": self.secret, "Accept": "application/json"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        status, response = self.send(method, self.base + path, headers, data)
        try:
            answer = json.loads(response) if response else {}
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        if 200 <= status < 300:
            return answer
        said = str(answer.get("message") or answer.get("type") or f"HTTP {status}")
        if status == 401:
            raise CtlError(f"Scaleway refused the key {self.access_key}: {said}.",
                           hint=f"Check it in Scaleway's console, under IAM, API keys. {ENTER_AGAIN}")
        if answer.get("type") == "quotas_exceeded" or "quota" in said.lower():
            raise CtlError(f"Scaleway won't {doing}: {said}.",
                           hint="The organization has reached one of its limits. They are in Scaleway's console, "
                                "under Organization, Quotas, where a higher one can be asked for.")
        if status == 403:
            raise CtlError(f"Scaleway doesn't let the key {self.access_key} {doing}: {said}.", hint=RIGHTS)
        raise CtlError(f"Scaleway won't {doing}: {said}.")


def _send(method: str, url: str, headers: dict[str, str], body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()
    except (urllib.error.URLError, OSError) as error:
        raise CtlError(f"Can't reach Scaleway's API: {getattr(error, 'reason', error)}.") from None


# --- Files only root reads -------------------------------------------------------------------------------------

def _read(path: Path, hint: str) -> dict | None:
    try:
        values = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise CtlError(f"Can't read {path}: {error}.", hint=hint) from None
    if not isinstance(values, dict):
        raise CtlError(f"{path} isn't what was saved there.", hint=hint)
    return values


def _text(values: dict, name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value:
        raise ValueError(name)
    return value


def _write(path: Path, values: dict) -> None:
    """Writes the file readable by root alone, in a directory only root may enter, and renames it into place."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-")
    with os.fdopen(descriptor, "w") as file:
        os.fchmod(file.fileno(), 0o600)
        json.dump(values, file, indent=2)
        file.write("\n")
    os.replace(temporary, path)
