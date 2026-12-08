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
composite keys, multi-column and computed join keys, relationship names) are left to
the unit tests.
Expressions are written by running the converter's own translators over canonical
Ibis text, so the expected spelling is never restated here.
"""

import copy
import random
import re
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


# The names `_Names` hands out. A column is never called one of them: a dimension
# that reads a column named like another dimension is legal, but the Ossie validator
# warns that the author may have meant the field, and the gate lets no warning pass.
_GENERATED_NAME = re.compile(r"(m|d|c|j|ds|f|metric)\d+\Z")


def _column(rnd):
    name = rnd.colname()
    return name + "_" if _GENERATED_NAME.match(name) else name


def _columns(rnd, n):
    """`n` distinct column names."""
    seen = []
    while len(seen) < n:
        c = _column(rnd)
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
            cfg["filter"] = f"{name_ref(_column(rnd))} != 'x'"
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
        expr = _aggregate(rnd, _column(rnd))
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
        join["left_on"] = _column(rnd)
        join["right_on"] = _column(rnd)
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


def _expression(rnd, sql):
    """The portable top-level `sql`, or the ANSI_SQL entry the importers write."""
    if rnd.chance(0.5):
        return {"sql": sql}
    return {"nonportable_dialects": [{"dialect": "ANSI_SQL", "expression": sql}]}


def build_ossie(rnd):
    names = _Names()
    datasets, relationships, metrics = [], [], []
    for _ in range(rnd.count(1, 3)):
        dname = names.next("ds")
        parts = [rnd.colname() for _ in range(rnd.count(1, 3))]
        ds = {"name": dname, "source": ".".join(parts)}
        # `plain` holds the fields that are a column and nothing else: the only ones
        # a BSL join can name.
        fields, plain = [], []
        for col in _columns(rnd, rnd.count(0, 4)):
            text = _scalar(rnd, col)
            field = {"name": names.next("f"), "expression": _expression(rnd, _sql(text))}
            if text == name_ref(col):
                plain.append(field["name"])
            if rnd.chance(0.3):
                field["dimension"] = {"is_time": rnd.chance(0.6)}
            if rnd.chance(0.25):
                field["label"] = rnd.text()
            if rnd.chance(0.2):
                field["display_name"] = rnd.text()
            if rnd.chance(0.4):
                field["description"] = rnd.text()
            if rnd.chance(0.4):
                field["datatype"] = rnd.pick(_DATATYPES)
            if rnd.chance(0.2):
                field["ai_context"] = rnd.pick([rnd.text(), {"synonyms": [rnd.text()]}])
            if rnd.chance(0.2):
                field["extended_metadata"] = rnd.pick(
                    [{"hidden": True}, {"group_labels": [rnd.text()]},
                     {"default_aggregation": "sum"}])
            fields.append(field)
        if fields and rnd.chance(0.5):
            # A key names a field, computed or not.
            ds["primary_key"] = [rnd.pick(plain or [f["name"] for f in fields])]
        if rnd.chance(0.4):
            ds["description"] = rnd.text()
        if fields:
            ds["fields"] = fields
        ds["_plain"] = plain
        for target in datasets:
            rel = _ossie_relationship(rnd, ds, target)
            if rel is not None and rnd.chance(0.4):
                relationships.append(rel)
        local = _ossie_dataset_metrics(rnd, ds)
        if local:
            ds["metrics"] = local
        datasets.append(ds)
        metrics.extend(_ossie_model_metrics(rnd, names, ds))
    for ds in datasets:
        del ds["_plain"]
    if len(datasets) == 1 and rnd.chance(0.5):
        metrics.append({"name": names.next("metric"),
                        "expression": _expression(rnd, "COUNT(*)")})
    model = {"version": OSSIE_VERSION, "name": "generated", "datasets": datasets}
    if relationships:
        model["relationships"] = relationships
    if metrics:
        model["metrics"] = metrics
    return model


def _ossie_relationship(rnd, ds, target):
    """A relationship from `ds` to `target` on fields a BSL join can name, or None.
    The side the cardinality calls "one" is joined on its key when it has one, as the
    validator expects."""
    many = rnd.chance(0.3)
    ends = []
    for dataset, is_one_side in ((ds, many), (target, not many)):
        key = dataset.get("primary_key")
        if key and is_one_side:
            if key[0] not in dataset["_plain"]:
                return None
            ends.append(key[0])
        elif dataset["_plain"]:
            ends.append(rnd.pick(dataset["_plain"]))
        else:
            return None
    rel = {"name": f"{ds['name']}_to_{target['name']}", "from": ds["name"],
           "to": target["name"], "from_columns": [ends[0]], "to_columns": [ends[1]]}
    if many:
        rel["cardinality"] = "OneToMany"
    return rel


def _reference(rnd, ds):
    """What a dataset-scoped metric may aggregate: a declared field by its name, or
    a column of the source as `source.column`."""
    fields = [f["name"] for f in ds.get("fields") or []]
    if fields and rnd.chance(0.6):
        return ibis_to_sql.column(rnd.pick(fields))
    return ibis_to_sql.column(_column(rnd), "source")


def _ossie_dataset_metrics(rnd, ds):
    out = []
    pool = ["n", "total", "avg_x"]  # shared across datasets: names are per dataset
    for name in pool[:rnd.count(0, 3)]:
        reference = _reference(rnd, ds)
        metric = {"name": name, "expression": _expression(
            rnd, _sql(_aggregate(rnd, "x"), columns=lambda _name, r=reference: r.copy()))}
        if rnd.chance(0.4):
            metric["description"] = rnd.text()
        if rnd.chance(0.3):
            metric["datatype"] = "Decimal"
        if rnd.chance(0.2):
            metric["display_name"] = rnd.text()
        if rnd.chance(0.2):
            metric["extended_metadata"] = {"desired_direction": "lower_is_better"}
        out.append(metric)
    return out


def _ossie_model_metrics(rnd, names, ds):
    """Model-scoped metrics that read one dataset: over its fields, and over its own
    metrics through AGG."""
    out = []
    fields = [f["name"] for f in ds.get("fields") or []]
    if fields and rnd.chance(0.4):
        text = _aggregate(rnd, "x")
        if text != "_.count()":  # COUNT(*) is placeable only in a one-dataset model
            reference = ibis_to_sql.column(rnd.pick(fields), ds["name"])
            out.append({"name": names.next("metric"), "expression": _expression(
                rnd, _sql(text, columns=lambda _name: reference.copy()))})
    local = [m["name"] for m in ds.get("metrics") or []]
    if len(local) >= 2 and rnd.chance(0.5):
        a, b = (f"AGG({ibis_to_sql.render(ibis_to_sql.column(m, ds['name']))})"
                for m in local[:2])
        # AGG is defined by OSSIE_SQL_2026 only, so this one is always the top-level
        # `sql`.
        out.append({"name": names.next("metric"), "expression": {"sql": f"{a} / {b}"}})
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
    assert by_name_model(load_yaml(again)) == by_name_model(load_yaml(ossie))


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
            exts = node.get("nonportable_extensions")
            if isinstance(exts, list):
                kept = [e for e in exts if e.get("vendor_name") != VENDOR]
                if kept:
                    node["nonportable_extensions"] = kept
                else:
                    node.pop("nonportable_extensions")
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
