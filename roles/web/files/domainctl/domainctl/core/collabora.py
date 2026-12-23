"""Collabora Online on this server, as the Nextclouds domainctl keeps use it: which of them it lets in.

Collabora refuses to open a document for a Nextcloud that isn't in its settings (storage, wopi, alias_groups). Each
Nextcloud domainctl keeps gets a group of its own there, with its one name in it, when it is set up, and loses it
when it is taken off the server. The rest of the file is not domainctl's: the office role or a person set it up,
and a new version of Collabora's package brings new settings in it. So the file is read, that one list is changed,
and it is written back with everything else where it was, comments and all. A group somebody added by hand, for a
Nextcloud domainctl doesn't keep, stays.
"""

import re
import shutil
from pathlib import Path
from xml.dom import minidom
from xml.dom.minidom import Document, Element
from xml.parsers.expat import ExpatError

from serverctl import files, system
from serverctl.errors import CtlError

from ..config import Config

MODE = 0o640  # what the package gives the settings file: coolwsd's own user reads it, nobody else
INDENT = "\t"  # what coolwsd's own tools write; only used where the file gives nothing to copy
GROUPS = ("storage", "wopi", "alias_groups")


def present(config: Config) -> bool:
    """Whether this server has a Collabora its Nextclouds open documents in."""
    return bool(config.office_host) and bool(shutil.which("coolwsd")) and config.coolwsd_config.is_file()


def host_pattern(host: str) -> str:
    r"""A Nextcloud's name as Collabora matches it: the host part is a regular expression, so the dots are escaped. A
    dot would otherwise stand for any character, and cloudXexample.nl would be let in too."""
    return f"https://{re.escape(host)}:443"


def lets_in(config: Config, host: str) -> bool:
    return host_pattern(host) in allowed(read(config.coolwsd_config))


def allow(config: Config, host: str) -> bool:
    """Lets the Nextcloud at this name in. Returns whether the settings changed; coolwsd reads them when it
    restarts."""
    document = read(config.coolwsd_config)
    pattern = host_pattern(host)
    if pattern in allowed(document):
        return False
    groups = _element(document, document.documentElement, GROUPS)
    _add_group(document, groups, pattern)
    return files.replace_keeping_owner(config.coolwsd_config, render(document), MODE)


def disallow(config: Config, host: str) -> bool:
    """Takes the Nextcloud at this name out again. Returns whether the settings changed."""
    document = read(config.coolwsd_config)
    groups = _find(document.documentElement, GROUPS)
    pattern = host_pattern(host)
    if groups is None:
        return False
    changed = False
    for group in _children(groups, "group"):
        if [_text_of(found).strip() for found in _children(group, "host")] == [pattern]:
            before = group.previousSibling
            groups.removeChild(group)
            if before is not None and _is_blank(before):
                groups.removeChild(before)
            changed = True
    return changed and files.replace_keeping_owner(config.coolwsd_config, render(document), MODE)


def restart(config: Config) -> None:
    """Restarts coolwsd, so it reads its settings again. A document somebody has open is closed and their last few
    seconds of typing are lost, so this only runs when the settings really changed."""
    system.run("systemctl", "restart", config.coolwsd_service)


def allowed(document: Document) -> list[str]:
    """The names Collabora lets in now, as they are written in the settings."""
    groups = _find(document.documentElement, GROUPS)
    if groups is None:
        return []
    return [_text_of(host).strip() for group in _children(groups, "group") for host in _children(group, "host")]


def read(path: Path) -> Document:
    try:
        return minidom.parse(str(path))
    except FileNotFoundError:
        raise CtlError(f"There are no Collabora settings at {path}.") from None
    except OSError as error:
        raise CtlError(f"Can't read {path}: {error.strerror}.") from None
    except ExpatError as error:
        raise CtlError(f"{path} isn't valid XML: {error}.",
                       hint="Put Collabora's own file back (coolwsd.xml.dist, next to it) and run this again.") \
            from None


def render(document: Document) -> str:
    """The document as text, laid out as coolwsd's own file is. toxml() on the whole would put an <?xml?> line at
    the top the file doesn't have, and drop the line breaks between the comment at the top and the settings."""
    before = "".join(f"{node.toxml()}\n" for node in document.childNodes if node is not document.documentElement)
    return f"{before}{document.documentElement.toxml()}\n"


# --- The XML itself ------------------------------------------------------------------------------------------

def _children(parent: Element, name: str) -> list[Element]:
    return [node for node in parent.childNodes if node.nodeType == node.ELEMENT_NODE and node.tagName == name]


def _find(parent: Element, path: tuple[str, ...]) -> Element | None:
    """The element at the path, followed step by step: coolwsd's settings hold more than one element of some
    names, and a search by name would find the wrong one."""
    found = parent
    for name in path:
        children = _children(found, name)
        if not children:
            return None
        found = children[0]
    return found


def _element(document: Document, parent: Element, path: tuple[str, ...]) -> Element:
    """The element at the path, added where it is missing."""
    found = parent
    for name in path:
        children = _children(found, name)
        if children:
            found = children[0]
            continue
        element = document.createElement(name)
        _append(document, found, element)
        found = element
    return found


def _add_group(document: Document, groups: Element, pattern: str) -> None:
    """A group with one host in it, after the ones there, indented as they are."""
    inside, _ = _indents(groups)
    host = document.createElement("host")
    host.setAttribute("allow", "true")
    host.appendChild(document.createTextNode(pattern))
    group = document.createElement("group")
    group.appendChild(document.createTextNode(inside + INDENT))
    group.appendChild(host)
    group.appendChild(document.createTextNode(inside))
    _append(document, groups, group)


def _append(document: Document, parent: Element, element: Element) -> None:
    """The element at the end of the parent, on a line of its own with the indentation its neighbours have."""
    inside, closing = _indents(parent)
    while parent.lastChild is not None and _is_blank(parent.lastChild):
        parent.removeChild(parent.lastChild)
    parent.appendChild(document.createTextNode(inside))
    parent.appendChild(element)
    parent.appendChild(document.createTextNode(closing))


def _indents(parent: Element) -> tuple[str, str]:
    """The whitespace before a child of this element, and before its own closing tag."""
    closing = _indent_before(parent)
    inside = next((_indent_before(node) for node in parent.childNodes if node.nodeType == node.ELEMENT_NODE),
                  closing + INDENT)
    return inside, closing


def _indent_before(element: Element) -> str:
    before = element.previousSibling
    if before is None or before.nodeType != before.TEXT_NODE or not _is_blank(before):
        return ""
    return "\n" + before.data.rpartition("\n")[2]


def _is_blank(node) -> bool:
    return node.nodeType == node.TEXT_NODE and not node.data.strip()


def _text_of(element: Element) -> str:
    return "".join(node.data for node in element.childNodes if node.nodeType == node.TEXT_NODE)
