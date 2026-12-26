# GCP setup (one-time, in order)

What this deploys: one Cloud Run service (webhook), a runtime service account with read-only Sheets access and Firestore access for monthly report idempotency, secrets in Secret Manager, and deploys from GitHub Actions through Workload Identity Federation (no keys).

## Accepted risk: the Sheet is the master members sheet

Sharing the file to the service account as Viewer exposes **every tab and column** (names, emails, status) to anything that runs as that account. The bot's code mitigates this but cannot remove it:

- it requests only the header row and the `tele_name`, `expired_date` and `mem_points` columns, found by header name, for the one tab (resolved from the gid);
- it keeps only username → (date, points) in memory and never returns or logs other columns, usernames, dates or points.
- monthly reporting counts unambiguous `mem_points` balances below 3 and sends only that count to the configured administrator chat. It never looks up member chat destinations or sends member-specific messages. Firestore stores a month-level pending/sent marker, which expires after 120 days. Use a private administrator chat where practical; an aggregate count can still disclose information in a small group. If using a group, keep it restricted to admins.

The expected header row is `id | full_name | email | cohort_id | tele_name | country | first_joined_date | latest_renew_date | expired_date | status | mem_points` (order is free; names must match, each exactly once).

Anyone who can push to `main` can change that code or read the secrets, so treat write access to this repo as access to the member data. The safer alternative (a separate bot-only sheet fed by `IMPORTRANGE`) was declined for this release; it is a small change later.

## Accepted risk: access is by username in the Sheet

Who may ask is decided only by the sender's Telegram username in the `tele_name` column, not by group membership (so the bot needs no admin rights). Therefore a person who takes over a former member's @username, or a person still listed in the Sheet who has left the group, can still read that row's expiry date and points (those two values only, never a name, email or status). The admin team keeps the Sheet correct.

## Values used below

```bash
export PROJECT_ID=your-gcp-project-id        # pick a globally unique id if taken
export REGION=asia-northeast1
export SERVICE=mmdt-member-bot
export AR_REPO=mmdt-member-bot
export RUNTIME_SA=mmdt-bot-run
export RUNTIME_SA_EMAIL="$RUNTIME_SA@$PROJECT_ID.iam.gserviceaccount.com"
export GH_REPO=Myanmar-Data-Tech/mmdt-member-bot
export GH_REPO_ID=YOUR_GITHUB_REPO_ID        # looked up with `gh api repos/$GH_REPO --jq .id`
export GH_OWNER_ID=YOUR_GITHUB_OWNER_ID
export SHEET_ID=YOUR_SHEET_ID
export SHEET_GID=YOUR_SHEET_GID
export ALLOWED_GROUP_IDS=-1001234567890   # comma-separated chat ids of the registered private groups (replace)
export ADMIN_CHAT_ID=-1001234567890      # admin-only report chat; use the administrator's DM id if preferred
```

## Steps

1. **Project and billing.** Create the project and link a billing account (console: Billing → Link, or below). Free tier covers expected usage (about USD 0 to 1 a month).
   ```bash
   gcloud projects create "$PROJECT_ID"
   gcloud billing accounts list                       # note ACCOUNT_ID
   gcloud billing projects link "$PROJECT_ID" --billing-account=ACCOUNT_ID
   gcloud config set project "$PROJECT_ID"
   export PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
   ```

2. **Budget alert (do this before deploying).** Alerts only; they do not cap spend. The real limit is `--max-instances 1`.
   ```bash
   gcloud services enable billingbudgets.googleapis.com
   gcloud billing budgets create --billing-account=ACCOUNT_ID --display-name=mmdt-member-bot \
     --budget-amount=5USD --filter-projects="projects/$PROJECT_ID" \
     --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
     --threshold-rule=percent=1.0,basis=forecasted-spend
   ```
   (If a flag is rejected, run `gcloud billing budgets create --help` or create it in the console: Billing → Budgets.)

3. **Enable APIs and create the Firestore database.**
   ```bash
   gcloud services enable run.googleapis.com artifactregistry.googleapis.com \
     secretmanager.googleapis.com sheets.googleapis.com firestore.googleapis.com iam.googleapis.com \
     iamcredentials.googleapis.com sts.googleapis.com
   gcloud firestore databases create --location="$REGION" --type=firestore-native
   ```

4. **Runtime service account and Firestore access.**
   ```bash
   gcloud iam service-accounts create "$RUNTIME_SA" --display-name="mmdt member bot runtime"
   gcloud projects add-iam-policy-binding "$PROJECT_ID" \
     --member="serviceAccount:$RUNTIME_SA_EMAIL" --role=roles/datastore.user
   ```
   Enable TTL for the monthly report marker collection:
   ```bash
   gcloud firestore fields ttls update expires_at --collection-group=monthly_reports --enable-ttl
   ```
   If an older deployment created `private_chats` records, leave their existing TTL policy enabled until those records expire. The updated bot no longer reads or writes them.

5. **Artifact Registry** (keep only recent images to stay in the free 0.5 GB).
   ```bash
   gcloud artifacts repositories create "$AR_REPO" --repository-format=docker --location="$REGION"
   gcloud artifacts repositories set-cleanup-policies "$AR_REPO" --location="$REGION" --policy=<(echo '[{"name":"keep-3","action":{"type":"Keep"},"mostRecentVersions":{"keepCount":3}}]')
   ```
   (Cleanup policy is optional; skip it if the command complains.)

6. **Secrets.** Type the bot token at the hidden prompt; it is never echoed or stored in shell history.
   ```bash
   read -rs -p "Bot token: " TOKEN; echo
   printf %s "$TOKEN" | gcloud secrets create telegram-bot-token --data-file=-; unset TOKEN
   openssl rand -hex 32 | gcloud secrets create telegram-webhook-secret --data-file=-
   openssl rand -hex 32 | gcloud secrets create monthly-notification-secret --data-file=-
   for s in telegram-bot-token telegram-webhook-secret monthly-notification-secret; do
     gcloud secrets add-iam-policy-binding "$s" \
       --member="serviceAccount:$RUNTIME_SA_EMAIL" --role=roles/secretmanager.secretAccessor
   done
   ```
   For rotations, add a secret version and update the corresponding Actions version variable; do not put the secret value in GitHub Actions.

   For a private admin destination, the administrator must first open the bot and send `/start`. For a group, add the bot as a member and set `ADMIN_CHAT_ID` to that group's chat ID.

7. **Share the Sheet.** Open the Sheet → Share → add `$RUNTIME_SA_EMAIL` as **Viewer** (untick "Notify"). Do not turn on link sharing. If the Sheet belongs to a Google Workspace domain that blocks sharing outside it, an admin must allow it.

8. **Workload Identity Federation (restricted to this repo, `main`, push, `deploy.yaml`).**
   ```bash
   gcloud iam workload-identity-pools create github --location=global --display-name="GitHub Actions"
   gcloud iam workload-identity-pools providers create-oidc mmdt-member-bot \
     --location=global --workload-identity-pool=github \
     --issuer-uri="https://token.actions.githubusercontent.com" \
     --attribute-mapping="google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.repository_owner_id=assertion.repository_owner_id,attribute.ref=assertion.ref,attribute.event_name=assertion.event_name,attribute.workflow_ref=assertion.workflow_ref" \
     --attribute-condition="assertion.repository_id=='$GH_REPO_ID' && assertion.repository_owner_id=='$GH_OWNER_ID' && assertion.ref=='refs/heads/main' && assertion.event_name=='push' && assertion.workflow_ref=='$GH_REPO/.github/workflows/deploy.yaml@refs/heads/main'"
   export WIF_PROVIDER="projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/providers/mmdt-member-bot"
   export PRINCIPAL="principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/github/attribute.repository_id/$GH_REPO_ID"
   ```

9. **Deployer roles (least privilege).**
   ```bash
   gcloud artifacts repositories add-iam-policy-binding "$AR_REPO" --location="$REGION" \
     --member="$PRINCIPAL" --role=roles/artifactregistry.writer
   gcloud iam service-accounts add-iam-policy-binding "$RUNTIME_SA_EMAIL" \
     --member="$PRINCIPAL" --role=roles/iam.serviceAccountUser
   # run.developer is bound on the service itself, after step 10 creates it (step 11).
   ```

10. **First deploy by hand** (CI cannot create the service; this also needs Docker running; `--platform` matters on Apple silicon).
    ```bash
    gcloud auth configure-docker "$REGION-docker.pkg.dev" --quiet
    IMAGE="$REGION-docker.pkg.dev/$PROJECT_ID/$AR_REPO/bot:first"
    docker build --platform linux/amd64 -t "$IMAGE" . && docker push "$IMAGE"
    gcloud run deploy "$SERVICE" --region "$REGION" --image "$IMAGE" \
      --service-account "$RUNTIME_SA_EMAIL" \
      --set-secrets "TELEGRAM_BOT_TOKEN=telegram-bot-token:1,TELEGRAM_WEBHOOK_SECRET=telegram-webhook-secret:1,MONTHLY_NOTIFICATION_SECRET=monthly-notification-secret:1" \
      --set-env-vars "^@^SHEET_ID=$SHEET_ID@SHEET_GID=$SHEET_GID@ALLOWED_GROUP_IDS=$ALLOWED_GROUP_IDS@ADMIN_CHAT_ID=$ADMIN_CHAT_ID" \
      --min-instances 0 --max-instances 1 --cpu 1 --memory 512Mi --concurrency 20 --timeout 60 \
      --allow-unauthenticated
    ```
    `--allow-unauthenticated` is required: Telegram cannot send Google credentials, so the secret header is the only gate. If an organisation policy blocks `allUsers`, use `--no-invoker-iam-check` instead. The service is idle until step 14.

11. **Let CI deploy new revisions.**
    ```bash
    gcloud run services add-iam-policy-binding "$SERVICE" --region "$REGION" \
      --member="$PRINCIPAL" --role=roles/run.developer
    ```

12. **GitHub → Settings → Secrets and variables → Actions → Variables** (variables, not secrets; none is sensitive):

    | Variable | Value |
    |---|---|
    | `GCP_PROJECT_ID` | `$PROJECT_ID` |
    | `GCP_REGION` | `asia-northeast1` |
    | `GCP_AR_REPO` | `mmdt-member-bot` |
    | `CLOUD_RUN_SERVICE` | `mmdt-member-bot` |
    | `RUNTIME_SERVICE_ACCOUNT` | `$RUNTIME_SA_EMAIL` |
    | `GCP_WIF_PROVIDER` | `$WIF_PROVIDER` |
    | `MONTHLY_NOTIFICATION_SECRET_VERSION` | `1` (Secret Manager version; value is never stored in Actions) |
    | `ADMIN_CHAT_ID` | Telegram chat ID for an admin-only group or the administrator's private chat (the bot must be able to send there) |
    | `SHEET_ID` / `SHEET_GID` | values above (Actions **variables**, not secrets; see "Switching to a new sheet") |
    | `ALLOWED_GROUP_IDS` | comma-separated ids of the registered private groups, e.g. `-1001234567890,-1009876543210` (required; the service will not start without it). Get an id by opening the group in web.telegram.org: `#-1234567890` in the URL means `-1001234567890`. Not secret. |

    After adding a group: add the bot to it as a normal member (**no admin rights needed**; the bot never asks Telegram who is in a group), update this variable, redeploy, and re-run `set_webhook.py set` (step 15's command) so `my_chat_member` updates are delivered. The bot leaves any group not in the list.

    A wrong `ALLOWED_GROUP_IDS` value, or a group later upgraded to a supergroup (it gets a new id), makes the bot treat that group as unregistered and leave it; an admin must re-add it. Add the new id to the variable before or right after upgrading a group. The deploy fails early with a clear message if the variable is empty.

    Optional `TOKEN_SECRET_VERSION`, `WEBHOOK_SECRET_VERSION`, and `MONTHLY_NOTIFICATION_SECRET_VERSION` (default `1`) when you rotate. Direct WIF with Cloud Run and Artifact Registry is expected to work but is untested here; if the first CI run fails at auth or push, check the error before widening any permission.

13. **Check Sheet access (optional, local).** Proves the service account can read the tab before any user does; a `sheet refreshed: N usernames` log line later shows the same in Cloud Run. Needs `roles/iam.serviceAccountTokenCreator` on the runtime account for you:
    `gcloud auth application-default login --impersonate-service-account="$RUNTIME_SA_EMAIL" --scopes=https://www.googleapis.com/auth/spreadsheets.readonly,https://www.googleapis.com/auth/cloud-platform`
    A 403 or 404 from the bot later means step 7 is wrong.

14. **Staging first (recommended).** Create a second bot in BotFather (`/newbot`), then repeat steps 6 and 10 with names `staging-*` and service `mmdt-member-bot-staging`, pointing at a **copy of the Sheet with fake rows** shared to the same service account. Register its webhook with step 15's command using its own token and secret. Do not point the production token at staging.

15. **Register the webhook.** One bot token must have one consumer: do not run a polling bot with the same token, because starting polling deletes any webhook.
    ```bash
    URL=$(gcloud run services describe "$SERVICE" --region "$REGION" --format='value(status.url)')
    TELEGRAM_BOT_TOKEN="$(gcloud secrets versions access latest --secret=telegram-bot-token)" \
    TELEGRAM_WEBHOOK_SECRET="$(gcloud secrets versions access latest --secret=telegram-webhook-secret)" \
      python scripts/set_webhook.py set "$URL/telegram"
    ```
    The script prints no secrets: `url set: True`, pending updates, last error. Pending updates drain within seconds (Telegram holds them up to 24 h; none are dropped). Then smoke test with your own account: `/start`, tap **My expiry** and **My MMDT point** (and `/expiry` and `/points` in a registered group: no admin rights are needed, and a listed user gets the answer as a reply); a username not in the Sheet, or an account without a Telegram username, gets the "not registered" message, in a group and in DM; `curl -i -X POST "$URL/telegram"` returns 403.

16. **Bad revision?** Send traffic back to the previous one: `gcloud run services update-traffic "$SERVICE" --region "$REGION" --to-revisions=PREVIOUS_REVISION=100`.

## Switching to a new sheet

No code change is needed; the sheet is configuration only.

1. GitHub → Settings → Secrets and variables → Actions → Variables: set `SHEET_ID` (the long id in the sheet URL) and `SHEET_GID` (the number after `gid=` in the URL of the tab; it differs per sheet).
2. Open the new sheet → Share → add the runtime service account (`$RUNTIME_SA_EMAIL`) as **Viewer**. Untick "Notify", and do not turn on link sharing.
3. Redeploy so Cloud Run picks up the variables: merging to `main` does it, or re-run the **Deploy to Cloud Run** workflow when only variables changed.

Until the sheet is shared, users get "Sorry, we cannot check right now. Please try again later." (a 403 or 404 in the logs). The first row must have the headers listed above, including `mem_points`.

## Local check with fake data

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
python -m pytest -q
python scripts/demo_lookup.py alice_fake     # offline, fake data only
```
