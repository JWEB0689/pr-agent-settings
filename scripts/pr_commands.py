#!/usr/bin/env python3
"""Gemini Muse PR commands — Qodo Merge feature parity, Gemini-powered.

This is Jeremy's own reviewer ("Gemini Muse"), not the Qodo service: every
command below runs on Gemini via the reusable pr_agent.yml workflow.

  /ask <question>          answer a question about the PR, grounded in its diff
  /ask_line [path:line] <q> answer about specific code lines (also: /ask in a
                           review comment on a diff line)
  /describe                (re)generate PR description + apply type labels
  /update_changelog        commit a CHANGELOG.md entry to the PR branch
  /similar_issue           find similar issues/PRs in this repo
  /test [component]        generate unit tests for changed code
  /add_docs                generate docs for changed components
  /analyze                 list changed components + per-component next steps
  /find_similar_component <name>  search this repo for similar code
  /custom_prompt <prompt>  run a free-form prompt over the PR diff
  /help | /cheat_sheet     list commands
(/review, /improve, /sign-off live in qodo_review.py / autofix.py.)

Env: GH_TOKEN/GITHUB_TOKEN, GEMINI_API_KEY, GEMINI_MODEL, REPO, PR_NUMBER,
COMMENT_BODY, optional ASK_LINE_PATH / ASK_LINE_LINE / ASK_LINE_DIFF_HUNK.
"""
import base64
import hashlib
import json
import os
import re
import urllib.parse
import sys
import urllib.error
import urllib.request

DEFAULT_MODEL = "gemini-4-hydrogen"
FALLBACK_MODELS = ["gemini-3.8-flash", "gemini-flash-lite-latest"]
DIFF_CAP = 60000
DESC_START = "<!-- gemini-muse:describe:start -->"
DESC_END = "<!-- gemini-muse:describe:end -->"


def gh_api(path, method="GET", payload=None, accept="application/vnd.github+json"):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("Error: GH_TOKEN/GITHUB_TOKEN not set", file=sys.stderr)
        return None
    headers = {
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": f"Bearer {token}",
        "User-Agent": "gemini-muse-commands",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    url = f"https://api.github.com{path}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            if accept == "application/vnd.github+json":
                return json.loads(raw) if raw else {}
            return raw
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="ignore")[:300]
        print(f"GitHub API {method} {path} failed ({e.code}): {err}", file=sys.stderr)
        return None
    except Exception as e:
        print(f"GitHub API {method} {path} error: {e}", file=sys.stderr)
        return None




def call_manifest(prompt, max_tokens=8192):
    """Route through Jeremy's self-hosted Manifest LLM router when configured
    (MANIFEST_AGENT_URL ends in /v1, MANIFEST_AGENT_KEY is the agent key).
    Returns response text, or None to fall back to direct Gemini — so a
    Gemini outage routes around via Manifest fallbacks, and a Manifest
    outage falls back to direct Gemini."""
    url = (os.environ.get("MANIFEST_AGENT_URL") or "").rstrip("/")
    key = os.environ.get("MANIFEST_AGENT_KEY") or ""
    if not url or not key:
        return None
    body = {"model": "auto", "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0.15}
    req = urllib.request.Request(
        url + "/chat/completions", data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"].strip()
        if text.startswith("[🦚 Manifest"):
            print(f"Manifest error response: {text[:200]}", file=sys.stderr)
            return None
        return text
    except Exception as e:
        print(f"Manifest route failed ({e}); falling back to direct Gemini",
              file=sys.stderr)
        return None

def call_gemini_text(api_key, model, prompt):
    routed = call_manifest(prompt, int(os.environ.get("GEMINI_MAX_OUTPUT", "2048")))
    if routed:
        return routed
    primary = (model or DEFAULT_MODEL).removeprefix("gemini/")
    candidates = [primary] + [m for m in FALLBACK_MODELS if m != primary]
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2,
                             "maxOutputTokens": int(os.environ.get("GEMINI_MAX_OUTPUT", "2048"))},
    }
    if os.environ.get("GEMINI_SERVICE_TIER"):
        payload["serviceTier"] = os.environ["GEMINI_SERVICE_TIER"]
    body_bytes = json.dumps(payload).encode("utf-8")
    for candidate in candidates:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{candidate}:generateContent"
        )
        req = urllib.request.Request(
            url, data=body_bytes,
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["candidates"][0]["content"]["parts"][0]["text"].strip()
        except Exception as e:
            print(f"Gemini error on {candidate}: {e}", file=sys.stderr)
    return None


def fetch_context(repo, pr_number):
    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}")
    if not pr:
        return None
    diff = gh_api(
        f"/repos/{repo}/pulls/{pr_number}", accept="application/vnd.github.v3.diff"
    ) or ""
    if len(diff) > DIFF_CAP:
        diff = diff[:DIFF_CAP] + "\n\n[diff truncated for length]"
    commits = gh_api(f"/repos/{repo}/pulls/{pr_number}/commits?per_page=30") or []
    commit_lines = []
    for c in commits:
        msg = (c.get("commit") or {}).get("message", "").splitlines()
        if msg:
            commit_lines.append(f"- {msg[0]}")
    files = gh_api(f"/repos/{repo}/pulls/{pr_number}/files?per_page=100") or []
    file_lines = [
        f"- {f.get('filename')} ({f.get('status')}, +{f.get('additions', 0)}/-{f.get('deletions', 0)})"
        for f in files
    ]
    meta = gh_api(f"/repos/{repo}") or {}
    return {
        "pr": pr,
        "diff": diff,
        "commits": "\n".join(commit_lines) or "(none)",
        "files": "\n".join(file_lines) or "(none)",
        "repo_about": meta.get("description") or "(no repo description set)",
        "repo_lang": meta.get("language") or "unknown",
    }


def context_block(repo, ctx):
    pr = ctx["pr"]
    return (
        f"Repository: {repo} (primary language: {ctx['repo_lang']})\n"
        f"What this repo does: {ctx['repo_about']}\n\n"
        f"PR title: {pr.get('title', '')}\n"
        f"Current PR body:\n{(pr.get('body') or '(empty)')[:4000]}\n\n"
        f"Commits:\n{ctx['commits']}\n\n"
        f"Changed files:\n{ctx['files']}\n\n"
        f"Diff:\n```diff\n{ctx['diff']}\n```"
    )


def do_ask(repo, pr_number, question, api_key, model):
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    prompt = (
        "You are Gemini Muse, a code reviewer answering a question about a "
        "GitHub pull request. Answer directly and concisely in Markdown, "
        "grounded in the diff below. Reference specific files when relevant. "
        "If the diff does not contain enough information to answer, say so "
        "plainly instead of guessing.\n\n"
        f"{context_block(repo, ctx)}\n\n"
        f"Question: {question}"
    )
    answer = call_gemini_text(api_key, model, prompt)
    if not answer:
        return False
    body = f"💬 **Gemini Muse — /ask**\n\n> {question}\n\n{answer}"
    return gh_api(
        f"/repos/{repo}/issues/{pr_number}/comments",
        method="POST",
        payload={"body": body},
    ) is not None


def do_describe(repo, pr_number, api_key, model):
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    prompt = (
        "You are Gemini Muse. Write a clear description of this pull "
        "request in Markdown with exactly these three sections:\n\n"
        "### 🎯 Problem\n"
        "The problem or need this PR addresses (infer it from the change, "
        "commits, and what the repo does).\n\n"
        "### 🔧 What this PR does\n"
        "What the change actually does, concretely, file by file where it "
        "matters.\n\n"
        "### ✅ Expected result\n"
        "What should be true once this is merged — the behavior the repo "
        "should have.\n\n"
        "Be specific and factual; do not invent details that are not in the "
        "diff. Output only the three sections, no preamble.\n\n"
        f"{context_block(repo, ctx)}"
    )
    text = call_gemini_text(api_key, model, prompt)
    if not text:
        return False
    section = (
        f"{DESC_START}\n## 📝 Description — Gemini Muse\n\n{text}\n{DESC_END}"
    )
    old_body = ctx["pr"].get("body") or ""
    if DESC_START in old_body and DESC_END in old_body:
        pre = old_body.split(DESC_START)[0].rstrip()
        post = old_body.split(DESC_END, 1)[1].lstrip("\n")
        new_body = (pre + "\n\n" if pre else "") + section + (
            "\n\n" + post if post.strip() else ""
        )
    elif old_body.strip():
        new_body = section + "\n\n---\n\n" + old_body
    else:
        new_body = section
    ok = gh_api(
        f"/repos/{repo}/pulls/{pr_number}",
        method="PATCH",
        payload={"body": new_body},
    )
    if ok is None:
        return False
    apply_type_labels(repo, pr_number, ctx)
    gh_api(
        f"/repos/{repo}/issues/{pr_number}/comments",
        method="POST",
        payload={"body": "📝 PR description updated by Gemini Muse (`/describe`)."},
    )
    return True


HELP_TEXT = """🤖 **Gemini Muse commands** (Open-source Qodo-parity reviewer, powered by Gemini — free with your own API key)

| Command | What it does |
|---|---|
| `/review` | Full review: summary, effort, diagram, findings with fix diffs |
| `/improve` | Code suggestions with committable inline fixes |
| `/describe` | Regenerate PR description + apply type labels |
| `/ask <question>` | Answer a question about this PR |
| `/ask_line path:line <question>` | Answer about specific code lines (or `/ask` in a review comment) |
| `/sign-off` | Apply, verify, and commit all review fixes to this branch |
| `/dismiss <id\|num> <reason>` | Permanently dismiss a finding (`false_positive`, `intentional`, `deferred`, `rejected`) so re-reviews never re-flag it |
| `/update_changelog` | Commit a CHANGELOG.md entry for this PR |
| `/similar_issue` | Find similar issues/PRs in this repo |
| `/test [component]` | Generate unit tests for the changed code |
| `/add_docs` | Generate documentation for changed components |
| `/analyze` | List changed components and per-component next steps |
| `/find_similar_component <name>` | Search this repo for similar code |
| `/custom_prompt <prompt>` | Run a free-form prompt over this PR's diff |
| `/improve-code-review` | Deep review pass focused on improving the code (alias of /review + /improve) |
| `/security` | Dedicated security review + secret-pattern scan of the diff |
| `/merge_ready` | Merge-readiness verdict: CI, conflicts, tests, description, open findings |
| `/auto-merge [off\\|force]` | Arm/disarm auto-merge (every PR already auto-merges when green; `off` opts out, `force` merges now if checks pass) |
| `/release_notes` | Draft release-notes entry for this PR |
| `/generate_labels` | Apply type labels to this PR |
| `/implement` | Apply review fixes and commit them (same engine as /sign-off) |
| `/config` | Show Gemini Muse configuration for this repo |
| `/help` | This list |

Ticking Apply/Resolve/Sign-Off checkboxes in the review also works."""


def post_comment(repo, pr_number, body):
    return gh_api(f"/repos/{repo}/issues/{pr_number}/comments",
                  method="POST", payload={"body": body}) is not None


def gemini_comment(repo, pr_number, api_key, model, title, instruction, arg=""):
    """Shared shape for /test, /add_docs, /analyze, /custom_prompt."""
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    prompt = (f"You are Gemini Muse. {instruction}\n"
              "Be specific and grounded in the diff; do not invent APIs or "
              "behavior not present in it. Output Markdown only, no preamble.\n\n"
              f"{context_block(repo, ctx)}")
    if arg:
        prompt += f"\n\nFocus: {arg}"
    text = call_gemini_text(api_key, model, prompt)
    if not text:
        return False
    return post_comment(repo, pr_number, f"{title}\n\n{text}")


def do_help(repo, pr_number):
    return post_comment(repo, pr_number, HELP_TEXT)


def do_similar_issue(repo, pr_number):
    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}")
    if not pr:
        return False
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", pr.get("title") or "")
             if w.lower() not in ("fix", "feat", "the", "and", "for", "with")][:6]
    if not words:
        return post_comment(repo, pr_number,
                            "🔎 **Gemini Muse — /similar_issue**\n\nNo searchable keywords in the PR title.")
    q = urllib.parse.quote(f"repo:{repo} " + " ".join(words))
    res = gh_api(f"/search/issues?q={q}&per_page=10") or {}
    items = [i for i in res.get("items", []) if i.get("number") != pr_number][:5]
    if not items:
        body = "🔎 **Gemini Muse — /similar_issue**\n\nNo similar issues or PRs found."
    else:
        lines = [f"- #{i['number']} [{i.get('state')}] {i.get('title')} — {i.get('html_url')}"
                 for i in items]
        body = "🔎 **Gemini Muse — /similar_issue**\n\n" + "\n".join(lines)
    return post_comment(repo, pr_number, body)


def do_find_similar_component(repo, pr_number, name):
    if not name:
        return post_comment(repo, pr_number,
                            "🔎 **Gemini Muse — /find_similar_component**\n\nUsage: `/find_similar_component <name>`")
    q = urllib.parse.quote(f"repo:{repo} {name}")
    res = gh_api(f"/search/code?q={q}&per_page=10") or {}
    items = res.get("items", [])[:8]
    if not items:
        body = f"🔎 **Gemini Muse — /find_similar_component**\n\nNo matches for `{name}` in this repo."
    else:
        lines = [f"- [`{i.get('path')}`]({i.get('html_url')})" for i in items]
        body = (f"🔎 **Gemini Muse — /find_similar_component `{name}`**\n\n"
                + "\n".join(lines))
    return post_comment(repo, pr_number, body)


def do_update_changelog(repo, pr_number, api_key, model):
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    pr = ctx["pr"]
    head = pr.get("head") or {}
    if (head.get("repo") or {}).get("full_name") != repo:
        return post_comment(repo, pr_number,
                            "📜 **Gemini Muse — /update_changelog**\n\nSkipped: PR head is a fork, cannot commit to its branch.")
    branch = head.get("ref")
    prompt = ("You are Gemini Muse. Write ONE changelog entry for this PR in "
              "Keep-a-Changelog style: a single bullet starting with '- ', "
              "user-facing, past tense, no PR number, no preamble.\n\n"
              f"{context_block(repo, ctx)}")
    entry = call_gemini_text(api_key, model, prompt)
    if not entry:
        return False
    entry = entry.strip().splitlines()[0]
    if not entry.startswith("- "):
        entry = "- " + entry.lstrip("- ").strip()
    existing = gh_api(f"/repos/{repo}/contents/CHANGELOG.md?ref={urllib.parse.quote(branch)}")
    if existing and existing.get("content"):
        old = base64.b64decode(existing["content"]).decode("utf-8", "ignore")
        if entry in old:
            return post_comment(repo, pr_number,
                                "📜 **Gemini Muse — /update_changelog**\n\nEntry already present; nothing to add.")
        marker = "## [Unreleased]"
        if marker in old:
            new = old.replace(marker, marker + "\n\n" + entry, 1)
        else:
            new = "# Changelog\n\n## [Unreleased]\n\n" + entry + "\n\n" + old
        payload = {"message": "docs: update CHANGELOG.md (Gemini Muse /update_changelog)",
                   "content": base64.b64encode(new.encode()).decode(),
                   "branch": branch, "sha": existing["sha"]}
    else:
        new = "# Changelog\n\n## [Unreleased]\n\n" + entry + "\n"
        payload = {"message": "docs: add CHANGELOG.md (Gemini Muse /update_changelog)",
                   "content": base64.b64encode(new.encode()).decode(), "branch": branch}
    ok = gh_api(f"/repos/{repo}/contents/CHANGELOG.md", method="PUT", payload=payload)
    if ok is None:
        return False
    return post_comment(repo, pr_number,
                        f"📜 **Gemini Muse — /update_changelog**\n\nCommitted to `{branch}`:\n\n{entry}")


def do_ask_line(repo, pr_number, arg, api_key, model):
    path = os.environ.get("ASK_LINE_PATH", "").strip()
    line = os.environ.get("ASK_LINE_LINE", "").strip()
    hunk = os.environ.get("ASK_LINE_DIFF_HUNK", "").strip()
    question = arg
    m = re.match(r"^(\S+?):(\d+)\s+(.*)$", arg, re.S)
    if m and not path:
        path, line, question = m.group(1), m.group(2), m.group(3)
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    focus = ""
    if path:
        head_ref = ((ctx["pr"].get("head") or {}).get("ref")) or ""
        f = gh_api(f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(head_ref)}")
        if f and f.get("content"):
            lines = base64.b64decode(f["content"]).decode("utf-8", "ignore").splitlines()
            n = int(line) if line.isdigit() else 1
            lo, hi = max(1, n - 15), min(len(lines), n + 15)
            focus = (f"\n\nCode around {path}:{n}:\n```\n"
                     + "\n".join(f"{i}: {lines[i-1]}" for i in range(lo, hi + 1)) + "\n```")
        if hunk:
            focus += f"\n\nDiff hunk:\n```diff\n{hunk[:4000]}\n```"
    prompt = ("You are Gemini Muse answering a question about specific code "
              "lines in a pull request. Answer directly in Markdown, grounded "
              "in the code shown; say so plainly if it is not enough.\n\n"
              f"{context_block(repo, ctx)}{focus}\n\nQuestion: {question or 'Explain these lines and flag anything risky.'}")
    answer = call_gemini_text(api_key, model, prompt)
    if not answer:
        return False
    where = f" `{path}:{line}`" if path else ""
    return post_comment(repo, pr_number,
                        f"💬 **Gemini Muse — /ask_line**{where}\n\n> {question}\n\n{answer}")


def apply_type_labels(repo, pr_number, ctx):
    """Qodo /describe also labels the PR; only apply labels that already exist."""
    title = (ctx["pr"].get("title") or "").lower()
    files = ctx["files"].lower()
    wanted = []
    if title.startswith(("fix", "bug")) or "bugfix" in title:
        wanted.append("bug")
    if title.startswith(("feat", "feature")) or "enhancement" in title:
        wanted.append("enhancement")
    if ".md" in files or title.startswith("docs"):
        wanted.append("documentation")
    if not wanted:
        return
    existing = {l.get("name") for l in (gh_api(f"/repos/{repo}/labels?per_page=100") or [])}
    labels = [w for w in wanted if w in existing]
    if labels:
        gh_api(f"/repos/{repo}/issues/{pr_number}/labels", method="POST",
               payload={"labels": labels})


SECRET_PATTERNS = [
    ("AWS access key", r"AKIA[0-9A-Z]{16}"),
    ("GitHub token", r"gh[pousr]_[A-Za-z0-9]{20,}"),
    ("Google API key", r"AIza[0-9A-Za-z_-]{20,}"),
    ("private key block", r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ("generic credential assignment",
     r"(?i)(?:api[_-]?key|secret|password|token)\s*[:=]\s*['\"][^'\"]{8,}['\"]"),
    ("bearer token", r"(?i)authorization\s*[:=]\s*['\"]?bearer\s+[A-Za-z0-9._-]{16,}"),
]


def do_security(repo, pr_number, api_key, model):
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    hits = []
    for name, pat in SECRET_PATTERNS:
        for m in re.finditer(pat, ctx["diff"]):
            line = ctx["diff"][:m.start()].count("\n") + 1
            hits.append(f"- ⚠️ Possible **{name}** in diff near line {line} (value redacted)")
    scan = ("\n".join(hits) if hits else
            "✅ No secret patterns matched in the diff (pattern scan only — not a guarantee).")
    prompt = ("You are Gemini Muse doing a dedicated SECURITY review of this "
              "pull request: injection, authn/authz, secrets handling, unsafe "
              "deserialization, SSRF/path traversal, XSS, dependency risk, and "
              "privilege escalation. List findings by severity with file/line "
              "references and concrete fixes. If a category is clean, say so "
              "in one line. Do not repeat secret values.\n\n"
              f"{context_block(repo, ctx)}")
    text = call_gemini_text(api_key, model, prompt)
    if not text:
        return False
    return post_comment(repo, pr_number,
                        f"🛡️ **Gemini Muse — /security**\n\n**Secret-pattern scan:**\n{scan}\n\n{text}")


def do_auto_merge(repo, pr_number, arg):
    """`/auto-merge [off|force]` — arm/disarm the unified loop for this PR.
    Every PR already auto-merges when green (scripts/auto_merge.py via the
    trigger); this command is the manual override: `off` opts the PR out,
    plain `/auto-merge` arms it (also covers no-CI repos), `force` merges
    now if checks are green/absent even with open review findings.
    Failing checks and conflicts are never overridden."""
    arg = (arg or "").strip().lower()
    if arg == "off":
        gh_api(f"/repos/{repo}/labels", method="POST",
               payload={"name": "muse:no-auto-merge", "color": "b60205",
                        "description": "Gemini Muse auto-merge opt-out"})
        gh_api(f"/repos/{repo}/issues/{pr_number}/labels", method="POST",
               payload={"labels": ["muse:no-auto-merge"]})
        gh_api(f"/repos/{repo}/issues/{pr_number}/labels/"
               "muse%3Aauto-merge", method="DELETE")
        return post_comment(repo, pr_number,
                            "🚦 **Gemini Muse — /auto-merge off**\n\n"
                            "This PR is opted out of auto-merge. Comment "
                            "`/auto-merge` to re-arm it.")
    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}")
    if not pr or pr.get("state") != "open":
        return post_comment(repo, pr_number,
                            "🚦 **Gemini Muse — /auto-merge**\n\n"
                            "PR is not open — nothing to arm.")
    gh_api(f"/repos/{repo}/issues/{pr_number}/labels/"
           "muse%3Ano-auto-merge", method="DELETE")
    gh_api(f"/repos/{repo}/labels", method="POST",
           payload={"name": "muse:auto-merge", "color": "0e8a16",
                    "description": "Gemini Muse auto-merge armed"})
    gh_api(f"/repos/{repo}/issues/{pr_number}/labels", method="POST",
           payload={"labels": ["muse:auto-merge"]})
    head_sha = ((pr.get("head") or {}).get("sha")) or ""
    checks = gh_api(f"/repos/{repo}/commits/{head_sha}/check-runs"
                    "?per_page=100") or {}
    status = gh_api(f"/repos/{repo}/commits/{head_sha}/status") or {}
    bot_hints = (
        "pr-agent", "pr_agent", "pr agent", "auto-review", "ask-line",
        "fix-select", "auto-fixer", "auto-pr", "auto pr", "improve",
        "gemini muse", "auto-merge", "sign-off", "copilot",
        "coderabbit", "cubic", "kilo code review",
    )
    real = [r for r in checks.get("check_runs", [])
            if not any(h in (r.get("name") or "").lower() for h in bot_hints)]
    failed = [r["name"] for r in real
              if r.get("conclusion") in ("failure", "timed_out",
                                         "cancelled", "action_required")]
    pending = [r["name"] for r in real if r.get("status") != "completed"]
    for s in status.get("statuses") or []:
        ctx = (s.get("context") or "").lower()
        if any(h in ctx for h in bot_hints):
            continue
        if s.get("state") in ("failure", "error"):
            failed.append(s.get("context") or "status")
        elif s.get("state") == "pending":
            pending.append(s.get("context") or "status")
    if pr.get("mergeable") is False:
        return post_comment(repo, pr_number,
                            "🚦 **Gemini Muse — /auto-merge**\n\nArmed, but "
                            "the PR has merge conflicts. Resolve them and "
                            "the loop merges it when green.")
    if failed:
        return post_comment(repo, pr_number,
                            "🚦 **Gemini Muse — /auto-merge**\n\nArmed. "
                            f"Failing checks ({', '.join(failed[:5])}) go to "
                            "auto-fix on this branch; it merges when green.")
    if pending:
        return post_comment(repo, pr_number,
                            "🚦 **Gemini Muse — /auto-merge**\n\nArmed — "
                            f"waiting on {', '.join(pending[:5])}. Merges "
                            "automatically when green.")
    if arg != "force":
        comments = gh_api(f"/repos/{repo}/issues/{pr_number}/comments"
                          "?per_page=100") or []
        blocking = []
        for c in comments:
            m = re.search(r"<!-- muse-state-b64:([A-Za-z0-9+/=]+) -->",
                          c.get("body") or "")
            if m:
                try:
                    state = json.loads(base64.b64decode(m.group(1)).decode())
                    blocking = [f.get("title") or "finding"
                                for f in state.get("findings") or []
                                if (f.get("severity") or "Medium").capitalize()
                                in ("High", "Medium")]
                except Exception:
                    blocking = []
        if blocking:
            return post_comment(repo, pr_number,
                                "🚦 **Gemini Muse — /auto-merge**\n\nArmed. "
                                "Open review findings go to auto-fix first: "
                                + "; ".join(blocking[:3])
                                + ". `/auto-merge force` merges anyway.")
    merged = gh_api(f"/repos/{repo}/pulls/{pr_number}/merge", method="PUT",
                    payload={"merge_method": "squash", "sha": head_sha,
                             "commit_title": pr.get("title") or ""})
    if merged and merged.get("merged"):
        return True
    return post_comment(repo, pr_number,
                        "🚦 **Gemini Muse — /auto-merge**\n\nArmed and "
                        "green, but GitHub refused the merge (branch "
                        "protection or a race). The loop re-evaluates on "
                        "the next CI/review update.")


def do_merge_ready(repo, pr_number, api_key, model):
    ctx = fetch_context(repo, pr_number)
    if not ctx:
        return False
    pr = ctx["pr"]
    head_sha = ((pr.get("head") or {}).get("sha")) or ""
    checks = gh_api(f"/repos/{repo}/commits/{head_sha}/check-runs?per_page=100") or {}
    runs = checks.get("check_runs", [])
    failed = [r["name"] for r in runs if r.get("conclusion") in ("failure", "timed_out", "cancelled")]
    pending = [r["name"] for r in runs if r.get("status") != "completed"]
    files = ctx["files"].lower()
    rows = [
        ("CI checks", "❌ failing: " + ", ".join(failed[:5]) if failed else
         "⏳ pending: " + ", ".join(pending[:5]) if pending else
         f"✅ {len(runs)} check(s) green" if runs else "⚠️ no checks reported"),
        ("Mergeable", "✅ yes" if pr.get("mergeable") else
         "❌ conflicts / not mergeable" if pr.get("mergeable") is False else "⏳ GitHub still computing"),
        ("Draft", "❌ still a draft" if pr.get("draft") else "✅ ready for review"),
        ("Tests changed", "✅ yes" if ("test" in files or "spec" in files) else "⚠️ no test files in diff"),
        ("Description", "✅ present" if (pr.get("body") or "").strip() else "⚠️ empty — run /describe"),
        ("Changelog", "✅ updated" if "changelog" in files else "⚠️ not updated — /update_changelog"),
    ]
    table = "\n".join(f"| {k} | {v} |" for k, v in rows)
    blockers = [k for k, v in rows if v.startswith("❌")]
    verdict = ("🚫 **Not merge-ready** — blockers: " + ", ".join(blockers)) if blockers else \
        "✅ **Merge-ready** by these checks (human review still applies)."
    return post_comment(repo, pr_number,
                        f"🚦 **Gemini Muse — /merge_ready**\n\n{verdict}\n\n| Check | Status |\n|---|---|\n{table}")



DISMISS_REASONS = {
    "false_positive": "false_positive",
    "fp": "false_positive",
    "intentional": "intentional",
    "ok": "intentional",
    "deferred": "deferred",
    "defer": "deferred",
    "rejected": "rejected",
    "reject": "rejected",
}
MUSE_STATE_RE = re.compile(r"<!-- muse-state-b64:([A-Za-z0-9+/=]+) -->")


def do_dismiss(repo, pr_number, arg):
    parts = (arg or "").split()
    if not parts:
        return post_comment(
            repo, pr_number,
            "🙈 **Gemini Muse — /dismiss**\n\n"
            "Usage: `/dismiss <finding-id-or-number> [false_positive|intentional|deferred|rejected] [note]`\n"
            "Example: `/dismiss a1b2c3d4 false_positive already validated upstream`"
        )
    target = parts[0].lstrip("#").strip().lower()
    reason_raw = parts[1].lower() if len(parts) > 1 else "intentional"
    reason = DISMISS_REASONS.get(reason_raw, "intentional")
    note = " ".join(parts[2:]).strip() if len(parts) > 2 else ("" if reason_raw in DISMISS_REASONS else " ".join(parts[1:]).strip())

    comments = gh_api(f"/repos/{repo}/issues/{pr_number}/comments?per_page=100") or []
    review_comment, state = None, None
    for c in comments:
        m = MUSE_STATE_RE.search(c.get("body") or "")
        if m:
            try:
                state = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
                review_comment = c
                break
            except Exception:
                continue
    if not review_comment or not isinstance(state, dict):
        return post_comment(repo, pr_number, "🙈 **Gemini Muse — /dismiss**\n\nNo active Gemini Muse review state found on this PR.")

    findings = state.get("findings") or []
    dismissed = state.get("dismissed") or []
    matched = None
    remaining = []
    for idx, f in enumerate(findings, 1):
        raw = f"{f.get('file')}:{f.get('start_line') or 0}-{f.get('end_line') or 0}:{f.get('title') or ''}"
        fid = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
        if matched is None and (target == fid or (target.isdigit() and int(target) == idx)):
            matched = (fid, f)
        else:
            remaining.append(f)

    if not matched:
        return post_comment(
            repo, pr_number,
            f"🙈 **Gemini Muse — /dismiss**\n\nNo active finding matched `{target}`. Use the 8-character `#id` or 1-based finding number from the review."
        )

    fid, fobj = matched
    dismissed.append({
        "id": fid,
        "title": fobj.get("title") or "finding",
        "file": fobj.get("file") or "",
        "reason": reason,
        "note": note,
    })
    state["findings"] = remaining
    state["dismissed"] = dismissed
    new_b64 = base64.b64encode(json.dumps(state).encode("utf-8")).decode("ascii")
    old_body = review_comment.get("body") or ""
    dismiss_line = f"- ~~{fobj.get('title') or fid}~~ (`{fid}`, {reason}" + (f": {note}" if note else "") + ")"
    if "#### 🙈 Dismissed findings" in old_body:
        updated_body = old_body.replace(
            "#### 🙈 Dismissed findings\n",
            f"#### 🙈 Dismissed findings\n{dismiss_line}\n",
            1,
        )
    else:
        updated_body = MUSE_STATE_RE.sub(
            f"#### 🙈 Dismissed findings\n{dismiss_line}\n\n<!-- muse-state-b64:{new_b64} -->",
            old_body,
            count=1,
        )
    updated_body = MUSE_STATE_RE.sub(f"<!-- muse-state-b64:{new_b64} -->", updated_body, count=1)
    gh_api(f"/repos/{repo}/issues/comments/{review_comment['id']}", method="PATCH", payload={"body": updated_body})
    return post_comment(
        repo, pr_number,
        f"🙈 **Gemini Muse — /dismiss**\n\nDismissed `{fid}` (*{fobj.get('title') or 'finding'}*) as **{reason}**"
        + (f" — {note}" if note else "")
        + f". {len(remaining)} active finding(s) remaining; future incremental reviews will remember this dismissal."
    )


def do_config(repo, pr_number, model):
    body = (f"⚙️ **Gemini Muse — /config**\n\n"
            f"- Engine: Gemini Muse (Jeremy's Qodo-parity reviewer, Gemini-powered — not the Qodo service)\n"
            f"- Model: `{model}` (fallback: {', '.join(FALLBACK_MODELS)})\n"
            f"- Auto-review: on PR opened / ready_for_review / reopened / review_requested\n"
            f"- Commands: comment `/help` for the full list\n"
            f"- Repo rules: `.muse/rules.md`, `CLAUDE.md`, `AGENTS.md`, and `.pr_agent.toml` are enforced when present\n- Linked issues: `Closes #N` / `Fixes #N` requirements are automatically checked\n- Local CLI mode: `GEMINI_API_KEY=... python3 scripts/qodo_review.py --local [origin/main]`\n"
            f"- Cost: your Gemini API key only — no per-seat fee, no trial")
    return post_comment(repo, pr_number, body)


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    repo = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY")
    pr_number = os.environ.get("PR_NUMBER")
    model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    comment = (os.environ.get("COMMENT_BODY") or "").strip()
    if not (api_key and repo and pr_number):
        print("Error: GEMINI_API_KEY, REPO, PR_NUMBER are required", file=sys.stderr)
        return 1
    try:
        pr_number = int(pr_number)
    except ValueError:
        print(f"Error: PR_NUMBER must be an integer, got: {pr_number}", file=sys.stderr)
        return 1
    low = comment.lower()
    def arg_of(cmd):
        return comment[len(cmd):].strip()
    # /ask_line and review-comment /ask (ASK_LINE_PATH set) before plain /ask
    if low.startswith("/ask_line"):
        return 0 if do_ask_line(repo, pr_number, arg_of("/ask_line"), api_key, model) else 1
    if low.startswith("/ask") and os.environ.get("ASK_LINE_PATH"):
        return 0 if do_ask_line(repo, pr_number, arg_of("/ask"), api_key, model) else 1
    if low.startswith("/ask"):
        question = arg_of("/ask") or "Explain what this PR does and flag anything risky."
        print(f"/ask on {repo}#{pr_number}: {question[:80]}")
        return 0 if do_ask(repo, pr_number, question, api_key, model) else 1
    if low.startswith("/describe"):
        print(f"/describe on {repo}#{pr_number}")
        return 0 if do_describe(repo, pr_number, api_key, model) else 1
    if low.startswith("/cheat_sheet") or low.strip() == "/help":
        return 0 if do_help(repo, pr_number) else 1
    if low.startswith("/similar_issue"):
        return 0 if do_similar_issue(repo, pr_number) else 1
    if low.startswith("/find_similar_component"):
        return 0 if do_find_similar_component(repo, pr_number, arg_of("/find_similar_component")) else 1
    if low.startswith("/update_changelog"):
        return 0 if do_update_changelog(repo, pr_number, api_key, model) else 1
    if low.startswith("/test"):
        return 0 if gemini_comment(
            repo, pr_number, api_key, model, "🧪 **Gemini Muse — /test**",
            "Generate focused unit tests for the changed code, in the repo's "
            "existing test style/framework if visible. Include the test code "
            "in fenced blocks with suggested file paths, covering the main "
            "behavior and edge cases introduced by this PR.",
            arg_of("/test")) else 1
    if low.startswith("/add_docs"):
        return 0 if gemini_comment(
            repo, pr_number, api_key, model, "📚 **Gemini Muse — /add_docs**",
            "Generate documentation (docstrings/comments in the language's "
            "idiom, plus a short usage note where useful) for the "
            "functions/classes/components changed in this PR. Show each with "
            "its file path in fenced code blocks.") else 1
    if low.startswith("/analyze"):
        return 0 if gemini_comment(
            repo, pr_number, api_key, model, "🔬 **Gemini Muse — /analyze**",
            "Identify the code components changed in this PR. For each: what "
            "it does, what changed, risk level, and the most useful next "
            "action (test, docs, or code suggestion). Use a table plus "
            "short per-component notes.") else 1
    if low.startswith("/custom_prompt"):
        prompt_arg = arg_of("/custom_prompt")
        if not prompt_arg:
            return 0 if post_comment(repo, pr_number,
                "🤖 **Gemini Muse — /custom_prompt**\n\nUsage: `/custom_prompt <your prompt>`") else 1
        return 0 if gemini_comment(
            repo, pr_number, api_key, model, "🤖 **Gemini Muse — /custom_prompt**",
            f"Follow this instruction about the pull request: {prompt_arg}") else 1
    if low.startswith("/dismiss"):
        return 0 if do_dismiss(repo, pr_number, arg_of("/dismiss")) else 1
    if low.startswith("/security"):
        return 0 if do_security(repo, pr_number, api_key, model) else 1
    if low.startswith("/auto-merge"):
        return 0 if do_auto_merge(repo, pr_number,
                                   arg_of("/auto-merge")) else 1
    if low.startswith("/merge_ready"):
        return 0 if do_merge_ready(repo, pr_number, api_key, model) else 1
    if low.startswith("/release_notes"):
        return 0 if gemini_comment(
            repo, pr_number, api_key, model, "🗒️ **Gemini Muse — /release_notes**",
            "Draft a release-notes entry for this PR: a short heading, 2-4 "
            "user-facing bullets (what changed, why it matters), and a "
            "'Breaking changes' line only if there are any.") else 1
    if low.startswith(("/config", "/settings")):
        return 0 if do_config(repo, pr_number, model) else 1
    if low.startswith("/generate_labels"):
        ctx = fetch_context(repo, pr_number)
        if not ctx:
            return 1
        apply_type_labels(repo, pr_number, ctx)
        return 0 if post_comment(repo, pr_number,
            "🏷️ **Gemini Muse — /generate_labels**\n\nApplied matching type labels (existing labels only).") else 1
    if low.startswith("/implement"):
        return 0 if post_comment(repo, pr_number,
            "🛠️ **Gemini Muse — /implement**\n\nComment `/sign-off` (or tick the Sign-Off box in the review) and Gemini Muse will apply, verify, and commit the review fixes to this branch.") else 1
    if low.startswith("/help") and arg_of("/help"):
        return 0 if do_ask(repo, pr_number, arg_of("/help"), api_key, model) else 1
    print("No command found in comment; nothing to do.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
