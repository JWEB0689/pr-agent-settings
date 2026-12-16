#!/usr/bin/env bash
# Gemini Muse installer — run inside your repo clone.
# Adds the trigger workflow; you add the GEMINI_API_KEY secret (free key:
# https://aistudio.google.com/apikey). No per-seat fee, no trial.
set -euo pipefail
OWNER="${1:-$(gh repo view --json owner --jq .owner.login)}"
mkdir -p .github/workflows
curl -fsSL https://raw.githubusercontent.com/JWEB0689/pr-agent-settings/main/.github/workflows/pr-agent-repo-trigger.yml \
  | sed "s/JWEB0689/$OWNER/g" > .github/workflows/pr-agent-repo-trigger.yml
echo "Installed .github/workflows/pr-agent-repo-trigger.yml for owner $OWNER"
echo "Next: gh secret set GEMINI_API_KEY   # paste your Gemini API key"
echo "Then commit, push, open a PR — Gemini Muse reviews it automatically. Comment /help for all commands."
