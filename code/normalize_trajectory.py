"""Trajectory normalization — the single raw-file reader.

One pass over the raw trajectory produces a :class:`NormalizedTrajectory`:
  - ``steps``: per-step action + full observation + **thinking** + tool/files/exit,
  - ``content``: per-path :class:`FileHistory` (write payloads, view snapshots,
    structured edits) for the materializer.

Two thin projectors derive everything else from this single read, eliminating
the former overlap between trajectory parsing and content extraction.

Thinking sources per format: miniswe ``THOUGHT:`` prefix, sweagent ``thought``
field, terminus2 ``analysis``/``plan``, openhands ``args.thought``.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import ast
from dataclasses import dataclass, field

# Standalone copies of the small helpers used by the main project parser.
# Keeping them here avoids any dependency on files outside this archive.
FILE_WRITE_RE = re.compile(r"cat\s*<<\s*['\"]?EOF")
FILE_EDIT_RE = re.compile(r"\bsed\b|\bawk\b")
PIP_INSTALL_RE = re.compile(r"pip3?\s+install")
PYTHON_EXEC_RE = re.compile(r"python3?\s")
PATH_RE = re.compile(r"(/[a-zA-Z0-9_./-]+\.[a-zA-Z0-9]*[a-zA-Z][a-zA-Z0-9]*)")
RETURNCODE_RE = re.compile(r"<returncode>(\d+)</returncode>")


def classify_tool(command: str) -> str:
    """Classify the tool type from the bash command."""
    if FILE_WRITE_RE.search(command):
        return "file_write"
    if FILE_EDIT_RE.search(command):
        return "file_edit"
    if PIP_INSTALL_RE.search(command):
        return "shell_install"
    if PYTHON_EXEC_RE.search(command):
        return "shell_exec"
    return "shell_exec"


def extract_paths(text: str) -> list[str]:
    """Extract file paths from text."""
    filtered = []
    for m in PATH_RE.finditer(text):
        p = m.group(1)
        if p.count("/") < 1:
            continue
        if "http" in p or "www" in p:
            continue
        if p.startswith("//"):
            continue
        filtered.append(p)
    return list(set(filtered))

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class EditOp:
    """One ordered edit on a file."""

    op: str  # write | append | sed | str_replace | insert
    order: int
    data: dict


@dataclass
class FileHistory:
    """Chronological edits + view snapshots for one path."""

    ops: list[EditOp] = field(default_factory=list)
    views: list[tuple[int, str]] = field(default_factory=list)  # (order, snapshot)

    def add_view(self, order: int, content: str) -> None:
        self.views.append((order, content))


HistoryMap = dict[str, FileHistory]


@dataclass
class NormalizedStep:
    """One trajectory step: action + observation + thinking + metadata."""

    order: int
    action: str
    observation: str
    thinking: str
    tool_name: str = ""
    files_touched: list[str] = field(default_factory=list)
    exit_code: int | None = None
    # #1 (step dedup): when this step is the kept representative of a repeated
    # command, repeat_count > 1 and repeat_span = (first_round, last_round) of
    # the dropped repetitions. 1 / None for a step that ran once.
    repeat_count: int = 1
    repeat_span: tuple[int, int] | None = None


@dataclass
class NormalizedTrajectory:
    """Single-read result: steps (+ thinking) and per-path content history."""

    steps: list[NormalizedStep] = field(default_factory=list)
    content: HistoryMap = field(default_factory=dict)
    format: str = ""
    submission_diff: str | None = None


# ---------------------------------------------------------------------------
# Shell patterns
# ---------------------------------------------------------------------------

# heredoc openers — two orderings:
#   `cat [>>] PATH << DELIM`   and   `cat << DELIM [>>] PATH`
_HEREDOC_A = re.compile(r"cat\s*(>>?)\s*(\S+)\s*<<\s*['\"]?(\w+)['\"]?")
_HEREDOC_B = re.compile(r"cat\s*<<\s*['\"]?(\w+)['\"]?\s*(>>?)\s*(\S+)")
_BASH_BLOCK_RE = re.compile(r"```bash\n(.*?)```", re.DOTALL)
# `echo <payload> (>>|>) PATH` / `printf <payload> (>>|>) PATH` — anywhere in a
# line (handles ``&&``-chained appends like ``make install && echo ... >> ~/.bashrc``).
_ECHO_REDIRECT_RE = re.compile(r"""(?:echo|printf)\s+(.*?)(>>?)\s+([^\s|;&<>'"]+)""")
# Multi-line quoted echo/printf redirect: ``echo "...\n..." > PATH``. The
# per-line ``_ECHO_REDIRECT_RE`` misses these (echo and ``> PATH`` sit on
# different lines after splitting on ``\n``). Quoted payloads are bounded by
# the quote pair, so DOTALL is safe here (no over-match across commands).
_ML_ECHO_REDIRECT_RE = re.compile(
    r'''(?:echo|printf)\s+("([^"]*)"|'([^']*)')\s*(>>?)\s*([^\s|;&<>'"]+)''',
    re.DOTALL,
)
# Terminal editors that mutate a file in place (content not recoverable from
# the command — but recording an op marks the file ``modified`` so its
# post-edit view_snapshot is kept instead of filtered as noise).
_EDITOR_RE = re.compile(r"^(vi|vim|view|nano|ex|ed|emacs|micro)\s+([^\s|;&]+)")
# ``cp src dst`` / ``mv src dst`` — record an op on the destination.
_CP_MV_RE = re.compile(r"^(cp|mv)\s+(.+)$")
# Python file-writing calls inside heredoc bodies / ``python -c`` args.
# Literal-path forms only (the common case, e.g. ``open('runtime/x.c', 'w')``).
_PY_OPEN_RE = re.compile(
    r'''open\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]*)['"]'''
)
_PY_PATH_WRITE_RE = re.compile(
    r'''Path\s*\(\s*['"]([^'"]+)['"]\s*\)\.write_(?:text|bytes)\s*\('''
)
# Read-only commands whose stdout is a snapshot of ONE file (paired with the
# command's output as a view). Used by ``_detect_view_path``.
_VIEW_CMDS_FILE_LAST = ("cat", "head", "tail", "nl")

# apt/dnf/pip download-progress lines that leak into the mini-SWE cast/log blob.
# ``_gather_mini_shelllog`` builds a step per non-empty line that ``extract_paths``
# can mine a path from; apt progress rows like
#   ``0% [2 InRelease 2888 B/55.4 kB 5%]`` → garbage ``files_touched: ["/55.4"]``
# account for ~17% of events in noisy cases (blind-maze). Drop them before they
# become steps. Matched on the stripped line.
_DL_PROGRESS_RE = re.compile(
    r"\d+\s*%\s*\["            # apt/dnf: "12% [2 InRelease ..."
    r"|^\s*\[\d+\s"            # apt: "[3 InRelease ... " (no leading %)
    r"|\.deb\b|InRelease\b|Packages\.gz\b"
    r"|\b\d+(?:\.\d+)?\s*[kKMm]?B/s\b"   # download speed "55.4 kB/s"
    r"|^(?:Ign|Hit|Get|Fetched|Reading|Building|Selecting|Preparing|Unpacking|"
    r"Setting up|Processing|Remv|Downloading)\b"
)


def _norm(path: str) -> str:
    """Light path normalization: strip quotes/spaces and a leading ./"""
    p = path.strip().strip("'\"")
    if p.startswith("./"):
        p = p[2:]
    return p


def _record_echo_redirects(line: str, hist: HistoryMap, order: int) -> None:
    """Record ``echo/printf <payload> (>>|>) PATH`` writes for ANY path.

    Captures workspace-EXTERNAL edits the heredoc/sed parsers miss — most
    importantly ``echo "export PATH=..." >> ~/.bashrc``. The payload is taken
    from the command text (a provenance snapshot, not a replay of stdout), so
    it works even when the agent chains the append behind ``make install &&``.
    """
    for m in _ECHO_REDIRECT_RE.finditer(line):
        payload, redirect, path = m.group(1).strip(), m.group(2), m.group(3)
        if not path or path.startswith("&"):
            continue
        # strip one balanced surrounding quote pair from the payload
        if len(payload) >= 2 and payload[0] in "\"'" and payload[-1] == payload[0]:
            payload = payload[1:-1]
        op = "append" if redirect == ">>" else "write"
        # ``echo`` appends a trailing newline; ``printf`` does not, but a
        # newline here is harmless for a snapshot and keeps lines separable.
        content = payload + "\n"
        hist.setdefault(_norm(path), FileHistory()).ops.append(
            EditOp(op, order, {"content": content})
        )


def _record_python_writes(text: str, hist: HistoryMap, order_base: int) -> None:
    """Record ``open(PATH, 'w'/'a'/...)`` / ``Path(PATH).write_text`` calls.

    Catches files written by a python script run via heredoc or ``python -c``
    (e.g. fix-ocaml-gc's ``python3 <<EOF ... open('runtime/shared_heap.c','w')
    ... EOF``). Literal-path forms only; variable/path-join targets are missed.
    """
    for m in _PY_OPEN_RE.finditer(text):
        path, mode = m.group(1), (m.group(2) or "")
        if not path:
            continue
        if any(c in mode for c in "wax+"):
            # op="shell": we have no recovered content (the script writes the
            # file), so reconstruct() must not treat this as a write/append.
            hist.setdefault(_norm(path), FileHistory()).ops.append(
                EditOp("shell", order_base, {"via": "python_open", "mode": mode})
            )
    for m in _PY_PATH_WRITE_RE.finditer(text):
        path = m.group(1)
        hist.setdefault(_norm(path), FileHistory()).ops.append(
            EditOp("shell", order_base, {"via": "pathlib_write"})
        )


def _record_shell_mutations(text: str, hist: HistoryMap, order_base: int) -> None:
    """Record shell file mutations the per-line heredoc/sed/echo passes miss.

    Operates on the FULL block text (not per-line) so it catches multi-line
    constructs. Each recorded ``EditOp`` flows into ``edit_basenames`` in the
    extractor → ``modified=True`` → the file's view_snapshot survives the noise
    filter. Covers: multi-line quoted echo/printf redirects, terminal editors
    (vi/nano/...), ``cp``/``mv`` destinations, and python ``open('w')`` inside
    heredoc/``-c`` bodies.
    """
    # 1. multi-line quoted echo/printf redirect
    for m in _ML_ECHO_REDIRECT_RE.finditer(text):
        payload = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        redirect, path = m.group(4), m.group(5)
        if not path or path.startswith("&"):
            continue
        op = "append" if redirect == ">>" else "write"
        hist.setdefault(_norm(path), FileHistory()).ops.append(
            EditOp(op, order_base, {"content": payload + "\n", "via": "echo_ml"})
        )

    # 2. editors + cp/mv destinations (per-line)
    for i, line in enumerate(text.split("\n")):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        em = _EDITOR_RE.match(s)
        if em and not em.group(2).startswith("-"):
            hist.setdefault(_norm(em.group(2)), FileHistory()).ops.append(
                EditOp("shell", order_base + i, {"via": em.group(1)})
            )
            continue
        cm = _CP_MV_RE.match(s)
        if cm:
            # skip recursive/dir copies and glob args
            if any(tok in s for tok in (" -r", " -R", " -d")):
                continue
            try:
                toks = shlex.split(s, posix=True)
            except ValueError:
                continue
            pos = [t for t in toks[1:] if not t.startswith("-")]
            if len(pos) >= 2:
                dst = pos[-1]
                src = pos[0]
                if "*" not in dst and "*" not in src:
                    hist.setdefault(_norm(dst), FileHistory()).ops.append(
                        EditOp("shell", order_base + i, {"via": cm.group(1), "src": src})
                    )
            continue
        # sed -i with a NON-s/.../ subcommand (e.g. ``sed -i '324a\...' f``) —
        # the per-line sed branch only parses the ``s/old/new/`` form with
        # content; any other ``sed -i`` still mutates the file, so record a
        # shell op on the last positional to mark it modified.
        if s.startswith("sed ") or s.startswith("sed\t"):
            try:
                toks = shlex.split(s, posix=True)
            except ValueError:
                continue
            if "-i" in toks:
                pos = [t for t in toks[1:] if not t.startswith("-")]
                if pos:
                    dst = pos[-1]
                    if "*" not in dst and not dst.endswith("/"):
                        hist.setdefault(_norm(dst), FileHistory()).ops.append(
                            EditOp("shell", order_base + i, {"via": "sed_i"})
                        )

    # 3. python file writes inside heredoc bodies / `python -c` args
    _record_python_writes(text, hist, order_base)


def _detect_view_path(text: str) -> str | None:
    """If *text* is a single read-only command on ONE file, return that path.

    Extends bare ``cat`` view detection to the agent's verification reads
    (``head``/``tail``/``nl``/``sed -n``/``grep <single-file>``) so an
    external file the agent never ``cat``s but does ``grep`` after editing
    (e.g. ``grep -A5 ... /opt/flink/.../FileUploadHandler.java``) still gets a
    final-state snapshot. Returns None for edits (``sed -i``, redirects),
    pipes, heredocs, or multi-file commands — those aren't clean views.
    """
    s = text.strip()
    if not s or any(tok in s for tok in (";", "&&", "||", "|", "<", ">", "`", "<<")):
        return None
    try:
        toks = shlex.split(s, posix=True)
    except ValueError:
        return None
    if not toks:
        return None
    cmd = os.path.basename(toks[0])
    args = toks[1:]
    positional = [t for t in args if not t.startswith("-")]
    if cmd in _VIEW_CMDS_FILE_LAST:
        return _norm(positional[0]) if len(positional) == 1 else None
    if cmd == "sed":
        # ``sed -i`` is an EDIT (handled by the sed branch); only print/space
        # forms (``sed -n '5p' f``) are views, with the path as the last token.
        if "-i" in args:
            return None
        return _norm(positional[-1]) if len(positional) >= 2 else None
    if cmd in ("grep", "rg", "egrep", "fgrep"):
        # positional[0] is the pattern; exactly one file must follow.
        if len(positional) != 2:
            return None
        path = _norm(positional[1])
        return None if path.endswith("/") else path
    return None


# ---------------------------------------------------------------------------
# Terminal-block parsing (miniswe bash blocks, terminus2 keystrokes)
# ---------------------------------------------------------------------------


def _parse_terminal_block(text: str, hist: HistoryMap, order_base: int) -> str | None:
    """Extract heredoc writes + sed edits from a multi-line shell block.

    Returns the path of a bare ``cat PATH`` view command (if the whole block is
    just such a view), so the caller can pair it with the command's output.
    """
    lines = text.split("\n")
    # Full-block shell-mutation pass (multi-line echo redirects, vi/cp/mv,
    # python open('w')). Runs before the per-line heredoc/sed/echo passes —
    # additive only; duplicate ops on a path are harmless (edit_basenames
    # just needs ops non-empty to mark the file modified).
    _record_shell_mutations(text, hist, order_base)
    i = 0
    while i < len(lines):
        line = lines[i]

        # heredoc write / append (either argument ordering)
        ma = _HEREDOC_A.search(line)
        mb = _HEREDOC_B.search(line)
        m = ma or mb
        if m:
            if ma:
                redirect, path, delim = ma.group(1), ma.group(2), ma.group(3)
            else:
                delim, redirect, path = mb.group(1), mb.group(2), mb.group(3)
            body: list[str] = []
            j = i + 1
            while j < len(lines) and lines[j].strip() != delim:
                body.append(lines[j])
                j += 1
            fh = hist.setdefault(_norm(path), FileHistory())
            fh.ops.append(EditOp(
                "append" if redirect == ">>" else "write",
                order_base + i,
                {"content": "\n".join(body)},
            ))
            i = j + 1
            continue

        # sed -i edit
        sm = re.search(r"sed\s+-i\s+['\"]?(s(.)[^\"']*)['\"]?\s+(\S+)", line)
        if sm:
            expr, path = sm.group(1), sm.group(3)
            parsed = _parse_sed_expr(expr)
            if parsed:
                pat, repl, flags = parsed
                fh = hist.setdefault(_norm(path), FileHistory())
                fh.ops.append(EditOp("sed", order_base + i,
                                     {"pattern": pat, "repl": repl, "flags": flags}))

        # echo/printf redirect (e.g. `echo "export PATH=..." >> ~/.bashrc`) —
        # captures workspace-EXTERNAL appends the heredoc/sed branches miss.
        _record_echo_redirects(line, hist, order_base + i)

        i += 1

    return _detect_view_path(text)


def _parse_sed_expr(expr: str) -> tuple[str, str, str] | None:
    """Parse ``s/old/new/[flags]`` → (pattern, replacement, flags)."""
    if not expr or expr[0] != "s" or len(expr) < 2:
        return None
    delim = expr[1]
    parts = expr[2:].split(delim)
    if len(parts) < 2:
        return None
    return parts[0], parts[1] if len(parts) > 1 else "", parts[2] if len(parts) > 2 else ""


def _apply_sed(content: str, pattern: str, repl: str, flags: str) -> str:
    """Apply one sed substitution. BRE→Python-regex approximation."""
    try:
        count = 0 if "g" in flags else 1
        return re.sub(pattern, repl if repl is not None else "", content, count=count)
    except re.error:
        return content


# ---------------------------------------------------------------------------
# Thinking extraction
# ---------------------------------------------------------------------------


def _miniswe_thinking(content: str) -> str:
    """miniswe: text before the first ```bash block, strip ``THOUGHT:`` prefix."""
    idx = content.find("```bash")
    head = content[:idx].strip() if idx != -1 else content.strip()
    if head.upper().startswith("THOUGHT:"):
        head = head[len("THOUGHT:"):].strip()
    return head


def _terminus2_json(content) -> dict | None:
    """Parse the embedded JSON object from a terminus2 assistant message."""
    if not isinstance(content, str):
        return None
    for m in re.finditer(r"\{", content):
        try:
            obj = json.loads(content[m.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


def _terminus2_thinking(obj: dict | None) -> str:
    """terminus2: concatenate ``analysis`` and ``plan``."""
    if not obj:
        return ""
    parts = []
    if obj.get("analysis"):
        parts.append(str(obj["analysis"]).strip())
    if obj.get("plan"):
        parts.append("Plan: " + str(obj["plan"]).strip())
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Format-specific gatherers — each returns (steps, content)
# ---------------------------------------------------------------------------


def _gather_miniswe(path: str) -> tuple[list[NormalizedStep], HistoryMap]:
    data = json.loads(_read(path))
    messages = data.get("messages", []) if isinstance(data, dict) else []
    steps: list[NormalizedStep] = []
    hist: HistoryMap = {}
    order = 0
    for i, msg in enumerate(messages):
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content", "") or ""
        blocks = _BASH_BLOCK_RE.findall(content)
        if not blocks:
            continue
        thinking = _miniswe_thinking(content)
        # following user message carries <output> + <returncode>
        user_out, exit_code = "", None
        if i + 1 < len(messages) and messages[i + 1].get("role") == "user":
            uc = messages[i + 1].get("content", "") or ""
            om = re.search(r"<output>(.*?)</output>", uc, re.DOTALL)
            if om:
                user_out = om.group(1)
            rc = RETURNCODE_RE.search(uc)
            if rc:
                exit_code = int(rc.group(1))
        for block in blocks:
            base = order * 1000
            view_path = _parse_terminal_block(block, hist, base)
            if view_path and user_out:
                hist.setdefault(view_path, FileHistory()).add_view(base, _clean_view(user_out))
            steps.append(NormalizedStep(
                order=order, action=block.strip(), observation=user_out,
                thinking=thinking, tool_name=classify_tool(block),
                files_touched=extract_paths(block), exit_code=exit_code,
            ))
            order += 1
    return steps, hist


def _apply_sweagent_action(action: str, obs: str, hist: HistoryMap, order: int) -> None:
    """Record content ops from a sweagent ``str_replace_editor`` action."""
    try:
        toks = shlex.split(action, posix=True)
    except ValueError:
        toks = action.split()
    if len(toks) < 2 or toks[0] != "str_replace_editor":
        return
    sub = toks[1]
    kv = _kv_args(toks)
    target = kv.get("--path") or (toks[2] if len(toks) > 2 else None)
    if not target:
        return
    fh = hist.setdefault(_norm(target), FileHistory())
    if sub == "create" and "--file_text" in kv:
        fh.ops.append(EditOp("write", order, {"content": kv["--file_text"]}))
    elif sub == "str_replace":
        fh.ops.append(EditOp("str_replace", order,
                             {"old": kv.get("--old_str", ""), "new": kv.get("--new_str", "")}))
    elif sub == "insert":
        fh.ops.append(EditOp("insert", order,
                             {"line": _to_int(kv.get("--insert_line")),
                              "text": kv.get("--file_text", "")}))
    elif sub == "view" and obs and os.path.splitext(target)[1]:
        fh.add_view(order, _clean_view(obs))


def _gather_sweagent(path: str) -> tuple[list[NormalizedStep], HistoryMap]:
    data = json.loads(_read(path))
    trajectory = data.get("trajectory", []) if isinstance(data, dict) else []
    steps: list[NormalizedStep] = []
    hist: HistoryMap = {}
    for order, entry in enumerate(trajectory):
        if not isinstance(entry, dict):
            continue
        action = entry.get("action", "") or ""
        if not action.strip():
            continue
        obs = entry.get("observation", "") or ""
        thinking = (entry.get("thought", "") or "").strip()
        _apply_sweagent_action(action, obs, hist, order)
        steps.append(NormalizedStep(
            order=order, action=action, observation=obs, thinking=thinking,
            tool_name=classify_tool(action), files_touched=extract_paths(action),
            exit_code=None,  # sweagent does not structure exit codes reliably
        ))
    return steps, hist


def _content_to_text(content) -> str:
    """Flatten a message body to a plain string.

    Handles OpenAI-style multipart ``content`` (a list of ``{type, text}`` /
    tool-result parts) as well as plain strings.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for piece in content:
            if isinstance(piece, str):
                parts.append(piece)
            elif isinstance(piece, dict):
                t = piece.get("text")
                if isinstance(t, str):
                    parts.append(t)
                else:
                    inner = piece.get("content") or piece.get("output")
                    if isinstance(inner, str):
                        parts.append(inner)
        return "\n".join(parts)
    return ""


def _terminus2_keystrokes(obj: dict | None) -> list[str]:
    """``commands[].keystrokes`` strings from a parsed terminus2 message."""
    if not obj or not isinstance(obj.get("commands"), list):
        return []
    out: list[str] = []
    for cmd in obj["commands"]:
        ks = cmd.get("keystrokes", "") if isinstance(cmd, dict) else ""
        if isinstance(ks, str) and ks.strip():
            out.append(ks)
    return out


def _gather_terminus2_dir(episode_parent: str) -> tuple[list[NormalizedStep], HistoryMap]:
    """Parse every ``episode-*/debug.json`` under *episode_parent*."""
    steps: list[NormalizedStep] = []
    hist: HistoryMap = {}
    order = 0
    for ep in sorted(glob.glob(os.path.join(episode_parent, "episode-*"))):
        debug = os.path.join(ep, "debug.json")
        if not os.path.isfile(debug):
            continue
        try:
            data = json.loads(_read(debug))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        messages = data.get("input") or data.get("messages") or []
        if not isinstance(messages, list):
            continue
        for i, msg in enumerate(messages):
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            obj = _terminus2_json(msg.get("content", ""))
            keystrokes = _terminus2_keystrokes(obj)
            if not keystrokes:
                continue
            thinking = _terminus2_thinking(obj)
            user_out = ""
            if i + 1 < len(messages) and messages[i + 1].get("role") == "user":
                user_out = _content_to_text(messages[i + 1].get("content", "")).strip()
            base = order * 1000
            block = "\n".join(keystrokes)
            view_path = _parse_terminal_block(block, hist, base)
            if view_path and user_out:
                hist.setdefault(view_path, FileHistory()).add_view(base, _clean_view(user_out))
            steps.append(NormalizedStep(
                order=order, action=block, observation=user_out, thinking=thinking,
                tool_name=classify_tool(block), files_touched=extract_paths(block),
                exit_code=None,  # terminus2 terminal output has no structured exit code
            ))
            order += 1
    return steps, hist


def _apply_openhands_edit(args: dict, hist: HistoryMap, order: int) -> None:
    """Record content ops from an openhands ``edit`` action."""
    path = args.get("path")
    if not path:
        return
    fh = hist.setdefault(_norm(path), FileHistory())
    cmd = args.get("command")
    if cmd == "create" and args.get("file_text") is not None:
        fh.ops.append(EditOp("write", order, {"content": args["file_text"]}))
    elif cmd == "str_replace":
        fh.ops.append(EditOp("str_replace", order,
                             {"old": args.get("old_str") or "", "new": args.get("new_str") or ""}))
    elif cmd == "insert":
        fh.ops.append(EditOp("insert", order,
                             {"line": _to_int(args.get("insert_line")) or 0,
                              "text": args.get("new_str") or args.get("str") or ""}))


def _oh_extras(obs: dict) -> dict:
    """An openhands observation's ``extras`` as a dict.

    Normally already a dict in the stored event; fall back to ``ast.literal_eval``
    for archives that store it as a Python-repr string.
    """
    if not isinstance(obs, dict):
        return {}
    ex = obs.get("extras")
    if isinstance(ex, dict):
        return ex
    if isinstance(ex, str) and ex:
        try:
            v = ast.literal_eval(ex)
            return v if isinstance(v, dict) else {}
        except (ValueError, SyntaxError):
            return {}
    return {}


def _load_openhands_events(path: str) -> list[dict]:
    """Load the OpenHands event list from a directory of per-event files OR a
    single ``list[event]`` JSON file (GPT-5 verified bucket uuid dump).
    """
    if os.path.isdir(path):
        files = sorted(
            glob.glob(os.path.join(path, "*.json")),
            key=lambda p: _to_int(os.path.basename(p).split(".")[0]) or 0,
        )
        events: list[dict] = []
        for f in files:
            try:
                events.append(json.loads(_read(f)))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
        return events
    # single file: the uuid dump is a list[event]; a per-event file is one dict
    # (fall back to loading its sibling files from the events/ directory).
    try:
        data = json.loads(_read(path))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return []
    if isinstance(data, list):
        return [e for e in data if isinstance(e, dict)]
    if isinstance(data, dict):
        d = os.path.dirname(path)
        if d and d != path and os.path.isdir(d):
            return _load_openhands_events(d)
        return [data]
    return []


def _gather_openhands(path: str) -> tuple[list[NormalizedStep], HistoryMap]:
    """Parse OpenHands events from a directory of per-event files OR a single
    ``list[event]`` JSON file (sorted by numeric id)."""
    events = _load_openhands_events(path)
    by_id = {e.get("id"): e for e in events if isinstance(e, dict)}
    # An action event (cause=None) and its observation are paired by the
    # observation's ``cause`` == the action's ``id``. Key observations by the
    # action id that produced them (the previous by_id.get(cause) lookup was
    # a no-op for actions, since action.cause is None).
    obs_by_cause: dict = {}
    for e in events:
        if isinstance(e, dict) and e.get("cause") is not None and e.get("observation") is not None:
            obs_by_cause.setdefault(e["cause"], e)
    steps: list[NormalizedStep] = []
    hist: HistoryMap = {}
    pending_thought = ""  # roll a `think` action's thought onto the next real step
    for order, e in enumerate(events):
        action = e.get("action")
        args = e.get("args") or {}
        if not isinstance(args, dict):
            continue
        thinking = (args.get("thought") or "").strip()

        if action == "think":
            if thinking:
                pending_thought = (pending_thought + "\n" + thinking).strip() if pending_thought else thinking
            continue
        if action not in ("edit", "read", "run"):
            continue

        eff_thinking = thinking or pending_thought
        pending_thought = ""
        obs_event = obs_by_cause.get(e.get("id"), {})
        obs_content = obs_event.get("content") if isinstance(obs_event, dict) else ""
        exit_code = None
        if isinstance(obs_event, dict):
            meta = _oh_extras(obs_event).get("metadata") or {}
            exit_code = meta.get("exit_code") if isinstance(meta, dict) else None

        # op/view order encoding (step*1000 + line offset) — matches miniswe so
        # trajectory indexing can recover the round from an op's order.
        base = order * 1000

        if action == "edit":
            path = args.get("path", "")
            _apply_openhands_edit(args, hist, base)
            # The paired observation's extras.new_content is the authoritative
            # full post-edit file content. Record it as a `write` so the final
            # state survives reconstruct even when the edit was a str_replace on
            # a pre-existing file — without a prior write base, str_replace is
            # silently dropped by reconstruct, yielding 0 deltas. This is the
            # root cause of the openhands zero-delta cases (no submission_diff
            # backstop, so the trajectory is the only content source).
            new_content = _oh_extras(obs_event).get("new_content")
            if path and new_content:
                hist.setdefault(_norm(path), FileHistory()).ops.append(
                    EditOp("write", base, {"content": new_content})
                )
            steps.append(NormalizedStep(
                order=order, action=f"edit {args.get('command','')} {path}",
                observation="", thinking=eff_thinking, tool_name="file_edit",
                files_touched=[path] if path else [], exit_code=None,
            ))
        elif action == "read":
            path = args.get("path", "")
            if path and obs_content:
                hist.setdefault(_norm(path), FileHistory()).add_view(base, _clean_view(obs_content))
            steps.append(NormalizedStep(
                order=order, action=f"read {path}", observation=obs_content or "",
                thinking=eff_thinking, tool_name="file_view",
                files_touched=[path] if path else [], exit_code=None,
            ))
        elif action == "run":
            cmd = args.get("command", "") or ""
            # Parse the shell command for file edits (sed -i, echo>>) and read
            # views (cat/grep/head/...) — same engine as miniswe terminal blocks.
            # Captures edits/views the dedicated edit/read actions don't cover,
            # incl. workspace-EXTERNAL edits like ``echo >> ~/.bashrc``.
            view_path = _parse_terminal_block(cmd, hist, base)
            if view_path and obs_content:
                hist.setdefault(view_path, FileHistory()).add_view(base, _clean_view(obs_content))
            steps.append(NormalizedStep(
                order=order, action=cmd, observation=obs_content or "",
                thinking=eff_thinking, tool_name=classify_tool(cmd),
                files_touched=extract_paths(cmd), exit_code=exit_code,
            ))
    return steps, hist


# ---------------------------------------------------------------------------
# OpenHands "verified" LLM-call transcripts (tensorblock__gpt-5-*.json)
# ---------------------------------------------------------------------------
# Each file is one litellm API-call dump: {messages, response, args, kwargs,
# timestamp, cost}. The assistant turn carries tool_calls (execute_bash /
# str_replace_editor / read_file / think / task_tracker / finish); the next
# ``tool`` message is its result (matched by tool_call_id). The file with the
# most messages holds the complete conversation, so we parse that one.

_OH_EXIT_RE = re.compile(r"(?:exit[_ ]?code|return[_ ]?code)\D{0,3}(\d{1,3})", re.I)


def _extract_tool_text(content) -> str:
    """Flatten a chat message ``content`` (str or list[{type:text,text}]) to text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                parts.append(b.get("text", "") or b.get("content", "") or "")
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(parts)
    return str(content)


def _parse_oh_exit_code(obs: str) -> int | None:
    m = _OH_EXIT_RE.search(obs or "")
    return int(m.group(1)) if m else None


def _gather_openhands_transcript(dir_path: str) -> tuple[list[NormalizedStep], HistoryMap]:
    """Parse the most-complete litellm conversation dump in *dir_path*.

    Covers both the verified bucket (``tensorblock__gpt-5-*.json``) and the poly
    bucket (``gpt-5-*.json``) — same litellm schema, different filename prefix.
    Each file is one API-call dump; the one with the most messages is complete.
    """
    files = []
    for pat in ("tensorblock__*.json", "gpt-5-*.json"):
        files.extend(glob.glob(os.path.join(dir_path, pat)))
    best_obj: dict | None = None
    best_n = -1
    for f in files:
        try:
            o = json.loads(_read(f))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            continue
        ms = o.get("messages")
        n = len(ms) if isinstance(ms, list) else 0
        if n > best_n:
            best_n, best_obj = n, o
    if best_obj is None:
        return [], {}
    return _parse_openhands_conversation(best_obj)


def _parse_openhands_conversation(obj: dict) -> tuple[list[NormalizedStep], HistoryMap]:
    """Walk one transcript's messages → NormalizedSteps + FileHistory."""
    msgs = obj.get("messages") or []

    # tool_call_id → observation text (role=tool messages)
    obs_by_id: dict[str, str] = {}
    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "tool":
            tcid = m.get("tool_call_id")
            if tcid:
                obs_by_id[tcid] = _extract_tool_text(m.get("content"))

    # collect (name, args, obs) for every assistant tool_call, in order
    calls: list[tuple[str, dict, str]] = []

    def collect(msg: dict) -> None:
        for tc in (msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            raw = fn.get("arguments")
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw or {})
            except (json.JSONDecodeError, ValueError):
                args = {}
            if not isinstance(args, dict):
                args = {}
            calls.append((name, args, obs_by_id.get(tc.get("id"), "")))

    for m in msgs:
        if isinstance(m, dict) and m.get("role") == "assistant":
            collect(m)
    # the file's own response is the final assistant turn (no observation)
    resp = obj.get("response") or {}
    for ch in (resp.get("choices") or []):
        collect((ch or {}).get("message") or {})

    steps: list[NormalizedStep] = []
    hist: HistoryMap = {}
    order = 0
    pending_thought = ""
    for name, args, obs in calls:
        if name == "think":
            t = (args.get("thought") or args.get("content") or "").strip()
            if t:
                pending_thought = (
                    (pending_thought + "\n" + t).strip() if pending_thought else t
                )
            continue
        if not name or name in ("task_tracker", "finish"):
            continue
        eff_thinking = pending_thought
        pending_thought = ""

        base = order * 1000  # op/view order encoding — matches miniswe/events

        if name == "execute_bash":
            cmd = args.get("command", "") or ""
            # Parse the shell command for edits (sed -i, echo>>) and read views
            # (cat/grep/head/...) — same engine as the events ``run`` action.
            view_path = _parse_terminal_block(cmd, hist, base)
            if view_path and obs:
                hist.setdefault(view_path, FileHistory()).add_view(base, _clean_view(obs))
            steps.append(NormalizedStep(
                order=order, action=cmd, observation=obs,
                thinking=eff_thinking, tool_name=classify_tool(cmd),
                files_touched=extract_paths(cmd), exit_code=_parse_oh_exit_code(obs),
            ))
            order += 1
        elif name == "str_replace_editor":
            path = args.get("path", "") or ""
            _apply_openhands_edit(args, hist, base)  # same schema as events
            steps.append(NormalizedStep(
                order=order, action=f"edit {args.get('command', '')} {path}",
                observation=obs, thinking=eff_thinking, tool_name="file_edit",
                files_touched=[path] if path else [], exit_code=None,
            ))
            order += 1
        elif name in ("read_file", "read", "view_file"):
            path = args.get("path", "") or ""
            if path and obs:
                hist.setdefault(_norm(path), FileHistory()).add_view(base, _clean_view(obs))
            steps.append(NormalizedStep(
                order=order, action=f"read {path}", observation=obs,
                thinking=eff_thinking, tool_name="file_view",
                files_touched=[path] if path else [], exit_code=None,
            ))
            order += 1
        else:
            cmd = args.get("command", "") or json.dumps(args)[:200]
            steps.append(NormalizedStep(
                order=order, action=f"{name} {cmd}", observation=obs,
                thinking=eff_thinking, tool_name=name,
                files_touched=extract_paths(cmd), exit_code=None,
            ))
            order += 1

    return steps, hist


# ---------------------------------------------------------------------------
# Shared small helpers
# ---------------------------------------------------------------------------


def _kv_args(toks: list[str]) -> dict[str, str]:
    """Pair ``--flag value`` tokens into a dict."""
    out: dict[str, str] = {}
    i = 0
    while i < len(toks):
        if toks[i].startswith("--") and i + 1 < len(toks):
            out[toks[i]] = toks[i + 1]
            i += 2
        else:
            i += 1
    return out


def _to_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


_NARRATION_RE = re.compile(
    r"^(?:Here's the result of running .* on \S+:"
    r"|Here are the results.*:"
    r"|Viewing \S+.*:"
    r"|cat\s+\S+"
    r"|\S+\s*\(lines \d+-\d+\):)\s*$"
)


def _clean_view(obs: str) -> str:
    """Strip leading narration lines and ``cat -n`` numeric prefixes."""
    lines = obs.split("\n")
    while lines and _NARRATION_RE.match(lines[0].rstrip()):
        lines.pop(0)
    non_empty = [l for l in lines if l.strip()]
    if non_empty and all(re.match(r"\s*\d+[\t|]", l) for l in non_empty):
        lines = [re.sub(r"^\s*\d+[\t|]", "", l, count=1) for l in lines]
    return "\n".join(lines).strip("\n")


def _read(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


# ---------------------------------------------------------------------------
# Normalization entry point
# ---------------------------------------------------------------------------


# ANSI / asciinema helpers for the mini-SWE cast/log fallback (Fix 2). The cast
# records the OUTER terminal; the agent's commands live in the rendered ``o``
# stream, so we de-ANSI and run the shell-block engine over the whole blob.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b[()][AB012]|\x1b[=>]|\x1b.")


def _read_mini_transcript(path: str) -> str:
    """Read an asciinema v2 ``agent.cast`` (join ``o`` events) or flat
    ``agent.log`` transcript into a single de-ANSI'd text blob."""
    base = os.path.basename(path).lower()
    if base == "agent.cast":
        parts: list[str] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for ln in f:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        ev = json.loads(ln)
                    except (json.JSONDecodeError, ValueError):
                        continue
                    if isinstance(ev, list) and len(ev) >= 3 and ev[1] == "o" \
                            and isinstance(ev[2], str):
                        parts.append(ev[2])
        except OSError:
            return ""
        return _ANSI_RE.sub("", "".join(parts))
    try:
        return _ANSI_RE.sub("", _read(path))
    except (OSError, UnicodeDecodeError):
        return ""


# ``mini … -t '<task prompt>'`` / ``--task '<…>'`` launch argument: the
# shell-quoted task text is NOT something the agent executed — its example
# commands (``echo "hello world" > hello.html``, ``curl http://server:8080/…``)
# get mined as real edits by ``extract_paths`` / ``_ECHO_REDIRECT_RE`` when
# ``mini.traj.json`` is absent and we fall back to the shelllog, fabricating
# atoms from the instruction (e.g. configure-git-webserver: a phantom
# ``hello.html`` file_add with content ``"hello world\n"`` plus a
# ``/hello.html`` files_touched mined from the curl URL). A single-quoted shell
# string embeds a literal quote via the ``'"'"'`` idiom, so the body is runs of
# ``[^']+`` glued by that exact 5-char sequence; the token ends at a quote
# followed by a shell boundary (so a non-terminated quote never nukes the blob).
_MINI_TASK_ARG_RE = re.compile(
    r"""(?:-t|--task)[ \t]+"""
    r"""(?:'(?:[^']+|'"'"')*'"""   # single-quoted (multiline), '"'"' quote-escape glue
    r"""|"(?:[^"\\]|\\.)*")"""     # double-quoted, backslash escapes
    r"""(?=[\s;&|)]|$)"""          # closed quote must sit at a shell boundary
)


def _gather_mini_shelllog(path: str) -> tuple[list[NormalizedStep], HistoryMap]:
    """Parse a mini-SWE ``agent.cast`` / ``agent.log`` when ``mini.traj.json``
    is absent (Fix 2). The agent's commands live in the rendered terminal
    stream — we de-ANSI it and run the shell-block engine over the whole blob
    to recover file mutations (echo>/sed -i/cp/heredoc/python-open) + views.

    Best-effort: observations are noisy, so any recovered content is
    view_snapshot-grade. Steps are the command-bearing lines (for round
    association); the delta is driven by the harvested ``FileHistory``.
    """
    text = _read_mini_transcript(path)
    if not text:
        return [], {}
    # Drop the ``-t '<task prompt>'`` launch argument — it is instruction text,
    # not agent actions, and its example commands would otherwise be mined as
    # phantom edits (see _MINI_TASK_ARG_RE). Applied before BOTH the full-blob
    # shell pass and the per-line path mining so neither sees the task examples.
    text = _MINI_TASK_ARG_RE.sub(" ", text)
    hist: HistoryMap = {}
    # One full-blob pass catches multi-line heredocs / echo redirects and the
    # shell-mutation detectors (cp/mv, sed -i, vi, python open) in _record_shell_mutations.
    _parse_terminal_block(text, hist, 0)
    steps: list[NormalizedStep] = []
    for i, line in enumerate(text.split("\n")):
        s = line.strip()
        if not s:
            continue
        # Drop apt/dnf/pip download-progress rows — they aren't agent commands,
        # yet ``extract_paths`` mines garbage paths (e.g. "/55.4") from them.
        if _DL_PROGRESS_RE.search(s):
            continue
        ft = extract_paths(s)
        if not ft:
            continue
        steps.append(NormalizedStep(
            order=i, action=s, observation="",
            thinking="", tool_name=classify_tool(s),
            files_touched=ft, exit_code=None,
        ))
    return steps, hist


def _peek_is_oh_event_list(path: str) -> bool:
    """Lightweight check: is *path* a JSON ``list`` of OpenHands event dicts?

    The GPT-5 verified bucket ships the event stream as one uuid-named
    ``list[event]`` JSON (schema ``{id,timestamp,source,message,action,args}``)
    instead of per-event ``events/*.json`` files. We bound the read (first 8 KB)
    so this stays cheap; a list whose first element is a dict carrying
    ``action``/``source`` is decisive.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(8192).decode("utf-8", errors="replace")
    except OSError:
        return False
    s = head.lstrip()
    if not s.startswith("["):
        return False
    # OH event key order is id, timestamp, source, <huge message>, action, args —
    # so ``action`` may sit past the first 8 KB. ``timestamp``+``source`` appear
    # in the first ~100 bytes and are decisive for an event list.
    return '"timestamp"' in s and '"source"' in s


def _detect(path: str) -> str:
    base = os.path.basename(path).lower()
    if base == "mini.traj.json":
        return "mini_traj"
    if base.endswith(".traj.json"):
        return "swebench_traj"
    if base.endswith(".traj"):
        return "sweagent_json_traj"
    if base == "debug.json":
        return "terminus2_debug"
    if "tensorblock__" in base or (base.startswith("gpt-5-") and base.endswith(".json")):
        return "openhands_transcript"
    if os.sep + "events" + os.sep in path:
        return "openhands_events"
    # mini-SWE cast/log fallback (no mini.traj.json) — parsed by
    # _gather_mini_shelllog.
    if base in ("agent.cast", "agent.log"):
        return "mini_shelllog"
    # openhands single-file event list (uuid-named list[event] JSON).
    if base.endswith(".json") and _peek_is_oh_event_list(path):
        return "openhands_events"
    return ""


def _read_submission(traj_log_path: str) -> str | None:
    """``info.submission`` from a trajectory JSON (sweagent/miniswe)."""
    try:
        data = json.loads(_read(traj_log_path))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    sub = (data.get("info") or {}).get("submission", "") if isinstance(data, dict) else ""
    return sub if sub and sub.strip() else None


def normalize(traj_log_path: str | None) -> NormalizedTrajectory:
    """Single-read normalization: steps (with thinking) + content + submission.

    Returns an empty :class:`NormalizedTrajectory` on any failure.
    """
    if not traj_log_path or not os.path.isfile(traj_log_path):
        return NormalizedTrajectory()
    fmt = _detect(traj_log_path)
    try:
        if fmt in ("mini_traj", "swebench_traj"):
            steps, hist = _gather_miniswe(traj_log_path)
        elif fmt == "sweagent_json_traj":
            steps, hist = _gather_sweagent(traj_log_path)
        elif fmt == "terminus2_debug":
            parent = os.path.dirname(os.path.dirname(traj_log_path))
            steps, hist = _gather_terminus2_dir(parent)
        elif fmt == "openhands_events":
            steps, hist = _gather_openhands(traj_log_path)
        elif fmt == "openhands_transcript":
            steps, hist = _gather_openhands_transcript(os.path.dirname(traj_log_path))
        elif fmt == "mini_shelllog":
            steps, hist = _gather_mini_shelllog(traj_log_path)
        else:
            return NormalizedTrajectory()
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return NormalizedTrajectory()
    steps = _dedup_repeated_steps(steps)
    return NormalizedTrajectory(
        steps=steps, content=hist, format=fmt,
        submission_diff=_read_submission(traj_log_path) if fmt in
        ("mini_traj", "swebench_traj", "sweagent_json_traj") else None,
    )


def _dedup_repeated_steps(steps: list[NormalizedStep]) -> list[NormalizedStep]:
    """Collapse non-consecutive repeated commands to representative steps (#1).

    A verbose agent (notably terminus2×Qwen) re-issues the same command hundreds
    to thousands of times, *interleaved* with other work — e.g. ``python
    test_outputs.py`` ×1284 scattered across the trajectory. Consecutive-run
    folding barely helps; the redundancy is global. For each distinct
    ``(action, tool_name)`` key we keep at most:

      * the **first** occurrence (annotated ``repeat_count`` + ``repeat_span``
        so the reviewer sees "ran N× across rounds X–Y"),
      * the **last** occurrence (its observation is the final result),

    and always keep every **failure** (exit_code != 0) and every command that
    ran only once. ``order`` is preserved on kept steps so round-id mapping
    against ``FileHistory`` ops (``order // 1000 + 1``) stays consistent.

    Content recovery (``FileHistory`` ops) is untouched — ops are recorded during
    gather, independent of this steps list — so this only removes redundant
    *events*, never file content.
    """
    if not steps:
        return steps
    from collections import defaultdict

    positions: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i, s in enumerate(steps):
        positions[(s.action, s.tool_name)].append(i)

    keep: set[int] = set()
    reps: dict[int, tuple[int, int, int]] = {}  # idx -> (count, first_round, last_round)
    for idxs in positions.values():
        if len(idxs) == 1:
            keep.add(idxs[0])
            continue
        keep.add(idxs[0])   # first (intent)
        keep.add(idxs[-1])  # last  (final state)
        first, last = idxs[0], idxs[-1]
        reps[first] = (len(idxs), steps[first].order + 1, steps[last].order + 1)

    for i, s in enumerate(steps):
        if s.exit_code is not None and s.exit_code != 0:
            keep.add(i)  # never drop a failure

    from dataclasses import replace
    out: list[NormalizedStep] = []
    for i, s in enumerate(steps):
        if i not in keep:
            continue
        if i in reps:
            count, rfirst, rlast = reps[i]
            s = replace(s, repeat_count=count, repeat_span=(rfirst, rlast))
        out.append(s)
    return out


# ---------------------------------------------------------------------------
# Reconstruction (final-state + provenance)
# ---------------------------------------------------------------------------


def reconstruct(fh: FileHistory) -> tuple[str | None, str, bool]:
    """Replay ops to obtain the final state, a provenance tag, and a staleness flag.

    Returns ``(content, tag, stale)`` where tag is one of ``write_payload`` /
    ``replayed`` / ``view_snapshot`` / ``""`` (no content), and ``stale`` is True
    when the reconstructed content is a PRE-subprocess snapshot — i.e. a later
    ``shell`` op (``python open('w')`` / ``pathlib.write`` / ``sed -i`` / editor /
    ``cp``/``mv``) rewrote the file AFTER the last content-bearing op we could
    replay, so the bytes the agent ultimately submitted are unrecoverable from
    the trajectory (the writing script's output was never captured). The caller
    should mark the atom so the reviewer does not treat the snapshot as final.
    """
    content: str | None = None
    edits_applied = False
    last_op_order = -1

    for op in sorted(fh.ops, key=lambda o: o.order):
        if op.op == "write":
            content = op.data["content"]
            edits_applied = False
            last_op_order = op.order
        elif op.op == "append":
            content = (content or "") + op.data["content"]
            last_op_order = op.order
        elif op.op == "sed" and content is not None:
            new = _apply_sed(content, op.data["pattern"], op.data["repl"], op.data["flags"])
            if new != content:
                edits_applied = True
            content = new
            last_op_order = op.order
        elif op.op == "str_replace" and content is not None and op.data.get("old"):
            if op.data["old"] in content:
                content = content.replace(op.data["old"], op.data["new"] or "", 1)
                edits_applied = True
            last_op_order = op.order
        elif op.op == "insert" and content is not None:
            lines = content.split("\n")
            lines.insert(min(op.data["line"], len(lines)), op.data["text"])
            content = "\n".join(lines)
            edits_applied = True
            last_op_order = op.order

    # A later view supersedes only when (a) edits followed the last write so the
    # write is stale, and (b) the view is not a partial/paginated snapshot.
    view_content: str | None = None
    view_order = -1
    if fh.views:
        view_order, view_content = max(fh.views, key=lambda v: v[0])
    view_complete = view_content is not None and (
        content is None or len(view_content) >= 0.8 * len(content)
    )
    if view_content is not None and view_order > last_op_order and edits_applied and view_complete:
        return view_content, "view_snapshot", False
    # Issue B: a contentless ``shell`` op (subprocess write) after the last
    # replayable op means the captured content is a pre-script snapshot.
    stale = content is not None and any(
        op.op == "shell" and op.order > last_op_order for op in fh.ops
    )
    if content is not None:
        return content, "replayed" if edits_applied else "write_payload", stale
    if view_content is not None:
        return view_content, "view_snapshot", False
    return None, "", False


# ---------------------------------------------------------------------------
# Standalone command-line interface for the review archive
# ---------------------------------------------------------------------------

def _step_to_dict(step: NormalizedStep) -> dict:
    return {
        "order": step.order,
        "action": step.action,
        "observation": step.observation,
        "thinking": step.thinking,
        "tool_name": step.tool_name,
        "files_touched": step.files_touched,
        "exit_code": step.exit_code,
        "repeat_count": step.repeat_count,
        "repeat_span": step.repeat_span,
    }


def _history_to_dict(history: HistoryMap) -> dict:
    out = {}
    for path, fh in history.items():
        content, tag, stale = reconstruct(fh)
        out[path] = {
            "ops": [{"op": op.op, "order": op.order, "data": op.data} for op in fh.ops],
            "views": [{"order": order, "content": content} for order, content in fh.views],
            "reconstructed_content": content,
            "provenance": tag,
            "stale": stale,
        }
    return out


def _main_cli() -> None:
    import argparse
    from pathlib import Path
    parser = argparse.ArgumentParser(description="Normalize one coding-agent trajectory file or directory.")
    parser.add_argument("trajectory", nargs="?", help="Path to a trajectory file or directory")
    parser.add_argument("--summary", action="store_true", help="Print a compact summary instead of full JSON")
    parser.add_argument("--out", help="Write normalized JSON to this path")
    args = parser.parse_args()
    if not args.trajectory:
        parser.print_help()
        return
    nt = normalize(args.trajectory)
    payload = {
        "format": nt.format,
        "step_count": len(nt.steps),
        "content_path_count": len(nt.content),
        "submission_diff_present": nt.submission_diff is not None,
        "steps": [_step_to_dict(s) for s in nt.steps],
        "content": _history_to_dict(nt.content),
        "submission_diff": nt.submission_diff,
    }
    if args.summary:
        print(json.dumps({k: payload[k] for k in ["format", "step_count", "content_path_count", "submission_diff_present"]}, indent=2))
    elif args.out:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {args.out}")
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    _main_cli()
