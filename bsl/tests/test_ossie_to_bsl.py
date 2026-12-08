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
from _ossie_gate import assert_ossie_is_valid
from _util import TPCDS, load_fixture, parse

from ossie_bsl import ConversionError, convert_ossie_to_bsl
from ossie_bsl._common import dump_yaml

VERSION = "0.3.0.dev0"
BSL = "BORING_SEMANTIC_LAYER"


def _export(model):
    text = model if isinstance(model, str) else dump_yaml(model)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        out = convert_ossie_to_bsl(text)
    return parse(out), [str(w.message) for w in caught]


def _field(name, sql=None, dialect=None, **extra):
    """A field (or metric) whose expression is the portable top-level `sql`, as this
    converter's import writes it, or one `nonportable_dialects` entry for `dialect`.
    The SQL defaults to the column of the same name."""
    sql = name if sql is None else sql
    expression = ({"sql": sql} if dialect is None else
                  {"nonportable_dialects": [{"dialect": dialect, "expression": sql}]})
    return {"name": name, "expression": expression, **extra}


def _metric(name, sql, **extra):
    return _field(name, sql, **extra)


def _ansi(sql):
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}


def _stashed(**data):
    return [{"vendor_name": BSL, "data": {"_v": 1, **data}}]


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
    out, _ = _export(TPCDS.read_text(encoding="utf-8"))
    assert out == parse(load_fixture("tpcds_bsl.yml"))


def test_tpcds_export_warns_exactly_for_what_bsl_cannot_hold():
    _, caught = _export(TPCDS.read_text(encoding="utf-8"))
    scopes = [m.split("] ")[0] + "]" for m in caught]
    assert sorted(m for m in caught if "metric" in m.split("]")[0]) == sorted([
        "[metric 'customer_lifetime_value'] reads several datasets "
        "(customer, store_sales); a Boring Semantic Layer measure reads one model; dropped",
        "[metric 'store_productivity'] reads several datasets "
        "(store, store_sales); a Boring Semantic Layer measure reads one model; dropped",
        "[metric 'cumulative_sales'] window function has no Boring Semantic Layer "
        "measure; dropped",
        "[metric 'brand_rank_in_store'] window function has no Boring Semantic Layer "
        "measure; dropped",
        "[metric 'monthly_sales_change'] window function has no Boring Semantic Layer "
        "measure; dropped",
    ])
    assert "[dataset 'store_sales'] composite primary_key ['ss_item_sk', " \
           "'ss_ticket_number'] dropped (is_entity marks one dimension)" in caught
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


@pytest.mark.parametrize(
    ("source", "database", "table", "reimported"),
    [
        # Quotes delimit a part; they are not part of the name BSL passes on.
        ('"DB"."My Schema"."Orders"', ["DB", "My Schema"], "Orders",
         'DB."My Schema".Orders'),
        ('"my db"."sch.ema".tbl', ["my db", "sch.ema"], "tbl", None),
        ('"a ""quoted"" name"', None, 'a "quoted" name', None),
        ("`proj`.`data set`.t", ["proj", "data set"], "t", 'proj."data set".t'),
        ("my-project.web.sessions", ["my-project", "web"], "sessions", None),
        # A keyword is a legal part of a dotted name.
        ("with.t", "with", "t", None),
        ("select", None, "select", None),
    ],
)
def test_a_source_is_split_as_a_dotted_identifier(source, database, table, reimported):
    out, caught = _export(_model([_ds("m", source=source)]))
    assert out["m"].get("database") == database
    assert out["m"]["table"] == table
    if reimported is None:
        assert caught == []
    else:
        assert caught == [
            f"[dataset 'm'] source {source} is written to Boring Semantic Layer without "
            f"its quoting, which a model has no slot for; import reads it back as "
            f"{reimported}"]


@pytest.mark.parametrize("source", ["read_csv('x.csv')", "TABLE(fn())", "a..b", "a.b.",
                                    "a b.c", '"unterminated', '""'])
def test_a_source_that_is_not_a_table_name_is_an_error(source):
    with pytest.raises(ConversionError, match="not a dotted table name"):
        _export(_model([_ds("m", source=source)]))


def test_a_values_source_is_an_error():
    with pytest.raises(ConversionError, match="query"):
        _export(_model([_ds("m", source="VALUES (1)")]))


def test_a_stashed_table_is_replayed_only_while_the_source_is_what_import_wrote():
    stash = _stashed(database=["dev"], table="orders_old")
    kept, caught = _export(_model([_ds("orders", source="dev.orders_old",
                                       nonportable_extensions=stash)]))
    assert kept["orders"] == {"table": "orders_old", "database": ["dev"]}
    assert caught == []
    edited, caught = _export(_model([_ds("orders", source="prod.sales.orders_v2",
                                         nonportable_extensions=stash)]))
    assert edited["orders"] == {"table": "orders_v2", "database": ["prod", "sales"]}
    assert caught == [
        "[dataset 'orders'] source has changed since import; the stashed database and "
        "table (['dev'], 'orders_old') no longer describe it and are dropped"]


def test_a_primary_key_added_later_wins_over_a_stashed_is_entity():
    field = _field("id", nonportable_extensions=_stashed(is_entity=False))
    out, caught = _export(_model([_ds("m", field, primary_key=["id"])]))
    assert out["m"]["dimensions"]["id"] == {"expr": "_.id", "is_entity": True}
    assert caught == ["[m.id] the stashed is_entity: False is dropped; the field is "
                      "the dataset's primary key"]


def test_a_column_only_field_that_gained_attributes_is_a_dimension():
    """Import marks a join key no dimension exposes `column_only`, so export does not
    invent a dimension. Once someone describes or types it, it is a field like any
    other."""
    bare = _field("cid", nonportable_extensions=_stashed(column_only=True))
    out, _ = _export(_model([_ds("m", bare, _field("x"))]))
    assert set(out["m"]["dimensions"]) == {"x"}
    for extra in ({"description": "the customer"}, {"datatype": "Integer"},
                  {"label": "Customer"}, {"ai_context": "join key"}):
        edited = _field("cid", nonportable_extensions=_stashed(column_only=True), **extra)
        out, caught = _export(_model([_ds("m", edited, _field("x"))]))
        assert set(out["m"]["dimensions"]) == {"cid", "x"}, extra
        assert caught == []


def test_join_targets_precede_the_models_that_join_them():
    model = _model(
        [_ds("a", _field("b_id")), _ds("b", _field("b_id"), _field("c_id")),
         _ds("c", _field("id"))],
        [_rel("a_to_b", "a", "b", ["b_id"], ["b_id"]),
         _rel("b_to_c", "b", "c", ["c_id"], ["id"])])
    out, _ = _export(model)
    assert list(out) == ["c", "b", "a"]


def test_a_relationship_cycle_is_an_error():
    model = _model([_ds("a", _field("x"), _field("y")),
                    _ds("b", _field("x"), _field("y"))],
                   [_rel("ab", "a", "b", ["x"], ["x"]), _rel("ba", "b", "a", ["y"], ["y"])])
    with pytest.raises(ConversionError, match="cycle"):
        _export(model)


def test_a_dataset_named_profile_is_an_error():
    with pytest.raises(ConversionError, match="profile"):
        _export(_model([_ds("profile")]))


def test_a_single_field_primary_key_marks_its_dimension_as_entity():
    out, caught = _export(_model([_ds("m", _field("id", "m.key"), _field("x"),
                                      primary_key=["id"])]))
    # The key names the field, whatever column it reads.
    assert out["m"]["dimensions"]["id"] == {
        "expr": "_.key", "is_entity": True,
        "metadata": {"ossie": {"expression": _field("id", "m.key")["expression"]}}}
    assert caught == []


def test_a_primary_key_without_a_matching_field_is_dropped_with_a_warning():
    out, caught = _export(_model([_ds("m", _field("x"), primary_key=["id"])]))
    assert "names no field" in caught[0]


def test_a_column_only_field_is_not_a_dimension():
    key = _field("cid", nonportable_extensions=_stashed(column_only=True))
    out, caught = _export(_model([_ds("o", _field("x"), key), _ds("c", _field("id"))],
                                 [_rel("o_to_c", "o", "c", ["cid"], ["id"])]))
    assert out["o"]["dimensions"] == {"x": "_.x"}
    assert out["o"]["joins"]["c"]["left_on"] == "cid"
    assert caught == []


# -- fields --------------------------------------------------------------------

def test_ossie_only_field_attributes_travel_in_metadata_ossie():
    field = _field("d", label="Dee", display_name="The D", datatype="Decimal",
                   ai_context={"synonyms": ["dee"]},
                   extended_metadata={"hidden": True, "group_labels": ["Things"]},
                   nonportable_extensions=[{"vendor_name": "COMMON", "data": {"a": 1}}])
    out, caught = _export(_model([_ds("m", field)]))
    assert out["m"]["dimensions"]["d"] == {
        "expr": "_.d",
        "metadata": {"ossie": {"label": "Dee", "display_name": "The D",
                               "datatype": "Decimal",
                               "ai_context": {"synonyms": ["dee"]},
                               "extended_metadata": {"hidden": True,
                                                     "group_labels": ["Things"]},
                               "nonportable_extensions": [{"vendor_name": "COMMON",
                                                           "data": {"a": 1}}]}}}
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


def test_a_nonportable_dialect_is_translated_and_kept_verbatim():
    out, _ = _export(_model([_ds("m", _field(
        "w", "DATE_TRUNC('week', ts)", dialect="SNOWFLAKE"))]))
    entry = out["m"]["dimensions"]["w"]
    assert entry["expr"] == "_.ts.truncate('W')"
    assert entry["metadata"]["ossie"]["expression"] == {"nonportable_dialects": [
        {"dialect": "SNOWFLAKE", "expression": "DATE_TRUNC('week', ts)"}]}


def test_the_portable_sql_wins_over_the_nonportable_dialects():
    field = _field("e", "LOWER(email)", dialect=None)
    field["expression"]["nonportable_dialects"] = [
        {"dialect": "OSSIE_SQL_2026", "expression": "UPPER(email)"},
        {"dialect": "SNOWFLAKE", "expression": "LOWER(email)::VARCHAR"}]
    out, _ = _export(_model([_ds("m", field)]))
    entry = out["m"]["dimensions"]["e"]
    assert entry["expr"] == "_.email.lower()"
    # The other dialects have no BSL slot, so the whole expression travels.
    assert entry["metadata"]["ossie"]["expression"] == field["expression"]


def test_a_canonical_portable_expression_needs_no_verbatim_copy():
    """A document that uses only the top-level `sql` is what import writes, so nothing
    rides along: `id: _.id`, not `id: {expr: _.id, metadata: {ossie: ...}}`."""
    out, _ = _export(_model([_ds("m", _field("e", "LOWER(email)"), _field("id"))]))
    assert out["m"]["dimensions"] == {"e": "_.email.lower()", "id": "_.id"}


def test_a_dialect_entry_is_kept_so_import_can_write_it_back():
    # Import writes the portable `sql`; an ANSI_SQL entry is a different claim.
    out, _ = _export(_model([_ds("m", _field("e", "LOWER(email)", dialect="ANSI_SQL"))]))
    assert out["m"]["dimensions"]["e"] == {
        "expr": "_.email.lower()",
        "metadata": {"ossie": {"expression": _ansi("LOWER(email)")}}}


@pytest.mark.parametrize(
    ("sql", "dialect", "reason"),
    [("x", "MDX", "no SQL dialect"), ("ROW_NUMBER() OVER (ORDER BY x)", "ANSI_SQL", "OVER"),
     ("other.x", None, "another dataset")],
)
def test_an_untranslatable_field_is_dropped_with_a_warning(sql, dialect, reason):
    out, caught = _export(_model([_ds("m", _field("d", sql, dialect=dialect))]))
    assert "dimensions" not in out["m"]
    assert reason in caught[0]


def test_a_stashed_expression_that_no_longer_matches_is_ignored():
    field = _field("d", "a + 2", nonportable_extensions=_stashed(expr="_.a + 1"))
    out, _ = _export(_model([_ds("m", field)]))
    assert out["m"]["dimensions"]["d"] == "_.a + 2"


@pytest.mark.parametrize("data", ['{"_v": 1}', ["a"], None])
def test_a_stash_that_is_not_an_object_is_an_error(data):
    field = _field("d", nonportable_extensions=[{"vendor_name": BSL, "data": data}])
    with pytest.raises(ConversionError, match="data must be an object"):
        _export(_model([_ds("m", field)]))


# -- metrics -------------------------------------------------------------------

def _orders(*metrics, **extra):
    return _ds("orders", _field("order_id", "id"), _field("amount"),
               _field("net", "amount - discount"), metrics=list(metrics), **extra)


def test_a_dataset_scoped_metric_is_a_measure_on_its_model():
    out, caught = _export(_model([_orders(
        _metric("revenue", "SUM(amount)"),
        _metric("orders_placed", "COUNT(DISTINCT order_id)"),
        _metric("net_revenue", "SUM(net)"),
        _metric("discounts", "SUM(source.discount)"),
        _metric("n", "COUNT(*)"))]))
    # `amount` passes its column through and `source.discount` is a column, so both
    # read back as written. A renamed or computed field is replaced by what it
    # reads, which is not how import would write it, so the original travels.
    assert out["orders"]["measures"] == {
        "revenue": "_.amount.sum()",
        "orders_placed": {"expr": "_.id.nunique()", "metadata": {"ossie": {
            "expression": {"sql": "COUNT(DISTINCT order_id)"}}}},
        "net_revenue": {"expr": "(_.amount - _.discount).sum()", "metadata": {"ossie": {
            "expression": {"sql": "SUM(net)"}}}},
        "discounts": "_.discount.sum()",
        "n": "_.count()",
    }
    assert caught == []


def test_two_datasets_can_each_have_a_metric_of_one_name():
    out, caught = _export(_model([
        _ds("a", metrics=[_metric("n", "COUNT(*)")]),
        _ds("b", metrics=[_metric("n", "COUNT(*)")])]))
    assert out["a"]["measures"] == out["b"]["measures"] == {"n": "_.count()"}
    assert caught == []


def test_ossie_only_metric_attributes_travel_in_metadata_ossie():
    metric = _metric("revenue", "SUM(amount)", display_name="Revenue",
                     datatype="Decimal",
                     extended_metadata={"desired_direction": "higher_is_better"})
    out, caught = _export(_model([_orders(metric)]))
    assert out["orders"]["measures"]["revenue"] == {
        "expr": "_.amount.sum()",
        "metadata": {"ossie": {"display_name": "Revenue", "datatype": "Decimal",
                               "extended_metadata": {
                                   "desired_direction": "higher_is_better"}}}}
    assert caught == []


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SUM(discount)", "'discount' is not a declared field"),
        ("SUM(customers.amount)", "neither a declared field nor source.column"),
        ("AGG(source.revenue)", "AGG(...) evaluates a measure defined elsewhere"),
        ("SUM(amount) OVER (ORDER BY order_id)", "window function"),
    ],
)
def test_a_dataset_scoped_metric_bsl_cannot_hold_is_dropped(sql, reason):
    out, caught = _export(_model([_orders(_metric("m", sql))]))
    assert "measures" not in out["orders"]
    assert caught[0].startswith("[orders.m] ") and reason in caught[0]


def test_a_stashed_calculated_measure_is_replayed_while_it_still_means_the_metric():
    calc = _metric("aov", "SUM(amount) / COUNT(*)",
                   nonportable_extensions=_stashed(calculated=True, expr="_.revenue / _.n"))
    twice = _metric("aov2", "SUM(amount) / COUNT(*) * 2",
                    nonportable_extensions=_stashed(calculated=True, expr="_.aov * 2"))
    # Declared before the measures they name, and each other.
    out, caught = _export(_model([_orders(
        twice, calc, _metric("revenue", "SUM(amount)"), _metric("n", "COUNT(*)"))]))
    assert out["orders"]["calculated_measures"] == {
        "aov": "_.revenue / _.n", "aov2": "_.aov * 2"}
    assert caught == []
    # Once `revenue` means something else, the calculated text no longer gives the
    # metric's SQL, and the metric is written out as a measure of its own.
    out, _ = _export(_model([_orders(
        calc, _metric("revenue", "SUM(net)"), _metric("n", "COUNT(*)"))]))
    assert "calculated_measures" not in out["orders"]
    assert out["orders"]["measures"]["aov"] == "_.amount.sum() / _.count()"


def test_a_model_scoped_metric_over_one_dataset_is_a_measure_marked_as_such():
    out, caught = _export(_model(
        [_ds("a", _field("x")), _ds("b", _field("x"), _field("y"))],
        metrics=[_metric("s", "SUM(b.x) / COUNT(b.y)")]))
    assert out["b"]["measures"] == {"s": {
        "expr": "_.x.sum() / _.y.count()",
        "metadata": {"ossie": {"expression": {"sql": "SUM(b.x) / COUNT(b.y)"},
                               "scope": "model"}}}}
    assert caught == []


def test_a_model_scoped_count_star_goes_to_the_only_dataset():
    out, _ = _export(_model([_ds("a")], metrics=[_metric("n", "COUNT(*)")]))
    assert out["a"]["measures"]["n"]["expr"] == "_.count()"
    _, caught = _export(_model([_ds("a"), _ds("b")], metrics=[_metric("n", "COUNT(*)")]))
    assert "no dataset to place it on" in caught[0]


def test_a_model_scoped_metric_over_dataset_metrics_is_a_calculated_measure():
    datasets = [_orders(_metric("revenue", "SUM(amount)"), _metric("n", "COUNT(*)"))]
    sql = "AGG(orders.revenue) / AGG(orders.n)"
    out, caught = _export(_model(datasets, metrics=[_metric("aov", sql, dialect=None)]))
    assert out["orders"]["calculated_measures"] == {"aov": {
        "expr": "_.revenue / _.n",
        "metadata": {"ossie": {"expression": {"sql": sql}, "scope": "model"}}}}
    assert caught == []
    # AGG means this only in the portable `sql`; no other dialect defines it.
    out, caught = _export(_model(datasets, metrics=[_metric("aov", sql,
                                                            dialect="ANSI_SQL")]))
    assert "calculated_measures" not in out["orders"]
    assert "AGG(dataset.metric) is OSSIE_SQL_2026 syntax" in caught[0]


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("SUM(a.x) / COUNT(b.x)", "reads several datasets (a, b)"),
        ("AGG(a.n) / AGG(b.n)", "reads several datasets (a, b)"),
        ("SUM(x)", "names fields as dataset.field"),
        ("SUM(a.missing)", "'missing' is not a declared field of dataset 'a'"),
        ("SUM(z.x)", "unknown dataset 'z'"),
        ("AGG(a.n) / COUNT(a.x)", "mixes AGG(dataset.metric)"),
        ("AGG(a.missing)", "was not exported"),
    ],
)
def test_a_model_scoped_metric_bsl_cannot_hold_is_dropped(sql, reason):
    datasets = [_ds(name, _field("x"), metrics=[_metric("n", "COUNT(*)")])
                for name in ("a", "b")]
    out, caught = _export(_model(datasets, metrics=[_metric("m", sql, dialect=None)]))
    assert all(set(out[name]["measures"]) == {"n"} for name in ("a", "b"))
    assert caught[0].startswith("[metric 'm'] ") and reason in caught[0]


def test_a_model_scoped_metric_named_like_something_on_its_model_is_dropped():
    out, caught = _export(_model(
        [_orders(_metric("revenue", "SUM(amount)"))],
        metrics=[_metric("revenue", "SUM(orders.net)"),
                 _metric("amount", "MAX(orders.amount)")]))
    assert out["orders"]["measures"] == {"revenue": "_.amount.sum()"}
    assert [m for m in caught if "already used on model 'orders'" in m] == caught
    assert len(caught) == 2


# -- relationships -------------------------------------------------------------

def _pair(**extra):
    return [_ds("o", _field("cid"), _field("customer", "cust_key"),
                _field("bucket", "cid + 1")),
            _ds("c", _field("id"), **extra)]


def test_a_relationship_becomes_a_join_on_its_from_dataset():
    out, caught = _export(_model(_pair(), [_rel("o_to_c", "o", "c", ["cid"], ["id"])]))
    assert out["o"]["joins"] == {"c": {"model": "c", "type": "one", "left_on": "cid",
                                       "right_on": "id"}}
    # `o_to_c` is the name import gives this join, so nothing is lost.
    assert caught == []


def test_a_join_key_is_the_column_its_field_reads():
    out, caught = _export(_model(_pair(), [_rel("o_to_c", "o", "c", ["customer"], ["id"])]))
    assert out["o"]["joins"]["c"]["left_on"] == "cust_key"
    assert caught == []


@pytest.mark.parametrize(
    ("cardinality", "join_type", "warned"),
    [(None, "one", False), ("ManyToOne", "one", False), ("OneToMany", "many", False),
     ("OneToOne", "one", True)],
)
def test_cardinality_sets_the_join_type(cardinality, join_type, warned):
    extra = {} if cardinality is None else {"cardinality": cardinality}
    out, caught = _export(_model(_pair(), [
        _rel("o_to_c", "o", "c", ["cid"], ["id"], **extra)]))
    # The join stays on `from`, which BSL's `many` reads the same way: one row of
    # the declaring model, many of the joined one.
    assert out["o"]["joins"]["c"]["type"] == join_type
    assert "joins" not in out["c"]
    assert [("OneToOne" in m) for m in caught] == ([True] if warned else [])


def test_a_join_that_had_no_type_gets_none_unless_it_is_now_many():
    rel = _rel("o_to_c", "o", "c", ["cid"], ["id"],
               nonportable_extensions=_stashed(type=None))
    out, _ = _export(_model(_pair(), [rel]))
    assert "type" not in out["o"]["joins"]["c"]
    out, _ = _export(_model(_pair(), [{**rel, "cardinality": "OneToMany"}]))
    assert out["o"]["joins"]["c"]["type"] == "many"


def test_two_joins_to_one_model_get_distinct_aliases():
    out, _ = _export(_model(
        [_ds("f", _field("origin"), _field("destination")), _ds("a", _field("code"))],
        [_rel("f_to_a", "f", "a", ["origin"], ["code"]),
         _rel("dest", "f", "a", ["destination"], ["code"])]))
    assert list(out["f"]["joins"]) == ["a", "a_2"]


@pytest.mark.parametrize(
    ("rel", "reason"),
    [(_rel("r", "o", "c", ["cid", "customer"], ["id", "id"]), "multi-column"),
     (_rel("r", "o", "o", ["cid"], ["customer"]), "self-join"),
     (_rel("r", "o", "c", ["bucket"], ["id"]), "field 'o.bucket' is computed")],
)
def test_unrepresentable_relationships_are_dropped(rel, reason):
    out, caught = _export(_model(_pair(), [rel]))
    assert "joins" not in out["o"]
    assert reason in caught[0]


def test_a_relationship_to_an_unknown_dataset_is_an_error():
    with pytest.raises(ConversionError, match="unknown dataset"):
        _export(_model([_ds("a")], [_rel("r", "a", "z", ["x"], ["x"])]))


def test_a_relationship_on_an_undeclared_field_is_an_error():
    with pytest.raises(ConversionError, match="'nope' is not a declared field"):
        _export(_model(_pair(), [_rel("r", "o", "c", ["nope"], ["id"])]))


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
    text = load_fixture("hand_authored_ossie.yaml")
    assert_ossie_is_valid(text, "hand_authored")
    out, caught = _export(text)
    assert list(out) == ["customers", "regions", "order_items", "orders"]
    # The fixture writes the portable top-level `sql`, which is what import writes
    # back, so an entry carries nothing but its expression unless the Ossie field has
    # an attribute BSL has no key for.
    assert out["orders"]["dimensions"]["size_band"] == (
        "(_.amount >= 100).ifelse('large', 'small')")

    def expr(entry):
        return entry if isinstance(entry, str) else entry["expr"]

    assert expr(out["customers"]["dimensions"]["customer_id"]) == "_.id"
    assert expr(out["customers"]["dimensions"]["email"]) == "_.email.lower()"
    assert expr(out["customers"]["measures"]["customer_count"]) == "_.id.nunique()"
    assert {k: expr(v) for k, v in out["orders"]["measures"].items()} == {
        "order_count": "_.count()",
        "revenue": "_.amount.sum()",
        "net_revenue": "(_.amount - _.discount).sum()",
        "discounts": "_.discount.sum()",
        "gross_revenue": "_.amount.sum()",
    }
    assert out["orders"]["calculated_measures"]["revenue_per_order"]["expr"] == (
        "_.revenue / _.order_count")
    assert out["orders"]["joins"] == {
        "customers": {"model": "customers", "type": "one",
                      "left_on": "customer_id", "right_on": "id"},
        "order_items": {"model": "order_items", "type": "many",
                        "left_on": "order_id", "right_on": "order_id"},
    }
    assert sorted(m.split("]")[0] + "]" for m in caught) == [
        "[dataset 'regions']",
        "[metric 'revenue_per_customer']",
        "[model]",
        "[relationship 'orders_regions']",
    ]
