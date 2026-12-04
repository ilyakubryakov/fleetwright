"""Check instruction pairs and typography. Exit 1 for findings, 2 for scan failures."""
import argparse
import difflib
import json
import re
import stat
import sys
from pathlib import Path

HOME = Path.home()

from .agents import agent_folders, path_is
from .config import projects_root


GLOBAL_DOCS = (".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md")
STYLE = {"\u0451": "\u0435", "\u0401": "\u0415", "\u2014": "-"}
# How the two files legitimately differ: each agent names its own file, tools and folders.
AGENT_WORDS = [
    (r"\bCLAUDE\.md\b", "AGENT.md"), (r"\bAGENTS\.md\b", "AGENT.md"),
    (r"\.claude/agents/([\w-]+)\.md", r"AGENTDIR/\1"), (r"\.codex/agents/([\w-]+)\.toml", r"AGENTDIR/\1"),
    (r"\.claude/skills", "SKILLDIR"), (r"\.codex/skills", "SKILLDIR"), (r"\.claude\b", "AGENTHOME"),
    (r"\.codex\b", "AGENTHOME"), (r"\bClaude Code\b", "AGENT"), (r"\bCodex\b", "AGENT"), (r"\bClaude\b", "AGENT"),
]


def instruction_files(repo):
    names = ["CLAUDE.md", "AGENTS.md", "GEMINI.md", *("dotfiles/" + path for path in GLOBAL_DOCS)]
    found = [repo / name for name in names if path_is(repo / name, stat.S_ISREG)]
    for pattern in (".claude/skills/*/SKILL.md", ".claude/agents/*.md", ".codex/agents/*.toml",
                    ".codex/skills/*/SKILL.md", "dotfiles/.claude/skills/*/SKILL.md", "dotfiles/.codex/skills/*/SKILL.md"):
        found += sorted(repo.glob(pattern))
    return found


def style_findings(path, fix):
    with path.open(encoding="utf-8", newline="") as handle:
        text = handle.read()
    hits = [(n, line) for n, line in enumerate(text.splitlines(), 1) if any(c in line for c in STYLE)]
    if hits and fix:
        fixed = move_line_start_dashes(text)
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.write("".join(STYLE.get(c, c) for c in fixed))
        return [{"check": "style", "file": str(path), "fixed": len(hits)}]
    return [{"check": "style", "file": f"{path}:{n}", "text": line.strip()[:100]} for n, line in hits[:5]] + (
        [{"check": "style", "file": str(path), "text": f"... {len(hits) - 5} more lines"}] if len(hits) > 5 else [])


def fence_state(line, fence):
    """Markdown code fences: opened by ``` or ~~~ (with an info string), closed only by
    a bare marker of the same kind and at least the same length."""
    marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line.rstrip("\r\n"))
    if not marker:
        return fence
    token, rest = marker.groups()
    if fence is None:
        return token
    if token[0] == fence[0] and len(token) >= len(fence) and not rest.strip():
        return None
    return fence


def move_line_start_dashes(text):
    """A long dash opening a line would become "- " list syntax: move it to the end
    of the previous prose line; after a blank line or a code fence just drop it."""
    lines = text.splitlines(keepends=True)
    fence = None
    for i, line in enumerate(lines):
        fence = fence_state(line, fence)
        stripped = line.lstrip(" \t")
        if not stripped.startswith("\u2014") or i == 0:
            continue
        if fence is not None:
            lines[i] = line.replace("\u2014", "-", 1)
            continue
        indent = line[: len(line) - len(stripped)]
        lines[i] = indent + stripped[1:].lstrip(" ")
        previous = lines[i - 1]
        body = previous.rstrip("\r\n")
        if body.strip() and not body.lstrip().startswith(("```", "~~~", "#")):
            lines[i - 1] = body + " -" + previous[len(body):]
    return "".join(lines)


def normalize(text):
    text = "".join(STYLE.get(c, c) for c in text)
    for pattern, replacement in AGENT_WORDS:
        text = re.sub(pattern, replacement, text)
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def pair_findings(claude, agents):
    has_claude = path_is(claude, stat.S_ISREG)
    has_agents = path_is(agents, stat.S_ISREG)
    if not (has_claude and has_agents):
        return [] if not (has_claude or has_agents) else [
            {"check": "pair", "file": str(claude if has_claude else agents), "text": "the other file is missing"}]
    left, right = normalize(claude.read_text()), normalize(agents.read_text())
    def headings(lines):
        found, fence = [], None
        for line in lines:
            was = fence
            fence = fence_state(line, fence)
            if was is None and fence is None and re.match(r"^ {0,3}#{2,6}\s", line):
                found.append(" ".join(re.sub(r"\s+#+\s*$", "", line.strip()).split()))
        return found
    findings = []
    only_left = [h for h in headings(left) if h not in headings(right)]
    only_right = [h for h in headings(right) if h not in headings(left)]
    for heading in only_left:
        findings.append({"check": "pair", "file": str(claude), "text": f"section only here: {heading[:80]}"})
    for heading in only_right:
        findings.append({"check": "pair", "file": str(agents), "text": f"section only here: {heading[:80]}"})
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    changed = [None for tag, a1, a2, b1, b2 in matcher.get_opcodes() if tag != "equal"
               for _ in range(max(a2 - a1, b2 - b1))]
    if changed:
        findings.append({"check": "info", "file": f"{claude.parent}",
                         "text": f"{len(changed)} lines differ beyond agent names (review that they are agent-specific)"})
    return findings


def main():
    parser = argparse.ArgumentParser(usage=__doc__)
    parser.add_argument("repos", nargs="*", type=Path)
    parser.add_argument("--fix-style", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    try:
        if args.fix_style and not args.repos:
            sys.exit("agent-docs-check: --fix-style rewrites files; name the repos explicitly")
        repos = args.repos or agent_folders(projects_root())
        missing = [str(repo) for repo in repos if not path_is(repo, stat.S_ISDIR)]
        if missing:
            raise OSError("no such directory: " + ", ".join(missing))
        findings = []
        for repo in repos:
            for path in instruction_files(repo):
                findings += style_findings(path, args.fix_style)
            findings += pair_findings(repo / "CLAUDE.md", repo / "AGENTS.md")
        if not args.repos:
            for path in (HOME / name for name in GLOBAL_DOCS):
                if path_is(path, stat.S_ISREG):
                    findings += style_findings(path, args.fix_style)
    except OSError as error:
        print(f"agent-docs-check: cannot scan instructions: {error}", file=sys.stderr)
        sys.exit(2)
    problems = [f for f in findings if "fixed" not in f and f["check"] != "info"]
    if args.json:
        print(json.dumps(findings, ensure_ascii=False, indent=1))
    else:
        for f in findings:
            print(f"{f['check']:5} {f['file']}  " + (f"fixed {f['fixed']} lines" if "fixed" in f else f["text"]))
        print("clean" if not problems else f"{len(problems)} finding(s)")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
