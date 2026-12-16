#!/usr/bin/env python3
"""Gemini Muse auto-merge engine — the closing half of the unified loop.

One pipeline (Jeremy, Dec 16 2026: "integrate this with the Gemini muse pr
agent to be one thing; auto fix if it fails creates an auto pull request",
arming policy: every PR auto-merges when green):

  PR opens -> Gemini Muse reviews -> findings / failing checks go to
  autofix (commits to the PR branch) -> this engine re-evaluates on every
  CI completion and every review update -> squash-merge when green ->
  a post-merge workflow failure on the default branch becomes an Auto-PR
  fix PR, which loops through the same review/autofix/auto-merge path.

"Green" means ALL of:
  * PR open, not a draft, head branch in this repo (no forks), mergeable
  * no active High/Medium Gemini Muse findings for the current head
    (review state marker in the review comment; Low findings don't block)
  * every real (non-bot) check-run / commit status on the head SHA green
  * if the repo reports no real checks at all: merge only when the review
    is clean AND (the PR is bot-created or docs-only or Jeremy armed it
    with /auto-merge) — never merge unverified human code on silence.

Opt out per PR with the `muse:no-auto-merge` label or `/auto-merge off`.
`/auto-merge force` (Jeremy only, enforced by the trigger) overrides the
review/no-checks gates, never failing checks or conflicts.

Autofix circuit breaker: at most MAX_AUTOFIX_ROUNDS autofix attempts per
PR (counted from marker comments), one attempt per head SHA. After that
the engine stops, labels the PR `muse:needs-human`, and says why.

Env: GH_TOKEN/GITHUB_TOKEN, REPO, PR_NUMBER (or discover from
GITHUB_EVENT_PATH / HEAD_BRANCH), AUTO_MERGE_MODE=evaluate|force|off,
GEMINI_API_KEY + model env pass through to autofix.py when it runs.
Exit code is 0 for every handled outcome (waiting/blocked/merged) so the
bot never feeds the Auto-PR failure watcher; 1 only on engine errors.
"""
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request

MAX_AUTOFIX_ROUNDS = 3
OPT_OUT_LABEL = "muse:no-auto-merge"
ARM_LABEL = "muse:auto-merge"
NEEDS_HUMAN_LABEL = "muse:needs-human"
STATUS_MARKER = "<!-- muse-auto-merge:status -->"
AUTOFIX_MARKER = "<!-- muse-auto-merge:autofix:"
STATE_RE = re.compile(r"<!-- muse-state-b64:([A-Za-z0-9+/=]+) -->")
BOT_CHECK_HINTS = ("pr-agent", "pr agent", "auto-fixer", "auto-pr",
                   "auto pr", "improve", "gemini muse", "auto-merge",
                   "sign-off")
FAILED_CONCLUSIONS = ("failure", "timed_out", "cancelled", "action_required")
DOCS_ONLY = (".md", ".txt", ".rst", ".adoc")
BOT_BRANCH_PREFIXES = ("auto-pr/", "autofix/", "improve/", "repo-improve/")


def gh_api(path, method="GET", payload=None):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("Error: GH_TOKEN/GITHUB_TOKEN not set", file=sys.stderr)
        return None
    req = urllib.request.Request(
        f"https://api.github.com{path}", method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Authorization": f"Bearer {token}",
                 "User-Agent": "gemini-muse-auto-merge"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="ignore")[:300]
        print(f"GitHub API {method} {path} failed ({e.code}): {err}",
              file=sys.stderr)
        return None
    except Exception as e:
        print(f"GitHub API {method} {path} error: {e}", file=sys.stderr)
        return None


def is_bot_check(name):
    low = (name or "").lower()
    return any(h in low for h in BOT_CHECK_HINTS)


def classify_checks(runs, statuses):
    """(state, failed_names, pending_names); state: green|pending|failed|none.
    Bot workflow checks never gate the merge (they are this pipeline)."""
    real = [r for r in runs or [] if not is_bot_check(r.get("name"))]
    failed = [r["name"] for r in real
              if r.get("conclusion") in FAILED_CONCLUSIONS]
    pending = [r["name"] for r in real if r.get("status") != "completed"]
    for s in statuses or []:
        if is_bot_check(s.get("context")):
            continue
        if s.get("state") in ("failure", "error"):
            failed.append(s.get("context") or "status")
        elif s.get("state") == "pending":
            pending.append(s.get("context") or "status")
    if failed:
        return "failed", failed, pending
    if pending:
        return "pending", failed, pending
    if real or statuses:
        return "green", failed, pending
    return "none", failed, pending


def review_gate(comments, head_sha):
    """(state, blocking_titles); state: clean|findings|waiting.
    Clean = review state recorded for this head (or an ancestor the bot
    itself advanced past) with no active High/Medium findings."""
    state = None
    for c in comments or []:
        m = STATE_RE.search(c.get("body") or "")
        if m:
            try:
                state = json.loads(base64.b64decode(m.group(1)).decode())
            except Exception:
                state = None
    if not state:
        return "waiting", []
    blocking = [f.get("title") or "finding"
                for f in state.get("findings") or []
                if (f.get("severity") or "Medium").capitalize()
                in ("High", "Medium")]
    if state.get("sha") != head_sha and blocking:
        # Findings were recorded against an older head; a newer head may
        # have fixed them (autofix commit) or introduced new code. Either
        # way the incremental review on synchronize re-records state, so
        # wait for it instead of merging or re-fixing blind.
        return "waiting", blocking
    return ("findings", blocking) if blocking else ("clean", [])


COPILOT_LOGINS = ("copilot-pull-request-reviewer[bot]", "copilot[bot]",
                  "github-copilot[bot]")
COPILOT_BLOCK_RE = re.compile(
    r"\b(critical|high|medium|moderate)\b", re.IGNORECASE)
COPILOT_LOW_RE = re.compile(
    r"\b(low|nit|nitpick|minor|style|suggestion)\b", re.IGNORECASE)


def copilot_thread_blocks(body):
    """Unresolved Copilot thread: blocks unless it is explicitly
    low/nit/style. Copilot comments usually carry no severity label, and
    an unlabeled substantive objection should not be merged past —
    resolving the thread is the human override."""
    text = body or ""
    if COPILOT_BLOCK_RE.search(text):
        return True
    if COPILOT_LOW_RE.search(text):
        return False
    return True


def copilot_gate(repo, pr_number, pr):
    """(state, details); state: clear|pending|blocking.
    Copilot is the second reviewer on Jeremy-created PRs (account-level
    automatic review) and on demand via /copilot. Gemini-clean +
    checks-green is not enough while Copilot is still working or has
    unresolved objections. No Copilot review at all (bot PRs) is clear."""
    requested = (pr.get("requested_reviewers") or [])
    for r in requested:
        login = (r.get("login") or "").lower()
        if "copilot" in login:
            return "pending", [login]
    owner, _, name = repo.partition("/")
    query = """
    query($owner:String!, $name:String!, $number:Int!) {
      repository(owner:$owner, name:$name) {
        pullRequest(number:$number) {
          reviewThreads(first:100) {
            nodes {
              isResolved
              isOutdated
              comments(first:3) {
                nodes { author { login } body }
              }
            }
          }
        }
      }
    }"""
    data = gh_api("/graphql", method="POST",
                  payload={"query": query,
                           "variables": {"owner": owner, "name": name,
                                         "number": pr_number}})
    try:
        threads = (data["data"]["repository"]["pullRequest"]
                   ["reviewThreads"]["nodes"])
    except (TypeError, KeyError):
        return "clear", []  # GraphQL unavailable: do not deadlock the loop
    blocking = []
    for t in threads or []:
        if t.get("isResolved") or t.get("isOutdated"):
            continue
        nodes = ((t.get("comments") or {}).get("nodes")) or []
        if not nodes:
            continue
        author = ((nodes[0].get("author") or {}).get("login") or "").lower()
        if "copilot" not in author:
            continue
        body = nodes[0].get("body") or ""
        if copilot_thread_blocks(body):
            first = body.strip().splitlines()[0][:100] if body.strip() else ""
            blocking.append(first or "Copilot review thread")
    return ("blocking", blocking) if blocking else ("clear", [])


def autofix_attempts(comments):
    return [c for c in comments or []
            if AUTOFIX_MARKER in (c.get("body") or "")]


def upsert_status(repo, pr_number, comments, body):
    full = f"{STATUS_MARKER}\n{body}"
    for c in comments or []:
        if STATUS_MARKER in (c.get("body") or ""):
            if (c.get("body") or "").strip() == full.strip():
                return True
            return gh_api(f"/repos/{repo}/issues/comments/{c['id']}",
                          method="PATCH", payload={"body": full}) is not None
    return gh_api(f"/repos/{repo}/issues/{pr_number}/comments",
                  method="POST", payload={"body": full}) is not None


def ensure_label(repo, name, color="0e8a16", description=""):
    gh_api(f"/repos/{repo}/labels", method="POST",
           payload={"name": name, "color": color, "description": description})


def add_label(repo, pr_number, name):
    ensure_label(repo, name)
    gh_api(f"/repos/{repo}/issues/{pr_number}/labels", method="POST",
           payload={"labels": [name]})


def remove_label(repo, pr_number, name):
    gh_api(f"/repos/{repo}/issues/{pr_number}/labels/"
           f"{urllib.request.quote(name, safe='')}", method="DELETE")


def discover_pr_number(repo):
    if os.environ.get("PR_NUMBER"):
        return int(os.environ["PR_NUMBER"])
    event_path = os.environ.get("GITHUB_EVENT_PATH") or ""
    head_branch = os.environ.get("HEAD_BRANCH") or ""
    if event_path and os.path.isfile(event_path):
        try:
            event = json.load(open(event_path))
        except Exception:
            event = {}
        for key in ("pull_request", "issue"):
            if (event.get(key) or {}).get("number"):
                return int(event[key]["number"])
        for key in ("workflow_run", "check_suite"):
            prs = (event.get(key) or {}).get("pull_requests") or []
            if prs:
                return int(prs[0]["number"])
            head_branch = head_branch or (event.get(key) or {}).get(
                "head_branch") or ""
    if head_branch:
        prs = gh_api(f"/repos/{repo}/pulls?state=open&head="
                     f"{repo.split('/')[0]}:{head_branch}") or []
        if prs:
            return int(prs[0]["number"])
    return None


def run_autofix(repo, pr_number, head_ref, base_ref):
    """Run the central autofix engine in-process-tree. The reusable
    workflow checks out the PR branch and fetches autofix.py beside this
    script (or to /tmp); without a checkout this is a no-op report."""
    here = os.path.dirname(os.path.abspath(__file__))
    for candidate in (os.path.join(here, "autofix.py"), "/tmp/autofix.py"):
        if os.path.isfile(candidate):
            env = dict(os.environ, MODE="pr", REPO=repo,
                       PR_NUMBER=str(pr_number), HEAD_REF=head_ref,
                       BASE_REF=f"origin/{base_ref}",
                       TRIGGER_EVENT="auto_merge")
            print(f"==> Running autofix engine: {candidate}")
            proc = subprocess.run([sys.executable, candidate], env=env)
            return proc.returncode == 0
    print("autofix.py not available beside auto_merge.py; cannot auto-fix",
          file=sys.stderr)
    return False


def evaluate(repo, pr_number, mode="evaluate"):
    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}")
    if not pr:
        print(f"Could not fetch PR #{pr_number}", file=sys.stderr)
        return 1
    if pr.get("state") != "open":
        print(f"PR #{pr_number} is {pr.get('state')} — nothing to merge.")
        return 0
    labels = {l.get("name") for l in pr.get("labels") or []}
    if mode == "off":
        add_label(repo, pr_number, OPT_OUT_LABEL)
        remove_label(repo, pr_number, ARM_LABEL)
        print("Auto-merge opted out for this PR.")
        return 0
    if OPT_OUT_LABEL in labels and mode != "force":
        print(f"PR #{pr_number} has {OPT_OUT_LABEL} — skipping.")
        return 0
    if pr.get("draft"):
        print(f"PR #{pr_number} is a draft — skipping until ready.")
        return 0
    head = pr.get("head") or {}
    base = pr.get("base") or {}
    if (head.get("repo") or {}).get("full_name") != repo:
        print("Fork PR — auto-merge never merges forks.")
        return 0
    head_sha, head_ref = head.get("sha") or "", head.get("ref") or ""
    comments = gh_api(f"/repos/{repo}/issues/{pr_number}/comments"
                      "?per_page=100") or []

    if pr.get("mergeable") is False:
        upsert_status(repo, pr_number, comments,
                      "🚦 **Gemini Muse auto-merge:** blocked — merge "
                      "conflicts with the base branch. Resolve them (or "
                      "comment `/auto-merge off` to opt out) and the loop "
                      "resumes on the next push.")
        print("Merge conflicts — blocked.")
        return 0

    checks = gh_api(f"/repos/{repo}/commits/{head_sha}/check-runs"
                    "?per_page=100") or {}
    status = gh_api(f"/repos/{repo}/commits/{head_sha}/status") or {}
    check_state, failed, pending = classify_checks(
        checks.get("check_runs"), status.get("statuses"))
    review_state, blocking = review_gate(comments, head_sha)
    print(f"PR #{pr_number} head {head_sha[:7]}: checks={check_state} "
          f"review={review_state} failed={failed} pending={pending} "
          f"blocking={blocking}")

    needs_fix = check_state == "failed" or (
        review_state == "findings" and mode != "force")
    if needs_fix:
        attempts = autofix_attempts(comments)
        already = any(f"{AUTOFIX_MARKER}{head_sha}" in (c.get("body") or "")
                      for c in attempts)
        if already:
            print("Autofix already attempted for this head — waiting for "
                  "its result / next push.")
            return 0
        if len(attempts) >= MAX_AUTOFIX_ROUNDS:
            add_label(repo, pr_number, NEEDS_HUMAN_LABEL)
            upsert_status(repo, pr_number, comments,
                          f"🚦 **Gemini Muse auto-merge:** stopped after "
                          f"{len(attempts)} autofix round(s) — still "
                          f"{'failing checks: ' + ', '.join(failed[:5]) if failed else 'blocking review findings'}. "
                          f"Labeled `{NEEDS_HUMAN_LABEL}`; a push or "
                          f"`/sign-off` restarts the loop.")
            print("Autofix circuit breaker tripped.")
            return 0
        reason = (f"failing checks: {', '.join(failed[:5])}" if failed
                  else f"review findings: {'; '.join(blocking[:3])}")
        gh_api(f"/repos/{repo}/issues/{pr_number}/comments", method="POST",
               payload={"body": f"{AUTOFIX_MARKER}{head_sha} -->\n"
                                f"🛠️ **Gemini Muse auto-fix** (round "
                                f"{len(attempts) + 1}/{MAX_AUTOFIX_ROUNDS}): "
                                f"{reason}. Fixing on this branch; auto-merge "
                                f"re-evaluates when CI/review update."})
        ok = run_autofix(repo, pr_number, head_ref, base.get("ref") or "main")
        print(f"Autofix {'ran' if ok else 'could not run'} for {reason}.")
        return 0

    if check_state == "pending":
        upsert_status(repo, pr_number, comments,
                      f"🚦 **Gemini Muse auto-merge:** armed — waiting on "
                      f"{', '.join(pending[:5])}. Merges automatically "
                      f"when green; `/auto-merge off` opts out.")
        print("Checks pending — armed, waiting.")
        return 0

    copilot_state, copilot_details = copilot_gate(repo, pr_number, pr)
    print(f"Copilot gate: {copilot_state} {copilot_details}")
    if copilot_state != "clear" and mode != "force":
        if copilot_state == "pending":
            upsert_status(repo, pr_number, comments,
                          "🚦 **Gemini Muse auto-merge:** armed — waiting "
                          "for the Copilot code review to finish.")
            print("Copilot review pending — waiting.")
        else:
            upsert_status(repo, pr_number, comments,
                          "🚦 **Gemini Muse auto-merge:** blocked by "
                          "unresolved Copilot review thread(s): "
                          + "; ".join(copilot_details[:3])
                          + ". Fix or resolve them and the loop resumes; "
                          "`/auto-merge force` overrides.")
            print("Unresolved Copilot threads — blocked.")
        return 0

    if review_state == "waiting" and mode != "force":
        upsert_status(repo, pr_number, comments,
                      "🚦 **Gemini Muse auto-merge:** armed — waiting for "
                      "the Gemini Muse review of the current head.")
        print("Waiting for review state.")
        return 0

    if check_state == "none" and mode != "force":
        files = gh_api(f"/repos/{repo}/pulls/{pr_number}/files"
                       "?per_page=100") or []
        docs_only = bool(files) and all(
            (f.get("filename") or "").lower().endswith(DOCS_ONLY)
            for f in files)
        bot_pr = head_ref.startswith(BOT_BRANCH_PREFIXES) or (
            (pr.get("user") or {}).get("login", "").endswith("[bot]"))
        if not (docs_only or bot_pr or ARM_LABEL in labels):
            upsert_status(repo, pr_number, comments,
                          "🚦 **Gemini Muse auto-merge:** review is clean "
                          "but this repo reports no CI checks for the head, "
                          "so there is nothing verifying the code. Add CI, "
                          "or comment `/auto-merge` to arm it anyway.")
            print("No checks and not bot/docs/armed — not merging on silence.")
            return 0

    merged = gh_api(f"/repos/{repo}/pulls/{pr_number}/merge", method="PUT",
                    payload={"merge_method": "squash",
                             "sha": head_sha,
                             "commit_title": pr.get("title") or ""})
    if merged and merged.get("merged"):
        remove_label(repo, pr_number, ARM_LABEL)
        print(f"Merged PR #{pr_number} (squash) at {head_sha[:7]}.")
        return 0
    upsert_status(repo, pr_number, comments,
                  "🚦 **Gemini Muse auto-merge:** green, but GitHub "
                  "refused the merge (branch protection or a race with a "
                  "new push). It re-evaluates on the next CI/review update.")
    print("Merge refused by GitHub — will re-evaluate.")
    return 0


def _self_test():
    runs = [{"name": "CI / test", "status": "completed",
             "conclusion": "success"},
            {"name": "PR-Agent + Sign-off / auto-review",
             "status": "in_progress", "conclusion": None}]
    assert classify_checks(runs, [])[0] == "green"
    runs[0]["conclusion"] = "failure"
    assert classify_checks(runs, []) == ("failed", ["CI / test"], [])
    assert classify_checks([], [])[0] == "none"
    assert classify_checks(
        [{"name": "build", "status": "queued", "conclusion": None}],
        [])[0] == "pending"
    state = base64.b64encode(json.dumps(
        {"sha": "abc", "findings": [{"title": "x", "severity": "Low"}]}
    ).encode()).decode()
    comments = [{"body": f"review <!-- muse-state-b64:{state} -->"}]
    assert review_gate(comments, "abc") == ("clean", [])
    state = base64.b64encode(json.dumps(
        {"sha": "abc", "findings": [{"title": "boom", "severity": "High"}]}
    ).encode()).decode()
    comments = [{"body": f"<!-- muse-state-b64:{state} -->"}]
    assert review_gate(comments, "abc") == ("findings", ["boom"])
    assert review_gate(comments, "def")[0] == "waiting"
    assert review_gate([], "abc")[0] == "waiting"
    assert is_bot_check("Workflow Failure to Auto-PR / fix")
    assert not is_bot_check("CodeQL Advanced / Analyze")
    # Copilot gate: severity parsing + pending/blocking/clear
    assert copilot_thread_blocks("**Severity: High** — null deref")
    assert copilot_thread_blocks("This can throw when the list is empty")
    assert not copilot_thread_blocks("Nit: rename for clarity")
    assert not copilot_thread_blocks("Low severity style suggestion")
    assert copilot_gate("o/r", 1, {"requested_reviewers": [
        {"login": "copilot-pull-request-reviewer[bot]"}]})[0] == "pending"
    saved = globals()["gh_api"]
    try:
        globals()["gh_api"] = lambda *a, **k: {"data": {"repository": {
            "pullRequest": {"reviewThreads": {"nodes": [
                {"isResolved": False, "isOutdated": False, "comments":
                 {"nodes": [{"author": {"login": "copilot[bot]"},
                             "body": "High: race condition"}]}},
                {"isResolved": True, "isOutdated": False, "comments":
                 {"nodes": [{"author": {"login": "copilot[bot]"},
                             "body": "High: already fixed"}]}},
                {"isResolved": False, "isOutdated": True, "comments":
                 {"nodes": [{"author": {"login": "copilot[bot]"},
                             "body": "High: stale"}]}},
            ]}}}}}
        state, details = copilot_gate("o/r", 1, {"requested_reviewers": []})
        assert state == "blocking" and len(details) == 1, (state, details)
        globals()["gh_api"] = lambda *a, **k: {"data": {"repository": {
            "pullRequest": {"reviewThreads": {"nodes": []}}}}}
        assert copilot_gate("o/r", 1, {})[0] == "clear"  # bot PR, no Copilot
    finally:
        globals()["gh_api"] = saved
    print("Self-test passed!")
    return 0


def main():
    if "--self-test" in sys.argv:
        return _self_test()
    repo = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        print("Error: REPO is required", file=sys.stderr)
        return 1
    pr_number = discover_pr_number(repo)
    if not pr_number:
        print("No PR associated with this event — skipping.")
        return 0
    mode = os.environ.get("AUTO_MERGE_MODE", "evaluate")
    return evaluate(repo, pr_number, mode)


if __name__ == "__main__":
    sys.exit(main())
