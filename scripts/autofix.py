#!/usr/bin/env python3
"""
Autonomous fixer for Jeremy's fleet — fixes what the AI code-review bot
(PR-Agent) flags on a PR, and falls back to repairing CI build/test failures.

Modes (decided at runtime):
  1. review-fix — PR-Agent left review findings (inline review comments and/or
     review summary) on the PR. Findings plus the full contents of the flagged
     files go to Gemini, which returns complete updated file contents.
  2. ci-fix — no review findings. Runs the repo's test/check command and asks
     Gemini to repair whatever fails.

Every applied change is re-verified with the repo's test/check command when
one exists; on failure the changes are rolled back. Fixes are committed and
pushed to the PR branch. Never merges — Jeremy still merges.

Env:
  GEMINI_API_KEY   (required) Google AI Studio key
  GEMINI_MODEL     (default: gemini-4-hydrogen)
  REPO             owner/repo, for fetching review comments
  PR_NUMBER        PR number (for status comments)
  HEAD_REF         PR head branch (for push)
  BASE_REF         base ref for diff (default: origin/main)
  GH_TOKEN         GitHub token for the gh CLI
"""

import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_MODEL = "gemini-4-hydrogen"
FALLBACK_MODELS = [
    "gemini-3.8-flash",
    "gemini-flash-lite-latest",
]
MAX_FILE_BYTES = 80_000
MAX_CONTEXT_FILES = 12


# ---------------------------------------------------------------- utilities

def run_cmd(cmd, cwd=None, capture=True):
    """Run a shell command, return (exit_code, stdout, stderr)."""
    try:
        res = subprocess.run(
            cmd, cwd=cwd, shell=isinstance(cmd, str),
            text=True, capture_output=capture,
        )
        return res.returncode, res.stdout or "", res.stderr or ""
    except Exception as e:
        return 1, "", str(e)


def runner_unavailable(test_cmd, code, out, err):
    """True when validation never ran because the test runner itself is
    missing from this environment (e.g. pytest is not installed after a
    bare checkout, so the shell exits 127). That is an environment gap,
    not a failing fix: callers treat it as 'verification unavailable'
    and land the fix with a warning instead of rolling back."""
    if not test_cmd or code == 0:
        return False
    if code == 127:
        return True
    exe = test_cmd.strip().split()[0] if test_cmd.strip() else ""
    blob = (out + "\n" + err).lower()
    if "command not found" in blob or "no such file or directory" in blob:
        return bool(exe) and exe.lower() in blob
    return False


def get_modified_files(base_ref="origin/main"):
    """Files changed on this branch vs base (fallbacks for shallow checkouts)."""
    code, out, _ = run_cmd(f"git diff --name-only {base_ref}...HEAD")
    if code != 0 or not out.strip():
        code, out, _ = run_cmd("git diff --name-only HEAD~1 HEAD")
    if code != 0 or not out.strip():
        code, out, _ = run_cmd("git status --porcelain")
        files = [line[3:].strip() for line in out.splitlines() if len(line) > 3]
        return [f for f in files if os.path.isfile(f)]
    return [f.strip() for f in out.splitlines() if f.strip() and os.path.isfile(f.strip())]


def detect_test_runner(modified_files):
    """Return (cwd, test_cmd) for this repo layout, or (cwd, None)."""
    if any(f.startswith("v2/") for f in modified_files) and os.path.isfile("v2/Cargo.toml"):
        return "v2", "cargo check --workspace --no-default-features"
    if any(f.startswith("ui/mobile/") for f in modified_files) and os.path.isfile("ui/mobile/package.json"):
        return "ui/mobile", "npm test --if-present" if os.path.isdir("ui/mobile/node_modules") else None
    if os.path.isfile("Cargo.toml"):
        return ".", "cargo check --workspace"
    if os.path.isfile("package.json"):
        if not os.path.isdir("node_modules"):
            return ".", None
        try:
            with open("package.json") as f:
                scripts = json.load(f).get("scripts", {})
                if "test" in scripts:
                    return ".", "npm test"
                if "build" in scripts:
                    return ".", "npm run build"
        except Exception:
            pass
        return ".", "npm test --if-present"
    if os.path.isfile("pyproject.toml") or os.path.isfile("requirements.txt"):
        return ".", "pytest -q"
    if os.path.isfile("go.mod"):
        return ".", "go test ./..."
    return ".", None


def read_file_context(paths):
    """Map of path -> full contents for existing, reasonably-sized files."""
    contexts = {}
    for f in paths:
        norm = safe_normpath(f)
        if norm and os.path.isfile(norm) and os.path.getsize(norm) < MAX_FILE_BYTES:
            try:
                with open(norm, "r", encoding="utf-8", errors="ignore") as fh:
                    contexts[norm] = fh.read()
            except Exception:
                pass
        if len(contexts) >= MAX_CONTEXT_FILES:
            break
    return contexts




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

def call_gemini(api_key, model, prompt):
    """Invoke Gemini with automatic model fallback on 503/429/404/timeout."""
    routed = call_manifest(prompt, int(os.environ.get("GEMINI_MAX_OUTPUT", "8192")))
    if routed:
        try:
            return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", routed, flags=re.DOTALL).strip())
        except Exception:
            print("Manifest returned non-JSON; falling back", file=sys.stderr)
    primary = (model or DEFAULT_MODEL).removeprefix("gemini/")
    candidates = [primary] + [m for m in FALLBACK_MODELS if m != primary]
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json",
                             "maxOutputTokens": int(os.environ.get("GEMINI_MAX_OUTPUT", "8192"))},
    }
    if os.environ.get("GEMINI_SERVICE_TIER"):
        payload["serviceTier"] = os.environ["GEMINI_SERVICE_TIER"]
    body_bytes = json.dumps(payload).encode("utf-8")

    for candidate in candidates:
        url = ("https://generativelanguage.googleapis.com/v1beta/models/"
               f"{candidate}:generateContent?key={api_key}")
        req = urllib.request.Request(
            url, data=body_bytes,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text)
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:300]
            print(f"Gemini API Error {e.code} on {candidate}: {err_body}",
                  file=sys.stderr)
        except Exception as e:
            print(f"Gemini request failed on {candidate}: {e}", file=sys.stderr)
    return None


def gh_api_get(path):
    """GET a GitHub REST API path with GH_TOKEN; follows pagination for lists."""
    token = os.environ.get("GH_TOKEN")
    if not token:
        print("GH_TOKEN not set; cannot query GitHub API.", file=sys.stderr)
        return None
    items, page = [], 1
    while True:
        sep = "&" if "?" in path else "?"
        url = f"https://api.github.com{path}{sep}per_page=100&page={page}"
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Authorization": f"Bearer {token}",
            "User-Agent": "autofix-bot",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            print(f"GitHub API error {e.code} for {path}", file=sys.stderr)
            return None
        except Exception as e:
            print(f"GitHub API request failed: {e}", file=sys.stderr)
            return None
        if isinstance(data, list):
            items.extend(data)
            if len(data) < 100:
                break
            page += 1
        else:
            return data
    return items


def post_pr_comment(pr_number, body):
    """Post a status comment on the PR via the REST API."""
    token, repo = os.environ.get("GH_TOKEN"), os.environ.get("REPO")
    if not (token and repo and pr_number):
        return
    url = f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments"
    req = urllib.request.Request(
        url, data=json.dumps({"body": body}).encode("utf-8"),
        headers={"Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Authorization": f"Bearer {token}",
                 "User-Agent": "autofix-bot",
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30):
            pass
    except Exception as e:
        print(f"comment failed: {e}", file=sys.stderr)


def safe_normpath(fpath):
    """Normalized relative path, or None if it escapes the repo."""
    norm = os.path.normpath(fpath)
    if norm.startswith("..") or os.path.isabs(norm):
        return None
    return norm


# ------------------------------------------------------- review findings

def get_review_findings(repo, pr_number):
    """Collect review findings: inline review comments + review summaries."""
    findings = []
    if not repo or not pr_number:
        return findings

    for c in gh_api_get(f"/repos/{repo}/pulls/{pr_number}/comments") or []:
        body = (c.get("body") or "").strip()
        if not body or body.strip() == "/autofix":
            continue
        findings.append({
            "path": c.get("path"),
            "line": c.get("line") or c.get("original_line"),
            "start_line": (c.get("original_start_line") or c.get("start_line")
                           or c.get("original_line") or c.get("line")),
            "author": (c.get("user") or {}).get("login"),
            "body": body[:2000],
        })

    # Review summaries posted as issue comments (PR-Agent posts one).
    summaries = []
    for c in gh_api_get(f"/repos/{repo}/issues/{pr_number}/comments") or []:
        body = (c.get("body") or "").strip()
        author = (c.get("user") or {}).get("login")
        if not body or body.strip() == "/autofix":
            continue
        if body.startswith(("Autonomous ", "Autofix ")):
            continue
        if "No code suggestions found" in body:
            continue
        if "No major issues detected" in body and "Recommended Focus Areas" not in body and "Key Issues to Review" not in body:
            continue
        if author in ("github-actions[bot]", "qodo-code-review[bot]") and len(body) > 200:
            summaries.append(body[:3000])
    for s in summaries[-2:]:
        findings.append({"path": None, "line": None, "start_line": None,
                         "author": "review-summary", "body": s})

    return findings


SUGGESTION_RE = re.compile(r"```suggestion[^\n]*\n(.*?)\n```", re.DOTALL)
MUSE_FIXES_RE = re.compile(r"<!-- muse-fixes-b64:([A-Za-z0-9+/=]+) -->")


def extract_suggestions(findings):
    """Pull ```suggestion blocks and muse-fixes-b64 payloads out of review comments.

    Returns [{path, start, end, code, author}]; line numbers are 1-based
    positions in the reviewed file, matching GitHub's "commit suggestion"
    semantics (the block replaces those lines).
    """
    out = []
    seen = set()
    for f in findings:
        body = f.get("body") or ""
        for bm in MUSE_FIXES_RE.finditer(body):
            try:
                decoded = json.loads(base64.b64decode(bm.group(1)).decode("utf-8"))
                for item in decoded:
                    p = item.get("path")
                    st = int(item.get("start") or 0)
                    en = int(item.get("end") or st)
                    code = item.get("code")
                    key = (p, st, en)
                    if p and st > 0 and en >= st and code is not None and key not in seen:
                        seen.add(key)
                        out.append({"path": p, "start": st, "end": en,
                                    "code": code.rstrip("\n"), "author": "gemini-muse", "id": item.get("id")})
            except Exception as e:
                print(f"Failed decoding muse-fixes-b64: {e}", file=sys.stderr)

        path = f.get("path")
        if not path:
            continue
        try:
            start = int(f.get("start_line") or 0)
            end = int(f.get("line") or 0)
        except (TypeError, ValueError):
            continue
        if not start or not end or start > end:
            continue
        for m in SUGGESTION_RE.finditer(body):
            key = (path, start, end)
            if key not in seen:
                seen.add(key)
                out.append({"path": path, "start": start, "end": end,
                            "code": m.group(1), "author": f.get("author")})
    return out


def apply_suggestions(suggestions):
    """Apply suggestion blocks to files, bottom-up per file.

    Returns the number applied, or None if any suggestion is invalid
    (caller should roll back / fall back to the LLM path).
    """
    by_file = {}
    for s in suggestions:
        by_file.setdefault(s["path"], []).append(s)
    total = 0
    for path, ss in by_file.items():
        norm = safe_normpath(path)
        if norm is None or not os.path.isfile(norm):
            print(f"suggestion target not a file: {path}")
            return None
        with open(norm, "r", encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        trailing_nl = text.endswith("\n")
        lines = text.split("\n")
        if trailing_nl and lines and lines[-1] == "":
            lines = lines[:-1]
        for s in sorted(ss, key=lambda x: x["start"], reverse=True):
            st, en = s["start"], s["end"]
            if not (1 <= st <= en <= len(lines)):
                print(f"suggestion range out of bounds: {path}:{st}-{en} "
                      f"(file has {len(lines)} lines)")
                return None
            code_lines = s["code"].split("\n")
            # Defense in depth: suggestion sources (incl. Gemini's
            # fixed_code) often lose the first line's indentation while
            # later lines keep theirs. Restore a pure whitespace-prefix
            # shortfall from the original line being replaced.
            orig_first = lines[st - 1]
            orig_indent = orig_first[:len(orig_first) - len(orig_first.lstrip())]
            if code_lines and code_lines[0].strip():
                first = code_lines[0]
                first_indent = first[:len(first) - len(first.lstrip())]
                if (orig_indent.startswith(first_indent)
                        and len(first_indent) < len(orig_indent)):
                    code_lines[0] = orig_indent[len(first_indent):] + first
            lines[st - 1:en] = code_lines
        with open(norm, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + ("\n" if trailing_nl else ""))
        print(f"  Applied {len(ss)} suggestion(s) to {norm}")
        total += len(ss)
    return total


def get_pr_ci_failures(repo, pr_number):
    """Failing check runs on the PR head commit (excluding bot workflows)."""
    if not repo or not pr_number:
        return []
    code, sha, _ = run_cmd(["git", "rev-parse", "HEAD"])
    if code != 0:
        return []
    data = gh_api_get(f"/repos/{repo}/commits/{sha.strip()}/check-runs") or {}
    runs = data.get("check_runs", []) if isinstance(data, dict) else []
    failures = []
    for cr in runs:
        if cr.get("status") != "completed":
            continue
        if cr.get("conclusion") not in ("failure", "timed_out"):
            continue
        name = cr.get("name", "")
        lname = name.lower()
        if "auto-fixer" in lname or "autofix" in lname or "pr agent" in lname:
            continue  # our own bot's checks; handled by their own triggers
        failures.append({
            "check": name,
            "conclusion": cr.get("conclusion"),
            "summary": ((cr.get("output") or {}).get("summary") or "")[:1500],
            "details_url": cr.get("details_url"),
        })
    return failures


REVIEW_SYSTEM_PROMPT = """You are an autonomous senior software engineer fixing code review findings.
An AI code reviewer left the findings below on a pull request. For each finding:

1. Fix genuine bugs, errors, security issues, and broken logic the reviewer flagged.
2. Skip open questions, requests for discussion, and pure style nitpicks unless the fix is trivial and clearly safe.
3. Keep changes minimal, surgical, and idiomatic to the codebase.

Respond ONLY with a JSON object conforming strictly to this schema:
{
  "summary": "Short explanation of what was fixed",
  "files": [
    {"path": "relative/path/to/file", "replacements": [{"old": "exact original text, copied verbatim, occurring exactly once", "new": "replacement text"}]}
  ]
}
Prefer "replacements" for existing files — it is far cheaper than resending a whole file. Use "content" (full, complete updated file contents) only for new files or rewrites where a replacement would be longer. Work like a lazy senior dev: reuse what the codebase, standard library, or platform already provides; no new dependencies or abstractions; deletion over addition. Never simplify away input validation, error handling, security, or accessibility.
Do not use placeholders or omit lines. If no finding warrants a code change, return {"summary": "no changes needed", "files": []}.
"""

CI_SYSTEM_PROMPT = """You are an autonomous senior software engineer. The project's build/test check failed with the error below.
1. Diagnose the exact root cause of the error.
2. For each file that needs fixing, give exact replacements (or full content only for new files / large rewrites). Do not use placeholders or omit lines.
3. Keep changes minimal, surgical, and idiomatic.

Respond ONLY with a JSON object conforming strictly to this schema:
{
  "summary": "Short explanation of root cause and fix applied",
  "files": [
    {"path": "relative/path/to/file", "replacements": [{"old": "exact original text, copied verbatim, occurring exactly once", "new": "replacement text"}]}
  ]
}
Prefer "replacements" for existing files — it is far cheaper than resending a whole file. Use "content" (full, complete updated file contents) only for new files or rewrites where a replacement would be longer. Work like a lazy senior dev: reuse what the codebase, standard library, or platform already provides; no new dependencies or abstractions; deletion over addition. Never simplify away input validation, error handling, security, or accessibility.
"""


def apply_repair_files(repair_result, allowed_paths):
    """Write Gemini's file updates (guarded). Returns (summary, [paths])."""
    if not repair_result or "files" not in repair_result or not repair_result["files"]:
        return None, []
    summary = repair_result.get("summary", "Applied code repair")
    repaired = []
    for item in repair_result["files"]:
        fpath, fcontent = item.get("path"), item.get("content")
        reps = item.get("replacements")
        if not fpath:
            continue
        norm = safe_normpath(fpath)
        if norm is None:
            print(f"Warning: rejected insecure path: {fpath}")
            continue
        if fcontent is None and reps:
            # Cheap path: exact search/replace against the existing file.
            # Every "old" must occur exactly once; any miss rejects the
            # whole file rather than writing a half-applied fix.
            try:
                with open(norm, encoding="utf-8") as fh: cur = fh.read()
            except OSError:
                print(f"Warning: replacements for unreadable file skipped: {norm}")
                continue
            ok = True
            for r in reps:
                old_t, new_t = r.get("old"), r.get("new")
                if old_t is None or new_t is None or cur.count(old_t) != 1:
                    ok = False; break
                cur = cur.replace(old_t, new_t)
            if not ok:
                print(f"Warning: replacement did not match exactly once, file skipped: {norm}")
                continue
            fcontent = cur
        if fcontent is None:
            continue
        if allowed_paths is not None and norm not in allowed_paths:
            print(f"Warning: rejected out-of-scope path: {norm}")
            continue
        parent = os.path.dirname(norm)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(norm, "w", encoding="utf-8") as out_f:
            out_f.write(fcontent)
        repaired.append(norm)
        print(f"  Updated: {norm}")
    if not repaired:
        return None, []
    return summary, repaired


def verify_commit_push(summary, repaired_files, test_cwd, test_cmd,
                       pr_number, head_ref, verify_label):
    """Re-verify, commit, push, and comment. Returns True on success."""
    if test_cmd:
        print(f"==> Re-running validation: '{test_cmd}' in '{test_cwd}'")
        v_code, v_out, v_err = run_cmd(test_cmd, cwd=test_cwd)
        if v_code != 0 and runner_unavailable(test_cmd, v_code, v_out, v_err):
            print(f"==> Validation runner unavailable ('{test_cmd}' is not "
                  "installed in this environment); landing the fix "
                  "unverified — CI will verify.")
            verify_note = (f"⚠️ not verified locally — `{test_cmd}` is not "
                           "available in the repair environment; landed "
                           "unverified, CI will verify")
        elif v_code != 0:
            print("Re-verification failed after applying fix. Rolling back.")
            run_cmd("git checkout -- .")
            if pr_number:
                post_pr_comment(pr_number,
                    f"Autofix verification failed: applied `{summary}`, but "
                    f"`{test_cmd}` still failed. Changes were rolled back.\n"
                    f"```\n{(v_out + v_err)[-300:]}\n```")
            return False
        else:
            verify_note = f"`{test_cmd}` passed"
    else:
        verify_note = "no local test command; CI will verify"

    print("Re-verification passed (or skipped). Committing...")
    run_cmd(["git", "config", "user.name", "github-actions[bot]"])
    run_cmd(["git", "config", "user.email",
             "41898282+github-actions[bot]@users.noreply.github.com"])
    run_cmd(["git", "add"] + repaired_files)
    c_code, _, _ = run_cmd(["git", "commit", "-m",
                            f"fix(autofix): {summary}\n\nAutonomous repair. {verify_label}"])
    if c_code != 0:
        print("No changes to commit or commit failed.")
        return True  # nothing to do; not a failure

    _, sha, _ = run_cmd(["git", "rev-parse", "--short", "HEAD"])
    sha = sha.strip()

    if head_ref:
        print(f"==> Pushing commit {sha} to origin {head_ref}...")
        p_code, _, p_err = run_cmd(["git", "push", "origin", f"HEAD:{head_ref}"])
        if p_code != 0:
            print(f"Push failed: {p_err}", file=sys.stderr)
            return False
        print("Pushed successfully!")

    if pr_number:
        _, diff_out, _ = run_cmd("git show --stat --patch HEAD")
        diff_snippet = "\n".join(diff_out.splitlines()[:80])
        files_md = "\n".join(f"- `{f}`" for f in repaired_files)
        muse_cat = "https://raw.githubusercontent.com/JWEB0689/pr-agent-settings/main/assets/muse-cat.svg"
        fixer_body = (
            f"<!-- muse-qodo:fixer -->\n"
            f"### <img src=\"{muse_cat}\" width=\"24\" align=\"absmiddle\" alt=\"Muse\"> Gemini Muse Fixer\n\n"
            f"✅ Committed ({len(repaired_files)}) · ☑ Fixed ({len(repaired_files)})\n\n"
            f"**Summary:** {summary}\n"
            f"**Verification:** {verify_note} · **Commit:** `{sha}`\n\n"
            f"<details open>\n<summary><b>🔧 Applied Fix Diff ({len(repaired_files)} file(s))</b></summary>\n\n"
            f"```diff\n{diff_snippet}\n```\n\n</details>\n"
        )
        token, repo = os.environ.get("GH_TOKEN"), os.environ.get("REPO")
        updated = False
        if token and repo:
            for c in gh_api_get(f"/repos/{repo}/issues/{pr_number}/comments") or []:
                cbody = c.get("body") or ""
                if "<!-- muse-qodo:fixer -->" in cbody:
                    cid = c["id"]
                    req = urllib.request.Request(
                        f"https://api.github.com/repos/{repo}/issues/comments/{cid}",
                        data=json.dumps({"body": fixer_body}).encode("utf-8"),
                        headers={"Accept": "application/vnd.github+json",
                                 "X-GitHub-Api-Version": "2022-11-28",
                                 "Authorization": f"Bearer {token}",
                                 "User-Agent": "autofix-bot",
                                 "Content-Type": "application/json"},
                        method="PATCH")
                    try:
                        with urllib.request.urlopen(req, timeout=30):
                            updated = True
                    except Exception:
                        pass
                elif "<!-- muse-qodo:review -->" in cbody and "<!-- muse-sign-off -->" in cbody:
                    cid = c["id"]
                    new_rbody = re.sub(
                        r"- \[[xX ]\] <!-- muse-sign-off -->.*",
                        f"- [x] <!-- muse-signed-off --> ✅ **Signed off & committed in `{sha}`**",
                        cbody,
                    )
                    req = urllib.request.Request(
                        f"https://api.github.com/repos/{repo}/issues/comments/{cid}",
                        data=json.dumps({"body": new_rbody}).encode("utf-8"),
                        headers={"Accept": "application/vnd.github+json",
                                 "X-GitHub-Api-Version": "2022-11-28",
                                 "Authorization": f"Bearer {token}",
                                 "User-Agent": "autofix-bot",
                                 "Content-Type": "application/json"},
                        method="PATCH")
                    try:
                        with urllib.request.urlopen(req, timeout=30):
                            pass
                    except Exception:
                        pass
        if not updated:
            post_pr_comment(pr_number, fixer_body)
    return True


# ---------------------------------------------------------------- modes


FIX_TICK_RE = re.compile(r"- \[[xX]\] <!-- muse-fix:([0-9a-f]{8}) -->")
RESOLVE_TICK_RE = re.compile(r"- \[[xX]\] <!-- muse-resolve:([0-9a-f]{8}) -->")
SIGNOFF_TICK_RE = re.compile(r"- \[[xX]\] <!-- muse-sign-off -->")
DONE_RE = re.compile(r"<!-- muse-(?:applied|resolved):([0-9a-f]{8}) -->")


def selection_state(repo, pr_number):
    """Checkbox state read from the live fixer comment (full body, untruncated):
    (fix_ticks, resolve_ticks, done_ids)."""
    for c in gh_api_get(f"/repos/{repo}/issues/{pr_number}/comments") or []:
        body = c.get("body") or ""
        if "<!-- muse-qodo:fixer -->" in body:
            done = set(DONE_RE.findall(body))
            payload = []
            m = MUSE_FIXES_RE.search(body)
            if m:
                try:
                    payload = json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
                except Exception:
                    payload = []
            return (set(FIX_TICK_RE.findall(body)) - done,
                    set(RESOLVE_TICK_RE.findall(body)) - done,
                    done, payload)
    return set(), set(), set(), []


def update_fixer_checkbox_state(repo, pr_number, applied_ids, resolved_ids, sha=None):
    """Flip processed per-finding checkbox lines in the fixer comment."""
    token = os.environ.get("GH_TOKEN")
    if not token or not repo:
        return
    for c in gh_api_get(f"/repos/{repo}/issues/{pr_number}/comments") or []:
        cbody = c.get("body") or ""
        if "<!-- muse-qodo:fixer -->" not in cbody:
            continue
        new = cbody
        for fid in applied_ids:
            sha_txt = f" in `{sha}`" if sha else ""
            new = re.sub(rf"- \[[ xX]\] <!-- muse-fix:{fid} -->[^\n]*",
                         f"- [x] <!-- muse-applied:{fid} --> ✅ **Committed{sha_txt}**", new)
            new = re.sub(rf"- \[[ xX]\] <!-- muse-resolve:{fid} -->[^\n]*",
                         f"<!-- muse-resolve-void:{fid} -->", new)
        for fid in resolved_ids:
            new = re.sub(rf"- \[[ xX]\] <!-- muse-fix:{fid} -->[^\n]*",
                         f"- [ ] <!-- muse-fix-void:{fid} --> 🚫 **Not applied** — finding resolved", new)
            new = re.sub(rf"- \[[ xX]\] <!-- muse-resolve:{fid} -->[^\n]*",
                         f"- [x] <!-- muse-resolved:{fid} --> 🗑️ **Resolved — dismissed by reviewer**", new)
        if new != cbody:
            req = urllib.request.Request(
                f"https://api.github.com/repos/{repo}/issues/comments/{c['id']}",
                data=json.dumps({"body": new}).encode("utf-8"),
                headers={"Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28",
                         "Authorization": f"Bearer {token}",
                         "User-Agent": "autofix-bot",
                         "Content-Type": "application/json"},
                method="PATCH")
            try:
                with urllib.request.urlopen(req, timeout=30):
                    pass
            except Exception as e:
                print(f"Failed updating fixer checkbox state: {e}", file=sys.stderr)
        return


def signoff_state(repo, pr_number):
    """True when the global Sign-Off checkbox is ticked on either the
    review comment or the fixer comment. Ticking it is an edited-comment
    event; the sign-off-checkbox trigger job routes it here, and the
    apply-all path below is the handler (no per-finding ticks set)."""
    for c in gh_api_get(f"/repos/{repo}/issues/{pr_number}/comments") or []:
        body = c.get("body") or ""
        if ("<!-- muse-qodo:review -->" in body
                or "<!-- muse-qodo:fixer -->" in body):
            if SIGNOFF_TICK_RE.search(body):
                return True
    return False


def selection_mode(api_key, model, repo, pr_number, head_ref, findings,
                   fix_ticks, resolve_ticks, payload):
    """Apply only the fixes whose Apply box was ticked; mark resolves.

    Suggestions are built directly from the fixer comment's payload:
    extract_suggestions() dedupes by (path, start, end) against inline
    review comments (e.g. CodeRabbit's), which can shadow payload items.
    """
    print(f"==> Checkbox selection: apply={sorted(fix_ticks)} resolve={sorted(resolve_ticks)}")
    suggestions = [
        {"path": it.get("path"), "start": int(it.get("start") or 0),
         "end": int(it.get("end") or it.get("start") or 0),
         "code": (it.get("code") or "").rstrip("\n"),
         "author": "gemini-muse", "id": it.get("id")}
        for it in payload
        if it.get("id") in fix_ticks and it.get("path") and it.get("code") is not None
    ]
    applied_ids = set()
    sha = None
    if suggestions:
        n = apply_suggestions(suggestions)
        if not n:
            print("Selected suggestions not appliable; nothing committed.")
            run_cmd("git checkout -- .")
            return False
        test_cwd, test_cmd = detect_test_runner(sorted({s["path"] for s in suggestions}))
        ok = verify_commit_push(
            f"Apply {n} selected review fix(es)",
            sorted({s["path"] for s in suggestions}),
            test_cwd, test_cmd, pr_number, head_ref, "selected review-fix")
        if not ok:
            print("Selected-fix verification failed; rolled back.")
            return False
        applied_ids = {s["id"] for s in suggestions if s.get("id")}
        _, sha_out, _ = run_cmd("git rev-parse --short HEAD")
        sha = sha_out.strip() or None
    update_fixer_checkbox_state(repo, pr_number, applied_ids, set(resolve_ticks), sha)
    return True


def review_fix_mode(api_key, model, repo, pr_number, head_ref, base_ref):
    """Fix what the review bot flagged. Returns True if it handled the PR."""
    findings = get_review_findings(repo, pr_number)
    print(f"==> Found {len(findings)} review finding(s).")
    if not findings:
        return False

    flagged = {f["path"] for f in findings if f.get("path")}
    modified = set(get_modified_files(base_ref))
    allowed = flagged | modified
    print(f"==> Flagged files: {sorted(flagged)[:10]}")

    # Step 1: apply ```suggestion blocks deterministically (exact + free).
    suggestions = extract_suggestions(findings)
    fix_ticks, resolve_ticks, done_ids, payload = selection_state(repo, pr_number)
    if signoff_state(repo, pr_number):
        print("==> Sign-Off checkbox ticked: applying all fixes.")
    if fix_ticks or resolve_ticks:
        return selection_mode(api_key, model, repo, pr_number, head_ref,
                              findings, fix_ticks, resolve_ticks, payload)
    if done_ids:
        suggestions = [s for s in suggestions if s.get("id") not in done_ids]
    if suggestions:
        print(f"==> Found {len(suggestions)} suggestion block(s); applying directly.")
        n = apply_suggestions(suggestions)
        if n:
            test_cwd, test_cmd = detect_test_runner(
                list({s["path"] for s in suggestions}))
            ok = verify_commit_push(
                f"Apply {n} code-review suggestion(s)",
                sorted({s["path"] for s in suggestions}),
                test_cwd, test_cmd, pr_number, head_ref,
                "review-suggestion repair")
            if ok:
                return True
            print("Suggestion apply failed verification; rolled back, "
                  "falling through to LLM repair.")
        else:
            print("Suggestion blocks not appliable; falling through to LLM repair.")
            run_cmd("git checkout -- .")

    # Step 2: LLM repair over review findings + CI failures on this PR.
    ci_failures = get_pr_ci_failures(repo, pr_number)
    if ci_failures:
        print(f"==> Found {len(ci_failures)} failing CI check(s) on this PR.")

    contexts = read_file_context(sorted(flagged | set(list(modified)[:8])))
    if not contexts:
        print("No file context available; skipping review-fix.")
        return False

    findings_text = json.dumps(
        [{"path": f["path"], "line": f["line"], "body": f["body"]}
         for f in findings], indent=2)[:8000]
    prompt = (REVIEW_SYSTEM_PROMPT
              + f"\n--- REVIEW FINDINGS (PR #{pr_number}) ---\n{findings_text}\n--- END FINDINGS ---\n")
    if ci_failures:
        ci_text = json.dumps(ci_failures, indent=2)[:6000]
        prompt += (f"\n--- CI FAILURES ON THIS PR ---\n{ci_text}\n--- END CI FAILURES ---\n"
                   + "\nAlso fix the CI failures above with the same minimal, surgical approach.\n")
    prompt += (f"\n--- FILE CONTENTS ---\n{json.dumps(contexts, indent=2)}\n--- END FILES ---\n"
               + "\nOnly modify files listed in the findings or already changed in this PR.\n")

    print("==> Querying Gemini for review fixes...")
    result = call_gemini(api_key, model, prompt)
    summary, repaired = apply_repair_files(result, allowed)
    if not repaired:
        print("Gemini returned no applicable fixes.")
        if pr_number and os.environ.get("TRIGGER_EVENT") in ("issue_comment", "workflow_dispatch"):
            post_pr_comment(pr_number,
                "Autofix reviewed the AI reviewer's findings and determined no code changes were warranted.")
        return True  # handled: nothing to fix

    print(f"==> Applying review fixes: {summary}")
    test_cwd, test_cmd = detect_test_runner(list(modified))
    ok = verify_commit_push(summary, repaired, test_cwd, test_cmd,
                            pr_number, head_ref, "review-findings repair")
    if not ok:
        sys.exit(1)
    return True


def extract_relevant_files_from_error(error_log):
    """File paths mentioned in compiler/runtime errors."""
    extracted = set()
    for m in re.finditer(r"-->\s+([a-zA-Z0-9_\-/\.]+\.\w+):(\d+)", error_log):
        fpath = safe_normpath(m.group(1).strip())
        if fpath and os.path.isfile(fpath):
            extracted.add(fpath)
    for m in re.finditer(r"([a-zA-Z0-9_\-/\.]+\.(?:rs|ts|tsx|js|jsx|py|go|toml|json)):(\d+)", error_log):
        fpath = safe_normpath(m.group(1).strip())
        if fpath and os.path.isfile(fpath):
            extracted.add(fpath)
    return list(extracted)


def ci_fix_mode(api_key, model, pr_number, head_ref, base_ref):
    """Repair CI build/test failures. Returns True on success."""
    modified_files = get_modified_files(base_ref)
    print(f"==> Detected {len(modified_files)} modified file(s).")
    test_cwd, test_cmd = detect_test_runner(modified_files)
    if not test_cmd:
        print("==> No standard test/check command detected. Exiting gracefully.")
        return True

    print(f"==> Running validation: '{test_cmd}' in '{test_cwd}'")
    code, stdout, stderr = run_cmd(test_cmd, cwd=test_cwd)
    if code == 0:
        print("Validation succeeded — build and tests are passing!")
        if pr_number and os.environ.get("TRIGGER_EVENT") in ("issue_comment", "workflow_dispatch"):
            post_pr_comment(pr_number,
                f"Autonomous verification: `{test_cmd}` passed with 0 errors. No code repairs required.")
        return True

    print(f"Validation failed with exit code {code}.")
    if runner_unavailable(test_cmd, code, stdout, stderr):
        print(f"==> Validation runner unavailable ('{test_cmd}' is not "
              "installed in this environment); cannot reproduce locally — "
              "exiting without changes.")
        if pr_number and os.environ.get("TRIGGER_EVENT") in ("issue_comment", "workflow_dispatch"):
            post_pr_comment(pr_number,
                f"Autofix could not verify locally: `{test_cmd}` is not "
                "available in the repair environment, so no local repair "
                "was attempted. CI results on this PR are the source of truth.")
        return True
    combined = (stdout + "\n" + stderr).strip()
    lines = combined.splitlines()
    error_snippet = "\n".join(lines[-120:]) if len(lines) > 120 else combined

    target_files = set(extract_relevant_files_from_error(combined))
    for f in modified_files[:8]:
        target_files.add(f)
    contexts = read_file_context(sorted(target_files))
    allowed = set(contexts) | set(modified_files)

    prompt = (CI_SYSTEM_PROMPT
              + f"\n--- TEST / BUILD ERROR ---\n{error_snippet}\n--- END ERROR ---\n"
              + f"\n--- FILE CONTENTS ---\n{json.dumps(contexts, indent=2)}\n--- END FILES ---\n")
    print("==> Querying Gemini for CI repair...")
    result = call_gemini(api_key, model, prompt)
    summary, repaired = apply_repair_files(result, allowed)
    if not repaired:
        print("Gemini did not return a valid repair patch.", file=sys.stderr)
        if pr_number:
            post_pr_comment(pr_number,
                "Autofix failed: Gemini was unable to generate a valid repair patch for:\n"
                f"```\n{error_snippet[:500]}\n```")
        return False

    print(f"==> Applying CI repair: {summary}")
    return verify_commit_push(summary, repaired, test_cwd, test_cmd,
                              pr_number, head_ref, "CI-failure repair")


# ---------------------------------------------------------------- main

# ------------------------------------------------------- scheduled-fix mode
# Mode 3: a scheduled workflow failed on the default branch. Collect the
# failure context (failed jobs, annotations, log tails), ask Gemini for a
# fix, and open a PR with it. Never pushes to the branch directly.

SCHEDULED_SYSTEM_PROMPT = """You are an autonomous senior software engineer. A scheduled CI workflow failed on the repository's default branch. The failure context is below.

1. Diagnose the exact root cause of the failure.
2. For each file that needs fixing, give exact replacements (or full content only for new files / large rewrites). Do not use placeholders or omit lines.
3. Keep changes minimal, surgical, and idiomatic. For dependency vulnerabilities, update the affected dependency constraints or manifests to fixed versions.
4. Do NOT modify CI workflow files unless the failure is clearly caused by the workflow definition itself.

Respond ONLY with a JSON object conforming strictly to this schema:
{
  "summary": "Short explanation of root cause and fix applied",
  "files": [
    {"path": "relative/path/to/file", "replacements": [{"old": "exact original text, copied verbatim, occurring exactly once", "new": "replacement text"}]}
  ]
}
Prefer "replacements" for existing files — it is far cheaper than resending a whole file. Use "content" (full, complete updated file contents) only for new files or rewrites where a replacement would be longer. Work like a lazy senior dev: reuse what the codebase, standard library, or platform already provides; no new dependencies or abstractions; deletion over addition. Never simplify away input validation, error handling, security, or accessibility.
If the failure is infrastructure (no runners available, disk full, rate limits, network blips) or nothing actionable in code, return {"summary": "no code fix applicable", "files": []}.
"""

INFRA_SKIP_PATTERNS = [
    r"required runner .* not found",
    r"No space left on device",
    r"rate limit exceeded",
    r"API rate limit",
    r"The runner has received a shutdown signal",
    r"Lost communication with the server",
    r"Unable to connect to the server",
    r"403.*downloading artifact",
]


def is_infra_failure(text):
    return any(re.search(p, text, re.I) for p in INFRA_SKIP_PATTERNS)


def download_job_log_tail(repo, job_id, max_lines=150):
    """Fetch a job's log via the redirect URL; return the last N lines."""
    token = os.environ.get("GH_TOKEN")
    if not token:
        return ""
    url = f"https://api.github.com/repos/{repo}/actions/jobs/{job_id}/logs"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "autofix-bot",
    })
    try:
        urllib.request.build_opener(NoRedirect).open(req, timeout=30)
        return ""
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location")
        if not loc:
            return ""
    except Exception as e:
        print(f"log redirect failed: {e}", file=sys.stderr)
        return ""
    try:
        # Signed blob URL: no auth needed, and must NOT carry our token.
        with urllib.request.urlopen(loc, timeout=60) as r:
            text = r.read().decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"log download failed: {e}", file=sys.stderr)
        return ""
    return "\n".join(text.splitlines()[-max_lines:])


def scheduled_pr_exists(repo, workflow_name):
    """True if an open autofix PR for this scheduled workflow already exists."""
    prs = gh_api_get(f"/repos/{repo}/pulls?state=open") or []
    prefix = f"autofix: repair scheduled '{workflow_name}'"
    return any((p.get("title") or "").startswith(prefix) for p in prs)


def open_fix_pr(repo, branch, base, title, body):
    """Open a PR via the REST API. Returns the PR URL or None."""
    token = os.environ.get("GH_TOKEN")
    if not token:
        print("GH_TOKEN not set; cannot open PR.", file=sys.stderr)
        return None
    url = f"https://api.github.com/repos/{repo}/pulls"
    req = urllib.request.Request(
        url, data=json.dumps({"title": title, "head": branch,
                              "base": base, "body": body}).encode("utf-8"),
        headers={"Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Authorization": f"Bearer {token}",
                 "User-Agent": "autofix-bot",
                 "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8")).get("html_url")
    except urllib.error.HTTPError as e:
        print(f"open PR failed: {e.code} {e.read().decode('utf-8', errors='ignore')[:300]}",
              file=sys.stderr)
        return None


def scheduled_fix_mode(api_key, model, repo, run_id, workflow_name, run_url,
                       branch, base_ref):
    print(f"==> Scheduled-fix mode: '{workflow_name}' run {run_id} in {repo}")

    jobs_data = gh_api_get(f"/repos/{repo}/actions/runs/{run_id}/jobs") or {}
    jobs = jobs_data.get("jobs", []) if isinstance(jobs_data, dict) else []
    failed_jobs = [j for j in jobs if j.get("conclusion") == "failure"][:3]
    if not failed_jobs:
        print("No failed jobs found; nothing to fix.")
        return True

    context_parts, candidate_files = [], set()
    for job in failed_jobs:
        jname = job.get("name", "?")
        steps = [s["name"] for s in job.get("steps", [])
                 if s.get("conclusion") == "failure"]
        context_parts.append(f"JOB: {jname}\nFAILED STEPS: {', '.join(steps) or 'job-level failure'}")
        crid = job.get("check_run_id") or job.get("id")
        for a in (gh_api_get(f"/repos/{repo}/check-runs/{crid}/annotations") or [])[:6]:
            msg = (a.get("message") or "").strip()
            if msg:
                context_parts.append(f"ANNOTATION [{jname}]: {msg[:500]}")
        tail = download_job_log_tail(repo, job["id"])
        if tail:
            context_parts.append(f"LOG TAIL [{jname}]:\n{tail}")
    for f in extract_relevant_files_from_error("\n".join(context_parts)):
        candidate_files.add(f)

    error_text = "\n".join(context_parts)
    if is_infra_failure(error_text):
        print("==> Infra-level failure (runners/disk/rate limits); no code fix — skipping.")
        return True

    # Dependency-scan failures are fixed in manifests.
    if re.search(r"osv|npm audit|dependabot|vulnerabilit|CVE", error_text, re.I):
        for mf in ("package.json", "package-lock.json", "Cargo.toml", "Cargo.lock",
                   "pyproject.toml", "requirements.txt", "go.mod", "go.sum",
                   "Gemfile", "Gemfile.lock"):
            if os.path.isfile(mf):
                candidate_files.add(mf)

    if scheduled_pr_exists(repo, workflow_name):
        print(f"==> An open autofix PR for '{workflow_name}' already exists; skipping.")
        return True

    contexts = read_file_context(sorted(candidate_files))
    if not contexts:
        print("No candidate files with context; nothing to fix.")
        return True

    prompt = (SCHEDULED_SYSTEM_PROMPT
              + f"\nWORKFLOW: {workflow_name}\nRUN: {run_url}\n"
              + f"\n--- FAILURE CONTEXT ---\n{error_text[:12000]}\n--- END CONTEXT ---\n"
              + f"\n--- FILE CONTENTS ---\n{json.dumps(contexts, indent=2)}\n--- END FILES ---\n")
    print(f"==> Querying Gemini for scheduled-failure fix ({len(contexts)} files)...")
    result = call_gemini(api_key, model, prompt)
    summary, repaired = apply_repair_files(result, set(contexts) | candidate_files)
    if not repaired:
        print("Gemini returned no applicable fixes.")
        return True

    print(f"==> Applying scheduled fix: {summary}")
    test_cwd, test_cmd = detect_test_runner(list(candidate_files))
    if test_cmd:
        print(f"==> Verifying with '{test_cmd}' in '{test_cwd}'")
        v_code, v_out, v_err = run_cmd(test_cmd, cwd=test_cwd)
        if v_code != 0 and runner_unavailable(test_cmd, v_code, v_out, v_err):
            print(f"==> Validation runner unavailable ('{test_cmd}' is not "
                  "installed in this environment); opening the PR "
                  "unverified — CI will verify.")
            verify_note = (f"⚠️ not verified locally — `{test_cmd}` is not "
                           "available in the repair environment; CI on this "
                           "PR will verify")
        elif v_code != 0:
            print("Verification failed after applying fix. Rolling back; no PR opened.")
            run_cmd("git checkout -- .")
            return False
        else:
            verify_note = f"`{test_cmd}` passed locally"
    else:
        verify_note = "no local test command found; CI on the PR will verify"

    run_cmd(["git", "config", "user.name", "github-actions[bot]"])
    run_cmd(["git", "config", "user.email",
             "41898282+github-actions[bot]@users.noreply.github.com"])
    run_cmd(["git", "add"] + repaired)
    c_code, _, _ = run_cmd(["git", "commit", "-m",
                            f"fix(autofix): {summary}\n\nRepair scheduled '{workflow_name}' failure (run {run_id})."])
    if c_code != 0:
        print("Nothing to commit.")
        return True
    _, sha, _ = run_cmd(["git", "rev-parse", "--short", "HEAD"])
    sha = sha.strip()

    print(f"==> Pushing branch {branch}...")
    p_code, _, p_err = run_cmd(["git", "push", "origin", f"HEAD:{branch}"])
    if p_code != 0:
        print(f"Push failed: {p_err}", file=sys.stderr)
        return False

    files_md = "\n".join(f"- `{f}`" for f in repaired)
    pr_body = (
        f"Autonomous fix for the scheduled `{workflow_name}` failure.\n\n"
        f"**Summary:** {summary}\n\n"
        f"**Failed run:** {run_url}\n\n"
        f"**Files changed:**\n{files_md}\n\n"
        f"**Verification:** {verify_note}\n\n"
        f"---\nAuto-generated by the autofix bot. Please review before merging.")
    pr_url = open_fix_pr(repo, branch, base_ref,
                         f"autofix: repair scheduled '{workflow_name}' failure",
                         pr_body)
    if pr_url:
        print(f"==> Opened fix PR: {pr_url}")
        return True
    print("PR creation failed.", file=sys.stderr)
    return False


def main():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("ERROR: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        sys.exit(1)

    model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    repo = os.environ.get("REPO")
    mode = os.environ.get("MODE", "pr")

    if mode == "scheduled":
        # Scheduled workflow failed on the default branch -> open a fix PR.
        ok = scheduled_fix_mode(
            api_key, model, repo,
            os.environ.get("RUN_ID"), os.environ.get("WORKFLOW_NAME"),
            os.environ.get("RUN_URL"), os.environ.get("BRANCH"),
            os.environ.get("BASE_REF", "main"))
        sys.exit(0 if ok else 1)

    pr_number = os.environ.get("PR_NUMBER")
    head_ref = os.environ.get("HEAD_REF")
    base_ref = os.environ.get("BASE_REF", "origin/main")
    trigger_event = os.environ.get("TRIGGER_EVENT", "")

    if trigger_event == "workflow_run" and repo and pr_number:
        print(f"==> Running Qodo-style PR Summary & Code Review for PR #{pr_number}...")
        qodo_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "qodo_review.py")
        if not os.path.isfile(qodo_script):
            qodo_script = "/tmp/qodo_review.py"
            if not os.path.isfile(qodo_script):
                run_cmd(
                    "curl -fsSL https://raw.githubusercontent.com/JWEB0689/pr-agent-settings/main/scripts/qodo_review.py -o /tmp/qodo_review.py"
                )
        if os.path.isfile(qodo_script):
            run_cmd([sys.executable, qodo_script], capture=False)
        # Only proceed with automatic code commits on workflow_run if CI checks are failing;
        # otherwise wait for the user to click Sign-Off (/sign-off or checkbox).
        if not get_pr_ci_failures(repo, pr_number):
            print("==> Qodo-style review posted. Waiting for user Sign-Off to commit review fixes.")
            sys.exit(0)

    if trigger_event in ("workflow_run", "check_suite"):
        _, log_out, _ = run_cmd(f"git log {base_ref}..HEAD --oneline --grep='^fix(autofix):'")
        rounds = len([ln for ln in log_out.splitlines() if ln.strip()])
        if rounds >= 3:
            print(f"==> Autofix already applied {rounds} round(s) on this PR; skipping auto-run.")
            sys.exit(0)

    print(f"==> Starting autonomous fixer with model: {model} (PR #{pr_number})")

    # Mode 1: fix what the review bot flagged.
    try:
        if review_fix_mode(api_key, model, repo, pr_number, head_ref, base_ref):
            return 0
    except Exception as e:
        print(f"review-fix mode errored ({e}); falling back to CI-fix mode.",
              file=sys.stderr)

    # Mode 2: repair CI build/test failures.
    ok = ci_fix_mode(api_key, model, pr_number, head_ref, base_ref)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
