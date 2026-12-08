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

"""Shared helpers for the Apache Ossie <-> Boring Semantic Layer converters.

Both directions are pure offline YAML transforms. The cross-cutting concerns live
here: version constants, the dialect preference order, the `nonportable_extensions` stash
protocol, YAML 1.2 load/dump, and splitting a dataset `source` into the `database` +
`table` pair a Boring Semantic Layer model uses (and joining it back).
"""

import datetime
import math
import re
import warnings

import sqlglot
import yaml
from sqlglot import exp
from sqlglot.errors import SqlglotError

# Apache Ossie semantic model spec version this converter targets (see core-spec).
#
# NOTE: this is an exact-match check (see convert_ossie_to_bsl). The converter has no
# `apache-ossie` package dependency, so nothing updates this automatically -- it MUST
# be bumped in lockstep with the `version` in `core-spec/` whenever the spec moves.
OSSIE_VERSION = "0.3.0.dev0"

# Vendor id used for the `nonportable_extensions` stash.
VENDOR = "BORING_SEMANTIC_LAYER"

# Key under a dimension's or measure's free-form `metadata` that carries the Ossie-only
# attributes (datatype, label, ai_context, ...) through a BSL file -- the same role
# `meta.ossie` plays in the Cube converter.
METADATA_KEY = "ossie"

# The Ossie model name import synthesizes when neither `--name` nor a file name is
# given. A BSL file has no model name of its own.
DEFAULT_MODEL_NAME = "bsl_model"

# Ossie's portable SQL expression language: the dialect of an expression's top-level
# `sql`. Export reads it first. Import writes it: a BSL expression is Ibis deferred
# text, not SQL, so what import produces is its own translation, and that is written
# in this language (`source.column`, STARTSWITH, true division, TRIM of all
# whitespace), not in any engine's SQL.
DIALECT_OSSIE_SQL = "OSSIE_SQL_2026"
# The token for standard SQL, which export also reads.
DIALECT_ANSI = "ANSI_SQL"

# The qualifier a dataset-scoped metric puts on a column of its dataset's `source`
# (`source.amount`); an unqualified name there is a declared field (core-spec, Metric
# Scoping). Matched case-insensitively.
SOURCE_QUALIFIER = "source"

# Ossie dialects export can parse, mapped to the sqlglot reader for each (None is
# sqlglot's default dialect). `dialect` is an open string; any other value (MDX, DAX,
# TABLEAU, ...) is opaque and never translated.
READABLE_DIALECTS = {
    DIALECT_OSSIE_SQL: None,
    DIALECT_ANSI: None,
    "SNOWFLAKE": "snowflake",
    "DATABRICKS": "databricks",
    "BIGQUERY": "bigquery",
}

# Bump when the shape of a stashed `data` blob changes.
STASH_VERSION = 1

# The keys a Boring Semantic Layer model accepts (its loader rejects anything else).
BSL_MODEL_KEYS = frozenset({
    "table", "description", "database", "dimensions", "measures",
    "calculated_measures", "joins", "filter", "profile",
})

_IDENTIFIER_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


class ConversionError(Exception):
    """Raised when an input cannot be converted."""


class ConversionWarning(UserWarning):
    """Something a conversion dropped, parked or could not carry, naming the element.

    The CLI prints these on stderr. A caller of the Python API records them with
    `warnings.catch_warnings(record=True)` and
    `warnings.simplefilter("always", ConversionWarning)`: under Python's default
    filter a message identical to one already shown in the process is not shown
    again, so a caller converting several files would miss repeats.
    """


def warn(scope, msg):
    """Report information lost in conversion. The CLI shows these on stderr."""
    warnings.warn(f"[{scope}] {msg}", ConversionWarning, stacklevel=2)


def require(obj, key, what):
    """Return `obj[key]`, or raise a clean ConversionError if it's missing/empty -- so
    malformed input surfaces as an error message rather than a raw KeyError traceback.

    Presence is tested by key (not truthiness), so a legitimately falsy value such as
    `0` or `False` is returned; a missing key, a null, or an empty/whitespace string is
    rejected.
    """
    if not isinstance(obj, dict) or key not in obj or obj[key] is None:
        raise ConversionError(f"{what} is missing required '{key}'")
    value = obj[key]
    if isinstance(value, str) and not value.strip():
        raise ConversionError(f"{what} has an empty '{key}'")
    return value


def require_str(obj, key, what):
    """Like require(), but also enforce the value is a string."""
    value = require(obj, key, what)
    if not isinstance(value, str):
        raise ConversionError(
            f"{what}: '{key}' must be a string, got {type(value).__name__}")
    return value


_KIND_NAMES = {str: "a string", list: "a list", dict: "a mapping", bool: "true or false",
               type(None): "null"}


def expect(value, kinds, what):
    """Return `value` if it is one of `kinds` (a type or a tuple of types), else raise
    a ConversionError naming `what`. A boolean is not accepted where a number or a
    string is wanted, and the other way round."""
    kinds = kinds if isinstance(kinds, tuple) else (kinds,)
    if not any(type(value) is kind for kind in kinds):
        wanted = " or ".join(_KIND_NAMES[kind] for kind in kinds)
        raise ConversionError(f"{what} must be {wanted}, got {type(value).__name__}")
    return value


def optional(obj, key, kinds, what):
    """`obj[key]` checked with `expect`, or None when the key is absent or null."""
    value = obj.get(key)
    return None if value is None else expect(value, kinds, f"{what}: '{key}'")


def list_of(obj, key, kinds, what):
    """`obj[key]` as a list whose every item is one of `kinds`; [] when absent or
    null."""
    value = obj.get(key)
    if value is None:
        return []
    expect(value, list, f"{what}: '{key}'")
    for item in value:
        expect(item, kinds, f"{what}: an entry of '{key}'")
    return value


# YAML 1.1 (PyYAML's default, and what Boring Semantic Layer reads with) treats bare
# on/off/yes/no/y/n as booleans, so a dimension named `on` would silently become the
# key True. The Loader below uses 1.2 semantics; the Dumper force-quotes those tokens
# on output so what it emits reads the same through a YAML 1.1 reader too.
class _Yaml12Loader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 boolean semantics."""


class _Yaml12Dumper(yaml.SafeDumper):
    """SafeDumper with YAML 1.2 boolean semantics."""


_YAML12_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
for _cls in (_Yaml12Loader, _Yaml12Dumper):
    # Drop the YAML 1.1 bool resolver (yes/no/on/off/y/n) and re-add a 1.2 one.
    _cls.yaml_implicit_resolvers = {
        ch: [(tag, rx) for (tag, rx) in resolvers if tag != "tag:yaml.org,2002:bool"]
        for ch, resolvers in _cls.yaml_implicit_resolvers.items()
    }
    _cls.add_implicit_resolver("tag:yaml.org,2002:bool", _YAML12_BOOL, list("tTfF"))


_YAML11_BOOL_STRS = frozenset(
    variant
    for word in ("y", "n", "yes", "no", "on", "off", "true", "false")
    for variant in (word, word.capitalize(), word.upper())
)


def _represent_str(dumper, data):
    style = "'" if data in _YAML11_BOOL_STRS else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style=style)


_Yaml12Dumper.add_representer(str, _represent_str)


def load_yaml(text):
    """Parse YAML with 1.2 boolean semantics. A syntax error is surfaced as a
    ConversionError so callers (and the CLI) get a clean message, not a traceback."""
    try:
        return yaml.load(text, Loader=_Yaml12Loader)
    except yaml.YAMLError as e:
        raise ConversionError(f"Invalid YAML: {e}") from e
    except RecursionError as e:
        raise ConversionError("Invalid YAML: it is nested too deeply to read") from e


def dump_yaml(obj):
    """Serialize to YAML, block style, keys in insertion order. YAML-1.1 boolean
    tokens are quoted (see `_represent_str`) so Boring Semantic Layer, which reads with
    `yaml.safe_load`, sees the same strings."""
    try:
        return yaml.dump(obj, Dumper=_Yaml12Dumper, sort_keys=False,
                         default_flow_style=False, allow_unicode=True)
    except RecursionError as e:
        raise ConversionError("a value is nested too deeply to write as YAML") from e


def is_simple_identifier(name):
    """True if `name` is a plain identifier (letters, digits, underscore)."""
    return isinstance(name, str) and bool(_IDENTIFIER_RE.match(name))


def _extensions(obj):
    exts = list_of(obj or {}, "nonportable_extensions", dict, "an Ossie object")
    for ext in exts:
        optional(ext, "vendor_name", str, "a nonportable_extensions entry")
    return exts


# What each stash key must be for export to act on it. Keys that only pass a BSL value
# through (`profile`, `filter`, `is_entity`, ...) are not listed: their meaning is
# BSL's, and BSL reads them loosely.
STASH_KINDS = {
    "table": str,
    "database": (str, list),
    "extra_dimensions": dict,
    "extra_measures": dict,
    "extra_calculated_measures": dict,
    "extra_joins": dict,
    "metadata": dict,
    "expr": str,
    "long_form": bool,
    "column_only": bool,
    "calculated": bool,
    "derived": bool,
    "alias": str,
    "how": str,
}


def read_stash(obj):
    """Return the BORING_SEMANTIC_LAYER stash dict on an Ossie object, or {} if absent.

    The `_v` version marker is stripped from the returned dict.
    """
    for ext in _extensions(obj):
        if isinstance(ext, dict) and ext.get("vendor_name") == VENDOR:
            data = ext.get("data")
            if not isinstance(data, dict):
                raise ConversionError(
                    f"{VENDOR} nonportable_extensions data must be an object")
            try:
                data = _from_json_safe(dict(data))
            except RecursionError as e:
                raise ConversionError(
                    f"{VENDOR} nonportable_extensions data is nested too deeply to "
                    "read") from e
            data.pop("_v", None)
            what = f"{VENDOR} nonportable_extensions data"
            for key, kinds in STASH_KINDS.items():
                optional(data, key, kinds, what)
            if isinstance(data.get("database"), list):
                list_of(data, "database", str, what)
            for key in data:
                expect(key, str, f"{what}: a key")
            return data
    return {}


# `data` must be representable as JSON: the validator rejects a date, a timestamp or
# a non-finite float under it, and YAML reads an unquoted `2022-01-01` as a date and
# `.nan` as a float. Such a value is stored under a tag that names its type, so it
# comes back from the stash as the value it was and is written unquoted again.
_TYPED = "__ossie_bsl__"
_TYPED_READERS = {
    "datetime": datetime.datetime.fromisoformat,
    "date": datetime.date.fromisoformat,
    "time": datetime.time.fromisoformat,
    "float": lambda text: float({"nan": "nan", "inf": "inf", "-inf": "-inf"}[text]),
}


def json_safe(value):
    """`value` with every scalar a `nonportable_extensions` payload cannot hold
    replaced by a tagged form, recursively (see `_TYPED`). A mapping key that is not
    a string becomes its text."""
    for tag, kind in (("datetime", datetime.datetime), ("date", datetime.date),
                      ("time", datetime.time)):
        if isinstance(value, kind):
            return {_TYPED: tag, "v": value.isoformat()}
    if isinstance(value, float) and not math.isfinite(value):
        text = "nan" if math.isnan(value) else ("inf" if value > 0 else "-inf")
        return {_TYPED: "float", "v": text}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    return value


def _from_json_safe(value):
    """The inverse of `json_safe`: tagged values become dates and floats again. A
    mapping that only looks like a tag is left alone; a tag whose value does not
    parse is an error."""
    if isinstance(value, list):
        return [_from_json_safe(v) for v in value]
    if not isinstance(value, dict):
        return value
    tag = value.get(_TYPED)
    if set(value) == {_TYPED, "v"} and isinstance(tag, str) and tag in _TYPED_READERS:
        try:
            return _TYPED_READERS[tag](value["v"])
        except (TypeError, ValueError, KeyError) as e:
            raise ConversionError(
                f"{VENDOR} nonportable_extensions data holds a malformed {tag}: "
                f"{value['v']!r}") from e
    return {k: _from_json_safe(v) for k, v in value.items()}


def write_stash(obj, data):
    """Attach a BORING_SEMANTIC_LAYER `nonportable_extensions` entry holding `data`.

    No-op when `data` is empty, so hand-authored Ossie stays clean. Replaces an
    existing BORING_SEMANTIC_LAYER entry if one is already present.
    """
    if not data:
        return
    payload = {"_v": STASH_VERSION}
    payload.update(json_safe(data))
    exts = obj.setdefault("nonportable_extensions", [])
    for ext in exts:
        if ext.get("vendor_name") == VENDOR:
            ext["data"] = payload
            return
    exts.append({"vendor_name": VENDOR, "data": payload})


def foreign_vendor_extensions(obj):
    """Return the non-BORING_SEMANTIC_LAYER nonportable_extensions on an Ossie object."""
    return [
        ext
        for ext in _extensions(obj)
        if not (isinstance(ext, dict) and ext.get("vendor_name") == VENDOR)
    ]


def expression_of(sql):
    """The Ossie expression object import writes: the portable top-level `sql`."""
    return {"sql": sql}


def pick_expression(ossie_expression):
    """Choose the SQL to translate for an Ossie expression. Returns (sql, dialect).

    The top-level `sql` (OSSIE_SQL_2026) is authoritative when present. Otherwise the
    `nonportable_dialects` are searched: OSSIE_SQL_2026, then ANSI_SQL, then the first
    entry sqlglot can read (SNOWFLAKE, DATABRICKS, BIGQUERY). `(None, None)` means
    nothing translatable was found.
    """
    expression = expect({} if ossie_expression is None else ossie_expression, dict,
                        "an expression")
    if expression.get("sql") is not None:
        return _checked_expression(expression["sql"]), DIALECT_OSSIE_SQL
    entries = list_of(expression, "nonportable_dialects", dict, "an expression")
    for entry in entries:
        optional(entry, "dialect", str, "an expression's nonportable_dialects entry")
    dialects = [(d.get("dialect"), d.get("expression"))
                for d in entries if d.get("expression") is not None]
    by_dialect = dict(dialects)
    for candidate in (DIALECT_OSSIE_SQL, DIALECT_ANSI):
        if candidate in by_dialect:
            return _checked_expression(by_dialect[candidate]), candidate
    for dialect, expr in dialects:
        if dialect in READABLE_DIALECTS:
            return _checked_expression(expr), dialect
    return None, None


def is_plain(ossie_expression):
    """True when an expression is what `expression_of` writes: the top-level `sql`
    and nothing else. Any other shape (a dialect entry, with or without `sql`)
    carries something a BSL expression cannot, so export keeps it verbatim."""
    return isinstance(ossie_expression, dict) and set(ossie_expression) == {"sql"}


def _checked_expression(expr):
    if not isinstance(expr, str):
        raise ConversionError(
            f"expression must be a string, got {type(expr).__name__}")
    return expr


# An unquoted part of a dotted table name: anything without whitespace, a quote, a
# bracket or a separator. Looser than a SQL identifier on purpose, since a BigQuery
# project id has hyphens (`my-project.web.sessions`).
_PLAIN_PART = re.compile(r"\A[^\s()'\"`,;.]+\Z")
_SOURCE_READERS = (None, "snowflake", "databricks", "bigquery")


def _source_parts(source):
    """The parts of a dotted table name, unquoted, or None if `source` is not one.

    A part is a run of plain characters, or anything inside double quotes or
    backticks, where a doubled quote stands for one.
    """
    text, parts, i = source.strip(), [], 0
    n = len(text)
    while True:
        if i < n and text[i] in '"`':
            quote, chars = text[i], []
            i += 1
            while True:
                if i >= n:
                    return None
                if text[i] == quote:
                    if text[i + 1:i + 2] != quote:
                        break
                    i += 1
                chars.append(text[i])
                i += 1
            i += 1
            part = "".join(chars)
            if not part:
                return None
        else:
            end = text.find(".", i)
            end = n if end < 0 else end
            part = text[i:end].strip()
            i = end
            if not _PLAIN_PART.match(part):
                return None
        parts.append(part)
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            return parts
        if text[i] != ".":
            return None
        i += 1
        while i < n and text[i].isspace():
            i += 1


def _is_query(source):
    """True if `source` parses as a query in any dialect this converter reads."""
    for reader in _SOURCE_READERS:
        try:
            tree = sqlglot.parse_one(source, read=reader)
        except (SqlglotError, RecursionError):
            continue
        if isinstance(tree, (exp.Query, exp.Values)):
            return True
    return False


def split_source(source):
    """Split an Ossie dataset `source` into a BSL (`database`, `table`) pair.

    `a.b.c` -> (["a", "b"], "c"); `a.b` -> ("a", "b"); `t` -> (None, "t"). Quotes
    delimit a part and are removed: BSL passes each name on as it is written. A source
    that is not a dotted name (a query, a table function) has no BSL equivalent, since
    a model reads one table, so it is an error.
    """
    parts = _source_parts(source)
    if parts is None:
        if _is_query(source):
            raise ConversionError(
                f"source {source!r} is a query; a Boring Semantic Layer model reads a "
                "table")
        raise ConversionError(f"source {source!r} is not a dotted table name")
    if len(parts) == 1:
        return None, parts[0]
    if len(parts) == 2:
        return parts[0], parts[1]
    return parts[:-1], parts[-1]


def _quote_part(name):
    if _PLAIN_PART.match(name):
        return name
    return '"' + name.replace('"', '""') + '"'


def source_of(database, table):
    """The Ossie `source` for a BSL model's `database` and `table`, and whether
    `split_source` gives that pair back.

    Each part that is not a plain name is double-quoted. The pair does not survive
    when a part is empty, or when `database` is a list of fewer than two names (`[a]`
    and `a` both name a one-part database, and only the string comes back); the
    caller then keeps it in the stash.
    """
    names = [] if database is None else (
        [database] if isinstance(database, str) else list(database))
    names.append(table)
    if not all(names):
        return ".".join(names), False
    exact = not (isinstance(database, list) and len(database) < 2)
    return ".".join(_quote_part(name) for name in names), exact
