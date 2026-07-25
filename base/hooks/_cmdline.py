# Shell-command parsing shared by the PreToolUse guard hooks.
#
# WHY THIS EXISTS
# The guards used to substring-match the whole command line, which cannot tell a
# command from a mention of one. `git commit -m "never use git reset --hard"` was
# blocked; so was `git push origin main && echo "no --force pushes"`. Matching on
# COMMAND POSITION fixes that class of false positive without weakening the guard:
# a token only counts when it is the command word of a segment (or an argument of
# one), never when it is text inside a quoted string.
#
# HOW
# `shlex` in POSIX mode strips quoting, so quoted text collapses into ONE token
# that can never be a command word. `punctuation_chars=True` makes it emit `;`,
# `&&`, `||`, `|`, `(`, `)` as separate tokens, which is what lets us cut the
# token stream up. `$(` arrives as `$` + `(`.
#
# TWO CUTS, DELIBERATELY DIFFERENT
#   segments()          — cuts on EVERY operator, so a command substitution becomes
#                         its own segment. The git/npm guards use this: a
#                         `git push --force` hidden inside `$(...)` is still a
#                         command, and must still be inspected.
#   pipeline_commands() — cuts only on list separators (`;` `&&` `||` `|` `&`),
#                         keeping `$( … )` inline as the caller's ARGUMENTS. The
#                         kill guard uses this: it needs to see that `kill` was fed
#                         a *computed* pid list, which is information the first cut
#                         throws away.
#
# FAILURE MODE
# `tokenize()` returns None when the line cannot be parsed (unbalanced quotes).
# Callers MUST fall back to their conservative whole-string check in that case —
# an unparseable command must never silently pass a safety guard.

import re
import shlex

_NEWLINE = re.compile(r"[\r\n]+")

# `<<EOF`, `<<-EOF`, `<<'EOF'`, `<<"EOF"` — the opener; group 2 is the delimiter.
_HEREDOC_OPEN = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")

# Commands that EXECUTE their heredoc body instead of just reading it.
_INTERPRETERS = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:bash|sh|zsh|dash|ksh|eval|source|python3?)\b[^<]*<<"
)

# Characters shlex emits as punctuation tokens; a token made only of these is an
# operator. `$` is the residue of a `$(` command substitution.
_PUNCT = "();<>|&"

# Operators that end one command and start another (as opposed to grouping).
_LIST_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", ";;", "\n"})

# Wrappers that precede the real command word: `sudo git push`, `env FOO=1 kill`.
_WRAPPERS = frozenset(
    {"sudo", "env", "command", "nohup", "time", "exec", "builtin", "nice", "stdbuf"}
)

# Commands that take a shell command as a STRING ARGUMENT rather than as tokens.
# These are NOT wrappers: skipping them would expose the inner command's own
# arguments as if they were the wrapper's, and `shlex` has already collapsed the
# whole inner command into ONE quoted token that can never be a command word. So
# `bash -c "kill -9 $(pgrep -f node)"` reaches a guard looking like the single
# command `bash` — which is how every wrapper bypass works. The inner string has
# to be re-parsed as a command line in its own right.
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash", "busybox"})
_EVALS = frozenset({"eval"})

# `xargs [flags] cmd arg…` builds its command from trailing TOKENS, not a string,
# so the tokens are visible — but the command word of the segment is `xargs`, so
# the real command is never inspected without splicing it out.
_ARG_BUILDERS = frozenset({"xargs"})

# `-I{}`, `-n1`, `-d,` … flags whose VALUE is a separate token we must not mistake
# for the start of the command.
_XARGS_VALUE_FLAGS = frozenset({"-I", "-i", "-n", "-P", "-d", "-E", "-L", "-s", "-a"})

# A malicious line can nest (`bash -c "bash -c '…'"`). Bound the recursion.
_MAX_NESTING = 5


def strip_heredocs(cmd: str) -> str:
    """Drop heredoc BODIES — they are data fed to stdin, not commands.

    Without this, `git commit -F - <<'MSG' … git reset --hard … MSG` blocks: once
    quoting is stripped, a line of prose is indistinguishable from a command. This
    is the single most common false positive in practice (writing a commit message
    or a doc ABOUT a destructive command).

    Fails closed for shell interpreters: with `bash <<'EOF'` the body genuinely IS
    a script, so it is left in place to be inspected.
    """
    lines = cmd.splitlines()
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        delimiters = _HEREDOC_OPEN.findall(line)
        if not delimiters or _INTERPRETERS.search(line):
            continue
        for _, delimiter in delimiters:
            while index < len(lines) and lines[index].strip() != delimiter:
                index += 1
            index += 1  # consume the terminator line itself
    return "\n".join(out)


def tokenize(cmd: str) -> list[str] | None:
    """Tokenize a shell command. None if it cannot be parsed (unbalanced quotes).

    Newlines become `;` first: shlex treats a newline as plain whitespace, so a
    multi-line command would otherwise run one line's tokens into the next and
    the second line's command word would stop being a command word. A newline
    inside a quoted string is translated too, but quoting is resolved before
    punctuation, so it just becomes a character inside that one token.
    """
    lex = shlex.shlex(
        _NEWLINE.sub(" ; ", strip_heredocs(cmd)), posix=True, punctuation_chars=True
    )
    lex.whitespace_split = True
    lex.commenters = ""  # `#` is not a comment inside a tool command line
    try:
        return list(lex)
    except ValueError:
        return None


def is_operator(token: str) -> bool:
    """True for `;`, `&&`, `||`, `|`, `(`, `)`, `$` — the shell punctuation."""
    return bool(token) and (all(c in _PUNCT for c in token) or token == "$")


def _nested_command_strings(segment: list[str]) -> list[str]:
    """Shell commands hidden inside this segment's arguments, as strings to re-parse.

    Returns [] for an ordinary command. See `_SHELLS` for why this is not just a
    matter of adding these to `_WRAPPERS`.
    """
    word = command_of(segment)
    args = args_of(segment)

    if word in _SHELLS:
        # `bash -c CMD`, `bash -lc CMD`, `sh -c -- CMD`. The flag may be bundled
        # (`-lc`); only a flag cluster actually containing `c` takes a command.
        for index, arg in enumerate(args):
            if arg.startswith("-") and "c" in arg.lstrip("-"):
                for candidate in args[index + 1 :]:
                    if candidate != "--":
                        return [candidate]
                return []
        return []

    if word in _EVALS:
        # `eval` concatenates all its arguments into one command line.
        joined = " ".join(a for a in args if a != "--")
        return [joined] if joined else []

    if word in _ARG_BUILDERS:
        rest: list[str] = []
        expecting_value = False
        for arg in args:
            if expecting_value:
                expecting_value = False
                continue
            if not rest and arg.startswith("-"):
                # `-I {}` splits; `-I{}` and `-r` do not.
                if arg in _XARGS_VALUE_FLAGS:
                    expecting_value = True
                continue
            rest.append(arg)
        joined = " ".join(rest)
        return [joined] if joined else []

    return []


def _split(
    cmd: str, separators: frozenset[str] | None, _depth: int = 0
) -> list[list[str]] | None:
    tokens = tokenize(cmd)
    if tokens is None:
        return None
    out: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        cuts = is_operator(token) if separators is None else token in separators
        if cuts:
            if current:
                out.append(current)
            current = []
        else:
            current.append(token)
    if current:
        out.append(current)

    # Splice in commands carried as string arguments, so a guard inspecting
    # command position sees them as commands. Depth-bounded; an inner string that
    # will not parse is left alone rather than dropped — the caller's fallback
    # whole-string check is what covers it.
    if _depth < _MAX_NESTING:
        for segment in list(out):
            for inner in _nested_command_strings(segment):
                nested = _split(inner, separators, _depth + 1)
                if nested:
                    out.extend(nested)
    return out


def segments(cmd: str) -> list[list[str]] | None:
    """Split on every operator — substitutions become their own segment."""
    return _split(cmd, None)


def pipeline_commands(cmd: str) -> list[list[str]] | None:
    """Split on list separators only — substitutions stay in the caller's args."""
    return _split(cmd, _LIST_SEPARATORS)


def _is_assignment(token: str) -> bool:
    name, sep, _ = token.partition("=")
    return bool(sep) and name.isidentifier()


def _skippable(token: str) -> bool:
    return (
        is_operator(token)
        or _is_assignment(token)
        or token.lstrip("./").rsplit("/", 1)[-1] in _WRAPPERS
    )


def command_of(segment: list[str]) -> str:
    """The command word of a segment; wrappers, env assignments, grouping skipped."""
    for token in segment:
        if _skippable(token):
            continue
        return token.rsplit("/", 1)[-1]
    return ""


def args_of(segment: list[str]) -> list[str]:
    """The argument tokens of a segment (everything after the command word)."""
    for index, token in enumerate(segment):
        if _skippable(token):
            continue
        return segment[index + 1 :]
    return []
