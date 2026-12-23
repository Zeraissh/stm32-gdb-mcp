from __future__ import annotations

import os
import re
import subprocess
from importlib import metadata

from . import __version__
from .env_flags import compact_mode_enabled
from .startup_log import startup_log_path
from .tool_surface import MERGED, client_visible, design_mode_enabled, tool_ref

# Write tool references in their direct form (``snapshot(scope=rtos)``);
# render_server_instructions() rewrites each one for the surface the client is
# actually shown. ``{families}`` is generated from tool_surface.MERGED.
SERVER_INSTRUCTIONS_TEMPLATE = """\
STM32 on-chip debugging over GDB + OpenOCD/ST-Link/J-Link. Drive it as a loop:
observe -> orient (symbolize) -> hypothesize -> act safely -> verify.

If this server fails during tool discovery, read the startup log path from the system
temp directory, stm32-gdb-mcp/startup.log (mcp_info reports the absolute path once the
server is up). A tool missing from your list is still reachable: call(tool="<name>", args={...}),
or several at once with batch. Reads go through call_read (or batch_read for several at once)
so they skip the approval prompt that call and batch can raise. Netlist, clock, framework, and
acceptance tools are unlisted unless STM32_GDB_MCP_DESIGN=1; call still runs them. If a tool you
expect does not exist at all, call mcp_info before guessing which build is serving you. Schemas: tool_help(name=...).

{families}

Workflow:
1. call_read(tool="suggest_server_args", args={mcu, probe}) for OpenOCD -f args. Do not search the disk for .cfg files.
2. session(action=start), then self_check before trusting any later read. With no arguments
   and no profile it discovers the project (.ioc/.uvprojx, a debug YAML) and a unique probe.
3. debug_config(action=load, path=...) or debug_profile(action=set, mcu, elf_path, svd_path, build).
   A successful load is remembered per session and reapplied after this process restarts.
   Unsaved set() edits are not. Nested blocks replace unless merge=true; replace is how a
   stale hub.map entry is removed.
4. Prefer build_firmware(kind="auto", remember=true), flash_and_run(build=true), debug_until, and capture_state.
   Crashes: reconstruct_fault_context. Verify with expressions(action=compare) or expressions(action=assert).
5. Hangs: execution(action=halt), capture_state, snapshot(scope=rtos), sample_pc(enable=false).
   SWO text: setup_swo(hclk_hz=...), then logging(action=start, channel="swo").

Rules:
- Reads require a HALTED core. target_unresponsive means call execution(action=halt) first.
  execution(action=run_and_wait) leaves the core RUNNING on timeout.
- A breakpoint TIMEOUT means the path was NOT reached. Do not retry the same wait.
  Halt, capture_state, breakpoint(action=list), then move the breakpoint or drive the precondition.
- Option bytes, IWDG, and WWDG are blocked until write_guard(action=policy).
- probe_unavailable or connection_lost: session(action=recover). Do not hard-kill OpenOCD.
  SWD is exclusive; reset with reset_target. The ST-Link virtual COM port can be read with
  logging(action=start, channel="uart") while SWD is active.
- Follow suggested_next_actions; next_calls holds the same steps as {tool, args} to send as-is.
- Hub power and data cuts are destructive. Read the hub tool description before cutting
  power: confirm rules depend on whether a GDB server is live, and local mode is not the
  same check as the shared hub daemon. Without a hub, a wedged probe needs a physical replug.
- Pass session="<name>" for another board. Each session has its own profile.

Results are one JSON envelope: {ok, data?, error?, raw_response?, suggested_next_actions?,
next_calls?, warnings?, truncated?}. Empty fields are omitted. An oversized result is cut to fit;
pass truncated.result_id to get_result(result_id=...) (path/offset/limit page it). Failures include raw GDB/MI records; successes include them only
when STM32_GDB_MCP_VERBOSE=1. Arguments a tool does not use are reported in warnings, and a
likely typo is refused with the intended name. Calls are journaled (session(action=get)).
Replay with run_scenario(path=...). An MCP bug, not a target bug: report_issue(mode=local).
"""

# name(args) not preceded by an identifier/quote/dot character.
_TOOL_EXPR = re.compile(r"(?<![\w\"'.])([a-z][a-z0-9_]*)\(([^()]*)\)")


def _family_signature(name: str) -> str:
    discriminator, mapping, *_ = MERGED[name]
    extra = ", channel=rtt|swo|uart" if name == "logging" else ""
    return f"{name}({discriminator}={'|'.join(mapping)}{extra})"


def _families_paragraph() -> str:
    # Listed families are not spelled out: each one's schema enum and description
    # already name every action, so repeating them here cost ~350 chars per session.
    hidden = [name for name in MERGED if not client_visible(name)]
    text = "Families take a discriminator (action, what or scope)."
    if hidden:
        text += (
            "\nUnlisted families (send them through call, or call_read when the action only reads): "
            + ", ".join(_family_signature(n) for n in hidden) + "."
        )
    return text + " Old standalone names still work."


def render_server_instructions() -> str:
    """Server instructions for the tool surface this process advertises.

    Compact mode (the default) hides most tools, and many clients refuse to send
    a tool name that is not in their list -- so a static text that says
    ``snapshot(scope=rtos)`` told compact-mode agents to make a call they could
    not make. Every reference to a hidden tool is rewritten to its
    ``call``/``call_read`` form; in full mode the text is unchanged.
    Call after the tool registry is loaded (server.py does).
    """
    body = SERVER_INSTRUCTIONS_TEMPLATE.replace("{families}", "\0FAMILIES\0")
    body = _TOOL_EXPR.sub(lambda m: tool_ref(m.group(0)), body)
    return body.replace("\0FAMILIES\0", _families_paragraph())


def _install_root() -> str:
    """The directory the running code was imported from — repo root, or site-packages' parent."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _git_commit(root: str) -> str | None:
    """This checkout's short sha, or None when the code is not running from a checkout.

    The .git probe matters: without it, a wheel installed under site-packages made
    ``git -C`` walk upward and report some UNRELATED repository's HEAD as this
    server's version. A worktree's .git is a file rather than a directory, so test
    existence, not isdir.
    """
    if not os.path.exists(os.path.join(root, ".git")):
        return None
    try:
        out = subprocess.run(
            ["git", "-C", root, "rev-parse", "--short", "HEAD"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return None
    if out.returncode == 0 and out.stdout.strip():
        return out.stdout.strip()
    return None


def mcp_version() -> str:
    commit = _git_commit(_install_root())
    if commit:
        return commit

    try:
        return metadata.version("stm32-gdb-mcp")
    except metadata.PackageNotFoundError:
        return "unknown"


def server_info() -> dict:
    """Identify the build that is actually SERVING this call.

    ``mcp_version`` answers with two different kinds of string — a git short sha in a
    source checkout, the released package version otherwise — and the caller cannot
    tell which it got. An agent asking "why is my new tool missing?" needs the facts
    separately: the release, the commit, and the directory the code was imported from
    (the usual cause is a second checkout still being served). It also needs
    ``compact_mode``, which hides most of the surface and is the other half of that
    same question. Nothing here touches the target, a probe, or a debug session, so it
    answers when everything is disconnected — which is exactly when it gets asked.
    """
    root = _install_root()
    info: dict[str, str | bool] = {
        "name": "stm32-gdb-mcp",
        "version": __version__,
        # Where the code REALLY is. install_root is three levels up from this file,
        # which is the repo root for the src-layout checkout but the parent of
        # site-packages for a plain `pip install` -- a directory that does not
        # contain mcp_server at all. It is still worth reporting because it is the
        # root the git probe uses, but package_dir is the one an agent should look
        # at, so it must not be the one that is sometimes wrong.
        "package_dir": os.path.dirname(os.path.abspath(__file__)),
        "install_root": root,
        "compact_mode": compact_mode_enabled(),
        "design_mode": design_mode_enabled(),
        "startup_log": startup_log_path(),
    }
    commit = _git_commit(root)
    if commit:
        info["commit"] = commit
    return info
