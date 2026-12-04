# Munim

Munim is a personal Indian-market research companion. It gathers daily market bars and RSS headlines, compares them with earlier reports and notes, and sends two Telegram briefings each day. Each briefing explains the observed moves, plausible drivers, competing explanations and one thing to check in the next session.

Munim is for research and education only and does not provide investment advice.

GitHub Actions runs the Python jobs at **10:15 IST** and **18:15 IST** daily. The morning update uses timestamped five-minute Indian index bars when available, and the evening update covers the close. A Sunday job reviews the research notes at **10:00 IST**. On weekends, holidays or missing intraday data, the morning report uses the last available session and relevant news. Supabase stores reports, observed data, source evidence, notes and predictions. The model uses this memory in later runs without fine-tuning.

## Set up Supabase

1. Open your existing Supabase project. Open **SQL Editor → New query**, paste [supabase_schema.sql](supabase_schema.sql) and click **Run**. Existing Munim installations with duplicate digest rows should review and reconcile those rows before reapplying the schema. The migration preserves historical reports.
2. Open **Connect** and copy the **Project URL**, which looks like `https://PROJECT_REF.supabase.co`. Use it as `SUPABASE_URL`.
3. Go to **Settings → API Keys → Secret keys**. Copy or create a backend key beginning with `sb_secret_`. Use it as `SUPABASE_SERVICE_KEY`. A legacy `service_role` JWT also works. Keep the backend key in GitHub Actions secrets or server environment variables.

[Supabase API keys](https://supabase.com/docs/guides/getting-started/api-keys) · [Free project pausing](https://supabase.com/docs/guides/platform/free-project-pausing)

## Set up Telegram and Groq

1. Create a bot using **@BotFather → /newbot**. Keep its token as `TELEGRAM_BOT_TOKEN`. Open the bot's private chat, press **Start** and send a message so Telegram exposes the chat to the bot.
2. Run the following in PowerShell from the project directory. Paste the full BotFather token at the hidden prompt. When the command shows a Telegram link, open it privately and send a fresh message while the command waits. If Python is installed as `py` on your machine, substitute `py` for `python`. If you already configured a webhook, obtain the ID from your existing configuration.

   ```powershell
   python -m pip install -r requirements-actions.txt
   python -m bot.run chat-id
   ```

3. Copy the number after `TELEGRAM_CHAT_ID=`. Save it as the GitHub Actions secret `TELEGRAM_CHAT_ID`. Create a Groq key as `GROQ_API_KEY`. Defaults are `openai/gpt-oss-120b` and `openai/gpt-oss-20b`. If needed, override them with repository Actions variables `LLM_MODEL` and `LLM_FALLBACK_MODEL`.

[Telegram BotFather tutorial](https://core.telegram.org/bots/tutorial) · [Groq API keys](https://console.groq.com/keys) · [Groq quotas](https://console.groq.com/docs/rate-limits)

## Host and test the scheduled reports

Use **GitHub Actions** to run the scheduled reports. Standard GitHub-hosted runners are free for public repositories. Supabase and Groq are used within their free-tier quotas. No computer needs to stay on. GitHub can delay scheduled runs and disables public schedules after 60 days without repository activity.

Each report has a backup trigger 20 minutes after its main schedule. The database prevents duplicate delivery. A scheduled delivery can start from **10:15 to before 11:15 IST** or from **18:15 to before 19:15 IST** for its respective slot. Jobs that miss their window skip the report. Manual runs can be used outside these windows.

1. Push the code to the repo's default branch. Open **Settings → Secrets and variables → Actions → New repository secret**. Add these five entries:

   | Name | Value |
   | --- | --- |
   | `SUPABASE_URL` | Supabase Project URL |
   | `SUPABASE_SERVICE_KEY` | Supabase backend secret key |
   | `GROQ_API_KEY` | Groq API key |
   | `TELEGRAM_BOT_TOKEN` | BotFather token |
   | `TELEGRAM_CHAT_ID` | Numeric private chat ID |

2. Open **Actions → Munim digests → Run workflow**. Select **check** to verify Supabase reads, Groq JSON output, the private Telegram chat and market feed availability. The run sends no Telegram message.
3. Run it again with **evening** for the end-to-end test. Verify the report arrives in Telegram and that **Table Editor → digests** shows `delivery_status = sent`. A manual run counts as that day's slot. Use **morning** if an evening report was already sent today.

If Telegram delivery times out, inspect the private chat and the matching `sending` row in **Table Editor → digests**. If the full report arrived, set that row to `sent`. If it definitively did not arrive, remove the matching `sending` row and rerun that slot. A read timeout has an ambiguous result, so the bot pauses that slot instead of risking a duplicate.

[GitHub repository secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets) · [Runner pricing](https://docs.github.com/en/actions/how-tos/write-workflows/choose-where-workflows-run/choose-the-runner-for-a-job) · [Schedule limitations](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

### Give the reports an independent trigger with Supabase Cron

1. Create a [fine-grained GitHub token](https://github.com/settings/personal-access-tokens/new) scoped to `05Atharva/Munim` with **Actions → Read and write**. Save it in the Munim project's **Integrations → Vault** as `munim_github_dispatch_token`. Update the Vault value when the token is rotated.
2. Run [supabase_cron.sql](supabase_cron.sql) in **SQL Editor**. Supabase will dispatch the work at **10:15 AM and 6:15 PM IST**, with GitHub's own schedules also available. All triggers share the database duplicate check and the delivery windows.
3. Run `select munim_internal.dispatch_digest('check');` in SQL Editor. This queues a no-send readiness run on GitHub. Verify it under **Actions → Munim digests**. If no run appears, inspect the dispatch status with `select status_code, timed_out from net._http_response where id = YOUR_REQUEST_ID;`.

[Supabase Cron](https://supabase.com/docs/guides/cron) · [GitHub workflow dispatch permissions](https://docs.github.com/en/rest/actions/workflows#create-a-workflow-dispatch-event)

## Optional two-way chat

To ask Munim questions and use commands like `/report` and `/memory`, create a **Render Blueprint** from the repo using [render.yaml](render.yaml). Enter the same five values under the service's environment variables and add `TELEGRAM_WEBHOOK_SECRET`. Generate a random value locally and save the same value in Render and your temporary shell environment:

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Once the service is live, run this from the project directory with `TELEGRAM_BOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET` in your shell:

```powershell
python -m bot.run set-webhook https://YOUR-SERVICE.onrender.com/telegram
```

Send `/help` to the bot. The first reply after idle time can take longer because Render spins down its free services. Render's cron jobs have a monthly minimum charge. Cloudflare Workers Free has a 10 ms Cron CPU budget and would require reworking this Python job.

[Render free web services](https://render.com/docs/free) · [Render Cron pricing](https://render.com/docs/cronjobs) · [Cloudflare Worker limits](https://developers.cloudflare.com/workers/platform/limits/)

## Research inputs and memory

- Yahoo Finance provides unofficial daily bars. The briefing labels equity session status and withholds provisional closes or non-equity bars with unverified settlement times from its analysis. The raw snapshot remains in Supabase.
- Munim retries missing Nifty 50, Sensex and Nifty Bank closes once per report and names any that remain unavailable. The watch line uses levels 0.5% above or below the last completed provider close, rounded to two decimals. The digest logs watch-line fallback reasons and flags occurrences of rate-sensitive wording for source checks.
- Reports use short sections with bold Telegram headings and clickable source references. A second Groq pass checks the draft against its evidence. If that review fails, the bot sends observed data only. Exchange-wide breadth, verified institutional flows, earnings calendars and company announcements still need dedicated data sources.
- Munim records each prediction's baseline, window and grading rule. A threshold needs to be at least 0.25% away from the last close in the forecast direction. GitHub Actions runs `grade` daily at **19:25 IST** using stored closes. A missing close needed to decide an outcome yields `unclear`. Historical claims without a recorded rule become `unclear` when due.
- Recent reports and memory are sent to Groq when generating the next reply. The private Telegram chat can store explicitly provided preferences.

## Local verification

Use Python 3.12 on a hosted runner. The CLI reads environment variables directly. [.env.example](.env.example) lists their names.

```powershell
python -m pip install -r requirements.txt pytest
$env:APP_ENV = "test"
python -m pytest -q
```

For a local preview, set `APP_ENV=development`, `ALLOW_LOCAL_STORE=1`, `DRY_RUN=1` and `GROQ_API_KEY` in the environment, then run `python -m bot.run evening`. The preview prints a report without sending it or writing memory.

For an existing deployment, reapply [supabase_schema.sql](supabase_schema.sql) to enable prediction writes and grading. Briefings continue during the migration. Use `python -m bot.run grade` with `DRY_RUN=1` to preview outcomes without updating the scorecard.
