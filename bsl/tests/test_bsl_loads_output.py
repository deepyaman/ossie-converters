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

import sqlglot  # noqa: E402
from _util import FIXTURES, TPCDS, load_fixture  # noqa: E402
from boring_semantic_layer import from_config  # noqa: E402
from boring_semantic_layer.errors import DefinitionError  # noqa: E402
from boring_semantic_layer.safe_eval import SAFE_METHOD_CALLS, safe_eval  # noqa: E402
from sqlglot import exp  # noqa: E402
from test_ibis_to_sql import TABLE  # noqa: E402

from ossie_bsl import convert_ossie_to_bsl, ibis_to_sql, sql_to_ibis  # noqa: E402
from ossie_bsl._common import load_yaml  # noqa: E402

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
FIRED = set()


@pytest.mark.parametrize(("label", "text", "types"), ORACLE_CASES,
                         ids=[c[0] for c in ORACLE_CASES])
def test_ibis_compiles_each_expression_to_the_converters_sql(label, text, types):
    ours, why = ibis_to_sql.translate(text)
    assert why is None
    schema = {c: types[c] for c in _referenced_columns(text) if c in types}
    theirs = _normalize(_ibis_sql(text, schema), FIRED)
    mine = _normalize(sqlglot.parse_one(ours), FIRED)
    assert mine == theirs, f"\n converter: {mine.sql()}\n ibis:      {theirs.sql()}"


def test_every_normalization_rule_was_needed():
    # Runs after the parametrized oracle cases (pytest keeps file order).
    assert len(FIRED) == len(RULES), sorted({n for n, _, _ in RULES} - FIRED)
