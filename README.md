# AI Model Tracker

Your own early-news radar for AI models. It checks public sources every
15 minutes and sends a Telegram/Discord message when something **new**
shows up: a new model ID, a stealth model, a new Hugging Face repo, a
"add support for X" commit, a docs change, or a new model name hidden in a
web app's code.

This is the same playbook tracker accounts use. They just run more sources
and have a Discord full of people watching.

---

## 1. What it watches (and why each one leaks early)

| # | Source | Why it's early | Key needed? |
|---|--------|----------------|-------------|
| 1 | **API model lists** (OpenAI, Anthropic, Gemini, xAI, Mistral, DeepSeek) | New model IDs often appear in `/models` hours or days before the blog post | Your own API key (free tier is fine) |
| 2 | **OpenRouter**, new IDs **and price/context changes** | Labs test "stealth"/cloaked models here under fake names; you also get 💲 alerts for price drops, models going FREE, or 200K → 1M context | No |
| 2a | **LiteLLM prices file, Vercel AI Gateway, OpenCode Zen** (models.dev optional) | New model IDs, exact prices and context sizes often land in these catalogs hours or days early; OpenCode Zen lists stealth/free models | No |
| 2c | **VS Code extensions** (Copilot Chat, Gemini Code Assist, Claude Code, Cline, Roo Code) | Every new version and pre-release; all but Claude Code are **scanned** for model names on each new version | No |
| 2b | **npm packages** (Claude Code, Codex, Gemini CLI) | Every new version per tag (latest/next/alpha/nightly). Claude Code and Gemini CLI are also **scanned** for model names on each new version | No |
| 3 | **Hugging Face orgs** | Open-weight models (Qwen, DeepSeek, Llama, Amazon…) land here first, sometimes as empty placeholders | No |
| 4 | **GitHub repos**: commits, **pull requests** and releases (SDKs, vLLM, Codex, Claude Code, Gemini CLI, OpenClaw…) | Engineers add support for a model before or on launch day; PRs show it while work is still in progress | Token needed when run on your PC (60/hour limit without) |
| 5 | **Company news** (RSS for OpenAI, Google, DeepMind, HF, Mistral, Qwen; pages for Anthropic and xAI) | Official announcement, which confirms a leak | No |
| 6 | **Docs and changelogs** (Claude models and release notes, Claude Code CHANGELOG, Antigravity, MiniMax, xAI) | Model or pricing rows sometimes go up early | No |
| 7 | **Web-app code** (Gemini, AI Studio, ChatGPT, Grok) | Unreleased model names sit in the JavaScript before launch. This is the classic "spotted in code" leak | No |

On the first test run, the code scan alone found names like `gpt-6-sol`,
`gpt-5.6-luna`, `gemini-4-hydrogen`, `gemini-4-neon` and `grok-4-7-unified`
sitting in public JavaScript. Treat these as **codenames found in code, not
confirmed products**.

---

## 2. How it works

```
 every 15 min
     │
     ▼
 fetch each source ──► compare with last time (state/*.json) ──► anything NEW?
                                                                   │ yes
                                                                   ▼
                                     🔥 hot keyword?  → Telegram + Discord + findings.log
```

* **First run = baseline only.** It saves what exists today and sends
  nothing, so you are not flooded.
* It remembers every ID it has ever seen, so the same model never alerts twice.
* **🔥 hot list** (`[alerts] hot` in `config.toml`): matches such as
  `gpt-6`, `claude`, `gemini-4` or `preview` get a fire emoji and go to the top.
* Every alert is also saved in `state/findings.log`, so you have a history.
* **Run log:** every run adds one line to `state/runs.log` (time in IST, sources OK,
  errors, how many new items and from where). Open it on GitHub to see it's running.
* **Daily status:** once a day (first run after 9:00 IST, `status_hour` in
  `config.toml`) Telegram and Discord get "✅ AI Model Tracker is running: N runs,
  N new, any sources with errors". If that message stops coming, something is wrong.
* **Who gets what** (`[alerts]` in `config.toml`): both Telegram and Discord get
  everything, with 🔥 items first. Set either to `"hot"` to get only 🔥 lines there.
* **Price/context alerts** fire only on changes of 10% or more, or a move to
  or from FREE (`min_change_pct` per source). Smaller changes are saved silently.
* **Changing the model-name pattern** starts a fresh baseline for the code scans
  instead of alerting on every old name.

### Files

| File | What it is |
|------|------------|
| `tracker.py` | The program (Python 3.11+, **no packages to install**) |
| `config.toml` | All sources. Add, remove or `enabled = false` here |
| `.env.example` | Copy to `.env` and add your keys and bot tokens |
| `.github/workflows/tracker.yml` | Runs it free on GitHub every 15 minutes |
| `state/` | Memory of what has been seen (created automatically) |
| `state/runs.log` | One line per run: is it running, did anything fail |
| `state/findings.log` | Every alert ever sent |

---

## 3. Set up (10 minutes)

**a) Make your `.env`:**
```powershell
Copy-Item .env.example .env
```
Open `.env` and fill in what you have. Everything is optional.
**No API keys? That's fine.** The 6 API-key sources are switched off
(`enabled = false`), and everything else is free.

**b) Telegram alerts (phone + laptop):**
1. Install Telegram on your phone, and Telegram Desktop (or web.telegram.org) on
   your laptop, **logged in to the same account**. Every bot message shows on both.
2. In Telegram, message **@BotFather** → `/newbot` → pick a name → copy the token into
   `TELEGRAM_BOT_TOKEN` in `.env`.
3. Open your new bot and press **Start** (or send "hi").
4. Get your chat ID:
   ```powershell
   python tracker.py --find-chat-id
   ```
   Copy the `TELEGRAM_CHAT_ID=...` line it prints into `.env`.
5. Make sure the bot chat is **not muted** on either device.

**c) Discord alerts (phone + laptop):**
1. Install Discord on both, logged in to the same account. Make your own server
   (+ → Create My Own), or use one you own.
2. Channel → ⚙ Edit Channel → Integrations → Webhooks → New Webhook → **Copy
   Webhook URL** → paste into `DISCORD_WEBHOOK_URL` in `.env`.
3. **Important:** right-click the server → Notification Settings → **All Messages**.
   Otherwise Discord only notifies on @mentions, and webhook posts arrive silently.

**d) Discord tracker channels (optional, OFF by default):**
By default every alert goes to the one channel of `DISCORD_WEBHOOK_URL`.
To split them like big tracker servers, set `discord_channels = true` in `config.toml`. Then each kind of alert can go to its own read-only channel. Make the channels,
create one webhook in each, and paste each URL into `.env`:

| `.env` line | Channel | Gets |
|---|---|---|
| `DISCORD_WEBHOOK_HOT` | `#🔥-hot-leaks` | a copy of every 🔥 item, from any source |
| `DISCORD_WEBHOOK_CODE` | `#🧩-code-leaks` | model names found in web-app, npm and VS Code code, plus new versions |
| `DISCORD_WEBHOOK_MODELS` | `#🤖-new-models` | OpenRouter, LiteLLM, Vercel, OpenCode, Hugging Face |
| `DISCORD_WEBHOOK_PRICES` | `#💲-price-changes` | price and context changes |
| `DISCORD_WEBHOOK_GITHUB` | `#🐙-github` | commits, pull requests, releases |
| `DISCORD_WEBHOOK_NEWS` | `#📰-official-news` | blogs, news, docs, changelogs |
| `DISCORD_WEBHOOK_URL` | main | anything whose own channel isn't set up yet |

To make them **read-only** (only admins and the tracker can post): put them in one
category → Edit Category → Permissions → @everyone → **Send Messages ❌**,
Send Messages in Threads ❌, Create Threads ❌. Webhooks still post.
`python tracker.py --test-alert` posts one hello in every channel you've set up.
Add each URL as a GitHub secret with the same name.
A source can also be sent to a channel by hand: `channel = "news"` in its `config.toml` block.

Both get **every** alert (`telegram = "all"`, `discord = "all"` in `config.toml`).
Set `telegram = "hot"` if your phone buzzes too much.

**d) Test it:**
```powershell
python tracker.py --test-alert
```

**e) First run (saves the baseline):**
```powershell
python tracker.py
```

---

## 4. Run it 24/7

### Option A: GitHub Actions (free, your PC can be off) ✅ best
1. Create a **public** GitHub repo (unlimited free minutes; private repos get 2,000/month) and upload this folder (`.env` is
   git-ignored and never uploaded).
2. Repo → Settings → Secrets and variables → Actions → add each key from
   `.env` as a secret, with the same names.
3. Actions tab → "AI model tracker" → **Run workflow** once.
   It then runs about every 15 minutes and saves `state/` back to the repo.

> GitHub's schedule can lag 5–20 minutes at busy times. For faster alerts, use option B.

### Option B: Your Windows PC (Task Scheduler)
Run in PowerShell **from this folder**:
```powershell
schtasks /Create /SC MINUTE /MO 10 /TN "AI Model Tracker" /TR "\"$((Get-Command python).Source)\" \"$PWD\tracker.py\""
```
Or keep a window open with:
```powershell
python tracker.py --loop 10
```

### Option C: A small cloud VPS
On any always-on Linux box, add a cron line:
`*/10 * * * * cd ~/model-tracker && python3 tracker.py >> run.log 2>&1`

---

## 5. Tuning (too noisy or too quiet?)

| Want | Change in `config.toml` |
|------|-------------------------|
| Turn a source off | `enabled = false` |
| Test one source | `python tracker.py --only github` |
| More 🔥 words | add to `[alerts] hot` |
| Docs page too noisy | `only_matching = true` (only lines matching the hot list) |
| Code scan picks up UI junk | add an `ignore = '…'` regex to that source |
| Watch another web app | copy a `type = "bundle"` block and change the `url` |
| Watch more GitHub repos / HF orgs | add to `repos = [...]` / `orgs = [...]` |
| A JSON API with a model list | copy a `type = "json_list"` block |
| Alert on price / context changes for another JSON list | add `track_fields = ["pricing.prompt", ...]` |
| Watch another npm package | add it to `packages`; to scan its code, add it to `scan` |
| New codenames in the news | add them to `[alerts] hot` so they get 🔥 |

Each Hugging Face org, GitHub repo, feed and npm package has its **own
baseline**. Adding one later never floods you with its old items.

---

## 6. Level 3: going further (manual or advanced)

These are where the biggest scoops come from. They aren't automated here
because they need a real browser or phone:

1. **Android app teardown** (how TestingCatalog-style posts are made):
   * Install the ChatGPT, Gemini or Claude app update on **your own phone**.
   * Copy the APK off with `adb shell pm path <package>` → `adb pull <path>`.
   * Decompile with **jadx** (free) and search the strings (`res/values/strings.xml`)
     for new feature and model names.
   * Keep the previous version and **diff** the strings. Only what's new matters.
2. **Sites that block scripts** (claude.ai, meta.ai return 403 to plain
   requests): open them in a normal browser → DevTools → Sources/Network, and
   search the JS for model names. Or automate it with Playwright, which uses a
   real browser.
3. **Arenas**: watch LMArena, WebDev Arena and Design Arena by hand for new
   anonymous codenames in battles, and test them with "who made you?" style
   prompts.
4. **People**: turn on post notifications for the known tracker accounts and
   join their Discords. Your bot gives you the *proof*; they give you *context*.

---

## 7. Rules: stay clean

* ✅ Only read what servers send to **anyone** (public pages, public code, your own API key).
* ❌ Don't force hidden features on, use someone else's keys or accounts, or
  hammer sites (10–15 minutes is plenty).
* ❌ Don't post anything from NDAs, insiders or private betas you agreed to keep secret.
* 📝 When posting, say **"spotted in code"** or **"appeared in the API list"**, not
  "confirmed". Codenames get renamed or cancelled all the time, and accuracy is
  what makes people trust a tracker.

---

## 8. From alert to Short (your workflow)

1. 🔥 alert arrives → screenshot the alert and the source (JSON, code or commit).
2. Check a second source (is it on OpenRouter too? in the SDK?).
3. Post fast: "New model spotted in <app> code: `gemini-4-neon`".
   The evidence screenshot is your B-roll.
4. When the blog post drops (the RSS alert), make the follow-up: "I told you yesterday…"
