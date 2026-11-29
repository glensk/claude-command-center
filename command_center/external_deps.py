#!/usr/bin/env python3
"""External-dependency registry for ccc (the ``extdeps`` convention).

Declares every other-repo script or system executable an **opt-in** ccc feature shells
out to, so a missing one fails loud and useful — a withheld write, an exit 3, a
``ccc doctor`` ❌ — instead of a cryptic ``FileNotFoundError`` deep inside a subprocess
call. Resolution chain per entry: explicit env override → ``$PATH``. There is
deliberately **no conventional sibling path** here: ccc's public tree carries no private
checkout layout (``tools/check_public_tree.py``), so a non-standard location is always
declared through the env override (the daemon's launchd plist environment included).

Capability-scoped, never global: nothing here runs at import time and nothing runs
before argument parsing. Call sites use :func:`extdeps.require` (which also probes
``<dep> -h`` for ``requires_subcommand`` so an *outdated* copy fails clearly) only for
the feature the user actually turned on — see :mod:`command_center.scrub`.
"""

from __future__ import annotations

if __name__ == "__main__" and not __package__:  # pragma: no cover - see _direct.py
    import os as _os
    import sys as _sys

    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    from command_center._direct import run as _direct_run

    _direct_run(__file__)


# pylint: disable=wrong-import-position,ungrouped-imports  # the direct-run shim comes first
import os
from dataclasses import dataclass

from extdeps import Dep, MissingExternalDependency, require, resolve

# The one external tool the vault mirrors depend on: the secret-broker client. Its
# `scrub` verb vouches for a document (stdin → scrubbed stdout, exit 0) or withholds it
# (exit 3, nothing emitted); its `check` verb is the FUTURE-draft tripwire (exit 0 clean,
# 1 leak, 3 unavailable — each with a v1 verdict marker as the first stdout line), armed by
# `launch_secret_check` or a mirror switch (config.launch_secret_check_armed).
# `SECRET_BROKER_CLIENT` is the same override the secret-check-index commit gate honours.
EXTERNAL_DEPS: dict[str, Dep] = {
    "secret-broker-client.py": Dep(
        name="secret-broker-client.py",
        command="secret-broker-client.py",
        env="SECRET_BROKER_CLIENT",
        requires_subcommand="scrub",
        install_hint=(
            "Install the secret-broker client (the same `secret-broker-client.py` the "
            "secret-check-index pre-commit gate uses) and put it on $PATH, or set "
            "SECRET_BROKER_CLIENT to its absolute path in the daemon's environment. "
            "Needed only while the launch credential check is armed "
            "(`launch_secret_check = true`), and by the session handoff and `ccc await`."
        ),
    ),
    # Google's Antigravity CLI. ccc calls it for ONE thing: `agy -p /usage
    # --output-format json`, the account's own quota meter (zero tokens — the CLI answers
    # from the quota service, not from a model turn). Resolved with `resolve`, not
    # `require`: the fetcher behind `agy_usage` is best-effort, and a machine with no
    # Antigravity install must simply report the provider as `unknown`.
    "agy": Dep(
        name="agy",
        command="agy",
        env="AGY_BIN",
        install_hint=(
            "Install Google's Antigravity CLI (`agy`) and put it on $PATH, or set AGY_BIN "
            "to its absolute path. Needed only while `agy_usage = true`; with it off, ccc "
            "never looks for the binary."
        ),
    ),
    # The LLM ladder registry's CLI (`ai.py`). ccc asks it ONE question: `ai
    # ladders -j`, i.e. which model the hourly OpenCode free-tier probe should ask
    # (:mod:`command_center.quota_probe`). Resolved with `resolve`: without it the probe
    # asks `opencode_free_model` from config.toml instead — the value it always used.
    "ai.py": Dep(
        name="ai.py",
        command="ai.py",
        env="AI_BIN",
        install_hint=(
            "Put `ai.py` on $PATH, or set AI_BIN to its absolute path (the "
            "quota-probe launchd agent gets it written into its environment when ccc "
            "finds it at install time). Without it `ccc quota -P` probes "
            "`opencode_free_model` from config.toml."
        ),
    ),
    # The usage-log writer (the dotfiles `bin/ai-log-call`, tp#1458). ccc calls it for ONE
    # thing: `ai-log-call session -s <sid> -j <job> -p <purpose>`, the claim that makes
    # `ai logs` sum an interactive API-key session's transcripts. Resolved with `resolve`,
    # fail-open: without it the launch simply files no claim.
    # The startup-system-prompt helper (the dotfiles `bin/cc-startup-sysprompt.py`). ccc
    # calls it for ONE thing: `-a -c <config dir>`, the NUL-separated launcher flags an
    # `execvp` site that bypasses the shell wrapper adds (launch_argv.
    # startup_sysprompt_flags). Only while CC_STARTUP_SYSPROMPT=1; resolved with
    # `resolve`, fail-open: without it the session launches with the plain autoload.
    "cc-startup-sysprompt.py": Dep(
        name="cc-startup-sysprompt.py",
        command="cc-startup-sysprompt.py",
        env="CC_STARTUP_SYSPROMPT_BIN",
        install_hint=(
            "Put `cc-startup-sysprompt.py` on $PATH, or set CC_STARTUP_SYSPROMPT_BIN to its "
            "absolute path. Needed only while CC_STARTUP_SYSPROMPT=1; without it the "
            "session launches with Claude Code's plain CLAUDE.md autoload."
        ),
    ),
    "ai-log-call": Dep(
        name="ai-log-call",
        command="ai-log-call",
        env="AI_LOG_CALL_BIN",
        install_hint=(
            "Put `ai-log-call` (the dotfiles bin/ dir) on $PATH, or set AI_LOG_CALL_BIN to its "
            "absolute path. Without it an API-key launch files no usage claim."
        ),
    ),
    # The two `ccc await` probes. Both are resolved ONCE, at arm time, and the absolute
    # path is persisted in the source's spec — the poller never re-resolves, so a PATH
    # that differs under launchd cannot silently change which script answers. `require`,
    # not `resolve`: a user who typed `ccc await -z` asked for this dependency.
    "zoho-api.py": Dep(
        name="zoho-api.py",
        command="zoho-api.py",
        env="ZOHO_API_BIN",
        requires_subcommand="--inbound-since",
        install_hint=(
            "Put the Zoho Desk CLI `zoho-api.py` (with its read-only -i/--inbound-since "
            "probe) on $PATH, or set ZOHO_API_BIN to its path. Needed only by "
            "`ccc await -z`."
        ),
    ),
    "slack_api.py": Dep(
        name="slack_api.py",
        command="slack_api.py",
        env="SLACK_API_BIN",
        requires_subcommand="--dm",
        install_hint=(
            "Put the Slack CLI `slack_api.py` (--dm USER --oldest TS --json) on $PATH, or "
            "set SLACK_API_BIN to its path. Needed only by `ccc await -S`."
        ),
    ),
    # The llm-staff CLI. The release-locks Stop hook asks it ONE read-only question, and
    # only when a released-lease marker exists for a guarded agent: `staff lease -s -j -a
    # <agent> -o <session>` (is that lease held by this session again?). Resolved with
    # `resolve`, never `require`: no `-h` probe on the hook path, and a missing `staff`
    # simply means "re-hold not proven" (staff_close_guard.py).
    "staff": Dep(
        name="staff",
        command="staff",
        env="STAFF_BIN",
        install_hint=(
            "Put the llm-staff CLI `staff` on $PATH, or set STAFF_BIN to its absolute path. "
            "Needed only by the staff close guard of the release-locks Stop hook, and only "
            "after `staff lease -r` left a released-lease marker for a guarded agent."
        ),
    ),
    # The shared LLM memory CLI (`bin/mem` in the user's dotfiles). ccc asks it ONE thing
    # per launch: `mem token -l <launcher> -t`, the attestation token a ccc-started Claude
    # session or codex-in-claude run carries as MEM_TOKEN (mem_token.py). `resolve`, never
    # `require`: without `mem` the child launches without the token and the memory
    # service files its writes as proposals.
    "mem": Dep(
        name="mem",
        command="mem",
        env="MEM_BIN",
        install_hint=(
            "Put the shared-memory CLI `mem` (the user's dotfiles bin/) on $PATH, or set "
            "MEM_BIN to its absolute path. Without it ccc-started sessions and "
            "codex-in-claude runs carry no MEM_TOKEN, so their memory writes land as "
            "proposals."
        ),
    ),
}

# Non-executable optional dependencies (config keys, never run, so no `Dep` entry):
# * `claude_apikey_live_dir` — the API-key wrapper's live-marker directory
#   (`<pid>.json {caller, item, pid, started, tp}`), read by `ccc headless -j`
#   (:mod:`command_center.bridge_headless`); missing → every run's `apikey` is null.


def canonical_exe(path: str) -> str:
    """*path* as the absolute, normalized spelling persisted in an await spec.

    A relative ``ZOHO_API_BIN=./zoho-api.py`` would resolve against whatever cwd the
    poller runs in; the arm-time answer is made absolute before it is stored. Symlinks
    are kept (the user's spelling), only ``~``, ``.`` and ``..`` are resolved.
    """
    return os.path.normpath(os.path.abspath(os.path.expanduser(path)))


#: ``ccc await`` source kind → (registry name, the command that needs it). The one map
#: the arm path (:mod:`command_center.await_cli`) and ``ccc doctor`` share.
AWAIT_PROBE_DEPS: dict[str, tuple[str, str]] = {
    "zoho-reply": ("zoho-api.py", "ccc await -z"),
    "slack-dm": ("slack_api.py", "ccc await -S"),
}


@dataclass(frozen=True)
class DepPath:
    """A passive path verdict: *path* (canonical, when found) and *problem* (``""`` = usable)."""

    path: str | None
    problem: str


def _file_problem(path: str) -> str:
    """``""`` when *path* is an executable regular file, else the reason it is not."""
    if not os.path.isfile(path):
        return "not a regular file" if os.path.exists(path) else "not found"
    if not os.access(path, os.X_OK):
        return "not executable"
    return ""


def await_dep_path(name: str) -> DepPath:
    """Passively resolve await dependency *name*: env override → ``$PATH``, file, X_OK.

    Runs nothing (no ``-h`` capability probe) — safe for ``ccc doctor``. *problem* is one
    of ``""``, ``"not found"``, ``"not a regular file"``, ``"not executable"``.
    """
    found = resolve(EXTERNAL_DEPS[name])
    if not found:
        return DepPath(None, "not found")
    path = canonical_exe(found)
    return DepPath(path, _file_problem(path))


def pinned_path_problem(exe: object) -> str:
    """The same verdict for a path already persisted in an await spec (``""`` = usable)."""
    if not isinstance(exe, str) or not exe or not os.path.isabs(exe):
        return "invalid pinned path"
    return _file_problem(exe)


def await_exe(name: str, *, needed_for: str) -> str:
    """The canonical path of await dependency *name*; raises MissingExternalDependency.

    The passive checks run first so a found-but-unusable file (a directory, a missing
    execute bit) is named precisely instead of as a "likely outdated" copy; then
    ``require`` runs the ``-h`` capability probe.
    """
    dep = EXTERNAL_DEPS[name]
    verdict = await_dep_path(name)
    if verdict.problem:
        where = f"found at {verdict.path}, but it is " if verdict.path else ""
        raise MissingExternalDependency(dep, needed_for, detail=f"{where}{verdict.problem}.")
    return canonical_exe(require(dep, needed_for=needed_for))


def ai_exe() -> str | None:
    """``ai.py`` (``AI_BIN`` → ``$PATH``), or ``None`` — a missing ai.py is a degrade."""
    return resolve(EXTERNAL_DEPS["ai.py"])
