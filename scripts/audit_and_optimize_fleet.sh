#!/usr/bin/env bash
# Audit and optionally optimize GitHub Actions workflows across a user's fleet
# to keep private-repo compute under GitHub Pro's 3,000 min/month quota and
# reduce wasted AI/Actions triggers on public repos.
#
# Usage:
#   ./scripts/audit_and_optimize_fleet.sh [--owner OWNER] [--apply]
#
# Default mode is --dry-run (read-only). Pass --apply to disable noisy or
# looping non-essential workflows on PRIVATE repositories only.

set -euo pipefail

OWNER="JWEB0689"
APPLY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --owner)
      if [[ $# -lt 2 ]]; then
        echo "Error: --owner requires a value." >&2
        exit 2
      fi
      OWNER="$2"
      shift 2
      ;;
    --apply)
      APPLY=1
      shift
      ;;
    --dry-run)
      APPLY=0
      shift
      ;;
    -h|--help)
      sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Error: unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

for cmd in gh jq base64 python3; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: required command '$cmd' not found on PATH." >&2
    exit 1
  fi
done

echo "Auditing repositories for owner: ${OWNER}"
echo "Mode: $([[ $APPLY -eq 1 ]] && echo 'APPLY (will disable non-essential noisy workflows on PRIVATE repos)' || echo 'DRY-RUN (read-only)')"
echo ""

REPOS_JSON="$(gh repo list "$OWNER" --limit 200 --json nameWithOwner,isPrivate,pushedAt)"
PRIVATE_COUNT="$(jq '[.[] | select(.isPrivate == true)] | length' <<<"$REPOS_JSON")"
PUBLIC_COUNT="$(jq '[.[] | select(.isPrivate == false)] | length' <<<"$REPOS_JSON")"

echo "Discovered ${PRIVATE_COUNT} private repo(s) and ${PUBLIC_COUNT} public repo(s)."
echo ""

# Repos whose scheduled/looping workflows should be aggressively disabled in --apply mode
is_bot_or_agent_repo() {
  local repo_name="$1"
  case "$repo_name" in
    Agent|pr-guardian-*|pr-review-sentinel-*|jweb0689-review-bot-*|ci-failure-sleuth-*)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# Business / app repos whose core workflow stays enabled (we print tailored recommendations)
is_essential_private_repo() {
  local repo_name="$1"
  case "$repo_name" in
    weberdigitalco-tiktok-autopost|Alaca-Trader|copilot-port|mobile-copilot)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# Workflows that are safe and high-value to disable on private repos in --apply mode
should_disable_private_workflow() {
  local repo_name="$1"
  local wf_name="$2"
  local wf_path="$3"
  local wf_lower
  wf_lower="$(printf '%s %s' "$wf_name" "$wf_path" | tr '[:upper:]' '[:lower:]')"

  case "$wf_lower" in
    *"codeql advanced"*|*"codeql.yml"*|*"codeql.yaml"*)
      return 0
      ;;
    *"apisec"*)
      return 0
      ;;
    *"workflow failure to auto-pr"*|*"workflow-failure-to-pr"*)
      return 0
      ;;
    *"autonomous ai auto-fixer"*|*"autofix.yml"*|*"autofix.yaml"*)
      return 0
      ;;
    *"auto pr"*|*"auto-pr.yml"*|*"auto-pr.yaml"*)
      return 0
      ;;
  esac

  if is_bot_or_agent_repo "$repo_name"; then
    # Disable non-manual / recurring workflows on generated bot repos & Agent
    if [[ "$wf_path" == .github/workflows/* ]]; then
      return 0
    fi
  fi

  return 1
}

disable_workflow() {
  local full_repo="$1"
  local wf_id="$2"
  local wf_name="$3"
  local wf_path="$4"

  if [[ "$wf_path" == dynamic/* ]]; then
    echo "    [MANUAL] Dynamic workflow '${wf_name}' (${wf_path}) cannot be disabled via Actions API."
    echo "             Turn it off at https://github.com/${full_repo}/settings or https://github.com/settings/copilot/features"
    return 0
  fi

  if [[ $APPLY -eq 1 ]]; then
    if gh api -X PUT "repos/${full_repo}/actions/workflows/${wf_id}/disable" >/dev/null 2>&1; then
      echo "    [DISABLED] ${wf_name} (${wf_path}, id=${wf_id})"
    else
      echo "    [ERROR] Failed to disable ${wf_name} (${wf_path}, id=${wf_id})"
    fi
  else
    echo "    [WOULD DISABLE] ${wf_name} (${wf_path}, id=${wf_id})"
  fi
}

echo "================================================================"
echo "SECTION 1: PRIVATE REPOSITORIES (Billable Actions Minutes)"
echo "================================================================"

PRIVATE_FINDINGS=0
ACTIONS_DISABLED=0

while IFS= read -r full_repo; do
  repo_name="${full_repo#*/}"
  echo ""
  echo ">>> ${full_repo}"

  if is_essential_private_repo "$repo_name"; then
    echo "    [TAG] Essential business/app repo — core workflow preserved."
    case "$repo_name" in
      weberdigitalco-tiktok-autopost)
        echo "    [TIP] Cap at 2x/day (62 runs/mo), cache FFmpeg/assets, timeout-minutes: 10, or move to self-hosted runner."
        ;;
      Alaca-Trader)
        echo "    [TIP] Run Mon-Fri market hours only (skip weekends + holidays), use ubuntu-slim, or move to self-hosted runner."
        ;;
      copilot-port|mobile-copilot)
        echo "    [TIP] Build Android APK on workflow_dispatch/tags only, add Gradle cache + concurrency, or make public if no secrets."
        ;;
    esac
  elif [[ "$repo_name" == "SignApps" || "$repo_name" == "signer" ]]; then
    echo "    [TAG] macOS-risk repo (~10.3x billing multiplier: \$0.062/min vs \$0.006/min Linux!)."
    echo "    [TIP] Keep push/PR/schedule macOS runs OFF; use workflow_dispatch or a local Mac self-hosted runner."
  elif is_bot_or_agent_repo "$repo_name"; then
    echo "    [TAG] Bot/Agent repo — all non-dynamic workflows flagged to disable in --apply mode."
  fi

  if ! WF_JSON="$(gh api "repos/${full_repo}/actions/workflows?per_page=100" 2>&1)"; then
    echo "    [ACCESS] Could not list workflows (check token / GitHub App access)."
    continue
  fi

  ACTIVE_COUNT="$(jq '[.workflows[] | select(.state == "active")] | length' <<<"$WF_JSON")"
  if [[ "$ACTIVE_COUNT" -eq 0 ]]; then
    echo "    No active workflows."
    continue
  fi

  while IFS=$'\t' read -r wf_id wf_name wf_path; do
    echo "  - ACTIVE: ${wf_name} | ${wf_path}"

    # Flag dynamic Copilot workflows
    if [[ "$wf_path" == dynamic/agents/copilot* || "$wf_path" == dynamic/copilot-swe-agent/* ]]; then
      echo "    [ALERT] Copilot dynamic workflow consumes AI Credits + private Actions minutes!"
      echo "            Disable at https://github.com/settings/copilot/features"
      PRIVATE_FINDINGS=$((PRIVATE_FINDINGS + 1))
      continue
    fi

    # Inspect YAML content when available
    if [[ "$wf_path" == .github/workflows/* ]]; then
      RAW_YAML="$(gh api "repos/${full_repo}/contents/${wf_path}" --jq '.content // empty' 2>/dev/null | tr -d '\n' | base64 -d 2>/dev/null || true)"
      if [[ -n "$RAW_YAML" ]]; then
        if grep -qiE 'macos-' <<<"$RAW_YAML"; then
          echo "    [COST-10x] Uses macOS runner (\$0.062/min — ~10.3x Linux rate)!"
          PRIVATE_FINDINGS=$((PRIVATE_FINDINGS + 1))
        fi
        if grep -qiE 'windows-' <<<"$RAW_YAML"; then
          echo "    [COST-1.7x] Uses Windows runner (\$0.010/min — 1.67x Linux rate)."
          PRIVATE_FINDINGS=$((PRIVATE_FINDINGS + 1))
        fi
        if grep -qE '^[[:space:]]*schedule:' <<<"$RAW_YAML"; then
          echo "    [CRON] Contains schedule: trigger (verify cadence & market/business hours)."
          PRIVATE_FINDINGS=$((PRIVATE_FINDINGS + 1))
        fi
        if ! grep -qE 'timeout-minutes:' <<<"$RAW_YAML"; then
          echo "    [GUARD] Missing timeout-minutes (defaults to 360 min / 6 hr!)."
          PRIVATE_FINDINGS=$((PRIVATE_FINDINGS + 1))
        fi
        if ! grep -qE 'concurrency:' <<<"$RAW_YAML"; then
          echo "    [GUARD] Missing concurrency group (overlapping pushes burn duplicate minutes)."
          PRIVATE_FINDINGS=$((PRIVATE_FINDINGS + 1))
        fi
      fi
    fi

    if should_disable_private_workflow "$repo_name" "$wf_name" "$wf_path"; then
      disable_workflow "$full_repo" "$wf_id" "$wf_name" "$wf_path"
      if [[ $APPLY -eq 1 && "$wf_path" != dynamic/* ]]; then
        ACTIONS_DISABLED=$((ACTIONS_DISABLED + 1))
      fi
    fi
  done < <(jq -r '.workflows[] | select(.state == "active") | [.id, .name, .path] | @tsv' <<<"$WF_JSON")
done < <(jq -r '.[] | select(.isPrivate == true) | .nameWithOwner' <<<"$REPOS_JSON")

echo ""
echo "================================================================"
echo "SECTION 2: PUBLIC REPOSITORIES (Copilot Dynamic Workflow Check)"
echo "================================================================"
echo "(Standard Linux runners are free on public repos, but Copilot"
echo " dynamic workflows still consume your 1,500 monthly AI Credits.)"
echo ""

PUBLIC_COPILOT_COUNT=0
while IFS=$'\t' read -r full_repo; do
  WF_JSON="$(gh api "repos/${full_repo}/actions/workflows?per_page=100" 2>/dev/null || echo '{"workflows":[]}')"
  COPILOT_WFS="$(jq -r '.workflows[] | select(.state == "active" and ((.path | startswith("dynamic/agents/copilot")) or (.path | startswith("dynamic/copilot-swe-agent")))) | "\(.name) (\(.path))"' <<<"$WF_JSON")"
  if [[ -n "$COPILOT_WFS" ]]; then
    echo ">>> ${full_repo}"
    while IFS= read -r line; do
      echo "    [AI-CREDITS] Active: ${line}"
      PUBLIC_COPILOT_COUNT=$((PUBLIC_COPILOT_COUNT + 1))
    done <<<"$COPILOT_WFS"
  fi
done < <(jq -r '.[] | select(.isPrivate == false) | .nameWithOwner' <<<"$REPOS_JSON")

echo ""
echo "================================================================"
echo "SUMMARY"
echo "================================================================"
echo "Private repos audited:              ${PRIVATE_COUNT}"
echo "Private workflow risk flags:        ${PRIVATE_FINDINGS}"
echo "Private workflows disabled now:     ${ACTIONS_DISABLED}"
echo "Public repos w/ Copilot workflows:  ${PUBLIC_COPILOT_COUNT} workflow(s)"
echo ""
if [[ $APPLY -eq 0 ]]; then
  echo "Dry-run complete — no changes made. Re-run with --apply to disable flagged private-repo workflows."
fi
if [[ $PUBLIC_COPILOT_COUNT -gt 0 ]]; then
  echo "Action: Disable automatic Copilot PR Reviewer & Cloud Agent at https://github.com/settings/copilot/features"
fi
