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

"""Unit tests for Ossie -> Boring Semantic Layer."""

import copy
import warnings

import pytest
from _util import TPCDS, load_fixture, parse

from ossie_bsl import ConversionError, convert_ossie_to_bsl
from ossie_bsl._common import dump_yaml

VERSION = "0.2.0.dev0"


def _export(model):
    text = model if isinstance(model, str) else dump_yaml(model)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = convert_ossie_to_bsl(text)
    return parse(out), [str(w.message) for w in caught]


def _field(name, sql, dialect="ANSI_SQL", **extra):
    return {"name": name,
            "expression": {"dialects": [{"dialect": dialect, "expression": sql}]}, **extra}


def _metric(name, sql, **extra):
    return _field(name, sql, **extra)


def _model(datasets, relationships=(), metrics=()):
    model = {"version": VERSION, "name": "m", "datasets": list(datasets)}
    if relationships:
        model["relationships"] = list(relationships)
    if metrics:
        model["metrics"] = list(metrics)
    return model


def _ds(name, *fields, source=None, **extra):
    ds = {"name": name, "source": source or name, **extra}
    if fields:
        ds["fields"] = list(fields)
    return ds


def _rel(name, src, dst, fc, tc, **extra):
    return {"name": name, "from": src, "to": dst, "from_columns": fc, "to_columns": tc,
            **extra}


# -- goldens -------------------------------------------------------------------

def test_golden_tpcds_export():
    out, _ = _export(TPCDS.read_text())
    assert out == parse(load_fixture("tpcds_bsl.yml"))


def test_tpcds_export_warns_exactly_for_what_bsl_cannot_hold():
    _, caught = _export(TPCDS.read_text())
    scopes = [m.split("] ")[0] + "]" for m in caught]
    assert sorted(m for m in caught if "metric" in m.split("]")[0]) == sorted([
        "[metric 'customer_lifetime_value'] aggregates over several datasets "
        "(customer, store_sales); a Boring Semantic Layer measure reads one model; dropped",
        "[metric 'store_productivity'] aggregates over several datasets "
        "(store, store_sales); a Boring Semantic Layer measure reads one model; dropped",
        "[metric 'cumulative_sales'] window function has no Boring Semantic Layer "
        "measure; dropped",
        "[metric 'brand_rank_in_store'] window function has no Boring Semantic Layer "
        "measure; dropped",
        "[metric 'monthly_sales_change'] window function has no Boring Semantic Layer "
        "measure; dropped",
    ])
    assert "[dataset 'store_sales'] composite primary_key ['ss_item_sk', " \
           "'ss_ticket_number'] dropped (is_entity marks one column)" in caught
    assert scopes.count("[model]") == 4  # description, ai_context, SALESFORCE, DBT
    assert sum("unique_keys dropped" in m for m in caught) == 5
    assert [m for m in caught if "name not kept" in m] == [
        "[relationship 'store_sales_to_date'] name not kept (the join is "
        "'store_sales.joins.date_dim'; import names it 'store_sales_to_date_dim')"]
    assert len(caught) == 25


@pytest.mark.parametrize("stem", ["flights", "features"])
def test_export_of_an_import_reproduces_the_bsl_file(stem):
    out, caught = _export(load_fixture(f"{stem}_ossie.yaml"))
    assert out == parse(load_fixture(f"{stem}_bsl.yml"))
    assert caught == []


# -- datasets ------------------------------------------------------------------

@pytest.mark.parametrize(
    ("source", "database", "table"),
    [("t", None, "t"), ("s.t", "s", "t"), ("c.s.t", ["c", "s"], "t"),
     ("a.b.c.t", ["a", "b", "c"], "t")],
)
def test_source_splits_into_database_and_table(source, database, table):
    out, _ = _export(_model([_ds("m", source=source)]))
    assert out["m"].get("database") == database
    assert out["m"]["table"] == table


@pytest.mark.parametrize("source", ["SELECT * FROM t", "  with x as (select 1) select * from x",
                                    "(SELECT 1)"])
def test_a_query_source_is_an_error(source):
    with pytest.raises(ConversionError, match="query"):
        _export(_model([_ds("m", source=source)]))


def test_join_targets_precede_the_models_that_join_them():
    model = _model(
        [_ds("a", _field("b_id", "b_id")), _ds("b", _field("c_id", "c_id")),
         _ds("c", _field("id", "id"))],
        [_rel("a_to_b", "a", "b", ["b_id"], ["b_id"]),
         _rel("b_to_c", "b", "c", ["c_id"], ["id"])])
    out, _ = _export(model)
    assert list(out) == ["c", "b", "a"]


def test_a_relationship_cycle_is_an_error():
    model = _model([_ds("a"), _ds("b")],
                   [_rel("ab", "a", "b", ["x"], ["x"]), _rel("ba", "b", "a", ["y"], ["y"])])
    with pytest.raises(ConversionError, match="cycle"):
        _export(model)


def test_a_dataset_named_profile_is_an_error():
    with pytest.raises(ConversionError, match="profile"):
        _export(_model([_ds("profile")]))


def test_a_single_column_primary_key_marks_its_field_as_entity():
    out, caught = _export(_model([_ds("m", _field("id", "m.id"), _field("x", "x"),
                                      primary_key=["id"])]))
    assert out["m"]["dimensions"]["id"] == {"expr": "_.id", "is_entity": True,
                                            "metadata": {"ossie": {"expression": {
                                                "dialects": [{"dialect": "ANSI_SQL",
                                                              "expression": "m.id"}]}}}}
    assert caught == []


def test_a_primary_key_without_a_matching_field_is_dropped_with_a_warning():
    out, caught = _export(_model([_ds("m", _field("x", "x"), primary_key=["id"])]))
    assert "matches no field" in caught[0]


# -- fields --------------------------------------------------------------------

def test_ossie_only_field_attributes_travel_in_metadata_ossie():
    field = _field("d", "d", label="Dee", datatype="Decimal",
                   ai_context={"synonyms": ["dee"]},
                   custom_extensions=[{"vendor_name": "COMMON", "data": "{}"}])
    out, caught = _export(_model([_ds("m", field)]))
    assert out["m"]["dimensions"]["d"] == {
        "expr": "_.d",
        "metadata": {"ossie": {"label": "Dee", "datatype": "Decimal",
                               "ai_context": {"synonyms": ["dee"]},
                               "custom_extensions": [{"vendor_name": "COMMON",
                                                      "data": "{}"}]}}}
    assert caught == []


@pytest.mark.parametrize(
    ("extra", "is_time", "dimension"),
    [
        ({"dimension": {"is_time": True}}, True, "absent"),
        ({"datatype": "Date"}, True, None),
        ({"datatype": "Date", "dimension": {}}, True, {}),
        ({"datatype": "DateTime", "dimension": {"is_time": False}}, False, {"is_time": False}),
        ({"datatype": "Integer", "dimension": {"is_time": True}}, True, "absent"),
        ({"datatype": "String"}, False, "absent"),
    ],
)
def test_the_effective_time_role_sets_is_time_dimension(extra, is_time, dimension):
    out, _ = _export(_model([_ds("m", _field("d", "d", **extra))]))
    entry = out["m"]["dimensions"]["d"]
    entry = entry if isinstance(entry, dict) else {"expr": entry}
    assert entry.get("is_time_dimension", False) is is_time
    ossie = (entry.get("metadata") or {}).get("ossie") or {}
    if dimension == "absent":
        assert "dimension" not in ossie
    else:
        assert ossie["dimension"] == dimension


def test_a_non_ansi_expression_is_translated_and_kept_verbatim():
    out, _ = _export(_model([_ds("m", _field(
        "w", "DATE_TRUNC('week', ts)", dialect="SNOWFLAKE"))]))
    entry = out["m"]["dimensions"]["w"]
    assert entry["expr"] == "_.ts.truncate('W')"
    assert entry["metadata"]["ossie"]["expression"]["dialects"][0]["dialect"] == "SNOWFLAKE"


def test_a_canonical_ansi_expression_needs_no_verbatim_copy():
    out, _ = _export(_model([_ds("m", _field("e", "LOWER(email)"))]))
    assert out["m"]["dimensions"]["e"] == "_.email.lower()"


@pytest.mark.parametrize(
    ("sql", "dialect", "reason"),
    [("x", "MDX", "no SQL dialect"), ("ROW_NUMBER() OVER (ORDER BY x)", "ANSI_SQL", "OVER"),
     ("other.x", "ANSI_SQL", "another dataset")],
)
def test_an_untranslatable_field_is_dropped_with_a_warning(sql, dialect, reason):
    out, caught = _export(_model([_ds("m", _field("d", sql, dialect=dialect))]))
    assert "dimensions" not in out["m"]
    assert reason in caught[0]


def test_a_stashed_expression_that_no_longer_matches_is_ignored():
    stash = '{"_v": 1, "expr": "_.a + 1"}'
    field = _field("d", "a + 2", custom_extensions=[
        {"vendor_name": "BORING_SEMANTIC_LAYER", "data": stash}])
    out, _ = _export(_model([_ds("m", field)]))
    assert out["m"]["dimensions"]["d"] == "_.a + 2"


# -- metrics -------------------------------------------------------------------

def test_a_metric_over_one_dataset_is_a_measure_on_that_model():
    out, _ = _export(_model([_ds("a"), _ds("b")],
                            metrics=[_metric("s", "SUM(b.x) / COUNT(b.y)")]))
    assert out["b"]["measures"] == {"s": "_.x.sum() / _.y.count()"}


def test_count_star_goes_to_the_only_dataset_or_the_stashed_model():
    out, _ = _export(_model([_ds("a")], metrics=[_metric("n", "COUNT(*)")]))
    assert out["a"]["measures"] == {"n": "_.count()"}
    stash = '{"_v": 1, "model": "b"}'
    out, _ = _export(_model([_ds("a"), _ds("b")], metrics=[_metric(
        "n", "COUNT(*)",
        custom_extensions=[{"vendor_name": "BORING_SEMANTIC_LAYER", "data": stash}])]))
    assert out["b"]["measures"] == {"n": "_.count()"}
    _, caught = _export(_model([_ds("a"), _ds("b")], metrics=[_metric("n", "COUNT(*)")]))
    assert "no dataset to place it on" in caught[0]


def test_a_metric_over_metrics_is_a_calculated_measure_on_their_model():
    out, caught = _export(_model([_ds("a")], metrics=[
        _metric("ratio", "rev / n"), _metric("rev", "SUM(a.x)"), _metric("n", "COUNT(*)")]))
    assert out["a"]["calculated_measures"] == {"ratio": "_.rev / _.n"}
    assert caught == []


def test_a_calculated_measure_over_two_models_is_dropped():
    _, caught = _export(_model([_ds("a"), _ds("b")], metrics=[
        _metric("ra", "SUM(a.x)"), _metric("rb", "SUM(b.x)"), _metric("r", "ra / rb")]))
    assert "more than one model" in caught[0]


def test_a_stashed_measure_name_is_restored():
    stash = '{"_v": 1, "model": "a", "measure_name": "n"}'
    out, _ = _export(_model([_ds("a")], metrics=[_metric(
        "a__n", "COUNT(*)",
        custom_extensions=[{"vendor_name": "BORING_SEMANTIC_LAYER", "data": stash}])]))
    assert out["a"]["measures"] == {"n": "_.count()"}


def test_a_metric_mixing_metrics_and_columns_is_dropped():
    _, caught = _export(_model([_ds("a")], metrics=[
        _metric("n", "COUNT(*)"), _metric("r", "n + SUM(a.x)")]))
    assert any("dropped" in m for m in caught)


# -- relationships -------------------------------------------------------------

def test_a_relationship_becomes_a_join_on_its_from_dataset():
    out, caught = _export(_model([_ds("o"), _ds("c")], [
        _rel("o_to_c", "o", "c", ["cid"], ["id"])]))
    assert out["o"]["joins"] == {"c": {"model": "c", "type": "one", "left_on": "cid",
                                       "right_on": "id"}}
    # `o_to_c` is the name import gives this join, so nothing is lost.
    assert caught == []


def test_two_joins_to_one_model_get_distinct_aliases():
    out, _ = _export(_model([_ds("f"), _ds("a")], [
        _rel("f_to_a", "f", "a", ["origin"], ["code"]),
        _rel("dest", "f", "a", ["destination"], ["code"])]))
    assert list(out["f"]["joins"]) == ["a", "a_2"]


@pytest.mark.parametrize(
    ("rel", "reason"),
    [(_rel("r", "a", "b", ["x", "y"], ["x", "y"]), "multi-column"),
     (_rel("r", "a", "a", ["p"], ["id"]), "self-join")],
)
def test_unrepresentable_relationships_are_dropped(rel, reason):
    out, caught = _export(_model([_ds("a"), _ds("b")], [rel]))
    assert "joins" not in out["a"]
    assert reason in caught[0]


def test_a_relationship_to_an_unknown_dataset_is_an_error():
    with pytest.raises(ConversionError, match="unknown dataset"):
        _export(_model([_ds("a")], [_rel("r", "a", "z", ["x"], ["x"])]))


# -- root ----------------------------------------------------------------------

@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda m: m.update(version="0.1.0"), "Unsupported Apache Ossie version"),
        (lambda m: m.update(semantic_model=[]), "semantic_model"),
        (lambda m: m.update(dialects=[]), "Root dialects"),
        (lambda m: m.update(name=3), "string 'name'"),
        (lambda m: m.update(datasets=[]), "no datasets"),
        (lambda m: m["datasets"].append(copy.deepcopy(m["datasets"][0])), "duplicate"),
    ],
)
def test_malformed_input_is_a_conversion_error(mutate, message):
    model = _model([_ds("a")])
    mutate(model)
    with pytest.raises(ConversionError, match=message):
        _export(model)


def test_hand_authored_export():
    out, caught = _export(load_fixture("hand_authored_ossie.yaml"))
    assert list(out) == ["customers", "orders", "regions"]
    assert out["orders"]["dimensions"]["size_band"] == (
        "(_.amount >= 100).ifelse('large', 'small')")
    assert out["customers"]["dimensions"]["email"]["expr"] == "_.email.lower()"
    assert out["orders"]["measures"] == {
        "revenue": {"expr": "_.amount.sum()",
                    "metadata": {"ossie": {"datatype": "Decimal"}}}}
    assert sorted(m.split("]")[0] + "]" for m in caught) == [
        "[dataset 'regions']",
        "[metric 'order_count']",
        "[metric 'revenue_per_customer']",
        "[metric 'revenue_per_order']",
        "[model]",
        "[relationship 'orders_regions']",
    ]
