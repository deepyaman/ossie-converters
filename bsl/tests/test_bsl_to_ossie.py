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

"""Unit tests for Boring Semantic Layer -> Ossie."""

import warnings

import pytest
from _ossie_gate import assert_ossie_is_valid
from _util import by_name, canon, expr_of, load_fixture, parse, stash_of

from ossie_bsl import ConversionError, convert_bsl_to_ossie


def _import(text, name="m"):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = convert_bsl_to_ossie(text, model_name=name)
    assert_ossie_is_valid(out, name)
    return parse(out), [str(w.message) for w in caught]


@pytest.mark.parametrize("stem", ["flights", "features"])
def test_golden_import(stem):
    model, _ = _import(load_fixture(f"{stem}_bsl.yml"), stem)
    assert canon(model) == canon(parse(load_fixture(f"{stem}_ossie.yaml")))


def test_flights_imports_without_warnings():
    _, caught = _import(load_fixture("flights_bsl.yml"), "flights")
    assert caught == []


def test_features_warns_exactly_for_what_it_parks():
    _, caught = _import(load_fixture("features_bsl.yml"), "features")
    assert sorted(m.split("]")[0] + "]" for m in caught) == [
        "[customers.address_city]",
        "[orders.joins.calendar]",
        "[orders.joins.shipments]",
        "[orders.revenue_share]",
    ]


def test_model_defaults_to_bsl_model_when_unnamed():
    out = parse(convert_bsl_to_ossie("t:\n  table: t\n"))
    assert out["name"] == "bsl_model"


def test_dimensions_measures_and_joins_map_to_ossie_objects():
    model, _ = _import(load_fixture("flights_bsl.yml"))
    flights = by_name(model["datasets"])["flights"]
    fields = by_name(flights["fields"])
    assert expr_of(fields["distance"]) == "distance"
    assert fields["arr_time"]["dimension"] == {"is_time": True}
    assert stash_of(fields["arr_time"]) == {"smallest_time_grain": "TIME_GRAIN_DAY"}
    metrics = by_name(model["metrics"])
    assert expr_of(metrics["total_distance"]) == "SUM(flights.distance)"
    assert expr_of(metrics["flight_count"]) == "COUNT(*)"
    assert stash_of(metrics["flight_count"]) == {"model": "flights"}
    rels = by_name(model["relationships"])
    assert rels["origin_airport"]["to"] == "airports"
    assert stash_of(rels["origin_airport"]) == {"alias": "origin_airport"}
    assert stash_of(rels["flights_to_carriers"]) == {}


def test_source_is_dotted_from_database_and_table():
    model, _ = _import(load_fixture("features_bsl.yml"))
    ds = by_name(model["datasets"])
    assert ds["customers"]["source"] == "analytics.crm.customers"
    assert ds["orders"]["source"] == "sales.orders"
    assert "database" not in stash_of(ds["customers"])


@pytest.mark.parametrize(
    ("database", "table", "source"),
    [
        ("[a]", "t", "a.t"),          # a one-element list and a string are not the same
        ('"a.b"', "t", "a.b.t"),       # a dotted part cannot be split back
        (None, "a.t", "a.t"),          # a dotted table name either
    ],
)
def test_a_source_that_cannot_be_split_back_keeps_database_and_table(database, table, source):
    text = f"m:\n  table: {table}\n" + (f"  database: {database}\n" if database else "")
    model, _ = _import(text)
    ds = model["datasets"][0]
    assert ds["source"] == source
    assert set(stash_of(ds)) == {"database", "table"}


def test_a_single_bare_entity_becomes_the_primary_key():
    model, _ = _import(load_fixture("features_bsl.yml"))
    orders = by_name(model["datasets"])["orders"]
    assert orders["primary_key"] == ["order_id"]
    assert stash_of(by_name(orders["fields"])["order_id"]) == {}


def test_several_entities_stay_on_their_fields():
    text = ("m:\n  table: t\n  dimensions:\n"
            "    a: {expr: _.a, is_entity: true}\n    b: {expr: _.b, is_entity: true}\n")
    model, _ = _import(text)
    ds = model["datasets"][0]
    assert "primary_key" not in ds
    assert [stash_of(f) for f in ds["fields"]] == [{"is_entity": True}] * 2


def test_an_entity_over_an_expression_is_not_a_primary_key():
    text = "m:\n  table: t\n  dimensions:\n    a: {expr: _.a.upper(), is_entity: true}\n"
    model, _ = _import(text)
    ds = model["datasets"][0]
    assert "primary_key" not in ds
    assert stash_of(ds["fields"][0]) == {"is_entity": True}


def test_non_canonical_text_is_kept_verbatim():
    model, _ = _import(load_fixture("features_bsl.yml"))
    orders = by_name(model["datasets"])["orders"]
    big = by_name(orders["fields"])["big_order"]
    assert expr_of(big) == "amount > 100 AND status = 'paid'"
    assert stash_of(big)["expr"] == "(_.amount>100)&(_.status=='paid')"


def test_a_measure_name_used_by_two_models_is_prefixed_on_both():
    model, _ = _import(load_fixture("features_bsl.yml"))
    metrics = by_name(model["metrics"])
    assert stash_of(metrics["customers__n"]) == {"model": "customers", "measure_name": "n"}
    assert stash_of(metrics["orders__n"]) == {"model": "orders", "measure_name": "n"}
    # ... and a calculated measure's reference follows the rename.
    assert expr_of(metrics["avg_order_value"]) == "revenue / orders__n"


def test_a_calculated_measure_over_a_parked_measure_is_parked_too():
    text = ("m:\n  table: t\n  measures:\n    w: _.x.sum().over()\n    s: _.x.sum()\n"
            "  calculated_measures:\n    r: _.s / _.w\n    q: _.r * 2\n")
    model, caught = _import(text)
    assert [m["name"] for m in model["metrics"]] == ["s"]
    assert set(stash_of(model["datasets"][0])) == {"extra_measures",
                                                   "extra_calculated_measures"}
    assert len(caught) == 3


def test_a_many_join_is_a_relationship_from_the_joined_model():
    model, _ = _import(load_fixture("features_bsl.yml"))
    rel = by_name(model["relationships"])["orders_to_order_lines"]
    assert (rel["from"], rel["to"]) == ("order_lines", "orders")
    assert stash_of(rel) == {"type": "many", "declared_on": "orders"}


@pytest.mark.parametrize(
    ("join", "reason"),
    [
        ("{model: nowhere, type: one, left_on: a, right_on: b}", "not defined"),
        ("{model: m, type: cross}", "cross"),
        ("{model: m, type: one, how: inner, left_on: a, right_on: a}", "inner"),
        ("{model: m, type: one, left_on: a}", "right_on"),
        ("{model: m, type: one, left_on: [a, b], right_on: [a, b]}", "left_on"),
    ],
)
def test_an_unconvertible_join_is_parked(join, reason):
    text = f"m:\n  table: t\n  joins:\n    j: {join}\n"
    model, caught = _import(text)
    assert "relationships" not in model
    assert "j" in stash_of(model["datasets"][0])["extra_joins"]
    assert reason in caught[0]


def test_a_join_without_type_records_that_it_had_none():
    text = "m:\n  table: t\n  joins:\n    m: {model: m, left_on: a, right_on: b}\n"
    model, _ = _import(text)
    assert stash_of(model["relationships"][0]) == {"type": None}


def test_metadata_ossie_restores_ossie_attributes():
    text = """
m:
  table: t
  dimensions:
    d:
      expr: _.d
      metadata:
        unit: kg
        ossie:
          label: Dee
          datatype: Decimal
          ai_context: {synonyms: [dee]}
          custom_extensions: [{vendor_name: COMMON, data: '{}'}]
  measures:
    s:
      expr: _.d.sum()
      metadata:
        ossie:
          datatype: Decimal
          expression:
            dialects:
            - {dialect: SNOWFLAKE, expression: SUM(m.d)}
"""
    model, caught = _import(text)
    field = model["datasets"][0]["fields"][0]
    assert field["label"] == "Dee"
    assert field["datatype"] == "Decimal"
    assert field["ai_context"] == {"synonyms": ["dee"]}
    assert field["custom_extensions"][0]["vendor_name"] == "COMMON"
    assert stash_of(field) == {"metadata": {"unit": "kg"}}
    metric = model["metrics"][0]
    assert metric["expression"]["dialects"] == [
        {"dialect": "SNOWFLAKE", "expression": "SUM(m.d)"}]
    assert caught == []


def test_a_stale_stored_expression_loses_to_the_bsl_one():
    text = """
m:
  table: t
  measures:
    s:
      expr: _.e.sum()
      metadata:
        ossie:
          expression: {dialects: [{dialect: ANSI_SQL, expression: SUM(m.d)}]}
"""
    model, caught = _import(text)
    assert expr_of(model["metrics"][0]) == "SUM(m.e)"
    assert "changed since export" in caught[0]


def test_keys_bsl_ignores_are_dropped_with_a_warning():
    text = "m:\n  table: t\n  dimensions:\n    d: {expr: _.d, colour: red}\n"
    model, caught = _import(text)
    assert "colour" in caught[0]
    # Still the dict form, so export writes it back as one.
    assert stash_of(model["datasets"][0]["fields"][0]) == {"long_form": True}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- a\n- b\n", "mapping of models"),
        ("profile: x\n", "no models"),
        ("m: 3\n", "must be a mapping"),
        ("m:\n  table: t\n  dimension: {}\n", "unknown key"),
        ("m:\n  description: x\n", "table"),
        ("m:\n  table: t\n  dimensions: [a]\n", "must be a mapping"),
        ("m:\n  table: t\n  dimensions:\n    d: {description: x}\n", "expr"),
        ("m:\n  table: t\n  dimensions:\n    d: {expr: _.d, metadata: 3}\n", "metadata"),
        ("m: [\n", "Invalid YAML"),
    ],
)
def test_malformed_input_is_a_conversion_error(text, message):
    with pytest.raises(ConversionError, match=message):
        convert_bsl_to_ossie(text)
