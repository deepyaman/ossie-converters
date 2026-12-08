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

"""Gated checks against Boring Semantic Layer and Ibis themselves.

Runs only with the optional extra installed (`uv sync --extra bsl`); CI does not
install it, so these tests skip there. Locally they answer two questions the other
tests cannot:

1. Does BSL load what the converter emits? Every exported fixture is loaded with
   `from_config` over typed in-memory tables, and every model is queried (grouped by
   its own dimensions, aggregating every measure it can reach) on DuckDB.

2. Does the translation table mean what Ibis means? Each Ibis expression (the whole
   table in test_ibis_to_sql.py, and every dimension and measure of the fixtures) is
   resolved against a typed table and compiled by Ibis to Postgres SQL, the closest
   widely available stand-in for standard SQL. The result is compared, as a sqlglot tree,
   with the converter's own SQL. Where the two legitimately differ in spelling, a
   named rule in `RULES` rewrites Ibis's form; every rule must fire, so none goes
   stale, and nothing is skipped.

Cross-dataset metrics (checked with BSL 0.3.19 and Ibis 11.0.0): a calculated measure
cannot reference a joined model's measure. `_.revenue / _.customers.n`,
`_["customers.n"]`, `_.orders.revenue / _.customers.n` and
`_["orders.revenue"] / _["customers.n"]` all fail at query time with
`DefinitionError`, although BSL aggregates the two measures side by side
fan-out-correctly. `test_a_calculated_measure_cannot_reach_a_joined_model` pins that,
so the converter keeps dropping such metrics with a warning; if it starts passing,
decomposing them becomes possible.
"""

import ast
import copy
import datetime
import decimal
import warnings

import pytest

ibis = pytest.importorskip("ibis")
bsl = pytest.importorskip("boring_semantic_layer")

# Ibis's DuckDB backend calls a DuckDB method that DuckDB has since deprecated.
pytestmark = pytest.mark.filterwarnings("ignore:fetch_arrow_table:DeprecationWarning")

import sqlglot  # noqa: E402
from _util import FIXTURES, TPCDS, expr_of, load_fixture  # noqa: E402
from boring_semantic_layer import from_config  # noqa: E402
from boring_semantic_layer.errors import DefinitionError  # noqa: E402
from boring_semantic_layer.safe_eval import SAFE_METHOD_CALLS, safe_eval  # noqa: E402
from sqlglot import exp  # noqa: E402
from test_ibis_to_sql import TABLE  # noqa: E402

from ossie_bsl import (  # noqa: E402
    convert_bsl_to_ossie,
    convert_ossie_to_bsl,
    ibis_to_sql,
    sql_to_ibis,
)
from ossie_bsl._common import dump_yaml, load_yaml  # noqa: E402

# -- column types --------------------------------------------------------------
# Chosen per fixture column, never inferred from the expressions that use them.

FLIGHTS_TYPES = {
    "carriers": {"code": "string", "name": "string", "nickname": "string"},
    "aircraft_models": {"aircraft_model_code": "string", "manufacturer": "string",
                        "model": "string", "seats": "int64"},
    "aircraft": {"tail_num": "string", "aircraft_serial": "string",
                 "aircraft_model_code": "string"},
    "airports": {"code": "string", "city": "string", "state": "string",
                 "full_name": "string", "fac_type": "string", "elevation": "int64",
                 "latitude": "float64", "longitude": "float64"},
    "flights": {"origin": "string", "destination": "string", "carrier": "string",
                "tail_num": "string", "dep_time": "timestamp", "arr_time": "timestamp",
                "distance": "int64", "dep_delay": "float64"},
}

FEATURES_TYPES = {
    "customers": {"customer_id": "int64", "customer name": "string",
                  "signed_up_at": "timestamp", "segment": "string", "ltv": "float64",
                  "address": "struct<city: string>"},
    "orders": {"order_id": "int64", "customer_id": "int64", "ordered_at": "timestamp",
               "status": "string", "amount": "float64", "store_key": "int64"},
    "order_lines": {"order_id": "int64", "sku": "string", "quantity": "int64"},
    "dates": {"day": "date"},
    "shipments": {"order_id": "int64", "shipped_at": "timestamp"},
    "stores": {"id": "int64", "name": "string"},
}

TPCDS_TYPES = {
    "store_sales": {"ss_sold_date_sk": "int64", "ss_customer_sk": "int64",
                    "ss_item_sk": "int64", "ss_store_sk": "int64",
                    "ss_ticket_number": "int64", "ss_quantity": "int64",
                    "ss_sales_price": "decimal(7, 2)", "ss_ext_sales_price": "decimal(7, 2)",
                    "ss_net_profit": "decimal(7, 2)"},
    "date_dim": {"d_date_sk": "int64", "d_date": "date", "d_year": "int64",
                 "d_quarter_name": "string", "d_moy": "int64"},
    "customer": {"c_customer_sk": "int64", "c_customer_id": "string",
                 "c_first_name": "string", "c_last_name": "string",
                 "c_email_address": "string", "c_birth_country": "string"},
    "item": {"i_item_sk": "int64", "i_item_id": "string", "i_item_desc": "string",
             "i_brand": "string", "i_category": "string", "i_current_price": "decimal(7, 2)"},
    "store": {"s_store_sk": "int64", "s_store_id": "string", "s_store_name": "string",
              "s_city": "string", "s_state": "string", "s_number_employees": "int64"},
}

HAND_AUTHORED_TYPES = {
    "orders": {"order_id": "int64", "customer_id": "int64", "region": "string",
               "country": "string", "ordered_at": "timestamp", "amount": "float64",
               "discount": "float64"},
    "customers": {"id": "int64", "email": "string"},
    "regions": {"region": "string", "country": "string"},
    "order_items": {"order_id": "int64", "sku": "string", "quantity": "int64"},
}

# Columns of the translation table in test_ibis_to_sql.py.
TABLE_TYPES = {
    "amount": "float64", "cust": "int64", "ts": "timestamp", "s": "string",
    "first": "string", "last": "string", "t": "string", "a": "int64", "b": "int64",
    "c": "int64", "x": "float64", "flag": "boolean", "col name": "int64",
    "from": "int64", "distance": "float64",
}


# -- helpers -------------------------------------------------------------------

def _sample(dtype, i):
    """A deterministic value of `dtype`; the same `i` gives join keys that match."""
    dt = ibis.dtype(dtype)
    if dt.is_struct():
        return {k: _sample(v, i) for k, v in dt.fields.items()}
    if dt.is_boolean():
        return i % 2 == 0
    if dt.is_integer():
        return i + 1
    if dt.is_decimal():
        return decimal.Decimal(f"{i + 1}.25")
    if dt.is_floating():
        return float(i) + 0.5
    if dt.is_timestamp():
        return datetime.datetime(2024, 1 + i, 1 + i, 12, 30)
    if dt.is_date():
        return datetime.date(2024, 1 + i, 1 + i)
    if dt.is_string():
        return "abc"[i] * 2
    raise AssertionError(f"no sample for {dtype}")


def _referenced_columns(text):
    """Columns a (non-calculated) BSL expression reads: `_.x` and `_["x"]`."""
    tree = ibis_to_sql.parse_ibis(text)
    names = set()
    for node in ast.walk(tree):
        base = getattr(node, "value", None)
        if not (isinstance(base, ast.Name) and base.id == "_"):
            continue
        if isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            names.add(node.slice.value)
    return names


def _expr(entry):
    return entry if isinstance(entry, str) else entry["expr"]


def _calls(text):
    """Method names an expression calls (`.count()` on `_` reads no column)."""
    return {n.func.attr for n in ast.walk(ibis_to_sql.parse_ibis(text))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}


def _tables(config, types):
    """A typed memtable for each model, with exactly the columns its file reads."""
    tables = {}
    for name, cfg in config.items():
        if name == "profile":
            continue
        cols = set()
        for section in ("dimensions", "measures"):
            for entry in (cfg.get(section) or {}).values():
                cols |= _referenced_columns(_expr(entry)) - (
                    {"count"} if "count" in _calls(_expr(entry)) else set())
        if "filter" in cfg:
            cols |= _referenced_columns(cfg["filter"])
        for join in (cfg.get("joins") or {}).values():
            if "left_on" in join:
                cols.add(join["left_on"])
        for other in config.values():
            for join in (other.get("joins") or {}).values() if isinstance(other, dict) else ():
                if join.get("model") == name and "right_on" in join:
                    cols.add(join["right_on"])
        model_types = types[name]
        missing = sorted(cols - set(model_types))
        assert not missing, f"no fixture type for {name}.{missing}"
        schema = {c: model_types[c] for c in sorted(cols)}
        rows = {c: [_sample(t, i) for i in range(3)] for c, t in schema.items()}
        tables[cfg["table"]] = ibis.memtable(rows, schema=ibis.schema(schema))
    return tables


def _loadable(config):
    """The config as `from_config` takes it with the tables passed in: no profiles
    (they would open connections) and no `database` (it re-reads the table)."""
    config = copy.deepcopy(config)
    config.pop("profile", None)
    for cfg in config.values():
        cfg.pop("profile", None)
        cfg.pop("database", None)
    return config


def _query_every_model(config, types):
    config = _loadable(config)
    models = from_config(config, tables=_tables(config, types))
    for name, model in models.items():
        own = [d for d in model.dimensions if d.startswith(f"{name}.") or "." not in d]
        model.group_by(*own).aggregate(*model.measures).execute()
    return models


def _export(text):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return load_yaml(convert_ossie_to_bsl(text))


# -- 1. BSL loads the output -----------------------------------------------------

def test_flights_export_loads_and_runs_in_bsl():
    config = _export(load_fixture("flights_ossie.yaml"))
    models = _query_every_model(config, FLIGHTS_TYPES)
    flights = models["flights"]
    df = flights.group_by("origin_airport.city").aggregate(
        "flight_count", "total_distance", "carriers.carrier_count").execute()
    assert df["flight_count"].sum() == 3


def test_features_export_loads_and_runs_in_bsl():
    config = _export(load_fixture("features_ossie.yaml"))
    # The parked `how: inner` join is in the file because BSL itself refuses it.
    with pytest.raises(DefinitionError, match="inner"):
        from_config(_loadable(config),
                    tables=_tables(_loadable(config), FEATURES_TYPES))
    del config["orders"]["joins"]["shipments"]
    _query_every_model(config, FEATURES_TYPES)


def test_tpcds_export_loads_and_runs_in_bsl():
    _query_every_model(_export(TPCDS.read_text(encoding="utf-8")), TPCDS_TYPES)


def test_hand_authored_export_loads_and_runs_in_bsl():
    _query_every_model(_export(load_fixture("hand_authored_ossie.yaml")),
                       HAND_AUTHORED_TYPES)


def test_an_exported_join_gives_the_numbers_its_relationship_describes():
    """Direction, keys and cardinality, checked by what BSL computes through the join:
    a swapped key, a reversed relationship or `one` for `many` each change a number
    here. The keys are named differently on purpose, and one customer has no order."""
    def field(name, sql=None):
        return {"name": name, "expression": {"sql": sql or name}}

    model = {
        "version": "0.3.0.dev0", "name": "shop",
        "datasets": [
            {"name": "orders", "source": "orders", "primary_key": ["order_id"],
             "fields": [field("order_id"), field("buyer", "customer_ref"),
                        field("amount")],
             "metrics": [{"name": "revenue", "expression": {"sql": "SUM(amount)"}},
                         {"name": "orders_placed", "expression": {"sql": "COUNT(*)"}}]},
            {"name": "customers", "source": "customers", "primary_key": ["id"],
             "fields": [field("id"), field("segment")],
             "metrics": [{"name": "people", "expression": {"sql": "COUNT(*)"}},
                         {"name": "credit", "expression": {"sql": "SUM(source.credit)"}}]},
        ],
        "relationships": [
            {"name": "orders_to_customers", "from": "orders", "to": "customers",
             "from_columns": ["buyer"], "to_columns": ["id"]},
            {"name": "their_orders", "from": "customers", "to": "orders",
             "from_columns": ["id"], "to_columns": ["buyer"],
             "cardinality": "OneToMany"},
        ],
    }
    tables = {
        "orders": ibis.memtable({"order_id": [1, 2, 3, 4, 5], "customer_ref": [10, 10, 10, 20, 20],
                                 "amount": [10.0, 20.0, 30.0, 40.0, 50.0]}),
        "customers": ibis.memtable({"id": [10, 20, 30], "segment": ["a", "b", "b"],
                                    "credit": [100, 200, 400]}),
    }
    # Each direction is its own file: BSL cannot load two models that join each other.
    for kept, declaring in (("orders_to_customers", "orders"), ("their_orders", "customers")):
        one = {**model, "relationships": [r for r in model["relationships"]
                                          if r["name"] == kept]}
        config = _export(dump_yaml(one))
        join = next(iter(config[declaring]["joins"].values()))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            loaded = from_config(config, tables=tables)[declaring]
            if declaring == "orders":
                assert join == {"model": "customers", "type": "one",
                                "left_on": "customer_ref", "right_on": "id"}
                frame = loaded.group_by("customers.segment").aggregate(
                    "orders.revenue", "orders.orders_placed", "customers.people").execute()
                assert sorted(frame.to_dict("records"), key=repr) == [
                    {"customers.segment": "a", "orders.revenue": 60.0,
                     "orders.orders_placed": 3, "customers.people": 1},
                    {"customers.segment": "b", "orders.revenue": 90.0,
                     "orders.orders_placed": 2, "customers.people": 1}]
            else:
                assert join == {"model": "orders", "type": "many",
                                "left_on": "id", "right_on": "customer_ref"}
                # Three orders must not triple customer 10's credit, and the customer
                # with no order still counts. (On a model with joins BSL names each
                # measure `model.measure`; a bare name is computed over the joined
                # rows, which is BSL's doing and not something a file can change.)
                frame = loaded.group_by("customers.segment").aggregate(
                    "customers.credit", "customers.people", "orders.revenue").execute()
                assert sorted(frame.fillna(0).to_dict("records"), key=repr) == [
                    {"customers.segment": "a", "customers.credit": 100,
                     "customers.people": 1, "orders.revenue": 60.0},
                    {"customers.segment": "b", "customers.credit": 600,
                     "customers.people": 2, "orders.revenue": 90.0}]


def test_a_calculated_measure_cannot_reach_a_joined_model():
    config = {
        "customers": {"table": "customers", "dimensions": {"segment": "_.segment"},
                      "measures": {"n": "_.count()"}},
        "orders": {"table": "orders", "dimensions": {"customer_id": "_.customer_id"},
                   "measures": {"revenue": "_.amount.sum()"},
                   "calculated_measures": {},
                   "joins": {"customers": {"model": "customers", "type": "one",
                                           "left_on": "customer_id",
                                           "right_on": "customer_id"}}},
    }
    tables = {"customers": ibis.memtable({"customer_id": [1, 2, 3],
                                          "segment": ["a", "a", "b"]}),
              "orders": ibis.memtable({"customer_id": [1, 1, 1, 2, 2],
                                       "amount": [10.0, 20.0, 30.0, 40.0, 50.0]})}
    # Side by side, BSL aggregates both measures without fan-out ...
    models = from_config(config, tables=tables)
    df = models["orders"].group_by().aggregate("revenue", "customers.n").execute()
    assert df.to_dict("records") == [{"revenue": 150.0, "customers.n": 2}]
    # ... but no spelling of their ratio is a calculated measure it can evaluate.
    for ratio in ["_.revenue / _.customers.n", '_.revenue / _["customers.n"]',
                  "_.orders.revenue / _.customers.n",
                  '_["orders.revenue"] / _["customers.n"]']:
        config["orders"]["calculated_measures"] = {"ratio": ratio}
        models = from_config(config, tables=tables)
        with pytest.raises(DefinitionError):
            models["orders"].group_by().aggregate("ratio").execute()


# -- how BSL resolves a name -----------------------------------------------------
# Import has no schema, so what `_.name` means is decided by these rules. They are
# BSL's (checked here against the installed release), not the converter's.

def _run(model, tables, dims=(), measures=()):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        loaded = from_config({"m": {"table": "t", **model}}, tables={"t": tables})["m"]
        frame = loaded.group_by(*dims).aggregate(*measures).execute()
    return sorted(frame.to_dict("records"), key=repr)


DELAYS = {"carrier": ["a", "a", "b"], "dep_delay": [30, 0, 120]}
SALES = {"amount": [100, 50], "discount": [1, 2]}


def test_bsl_resolves_a_dimension_name_inside_a_measure():
    model = {"dimensions": {"is_delayed": "_.dep_delay > 15",
                            "delay_hours": "_.dep_delay / 60"},
             "measures": {"delayed": "_.is_delayed.sum()",
                          "hours": "_.delay_hours.sum()"}}
    assert _run(model, ibis.memtable(DELAYS), measures=["delayed", "hours"]) == [
        {"delayed": 2, "hours": 2.5}]


def test_bsl_resolves_a_dimension_name_inside_another_dimension_in_any_order():
    model = {"dimensions": {"bucket": "_.delay_hours.floor()",
                            "delay_hours": "_.dep_delay / 60"},
             "measures": {"n": "_.count()"}}
    assert _run(model, ibis.memtable(DELAYS), dims=["bucket"], measures=["n"]) == sorted(
        [{"bucket": 0, "n": 2}, {"bucket": 2, "n": 1}], key=repr)


def test_bsl_reads_a_table_column_before_a_dimension_of_the_same_name():
    # In a measure: the raw column (150), not the dimension (147).
    model = {"dimensions": {"amount": "_.amount - _.discount"},
             "measures": {"total": "_.amount.sum()"}}
    assert _run(model, ibis.memtable(SALES), measures=["total"]) == [{"total": 150}]
    # In another dimension: twice the raw column, not twice (amount + 1).
    model = {"dimensions": {"amount": "_.amount + 1", "twice": "_.amount * 2"},
             "measures": {"n": "_.count()"}}
    assert _run(model, ibis.memtable(SALES), dims=["twice"], measures=["n"]) == sorted(
        [{"twice": 100, "n": 1}, {"twice": 200, "n": 1}], key=repr)


def test_bsl_rejects_dimensions_that_name_each_other():
    model = {"dimensions": {"p": "_.q + 1", "q": "_.p + 1"}, "measures": {"n": "_.count()"}}
    with pytest.raises(Exception, match="non-existent column"):
        _run(model, ibis.memtable(SALES), dims=["p"], measures=["n"])


def test_bsl_resolves_a_measure_name_inside_a_measure():
    # Declared in either order, and through a chain.
    model = {"dimensions": {"d": "_.discount"},
             "measures": {"double": "_.total * 2", "total": "_.amount.sum()",
                          "more": "_.double + 1"}}
    assert _run(model, ibis.memtable(SALES), measures=["double", "more"]) == [
        {"double": 300, "more": 301}]


def test_bsl_reads_a_table_column_before_a_measure_of_the_same_name():
    table = ibis.memtable({**SALES, "total": [7, 8]})
    model = {"dimensions": {"d": "_.discount"},
             "measures": {"total": "_.amount.sum()", "other": "_.total.sum()"}}
    assert _run(model, table, measures=["other"]) == [{"other": 15}]


def test_bsl_cannot_mix_a_measure_name_with_an_aggregate():
    for expr in ("_.total / _.count()", "_.total / _.discount.sum()"):
        model = {"dimensions": {"d": "_.discount"},
                 "measures": {"total": "_.amount.sum()", "ratio": expr}}
        with pytest.raises(Exception, match="belong to another relation"):
            _run(model, ibis.memtable(SALES), measures=["ratio"])


def test_a_bsl_measure_cannot_name_a_calculated_measure():
    model = {"dimensions": {"d": "_.discount"},
             "measures": {"total": "_.amount.sum()", "more": "_.half + 1"},
             "calculated_measures": {"half": "_.total / 2"}}
    with pytest.raises(AttributeError, match="no attribute 'half'"):
        _run(model, ibis.memtable(SALES), measures=["more"])


def test_a_bsl_join_key_is_a_table_column_not_a_dimension():
    config = {
        "c": {"table": "c", "dimensions": {"key": "_.id"}, "measures": {"n": "_.count()"}},
        "o": {"table": "o", "dimensions": {"k": "_.cid"},
              "measures": {"s": "_.amount.sum()"},
              "joins": {"c": {"model": "c", "type": "one", "left_on": "k",
                              "right_on": "id"}}},
    }
    tables = {"o": ibis.memtable({"cid": [1, 2], "amount": [1, 2]}),
              "c": ibis.memtable({"id": [1, 2]})}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(Exception):  # noqa: B017, PT011 - BSL raises a bare ValueError
            from_config(config, tables=tables)["o"].group_by().aggregate(
                "s", "c.n").execute()
        config["o"]["joins"]["c"]["left_on"] = "cid"
        frame = from_config(config, tables=tables)["o"].group_by().aggregate(
            "s", "c.n").execute()
    assert frame.to_dict("records") == [{"s": 3, "c.n": 2}]


def test_a_bsl_model_filter_restricts_every_measure():
    # Why import warns about a `filter`: nothing in the imported metrics carries it.
    model = {"filter": "_.amount > 60", "dimensions": {"d": "_.discount"},
             "measures": {"total": "_.amount.sum()", "n": "_.count()"}}
    assert _run(model, ibis.memtable(SALES), measures=["total", "n"]) == [
        {"total": 100, "n": 1}]


# -- an imported model means what the BSL model computes ---------------------------

def _ossie_metric_sql(dataset, sql):
    """A dataset-scoped metric as plain SQL over the source table, by the spec's
    rules and without the converter: an unqualified name is a declared field,
    replaced by its expression, and `source.column` is the column."""
    fields = {f["name"]: expr_of(f) for f in dataset.get("fields") or []}

    def resolve(node):
        if isinstance(node, exp.Column) and not isinstance(node.this, exp.Star):
            if node.table.lower() == "source":
                return exp.Column(this=node.this.copy())
            return exp.Paren(this=sqlglot.parse_one(fields[node.name]))
        return node

    return sqlglot.parse_one(sql).transform(resolve).sql("duckdb")


def _measure_values(config, table):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        model = from_config(config, tables={"t": table})["m"]
        return model.group_by().aggregate(*model.measures).execute().to_dict("records")[0]


NAME_MODELS = {
    "a measure and a dimension over a computed dimension": (DELAYS, {
        "dimensions": {"carrier": "_.carrier", "is_delayed": "_.dep_delay > 15",
                       "delay_hours": "_.dep_delay / 60",
                       "bucket": "_.delay_hours.floor()"},
        "measures": {"delayed": "_.is_delayed.sum()",
                     "hours": "_.delay_hours.sum()", "buckets": "_.bucket.nunique()",
                     "carriers": "_.carrier.nunique()", "longest": "_.dep_delay.max()"}}),
    "a dimension that reads its own column": (SALES, {
        "dimensions": {"amount": "_.amount - _.discount", "twice": "_.amount * 2"},
        "measures": {"gross": "_.amount.sum()", "doubled": "_.twice.sum()"}}),
    "an aggregate of a condition, over rows where it is unknown": (
        {"dep_delay": [30, 0, 120, None, None]}, {
            "dimensions": {"late": "_.dep_delay > 15"},
            "measures": {"n_late": "(_.dep_delay > 15).sum()",
                         "share_late": "(_.dep_delay > 15).mean()",
                         "n_late_by_name": "_.late.sum()",
                         "share_late_by_name": "_.late.mean()",
                         "n_known": "(_.dep_delay > 15).count()"}}),
    "a concatenation": (
        {"first": ["ada", "bo", None], "last": ["x", None, "z"]}, {
            "dimensions": {"full": "_.first + ' ' + _.last"},
            "measures": {"longest": "(_.first + ' ' + _.last).length().max()",
                         "names": "_.full.nunique()",
                         "padded": "(_.first.coalesce('') + _.last).count()"}}),
    "measures over measures": (SALES, {
        "dimensions": {"d": "_.discount"},
        "measures": {"average": "_.total / _.n", "total": "_.amount.sum()",
                     "n": "_.count()", "padded": "_.average + 1"}}),
}


@pytest.mark.parametrize("label", NAME_MODELS)
def test_an_imported_model_computes_what_the_bsl_model_computes(label):
    rows, model = NAME_MODELS[label]
    config = {"m": {"table": "t", **model}}
    con = ibis.duckdb.connect()
    table = con.create_table("t", obj=ibis.memtable(rows))
    expected = _measure_values(config, table)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ossie = load_yaml(convert_bsl_to_ossie(dump_yaml(config), model_name="m"))
    assert caught == []
    dataset = ossie["datasets"][0]
    assert {m["name"] for m in dataset["metrics"]} == set(expected)
    for metric in dataset["metrics"]:
        sql = _ossie_metric_sql(dataset, expr_of(metric))
        (value,), = con.raw_sql(f"SELECT {sql} FROM t").fetchall()
        assert value == pytest.approx(expected[metric["name"]]), (metric["name"], sql)

    exported = _export(dump_yaml(ossie))
    assert _measure_values(exported, table) == pytest.approx(expected)


def test_name_ref_collision_sets_cover_ibis_and_bsl():
    from boring_semantic_layer import calc_compiler
    from boring_semantic_layer.measure_scope import MeasureScope

    table = ibis.table({"zz_only_column": "int64"}, name="t")
    public = {n for n in dir(table) if not n.startswith("_")} - {"zz_only_column"}
    assert public <= sql_to_ibis.IBIS_TABLE_ATTRIBUTES
    scopes = {n for cls in (MeasureScope, calc_compiler.IbisCalcScope)
              for n in dir(cls) if not n.startswith("_")}
    assert scopes <= sql_to_ibis.MEASURE_SCOPE_ATTRIBUTES


def test_every_method_import_accepts_is_one_bsl_accepts():
    assert ibis_to_sql.METHODS <= SAFE_METHOD_CALLS


# -- 2. Ibis as an oracle over the translation table ------------------------------

def _rule(name, reason):
    def register(fn):
        RULES.append((name, reason, fn))
        return fn
    return register


RULES = []


@_rule("extract-function", "YEAR(x) and the like are EXTRACT(YEAR FROM x) (core-spec)")
def _extract(node):
    if isinstance(node, exp.Extract):
        part = node.this.name.upper()
        return exp.Anonymous(this=part, expressions=[node.expression])
    if isinstance(node, (exp.Year, exp.Quarter, exp.Month, exp.Day, exp.Hour,
                         exp.Minute, exp.Second)):
        return exp.Anonymous(this=node.key.upper(), expressions=[node.this])
    return None


@_rule("timestamp-trunc", "Ibis spells DATE_TRUNC('month', x) TIMESTAMP_TRUNC(x, MONTH)")
def _trunc(node):
    if isinstance(node, (exp.TimestampTrunc, exp.DateTrunc)):
        return exp.Anonymous(this="DATE_TRUNC", expressions=[
            exp.Literal.string(node.args["unit"].name.upper()), node.this])
    if isinstance(node, exp.Anonymous) and node.name.upper() == "DATE_TRUNC":
        unit, arg = node.expressions
        return exp.Anonymous(this="DATE_TRUNC",
                             expressions=[exp.Literal.string(unit.name.upper()), arg])
    return None


@_rule("approx-distinct", "Postgres has no approximate distinct count; Ibis compiles "
       "APPROX_COUNT_DISTINCT to the exact COUNT(DISTINCT)")
def _approx(node):
    if isinstance(node, exp.ApproxDistinct):
        return exp.Count(this=exp.Distinct(expressions=[node.this]))
    return None


@_rule("stddev-samp", "STDDEV and STDDEV_SAMP are aliases (core-spec)")
def _stddev(node):
    if isinstance(node, exp.StddevSamp):
        return exp.Stddev(this=node.this)
    return None


@_rule("median", "MEDIAN(x) is PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY x) "
       "(core-spec); Postgres has no MEDIAN")
def _median(node):
    if isinstance(node, exp.WithinGroup) and isinstance(node.this, exp.PercentileCont):
        order = node.expression.expressions[0].this
        return exp.Median(this=order)
    return None


@_rule("trim-whitespace", "Ibis strip() trims all whitespace, which is what core-spec "
       "defines TRIM to do")
def _trim(node):
    if isinstance(node, exp.Trim) and node.expression is not None:
        return exp.Trim(this=node.this)
    return None


@_rule("contains", "CONTAINS(s, t) is STRPOS(s, t) > 0")
def _contains(node):
    if (isinstance(node, exp.GT) and isinstance(node.this, exp.StrPosition)
            and node.expression == exp.Literal.number(0)):
        return exp.Contains(this=node.this.this, expression=node.this.args["substr"])
    return None


@_rule("substring-start", "Ibis guards a negative substr() start with a CASE; for the "
       "literal non-negative start the table allows, it is start + 1")
def _substring(node):
    if isinstance(node, exp.Substring) and isinstance(node.args.get("start"), exp.Case):
        first = node.args["start"].args["ifs"][0].args["true"]
        value = sum(int(lit.this) for lit in first.find_all(exp.Literal))
        node = node.copy()
        node.set("start", exp.Literal.number(value))
        return node
    return None


@_rule("integral-cast", "Ibis casts FLOOR/CEIL to BIGINT and rounds through DECIMAL; "
       "the value is the same")
def _integral(node):
    if isinstance(node, exp.Cast) and isinstance(node.this, (exp.Floor, exp.Ceil, exp.Round)):
        inner = node.this.copy()
        if isinstance(inner, exp.Round) and isinstance(inner.this, exp.Cast):
            inner.set("this", inner.this.this)
        return inner
    return None


@_rule("whole-second", "Postgres EXTRACT(SECOND ...) carries the fraction, so Ibis "
       "floors it; SECOND is the whole second, 0 to 59 (core-spec)")
def _second(node):
    if (isinstance(node, exp.Floor) and isinstance(node.this, exp.Anonymous)
            and node.this.name.upper() == "SECOND"):
        return node.this
    return None


@_rule("is-not-null", "sqlglot reads `a IS NOT NULL` as a negated IS; the converter "
       "builds NOT (a IS NULL), the same predicate")
def _is_not_null(node):
    if isinstance(node, exp.Is) and node.args.get("negate"):
        return exp.Not(this=exp.Is(this=node.this, expression=node.expression))
    return None


@_rule("not-like", "sqlglot reads `s NOT LIKE p` as a negated LIKE; Ibis writes "
       "NOT (s LIKE p), the same predicate")
def _not_like(node):
    if isinstance(node, exp.Like) and node.args.get("negate"):
        return exp.Not(this=exp.Like(this=node.this, expression=node.expression))
    return None


@_rule("endswith", "ENDSWITH(s, t) is RIGHT(s, LENGTH(t)) = t")
def _endswith(node):
    if (isinstance(node, exp.EQ) and isinstance(node.this, exp.Right)
            and isinstance(node.this.expression, exp.Length)
            and node.this.expression.this == node.expression):
        return exp.EndsWith(this=node.this.this, expression=node.expression)
    return None


@_rule("float-division", "Ibis always divides as float, which it spells with a cast "
       "on Postgres; Ossie SQL `/` is true division already (core-spec, Numeric "
       "Semantics)")
def _division(node):
    if isinstance(node, exp.Div) and isinstance(node.this, exp.Cast) and \
            node.this.to.this == exp.DataType.Type.DOUBLE:
        return exp.Div(this=node.this.this, expression=node.expression)
    return None


def _normalize(tree, fired=None):
    tree = tree.copy()
    for paren in list(tree.find_all(exp.Paren)):
        paren.replace(paren.this)
    if isinstance(tree, exp.Paren):
        tree = tree.this
    for column in tree.find_all(exp.Column):
        column.set("table", None)
        column.this.set("quoted", False)
    # A dialect-reader flag, not part of the expression.
    for count in tree.find_all(exp.Count):
        count.set("big_int", None)
    for name, _, fn in RULES:
        def apply(node, name=name, fn=fn):
            out = fn(node)
            if out is None:
                return node
            if fired is not None:
                fired.add(name)
            return out
        tree = tree.transform(apply)
    return tree


def _ibis_sql(text, schema):
    deferred = safe_eval(text, context={"_": ibis._}).unwrap()
    table = ibis.table(schema, name="t")
    value = deferred.resolve(table)
    query = (table.aggregate(v=value) if value.op().shape.is_scalar()
             else table.select(v=value))
    select = sqlglot.parse_one(ibis.to_sql(query, dialect="postgres"), read="postgres")
    node = select.selects[0]
    return node.this if isinstance(node, exp.Alias) else node


def _fixture_expressions():
    """(label, Ibis text, column types) for every translated dimension and measure."""
    exports = [("flights", load_fixture("flights_ossie.yaml"), FLIGHTS_TYPES),
               ("features", load_fixture("features_ossie.yaml"), FEATURES_TYPES),
               ("tpcds", TPCDS.read_text(encoding="utf-8"), TPCDS_TYPES),
               ("hand_authored", load_fixture("hand_authored_ossie.yaml"),
                HAND_AUTHORED_TYPES)]
    for label, text, types in exports:
        for model, cfg in _export(text).items():
            if model == "profile":
                continue
            for section in ("dimensions", "measures"):
                for name, entry in (cfg.get(section) or {}).items():
                    expr = _expr(entry)
                    if ibis_to_sql.translate(expr)[1] is None:
                        yield f"{label}:{model}.{name}", expr, types[model]


ORACLE_CASES = ([(f"table:{text}", text, TABLE_TYPES) for text, _ in TABLE]
                + list(_fixture_expressions()))


def _oracle_pair(text, types, fired=None):
    ours, why = ibis_to_sql.translate(text)
    assert why is None
    schema = {c: types[c] for c in _referenced_columns(text) if c in types}
    return (_normalize(sqlglot.parse_one(ours), fired),
            _normalize(_ibis_sql(text, schema), fired))


@pytest.mark.parametrize(("label", "text", "types"), ORACLE_CASES,
                         ids=[c[0] for c in ORACLE_CASES])
def test_ibis_compiles_each_expression_to_the_converters_sql(label, text, types):
    mine, theirs = _oracle_pair(text, types)
    assert mine == theirs, f"\n converter: {mine.sql()}\n ibis:      {theirs.sql()}"


def test_every_normalization_rule_was_needed():
    # Computed here, over every case, so the test gives the same answer alone, under
    # `-k`, and in any order.
    fired = set()
    for _, text, types in ORACLE_CASES:
        _oracle_pair(text, types, fired)
    assert len(fired) == len(RULES), sorted({n for n, _, _ in RULES} - fired)


# -- 3. Both sides of every translated shape give the same values ---------------------
# The oracle above compares SQL with SQL. This compares answers: each row of the two
# translation tables is evaluated twice on DuckDB, the Ossie SQL as SQL and the Ibis
# text through Ibis, over rows chosen to tell lookalikes apart: NULLs in every column,
# zeros, negatives, duplicates, an integer pair that does not divide evenly, a tie for
# ROUND, strings with tabs and mixed case, and dates either side of a year's first week.

_N, _S = None, "string"
VALUE_ROWS = {
    "rid": [0, 1, 2, 3, 4, 5, 6, 7],
    "amount": [10.5, -3.25, 0.0, 10.5, _N, 7.0, 2.5, -0.5],
    "cust": [1, 2, 2, _N, 3, 1, 0, -4],
    "a": [1, 2, 0, -2, _N, 1, 3, 7],
    "b": [2, 2, _N, 5, 1, 0, -1, 2],
    "c": [3, 1, 4, _N, 3, 0, 2, -3],
    "x": [2.5, -2.5, 0.125, 1.005, _N, 0.0, -7.75, 3.5],
    "distance": [100.0, 0.0, _N, 250.5, 250.5, -1.0, 3.0, 8.0],
    "ts": [datetime.datetime(2021, 1, 3, 23, 59, 30), datetime.datetime(2021, 1, 4, 0, 0),
           datetime.datetime(2020, 12, 31, 12, 30, 15), _N,
           datetime.datetime(2024, 2, 29, 6, 5, 4), datetime.datetime(2024, 2, 29, 6, 5, 4),
           datetime.datetime(2023, 7, 15, 18, 45), datetime.datetime(2019, 11, 9, 1, 1, 1)],
    "s": ["abc", " \tAbC  ", "", _N, "x%y", "aXa", "abc", "ba"],
    "t": ["x", _N, "", "yy", "x", "Zz", " ", "q"],
    "first": ["Ada", "bo", _N, "", "Cy", "Ada", "de la", "E"],
    "last": ["Lovelace", _N, "Solo", "X", "", "Lovelace", "Cruz", "e"],
    "flag": [True, False, _N, True, True, False, _N, False],
    "col name": [5, _N, 0, -1, 5, 2, 9, 3],
    "from": [1, 1, 2, _N, 0, -3, 4, 4],
    "_private": [1, _N, 3, 4, 0, -6, 7, 7],
    "count": [4, 0, _N, -2, 4, 6, 1, 9],
}
# Most columns of the tables are used as numbers; a few rows use `a`, `b`, `c` as
# strings or as conditions. Each row is evaluated under the first typing in which both
# sides run.
VALUE_TYPES = {
    "rid": "int64", "amount": "float64", "cust": "int64", "a": "int64", "b": "int64",
    "c": "int64", "x": "float64", "distance": "float64", "ts": "timestamp", "s": _S,
    "t": _S, "first": _S, "last": _S, "flag": "boolean", "col name": "int64",
    "from": "int64", "_private": "int64", "count": "int64",
}
VALUE_TYPINGS = {
    "numbers": {},
    "strings": {"a": ["x", "xy", _N, "", "y", "x1", "X", "zx"], "b": ["1", _N, "x", "", "b", "b", " ", "2"],
                "c": [_N, "c", "", "x", "c", "9", "c", "C"]},
    "conditions": {"a": [True, False, _N, True, False, _N, True, True],
                   "b": [True, True, False, _N, False, True, _N, False],
                   "c": [False, _N, True, True, False, False, True, _N]},
    # For the casts of text to a date or a timestamp.
    "date text": {"x": ["2021-01-03", "2020-12-31", _N, "2024-02-29", "2024-02-29",
                        "1999-01-01", "2023-07-15", "2019-11-09"]},
}


@pytest.fixture(scope="module")
def value_tables():
    con = ibis.duckdb.connect()
    tables = {}
    for typing, overrides in VALUE_TYPINGS.items():
        rows = {**VALUE_ROWS, **overrides}
        types = {**VALUE_TYPES, **{c: ("boolean" if typing == "conditions" else _S)
                                   for c in overrides}}
        tables[typing] = con.create_table(
            f"values_{typing.replace(' ', '_')}", obj=ibis.memtable(rows, schema=ibis.schema(types)))
    return con, tables


def _spec_trim(node):
    # OSSIE_SQL_2026 TRIM removes all whitespace; DuckDB's removes spaces.
    if isinstance(node, exp.Trim) and node.expression is None:
        return exp.Trim(this=node.this, expression=exp.Literal.string(" \t\n\r\v\f"))
    return node


def _plain(value):
    """A value as both engines' drivers can be compared on: no NaN/NaT/None split, no
    numpy or Decimal wrappers, floats rounded past the noise of two code paths."""
    if value is None or (isinstance(value, float) and value != value):
        return None
    if type(value).__name__ in ("NaTType", "NAType"):
        return None
    if hasattr(value, "to_pydatetime"):
        return value.to_pydatetime()
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return datetime.datetime(value.year, value.month, value.day)
    if isinstance(value, bool) or type(value).__name__ == "bool_":
        return bool(value)
    if isinstance(value, (int, float, decimal.Decimal)) or hasattr(value, "item"):
        return round(float(value), 9)
    return value


def _sql_values(con, table, sql, aggregate):
    tree = sqlglot.parse_one(sql).transform(_spec_trim)
    query = f"SELECT {tree.sql('duckdb')} AS v FROM {table.get_name()}"
    rows = con.raw_sql(query if aggregate else query + " ORDER BY rid").fetchall()
    return [_plain(row[0]) for row in rows]


def _ibis_values(table, text):
    value = safe_eval(text, context={"_": ibis._}).unwrap().resolve(table)
    if value.op().shape.is_scalar():
        return [_plain(table.aggregate(v=value).execute()["v"][0])]
    frame = table.order_by("rid").select(v=value).execute()
    return [_plain(v) for v in frame["v"].tolist()]


def _both(value_tables, sql, text):
    """(typing, SQL values, Ibis values) under the first typing in which both run."""
    con, tables = value_tables
    aggregate = sqlglot.parse_one(sql).find(exp.AggFunc) is not None or "APPROX" in sql \
        or "VAR_POP" in sql
    errors = []
    for typing, table in tables.items():
        try:
            return typing, _sql_values(con, table, sql, aggregate), _ibis_values(table, text)
        except Exception as e:  # noqa: BLE001 - a typing the expression does not fit
            errors.append(f"{typing}: {type(e).__name__}: {str(e).splitlines()[0][:120]}")
    raise AssertionError(f"no typing evaluates both sides of {sql!r} / {text!r}:\n  "
                         + "\n  ".join(errors))


# Rows where the two sides are known not to agree on DuckDB, with the reason. Each is
# documented in the README ("Where the two sides differ"), and asserted to differ, so
# an entry that stops being true fails.
VALUES_DIFFER = {
    "CONCAT(a, b, c)": "DuckDB CONCAT treats NULL as an empty string; Ibis `+` is NULL",
}
# Approximate by definition: compared within the error the spec allows (~2%).
APPROXIMATE = {"APPROX_COUNT_DISTINCT(cust)"}

from test_ibis_to_sql import BOOLEAN_AGGREGATES, PLUS  # noqa: E402
from test_sql_to_ibis import TABLE as EXPORT_TABLE  # noqa: E402

EXPORT_VALUE_CASES = [(sql, text) for sql, text in EXPORT_TABLE]
IMPORT_VALUE_CASES = [(sql, text) for text, sql in TABLE + BOOLEAN_AGGREGATES + PLUS]


def _assert_same_values(value_tables, sql, text):
    typing, from_sql, from_ibis = _both(value_tables, sql, text)
    if sql in VALUES_DIFFER:
        assert from_sql != from_ibis, f"{sql} now agrees: {VALUES_DIFFER[sql]}"
        return
    if sql in APPROXIMATE:
        assert from_sql == pytest.approx(from_ibis, rel=0.05)
        return
    assert from_sql == from_ibis, (
        f"\n typing:   {typing}\n Ossie SQL {sql!r}:\n   {from_sql}"
        f"\n Ibis {text!r}:\n   {from_ibis}")


@pytest.mark.parametrize(("sql", "text"), EXPORT_VALUE_CASES,
                         ids=[c[0] for c in EXPORT_VALUE_CASES])
def test_an_exported_expression_computes_what_its_sql_computes(value_tables, sql, text):
    """Export: the Ossie SQL of each row of test_sql_to_ibis.TABLE, and the Ibis text
    export writes for it."""
    assert sql_to_ibis.translate(sql, "OSSIE_SQL_2026") == (text, None)
    _assert_same_values(value_tables, sql, text)


@pytest.mark.parametrize(("sql", "text"), IMPORT_VALUE_CASES,
                         ids=[c[1] for c in IMPORT_VALUE_CASES])
def test_an_imported_expression_computes_what_its_ibis_computes(value_tables, sql, text):
    """Import: the Ibis text of each row of the tables in test_ibis_to_sql.py, and the
    Ossie SQL import writes for it."""
    assert ibis_to_sql.translate(text) == (sql, None)
    _assert_same_values(value_tables, sql, text)


def test_the_value_rows_can_tell_lookalikes_apart(value_tables):
    """The data is only useful if a wrong translation changes an answer on it."""
    lookalikes = [
        ("AVG(amount)", "_.amount.sum()"), ("STDDEV_POP(amount)", "_.amount.std()"),
        ("VARIANCE(amount)", "_.amount.var(how='pop')"),
        ("COUNT(amount)", "_.count()"), ("COUNT(DISTINCT cust)", "_.cust.count()"),
        ("SUBSTRING(s, 2, 3)", "_.s.substr(2, 3)"), ("a NOT IN (1, -2)", "_.a.isin([1, -2])"),
        ("a IS NULL", "_.a.notnull()"), ("EXTRACT(DAY FROM ts)", "_.ts.month()"),
        ("MINUTE(ts)", "_.ts.second()"), ("HOUR(ts)", "_.ts.minute()"),
        ("DATE_TRUNC('hour', ts)", "_.ts.truncate('D')"),
        ("CAST(x AS BIGINT)", "_.x.cast('float64')"), ("TRIM(s)", "_.s"),
        ("a = 1 AND b = 2 OR c = 3", "(_.a == 1) & ((_.b == 2) | (_.c == 3))"),
        ("a - (b - c)", "_.a - _.b - _.c"), ("SUM(x) / COUNT(*)", "_.x.mean()"),
        ("SUM(CAST(a > 1 AS INT))", "(_.a > 1).ifelse(1, 0).mean()"),
        ("AVG(CAST(a > 1 AS INT))", "(_.a > 1).ifelse(1, 0).mean()"),
        ("ROUND(x)", "_.x.floor()"), ("a % 2 = 0", "_.a % 2 == 1"),
        ("EXTRACT(WEEK FROM ts)", "_.ts.month()"), ("COALESCE(a, b, 0)", "_.a.coalesce(0)"),
    ]
    for sql, text in lookalikes:
        _, from_sql, from_ibis = _both(value_tables, sql, text)
        assert from_sql != from_ibis, f"{sql} and {text} give the same values"
