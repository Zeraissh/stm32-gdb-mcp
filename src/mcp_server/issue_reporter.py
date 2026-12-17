"""File GitHub issues for MCP problems, straight from the failing session.

Lets an agent self-report a problem with one call: this bundles the session
journal, metrics, and MCP version into a structured issue and files it via the
``gh`` CLI — so the report is complete and goes to the right repo regardless of
which agent/IDE is in use (no dependency on a separate GitHub MCP). In-session
deduplication (see server.report_issue) keeps a retry loop from spamming issues.
"""

import hashlib
import os
import subprocess

DEFAULT_REPO = "Zeraissh/stm32-gdb-mcp"


def issue_fingerprint(title: str) -> str:
    return hashlib.sha1((title or "").strip().lower().encode("utf-8")).hexdigest()[:12]


def build_issue_body(description=None, env=None, version=None, journal=None, metrics=None) -> str:
    lines = [
        "## What the agent was doing",
        description or "(not provided)",
        "",
        "## Environment",
        env or "(not provided)",
        "",
        "## MCP version",
        version or "unknown",
    ]
    if metrics:
        totals = metrics.get("totals", {})
        lines += ["", "## Session metrics",
                  f"calls={totals.get('calls')} ok={totals.get('ok')} failed={totals.get('failed')}"]
    if journal:
        lines += ["", "## Recent journal"]
        for e in journal:
            status = "ok" if e.get("ok") else f"ERR:{e.get('error')}"
            lines.append(f"- #{e.get('seq')} {e.get('tool')} -> {status} {e.get('summary') or ''}".rstrip())
    lines += ["", "---", "_Filed automatically by the stm32-gdb-mcp report_issue tool._"]
    return "\n".join(lines)


def file_issue(repo: str, title: str, body: str, runner=None, timeout: int = 20) -> dict:
    """File a GitHub issue via the gh CLI. Returns {ok, url} or {ok:False, error, body}.

    Forces gh to run NON-INTERACTIVELY so it can never hang waiting for a prompt
    (auth, template choice, credential dialog) — it fails fast instead, and the
    prepared body is returned so the caller can file it another way.
    """
    runner = runner or subprocess.run
    cmd = ["gh", "issue", "create", "--repo", repo, "--title", title, "--body-file", "-"]
    env = dict(os.environ)
    env["GH_PROMPT_DISABLED"] = "1"      # never open an interactive prompt
    env["GH_NO_UPDATE_NOTIFIER"] = "1"
    try:
        proc = runner(cmd, input=body, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        return {"ok": False, "error": "gh CLI not found — install/auth GitHub CLI or file manually.", "body": body}
    except subprocess.TimeoutExpired:
        return {"ok": False,
                "error": f"gh timed out after {timeout}s (is it authenticated? run 'gh auth login').",
                "body": body}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "body": body}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or "gh issue create failed").strip(), "body": body}
    return {"ok": True, "url": (proc.stdout or "").strip()}


def save_local_issue(
    title: str,
    body: str,
    issues_dir: str | os.PathLike[str] | None = None,
    tags: list[str] | None = None,
) -> dict:
    """Save a sanitized Markdown issue note locally without requiring gh CLI or network."""
    import re
    from datetime import datetime, timezone
    from pathlib import Path

    from .flight_recorder import default_log_dir, sanitize_text

    target_dir = Path(issues_dir).expanduser().resolve() if issues_dir else (default_log_dir() / "issues")
    target_dir.mkdir(parents=True, exist_ok=True)

    fp = issue_fingerprint(title)
    now = datetime.now(timezone.utc)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (title or "issue").strip().lower()).strip("-")[:40] or "issue"
    filename = f"{now.strftime('%Y%m%d-%H%M%S')}-{slug}-{fp}.md"
    path = target_dir / filename

    clean_title = sanitize_text(title).strip() or "Untitled issue"
    clean_body = sanitize_text(body)
    clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]

    header = [
        f"# {clean_title}",
        "",
        f"- **Recorded at (UTC)**: {now.isoformat()}",
        f"- **Fingerprint**: `{fp}`",
    ]
    if clean_tags:
        header.append(f"- **Tags**: {', '.join(clean_tags)}")
    header += ["", clean_body, ""]

    path.write_text("\n".join(header), encoding="utf-8")
    return {"ok": True, "path": str(path), "fingerprint": fp}


def list_local_issues(issues_dir: str | os.PathLike[str] | None = None, limit: int = 20) -> list[dict]:
    """List recently saved local issue notes, newest first."""
    from pathlib import Path

    from .flight_recorder import default_log_dir

    target_dir = Path(issues_dir).expanduser().resolve() if issues_dir else (default_log_dir() / "issues")
    if not target_dir.is_dir():
        return []
    files = sorted(target_dir.glob("*.md"), key=lambda p: p.name, reverse=True)
    items: list[dict] = []
    for path in files[: max(0, limit)]:
        title = path.stem
        try:
            first_line = path.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            if first_line.startswith("# "):
                title = first_line[2:].strip() or title
        except (OSError, IndexError):
            pass
        items.append({"title": title, "file": path.name, "path": str(path)})
    return items

