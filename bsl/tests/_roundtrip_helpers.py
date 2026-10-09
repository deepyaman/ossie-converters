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

"""Shared model builders and round-trip assertions for the property tests.

Free of any third-party test dependency (no hypothesis, no pytest) so the same
generation and assertion logic runs two ways: driven by Hypothesis strategies
(test_roundtrip_properties.py) and by a plain seeded `random.Random` (`RandomRnd`,
used by test_roundtrip.py). Both implement the small `Rnd` interface
(chance/count/pick/text/colname), so the generated model space is the same.

The builders generate inside the *round-trippable subset*: shapes the converter
reproduces exactly. Losses the README documents (cross-dataset and window metrics,
composite keys, multi-column joins, relationship names) are left to the unit tests.
Expressions are written by running the converter's own translators over canonical
Ibis text, so the expected spelling is never restated here.
"""

import copy
import json
import random
import string
import warnings

from _ossie_gate import assert_ossie_is_valid

from ossie_bsl import convert_bsl_to_ossie, convert_ossie_to_bsl, ibis_to_sql
from ossie_bsl._common import OSSIE_VERSION, VENDOR, dump_yaml, load_yaml
from ossie_bsl.sql_to_ibis import name_ref

_GRAINS = ["TIME_GRAIN_DAY", "TIME_GRAIN_MONTH", "month", "year"]
_DATATYPES = ["String", "Integer", "Decimal", "Date", "DateTime", "Boolean"]


class RandomRnd:
    """The `Rnd` interface backed by a seeded `random.Random`."""

    def __init__(self, seed):
        self.r = random.Random(seed)

    def chance(self, p=0.5):
        return self.r.random() < p

    def count(self, lo, hi):
        return self.r.randint(lo, hi)

    def pick(self, seq):
        return self.r.choice(list(seq))

    def text(self):
        # Alphanumeric with optional interior spaces: preserved verbatim by YAML.
        alnum = string.ascii_letters + string.digits
        body = "".join(self.r.choice(alnum + " ") for _ in range(self.r.randint(0, 10)))
        return (self.r.choice(alnum) + body).strip() or "x"

    def colname(self):
        first = self.r.choice(string.ascii_lowercase + "_")
        rest = "".join(self.r.choice(string.ascii_lowercase + string.digits + "_")
                       for _ in range(self.r.randint(0, 7)))
        return first + rest


class _Names:
    """Hands out globally unique names with a given prefix."""

    def __init__(self):
        self._n = {}

    def next(self, prefix):
        i = self._n.get(prefix, 0)
        self._n[prefix] = i + 1
        return f"{prefix}{i}"


def _columns(rnd, n):
    """`n` distinct column names."""
    seen = []
    while len(seen) < n:
        c = rnd.colname()
        if c not in seen:
            seen.append(c)
    return seen


def _scalar(rnd, col):
    ref = name_ref(col)
    return rnd.pick([ref, f"{ref}.lower()", f"{ref}.year()", f"({ref} > 1).ifelse('a', 'b')",
                     f"{ref} + 1", f"{ref}.truncate('M')"])


def _aggregate(rnd, col):
    ref = name_ref(col)
    return rnd.pick(["_.count()", f"{ref}.sum()", f"{ref}.mean()", f"{ref}.nunique()",
                     f"{ref}.max()", f"{ref}.std(how='pop')"])


# --- Boring Semantic Layer builder (for BSL -> Ossie -> BSL) ----------------------

def build_bsl(rnd):
    names = _Names()
    doc = {}
    if rnd.chance(0.2):
        doc["profile"] = rnd.pick(["dev", {"type": "duckdb", "database": ":memory:"}])
    models = []
    for _ in range(rnd.count(1, 4)):
        mname = names.next("m")
        cfg = {"table": rnd.colname()}
        if rnd.chance(0.4):
            cfg["database"] = rnd.pick([rnd.colname(), [rnd.colname(), rnd.colname()]])
        if rnd.chance(0.15):
            cfg["profile"] = rnd.text()
        if rnd.chance(0.5):
            cfg["description"] = rnd.text()
        if rnd.chance(0.15):
            cfg["filter"] = f"{name_ref(rnd.colname())} != 'x'"
        dims = _bsl_dimensions(rnd, names)
        if dims:
            cfg["dimensions"] = dims
        measures, calcs = _bsl_measures(rnd, names)
        if measures:
            cfg["measures"] = measures
        if calcs:
            cfg["calculated_measures"] = calcs
        joins = _bsl_joins(rnd, names, models)
        if joins:
            cfg["joins"] = joins
        doc[mname] = cfg
        models.append(mname)
    return doc


def _bsl_dimensions(rnd, names):
    dims = {}
    for col in _columns(rnd, rnd.count(0, 4)):
        expr = _scalar(rnd, col)
        if expr == name_ref(col) + " + 1" and rnd.chance(0.3):
            expr = name_ref(col) + "+1"  # non-canonical spacing, kept verbatim
        if rnd.chance(0.4):
            dims[names.next("d")] = expr
            continue
        entry = {"expr": expr}
        if rnd.chance(0.4):
            entry["description"] = rnd.text()
        if rnd.chance(0.25):
            entry["is_entity"] = rnd.chance(0.8)
        if rnd.chance(0.3):
            entry["is_time_dimension"] = rnd.chance(0.8)
            if rnd.chance(0.5):
                entry["smallest_time_grain"] = rnd.pick(_GRAINS)
        if rnd.chance(0.15):
            entry["is_event_timestamp"] = True
        if rnd.chance(0.1):
            entry["derived_dimensions"] = ["year", "month"]
        if rnd.chance(0.2):
            entry["metadata"] = {"format": rnd.text()}
        dims[names.next("d")] = entry
    if rnd.chance(0.1):
        dims[names.next("d")] = "_.address.city"  # parked: nested access
    return dims


def _bsl_measures(rnd, names):
    measures = {}
    pool = ["n", "total", "avg_x", "units"]  # shared across models: name collisions
    for mname in pool[:rnd.count(0, 3)]:
        expr = _aggregate(rnd, rnd.colname())
        if rnd.chance(0.5):
            measures[mname] = expr
        else:
            entry = {"expr": expr}
            if rnd.chance(0.5):
                entry["description"] = rnd.text()
            if rnd.chance(0.3):
                entry["metadata"] = {"unit": rnd.text()}
            measures[mname] = entry
    calcs = {}
    if len(measures) >= 2 and rnd.chance(0.6):
        a, b = list(measures)[:2]
        calcs[names.next("c")] = (f"{name_ref(a, calculated=True)} / "
                                  f"{name_ref(b, calculated=True)}")
    if measures and rnd.chance(0.1):
        a = next(iter(measures))
        calcs[names.next("c")] = f"_.{a} / _.all(_.{a})"  # parked: percent of total
    return measures, calcs


def _bsl_joins(rnd, names, earlier):
    joins = {}
    for target in earlier:
        if not rnd.chance(0.4):
            continue
        alias = target if (target not in joins and rnd.chance(0.6)) else names.next("j")
        join = {"model": target}
        if rnd.chance(0.85):
            join["type"] = rnd.pick(["one", "one", "many"])
        join["left_on"] = rnd.colname()
        join["right_on"] = rnd.colname()
        if rnd.chance(0.1):
            join["how"] = "left"
        joins[alias] = join
    if earlier and rnd.chance(0.1):
        joins[names.next("j")] = {"model": rnd.pick(earlier), "type": "cross"}  # parked
    return joins


# --- Ossie builder (for Ossie -> BSL -> Ossie) -----------------------------------

def _sql(text, **kwargs):
    sql, why = ibis_to_sql.translate(text, **kwargs)
    assert why is None, (text, why)
    return sql


def _expression(sql):
    return {"dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}


def build_ossie(rnd):
    names = _Names()
    datasets, relationships, metrics = [], [], []
    for _ in range(rnd.count(1, 3)):
        dname = names.next("ds")
        parts = [rnd.colname() for _ in range(rnd.count(1, 3))]
        ds = {"name": dname, "source": ".".join(parts)}
        fields, bare = [], []
        for col in _columns(rnd, rnd.count(0, 4)):
            text = _scalar(rnd, col)
            field = {"name": names.next("f"), "expression": _expression(_sql(text))}
            if text == name_ref(col):
                bare.append(col)
            if rnd.chance(0.3):
                field["dimension"] = {"is_time": rnd.chance(0.6)}
            if rnd.chance(0.25):
                field["label"] = rnd.text()
            if rnd.chance(0.4):
                field["description"] = rnd.text()
            if rnd.chance(0.4):
                field["datatype"] = rnd.pick(_DATATYPES)
            if rnd.chance(0.2):
                field["ai_context"] = rnd.pick([rnd.text(), {"synonyms": [rnd.text()]}])
            fields.append(field)
        if bare and rnd.chance(0.5):
            ds["primary_key"] = [rnd.pick(bare)]
        if rnd.chance(0.4):
            ds["description"] = rnd.text()
        if fields:
            ds["fields"] = fields
        for target in datasets:
            if rnd.chance(0.4):
                key = (target.get("primary_key") or [rnd.colname()])[0]
                relationships.append({
                    "name": f"{dname}_to_{target['name']}", "from": dname,
                    "to": target["name"], "from_columns": [rnd.colname()],
                    "to_columns": [key]})
        datasets.append(ds)
        metrics.extend(_ossie_metrics(rnd, names, dname, single=False))
    if len(datasets) == 1 and rnd.chance(0.5):
        metrics.append({"name": names.next("metric"),
                        "expression": _expression("COUNT(*)")})
    model = {"version": OSSIE_VERSION, "name": "generated", "datasets": datasets}
    if relationships:
        model["relationships"] = relationships
    if metrics:
        model["metrics"] = metrics
    return model


def _ossie_metrics(rnd, names, dname, single):
    out = []
    for _ in range(rnd.count(0, 3)):
        text = _aggregate(rnd, rnd.colname())
        if text == "_.count()":
            continue  # COUNT(*) is placeable only in a one-dataset model
        metric = {"name": names.next("metric"),
                  "expression": _expression(_sql(text, qualifier=dname))}
        if rnd.chance(0.4):
            metric["description"] = rnd.text()
        if rnd.chance(0.3):
            metric["datatype"] = "Decimal"
        out.append(metric)
    if len(out) >= 2 and rnd.chance(0.5):
        a, b = out[0]["name"], out[1]["name"]
        sql = _sql(f"_.{a} / _.{b}", calculated=True, measure_names={a: a, b: b})
        out.append({"name": names.next("metric"), "expression": _expression(sql)})
    return out


# --- Round-trip assertions ---------------------------------------------------------

def _quiet(fn, *args, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return fn(*args, **kwargs)


def assert_bsl_roundtrip(doc):
    """A BSL file survives BSL -> Ossie -> BSL unchanged, and the Ossie in between is
    valid and stable under a second cycle."""
    text = dump_yaml(doc)
    ossie = _quiet(convert_bsl_to_ossie, text, model_name="generated")
    assert_ossie_is_valid(ossie, "generated")
    bsl = _quiet(convert_ossie_to_bsl, ossie)
    assert load_yaml(bsl) == load_yaml(text)
    # Export lists a join target before the model that joins it, so the second
    # import may order datasets and metrics differently; nothing else changes.
    again = _quiet(convert_bsl_to_ossie, bsl, model_name="generated")
    assert (by_name_model(canon(load_yaml(again)))
            == by_name_model(canon(load_yaml(ossie))))


def assert_ossie_roundtrip(model):
    """An Ossie model survives Ossie -> BSL -> Ossie with only the BSL stash added."""
    text = dump_yaml(model)
    assert_ossie_is_valid(text, "generated")
    bsl = _quiet(convert_ossie_to_bsl, text)
    back = _quiet(convert_bsl_to_ossie, bsl, model_name=model["name"])
    assert_ossie_is_valid(back, "generated")
    assert by_name_model(strip_bsl(load_yaml(back))) == by_name_model(load_yaml(text))
    assert load_yaml(_quiet(convert_ossie_to_bsl, back)) == load_yaml(bsl)


def strip_bsl(model):
    """Remove every BORING_SEMANTIC_LAYER stash entry (what export adds)."""
    model = copy.deepcopy(model)

    def walk(node):
        if isinstance(node, dict):
            exts = node.get("custom_extensions")
            if isinstance(exts, list):
                kept = [e for e in exts if e.get("vendor_name") != VENDOR]
                if kept:
                    node["custom_extensions"] = kept
                else:
                    node.pop("custom_extensions")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(model)
    return model


def by_name_model(model):
    """Order-insensitive view of a model: datasets, relationships and metrics keyed by
    name (export reorders datasets by join dependency and groups metrics by model)."""
    model = copy.deepcopy(model)
    for key in ("datasets", "relationships", "metrics"):
        if key in model:
            model[key] = {item["name"]: item for item in model[key]}
    return model


def canon(obj):
    obj = copy.deepcopy(obj)

    def walk(node):
        if isinstance(node, dict):
            for ext in node.get("custom_extensions") or []:
                if isinstance(ext.get("data"), str):
                    ext["data"] = json.loads(ext["data"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(obj)
    return obj
