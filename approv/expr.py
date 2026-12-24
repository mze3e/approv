"""Conditions and values written in workflow definitions, evaluated without ``eval``.

A small subset of Python: names are case fields, plus ``and or not``,
comparisons, ``in``, arithmetic and a few functions. A missing or empty value
makes an ordering comparison false, so write rules so that "false" is the
careful outcome.
"""

from __future__ import annotations

import ast
import operator
from datetime import date


class ExprError(ValueError):
    pass


MAX_LENGTH = 500
# Limits on what evaluating may build, however often a workflow repeats it.
MAX_TEXT = 10_000
MAX_NUMBER = 10**18


def _days_between(start, end):
    return (date.fromisoformat(str(end)[:10]) - date.fromisoformat(str(start)[:10])).days


FUNCTIONS = {
    "len": lambda v: 0 if v is None else len(v),
    "lower": lambda v: "" if v is None else str(v).lower(),
    "number": lambda v: None if v in (None, "") else float(v),
    "today": lambda: date.today().isoformat(),
    "days_between": _days_between,
}
ORDER = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
ARITHMETIC = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Mod: operator.mod,
}
ALLOWED = (
    ast.Expression, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.BinOp,
    ast.Compare, ast.Eq, ast.NotEq, ast.In, ast.NotIn, ast.Name, ast.Load, ast.Constant,
    ast.List, ast.Tuple, ast.Call, *ORDER, *ARITHMETIC,
)


def parse(source: str) -> ast.Expression:
    """Check ``source`` and return its tree. Raises :class:`ExprError`."""
    if not isinstance(source, str) or not source.strip() or len(source) > MAX_LENGTH:
        raise ExprError(f"Not a usable expression: {source!r}")
    try:
        tree = ast.parse(source.strip(), mode="eval")
    except (SyntaxError, ValueError, RecursionError) as e:
        raise ExprError(f"Cannot read expression {source!r}: {e}") from e
    for node in ast.walk(tree):
        if not isinstance(node, ALLOWED):
            raise ExprError(f"'{type(node).__name__}' is not allowed in {source!r}")
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None)
            if node.keywords or name not in (*FUNCTIONS, "field"):
                raise ExprError(f"Unknown function in {source!r}")
    return tree


def evaluate(source: str, data: dict):
    try:
        return _value(parse(source).body, data)
    except ExprError:
        raise
    except Exception as e:
        raise ExprError(f"Cannot evaluate {source!r}: {e}") from e


def _value(node, data):
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return data.get(node.id)
    if isinstance(node, (ast.List, ast.Tuple)):
        items = [_value(v, data) for v in node.elts]
        if any(isinstance(v, (list, dict)) for v in items):
            raise ExprError("A list cannot hold lists")
        if sum(len(v) for v in items if isinstance(v, str)) > MAX_TEXT:
            raise ExprError("The list is too large")
        return items
    if isinstance(node, ast.BoolOp):
        stop_at = isinstance(node.op, ast.Or)
        for part in node.values:
            if bool(_value(part, data)) is stop_at:
                return stop_at
        return not stop_at
    if isinstance(node, ast.UnaryOp):
        value = _value(node.operand, data)
        return not value if isinstance(node.op, ast.Not) else -value
    if isinstance(node, ast.BinOp):
        left, right = _value(node.left, data), _value(node.right, data)
        # Keeps a definition from building huge strings or lists.
        both_numbers = all(isinstance(v, (int, float)) for v in (left, right))
        both_text = isinstance(node.op, ast.Add) and all(isinstance(v, str) for v in (left, right))
        if not (both_numbers or both_text):
            raise ExprError("Arithmetic needs numbers")
        if both_text:
            if len(left) + len(right) > MAX_TEXT:
                raise ExprError("The text is too long")
            return left + right
        if any(abs(v) > MAX_NUMBER for v in (left, right)):
            raise ExprError("The number is too large")
        result = ARITHMETIC[type(node.op)](left, right)
        if not abs(result) <= MAX_NUMBER:
            raise ExprError("The number is too large")
        return result
    if isinstance(node, ast.Call):
        args = [_value(a, data) for a in node.args]
        if node.func.id == "field":
            return data.get(args[0])
        return FUNCTIONS[node.func.id](*args)
    left = _value(node.left, data)
    for op, part in zip(node.ops, node.comparators):
        right = _value(part, data)
        if not _compare(op, left, right):
            return False
        left = right
    return True


def _compare(op, left, right) -> bool:
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, (ast.In, ast.NotIn)):
        if right is None:
            return False
        return (left in right) is isinstance(op, ast.In)
    if left in (None, "") or right in (None, ""):
        return False
    return ORDER[type(op)](left, right)
