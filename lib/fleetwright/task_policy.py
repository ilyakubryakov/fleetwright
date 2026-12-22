"""Path-based provider admission for explicit task inputs, not a sandbox."""
from fnmatch import fnmatchcase
from functools import lru_cache
import os
from pathlib import Path
import stat


def matches_path(parts, pattern):
    """Match the path or an ancestor. A ** component may span zero directories."""
    @lru_cache(maxsize=None)
    def match(i, j):
        if j == len(pattern):
            return True
        if pattern[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatchcase(parts[i], pattern[j]) and match(i + 1, j + 1)

    return match(0, 0)


@lru_cache(maxsize=4096)
def ignores_case(path):
    """Probe case lookup without writing to the volume (APFS can be case-sensitive)."""
    other = path.with_name(path.name.swapcase()) if path.name else path
    if other != path and path.exists():
        try:
            return path.samefile(other)
        except FileNotFoundError:
            return False
    return ignores_case(path.parent) if path != path.parent else False


def rule_spellings(pattern):
    parts = Path(pattern).parts
    prefix_len = next((idx for idx, part in enumerate(parts) if any(char in part for char in "*?[")),
                      len(parts))
    prefix = Path(*parts[:prefix_len]).resolve()
    return set((parts, (*prefix.parts, *parts[prefix_len:])))


class Policy:
    def __init__(self, config, agent):
        self.agent = agent
        self.rules = []
        self.default = config.get("data_default_class")
        self.configured = any(key in config for key in ("data_classes", "providers", "data_default_class"))
        if not self.configured:
            return
        rules, providers = config.get("data_classes"), config.get("providers")
        if not isinstance(rules, list) or not isinstance(providers, dict):
            raise ValueError("configure data_classes and providers together")
        for label, allow in providers.items():
            if not isinstance(allow, list) or not all(isinstance(item, str) for item in allow):
                raise ValueError(f"providers.{label} must list allowed agent names")
        if self.default is not None and (not isinstance(self.default, str) or self.default not in providers):
            raise ValueError("data_default_class must name a class from providers")
        self.providers = providers
        for rule in rules:
            if not isinstance(rule, dict) or set(rule) != {"glob", "class"}:
                raise ValueError("each data_classes entry must have a glob and class")
            pattern, label = rule["glob"], rule["class"]
            if not isinstance(pattern, str) or not isinstance(label, str) or label not in providers:
                raise ValueError("data_classes entries need a path glob and a class from providers")
            pattern = os.path.expanduser(pattern)
            if not os.path.isabs(pattern) or ".." in Path(pattern).parts:
                raise ValueError("data_classes globs must be absolute or start with ~/")
            for parts in rule_spellings(pattern):
                self.rules.append((parts, tuple(part.casefold() for part in parts), label))

    def check(self, path, *, resolve=True, require_class=False, denied_classes=()):
        # Check both spellings and their ancestors. A deny on a directory
        # applies to its descendants, even when a broader rule allows them.
        if not self.configured:
            if require_class:
                raise ValueError("a data admission policy is required")
            return
        path = Path(path)
        for candidate in dict.fromkeys((path, path.resolve()) if resolve else (path,)):
            folded = ignores_case(candidate)
            parts = tuple(part.casefold() for part in candidate.parts) if folded else candidate.parts
            matched = False
            for pattern, casefolded, label in self.rules:
                if matches_path(parts, casefolded if folded else pattern):
                    matched = True
                    if label.casefold() in denied_classes or self.agent not in self.providers[label]:
                        raise ValueError(f"{self.agent} cannot see {candidate} (data class {label})")
            if not matched:
                label = self.default
                if label is None and require_class:
                    raise ValueError(f"{self.agent} cannot see {candidate} (unclassified)")
                if label is not None and (label.casefold() in denied_classes or self.agent not in self.providers[label]):
                    raise ValueError(f"{self.agent} cannot see {candidate} (data class {label})")

    def walk(self, root):
        """Check existing explicit add-dir contents, including symlink targets."""
        if not self.configured:
            return
        pending = [(root, frozenset())]
        while pending:
            entry, parents = pending.pop()
            self.check(entry)
            resolved = entry.resolve()
            if entry.is_symlink() and not resolved.exists():
                continue
            st = resolved.stat()
            if stat.S_ISDIR(st.st_mode) and resolved not in parents:
                pending.extend((child, parents | {resolved}) for child in entry.iterdir())

    def worktree(self, repo, dest, files, read_link):
        """Check paths in HEAD, and link destinations as they will resolve after checkout."""
        if not self.configured:
            return
        self.check(dest)
        for mode, name in files:
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError("unsafe path in source tree")
            self.check(repo / name, resolve=False)
            self.check(dest / name, resolve=False)
            if mode != "120000":
                continue
            link = Path(read_link(name))
            target = Path(os.path.abspath(dest / name)).parent / link
            normalized = Path(os.path.normpath(target))
            if normalized.is_relative_to(dest):
                self.check(repo / normalized.relative_to(dest), resolve=False)
            else:
                self.check(normalized)
                if normalized.is_dir():
                    self.walk(normalized)
