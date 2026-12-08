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

"""Boring Semantic Layer YAML -> Apache Ossie semantic model.

A BSL file is a mapping of model name -> model (plus an optional top-level
`profile`). Each model becomes an Ossie dataset; its dimensions become fields, its
measures and calculated measures become dataset-scoped metrics, and its joins become
relationships. Expressions are Ibis deferred text, translated to SQL by `ibis_to_sql`
and written as an `ANSI_SQL` entry in `nonportable_dialects`.

In BSL a name is a table column first, then a measure, then a dimension, while an Ossie
field reads source columns and an Ossie metric and relationship name the dataset's
fields; `scoping` bridges the two. A join key no dimension exposes becomes a
column-only field, marked in the stash so export does not turn it into a dimension.

What Ossie has no slot for is stashed in a BORING_SEMANTIC_LAYER
`nonportable_extensions` entry on the nearest object (see README.md), and an entry
whose expression cannot be translated is parked whole in its dataset's stash, so export
reproduces the file. Entries BSL itself ignores (unknown dimension/measure keys) are
dropped with a warning.
"""

import copy

from . import ibis_to_sql, sql_to_ibis
from ._common import (
    BSL_MODEL_KEYS,
    DEFAULT_MODEL_NAME,
    DIALECT_ANSI,
    DIALECT_OSSIE_SQL,
    METADATA_KEY,
    OSSIE_VERSION,
    ConversionError,
    dump_yaml,
    expression_of,
    join_source,
    list_of,
    load_yaml,
    optional,
    pick_expression,
    require_str,
    split_source,
    warn,
    write_stash,
)
from .scoping import DatasetScope, DimensionScope, join_key_columns

# Keys of a dimension / measure entry in dict form that BSL reads.
DIMENSION_KEYS = frozenset({
    "expr", "description", "is_entity", "is_event_timestamp", "is_time_dimension",
    "smallest_time_grain", "derived_dimensions", "metadata",
})
MEASURE_KEYS = frozenset({"expr", "description", "metadata"})
JOIN_KEYS = frozenset({"model", "type", "left_on", "right_on", "how"})

# Ossie attributes a BSL entry carries under `metadata.ossie` (written by export).
FIELD_METADATA_KEYS = ("datatype", "label", "display_name", "ai_context", "dimension",
                       "extended_metadata", "nonportable_extensions", "expression")
METRIC_METADATA_KEYS = ("datatype", "display_name", "ai_context", "extended_metadata",
                        "nonportable_extensions", "expression", "scope")

# `metadata.ossie.scope` on a measure export wrote from a model-scoped metric.
SCOPE_MODEL = "model"

# BSL join `type` -> Ossie relationship `cardinality`, read from the declaring model
# (`from`) to the joined one (`to`). `one` says each row of the declaring model matches
# at most one joined row, which is ManyToOne, the default, so it is left unwritten.
JOIN_CARDINALITY = {"one": None, "many": "OneToMany"}


def convert_bsl_to_ossie(bsl_yaml_str, model_name=None):
    """Convert a Boring Semantic Layer YAML string to an Apache Ossie YAML string.

    `model_name` names the Ossie semantic model (a BSL file has no name of its own);
    the CLI passes the input file's stem. Information Ossie cannot hold is stashed
    or, where BSL ignores it too, dropped with a warning.
    """
    return dump_yaml(convert_document(load_yaml(bsl_yaml_str), model_name))


def convert_document(doc, model_name=None):
    """`convert_bsl_to_ossie` over parsed YAML: a BSL file as a mapping, returning the
    Ossie model as a mapping."""
    if not isinstance(doc, dict):
        raise ConversionError("a Boring Semantic Layer file must be a mapping of models")
    if model_name is not None and not isinstance(model_name, str):
        raise ConversionError("the model name must be a string")
    try:
        return _convert(doc, model_name or DEFAULT_MODEL_NAME)
    except RecursionError as e:
        raise ConversionError("the file is nested too deeply to convert") from e


def _convert(doc, model_name):
    configs = {}
    for name, cfg in doc.items():
        if name == "profile":
            continue
        if not isinstance(name, str):
            raise ConversionError(f"model name {name!r} must be a string")
        if not isinstance(cfg, dict):
            raise ConversionError(
                f"model '{name}' must be a mapping, got {type(cfg).__name__}")
        unknown = sorted(set(cfg) - BSL_MODEL_KEYS)
        if unknown:
            raise ConversionError(
                f"model '{name}' has unknown key(s) {unknown}; "
                f"accepted: {sorted(BSL_MODEL_KEYS)}")
        require_str(cfg, "table", f"model '{name}'")
        database = optional(cfg, "database", (str, list), f"model '{name}'")
        if isinstance(database, list):
            list_of(cfg, "database", str, f"model '{name}'")
        for section in ("dimensions", "measures", "calculated_measures", "joins"):
            if not isinstance(cfg.get(section) or {}, dict):
                raise ConversionError(f"model '{name}': '{section}' must be a mapping")
        configs[name] = cfg
    if not configs:
        raise ConversionError("the file defines no models")

    # Fields first: joins and measures both resolve names against them.
    columns = join_key_columns(configs)
    datasets, stashes, entities = {}, {}, {}
    for name, cfg in configs.items():
        datasets[name], stashes[name], entities[name] = _convert_dataset(
            name, cfg, columns[name])

    relationships, rel_names = [], set()
    for name, cfg in configs.items():
        relationships.extend(_convert_joins(name, cfg, configs, datasets, stashes[name],
                                            taken=rel_names))

    metrics = []
    for name, cfg in configs.items():
        local, lifted = _convert_measures(name, cfg, datasets[name], stashes[name],
                                          columns[name])
        if local:
            datasets[name]["metrics"] = local
        metrics.extend(lifted)

    for name, dataset in datasets.items():
        _finish_dataset(dataset, entities[name], _one_side_keys(name, relationships))
        write_stash(dataset, stashes[name])

    model = {"version": OSSIE_VERSION, "name": model_name,
             "datasets": list(datasets.values())}
    if relationships:
        model["relationships"] = relationships
    if metrics:
        model["metrics"] = _unique_metrics(metrics)
    if "profile" in doc:
        write_stash(model, {"profile": doc["profile"]})
    return model


# -- datasets and fields -------------------------------------------------------

def _convert_dataset(name, cfg, columns):
    table = cfg["table"]
    database = cfg.get("database")
    stash = {}
    source = join_source(database, table)
    if source is None or _split(source) != (database, table):
        # `database` (or a dotted `table`) in a shape the dotted source cannot
        # reproduce: keep both verbatim.
        parts = [] if database is None else (
            [database] if isinstance(database, str) else database)
        source = ".".join([*parts, table])
        stash["database"] = database
        stash["table"] = table
    dataset = {"name": name, "source": source}

    description = cfg.get("description")
    if description is not None:
        dataset["description"] = _text(description, f"model '{name}' description")
    for key in ("profile", "filter"):
        if key in cfg:
            stash[key] = cfg[key]
    if cfg.get("filter") is not None:
        # BSL applies it to the table before any measure is computed. Ossie has no
        # dataset-level filter, and no importer in this repository folds one into
        # the metrics, so say that the dataset is unrestricted.
        warn(name, f"filter `{cfg['filter']}` has no Ossie form; kept in the stash for "
             "Boring Semantic Layer only, so in Ossie the dataset's rows and metrics "
             "are not restricted by it")

    fields, entities = [], []
    dimensions = {str(k): v for k, v in (cfg.get("dimensions") or {}).items()}
    scope = DimensionScope({dim_name: _expr(name, "dimension", dim_name, dim_cfg)
                            for dim_name, dim_cfg in dimensions.items()}, columns)
    for dim_name, dim_cfg in dimensions.items():
        field, is_entity = _convert_dimension(name, dim_name, dim_cfg, stash, scope)
        if field is not None:
            fields.append(field)
            if is_entity:
                entities.append(field)
    if fields:
        dataset["fields"] = fields
    return dataset, stash, entities


def _finish_dataset(dataset, entities, one_side_keys):
    """Derive the primary key, then write each field's stash."""
    _derive_primary_key(dataset, entities, one_side_keys)
    _reorder(dataset, ("name", "source", "primary_key", "description", "fields",
                       "metrics"))
    for field in dataset.get("fields") or []:
        write_stash(field, field.pop("_stash"))
        if "nonportable_extensions" in field:
            field["nonportable_extensions"] = field.pop("nonportable_extensions")


def _split(source):
    try:
        return split_source(source)
    except ConversionError:
        return None


def _one_side_keys(dataset, relationships):
    """The key each relationship expects `dataset` to be unique on: its `to_columns`
    where it is the `to` of a ManyToOne, its `from_columns` where it is the `from` of
    a OneToMany."""
    keys = set()
    for rel in relationships:
        many = rel.get("cardinality") == "OneToMany"
        if rel["from" if many else "to"] == dataset:
            keys.add(tuple(rel["from_columns" if many else "to_columns"]))
    return keys


def _derive_primary_key(dataset, entities, one_side_keys):
    """A single entity dimension is the dataset's primary key; its `is_entity` stash
    entry is then redundant (export regenerates it from the key).

    Not when a join reaches this dataset's one side on another field: the key would
    not cover that relationship's columns, which the Ossie validator reports. The flag
    then stays stashed.
    """
    if len(entities) != 1:
        return
    field = entities[0]
    if any(key != (field["name"],) for key in one_side_keys):
        return
    dataset["primary_key"] = [field["name"]]
    field["_stash"].pop("is_entity", None)


def _entry(model, kind, name, cfg, known, quiet=False):
    """Split a dimension/measure entry into (expr, description, dict-form extras)."""
    scope = f"{model}.{name}"
    if isinstance(cfg, str):
        return cfg, None, None
    if not isinstance(cfg, dict):
        raise ConversionError(f"{kind} '{scope}' must be a string or a mapping")
    if "expr" not in cfg:
        raise ConversionError(f"{kind} '{scope}' must specify 'expr' in dict form")
    ignored = sorted(set(cfg) - known)
    if ignored and not quiet:
        warn(scope, f"keys {ignored} are not read by Boring Semantic Layer; dropped")
    metadata = cfg.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ConversionError(f"{kind} '{scope}': metadata must be a mapping")
    return cfg["expr"], cfg.get("description"), {k: v for k, v in cfg.items()
                                                 if k in known}


def _convert_dimension(model, name, cfg, dataset_stash, scope):
    expr, description, extras = _entry(model, "dimension", name, cfg, DIMENSION_KEYS)

    def to_ibis(sql, dialect):
        return sql_to_ibis.translate(sql, dialect, strip_table=model)[0]

    sql, why = scope.sql(name)
    stored = None
    if why is not None:
        # The Ossie expression export stored says what the text means without
        # resolving any name.
        stored = _stored_expression(cfg, expr, to_ibis)
        if stored is None:
            warn(f"{model}.{name}", f"dimension not translated ({why}); kept in the stash")
            dataset_stash.setdefault("extra_dimensions", {})[name] = cfg
            return None, False
    extras = extras or {}
    field = {"name": name,
             "expression": expression_of(sql) if stored is None else stored}
    stash = {}
    if extras.get("is_time_dimension") is True:
        field["dimension"] = {"is_time": True}
    elif "is_time_dimension" in extras:
        stash["is_time_dimension"] = extras["is_time_dimension"]
    if description is not None:
        field["description"] = _text(description, f"dimension '{model}.{name}' description")
    for key in ("is_entity", "is_event_timestamp", "smallest_time_grain",
                "derived_dimensions"):
        if key in extras:
            stash[key] = extras[key]
    if extras and set(extras) == {"expr"}:
        stash["long_form"] = True
    translated = field["expression"]
    _restore_metadata(field, extras.get("metadata"), FIELD_METADATA_KEYS, stash,
                      f"{model}.{name}", expr, to_ibis)
    if stored is None and field["expression"] is translated:
        for note in scope.notes.get(name, ()):
            warn(f"{model}.{name}", note)
    if to_ibis(*pick_expression(field["expression"])) != expr:
        stash["expr"] = expr
    field["_stash"] = stash
    return field, extras.get("is_entity") is True


def _stored_expression(cfg, expr, to_ibis):
    """The Ossie expression export stored in `metadata.ossie.expression`, while its
    export translation is still the entry's text; otherwise None."""
    metadata = cfg.get("metadata") if isinstance(cfg, dict) else None
    ossie = metadata.get(METADATA_KEY) if isinstance(metadata, dict) else None
    stored = ossie.get("expression") if isinstance(ossie, dict) else None
    if not isinstance(stored, dict):
        return None
    sql, dialect = pick_expression(stored)
    if sql is None or to_ibis(sql, dialect) != expr:
        return None
    return copy.deepcopy(stored)


def _stored_measure_sql(cfg, expr, scope):
    """For a measure whose stored Ossie expression is still current, the
    dataset-scoped SQL a measure that names it inlines (or "" when there is none);
    None when nothing current is stored."""
    metadata = cfg.get("metadata") if isinstance(cfg, dict) else None
    ossie = metadata.get(METADATA_KEY) if isinstance(metadata, dict) else None
    model_scoped = isinstance(ossie, dict) and ossie.get("scope") == SCOPE_MODEL
    stored = _stored_expression(
        cfg, expr, lambda sql, dialect: scope.metric_to_ibis(
            sql, dialect, model_scoped=model_scoped)[0])
    if stored is None:
        return None
    sql, dialect = pick_expression(stored)
    if not model_scoped and dialect in (DIALECT_OSSIE_SQL, DIALECT_ANSI):
        return sql
    return scope.metric_to_sql(expr)[0] or ""


def _restore_metadata(obj, metadata, keys, stash, scope, expr, to_ibis):
    """Move Ossie attributes out of `metadata.ossie`; keep any other keys in the stash.

    `to_ibis(sql, dialect)` is the export translation of a stored Ossie expression,
    which is restored only while it still yields the BSL `expr`. Returns False when a
    stored expression was discarded because the BSL entry has changed since export.
    """
    if not metadata:
        if metadata is not None:
            stash["metadata"] = metadata
        return True
    user = {k: v for k, v in metadata.items() if k != METADATA_KEY}
    if user or METADATA_KEY not in metadata:
        stash["metadata"] = user
    ossie = metadata.get(METADATA_KEY)
    if ossie is None:
        return True
    if not isinstance(ossie, dict):
        raise ConversionError(f"{scope}: metadata.{METADATA_KEY} must be a mapping")
    unknown = sorted(set(ossie) - set(keys))
    if unknown:
        warn(scope, f"metadata.{METADATA_KEY} keys {unknown} are not Ossie attributes; dropped")
    current = True
    for key in keys:
        if key not in ossie or key == "scope":
            continue
        value = copy.deepcopy(ossie[key])
        if key == "dimension" and value is None:
            # Export's marker for "no dimension object": the time role came from a
            # temporal datatype.
            obj.pop("dimension", None)
            continue
        if key == "expression":
            sql, dialect = pick_expression(value)
            if sql is None or to_ibis(sql, dialect) != expr:
                warn(scope, "expression changed since export; the stored Ossie "
                     "expression no longer matches it and is replaced by the translation")
                current = False
                continue
        obj[key] = value
    # Ossie key order: dimension and label come right after the expression.
    _reorder(obj, ("name", "expression", "dimension", "label", "display_name",
                   "description", "datatype", "ai_context", "extended_metadata",
                   "nonportable_extensions"))
    return current


def _reorder(obj, order):
    items = {k: obj.pop(k) for k in list(obj) if k in order}
    for k in order:
        if k in items:
            obj[k] = items.pop(k)


def _text(value, what):
    if not isinstance(value, str):
        raise ConversionError(f"{what} must be a string")
    return value


# -- measures ------------------------------------------------------------------

def _convert_measures(model, cfg, dataset, dataset_stash, columns):
    """Convert a model's measures. Returns (dataset-scoped metrics, model-scoped
    metrics): a measure is model-scoped only when export wrote it from one."""
    scope = DatasetScope(model, dataset.get("fields"),
                         untranslated=dataset_stash.get("extra_dimensions") or (),
                         columns=columns)
    taken = {f["name"] for f in dataset.get("fields") or []}
    measures = {str(k): v for k, v in (cfg.get("measures") or {}).items()}
    calcs = {str(k): v for k, v in (cfg.get("calculated_measures") or {}).items()}
    exprs = {name: _expr(model, "measure", name, mcfg) for name, mcfg in measures.items()}

    # Measure name -> its dataset-scoped SQL, which a measure that names it inlines.
    # `done` holds every measure that converted; one has no SQL to inline only when
    # its stored Ossie expression is in a form a dataset-scoped metric cannot use.
    sqls, done, refused, derived, notes = {}, set(), {}, {}, {}
    for name in measures:
        sql = _stored_measure_sql(measures[name], exprs[name], scope)
        if sql is not None:
            # Export stored what this measure means, so no name in it is resolved.
            why = None
        else:
            named, why = _named_measures(name, exprs, scope)
            if why is None and named:
                derived[name] = named
                continue
            if why is None:
                sql, why = scope.metric_to_sql(exprs[name], notes.setdefault(name, []))
        sql, why = _claim(name, sql, why, taken)
        if why is not None:
            refused[name] = why
            continue
        done.add(name)
        if sql:
            sqls[name] = sql
    # A measure written over other measures, and a calculated measure, may name a
    # measure declared later; one that names a measure which was refused is itself
    # refused. Translate until no more resolve. A calculated measure sees every
    # measure of its model, a measure only those under `measures`.
    pending = [*derived, *(n for n in calcs if n not in measures)]
    while pending:
        waiting = []
        for name in pending:
            if name in derived:
                text = exprs[name]
                usable = {n: sql for n, sql in sqls.items() if n in measures}
            else:
                text = _expr(model, "calculated measure", name, calcs[name])
                usable = sqls
            notes[name] = []
            sql, why = scope.calculated_to_sql(text, usable, notes[name])
            if why is not None and name in derived:
                named = ", ".join(f"`{n}`" for n in sorted(derived[name]))
                why = (f"it names the measure {named}, and a measure that names "
                       f"another reads measures only: {why}")
            if why is None:
                sql, why = _claim(name, sql, why, taken)
            if why is None:
                sqls[name] = sql
                done.add(name)
            else:
                refused[name] = why
                waiting.append(name)
        if len(waiting) == len(pending):
            break
        pending = waiting

    local, lifted = [], []
    for calculated, entries in ((False, measures), (True, calcs)):
        kind = "calculated measure" if calculated else "measure"
        for name, mcfg in entries.items():
            if calculated and name in measures:
                why = "a measure of the same name exists"
            else:
                why = refused.get(name) if name not in done else None
            if why is not None:
                warn(f"{model}.{name}", f"{kind} not translated ({why}); kept in the stash")
                key = "extra_calculated_measures" if calculated else "extra_measures"
                dataset_stash.setdefault(key, {})[name] = mcfg
                continue
            metric, model_scoped = _convert_measure(
                model, name, mcfg, sqls.get(name), done, scope, calculated=calculated,
                derived=name in derived and not calculated, notes=notes.get(name, ()))
            (lifted if model_scoped else local).append(metric)
    return local, lifted


def _named_measures(name, exprs, scope):
    """The measures that measure `name` reads: `(names, None)`, or `(None, reason)`
    when a name cannot be told apart.

    BSL reads `_.x` in a measure as a table column if there is one, then as the
    measure `x`. The table is known to have the column when the measure or the
    dimension called `x` reads `_.x` itself, or a join uses `x` as a key.
    """
    named = set()
    for ref in sorted(ibis_to_sql.referenced_names(exprs[name])):
        if ref == name or ref not in exprs:
            continue
        if ref in ibis_to_sql.referenced_names(exprs[ref]) or scope.is_column(ref):
            continue
        if ref in scope.trees or ref in scope.untranslated:
            return None, (f"`{ref}` is both a dimension and a measure of this model, "
                          "and a file does not say which one is meant")
        named.add(ref)
    return named, None


def _claim(name, sql, why, taken):
    """Refuse a measure whose name a field or an earlier measure already has: a
    dataset's fields and metrics share one namespace."""
    if why is None and name in taken:
        return None, "its name is already used by a dimension or measure of this model"
    if why is None:
        taken.add(name)
    return sql, why


def _expr(model, kind, name, cfg):
    return _entry(model, kind, name, cfg, MEASURE_KEYS, quiet=True)[0]


def _convert_measure(model, name, cfg, sql, measures, scope, *, calculated,
                     derived=False, notes=()):
    """Build the metric for a measure. `sql` is None only for a measure whose stored
    Ossie expression is current, which `_restore_metadata` then puts in place;
    `measures` names the measures of the model that converted."""
    kind = "calculated measure" if calculated else "measure"
    expr, description, extras = _entry(model, kind, name, cfg, MEASURE_KEYS)
    extras = extras or {}
    metric = {"name": name, "expression": expression_of(sql)}
    translated = metric["expression"]
    if description is not None:
        metric["description"] = _text(description, f"{kind} '{model}.{name}' description")
    stash = {}
    if extras and set(extras) == {"expr"}:
        stash["long_form"] = True

    def to_ibis(sql, dialect):
        return scope.metric_to_ibis(sql, dialect)[0]

    def model_to_ibis(sql, dialect):
        if calculated:
            return scope.calculated_to_ibis(sql, dialect, {n: n for n in measures})[0]
        return scope.metric_to_ibis(sql, dialect, model_scoped=True)[0]

    metadata = extras.get("metadata")
    ossie = metadata.get(METADATA_KEY) if isinstance(metadata, dict) else None
    model_scoped = isinstance(ossie, dict) and ossie.get("scope") == SCOPE_MODEL
    if isinstance(ossie, dict) and "scope" in ossie and not model_scoped:
        warn(f"{model}.{name}", f"metadata.{METADATA_KEY}.scope {ossie['scope']!r} is "
             f"not '{SCOPE_MODEL}'; ignored")
    if model_scoped and "expression" not in ossie:
        warn(f"{model}.{name}", f"metadata.{METADATA_KEY}.scope is '{SCOPE_MODEL}' but "
             "no model-scoped expression is stored; imported as a dataset-scoped metric")
        model_scoped = False
    current = _restore_metadata(metric, metadata, METRIC_METADATA_KEYS, stash,
                                f"{model}.{name}", expr,
                                model_to_ibis if model_scoped else to_ibis)
    model_scoped = model_scoped and current
    if metric["expression"] is translated:
        for note in notes:
            warn(f"{model}.{name}", note)
    if not model_scoped:
        if calculated:
            stash["calculated"] = True
        if derived:
            # Written over other measures, like a calculated measure, but declared
            # under `measures`.
            stash["derived"] = True
        if calculated or derived or to_ibis(
                *pick_expression(metric["expression"])) != expr:
            stash["expr"] = expr
    write_stash(metric, stash)
    if "nonportable_extensions" in metric:
        metric["nonportable_extensions"] = metric.pop("nonportable_extensions")
    return metric, model_scoped


def _unique_metrics(metrics):
    """Model-scoped metric names are unique across the model. Two models can each
    hold a measure export wrote from a model-scoped metric of one name only if the
    file was edited; the later one is dropped."""
    seen, out = set(), []
    for metric in metrics:
        if metric["name"] in seen:
            warn(f"metric '{metric['name']}'", "a model-scoped metric of this name "
                 "was already imported from another model; dropped")
            continue
        seen.add(metric["name"])
        out.append(metric)
    return out


# -- joins ---------------------------------------------------------------------

def _convert_joins(model, cfg, configs, datasets, dataset_stash, *, taken):
    relationships = []
    for alias, jcfg in (cfg.get("joins") or {}).items():
        alias = str(alias)
        reason = _unconvertible_join(jcfg, configs)
        if reason:
            warn(f"{model}.joins.{alias}", f"join not converted ({reason}); kept in the stash")
            dataset_stash.setdefault("extra_joins", {})[alias] = jcfg
            continue
        target = jcfg["model"]
        base = alias if alias != target else f"{model}_to_{target}"
        name, n = base, 2
        while name in taken:
            name, n = f"{base}_{n}", n + 1
        taken.add(name)
        rel = {"name": name, "from": model, "to": target,
               "from_columns": [_key_field(datasets[model], configs[model], jcfg["left_on"])],
               "to_columns": [_key_field(datasets[target], configs[target], jcfg["right_on"])]}
        cardinality = JOIN_CARDINALITY[jcfg.get("type", "one")]
        if cardinality is not None:
            rel["cardinality"] = cardinality
        stash = {}
        if alias != target:
            stash["alias"] = alias
        if "type" not in jcfg:
            stash["type"] = None
        if "how" in jcfg:
            stash["how"] = jcfg["how"]
        write_stash(rel, stash)
        relationships.append(rel)
    return relationships


def _key_field(dataset, cfg, column):
    """The field of `dataset` a join key names: a BSL join key is a column of the
    model's table, an Ossie relationship names fields.

    A dimension that passes the column through is that field. Otherwise the column is
    declared as a field of its own, marked `column_only` so export does not write it
    as a dimension.
    """
    scope = DatasetScope(dataset["name"], dataset.get("fields"))
    found = scope.field_for(column)
    if found is not None:
        return found
    taken = {str(n).casefold() for section in ("dimensions", "measures",
                                               "calculated_measures")
             for n in cfg.get(section) or {}}
    taken |= {f["name"].casefold() for f in dataset.get("fields") or []}
    name, n = column, 2
    while name.casefold() in taken:
        name, n = f"{column}_{n}", n + 1
    dataset.setdefault("fields", []).append({
        "name": name,
        "expression": expression_of(ibis_to_sql.render(ibis_to_sql.column(column))),
        "_stash": {"column_only": True},
    })
    return name


def _unconvertible_join(jcfg, configs):
    if not isinstance(jcfg, dict):
        return "not a mapping"
    unknown = sorted(set(jcfg) - JOIN_KEYS)
    if unknown:
        return f"unknown keys {unknown}"
    target = jcfg.get("model")
    if not isinstance(target, str) or target not in configs:
        return f"model {target!r} is not defined in this file"
    join_type = jcfg.get("type", "one")
    if join_type not in ("one", "many"):
        return f"type {join_type!r} has no Ossie relationship"
    if (jcfg.get("how") or "left") != "left":
        return f"how {jcfg.get('how')!r} is not supported by Boring Semantic Layer"
    for key in ("left_on", "right_on"):
        if not isinstance(jcfg.get(key), str) or not jcfg[key]:
            return f"'{key}' must be a column name"
    return None

