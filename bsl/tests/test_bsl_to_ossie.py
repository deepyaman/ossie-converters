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


def test_features_warns_exactly_for_what_it_parks_or_cannot_carry():
    _, caught = _import(load_fixture("features_bsl.yml"), "features")
    assert sorted(m.split("]")[0] + "]" for m in caught) == [
        "[customers.address_city]",
        "[orders.joins.calendar]",
        "[orders.joins.shipments]",
        "[orders.revenue_share]",
        "[orders]",  # its model-level filter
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
        # A part that is not a plain name is quoted, so the source splits back.
        ('"a.b"', "t", '"a.b".t'),
        (None, "a.t", '"a.t"'),
        ('["my db", "s"]', '"my table"', '"my db".s."my table"'),
        (None, "'say \"hi\"'", '"say ""hi"""'),
        ("my-project", "t", "my-project.t"),
        (None, "select", "select"),
    ],
)
def test_a_part_that_needs_quoting_is_quoted_in_the_source(database, table, source):
    text = f"m:\n  table: {table}\n" + (f"  database: {database}\n" if database else "")
    model, caught = _import(text)
    ds = model["datasets"][0]
    assert ds["source"] == source
    assert stash_of(ds) == {} and caught == []
    assert _round_trips(text)


@pytest.mark.parametrize(
    ("database", "table", "source"),
    [
        ("[a]", "t", "a.t"),          # a one-element list and a string are not the same
        ("[]", "t", "t"),             # nor are an empty list and no database
        ("''", "t", ".t"),          # an empty part has no spelling
    ],
)
def test_a_source_that_cannot_be_split_back_keeps_database_and_table(database, table, source):
    text = f"m:\n  table: {table}\n" + (f"  database: {database}\n" if database else "")
    model, _ = _import(text)
    ds = model["datasets"][0]
    assert ds["source"] == source
    assert set(stash_of(ds)) == {"database", "table"}
    assert _round_trips(text)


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


def test_a_model_filter_is_kept_for_bsl_and_warned_about():
    """BSL computes every measure of the model over the filtered rows; Ossie has no
    dataset-level filter, so the imported metrics read every row."""
    text = """
orders:
  table: orders
  filter: _.status == 'active'
  dimensions: {status: _.status}
  measures: {revenue: _.amount.sum(), n: _.count()}
"""
    model, caught = _import(text)
    assert caught == [
        "[orders] filter `_.status == 'active'` has no Ossie form; kept in the stash for "
        "Boring Semantic Layer only, so in Ossie the dataset's rows and metrics are "
        "not restricted by it"]
    ds = model["datasets"][0]
    assert stash_of(ds) == {"filter": "_.status == 'active'"}
    assert expr_of(by_name(ds["metrics"])["n"]) == "COUNT(*)"
    assert _round_trips(text)


def test_a_plus_the_file_cannot_settle_is_warned_about():
    text = """
people:
  table: people
  dimensions:
    full_name: _.first + _.last
    label: _.first + ' ' + _.last
    age_next: _.age + 1
  measures:
    longest: (_.first + _.last).max()
    total: (_.a + _.b).sum()
"""
    model, caught = _import(text)
    assert sorted(caught) == [
        "[people.full_name] `first + last` is read as addition; over string columns "
        "Boring Semantic Layer concatenates, and a file does not say which these are",
        "[people.longest] `source.first + source.last` is read as addition; over "
        "string columns Boring Semantic Layer concatenates, and a file does not say "
        "which these are",
    ]
    fields = by_name(model["datasets"][0]["fields"])
    assert expr_of(fields["label"]) == "first || ' ' || last"
    assert _round_trips(text)


def test_an_aggregate_of_a_condition_counts_it_as_an_integer():
    text = """
flights:
  table: flights
  dimensions:
    late: _.delay > 15
  measures:
    n_late: (_.delay > 15).sum()
    share_late: (_.delay > 15).mean()
    n_late_too: _.late.sum()
"""
    model, caught = _import(text)
    assert caught == []
    metrics = by_name(model["datasets"][0]["metrics"])
    assert expr_of(metrics["n_late"]) == "SUM(CAST(source.delay > 15 AS INT))"
    assert expr_of(metrics["share_late"]) == "AVG(CAST(source.delay > 15 AS INT))"
    assert expr_of(metrics["n_late_too"]) == "SUM(CAST(late AS INT))"
    assert _round_trips(text)


# -- what a name means -----------------------------------------------------------
# BSL reads `_.name` as a table column when there is one, then (in a measure) as a
# measure, then as a dimension; test_bsl_loads_output.py pins that against BSL itself.

def _round_trips(text):
    from ossie_bsl import convert_ossie_to_bsl
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        back = convert_ossie_to_bsl(convert_bsl_to_ossie(text, model_name="m"))
    return parse(back) == parse(text)


DELAYS = """
flights:
  table: flights
  dimensions:
    carrier: _.carrier
    is_delayed: _.dep_delay > 15
    delay_hours: _.dep_delay / 60
    delay_bucket: _.delay_hours.floor() + 1
  measures:
    delayed_flights: _.is_delayed.sum()
    total_delay_hours: _.delay_hours.sum()
    carriers: _.carrier.nunique()
    longest: _.dep_delay.max()
"""


def test_a_measure_over_a_computed_dimension_names_the_field():
    model, caught = _import(DELAYS)
    assert caught == []
    metrics = by_name(model["datasets"][0]["metrics"])
    # The dimension is a condition, which Ibis sums as an integer.
    assert expr_of(metrics["delayed_flights"]) == "SUM(CAST(is_delayed AS INT))"
    assert expr_of(metrics["total_delay_hours"]) == "SUM(delay_hours)"
    # A pass-through dimension is the column; a name with no dimension is a column.
    assert expr_of(metrics["carriers"]) == "COUNT(DISTINCT carrier)"
    assert expr_of(metrics["longest"]) == "MAX(source.dep_delay)"
    assert _round_trips(DELAYS)


def test_a_dimension_over_a_computed_dimension_inlines_it():
    model, _ = _import(DELAYS)
    fields = by_name(model["datasets"][0]["fields"])
    # A field expression reads source columns only, so the dimension is spelled out.
    assert expr_of(fields["delay_bucket"]) == "FLOOR(dep_delay / 60) + 1"
    assert stash_of(fields["delay_bucket"]) == {"expr": "_.delay_hours.floor() + 1"}


def test_dimensions_resolve_in_any_order_and_through_a_chain():
    text = """
t:
  table: t
  dimensions:
    c: _.b - 1
    b: _.a * 2
    a: _.x - _.y
"""
    model, caught = _import(text)
    assert caught == []
    assert expr_of(by_name(model["datasets"][0]["fields"])["c"]) == "(x - y) * 2 - 1"
    assert _round_trips(text)


def test_a_dimension_that_reads_its_own_name_proves_the_column():
    text = """
orders:
  table: orders
  dimensions:
    amount: _.amount - _.discount
    twice: _.amount * 2
  measures:
    gross: _.amount.sum()
"""
    model, caught = _import(text, allow=[SHADOWED])
    assert caught == []
    ds = model["datasets"][0]
    # `_.amount` inside `amount` can only be the column, so the table has one, and
    # BSL reads a column before a dimension everywhere else in the model.
    assert expr_of(by_name(ds["fields"])["twice"]) == "amount * 2"
    assert expr_of(by_name(ds["metrics"])["gross"]) == "SUM(source.amount)"
    assert _round_trips(text)


def test_a_join_key_proves_the_column():
    text = """
dim:
  table: d
  dimensions:
    code: _.other.upper()
    label: _.code.lower()
  measures:
    n: _.code.nunique()
fact:
  table: f
  joins:
    dim: {model: dim, type: one, left_on: code, right_on: code}
"""
    model, _ = _import(text, allow=[SHADOWED])
    dim = by_name(model["datasets"])["dim"]
    # A join key is always a table column, so `d` has a column `code`.
    assert expr_of(by_name(dim["fields"])["label"]) == "LOWER(code)"
    assert expr_of(by_name(dim["metrics"])["n"]) == "COUNT(DISTINCT source.code)"
    assert _round_trips(text)


def test_dimensions_that_name_each_other_are_parked():
    model, caught = _import(
        "t:\n  table: t\n  dimensions:\n    p: _.q + 1\n    q: _.p + 1\n    r: _.x\n")
    assert sorted(m.split("]")[0] for m in caught) == ["[t.p", "[t.q"]
    assert any("name each other" in m for m in caught)
    ds = model["datasets"][0]
    assert [f["name"] for f in ds["fields"]] == ["r"]
    assert stash_of(ds)["extra_dimensions"] == {"p": "_.q + 1", "q": "_.p + 1"}


def test_an_entry_over_an_untranslated_dimension_is_parked_too():
    text = """
t:
  table: t
  dimensions:
    odd: _.s.re_search('x')
    odder: _.odd.ifelse(1, 0)
  measures:
    n_odd: _.odd.sum()
"""
    model, caught = _import(text)
    reasons = {m.split("]")[0][1:]: m for m in caught}
    assert set(reasons) == {"t.odd", "t.odder", "t.n_odd"}
    for name in ("t.odder", "t.n_odd"):
        assert "it names the dimension `odd`, which was not translated" in reasons[name]
    stash = stash_of(model["datasets"][0])
    assert set(stash["extra_dimensions"]) == {"odd", "odder"}
    assert stash["extra_measures"] == {"n_odd": "_.odd.sum()"}
    assert _round_trips(text)


MEASURES_OVER_MEASURES = """
orders:
  table: orders
  dimensions:
    status: _.status
  measures:
    average: _.revenue / _.n
    revenue: _.amount.sum()
    n: _.count()
    padded: _.average + 1
"""


def test_a_measure_over_other_measures_inlines_them():
    model, caught = _import(MEASURES_OVER_MEASURES)
    assert caught == []
    metrics = by_name(model["datasets"][0]["metrics"])
    assert expr_of(metrics["average"]) == "SUM(source.amount) / COUNT(*)"
    assert expr_of(metrics["padded"]) == "SUM(source.amount) / COUNT(*) + 1"
    assert stash_of(metrics["average"]) == {"derived": True, "expr": "_.revenue / _.n"}
    # It goes back under `measures`, where it was, not under `calculated_measures`.
    assert _round_trips(MEASURES_OVER_MEASURES)


@pytest.mark.parametrize(
    ("expr", "reason"),
    [
        # BSL fails on each of these at query time.
        ("_.revenue / _.count()", "_.count() inside"),
        ("_.revenue / _.amount.sum()", "`amount` is not a measure"),
        ("_.revenue.sum()", ".sum() inside"),
        ("_.revenue * _.status", "`status` is not a measure"),
    ],
)
def test_a_measure_that_mixes_a_measure_with_anything_else_is_parked(expr, reason):
    text = MEASURES_OVER_MEASURES.replace("_.average + 1", expr)
    model, caught = _import(text)
    assert len(caught) == 1
    assert "it names the measure `revenue`" in caught[0] and reason in caught[0]
    assert stash_of(model["datasets"][0])["extra_measures"] == {"padded": expr}


def test_a_measure_cannot_name_a_calculated_measure():
    text = """
t:
  table: t
  measures:
    total: _.amount.sum()
    more: _.half + 1
  calculated_measures:
    half: _.total / 2
"""
    model, _ = _import(text)
    # BSL looks for a column `half`, and so does the metric.
    assert expr_of(by_name(model["datasets"][0]["metrics"])["more"]) == "source.half + 1"


def test_a_measure_that_reads_its_own_name_proves_the_column():
    text = """
t:
  table: t
  measures:
    amount: _.amount.sum()
    twice: _.amount.max() * 2
"""
    model, caught = _import(text)
    assert caught == []
    assert expr_of(by_name(model["datasets"][0]["metrics"])["twice"]) == (
        "MAX(source.amount) * 2")


def test_a_name_that_is_both_a_dimension_and_a_measure_is_not_guessed():
    text = """
t:
  table: t
  dimensions:
    net: _.amount - _.discount
  measures:
    net: _.amount.sum()
    twice: _.net * 2
"""
    model, caught = _import(text)
    assert any("[t.twice]" in m and "both a dimension and a measure" in m for m in caught)
    assert set(stash_of(model["datasets"][0])["extra_measures"]) == {"net", "twice"}


def test_a_stored_expression_says_what_a_name_means():
    """Export stores the Ossie expression whenever import would read the BSL text
    differently, and import then resolves no name at all."""
    from ossie_bsl import convert_ossie_to_bsl
    ossie = """
version: 0.3.0.dev0
name: m
datasets:
- name: t
  source: t
  fields:
  - {name: a, expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: b + 1}]}}
  - {name: b, expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: a + 1}]}}
  - {name: c, expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: c2 * 2}]}}
  metrics:
  - {name: n, expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: COUNT(*)}]}}
  - {name: raw_c, expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: SUM(source.c)}]}}
  - {name: spread, expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: STDDEV(source.n)}]}}
"""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        bsl = convert_ossie_to_bsl(ossie)
    assert caught == []
    out = parse(bsl)["t"]
    # The columns `a`, `b`, `c` and `n` are hidden behind a dimension or a measure
    # of the same name, which BSL resolves and a file cannot show.
    assert out["dimensions"]["a"]["expr"] == "_.b + 1"
    assert out["measures"]["raw_c"]["expr"] == "_.c.sum()"
    assert out["measures"]["spread"]["expr"] == "_.n.std()"
    model, caught = _import(bsl, allow=[SHADOWED])
    assert caught == []
    assert model == parse(ossie)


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


def test_stashed_values_are_json_representable_and_keep_their_type():
    """`nonportable_extensions` data must be JSON: the validator rejects a date or a
    non-finite float, both of which YAML can hold in BSL's free-form metadata. They
    are stored under a tag that names the type, and come back as what they were."""
    import datetime
    import json
    import math

    from ossie_bsl import convert_ossie_to_bsl

    text = ("m:\n  table: t\n  dimensions:\n    d:\n      expr: _.d\n"
            "      metadata: {since: 2024-01-31, at: 2024-01-31 09:30:00, ratio: .nan,\n"
            "                 cap: .inf, floor: -.inf, steps: [2024-02-01, 1.5]}\n")
    model, _ = _import(text)
    stash = stash_of(model["datasets"][0]["fields"][0])
    json.dumps(stash, allow_nan=False)
    assert stash["metadata"]["since"] == {"__ossie_bsl__": "date", "v": "2024-01-31"}
    assert stash["metadata"]["ratio"] == {"__ossie_bsl__": "float", "v": "nan"}

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        back = convert_ossie_to_bsl(convert_bsl_to_ossie(text, model_name="m"))
    assert "since: 2024-01-31\n" in back and "ratio: .nan\n" in back
    metadata = parse(back)["m"]["dimensions"]["d"]["metadata"]
    assert metadata["since"] == datetime.date(2024, 1, 31)
    assert metadata["at"] == datetime.datetime(2024, 1, 31, 9, 30)
    assert math.isnan(metadata["ratio"])
    assert (metadata["cap"], metadata["floor"]) == (math.inf, -math.inf)
    assert metadata["steps"] == [datetime.date(2024, 2, 1), 1.5]


def test_a_malformed_typed_stash_value_is_a_conversion_error():
    from ossie_bsl import convert_ossie_to_bsl

    def export(value):
        return convert_ossie_to_bsl(
            "version: 0.3.0.dev0\nname: m\ndatasets:\n- name: t\n  source: t\n"
            "  fields:\n  - name: d\n    expression: {sql: d}\n"
            "    nonportable_extensions:\n    - vendor_name: BORING_SEMANTIC_LAYER\n"
            f"      data: {{_v: 1, metadata: {{k: {value}}}}}\n")

    with pytest.raises(ConversionError, match="malformed date: 'soon'"):
        export("{__ossie_bsl__: date, v: soon}")
    with pytest.raises(ConversionError, match="malformed float"):
        export("{__ossie_bsl__: float, v: big}")
    # A mapping that only resembles a tag is the user's own metadata.
    out = parse(export("{__ossie_bsl__: colour, v: red}"))
    assert out["t"]["dimensions"]["d"]["metadata"]["k"] == {
        "__ossie_bsl__": "colour", "v": "red"}
