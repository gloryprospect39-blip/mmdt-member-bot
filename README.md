# mmdt-member-bot

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

A Telegram bot for Myanmar Data Tech (MMDT) members. A member asks about their own membership in Telegram, and the answer comes from a Google Sheet kept by the admin team.

Two actions, in a direct message or in a registered private group:

- **My expiry** (`/expiry`): the member's own membership expiry date.
- **My MMDT point** (`/points`): shows the member's balance and a progress bar toward the 20-point renewal goal. Below the goal, the reply suggests ways to earn the remaining points. The message ends with a link to MMDT Events. In a direct message, the My expiry and My MMDT point buttons stay available below the reply.

The bot only ever replies with the asker's own `expired_date` or `mem_points`, never a name, email or status. A username that is not in the sheet gets a "not registered" message.

## How it works

```text
Telegram  --webhook-->  Starlette app (app.py) on Cloud Run  --read-only-->  Google Sheets API
```

- Telegram sends updates to a webhook; the request is authenticated by a secret header (`TELEGRAM_WEBHOOK_SECRET`).
- The app reads the members sheet with Application Default Credentials and the `spreadsheets.readonly` scope (no key files). Results are cached for 60 s, and stale data is served for up to 15 min if the sheet is unreachable.
- **Who may ask** is decided only by the sheet: the sender's Telegram username (case-insensitive, without `@`) must appear in the `tele_name` column. The bot does not check group membership and needs no admin rights in groups.
- **Registered groups**: the bot answers in groups listed in `ALLOWED_GROUP_IDS` and leaves any group that is not listed.
- **Group buttons**: the buttons on the group `/start` reply only work for the member who sent `/start`. Anyone else who taps them gets a private pop-up telling them to run `/start`, `/expiry` or `/points` themselves; nothing is looked up or posted in the group. Direct messages are not affected.
- Accepted risk: a person who takes over a former member's `@username`, or who is still listed in the sheet after leaving the group, can still read that row's expiry date and points (those two values only). The admin team keeps the sheet correct.

### Sheet layout

The first row of the tab must contain these headers (order is free; columns are found by header name, never by position):

`id | full_name | email | cohort_id | tele_name | country | first_joined_date | latest_renew_date | expired_date | status | mem_points`

The bot reads only the header row plus `tele_name`, `expired_date` and `mem_points`. `expired_date` is text such as `10-Mar-2025` (real date cells also work). `mem_points` is a number such as `19.0` or `1.5`; empty, non-numeric or negative values count as "no points". If a username appears on several rows with different values, the bot asks the member to contact the admin team. A missing or duplicated required header makes the bot answer "try again later".

## Quick start (local)

Requires Python 3.12. Tests need no network, tokens or environment variables: they use a fake Sheets session (`tests/fakes.py`).

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
python scripts/demo_lookup.py alice_fake   # offline demo with fake data
```

To try the bot against Telegram for real, create your own test bot with [BotFather](https://t.me/BotFather) and your own test sheet with fake rows and the headers above, then use your own values for the variables below. Never point a test setup at real member data.

## Configuration

Environment variable names (see [.env.example](.env.example)):

| Name | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from BotFather (secret) |
| `TELEGRAM_WEBHOOK_SECRET` | Secret the webhook header is checked against (secret) |
| `SHEET_ID` | Id of the members Google Sheet |
| `SHEET_GID` | `gid` of the members tab |
| `ALLOWED_GROUP_IDS` | Comma-separated chat ids of registered groups, for example `-1001234567890,-1009876543210`. Required; a bad or empty value stops startup |
| `EVENTS_URL` | Optional `https://` link shown under the My MMDT point reply. Defaults to the MMDT Events site when unset |
| `MONTHLY_NOTIFICATION_SECRET` | Secret Manager value required to call `POST /notifications/monthly`. Use a 16-256 character random value |

`PORT` is set by Cloud Run. `scripts/set_webhook.py` registers, inspects or removes the webhook by hand; the app never does.

### Registering a group

1. Add the bot to the private group as a normal member. No admin rights are needed.
2. Get the group's chat id: open the group in [web.telegram.org](https://web.telegram.org/k/); the number in the URL (for example `#-1234567890`) becomes `-100` + that number for supergroups (`-1001234567890`).
3. Add the id to `ALLOWED_GROUP_IDS` (after a comma), redeploy, and re-run `python scripts/set_webhook.py set "$URL/telegram"` once so Telegram also sends `my_chat_member` updates.

A wrong id, or a group that is later upgraded to a supergroup (it gets a new id), makes the bot treat that group as unregistered and leave it. Add the new id before or right after upgrading.

### Month-end low-points notifications

The bot can POST to `/notifications/monthly` once per month. It reads the existing `mem_points` balance, sends a private reminder when an unambiguous balance is below 3, and skips members whose private chat has not been recorded in the previous 90 days.

Private chat IDs are learned when a member uses `/start`, `/expiry`, `/points`, or a point/expiry button in a private chat. Firestore stores the chat ID, Telegram user ID, and an expiry timestamp. Username hashes are used for lookup; document IDs are hashes of Telegram user IDs. Chat mappings expire after 90 days, and per-user monthly attempt markers expire after 120 days. A username change replaces the previous mapping when that member next interacts privately; ambiguous mappings are skipped. See [docs/gcp-setup.md](docs/gcp-setup.md) for the data retention and setup details.

Call the endpoint from Cloud Scheduler or another scheduler with:

```text
POST https://YOUR-CLOUD-RUN-URL/notifications/monthly
x-monthly-notification-secret: YOUR-MONTHLY-NOTIFICATION-SECRET
```

Schedule it for the final day of each month and configure retries for non-2xx responses/timeouts. A per-user/month marker is atomically claimed before sending, so retries do not duplicate an attempt; a failed Telegram send is reported as `failed` and is not retried for that user until the next month. The response contains only aggregate `sent`, `skipped`, and `failed` counts, with no member identifiers.

## Deployment

Deploys run from GitHub Actions on every push to `main` (never from forks or pull requests), authenticate to Google Cloud with Workload Identity Federation (no keys), and secrets live in Secret Manager. See [docs/gcp-setup.md](docs/gcp-setup.md) for the full one-time GCP setup, including the accepted risk of sharing the master sheet, and for switching to a new sheet.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md). This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Privacy and data

Never put member data, tokens, secrets or sheet links in issues, pull requests, tests, logs or screenshots. Tests use fake data only.

## License

[MIT](LICENSE)
