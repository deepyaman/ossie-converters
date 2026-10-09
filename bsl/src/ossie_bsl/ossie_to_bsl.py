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

"""Apache Ossie semantic model -> Boring Semantic Layer YAML.

Each dataset becomes a BSL model, ordered so every join target precedes the model
that joins it (BSL applies joins in file order, so a nested join only resolves
against a model that was already joined). Fields become dimensions; a metric over one
dataset becomes a measure on that model, and a metric over other metrics becomes a
calculated measure; a relationship becomes a join declared on its `from` dataset.
Expressions are translated to Ibis deferred text by `sql_to_ibis`.

Ossie attributes BSL has no key for (label, datatype, ai_context, the original
expression when the translation does not reproduce it) travel in each entry's
`metadata.ossie`; the BORING_SEMANTIC_LAYER stash written by import is replayed.
Anything else that cannot be represented is dropped with a warning.
"""

import copy

from sqlglot import exp

from . import ibis_to_sql, sql_to_ibis
from ._common import (
    DIALECT_ANSI,
    METADATA_KEY,
    OSSIE_VERSION,
    ConversionError,
    dump_yaml,
    foreign_vendor_extensions,
    is_query_source,
    load_yaml,
    pick_expression,
    read_stash,
    require_str,
    split_source,
    warn,
)


def convert_ossie_to_bsl(ossie_yaml_str):
    """Convert an Apache Ossie YAML string to a Boring Semantic Layer YAML string.

    Information BSL cannot hold is dropped with a warning (see README.md).
    """
    root = load_yaml(ossie_yaml_str)
    if not isinstance(root, dict):
        raise ConversionError("Invalid Apache Ossie YAML: expected a mapping at the root")
    version = str(root.get("version", ""))
    if version != OSSIE_VERSION:
        raise ConversionError(
            f"Unsupported Apache Ossie version '{version}'. Supported: {OSSIE_VERSION}")
    if "semantic_model" in root:
        raise ConversionError(
            "Legacy 'semantic_model' wrappers are not supported; "
            "place the model properties directly at the document root")
    if "dialects" in root or "vendors" in root:
        raise ConversionError("Root dialects and vendors are not supported by the Ossie spec")
    if not isinstance(root.get("name"), str):
        raise ConversionError("Ossie model requires a string 'name' at the document root")
    return dump_yaml(_Exporter(root).run())


class _Exporter:
    def __init__(self, model):
        self.model = model
        datasets = model.get("datasets") or []
        if not isinstance(datasets, list) or not datasets:
            raise ConversionError(f"Model '{model['name']}' has no datasets")
        self.datasets = {}
        for ds in datasets:
            name = require_str(ds, "name", "dataset")
            if name in self.datasets:
                raise ConversionError(f"duplicate dataset name '{name}'")
            if name == "profile":
                raise ConversionError(
                    "a dataset named 'profile' collides with the Boring Semantic Layer "
                    "top-level profile key")
            self.datasets[name] = ds
        self.out = {name: {} for name in self.datasets}
        # Model names in the order they are emitted, filled by _order().
        self.order = []

    def run(self):
        self._warn_model_level()
        for name, ds in self.datasets.items():
            self._convert_dataset(name, ds)
        self._convert_metrics()
        edges = self._convert_relationships()
        self._restore_parked()
        self._order(edges)

        doc = {}
        stash = read_stash(self.model)
        if "profile" in stash:
            doc["profile"] = stash["profile"]
        for name in self.order:
            doc[name] = _ordered_model(self.out[name])
        return doc

    # -- model level ---------------------------------------------------------
    def _warn_model_level(self):
        model = self.model
        if model.get("description"):
            warn("model", "description dropped (a Boring Semantic Layer file has no "
                 "model-level description)")
        if model.get("ai_context"):
            warn("model", "ai_context dropped")
        for ext in foreign_vendor_extensions(model):
            warn("model", f"{ext.get('vendor_name')} custom_extensions dropped")

    # -- datasets and fields -------------------------------------------------
    def _convert_dataset(self, name, ds):
        out = self.out[name]
        stash = read_stash(ds)
        source = require_str(ds, "source", f"dataset '{name}'")
        if is_query_source(source):
            raise ConversionError(
                f"dataset '{name}': source is a query; a Boring Semantic Layer model "
                "reads a table")
        if "table" in stash:
            database, table = stash.get("database"), stash["table"]
        else:
            database, table = split_source(source)
        out["table"] = table
        if database is not None:
            out["database"] = database
        for key in ("profile",):
            if key in stash:
                out[key] = stash[key]
        if ds.get("description") is not None:
            out["description"] = ds["description"]
        if "filter" in stash:
            out["filter"] = stash["filter"]
        scope = f"dataset '{name}'"
        if ds.get("ai_context"):
            warn(scope, "ai_context dropped")
        for ext in foreign_vendor_extensions(ds):
            warn(scope, f"{ext.get('vendor_name')} custom_extensions dropped")
        if ds.get("unique_keys"):
            warn(scope, "unique_keys dropped (Boring Semantic Layer has no unique keys)")

        entity = self._entity_field(name, ds)
        dims = {}
        for field in ds.get("fields") or []:
            fname = require_str(field, "name", f"{scope} field")
            dim = self._convert_field(name, field, is_entity=(fname == entity))
            if dim is not None:
                dims[fname] = dim
        if dims:
            out["dimensions"] = dims

    def _entity_field(self, name, ds):
        """The field a single-column primary key marks `is_entity`, or None."""
        pk = ds.get("primary_key")
        if not pk:
            return None
        scope = f"dataset '{name}'"
        if len(pk) != 1:
            warn(scope, f"composite primary_key {pk} dropped (is_entity marks one column)")
            return None
        for field in ds.get("fields") or []:
            sql, dialect = pick_expression(field.get("expression"))
            if sql is None:
                continue
            tree = _parse(sql, dialect)
            if (isinstance(tree, exp.Column) and tree.name == pk[0]
                    and tree.table in ("", name)):
                return field.get("name")
        warn(scope, f"primary_key {pk} matches no field over that column; dropped")
        return None

    def _convert_field(self, dataset, field, *, is_entity):
        scope = f"{dataset}.{field['name']}"
        stash = read_stash(field)
        expression = field.get("expression")
        sql, dialect = pick_expression(expression)
        if sql is None:
            warn(scope, "no SQL dialect this converter reads; field dropped")
            return None
        text, why = sql_to_ibis.translate(sql, dialect, strip_table=dataset)
        if why is not None:
            warn(scope, f"expression not translated ({why}); field dropped")
            return None
        back = ibis_to_sql.translate(text)[0]
        text = _stashed_text(stash, text, back)

        entry = {"expr": text}
        if field.get("description") is not None:
            entry["description"] = field["description"]
        if is_entity or "is_entity" in stash:
            entry["is_entity"] = stash.get("is_entity", True)
        if "is_event_timestamp" in stash:
            entry["is_event_timestamp"] = stash["is_event_timestamp"]
        ossie = {}
        dimension = field.get("dimension")
        if _is_time(dimension, field.get("datatype")):
            entry["is_time_dimension"] = True
        elif "is_time_dimension" in stash:
            entry["is_time_dimension"] = stash["is_time_dimension"]
        if dimension != {"is_time": True} and (dimension is not None
                                               or entry.get("is_time_dimension")):
            # The object itself, or None for "absent" when the time role came from a
            # temporal datatype, so import does not invent a `dimension`.
            ossie["dimension"] = copy.deepcopy(dimension)
        for key in ("smallest_time_grain", "derived_dimensions"):
            if key in stash:
                entry[key] = stash[key]
        for key in ("label", "datatype", "ai_context"):
            if field.get(key) is not None:
                ossie[key] = copy.deepcopy(field[key])
        self._ossie_metadata(ossie, field, expression, sql, dialect, back)
        return _finish_entry(entry, stash, ossie)

    @staticmethod
    def _ossie_metadata(ossie, obj, expression, sql, dialect, back):
        foreign = foreign_vendor_extensions(obj)
        if foreign:
            ossie["custom_extensions"] = copy.deepcopy(foreign)
        # The translation is lossy in spelling (EXTRACT vs YEAR, || vs +, quoting) and
        # drops every dialect but one, so the original travels whenever re-translating
        # the BSL text would not reproduce it.
        dialects = expression.get("dialects") or []
        if back != sql or dialect != DIALECT_ANSI or len(dialects) != 1:
            ossie["expression"] = copy.deepcopy(expression)

    # -- metrics -------------------------------------------------------------
    def _convert_metrics(self):
        metrics = self.model.get("metrics") or []
        names = {require_str(m, "name", "metric") for m in metrics}
        # metric name -> (model, BSL measure name), for the measures placed so far.
        self.placed = {}
        calculated = []
        for metric in metrics:
            plan = self._place_metric(metric, names)
            if plan is None:
                continue
            if plan[0] == "calculated":
                calculated.append((metric, plan[1]))
            else:
                self._emit_measure(metric, plan[1])
        # A calculated measure may reference another; place them until none is left
        # that resolves.
        pending = calculated
        while pending:
            remaining = []
            for metric, refs in pending:
                owners = {self.placed[r][0] for r in refs if r in self.placed}
                if all(r in self.placed for r in refs) and len(owners) == 1:
                    self._emit_measure(metric, owners.pop(), calculated=True)
                else:
                    remaining.append((metric, refs))
            if len(remaining) == len(pending):
                for metric, refs in remaining:
                    owners = {self.placed[r][0] for r in refs if r in self.placed}
                    reason = ("references metrics on more than one model"
                              if len(owners) > 1 else
                              "references a metric that was not exported")
                    warn(f"metric '{metric['name']}'",
                         f"calculated measure {reason}; dropped")
                break
            pending = remaining

    def _place_metric(self, metric, metric_names):
        """Decide where a metric goes: ("measure", model) or ("calculated", refs), or
        None (warned and dropped)."""
        name = metric["name"]
        scope = f"metric '{name}'"
        stash = read_stash(metric)
        sql, dialect = pick_expression(metric.get("expression"))
        if sql is None:
            warn(scope, "no SQL dialect this converter reads; dropped")
            return None
        try:
            tree = sql_to_ibis.parse_sql(sql, dialect)
        except sql_to_ibis.Untranslatable as e:
            warn(scope, f"expression not translated ({e}); dropped")
            return None
        if tree.find(exp.Window):
            warn(scope, "window function has no Boring Semantic Layer measure; dropped")
            return None
        columns = list(tree.find_all(exp.Column))
        qualifiers = {c.table for c in columns if c.table}
        bare = {c.name for c in columns if not c.table and not isinstance(c.this, exp.Star)}
        if bare and bare <= metric_names and not qualifiers:
            return ("calculated", sorted(bare))
        if stash.get("calculated"):
            warn(scope, "calculated measure references non-metric columns; dropped")
            return None
        if len(qualifiers) > 1:
            warn(scope, f"aggregates over several datasets ({', '.join(sorted(qualifiers))}); "
                 "a Boring Semantic Layer measure reads one model; dropped")
            return None
        if bare & metric_names:
            warn(scope, "mixes metric references and columns; dropped")
            return None
        if qualifiers:
            (owner,) = qualifiers
            if owner not in self.datasets:
                warn(scope, f"references unknown dataset '{owner}'; dropped")
                return None
            return ("measure", owner)
        owner = stash.get("model")
        if owner in self.datasets:
            return ("measure", owner)
        if len(self.datasets) == 1:
            return ("measure", next(iter(self.datasets)))
        warn(scope, "unqualified columns or COUNT(*) in a model with several datasets: "
             "no dataset to place it on; dropped")
        return None

    def _emit_measure(self, metric, owner, calculated=False):
        name = metric["name"]
        scope = f"metric '{name}'"
        stash = read_stash(metric)
        expression = metric.get("expression")
        sql, dialect = pick_expression(expression)
        measure_name = stash.get("measure_name") or name
        out = self.out[owner]
        section = "calculated_measures" if calculated else "measures"
        taken = set(out.get("measures") or {}) | set(out.get("calculated_measures") or {})
        if measure_name in taken:
            measure_name = name
        if measure_name in taken:
            warn(scope, f"name collides with another measure on '{owner}'; dropped")
            return
        if calculated:
            names = {m: n for m, (o, n) in self.placed.items() if o == owner}
            text, why = sql_to_ibis.translate(sql, dialect, names=names, calculated=True)
            back = ibis_to_sql.translate(
                text, calculated=True,
                measure_names={n: m for m, n in names.items()})[0] if text else None
        else:
            text, why = sql_to_ibis.translate(sql, dialect, strip_table=owner)
            back = ibis_to_sql.translate(text, qualifier=owner)[0] if text else None
        if why is not None:
            warn(scope, f"expression not translated ({why}); dropped")
            return
        text = _stashed_text(stash, text, back, **(
            {"calculated": True, "measure_names": {n: m for m, n in names.items()}}
            if calculated else {"qualifier": owner}))
        entry = {"expr": text}
        if metric.get("description") is not None:
            entry["description"] = metric["description"]
        ossie = {}
        for key in ("datatype", "ai_context"):
            if metric.get(key) is not None:
                ossie[key] = copy.deepcopy(metric[key])
        self._ossie_metadata(ossie, metric, expression, sql, dialect, back)
        out.setdefault(section, {})[measure_name] = _finish_entry(entry, stash, ossie)
        self.placed[name] = (owner, measure_name)

    # -- relationships -------------------------------------------------------
    def _convert_relationships(self):
        """Emit joins; return the (target, declaring model) ordering edges."""
        edges = []
        for rel in self.model.get("relationships") or []:
            name = require_str(rel, "name", "relationship")
            scope = f"relationship '{name}'"
            src, dst = require_str(rel, "from", scope), require_str(rel, "to", scope)
            for end in (src, dst):
                if end not in self.datasets:
                    raise ConversionError(f"{scope} references unknown dataset '{end}'")
            from_cols, to_cols = rel.get("from_columns") or [], rel.get("to_columns") or []
            if rel.get("ai_context"):
                warn(scope, "ai_context dropped")
            for ext in foreign_vendor_extensions(rel):
                warn(scope, f"{ext.get('vendor_name')} custom_extensions dropped")
            if len(from_cols) != 1 or len(to_cols) != 1:
                warn(scope, "multi-column join keys have no Boring Semantic Layer form "
                     "(left_on/right_on name one column); dropped")
                continue
            if src == dst:
                warn(scope, "self-join dropped (Boring Semantic Layer YAML does not "
                     "support joining a model to itself)")
                continue
            stash = read_stash(rel)
            many = stash.get("type") == "many" and stash.get("declared_on") == dst
            declaring, target = (dst, src) if many else (src, dst)
            join = {"model": target}
            if "type" not in stash or stash["type"] is not None:
                join["type"] = "many" if many else "one"
            left, right = (to_cols[0], from_cols[0]) if many else (from_cols[0], to_cols[0])
            join["left_on"], join["right_on"] = left, right
            if "how" in stash:
                join["how"] = stash["how"]
            alias = stash.get("alias") or target
            joins = self.out[declaring].setdefault("joins", {})
            base, n = alias, 2
            while alias in joins:
                alias, n = f"{base}_{n}", n + 1
            joins[alias] = join
            expected = alias if alias != target else f"{declaring}_to_{target}"
            if name != expected and name != stash.get("alias"):
                warn(scope, f"name not kept (the join is '{declaring}.joins.{alias}'; "
                     f"import names it '{expected}')")
            edges.append((target, declaring))
        return edges

    # -- parked entries and ordering -----------------------------------------
    def _restore_parked(self):
        sections = {"extra_dimensions": "dimensions", "extra_measures": "measures",
                    "extra_calculated_measures": "calculated_measures",
                    "extra_joins": "joins"}
        for name, ds in self.datasets.items():
            stash = read_stash(ds)
            for key, section in sections.items():
                for entry_name, entry in (stash.get(key) or {}).items():
                    target = self.out[name].setdefault(section, {})
                    if entry_name in target:
                        warn(f"{name}.{entry_name}", f"parked {section[:-1]} shadowed by "
                             "one of the same name; parked entry dropped")
                        continue
                    target[entry_name] = entry

    def _order(self, edges):
        """Topological order: a join target before the model that joins it, otherwise
        the Ossie dataset order."""
        names = list(self.datasets)
        after = {n: set() for n in names}
        for target, declaring in edges:
            after[declaring].add(target)
        # Parked joins may also reference models in this file.
        for name in names:
            for join in (self.out[name].get("joins") or {}).values():
                target = join.get("model") if isinstance(join, dict) else None
                if target in after and target != name:
                    after[name].add(target)
        done = []
        while len(done) < len(names):
            ready = [n for n in names if n not in done and after[n] <= set(done)]
            if not ready:
                cycle = sorted(n for n in names if n not in done)
                raise ConversionError(
                    f"relationships form a cycle among {cycle}; Boring Semantic Layer "
                    "resolves joins in file order and cannot express it")
            done.append(ready[0])
        self.order = done


# Data types for which an unset `dimension.is_time` defaults to true (core-spec).
TEMPORAL_DATATYPES = frozenset({"Date", "Time", "DateTime", "DateTimeTz"})


def _is_time(dimension, datatype):
    """A field's effective time role: `dimension.is_time`, else its datatype's default."""
    if isinstance(dimension, dict) and "is_time" in dimension:
        return dimension["is_time"] is True
    return datatype in TEMPORAL_DATATYPES


def _parse(sql, dialect):
    try:
        return sql_to_ibis.parse_sql(sql, dialect)
    except sql_to_ibis.Untranslatable:
        return None


def _stashed_text(stash, text, back, **context):
    """The BSL text import read, when it still means what `text` means."""
    original = stash.get("expr")
    if isinstance(original, str) and ibis_to_sql.translate(original, **context)[0] == back:
        return original
    return text


def _finish_entry(entry, stash, ossie):
    metadata = dict(stash.get("metadata") or {})
    if ossie:
        metadata[METADATA_KEY] = ossie
    if metadata or "metadata" in stash:
        entry["metadata"] = metadata
    if set(entry) == {"expr"} and not stash.get("long_form"):
        return entry["expr"]
    return entry


_MODEL_ORDER = ("table", "database", "profile", "description", "filter", "dimensions",
                "measures", "calculated_measures", "joins")


def _ordered_model(out):
    return {k: out[k] for k in _MODEL_ORDER if k in out}
