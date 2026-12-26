"""'Send from my address': an admin connects their own Google account as the
sender of LunchTag emails. Google is faked throughout — no network."""

from __future__ import annotations

from flask import redirect

from portal import mail_sender, notifications
from portal.app import create_app
from portal.auth import routes as auth_routes
from portal.auth import store
from portal.tests.conftest import onboarded_member

SEND = mail_sender.GMAIL_SEND_SCOPE


class FakeGoogle:
    """Stands in for the Authlib client used by the connect flow."""

    def __init__(self, token=None, fail=False):
        self.token, self.fail, self.redirect_kwargs = token, fail, None

    def authorize_redirect(self, redirect_uri, **kwargs):
        self.redirect_kwargs = {"redirect_uri": redirect_uri, **kwargs}
        return redirect("https://accounts.google.example/consent")

    def authorize_access_token(self):
        if self.fail:
            raise RuntimeError("access_denied")
        return self.token


def _token(email, scope=f"openid email {SEND}", refresh="refresh-abc", verified=True):
    token = {"userinfo": {"email": email, "email_verified": verified}, "scope": scope}
    if refresh:
        token["refresh_token"] = refresh
    return token


def _admin_app(db_path, monkeypatch, google):
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    monkeypatch.setattr(mail_sender, "revoke", lambda token: revoked.append(token))
    revoked.clear()
    app = create_app(db_path)
    app.extensions[auth_routes._GMAIL_CLIENT_KEY] = google
    maria = onboarded_member(app, "maria@yale.edu", "Maria")
    store.set_role("maria@yale.edu", "admin", db_path=db_path)
    return app, maria


revoked: list[str] = []


def test_admin_connects_own_address_and_token_is_encrypted(auth_env, db_path, monkeypatch):
    google = FakeGoogle(_token("maria@yale.edu"))
    app, maria = _admin_app(db_path, monkeypatch, google)

    start = maria.post("/lunchtag/admin/sender/connect")
    assert start.status_code == 302 and "accounts.google.example" in start.headers["Location"]
    assert google.redirect_kwargs["redirect_uri"].endswith("/auth/callback")
    assert google.redirect_kwargs["access_type"] == "offline"
    assert google.redirect_kwargs["login_hint"] == "maria@yale.edu"

    done = maria.get("/auth/callback?code=x&state=y")
    assert done.headers["Location"].endswith("/lunchtag/admin/templates")
    assert mail_sender.credentials(db_path=db_path) == ("maria@yale.edu", "refresh-abc")
    # The credential is never stored readable.
    stored = store.get_setting(mail_sender.SENDER_TOKEN_KEY, default="", db_path=db_path)
    assert stored and "refresh-abc" not in stored
    # Still signed in as herself, and the page names her as the sender.
    page = maria.get("/lunchtag/admin/templates").get_data(as_text=True)
    assert "Emails are sent from <strong>maria@yale.edu</strong>" in page
    assert "Disconnect" in page and "/admin/sender/connect" not in page  # no button to re-connect herself


def test_member_cannot_start_or_finish_connect(auth_env, db_path, monkeypatch):
    google = FakeGoogle(_token("zed@yale.edu"))
    app, _ = _admin_app(db_path, monkeypatch, google)
    zed = onboarded_member(app, "zed@yale.edu", "Zed")
    assert zed.post("/lunchtag/admin/sender/connect").headers["Location"].endswith("/profile")
    assert google.redirect_kwargs is None
    # Even with the flag forged into the session, a member's callback stores nothing.
    with zed.session_transaction() as sess:
        sess[auth_routes.GMAIL_CONNECT_FLAG] = True
    zed.get("/auth/callback?code=x&state=y")
    assert mail_sender.credentials(db_path=db_path) is None


def test_connect_rejects_wrong_account_missing_scope_or_no_refresh_token(auth_env, db_path, monkeypatch):
    for token, expect_revoke in (
        (_token("someone.else@yale.edu"), True),          # approved as a different account
        (_token("maria@yale.edu", scope="openid email"), True),  # unticked the send box
        (_token("maria@yale.edu", refresh=None), False),  # no long-lived credential
    ):
        google = FakeGoogle(token)
        app, maria = _admin_app(db_path, monkeypatch, google)
        maria.post("/lunchtag/admin/sender/connect")
        maria.get("/auth/callback?code=x&state=y")
        assert mail_sender.credentials(db_path=db_path) is None
        assert bool(revoked) is expect_revoke
        with maria.session_transaction() as sess:
            assert sess["user_email"] == "maria@yale.edu"  # identity untouched


def test_cancelled_google_screen_changes_nothing(auth_env, db_path, monkeypatch):
    app, maria = _admin_app(db_path, monkeypatch, FakeGoogle(fail=True))
    maria.post("/lunchtag/admin/sender/connect")
    resp = maria.get("/auth/callback?error=access_denied")
    assert resp.headers["Location"].endswith("/lunchtag/admin/templates")
    assert mail_sender.credentials(db_path=db_path) is None


def test_ordinary_sign_in_is_unaffected_by_a_stale_connect_flag(auth_env, db_path, monkeypatch):
    """The connect flag is consumed once; the next callback is a normal sign-in."""
    app, maria = _admin_app(db_path, monkeypatch, FakeGoogle(fail=True))
    maria.post("/lunchtag/admin/sender/connect")
    maria.get("/auth/callback?error=access_denied")
    with maria.session_transaction() as sess:
        assert auth_routes.GMAIL_CONNECT_FLAG not in sess


def test_emails_go_out_from_the_connected_address(auth_env, db_path, monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "test-secret")
    # The server-level account is also configured; the connected one wins.
    monkeypatch.setenv("GMAIL_CLIENT_ID", "old-id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "old-secret")
    monkeypatch.setenv("GMAIL_REFRESH_TOKEN", "old-refresh")
    monkeypatch.setenv("MAIL_FROM", "maneet@yale.edu")
    create_app(db_path)
    calls = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"access_token": "at"}

    def fake_post(url, **kw):
        calls.append((url, kw))
        return Resp()

    import requests
    monkeypatch.setattr(requests, "post", fake_post)

    assert notifications.sender_info(db_path) == {"mode": "server", "email": "maneet@yale.edu"}
    notifications.send_email("ava@yale.edu", "s", "b", db_path=db_path)
    assert calls[0][1]["data"]["refresh_token"] == "old-refresh"

    calls.clear()
    mail_sender.connect("maria@yale.edu", "marias-refresh", db_path=db_path)
    assert notifications.sender_info(db_path) == {"mode": "connected", "email": "maria@yale.edu"}
    assert notifications.send_email("ava@yale.edu", "s", "b", db_path=db_path) == "sent"
    token_call, send_call = calls
    assert token_call[1]["data"]["refresh_token"] == "marias-refresh"
    assert token_call[1]["data"]["client_id"] == "test-client-id"
    import base64
    raw = base64.urlsafe_b64decode(send_call[1]["json"]["raw"]).decode()
    assert "From: maria@yale.edu" in raw and "maneet@yale.edu" not in raw


def test_disconnect_falls_back_and_revokes(auth_env, db_path, monkeypatch):
    app, maria = _admin_app(db_path, monkeypatch, FakeGoogle(_token("maria@yale.edu")))
    maria.post("/lunchtag/admin/sender/connect")
    maria.get("/auth/callback?code=x&state=y")
    assert mail_sender.connected_email(db_path=db_path) == "maria@yale.edu"
    maria.post("/lunchtag/admin/sender/disconnect")
    assert mail_sender.credentials(db_path=db_path) is None
    assert revoked == ["refresh-abc"]
    assert notifications.sender_info(db_path)["mode"] == "none"


def test_rotated_secret_key_reads_as_not_connected(auth_env, db_path, monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "first")
    create_app(db_path)
    mail_sender.connect("maria@yale.edu", "r", db_path=db_path)
    monkeypatch.setenv("FLASK_SECRET_KEY", "second")
    assert mail_sender.credentials(db_path=db_path) is None
