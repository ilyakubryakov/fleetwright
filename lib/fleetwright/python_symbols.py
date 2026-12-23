"""Extract Python definitions and statically recognizable call sites."""

import ast
import symtable
from collections import Counter, defaultdict
from dataclasses import dataclass
from importlib.util import resolve_name
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Definition:
    path: str
    name: str
    qualified: str
    line: int
    end: int
    kind: str


def dotted(expression):
    parts = []
    while isinstance(expression, ast.Attribute):
        parts.append(expression.attr)
        expression = expression.value
    if isinstance(expression, ast.Name):
        return '.'.join([expression.id, *reversed(parts)])
    return ''


class ModuleBindings(ast.NodeVisitor):
    """Count writes at module scope so a rebound name is not a call target."""

    def __init__(self):
        self.names = Counter()

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.names[node.id] += 1

    def visit_Import(self, node):
        for alias in node.names:
            self.names[alias.asname or alias.name.split('.')[0]] += 1

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        self.names[node.name] += 1

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node):
        return

    def visit_ExceptHandler(self, node):
        if node.name:
            self.names[node.name] += 1
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name:
            self.names[node.name] += 1
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.names[node.rest] += 1
        self.generic_visit(node)


class Symbols(ast.NodeVisitor):
    def __init__(self, path):
        self.path = path
        parts = list(PurePosixPath(path).with_suffix('').parts)
        if len(parts) > 1 and parts[0] in ('lib', 'src'):
            parts.pop(0)
        self.package = '.'.join(parts[:-1])
        self.module = self.package if parts[-1] == '__init__' else '.'.join(parts)
        self.scope = []
        self.tables = []
        self.imports = {}
        self.globals = set()
        self.definitions = []
        self.calls = []

    def scan(self, text):
        tree = ast.parse(text, filename=self.path)
        self.tables.append(symtable.symtable(text, self.path, 'exec'))
        bindings = ModuleBindings()
        bindings.visit(tree)
        if '*' not in bindings.names:
            self.globals = {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                                                              ast.ClassDef))
                            and bindings.names[node.name] == 1}
        imports = defaultdict(set)
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    first = alias.name.split('.')[0]
                    imports[alias.asname or first].add(alias.name if alias.asname else first)
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ''
                if node.level:
                    try:
                        module = resolve_name('.' * node.level + module, self.package)
                    except ImportError:
                        continue
                for alias in node.names:
                    if alias.name != '*':
                        imports[alias.asname or alias.name].add(f'{module}.{alias.name}')
        for name, targets in imports.items():
            if len(targets) == 1 and bindings.names[name] == 1 and '*' not in bindings.names:
                self.imports[name] = next(iter(targets))
        self.visit(tree)
        return self.definitions, self.calls

    def visit_definition(self, node, kind):
        names = [item.name for item in self.scope]
        if kind == 'function' and node.name.startswith('test_'):
            kind = 'test'
        qualified = '.'.join(part for part in [self.module, *names, node.name] if part)
        definition = Definition(self.path, node.name, qualified, node.lineno, node.end_lineno, kind)
        self.definitions.append(definition)
        table = next((child for child in self.tables[-1].get_children()
                      if (child.get_name(), child.get_lineno()) == (node.name, node.lineno)), None)
        if table is None:
            return
        self.scope.append(definition)
        self.tables.append(table)
        for child in node.body:
            self.visit(child)
        self.tables.pop()
        self.scope.pop()

    def visit_ClassDef(self, node):
        self.visit_definition(node, 'class')

    def visit_FunctionDef(self, node):
        self.visit_definition(node, 'function')

    visit_AsyncFunctionDef = visit_FunctionDef

    def call_target(self, name):
        head, _, tail = name.partition('.')
        table = self.tables[-1]
        if head not in table.get_identifiers():
            return None
        binding = table.lookup(head)
        owner = self.scope[-2] if len(self.scope) > 1 else None
        if (head in {'self', 'cls'} and tail and owner and owner.kind == 'class'
                and binding.is_parameter() and not binding.is_assigned()):
            return f'{owner.qualified}.{tail}'
        if binding.is_local() or binding.is_free() or binding.is_nonlocal() or binding.is_assigned():
            return None
        if head in self.imports:
            return '.'.join(part for part in (self.imports[head], tail) if part)
        if head in self.globals:
            return '.'.join(part for part in (self.module, name) if part)
        return None

    def visit_Call(self, node):
        if (self.scope and self.scope[-1].kind != 'class' and (name := dotted(node.func))
                and (target := self.call_target(name))):
            self.calls.append((self.scope[-1], target, node.lineno))
        self.generic_visit(node)

    def visit_Lambda(self, node):
        # These expressions introduce another lexical scope. Omit their
        # calls until that scope can be resolved across Python versions.
        return

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_Lambda
