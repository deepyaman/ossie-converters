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
from _util import by_name, expr_of, load_fixture, parse, stash_of

from ossie_bsl import ConversionError, convert_bsl_to_ossie


# The validator's note that a field expression names a column another field's name
# hides: true of a BSL model whose dimension is named after a column it does not read.
SHADOWED = "is the source column, not the field"


def _import(text, name="m", allow=()):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = convert_bsl_to_ossie(text, model_name=name)
    assert_ossie_is_valid(out, name, allow)
    return parse(out), [str(w.message) for w in caught]


@pytest.mark.parametrize("stem", ["flights", "features"])
def test_golden_import(stem):
    model, _ = _import(load_fixture(f"{stem}_bsl.yml"), stem)
    assert model == parse(load_fixture(f"{stem}_ossie.yaml"))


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
    # A model's measures are its dataset's own metrics. `distance` is a dimension
    # that passes the column through, so the metric names the field; `dep_delay` is
    # only a column of the table.
    assert "metrics" not in model
    metrics = by_name(flights["metrics"])
    assert expr_of(metrics["total_distance"]) == "SUM(distance)"
    assert expr_of(metrics["mean_dep_delay"]) == "AVG(source.dep_delay)"
    assert expr_of(metrics["flight_count"]) == "COUNT(*)"
    assert stash_of(metrics["flight_count"]) == {}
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


def test_a_single_entity_becomes_the_primary_key():
    model, _ = _import(load_fixture("features_bsl.yml"))
    orders = by_name(model["datasets"])["orders"]
    assert orders["primary_key"] == ["order_id"]
    assert stash_of(by_name(orders["fields"])["order_id"]) == {}


def test_a_primary_key_names_the_field_not_its_column():
    text = "m:\n  table: t\n  dimensions:\n    a: {expr: _.key.upper(), is_entity: true}\n"
    model, _ = _import(text)
    ds = model["datasets"][0]
    assert ds["primary_key"] == ["a"]
    assert stash_of(ds["fields"][0]) == {}


def test_several_entities_stay_on_their_fields():
    text = ("m:\n  table: t\n  dimensions:\n"
            "    a: {expr: _.a, is_entity: true}\n    b: {expr: _.b, is_entity: true}\n")
    model, _ = _import(text)
    ds = model["datasets"][0]
    assert "primary_key" not in ds
    assert [stash_of(f) for f in ds["fields"]] == [{"is_entity": True}] * 2


@pytest.mark.parametrize(
    ("join_type", "one_side"),
    [("one", "dim"), ("many", "fact")],
)
def test_an_entity_a_join_does_not_reach_is_not_a_primary_key(join_type, one_side):
    # The validator expects the one side of a relationship to be joined on a key,
    # so a key the join bypasses is not declared; the flag stays in the stash.
    text = f"""
dim:
  table: d
  dimensions:
    id: {{expr: _.id, is_entity: true}}
    code: _.code
fact:
  table: f
  dimensions:
    id: {{expr: _.id, is_entity: true}}
    code: _.code
  joins:
    dim: {{model: dim, type: {join_type}, left_on: code, right_on: code}}
"""
    model, _ = _import(text)
    for name, ds in by_name(model["datasets"]).items():
        if name == one_side:
            assert "primary_key" not in ds
            assert stash_of(ds["fields"][0]) == {"is_entity": True}
        else:
            assert ds["primary_key"] == ["id"]


def test_non_canonical_text_is_kept_verbatim():
    model, _ = _import(load_fixture("features_bsl.yml"))
    orders = by_name(model["datasets"])["orders"]
    big = by_name(orders["fields"])["big_order"]
    assert expr_of(big) == "amount > 100 AND status = 'paid'"
    assert stash_of(big)["expr"] == "(_.amount>100)&(_.status=='paid')"


def test_a_measure_name_used_by_two_models_needs_no_prefix():
    model, _ = _import(load_fixture("features_bsl.yml"))
    ds = by_name(model["datasets"])
    for name in ("customers", "orders"):
        n = by_name(ds[name]["metrics"])["n"]
        assert expr_of(n) == "COUNT(*)"
    assert "metrics" not in model


def test_a_calculated_measure_inlines_the_measures_it_names():
    model, _ = _import(load_fixture("features_bsl.yml"))
    metrics = by_name(by_name(model["datasets"])["orders"]["metrics"])
    # An Ossie metric cannot refer to another, so the references are replaced by
    # the measures' own SQL and the BSL text is kept for export.
    assert expr_of(metrics["avg_order_value"]) == "SUM(source.amount) / COUNT(*)"
    assert stash_of(metrics["avg_order_value"]) == {
        "calculated": True, "expr": "_.revenue / _.n"}


def test_calculated_measures_resolve_in_any_order():
    text = ("m:\n  table: t\n  measures:\n    s: _.x.sum()\n"
            "  calculated_measures:\n    q: _.r * 2\n    r: _.s / 3\n")
    model, caught = _import(text)
    metrics = by_name(model["datasets"][0]["metrics"])
    assert expr_of(metrics["q"]) == "SUM(source.x) / 3 * 2"
    assert caught == []


def test_a_measure_named_like_a_dimension_is_parked():
    # A dataset's fields and metrics share one namespace.
    text = ("m:\n  table: t\n  dimensions:\n    amount: _.amount\n"
            "  measures:\n    amount: _.amount.sum()\n")
    model, caught = _import(text)
    ds = model["datasets"][0]
    assert "metrics" not in ds
    assert stash_of(ds) == {"extra_measures": {"amount": "_.amount.sum()"}}
    assert "already used by a dimension" in caught[0]


def test_a_calculated_measure_over_a_parked_measure_is_parked_too():
    text = ("m:\n  table: t\n  measures:\n    w: _.x.sum().over()\n    s: _.x.sum()\n"
            "  calculated_measures:\n    r: _.s / _.w\n    q: _.r * 2\n")
    model, caught = _import(text)
    assert [m["name"] for m in model["datasets"][0]["metrics"]] == ["s"]
    assert set(stash_of(model["datasets"][0])) == {"extra_measures",
                                                   "extra_calculated_measures"}
    assert len(caught) == 3


def test_a_many_join_is_a_one_to_many_relationship():
    model, _ = _import(load_fixture("features_bsl.yml"))
    rels = by_name(model["relationships"])
    many = rels["orders_to_order_lines"]
    assert (many["from"], many["to"]) == ("orders", "order_lines")
    assert many["cardinality"] == "OneToMany"
    assert stash_of(many) == {}
    # `type: one` is ManyToOne, the default, which is left unwritten.
    assert "cardinality" not in rels["buyer"]


def test_a_join_key_no_dimension_exposes_becomes_a_column_only_field():
    model, _ = _import(load_fixture("features_bsl.yml"))
    ds = by_name(model["datasets"])
    rel = by_name(model["relationships"])["orders_to_stores"]
    assert (rel["from_columns"], rel["to_columns"]) == (["store_key"], ["id"])
    for dataset, name in (("orders", "store_key"), ("stores", "id")):
        field = by_name(ds[dataset]["fields"])[name]
        assert expr_of(field) == name
        assert stash_of(field) == {"column_only": True}


def test_a_join_key_reuses_the_dimension_that_passes_the_column_through():
    text = """
dim:
  table: d
  dimensions:
    label: _.code.upper()
    dim_code: _.code
    code: _.other
fact:
  table: f
  joins:
    dim: {model: dim, type: one, left_on: code, right_on: code}
"""
    model, _ = _import(text, allow=[SHADOWED])
    rel = model["relationships"][0]
    # `dim.code` is a dimension over another column, so the key is `dim_code`; the
    # column-only field on `fact` is free to take the column's name.
    assert (rel["from_columns"], rel["to_columns"]) == (["code"], ["dim_code"])
    assert [f["name"] for f in by_name(model["datasets"])["dim"]["fields"]] == [
        "label", "dim_code", "code"]


def test_a_column_only_field_avoids_the_names_already_taken():
    text = """
dim:
  table: d
  dimensions:
    code: _.other
  measures:
    code_2: _.count()
fact:
  table: f
  joins:
    dim: {model: dim, type: one, left_on: k, right_on: code}
"""
    model, _ = _import(text, allow=[SHADOWED])
    assert model["relationships"][0]["to_columns"] == ["code_3"]
    field = by_name(model["datasets"])["dim"]["fields"][-1]
    assert (field["name"], expr_of(field)) == ("code_3", "code")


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
          display_name: The D
          extended_metadata: {hidden: true}
          nonportable_extensions: [{vendor_name: COMMON, data: {}}]
  measures:
    s:
      expr: _.d.sum()
      metadata:
        ossie:
          datatype: Decimal
          extended_metadata: {desired_direction: lower_is_better}
          expression:
            sql: SUM(d)
            nonportable_dialects:
            - {dialect: SNOWFLAKE, expression: SUM(d)}
"""
    model, caught = _import(text)
    field = model["datasets"][0]["fields"][0]
    assert field["label"] == "Dee"
    assert field["datatype"] == "Decimal"
    assert field["ai_context"] == {"synonyms": ["dee"]}
    assert field["display_name"] == "The D"
    assert field["extended_metadata"] == {"hidden": True}
    assert field["nonportable_extensions"][0]["vendor_name"] == "COMMON"
    assert stash_of(field) == {"metadata": {"unit": "kg"}}
    metric = model["datasets"][0]["metrics"][0]
    assert metric["extended_metadata"] == {"desired_direction": "lower_is_better"}
    assert metric["expression"]["nonportable_dialects"] == [
        {"dialect": "SNOWFLAKE", "expression": "SUM(d)"}]
    assert caught == []


def test_a_measure_export_wrote_from_a_model_scoped_metric_returns_to_the_model():
    text = """
m:
  table: t
  dimensions:
    d: _.d
  measures:
    s:
      expr: _.d.sum()
      metadata: {ossie: {scope: model, expression: {sql: SUM(m.d)}}}
    n: _.count()
  calculated_measures:
    r:
      expr: _.s / _.n
      metadata: {ossie: {scope: model, expression: {sql: AGG(m.n) / 2}}}
    kept:
      expr: _.n / 2
      metadata: {ossie: {scope: model, expression: {sql: AGG(m.n) / 2}}}
"""
    model, caught = _import(text)
    assert [(m["name"], expr_of(m, None)) for m in model["metrics"]] == [
        ("s", "SUM(m.d)"), ("kept", "AGG(m.n) / 2")]
    assert all(stash_of(m) == {} for m in model["metrics"])
    # `r` was edited since export, so it is the dataset's own metric again.
    local = by_name(model["datasets"][0]["metrics"])
    assert set(local) == {"n", "r"}
    assert expr_of(local["r"]) == "SUM(d) / COUNT(*)"
    assert len(caught) == 1 and "[m.r] expression changed since export" in caught[0]


def test_a_stale_stored_expression_loses_to_the_bsl_one():
    text = """
m:
  table: t
  measures:
    s:
      expr: _.e.sum()
      metadata:
        ossie:
          expression: {sql: SUM(source.d)}
"""
    model, caught = _import(text)
    assert expr_of(model["datasets"][0]["metrics"][0]) == "SUM(source.e)"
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


def test_stashed_values_are_json_representable():
    # `nonportable_extensions` data must be JSON: the validator rejects a date or a
    # non-finite float, both of which YAML can hold in BSL's free-form metadata.
    text = ("m:\n  table: t\n  dimensions:\n    d:\n      expr: _.d\n"
            "      metadata: {since: 2024-01-31, ratio: .nan, cap: .inf}\n")
    model, _ = _import(text)
    assert stash_of(model["datasets"][0]["fields"][0]) == {
        "metadata": {"since": "2024-01-31", "ratio": ".nan", "cap": ".inf"}}
