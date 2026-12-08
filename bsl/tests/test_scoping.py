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

"""Tests for name resolution between an Ossie dataset and a BSL model.

A BSL measure reads table columns; an Ossie metric names declared fields, and a
source column only as `source.column`.
"""

import pytest

from ossie_bsl.scoping import DatasetScope


def _field(name, sql):
    return {"name": name, "expression": {"sql": sql}}


def _scope(*fields):
    return DatasetScope("orders", list(fields))


FIELDS = (_field("order_id", "id"), _field("amount", "amount"),
          _field("net", "amount - discount"), _field("Region", "region"),
          _field("odd name", '"col name"'), _field("own", "orders.qty"))


@pytest.mark.parametrize(
    ("sql", "ibis"),
    [
        # A field that passes its column through.
        ("SUM(amount)", "_.amount.sum()"),
        # A renamed column: the field's name is not the column's.
        ("COUNT(DISTINCT order_id)", "_.id.nunique()"),
        # A computed field is replaced by its expression, parenthesised as needed.
        ("SUM(net)", "(_.amount - _.discount).sum()"),
        ("SUM(net * 2)", "((_.amount - _.discount) * 2).sum()"),
        # A column that is not a field.
        ("SUM(source.discount)", "_.discount.sum()"),
        ("SUM(SOURCE.discount)", "_.discount.sum()"),
        # `source.amount` is the column even though a field has that name.
        ("SUM(source.amount)", "_.amount.sum()"),
        # Unquoted names resolve case-insensitively; quoted ones exactly.
        ("MAX(region)", "_.region.max()"),
        ('MAX("odd name")', '_["col name"].max()'),
        # A field may qualify a column with its own dataset.
        ("SUM(own)", "_.qty.sum()"),
        ("COUNT(*)", "_.count()"),
        ("SUM(amount) / COUNT(*)", "_.amount.sum() / _.count()"),
    ],
)
def test_a_dataset_scoped_metric_reads_fields_and_source_columns(sql, ibis):
    assert _scope(*FIELDS).metric_to_ibis(sql, "OSSIE_SQL_2026") == (ibis, None)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SUM(discount)", "'discount' is not a declared field"),
        ('MAX("region")', "'region' is not a declared field"),
        ("SUM(orders.amount)", "neither a declared field nor source.column"),
        ("SUM(customers.amount)", "neither a declared field nor source.column"),
        ("AGG(source.total)", "AGG(...) evaluates a measure defined elsewhere"),
        ("SUM(amount) OVER ()", "OVER"),
    ],
)
def test_a_dataset_scoped_metric_outside_its_dataset_is_refused(sql, reason):
    text, why = _scope(*FIELDS).metric_to_ibis(sql, "OSSIE_SQL_2026")
    assert text is None and reason in why


def test_a_field_with_no_readable_dialect_cannot_be_inlined():
    dax = {"name": "margin", "expression": {
        "nonportable_dialects": [{"dialect": "DAX", "expression": "[Margin]"}]}}
    text, why = _scope(dax).metric_to_ibis("SUM(margin)", "OSSIE_SQL_2026")
    assert text is None and "field 'margin' has no SQL dialect" in why


def test_a_field_named_source_takes_the_qualifier():
    scope = _scope(_field("source", "channel"), _field("amount", "amount"))
    text, why = scope.metric_to_ibis("SUM(source.amount)", "OSSIE_SQL_2026")
    assert text is None and "neither a declared field nor source.column" in why
    # Import cannot name a column that no field passes through.
    assert scope.metric_to_sql("_.amount.sum()") == ("SUM(amount)", None)
    sql, why = scope.metric_to_sql("_.discount.sum()")
    assert sql is None and "hides the source.column form" in why


@pytest.mark.parametrize(
    ("sql", "ibis"),
    [
        ("SUM(orders.amount)", "_.amount.sum()"),
        ("SUM(orders.net) / COUNT(orders.order_id)",
         "(_.amount - _.discount).sum() / _.id.count()"),
    ],
)
def test_a_model_scoped_metric_names_fields_as_dataset_field(sql, ibis):
    assert _scope(*FIELDS).metric_to_ibis(sql, "OSSIE_SQL_2026", model_scoped=True) == (
        ibis, None)


@pytest.mark.parametrize("sql", ["SUM(amount)", "SUM(source.amount)",
                                 "SUM(customers.amount)", "SUM(orders.discount)"])
def test_a_model_scoped_metric_cannot_reach_a_source_column(sql):
    text, why = _scope(*FIELDS).metric_to_ibis(sql, "OSSIE_SQL_2026", model_scoped=True)
    assert text is None and "field" in why


@pytest.mark.parametrize(
    ("ibis", "sql", "exported"),
    [
        # A computed dimension is what its name means (BSL would read a table column
        # of that name first, which a file cannot show), and so is a renamed column.
        ("_.net.sum()", "SUM(net)", "(_.amount - _.discount).sum()"),
        ("_.order_id.nunique()", "COUNT(DISTINCT order_id)", "_.id.nunique()"),
    ],
)
def test_a_measure_over_a_dimension_names_the_field(ibis, sql, exported):
    scope = _scope(*FIELDS)
    assert scope.metric_to_sql(ibis) == (sql, None)
    assert scope.metric_to_ibis(sql, "OSSIE_SQL_2026") == (exported, None)


def test_a_join_key_is_a_column_whatever_dimension_shares_its_name():
    scope = DatasetScope("orders", list(FIELDS), columns={"net"})
    assert scope.metric_to_sql("_.net.sum()") == ("SUM(source.net)", None)


def test_a_measure_over_an_untranslated_dimension_is_refused():
    scope = DatasetScope("orders", list(FIELDS), untranslated={"odd"})
    sql, why = scope.metric_to_sql("_.odd.sum()")
    assert sql is None and "names the dimension `odd`" in why


@pytest.mark.parametrize(
    ("ibis", "sql"),
    [
        ("_.amount.sum()", "SUM(amount)"),
        # A dimension of another name over the column does not make the column a
        # field name.
        ("_.id.nunique()", "COUNT(DISTINCT source.id)"),
        ("_.discount.sum()", "SUM(source.discount)"),
        ('_["col name"].max()', 'MAX(source."col name")'),
        ("(_.amount - _.discount).sum()", "SUM(amount - source.discount)"),
        ("_.count()", "COUNT(*)"),
    ],
)
def test_a_measure_becomes_a_dataset_scoped_metric(ibis, sql):
    scope = _scope(*FIELDS)
    assert scope.metric_to_sql(ibis) == (sql, None)
    # What import writes, export reads back as the same measure.
    assert scope.metric_to_ibis(sql, "OSSIE_SQL_2026") == (ibis, None)


def test_a_calculated_measure_inlines_the_measures_it_names():
    sqls = {"revenue": "SUM(amount)", "n": "COUNT(*)"}
    assert DatasetScope.calculated_to_sql("_.revenue / _.n", sqls) == (
        "SUM(amount) / COUNT(*)", None)
    sql, why = DatasetScope.calculated_to_sql("_.revenue / _.missing", sqls)
    assert sql is None and "`missing` is not a measure" in why


def test_a_model_scoped_metric_over_dataset_metrics_is_a_calculated_measure():
    scope, metrics = _scope(*FIELDS), {"revenue": "revenue", "n": "n"}
    assert scope.calculated_to_ibis(
        "AGG(orders.revenue) / AGG(orders.n)", "OSSIE_SQL_2026", metrics) == (
            "_.revenue / _.n", None)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("AGG(orders.revenue) / AGG(orders.missing)", "was not exported"),
        ("AGG(customers.revenue)", "is not AGG(orders.<metric>)"),
        ("AGG(orders.revenue) / COUNT(orders.order_id)", "mixes AGG(dataset.metric)"),
        ("AGG(orders.revenue) / orders.amount", "mixes AGG(dataset.metric)"),
    ],
)
def test_other_uses_of_agg_are_refused(sql, reason):
    text, why = _scope(*FIELDS).calculated_to_ibis(
        sql, "OSSIE_SQL_2026", {"revenue": "revenue", "n": "n"})
    assert text is None and reason in why


def test_fields_and_the_columns_they_pass_through():
    scope = _scope(*FIELDS)
    assert scope.column_of("order_id") == "id"
    assert scope.column_of("own") == "qty"
    assert scope.column_of("net") is None
    # The field of the same name wins; otherwise the first declared.
    assert scope.field_for("amount") == "amount"
    assert scope.field_for("id") == "order_id"
    assert scope.field_for("discount") is None


def test_a_field_named_like_a_keyword_is_referenced_in_its_normalized_form():
    """A field's name is compared as a normalized identifier: upper-cased when it is a
    regular identifier, as `on` is, although it cannot open an expression unquoted. A quoted identifier is compared exactly, so the reference
    import writes is `"ON"`, and export reads it back as the field."""
    scope = _scope(_field("on", '"on"'), _field("select", '"select"'),
                   _field("Region Name", '"Region Name"'), _field("amount", "amount"))
    for ibis, sql, exported in [
            ('_["on"].max()', 'MAX("ON")', "_.on.max()"),
            # `x.select` does not parse, so `select` is not a regular identifier.
            ('_["select"].max()', 'MAX("select")', '_["select"].max()'),
            ('_["Region Name"].max()', 'MAX("Region Name")', '_["Region Name"].max()'),
            ("_.amount.max()", "MAX(amount)", "_.amount.max()")]:
        assert scope.metric_to_sql(ibis) == (sql, None)
        assert scope.metric_to_ibis(sql, "OSSIE_SQL_2026") == (exported, None)
    # A reference spelled exactly like the declared name is still understood.
    assert scope.metric_to_ibis('MAX("on")', "OSSIE_SQL_2026") == ("_.on.max()", None)
    assert scope.metric_to_ibis('MAX("AMOUNT")', "OSSIE_SQL_2026") == (
        "_.amount.max()", None)
