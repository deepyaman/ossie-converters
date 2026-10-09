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
measures and calculated measures become metrics, and its joins become relationships.
Expressions are Ibis deferred text, translated to ANSI SQL by `ibis_to_sql`.

What Ossie has no slot for is stashed in a BORING_SEMANTIC_LAYER `custom_extensions`
entry on the nearest object (see README.md), and an entry whose expression cannot be
translated is parked whole in its dataset's stash, so export reproduces the file.
Entries BSL itself ignores (unknown dimension/measure keys) are dropped with a warning.
"""

import ast
import copy

from . import ibis_to_sql, sql_to_ibis
from ._common import (
    BSL_MODEL_KEYS,
    DEFAULT_MODEL_NAME,
    DIALECT_ANSI,
    METADATA_KEY,
    OSSIE_VERSION,
    ConversionError,
    dump_yaml,
    join_source,
    load_yaml,
    pick_expression,
    require_str,
    split_source,
    warn,
    write_stash,
)

# Keys of a dimension / measure entry in dict form that BSL reads.
DIMENSION_KEYS = frozenset({
    "expr", "description", "is_entity", "is_event_timestamp", "is_time_dimension",
    "smallest_time_grain", "derived_dimensions", "metadata",
})
MEASURE_KEYS = frozenset({"expr", "description", "metadata"})
JOIN_KEYS = frozenset({"model", "type", "left_on", "right_on", "how"})

# Ossie attributes a BSL entry carries under `metadata.ossie` (written by export).
FIELD_METADATA_KEYS = ("datatype", "label", "ai_context", "dimension",
                       "custom_extensions", "expression")
METRIC_METADATA_KEYS = ("datatype", "ai_context", "custom_extensions", "expression")


def convert_bsl_to_ossie(bsl_yaml_str, model_name=None):
    """Convert a Boring Semantic Layer YAML string to an Apache Ossie YAML string.

    `model_name` names the Ossie semantic model (a BSL file has no name of its own);
    the CLI passes the input file's stem. Information Ossie cannot hold is stashed
    or, where BSL ignores it too, dropped with a warning.
    """
    doc = load_yaml(bsl_yaml_str)
    if not isinstance(doc, dict):
        raise ConversionError("a Boring Semantic Layer file must be a mapping of models")
    model = _convert(doc, model_name or DEFAULT_MODEL_NAME)
    return dump_yaml(model)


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
        for section in ("dimensions", "measures", "calculated_measures", "joins"):
            if not isinstance(cfg.get(section) or {}, dict):
                raise ConversionError(f"model '{name}': '{section}' must be a mapping")
        configs[name] = cfg
    if not configs:
        raise ConversionError("the file defines no models")

    metric_names = _metric_names(configs)
    converted, metrics, relationships = [], [], []
    rel_names = set()
    for name, cfg in configs.items():
        dataset, stash, entities = _convert_dataset(name, cfg)
        converted.append((dataset, stash, entities))
        metrics.extend(_convert_measures(name, cfg, metric_names, stash))
        relationships.extend(
            _convert_joins(name, cfg, configs, datasets_stash=stash, taken=rel_names))
    join_keys = {}
    for rel in relationships:
        join_keys.setdefault(rel["to"], set()).add(tuple(rel["to_columns"]))
    datasets = []
    for dataset, stash, entities in converted:
        _finish_dataset(dataset, entities, join_keys.get(dataset["name"], set()))
        write_stash(dataset, stash)
        datasets.append(dataset)

    model = {"version": OSSIE_VERSION, "name": model_name, "datasets": datasets}
    if relationships:
        model["relationships"] = relationships
    if metrics:
        model["metrics"] = metrics
    if "profile" in doc:
        write_stash(model, {"profile": doc["profile"]})
    return model


# -- datasets and fields -------------------------------------------------------

def _convert_dataset(name, cfg):
    table = cfg["table"]
    database = cfg.get("database")
    stash = {}
    source = join_source(database, table)
    if source is None or _split(source) != (database, table):
        # `database` (or a dotted `table`) in a shape the dotted source cannot
        # reproduce: keep both verbatim.
        parts = [] if database is None else (
            [database] if isinstance(database, str) else list(database))
        source = ".".join([*(str(p) for p in parts), str(table)])
        stash["database"] = database
        stash["table"] = table
    dataset = {"name": name, "source": source}

    description = cfg.get("description")
    if description is not None:
        dataset["description"] = _text(description, f"model '{name}' description")
    for key in ("profile", "filter"):
        if key in cfg:
            stash[key] = cfg[key]

    fields, entities = [], []
    for dim_name, dim_cfg in (cfg.get("dimensions") or {}).items():
        field, is_entity = _convert_dimension(name, str(dim_name), dim_cfg, stash)
        if field is not None:
            fields.append(field)
            if is_entity:
                entities.append(field)
    if fields:
        dataset["fields"] = fields
    return dataset, stash, entities


def _finish_dataset(dataset, entities, join_keys):
    """Derive the primary key, then write each field's stash."""
    _derive_primary_key(dataset, entities, join_keys)
    _reorder(dataset, ("name", "source", "primary_key", "description", "fields"))
    for field in dataset.get("fields") or []:
        write_stash(field, field.pop("_stash"))
        if "custom_extensions" in field:
            field["custom_extensions"] = field.pop("custom_extensions")


def _split(source):
    try:
        return split_source(source)
    except ConversionError:
        return None


def _derive_primary_key(dataset, entities, join_keys):
    """A single entity dimension over a bare column is the dataset's primary key; its
    `is_entity` stash entry is then redundant (export regenerates it from the key).

    Not when another field reads the same column (export could not tell which one
    the key marks), nor when a join reaches this dataset on another column (the key
    would not cover that relationship's `to_columns`); the flag stays stashed.
    """
    if len(entities) != 1:
        return
    field = entities[0]
    column = _bare_column(pick_expression(field["expression"])[0])
    if column is None:
        return
    readers = [f for f in dataset.get("fields") or []
               if _bare_column(pick_expression(f["expression"])[0]) == column]
    if len(readers) != 1 or any(key != (column,) for key in join_keys):
        return
    dataset["primary_key"] = [column]
    stash = field.pop("_stash")
    stash.pop("is_entity", None)
    field["_stash"] = stash


def _bare_column(sql):
    text, why = sql_to_ibis.translate(sql, DIALECT_ANSI)
    if why is not None:
        return None
    ref = ibis_to_sql.parse_ibis(text).body
    if not _is_ref(ref):
        return None
    tree = sql_to_ibis.parse_sql(sql, DIALECT_ANSI)
    return tree.name


def _is_ref(node):
    if isinstance(node, ast.Attribute):
        return isinstance(node.value, ast.Name) and node.value.id == "_"
    if isinstance(node, ast.Subscript):
        return isinstance(node.value, ast.Name) and node.value.id == "_"
    return False


def _entry(model, kind, name, cfg, known):
    """Split a dimension/measure entry into (expr, description, dict-form extras)."""
    scope = f"{model}.{name}"
    if isinstance(cfg, str):
        return cfg, None, None
    if not isinstance(cfg, dict):
        raise ConversionError(f"{kind} '{scope}' must be a string or a mapping")
    if "expr" not in cfg:
        raise ConversionError(f"{kind} '{scope}' must specify 'expr' in dict form")
    ignored = sorted(set(cfg) - known)
    if ignored:
        warn(scope, f"keys {ignored} are not read by Boring Semantic Layer; dropped")
    metadata = cfg.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ConversionError(f"{kind} '{scope}': metadata must be a mapping")
    return cfg["expr"], cfg.get("description"), {k: v for k, v in cfg.items()
                                                 if k in known}


def _convert_dimension(model, name, cfg, dataset_stash):
    expr, description, extras = _entry(model, "dimension", name, cfg, DIMENSION_KEYS)
    sql, why = ibis_to_sql.translate(expr)
    if why is not None:
        warn(f"{model}.{name}", f"dimension not translated ({why}); kept in the stash")
        dataset_stash.setdefault("extra_dimensions", {})[name] = cfg
        return None, False
    extras = extras or {}
    field = {"name": name,
             "expression": {"dialects": [{"dialect": DIALECT_ANSI, "expression": sql}]}}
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
    _restore_metadata(field, extras.get("metadata"), FIELD_METADATA_KEYS, stash,
                      f"{model}.{name}", expr, strip_table=model)
    if "expr" not in stash and sql_to_ibis.translate(
            pick_expression(field["expression"])[0],
            pick_expression(field["expression"])[1], strip_table=model)[0] != expr:
        stash["expr"] = expr
    field["_stash"] = stash
    return field, extras.get("is_entity") is True


def _restore_metadata(obj, metadata, keys, stash, scope, expr, **context):
    """Move Ossie attributes out of `metadata.ossie`; keep any other keys in the stash."""
    if not metadata:
        if metadata is not None:
            stash["metadata"] = metadata
        return
    user = {k: v for k, v in metadata.items() if k != METADATA_KEY}
    if user or METADATA_KEY not in metadata:
        stash["metadata"] = user
    ossie = metadata.get(METADATA_KEY)
    if ossie is None:
        return
    if not isinstance(ossie, dict):
        raise ConversionError(f"{scope}: metadata.{METADATA_KEY} must be a mapping")
    unknown = sorted(set(ossie) - set(keys))
    if unknown:
        warn(scope, f"metadata.{METADATA_KEY} keys {unknown} are not Ossie attributes; dropped")
    for key in keys:
        if key not in ossie:
            continue
        value = copy.deepcopy(ossie[key])
        if key == "dimension" and value is None:
            # Export's marker for "no dimension object": the time role came from a
            # temporal datatype.
            obj.pop("dimension", None)
            continue
        if key == "expression":
            sql, dialect = pick_expression(value)
            if sql is None or sql_to_ibis.translate(sql, dialect, **context)[0] != expr:
                warn(scope, "expression changed since export; the stored Ossie "
                     "expression no longer matches it and is replaced by the translation")
                continue
        obj[key] = value
    # Ossie key order: dimension and label come right after the expression.
    _reorder(obj, ("name", "expression", "dimension", "label", "description",
                   "datatype", "ai_context", "custom_extensions"))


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

def _metric_names(configs):
    """BSL (model, measure) -> Ossie metric name. Ossie metric names are global, so a
    name used by two models becomes `<model>__<name>` on both."""
    owners = {}
    for model, cfg in configs.items():
        for section in ("measures", "calculated_measures"):
            for name in cfg.get(section) or {}:
                owners.setdefault(str(name), []).append(model)
    names, taken = {}, set()
    for model, cfg in configs.items():
        for section in ("measures", "calculated_measures"):
            for name in cfg.get(section) or {}:
                name = str(name)
                ossie = name if len(owners[name]) == 1 else f"{model}__{name}"
                base, n = ossie, 2
                while ossie in taken:
                    ossie, n = f"{base}_{n}", n + 1
                taken.add(ossie)
                names[(model, name)] = ossie
    return names


def _convert_measures(model, cfg, metric_names, dataset_stash):
    metrics = []
    for name, mcfg in (cfg.get("measures") or {}).items():
        metric = _convert_measure(model, str(name), mcfg, metric_names, dataset_stash,
                                  calculated=False, scope_names=None)
        if metric is not None:
            metrics.append(metric)

    calcs = {str(k): v for k, v in (cfg.get("calculated_measures") or {}).items()}
    if calcs:
        # A calculated measure may name any measure of its model; one that names a
        # measure which could not be translated is itself parked, so iterate until
        # the set of usable names is stable.
        usable = {n for (m, n) in metric_names if m == model}
        usable -= set(dataset_stash.get("extra_measures") or {})
        while True:
            scope_names = {n: metric_names[(model, n)] for n in usable}
            refused = {n for n, c in calcs.items() if n in usable and
                       _calc_sql(model, n, c, scope_names)[1] is not None}
            if not refused:
                break
            usable -= refused
        for name, mcfg in calcs.items():
            metric = _convert_measure(model, name, mcfg, metric_names, dataset_stash,
                                      calculated=True, scope_names=scope_names)
            if metric is not None:
                metrics.append(metric)
    return metrics


def _calc_sql(model, name, cfg, scope_names):
    expr = cfg if isinstance(cfg, str) else (cfg or {}).get("expr")
    return ibis_to_sql.translate(expr, calculated=True, measure_names=scope_names)


def _convert_measure(model, name, cfg, metric_names, dataset_stash, *, calculated,
                     scope_names):
    kind = "calculated measure" if calculated else "measure"
    expr, description, extras = _entry(model, kind, name, cfg, MEASURE_KEYS)
    if calculated:
        sql, why = ibis_to_sql.translate(expr, calculated=True, measure_names=scope_names)
        context = {"names": {v: k for k, v in scope_names.items()}, "calculated": True}
    else:
        sql, why = ibis_to_sql.translate(expr, qualifier=model)
        context = {"strip_table": model}
    if why is not None:
        warn(f"{model}.{name}", f"{kind} not translated ({why}); kept in the stash")
        key = "extra_calculated_measures" if calculated else "extra_measures"
        dataset_stash.setdefault(key, {})[name] = cfg
        return None
    extras = extras or {}
    ossie_name = metric_names[(model, name)]
    metric = {"name": ossie_name,
              "expression": {"dialects": [{"dialect": DIALECT_ANSI, "expression": sql}]}}
    if description is not None:
        metric["description"] = _text(description, f"{kind} '{model}.{name}' description")
    stash = {"model": model}
    if ossie_name != name:
        stash["measure_name"] = name
    if calculated:
        stash["calculated"] = True
    if extras and set(extras) == {"expr"}:
        stash["long_form"] = True
    _restore_metadata(metric, extras.get("metadata"), METRIC_METADATA_KEYS, stash,
                      f"{model}.{name}", expr, **context)
    picked, dialect = pick_expression(metric["expression"])
    if sql_to_ibis.translate(picked, dialect, **context)[0] != expr:
        stash["expr"] = expr
    write_stash(metric, stash)
    if "custom_extensions" in metric:
        metric["custom_extensions"] = metric.pop("custom_extensions")
    return metric


# -- joins ---------------------------------------------------------------------

def _convert_joins(model, cfg, configs, *, datasets_stash, taken):
    relationships = []
    for alias, jcfg in (cfg.get("joins") or {}).items():
        alias = str(alias)
        reason = _unconvertible_join(jcfg, configs)
        if reason:
            warn(f"{model}.joins.{alias}", f"join not converted ({reason}); kept in the stash")
            datasets_stash.setdefault("extra_joins", {})[alias] = jcfg
            continue
        target = jcfg["model"]
        join_type = jcfg.get("type", "one")
        if join_type == "many":
            from_ds, to_ds = target, model
            from_col, to_col = jcfg["right_on"], jcfg["left_on"]
        else:
            from_ds, to_ds = model, target
            from_col, to_col = jcfg["left_on"], jcfg["right_on"]
        base = alias if alias != target else f"{model}_to_{target}"
        name, n = base, 2
        while name in taken:
            name, n = f"{base}_{n}", n + 1
        taken.add(name)
        rel = {"name": name, "from": from_ds, "to": to_ds,
               "from_columns": [from_col], "to_columns": [to_col]}
        stash = {}
        if alias != target:
            stash["alias"] = alias
        if "type" not in jcfg:
            stash["type"] = None
        elif join_type == "many":
            stash["type"] = "many"
            stash["declared_on"] = model
        if "how" in jcfg:
            stash["how"] = jcfg["how"]
        write_stash(rel, stash)
        relationships.append(rel)
    return relationships


def _unconvertible_join(jcfg, configs):
    if not isinstance(jcfg, dict):
        return "not a mapping"
    unknown = sorted(set(jcfg) - JOIN_KEYS)
    if unknown:
        return f"unknown keys {unknown}"
    target = jcfg.get("model")
    if target not in configs:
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

