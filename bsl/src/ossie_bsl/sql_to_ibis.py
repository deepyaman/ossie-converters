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

"""A deliberately narrow SQL-to-Ibis translator for Apache Ossie expressions.

Boring Semantic Layer (BSL) dimensions and measures are Ibis deferred expressions
written as text (`_.distance.sum()`), which BSL evaluates through an AST allowlist
(`boring_semantic_layer.safe_eval`). Rather than attempt a general translation, this
module recognises a closed table of SQL shapes whose Ibis equivalent is unambiguous,
and refuses everything else with a reason.

The governing rule is the one the Power BI and Holistics converters state: never emit
a plausible-looking expression that means something else. A refused field or metric
is reported and dropped; a mistranslated one would load in BSL and quietly return a
wrong number.

What is translated
------------------
Column references, literals, arithmetic, comparisons, `AND`/`OR`/`NOT`, `IS [NOT]
NULL`, `[NOT] IN`, `BETWEEN`, `LIKE`, a single-branch `CASE`, and the functions in
`AGGREGATES`, `UNARY_METHODS`, `EXTRACT_PARTS`, `TRUNCATE_UNITS` and `CAST_TYPES`::

    SUM(amount)                   ->  _.amount.sum()
    COUNT(*)                      ->  _.count()
    COUNT(DISTINCT customer_id)   ->  _.customer_id.nunique()
    a = 1 AND b = 2               ->  (_.a == 1) & (_.b == 2)
    DATE_TRUNC('month', ts)       ->  _.ts.truncate('M')

What is refused
---------------
Window functions (`OVER`), `FILTER`, `WITHIN GROUP`, `DISTINCT` outside `COUNT`, an
aggregate nested inside another, a function not in the tables, a column qualified by
another dataset or by a catalog/schema, multi-branch or simple `CASE`, and a method
call on a bare literal (Ibis has no method on a Python number).

Python precedence
-----------------
Python binds `&`, `|` and `~` tighter than `==`, the reverse of SQL's `AND`, `OR`
and `NOT`, so `a = 1 AND b = 2` must become `(_.a == 1) & (_.b == 2)`: written
without the parentheses it parses as `_.a == (1 & _.b) == 2`. Every operand is
parenthesised by Python's own precedence, and the right operand of an operator of
equal precedence always is, so the tree shape survives the trip back to SQL.
"""

from __future__ import annotations

import ast
import json
import keyword

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError

from ._common import READABLE_DIALECTS

#: Aggregate -> (Ibis method, keyword arguments). `COUNT` is handled separately
#: (`COUNT(*)`, `COUNT(x)` and `COUNT(DISTINCT x)` are three different methods).
AGGREGATES = {
    exp.Sum: ("sum", ""),
    exp.Avg: ("mean", ""),
    exp.Min: ("min", ""),
    exp.Max: ("max", ""),
    exp.Median: ("median", ""),
    exp.ApproxDistinct: ("approx_nunique", ""),
    exp.Stddev: ("std", ""),
    exp.StddevSamp: ("std", ""),
    exp.StddevPop: ("std", "how='pop'"),
    exp.Variance: ("var", ""),
    exp.VariancePop: ("var", "how='pop'"),
}

#: One-argument scalar function -> Ibis method with no arguments.
UNARY_METHODS = {
    exp.Year: "year",
    exp.Quarter: "quarter",
    exp.Month: "month",
    exp.Day: "day",
    exp.Hour: "hour",
    exp.Minute: "minute",
    exp.Second: "second",
    exp.Lower: "lower",
    exp.Upper: "upper",
    exp.Length: "length",
    exp.Trim: "strip",
    exp.Abs: "abs",
    exp.Floor: "floor",
    exp.Ceil: "ceil",
}

#: `EXTRACT(part FROM x)` -> Ibis method. DAYOFWEEK is absent on purpose: Ibis numbers
#: weekdays from Monday = 0, SQL engines from Sunday = 0 or 1.
EXTRACT_PARTS = {
    "YEAR": "year",
    "QUARTER": "quarter",
    "MONTH": "month",
    "WEEK": "week_of_year",
    "DAY": "day",
    "HOUR": "hour",
    "MINUTE": "minute",
    "SECOND": "second",
}

#: `DATE_TRUNC` unit -> Ibis `truncate` unit code.
TRUNCATE_UNITS = {
    "YEAR": "Y",
    "QUARTER": "Q",
    "MONTH": "M",
    "WEEK": "W",
    "DAY": "D",
    "HOUR": "h",
    "MINUTE": "m",
    "SECOND": "s",
}

#: Two-argument string predicate -> Ibis method.
STRING_PREDICATES = {
    exp.StartsWith: "startswith",
    exp.EndsWith: "endswith",
    exp.Contains: "contains",
}

#: SQL `CAST` target -> Ibis dtype string. A parameterised DECIMAL keeps its
#: precision and scale (`decimal(10, 2)`); any other parameterised type is refused.
CAST_TYPES = {
    exp.DataType.Type.TINYINT: "int64",
    exp.DataType.Type.SMALLINT: "int64",
    exp.DataType.Type.INT: "int64",
    exp.DataType.Type.BIGINT: "int64",
    exp.DataType.Type.FLOAT: "float64",
    exp.DataType.Type.DOUBLE: "float64",
    exp.DataType.Type.DECIMAL: "decimal",
    exp.DataType.Type.VARCHAR: "string",
    exp.DataType.Type.CHAR: "string",
    exp.DataType.Type.TEXT: "string",
    exp.DataType.Type.BOOLEAN: "boolean",
    exp.DataType.Type.DATE: "date",
    exp.DataType.Type.TIMESTAMP: "timestamp",
    exp.DataType.Type.TIME: "time",
}

_COMPARISONS = {
    exp.EQ: "==",
    exp.NEQ: "!=",
    exp.LT: "<",
    exp.LTE: "<=",
    exp.GT: ">",
    exp.GTE: ">=",
}

_ARITHMETIC = {
    exp.Add: "+",
    exp.Sub: "-",
    exp.Mul: "*",
    exp.Div: "/",
    exp.Mod: "%",
}

# Python operator precedence, lowest to highest (only the levels emitted here).
_P_CMP = 1
_P_OR = 2
_P_AND = 3
_P_ADD = 4
_P_MUL = 5
_P_UNARY = 6
_P_ATOM = 9

_BINARY_PREC = {"|": _P_OR, "&": _P_AND, "+": _P_ADD, "-": _P_ADD,
                "*": _P_MUL, "/": _P_MUL, "%": _P_MUL}

#: Public attributes of an Ibis table. `_.count` resolves to the table method, not a
#: column named `count`, so such a column is written `_["count"]`. Taken from Ibis
#: 11.0.0's `Table`; the gated test asserts it still covers the installed Ibis.
IBIS_TABLE_ATTRIBUTES = frozenset({
    "agg", "aggregate", "alias", "anti_join", "any_inner_join", "any_left_join",
    "as_scalar", "as_table", "asof_join", "bind", "cache", "cast", "columns",
    "compile", "count", "cross_join", "describe", "difference", "distinct", "drop",
    "drop_null", "dropna", "equals", "execute", "fill_null", "fillna", "filter",
    "get_backend", "get_name", "group_by", "head", "info", "inner_join", "intersect",
    "join", "left_join", "limit", "mutate", "nunique", "op", "order_by",
    "outer_join", "pipe", "pivot_longer", "pivot_wider", "preview", "projection",
    "relocate", "rename", "right_join", "rowid", "sample", "schema", "select",
    "semi_join", "sql", "to_array", "to_csv", "to_delta", "to_json", "to_pandas",
    "to_pandas_batches", "to_parquet", "to_parquet_dir", "to_polars", "to_pyarrow",
    "to_pyarrow_batches", "to_sql", "to_torch", "to_xlsx", "topk", "try_cast",
    "unbind", "union", "unnest", "unpack", "value_counts", "view", "visualize",
    "window_by",
})

#: Public attributes of the scope a BSL calculated measure is evaluated against
#: (`MeasureScope` and the calc compiler's `IbisCalcScope`).
MEASURE_SCOPE_ATTRIBUTES = frozenset({
    "all", "known", "known_set", "post_agg", "prefer_known", "tbl",
})


class Untranslatable(Exception):
    """An expression outside the translation table; the message is the reason."""


def name_ref(name, *, calculated=False):
    """The Ibis deferred reference to a column (or, `calculated`, a measure).

    `_.name` when that is a plain attribute that resolves to the column; otherwise
    `_["name"]`: a Python keyword, a non-identifier, a `_`-prefixed name (BSL's
    sandbox refuses private attributes, but not subscripts), or a name that collides
    with an attribute of the object `_` stands for.
    """
    taken = MEASURE_SCOPE_ATTRIBUTES if calculated else IBIS_TABLE_ATTRIBUTES
    if (name.isidentifier() and name.isascii() and not keyword.iskeyword(name)
            and not name.startswith("_") and name not in taken):
        return f"_.{name}"
    return f"_[{json.dumps(name, ensure_ascii=False)}]"


def parse_sql(sql, dialect):
    """Parse an Ossie expression with the reader for its dialect."""
    if dialect not in READABLE_DIALECTS:
        raise Untranslatable(f"dialect {dialect} is not SQL this converter reads")
    try:
        tree = sqlglot.parse_one(sql, read=READABLE_DIALECTS[dialect])
        if dialect == "BIGQUERY":
            _mark_bigquery_weeks(tree)
        return tree
    except (ParseError, TokenError) as e:
        raise Untranslatable(f"cannot parse: {str(e).splitlines()[0]}") from e
    except RecursionError as e:
        raise Untranslatable("expression is too deeply nested") from e


# BigQuery's `WEEK` part is the week from the first Sunday of the year (0 to 53), and
# its ISO week is `ISOWEEK`; in every other dialect read here `WEEK` is the ISO week,
# which is what Ibis `week_of_year()` computes. The parts are renamed at parse time so
# the tree means the same whatever it is later inlined into.
_SUNDAY_WEEK = "WEEK_FROM_SUNDAY"


def _mark_bigquery_weeks(tree):
    for node in tree.find_all(exp.Extract):
        part = node.this.name.upper() if isinstance(node.this, exp.Var) else ""
        if part == "WEEK":
            node.set("this", exp.var(_SUNDAY_WEEK))
        elif part == "ISOWEEK":
            node.set("this", exp.var("WEEK"))


def translate(sql, dialect, *, strip_table=None, calculated=False):
    """Translate one Ossie SQL expression to Ibis deferred text.

    Every column is read as a column of the model's table. `strip_table` is the
    dataset whose own qualifier is dropped (`orders.amount` -> `_.amount` on the
    `orders` model); any other qualifier is refused. A metric expression, whose names
    are fields rather than columns, goes through `scoping.DatasetScope` first, which
    resolves them and calls `translate_tree`. `calculated` selects the
    calculated-measure scope, where a name is a measure.

    Returns `(text, None)`, or `(None, reason)` when the expression is refused.
    """
    try:
        tree = parse_sql(sql, dialect)
    except Untranslatable as e:
        return None, str(e)
    return translate_tree(tree, strip_table=strip_table, calculated=calculated)


def translate_tree(tree, *, strip_table=None, calculated=False):
    """`translate` for an expression that is already parsed."""
    try:
        if not _references_table(tree):
            raise Untranslatable("expression references no column")
        translator = _Translator(strip_table, calculated)
        text, _prec = translator.visit(tree)
    except Untranslatable as e:
        return None, str(e)
    except RecursionError:
        return None, "expression is too deeply nested"
    return text, None


def _is_literal(node):
    """A literal value, counting a negative number (`-2` parses as a negation)."""
    if isinstance(node, exp.Neg):
        return isinstance(node.this, exp.Literal) and not node.this.is_string
    return isinstance(node, (exp.Literal, exp.Boolean, exp.Null))


def _counts_rows(node):
    """True for `COUNT(1)` and the like: a non-null constant is counted once per row,
    which is `COUNT(*)`."""
    return (isinstance(node, exp.Count) and not node.expressions
            and _is_literal(node.this) and not isinstance(node.this, exp.Null))


def _references_table(node):
    """True if `node` reads the table: a column reference, `COUNT(*)` or `COUNT(1)`."""
    return node.find(exp.Column, exp.Star) is not None or any(
        _counts_rows(count) for count in node.find_all(exp.Count))


class _Translator:
    def __init__(self, strip_table, calculated):
        self.strip_table = strip_table
        self.calculated = calculated
        self.in_aggregate = False

    # Each visitor returns (python_text, precedence).
    def visit(self, node):
        if isinstance(node, exp.Paren):
            return self.visit(node.this)
        for cls in type(node).__mro__:
            method = getattr(self, f"visit_{cls.__name__}", None)
            if method is not None:
                return method(node)
        if isinstance(node, exp.Func):
            name = node.sql_name() if hasattr(node, "sql_name") else type(node).__name__
            raise Untranslatable(f"function {name} has no Ibis translation")
        raise Untranslatable(f"{node.key.upper()} has no Ibis translation")

    def operand(self, node, min_prec):
        """Visit `node`, parenthesising it unless it binds at least `min_prec`."""
        text, prec = self.visit(node)
        return (f"({text})" if prec < min_prec else text), prec

    def receiver(self, node):
        """Text for the object a method is called on."""
        if not _references_table(node):
            raise Untranslatable(
                f"method call on the constant {node.sql()} (Python values have no "
                "Ibis methods)")
        text, _ = self.operand(node, _P_ATOM)
        return text

    def args(self, nodes):
        return ", ".join(self.visit(n)[0] for n in nodes)

    def method(self, node, name, args=""):
        return f"{self.receiver(node)}.{name}({args})", _P_ATOM

    # -- leaves --------------------------------------------------------------
    def visit_Column(self, node):
        if isinstance(node.this, exp.Star):
            raise Untranslatable("* is only translatable as COUNT(*)")
        if node.args.get("catalog") or node.args.get("db"):
            raise Untranslatable(f"catalog/schema-qualified column {node.sql()}")
        if node.table:
            if self.strip_table is None or node.table != self.strip_table:
                raise Untranslatable(
                    f"column {node.sql()} belongs to another dataset")
        return name_ref(node.name, calculated=self.calculated), _P_ATOM

    def visit_Literal(self, node):
        if node.is_string:
            return repr(node.this), _P_ATOM
        text = node.this
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            raise Untranslatable(f"number literal {text} is not a Python number") from None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise Untranslatable(f"number literal {text} is not a Python number")
        return text, _P_ATOM

    def visit_Boolean(self, node):
        return ("True" if node.this else "False"), _P_ATOM

    def visit_Null(self, node):
        return "None", _P_ATOM

    # -- operators -----------------------------------------------------------
    def binary(self, left, right, op):
        if op in ("/", "%") and not _references_table(left) and not _references_table(right):
            # Python evaluates a constant sub-expression when BSL reads the text.
            if op == "%":
                raise Untranslatable(
                    "constant % is computed by Python, whose result takes the sign of "
                    "the divisor where SQL's takes the dividend's")
            if isinstance(right, exp.Literal) and not right.is_string and float(
                    right.this) == 0:
                raise Untranslatable(
                    "division by a constant zero (Python would raise when Boring "
                    "Semantic Layer reads the expression)")
        prec = _BINARY_PREC[op]
        lhs, _ = self.operand(left, prec)
        rhs, _ = self.operand(right, prec + 1)
        return f"{lhs} {op} {rhs}", prec

    def visit_Binary(self, node):
        for cls, op in _ARITHMETIC.items():
            if isinstance(node, cls):
                return self.binary(node.left, node.right, op)
        for cls, op in _COMPARISONS.items():
            if isinstance(node, cls):
                if isinstance(node.left, exp.Null) or isinstance(node.right, exp.Null):
                    # SQL `x = NULL` is never true; Ibis `x == None` means IS NULL.
                    raise Untranslatable(
                        "comparison with NULL (use IS [NOT] NULL)")
                # Comparisons chain in Python, so a comparison operand is always
                # parenthesised.
                lhs, _ = self.operand(node.left, _P_CMP + 1)
                rhs, _ = self.operand(node.right, _P_CMP + 1)
                return f"{lhs} {op} {rhs}", _P_CMP
        if isinstance(node, exp.And):
            return self.binary(node.left, node.right, "&")
        if isinstance(node, exp.Or):
            return self.binary(node.left, node.right, "|")
        if isinstance(node, exp.DPipe):
            return self.binary(node.left, node.right, "+")
        raise Untranslatable(f"operator {node.key.upper()} has no Ibis translation")

    def visit_Neg(self, node):
        text, _ = self.operand(node.this, _P_UNARY)
        return f"-{text}", _P_UNARY

    def visit_Not(self, node):
        inner = node.this
        if isinstance(inner, exp.Paren):
            inner = inner.this
        if isinstance(inner, exp.Is):
            return self.visit_Is(inner, negate=True)
        if isinstance(inner, exp.In):
            return self.visit_In(inner, negate=True)
        text, _ = self.operand(node.this, _P_UNARY)
        return f"~{text}", _P_UNARY

    def visit_Is(self, node, negate=False):
        if not isinstance(node.expression, exp.Null):
            raise Untranslatable("IS is only translatable as IS [NOT] NULL")
        return self.method(node.this, "notnull" if negate else "isnull")

    def visit_In(self, node, negate=False):
        if node.args.get("query") or node.args.get("unnest") or node.args.get("field"):
            raise Untranslatable("IN is only translatable over a list of values")
        values = node.expressions
        if not all(_is_literal(v) for v in values):
            raise Untranslatable("IN is only translatable over a list of literals")
        return self.method(node.this, "notin" if negate else "isin",
                           f"[{self.args(values)}]")

    def visit_Between(self, node):
        if node.args.get("symmetric"):
            raise Untranslatable("BETWEEN SYMMETRIC has no Ibis translation")
        return self.method(node.this, "between",
                           self.args([node.args["low"], node.args["high"]]))

    def visit_Like(self, node):
        text, prec = self.method(node.this, "like", self.args([node.expression]))
        if node.args.get("negate"):
            return f"~{text}", _P_UNARY
        return text, prec

    def visit_Escape(self, node):
        raise Untranslatable("LIKE ... ESCAPE has no Ibis translation")

    # -- CASE ----------------------------------------------------------------
    def visit_Case(self, node):
        if node.this is not None:
            raise Untranslatable("simple CASE (CASE x WHEN ...) has no Ibis translation")
        ifs = node.args.get("ifs") or []
        default = node.args.get("default")
        if len(ifs) != 1:
            raise Untranslatable(
                "only CASE WHEN c THEN a [ELSE b] END (one branch) is translatable")
        branch = ifs[0]
        # A CASE with no ELSE yields NULL where the condition does not hold.
        otherwise = "None" if default is None else self.visit(default)[0]
        return self.method(branch.this, "ifelse",
                           f"{self.visit(branch.args['true'])[0]}, {otherwise}")

    # -- aggregates ----------------------------------------------------------
    def aggregate_arg(self, node):
        if self.in_aggregate:
            raise Untranslatable("aggregate nested inside another aggregate")
        arg = node.this
        if isinstance(arg, exp.Distinct):
            raise Untranslatable(f"{node.key.upper()}(DISTINCT ...) has no Ibis translation")
        return arg

    def run_aggregate(self, arg, name, kwargs=""):
        self.in_aggregate = True
        try:
            return self.method(arg, name, kwargs)
        finally:
            self.in_aggregate = False

    def visit_AggFunc(self, node):
        for cls in type(node).__mro__:
            if cls in AGGREGATES:
                name, kwargs = AGGREGATES[cls]
                arg = self.aggregate_arg(node)
                if node.expressions:
                    raise Untranslatable(f"{node.key.upper()} with extra arguments")
                return self.run_aggregate(arg, name, kwargs)
        raise Untranslatable(f"aggregate {node.key.upper()} has no Ibis translation")

    def visit_Count(self, node):
        if self.in_aggregate:
            raise Untranslatable("aggregate nested inside another aggregate")
        arg = node.this
        if node.expressions:
            raise Untranslatable("COUNT with extra arguments")
        if _counts_rows(node) or isinstance(arg, exp.Star) or (
                isinstance(arg, exp.Column) and isinstance(arg.this, exp.Star)):
            return "_.count()", _P_ATOM
        if isinstance(arg, exp.Distinct):
            if len(arg.expressions) != 1:
                raise Untranslatable("COUNT(DISTINCT ...) over several columns")
            return self.run_aggregate(arg.expressions[0], "nunique")
        if arg is None:
            raise Untranslatable("COUNT() without an argument")
        return self.run_aggregate(arg, "count")

    def visit_Window(self, node):
        raise Untranslatable("window functions (OVER) have no BSL measure translation")

    def visit_Filter(self, node):
        raise Untranslatable("aggregate FILTER (WHERE ...) has no Ibis translation")

    def visit_WithinGroup(self, node):
        raise Untranslatable("WITHIN GROUP has no Ibis translation")

    # -- scalar functions ----------------------------------------------------
    def visit_Func(self, node):
        for cls in type(node).__mro__:
            if cls in UNARY_METHODS:
                if isinstance(node, exp.Trim) and (node.args.get("position")
                                                   or node.expression is not None):
                    raise Untranslatable("TRIM with LEADING/TRAILING or characters")
                if isinstance(node, exp.Round):
                    break
                extra = [v for k, v in node.args.items() if k != "this" and v]
                if extra:
                    raise Untranslatable(f"{node.key.upper()} with extra arguments")
                return self.method(node.this, UNARY_METHODS[cls])
            if cls in STRING_PREDICATES:
                return self.method(node.this, STRING_PREDICATES[cls],
                                   self.args([node.expression]))
        name = node.sql_name() if hasattr(node, "sql_name") else node.key.upper()
        raise Untranslatable(f"function {name} has no Ibis translation")

    def visit_Round(self, node):
        decimals = node.args.get("decimals")
        if node.args.get("truncate"):
            raise Untranslatable("ROUND with a truncate flag")
        if decimals is None:
            return self.method(node.this, "round")
        return self.method(node.this, "round", self.args([decimals]))

    def visit_Extract(self, node):
        part = node.this.name.upper()
        if part == _SUNDAY_WEEK:
            raise Untranslatable(
                "BigQuery EXTRACT(WEEK ...) counts weeks from Sunday, which Ibis has no "
                "method for (EXTRACT(ISOWEEK ...) is week_of_year)")
        if part not in EXTRACT_PARTS:
            raise Untranslatable(f"EXTRACT({part} ...) has no Ibis translation")
        return self.method(node.expression, EXTRACT_PARTS[part])

    def truncate(self, node):
        unit = node.args.get("unit")
        text = unit.name.upper() if unit is not None else ""
        if text not in TRUNCATE_UNITS:
            raise Untranslatable(f"DATE_TRUNC unit {text or '?'} has no Ibis translation")
        if node.args.get("zone"):
            raise Untranslatable("DATE_TRUNC with a time zone")
        return self.method(node.this, "truncate", repr(TRUNCATE_UNITS[text]))

    def visit_DateTrunc(self, node):
        return self.truncate(node)

    def visit_TimestampTrunc(self, node):
        return self.truncate(node)

    def visit_Substring(self, node):
        start = node.args.get("start")
        length = node.args.get("length")
        if not (isinstance(start, exp.Literal) and not start.is_string
                and start.this.isdigit() and int(start.this) >= 1):
            raise Untranslatable("SUBSTRING start must be a positive integer literal")
        args = [str(int(start.this) - 1)]
        if length is not None:
            args.append(self.visit(length)[0])
        return self.method(node.this, "substr", ", ".join(args))

    def visit_Coalesce(self, node):
        if not node.expressions:
            raise Untranslatable("COALESCE with one argument")
        return self.method(node.this, "coalesce", self.args(node.expressions))

    def visit_Nullif(self, node):
        return self.method(node.this, "nullif", self.args([node.expression]))

    def visit_Concat(self, node):
        parts = node.expressions
        if len(parts) < 2:
            raise Untranslatable("CONCAT with fewer than two arguments")
        text, _ = self.operand(parts[0], _P_ADD)
        for part in parts[1:]:
            rhs, _ = self.operand(part, _P_ADD + 1)
            text = f"{text} + {rhs}"
        return text, _P_ADD

    def visit_Cast(self, node):
        if isinstance(node, exp.TryCast):
            raise Untranslatable("TRY_CAST has no Ibis translation")
        if isinstance(node.this, exp.Literal):
            raise Untranslatable(
                f"typed literal {node.sql()} has no Ibis deferred form (a Boring "
                "Semantic Layer expression cannot call ibis.date or ibis.timestamp)")
        to = node.to
        kind = to.this
        if kind not in CAST_TYPES:
            raise Untranslatable(f"CAST to {to.sql()} has no Ibis translation")
        dtype = CAST_TYPES[kind]
        params = to.expressions
        if params:
            if kind != exp.DataType.Type.DECIMAL or len(params) != 2:
                if kind in (exp.DataType.Type.VARCHAR, exp.DataType.Type.CHAR):
                    raise Untranslatable(f"CAST to {to.sql()} (Ibis strings have no length)")
                raise Untranslatable(f"CAST to {to.sql()} has no Ibis translation")
            p, s = (param.this.this if isinstance(param.this, exp.Literal) else None
                    for param in params)
            dtype = f"decimal({p}, {s})"
        return self.method(node.this, "cast", repr(dtype))

    def visit_Anonymous(self, node):
        raise Untranslatable(f"function {node.name.upper()} has no Ibis translation")
