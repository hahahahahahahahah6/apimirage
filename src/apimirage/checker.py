"""Static API checks against objects available in the current environment."""
from __future__ import annotations

import ast
import importlib
import inspect
import io
import re
import tokenize
from dataclasses import dataclass, field


@dataclass
class Finding:
    kind: str
    file: str
    lineno: int
    name: str
    detail: str

    def one_line(self) -> str:
        def safe(value: str) -> str:
            return ''.join(c if c.isprintable() else c.encode('unicode_escape').decode('ascii') for c in value)
        return f"{safe(self.file)}:{self.lineno}: [{safe(self.kind)}] {safe(self.name)} -- {safe(self.detail)}"

    def as_dict(self) -> dict:
        return vars(self).copy()


@dataclass
class ScanResult:
    findings: list[Finding] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.findings


class _Scope:
    def __init__(self, parent=None, kind='module'):
        self.parent, self.kind = parent, kind
        self.bindings = {}
        self.globals = set()
        self.nonlocals = set()

    def add(self, name, value=None):
        self.bindings.setdefault(name, []).append(value)

    def resolve(self, name, seen=None):
        seen = set() if seen is None else seen
        key = (id(self), name)
        if key in seen:
            return None
        seen.add(key)
        if name in self.globals:
            scope = self
            while scope.parent:
                scope = scope.parent
            return scope.resolve(name, seen) if scope is not self else None
        if name in self.nonlocals:
            scope = self.parent
            while scope and (scope.kind == 'class' or name not in scope.bindings):
                scope = scope.parent
            return scope.resolve(name, seen) if scope else None
        values = self.bindings.get(name)
        if values is not None:
            if not values or any(value != values[0] for value in values) or values[0] is None:
                return None
            value = values[0]
            if isinstance(value, tuple):
                base, suffix = value
                resolved = self.resolve(base, seen)
                return resolved + suffix if resolved else None
            return value
        parent = self.parent
        if self.kind in ('function', 'comprehension'):
            while parent and parent.kind == 'class':
                parent = parent.parent
        return parent.resolve(name, seen) if parent else None


def _chain(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    return node.id, ''.join('.' + p for p in reversed(parts))


class _Bindings(ast.NodeVisitor):
    """Collect lexical bindings without entering nested scopes."""
    def __init__(self, scope):
        self.scope = scope

    def visit_Global(self, node): self.scope.globals.update(node.names)
    def visit_Nonlocal(self, node): self.scope.nonlocals.update(node.names)
    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.scope.add(node.id)
    def visit_Import(self, node):
        for a in node.names:
            self.scope.add(a.asname or a.name.split('.')[0], a.name if a.asname else a.name.split('.')[0])
    def visit_ImportFrom(self, node):
        for a in node.names:
            if a.name != '*':
                self.scope.add(a.asname or a.name, f'{node.module}.{a.name}' if node.module and not node.level else None)
    def visit_Assign(self, node):
        chain = _chain(node.value)
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and chain:
            self.scope.add(node.targets[0].id, chain)
        else:
            for target in node.targets: self.visit(target)
        self.visit(node.value)
    def visit_FunctionDef(self, node): self.scope.add(node.name)
    visit_AsyncFunctionDef = visit_FunctionDef
    def visit_ClassDef(self, node): self.scope.add(node.name)
    def visit_Lambda(self, node): pass
    def visit_ExceptHandler(self, node):
        if node.name: self.scope.add(node.name)
        self.generic_visit(node)
    def _comp(self, node):
        # Comprehension targets belong to their implicit scope; named expressions do not.
        for sub in ast.walk(node):
            if isinstance(sub, ast.NamedExpr): self.visit(sub.target)
    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comp


class _Collector(ast.NodeVisitor):
    def __init__(self, tree):
        self.scope = _Scope()
        self.imports = []
        self.uses = []
        self.guarded = False
        self._prepare(self.scope, tree.body)

    @staticmethod
    def _prepare(scope, nodes, args=None):
        if args:
            for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]: scope.add(a.arg)
            if args.vararg: scope.add(args.vararg.arg)
            if args.kwarg: scope.add(args.kwarg.arg)
        visitor = _Bindings(scope)
        for n in nodes: visitor.visit(n)

    def resolve(self, node):
        chain = _chain(node)
        if not chain: return None
        base = self.scope.resolve(chain[0])
        return base + chain[1] if base else None

    def visit_Import(self, node):
        for a in node.names: self.imports.append((node.lineno, a.name, self.guarded))
    def visit_ImportFrom(self, node):
        if node.level or not node.module: return
        for a in node.names:
            if a.name != '*': self.imports.append((node.lineno, node.module + '.' + a.name, self.guarded))
    def visit_If(self, node):
        self.visit(node.test)
        test = node.test
        guarded = (isinstance(test, ast.Constant) and test.value is False) or (isinstance(test, ast.Name) and test.id == 'TYPE_CHECKING') or (isinstance(test, ast.Attribute) and isinstance(test.value, ast.Name) and test.value.id == 'typing' and test.attr == 'TYPE_CHECKING')
        old = self.guarded
        self.guarded = old or guarded
        for n in node.body: self.visit(n)
        self.guarded = old
        for n in node.orelse: self.visit(n)
    def visit_Try(self, node):
        def catches(handler):
            t = handler.type
            return t is None or any(isinstance(x, ast.Name) and x.id in ('ImportError', 'ModuleNotFoundError', 'Exception') for x in (t.elts if isinstance(t, ast.Tuple) else [t]))
        old = self.guarded
        self.guarded = old or any(catches(h) for h in node.handlers)
        for n in node.body: self.visit(n)
        self.guarded = old
        for n in [*node.handlers, *node.orelse, *node.finalbody]: self.visit(n)
    def visit_Call(self, node):
        dotted = self.resolve(node.func)
        if dotted: self.uses.append((node.lineno, dotted, node))
        else: self.visit(node.func)
        for n in node.args: self.visit(n)
        for n in node.keywords: self.visit(n.value)
    def visit_Attribute(self, node):
        if isinstance(node.ctx, ast.Load):
            dotted = self.resolve(node)
            if dotted:
                self.uses.append((node.lineno, dotted, None))
                return
        if not isinstance(node.ctx, (ast.Store, ast.Del)): self.visit(node.value)
    def _function(self, node):
        for n in getattr(node, "decorator_list", []): self.visit(n)
        for n in [*node.args.defaults, *[x for x in node.args.kw_defaults if x]]: self.visit(n)
        for a in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs, node.args.vararg, node.args.kwarg]:
            if a and a.annotation: self.visit(a.annotation)
        if getattr(node, "returns", None): self.visit(node.returns)
        old = self.scope
        self.scope = _Scope(old, 'function')
        body = node.body if isinstance(node.body, list) else [node.body]
        self._prepare(self.scope, body, node.args)
        for n in body: self.visit(n)
        self.scope = old
    visit_FunctionDef = visit_AsyncFunctionDef = visit_Lambda = _function
    def visit_ClassDef(self, node):
        for n in [*node.decorator_list, *node.bases]: self.visit(n)
        for k in node.keywords: self.visit(k.value)
        old = self.scope
        self.scope = _Scope(old, 'class')
        self._prepare(self.scope, node.body)
        for n in node.body: self.visit(n)
        self.scope = old
    def _comp(self, node):
        old = self.scope
        # First iterable is evaluated outside the implicit comprehension scope.
        self.visit(node.generators[0].iter)
        self.scope = _Scope(old, 'comprehension')
        binder = _Bindings(self.scope)
        for gen in node.generators: binder.visit(gen.target)
        for i, gen in enumerate(node.generators):
            if i: self.visit(gen.iter)
            for condition in gen.ifs: self.visit(condition)
        if isinstance(node, ast.DictComp): self.visit(node.key); self.visit(node.value)
        else: self.visit(node.elt)
        self.scope = old
    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _comp


def _deprecation_note(obj):
    try:
        marker = getattr(obj, '__deprecated__', False)
    except Exception:
        marker = False
    if marker:
        return 'marked with __deprecated__ (PEP 702)' + (f': {marker}' if isinstance(marker, str) else '')
    try:
        doc = inspect.getdoc(obj)
    except Exception:
        doc = None
    if doc:
        for line in doc.splitlines():
            if re.search(r'deprecated', line, re.I) and not re.search(r'\b(?:not|non[- ]|no longer)\s*deprecated', line, re.I):
                return f'docstring says: {line.strip()[:120]}'
    return None


def _verify_dotted(dotted):
    parts = dotted.split('.')
    for i in range(len(parts), 0, -1):
        prefix = '.'.join(parts[:i])
        try:
            obj = importlib.import_module(prefix)
        except ModuleNotFoundError as exc:
            if exc.name and not (prefix == exc.name or prefix.startswith(exc.name + '.')):
                return None, dotted, 'unverifiable'
            continue
        except ImportError:
            return None, dotted, 'unverifiable'
        except Exception:
            return None, dotted, 'unverifiable'
        resolved = prefix
        for attr in parts[i:]:
            try: obj = getattr(obj, attr)
            except AttributeError: return None, resolved + '.' + attr, None
            except Exception: return None, resolved + '.' + attr, 'unverifiable'
            resolved += '.' + attr
        return obj, None, None
    return None, dotted, 'ghost-module'


def _signature_errors(obj, call):
    try: params = inspect.signature(obj).parameters
    except (ValueError, TypeError): return []
    positional = [p for p in params.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)]
    star = any(isinstance(a, ast.Starred) for a in call.args)
    count = sum(not isinstance(a, ast.Starred) for a in call.args)
    errors = []
    if not star and count > len(positional) and not any(p.kind == p.VAR_POSITIONAL for p in params.values()):
        errors.append(('positional arguments', 'too many positional arguments for the real signature'))
    accepts_extra = any(p.kind == p.VAR_KEYWORD for p in params.values())
    for kw in call.keywords:
        if kw.arg is None: continue
        p = params.get(kw.arg)
        if p and p.kind == p.POSITIONAL_OR_KEYWORD and not star and kw.arg in [x.name for x in positional[:count]]:
            errors.append((kw.arg + '=...', f"argument '{kw.arg}' is passed both positionally and by keyword"))
        elif (p and p.kind == p.POSITIONAL_ONLY) or ((not p or p.kind not in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)) and not accepts_extra):
            errors.append((kw.arg + '=...', f"keyword argument '{kw.arg}' is not accepted by the real signature"))
    return errors


def check_source(source: str, filename: str = '<string>') -> ScanResult:
    tree = ast.parse(source, filename=filename)
    collector = _Collector(tree)
    collector.visit(tree)
    result = ScanResult()
    invalid = set()
    for line, dotted, guarded in collector.imports:
        obj, missing, error = _verify_dotted(dotted)
        if error or missing:
            invalid.add(dotted)
            if guarded: continue
            kind = error or 'ghost-api'
            result.findings.append(Finding(kind, filename, line, missing or dotted, 'import could not be verified' if error == 'unverifiable' else 'imported name does not exist -- possibly hallucinated'))
        elif obj is not None:
            note = _deprecation_note(obj)
            if note: result.findings.append(Finding('deprecated', filename, line, dotted, f'imported name is deprecated: {note}'))
    for line, dotted, call in collector.uses:
        if any(dotted == root or dotted.startswith(root + '.') for root in invalid): continue
        obj, missing, error = _verify_dotted(dotted)
        if error == 'ghost-module': continue
        if error:
            result.findings.append(Finding('unverifiable', filename, line, dotted, 'API could not be verified'))
        elif missing:
            result.findings.append(Finding('ghost-api', filename, line, missing, 'attribute does not exist on the real module -- possibly hallucinated'))
        else:
            note = _deprecation_note(obj)
            if note: result.findings.append(Finding('deprecated', filename, line, dotted, f'API is deprecated: {note}'))
            if call:
                for name, detail in _signature_errors(obj, call):
                    result.findings.append(Finding('ghost-param', filename, line, f'{dotted}({name})', detail))
    result.findings.sort(key=lambda f: (f.lineno, f.kind))
    return result


def decode_source(data: bytes) -> str:
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    return data.decode(encoding)


def check_file(path: str) -> ScanResult:
    with open(path, 'rb') as f:
        return check_source(decode_source(f.read()), filename=path)


__all__ = ['Finding', 'ScanResult', 'check_source', 'check_file']
