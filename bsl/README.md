<!--
  Licensed to the Apache Software Foundation (ASF) under one
  or more contributor license agreements.  See the NOTICE file
  distributed with this work for additional information
  regarding copyright ownership.  The ASF licenses this file
  to you under the Apache License, Version 2.0 (the
  "License"); you may not use this file except in compliance
  with the License.  You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

  Unless required by applicable law or agreed to in writing,
  software distributed under the License is distributed on an
  "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
  KIND, either express or implied.  See the License for the
  specific language governing permissions and limitations
  under the License.
-->

# Apache Ossie Boring Semantic Layer Converter

Bidirectional, offline conversion between an [Apache Ossie](https://github.com/apache/ossie)
semantic model and a [Boring Semantic Layer](https://github.com/boringdata/boring-semantic-layer)
(BSL) YAML model file. No database connection, and no BSL or Ibis install, is required.

- **Export** (`ossie-bsl export`): Apache Ossie -> BSL. Each dataset becomes a model,
  each field a dimension, each metric a measure or calculated measure on the model it
  reads, and each relationship a join on its `from` dataset.
- **Import** (`ossie-bsl import`): BSL -> Apache Ossie. BSL features with no Ossie field
  are preserved in `custom_extensions[BORING_SEMANTIC_LAYER]`, so
  `BSL -> Apache Ossie -> BSL` reproduces the input file.

Expressions are translated between Ossie SQL and BSL's Ibis deferred syntax (`_.amount.sum()`)
by a closed table of constructs (see [Expressions](#expressions)). Anything outside the
table is **never guessed**: import keeps the original BSL entry in the stash and warns;
export drops it with a warning. Ossie features with no BSL slot are likewise **dropped
with a warning**, and input that breaks a [requirement](#requirements) **raises a
`ConversionError`**.

## Installation

```bash
pip install apache-ossie-bsl        # once published to PyPI
# or, from a checkout of this directory:
pip install -e .
```

The runtime dependencies are `PyYAML` and `sqlglot`. Python 3.11+.

## Usage

### Command line

```bash
ossie-bsl export -i model.yaml -o models.yml                  # Apache Ossie -> BSL
ossie-bsl import -i models.yml -o model.yaml [--name my_model]  # BSL -> Apache Ossie
```

With no `-o`, output goes to stdout. Warnings go to stderr. `--name` sets the Ossie
model name; it defaults to the input file name without its extension. Errors print
`Error: ...` and exit with status 1.

### Python API

```python
from ossie_bsl import convert_bsl_to_ossie, convert_ossie_to_bsl

bsl_yaml = convert_ossie_to_bsl(ossie_yaml_str)
ossie_yaml = convert_bsl_to_ossie(bsl_yaml_str, model_name="flights")
```

Warnings are issued through Python's `warnings` module, each prefixed with the element it
concerns (`[metric 'cumulative_sales'] window function has no Boring Semantic Layer
measure; dropped`).

## Mapping

| Apache Ossie | Boring Semantic Layer | Notes |
|---|---|---|
| `name` | file name | A BSL file has no model name. Import takes `--name`; export does not write one. |
| `dataset` | model | Model order follows the joins: BSL builds joins in file order, so a join target is written before the model that joins it. |
| `dataset.source` | `database` + `table` | `a.b.c` <-> `database: [a, b]`, `table: c`; `a.b` <-> `database: a`, `table: b`. A source that cannot be split back the same way keeps `database`/`table` in the stash. |
| `dataset.primary_key` (one column) | `is_entity: true` on that column's dimension | Import derives the key only when it is unambiguous (see [Notes](#notes-and-limitations)). |
| `field` | dimension | `expr`, `description`. |
| `field.dimension.is_time` | `is_time_dimension` | Export uses the effective value: an unset `is_time` on a `Date`/`Time`/`DateTime`/`DateTimeTz` field counts as true, as the spec says. |
| `field.label`, `datatype`, `ai_context`, `dimension`, `custom_extensions`; metric `datatype`, `ai_context`, `custom_extensions` | `metadata.ossie` on the dimension or measure | Kept under BSL's free-form `metadata`, so BSL loads them and ignores them. |
| `metric` over one dataset | `measures` on that model | `SUM(orders.amount)` <-> `_.amount.sum()`. |
| `metric` over other metrics | `calculated_measures` | `revenue / order_count` <-> `_.revenue / _.order_count`. |
| `relationship` (`from` -> `to`) | `joins.<to>` on the `from` model, `type: one` | `from_columns`/`to_columns` <-> `left_on`/`right_on`. The join is named after the target model unless the stash says otherwise. |
| — | `joins` with `type: many` | Import reverses it into an Ossie relationship from the many side and stashes the original direction; export replays it. |
| `description` (dataset, field, metric) | `description` | |

Measure names in BSL are per model; Ossie metric names are global. A measure name used
by more than one model is imported as `<model>__<name>` and exported back under its
original name.

## Expressions

The two translators live in `sql_to_ibis.py` (export) and `ibis_to_sql.py` (import), and
each is driven by tables at the top of its module. These constructs translate in both
directions:

| Ossie SQL | Ibis deferred |
|---|---|
| column `amount`, `orders.amount`, `"odd name"` | `_.amount`, `_["odd name"]` |
| `+ - * /`, unary `-`, `AND OR NOT`, `= <> < <= > >=` | the same operators (`&`, `\|`, `~`, `==`, `!=`) |
| `a \|\| b` | `a + b` (import writes `\|\|` only when an operand is visibly a string) |
| `x IS NULL`, `x IS NOT NULL` | `.isnull()`, `.notnull()` (and `== None` / `!= None` on import) |
| `x IN (1, 2)`, `x NOT IN (...)` | `.isin([1, 2])`, `.notin([...])` |
| `x BETWEEN a AND b`, `x LIKE 'p%'` | `.between(a, b)`, `.like('p%')` |
| `CASE WHEN c THEN a ELSE b END` | `c.ifelse(a, b)` |
| `COALESCE`, `NULLIF`, `ABS`, `ROUND(x, n)`, `FLOOR`, `CEIL` | `.coalesce()`, `.nullif()`, `.abs()`, `.round(n)`, `.floor()`, `.ceil()` |
| `LOWER`, `UPPER`, `LENGTH`, `TRIM`, `SUBSTRING` | `.lower()`, `.upper()`, `.length()`, `.strip()`, `.substr()` |
| `STARTSWITH`, `ENDSWITH`, `CONTAINS` | `.startswith()`, `.endswith()`, `.contains()` |
| `YEAR`, `QUARTER`, `MONTH`, `DAY`, `HOUR`, `MINUTE`, `SECOND` (or `EXTRACT`) | `.year()` ... `.second()` |
| `EXTRACT(WEEK FROM x)` | `.week_of_year()` |
| `DATE_TRUNC('month', x)` | `.truncate('M')` (year to second) |
| `CAST(x AS BIGINT / DOUBLE / DECIMAL / VARCHAR / BOOLEAN / DATE / TIMESTAMP / TIME)` | `.cast('int64' / 'float64' / ...)` |
| `COUNT(*)`, `COUNT(x)`, `COUNT(DISTINCT x)` | `_.count()`, `_.x.count()`, `_.x.nunique()` |
| `SUM`, `AVG`, `MIN`, `MAX`, `MEDIAN` | `.sum()`, `.mean()`, `.min()`, `.max()`, `.median()` |
| `APPROX_COUNT_DISTINCT` | `.approx_nunique()` |
| `STDDEV` / `STDDEV_POP`, `VARIANCE` / `VAR_POP` | `.std()` / `.std(how='pop')`, `.var()` / `.var(how='pop')` |

Refused, with the reason in the warning: window functions, `FILTER (WHERE ...)`,
`WITHIN GROUP`, `DISTINCT` inside anything but `COUNT`, nested aggregates, `x = NULL`
(always unknown in SQL; Ibis would read it as `IS NULL`), day-of-week (Ibis numbers
weekdays from Monday = 0, SQL engines disagree), `IN` over columns, method calls on
constants, expressions that read no column, and on import `_.all(...)`, lambdas,
`ibis.*` calls, struct field access, and keyword arguments to `.round()`.

Where the two sides differ in meaning, the translation follows BSL, because the BSL
side is what runs:

- **Division:** Ibis `/` always returns a float. SQL `/` on two integers truncates on
  some engines.
- **TRIM:** Ibis `.strip()` removes all leading and trailing whitespace, which is what
  the Ossie spec defines `TRIM` to do. Some engines remove only spaces.
- **APPROX_COUNT_DISTINCT:** on backends without an approximate count (Postgres),
  Ibis computes an exact count.

When re-translating an exported expression would not reproduce the original Ossie text
(`EXTRACT(YEAR FROM x)` comes back as `YEAR(x)`), or the expression has a dialect other
than `ANSI_SQL` or more than one dialect, the original is kept verbatim in
`metadata.ossie.expression` and restored on import, unless the BSL `expr` has since been
edited.

### Design rule: expressions are translated by table, not compiled

Ibis can compile a BSL deferred into SQL, so it is tempting to let it do the import.
The converter does not, for four reasons:

- **No column types.** Ibis needs a typed schema to compile anything, and a BSL file
  does not carry one; the types come from the live tables the `profile` points at.
- **No ANSI target.** Ibis compiles to a specific engine's SQL, and to whole `SELECT`
  statements, not to a portable expression.
- **No reverse path.** Nothing in Ibis renders SQL as deferred text, so export would
  need a table anyway.
- **No runtime dependency.** `ibis-framework` would be far heavier than anything
  another converter here depends on.

A closed table either translates an expression exactly or refuses it. A partial
rewrite fails silently: an unknown function passed through, or an aggregate moved
across a join, produces a model that loads and returns the wrong number.

Ibis is used instead as a test oracle: with the optional `bsl` extra installed, every
expression in the test corpus is compiled by Ibis and compared with what the converter
produced (see [Development](#development)). That comparison found two mistranslations
during development, both fixed: `_.x == None` had become `x = NULL`, and
`.round(digits=2)` was accepted although Ibis takes the digits only positionally.

## Custom extensions

Everything BSL has and Ossie does not is stashed in a `custom_extensions` entry with
`vendor_name: BORING_SEMANTIC_LAYER` and a JSON `data` string, on the element it
belongs to:

| Element | Stashed keys |
|---|---|
| model (document root) | `profile` (a file-level profile) |
| dataset | `profile`, `filter`, `database`/`table` (when the source cannot be split back), `extra_dimensions`, `extra_measures`, `extra_calculated_measures`, `extra_joins` (entries that did not translate, verbatim) |
| field | `is_entity`, `is_event_timestamp`, `is_time_dimension: false`, `smallest_time_grain`, `derived_dimensions`, `metadata` (keys other than `ossie`), `expr` (when not written in the canonical form), `long_form` (written as a mapping with only `expr`) |
| metric | `model`, `measure_name` (when renamed), `calculated`, and `expr`, `long_form`, `metadata` as for a field |
| relationship | `alias`, `type` (`many`, or `null` when absent), `declared_on`, `how` |

In the other direction, Ossie-only attributes ride in `metadata.ossie` on the BSL
dimension or measure. Custom extensions for other vendors are dropped with a warning on
export.

## Requirements

Conversion raises a `ConversionError` (rather than guessing or emitting something
invalid) when an input breaks one of these:

- the input YAML is malformed, or not a mapping;
- import: a model has a key BSL does not accept, no string `table`, or a
  `dimensions`/`measures`/`calculated_measures`/`joins` section that is not a mapping;
  a dimension or measure is neither a string nor a mapping with `expr`; or the file
  defines no models;
- export: the `version` is not `0.2.0.dev0`, the document uses a legacy
  `semantic_model` wrapper or root `dialects`/`vendors`, or has no string `name`;
- export: there are no datasets, two datasets share a name, or a dataset is named
  `profile` (BSL's top-level profile key);
- export: a dataset `source` is a query (a BSL model reads one table) or not a dotted
  table name;
- export: a relationship names an unknown dataset, or the relationships form a cycle
  (BSL resolves joins in file order and cannot express one);
- a `BORING_SEMANTIC_LAYER` custom extension's `data` is not a JSON object.

## Notes and limitations

- **Cross-dataset metrics are dropped on export.** A metric such as
  `SUM(orders.amount) / COUNT(customers.id)` would need a calculated measure on
  `orders` that reads a measure of the joined `customers` model. BSL 0.3.18 rejects
  every spelling of that (`_.customers.n`, `_["customers.n"]`, with or without an
  `orders.` prefix) with a `DefinitionError`, even though querying the two measures side
  by side returns fan-out-correct numbers. `test_a_calculated_measure_cannot_reach_a_joined_model`
  pins this behaviour, so it fails when a BSL release adds support
  ([boring-semantic-layer#309](https://github.com/boringdata/boring-semantic-layer/pull/309))
  and the converter can then decompose such metrics.
- **No model-level slot.** A BSL file has no model name, description or AI context, so
  export drops the model's `description` and `ai_context` with a warning. The name is
  not warned about, since every import supplies one.
- **Keys.** BSL marks one entity column per model, so a composite `primary_key` and all
  `unique_keys` are dropped with a warning. Import derives `primary_key` only from a
  single `is_entity` dimension that reads a column no other dimension reads, and only
  when every join into the model uses that column; otherwise Ossie's validator would
  flag the relationship.
- **Joins.** BSL supports only left joins (`how` other than `left` is rejected by BSL
  itself) and `cross` joins have no Ossie form, so both are kept in the stash on import.
  Multi-column and self relationships have no BSL join and are dropped with a warning.
  A relationship's `ai_context` is dropped. A relationship whose name is not the one
  import would give it back (`<from>_to_<to>`, or the join alias) is warned about.
- **Window metrics**, such as TPC-DS's `cumulative_sales`, have no BSL measure and are
  dropped with a warning.
- Exporting the TPC-DS example model emits 25 warnings, every one of them from the
  categories above.

## Development

```bash
git submodule update --init      # the tests read ossie/core-spec and ossie/validation
uv sync
uv run pytest
```

The tests need the `ossie` submodule: every Ossie document the suite produces is checked
against the core-spec JSON schema and run through the spec's own `validate.py`, with
warnings treated as failures. Without the submodule the run stops with a usage error
rather than skipping.

The suite has table-driven tests for both translators and a seeded check that they
agree, golden import and export fixtures, round trips from both ends (`BSL -> Ossie ->
BSL` must reproduce the file), a seeded generator plus Hypothesis properties for both
directions, and CLI tests.

`tests/test_bsl_loads_output.py` additionally needs BSL and Ibis, which are an optional
extra rather than test dependencies, so CI skips it:

```bash
uv sync --extra bsl
uv run pytest tests/test_bsl_loads_output.py
```

It loads every exported fixture with BSL's own `from_config` over in-memory DuckDB tables
and queries each model, and it compiles every expression in the corpus with
`ibis.to_sql` and compares the result with the converter's SQL as parsed trees. The
comparison applies named normalisation rules for spellings that differ but mean the
same (`EXTRACT(YEAR FROM x)` vs `YEAR(x)`); each rule must fire at least once, so an
unneeded rule fails the run.

`tests/fixtures/tpcds_bsl.yml` is the export of the submodule's
`examples/tpcds_semantic_model.yaml`. Regenerate it when the submodule pin moves:

```bash
uv run ossie-bsl export -i ../ossie/examples/tpcds_semantic_model.yaml -o tests/fixtures/tpcds_bsl.yml
```

and restore the ASF header and the note at the top of the file.
