"""mailctl limit: how many recipients an account or a domain may send to."""

from typing import Annotated, Optional

import typer

from .. import ui
from ..core import names, ownlimits
from ..core.errors import MailctlError
from ..session import open_session
from .shared import ask_target, group

app = group("Show and change how many recipients an account or a domain may send mail to.")

Target = Annotated[Optional[str], typer.Argument(
    metavar="[TARGET]", help="An address or a domain. Asked for when left out.", show_default=False)]
ShownTarget = Annotated[Optional[str], typer.Argument(
    metavar="[TARGET]", help="An address or a domain. Everything that is set when left out.", show_default=False)]
Hour = Annotated[Optional[int], typer.Option(
    "--hour", metavar="NUMBER", help="Recipients an hour. Stays as it was when left out.", show_default=False)]
Day = Annotated[Optional[int], typer.Option(
    "--day", metavar="NUMBER", help="Recipients a day. Stays as it was when left out.", show_default=False)]

SOURCES = {"own": "mailctl limit", "playbook": "the playbook, for this account", "default": "the playbook"}


@app.command()
def show(target: ShownTarget = None) -> None:
    """Show the sending limits of an account or a domain, or everything that was set.

    [dim]Example:[/] mailctl limit show info@example.nl
    """
    with open_session() as session:
        own = ownlimits.read(session.config)
        if target is not None:
            shown = [(name := ask_target(session, target, "", "TARGET"), name)]
        else:
            shown = [("every account", "@"), ("every domain, its accounts together", ".")]
            shown += [(name, name) for name in sorted({*own, *session.config.send_limits_by_account})]
        rows = [(label, ownlimits.applied(session.config, name, own)) for label, name in shown]
    table = ui.table("For", "Recipients at most", "Set in")
    for label, applied in rows:
        ui.add_row(table, label, describe(applied.limits), SOURCES[applied.source])
    ui.console.print(table)


@app.command(name="set")
def set_(target: Target = None, hour: Hour = None, day: Day = None) -> None:
    """Give an account or a domain sending limits of its own, in place of the playbook's.

    An account with its own limits doesn't count toward its domain's. The accounts of a domain keep the limit each
    of them has: for a mailing from one account, give that account its own limits.

    [dim]Example:[/] mailctl limit set news@example.nl --hour 500 --day 2000

    [dim]All accounts of a domain together:[/] mailctl limit set example.nl --hour 300 --day 3000
    """
    if hour is None and day is None:
        raise MailctlError("The new limit is missing.", hint="Give --hour, --day or both, like --hour 500 --day 2000.")
    with open_session() as session:
        target = ask_target(session, target, "Address or domain", "TARGET")
        changed = ownlimits.set_limits(session.config, target, hour, day)
        limits = ownlimits.applied(session.config, target).limits
    whose = target if names.is_address(target) else f"{target}, all its accounts together,"
    message = f"may send to {describe(limits)}."
    (ui.success if changed else ui.note)(f"{whose} {'' if changed else 'already '}{message}")


@app.command()
def unset(target: Target = None) -> None:
    """Put an account or a domain back on the playbook's sending limits.

    [dim]Example:[/] mailctl limit unset news@example.nl
    """
    with open_session() as session:
        target = ask_target(session, target, "Address or domain", "TARGET")
        changed = ownlimits.unset(session.config, target)
        limits = ownlimits.applied(session.config, target).limits
    if changed:
        ui.success(f"{target} has the playbook's limits again: {describe(limits)}.")
    else:
        ui.warn(f"{target} has no sending limits of its own.")


@app.command()
def sync() -> None:
    """Write the rules for postfwd again. The playbook runs this after it changed its own limits.

    [dim]Example:[/] mailctl limit sync
    """
    with open_session() as session:
        changed = ownlimits.sync(session.config)
    if changed:
        ui.success("Wrote the sending limits for postfwd.")
    else:
        ui.note("The sending limits for postfwd are up to date.")


def describe(limits: ownlimits.Limits) -> str:
    """Like "30 recipients an hour and 300 a day"."""
    if not limits:
        return "any number of recipients"
    first, *rest = [(limit.recipients, "an hour" if limit.seconds == ownlimits.HOUR else
                     "a day" if limit.seconds == ownlimits.DAY else f"per {ui.duration(limit.seconds)}")
                    for limit in limits]
    return " and ".join([f"{ui.plural(first[0], 'recipient')} {first[1]}", *(f"{count} {per}" for count, per in rest)])
