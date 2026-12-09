#!/usr/bin/env python3
"""Claude Code hook for the code-organization rules.

PreToolUse (Write|Edit): check new code files and growth of oversized files.
PreToolUse (any tool, incl. Bash): remember which opted-in repos this session touches.
Stop: in every repo the session touched, check new or renamed code files (however they
were made: Write, shell, git mv, committed or not) and growth of files past ~700 lines.

Two installs, one active at a time:
- user level (`code_org_hook.py --global` in ~/.claude/settings.json, from the vault's
  install.sh): runs in every session, whatever its cwd, e.g. HQ workers started in /root
  that edit in git worktrees.
- per repo (sync.sh copies it to <repo>/.claude/hooks/code_org.py): for sessions without
  the user-level hook (cloud, other machines). It steps aside when the user-level hook is
  installed, so nothing fires twice.
Acts only in repos whose AGENTS.md carries the code-org block (opt-in)."""
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

VERSION = 3  # rules version; must match the code-org vN block (drives the drift note)
HOOK_REV = 2  # hook logic revision; rev 2 adds --global, repo tracking, deferring
CODE_EXT = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py", ".go", ".rs", ".kt", ".swift", ".dart", ".rb", ".php"}
VERBS = {
    "add", "apply", "build", "calculate", "check", "compute", "convert", "create", "delete", "do",
    "ensure", "extract", "fetch", "finalize", "format", "generate", "get", "handle", "init", "load",
    "make", "map", "merge", "normalize", "parse", "post", "process", "put", "read", "refresh",
    "remove", "render", "reset", "resolve", "run", "save", "send", "set", "start", "stop", "submit",
    "sync", "transform", "update", "upload", "validate", "verify", "write",
    "cancel", "close", "compose", "copy", "decrypt", "dispatch", "download", "emit", "encrypt", "hide",
    "invite", "mask", "notify", "open", "register", "request", "schedule", "share", "show", "sign",
    "track", "trigger", "with",
}
BIG_LINES = 700
SMALL_LINES = 60
EXEMPT_DIRS = {"__tests__", "tests", "test", "__mocks__", "migrations", "node_modules"}
CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "code-org"
STATE = CACHE / "warned.txt"
SESSIONS = CACHE / "sessions"
GLOBAL = "--global" in sys.argv[1:]
BLOCK_MARK = re.compile(r"<!-- code-org v(\d+) start -->")
PATH_TOKEN = re.compile(r"""(?:^|[\s'"=(:])(/[^\s'"`;|&<>()]+)""")


def emit(decision=None, reason=None, message=None):
    out = {}
    if decision:
        out["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": reason,
        }
    if message:
        out["systemMessage"] = message
    if out:
        print(json.dumps(out))
    sys.exit(0)


def context(text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": text}}))
    sys.exit(0)


def tokens(stem):
    parts = re.split(r"[_\-.]+", stem)
    out = []
    for p in parts:
        out += re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", p)
    return [t.lower() for t in out if t]


def exports(text, ext):
    """(name, is_function) for each exported value."""
    if ext == ".py":
        return [(a or b, bool(a)) for a, b in
                re.findall(r"^(?:async\s+)?def\s+([A-Za-z_]\w*)|^class\s+([A-Za-z_]\w*)", text, re.M)]
    out = []
    for kw, name, rhs in re.findall(
        r"^export\s+(?:default\s+)?(?:async\s+)?(function\*?|const|let|class)\s+([A-Za-z_$][\w$]*)([^\n]*)", text, re.M
    ):
        is_fn = kw.startswith("function") or (
            kw != "class" and re.search(r"=\s*(?:async\b|function\b|\(|[A-Za-z_$][\w$]*\s*=>|<)", rhs) is not None
        )
        out.append((name, is_fn))
    return out


def repo_root(start):
    p = Path(start).resolve()
    for d in [p, *p.parents]:
        if (d / ".git").exists():
            return d
    return None


def existing_repo_root(path):
    """Repo root of a path that may not exist yet (walks up to an existing folder)."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    return repo_root(p) if p.exists() else None


def opted_in(root):
    agents = root / "AGENTS.md" if root else None
    try:
        return bool(agents and agents.is_file() and BLOCK_MARK.search(agents.read_text(errors="ignore")))
    except OSError:
        return False


def git(root, *args):
    try:
        r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=5)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


# --- which install is active --------------------------------------------------------------

def global_installed():
    """The user-level hook is registered and its script exists (a broken link must not
    silence both installs)."""
    home = Path.home() / ".claude"
    script = home / "skills" / "code-organization" / "scripts" / "code_org_hook.py"
    try:
        return script.is_file() and re.search(r'code_org_hook\.py\\?"? --global', (home / "settings.json").read_text())
    except OSError:
        return False


def legacy_project_root():
    """Root of the session's project when it registers a per-repo copy older than rev 2.
    Such a copy does not step aside, so the global hook leaves Write/Edit and that repo's
    Stop check to it."""
    proj = os.environ.get("CLAUDE_PROJECT_DIR")
    if not proj:
        return None
    proj = Path(proj)
    try:
        registered = "code_org.py" in (proj / ".claude" / "settings.json").read_text()
        copy = (proj / ".claude" / "hooks" / "code_org.py").read_text()
    except OSError:
        return None
    return repo_root(proj) if registered and "HOOK_REV" not in copy else None


# --- session repo tracking ----------------------------------------------------------------

def session_file(data):
    sid = re.sub(r"[^\w-]", "", data.get("session_id") or "")
    return SESSIONS / f"{sid}.tsv" if sid else None


def tracked_repos(data):
    """{repo root: baseline HEAD sha} recorded for this session."""
    f = session_file(data)
    out = {}
    if f and f.is_file():
        for line in f.read_text().splitlines():
            root, _, sha = line.partition("\t")
            out.setdefault(root, sha)
    return out


def touched_paths(data):
    ti = data.get("tool_input") or {}
    paths = [data.get("cwd") or ""]
    paths += [ti.get(k) or "" for k in ("file_path", "notebook_path", "path")]
    if data.get("tool_name") == "Bash":
        paths += PATH_TOKEN.findall(ti.get("command") or "")[:30]
    return [p for p in paths if p.startswith("/")]


def record_touches(data):
    """Remember each opted-in repo the session touches, with its HEAD at first touch.
    Append-only, so parallel tool calls can't clobber each other."""
    f = session_file(data)
    if not f:
        return
    known = tracked_repos(data)
    new = []
    for path in touched_paths(data):
        root = existing_repo_root(path)
        if root and str(root) not in known and opted_in(root):
            known[str(root)] = git(root, "rev-parse", "HEAD").strip()
            new.append(f"{root}\t{known[str(root)]}\n")
    if new:
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a") as fh:
            fh.write("".join(new))


def prune_sessions():
    try:
        cutoff = time.time() - 14 * 86400
        for f in SESSIONS.glob("*.tsv"):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except OSError:
        pass


def drift_message(root):
    skill_version = None
    for base in ("~/.claude/skills", "~/.codex/skills"):
        f = Path(os.path.expanduser(base)) / "code-organization" / "VERSION"
        if f.is_file():
            skill_version = int(f.read_text().strip() or 0)
            break
    agents = root / "AGENTS.md"
    m = BLOCK_MARK.search(agents.read_text()) if agents.is_file() else None
    repo_version = int(m.group(1)) if m else 0
    newest = max(VERSION, skill_version or 0)
    if repo_version < newest:
        return (f"code-org rules in {root.name} are v{repo_version}, skill is v{newest}: "
                f"run the code-organization skill's scripts/sync.sh on this repo")
    return None


RULES = "See the Code organization section of AGENTS.md (code-organization skill)."


def ignored(root, rel):
    if root and (root / ".code-org-ignore").is_file():
        for g in (root / ".code-org-ignore").read_text().splitlines():
            g = g.strip()
            if g and not g.startswith("#") and fnmatch.fnmatch(rel, g):
                return True
    return False


def is_exempt(p, rel):
    stem, ext = p.name.split(".")[0], p.suffix.lower()
    return bool(
        stem in {"index", "main", "__init__", "conftest", "setup", "config"}
        or re.match(r"use[A-Z]", stem)
        or (stem[:1].isupper() and ext in {".tsx", ".jsx", ".swift", ".kt"})
        or re.search(r"\.(native|web|ios|android|test|spec|config|stories)\.", p.name)
        or stem.startswith("test_") or stem.endswith("_test")
        or EXEMPT_DIRS & set(Path(rel).parts[:-1])
    )


def name_problem(p, content):
    """Reason the file name breaks the naming rules, or None."""
    stem, ext = p.name.split(".")[0], p.suffix.lower()
    toks = tokens(stem)
    if len(toks) > 1 and toks[0] in VERBS:
        return (f"New file name '{p.name}' is a verb phrase. Name files for a domain (noun phrase with room "
                f"for two more related functions), e.g. '{''.join([toks[1]] + [t.title() for t in toks[2:]])}{ext}' "
                f"or an existing file that owns '{' '.join(toks[1:])}'.")
    ex = exports(content, ext)
    if len(ex) == 1 and ex[0][1] and re.sub(r"[_\-]", "", ex[0][0].lower()) == re.sub(r"[_\-]", "", stem.lower()):
        return (f"'{p.name}' only exports '{ex[0][0]}', named like the file, so it has no room to grow. "
                f"Add it to the existing file that owns this domain, or widen the file name.")
    return None


def reply_and_tool_inputs(path):
    """(text of the agent's final reply, text of every tool call this session made).
    Only tool inputs count as "touched": pull/log output names other people's files."""
    try:
        lines = Path(path).read_text(errors="ignore").splitlines()
    except (OSError, TypeError):
        return "", ""
    reply, inputs = [], []
    for line in lines:
        try:
            ev = json.loads(line)
        except Exception:
            continue
        msg = ev.get("message") or {}
        content = msg.get("content")
        if ev.get("type") == "user":
            if isinstance(content, str) or any(isinstance(c, dict) and c.get("type") == "text" for c in content or []):
                reply = []
        elif ev.get("type") == "assistant" and isinstance(content, list):
            reply += [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            inputs += [json.dumps(c.get("input")) for c in content if isinstance(c, dict) and c.get("type") == "tool_use"]
    return "\n".join(reply), "\n".join(inputs)


def changed_files(root, base):
    """(new or renamed paths, {path: lines added - removed}) since base (committed or not),
    plus untracked files."""
    new, growth = set(), {}
    for line in git(root, "status", "--porcelain=v1", "-uall").splitlines():
        code, rest = line[:2], line[3:]
        if code == "??" or "A" in code or "R" in code:
            new.add(rest.split(" -> ")[-1].strip('"'))
    ref = base or "HEAD"
    for line in git(root, "diff", "--name-status", "-M", "--diff-filter=AR", ref).splitlines():
        new.add(line.split("\t")[-1])
    for line in git(root, "diff", "--numstat", ref).splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            growth[parts[2]] = int(parts[0]) - int(parts[1])
    return new, growth


def repo_findings(root, base, label, reply, inputs):
    missing, problems, grown = [], [], []
    new, growth = changed_files(root, base)
    for rel in sorted(new):
        p = root / rel
        if p.suffix.lower() not in CODE_EXT or p.name.endswith(".d.ts") or ignored(root, rel):
            continue
        if p.name not in inputs:
            continue  # not touched in this session (someone else's work in progress)
        if p.name not in reply:
            missing.append(label + rel)
        if not is_exempt(p, rel):
            try:
                problem = name_problem(p, p.read_text(errors="ignore"))
            except OSError:
                problem = None
            if problem:
                problems.append(problem)
    for rel, added in sorted(growth.items()):
        p = root / rel
        if added <= 0 or rel in new or p.suffix.lower() not in CODE_EXT or ignored(root, rel) or p.name not in inputs:
            continue
        try:
            size = sum(1 for _ in open(p, errors="ignore"))
        except OSError:
            continue
        if size > BIG_LINES:
            grown.append(f"{label}{rel} ({size} lines, +{added})")
    return missing, problems, grown


def stop_check(data):
    """End of turn: new or renamed code files this session must be named well and listed
    in the closeout; files past ~700 lines should not have grown."""
    if data.get("stop_hook_active"):
        emit()
    prune_sessions()
    repos = tracked_repos(data)
    cwd_root = repo_root(data.get("cwd") or ".")
    if cwd_root and str(cwd_root) not in repos and opted_in(cwd_root):
        repos[str(cwd_root)] = ""
    if GLOBAL:
        legacy = legacy_project_root()
        if legacy:
            repos.pop(str(legacy), None)  # the legacy per-repo copy checks it
    if not repos:
        emit()
    reply, inputs = reply_and_tool_inputs(data.get("transcript_path"))
    missing, problems, grown = [], [], []
    for root, base in repos.items():
        root = Path(root)
        if not root.is_dir() or not opted_in(root):
            continue
        label = "" if root == cwd_root else f"{root}/"
        m, p, g = repo_findings(root, base, label, reply, inputs)
        missing, problems, grown = missing + m, problems + p, grown + g
    if not missing and not problems and not grown:
        emit()
    key = "stop:" + (data.get("session_id") or "") + ":" + "|".join(sorted(missing + problems + grown))
    STATE.parent.mkdir(parents=True, exist_ok=True)
    seen = set(STATE.read_text().splitlines()) if STATE.is_file() else set()
    if key in seen:
        emit()
    with STATE.open("a") as f:
        f.write(key + "\n")
    parts = []
    if problems:
        parts.append("Naming: " + " ".join(problems))
    if missing:
        parts.append("Closeout: list each new or renamed file with a one-line reason and the names you considered: "
                     + ", ".join(missing) + ".")
    if grown:
        parts.append("Oversized: these files are past ~700 lines and grew this session: " + ", ".join(grown)
                     + ". Move new logic into a domain file beside them, unless it was a small fix to existing code.")
    print(json.dumps({"decision": "block", "reason": " ".join(parts) + " " + RULES}))
    sys.exit(0)


def write_check(data):
    """PreToolUse on Write (new file) or Edit (existing file)."""
    tool = data.get("tool_name")
    ti = data.get("tool_input") or {}
    path = ti.get("file_path") or ""
    if not path or (tool == "Write" and os.path.exists(path)) or (tool == "Edit" and not os.path.isfile(path)):
        emit()
    p = Path(path)
    ext = p.suffix.lower()
    if ext not in CODE_EXT or p.name.endswith(".d.ts"):
        emit()
    root = existing_repo_root(p)
    if not opted_in(root):
        emit()
    if GLOBAL and legacy_project_root():
        emit()  # the legacy per-repo copy checks every Write/Edit of this session
    rel = str(p.resolve().relative_to(root)) if str(p.resolve()).startswith(str(root)) else p.name
    note = drift_message(root)
    if ignored(root, rel):
        emit(message=note)

    if tool == "Edit":
        added = (ti.get("new_string") or "").count("\n") - (ti.get("old_string") or "").count("\n")
        try:
            size = sum(1 for _ in open(p, errors="ignore"))
        except OSError:
            emit()
        if added > 0 and size > BIG_LINES:
            context(f"'{rel}' is {size} lines, past the ~{BIG_LINES}-line limit, and this edit grows it by {added}. "
                    f"Per the Code organization rules in AGENTS.md, put new logic in a domain file beside it "
                    f"instead of appending, unless this is a small fix to existing code.")
        emit()

    if is_exempt(p, rel):
        emit(message=note)

    content = ti.get("content") or ""
    problem = name_problem(p, content)
    if problem:
        emit("deny", f"{problem} {RULES}", note)

    if content.count("\n") + 1 < SMALL_LINES:
        key = str(p.resolve())
        STATE.parent.mkdir(parents=True, exist_ok=True)
        warned = set(STATE.read_text().splitlines()) if STATE.is_file() else set()
        if key not in warned:
            with STATE.open("a") as f:
                f.write(key + "\n")
            emit("deny", f"New non-component file '{rel}' is under {SMALL_LINES} lines. Small new files usually "
                         f"belong in an existing file: list the sibling files and extend the one that owns this. "
                         f"If a real split reason applies (platform split, runtime boundary, separate component or "
                         f"route, second independent consumer, home past ~700 lines), write the same file again and "
                         f"name the reason in your closeout. {RULES}", note)
    emit(message=note)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        emit()
    if not GLOBAL and global_installed():
        emit()  # the user-level install does the work
    if data.get("hook_event_name") == "Stop":
        stop_check(data)
    try:
        record_touches(data)
    except OSError:
        pass
    if data.get("tool_name") in ("Write", "Edit"):
        write_check(data)
    emit()


if __name__ == "__main__":
    main()
