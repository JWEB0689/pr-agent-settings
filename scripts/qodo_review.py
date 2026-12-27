#!/usr/bin/env python3
"""
Qodo-parity PR Summary, Code Review, and Fixer for Jeremy's repositories.

Generates and updates three persistent comments on a pull request:
  1. PR Summary (headline, type/effort badges, AI Description, Mermaid Diagram,
     High-Level Assessment with +/- alternatives & recommendation, and
     semantic Files Changed breakdown with diff links)
  2. Code Review (Bugs / Rule violations / Requirement gaps counters,
     severity-grouped findings with Description, Code & Fix Diff, Evidence,
     copyable AI Agent Prompt, inline commitable suggestions, Sign-Off button,
     Tip of the Day, and the Gemini Muse / Copilot Cat mascot)
  3. Muse Fixer (shows unified diff of all proposed fixes + 1-click Sign-Off
     checkbox & button to commit fixes to the PR branch)
"""

import base64
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_MODEL = "gemini-4-hydrogen"
FALLBACK_MODELS = [
    "gemini-3.8-flash",
    "gemini-flash-lite-latest",
]

ASSET_BASE = "https://raw.githubusercontent.com/JWEB0689/pr-agent-settings/main/assets"
MUSE_CAT_URL = f"{ASSET_BASE}/muse-cat.svg"
MUSE_LOGO_URL = f"{ASSET_BASE}/muse-logo.svg"
DIVIDER_URL = "https://www.qodo.ai/wp-content/uploads/2025/11/light-grey-line.svg"

SUMMARY_MARKER = "<!-- muse-qodo:summary -->"
REVIEW_MARKER = "<!-- muse-qodo:review -->"
FIXER_MARKER = "<!-- muse-qodo:fixer -->"

TIPS = [
    "Dismiss false positives permanently with `/dismiss <id> false_positive` (or `intentional` / `deferred`).",
    "💡 Did you know, you can tick the 'Sign-Off & Commit All Fixes' checkbox in the review or comment /sign-off to apply and commit all fixes in one shot",
    "💡 Did you know, every finding includes a copyable 'Agent prompt' block tailored for AI coding assistants",
    "💡 Did you know, you can comment /review or /describe to re-run Gemini Muse, /ask <question> to ask about the PR, or /sign-off to apply all fixes",
]


def gh_api(path, method="GET", payload=None):
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("Error: GH_TOKEN/GITHUB_TOKEN not set", file=sys.stderr)
        return None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": f"Bearer {token}",
        "User-Agent": "gemini-muse-reviewer",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    if method == "GET" and "?" not in path:
        url = f"https://api.github.com{path}?per_page=100"
    else:
        url = f"https://api.github.com{path}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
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

def call_gemini(api_key, model, prompt):
    routed = call_manifest(prompt, int(os.environ.get("GEMINI_MAX_OUTPUT", "4096")))
    if routed:
        try:
            return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", routed, flags=re.DOTALL).strip())
        except Exception:
            print("Manifest returned non-JSON; falling back", file=sys.stderr)
    primary = (model or DEFAULT_MODEL).removeprefix("gemini/")
    candidates = [primary] + [m for m in FALLBACK_MODELS if m != primary]
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.15,
            "responseMimeType": "application/json",
            "maxOutputTokens": int(os.environ.get("GEMINI_MAX_OUTPUT", "4096")),
        },
    }
    if os.environ.get("GEMINI_SERVICE_TIER"):
        payload["serviceTier"] = os.environ["GEMINI_SERVICE_TIER"]
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    for candidate in candidates:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{candidate}:generateContent"
        )
        for attempt in range(2):
         req = urllib.request.Request(url, data=body_bytes, headers=headers)
         try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                if not parts or "text" not in parts[0]:
                    continue
                text = parts[0]["text"].strip()
                if text.startswith("```"):
                    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
                return json.loads(text)
         except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="ignore")[:300]
            print(f"Gemini HTTP {e.code} on {candidate}: {err}", file=sys.stderr)
            if e.code in (429, 500, 502, 503) and attempt == 0:
                time.sleep(5); continue
         except Exception as e:
            print(f"Gemini error on {candidate}: {e}", file=sys.stderr)
         break
    return None


def diff_anchor(filename):
    return hashlib.sha256(filename.encode("utf-8")).hexdigest()


def sanitize_mermaid(diagram_text):
    """Ensure Mermaid diagram is valid graph TD without markdown fences."""
    if not diagram_text:
        return 'graph TD\n  PR["Pull Request Changes"] --> Build["Build & Verify"]'
    clean = re.sub(r"^```\w*\s*|\s*```$", "", diagram_text.strip(), flags=re.M).strip()
    if not clean.startswith(("graph ", "flowchart ", "sequenceDiagram")):
        clean = "graph TD\n  " + clean
    return clean


def build_diff_snippet(orig, fixed):
    """Build a unified-style diff block showing - old and + new lines."""
    out = []
    if orig:
        for ln in orig.rstrip("\n").splitlines():
            out.append(f"- {ln}")
    if fixed:
        for ln in fixed.rstrip("\n").splitlines():
            out.append(f"+ {ln}")
    return "\n".join(out) if out else "# No line diff provided"


def side_by_side_diff(orig, fixed, cap=40):
    """Before | After HTML table for the fixer comment. GitHub markdown
    tables cannot hold fenced code, so each cell is an escaped <pre>."""
    def cell(code, label):
        lines = (code or "").rstrip("\n").splitlines()
        shown = lines[:cap]
        body = html.escape("\n".join(shown)) if shown else "(empty)"
        if len(lines) > cap:
            body += f"\n… ({len(lines) - cap} more lines)"
        return (f'<td valign="top" width="50%"><b>{label}</b>'
                f"<pre>{body}</pre></td>")
    return ("<table><tr>"
            + cell(orig, "❌ Before")
            + cell(fixed, "✅ After")
            + "</tr></table>")


def restore_first_line_indent(original, fixed):
    """Restore a stripped first-line indent in Gemini's fixed_code.

    Gemini often emits fixed_code with the first line's indentation removed
    while later lines keep theirs. Applied verbatim, that breaks indented
    code (e.g. a function body's first line lands at column 0). When the
    fixed block's first line is indented less than the original's first line
    by a pure whitespace-prefix shortfall, restore the missing prefix.
    """
    if not original or not fixed:
        return fixed
    orig_first = original.split("\n", 1)[0]
    fixed_lines = fixed.split("\n")
    if not fixed_lines:
        return fixed
    orig_indent = orig_first[:len(orig_first) - len(orig_first.lstrip())]
    first = fixed_lines[0]
    first_indent = first[:len(first) - len(first.lstrip())]
    if (first.strip() and orig_indent.startswith(first_indent)
            and len(first_indent) < len(orig_indent)):
        fixed_lines[0] = orig_indent[len(first_indent):] + first
        return "\n".join(fixed_lines)
    return fixed


def render_summary_comment(repo, pr_number, pr_files, analysis):
    s = analysis.get("summary") or {}
    headline = html.escape(s.get("headline") or "Pull request changes summary")
    pr_types = s.get("pr_types") or ["✨ Enhancement"]
    if isinstance(pr_types, str):
        pr_types = [pr_types]
    effort = s.get("effort") or "🕐 10-20 Minutes"
    risk = s.get("merge_risk") or {}
    risk_level = (risk.get("level") or "").strip().capitalize()
    risk_icon = {"Low": "🟢", "Medium": "🟡", "High": "🔴"}.get(risk_level, "")
    badge_items = list(pr_types) + [effort]
    if risk_icon:
        badge_items.append(f"{risk_icon} Merge Risk: {risk_level}")
    badges = " ".join(f"<code>{html.escape(b)}</code>" for b in badge_items)

    ai_bullets = s.get("ai_description") or ["Updates repository files as shown in the diff."]
    if isinstance(ai_bullets, str):
        ai_bullets = [ai_bullets]
    bullets_text = "\n".join(
        f"• {html.escape(b.lstrip('•-* ').strip())}" for b in ai_bullets
    )

    diagram = sanitize_mermaid(s.get("mermaid_diagram", ""))

    alternatives = s.get("alternatives") or []
    alt_blocks = []
    for idx, alt in enumerate(alternatives, 1):
        atitle = html.escape(alt.get("title") or f"Alternative {idx}")
        pros = [f"- ➕ {html.escape(p)}" for p in (alt.get("pros") or [])]
        cons = [f"- ➖ {html.escape(c)}" for c in (alt.get("cons") or [])]
        items = "\n".join(pros + cons) or "- ➕ Keeps existing implementation."
        alt_blocks.append(
            f"<details open>\n<summary><b>{idx}. {atitle}</b></summary>\n\n"
            f"<dl>\n<dd>\n\n{items}\n\n</dd>\n</dl>\n\n</details>"
        )
    alt_section = "\n\n".join(alt_blocks) if alt_blocks else (
        "<details open>\n<summary><b>1. Keep previous implementation without these changes</b></summary>\n\n"
        "<dl>\n<dd>\n\n- ➕ Zero diff risk.\n- ➖ Leaves the target issue unresolved.\n\n</dd>\n</dl>\n\n</details>"
    )
    recommendation = html.escape(
        s.get("recommendation")
        or "Proceed with this PR's targeted approach as it directly addresses the requirement with minimal blast radius."
    )

    # Group files changed
    file_meta = {f["filename"]: f for f in pr_files}
    total_add = sum(f.get("additions", 0) for f in pr_files)
    total_del = sum(f.get("deletions", 0) for f in pr_files)

    groups = {}
    seen_files = set()
    for item in s.get("files_summary") or []:
        fname = item.get("filename")
        if not fname or fname not in file_meta:
            continue
        seen_files.add(fname)
        grp = item.get("group") or "Other"
        groups.setdefault(grp, []).append((fname, item))

    for f in pr_files:
        fname = f["filename"]
        if fname not in seen_files:
            groups.setdefault("Other", []).append(
                (fname, {"title": f"Update {os.path.basename(fname)}", "bullets": [f"Modifies {fname}."]})
            )

    group_html = []
    for grp_name, entries in groups.items():
        g_add = sum(file_meta[fn].get("additions", 0) for fn, _ in entries)
        g_del = sum(file_meta[fn].get("deletions", 0) for fn, _ in entries)
        file_items_html = []
        for fn, info in entries:
            f_add = file_meta[fn].get("additions", 0)
            f_del = file_meta[fn].get("deletions", 0)
            ftitle = html.escape(info.get("title") or f"Update {os.path.basename(fn)}")
            raw_bullets = info.get("bullets") or [f"Updates {fn}."]
            if isinstance(raw_bullets, str):
                raw_bullets = [raw_bullets]
            fbullets = "\n".join(
                f"• {html.escape(b.lstrip('•-* ').strip())}"
                for b in raw_bullets
            )
            anchor = diff_anchor(fn)
            diff_url = f"https://github.com/{repo}/pull/{pr_number}/files#diff-{anchor}"
            base_fn = html.escape(os.path.basename(fn))
            file_items_html.append(
                f"<details>\n"
                f"<summary>{base_fn}<code>{ftitle}</code> <code>+{f_add}/-{f_del}</code></summary>\n\n"
                f"<br/>\n\n"
                f">{ftitle}\n>\n"
                f"><pre>\n>{fbullets}\n></pre>\n>\n"
                f"><a href='{diff_url}'>{html.escape(fn)}</a>\n\n"
                f"</details>"
            )
        joined_files = "\n\n".join(file_items_html)
        group_html.append(
            f"<details open>\n"
            f"<summary>{html.escape(grp_name)} ({len(entries)}) <code> +{g_add} / -{g_del} </code></summary>\n\n"
            f"<dl>\n<dd>\n\n{joined_files}\n\n</dd>\n</dl>\n\n</details>"
        )

    files_section = "\n\n".join(group_html)

    risk_block = ""
    if risk_level in ("Low", "Medium", "High"):
        br = html.escape(str(risk.get("blast_radius") or "Low"))
        cx = html.escape(str(risk.get("complexity") or "Low"))
        pd = html.escape(str(risk.get("potential_damage") or "Low"))
        rat = html.escape(str(risk.get("rationale") or ""))
        risk_block = (
            f"\n\n| Merge Risk | Blast Radius | Behavioral Complexity | Potential Damage |\n"
            f"|---|---|---|---|\n"
            f"| {risk_icon} **{risk_level}** | {br} | {cx} | {pd} |"
            + (f"\n\n> {rat}" if rat else "")
        )

    return f"""{SUMMARY_MARKER}
<h3><img src="{MUSE_CAT_URL}" width="28" align="absmiddle" alt="Gemini Muse"> PR Summary by Gemini Muse</h3>

{headline}

{badges}

<img src="{DIVIDER_URL}" height="10%" alt="Grey Divider">

<details open>
<summary>AI Description</summary>

<dl>
<dd>
<br/>

><pre>
>{bullets_text}
></pre>

</dd>
</dl>

</details>

<details open>
<summary>Diagram</summary>

<dl>
<dd>

<br/>

```mermaid
{diagram}
```

</dd>
</dl>

</details>

<details open>
<summary>High-Level Assessment</summary>

<dl>
<dd>

<br/>

>The following are alternative approaches to this PR:

{alt_section}

>**Recommendation:** {recommendation}{risk_block}

</dd>
</dl>

</details>

<details>
<summary> Files changed ({len(pr_files)}) <code> +{total_add} / -{total_del} </code> </summary>

<dl>
<dd>

<br/>

{files_section}

</dd>
</dl>

</details>
"""


def render_review_comment(repo, pr_number, head_sha, analysis):
    rev = analysis.get("review") or {}
    findings = rev.get("findings") or []
    if isinstance(findings, dict):
        findings = [findings]

    bugs = sum(1 for f in findings if "bug" in (f.get("category") or "").lower())
    rules = sum(1 for f in findings if "rule" in (f.get("category") or "").lower())
    gaps = sum(1 for f in findings if "gap" in (f.get("category") or "").lower() or "req" in (f.get("category") or "").lower())
    other = len(findings) - (bugs + rules + gaps)
    if other > 0:
        bugs += other

    pills = (
        f"<code>🐞 Bugs ({bugs})</code>  "
        f"<code>📘 Rule violations ({rules})</code>  "
        f"<code>📎 Requirement gaps ({gaps})</code>"
    )

    try:
        tip = TIPS[int(pr_number) % len(TIPS)]
    except (ValueError, TypeError):
        tip = TIPS[0]

    if not findings:
        body_core = f"""<img src="{MUSE_CAT_URL}" width="18%" alt="Gemini Muse Cat">

<h3>Great, no issues found!</h3>
Gemini Muse reviewed your code and found no material issues that require review"""
    else:
        sev_groups = {"High": [], "Medium": [], "Low": []}
        for f in findings:
            s = (f.get("severity") or "Medium").capitalize()
            if s not in sev_groups:
                s = "Medium"
            sev_groups[s].append(f)

        sev_badges = {
            "High": ('<img src="https://img.shields.io/badge/High-CE2C31?style=flat-square" height="20px" alt="Action required">', "🔴 High"),
            "Medium": ('<img src="https://img.shields.io/badge/Medium-E36209?style=flat-square" height="20px" alt="Remediation recommended">', "🟠 Medium"),
            "Low": ('<img src="https://img.shields.io/badge/Low-D4A72C?style=flat-square" height="20px" alt="Informational">', "🟡 Low"),
        }

        sections = []
        idx = 1
        for sev in ("High", "Medium", "Low"):
            badge_img, sev_pill = sev_badges[sev]
            group = sev_groups[sev]
            if not group:
                sections.append(f"{badge_img}\n\n_No findings for this group_\n")
                continue
            items_html = [badge_img]
            for f in group:
                title = html.escape(f.get("title") or "Code issue")
                fid = finding_id(f)
                cat = html.escape(f.get("category") or "🐞 Bug")
                aspect = html.escape(f.get("aspect") or "≡ Correctness")
                fpath = f.get("file") or "unknown"
                st = int(f.get("start_line") or 1)
                en = int(f.get("end_line") or st)
                desc = html.escape(f.get("description") or "")
                evid = html.escape(f.get("evidence") or "Identified during static analysis of the PR diff.")
                orig = f.get("original_code") or ""
                fixed = restore_first_line_indent(orig, f.get("fixed_code") or "")
                diff_block = build_diff_snippet(orig, fixed)

                anchor = diff_anchor(fpath)
                diff_link = f"https://github.com/{repo}/pull/{pr_number}/files#diff-{anchor}R{st}-R{en}"
                blob_link = f"https://github.com/{repo}/blob/{head_sha}/{fpath}#L{st}-L{en}"

                issue_sum = f.get("issue_summary") or f.get("description") or title
                rec_fix = f.get("recommended_fix") or "Apply the suggested diff above."

                agent_prompt = (
                    "The issue below was found during a code review. Follow the provided context and guidance below and implement a solution\n\n"
                    f"## Issue description\n{issue_sum}\n\n"
                    f"## Fix Focus Areas\n- {fpath}[{st}-{en}]\n\n"
                    f"## Recommended Fix\n{rec_fix}"
                )

                items_html.append(f"""<details open>
<summary>  {idx}.  {title} <code>{sev_pill}</code> <code>{cat}</code> <code>{aspect}</code> <code>#{fid}</code></summary>

<br/>

> <details open>
><summary>Description</summary>
><br/>
>
><pre>
>{desc}
></pre>
></details>

> <details open>
><summary>Code &amp; Fix Diff</summary>
><br/>
>
><code>[{html.escape(fpath)}[R{st}-{en}]]({diff_link})</code>
>
>```diff
>{diff_block}
>```
></details>

> <details>
><summary>Evidence</summary>
><br/>
>
><pre>
>{evid}
></pre>
>
> <code>[{html.escape(fpath)}\\[{st}-{en}\\]]({blob_link})</code>
></details>

> <details open>
><summary>Agent prompt</summary>
><br/>
>
>```
>{agent_prompt}
>```
> <code>ⓘ Copy this prompt and use it to remediate the issue with your preferred AI generation tools</code>
></details>

<hr/>
</details>""")
                idx += 1
            sections.append("\n\n".join(items_html))

        signoff_box = (
            f"### 🚀 One-button resolve\n\n"
            f"- [ ] <!-- muse-sign-off --> **Resolve all — commit every fix** — "
            f"One tick (or comment `/sign-off`; or `/dismiss <id> false_positive` to permanently dismiss a finding) applies the {len(findings)} fix(es) above, runs verification, commits to this PR branch, and auto-merge re-evaluates when green. Side-by-side diffs are in the Fixer comment below.\n\n"
            f"<a href=\"https://github.com/{repo}/pull/{pr_number}#issuecomment-new\">"
            f"<img src=\"https://img.shields.io/badge/✍️_Sign--Off_%26_Commit_Fixes-2ea44f?style=for-the-badge&logo=github\" alt=\"Sign-Off & Commit Fixes\"></a> "
            f"<a href=\"https://github.com/{repo}/actions\">"
            f"<img src=\"https://img.shields.io/badge/⚡_Run_Auto--Fixer-4285F4?style=for-the-badge&logo=google-gemini&logoColor=white\" alt=\"Run Auto-Fixer\"></a>"
        )
        body_core = "\n\n<br/>\n\n".join(sections) + "\n\n<br/>\n\n" + signoff_box

    return f"""{REVIEW_MARKER}
<h3><img src="{MUSE_CAT_URL}" width="28" align="absmiddle" alt="Gemini Muse"> Code Review by Gemini Muse</h3>

{pills}

<img src="{DIVIDER_URL}" height="10%" alt="Grey Divider">

<br/>

{body_core}

<img src="{DIVIDER_URL}" height="10%" alt="Grey Divider">

<!-- qodo-daily-tip:start -->
<details>
<summary><strong>Tip of the day</strong></summary>

<br/>

<pre>{tip}</pre>

</details>

<img src="{DIVIDER_URL}" height="10%" alt="Grey Divider">
<!-- qodo-daily-tip:end -->

<!-- https://github.com/{repo}/commit/{head_sha} -->

<a href="https://github.com/JWEB0689/pr-agent-settings"><img src="{MUSE_LOGO_URL}" width="170" alt="Gemini Muse Logo"></a>
"""


def finding_id(f):
    raw = f"{f.get('file')}:{f.get('start_line') or 0}-{f.get('end_line') or 0}:{f.get('title') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]


def render_fixer_comment(repo, pr_number, findings):
    if not findings:
        return f"""{FIXER_MARKER}
### <img src="{MUSE_CAT_URL}" width="24" align="absmiddle" alt="Muse"> Gemini Muse Fixer

No findings are available for this PR yet. Findings appear here once Gemini Muse identifies actionable fixes.
"""

    fix_payload = []
    sections = []
    for f in findings:
        fpath = f.get("file")
        st = int(f.get("start_line") or 0)
        en = int(f.get("end_line") or st)
        orig = f.get("original_code") or ""
        fixed = restore_first_line_indent(orig, f.get("fixed_code") or "")
        if fpath and fixed:
            fid = finding_id(f)
            title = f.get("title") or "Apply review fix"
            diff = build_diff_snippet(orig, fixed)
            fix_payload.append({
                "path": fpath,
                "start": st,
                "end": en,
                "original": orig,
                "code": fixed,
                "title": title,
                "id": fid,
            })
            sections.append(
                f"<details open>\n"
                f"<summary><b>Fix {len(sections) + 1}: {html.escape(title)}</b> — <code>{html.escape(fpath)} lines {st}-{en}</code></summary>\n\n"
                f"{side_by_side_diff(orig, fixed)}\n\n"
                f"<details><summary>Unified diff</summary>\n\n"
                f"```diff\n{diff}\n```\n\n"
                f"</details>\n"
                f"</details>\n\n"
                f"- [ ] <!-- muse-fix:{fid} --> ✅ **Apply this fix** — commit just this change to the PR branch\n"
                f"- [ ] <!-- muse-resolve:{fid} --> 🗑️ **Resolve / dismiss** — close this finding without applying it\n"
            )

    encoded_fixes = base64.b64encode(json.dumps(fix_payload).encode("utf-8")).decode("ascii")
    per_fix = "\n".join(sections) if sections else "# See review findings above"

    return f"""{FIXER_MARKER}
<!-- muse-fixes-b64:{encoded_fixes} -->
### <img src="{MUSE_CAT_URL}" width="24" align="absmiddle" alt="Muse"> Gemini Muse Fixer

✅ Committed (0) · 🔧 Ready to Fix ({len(fix_payload)})

### 🚀 One-button resolve

- [ ] <!-- muse-sign-off --> **Resolve all — commit every fix below** — one tick applies all {len(fix_payload)} fix(es), runs verification, commits to this PR branch, and auto-merge re-evaluates when checks go green. (Or comment `/sign-off`.)

Each fix below shows a side-by-side Before/After diff. Tick **Apply this fix** to commit just that one, or **Resolve / dismiss** to close the finding without applying it.

{per_fix}
"""

def upsert_comment(repo, pr_number, marker, body, existing_comments):
    for c in existing_comments:
        cbody = c.get("body") or ""
        if marker in cbody:
            cid = c["id"]
            gh_api(f"/repos/{repo}/issues/comments/{cid}", method="PATCH", payload={"body": body})
            print(f"Updated existing comment {cid} ({marker})")
            return cid
    res = gh_api(f"/repos/{repo}/issues/{pr_number}/comments", method="POST", payload={"body": body})
    cid = (res or {}).get("id")
    print(f"Created new comment {cid} ({marker})")
    return cid


def cleanup_legacy_pr_agent_comments(repo, existing_comments):
    """Remove plain old-style PR-Agent comments so only Qodo-style comments remain."""
    legacy_markers = (
        "<!-- pr-agent:review:full -->",
        "<!-- pr-agent:improve:no-suggestions -->",
        "<!-- pr-agent:improve:summary -->",
        "Failed to generate code suggestions for PR",
    )
    for c in existing_comments:
        cbody = c.get("body") or ""
        author = (c.get("user") or {}).get("login") or ""
        if "github-actions" in author and (
            any(m in cbody for m in legacy_markers)
            or cbody.startswith("**[Persistent review](")
            or cbody.startswith("**[PR Description](")
        ):
            cid = c["id"]
            gh_api(f"/repos/{repo}/issues/comments/{cid}", method="DELETE")
            print(f"Removed legacy PR-Agent comment {cid}")


def post_inline_suggestions(repo, pr_number, head_sha, findings, pr_files):
    """Post inline GitHub ```suggestion comments for findings on changed lines."""
    if not findings or not head_sha:
        return
    valid_files = {f["filename"] for f in pr_files}
    comments = []
    for f in findings:
        fpath = f.get("file")
        fixed = f.get("fixed_code")
        if not fpath or fpath not in valid_files or fixed is None:
            continue
        fixed = restore_first_line_indent(f.get("original_code") or "", fixed)
        try:
            st = int(f.get("start_line") or 0)
            en = int(f.get("end_line") or st)
        except (TypeError, ValueError):
            continue
        if st <= 0 or en < st:
            continue
        title = f.get("title") or "Suggested Fix"
        desc = f.get("description") or ""
        c_item = {
            "path": fpath,
            "line": en,
            "side": "RIGHT",
            "body": f"**{title}** ({f.get('severity', 'Medium')})\n\n{desc}\n\n```suggestion\n{fixed.rstrip()}\n```",
        }
        if st < en:
            c_item["start_line"] = st
            c_item["start_side"] = "RIGHT"
        comments.append(c_item)

    if not comments:
        return
    payload = {
        "commit_id": head_sha,
        "event": "COMMENT",
        "comments": comments[:10],
    }
    gh_api(f"/repos/{repo}/pulls/{pr_number}/reviews", method="POST", payload=payload)


REVIEW_PROMPT_SCHEMA = """You are Qodo / Gemini Muse, an elite AI code reviewer. Analyze the pull request below and return ONLY a valid JSON object matching this exact schema.
Review like a lazy senior dev: do not flag pure style, formatting, or speculative "could be more generic" concerns. Prefer fixes that reuse what the codebase, standard library, or platform already provides — no new dependencies or abstractions. Each finding's fixed_code must be the smallest snippet that fixes the issue, never a whole function or file when a few lines suffice. Fewer, real findings beat many marginal ones.
{
  "summary": {
    "headline": "Concise 1-line imperative summary of the PR (e.g. 'Restore ARM64 APK builds with Tailwind v3 compatibility')",
    "pr_types": ["🐞 Bug fix", "⚙️ Configuration changes"],
    "effort": "🕐 10-20 Minutes",
    "merge_risk": {
      "level": "Low | Medium | High",
      "blast_radius": "Low | Medium | High",
      "complexity": "Low | Medium | High",
      "potential_damage": "Low | Medium | High",
      "rationale": "1-sentence explanation of the merge risk score."
    },
    "ai_description": [
      "First key accomplishment bullet",
      "Second key accomplishment bullet"
    ],
    "mermaid_diagram": "graph TD\\n  A[\\"Step 1\\"] --> B[\\"Step 2\\"]",
    "alternatives": [
      {
        "title": "Alternative approach title",
        "pros": ["Advantage of the alternative"],
        "cons": ["Tradeoff or downside of the alternative"]
      }
    ],
    "recommendation": "Clear recommendation explaining why this PR's approach or an alternative should be preferred.",
    "files_summary": [
      {
        "filename": "exact/path/from/diff",
        "group": "Bug fix | Enhancement | Configuration | Other",
        "title": "Short imperative summary of changes in this file",
        "bullets": ["Detailed sentence describing what changed in this file and why."]
      }
    ]
  },
  "review": {
    "findings": [
      {
        "title": "Short 4-7 word finding title",
        "severity": "High | Medium | Low",
        "category": "🐞 Bug | 📘 Rule violation | 📎 Requirement gap",
        "aspect": "≡ Correctness | ⛨ Security | ☼ Reliability | ⚡ Performance",
        "file": "exact/path/from/diff",
        "start_line": 10,
        "end_line": 12,
        "description": "Clear explanation of the bug, security flaw, or requirement gap.",
        "evidence": "Concrete evidence from the diff and surrounding file context.",
        "original_code": "exact original lines 10-12 from the new file",
        "fixed_code": "exact replacement lines that fix the issue",
        "issue_summary": "1-2 sentence summary of the problem for an AI coding agent.",
        "recommended_fix": "Specific instructions on how to remediate the issue."
      }
    ]
  }
}

Rules:
1. If the PR is clean and has no material bugs, security issues, or broken logic, return `"findings": []`. Do NOT invent nitpicks.
2. In `mermaid_diagram`, ALWAYS quote node labels like `NodeId["Label text"]` so parentheses or slashes never break Mermaid parsing. Use `graph TD`.
3. For every finding, `start_line` and `end_line` must be 1-based line numbers in the NEW version of `file`, `original_code` must match those lines, and `fixed_code` must be the exact drop-in fix.
4. If repository rules (`.muse/rules.md`, `CLAUDE.md`, `AGENTS.md`, `.pr_agent.toml`) are provided, enforce them and cite the exact rule when flagging a `📘 Rule violation`.
5. If linked GitHub Issue acceptance criteria are provided, verify the diff satisfies them and flag missing requirements as `📎 Requirement gap`.
"""


STATE_RE = re.compile(r"<!-- muse-state-b64:([A-Za-z0-9+/=]+) -->")
DOCS_ONLY = (".md", ".txt", ".rst", ".adoc")


def load_state(existing_comments):
    for c in existing_comments or []:
        m = STATE_RE.search(c.get("body") or "")
        if m:
            try:
                return json.loads(base64.b64decode(m.group(1)).decode("utf-8"))
            except Exception:
                return None
    return None


LINKED_ISSUE_RE = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)\b"
)
RISK_LABEL_COLORS = {
    "Low": "0e8a16",
    "Medium": "fbca04",
    "High": "d93f0b",
}
LIGHT_MODEL = "gemini-2.5-flash"
RULE_FILES = (".muse/rules.md", "CLAUDE.md", "AGENTS.md", ".pr_agent.toml")
SYMBOL_DEF_RE = re.compile(
    r"^\+\s*(?:export\s+)?(?:async\s+)?(?:def|class|function|fn|func)\s+([A-Za-z_][A-Za-z0-9_]{2,})"
)


def extract_linked_issue_numbers(pr_title, pr_body, limit=3):
    seen, nums = set(), []
    for m in LINKED_ISSUE_RE.finditer(f"{pr_title or ''}\n{pr_body or ''}"):
        n = m.group(1)
        if n not in seen:
            seen.add(n)
            nums.append(n)
            if len(nums) >= limit:
                break
    return nums


def fetch_linked_issues(repo, pr_title, pr_body):
    nums = extract_linked_issue_numbers(pr_title, pr_body)
    blocks = []
    for n in nums:
        issue = gh_api(f"/repos/{repo}/issues/{n}")
        if issue and not issue.get("pull_request"):
            title = issue.get("title") or ""
            body = (issue.get("body") or "")[:2000]
            blocks.append(f"### Linked Issue #{n}: {title}\n{body}")
    return "\n\n".join(blocks)


def load_repo_instructions(repo=None, local_only=False):
    chunks = []
    for fname in RULE_FILES:
        content = ""
        if os.path.isfile(fname):
            try:
                with open(fname, "r", encoding="utf-8", errors="ignore") as fh:
                    content = fh.read()[:3000]
            except Exception:
                content = ""
        elif not local_only and repo:
            try:
                doc = gh_api(f"/repos/{repo}/contents/{fname}")
                if doc and doc.get("content"):
                    content = base64.b64decode(doc["content"]).decode("utf-8", "ignore")[:3000]
            except Exception:
                content = ""
        if content.strip():
            chunks.append(
                f"--- {fname} (repository rules/instructions; enforce and cite where relevant) ---\n{content}"
            )
    return "\n\n".join(chunks)


def gather_caller_context(review_files, max_chars=4000):
    """Lightweight codebase-wide caller lookup via local git grep (zero external index)."""
    changed_paths = {f.get("filename") for f in review_files if f.get("filename")}
    symbols = []
    for f in review_files[:15]:
        for ln in (f.get("patch") or "").splitlines():
            m = SYMBOL_DEF_RE.match(ln)
            if m and m.group(1) not in symbols:
                symbols.append(m.group(1))
    if not symbols:
        return ""
    lines_out = []
    total = 0
    for sym in symbols[:8]:
        try:
            proc = subprocess.run(
                ["git", "grep", "-n", "-F", sym],
                capture_output=True, text=True, timeout=5, check=False,
            )
            if proc.returncode != 0:
                continue
            hits = []
            for row in proc.stdout.splitlines():
                path = row.split(":", 1)[0]
                if path in changed_paths:
                    continue
                hits.append(row[:200])
                if len(hits) >= 4:
                    break
            if hits:
                block = f"Callers of `{sym}`:\n" + "\n".join(f"  {h}" for h in hits)
                if total + len(block) > max_chars:
                    break
                lines_out.append(block)
                total += len(block)
        except Exception:
            continue
    return "\n".join(lines_out)


def select_review_model(requested_model, review_files):
    """Review Effort Mode: route tiny/docs-only diffs to fast model when effort=auto."""
    effort_mode = (os.environ.get("GEMINI_REVIEW_EFFORT") or "auto").strip().lower()
    if effort_mode == "full" or requested_model != DEFAULT_MODEL:
        return requested_model
    if not review_files:
        return requested_model
    total_changes = sum((f.get("additions", 0) + f.get("deletions", 0)) for f in review_files)
    all_docs = all((f.get("filename") or "").lower().endswith(DOCS_ONLY) for f in review_files)
    sensitive = any(
        any(tok in (f.get("filename") or "").lower() for tok in ("auth", "sec", "crypt", "token", "workflow", "secret"))
        for f in review_files
    )
    if (all_docs or total_changes <= 30) and not sensitive and len(review_files) <= 3:
        return LIGHT_MODEL
    return requested_model


def sync_risk_label(repo, pr_number, risk_level):
    """Apply Merge Risk: Low|Medium|High label and clear stale risk labels."""
    level = (risk_level or "").strip().capitalize()
    if level not in RISK_LABEL_COLORS:
        return
    target = f"Merge Risk: {level}"
    try:
        existing = gh_api(f"/repos/{repo}/labels?per_page=100") or []
        names = {l.get("name") for l in existing if isinstance(l, dict)}
        if target not in names:
            gh_api(
                f"/repos/{repo}/labels",
                method="POST",
                payload={
                    "name": target,
                    "color": RISK_LABEL_COLORS[level],
                    "description": f"Gemini Muse estimated merge risk: {level}",
                },
            )
        issue = gh_api(f"/repos/{repo}/issues/{pr_number}") or {}
        cur_labels = [l.get("name") for l in (issue.get("labels") or []) if isinstance(l, dict)]
        for old in cur_labels:
            if old and old.startswith("Merge Risk:") and old != target:
                gh_api(
                    f"/repos/{repo}/issues/{pr_number}/labels/{urllib.parse.quote(old, safe='')}",
                    method="DELETE",
                )
        if target not in cur_labels:
            gh_api(
                f"/repos/{repo}/issues/{pr_number}/labels",
                method="POST",
                payload={"labels": [target]},
            )
    except Exception as exc:
        print(f"Risk label sync skipped: {exc}", file=sys.stderr)


def merge_findings(previous, new, delta_files, dismissed_ids=None):
    """Carry untouched findings, resolve ones whose code changed away, suppress dismissed, add new."""
    dismissed_ids = set(dismissed_ids or ())
    active, resolved = [], []
    new_ids = {finding_id(f) for f in new}
    for f in previous or []:
        fid = finding_id(f)
        if fid in dismissed_ids or fid in new_ids:
            continue
        path = f.get("file") or ""
        orig = (f.get("original_code") or "").strip()
        if path in delta_files and orig:
            try:
                current = open(path, encoding="utf-8", errors="ignore").read()
            except Exception:
                current = ""
            if orig not in current:
                resolved.append(f)
                continue
        active.append(f)
    seen = {finding_id(f) for f in active} | dismissed_ids
    for f in new:
        fid = finding_id(f)
        if fid not in seen:
            active.append(f)
            seen.add(fid)
    return active, resolved


def run_review(repo, pr_number, api_key, model=DEFAULT_MODEL):
    pr = gh_api(f"/repos/{repo}/pulls/{pr_number}")
    if not pr:
        print(f"Could not fetch PR #{pr_number} in {repo}", file=sys.stderr)
        return False

    head_sha = ((pr.get("head") or {}).get("sha")) or ""
    pr_title = pr.get("title") or ""
    pr_body = (pr.get("body") or "")[:3000]
    pr_files = gh_api(f"/repos/{repo}/pulls/{pr_number}/files") or []

    existing_comments = gh_api(f"/repos/{repo}/issues/{pr_number}/comments") or []
    state = load_state(existing_comments)
    incremental = (os.environ.get("REVIEW_MODE") == "incremental"
                   or "-i" in (os.environ.get("COMMENT_BODY") or "").split())
    delta_files, mode = set(), "full"
    review_files = pr_files
    if incremental and state and state.get("sha") and state["sha"] != head_sha:
        cmp_ = gh_api(f"/repos/{repo}/compare/{state['sha']}...{head_sha}") or {}
        commits = cmp_.get("commits") or []
        if commits and all((c.get("author") or {}).get("login", "").endswith("[bot]")
                           or "sign-off" in ((c.get("commit") or {}).get("message") or "").lower()
                           for c in commits):
            print("Incremental: only bot/sign-off commits since last review — skipping.")
            return True
        delta = cmp_.get("files") or []
        if delta and all((f.get("filename") or "").lower().endswith(DOCS_ONLY) for f in delta):
            print("Incremental: docs-only delta — skipping.")
            return True
        if delta and len(delta) <= 30:
            mode = "incremental"
            review_files = delta
            delta_files = {f.get("filename") for f in delta}
            print(f"Incremental review: {len(delta)} file(s) since {state['sha'][:7]}")
    elif incremental and state and state.get("sha") == head_sha:
        print("Incremental: head unchanged since last review — skipping.")
        return True

    diff_parts = []
    for f in review_files[:20]:
        fn = f.get("filename")
        patch = (f.get("patch") or "")[:4000]
        diff_parts.append(
            f"=== FILE: {fn} (+{f.get('additions', 0)}/-{f.get('deletions', 0)}) ===\n{patch}"
        )
    diff_context = "\n\n".join(diff_parts)[:30000]

    file_contexts = {}
    for f in review_files[:8]:
        fn = f.get("filename")
        if fn and os.path.isfile(fn) and os.path.getsize(fn) < 60000:
            try:
                with open(fn, "r", encoding="utf-8", errors="ignore") as fh:
                    numbered = "\n".join(
                        f"{i}: {line}" for i, line in enumerate(fh.read().splitlines(), 1)
                    )
                    file_contexts[fn] = numbered[:12000]
            except Exception:
                pass

    instructions = load_repo_instructions(repo=repo, local_only=False)
    linked_issues = fetch_linked_issues(repo, pr_title, pr_body)
    caller_context = gather_caller_context(review_files)
    effective_model = select_review_model(model, review_files)

    prompt = (
        f"{REVIEW_PROMPT_SCHEMA}\n{instructions}\n\n"
        f"PR TITLE: {pr_title}\n"
        f"PR DESCRIPTION:\n{pr_body}\n\n"
    )
    if linked_issues:
        prompt += f"--- LINKED ISSUES / ACCEPTANCE CRITERIA ---\n{linked_issues}\n--- END LINKED ISSUES ---\n\n"
    prompt += f"--- CHANGED FILES DIFF ---\n{diff_context}\n--- END DIFF ---\n"
    if caller_context:
        prompt += f"\n--- CROSS-FILE CALLER CONTEXT (git grep) ---\n{caller_context}\n"
    if file_contexts:
        prompt += f"\n--- NUMBERED FILE CONTENTS (NEW VERSION) ---\n{json.dumps(file_contexts, indent=2)}\n"

    print(f"==> Querying Gemini ({effective_model}) for Qodo-style PR Summary & Code Review...")
    analysis = call_gemini(api_key, effective_model, prompt)
    if not analysis or not isinstance(analysis, dict):
        print("Gemini failed to return valid analysis JSON.", file=sys.stderr)
        return False

    cleanup_legacy_pr_agent_comments(repo, existing_comments)

    dismissed = (state or {}).get("dismissed") or []
    dismissed_ids = {d.get("id") for d in dismissed if isinstance(d, dict) and d.get("id")}
    new_findings = (analysis.get("review") or {}).get("findings") or []
    if mode == "incremental" and state:
        findings, resolved = merge_findings(
            state.get("findings") or [], new_findings, delta_files, dismissed_ids=dismissed_ids
        )
    else:
        findings = [f for f in new_findings if finding_id(f) not in dismissed_ids]
        resolved = []
    analysis.setdefault("review", {})["findings"] = findings

    import datetime
    history = (state or {}).get("history") or []
    history = (history + [f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d %H:%M} UTC · "
                           f"`{head_sha[:7]}` · {mode} · {len(findings)} active"
                           + (f", {len(resolved)} resolved" if resolved else "")
                           + (f", {len(dismissed)} dismissed" if dismissed else "")])[-10:]
    new_state = {"sha": head_sha, "findings": findings, "dismissed": dismissed, "history": history}
    state_b64 = base64.b64encode(json.dumps(new_state).encode("utf-8")).decode("ascii")

    summary_md = render_summary_comment(repo, pr_number, pr_files, analysis)
    review_md = render_review_comment(repo, pr_number, head_sha, analysis)
    if resolved:
        review_md += "\n\n#### ✅ Resolved since last review\n" + "\n".join(
            f"- ~~{f.get('title') or 'finding'}~~ (`{f.get('file')}`)" for f in resolved)
    if dismissed:
        review_md += "\n\n#### 🙈 Dismissed findings\n" + "\n".join(
            f"- ~~{d.get('title') or d.get('id')}~~ (`{d.get('id')}`, {d.get('reason', 'dismissed')})"
            for d in dismissed
        )
    if len(history) > 1:
        review_md += ("\n\n<details><summary>Previous reviews</summary>\n\n"
                      + "\n".join(f"- {h}" for h in history[:-1]) + "\n</details>")
    review_md += f"\n\n<!-- muse-state-b64:{state_b64} -->"
    fixer_md = render_fixer_comment(repo, pr_number, findings)

    upsert_comment(repo, pr_number, SUMMARY_MARKER, summary_md, existing_comments)
    upsert_comment(repo, pr_number, REVIEW_MARKER, review_md, existing_comments)
    upsert_comment(repo, pr_number, FIXER_MARKER, fixer_md, existing_comments)

    risk_level = ((analysis.get("summary") or {}).get("merge_risk") or {}).get("level")
    if risk_level:
        sync_risk_label(repo, pr_number, risk_level)

    if findings:
        post_inline_suggestions(repo, pr_number, head_sha, findings, pr_files)

    return True


def run_local_review(base_ref, api_key, model=DEFAULT_MODEL):
    """Run Gemini Muse review locally against git diff (CLI / MCP pre-PR mode)."""
    diff_cmd = ["git", "diff", base_ref] if base_ref else ["git", "diff", "HEAD"]
    diff_proc = subprocess.run(diff_cmd, capture_output=True, text=True, check=False)
    diff_text = diff_proc.stdout
    if not diff_text.strip() and not base_ref:
        diff_proc = subprocess.run(["git", "diff", "--cached"], capture_output=True, text=True, check=False)
        diff_text = diff_proc.stdout
    if not diff_text.strip():
        print("No local git diff found to review.")
        return True

    names_cmd = (["git", "diff", "--name-only", base_ref] if base_ref else ["git", "diff", "--name-only", "HEAD"])
    names = [n.strip() for n in subprocess.run(names_cmd, capture_output=True, text=True, check=False).stdout.splitlines() if n.strip()]
    review_files = [{"filename": n, "patch": diff_text[:4000], "additions": diff_text.count("\n+"), "deletions": diff_text.count("\n-")} for n in names]

    instructions = load_repo_instructions(local_only=True)
    caller_context = gather_caller_context(review_files)
    effective_model = select_review_model(model, review_files)

    prompt = (
        f"{REVIEW_PROMPT_SCHEMA}\n{instructions}\n\n"
        f"LOCAL PRE-PR DIFF ({base_ref or 'working tree'}):\n"
        f"--- CHANGED FILES DIFF ---\n{diff_text[:30000]}\n--- END DIFF ---\n"
    )
    if caller_context:
        prompt += f"\n--- CROSS-FILE CALLER CONTEXT (git grep) ---\n{caller_context}\n"

    analysis = call_gemini(api_key, effective_model, prompt)
    if not analysis or not isinstance(analysis, dict):
        print("Gemini failed to return valid analysis JSON.", file=sys.stderr)
        return False

    s = analysis.get("summary") or {}
    risk = s.get("merge_risk") or {}
    findings = (analysis.get("review") or {}).get("findings") or []
    print(f"# Gemini Muse Local Review ({effective_model})\n")
    print(f"**Summary:** {s.get('headline') or 'Local changes'}")
    if risk.get("level"):
        print(f"**Merge Risk:** {risk.get('level')} (Blast: {risk.get('blast_radius', '?')}, Complexity: {risk.get('complexity', '?')}, Damage: {risk.get('potential_damage', '?')})")
    if not findings:
        print("\n✅ Great, no material issues found!")
        return True
    print(f"\n## Findings ({len(findings)})\n")
    for idx, f in enumerate(findings, 1):
        print(f"### {idx}. [{f.get('severity', 'Medium')}] {f.get('title', 'Issue')} (`{f.get('file')}:{f.get('start_line')}` · `#{finding_id(f)}`)")
        print(f"{f.get('description', '')}\n")
        if f.get("original_code") or f.get("fixed_code"):
            print("```diff")
            print(build_diff_snippet(f.get("original_code", ""), f.get("fixed_code", "")))
            print("```\n")
    return True


def _self_test():
    sample_files = [
        {"filename": "package.json", "additions": 1, "deletions": 1},
        {"filename": "package-lock.json", "additions": 561, "deletions": 46},
    ]
    sample_analysis = {
        "summary": {
            "headline": "Restore ARM64 APK builds with Tailwind v3 compatibility",
            "pr_types": ["🐞 Bug fix", "⚙️ Configuration changes"],
            "effort": "🕐 10-20 Minutes",
            "merge_risk": {
                "level": "Low",
                "blast_radius": "Low",
                "complexity": "Low",
                "potential_damage": "Low",
                "rationale": "Single dependency version pin with isolated impact.",
            },
            "ai_description": [
                "Restore compatibility between Tailwind and the existing PostCSS configuration to unblock the ARM64 APK build.",
                "Update the lockfile so CI installs a compatible Tailwind v3 dependency graph.",
            ],
            "mermaid_diagram": 'graph TD\n  A["package.json"] --> B["Tailwind v3"] --> C["ARM64 APK Build"]',
            "alternatives": [
                {
                    "title": "Migrate the styling pipeline to Tailwind v4",
                    "pros": ["Retains the newer Tailwind major version."],
                    "cons": ["Requires coordinated PostCSS, CSS, and theme changes."],
                }
            ],
            "recommendation": "Use the PR's Tailwind v3 alignment for this targeted build fix.",
            "files_summary": [
                {
                    "filename": "package.json",
                    "group": "Bug fix",
                    "title": "Set Tailwind's supported major version to v3",
                    "bullets": ["Changes the Tailwind devDependency range from ^4.3.3 to ^3.4.17."],
                }
            ],
        },
        "review": {
            "findings": [
                {
                    "title": "Unquoted version variable in shell step",
                    "severity": "High",
                    "category": "🐞 Bug",
                    "aspect": "⛨ Security",
                    "file": "package.json",
                    "start_line": 12,
                    "end_line": 12,
                    "description": "Direct interpolation allows shell expansion.",
                    "evidence": "Line 12 interpolates input directly.",
                    "original_code": '  "tailwindcss": "^4.3.3"',
                    "fixed_code": '  "tailwindcss": "^3.4.17"',
                    "issue_summary": "Tailwind v4 breaks PostCSS build.",
                    "recommended_fix": "Pin tailwindcss to ^3.4.17.",
                }
            ]
        },
    }
    s_md = render_summary_comment("JWEB0689/KernelForge-App", 67, sample_files, sample_analysis)
    r_md = render_review_comment("JWEB0689/KernelForge-App", 67, "deadbeef", sample_analysis)
    f_md = render_fixer_comment("JWEB0689/KernelForge-App", 67, sample_analysis["review"]["findings"])
    assert "PR Summary by Gemini Muse" in s_md
    assert "```mermaid" in s_md
    assert "High-Level Assessment" in s_md
    assert "Code Review by Gemini Muse" in r_md
    assert "Agent prompt" in r_md
    assert "```diff" in r_md
    assert "muse-sign-off" in r_md
    assert "muse-fixes-b64:" in f_md
    assert "One-button resolve" in f_md and "Resolve all" in f_md
    assert "❌ Before" in f_md and "✅ After" in f_md
    assert f_md.index("muse-sign-off") < f_md.index("Fix 1:")
    assert "Merge Risk: Low" in s_md
    assert "Blast Radius" in s_md
    assert extract_linked_issue_numbers("Fixes #12", "Closes #34 and resolves #12") == ["12", "34"]
    assert select_review_model(DEFAULT_MODEL, [{"filename": "README.md", "additions": 5, "deletions": 2}]) == LIGHT_MODEL
    assert select_review_model(DEFAULT_MODEL, [{"filename": "auth/token.py", "additions": 5, "deletions": 2}]) == DEFAULT_MODEL
    f0 = sample_analysis["review"]["findings"][0]
    act, _ = merge_findings([f0], [f0], set(), dismissed_ids={finding_id(f0)})
    assert act == [], "dismissed finding should be suppressed"
    print("Self-test passed!")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        _self_test()
        sys.exit(0)
    if "--local" in sys.argv:
        api_key = os.environ.get("GEMINI_API_KEY")
        if not api_key:
            print("Usage: GEMINI_API_KEY=... python3 scripts/qodo_review.py --local [base_ref]", file=sys.stderr)
            sys.exit(1)
        idx = sys.argv.index("--local")
        base_ref = sys.argv[idx + 1] if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith("-") else ""
        model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
        sys.exit(0 if run_local_review(base_ref, api_key, model) else 1)
    api_key = os.environ.get("GEMINI_API_KEY")
    repo = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY")
    pr_number = os.environ.get("PR_NUMBER")
    model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    if not (api_key and repo and pr_number):
        print("Usage: requires GEMINI_API_KEY, REPO, and PR_NUMBER env vars.", file=sys.stderr)
        sys.exit(1)
    ok = run_review(repo, pr_number, api_key, model)
    sys.exit(0 if ok else 1)
