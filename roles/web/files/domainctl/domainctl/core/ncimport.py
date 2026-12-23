"""Bringing in a Nextcloud from somewhere else: from another server, or one set up by hand on this one.

What it takes is the old Nextcloud's directory, the one with occ and config/config.php in it, and its database: a
dump, or for a Nextcloud on this server its database itself, which is copied and left as it was. The new one is the
same Nextcloud -- the same instance id, password salt and secret, the same users, shares and apps -- on the same
release, in a home directory of its own, laid out the way domainctl lays out a new one.

Its files come along in one of two ways. A Nextcloud that keeps them in an S3 bucket keeps that bucket: nothing is
copied, and the new one's settings name the same bucket and key, so the old one has to stay in maintenance mode
from then on. One that keeps them in its data directory has them copied into a bucket of its own, each file under
the name Nextcloud gives a file in a bucket (urn:oid: and its number in the database), after which its database is
told that the files are there now. Previews are left behind and made again when they are looked at: Nextcloud
keeps them by other names in a bucket, and they are only pictures of the files.
"""

import hashlib
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from serverctl import files, mariadb
from serverctl.errors import CtlError

from ..config import Config
from . import nextcloud, s3
from .nchosting import CUSTOM_APPS, Nextcloud

DIRECTORY_MIMETYPE = "httpd/unix-directory"
LOCAL_HOME_MOUNTS = "OC\\Files\\Mount\\LocalHomeMountProvider"
OBJECT_HOME_MOUNTS = "OC\\Files\\Mount\\ObjectHomeMountProvider"
PREVIEW_TABLES = ("previews", "preview_locations", "preview_versions")
UPLOADS_AT_ONCE = 8
# The settings the new Nextcloud gets from domainctl instead of from the old one: where it is, its database and
# its directories, and what it caches with, which on the old server may have been another Redis altogether.
REPLACED = ("dbname", "dbuser", "dbpassword", "dbhost", "dbport", "datadirectory", "tempdirectory", "apps_paths",
            "memcache.local", "memcache.distributed", "memcache.locking", "redis", "redis.cluster",
            "trusted_domains", "overwrite.cli.url", "overwritehost", "overwriteprotocol", "overwritewebroot",
            "overwritecondaddr", "htaccess.RewriteBase", "logfile", "maintenance", "updatedirectory")
_APP_VERSION = re.compile(r"<version>\s*([0-9][0-9.]*)\s*</version>")


@dataclass(frozen=True)
class Source:
    """The Nextcloud an import reads from."""
    directory: Path  # the one with occ and config/ in it
    settings: dict  # its settings as it reads them itself

    @property
    def version(self) -> nextcloud.Version | None:
        return nextcloud.parse_version(str(self.settings.get("version") or ""))

    @property
    def prefix(self) -> str:
        return str(self.settings.get("dbtableprefix", "oc_"))

    @property
    def database(self) -> str:
        return str(self.settings.get("dbname") or "")

    @property
    def in_bucket(self) -> bool:
        return "objectstore" in self.settings

    @property
    def data_directory(self) -> str:
        return str(self.settings.get("datadirectory") or self.directory / "data")

    @property
    def in_maintenance(self) -> bool:
        return self.settings.get("maintenance") is True

    @property
    def database_here(self) -> bool:
        """Whether its database is in this server's MariaDB, so it can be copied rather than read from a dump."""
        host = str(self.settings.get("dbhost") or "localhost").split(":", 1)[0]
        return host in ("localhost", "127.0.0.1", "::1", "")


def read_source(config: Config, directory: Path) -> Source:
    directory = directory.resolve()
    if not (directory / "occ").is_file():
        raise CtlError(f"There is no Nextcloud in {directory}: it has no occ.",
                       hint="Give the directory Nextcloud is in, the one with occ and config/config.php in it.")
    return Source(directory, nextcloud.read_settings(config, directory / "config"))


def refusals(source: Source) -> list[str]:
    """What keeps this Nextcloud from being imported, in words."""
    found = []
    if source.settings.get("installed") is not True:
        found.append("It was never set up: its settings don't say it is installed.")
    if str(source.settings.get("dbtype", "sqlite")) not in ("mysql",):
        found.append(f"Its database is {source.settings.get('dbtype', 'sqlite')}, and this server has MariaDB. "
                     f"Move it to MySQL or MariaDB on the old server first (occ db:convert-type).")
    if source.version is None:
        found.append("Its settings don't say which version it is.")
    if "objectstore_multibucket" in source.settings:
        found.append("It keeps its files in a bucket per user (objectstore_multibucket), which this import "
                     "doesn't handle.")
    if source.in_bucket and s3.from_objectstore(source.settings["objectstore"]) is None:
        found.append("It keeps its files in an object store that isn't S3.")
    return found


def set_maintenance(config: Config, source: Source) -> None:
    """Puts the old Nextcloud in maintenance mode, the way occ does it: in its own settings file, which keeps its
    owner and mode. Nobody can use it from then on, and its files stop changing."""
    path = source.directory / "config" / nextcloud.SETTINGS_FILE
    values = nextcloud.read_settings(config, source.directory / "config", merged=False)
    values["maintenance"] = True
    files.replace_keeping_owner(path, nextcloud.settings_file_text(config, values), 0o640)


# --- Its database --------------------------------------------------------------------------------------------

def read_dump(database: str, dump: Path) -> None:
    """Reads a dump into the database: a plain one, or one compressed with gzip."""
    if not dump.is_file():
        raise CtlError(f"There is no file {dump}.")
    if dump.suffix != ".gz":
        with dump.open("rb") as file:
            mariadb.import_dump(database, file)
        return
    unpacked = subprocess.Popen(["gzip", "-dc", str(dump)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        mariadb.import_dump(database, unpacked.stdout)
    finally:
        unpacked.stdout.close()
        problem = unpacked.stderr.read().decode(errors="replace").strip()
        status = unpacked.wait()
    if status != 0:
        raise CtlError(f"Can't unpack {dump}: {problem or f'exit status {status}'}")


def encrypted(nextcloud_: Nextcloud, source: Source) -> bool:
    """Whether Nextcloud's server-side encryption is on: its files then need keys this import doesn't move."""
    found = mariadb.sql(f"SELECT configvalue FROM {_table(nextcloud_, source, 'appconfig')} "
                        f"WHERE appid = 'core' AND configkey = 'encryption_enabled';\n").split()
    return bool(found) and found[0] == "yes"


# --- Its settings --------------------------------------------------------------------------------------------

def settings_for(config: Config, nextcloud_: Nextcloud, source: Source, db_password: str,
                 objectstore: dict | None) -> dict:
    """The new Nextcloud's settings file: the old one's, with what is this server's own put in, in maintenance mode
    until the import is done. The bucket is the old one's when it had one, and the new one otherwise."""
    values = {key: value for key, value in source.settings.items() if key not in REPLACED}
    values.update(nextcloud.first_settings(config, nextcloud_, objectstore or source.settings["objectstore"]))
    values.update({
        "dbname": nextcloud_.user,
        "dbuser": nextcloud_.user,
        "dbpassword": db_password,
        "dbhost": nextcloud.DB_HOST,
        "datadirectory": str(config.data_of(nextcloud_.user)),
        "trusted_domains": [nextcloud_.domain],
        "overwrite.cli.url": nextcloud_.url,
        "maintenance": True,
    })
    return values


def settings_in_place(config: Config, nextcloud_: Nextcloud) -> bool:
    """Whether the new Nextcloud has its own settings file already, from an earlier run."""
    directory = config.docroot_of(nextcloud_.user) / "config"
    if not (directory / nextcloud.SETTINGS_FILE).is_file():
        return False
    return nextcloud.read_settings(config, directory).get("dbname") == nextcloud_.user


# --- Its apps ------------------------------------------------------------------------------------------------

def app_roots(source: Source) -> list[tuple[Path, bool]]:
    """The directories the old Nextcloud has its apps in, each with whether it is the one its release brought.

    A path that isn't on this server is looked for in the copied directory under its own name: apps_paths holds
    the old server's paths.
    """
    listed = source.settings.get("apps_paths")
    roots = [entry.get("path", "") for entry in listed if isinstance(entry, dict)] if isinstance(listed, list) \
        else [str(source.directory / "apps")]
    found = []
    for root in roots:
        path = Path(root)
        if not path.is_dir():
            path = source.directory / path.name
        if path.is_dir():
            found.append((path.resolve(), path.resolve() == (source.directory / "apps").resolve()))
    return found


def copy_apps(config: Config, nextcloud_: Nextcloud, source: Source) -> list[str]:
    """Copies the apps the old Nextcloud installed itself into custom_apps, where the new one keeps those. Its own
    release brings the others. Where an app is in more than one place, the newest is taken, which is the one
    Nextcloud itself used. Returns the names of the apps copied."""
    shipped = nextcloud.shipped_apps(config, nextcloud_.user)
    candidates: dict[str, tuple[tuple[int, ...], Path]] = {}
    for root, brought in app_roots(source):
        for app in sorted(root.iterdir()):
            info = app / "appinfo" / "info.xml"
            if not app.is_dir() or not info.is_file() or (brought and app.name in shipped):
                continue
            found = _APP_VERSION.search(files.read(info) or "")
            version = tuple(int(part) for part in found.group(1).split(".") if part) if found else ()
            if app.name not in candidates or version > candidates[app.name][0]:
                candidates[app.name] = (version, app)
    target = config.docroot_of(nextcloud_.user) / CUSTOM_APPS
    copied = []
    for name, (_, app) in sorted(candidates.items()):
        if not (target / name).exists():
            shutil.copytree(app, target / name, symlinks=True)
            copied.append(name)
    return copied


# --- Its files, from its data directory into a bucket --------------------------------------------------------

@dataclass(frozen=True)
class Move:
    """One of the old Nextcloud's storages whose files go into the bucket: a user's home, or the root."""
    number: int  # its numeric_id, which the files in the database point at
    old_id: str
    new_id: str
    base: Path  # where its files are on this server
    left_out: str = ""  # a folder in it that isn't moved: the old previews


@dataclass
class Moved:
    """What the copy did."""
    copied: int = 0
    already: int = 0
    copied_bytes: int = 0
    missing: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    resized: list[tuple[int, int]] = field(default_factory=list)  # file number, size on disk


def storage_id(text: str) -> str:
    """A storage's id as Nextcloud keeps it: one longer than its column is kept as its MD5."""
    return hashlib.md5(text.encode()).hexdigest() if len(text) > 64 else text


def moves(rows: list[tuple[int, str]], old_data: str, data_here: Path, bucket: str,
          instance: str) -> tuple[list[Move], list[str]]:
    """The storages to move, and the ids of the ones that stay as they are: storages of another kind, like an
    external storage on the old server's disk, which this import doesn't touch."""
    root = storage_id(f"local::{old_data.rstrip('/')}/")
    found, others = [], []
    for number, old_id in rows:
        if old_id.startswith("home::"):
            user = old_id[len("home::"):]
            found.append(Move(number, old_id, storage_id(f"object::user:{user}"), data_here / user))
        elif old_id == root:
            found.append(Move(number, old_id, storage_id(f"object::store:amazon::{bucket}"), data_here,
                              f"appdata_{instance}/preview" if instance else ""))
        elif not old_id.startswith("object::"):
            others.append(old_id)
    return found, others


def storages(nextcloud_: Nextcloud, source: Source) -> list[tuple[int, str]]:
    found = mariadb.sql(f"SELECT numeric_id, HEX(id) FROM {_table(nextcloud_, source, 'storages')};\n")
    return [(int(number), bytes.fromhex(text).decode(errors="surrogateescape"))
            for number, text in (line.split("\t") for line in found.splitlines() if line.strip())]


def files_of(nextcloud_: Nextcloud, source: Source, move: Move) -> list[tuple[int, int, str]]:
    """The files of one storage, as number, size and path; folders have nothing in the bucket."""
    folder = mariadb.sql(f"SELECT id FROM {_table(nextcloud_, source, 'mimetypes')} "
                         f"WHERE mimetype = {mariadb.string(DIRECTORY_MIMETYPE)};\n").split()
    skip = f" AND mimetype <> {int(folder[0])}" if folder else ""
    found = mariadb.sql(f"SELECT fileid, size, HEX(path) FROM {_table(nextcloud_, source, 'filecache')} "
                        f"WHERE storage = {int(move.number)}{skip};\n")
    rows = []
    for line in found.splitlines():
        if not line.strip():
            continue
        number, size, path = line.split("\t")
        path = bytes.fromhex(path).decode(errors="surrogateescape")
        if move.left_out and (path == move.left_out or path.startswith(move.left_out + "/")):
            continue
        rows.append((int(number), int(size), path))
    return rows


def copy_files(connection, bucket: str, work: list[tuple[Move, list[tuple[int, int, str]]]],
               report=lambda moved, total: None) -> Moved:
    """Puts every file in the bucket under its Nextcloud name. A file the bucket has already, at the same size, is
    left alone, so a copy that stopped picks up where it was."""
    moved = Moved()
    there = s3.objects(connection, bucket, "urn:oid:")
    todo = []
    for move, rows in work:
        for number, size, path in rows:
            on_disk = move.base / path
            try:
                actual = on_disk.stat().st_size if on_disk.is_file() else None
            except OSError:
                actual = None
            if actual is None:
                moved.missing.append(str(on_disk))
                continue
            if actual != size:
                moved.resized.append((number, actual))
            key = f"urn:oid:{number}"
            if there.get(key) == actual:
                moved.already += 1
            else:
                todo.append((key, on_disk, actual))
    total = len(todo)
    with ThreadPoolExecutor(max_workers=UPLOADS_AT_ONCE) as pool:
        running = {pool.submit(s3.upload, connection, bucket, key, path, size): (key, path, size)
                   for key, path, size in todo}
        for done in as_completed(running):
            key, path, size = running[done]
            try:
                done.result()
            except CtlError as problem:
                moved.failed.append(f"{path}: {problem.message}")
            else:
                moved.copied += 1
                moved.copied_bytes += size
            report(moved, total)
    return moved


def point_at_bucket(nextcloud_: Nextcloud, source: Source, work: list[Move], resized: list[tuple[int, int]]) -> None:
    """Tells the database the files are in the bucket now, in one transaction: the storages get the ids Nextcloud
    gives storages in a bucket, the users' homes are mounted the way such homes are, a file whose size on disk
    differs from what the database said gets the size on disk, and the old previews are forgotten."""
    statements = ["START TRANSACTION;"]
    for move in work:
        statements.append(f"UPDATE {_table(nextcloud_, source, 'storages')} SET id = {mariadb.string(move.new_id)} "
                          f"WHERE numeric_id = {int(move.number)};")
        if move.left_out:
            statements.append(f"DELETE FROM {_table(nextcloud_, source, 'filecache')} WHERE storage = "
                              f"{int(move.number)} AND (path = {mariadb.string(move.left_out)} OR path LIKE "
                              f"{mariadb.string(_like_prefix(move.left_out))});")
    statements.append(f"UPDATE {_table(nextcloud_, source, 'mounts')} SET mount_provider_class = "
                      f"{mariadb.string(OBJECT_HOME_MOUNTS)} WHERE mount_provider_class = "
                      f"{mariadb.string(LOCAL_HOME_MOUNTS)};")
    for number, size in resized:
        statements.append(f"UPDATE {_table(nextcloud_, source, 'filecache')} SET size = {int(size)} "
                          f"WHERE fileid = {int(number)};")
    for table in PREVIEW_TABLES:
        if mariadb.table_exists(nextcloud_.user, f"{source.prefix}{table}"):
            statements.append(f"DELETE FROM {_table(nextcloud_, source, table)};")
    statements.append("COMMIT;")
    mariadb.sql("\n".join(statements) + "\n")


def _table(nextcloud_: Nextcloud, source: Source, name: str) -> str:
    return f"{mariadb.name(nextcloud_.user)}.{mariadb.name(source.prefix + name)}"


def _like_prefix(path: str) -> str:
    """A LIKE pattern for everything under the folder, with LIKE's own wildcards in its name taken literally."""
    escaped = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}/%"


def data_marker(source_data: Path) -> str:
    """The marker the old data directory has, to put in the new one, or Nextcloud's own text when it has none."""
    for name in (nextcloud.DATA_MARKER, ".ocdata"):
        text = files.read(source_data / name) if (source_data / name).is_file() else None
        if text:
            return text
    return nextcloud.DATA_MARKER_TEXT


def is_data_directory(path: Path) -> bool:
    """Whether the directory looks like a Nextcloud's data directory: it has the marker Nextcloud puts there."""
    return any((path / name).is_file() for name in (nextcloud.DATA_MARKER, ".ocdata"))
