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

"""Tests for the Ibis -> SQL translator used on import."""

import pytest
import sqlglot

from ossie_bsl.ibis_to_sql import column, translate


def _t(text, **kwargs):
    return translate(text, **kwargs)


#: The translation table as (Ibis text, SQL). Also the corpus the gated Ibis oracle
#: in test_bsl_loads_output.py checks against Ibis's own compiler.
TABLE = [
    ("_.amount", "amount"),
    ('_["col name"]', '"col name"'),
    ('_["from"]', '"from"'),
    ("_.amount.sum()", "SUM(amount)"),
    ("_.amount.mean()", "AVG(amount)"),
    ("_.amount.min()", "MIN(amount)"),
    ("_.amount.max()", "MAX(amount)"),
    ("_.amount.median()", "MEDIAN(amount)"),
    ("_.count()", "COUNT(*)"),
    ("_.amount.count()", "COUNT(amount)"),
    ("_.cust.nunique()", "COUNT(DISTINCT cust)"),
    ("_.cust.approx_nunique()", "APPROX_COUNT_DISTINCT(cust)"),
    ("_.amount.std()", "STDDEV(amount)"),
    ("_.amount.std(how='sample')", "STDDEV(amount)"),
    ("_.amount.std(how='pop')", "STDDEV_POP(amount)"),
    ("_.amount.var()", "VARIANCE(amount)"),
    ("_.amount.var(how='pop')", "VAR_POP(amount)"),
    ("(_.a * _.b).sum()", "SUM(a * b)"),
    ("_.ts.year()", "YEAR(ts)"),
    ("_.ts.quarter()", "QUARTER(ts)"),
    ("_.ts.month()", "MONTH(ts)"),
    ("_.ts.day()", "DAY(ts)"),
    ("_.ts.hour()", "HOUR(ts)"),
    ("_.ts.minute()", "MINUTE(ts)"),
    ("_.ts.second()", "SECOND(ts)"),
    ("_.ts.week_of_year()", "EXTRACT(WEEK FROM ts)"),
    ("_.ts.truncate('Y')", "DATE_TRUNC('year', ts)"),
    ("_.ts.truncate('Q')", "DATE_TRUNC('quarter', ts)"),
    ("_.ts.truncate('M')", "DATE_TRUNC('month', ts)"),
    ("_.ts.truncate('W')", "DATE_TRUNC('week', ts)"),
    ("_.ts.truncate('D')", "DATE_TRUNC('day', ts)"),
    ("_.ts.truncate('h')", "DATE_TRUNC('hour', ts)"),
    ("_.ts.truncate('m')", "DATE_TRUNC('minute', ts)"),
    ("_.ts.truncate('s')", "DATE_TRUNC('second', ts)"),
    ("_.s.lower()", "LOWER(s)"),
    ("_.s.strip().upper()", "UPPER(TRIM(s))"),
    ("_.s.length()", "LENGTH(s)"),
    ("_.s.substr(1, 3)", "SUBSTRING(s, 2, 3)"),
    ("_.s.substr(0)", "SUBSTRING(s, 1)"),
    ("_.s.startswith('a')", "STARTSWITH(s, 'a')"),
    ("_.s.endswith('a')", "ENDSWITH(s, 'a')"),
    ("_.s.contains('a')", "CONTAINS(s, 'a')"),
    ("_.first + ' ' + _.last", "first || ' ' || last"),
    ("_.a + _.b", "a + b"),
    ("_.s.lower() + _.t", "LOWER(s) || t"),
    ("_.x.abs()", "ABS(x)"),
    ("_.x.round(2)", "ROUND(x, 2)"),
    ("_.x.round()", "ROUND(x)"),
    ("_.x.floor()", "FLOOR(x)"),
    ("_.x.ceil()", "CEIL(x)"),
    ("_.a.coalesce(_.b, 0)", "COALESCE(a, b, 0)"),
    ("_.a.nullif(0)", "NULLIF(a, 0)"),
    ("_.x.cast('int64')", "CAST(x AS BIGINT)"),
    ("_.a.cast('float64')", "CAST(a AS DOUBLE)"),
    ("_.x.cast('decimal(10,2)')", "CAST(x AS DECIMAL(10, 2))"),
    ("_.x.cast('string')", "CAST(x AS VARCHAR)"),
    ("_.a.cast('boolean')", "CAST(a AS BOOLEAN)"),
    ("_.ts.cast('date')", "CAST(ts AS DATE)"),
    ("_.ts.cast('time')", "CAST(ts AS TIME)"),
    ("_.s.strip() == 'AbC'", "TRIM(s) = 'AbC'"),
    ("_.a / _.b", "a / b"),
    ("(_.a > 1).ifelse(_.x, None)", "CASE WHEN a > 1 THEN x ELSE NULL END"),
    ("(_.a > 1).ifelse('x', 'y')", "CASE WHEN a > 1 THEN 'x' ELSE 'y' END"),
    ("_.a == 1", "a = 1"),
    ("_.a != 1", "a <> 1"),
    ("_.a.isnull()", "a IS NULL"),
    ("_.a.notnull()", "a IS NOT NULL"),
    ("_.a.isin([1, -2])", "a IN (1, -2)"),
    ("_.a.notin(['x'])", "a NOT IN ('x')"),
    ("_.a.between(1, 2)", "a BETWEEN 1 AND 2"),
    ("_.s.like('x%')", "s LIKE 'x%'"),
    ("~_.s.like('x%')", "s NOT LIKE 'x%'"),
    ("~_.flag", "NOT flag"),
    ("~(_.a == 1)", "NOT a = 1"),
    ("_.flag == True", "flag = TRUE"),
    ("_.a == None", "a IS NULL"),
    ("_.a != None", "a IS NOT NULL"),
    ("(_.a == 1) & (_.b == 2)", "a = 1 AND b = 2"),
    ("(_.a == 1) | (_.b == 2) & (_.c == 3)", "a = 1 OR b = 2 AND c = 3"),
    ("((_.a == 1) | (_.b == 2)) & (_.c == 3)", "(a = 1 OR b = 2) AND c = 3"),
    ("_.a - (_.b - _.c)", "a - (b - c)"),
    ("(_.a + _.b) * _.c", "(a + b) * c"),
    ("-(_.a + _.b)", "-(a + b)"),
    ("-(-_.a)", "-(-a)"),
    ("_.a % 2 == 0", "a % 2 = 0"),
    ("_.x.sum() / _.count()", "SUM(x) / COUNT(*)"),
    # BSL retries a multi-line expression inside parentheses; so does import.
    ("_.distance\n  .sum()", "SUM(distance)"),
]


# An aggregate of a condition. Ibis counts the rows where it holds by casting it to an
# integer (and so ignores the rows where it is NULL); SQL has no SUM or AVG of a boolean.
BOOLEAN_AGGREGATES = [
    ("(_.a > 1).sum()", "SUM(CAST(a > 1 AS INT))"),
    ("(_.a > 1).mean()", "AVG(CAST(a > 1 AS INT))"),
    ("((_.a > 1) & (_.b < 2)).sum()", "SUM(CAST(a > 1 AND b < 2 AS INT))"),
    ("(~_.flag).sum()", "SUM(CAST(NOT flag AS INT))"),
    ("_.s.isnull().sum()", "SUM(CAST(s IS NULL AS INT))"),
    ("_.a.isin([1, 2]).mean()", "AVG(CAST(a IN (1, 2) AS INT))"),
    ("_.a.between(1, 2).sum()", "SUM(CAST(a BETWEEN 1 AND 2 AS INT))"),
    ("_.s.like('x%').sum()", "SUM(CAST(s LIKE 'x%' AS INT))"),
    ("_.s.startswith('x').mean()", "AVG(CAST(STARTSWITH(s, 'x') AS INT))"),
    ("_.x.cast('boolean').sum()", "SUM(CAST(CAST(x AS BOOLEAN) AS INT))"),
    ("(_.a > 1).std()", "STDDEV(CAST(a > 1 AS INT))"),
    ("(_.a > 1).var(how='pop')", "VAR_POP(CAST(a > 1 AS INT))"),
    # Counting is the same on a boolean as on anything else.
    ("(_.a > 1).count()", "COUNT(a > 1)"),
    # A branch of a conditional is not a condition.
    ("(_.a > 1).ifelse(_.x, 0).sum()", "SUM(CASE WHEN a > 1 THEN x ELSE 0 END)"),
]

# `+` is addition or concatenation; which is decided by what is around it.
PLUS = [
    ("_.first + ' ' + _.last", "first || ' ' || last"),
    ("_.first + _.last + 'x'", "first || last || 'x'"),
    ("'x' + (_.first + _.last)", "'x' || (first || last)"),
    ("_.first.coalesce('') + _.last", "COALESCE(first, '') || last"),
    ("_.first + _.flag.ifelse('y', 'n')", "first || CASE WHEN flag THEN 'y' ELSE 'n' END"),
    ("_.first.nullif('') + _.last", "NULLIF(first, '') || last"),
    ("(_.first + _.last).upper()", "UPPER(first || last)"),
    ("(_.first + _.last).length()", "LENGTH(first || last)"),
    ("(_.first + _.last).startswith('a')", "STARTSWITH(first || last, 'a')"),
    ("(_.first + _.last) == 'ab'", "first || last = 'ab'"),
    ("(_.first + _.last).like('a%')", "first || last LIKE 'a%'"),
    ("_.a + 1", "a + 1"),
    ("_.a + _.b + 1", "a + b + 1"),
    ("(_.a + _.b) * 2", "(a + b) * 2"),
    ("(_.a + _.b) / _.c", "(a + b) / c"),
    ("_.a + _.b - _.c", "a + b - c"),
    ("(_.a + _.b).sum()", "SUM(a + b)"),
    ("(_.a + _.b).abs()", "ABS(a + b)"),
    ("(_.a + _.b) > 5", "a + b > 5"),
    ("_.a + _.x.round()", "a + ROUND(x)"),
    ("_.a + _.s.length()", "a + LENGTH(s)"),
]


@pytest.mark.parametrize(("ibis", "sql"), BOOLEAN_AGGREGATES + PLUS)
def test_what_an_operator_means_follows_from_its_operands(ibis, sql):
    notes = []
    assert translate(ibis, notes=notes) == (sql, None)
    assert notes == []


@pytest.mark.parametrize(
    ("ibis", "sql", "operands"),
    [
        ("_.first + _.last", "first + last", "`first + last`"),
        ("(_.a + _.b).max()", "MAX(a + b)", "`a + b`"),
        ("_.a + _.b.coalesce(_.c)", "a + COALESCE(b, c)", "`a + COALESCE(b, c)`"),
        ("(_.a + _.b).cast('string')", "CAST(a + b AS VARCHAR)", "`a + b`"),
    ],
)
def test_a_plus_between_operands_of_unknown_type_is_noted(ibis, sql, operands):
    """A file has no column types. Addition is the reading, and the caller is told."""
    notes = []
    assert translate(ibis, notes=notes) == (sql, None)
    assert len(notes) == 1
    assert operands in notes[0] and "read as addition" in notes[0]


@pytest.mark.parametrize("ibis", ["(_.a > 1).min()", "(_.a > 1).max()",
                                  "_.s.isnull().median()"])
def test_the_extreme_of_a_condition_is_refused(ibis):
    sql, why = translate(ibis)
    assert sql is None and "of a condition" in why


@pytest.mark.parametrize(("ibis", "sql"), TABLE)
def test_a_tabled_shape_is_translated(ibis, sql):
    assert _t(ibis) == (sql, None)


@pytest.mark.parametrize(
    ("ibis", "reason"),
    [
        ("_.distance.sum() / _.all(_.distance.sum())", "_.all"),
        ("_.all(_.x)", "percent of total"),
        ("_.origin_airport.city", "nested access"),
        ("_.a.b.sum()", "nested access"),
        ("lambda t: t.x", "lambda"),
        ("ibis.literal(1)", "ibis."),
        ("ibis.coalesce(_.a, 0)", "ibis."),
        ("_.x.sum().over()", "window"),
        ("_.x.lag()", "window"),
        ("_.x.cumsum()", "window"),
        ("1 < _.a < 2", "chained"),
        ("_.a and _.b", "and/or"),
        ("not _.a", "unary Not"),
        ("_.a if _.b else _.c", "ifelse"),
        ("_.a in [1]", "In"),
        ("_.a.isin(_.b)", "list of literals"),
        ("_.a.isin([_.b])", "list of literals"),
        ("_.x.re_extract('a', 0)", "re_extract"),
        ("_.x.std(how='weird')", "how"),
        ("_.x.round(digits=2)", "keyword"),
        ("_.a < None", "None"),
        ("_.x.sum(where=_.y)", "arguments"),
        ("_.x.sum().sum()", "nested"),
        ("_.x ** 2", "Pow"),
        ("_.x // 2", "FloorDiv"),
        ("t.x", "unknown name"),
        ("_", "bare"),
        ("_.x.cast('array<int64>')", "cast"),
        ("_.ts.truncate('ms')", "truncate"),
        ("_.x.substr(_.y)", "literal int"),
        ("_._hidden", "private"),
        ("_.x(", "syntax"),
        ("{'a': 1}", "dict"),
    ],
)
def test_anything_else_is_refused_with_a_reason(ibis, reason):
    sql, why = _t(ibis)
    assert sql is None
    assert reason.lower() in why.lower()


def test_a_column_resolver_decides_how_each_column_is_written():
    def columns(name):
        return column(name, None if name == "a" else "source")

    assert _t("(_.a * _.b).sum() / _.count()", columns=columns) == (
        "SUM(a * source.b) / COUNT(*)", None)


def test_a_calculated_measure_inlines_the_measures_it_names():
    measures = {"revenue": sqlglot.parse_one("SUM(source.amount)"),
                "n": sqlglot.parse_one("COUNT(*)"),
                "net": sqlglot.parse_one("SUM(a) - SUM(b)")}
    assert _t("_.revenue / _.n", calculated=True, measures=measures) == (
        "SUM(source.amount) / COUNT(*)", None)
    # An inlined measure keeps its own grouping.
    assert _t("_.revenue / _.net", calculated=True, measures=measures) == (
        "SUM(source.amount) / (SUM(a) - SUM(b))", None)
    sql, why = _t("_.missing / _.n", calculated=True, measures=measures)
    assert sql is None and "not a measure" in why
    sql, why = _t("_.revenue.sum()", calculated=True, measures=measures)
    assert sql is None and "calculated measure" in why


def test_every_emitted_sql_parses():
    for text in ["_.s.startswith('a')", "_.cust.approx_nunique()", "_.x.var(how='pop')",
                 "_.ts.truncate('Q')", '_["select"].sum()', "_.a.notin([1])"]:
        sql, why = _t(text)
        assert why is None
        sqlglot.parse_one(sql)


def test_everything_import_emits_is_portable_ossie_sql():
    """Import writes its SQL as an expression's top-level `sql`, which claims it is
    OSSIE_SQL_2026. Two checks of that claim, over every shape in the tables above.

    The spec's validator accepts each one (a scalar as a field, an aggregate as a
    dataset-scoped metric). It checks syntax and scoping but lets an unknown function
    name through, so every function import can emit is also looked up in the
    expression-language document itself.
    """
    import re

    from _ossie_gate import assert_ossie_is_valid
    from _util import OSSIE_REPO_ROOT
    from sqlglot import exp

    from ossie_bsl.ibis_to_sql import build, column, render

    fields, metrics, functions = [], [], set()
    for text, _ in TABLE + BOOLEAN_AGGREGATES + PLUS:
        tree, why = build(text, columns=lambda name: column(name, "source"))
        assert why is None, text
        functions |= set(re.findall(r"\b([A-Z_]+)\(", render(tree)))
        # sqlglot has no aggregate class for the last two.
        if tree.find(exp.AggFunc) or re.search(r"APPROX_COUNT_DISTINCT|VAR_POP",
                                               render(tree)):
            metrics.append({"name": f"m{len(metrics)}", "expression": {"sql": render(tree)}})
        else:
            sql, _ = translate(text)
            fields.append({"name": f"f{len(fields)}", "expression": {"sql": sql}})
    assert len(fields) > 60 and len(metrics) > 25
    assert_ossie_is_valid({"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "t", "source": "t", "fields": fields, "metrics": metrics}]}, "the table")

    spec = (OSSIE_REPO_ROOT / "core-spec" / "expression_language.md").read_text(
        encoding="utf-8")
    functions -= {"IN", "AND", "OR", "NOT", "WHEN", "THEN", "ELSE", "AS"}
    assert len(functions) > 30
    missing = sorted(name for name in functions
                     if f"`{name}`" not in spec and f"{name}(" not in spec)
    assert not missing, f"not in core-spec/expression_language.md: {missing}"
