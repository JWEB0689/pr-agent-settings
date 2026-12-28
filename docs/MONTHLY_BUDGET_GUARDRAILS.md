# Monthly GitHub Budget Guardrails

Permanent runbook to keep `JWEB0689` within **GitHub Pro** (**3,000 Actions minutes/month** for private repos) and **Copilot Pro** (**1,500 AI Credits/month**) every month — with a **20% safety reserve** built in.

Both allowances reset on the **1st of every calendar month at 00:00 UTC** (4:00 PM PST on the last day of the prior month).

---

## 1. Central Workflow Guardrails (`pr-agent-settings`)

All reusable workflows in this repository enforce:

- **`ubuntu-slim` routing on private repos** (`$0.002/min` vs `ubuntu-latest` `$0.006/min` — **3x cheaper** for lightweight API/Python jobs under 15 minutes). Public repos stay on `ubuntu-latest` (free/unlimited standard runners).
- **`timeout-minutes: 10`** on all AI/automation jobs (`timeout-minutes: 30` on CodeQL) instead of GitHub's 360-minute default.
- **Job-level `concurrency:`** (`cancel-in-progress: true` for review/autofix/auto-merge/CodeQL; `false` for Auto-PR / Improve) to stop overlapping pushes from wasting duplicate minutes.
- **No `synchronize` loop:** `pull_request` auto-review runs on `opened`, `ready_for_review`, `reopened`, and `review_requested` only — never on bot pushes (`github.actor != 'github-actions[bot]'`).
- **Private-repo opt-in defaults:** Background PR reviews, auto-merge, auto-PR, autofix, and Dependabot review skip at the job level on private repos unless opted in. Explicit human slash commands (`/review`, `/sign-off`, `/ask`) and `workflow_dispatch` still work.
- **Bot/Copilot failure filtering:** `reusable_auto_pr.yml` and `workflow-failure-to-pr.yml` skip `pr-agent`, `auto-fixer`, `auto-pr`, `improve`, `scheduled failure`, `Copilot`, and `GitHub Advanced Security` events so failures cannot cascade.
- **Lean checkout & toolchain setup:** `fetch-depth: 1` for `pr_agent.yml` and `reusable_repo_improve.yml`; Node setup only runs when `package.json` exists.

### Opt-In Repository Variables (Per Private Repo)

Set under **Settings → Secrets and variables → Actions → Variables** only when you intentionally want a private repo to spend Actions minutes on that automation:

| Variable | Effect when set to `'true'` |
|---|---|
| `ALLOW_PRIVATE_AUTO_REVIEW` | Enables automatic Gemini Muse PR review on PR open/ready + two-stage Dependabot review |
| `ALLOW_PRIVATE_AUTO_MERGE` | Enables automatic auto-merge evaluation after CI or review updates |
| `ALLOW_PRIVATE_AUTO_PR` | Enables automatic Auto-PR creation on labeled issues / real CI failures |
| `ALLOW_PRIVATE_AUTOFIX` | Enables non-manual `workflow_run` / `check_suite` / `scheduled` autofix runs |
| `ALLOW_SYNC_REVIEW` | Re-enables auto-review on `synchronize` (every push to a PR branch) |

---

## 2. GitHub Actions Runner Pricing & Multiplier Reference

Standard GitHub-hosted runners are **free/unlimited on public repositories**. On **private repositories**, every job rounds **up** to the nearest whole minute:

| Runner Label | Per-Minute Rate (USD) | Cost vs `ubuntu-latest` | Best Use |
|---|---:|---:|---|
| `self-hosted` | `$0.000/min` | **0x (Free)** | Recurring private builds, video renders, trading crons, macOS/iOS builds |
| `ubuntu-slim` | `$0.002/min` | **0.33x (3x cheaper)** | Lightweight Python/API/CLI jobs under 15 min (unprivileged container) |
| `ubuntu-24.04-arm` | `$0.005/min` | **0.83x** | ARM64 Linux builds/tests |
| `ubuntu-latest` | `$0.006/min` | **1.00x (baseline)** | General Linux CI, Docker, Android/Gradle builds |
| `windows-latest` | `$0.010/min` | **1.67x** | Windows-only builds/tests |
| `macos-latest` | `$0.062/min` | **10.33x (avoid!)** | Only manual `workflow_dispatch` releases if no local Mac runner exists |

---

## 3. Monthly Budget Ceilings & Weekly Pacing

Target **≤ 80%** of both quotas every month, keeping **20% in reserve**.

| Checkpoint | Day of Month | Max Actions Minutes (Private) | Max Copilot AI Credits | Action if Over Pace |
|---|---:|---:|---:|---|
| **Week 1** | Day 7 | **600 min** (20%) | **300 credits** (20%) | Check Billing → Usage; pause top-burning cron |
| **Week 2** | Day 14 | **1,200 min** (40%) | **600 credits** (40%) | Switch non-essential private builds to `workflow_dispatch` |
| **Week 3** | Day 21 | **1,800 min** (60%) | **900 credits** (60%) | Pause Copilot cloud agent; use Auto/lightweight models only |
| **Week 4** | Day 28 | **2,400 min** (80%) | **1,200 credits** (80%) | Freeze non-essential private workflows until 1st of next month |
| **Hard Cap** | Month-end | **3,000 min** (100%) | **1,500 credits** (100%) | $0 overage budget stops charges automatically |

---

## 4. Private Repository Playbook (14 Repos)

| Private Repository | Target Actions Cap | Recommended Policy |
|---|---:|---|
| `weberdigitalco-tiktok-autopost` | **700 min** | Reduce 3x/day → 2x/day (62 runs/mo), cache FFmpeg/assets, `timeout-minutes: 10` — *best candidate for `setup_self_hosted_runner.sh`* |
| `Alaca-Trader` | **400 min** | Schedule Mon–Fri US market hours only (skip weekends + market holidays), use `ubuntu-slim`, disable CodeQL/Auto-PR |
| `copilot-port` | **175 min** | Build Android APK on `workflow_dispatch` or version tags only; add Gradle cache + `concurrency` — *or make public if no secrets* |
| `mobile-copilot` | **175 min** | Same as `copilot-port` (on-demand/tags + cache + `concurrency`) |
| `SignApps` | **100 billed min** | **No** `push`/`PR`/`schedule` macOS or Swift CodeQL runs (10.3x rate); `workflow_dispatch` only or local Mac self-hosted runner |
| `signer` | **100 billed min** | Same as `SignApps` |
| `Agent` | **50 min** | Disable `APIsec` cron, weekly `CodeQL Advanced`, and `Workflow Failure to Auto-PR` |
| `pr-guardian-for-jweb0689-new-bot-2` | **25 min** | Disable recurring/bot workflows; manual dispatch only |
| `pr-review-sentinel-bot-3` | **25 min** | Disable recurring/bot workflows; manual dispatch only |
| `jweb0689-review-bot-bot-4` | **25 min** | Disable recurring/bot workflows; manual dispatch only |
| `ci-failure-sleuth-bot-1` | **25 min** | Disable recurring/bot workflows; manual dispatch only |
| `Converter` | **35 min** | Manual `workflow_dispatch` only |
| `esp32-plan` | **35 min** | Manual `workflow_dispatch` only |
| `agent-setup-backup` | **30 min** | Manual `workflow_dispatch` only |
| *Ad-hoc debugging / releases* | **500 min** | Reserved buffer before hitting the 2,400-min target cap |
| *20% Safety Reserve* | **600 min** | Untouched buffer (2,400 → 3,000) |

---

## 5. Copilot Pro AI Credits Checklist (1,500 Credits/Month)

1. **Use Auto model selection** (10% discount on paid Copilot plans) or lightweight/mid-tier models for routine work; save reasoning models for architecture & planning. *(Note: the 30% Copilot Fusion promotion expires Dec 31, 2026.)*
2. **Keep inline completions as your default** — code completions and next-edit suggestions are unlimited on Copilot Pro and do not burn AI Credits.
3. **Preserve the prompt cache** — cached tokens bill at ~10% of input price. Do not switch models, reasoning levels, or MCP toolsets mid-session.
4. **Separate phases across sessions** — plan in one session, then run `/new` or `/clear` before implementing on a cheaper model; use `/compact` on long CLI threads.
5. **Set AI credit session limits** in Copilot CLI/SDK before starting any agentic task.
6. **Turn off automatic Copilot PR Reviewer & Cloud Agent** triggers across repos (use Gemini Muse with `GEMINI_API_KEY` on public repos instead).

---

## 6. One-Time GitHub Settings & Fleet Scripts

1. **Keep payment method current:** `https://github.com/settings/billing/payment_information` (failed payments lock Actions & Copilot even after the 1st-of-month reset).
2. **Set hard `$0` overage budgets + alerts (50% / 75% / 90%):** `https://github.com/settings/billing/budgets` for both **GitHub Actions** and **Copilot AI Credits**.
3. **Disable automatic Copilot PR Reviewer & Cloud Agent:** `https://github.com/settings/copilot/features`.
4. **Audit & trim all private repos:**
   ```bash
   ./scripts/audit_and_optimize_fleet.sh --dry-run
   ./scripts/audit_and_optimize_fleet.sh --apply
   ```
5. **Move heavy recurring private repos to 0 billed minutes:**
   ```bash
   ./scripts/setup_self_hosted_runner.sh JWEB0689/weberdigitalco-tiktok-autopost
   ```
