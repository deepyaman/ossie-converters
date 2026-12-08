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

"""Seeded round trip over the two expression tables.

Random Ibis expressions are drawn from every shape both tables cover. Each must
translate to SQL and back to the *same Python AST*, and the SQL must be a fixed point:
translating the result again gives the same SQL. This is what lets export compare a
re-translation against the original to decide whether the original must be kept
verbatim.
"""

import ast
import random

import pytest
import sqlglot

from ossie_bsl import ibis_to_sql, sql_to_ibis
from ossie_bsl.scoping import DatasetScope

SEEDS = range(300)


class _Gen:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def pick(self, *options):
        return self.r.choice(options)()

    def num(self, d):
        r = self.r
        if d <= 0:
            return self.pick(lambda: f"_.n{r.randint(0, 3)}",
                             lambda: str(r.randint(0, 99)),
                             lambda: repr(r.choice([0.5, 1.25, 10.0])))
        d -= 1
        return self.pick(
            lambda: f"({self.num(d)}) {r.choice('+-*/%')} ({self.num(d)})",
            lambda: f"-({self.num(d)})",
            lambda: f"({self.num(d)}).{r.choice(['abs', 'floor', 'ceil'])}()",
            lambda: f"({self.num(d)}).round({r.randint(0, 3)})",
            lambda: f"({self.num(d)}).coalesce({self.num(d)})",
            lambda: f"({self.num(d)}).nullif(0)",
            lambda: f"({self.bool(d)}).ifelse({self.num(d)}, {self.num(d)})",
            lambda: f"_.ts.{r.choice(['year', 'quarter', 'month', 'day', 'hour'])}()",
            lambda: f"({self.num(d)}).cast('{r.choice(['int64', 'float64', 'decimal'])}')",
            lambda: f"({self.str(d)}).length()",
        )

    def str(self, d):
        r = self.r
        if d <= 0:
            return self.pick(lambda: f"_.s{r.randint(0, 2)}",
                             lambda: repr(r.choice(["a", "it's", "x y"])))
        d -= 1
        return self.pick(
            lambda: f"({self.str(d)}).{r.choice(['lower', 'upper', 'strip'])}()",
            lambda: f"({self.str(d)}).substr({r.randint(0, 3)}, {r.randint(1, 4)})",
            lambda: f"({self.str(d)}) + 'x'",
            lambda: f"({self.str(d)}).coalesce('z')",
        )

    def bool(self, d):
        r = self.r
        if d <= 0:
            return self.pick(lambda: f"_.flag{r.randint(0, 1)}",
                             lambda: f"_.n0 {r.choice(['==', '!=', '<', '<=', '>', '>='])} 1")
        d -= 1
        return self.pick(
            lambda: f"({self.num(d)}) {r.choice(['==', '!=', '<', '>='])} ({self.num(d)})",
            lambda: f"({self.bool(d)}) {r.choice('&|')} ({self.bool(d)})",
            lambda: f"~({r.choice(['_.n0 == 1', '_.flag0'])})",
            lambda: f"({self.str(d)}).like('a%')",
            lambda: f"~({self.str(d)}).like('a%')",
            lambda: f"({self.num(d)}).{r.choice(['isnull', 'notnull'])}()",
            lambda: f"({self.num(d)}).{r.choice(['isin', 'notin'])}([1, -2, 3])",
            lambda: f"({self.num(d)}).between(0, 10)",
            lambda: f"({self.str(d)}).{r.choice(['startswith', 'endswith', 'contains'])}('a')",
        )

    def measure(self, d):
        r = self.r
        if d <= 0:
            return self.pick(
                lambda: "_.count()",
                lambda: f"({self.num(1)}).{r.choice(['sum', 'mean', 'min', 'max', 'median', 'count', 'nunique', 'approx_nunique', 'std', 'var'])}()",
                lambda: f"({self.num(1)}).{r.choice(['std', 'var'])}(how='pop')",
            )
        d -= 1
        return self.pick(
            lambda: f"({self.measure(d)}) {r.choice('+-*/')} ({self.measure(d)})",
            lambda: f"({self.measure(d)}).coalesce(0)",
        )


# The generator does not track which subexpressions read a column, so it can draw a
# method call on a Python constant (`(1.25).abs()`), which BSL cannot evaluate either.
# Both translators refuse those; such a draw is replaced, and nothing else may be.
_CONSTANT_REASONS = ("on a constant", "on the constant", "references no column")


def _draw(seed, make, **kwargs):
    for attempt in range(50):
        text = make(_Gen(seed * 1000 + attempt))
        sql, why = ibis_to_sql.translate(text, **kwargs)
        if why is None:
            return text, sql
        assert any(r in why for r in _CONSTANT_REASONS), (text, why)
    raise AssertionError(f"seed {seed}: no expression that reads a column")


def _same_ast(a, b):
    return ast.dump(ast.parse(a, mode="eval")) == ast.dump(ast.parse(b, mode="eval"))


@pytest.mark.parametrize("seed", SEEDS)
def test_dimension_expressions_round_trip(seed):
    text, sql = _draw(seed, lambda g: g.pick(lambda: g.num(3), lambda: g.str(3),
                                             lambda: g.bool(3)))
    sqlglot.parse_one(sql)
    back, why = sql_to_ibis.translate(sql, "OSSIE_SQL_2026")
    assert why is None, (text, sql, why)
    assert _same_ast(back, text), (text, sql, back)
    assert ibis_to_sql.translate(back) == (sql, None)


@pytest.mark.parametrize("seed", SEEDS)
def test_measure_expressions_round_trip_as_dataset_scoped_metrics(seed):
    # No declared fields, so every column is written `source.column`.
    scope = DatasetScope("orders", [])
    text, sql = _draw(seed, lambda g: g.measure(2), columns=scope.column)
    back, why = scope.metric_to_ibis(sql, "OSSIE_SQL_2026")
    assert why is None, (text, sql, why)
    assert _same_ast(back, text), (text, sql, back)
    assert scope.metric_to_sql(back) == (sql, None)
