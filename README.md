# PR-Agent Central Configuration (`Gemini Muse`)

<p align="center">
  <img src="assets/muse-cat.svg" width="96" alt="Gemini Muse Cat" />
  <br/>
  <img src="assets/muse-logo.svg" width="220" alt="Gemini Muse Logo" />
</p>

This repository houses the central configuration (`.pr_agent.toml`), Qodo-parity review engine ([`scripts/qodo_review.py`](scripts/qodo_review.py)), autonomous repair engine ([`scripts/autofix.py`](scripts/autofix.py)), and reusable GitHub Actions workflows across all repositories owned by [@JWEB0689](https://github.com/JWEB0689).

## What Gets Posted on Every PR

On every Pull Request (`opened`, `reopened`, `synchronize`, or `/review`), **Gemini Muse** posts and updates three Qodo-style comments:

1. **PR Summary by Gemini Muse**:
   - One-line headline + type & effort badges (`🐞 Bug fix`, `⚙️ Configuration changes`, `🕐 10-20 Minutes`)
   - **AI Description** bullet summary
   - **Diagram** (`mermaid` `graph TD` flowchart of the PR changes)
   - **High-Level Assessment** with alternative approaches (`➕` pros / `➖` cons) and a **Recommendation**
   - **Files changed (`+X / -Y`)** grouped semantically (`Bug fix`, `Enhancement`, `Configuration`, `Other`) with per-file summaries and direct `#diff-...` links

2. **Code Review by Gemini Muse**:
   - Category counters: `🐞 Bugs (X)` · `📘 Rule violations (Y)` · `📎 Requirement gaps (Z)`
   - **Zero-issues state**: Displays the **Gemini Muse Cat** illustration + *"Great, no issues found!"*
   - **Actionable findings**: Grouped by severity (`High`, `Medium`, `Low`), each expandable with:
     - **Description** of the bug/risk
     - **Code & Fix Diff** (`diff` block showing `-` original and `+` fixed code + file line links)
     - **Evidence** from the diff/codebase
     - **Agent prompt** — ready-to-copy prompt block (`## Issue description`, `## Fix Focus Areas`, `## Recommended Fix`) for AI coding tools
   - **Inline GitHub `suggestion` comments** for one-click per-line commits

3. **Gemini Muse Fixer & 1-Click Sign-Off**:
   - Displays the combined **Proposed Fix Diff** across all flagged files
   - **1-Click Sign-Off Checkbox**: Tick `- [ ] 🚀 Sign-Off & Commit All Fixes` directly in the comment (or comment `/sign-off` / `/autofix`) to apply all fixes, verify with the repo's test runner, and commit to the PR branch.

## Per-Repository Setup

Copy [`.github/workflows/pr-agent-repo-trigger.yml`](.github/workflows/pr-agent-repo-trigger.yml) into the target repo's `.github/workflows/` directory and ensure the `GEMINI_API_KEY` secret is configured.

## Why Gemini Muse instead of Qodo / PR-Agent?

| | Gemini Muse | Qodo Merge | PR-Agent (OSS) |
|---|---|---|---|
| Price | Free — your Gemini key only | Per-seat, trial ends | Free — your model key |
| Review + summary + diagram | ✅ | ✅ | Partial |
| Inline committable suggestions | ✅ | ✅ | ✅ |
| **1-click Sign-Off: apply + verify + commit all fixes** | ✅ | ❌ | ❌ |
| **Per-finding Apply/Resolve checkboxes** | ✅ | ❌ | ❌ |
| Agent prompts for AI coding tools | ✅ | ✅ | ❌ |
| `/security`, `/merge_ready`, `/release_notes` | ✅ | ❌ | ❌ |
| Auto-PR from issues + CI failures | ✅ | ❌ | ❌ |
| Repo-wide `/improve` | ✅ | ❌ | ❌ |
| **Merge Risk score + auto `Merge Risk:` labels** | ✅ | ✅ (Paid) | ❌ |
| **Custom Rules (`.muse/rules.md`, `CLAUDE.md`, `AGENTS.md`)** | ✅ | ✅ (Paid) | ❌ |
| **Linked GitHub Issue acceptance-criteria check** | ✅ | ✅ (Paid) | ❌ |
| **Cross-file caller context (`git grep`, zero hosted index)** | ✅ | ✅ (Paid) | ❌ |
| **Persistent `/dismiss <id> <reason>` memory** | ✅ | ✅ (Paid) | ❌ |
| **Review Effort auto model routing (cost saver)** | ✅ | ✅ (Paid) | ❌ |
| **Local CLI pre-PR review (`--local`)** | ✅ | ✅ (Paid) | ❌ |
| Closed-PR / bot-loop guards | ✅ | — | — |

Commands: `/review` `/improve` `/improve-code-review` `/describe` `/ask` `/ask_line`
`/sign-off` `/dismiss` `/implement` `/security` `/merge_ready` `/release_notes` `/test`
`/add_docs` `/analyze` `/similar_issue` `/find_similar_component`
`/update_changelog` `/generate_labels` `/custom_prompt` `/config` `/help`

## Install in your repo (1 minute)

```bash
curl -fsSL https://raw.githubusercontent.com/JWEB0689/pr-agent-settings/main/install.sh | bash
gh secret set GEMINI_API_KEY   # free key from https://aistudio.google.com/apikey
```

Commit the workflow, open a PR — Gemini Muse reviews it automatically.

## Drop-In GitHub Action (For Any Open-Source Repo)

Anyone can use Gemini Muse in 10 lines with zero external servers and a free Gemini API key:

```yaml
name: Gemini Muse Review
on:
  pull_request:
    types: [opened, ready_for_review, reopened, synchronize]
  issue_comment:
    types: [created]

permissions:
  contents: read
  pull-requests: write
  issues: write

jobs:
  muse:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: JWEB0689/pr-agent-settings@main
        with:
          gemini-api-key: ${{ secrets.GEMINI_API_KEY }}
```

## Local CLI Pre-PR Review (No GitHub Actions Needed)

```bash
GEMINI_API_KEY=your_key python3 scripts/qodo_review.py --local origin/main
```

Add custom team standards in `.muse/rules.md` (or `CLAUDE.md` / `AGENTS.md`) and Gemini Muse will enforce them with citations on every review.
