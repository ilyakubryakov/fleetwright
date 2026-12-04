"""Check instruction pairs and typography. Exit 1 for findings, 2 for scan failures."""
import argparse
import difflib
import json
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

HOME = Path.home()

from .agents import agent_folders, path_is
from .config import projects_root, settings


GLOBAL_DOCS = (".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md")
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


@dataclass(frozen=True)
class StylePolicy:
    chars: frozenset[str]
    replacements: dict[str, str]
    scan_fenced_code: bool
    normalize_pairs: bool
    move_leading_chars: frozenset[str]


def style_policy():
    hygiene = settings().get("hygiene", {})
    if not isinstance(hygiene, dict):
        raise ValueError("hygiene must be a table")
    chars = hygiene.get("forbidden_chars", [])
    if not isinstance(chars, list) or any(not isinstance(c, str) or len(c) != 1 or c in "\r\n" for c in chars):
        raise ValueError("hygiene.forbidden_chars must be a list of single characters")
    replacements = hygiene.get("replacements", {})
    if not isinstance(replacements, dict) or any(
        key not in chars or not isinstance(value, str) or any(c in value for c in (*chars, "\n", "\r"))
        for key, value in replacements.items()
    ):
        raise ValueError("hygiene.replacements maps forbidden characters to allowed text on one line")
    scan_fenced = hygiene.get("scan_fenced_code", False)
    normalize_pairs = hygiene.get("normalize_pairs", False)
    if not isinstance(scan_fenced, bool) or not isinstance(normalize_pairs, bool):
        raise ValueError("hygiene.scan_fenced_code and hygiene.normalize_pairs must be booleans")
    move = hygiene.get("move_leading_chars", [])
    if not isinstance(move, list) or not all(isinstance(c, str) and c in replacements for c in move):
        raise ValueError("hygiene.move_leading_chars must be a list of characters with replacements")
    return StylePolicy(frozenset(chars), replacements, scan_fenced, normalize_pairs, frozenset(move))


def style_findings(path, fix, policy):
    if not policy.chars:
        return []
    with path.open(encoding="utf-8", newline="") as handle:
        lines = handle.read().splitlines(keepends=True) if policy.scan_fenced_code else handle.readlines()
    scanned, fenced, fence = [], set(), None
    for i, line in enumerate(lines):
        was = fence
        marker = line
        if not policy.scan_fenced_code:
            # Also recognize fences nested in blockquotes and list items.
            marker = line.lstrip(" \t")
            while prefix := re.match(r"(?:>[ \t]*|(?:[-+*]|\d+[.)])[ \t]+)", marker):
                marker = marker[prefix.end():].lstrip(" \t")
        fence = fence_state(marker, fence)
        if policy.scan_fenced_code or (was is None and fence is None):
            scanned.append(i)
        if fence is not None:
            fenced.add(i)
    findings = []
    fixed = [i for i in scanned if fix and any(c in policy.replacements for c in lines[i])]
    if fixed:
        if policy.move_leading_chars:
            move_leading(lines, fixed, set(scanned), fenced, policy)
        table = str.maketrans(policy.replacements)
        for i in fixed:
            lines[i] = lines[i].translate(table)
        with path.open("w", encoding="utf-8", newline="") as handle:
            handle.writelines(lines)
        findings.append({"check": "style", "file": str(path), "fixed": len(fixed)})
    hits = [(i + 1, lines[i]) for i in scanned if any(c in policy.chars for c in lines[i])]
    return findings + [{"check": "style", "file": f"{path}:{n}", "text": line.strip()[:100]} for n, line in hits[:5]] + (
        [{"check": "style", "file": str(path), "text": f"... {len(hits) - 5} more lines"}] if len(hits) > 5 else [])


def move_leading(lines, fixed, scanned, fenced, policy):
    """Keep mapped punctuation from creating Markdown list items at line starts."""
    for i in fixed:
        line = lines[i]
        stripped = line.lstrip(" \t")
        if not i or i in fenced or stripped[:1] not in policy.move_leading_chars:
            continue
        indent = line[:len(line) - len(stripped)]
        lines[i] = indent + stripped[1:].lstrip(" ")
        previous = lines[i - 1]
        body = previous.rstrip("\r\n")
        if i - 1 in scanned and body.strip() and not body.lstrip().startswith(("```", "~~~", "#")):
            lines[i - 1] = body + " " + policy.replacements[stripped[0]] + previous[len(body):]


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


def normalize(text, replacements):
    if replacements:
        text = text.translate(str.maketrans(replacements))
    for pattern, replacement in AGENT_WORDS:
        text = re.sub(pattern, replacement, text)
    return [line.rstrip() for line in text.splitlines() if line.strip()]


def pair_findings(claude, agents, policy):
    has_claude = path_is(claude, stat.S_ISREG)
    has_agents = path_is(agents, stat.S_ISREG)
    if not (has_claude and has_agents):
        return [] if not (has_claude or has_agents) else [
            {"check": "pair", "file": str(claude if has_claude else agents), "text": "the other file is missing"}]
    replacements = policy.replacements if policy.normalize_pairs else {}
    left = normalize(claude.read_text(encoding="utf-8"), replacements)
    right = normalize(agents.read_text(encoding="utf-8"), replacements)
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
        policy = style_policy()
        if args.fix_style and not args.repos:
            sys.exit("agent-docs-check: --fix-style rewrites files; name the repos explicitly")
        repos = args.repos or agent_folders(projects_root())
        missing = [str(repo) for repo in repos if not path_is(repo, stat.S_ISDIR)]
        if missing:
            raise OSError("no such directory: " + ", ".join(missing))
        findings = []
        for repo in repos:
            for path in instruction_files(repo):
                findings += style_findings(path, args.fix_style, policy)
            findings += pair_findings(repo / "CLAUDE.md", repo / "AGENTS.md", policy)
        if not args.repos:
            for path in (HOME / name for name in GLOBAL_DOCS):
                if path_is(path, stat.S_ISREG):
                    findings += style_findings(path, args.fix_style, policy)
    except (OSError, ValueError) as error:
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
