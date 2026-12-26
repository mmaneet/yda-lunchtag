"""Outbound notifications: pairing emails to members, a Slack announcement,
and the weekly admin reminder.

Dry-run by default: with no SMTP_* / SLACK_WEBHOOK_URL env vars set, sends are
logged and counted but nothing leaves the machine. On top of that, the master
switch is the app_settings key "notifications_enabled" (config-as-data,
default off) — flip it with `python -m portal.cli notifications on`.
"""

from __future__ import annotations

import logging
import os
import smtplib
from email.message import EmailMessage

log = logging.getLogger(__name__)

NOTIFICATIONS_ENABLED_KEY = "notifications_enabled"
EMAIL_SUBJECT_KEY = "pairing_email_subject"
EMAIL_TEMPLATE_KEY = "pairing_email_template"

DEFAULT_EMAIL_SUBJECT = "Your LunchTag pairing this week"

# The board's template, as sandboxed Jinja. Admins can edit the stored copy
# on the admin Email-template page; an empty stored value means this default.
DEFAULT_EMAIL_TEMPLATE = """\
Hey {{ first_name }}!

Your Lunchtag {{ "pairings" if partners|length > 1 else "pairing" }} for this week \
{{ "are" if partners|length > 1 else "is" }}: {{ partner_names }}.\
{% for p in partners %}{% if p.info %}\
{% if partners|length > 1 %} About {{ p.name }}: {% else %} Some quick info about them: {% endif %}\
{{ p.info }}{% endif %}{% endfor %} Have fun! Reach out to board if you have any questions.

As usual, this email was sent automatically from {{ website_url }}. Check the lunchtag page on the website to opt-out!

Have a great lunchtag,
Maneet Mehta
YDA Social Chair"""


def base_url() -> str:
    return os.environ.get("PORTAL_BASE_URL", "https://lunchtag.yaledebate.org").rstrip("/")


PAUSED_UNTIL_KEY = "notifications_paused_until"  # ISO date, e.g. 2027-01-17


def paused_until(db_path=None):
    """The date notifications resume, if a pause is in effect today (UTC);
    otherwise None. The pause ends by itself — on that date sends work again."""
    from datetime import date, datetime, timezone

    from portal.auth import store

    raw = store.get_setting(PAUSED_UNTIL_KEY, default="", db_path=db_path) or ""
    try:
        until = date.fromisoformat(raw.strip())
    except ValueError:
        return None
    return until if datetime.now(timezone.utc).date() < until else None


def set_paused_until(until, db_path=None) -> None:
    """Pause all notifications until this date (a date or ISO string); pass
    None to clear the pause."""
    from datetime import date

    from portal.auth import store

    if until is None:
        value = ""
    else:
        value = (until if isinstance(until, date) else date.fromisoformat(str(until))).isoformat()
    store.set_setting(PAUSED_UNTIL_KEY, value, db_path=db_path)


def notifications_enabled(db_path=None) -> bool:
    """True when the master switch is on and no pause is in effect."""
    from portal.auth import store

    if store.get_setting(NOTIFICATIONS_ENABLED_KEY, db_path=db_path) != "1":
        return False
    return paused_until(db_path=db_path) is None


def status_text(db_path=None) -> str:
    """One line describing whether sends will happen, for flashes and the CLI."""
    from portal.auth import store

    if store.get_setting(NOTIFICATIONS_ENABLED_KEY, db_path=db_path) != "1":
        return "Notifications are off — enable with: python -m portal.cli notifications on"
    until = paused_until(db_path=db_path)
    if until is not None:
        return (f"Notifications are paused until {until:%B %-d, %Y} and resume on their own that day "
                "(change with: python -m portal.cli notifications pause|resume).")
    return "Notifications are on."


def set_notifications_enabled(enabled: bool, db_path=None) -> None:
    from portal.auth import store

    store.set_setting(NOTIFICATIONS_ENABLED_KEY, "1" if enabled else "0", db_path=db_path)


# --- transports -------------------------------------------------------------


def _build_message(to: str, subject: str, body: str, from_addr: str | None = None) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = from_addr or os.environ.get("MAIL_FROM", os.environ.get("SMTP_USERNAME", ""))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    return msg


def _send_via_gmail(msg: EmailMessage, client_id: str, client_secret: str, refresh_token: str) -> str:
    """Send through the Gmail API as the account that granted the refresh
    token (gmail.send scope only — the portal cannot read mail)."""
    import base64

    import requests

    token_resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=15,
    )
    token_resp.raise_for_status()
    access_token = token_resp.json()["access_token"]
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    send_resp = requests.post(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        headers={"Authorization": f"Bearer {access_token}"},
        json={"raw": raw},
        timeout=20,
    )
    send_resp.raise_for_status()
    return "sent"


def sender_info(db_path=None) -> dict:
    """Which account outgoing email comes from, for the admin page.
    mode: 'connected' (an admin linked their address on the site),
    'server' (credentials in Railway env vars), or 'none' (dry-run)."""
    from portal import mail_sender

    if os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"):
        email = mail_sender.connected_email(db_path=db_path)
        if email:
            return {"mode": "connected", "email": email}
    if all(os.environ.get(k) for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")):
        return {"mode": "server", "email": os.environ.get("MAIL_FROM", "")}
    if os.environ.get("SMTP_HOST"):
        return {"mode": "server", "email": os.environ.get("MAIL_FROM", os.environ.get("SMTP_USERNAME", ""))}
    return {"mode": "none", "email": ""}


def send_email(to: str, subject: str, body: str, db_path=None) -> str:
    """Send one email; returns 'sent' or 'dry-run' (nothing configured).
    Transport preference: the admin-connected sending account (Message
    templates page) > Gmail API credentials in env vars > SMTP. A connected
    account that fails raises rather than silently sending from someone
    else's address; the run summary counts it and the admin reconnects."""
    from portal import mail_sender

    web_client = os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET")
    creds = mail_sender.credentials(db_path=db_path) if web_client else None
    if creds:
        email, refresh_token = creds
        return _send_via_gmail(
            _build_message(to, subject, body, from_addr=email),
            os.environ["GOOGLE_CLIENT_ID"], os.environ["GOOGLE_CLIENT_SECRET"], refresh_token,
        )
    if all(os.environ.get(k) for k in ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")):
        return _send_via_gmail(
            _build_message(to, subject, body),
            os.environ["GMAIL_CLIENT_ID"], os.environ["GMAIL_CLIENT_SECRET"],
            os.environ["GMAIL_REFRESH_TOKEN"],
        )
    host = os.environ.get("SMTP_HOST")
    if not host:
        log.info("[dry-run] email to %s: %s", to, subject)
        return "dry-run"
    msg = _build_message(to, subject, body)
    port = int(os.environ.get("SMTP_PORT", "587"))
    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.starttls()
        username = os.environ.get("SMTP_USERNAME")
        if username:
            smtp.login(username, os.environ.get("SMTP_PASSWORD", ""))
        smtp.send_message(msg)
    return "sent"


def post_slack(text: str) -> str:
    """Post the channel announcement. Prefers the bot (SLACK_BOT_TOKEN);
    falls back to an incoming webhook; 'dry-run' when neither is set."""
    from portal import slack

    if slack.enabled():
        return slack.post_channel(text)
    url = os.environ.get("SLACK_WEBHOOK_URL")
    if not url:
        log.info("[dry-run] slack post: %s", text[:120])
        return "dry-run"
    import requests

    resp = requests.post(url, json={"text": text}, timeout=10)
    resp.raise_for_status()
    return "sent"


def send_slack_dm(email: str, text: str, user_id: str | None = None) -> str:
    from portal import slack

    return slack.send_dm(email, text, user_id=user_id)


# --- message builders + senders ---------------------------------------------


def _partner_info_sentences(profile) -> str:
    """The 'quick info' sentences for one partner, per the board's template.
    Sentences whose facts are missing (or major is Undeclared) are dropped."""
    if profile is None:
        return ""
    sentences = []
    if profile.class_year and profile.residential_college:
        sentences.append(
            f"They're in the class of {profile.class_year}, "
            f"in {profile.residential_college} College."
        )
    elif profile.class_year:
        sentences.append(f"They're in the class of {profile.class_year}.")
    elif profile.residential_college:
        sentences.append(f"They're in {profile.residential_college} College.")
    major = (profile.major or "").strip()
    if major and major.lower() != "undeclared":
        studying = f"They're studying {major}"
        second = (profile.second_major or "").strip()
        if second and second.lower() != "undeclared":
            studying += f" and {second}"
        sentences.append(studying + ".")
    if profile.fun_facts:
        sentences.append(f"Some fun facts about them include: {profile.fun_facts}.")
    if profile.dining_hall:
        sentences.append(f"Their favorite dining hall is: {profile.dining_hall}.")
    return " ".join(sentences)


# --- message templates (admin-editable, config-as-data) ---------------------
#
# Every automated message the portal sends is a sandboxed Jinja template
# stored in app_settings under its key (empty/missing = built-in default).
# Admins audit and edit them on the Message templates page. A broken saved
# template can never block a send: rendering falls back to the default.

DEFAULT_DM_TEMPLATE = """\
:sandwich: Hey {{ first_name }}! Your LunchTag pairing this week: *{{ partner_names }}*.
{% for p in partners %}{% if p.info %}{% if partners|length > 1 %}About {{ p.name }}: {% endif %}{{ p.info }}
{% endif %}{% endfor %}Reach out and grab lunch this week! Details + history: {{ website_url }}/lunchtag
_You can turn off Slack notifications on the website's LunchTag page._"""

DEFAULT_CHANNEL_TEMPLATE = """\
:sandwich: *Hey everyone! This week's LunchTag pairings are out!*
{% for group in pairings %}• {{ group | join(' & ') }}
{% endfor %}Check your Slack DMs, email, or the website for your partner's info.
{{ website_url }}/lunchtag
Post a lunch photo here to log it — leaderboard: {{ website_url }}/leaderboard
_Notifications can be disabled on the website's LunchTag page._"""

DEFAULT_REMINDER_SUBJECT = "LunchTag: push this week's pairings"
DEFAULT_REMINDER_BODY = """\
It's Sunday — time to generate and push this week's LunchTag pairings.

Generate: {{ website_url }}/lunchtag/admin/generate

— YDA LunchTag"""

PAIRING_VARIABLES = [
    ("{{ first_name }}", "Recipient's first name"),
    ("{{ partner_names }}", 'Partner name(s), joined with "and"'),
    ("{{ website_url }}", "The portal URL"),
    ("{% for p in partners %} … {% endfor %}",
     "Each partner: p.name, p.class_year, p.residential_college, p.major, "
     "p.second_major, p.fun_facts, p.dining_hall, and p.info (ready-made "
     "quick-info sentences that skip missing fields)"),
]
SITE_VARIABLES = [("{{ website_url }}", "The portal URL")]
CHANNEL_VARIABLES = SITE_VARIABLES + [
    ("{% for group in pairings %} … {% endfor %}",
     "Each group as a list of names — e.g. {{ group | join(' & ') }}"),
    ("{{ pairings | length }}", "Number of groups this week"),
]

TEMPLATES = {
    "pairing_email_subject": {
        "label": "Pairing email — subject", "channel": "Email", "multiline": False,
        "default": DEFAULT_EMAIL_SUBJECT, "variables": PAIRING_VARIABLES, "sample": "pairing",
    },
    "pairing_email_template": {
        "label": "Pairing email — body", "channel": "Email", "multiline": True,
        "default": DEFAULT_EMAIL_TEMPLATE, "variables": PAIRING_VARIABLES, "sample": "pairing",
    },
    "pairing_dm": {
        "label": "Pairing Slack DM", "channel": "Slack DM", "multiline": True,
        "default": DEFAULT_DM_TEMPLATE, "variables": PAIRING_VARIABLES, "sample": "pairing",
    },
    "channel_announcement": {
        "label": "Weekly #lunchtag announcement", "channel": "Slack channel", "multiline": True,
        "default": DEFAULT_CHANNEL_TEMPLATE, "variables": CHANNEL_VARIABLES, "sample": "channel",
    },
    "admin_reminder_subject": {
        "label": "Sunday admin reminder — subject", "channel": "Email", "multiline": False,
        "default": DEFAULT_REMINDER_SUBJECT, "variables": SITE_VARIABLES, "sample": "site",
    },
    "admin_reminder_body": {
        "label": "Sunday admin reminder — body", "channel": "Email", "multiline": True,
        "default": DEFAULT_REMINDER_BODY, "variables": SITE_VARIABLES, "sample": "site",
    },
}


def get_template(key: str, db_path=None) -> str:
    from portal.auth import store

    return store.get_setting(key, db_path=db_path) or TEMPLATES[key]["default"]


def set_template(key: str, value: str, db_path=None) -> None:
    """Store an admin edit; empty means 'use the built-in default'."""
    from portal.auth import store

    if key not in TEMPLATES:
        raise KeyError(key)
    store.set_setting(key, value or "", db_path=db_path)


def _jinja_env():
    # Sandboxed: admin-supplied templates cannot reach Python internals.
    from jinja2.sandbox import SandboxedEnvironment

    return SandboxedEnvironment(autoescape=False)


def render_message(key: str, context: dict, db_path=None) -> str:
    """Render a stored template; on failure fall back to the default so a bad
    edit can never stop a send."""
    try:
        return _jinja_env().from_string(get_template(key, db_path=db_path)).render(**context)
    except Exception:
        log.exception("Template %s failed to render; using default", key)
        return _jinja_env().from_string(TEMPLATES[key]["default"]).render(**context)


SAMPLE_PARTNER = {
    "name": "Handsome Dan",
    "class_year": "2027",
    "residential_college": "Branford",
    "major": "Philosophy",
    "second_major": "Economics",
    "fun_facts": "Has attended every YDA meeting since 1889",
    "dining_hall": "Commons",
}


def _sample_context(kind: str) -> dict:
    if kind == "pairing":
        from portal.domain.models import PlayerProfile

        sample = dict(SAMPLE_PARTNER)
        sample["info"] = _partner_info_sentences(
            PlayerProfile(player_id=0, **{k: v for k, v in SAMPLE_PARTNER.items() if k != "name"})
        )
        return _pairing_context("Ava", [sample])
    if kind == "channel":
        return {"website_url": base_url(),
                "pairings": [["Ava Lin", "Handsome Dan"], ["Ben Ortiz", "Cara Diaz", "Dev Patel"]]}
    return {"website_url": base_url()}


def preview_message(key: str, db_path=None) -> tuple[str, str | None]:
    """(rendered preview with sample data, error or None) — for the admin
    page, where template errors should be visible rather than swallowed."""
    context = _sample_context(TEMPLATES[key]["sample"])
    try:
        return _jinja_env().from_string(get_template(key, db_path=db_path)).render(**context), None
    except Exception as exc:
        return "", f"{type(exc).__name__}: {exc}"


def _pairing_context(first_name: str, partners: list[dict]) -> dict:
    return {
        "first_name": first_name,
        "partners": partners,
        "partner_names": " and ".join(p["name"] for p in partners),
        "website_url": base_url(),
    }


# Thin wrappers kept for the pairing-email call sites and tests.
def get_email_subject(db_path=None) -> str:
    return get_template(EMAIL_SUBJECT_KEY, db_path=db_path)


def get_email_template(db_path=None) -> str:
    return get_template(EMAIL_TEMPLATE_KEY, db_path=db_path)


def set_email_template(subject: str, template: str, db_path=None) -> None:
    set_template(EMAIL_SUBJECT_KEY, subject, db_path=db_path)
    set_template(EMAIL_TEMPLATE_KEY, template, db_path=db_path)


def render_pairing_email(first_name: str, partners: list[dict], db_path=None) -> str:
    return render_message(EMAIL_TEMPLATE_KEY, _pairing_context(first_name, partners), db_path=db_path)


def preview_pairing_email(db_path=None) -> tuple[str, str | None]:
    return preview_message(EMAIL_TEMPLATE_KEY, db_path=db_path)


def _partner_dicts(repo, names, member_ids, pid) -> list[dict]:
    partners = []
    for q in member_ids:
        if q == pid:
            continue
        p = repo.get_profile(q)
        partners.append(
            {
                "name": names.get(q, f"#{q}"),
                "class_year": p.class_year if p else None,
                "residential_college": p.residential_college if p else None,
                "major": p.major if p else None,
                "second_major": p.second_major if p else None,
                "fun_facts": p.fun_facts if p else None,
                "dining_hall": p.dining_hall if p else None,
                "info": _partner_info_sentences(p),
            }
        )
    return partners


def render_pairing_dm(first_name: str, partners: list[dict], db_path=None) -> str:
    return render_message("pairing_dm", _pairing_context(first_name, partners), db_path=db_path)


ALL_CHANNELS = ("email", "dm", "channel")


def send_pairing_notifications(repo, session_id: int, db_path=None, channels=ALL_CHANNELS) -> dict:
    """Notify every linked member of their partner(s): email and/or Slack DM
    per their toggles, plus a channel announcement. `channels` selects which
    of email / dm / channel to send (resends can target just one). Returns
    counts for the admin summary."""
    from portal.auth import store

    channels = set(channels)
    pairing_session = repo.get_session(session_id)
    names = repo.display_names()
    emails = store.emails_by_player(db_path=db_path)
    slack_ids = store.slack_users_by_player(db_path=db_path)
    counts = {
        "emails_sent": 0, "emails_dry_run": 0, "members_without_email": 0, "opted_out": 0,
        "dms_sent": 0, "dms_dry_run": 0, "dms_no_slack_user": 0, "dms_opted_out": 0,
    }
    pair_lines = []
    for group in pairing_session.groups:
        pair_lines.append(" & ".join(names.get(pid, f"#{pid}") for pid in group.member_ids))
        for pid in group.member_ids:
            to = emails.get(pid)
            if not to:
                counts["members_without_email"] += 1
                continue
            profile = repo.get_profile(pid)
            partners = _partner_dicts(repo, names, group.member_ids, pid)
            first_name = names.get(pid, "there").split()[0]
            if "email" not in channels:
                pass
            elif profile is None or profile.email_notifications:
                body = render_pairing_email(first_name, partners, db_path=db_path)
                try:
                    result = send_email(to, get_email_subject(db_path=db_path), body, db_path=db_path)
                except Exception:
                    log.exception("Email to %s failed", to)
                    result = "failed"
                counts["emails_sent" if result == "sent" else "emails_dry_run"] += 1
            else:
                counts["opted_out"] += 1
            if "dm" not in channels:
                pass
            elif profile is None or profile.slack_notifications:
                try:
                    result = send_slack_dm(
                        to, render_pairing_dm(first_name, partners, db_path=db_path),
                        user_id=slack_ids.get(pid),
                    )
                except Exception:
                    log.exception("Slack DM to %s failed", to)
                    result = "no-slack-user"
                key = {"sent": "dms_sent", "dry-run": "dms_dry_run"}.get(result, "dms_no_slack_user")
                counts[key] += 1
            else:
                counts["dms_opted_out"] += 1
    if "channel" in channels:
        pairings = [[names.get(pid, f"#{pid}") for pid in group.member_ids] for group in pairing_session.groups]
        try:
            counts["slack"] = post_slack(
                render_message("channel_announcement",
                               {"website_url": base_url(), "pairings": pairings}, db_path=db_path)
            )
        except Exception:
            log.exception("Channel announcement failed")
            counts["slack"] = "failed"
    else:
        counts["slack"] = "skipped"
    return counts


def summarize(counts: dict) -> str:
    return (
        f"Emails: {counts['emails_sent']} sent, {counts['emails_dry_run']} dry-run/failed, "
        f"{counts['opted_out']} opted out, {counts['members_without_email']} without a linked email. "
        f"Slack DMs: {counts['dms_sent']} sent, {counts['dms_dry_run']} dry-run, "
        f"{counts['dms_opted_out']} opted out, {counts['dms_no_slack_user']} not reachable. "
        f"Channel post: {counts['slack']}."
    )


def send_in_background(db_path, session_id: int, channels=ALL_CHANNELS, *, sync: bool = False) -> int:
    """Kick off a notification run for a round and return its run id. Runs
    in a daemon thread so the admin's request returns immediately (44 emails
    + 44 DMs take minutes — far past the web worker's timeout). `sync=True`
    runs inline (tests, CLI)."""
    import threading

    from portal.storage.repo import Repository

    repo = Repository(db_path)
    run_id = repo.start_notification_run(session_id, channels)
    repo.close()

    def work():
        worker_repo = Repository(db_path)
        try:
            counts = send_pairing_notifications(worker_repo, session_id, db_path=db_path, channels=channels)
            worker_repo.finish_notification_run(run_id, "done", summarize(counts))
        except Exception as exc:
            log.exception("Notification run %s failed", run_id)
            worker_repo.finish_notification_run(run_id, "failed", f"{type(exc).__name__}: {exc}")
        finally:
            worker_repo.close()

    if sync:
        work()
    else:
        threading.Thread(target=work, name=f"notify-{run_id}", daemon=True).start()
    return run_id


def send_admin_reminder(db_path=None) -> dict:
    """Sunday-evening nudge to generate and push pairings, sent to every admin
    who has not switched the reminder off (Players page)."""
    from portal.auth import store

    off = store.admin_reminder_off_emails(db_path=db_path)
    admins = [
        email for email, role in store.list_roles(db_path=db_path)
        if role == "admin" and email not in off
    ]
    ctx = {"website_url": base_url()}
    subject = render_message("admin_reminder_subject", ctx, db_path=db_path)
    body = render_message("admin_reminder_body", ctx, db_path=db_path)
    results = [send_email(a, subject, body, db_path=db_path) for a in admins]
    return {
        "admins": len(admins),
        "sent": results.count("sent"),
        "dry_run": results.count("dry-run"),
    }
