"""mailctl queue: Postfix's queue of mail waiting to be sent, and who runs into a sending limit."""

from datetime import datetime, timezone

from .. import ui
from ..core import limits, queue
from ..core.activity import MailLog
from ..core.config import Config
from ..session import open_session
from .shared import group

app = group("Watch outgoing mail: the queue, and who runs into a sending limit.")


@app.command()
def check() -> None:
    """Warn by mail when a lot of mail is waiting to be sent, or when someone runs into a sending limit.

    A long queue usually means one account or website is sending a lot of mail, often spam after its password was
    guessed or the site was broken into. From queue_warn_at messages (100 unless the playbook says otherwise) this
    mails queue_warn_to who the waiting mail is from, and again every few hours while the queue stays that long.

    It also mails queue_warn_to who ran into a sending limit in the last hour: an account, a domain, a website or
    all websites together. About one that keeps running into it, again every few hours.

    The playbook runs this every 10 minutes (systemctl status mailctl-queue-check.timer).

    [dim]Example:[/] mailctl queue check
    """
    now = datetime.now(timezone.utc)
    with open_session() as session:
        settings = session.config
        _check_queue(settings, now)
        _check_limits(settings, now)


def _check_queue(settings: Config, now: datetime) -> None:
    messages = queue.queued()
    state = settings.queue_warning_state
    if len(messages) < settings.queue_warn_at:
        queue.forget_warning(state)
        ui.success(f"{ui.plural(len(messages), 'message')} waiting; the warning starts at {settings.queue_warn_at}.")
        return
    subject, text = queue.warning(settings, messages, now)
    ui.warn(subject)
    ui.line(text.rstrip())
    if not settings.queue_warn_to:
        ui.note("Nobody to warn: queue_warn_to isn't set (mail_queue_warn_to in the playbook).")
        return
    warned = queue.last_warning(state)
    if warned and now - warned < queue.WARN_AGAIN:
        ui.note(f"{settings.queue_warn_to} was warned {ui.moment(warned, now)}; again from "
                f"{(warned + queue.WARN_AGAIN).astimezone():%H:%M} while it stays this long.")
        return
    queue.send_warning(settings, subject, text)
    queue.remember_warning(now, state)
    ui.success(f"Warned {settings.queue_warn_to}.")


def _check_limits(settings: Config, now: datetime) -> None:
    log = MailLog(settings.mail_logs)
    found = limits.hits(log, settings.hostname, now)
    for path in log.unreadable:
        ui.warn(f"Can't read {path}: who ran into a sending limit may be missing.")
    state = settings.limit_warning_state
    warned = limits.last_warnings(state)
    new = limits.to_warn(found, warned, now)
    if not any(now - hit.last <= limits.RECENT for hit in found):
        ui.success("Nobody ran into a sending limit in the last hour.")
        return
    if not new:
        ui.note("Senders ran into a sending limit in the last hour; "
                f"{settings.queue_warn_to or 'nobody'} was warned about each of them in the last 4 hours.")
        return
    subject, text = limits.warning(settings, new)
    ui.warn(subject)
    ui.line(text.rstrip())
    if not settings.queue_warn_to:
        ui.note("Nobody to warn: queue_warn_to isn't set (mail_queue_warn_to in the playbook).")
        return
    queue.send_warning(settings, subject, text)
    limits.remember_warnings({**warned, **{hit.key: now for hit in new}}, now, state)
    ui.success(f"Warned {settings.queue_warn_to}.")
