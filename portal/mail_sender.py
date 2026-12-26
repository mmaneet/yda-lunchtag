"""The connected sending account for outgoing email.

An admin can make the portal send mail from their own Google address by
clicking "Send from my address" (Message templates page) and approving
Google's gmail.send permission once. That approval yields a refresh token,
stored here in app_settings **encrypted** with a key derived from
FLASK_SECRET_KEY, so a database leak alone does not expose it (and the token
is useless without GOOGLE_CLIENT_SECRET, which lives only in Railway).

The permission only allows sending. The portal can never read anyone's mail.
One sender at a time: the most recent admin to connect.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os

log = logging.getLogger(__name__)

SENDER_EMAIL_KEY = "gmail_sender_email"
SENDER_TOKEN_KEY = "gmail_sender_token"
GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


def _cipher():
    secret = os.environ.get("FLASK_SECRET_KEY")
    if not secret:
        return None
    from cryptography.fernet import Fernet

    key = base64.urlsafe_b64encode(hashlib.sha256(f"gmail-sender:{secret}".encode()).digest())
    return Fernet(key)


def connect(email: str, refresh_token: str, db_path=None) -> None:
    from portal.auth import store

    cipher = _cipher()
    if cipher is None:
        raise RuntimeError("FLASK_SECRET_KEY must be set before a sending account can be stored.")
    store.set_setting(SENDER_TOKEN_KEY, cipher.encrypt(refresh_token.encode()).decode(), db_path=db_path)
    store.set_setting(SENDER_EMAIL_KEY, email.strip().lower(), db_path=db_path)


def credentials(db_path=None) -> tuple[str, str] | None:
    """(email, refresh_token) of the connected sender, or None when nobody is
    connected or the stored token can't be decrypted (e.g. the secret key was
    rotated) — in which case the admin simply reconnects."""
    from portal.auth import store

    email = store.get_setting(SENDER_EMAIL_KEY, default="", db_path=db_path) or ""
    blob = store.get_setting(SENDER_TOKEN_KEY, default="", db_path=db_path) or ""
    cipher = _cipher()
    if not (email and blob and cipher):
        return None
    try:
        return email, cipher.decrypt(blob.encode()).decode()
    except Exception:
        log.warning("Stored sending-account token could not be decrypted; treating as not connected.")
        return None


def connected_email(db_path=None) -> str | None:
    creds = credentials(db_path=db_path)
    return creds[0] if creds else None


def disconnect(db_path=None) -> None:
    """Forget the connected sender and ask Google to revoke the token."""
    from portal.auth import store

    creds = credentials(db_path=db_path)
    store.set_setting(SENDER_TOKEN_KEY, "", db_path=db_path)
    store.set_setting(SENDER_EMAIL_KEY, "", db_path=db_path)
    if creds:
        revoke(creds[1])


def revoke(refresh_token: str) -> None:
    """Best-effort revocation at Google; failure only means the token lingers
    until the person removes the app at myaccount.google.com/permissions."""
    try:
        import requests

        requests.post("https://oauth2.googleapis.com/revoke", data={"token": refresh_token}, timeout=10)
    except Exception:
        log.exception("Could not revoke the Gmail token at Google")
