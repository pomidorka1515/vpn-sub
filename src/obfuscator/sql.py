from __future__ import annotations

import ast
import re
from collections.abc import Callable, Sequence
from functools import lru_cache, partial
from itertools import pairwise
from typing import TYPE_CHECKING, cast

from python_minifier.ast_annotation import add_parent
from python_minifier.rename.bind_names import bind_names
from python_minifier.rename.mapper import add_namespace
from python_minifier.rename.resolve_names import resolve_names
from sqlglot import exp
from sqlglot.dialects.sqlite import SQLite
from sqlglot.errors import ErrorLevel, ParseError, TokenError
from sqlglot.parsers.sqlite import SQLiteParser

from .analysis import Binding
from .parallel import ordered_map

if TYPE_CHECKING:
    from concurrent.futures import ProcessPoolExecutor

__all__: list[str] = ["minify_sql", "minify_sql_literals"]

_REMOVABLE: re.Pattern[str] = re.compile(r"[ \t\r\n\f]|--|/\*")

# Keep the original spelling of every SQLite token, especially quotes, blobs,
# operators and parameter names/numbers. A generator may rewrite these.
_TOKEN: re.Pattern[str] = re.compile(
    r"(?P<space>[ \t\r\n\f]+)|(?P<comment>--[^\n]*|/\*[\s\S]*?\*/)"
    r"|(?P<blob>[xX]'[0-9a-fA-F]*')"
    r"|(?P<quote>'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|\[[^\]]*\])"
    r"|(?P<parameter>\?[0-9]*|[:@$][\w]+)"
    r"|(?P<number>0[xX][0-9a-fA-F](?:_?[0-9a-fA-F])*"
    r"|(?:[0-9](?:_?[0-9])*(?:\.(?:[0-9](?:_?[0-9])*)?)?"
    r"|\.[0-9](?:_?[0-9])*)(?:[eE][+-]?[0-9](?:_?[0-9])*)?)"
    r"|(?P<word>[^\W\d][\w$]*)"
    r"|(?P<operator>->>|->|\|\||<<|>>|<=|>=|==|!=|<>|[(),.;+*/%~&|<>=!-])",
)
_STATEMENTS: frozenset[str] = frozenset(
    {
        "select",
        "union",
        "intersect",
        "except",
        "values",
        "insert",
        "update",
        "delete",
        "create",
        "drop",
        "alter",
        "pragma",
        "transaction",
        "commit",
        "rollback",
        "attach",
        "detach",
        "analyze",
        "vacuum",
    }
)
_STATEMENT_PREFIXES: frozenset[str] = _STATEMENTS | {"with"}


class StrictParser(SQLiteParser):
    def _warn_unsupported(self) -> None:
        # SQLGlot's fallback accepts unparsed text and logs a warning. Neither
        # is appropriate when deciding whether an arbitrary Python string is SQL.
        raise ParseError("unsupported SQL statement")


def tokens(source: str) -> list[tuple[str, str]] | None:
    result: list[tuple[str, str]] = []
    offset = 0
    while offset < len(source):
        match = _TOKEN.match(source, offset)
        if match is None or match.lastgroup is None:
            return None
        kind = match.lastgroup
        if source.startswith("/*", offset) and kind != "comment":
            return None
        if kind not in {"space", "comment"}:
            result.append((kind, match.group()))
        offset = match.end()
    return result


def _starts_with_statement(source: str) -> bool:
    """Reject ordinary literals before invoking the SQL tokenizer/parser."""
    match = re.match(r"[A-Za-z]+", source.lstrip())
    return match is not None and match.group().casefold() in _STATEMENT_PREFIXES


class TriggerParser:
    """Validate SQLite's trigger wrapper; SQLGlot validates its expressions/body."""

    def __init__(self, parts: list[tuple[str, str]]) -> None:
        self.parts: list[tuple[str, str]] = parts
        self.position: int = 0

    def take(self, *words: str) -> bool:
        end = self.position + len(words)
        if end > len(self.parts) or any(
            self.parts[self.position + index][1].upper() != word
            for index, word in enumerate(words)
        ):
            return False
        self.position = end
        return True

    def identifier(self) -> bool:
        if self.position >= len(self.parts) or self.parts[self.position][0] not in {
            "word",
            "quote",
        }:
            return False
        self.position += 1
        return True

    def qualified_name(self) -> bool:
        return self.identifier() and (not self.take(".") or self.identifier())

    def either(self, *words: str) -> bool:
        """Consume the first matching word sequence, if any."""
        return any(self.take(word) for word in words)

    def complete(self) -> bool:
        if not self.take("CREATE"):
            return False
        self.either("TEMP", "TEMPORARY")
        if not self.take("TRIGGER"):
            return False
        if self.take("IF") and not self.take("NOT", "EXISTS"):
            return False
        if not self.qualified_name():
            return False
        if self.take("INSTEAD"):
            if not self.take("OF"):
                return False
        else:
            self.either("BEFORE", "AFTER")
        if self.take("UPDATE"):
            if self.take("OF"):
                if not self.identifier():
                    return False
                while self.take(","):
                    if not self.identifier():
                        return False
        elif not (self.take("INSERT") or self.take("DELETE")):
            return False
        if not self.take("ON") or not self.qualified_name():
            return False
        if self.take("FOR") and not self.take("EACH", "ROW"):
            return False
        if self.take("WHEN"):
            start = self.position
            while (
                self.position < len(self.parts) and self.parts[self.position][1].upper() != "BEGIN"
            ):
                self.position += 1
            expression = " ".join(text for _, text in self.parts[start : self.position])
            if not expression or not complete_statements(f"SELECT ({expression})"):
                return False
        if not self.take("BEGIN"):
            return False
        # The outer END follows a mandatory body semicolon. CASE ... END and
        # quoted strings containing semicolons remain inside each body query.
        end = len(self.parts)
        if self.parts[-1][1] == ";":
            end -= 1
        if end <= self.position or self.parts[end - 1][1].upper() != "END":
            return False
        body = self.parts[self.position : end - 1]
        if not body or body[-1][1] != ";":
            return False
        start = 0
        for index, (_, text) in enumerate(body):
            if text != ";":
                continue
            query = body[start:index]
            if not query or query[0][1].upper() not in {"INSERT", "UPDATE", "DELETE", "SELECT"}:
                return False
            if not complete_statements(" ".join(text for _, text in query)):
                return False
            start = index + 1
        return start == len(body)


def complete_statements(
    source: str, *, parts: list[tuple[str, str]] | None = None
) -> bool:
    parts = tokens(source) if parts is None else parts
    if parts:
        prefix = [text.upper() for _, text in parts[:3]]
        if prefix[:2] == ["CREATE", "TRIGGER"] or prefix in (
            ["CREATE", "TEMP", "TRIGGER"],
            ["CREATE", "TEMPORARY", "TRIGGER"],
        ):
            return TriggerParser(parts).complete()
    try:
        statements = StrictParser(error_level=ErrorLevel.RAISE).parse(
            SQLite.Tokenizer().tokenize(source),
            source,
        )
    except ParseError, TokenError, RecursionError:
        return False
    if not any(statement is not None for statement in statements):
        return False
    for statement in statements:
        if statement is None:
            continue
        if statement.key not in _STATEMENTS:
            return False
        for node in statement.walk():
            if isinstance(node, exp.Command) or node.error_messages():
                return False
            # SQLGlot deliberately permits partially built statements; these
            # optional AST fields are mandatory in complete SQLite statements.
            if isinstance(node, (exp.Select, exp.Update)) and not node.expressions:
                return False
            if isinstance(node, (exp.Update, exp.Insert, exp.Delete)) and not node.this:
                return False
            if isinstance(node, exp.Insert) and not (node.expression or node.args.get("default")):
                return False
            if isinstance(node, exp.Create):
                kind = node.args.get("kind")
                if kind == "TABLE" and not (isinstance(node.this, exp.Schema) or node.expression):
                    return False
                if kind == "VIEW" and not node.expression:
                    return False
    return True


@lru_cache(maxsize=4096)
def minify_sql(source: str, *, preserve_edges: bool = False) -> str:
    """Remove only optional SQLite whitespace/comments from complete statements."""
    # Most application literals are names, keys, or other compact non-SQL data.
    # Without whitespace/comment markers there is nothing this pass can remove.
    if _REMOVABLE.search(source) is None or not _starts_with_statement(source):
        return source
    parts = tokens(source)
    if not parts:
        return source
    # Normalize bind syntax only for the parser, never in the emitted query.
    parsed = _TOKEN.sub(
        lambda match: "?" if match.lastgroup == "parameter" else match.group(),
        source,
    )
    parsed_parts = (
        [(kind, "?" if kind == "parameter" else text) for kind, text in parts]
        if any(kind == "parameter" for kind, _ in parts)
        else parts
    )
    if not complete_statements(parsed, parts=parsed_parts):
        return source
    output = [parts[0][1]]
    for previous, current in pairwise(parts):
        left, right = previous[1], current[1]
        # SQLite rejects numeric tokens immediately followed by identifiers,
        # even though many generic SQL tokenizers accept e.g. `1FROM`.
        word_boundary = (left[-1].isalnum() or left[-1] in "_$") and (
            right[0].isalnum() or right[0] in "_$"
        )
        separator = (
            " "
            if (
                word_boundary or left + right == "/*" or tokens(left + right) != [previous, current]
            )
            else ""
        )
        output.extend((separator, right))
    result = "".join(output)
    if preserve_edges:
        result = (" " if source[0].isspace() else "") + result
        result += " " if source[-1].isspace() else ""
    return result if len(result) < len(source) else source


def _text_sensitive_literals(tree: ast.Module, nodes: list[ast.AST]) -> set[ast.Constant]:
    """Follow lexical assignments backwards from operations that inspect text.

    SQL-equivalent whitespace is not equivalent to Python string content. Keep
    literals used by string methods, comparisons or indexing, including through
    aliases and containers, without disabling minification of unrelated queries.
    """
    for operation in (add_parent, add_namespace, bind_names, resolve_names):
        cast(Callable[[ast.Module], None], operation)(tree)
    bindings: dict[ast.AST, Binding] = {}
    for node in nodes:
        for bound in cast(Sequence[Binding], node.__dict__.get("bindings", ())):
            bindings.update((reference, bound) for reference in bound.references)
    definitions: dict[Binding, list[ast.AST]] = {}
    attribute_definitions: dict[str, list[ast.AST]] = {}
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)) and node.value is not None:
            targets, value = [node.target], node.value
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            targets, value = [node.target], node.iter
        else:
            continue
        for target in targets:
            for name in ast.walk(target):
                if isinstance(name, ast.Name) and (binding := bindings.get(name)) is not None:
                    definitions.setdefault(binding, []).append(value)
                elif isinstance(name, ast.Attribute) and isinstance(name.ctx, ast.Store):
                    attribute_definitions.setdefault(name.attr, []).append(value)
    functions: dict[Binding, ast.FunctionDef | ast.AsyncFunctionDef] = {
        binding: node
        for node in nodes if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        if (binding := bindings.get(node)) is not None
    }
    resolved: dict[Binding, frozenset[ast.FunctionDef | ast.AsyncFunctionDef]] = {}

    def callees(binding: Binding) -> frozenset[ast.FunctionDef | ast.AsyncFunctionDef]:
        if binding not in resolved:
            found: set[ast.FunctionDef | ast.AsyncFunctionDef] = set()
            seen: set[Binding] = set()
            todo = [binding]
            while todo:
                current = todo.pop()
                if current in seen:
                    continue
                seen.add(current)
                if current in functions:
                    found.add(functions[current])
                todo.extend(
                    target for value in definitions.get(current, ())
                    if isinstance(value, ast.Name) and (target := bindings.get(value)) is not None
                )
            resolved[binding] = frozenset(found)
        return resolved[binding]

    for node in nodes:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        binding = bindings.get(node.func)
        if binding is None:
            continue
        for function in callees(binding):
            positional = [*function.args.posonlyargs, *function.args.args]
            arguments = [*positional, *function.args.kwonlyargs]
            if function.args.vararg is not None:
                arguments.append(function.args.vararg)
            if function.args.kwarg is not None:
                arguments.append(function.args.kwarg)
            supplied: dict[ast.arg, list[ast.AST]] = {argument: [] for argument in arguments}
            if any(isinstance(argument, ast.Starred) for argument in node.args):
                for argument in arguments:
                    supplied[argument].extend(node.args)
            else:
                for argument, value in zip(positional, node.args, strict=False):
                    supplied[argument].append(value)
                if function.args.vararg is not None:
                    supplied[function.args.vararg].extend(node.args[len(positional):])
            allowed = {argument.arg: argument for argument in [*function.args.args, *function.args.kwonlyargs]}
            for keyword in node.keywords:
                if keyword.arg is None:
                    for argument in arguments:
                        supplied[argument].append(keyword.value)
                elif keyword.arg in allowed:
                    supplied[allowed[keyword.arg]].append(keyword.value)
                elif function.args.kwarg is not None:
                    supplied[function.args.kwarg].append(keyword.value)
            defaults = zip(positional[len(positional) - len(function.args.defaults):], function.args.defaults, strict=True)
            for argument, default in defaults:
                supplied[argument].append(default)
            for argument, kw_default in zip(function.args.kwonlyargs, function.args.kw_defaults, strict=True):
                if kw_default is not None:
                    supplied[argument].append(kw_default)
            for argument, values in supplied.items():
                parameter = bindings.get(argument)
                if parameter is not None:
                    definitions.setdefault(parameter, []).extend(values)
    pending: list[ast.AST] = []
    string_methods = frozenset(dir(str))
    for node in nodes:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in string_methods:
            pending.extend((node.func.value, *node.args, *(keyword.value for keyword in node.keywords)))
        elif isinstance(node, ast.Compare):
            pending.extend((node.left, *node.comparators))
        elif isinstance(node, ast.Subscript):
            pending.extend((node.value, node.slice))
    visited: set[ast.AST] = set()
    protected: set[ast.Constant] = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            protected.add(node)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            binding = bindings.get(node)
            if binding is not None:
                pending.extend(definitions.get(binding, ()))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            pending.extend(attribute_definitions.get(node.attr, ()))
        pending.extend(ast.iter_child_nodes(node))
    return protected


def minify_sql_literals(tree: ast.Module, *, executor: ProcessPoolExecutor | None = None) -> None:
    """Minify complete SQL literals without executing application queries."""
    nodes = list(ast.walk(tree))
    protected = _text_sensitive_literals(tree, nodes)
    # Only strings cross process boundaries; keep the linked AST and its shared
    # node identities in the parent. Do not descend into f-string fragments.
    literals: list[tuple[ast.Constant, str]] = []
    pending: list[ast.AST] = [tree]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.JoinedStr):
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node not in protected:
            literals.append((node, node.value))
        pending.extend(ast.iter_child_nodes(node))
    values = list(dict.fromkeys(value for _, value in literals))
    candidates = [
        value for value in values
        if _REMOVABLE.search(value) is not None and _starts_with_statement(value)
    ]
    replacements = dict(zip(candidates, ordered_map(
        executor, partial(minify_sql, preserve_edges=True), candidates, chunksize=32
    ), strict=True))
    for node, value in literals:
        node.value = replacements.get(value, value)
