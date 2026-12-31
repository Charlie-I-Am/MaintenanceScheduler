import logging
from datetime import timedelta

from apscheduler.schedulers.background import BackgroundScheduler
from dateutil.relativedelta import relativedelta
from sqlalchemy.orm import joinedload

from .email_utils import EmailError, build_reminder_email, send_email
from .models import EmailSettings, EquipmentGroup, MaintenanceTask, TaskLog, db
from .tz import local_today, utc_now_naive

log = logging.getLogger("maintenance_scheduler")

_scheduler = None

# After a failed send for a given due date, wait this long before retrying so
# a broken SMTP setup doesn't write a new failure log row on every check.
RETRY_AFTER_FAILURE = timedelta(hours=6)


def compute_next_due(current_due, frequency_type, interval, anchor_day=None):
    interval = interval or 1
    if frequency_type == "days":
        return current_due + relativedelta(days=interval)
    if frequency_type == "weeks":
        return current_due + relativedelta(weeks=interval)
    if frequency_type == "months":
        return current_due + relativedelta(months=interval, day=anchor_day)
    if frequency_type == "years":
        return current_due + relativedelta(years=interval, day=anchor_day)
    return current_due  # 'once' - no advance


def send_reminder_for_task(task, settings, manual=False):
    """Send one reminder, log the result, and record the send on success.
    Shared by the scheduler and the 'Send' button. Returns (ok, message)."""
    to_addr = task.notify_email or settings.default_to_email
    subject, text, html = build_reminder_email(task)
    try:
        send_email(settings, to_addr, subject, text, html)
        if not manual or task.days_until_due <= (task.reminder_days_before or 0):
            task.last_sent_at = utc_now_naive()
            task.last_sent_for_due_date = task.next_due_date
    except EmailError as exc:
        db.session.add(
            TaskLog(
                task_id=task.id,
                due_date=task.next_due_date,
                event="reminder_failed",
                note=str(exc)[:500],
            )
        )
        db.session.commit()
        return False, str(exc)

    db.session.add(
        TaskLog(
            task_id=task.id,
            due_date=task.next_due_date,
            event="reminder_sent",
            note=f"{'Manually sent' if manual else 'Sent'} to {to_addr}",
        )
    )
    db.session.commit()
    return True, to_addr


def _recently_failed(task):
    cutoff = utc_now_naive() - RETRY_AFTER_FAILURE
    return (
        db.session.query(TaskLog.id)
        .filter(
            TaskLog.task_id == task.id,
            TaskLog.due_date == task.next_due_date,
            TaskLog.event == "reminder_failed",
            TaskLog.timestamp >= cutoff,
        )
        .first()
        is not None
    )


def check_and_send_reminders(app):
    """Runs periodically. Sends reminder emails for tasks entering their
    reminder window, and logs the send so we don't email twice for the
    same due-date occurrence."""
    with app.app_context():
        settings = EmailSettings.get()
        if not settings.smtp_host:
            log.info("SMTP not configured; skipping reminder check.")
            return

        today = local_today()
        tasks = (
            MaintenanceTask.query.filter_by(active=True)
            .options(
                joinedload(MaintenanceTask.equipment),
                joinedload(MaintenanceTask.group).selectinload(
                    EquipmentGroup.equipment
                ),
            )
            .all()
        )
        for task in tasks:
            days_until = (task.next_due_date - today).days
            already_sent = task.last_sent_for_due_date == task.next_due_date
            if already_sent or days_until > (task.reminder_days_before or 0):
                continue
            if _recently_failed(task):
                continue

            ok, info = send_reminder_for_task(task, settings)
            if ok:
                log.info(
                    "Sent reminder for task %s (%s) to %s", task.id, task.title, info
                )
            else:
                log.warning("Failed to send reminder for task %s: %s", task.id, info)


def init_scheduler(app):
    """Start the background reminder job.

    NOTE: this must run in exactly ONE process. The Dockerfile runs gunicorn
    with --workers 1 (use --threads for concurrency); with several workers
    each would start its own scheduler and reminders could be sent twice.
    """
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    with app.app_context():
        settings = EmailSettings.get()

    interval = max(5, settings.check_interval_minutes or 60)

    scheduler = BackgroundScheduler(daemon=True)
    scheduler.add_job(
        func=lambda: check_and_send_reminders(app),
        trigger="interval",
        minutes=interval,
        id="reminder_check",
        coalesce=True,
        misfire_grace_time=300,  # Allow job to run up to this amount late in seconds
        replace_existing=True,
    )
    scheduler.start()
    _scheduler = scheduler

    # Run an initial check shortly after startup
    scheduler.add_job(
        func=lambda: check_and_send_reminders(app),
        trigger="date",
        id="reminder_check_initial",
        misfire_grace_time=None,
    )

    return scheduler


def reschedule(app):
    """Call after the user changes the check interval in Settings."""
    if _scheduler is None:
        return
    with app.app_context():
        settings = EmailSettings.get()
    interval = max(5, settings.check_interval_minutes or 60)
    _scheduler.reschedule_job("reminder_check", trigger="interval", minutes=interval)
