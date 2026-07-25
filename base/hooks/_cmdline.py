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

# Shell reserved words that precede a command without being one: the body of a
# loop or conditional (`do kill …`, `while kill -0 …`), group braces, negation.
# Without these, `for p in $(pgrep node); do kill -9 $p; done` hides the kill
# behind the command word `do`.
_RESERVED = frozenset(
    {"do", "then", "else", "elif", "fi", "done", "while", "until", "if", "!", "{", "}"}
)

# Wrappers that precede the real command word: `sudo git push`, `env FOO=1 kill`,
# `timeout 5 kill …`. A wrapper's own flags (and the values of flags that take
# one, e.g. `sudo -u vscode`) are consumed so the token after them is recognised
# as the command; leading numeric/duration tokens (`timeout 5`, `taskset 0x3`,
# `chrt 99`) are consumed the same way.
_WRAPPERS = frozenset(
    {
        "sudo",
        "doas",
        "runuser",
        "setpriv",
        "unshare",
        "env",
        "command",
        "nohup",
        "time",
        "exec",
        "builtin",
        "nice",
        "ionice",
        "stdbuf",
        "unbuffer",
        "chronic",
        "setsid",
        "timeout",
        "taskset",
        "chrt",
        "flock",
        "strace",
        "ltrace",
        "busybox",
        "linux32",
        "linux64",
        "chroot",
        "faketime",
        "valgrind",
        "proxychains",
        "proxychains4",
        "torify",
        "torsocks",
        "catchsegv",
        "xvfb-run",
        "dumb-init",
        "tini",
        "gosu",
        "su-exec",
        "setarch",
        "systemd-run",
        "entr",
        "watchexec",
        "retry",
    }
)

# Per-wrapper flags whose VALUE is the next, separate token. Modelling these
# matters: without `-u` here, `sudo -u vscode kill …` resolves `vscode` as the
# command word and the kill is never inspected. Only flags that genuinely take
# a separate value may appear here — listing a boolean flag would swallow the
# real command.
_WRAPPER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "sudo": frozenset(
        {
            "-u",
            "-g",
            "-p",
            "-h",
            "-C",
            "-D",
            "-r",
            "-t",
            "-T",
            "-U",
            "-R",
            "--user",
            "--group",
            "--host",
            "--close-from",
            "--chdir",
            "--chroot",
            "--prompt",
            "--role",
            "--type",
        }
    ),
    "doas": frozenset({"-u", "-C"}),
    "runuser": frozenset({"-u", "-g", "-G", "--user", "--group"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "-n", "-p", "-P", "-u", "--class", "--classdata"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "env": frozenset({"-u", "-C", "--unset", "--chdir"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "flock": frozenset({"-w", "-E", "--timeout", "--conflict-exit-code"}),
    "taskset": frozenset({"-c", "--cpu-list"}),
    "chrt": frozenset({"-p"}),
    "strace": frozenset(
        {
            "-o",
            "-e",
            "-s",
            "-a",
            "-b",
            "-I",
            "-E",
            "-P",
            "-X",
            "-u",
            "-p",
            "--output",
            "--trace",
        }
    ),
    "ltrace": frozenset({"-o", "-e", "-s", "-a", "-u", "-p", "-l", "-x"}),
}

# Leading tokens a wrapper legitimately eats before its command: durations
# (`timeout 5`, `5s`), CPU masks/lists (`taskset 0x3`, `0-3`), priorities.
_NUMBERISH = re.compile(r"\d+(?:\.\d+)?[smhd]?|0[xX][0-9a-fA-F]+|\d+(?:[-,]\d+)+")

# Wrappers that swallow one non-flag POSITIONAL before the command word:
# `chroot /newroot kill …`, `faketime 'now' kill …`.
_WRAPPER_POSITIONALS = {
    "chroot": 1,
    "faketime": 1,
    "gosu": 1,
    "su-exec": 1,
    "setarch": 1,
}

# Commands that take a shell command as a STRING ARGUMENT rather than as tokens.
# These are NOT wrappers: skipping them would expose the inner command's own
# arguments as if they were the wrapper's, and `shlex` has already collapsed the
# whole inner command into ONE quoted token that can never be a command word. So
# `bash -c "kill -9 $(pgrep -f node)"` reaches a guard looking like the single
# command `bash` — which is how every wrapper bypass works. The inner string has
# to be re-parsed as a command line in its own right.
# `su -c CMD` and `script -c CMD` take command strings the same way. `busybox`
# is a wrapper (its applet is the command), so `busybox sh -c …` resolves to `sh`.
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash", "su", "script"})
_EVALS = frozenset({"eval"})

# `xargs [flags] cmd arg…` builds its command from trailing TOKENS, not a string,
# so the tokens are visible — but the command word of the segment is `xargs`, so
# the real command is never inspected without splicing it out. `parallel` works
# the same way (its `::: input` tail is dropped).
_ARG_BUILDERS = frozenset({"xargs", "parallel"})

# `-I{}`, `-n1`, `-d,` … flags whose VALUE is a separate token we must not mistake
# for the start of the command. (Shared by xargs and parallel; a flag one of them
# doesn't support is harmless here.)
_XARGS_VALUE_FLAGS = frozenset(
    {"-I", "-i", "-n", "-P", "-d", "-E", "-L", "-s", "-a", "-j", "-N", "-S", "--jobs"}
)

# `watch [flags] cmd…` concatenates its trailing tokens and hands the STRING to
# `sh -c`, so the tail is re-joined unquoted, exactly as watch itself does.
_WATCH_VALUE_FLAGS = frozenset({"-n", "--interval"})

# `find … -exec CMD ARGS ; | +` — the command is carried in the middle of find's
# own argument list.
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})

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


# Multi-character shell operators, longest-match-first, for splitting the
# punctuation RUNS shlex emits: `$(lsof …); kill` yields one `');'` token, which
# is in no separator set — without decomposition the `;` never cuts and the kill
# hides inside the previous command's arguments.
_MULTI_OPERATORS = (
    ";;&",
    "<<-",
    "&&",
    "||",
    ";;",
    ";&",
    "|&",
    ">>",
    "<<",
    ">&",
    "<&",
    "&>",
)


def _explode_punctuation(tokens: list[str]) -> list[str]:
    out: list[str] = []
    for token in tokens:
        if not token or not all(c in _PUNCT for c in token) or len(token) == 1:
            out.append(token)
            continue
        index = 0
        while index < len(token):
            for op in _MULTI_OPERATORS:
                if token.startswith(op, index):
                    out.append(op)
                    index += len(op)
                    break
            else:
                out.append(token[index])
                index += 1
    return out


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
        return _explode_punctuation(list(lex))
    except ValueError:
        return None


def is_operator(token: str) -> bool:
    """True for `;`, `&&`, `||`, `|`, `(`, `)`, `$` — the shell punctuation."""
    return bool(token) and (all(c in _PUNCT for c in token) or token == "$")


def _nested_command_strings(segment: list[str]) -> list[str]:
    """Shell commands hidden inside this segment's arguments, as strings to re-parse.

    Returns [] for an ordinary command. See `_SHELLS` for why this is not just a
    matter of adding these to `_WRAPPERS`.

    Splicing rule: commands built from TOKENS (xargs, find -exec) are re-joined
    with shlex.quote so the re-parse sees the same argv — a plain space-join let
    `xargs -I{} sh -c "kill -9 {}"` degrade into a `kill` with no arguments at
    all. Commands built from a STRING that a shell re-parses (eval, watch) are
    joined raw, because that IS their semantics.
    """
    found: list[str] = []

    # GNU `env -S 'cmd …'` splits its string argument back into a command line.
    # env is a WRAPPER (command_of skips it), so this is checked on raw tokens.
    if any(_basename(token) == "env" for token in segment):
        for index, token in enumerate(segment):
            if token in ("-S", "--split-string") and index + 1 < len(segment):
                found.append(segment[index + 1])
            elif token.startswith("--split-string="):
                found.append(token.split("=", 1)[1])
            elif token.startswith("-S") and len(token) > 2:
                found.append(token[2:])

    word = command_of(segment)
    args = args_of(segment)

    if word in _SHELLS:
        # `bash -c CMD`, `bash -lc CMD`, `sh -c -- CMD`, `su -c CMD`. The flag may
        # be bundled (`-lc`); only a cluster actually containing `c` takes a command.
        for index, arg in enumerate(args):
            if arg.startswith("-") and "c" in arg.lstrip("-"):
                for candidate in args[index + 1 :]:
                    if candidate != "--":
                        found.append(candidate)
                        break
                break
        return found

    if word in _EVALS:
        # `eval` concatenates all its arguments into one command line.
        joined = " ".join(a for a in args if a != "--")
        if joined:
            found.append(joined)
        return found

    if word == "trap":
        # `trap 'CMD' EXIT` — the handler is a command string the shell runs later.
        handler = next((a for a in args if not a.startswith("-")), "")
        if handler:
            found.append(handler)
        return found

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
            if word == "parallel" and arg.startswith(":::"):
                break  # input arguments, not the command
            rest.append(arg)
        if rest:
            found.append(" ".join(shlex.quote(token) for token in rest))
        return found

    if word == "watch":
        rest = []
        expecting_value = False
        for arg in args:
            if expecting_value:
                expecting_value = False
                continue
            if not rest and arg.startswith("-"):
                if arg in _WATCH_VALUE_FLAGS:
                    expecting_value = True
                continue
            rest.append(arg)
        if rest:
            found.append(" ".join(rest))  # watch hands the concatenation to sh -c
        return found

    if word == "find":
        collecting = False
        body: list[str] = []
        for arg in args:
            if arg in _FIND_EXEC_FLAGS:
                collecting = True
                body = []
                continue
            if collecting and arg in (";", "+"):
                if body:
                    found.append(" ".join(shlex.quote(token) for token in body))
                collecting = False
                continue
            if collecting:
                body.append(arg)
        # `\;` is a `;` token, which already ended the segment — a trailing body
        # is the normal case, not an edge.
        if collecting and body:
            found.append(" ".join(shlex.quote(token) for token in body))
        return found

    return found


def nested_command_strings(segment: list[str]) -> list[str]:
    """Public alias: command strings a segment carries that need re-parsing."""
    return _nested_command_strings(segment)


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


def _basename(token: str) -> str:
    return token.lstrip("./").rsplit("/", 1)[-1]


def _resolve(segment: list[str]) -> tuple[str, list[str]]:
    """(command word, argument tokens) of a segment.

    Skips operators, env assignments, reserved words, and wrapper chains —
    including each wrapper's own flags, the values of its value-taking flags
    (`sudo -u vscode …`), and leading numeric tokens (`timeout 5 …`) — so the
    token that would actually be executed is the one reported. Consuming a
    doubtful token can only make the guards see MORE commands, never fewer:
    a mis-consumed token was never in command position for the real shell.
    """
    index = 0
    total = len(segment)
    while index < total:
        token = segment[index]
        if is_operator(token) or _is_assignment(token) or token in _RESERVED:
            index += 1
            continue
        name = _basename(token)
        if name in _WRAPPERS:
            index += 1
            value_flags = _WRAPPER_VALUE_FLAGS.get(name, frozenset())
            while index < total:
                flag = segment[index]
                if flag == "--":
                    index += 1
                    break
                if flag.startswith("-") and len(flag) > 1 and not is_operator(flag):
                    index += 1
                    if flag in value_flags and index < total:
                        index += 1
                    continue
                break
            while index < total and _NUMBERISH.fullmatch(segment[index]):
                index += 1
            for _ in range(_WRAPPER_POSITIONALS.get(name, 0)):
                if index < total and not is_operator(segment[index]):
                    index += 1
            continue
        return name, segment[index + 1 :]
    return "", []


def command_of(segment: list[str]) -> str:
    """The command word of a segment; wrappers, env assignments, grouping skipped."""
    return _resolve(segment)[0]


def args_of(segment: list[str]) -> list[str]:
    """The argument tokens of a segment (everything after the command word)."""
    return _resolve(segment)[1]
