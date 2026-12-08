# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""A deliberately narrow Ibis-to-SQL translator for Boring Semantic Layer expressions.

The reverse of `sql_to_ibis`: a BSL dimension or measure is Ibis deferred text, which
this module parses with Python's own `ast` (as BSL's `safe_eval` does), checks against
a closed table of methods and operators, and rebuilds as a sqlglot tree rendered in
Ossie's portable expression language (core-spec/expression_language.md), which the
importer writes as the expression's top-level `sql`. Anything outside the table is
refused with a reason; the importer then parks the original entry in the dataset
stash so it is not lost.

Ibis is never imported. It could compile a deferred expression to SQL, but only
against a typed table schema, which a BSL YAML file does not carry.

What is refused
---------------
`_.all(...)` (percent-of-total), nested or prefixed access (`_.a.b`), `lambda`,
`ibis.*` calls, window methods (`.over`, `.lag`, `.lead`, `.cum*`), Python `and`/`or`
/`not`/`if`/`in`/`is`, chained comparisons (`1 < _.a < 2`), and any method or keyword
argument not in `METHODS`.

Addition and concatenation
--------------------------
Ibis spells concatenation `+`, like addition, and tells them apart by column type,
which a BSL file does not carry. So `+` is decided by what is around it: it is `||`
when an operand is visibly a string (a string literal, a string function, a cast to
string, a `coalesce`/`nullif`/`ifelse` over one) or the result is used as one
(`.upper()`, `== 'x'`), and addition when an operand or the use is visibly numeric.
When neither says, as in `_.a + _.b` alone, it is written as addition and reported
through `notes`, so the importer can warn: over two string columns the SQL is wrong.

Aggregates of a condition
-------------------------
Ibis sums or averages a boolean by casting it to an integer; SQL engines have no
`SUM` or `AVG` of a boolean. Where the aggregated value is visibly a condition the
cast is written (`SUM(CAST(a > 1 AS INT))`). A bare boolean column cannot be told from
a number, and is written without one.
"""

from __future__ import annotations

import ast
import functools

import sqlglot
from sqlglot import exp, generator
from sqlglot.errors import ParseError, TokenError

from .sql_to_ibis import EXTRACT_PARTS, TRUNCATE_UNITS

#: Ibis aggregate method -> SQL function (`COUNT` and `nunique` build `COUNT`).
AGGREGATE_METHODS = {
    "sum": "SUM",
    "mean": "AVG",
    "min": "MIN",
    "max": "MAX",
    "median": "MEDIAN",
    "approx_nunique": "APPROX_COUNT_DISTINCT",
    "count": "COUNT",
    "nunique": "COUNT(DISTINCT)",
    "std": "STDDEV / STDDEV_POP",
    "var": "VARIANCE / VAR_POP",
}

#: Ibis scalar method -> SQL function or operator it becomes.
SCALAR_METHODS = {
    "year": "YEAR", "quarter": "QUARTER", "month": "MONTH", "day": "DAY",
    "hour": "HOUR", "minute": "MINUTE", "second": "SECOND",
    "week_of_year": "EXTRACT(WEEK FROM ...)", "truncate": "DATE_TRUNC",
    "lower": "LOWER", "upper": "UPPER", "length": "LENGTH", "strip": "TRIM",
    "substr": "SUBSTRING", "startswith": "STARTSWITH", "endswith": "ENDSWITH",
    "contains": "CONTAINS", "abs": "ABS", "round": "ROUND", "floor": "FLOOR",
    "ceil": "CEIL", "coalesce": "COALESCE", "nullif": "NULLIF", "cast": "CAST",
    "ifelse": "CASE WHEN", "isnull": "IS NULL", "notnull": "IS NOT NULL",
    "isin": "IN", "notin": "NOT IN", "between": "BETWEEN", "like": "LIKE",
}

#: Every method the importer accepts. Each is in BSL's own `SAFE_METHOD_CALLS`.
METHODS = frozenset(AGGREGATE_METHODS) | frozenset(SCALAR_METHODS)

#: Ibis dtype string -> SQL type. `decimal(p, s)` is handled separately.
CAST_TARGETS = {
    "int64": "BIGINT",
    "float64": "DOUBLE",
    "decimal": "DECIMAL",
    "string": "VARCHAR",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "timestamp": "TIMESTAMP",
    "time": "TIME",
}

_EXTRACT_FUNCS = {
    "year": exp.Year, "quarter": exp.Quarter, "month": exp.Month, "day": exp.Day,
    "hour": exp.Hour, "minute": exp.Minute, "second": exp.Second,
}
_UNIT_NAMES = {code: unit.lower() for unit, code in TRUNCATE_UNITS.items()}
_WEEK_PART = next(part for part, m in EXTRACT_PARTS.items() if m == "week_of_year")
_UNARY_FUNCS = {
    "lower": exp.Lower, "upper": exp.Upper, "length": exp.Length, "strip": exp.Trim,
    "abs": exp.Abs, "floor": exp.Floor, "ceil": exp.Ceil,
}
# Spelled as core-spec/expression_language.md does, where sqlglot's default differs.
_SPEC_SPELLING = {"startswith": "STARTSWITH", "endswith": "ENDSWITH",
                  "contains": "CONTAINS"}

_COMPARE = {
    ast.Eq: exp.EQ, ast.NotEq: exp.NEQ, ast.Lt: exp.LT, ast.LtE: exp.LTE,
    ast.Gt: exp.GT, ast.GtE: exp.GTE,
}
_ARITH = {
    ast.Add: exp.Add, ast.Sub: exp.Sub, ast.Mult: exp.Mul, ast.Div: exp.Div,
    ast.Mod: exp.Mod,
}

# SQL precedence, lowest to highest, for inserting parentheses into a built tree.
_S_OR, _S_AND, _S_NOT, _S_CMP, _S_ADD, _S_MUL, _S_NEG, _S_ATOM = range(8)

# What kind of value a built node is, where the node itself says: enough to tell
# addition from concatenation and a condition from a number.
_STRING, _NUMBER, _BOOLEAN, _OTHER = "string", "number", "boolean", "other"
_STRING_NODES = (exp.DPipe, exp.Lower, exp.Upper, exp.Trim, exp.Substring)
_NUMBER_NODES = (exp.Sub, exp.Mul, exp.Div, exp.Mod, exp.Neg, exp.Abs, exp.Round,
                 exp.Floor, exp.Ceil, exp.Length, exp.Extract, exp.Year, exp.Quarter,
                 exp.Month, exp.Day, exp.Hour, exp.Minute, exp.Second, exp.Count,
                 exp.Sum, exp.Avg, exp.Stddev, exp.StddevPop, exp.Variance)
_BOOLEAN_NODES = (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.And, exp.Or,
                  exp.Not, exp.Is, exp.In, exp.Between, exp.Like, exp.Boolean,
                  exp.StartsWith, exp.EndsWith, exp.Contains)
_NUMBER_FUNCTIONS = frozenset({"VAR_POP", "APPROX_COUNT_DISTINCT"})
_STRING_TYPES = (exp.DataType.Type.VARCHAR, exp.DataType.Type.TEXT,
                 exp.DataType.Type.CHAR)
_NUMBER_TYPES = (exp.DataType.Type.BIGINT, exp.DataType.Type.INT,
                 exp.DataType.Type.DOUBLE, exp.DataType.Type.DECIMAL)
# Marks an addition whose operands do not say whether they are numbers or strings.
_UNDECIDED = "undecided_plus"
# The kind of a column reference, when whoever resolved the name knows it.
_KIND = "kind"


class Untranslatable(Exception):
    """An expression outside the translation table; the message is the reason."""


class _Generator(generator.Generator):
    """sqlglot's default generator, with `x IS NOT NULL` and `x NOT IN (...)` written
    the way the spec writes them rather than as `NOT x IS NULL`."""

    def not_sql(self, expression):
        inner = expression.this
        if isinstance(inner, exp.Is) and isinstance(inner.expression, exp.Null):
            return f"{self.sql(inner, 'this')} IS NOT NULL"
        if isinstance(inner, exp.In):
            return f"{self.sql(inner, 'this')} NOT IN ({self.expressions(inner, flat=True)})"
        return super().not_sql(expression)


def render(tree):
    """Render a sqlglot tree as the canonical SQL this converter emits."""
    return _Generator().generate(tree)


@functools.lru_cache(maxsize=4096)
def _needs_quotes(name):
    """True unless sqlglot reads `name` back, unquoted, as the same bare column."""
    try:
        tree = sqlglot.parse_one(name)
    except (ParseError, TokenError):
        return True
    return not (isinstance(tree, exp.Column) and not tree.table
                and tree.name == name and not tree.this.quoted)


def identifier(name):
    return exp.Identifier(this=name, quoted=_needs_quotes(name))


def column(name, qualifier=None):
    """A reference to a source column, quoted only where it must be."""
    return exp.Column(this=identifier(name),
                      table=identifier(qualifier) if qualifier else None)


@functools.lru_cache(maxsize=4096)
def declared_name(name):
    """The form a declared name is compared in (core-spec, expression_language.md,
    "normalized identifier"): a regular identifier, one that can be written without
    quotes after a dot, is upper-cased; any other name is kept as written."""
    try:
        tree = sqlglot.parse_one(f"x.{name}", into=exp.Condition)
    except (ParseError, TokenError, RecursionError):
        return name
    parts = tree.parts if isinstance(tree, exp.Column) else []
    regular = (len(parts) == 2 and isinstance(parts[1], exp.Identifier)
               and not parts[1].quoted and parts[1].name == name)
    return name.upper() if regular else name


def field_reference(name, kind=None):
    """A metric's reference to the declared field `name`.

    Unquoted where that reads back as the name. A quoted identifier is compared
    exactly, while a field whose name is a regular identifier is known by its
    upper-cased form, so a field called `on`, which has to be quoted here, is
    written `"ON"`. `kind` is `kind_of` the field's expression.
    """
    quoted = _needs_quotes(name)
    node = exp.Column(this=exp.Identifier(
        this=declared_name(name) if quoted else name, quoted=quoted))
    if kind is not None:
        node.meta[_KIND] = kind
    return node


def parse_ibis(text):
    """Parse BSL expression text as BSL does: a Python expression, retried inside
    parentheses so a multi-line method chain is accepted."""
    if not isinstance(text, str):
        raise Untranslatable(f"expression must be a string, got {type(text).__name__}")
    try:
        return ast.parse(text, mode="eval")
    except SyntaxError:
        try:
            return ast.parse(f"({text})", mode="eval")
        except SyntaxError as e:
            raise Untranslatable(f"invalid Python syntax: {e.msg}") from None


def translate(text, *, columns=None, measures=None, calculated=False, notes=None):
    """Translate one BSL expression to SQL.

    `columns` maps a name to the sqlglot node that refers to it; the default is the
    bare column. A dimension passes a resolver that inlines the dimensions it names
    and a dataset-scoped metric one that writes a declared field or `source.column`
    (see `scoping`). With `calculated`, `_.x` names a measure, not a column:
    `measures` maps each measure name to the sqlglot tree of its SQL, which is
    inlined (an Ossie metric cannot refer to another), and an unknown name is refused.

    `notes`, when given, is a list that receives a sentence for each reading the
    text alone could not settle (see "Addition and concatenation" above).

    Returns `(sql, None)`, or `(None, reason)` when the expression is refused.
    """
    tree, why = build(text, columns=columns, measures=measures, calculated=calculated,
                      notes=notes)
    return (render(tree), None) if why is None else (None, why)


def build(text, *, columns=None, measures=None, calculated=False, notes=None):
    """`translate`, returning the sqlglot tree rather than its SQL."""
    try:
        tree = parse_ibis(text)
        builder = _Builder(columns or column, measures or {}, calculated)
        node = builder.value(tree.body)
        if not _references_table(node):
            raise Untranslatable("expression references no column")
        if notes is not None:
            notes.extend(_undecided_notes(node))
        return node, None
    except Untranslatable as e:
        return None, str(e)
    except RecursionError:
        return None, "expression is too deeply nested"


def referenced_names(text):
    """The names a BSL expression reads off `_`: `_.x` and `_["x"]`. Empty for text
    that does not parse."""
    try:
        tree = parse_ibis(text)
    except Untranslatable:
        return set()
    names = set()
    for node in ast.walk(tree):
        base = getattr(node, "value", None)
        if not (isinstance(base, ast.Name) and base.id == "_"):
            continue
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            names.add(node.slice.value)
    return names


class _Table:
    """The `_` placeholder itself: the model's table, or the calculated-measure scope."""


_TABLE = _Table()


def _references_table(node):
    """True if `node` reads the table: a column reference or `COUNT(*)`."""
    return node.find(exp.Column, exp.Star) is not None


def _prec(node):
    if isinstance(node, exp.Or):
        return _S_OR
    if isinstance(node, exp.And):
        return _S_AND
    if isinstance(node, exp.Not):
        return _S_CMP if isinstance(node.this, (exp.Is, exp.In)) else _S_NOT
    if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE,
                         exp.Is, exp.In, exp.Between, exp.Like)):
        return _S_CMP
    if isinstance(node, (exp.Add, exp.Sub, exp.DPipe)):
        return _S_ADD
    if isinstance(node, (exp.Mul, exp.Div, exp.Mod)):
        return _S_MUL
    if isinstance(node, exp.Neg):
        return _S_NEG
    return _S_ATOM


def _wrap(node, min_prec):
    return exp.Paren(this=node) if _prec(node) < min_prec else node


class _Builder:
    def __init__(self, columns, measures, calculated):
        self.columns = columns
        self.measures = measures
        self.calculated = calculated
        self.in_aggregate = False

    # -- dispatch ------------------------------------------------------------
    def build(self, node):
        method = getattr(self, f"visit_{type(node).__name__}", None)
        if method is None:
            raise Untranslatable(_REFUSED_NODES.get(
                type(node), f"Python {type(node).__name__} has no SQL translation"))
        return method(node)

    def value(self, node):
        """Build `node`, which must be a value rather than the bare `_`."""
        result = self.build(node)
        if result is _TABLE:
            raise Untranslatable("bare `_` is not a value")
        return result

    # -- references ----------------------------------------------------------
    def reference(self, name):
        if self.calculated:
            if name not in self.measures:
                raise Untranslatable(f"`{name}` is not a measure of this model")
            return self.measures[name].copy()
        return self.columns(name)

    def visit_Name(self, node):
        if node.id == "ibis":
            raise Untranslatable("ibis.* calls have no SQL translation")
        if node.id != "_":
            raise Untranslatable(f"unknown name `{node.id}` (only `_` is allowed)")
        return _TABLE

    def visit_Attribute(self, node):
        if isinstance(node.value, ast.Name) and node.value.id == "ibis":
            raise Untranslatable("ibis.* calls have no SQL translation")
        base = self.build(node.value)
        if base is not _TABLE:
            raise Untranslatable(
                f"nested access `.{node.attr}` (struct fields and joined-model "
                "prefixes have no column translation)")
        if node.attr.startswith("_"):
            raise Untranslatable(f"private attribute `{node.attr}`")
        return self.reference(node.attr)

    def visit_Subscript(self, node):
        base = self.build(node.value)
        key = node.slice
        if base is not _TABLE or not (isinstance(key, ast.Constant)
                                      and isinstance(key.value, str)):
            raise Untranslatable("only `_[\"column\"]` subscripts are translatable")
        return self.reference(key.value)

    # -- literals ------------------------------------------------------------
    def visit_Constant(self, node):
        v = node.value
        if isinstance(v, bool):
            return exp.Boolean(this=v)
        if v is None:
            return exp.Null()
        if isinstance(v, str):
            return exp.Literal.string(v)
        if isinstance(v, (int, float)):
            if v != v or v in (float("inf"), float("-inf")):
                raise Untranslatable(f"non-finite number {v!r}")
            return exp.Literal.number(repr(v))
        raise Untranslatable(f"constant {v!r} has no SQL translation")

    def literal_list(self, node):
        if not isinstance(node, (ast.List, ast.Tuple)):
            raise Untranslatable("isin/notin take a list of literals")
        values = [self.value(v) for v in node.elts]
        if not all(isinstance(v, (exp.Literal, exp.Boolean, exp.Null)) or
                   (isinstance(v, exp.Neg) and isinstance(v.this, exp.Literal))
                   for v in values):
            raise Untranslatable("isin/notin take a list of literals")
        if not values:
            raise Untranslatable("isin/notin over an empty list")
        return values

    # -- operators -----------------------------------------------------------
    def visit_BinOp(self, node):
        left = self.value(node.left)
        right = self.value(node.right)
        op = type(node.op)
        if op is ast.BitAnd:
            return exp.And(this=_wrap(left, _S_AND), expression=_wrap(right, _S_AND + 1))
        if op is ast.BitOr:
            return exp.Or(this=_wrap(left, _S_OR), expression=_wrap(right, _S_OR + 1))
        if op not in _ARITH:
            raise Untranslatable(f"operator {type(node.op).__name__} has no SQL translation")
        if op is not ast.Add:
            left, right = _used_as(left, _NUMBER), _used_as(right, _NUMBER)
            prec = _S_ADD if op is ast.Sub else _S_MUL
            return _ARITH[op](this=_wrap(left, prec), expression=_wrap(right, prec + 1))
        kinds = {_kind(left), _kind(right)} - {None}
        if _STRING in kinds:
            left, right = _used_as(left, _STRING), _used_as(right, _STRING)
            return exp.DPipe(this=_wrap(left, _S_ADD), expression=_wrap(right, _S_ADD + 1),
                             safe=None)
        if kinds:
            left, right = _used_as(left, _NUMBER), _used_as(right, _NUMBER)
        added = exp.Add(this=_wrap(left, _S_ADD), expression=_wrap(right, _S_ADD + 1))
        if not kinds:
            added.meta[_UNDECIDED] = True
        return added

    def visit_UnaryOp(self, node):
        operand = self.value(node.operand)
        if isinstance(node.op, ast.USub):
            operand = _used_as(operand, _NUMBER)
            if isinstance(operand, exp.Literal) and not operand.is_string:
                return exp.Neg(this=operand)
            # `--x` would start a SQL comment, so a negated negation is parenthesised.
            return exp.Neg(this=_wrap(operand, _S_NEG + 1))
        if isinstance(node.op, ast.Invert):
            if isinstance(operand, exp.Like) and not operand.args.get("negate"):
                operand.set("negate", True)
                return operand
            return exp.Not(this=_wrap(operand, _S_NOT + 1))
        raise Untranslatable(
            f"unary {type(node.op).__name__} has no SQL translation (use ~ for NOT)")

    def visit_Compare(self, node):
        if len(node.ops) != 1:
            raise Untranslatable("chained comparison has no SQL translation")
        op = type(node.ops[0])
        if op not in _COMPARE:
            raise Untranslatable(f"comparison {op.__name__} has no SQL translation")
        left = self.value(node.left)
        right = self.value(node.comparators[0])
        if isinstance(right, exp.Null) or isinstance(left, exp.Null):
            # Ibis compiles `== None` to IS NULL; SQL `= NULL` is never true.
            if op not in (ast.Eq, ast.NotEq):
                raise Untranslatable("ordering comparison with None")
            subject = left if isinstance(right, exp.Null) else right
            test = exp.Is(this=_wrap(subject, _S_CMP + 1), expression=exp.Null())
            return exp.Not(this=test) if op is ast.NotEq else test
        # Each side is the kind of value the other visibly is.
        left, right = _used_as(left, _kind(right)), _used_as(right, _kind(left))
        return _COMPARE[op](this=_wrap(left, _S_CMP + 1), expression=_wrap(right, _S_CMP + 1))

    # -- method calls --------------------------------------------------------
    def visit_Call(self, node):
        func = node.func
        if not isinstance(func, ast.Attribute):
            raise Untranslatable("only method calls are translatable")
        if isinstance(func.value, ast.Name) and func.value.id == "ibis":
            raise Untranslatable(f"ibis.{func.attr}(...) has no SQL translation")
        name = func.attr
        receiver = self.build(func.value)
        if receiver is _TABLE:
            return self.table_method(name, node)
        if name not in METHODS:
            raise Untranslatable(_REFUSED_METHODS.get(
                name, f"method .{name}() has no SQL translation"))
        if not _references_table(receiver):
            raise Untranslatable(
                f"method .{name}() on a constant (Python values have no Ibis methods)")
        kwargs = {}
        for kw in node.keywords:
            if kw.arg is None:
                raise Untranslatable("**kwargs have no SQL translation")
            kwargs[kw.arg] = kw.value
        if name in AGGREGATE_METHODS:
            return self.aggregate(name, func.value, node.args, kwargs)
        return self.scalar(name, receiver, node.args, kwargs)

    def table_method(self, name, node):
        if name == "count" and not node.args and not node.keywords:
            if self.calculated:
                raise Untranslatable("_.count() inside a calculated measure")
            if self.in_aggregate:
                raise Untranslatable("aggregate nested inside another aggregate")
            return exp.Count(this=exp.Star())
        if name == "all":
            raise Untranslatable(
                "_.all(...) (percent of total) has no Ossie metric translation")
        raise Untranslatable(f"_.{name}(...) has no SQL translation")

    def aggregate(self, name, receiver_node, args, kwargs):
        if self.calculated:
            raise Untranslatable(f".{name}() inside a calculated measure")
        if self.in_aggregate:
            raise Untranslatable("aggregate nested inside another aggregate")
        self.in_aggregate = True
        try:
            arg = self.value(receiver_node)
        finally:
            self.in_aggregate = False
        how = None
        if name in ("std", "var"):
            how = self.keyword_literal(kwargs.pop("how", None), str, "how")
            if how not in (None, "sample", "pop"):
                raise Untranslatable(f".{name}(how={how!r}) has no SQL translation")
        if args or kwargs:
            raise Untranslatable(f".{name}() with arguments has no SQL translation")
        if name in _NUMERIC_AGGREGATES:
            arg = _used_as(arg, _NUMBER)
            if _kind(arg) == _BOOLEAN:
                # Ibis aggregates a condition as an integer, on every backend.
                arg = exp.Cast(this=arg, to=exp.DataType.build("INT"))
        elif name in ("min", "max", "median") and _kind(arg) == _BOOLEAN:
            raise Untranslatable(
                f".{name}() of a condition (Ibis computes a logical AND or OR, which "
                "Ossie SQL has no aggregate for)")
        if name == "count":
            return exp.Count(this=arg)
        if name == "nunique":
            return exp.Count(this=exp.Distinct(expressions=[arg]))
        if name == "approx_nunique":
            return exp.Anonymous(this="APPROX_COUNT_DISTINCT", expressions=[arg])
        if name == "std":
            return exp.StddevPop(this=arg) if how == "pop" else exp.Stddev(this=arg)
        if name == "var":
            if how == "pop":
                return exp.Anonymous(this="VAR_POP", expressions=[arg])
            return exp.Variance(this=arg)
        cls = {"sum": exp.Sum, "mean": exp.Avg, "min": exp.Min, "max": exp.Max,
               "median": exp.Median}[name]
        return cls(this=arg)

    def keyword_literal(self, node, kind, what):
        if node is None:
            return None
        if (kind is int and isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)
                and isinstance(node.operand, ast.Constant)
                and type(node.operand.value) is int):
            return -node.operand.value
        if not (isinstance(node, ast.Constant) and isinstance(node.value, kind)
                and not isinstance(node.value, bool)):
            raise Untranslatable(f"`{what}` must be a literal {kind.__name__}")
        return node.value

    def positional(self, name, args, kwargs, n_min, n_max):
        if kwargs:
            raise Untranslatable(f".{name}() with keyword arguments")
        if not n_min <= len(args) <= n_max:
            raise Untranslatable(f".{name}() with {len(args)} arguments")
        return args

    def scalar(self, name, recv, args, kwargs):
        if name in _STRING_METHODS:
            recv = _used_as(recv, _STRING)
        elif name in _NUMBER_METHODS:
            recv = _used_as(recv, _NUMBER)
        if name in _EXTRACT_FUNCS or name in _UNARY_FUNCS:
            self.positional(name, args, kwargs, 0, 0)
            cls = _EXTRACT_FUNCS.get(name) or _UNARY_FUNCS[name]
            return cls(this=recv)
        if name == "week_of_year":
            self.positional(name, args, kwargs, 0, 0)
            return exp.Extract(this=exp.var(_WEEK_PART), expression=recv)
        if name == "truncate":
            (unit,) = self.positional(name, args, kwargs, 1, 1)
            code = self.keyword_literal(unit, str, "unit")
            if code not in _UNIT_NAMES:
                raise Untranslatable(f".truncate({code!r}) has no SQL translation")
            return exp.Anonymous(this="DATE_TRUNC",
                                 expressions=[exp.Literal.string(_UNIT_NAMES[code]), recv])
        if name == "substr":
            start, *rest = self.positional(name, args, kwargs, 1, 2)
            begin = self.keyword_literal(start, int, "start")
            if begin < 0:
                raise Untranslatable(".substr() with a negative start")
            length = self.value(rest[0]) if rest else None
            return exp.Substring(this=recv, start=exp.Literal.number(begin + 1),
                                 length=length)
        if name in _SPEC_SPELLING:
            (arg,) = self.positional(name, args, kwargs, 1, 1)
            return exp.Anonymous(this=_SPEC_SPELLING[name],
                                 expressions=[recv, self.value(arg)])
        if name == "round":
            # Ibis takes `digits` positionally only.
            self.positional(name, args, kwargs, 0, 1)
            return exp.Round(this=recv, decimals=self.value(args[0]) if args else None)
        if name == "coalesce":
            self.positional(name, args, kwargs, 1, 64)
            return exp.Coalesce(this=recv, expressions=[self.value(a) for a in args])
        if name == "nullif":
            (arg,) = self.positional(name, args, kwargs, 1, 1)
            return exp.Nullif(this=recv, expression=self.value(arg))
        if name == "cast":
            (target,) = self.positional(name, args, kwargs, 1, 1)
            return exp.Cast(this=recv, to=_cast_type(self.keyword_literal(target, str, "dtype")))
        if name == "ifelse":
            yes, no = self.positional(name, args, kwargs, 2, 2)
            return exp.Case(ifs=[exp.If(this=recv, true=self.value(yes))],
                            default=self.value(no))
        if name in ("isnull", "notnull"):
            self.positional(name, args, kwargs, 0, 0)
            test = exp.Is(this=_wrap(recv, _S_CMP + 1), expression=exp.Null())
            return exp.Not(this=test) if name == "notnull" else test
        if name in ("isin", "notin"):
            (values,) = self.positional(name, args, kwargs, 1, 1)
            test = exp.In(this=_wrap(recv, _S_CMP + 1), expressions=self.literal_list(values))
            return exp.Not(this=test) if name == "notin" else test
        if name == "between":
            low, high = self.positional(name, args, kwargs, 2, 2)
            return exp.Between(this=_wrap(recv, _S_CMP + 1),
                               low=_wrap(self.value(low), _S_CMP + 1),
                               high=_wrap(self.value(high), _S_CMP + 1))
        if name == "like":
            (pattern,) = self.positional(name, args, kwargs, 1, 1)
            return exp.Like(this=_wrap(recv, _S_CMP + 1), expression=self.value(pattern))
        raise Untranslatable(f"method .{name}() has no SQL translation")


def _cast_type(dtype):
    target = CAST_TARGETS.get(dtype)
    if target is None:
        body = dtype.replace(" ", "")
        if body.startswith("decimal(") and body.endswith(")"):
            p, _, s = body[len("decimal("):-1].partition(",")
            if p.isdigit() and s.isdigit():
                target = f"DECIMAL({int(p)}, {int(s)})"
    if target is None:
        raise Untranslatable(f".cast({dtype!r}) has no SQL translation")
    return exp.DataType.build(target)


_NUMERIC_AGGREGATES = frozenset({"sum", "mean", "std", "var"})
_STRING_METHODS = frozenset({"lower", "upper", "length", "strip", "substr",
                             "startswith", "endswith", "contains", "like"})
_NUMBER_METHODS = frozenset({"abs", "round", "floor", "ceil"})


def kind_of(tree):
    """What kind of value a SQL expression visibly is ("string", "number", "boolean",
    "other"), or None when only column types could say."""
    return None if tree is None else _kind(tree)


def _kind(node):
    if isinstance(node, exp.Paren):
        return _kind(node.this)
    if isinstance(node, exp.Column):
        return node.meta.get(_KIND)
    if isinstance(node, exp.Literal):
        return _STRING if node.is_string else _NUMBER
    if isinstance(node, exp.Cast):
        target = node.to.this
        if target in _STRING_TYPES:
            return _STRING
        if target in _NUMBER_TYPES:
            return _NUMBER
        return _BOOLEAN if target == exp.DataType.Type.BOOLEAN else _OTHER
    if isinstance(node, exp.Add):
        return None if node.meta.get(_UNDECIDED) else _NUMBER
    if isinstance(node, _STRING_NODES):
        return _STRING
    if isinstance(node, _NUMBER_NODES):
        return _NUMBER
    if isinstance(node, _BOOLEAN_NODES):
        return _BOOLEAN
    if isinstance(node, exp.Anonymous):
        name = node.name.upper()
        if name in _SPEC_SPELLING.values():
            return _BOOLEAN
        return _NUMBER if name in _NUMBER_FUNCTIONS else _OTHER
    if isinstance(node, (exp.Min, exp.Max, exp.Median)):
        return _kind(node.this)
    if isinstance(node, exp.Coalesce):
        return _first_kind([node.this, *node.expressions])
    if isinstance(node, exp.Nullif):
        return _first_kind([node.this, node.expression])
    if isinstance(node, exp.Case):
        return _first_kind([*(branch.args["true"] for branch in node.args["ifs"]),
                            node.args.get("default")])
    return None


def _first_kind(nodes):
    return next((kind for kind in map(_kind, nodes) if kind is not None), None)


def _used_as(node, kind):
    """`node`, now that its use shows it is a `kind`: an addition left undecided
    becomes a concatenation when it is used as a string, and is settled as an addition
    when it is used as anything else. With no `kind` it is returned as it is."""
    if kind is None:
        return node
    if isinstance(node, exp.Paren):
        node.set("this", _used_as(node.this, kind))
        return node
    if isinstance(node, exp.Add) and node.meta.get(_UNDECIDED):
        del node.meta[_UNDECIDED]
        left, right = _used_as(node.this, kind), _used_as(node.expression, kind)
        if kind == _STRING:
            return exp.DPipe(this=left, expression=right, safe=None)
        node.set("this", left)
        node.set("expression", right)
    return node


def _undecided_notes(tree):
    return [
        f"`{render(node)}` is read as addition; over string columns Boring Semantic "
        "Layer concatenates, and a file does not say which these are"
        for node in tree.find_all(exp.Add) if node.meta.get(_UNDECIDED)]


_REFUSED_NODES = {
    ast.Lambda: "lambda has no SQL translation",
    ast.BoolOp: "Python and/or has no SQL translation (use & and |)",
    ast.IfExp: "Python `a if c else b` has no SQL translation (use .ifelse)",
    ast.Dict: "dict literal has no SQL translation",
    ast.List: "list literal outside isin/notin",
    ast.Tuple: "tuple literal outside isin/notin",
    ast.Slice: "slice has no SQL translation",
}

_REFUSED_METHODS = {
    "over": "window method .over() has no Ossie metric translation",
    "lag": "window method .lag() has no Ossie metric translation",
    "lead": "window method .lead() has no Ossie metric translation",
    "cumsum": "window method .cumsum() has no Ossie metric translation",
    "cummean": "window method .cummean() has no Ossie metric translation",
    "cummin": "window method .cummin() has no Ossie metric translation",
    "cummax": "window method .cummax() has no Ossie metric translation",
    "all": ".all() (percent of total) has no Ossie metric translation",
}
