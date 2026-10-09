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

from ossie_bsl.ibis_to_sql import translate


def _t(text, **kwargs):
    return translate(text, **kwargs)


@pytest.mark.parametrize(
    ("ibis", "sql"),
    [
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
        ("_.ts.week_of_year()", "EXTRACT(WEEK FROM ts)"),
        ("_.ts.truncate('M')", "DATE_TRUNC('month', ts)"),
        ("_.ts.truncate('m')", "DATE_TRUNC('minute', ts)"),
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
        ("_.x.round(digits=2)", "ROUND(x, 2)"),
        ("_.x.round()", "ROUND(x)"),
        ("_.x.floor()", "FLOOR(x)"),
        ("_.x.ceil()", "CEIL(x)"),
        ("_.a.coalesce(_.b, 0)", "COALESCE(a, b, 0)"),
        ("_.a.nullif(0)", "NULLIF(a, 0)"),
        ("_.x.cast('int64')", "CAST(x AS BIGINT)"),
        ("_.x.cast('float64')", "CAST(x AS DOUBLE)"),
        ("_.x.cast('decimal(10,2)')", "CAST(x AS DECIMAL(10, 2))"),
        ("_.x.cast('string')", "CAST(x AS VARCHAR)"),
        ("(_.a > 1).ifelse('x', 'y')", "CASE WHEN a > 1 THEN 'x' ELSE 'y' END"),
        ("_.a == 1", "a = 1"),
        ("_.a != 1", "a <> 1"),
        ("_.a.isnull()", "a IS NULL"),
        ("_.a.notnull()", "a IS NOT NULL"),
        ("_.a.isin([1, -2])", "a IN (1, -2)"),
        ("_.a.notin(['x'])", "a NOT IN ('x')"),
        ("_.a.between(1, 2)", "a BETWEEN 1 AND 2"),
        ("_.a.like('x%')", "a LIKE 'x%'"),
        ("~_.a.like('x%')", "a NOT LIKE 'x%'"),
        ("~_.flag", "NOT flag"),
        ("~(_.a == 1)", "NOT a = 1"),
        ("_.flag == True", "flag = TRUE"),
        ("_.a == None", "a = NULL"),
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
    ],
)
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


def test_a_qualifier_prefixes_every_column():
    assert _t("(_.a * _.b).sum() / _.count()", qualifier="orders") == (
        "SUM(orders.a * orders.b) / COUNT(*)", None)


def test_a_calculated_measure_references_measures_by_their_ossie_names():
    names = {"revenue": "revenue", "n": "orders__n"}
    assert _t("_.revenue / _.n", calculated=True, measure_names=names) == (
        "revenue / orders__n", None)
    sql, why = _t("_.missing / _.n", calculated=True, measure_names=names)
    assert sql is None and "not a measure" in why
    sql, why = _t("_.revenue.sum()", calculated=True, measure_names=names)
    assert sql is None and "calculated measure" in why


def test_every_emitted_sql_parses():
    for text in ["_.s.startswith('a')", "_.cust.approx_nunique()", "_.x.var(how='pop')",
                 "_.ts.truncate('Q')", '_["select"].sum()', "_.a.notin([1])"]:
        sql, why = _t(text)
        assert why is None
        sqlglot.parse_one(sql)
