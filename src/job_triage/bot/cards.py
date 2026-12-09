"""Card and message texts with their buttons. Pure functions: no Telegram calls here.

Titles, companies and gate reasons come from untrusted postings, so every value is
HTML-escaped before it goes into a message (parse mode HTML).
"""

from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from job_triage.db.tables import ApplicationRow, JobRow
from job_triage.graph.state import ReviewAction
from job_triage.labels import Agreement
from job_triage.models import GATE_DECISIONS, REVIEW_LABELS, JobState, ReviewLabel

# Telegram allows 64 bytes of callback data: "l:<action>:<first 48 chars of job id>".
JOB_ID_PREFIX = 48

GATE_ICONS = {"apply": "🟢", "reject": "🔴", "unclear": "🟡"}
LABEL_TEXT: dict[str, str] = {"apply": "✅ Apply", "skip": "⛔ Skip", "not_sure": "🤔 Not sure"}


REVIEW_TEXT: dict[str, str] = {
    "sent": "✅ Sent",
    "edit": "✏️ Edit letter",
    "regenerate": "🔄 Regenerate",
    "decline": "⛔ Decline",
}
# The line under a review card once the job has left the review.
REVIEW_OUTCOME: dict[str, str] = {
    JobState.SUBMITTED: "✅ You applied. Saved.",
    JobState.SKIPPED: "⛔ Declined.",
    JobState.TO_DRAFT: "🔄 Writing a new letter; a new card will follow.",
}
INJECTION_WARNING = "⚠️ <b>The posting may contain instructions for the AI.</b> Read it yourself."
# The edit prompt ends with this marker and the job id, so their reply can be matched to
# the job without keeping any state in the bot.
EDIT_REF = "ref: "


class ReviewCallback(CallbackData, prefix="r"):
    action: ReviewAction
    job: str  # job id prefix


class LabelCallback(CallbackData, prefix="l"):
    action: ReviewLabel
    job: str  # job id prefix


def keyboard(job_id: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for action in REVIEW_LABELS:
        b.button(
            text=LABEL_TEXT[action],
            callback_data=LabelCallback(action=action, job=job_id[:JOB_ID_PREFIX]),
        )
    b.adjust(3)
    return b.as_markup()


def _link(url: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{escape(url)}</a>'


def card_text(job: JobRow, label: str | None = None) -> str:
    gate = job.gate_result or {}
    decision = str(gate.get("decision", "?"))
    lines = [
        f"<b>{escape(job.title)}</b>",
        escape(job.company or "company not stated"),
        _link(job.url),
        "",
        f"{GATE_ICONS.get(decision, '⚪')} Gate: <b>{escape(decision)}</b>. "
        f"{escape(str(gate.get('reason', '')))}",
    ]
    if job.page_status == "ok":
        lines.append("📄 Full description read from the linked page.")
    elif job.page_status:
        lines.append(f"📄 Linked page not read ({escape(job.page_status)}): post text only.")
    if gate.get("injection_suspected"):
        lines.append(INJECTION_WARNING)
    if job.state == JobState.ASK_GATE:
        lines.append("❓ The gate is unsure: Apply / Skip decides; Not sure keeps it waiting.")
    if label:
        outcome = {
            JobState.SHORTLISTED: " → shortlisted",
            JobState.REJECTED: " → rejected",
            JobState.TO_DRAFT: " → writing a letter",
        }.get(JobState(job.state), "")
        lines += ["", f"Your label: {LABEL_TEXT[label]}{outcome}"]
    return "\n".join(lines)


def stats_text(a: Agreement) -> str:
    total = sum(a.labels.values())
    if total == 0:
        return "No labels yet."
    lines = [
        f"<b>Labels: {total}</b> (apply {a.labels['apply']}, skip {a.labels['skip']}, "
        f"not sure {a.labels['not_sure']})",
    ]
    if a.decided:
        lines.append(
            f"Gate agrees on {a.agreed} of {a.decided} apply/skip labels "
            f"({a.agreed / a.decided:.0%})."
        )
    if a.labels["apply"]:
        lines.append(
            f"Gate rejected {a.missed_apply} of {a.labels['apply']} jobs you labeled apply."
        )
    lines += ["", "<b>You \\ gate</b>: apply / unclear / reject"]
    for label in REVIEW_LABELS:
        row = " / ".join(str(a.confusion[(label, d)]) for d in GATE_DECISIONS)
        lines.append(f"{LABEL_TEXT[label]}: {row}")
    return "\n".join(lines)


def review_keyboard(job_id: str, regenerations_left: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    actions: list[ReviewAction] = ["sent", "edit", "decline"]
    if regenerations_left > 0:
        actions.insert(2, "regenerate")
    for action in actions:
        b.button(
            text=REVIEW_TEXT[action],
            callback_data=ReviewCallback(action=action, job=job_id[:JOB_ID_PREFIX]),
        )
    b.adjust(2)
    return b.as_markup()


def how_to_apply(job: JobRow) -> str:
    """Where they apply by hand. The target was copied from the post and validated by
    the extract node; it is shown, never used by the system."""
    target = job.apply_target
    match job.apply_channel:
        case "email" if target:
            return f"email <code>{escape(target)}</code>"
        case "tg_contact" if target:
            return f"Telegram {escape(target)}"
        case "ats_form" if target:
            return f"form {_link(target)}"
    return "see the post"


def review_text(
    job: JobRow, app: ApplicationRow, earlier: list[ApplicationRow], *, edited: bool = False
) -> str:
    """The review card: what the job is, how to apply and what to look at in the letter.
    `earlier` are other applications to the same company."""
    gate = job.gate_result or {}
    lines = [
        "📝 <b>Letter ready</b>",
        f"<b>{escape(job.title)}</b>",
        escape(job.company or "company not stated"),
        _link(job.url),
        f"Apply: {how_to_apply(job)}",
    ]
    if job.details_url:
        lines.append(f"Vacancy page: {_link(job.details_url)}")
    if app.review_reason:
        lines += ["", "⚠️ <b>Check the letter:</b>"]
        lines += [f"• {escape(reason)}" for reason in app.review_reason.split(" | ")]
    if gate.get("injection_suspected"):
        lines.append(INJECTION_WARNING)
    for old in earlier:
        when = f" on {old.applied_on:%Y-%m-%d}" if old.applied_on else ""
        outcome = f", {escape(old.outcome)}" if old.outcome else ""
        lines.append(
            f"⚠️ Already applied to this company{when}: {escape(old.title or 'no title')}{outcome}"
        )
    if edited or app.letter_final:
        lines += ["", "✏️ Your edit is saved as the final letter."]
    if outcome_line := REVIEW_OUTCOME.get(job.state):
        lines += ["", outcome_line]
    return "\n".join(lines)


def edit_prompt(job: JobRow) -> str:
    return (
        "✏️ Reply to this message with the corrected letter for "
        f"<b>{escape(job.title)}</b>.\n<code>{EDIT_REF}{escape(job.id[:JOB_ID_PREFIX])}</code>"
    )
