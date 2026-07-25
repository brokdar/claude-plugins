#!/usr/bin/env python3
# PreToolUse hook (Bash matcher): block destructive git commands.
# Reads JSON on stdin, extracts tool_input.command, and prints
# {"decision":"block","reason":"..."} to stdout (exit 0) on the first match.
#
# WHY COMMAND-POSITION MATCHING
# The checks used to be substring matches over the whole command line, so they
# could not tell a command from a mention of one:
#   - `git commit -m "docs: never use git reset --hard"`  -> blocked
#   - `git push origin main && echo "no --force pushes"`  -> blocked (the force
#     check ANDed `"git push "` and `" --force"` found ANYWHERE in the string)
#   - `git branch -d x && mytool -Data`                   -> blocked (`" -D"`)
# They now match on COMMAND POSITION: the line is tokenized with quoting
# stripped (`_cmdline`), cut into segments on shell operators, and a rule only
# fires when a segment's command word is `git` and the flag is a real argument
# token. Quoted text collapses into a single token, so it can never trigger a
# rule; a command substitution becomes its own segment, so `$(git push --force)`
# still does.
#
# Command-position matching also CLOSES two holes the substring checks had:
# `git -C <dir> push --force` (no `"git push "` substring) and
# `git branch --delete --force` (long form was never checked).
#
# If the line cannot be tokenized (unbalanced quotes) the original substring
# checks are used instead — an unparseable command must never slip past a guard.

import json
import sys

from _cmdline import args_of, command_of, segments

# git's own options that consume the following token, so the subcommand search
# doesn't mistake their VALUE for the subcommand: `git -C /repo push --force`.
_GLOBAL_OPTS_WITH_VALUE = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)

# Short flags `git branch` actually accepts — used to decide whether a cluster
# like `-Df` is a force delete. Keeps `-Data` (not a git flag) from matching.
_BRANCH_SHORT_FLAGS = frozenset("acdfilmnqrtuvCDMS")

_FORCE_PUSH = "Force push blocked. Use regular push or ask the user to confirm."
_HARD_RESET = (
    "Hard reset blocked — this discards uncommitted work. "
    "Use 'git stash' or ask the user to confirm."
)
_BULK_DISCARD = (
    "Bulk discard blocked — this throws away uncommitted changes. "
    "Ask the user to confirm."
)
_GIT_CLEAN = (
    "git clean blocked — this permanently deletes untracked files. "
    "Ask the user to confirm."
)
_BRANCH_DELETE = (
    "Force branch delete blocked. Use -d (safe delete) or ask the user to confirm."
)
_NO_VERIFY = (
    "Bypassing git hooks with --no-verify is not allowed. Fix the issues instead."
)


def _git_call(segment: list[str]) -> tuple[str, list[str]] | None:
    """(subcommand, flags) for a git segment, or None if it isn't a git call."""
    if command_of(segment) != "git":
        return None
    rest = args_of(segment)
    index = 0
    while index < len(rest):
        token = rest[index]
        if token in _GLOBAL_OPTS_WITH_VALUE:
            index += 2
        elif token.startswith("-"):
            index += 1
        else:
            return token, rest[index + 1 :]
    return "", []


def _is_force_delete(flags: list[str]) -> bool:
    if "--delete" in flags and "--force" in flags:
        return True
    for flag in flags:
        if flag.startswith("--") or not flag.startswith("-"):
            continue
        cluster = flag[1:]
        if "D" in cluster and set(cluster) <= _BRANCH_SHORT_FLAGS:
            return True
    return False


def _is_checkout_discard(flags: list[str]) -> bool:
    """`git checkout [-q] -- <paths>` and `git checkout HEAD -- <paths>` throw
    away uncommitted changes. `git checkout <ref> -- <paths>` copies files out
    of history — a restore, not a discard — so it must stay allowed."""
    if "--" not in flags:
        return False
    refs = [t for t in flags[: flags.index("--")] if not t.startswith("-")]
    return not refs or all(ref in ("HEAD", "@") for ref in refs)


def _has_short_flag(flags: list[str], letter: str) -> bool:
    """True for `-f`, and for clusters like `-fd` — but never for `--force-*`."""
    return any(
        not flag.startswith("--") and flag.startswith("-") and letter in flag[1:]
        for flag in flags
    )


def _reason_for(cmd: str) -> str | None:
    parsed = segments(cmd)
    if parsed is None:
        return _legacy_reason_for(cmd)

    for segment in parsed:
        if "--no-verify" in segment:
            return _NO_VERIFY
        call = _git_call(segment)
        if call is None:
            continue
        subcommand, flags = call
        force_push = any(f.startswith("--force") for f in flags) or _has_short_flag(
            flags, "f"
        )
        if subcommand == "push" and force_push:
            return _FORCE_PUSH
        if subcommand == "reset" and "--hard" in flags:
            return _HARD_RESET
        if subcommand == "checkout" and _is_checkout_discard(flags):
            return _BULK_DISCARD
        if subcommand == "restore" and "--staged" in flags and "--worktree" in flags:
            return _BULK_DISCARD
        if subcommand == "clean" and (
            "--force" in flags or _has_short_flag(flags, "f")
        ):
            return _GIT_CLEAN
        if subcommand == "branch" and _is_force_delete(flags):
            return _BRANCH_DELETE
    return None


def _legacy_reason_for(cmd: str) -> str | None:
    """Pre-Phase-3 substring checks — the fallback for unparseable command lines."""
    # "git push -f " keeps its trailing space: it matches the flag, not "-force".
    if (
        "git push --force" in cmd
        or "git push -f " in cmd
        or ("git push " in cmd and (" --force" in cmd or " -f " in cmd))
    ):
        return _FORCE_PUSH
    if "git reset --hard" in cmd:
        return _HARD_RESET
    if "git checkout -- " in cmd or "git restore --staged --worktree" in cmd:
        return _BULK_DISCARD
    if "git clean -f" in cmd:
        return _GIT_CLEAN
    if "git branch -D " in cmd or ("git branch " in cmd and " -D" in cmd):
        return _BRANCH_DELETE
    if "--no-verify" in cmd:
        return _NO_VERIFY
    return None


def main() -> None:
    raw = sys.stdin.read()
    if not raw.strip():
        return
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return

    cmd = data.get("tool_input", {}).get("command") or ""
    if not cmd:
        return

    reason = _reason_for(cmd)
    if reason:
        print(json.dumps({"decision": "block", "reason": reason}))
        sys.exit(0)


if __name__ == "__main__":
    main()
