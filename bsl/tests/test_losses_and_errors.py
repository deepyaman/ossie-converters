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

"""Every loss the converter reports and every input it refuses, by its message.

A warning is the converter's only record of what a conversion did not carry, and a
ConversionError its only explanation of what it would not read. Each is asserted here
by name, so removing one, or the check behind it, fails a test.
"""

import warnings

import pytest
from _util import by_name, expr_of, parse, stash_of

from ossie_bsl import ConversionError, convert_bsl_to_ossie, convert_ossie_to_bsl
from ossie_bsl._common import VENDOR, dump_yaml, pick_expression
from ossie_bsl.ibis_to_sql import translate as to_sql
from ossie_bsl.scoping import DatasetScope
from ossie_bsl.sql_to_ibis import translate as to_ibis


def _run(convert, document, **kwargs):
    text = document if isinstance(document, str) else dump_yaml(document)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = convert(text, **kwargs)
    return parse(out), [str(w.message) for w in caught]


def _export(document):
    return _run(convert_ossie_to_bsl, document)


def _import(text):
    return _run(convert_bsl_to_ossie, text, model_name="m")


def _f(name, sql=None, **extra):
    return {"name": name, "expression": {"sql": name if sql is None else sql}, **extra}


def _dialect(name, dialect, sql):
    return {"name": name, "expression": {
        "nonportable_dialects": [{"dialect": dialect, "expression": sql}]}}


def _model(*datasets, **extra):
    return {"version": "0.3.0.dev0", "name": "m", "datasets": list(datasets), **extra}


def _ds(name, *fields, **extra):
    return {"name": name, "source": name, "fields": list(fields) or [_f("id")], **extra}


def _stash(**data):
    return [{"vendor_name": VENDOR, "data": {"_v": 1, **data}}]


def _foreign():
    return [{"vendor_name": "ACME", "data": {"k": 1}}]


# -- export: what is dropped ---------------------------------------------------------

def test_each_model_level_loss_is_named():
    _, caught = _export(_model(_ds("t"), description="About", ai_context="hint",
                               nonportable_extensions=_foreign()))
    assert caught == [
        "[model] description dropped (a Boring Semantic Layer file has no model-level "
        "description)",
        "[model] ai_context dropped",
        "[model] ACME nonportable_extensions dropped",
    ]


def test_each_dataset_level_loss_is_named():
    _, caught = _export(_model(_ds("t", ai_context="hint", unique_keys=[["id"]],
                                   nonportable_extensions=_foreign())))
    assert caught == [
        "[dataset 't'] ai_context dropped",
        "[dataset 't'] ACME nonportable_extensions dropped",
        "[dataset 't'] unique_keys dropped (Boring Semantic Layer has no unique keys)",
    ]


def test_each_relationship_level_loss_is_named():
    rel = {"name": "a_to_b", "from": "a", "to": "b", "from_columns": ["id"],
           "to_columns": ["id"], "ai_context": "hint",
           "nonportable_extensions": _foreign()}
    out, caught = _export(_model(_ds("a"), _ds("b"), relationships=[rel]))
    assert caught == ["[relationship 'a_to_b'] ai_context dropped",
                      "[relationship 'a_to_b'] ACME nonportable_extensions dropped"]
    assert out["a"]["joins"]["b"]["model"] == "b"


def test_a_second_field_of_one_name_is_dropped_with_a_warning():
    out, caught = _export(_model(_ds("t", _f("x", "a"), _f("x", "b"), _f("y"))))
    assert out["t"]["dimensions"] == {"x": "_.a", "y": "_.y"}
    assert caught == ["[t.x] a field of this name is already defined on the dataset; "
                      "the later one is dropped"]


def test_a_relationship_that_closes_a_cycle_is_dropped_with_a_warning():
    """BSL builds joins in file order and cannot load models that join each other.
    Like every other relationship BSL cannot hold, the one that closes the cycle is
    dropped with a warning rather than failing the whole export."""
    def rel(name, src, dst):
        return {"name": name, "from": src, "to": dst, "from_columns": ["id"],
                "to_columns": ["id"]}

    out, caught = _export(_model(_ds("a"), _ds("b"), _ds("c"), relationships=[
        rel("a_to_b", "a", "b"), rel("b_to_c", "b", "c"), rel("c_to_a", "c", "a")]))
    assert list(out) == ["c", "b", "a"]
    assert set(out["a"]["joins"]) == {"b"} and set(out["b"]["joins"]) == {"c"}
    assert "joins" not in out["c"]
    assert caught == [
        "[relationship 'c_to_a'] closes a cycle of joins (c -> a -> b -> c); Boring "
        "Semantic Layer builds joins in file order and cannot load one; dropped"]


def test_a_bsl_file_whose_models_join_each_other_exports_after_import():
    text = ("a:\n  table: a\n  joins:\n"
            "    b: {model: b, type: one, left_on: id, right_on: id}\n"
            "b:\n  table: b\n  joins:\n"
            "    a: {model: a, type: one, left_on: id, right_on: id}\n")
    model, caught = _import(text)
    assert caught == [] and len(model["relationships"]) == 2
    out, caught = _export(model)
    assert len(caught) == 1 and "closes a cycle of joins (b -> a -> b)" in caught[0]
    assert "joins" in out["a"] and "joins" not in out["b"]


def test_a_primary_key_that_is_not_a_dimension_is_dropped_with_a_warning():
    _, caught = _export(_model(_ds("t", primary_key=["missing"])))
    assert caught == ["[dataset 't'] primary_key ['missing'] names no field that becomes "
                      "a dimension; dropped"]


def test_a_metric_in_no_readable_dialect_is_dropped_with_a_warning():
    out, caught = _export(_model(
        _ds("t", metrics=[_dialect("local", "DAX", "[Total]")]),
        metrics=[_dialect("global", "MDX", "[Measures].[Total]")]))
    assert caught == [
        "[t.local] no SQL dialect this converter reads; metric dropped",
        "[metric 'global'] no SQL dialect this converter reads; dropped",
    ]
    assert "measures" not in out["t"]


def test_a_model_scoped_metric_that_does_not_parse_is_dropped_with_a_warning():
    _, caught = _export(_model(_ds("t"), metrics=[_f("broken", "SUM(t.id")]))
    assert len(caught) == 1
    assert caught[0].startswith("[metric 'broken'] expression not translated (cannot parse")


def test_a_model_scoped_metric_over_an_unknown_dataset_is_dropped():
    _, caught = _export(_model(_ds("t"), metrics=[_f("m1", "SUM(nowhere.id)")]))
    assert caught == ["[metric 'm1'] references unknown dataset 'nowhere'; dropped"]


def test_a_parked_entry_never_replaces_a_live_one():
    dataset = _ds("t", _f("d", "a"), metrics=[_f("n", "COUNT(*)")],
                  nonportable_extensions=_stash(
                      extra_dimensions={"d": "_.other.re_search('x')", "kept": "_.x.f()"},
                      extra_measures={"n": "_.all(_.n)"}))
    out, caught = _export(_model(dataset))
    assert out["t"]["dimensions"] == {"d": "_.a", "kept": "_.x.f()"}
    assert out["t"]["measures"] == {"n": "_.count()"}
    assert sorted(caught) == [
        "[t.d] parked dimension shadowed by one of the same name; parked entry dropped",
        "[t.n] parked measure shadowed by one of the same name; parked entry dropped",
    ]


def test_a_stale_stashed_measure_text_loses_to_the_metric():
    fresh = _f("total", "SUM(source.amount)",
               nonportable_extensions=_stash(expr='_["amount"].sum()'))
    stale = _f("total", "SUM(source.net)",
               nonportable_extensions=_stash(expr='_["amount"].sum()'))
    assert _export(_model(_ds("t", metrics=[fresh])))[0]["t"]["measures"] == {
        "total": '_["amount"].sum()'}
    assert _export(_model(_ds("t", metrics=[stale])))[0]["t"]["measures"] == {
        "total": "_.net.sum()"}


def test_a_stale_stashed_dimension_text_loses_to_the_field():
    fresh = _f("d", "a + 1", nonportable_extensions=_stash(expr="(_.a + 1)"))
    stale = _f("d", "a + 2", nonportable_extensions=_stash(expr="(_.a + 1)"))
    assert _export(_model(_ds("t", fresh)))[0]["t"]["dimensions"] == {"d": "(_.a + 1)"}
    assert _export(_model(_ds("t", stale)))[0]["t"]["dimensions"] == {"d": "_.a + 2"}


def test_column_only_is_not_trusted_on_a_computed_field():
    field = _f("k", "a + 1", nonportable_extensions=_stash(column_only=True))
    out, _ = _export(_model(_ds("t", field)))
    assert out["t"]["dimensions"] == {"k": "_.a + 1"}


# -- export: what is refused -----------------------------------------------------------

@pytest.mark.parametrize(
    ("document", "message"),
    [
        ("- a\n- b\n", "expected a mapping at the root"),
        (_model(_ds("t", **{"source": "   "})), "has an empty 'source'"),
        (_model({"name": 5, "source": "t"}), "'name' must be a string"),
        (_model({"source": "t"}), "dataset is missing required 'name'"),
        (_model(_ds("t", nonportable_extensions={"vendor_name": VENDOR})),
         "'nonportable_extensions' must be a list"),
        (_model(_ds("t", {"name": "f", "expression": {"sql": 5}})),
         "expression must be a string"),
        (_model(_ds("t", nonportable_extensions=[{"vendor_name": VENDOR, "data": "x"}])),
         "nonportable_extensions data must be an object"),
        (_model(_ds("a"), _ds("b"), relationships=[
            {"name": "r", "from": "a", "to": "b", "from_columns": ["id"],
             "to_columns": ["id"], "cardinality": "ManyToMany"}]),
         "unknown cardinality 'ManyToMany'"),
        (_model(_ds("a"), _ds("b"), relationships=[
            {"name": "r", "from": "a", "to": "b", "from_columns": ["nope"],
             "to_columns": ["id"]}]),
         "'nope' is not a declared field of dataset 'a'"),
        (_model(_ds("a"), relationships=[
            {"name": "r", "from": "a", "to": "z", "from_columns": ["id"],
             "to_columns": ["id"]}]),
         "references unknown dataset 'z'"),
    ],
)
def test_export_refuses_with_a_reason(document, message):
    with pytest.raises(ConversionError) as error:
        _export(document)
    assert message in str(error.value)


# -- import: what is dropped or changed ------------------------------------------------

def test_keys_under_metadata_ossie_that_are_not_ossie_attributes_are_dropped():
    _, caught = _import(
        "t:\n  table: t\n  dimensions:\n"
        "    d: {expr: _.d, metadata: {ossie: {datatype: String, colour: red}}}\n")
    assert caught == [
        "[t.d] metadata.ossie keys ['colour'] are not Ossie attributes; dropped"]


def test_an_unknown_scope_marker_is_ignored_with_a_warning():
    model, caught = _import(
        "t:\n  table: t\n  measures:\n"
        "    n: {expr: _.count(), metadata: {ossie: {scope: galaxy}}}\n")
    assert caught == ["[t.n] metadata.ossie.scope 'galaxy' is not 'model'; ignored"]
    assert [m["name"] for m in model["datasets"][0]["metrics"]] == ["n"]


def test_a_model_scope_marker_without_its_expression_stays_on_the_dataset():
    model, caught = _import(
        "t:\n  table: t\n  measures:\n"
        "    n: {expr: _.count(), metadata: {ossie: {scope: model}}}\n")
    assert caught == [
        "[t.n] metadata.ossie.scope is 'model' but no model-scoped expression is stored; "
        "imported as a dataset-scoped metric"]
    assert "metrics" not in model


def test_two_models_cannot_both_give_one_model_scoped_metric():
    """Export writes a model-scoped metric to one model. Two measures claiming the
    same one can only come from an edited file; the first is kept."""
    entry = ("{expr: _.count(), metadata: {ossie: {scope: model, "
             "expression: {sql: 'COUNT(*)'}}}}")
    model, caught = _import(f"a:\n  table: a\n  measures:\n    n: {entry}\n"
                            f"b:\n  table: b\n  measures:\n    n: {entry}\n")
    assert caught == ["[metric 'n'] a model-scoped metric of this name was already "
                      "imported from another model; dropped"]
    assert [m["name"] for m in model["metrics"]] == ["n"]


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        ("_.a.isin([])", "isin/notin over an empty list"),
        ("_.s.substr(-1)", ".substr() with a negative start"),
        ("_.x.round(digits=2)", ".round() with keyword arguments"),
        ("_.a.sum().sum()", "aggregate nested inside another aggregate"),
    ],
)
def test_import_refuses_an_expression_outside_the_table(entry, reason):
    sql, why = to_sql(entry)
    assert sql is None and reason in why


def test_count_inside_a_calculated_measure_is_refused():
    model, caught = _import(
        "t:\n  table: t\n  measures:\n    total: _.x.sum()\n"
        "  calculated_measures:\n    per_row: _.total / _.count()\n")
    assert caught == ["[t.per_row] calculated measure not translated (_.count() inside a "
                      "calculated measure); kept in the stash"]
    assert stash_of(model["datasets"][0]) == {
        "extra_calculated_measures": {"per_row": "_.total / _.count()"}}


# -- import: what is refused -----------------------------------------------------------

@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- a\n", "must be a mapping of models"),
        ("1: {table: t}\n", "model name 1 must be a string"),
        ("t: [a]\n", "model 't' must be a mapping"),
        ("t: {table: t, colour: red}\n", "unknown key(s) ['colour']"),
        ("t: {table: 5}\n", "'table' must be a string"),
        ("t: {table: t, dimensions: [a]}\n", "'dimensions' must be a mapping"),
        ("t: {table: t, dimensions: {d: 5}}\n", "must be a string or a mapping"),
        ("t: {table: t, dimensions: {d: {description: x}}}\n", "must specify 'expr'"),
        ("t: {table: t, dimensions: {d: {expr: _.d, metadata: [1]}}}\n",
         "metadata must be a mapping"),
        ("t: {table: t, dimensions: {d: {expr: _.d, metadata: {ossie: 5}}}}\n",
         "metadata.ossie must be a mapping"),
        ("t: {table: t, description: [a]}\n", "description must be a string"),
        ("t: {table: t, dimensions: {d: {expr: _.d, description: 5}}}\n",
         "description must be a string"),
        ("profile: x\n", "defines no models"),
        # A name that is not a string is refused wherever it appears, not stringified.
        ("t: {table: t, dimensions: {null: _.a}}\n", "dimension name None must be a string"),
        ("t: {table: t, dimensions: {2024-01-01: _.a}}\n", "must be a string"),
        ("t: {table: t, measures: {1: _.a.sum()}}\n", "measure name 1 must be a string"),
        ("t: {table: t, calculated_measures: {true: _.a}}\n",
         "calculated measure name True must be a string"),
        ("t: {table: t, joins: {5: {model: t}}}\n", "join name 5 must be a string"),
    ],
)
def test_import_refuses_with_a_reason(text, message):
    with pytest.raises(ConversionError) as error:
        _import(text)
    assert message in str(error.value)


# -- which expression export reads -------------------------------------------------------

def test_the_expression_export_reads_follows_the_documented_preference():
    entries = [{"dialect": "SNOWFLAKE", "expression": "snowflake"},
               {"dialect": "ANSI_SQL", "expression": "ansi"},
               {"dialect": "BIGQUERY", "expression": "bigquery"},
               {"dialect": "OSSIE_SQL_2026", "expression": "ossie"},
               {"dialect": "DAX", "expression": "dax"}]

    def pick(*dialects, sql=None):
        expression = {"nonportable_dialects": [e for e in entries
                                               if e["dialect"] in dialects]}
        if sql is not None:
            expression["sql"] = sql
        return pick_expression(expression)

    everything = [e["dialect"] for e in entries]
    assert pick(*everything, sql="top") == ("top", "OSSIE_SQL_2026")
    assert pick(*everything) == ("ossie", "OSSIE_SQL_2026")
    assert pick("SNOWFLAKE", "ANSI_SQL", "BIGQUERY", "DAX") == ("ansi", "ANSI_SQL")
    # Then the first warehouse dialect this converter can parse, in document order.
    assert pick("SNOWFLAKE", "BIGQUERY", "DAX") == ("snowflake", "SNOWFLAKE")
    assert pick("BIGQUERY", "DAX") == ("bigquery", "BIGQUERY")
    assert pick("DAX") == (None, None)


def test_a_warehouse_expression_is_parsed_as_that_warehouse_writes_it():
    # BigQuery puts the unit second and quotes names with backticks; read as standard
    # SQL the first is a different call and the second does not parse.
    assert to_ibis("DATE_TRUNC(`order ts`, MONTH)", "BIGQUERY") == (
        '_["order ts"].truncate(\'M\')', None)
    assert to_ibis("DATE_TRUNC(`order ts`, MONTH)", "ANSI_SQL")[0] is None
    # Snowflake's `::` cast.
    assert to_ibis("amount::DOUBLE", "SNOWFLAKE") == ("_.amount.cast('float64')", None)


def test_agg_with_a_filter_is_not_a_calculated_measure():
    scope = DatasetScope("orders", [])
    text, why = scope.calculated_to_ibis(
        "AGG(orders.revenue) FILTER (WHERE orders.x > 1)", "OSSIE_SQL_2026",
        {"revenue": "revenue"})
    assert text is None and why
