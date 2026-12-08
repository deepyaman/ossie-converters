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
against a model that was already joined). Fields become dimensions and a dataset's
own metrics become measures on its model. A model-scoped metric that reads one
dataset becomes a measure on that model too, and one that only evaluates a dataset's
metrics with `AGG(dataset.metric)` becomes a calculated measure; a relationship
becomes a join declared on its `from` dataset, typed by its cardinality. Expressions
are translated to Ibis deferred text by `sql_to_ibis`, after `scoping.DatasetScope`
has resolved the field names a metric uses to the table columns a BSL measure reads.

Ossie attributes BSL has no key for (label, display_name, datatype, ai_context,
extended_metadata, the original expression when the translation does not reproduce
it, and the fact that a metric was model-scoped) travel in each entry's
`metadata.ossie`; the BORING_SEMANTIC_LAYER stash written by import is replayed.
Anything else that cannot be represented is dropped with a warning.
"""

import copy

from sqlglot import exp

from . import ibis_to_sql, sql_to_ibis
from ._common import (
    DIALECT_ANSI,
    DIALECT_OSSIE_SQL,
    METADATA_KEY,
    OSSIE_VERSION,
    ConversionError,
    dump_yaml,
    expect,
    foreign_vendor_extensions,
    is_plain,
    list_of,
    load_yaml,
    optional,
    pick_expression,
    read_stash,
    require_str,
    source_of,
    split_source,
    warn,
)
from .scoping import DatasetScope, DimensionScope, join_key_columns

# `metadata.ossie.scope` on a measure written from a model-scoped metric, so import
# puts it back at the model root.
SCOPE_MODEL = "model"

# Ossie relationship `cardinality` -> BSL join `type` on the `from` model. BSL has no
# one-to-one join; `one` is the nearest (each `from` row matches at most one `to` row).
JOIN_TYPES = {"ManyToOne": "one", "OneToOne": "one", "OneToMany": "many"}


def convert_ossie_to_bsl(ossie_yaml_str):
    """Convert an Apache Ossie YAML string to a Boring Semantic Layer YAML string.

    Information BSL cannot hold is dropped with a warning (see README.md).
    """
    return dump_yaml(convert_document(load_yaml(ossie_yaml_str)))


def convert_document(root):
    """`convert_ossie_to_bsl` over parsed YAML: an Ossie model as a mapping, returning
    the BSL file as a mapping."""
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
    _check_shape(root)
    try:
        return _Exporter(root).run()
    except RecursionError as e:
        raise ConversionError("the model is nested too deeply to convert") from e


def _check_shape(model):
    """Raise a ConversionError unless every part of the document the converter reads
    has the kind of value the Ossie schema gives it. Checked once, here, so nothing
    below has to defend against a list where a mapping belongs."""
    optional(model, "description", str, "model")
    datasets = list_of(model, "datasets", dict, "model")
    for dataset in datasets:
        what = f"dataset '{require_str(dataset, 'name', 'dataset')}'"
        require_str(dataset, "source", what)
        optional(dataset, "description", str, what)
        list_of(dataset, "primary_key", str, what)
        list_of(dataset, "unique_keys", list, what)
        for kind in ("fields", "metrics"):
            for item in list_of(dataset, kind, dict, what):
                _check_item(item, f"{what} {kind[:-1]}")
        read_stash(dataset)
    for metric in list_of(model, "metrics", dict, "model"):
        _check_item(metric, "metric")
    for rel in list_of(model, "relationships", dict, "model"):
        what = f"relationship '{require_str(rel, 'name', 'relationship')}'"
        require_str(rel, "from", what)
        require_str(rel, "to", what)
        list_of(rel, "from_columns", str, what)
        list_of(rel, "to_columns", str, what)
        optional(rel, "cardinality", str, what)
        read_stash(rel)
    read_stash(model)


def _check_item(item, kind):
    """A field or a metric."""
    what = f"{kind} '{require_str(item, 'name', kind)}'"
    optional(item, "description", str, what)
    optional(item, "datatype", str, what)
    optional(item, "dimension", dict, what)
    pick_expression(optional(item, "expression", dict, what))
    stash = read_stash(item)
    for key in stash.get("metadata") or {}:
        expect(key, str, f"{what}: a stashed metadata key")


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
        self.scopes = {name: DatasetScope(name, ds.get("fields") or [])
                       for name, ds in self.datasets.items()}
        self.out = {name: {} for name in self.datasets}
        # Model names in the order they are emitted, filled by _order().
        self.order = []

    def run(self):
        self._warn_model_level()
        # Joins first: their keys tell the dimensions and measures which names are
        # table columns.
        edges = self._convert_relationships()
        self._parked = {name: self._parked_entries(name, ds)
                        for name, ds in self.datasets.items()}
        self.columns = join_key_columns({
            name: {"joins": {**self._parked[name]["joins"],
                             **(self.out[name].get("joins") or {})}}
            for name in self.datasets})
        # Per model, the fields as import will read them back from the BSL file.
        self.imported = {}
        for name, ds in self.datasets.items():
            self._convert_dataset(name, ds)
        self._convert_metrics()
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
            warn("model", f"{ext.get('vendor_name')} nonportable_extensions dropped")

    # -- datasets and fields -------------------------------------------------
    def _convert_dataset(self, name, ds):
        out = self.out[name]
        stash = read_stash(ds)
        source = require_str(ds, "source", f"dataset '{name}'")
        stashed = (stash.get("database"), stash["table"]) if "table" in stash else None
        if stashed is not None and source_of(*stashed)[0] == source:
            # What import could not spell as a dotted name, still describing the source.
            database, table = stashed
        else:
            if stashed is not None:
                warn(f"dataset '{name}'", "source has changed since import; the stashed "
                     f"database and table {stashed!r} no longer describe it and are "
                     "dropped")
            try:
                database, table = split_source(source)
            except ConversionError as e:
                raise ConversionError(f"dataset '{name}': {e}") from e
            reimported = source_of(database, table)[0]
            if "".join(reimported.split()) != "".join(source.split()):
                warn(f"dataset '{name}'", f"source {source} is written to Boring "
                     "Semantic Layer without its quoting, which a model has no slot for; "
                     f"import reads it back as {reimported}")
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
            warn(scope, f"{ext.get('vendor_name')} nonportable_extensions dropped")
        if ds.get("unique_keys"):
            warn(scope, "unique_keys dropped (Boring Semantic Layer has no unique keys)")

        entity = self._entity_field(name, ds)
        plans, kept = {}, []
        for field in ds.get("fields") or []:
            fname = require_str(field, "name", f"{scope} field")
            if fname in plans or any(fname == other["name"] for other in kept):
                warn(f"{name}.{fname}", "a field of this name is already defined on "
                     "the dataset; the later one is dropped")
                continue
            if self._is_column_only(name, field):
                # A join key import declared as a field; BSL reads the column itself.
                kept.append(field)
                continue
            plan = self._plan_field(name, field)
            if plan is not None:
                plans[fname] = plan
                kept.append(field)
        parked = self._parked[name]["dimensions"]
        dimensions = self._dimension_texts(plans, parked, self.columns[name])
        dims = {}
        for fname, plan in plans.items():
            dims[fname] = self._convert_field(plan, dimensions, is_entity=(fname == entity))
        if dims:
            out["dimensions"] = dims
        self.imported[name] = DatasetScope(
            name, kept, untranslated=set(parked) - set(plans), columns=self.columns[name])

    @staticmethod
    def _dimension_texts(plans, parked, columns):
        """The BSL text of each dimension, as a `DimensionScope` import will read.

        A dimension is written as the text import stashed while that text, read the
        way import reads it, still gives the field's SQL. A stashed text may name
        another dimension, so one that is stale can make another stale: repeat until
        none is.
        """
        texts = {name: plan["stashed"] if isinstance(plan["stashed"], str) else plan["text"]
                 for name, plan in plans.items()}
        others = {name: (entry.get("expr") if isinstance(entry, dict) else entry)
                  for name, entry in parked.items() if name not in plans}
        while True:
            scope = DimensionScope({**others, **texts}, columns)
            stale = [name for name, plan in plans.items()
                     if texts[name] != plan["text"] and scope.sql(name)[0] != plan["back"]]
            if not stale:
                return scope
            for name in stale:
                texts[name] = plans[name]["text"]
    def _is_column_only(self, dataset, field):
        """True for a field import declared only so a relationship could name a join
        key: marked `column_only`, still a plain column, and still carrying nothing a
        dimension would hold. One that has since been described or typed is exported
        as the dimension it now is."""
        return bool(
            read_stash(field).get("column_only")
            and self.scopes[dataset].column_of(field.get("name"))
            and set(field) <= {"name", "expression", "nonportable_extensions"}
            and not foreign_vendor_extensions(field))

    def _entity_field(self, name, ds):
        """The field a single-field primary key marks `is_entity`, or None."""
        pk = ds.get("primary_key")
        if not pk:
            return None
        scope = f"dataset '{name}'"
        if len(pk) != 1:
            warn(scope, f"composite primary_key {pk} dropped (is_entity marks one "
                 "dimension)")
            return None
        for field in ds.get("fields") or []:
            if field.get("name") == pk[0] and not self._is_column_only(name, field):
                return pk[0]
        warn(scope, f"primary_key {pk} names no field that becomes a dimension; dropped")
        return None

    def _plan_field(self, dataset, field):
        """Translate a field's expression, or return None (warned and dropped)."""
        scope = f"{dataset}.{field['name']}"
        expression = field.get("expression")
        sql, dialect = pick_expression(expression)
        if sql is None:
            warn(scope, "no SQL dialect this converter reads; field dropped")
            return None
        text, why = sql_to_ibis.translate(sql, dialect, strip_table=dataset)
        if why is not None:
            warn(scope, f"expression not translated ({why}); field dropped")
            return None
        # `back` is the SQL of `text` when every name in it is a table column, which
        # is what the Ossie expression says.
        return {"field": field, "scope": scope, "sql": sql, "text": text,
                "back": ibis_to_sql.translate(text)[0],
                "stashed": read_stash(field).get("expr")}

    def _convert_field(self, plan, dimensions, *, is_entity):
        field, sql = plan["field"], plan["sql"]
        field_scope = plan["scope"]
        stash = read_stash(field)
        expression = field.get("expression")
        text = dimensions.exprs[field["name"]]
        # What import will make of the text, which names the model's other dimensions
        # where the Ossie expression names columns.
        back = dimensions.sql(field["name"])[0]

        entry = {"expr": text}
        if field.get("description") is not None:
            entry["description"] = field["description"]
        if is_entity:
            # The primary key is core Ossie; a stashed flag never overrides it.
            if stash.get("is_entity", True) is not True:
                warn(f"{field_scope}", f"the stashed is_entity: {stash['is_entity']} is "
                     "dropped; the field is the dataset's primary key")
            entry["is_entity"] = True
        elif "is_entity" in stash:
            entry["is_entity"] = stash["is_entity"]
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
        for key in ("label", "display_name", "datatype", "ai_context",
                    "extended_metadata"):
            if field.get(key) is not None:
                ossie[key] = copy.deepcopy(field[key])
        self._ossie_metadata(ossie, field, expression, sql, back)
        return _finish_entry(entry, stash, ossie)

    @staticmethod
    def _ossie_metadata(ossie, obj, expression, sql, back):
        foreign = foreign_vendor_extensions(obj)
        if foreign:
            ossie["nonportable_extensions"] = copy.deepcopy(foreign)
        # The translation is lossy in spelling (EXTRACT vs YEAR, || vs +, quoting, a
        # field reference replaced by its expression) and import writes one portable
        # `sql`, so the original travels whenever re-translating the BSL text would
        # not reproduce it: a different spelling, or any dialect entry.
        if back != sql or not is_plain(expression):
            ossie["expression"] = copy.deepcopy(expression)

    # -- metrics -------------------------------------------------------------
    def _convert_metrics(self):
        # Per model: Ossie metric name -> BSL measure name, and BSL measure name ->
        # the dataset-scoped SQL import would read it as.
        self.placed = {name: {} for name in self.datasets}
        self.sqls = {name: {} for name in self.datasets}
        self.metric_names = {m.get("name") for ds in self.datasets.values()
                             for m in ds.get("metrics") or [] if isinstance(m, dict)}
        self.metric_names |= {m.get("name") for m in self.model.get("metrics") or []
                              if isinstance(m, dict)}
        for name, ds in self.datasets.items():
            self._convert_dataset_metrics(name, ds.get("metrics") or [])
        model_metrics = self.model.get("metrics") or []
        for metric in model_metrics:
            name = require_str(metric, "name", "metric")
            plan = self._place_model_metric(metric)
            if plan is not None:
                self._emit_measure(metric, *plan, model_scoped=True)

    def _convert_dataset_metrics(self, owner, metrics):
        # A calculated measure is replayed only against the measures it names, so
        # the plain ones are written first.
        replays = []
        for metric in metrics:
            name = require_str(metric, "name", f"dataset '{owner}' metric")
            scope = f"{owner}.{name}"
            stash = read_stash(metric)
            sql, dialect = pick_expression(metric.get("expression"))
            if sql is None:
                warn(scope, "no SQL dialect this converter reads; metric dropped")
                continue
            text, why = self.scopes[owner].metric_to_ibis(sql, dialect)
            if why is not None:
                reason = ("window function has no Boring Semantic Layer measure"
                          if _has_window(sql, dialect) else
                          f"expression not translated ({why})")
                warn(scope, f"{reason}; metric dropped")
                continue
            if (stash.get("calculated") or stash.get("derived")) and isinstance(
                    stash.get("expr"), str):
                replays.append((metric, text))
            else:
                self._emit_measure(metric, owner, text, False)
        while replays:
            waiting = []
            for metric, text in replays:
                stash = read_stash(metric)
                # A measure written over other measures goes back under `measures`.
                section = "calculated_measures" if stash.get("calculated") else "measures"
                # Replayed while the stashed text, read the way import reads it, still
                # exports to this metric.
                inlined = _calculated_sql(stash["expr"], self._usable(owner, section))
                if inlined is not None and self.scopes[owner].metric_to_ibis(
                        inlined, DIALECT_OSSIE_SQL)[0] == text:
                    self._emit_measure(metric, owner, text, True, section=section)
                else:
                    waiting.append((metric, text))
            if len(waiting) == len(replays):
                # No longer what import read: the metric or a measure it named has
                # changed, so it is written as an ordinary measure.
                for metric, text in waiting:
                    self._emit_measure(metric, owner, text, False)
                break
            replays = waiting

    def _usable(self, owner, section):
        """The measures an entry in `section` may name, with the SQL import reads
        each as: a calculated measure sees every measure, a measure only those
        under `measures`."""
        if section == "measures":
            plain = self.out[owner].get("measures") or {}
            return {n: sql for n, sql in self.sqls[owner].items() if n in plain}
        return self.sqls[owner]

    def _place_model_metric(self, metric):
        """Decide where a model-scoped metric goes: (model, Ibis text, calculated), or
        None (warned and dropped)."""
        scope = f"metric '{metric['name']}'"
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
        columns = [c for c in tree.find_all(exp.Column) if not isinstance(c.this, exp.Star)]
        qualifiers = {c.table for c in columns}
        if "" in qualifiers:
            warn(scope, "a model-scoped metric names fields as dataset.field; "
                 f"'{next(c.name for c in columns if not c.table)}' has no dataset; dropped")
            return None
        if len(qualifiers) > 1:
            warn(scope, f"reads several datasets ({', '.join(sorted(qualifiers))}); "
                 "a Boring Semantic Layer measure reads one model; dropped")
            return None
        if qualifiers:
            (owner,) = qualifiers
        elif len(self.datasets) == 1:
            owner = next(iter(self.datasets))
        else:
            warn(scope, "COUNT(*) in a model with several datasets: no dataset to "
                 "place it on; dropped")
            return None
        if owner not in self.datasets:
            warn(scope, f"references unknown dataset '{owner}'; dropped")
            return None
        calculated = tree.find(exp.Agg) is not None
        if calculated and dialect != DIALECT_OSSIE_SQL:
            warn(scope, f"AGG(dataset.metric) is {DIALECT_OSSIE_SQL} syntax, which a "
                 f"{dialect} expression cannot use; dropped")
            return None
        if calculated:
            text, why = self.scopes[owner].calculated_to_ibis(
                sql, dialect, self.placed[owner])
        else:
            text, why = self.scopes[owner].metric_to_ibis(
                sql, dialect, model_scoped=bool(qualifiers))
        if why is not None:
            warn(scope, f"expression not translated ({why}); dropped")
            return None
        return owner, text, calculated

    def _emit_measure(self, metric, owner, text, calculated, model_scoped=False,
                      section=None):
        name = metric["name"]
        scope = f"metric '{name}'" if model_scoped else f"{owner}.{name}"
        stash = read_stash(metric)
        expression = metric.get("expression")
        sql, dialect = pick_expression(expression)
        ambiguous = False
        out = self.out[owner]
        taken = (set(out.get("dimensions") or {}) | set(out.get("measures") or {})
                 | set(out.get("calculated_measures") or {}))
        if name in taken:
            warn(scope, f"name is already used on model '{owner}'; dropped")
            return
        if calculated and not model_scoped:
            original = stash["expr"]
            back = _calculated_sql(original, self._usable(owner, section))
            text = original
        elif calculated:
            back = _calculated_sql(text, self.sqls[owner])
        else:
            imported = self.imported[owner]
            original = stash.get("expr")
            if (isinstance(original, str) and not stash.get("calculated")
                    and not stash.get("derived")):
                # The text import stashed, while it still exports to this measure.
                read = imported.metric_to_sql(original)[0]
                if read is not None and self.scopes[owner].metric_to_ibis(
                        read, DIALECT_OSSIE_SQL)[0] == text:
                    text = original
            back = imported.metric_to_sql(text)[0]
            # A name that is also a measure of this model: BSL reads the table column,
            # which import cannot know is there, so the expression travels with it.
            ambiguous = any(not imported.is_column(n) for n in
                            ibis_to_sql.referenced_names(text) & self.metric_names - {name})
        entry = {"expr": text}
        if metric.get("description") is not None:
            entry["description"] = metric["description"]
        ossie = {}
        for key in ("display_name", "datatype", "ai_context", "extended_metadata"):
            if metric.get(key) is not None:
                ossie[key] = copy.deepcopy(metric[key])
        self._ossie_metadata(ossie, metric, expression, sql, back)
        if ambiguous:
            ossie["expression"] = copy.deepcopy(expression)
        if model_scoped:
            ossie["scope"] = SCOPE_MODEL
            ossie["expression"] = copy.deepcopy(expression)
        section = section or ("calculated_measures" if calculated else "measures")
        out.setdefault(section, {})[name] = _finish_entry(entry, stash, ossie)
        self.placed[owner][name] = name
        if ("expression" in ossie and not calculated and not model_scoped
                and dialect in (DIALECT_OSSIE_SQL, DIALECT_ANSI)):
            # Import reads a measure with a stored expression as that expression.
            self.sqls[owner][name] = sql
        elif back is not None:
            self.sqls[owner][name] = back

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
                warn(scope, f"{ext.get('vendor_name')} nonportable_extensions dropped")
            if len(from_cols) != 1 or len(to_cols) != 1:
                warn(scope, "multi-column join keys have no Boring Semantic Layer form "
                     "(left_on/right_on name one column); dropped")
                continue
            if src == dst:
                warn(scope, "self-join dropped (Boring Semantic Layer YAML does not "
                     "support joining a model to itself)")
                continue
            left = self._key_column(scope, src, from_cols[0])
            right = self._key_column(scope, dst, to_cols[0])
            if left is None or right is None:
                continue
            cardinality = rel.get("cardinality", "ManyToOne")
            if cardinality not in JOIN_TYPES:
                raise ConversionError(f"{scope}: unknown cardinality {cardinality!r}")
            if cardinality == "OneToOne":
                warn(scope, "cardinality OneToOne written as a `type: one` join (Boring "
                     "Semantic Layer has no one-to-one join); import reads it back as "
                     "ManyToOne")
            stash = read_stash(rel)
            declaring, target = src, dst
            path = _join_path(edges, target, declaring)
            if path is not None:
                # `target` already joins its way to `declaring`.
                chain = " -> ".join([declaring, *path])
                warn(scope, f"closes a cycle of joins ({chain}); Boring Semantic Layer "
                     "builds joins in file order and cannot load one; dropped")
                continue
            join = {"model": target}
            # An absent `type` means `one` to BSL; import notes when it was absent.
            if JOIN_TYPES[cardinality] != "one" or stash.get("type", "one") is not None:
                join["type"] = JOIN_TYPES[cardinality]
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

    def _key_column(self, scope, dataset, field):
        """The table column a relationship's field is, or None (warned): a BSL join
        key is a column of the model's table."""
        if field not in self.scopes[dataset].trees:
            raise ConversionError(
                f"{scope}: '{field}' is not a declared field of dataset '{dataset}'")
        column = self.scopes[dataset].column_of(field)
        if column is None:
            warn(scope, f"field '{dataset}.{field}' is computed; a Boring Semantic "
                 "Layer join key is a table column; dropped")
        return column

    # -- parked entries and ordering -----------------------------------------
    _PARKED = {"extra_dimensions": "dimensions", "extra_measures": "measures",
               "extra_calculated_measures": "calculated_measures",
               "extra_joins": "joins"}

    def _parked_entries(self, name, ds):
        """Section -> the entries import parked in the dataset's stash."""
        stash = read_stash(ds)
        return {section: dict(stash.get(key) or {})
                for key, section in self._PARKED.items()}

    def _restore_parked(self):
        for name in self.datasets:
            for section, entries in self._parked[name].items():
                for entry_name, entry in entries.items():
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
                if isinstance(target, str) and target in after and target != name:
                    after[name].add(target)
        done = []
        while len(done) < len(names):
            ready = [n for n in names if n not in done and after[n] <= set(done)]
            # Relationships never form a cycle here (the one that would close it was
            # dropped), so the only cycle left is through a join import parked, which
            # is written back as it was: BSL could not load that file either.
            done.append(ready[0] if ready else next(n for n in names if n not in done))
        self.order = done


def _join_path(edges, start, goal):
    """The models from `start` to `goal` along the joins declared so far, both ends
    included, or None when `start` does not reach `goal`. `edges` holds
    (target, declaring model) pairs."""
    paths = [[start]]
    while paths:
        path = paths.pop()
        if path[-1] == goal:
            return path
        paths.extend([*path, target] for target, declaring in edges
                     if declaring == path[-1] and target not in path)
    return None


# Data types for which an unset `dimension.is_time` defaults to true (core-spec).
TEMPORAL_DATATYPES = frozenset({"Date", "Time", "DateTime", "DateTimeTz"})


def _is_time(dimension, datatype):
    """A field's effective time role: `dimension.is_time`, else its datatype's default."""
    if isinstance(dimension, dict) and "is_time" in dimension:
        return dimension["is_time"] is True
    return datatype in TEMPORAL_DATATYPES


def _has_window(sql, dialect):
    try:
        return sql_to_ibis.parse_sql(sql, dialect).find(exp.Window) is not None
    except sql_to_ibis.Untranslatable:
        return False


def _calculated_sql(text, sqls):
    """The dataset-scoped SQL import reads a calculated measure as, or None."""
    return DatasetScope.calculated_to_sql(text, sqls)[0]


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
