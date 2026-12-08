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

"""Tests for the SQL -> Ibis translator used on export.

A missed translation drops a field with a warning; a wrong one is a BSL model that
loads and returns wrong numbers. So the refusals matter as much as the coverage.
"""

import ast

import pytest

from ossie_bsl.sql_to_ibis import name_ref, translate


def _t(sql, dialect="OSSIE_SQL_2026", **kwargs):
    return translate(sql, dialect, **kwargs)


#: (Ossie SQL, the Ibis text export writes). test_bsl_loads_output.py evaluates both
#: sides of every row on DuckDB and compares the values.
TABLE = [
        # columns
        ("amount", "_.amount"),
        ('"col name"', '_["col name"]'),
        ('"from"', '_["from"]'),
        ("_private", '_["_private"]'),
        ("count", '_["count"]'),
        # aggregates
        ("SUM(amount)", "_.amount.sum()"),
        ("AVG(amount)", "_.amount.mean()"),
        ("MIN(amount)", "_.amount.min()"),
        ("MAX(amount)", "_.amount.max()"),
        ("MEDIAN(amount)", "_.amount.median()"),
        ("COUNT(*)", "_.count()"),
        # A non-null constant is counted once per row, like `*`.
        ("COUNT(1)", "_.count()"),
        ("COUNT('x')", "_.count()"),
        ("COUNT(amount)", "_.amount.count()"),
        ("COUNT(DISTINCT cust)", "_.cust.nunique()"),
        ("APPROX_COUNT_DISTINCT(cust)", "_.cust.approx_nunique()"),
        ("STDDEV(amount)", "_.amount.std()"),
        ("STDDEV_SAMP(amount)", "_.amount.std()"),
        ("STDDEV_POP(amount)", "_.amount.std(how='pop')"),
        ("VARIANCE(amount)", "_.amount.var()"),
        ("VAR_POP(amount)", "_.amount.var(how='pop')"),
        ("sum(amount)", "_.amount.sum()"),
        ("SUM(a * b)", "(_.a * _.b).sum()"),
        ("SUM(x) / COUNT(*)", "_.x.sum() / _.count()"),
        # date/time
        ("YEAR(ts)", "_.ts.year()"),
        ("QUARTER(ts)", "_.ts.quarter()"),
        ("MONTH(ts)", "_.ts.month()"),
        ("DAY(ts)", "_.ts.day()"),
        ("HOUR(ts)", "_.ts.hour()"),
        ("MINUTE(ts)", "_.ts.minute()"),
        ("SECOND(ts)", "_.ts.second()"),
        ("EXTRACT(YEAR FROM ts)", "_.ts.year()"),
        ("EXTRACT(QUARTER FROM ts)", "_.ts.quarter()"),
        ("EXTRACT(MONTH FROM ts)", "_.ts.month()"),
        ("EXTRACT(WEEK FROM ts)", "_.ts.week_of_year()"),
        ("EXTRACT(DAY FROM ts)", "_.ts.day()"),
        ("EXTRACT(HOUR FROM ts)", "_.ts.hour()"),
        ("EXTRACT(MINUTE FROM ts)", "_.ts.minute()"),
        ("EXTRACT(SECOND FROM ts)", "_.ts.second()"),
        ("DATE_TRUNC('year', ts)", "_.ts.truncate('Y')"),
        ("DATE_TRUNC('quarter', ts)", "_.ts.truncate('Q')"),
        ("DATE_TRUNC('month', ts)", "_.ts.truncate('M')"),
        ("DATE_TRUNC('week', ts)", "_.ts.truncate('W')"),
        ("DATE_TRUNC('day', ts)", "_.ts.truncate('D')"),
        ("DATE_TRUNC('hour', ts)", "_.ts.truncate('h')"),
        ("DATE_TRUNC('minute', ts)", "_.ts.truncate('m')"),
        ("DATE_TRUNC('second', ts)", "_.ts.truncate('s')"),
        # strings
        ("LOWER(s)", "_.s.lower()"),
        ("UPPER(s)", "_.s.upper()"),
        ("LENGTH(s)", "_.s.length()"),
        ("TRIM(s)", "_.s.strip()"),
        ("SUBSTRING(s, 2, 3)", "_.s.substr(1, 3)"),
        ("SUBSTRING(s, 1)", "_.s.substr(0)"),
        ("STARTSWITH(s, 'a')", "_.s.startswith('a')"),
        ("ENDSWITH(s, 'a')", "_.s.endswith('a')"),
        ("CONTAINS(s, 'a')", "_.s.contains('a')"),
        ("first || ' ' || last", "_.first + ' ' + _.last"),
        ("CONCAT(a, b, c)", "_.a + _.b + _.c"),
        # numbers, nulls, casts
        ("ABS(x)", "_.x.abs()"),
        ("ROUND(x, 2)", "_.x.round(2)"),
        ("ROUND(x)", "_.x.round()"),
        ("FLOOR(x)", "_.x.floor()"),
        ("CEIL(x)", "_.x.ceil()"),
        ("CEILING(x)", "_.x.ceil()"),
        ("COALESCE(a, 0)", "_.a.coalesce(0)"),
        ("COALESCE(a, b, 'x')", "_.a.coalesce(_.b, 'x')"),
        ("NULLIF(a, 0)", "_.a.nullif(0)"),
        ("CAST(x AS INT)", "_.x.cast('int64')"),
        ("CAST(x AS BIGINT)", "_.x.cast('int64')"),
        ("CAST(x AS DOUBLE)", "_.x.cast('float64')"),
        ("CAST(a AS FLOAT)", "_.a.cast('float64')"),
        ("CAST(x AS SMALLINT)", "_.x.cast('int64')"),
        ("CAST(a AS TEXT)", "_.a.cast('string')"),
        ("CAST(ts AS TIME)", "_.ts.cast('time')"),
        ("CAST(ts AS DATE)", "_.ts.cast('date')"),
        ("CAST(x AS DECIMAL)", "_.x.cast('decimal')"),
        ("CAST(x AS DECIMAL(10, 2))", "_.x.cast('decimal(10, 2)')"),
        ("CAST(x AS VARCHAR)", "_.x.cast('string')"),
        ("CAST(x AS BOOLEAN)", "_.x.cast('boolean')"),
        ("CAST(x AS DATE)", "_.x.cast('date')"),
        ("CAST(x AS TIMESTAMP)", "_.x.cast('timestamp')"),
        # conditions
        ("CASE WHEN a > 1 THEN 'x' ELSE 'y' END", "(_.a > 1).ifelse('x', 'y')"),
        ("SUM(CASE WHEN a THEN x ELSE 0 END)", "_.a.ifelse(_.x, 0).sum()"),
        ("CASE WHEN a > 1 THEN x ELSE NULL END", "(_.a > 1).ifelse(_.x, None)"),
        # No ELSE is ELSE NULL.
        ("CASE WHEN a > 1 THEN x END", "(_.a > 1).ifelse(_.x, None)"),
        ("SUM(CASE WHEN a > 1 THEN x END)", "(_.a > 1).ifelse(_.x, None).sum()"),
        ("COUNT(CASE WHEN a > 1 THEN 1 END)", "(_.a > 1).ifelse(1, None).count()"),
        # A constant expression Python computes as SQL does.
        ("x * (1 / 2)", "_.x * (1 / 2)"),
        ("COALESCE(NULLIF(a, 0), b)", "_.a.nullif(0).coalesce(_.b)"),
        ("a IS NOT NULL AND b IN (1, 2)", "_.a.notnull() & _.b.isin([1, 2])"),
        ("x / a", "_.x / _.a"),
        ("a / b", "_.a / _.b"),
        ("ROUND(x, 1)", "_.x.round(1)"),
        ("TRIM(s) = 'AbC'", "_.s.strip() == 'AbC'"),
        ("a = 1", "_.a == 1"),
        ("a <> b", "_.a != _.b"),
        ("a != b", "_.a != _.b"),
        ("a < 1", "_.a < 1"),
        ("a <= 1", "_.a <= 1"),
        ("a > 1", "_.a > 1"),
        ("a >= 1", "_.a >= 1"),
        ("a IS NULL", "_.a.isnull()"),
        ("a IS NOT NULL", "_.a.notnull()"),
        ("a IN (1, 2)", "_.a.isin([1, 2])"),
        ("a IN (-1, 2.5)", "_.a.isin([-1, 2.5])"),
        ("a NOT IN ('x', 'y')", "_.a.notin(['x', 'y'])"),
        ("a BETWEEN 1 AND 2", "_.a.between(1, 2)"),
        ("a LIKE 'x%'", "_.a.like('x%')"),
        ("a NOT LIKE 'x%'", "~_.a.like('x%')"),
        ("NOT flag", "~_.flag"),
        ("flag = TRUE", "_.flag == True"),
        # precedence: Python binds & | ~ tighter than ==
        ("a = 1 AND b = 2", "(_.a == 1) & (_.b == 2)"),
        ("a = 1 AND b = 2 AND c = 3", "(_.a == 1) & (_.b == 2) & (_.c == 3)"),
        ("a = 1 OR b = 2 AND c = 3", "(_.a == 1) | (_.b == 2) & (_.c == 3)"),
        ("(a = 1 OR b = 2) AND c = 3", "((_.a == 1) | (_.b == 2)) & (_.c == 3)"),
        ("NOT (a = 1)", "~(_.a == 1)"),
        ("a = (b = c)", "_.a == (_.b == _.c)"),
        ("a + b * c", "_.a + _.b * _.c"),
        ("(a + b) * c", "(_.a + _.b) * _.c"),
        ("a - (b - c)", "_.a - (_.b - _.c)"),
        ("a - b - c", "_.a - _.b - _.c"),
        ("a / (b * c)", "_.a / (_.b * _.c)"),
        ("x % 2 = 0", "_.x % 2 == 0"),
        ("-a + b", "-_.a + _.b"),
        ("-(a + b)", "-(_.a + _.b)"),
        ("ABS(x) + 1", "_.x.abs() + 1"),
]


@pytest.mark.parametrize(("sql", "ibis"), TABLE)
def test_a_tabled_shape_is_translated(sql, ibis):
    assert _t(sql) == (ibis, None)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SUM(x) OVER ()", "window functions"),
        ("ROW_NUMBER() OVER (ORDER BY x)", "window functions"),
        ("SUM(x) FILTER (WHERE y > 1)", "FILTER"),
        ("PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x)", "WITHIN GROUP"),
        ("SUM(DISTINCT x)", "DISTINCT"),
        ("SUM(SUM(x))", "nested"),
        ("SUM(COUNT(*))", "nested"),
        ("FOO(x)", "FOO"),
        ("DATE_PART('year', ts)", "DATE_PART"),
        ("EXTRACT(DAYOFWEEK FROM ts)", "DAYOFWEEK"),
        ("DATE_TRUNC('millennium', ts)", "unit"),
        ("customers.name", "another dataset"),
        ("db.t.c", "qualified"),
        ("COUNT(a, b)", "extra arguments"),
        ("COUNT(NULL)", "references no column"),
        ("SUM(1)", "references no column"),
        ("d > DATE '2020-01-01'", "typed literal"),
        ("ts < TIMESTAMP '2020-01-01 00:00:00'", "typed literal"),
        ("d = CURRENT_DATE", "CURRENT_DATE"),
        ("x + (1 / 0)", "division by a constant zero"),
        ("x + 5 % 0", "constant %"),
        ("x + (-7 % 3)", "constant %"),
        ("CASE WHEN a THEN 1 WHEN b THEN 2 ELSE 3 END", "one branch"),
        ("CASE a WHEN 1 THEN 2 ELSE 3 END", "simple CASE"),
        ("a IN (SELECT 1)", "list of values"),
        ("a IN (b, c)", "literals"),
        ("CAST(x AS VARCHAR(10))", "length"),
        ("TRY_CAST(x AS INT)", "TRY_CAST"),
        ("SUBSTRING(s, x, 2)", "positive integer"),
        ("TRIM(LEADING 'a' FROM s)", "LEADING"),
        ("ABS(-1)", "no column"),
        ("'constant'", "no column"),
        ("a ILIKE 'x'", "ILIKE"),
        ("a = NULL", "comparison with NULL"),
        ("a <> NULL", "comparison with NULL"),
        ("SUM(x) AS total", "ALIAS"),
        ("SUM(", "cannot parse"),
    ],
)
def test_anything_else_is_refused_with_a_reason(sql, reason):
    text, why = _t(sql)
    assert text is None
    assert reason.lower() in why.lower()


def test_the_owning_dataset_qualifier_is_stripped():
    assert _t("SUM(orders.amount)", strip_table="orders") == ("_.amount.sum()", None)
    text, why = _t("SUM(customers.amount)", strip_table="orders")
    assert text is None and "customers.amount" in why


def test_a_calculated_scope_uses_its_own_collisions():
    assert _t("revenue / n", calculated=True) == ("_.revenue / _.n", None)
    # `all` is a method of the calculated-measure scope, `count` is not.
    assert _t("all / count", calculated=True) == ('_["all"] / _.count', None)


@pytest.mark.parametrize(
    ("sql", "dialect", "ibis"),
    [
        ("DATE_TRUNC('month', ts)", "SNOWFLAKE", "_.ts.truncate('M')"),
        ("DATE_TRUNC('MONTH', ts)", "DATABRICKS", "_.ts.truncate('M')"),
        ("DATE_TRUNC(ts, MONTH)", "BIGQUERY", "_.ts.truncate('M')"),
        ("SUM(amount)", "ANSI_SQL", "_.amount.sum()"),
    ],
)
def test_warehouse_dialects_are_read_with_their_own_parser(sql, dialect, ibis):
    assert _t(sql, dialect) == (ibis, None)


@pytest.mark.parametrize("dialect", ["MDX", "TABLEAU", "MAQL", "DAX", "SIGMA", "THOUGHTSPOT"])
def test_non_sql_dialects_are_refused(dialect):
    text, why = _t("SUM(x)", dialect)
    assert text is None and dialect in why


@pytest.mark.parametrize("name", ["a", "class", "from", "col name", "_x", "count",
                                  "näme", "x1", "1x", 'quo"te'])
def test_every_name_ref_is_valid_python_naming_that_column(name):
    tree = ast.parse(name_ref(name), mode="eval").body
    if isinstance(tree, ast.Attribute):
        assert tree.attr == name
    else:
        assert isinstance(tree, ast.Subscript) and tree.slice.value == name


def test_bigquery_week_is_not_the_iso_week():
    """BigQuery's WEEK counts from the first Sunday, 0 to 53; Ibis `week_of_year` is the
    ISO week, which BigQuery spells ISOWEEK. For 2021-01-03 they are 1 and 53."""
    text, why = translate("EXTRACT(WEEK FROM d)", "BIGQUERY")
    assert text is None and "WEEK" in why and "Sunday" in why
    assert translate("EXTRACT(ISOWEEK FROM d)", "BIGQUERY") == ("_.d.week_of_year()", None)
    text, why = translate("EXTRACT(WEEK(MONDAY) FROM d)", "BIGQUERY")
    assert text is None
    # Elsewhere WEEK is the ISO week, and ISOWEEK is not a part.
    for dialect in ("OSSIE_SQL_2026", "ANSI_SQL", "SNOWFLAKE", "DATABRICKS"):
        assert translate("EXTRACT(WEEK FROM d)", dialect) == ("_.d.week_of_year()", None)
        assert translate("EXTRACT(ISOWEEK FROM d)", dialect)[0] is None
