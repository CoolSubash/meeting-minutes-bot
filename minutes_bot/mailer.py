"""Transactional email through Azure Communication Services (about $0.00025 per email)."""
from __future__ import annotations

import html as html_lib
import logging
import os

from .events import log_event


def email_configured() -> bool:
    return bool(os.environ.get("ACS_CONNECTION_STRING") and os.environ.get("EMAIL_SENDER"))


def send_email(to: str | list[str], subject: str, text: str, html: str, reply_to: str | None = None) -> bool:
    """Send one email. Returns False (and logs) instead of raising, so callers never leak errors."""
    if not email_configured():
        log_event("email.not_configured", logging.WARNING, subject=subject)
        return False
    from azure.communication.email import EmailClient

    client = EmailClient.from_connection_string(os.environ["ACS_CONNECTION_STRING"])
    message = {
        "senderAddress": os.environ["EMAIL_SENDER"],
        "recipients": {"to": [{"address": address} for address in ([to] if isinstance(to, str) else to)]},
        "content": {"subject": subject, "plainText": text, "html": html},
    }
    if reply_to:
        message["replyTo"] = [{"address": reply_to}]
    try:
        result = client.begin_send(message).result(timeout=30)
    except Exception as error:  # noqa: BLE001
        log_event("email.failed", logging.WARNING, subject=subject, error=type(error).__name__)
        return False
    ok = (result or {}).get("status") == "Succeeded"
    log_event("email.sent" if ok else "email.failed", logging.INFO if ok else logging.WARNING,
              subject=subject)
    return ok


def send_password_reset(to: str, name: str, link: str, minutes: int) -> bool:
    safe_name, safe_link = html_lib.escape(name), html_lib.escape(link, quote=True)
    text = (f"Hi {name},\n\nSomeone asked to reset the password for your Meeting Minutes Bot account.\n"
            f"Open this link within {minutes} minutes to choose a new password:\n\n{link}\n\n"
            "If this wasn't you, ignore this email. Your password won't change.\n")
    html = (f"<p>Hi {safe_name},</p><p>Someone asked to reset the password for your Meeting Minutes Bot "
            f"account. This link works once, for {minutes} minutes:</p>"
            f'<p><a href="{safe_link}" style="background:#0f5c4d;color:#fff;padding:10px 16px;'
            f'border-radius:8px;text-decoration:none">Choose a new password</a></p>'
            "<p>If this wasn't you, ignore this email. Your password won't change.</p>")
    return send_email(to, "Reset your Meeting Minutes Bot password", text, html)


BUTTON = ("background:#0f5c4d;color:#fff;padding:10px 16px;border-radius:8px;"
          "text-decoration:none;display:inline-block")


def _item_line(item: dict) -> str:
    who = item.get("owner") or "Unassigned"
    due = item.get("due_date") or "no date"
    return f"{item['task']} ({who}, due {due})"


def send_minutes(to: list[str], sender_name: str, sender_email: str, meeting: dict, note: str) -> bool:
    """Email a meeting's decisions and action items to the people who were there."""
    esc = html_lib.escape
    decisions = [d["text"] for d in meeting.get("decisions", [])]
    items = meeting.get("action_items", [])
    text = [f"{sender_name} shared the minutes of \"{meeting['title']}\" ({meeting['meeting_date']}).", ""]
    if note:
        text += [note, ""]
    text += ["Decisions:"] + [f"- {d}" for d in decisions or ["None recorded"]] + ["", "Action items:"]
    text += [f"- {_item_line(i)}" for i in items] or ["- None"]
    html = [f"<p><b>{esc(sender_name)}</b> shared the minutes of <b>{esc(meeting['title'])}</b> "
            f"({esc(meeting['meeting_date'])}).</p>"]
    if note:
        html.append(f'<p style="padding:10px 14px;border-left:3px solid #0f5c4d;background:#f0ece2">{esc(note)}</p>')
    html.append("<h3>Decisions</h3><ul>" + "".join(f"<li>{esc(d)}</li>" for d in decisions or ["None recorded"]) + "</ul>")
    html.append("<h3>Action items</h3><table cellpadding=6 style=\"border-collapse:collapse\">"
                "<tr><th align=left>Task</th><th align=left>Owner</th><th align=left>Due</th></tr>"
                + "".join(f"<tr><td>{esc(i['task'])}</td><td>{esc(i.get('owner') or 'Unassigned')}</td>"
                          f"<td>{esc(i.get('due_date') or '-')}</td></tr>" for i in items)
                + "</table>")
    html.append(f"<p style=\"color:#5c6763;font-size:13px\">Sent with Meeting Minutes Bot. "
                f"Reply to this email to reach {esc(sender_name)}.</p>")
    return send_email(to, f"Minutes: {meeting['title']}", "\n".join(text), "".join(html), reply_to=sender_email)


def send_task_reminder(to: str, name: str, tasks: list[dict], link: str) -> bool:
    """The day-before reminder: every open task due tomorrow, grouped in one email."""
    esc = html_lib.escape
    count = f"{len(tasks)} task{'s' if len(tasks) != 1 else ''}"
    text = [f"Hi {name},", "", f"{count} from your meetings {'is' if len(tasks) == 1 else 'are'} due tomorrow:", ""]
    text += [f"- {_item_line(t)} - from \"{t['meeting_title']}\"" for t in tasks]
    text += ["", f"Open your tasks: {link}", "", "Turn these emails off in your account settings."]
    rows = "".join(f"<li><b>{esc(t['task'])}</b> &middot; {esc(t.get('owner') or 'Unassigned')} "
                   f"<span style=\"color:#5c6763\">({esc(t['meeting_title'])})</span></li>" for t in tasks)
    html = (f"<p>Hi {esc(name)},</p><p>{count} from your meetings "
            f"{'is' if len(tasks) == 1 else 'are'} due <b>tomorrow</b>:</p><ul>{rows}</ul>"
            f'<p><a href="{esc(link, quote=True)}" style="{BUTTON}">Open my tasks</a></p>'
            "<p style=\"color:#5c6763;font-size:13px\">You can turn these reminders off in your account settings.</p>")
    return send_email(to, f"Due tomorrow: {count}", "\n".join(text), html)
