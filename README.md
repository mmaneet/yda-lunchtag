# YDA Member Portal

Member resources portal for the Yale Debate Association. Features live as tabs; the first (and currently only) live feature is **LunchTag**, a weekly lunch-pairing system: it generates draft pairings honoring member strikes/boosts, lets admins edit and confirm them, and keeps history so people aren't repeatedly paired together. Future features (YDBoba, Events Schedule, Tournament Registration, Reimbursements) are registered in `TABS` but hidden until they ship.

The public YDA website (Squarespace) is separate and out of scope here. This repo holds code and schema only, with no member names/emails.

## Deploy

Push to `main` on GitHub → Railway auto-builds and deploys. A failed build never deploys; the site stays on the last good version. Secrets and connection strings live in Railway environment variables (see `.env.example` for the variable names).

- Railway project: `yda-member-portal` (service `web` + Postgres plugin)
- Live URL: https://lunchtag.yaledebate.org
- Start command (`gunicorn portal.app:app`) and restart policy live in `railway.json`; Python version is pinned in `.python-version`.
- In production the app uses Postgres (`DATABASE_URL` set); locally and in CI it uses SQLite. Same schema, same code.

## Run locally

1. Create a virtual environment and install deps:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. Start the web UI:

```bash
python main.py
```

Open http://127.0.0.1:5000 in your browser. With no `GOOGLE_CLIENT_ID` set, auth is disabled and you get full admin access locally.

### CLI (optional)

```bash
python -m portal.cli players add "Ava"
python -m portal.cli generate
python -m portal.cli draft show
python -m portal.cli draft confirm
python -m portal.cli history list
python -m portal.cli role set someone@yale.edu admin
python -m portal.cli link someone@yale.edu 12
```

Run any CLI command against production by setting `DATABASE_URL` to the Railway Postgres connection string.

## Project layout — how features work

```
portal/
  app.py                  # app factory + TABS registry (add new features here)
  auth/                   # Google sign-in, roles, whitelist, email→player links
  storage/                # shared schema (db.py) + repository (repo.py)
  domain/models.py        # shared dataclasses
  templates/, static/     # app shell: base.html (tab bar), login, onboarding
  features/
    profile/              # blueprint: /profile, /welcome — identity only
    lunchtag/             # blueprint: /lunchtag — pairings, strikes/boosts, engine/, admin pages
    leaderboard/          # blueprint: /leaderboard — completed-lunch ranking
    slack_events/         # blueprint: /slack/events + /slack/commands — inbound Slack (no login; HMAC-verified)
  tests/
```

**To add a feature X**: copy the shape of `portal/features/lunchtag/` — a `routes.py` with one blueprint (`template_folder="templates"`, templates under `templates/x/`), register it in `portal/app.py`, flip its `TABS` entry to `enabled: True` (disabled entries are hidden), add `portal/tests/test_x.py`. Admin-only routes must have endpoint names starting with `admin_` — the auth gate blocks members from any such endpoint. New tables: `CREATE TABLE IF NOT EXISTS` in a feature-local store module (see `portal/auth/store.py`) or in `portal/storage/db.py` if shared.

## Auth

Sign-in is Google OAuth (OpenID Connect via Authlib), restricted to yale.edu accounts. It is **off by default**: if `GOOGLE_CLIENT_ID` is unset, the app runs with no login at all (local dev). When set, every page requires sign-in except `/login`, `/auth/*`, and static files.

**Env vars** (see `.env.example`): `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`; optional `DUMMY_LOGIN_EMAIL` (testing backdoor — never set once real member data is loaded).

**Google Cloud Console** (one-time, already done): OAuth 2.0 Client ID (Web application) with redirect URIs `http://localhost:5000/auth/callback`, `https://lunchtag.yaledebate.org/auth/callback`, and the fallback `https://web-production-f7a671.up.railway.app/auth/callback`. If the app moves to a custom domain, add `https://<domain>/auth/callback` — step 2 of the domain-move checklist in CLAUDE.md.

**Sign-in policy** (data, not code — `portal/auth/`): the email must be a *verified* `@yale.edu` address (from ID-token claims; `hd` is only a hint). Optional whitelist: `allowed_emails` table + enforcement toggle in `app_settings` (key `auth_whitelist_enforced`, default off), managed via `portal.auth.store` functions.

**Roles** (`user_roles` table; default `member`): members see the Profile and LunchTag tabs only; admins additionally get the admin sub-nav on LunchTag pages (Players, Generate, History, Reset). Admins grant or remove admin for any player from the Players page (**Make admin** / **Remove admin**); the role is stored against the player's linked sign-in email(s), so a player needs a linked email first, and an admin cannot remove their own access (lockout guard). The CLI equivalent is `python -m portal.cli role set <email> admin`. First-time members onboard at `/welcome` (welcome splash, then a setup form that creates + links their player row); profile extras live in `player_profiles`.

**LunchTag participation (one switch)**: "active" and "opted in" are the same thing — `players.active`. A member flips it on their Profile, at onboarding (new users default to *out*), or with `/quit` in Slack; an admin flips the identical flag with Opt in / Opt out on the Players page. Non-participating members see a friendly "opt in from your profile" page instead of the LunchTag dashboard, and pairing generation draws from `list_pairing_pool()` = every active, non-deleted player. There is no separate opt-in flag anymore (the legacy `player_profiles.lunchtag_opt_in` column is mirrored but never read). Onboarding-tester dummy accounts (emails starting `onboard`) reset themselves on every dummy login so the first-run flow can be replayed endlessly.

**Strikes and boosts** (`player_preferences` table): members can strike players (never paired — unlimited, private: no admin UI shows them) and boost one player (~doubles pairing odds; new boost replaces old). Strikes are hard engine constraints; when they make perfect pairs impossible — even with an even roster — the generator falls back to groups of 3.

## Notifications (email + Slack)

When an admin confirms a draft, notifications are sent **in a background thread** (44 emails + 44 DMs take minutes, well past the web worker's timeout): every member with a linked email gets a pairing email (partner names + their profile info), Slack DMs go out, and the pairing list posts to the channel. Each run is recorded in `notification_runs`; the round's page under History shows the status/summary and has a per-channel **Send** form (Email / Slack DMs / Channel post) for resends — emails unchecked by default to avoid double-sending. `NOTIFY_SYNC=1` runs sends inline (tests/debugging). A Railway cron service (`railway.cron.json`: daily at 23:00 UTC) runs `python -m portal.cli daily`, which re-scans the Slack channel for missed completions every day (`slack-backfill`) and, on Sundays, emails a reminder to push new pairings (`remind-admins`) to every admin whose **Sunday reminder** switch is on (per admin, on the Players page; on by default).

Members control their own delivery: the LunchTag page has Email/Slack notification toggles (both on by default, stored on `player_profiles`); opted-out members are skipped and counted in the admin's confirmation summary. The email follows the board's template (partner name, class year, college, major(s) unless Undeclared, fun facts, dining hall — missing facts drop their sentence) and is signed by the Social Chair.

Admins audit and edit **every** automated message on the **Message templates** admin page — pairing email (subject + body), pairing Slack DM, the weekly #lunchtag announcement, and the Sunday admin reminder (subject + body). Each is sandboxed Jinja stored in `app_settings` (registry: `TEMPLATES` in `portal/notifications.py`), with a live sample-data preview and one-click reset. A broken saved template can never block sends — the built-in default is the automatic fallback, and the page surfaces the error.

Two independent safety layers, both off by default:

1. **Master switch** (config-as-data): `python -m portal.cli notifications on|off|status`. A dated pause sits on top of it: `python -m portal.cli notifications pause YYYY-MM-DD` stops every send (pairing emails, Slack, the Sunday reminder) until that date and then resumes on its own; `notifications resume` clears it early. Used for breaks.
2. **Credentials**: with no email/Slack env vars, everything is a dry-run — counted and logged, nothing sent. Email transports, in preference order: the **connected sending account** (see "Who the emails come from" below), **Gmail API** (sends from a personal account; one-time `gmail.send` consent via `python scripts/get_gmail_token.py` — see that file for the full recipe) or any **SMTP** provider. `PORTAL_BASE_URL` controls links in messages.

**Who the emails come from** (`portal/mail_sender.py`): any admin can make the portal send from their own Yale address — **Message templates → Sending account → Send from my address**, then approve Google's screen (send-only permission; the portal cannot read mail). This is how the sender is handed over when the LunchTag admin changes: the new admin signs in and presses the button, no server access needed. The newest admin to connect replaces the previous one; **Disconnect** falls back to the `GMAIL_*` env-var account (or to nothing, if those are unset). The approval reuses the sign-in OAuth client and its `/auth/callback` redirect URI, so nothing changes in the Google Cloud console as long as the Gmail API stays enabled in that project. The resulting refresh token is stored in `app_settings` encrypted with a key derived from `FLASK_SECRET_KEY` — rotating that key simply reads as "not connected", and the admin presses the button again. If the connected account stops working (permission removed at Google, account closed), emails fail and are counted on the round's History page rather than silently going out from someone else's address; reconnect, then use the resend form. For the Sunday reminder to use the connected account too, the cron service needs `FLASK_SECRET_KEY`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` (as references to the web service's values); without them it uses the env-var account.

**Leaderboard + Slack bot inbound** (`portal/features/slack_events/`): Slack pushes channel messages and bot DMs to `POST /slack/events` (exempt from the login gate; every request is verified against `SLACK_SIGNING_SECRET`, stale/unsigned requests get 401, Slack retries are skipped because handlers are idempotent). A photo — or "had lunchtag" — posted in `SLACK_CHANNEL` credits the sender *and their partner(s)* from the latest confirmed round in `lunchtag_completions` (one credit per player per round) and the bot replies in-thread; the **Leaderboard** tab ranks members by completed lunches. Admins can also credit or un-credit any member for a specific round by hand — each name on a round's History page has a **mark done / ✓ done** toggle (source `admin`, same table, so the leaderboard stays consistent) — for when Slack misses a photo or credits someone wrongly. As a safety net for missed events, `backfill_from_channel()` re-reads the channel history since the current round was confirmed and applies the same rule (idempotent, no thread replies) — it runs nightly via the cron service, from the admin-only **Sync from Slack now** button on the Leaderboard, and via `python -m portal.cli slack-backfill`. DMs to the bot: "opt in / join" gets the website link (the bot never creates accounts); "quit / opt out / leave / stop" — or the `/quit` slash command via `POST /slack/commands` — opts the member out. At onboarding the portal auto-identifies the member in Slack (email, then full name, then unique first/last name — so "Faith" matches "Faith Duncan") and stores their Slack ID; the admin Slack sync page catches anyone missed.

**Slack app configuration** (api.slack.com → LunchTag app): Event Subscriptions → Request URL `https://lunchtag.yaledebate.org/slack/events` → subscribe to bot events `message.channels` and `message.im`; Slash Commands → `/quit` with Request URL `https://lunchtag.yaledebate.org/slack/commands`; reinstall the app if Slack asks.

**Slack** (`portal/slack.py`, bot token from the LunchTag app at api.slack.com — scopes listed in `.env.example`): on confirm, each linked member with the Slack toggle on gets a DM with their pairing (looked up by their linked email via `users.lookupByEmail`; members whose Slack email differs are counted as "not found in Slack"), and the bot posts a "pairings are out" notice to `SLACK_CHANNEL`. The admin **Slack sync** page matches roster players to workspace members by name: exact matches with a verified `@yale.edu` Slack email are auto-linkable in one click; Gmail-registered and unmatched members are listed for manual linking on the Players page. Non-roster Slack members are never imported — new members onboard themselves on the site. The old `SLACK_WEBHOOK_URL` remains as a fallback for the channel post only.

The cron service must have "Config file path" set to `railway.cron.json` in its Railway settings (otherwise it would inherit the web start command from `railway.json`), plus the same `DATABASE_URL` reference and email vars as the web service (including `FLASK_SECRET_KEY`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` if the Sunday reminder should come from the connected sending account).

## Data & persistence

- Local: SQLite at `data/lunchtag.sqlite` (override dir with `LUNCHTAG_DATA_DIR`). Production: Postgres via `DATABASE_URL`.
- Drafts are stored with status `draft`; only `confirmed` sessions count toward history.

## Scoring weights

Pairing score is the sum of penalties for every unordered pair inside each group:

- **Repeat penalty**: `count_weight * met_count^count_exponent`
- **Recency penalty**: if last met within `recency_window_days`, add `recency_weight * (1 - days/window)`
- **Fairness penalty**: discourage pairing two high-degree players via `fairness_weight * (deg_a + deg_b)/(2*max_degree)`
- **Trio penalty**: adds `trio_penalty` for any group of 3
- **Strike/boost/singleton**: `strike_penalty` (hard constraint), `boost_bonus` (attraction), `singleton_penalty` (last-resort lone group)

Defaults live in `portal/features/lunchtag/engine/config.py`.

## Tests

```bash
pytest
```
