"""agent-drift [--gate | --report]: the harness's garbage collector.

Finds where the agents' instructions drifted from reality and records each finding in
agent-ledger (deduplicated, so a finding is reported once until it is resolved):
  - style and CLAUDE.md/AGENTS.md section parity (agent-docs-check)
  - paths an instruction file names (bin/..., scripts/..., docs/...) that do not exist
  - "last updated" / "as of" dates in instruction files older than 90 days
  - Claude memory indexes (MEMORY.md) past 180 lines: Claude Code reads only the first 200
  - reference scenarios whose latest run failed (agent-evals results in the ledger)
--gate: exit 0 and print the NEW findings plus a week's summary of
refused calls when there is something new, exit 1 when there is nothing new.
--report: print every open finding.
"""
import argparse
import json
import os
import re
import stat
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

HOME = Path.home()
BIN = Path(__file__).resolve().parents[2] / "bin"

from .agents import agent_folders, path_is
from .config import projects_root, settings


ROOTS = ("bin", "scripts", "docs", "lib", "evals", "tests", "configs", "dotfiles", "context", "memory")
DATE_MARKERS = ("last updated", "as of")
STYLE_SUFFIX = "contains a configured forbidden character"
MESSAGES = {
    "heading": "New instruction and evaluation findings ({date:%Y-%m-%d}):",
    "denied": "Denied calls this week:",
    "plans": "Plans this week:",
}
STALE_DAYS = 90
MEMORY_LIMIT = 180


def text_option(value):
    return isinstance(value, str) and bool(value.strip()) and not any(c in value for c in "\n\r\0")


def options_list(options, name):
    values = options.get(name, [])
    if not isinstance(values, list) or not all(text_option(value) for value in values):
        raise ValueError(f"drift.{name} must be a list of non-empty strings")
    return values


def patterns(extra_roots, extra_dates):
    roots = "|".join(re.escape(root) for root in (*ROOTS, *extra_roots))
    markers = "|".join(re.escape(marker) for marker in (*DATE_MARKERS, *extra_dates))
    # `bin/x`, `bin/x --flag` (a command), [text](docs/x.md) and @context/x.md imports.
    path_ref = re.compile(rf"`((?:{roots})/[\w./-]+)(?:\s[^`]*)?`"
                          r"|\]\((?!https?:|mailto:|#)\.?/?([\w][\w./-]*)(?:#[^)]*)?\)"
                          r"|^@([\w./-]+)\s*$|\s@([\w./-]+\.md)\b", re.M)
    dated = re.compile(rf"(?i)({markers})[:\s]*\(?(?:as of\s*)?(\d{{4}}-\d{{2}}-\d{{2}})")
    return path_ref, dated


def report_messages(options):
    messages = options.get("messages", {})
    if not isinstance(messages, dict) or not all(text_option(value) for value in messages.values()):
        raise ValueError("drift.messages must be a table of non-empty strings")
    messages = {**MESSAGES, **messages}
    try:
        messages["heading"] = messages["heading"].format(date=datetime.now())
    except (AttributeError, IndexError, KeyError, ValueError):
        raise ValueError("drift.messages.heading supports only the {date} field") from None
    return messages


def ledger(*args, stdin=None):
    stream = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    return subprocess.run([sys.executable, str(BIN / "agent-ledger"), *args], **stream, capture_output=True,
                          text=True, timeout=120)


def rows(sql):
    done = ledger("query", sql, "--limit", "1000000")
    if done.returncode:
        raise RuntimeError(f"agent-ledger query failed: {done.stderr.strip()[-200:]}")
    return [json.loads(line) for line in done.stdout.splitlines() if line.strip()]


def label(repo, bare_groups):
    """Keep groups in the display name to distinguish duplicate project names."""
    try:
        relative = repo.resolve().relative_to(projects_root())
    except ValueError:
        return repo.name
    return relative.name if len(relative.parts) > 1 and relative.parts[0] in bare_groups else relative.as_posix()


def findings(options):
    bare_groups = set(options_list(options, "bare_repo_groups"))
    path_ref, dated = patterns(options_list(options, "extra_path_roots"),
                               options_list(options, "extra_date_markers"))
    style_suffix = options.get("style_finding_suffix", STYLE_SUFFIX)
    if not text_option(style_suffix):
        raise ValueError("drift.style_finding_suffix must be a non-empty string")
    explicit = os.environ.get("AGENT_DRIFT_REPOS")
    repos = [Path(p) for p in explicit.split(":")] if explicit else agent_folders(projects_root())
    labels = {repo: label(repo, bare_groups) for repo in repos}
    found = []
    check = subprocess.run([sys.executable, str(BIN / "agent-docs-check"), "--json", *map(str, repos)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if check.returncode not in (0, 1):
        raise RuntimeError(f"agent-docs-check failed: {check.stderr.strip()}")
    try:
        items = json.loads(check.stdout)
    except ValueError:
        raise RuntimeError(f"agent-docs-check failed: {check.stderr.strip()[-200:]}")
    for item in items:
        if item["check"] in ("style", "pair"):
            repo = next((labels[r] for r in repos if item["file"].startswith(f"{r}/")), "global")
            path = item["file"].rsplit(":", 1)[0] if item["file"].rsplit(":", 1)[-1].isdigit() else item["file"]
            # One finding per file for style, whatever the line numbers or counts.
            text = (f"style: {path} {style_suffix}" if item["check"] == "style"
                    else f"pair: {path}: {item['text']}")
            if (("docs", repo, text)) not in found:
                found.append(("docs", repo, text))
    for repo in repos:
        for name in ("CLAUDE.md", "AGENTS.md"):
            path = repo / name
            if not path_is(path, stat.S_ISREG):
                continue
            text = path.read_text()
            for groups in sorted(set(path_ref.findall(text))):
                target = next(group for group in groups if group).rstrip(".,:")
                if "*" in target or "<" in target:
                    continue
                finding = ("drift", labels[repo], f"{name} names {target}, which does not exist")
                if not (repo / target).exists() and finding not in found:
                    found.append(finding)
            for match in dated.finditer(text):
                try:
                    age = (date.today() - date.fromisoformat(match.group(2))).days
                except ValueError:
                    continue
                if age > STALE_DAYS:
                    # No age in the text: the same date must stay the same finding week after week.
                    found.append(("drift", labels[repo], f"{name}: \"{match.group(1)} {match.group(2)}\" is over {STALE_DAYS} days old"))
    for index in sorted(Path(os.environ.get("AGENT_DRIFT_MEMORY", HOME / ".claude/projects")).glob("*/memory/MEMORY.md")):
        count = len(index.read_text().splitlines())
        if count > MEMORY_LIMIT:
            found.append(("memory", index.parent.parent.name, f"MEMORY.md is over {MEMORY_LIMIT} lines; only the first 200 load"))
    latest = rows("""SELECT id, suite, scenario, passed FROM evals e WHERE id = (SELECT max(id) FROM evals
                     WHERE suite = e.suite AND scenario = e.scenario)""")
    for row in latest:
        if not row["passed"]:
            # No problem text (it can quote a refused call's arguments); the run id makes a new
            # failure after a pass news again, the same failing run stays one finding.
            found.append(("eval", row["suite"], f"scenario {row['scenario']} fails (evals run {row['id']})"))
    return found


def week_summary(messages):
    since = time.time() - 7 * 86400
    denied = rows(f"""SELECT r.repo AS repo, count(*) AS n FROM calls c JOIN runs r ON r.id = c.run_id
                      WHERE c.decision = 'denied' AND c.at >= {since} GROUP BY r.repo ORDER BY n DESC LIMIT 5""")
    plans = rows(f"SELECT status, count(*) AS n FROM plans WHERE created >= {since} GROUP BY status")
    lines = []
    if denied:
        lines.append(messages["denied"] + " " + ", ".join(f"{Path(d['repo'] or '?').name} {d['n']}" for d in denied))
    if plans:
        lines.append(messages["plans"] + " " + ", ".join(f"{p['status']} {p['n']}" for p in plans))
    return lines


def main():
    parser = argparse.ArgumentParser(usage=__doc__)
    parser.add_argument("--gate", action="store_true")
    parser.add_argument("--commit", action="store_true", help="record the findings a gate printed (JSON on stdin)")
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if args.commit:
        for kind, repo, text in json.load(sys.stdin):
            if ledger("finding", "add", kind, repo, text).returncode:
                sys.exit("agent-drift: could not record a finding")
        return
    try:
        options = settings().get("drift", {})
        if not isinstance(options, dict):
            raise ValueError("drift must be a table")
        messages = report_messages(options)
        if ledger("import").returncode:
            raise RuntimeError("agent-ledger import failed")
        if args.report:
            done = ledger("finding", "list", "--open")
            if done.returncode:
                raise RuntimeError("agent-ledger finding list failed")
            print(done.stdout.strip() or "no open findings")
            return
        # Known = open or dismissed; a resolved finding that comes back is new again.
        known = {(r["kind"], r["repo"], r["text"]) for r in rows("SELECT kind, repo, text FROM findings WHERE status != 'resolved'")}
        current = findings(options)
        # The latest passing run of each scenario: failures recorded before it are over.
        passed = {(r["suite"], r["scenario"]): r["id"] for r in rows(
            "SELECT suite, scenario, max(id) AS id FROM evals WHERE passed = 1 GROUP BY suite, scenario")}
        # A scenario that passes again closes its findings by itself.
        for row in rows("SELECT id, repo, text FROM findings WHERE kind = 'eval' AND status = 'open'"):
            match = re.match(r"scenario (\S+) fails \(evals run (\d+)\)", row["text"])
            if match and passed.get((row["repo"], match.group(1)), -1) > int(match.group(2)):
                if ledger("finding", "resolve", str(row["id"])).returncode:
                    raise RuntimeError("agent-ledger finding resolve failed")
        summary = week_summary(messages)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"agent-drift: {error}", file=sys.stderr)
        sys.exit(2)  # a check that could not run is not "nothing new"
    new = [finding for finding in current if finding not in known]
    if not args.gate:
        for finding in new:
            if ledger("finding", "add", *finding).returncode:
                print("agent-drift: could not record a finding", file=sys.stderr)
                sys.exit(2)
    if not new:
        if args.gate:
            sys.exit(1)
        print("nothing new")
        return
    print(messages["heading"])
    for kind, repo, text in new:
        print(f"- [{kind}] {repo}: {text}")
    for line in summary:
        print(line)
    if args.gate:
        # Record only after the downstream report succeeds, so failure repeats the findings.
        print("#commit " + json.dumps(new, ensure_ascii=False))


if __name__ == "__main__":
    main()
