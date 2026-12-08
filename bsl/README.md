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
  each field a dimension, each of the dataset's metrics a measure on that model, and
  each relationship a join on its `from` dataset. A model-scoped metric that reads one
  dataset becomes a measure or calculated measure on that model.
- **Import** (`ossie-bsl import`): BSL -> Apache Ossie. A model's measures become its
  dataset's own (dataset-scoped) metrics. BSL features with no Ossie field are preserved
  in `nonportable_extensions[BORING_SEMANTIC_LAYER]`, so `BSL -> Apache Ossie -> BSL`
  reproduces the model: every model, dimension, measure and join comes back as it was
  written. Two things about the file can change: the order of the models (a join target
  is written before the model that joins it) and an empty section (`joins: {}`), which
  is not written back.

The converter reads and writes Apache Ossie `0.3.0.dev0`.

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

With no `-o`, output goes to stdout. Each loss is one `Warning: [element] ...` line on
stderr. `--name` sets the Ossie model name; it defaults to the input file name without
its extension. Files are read and written as UTF-8 whatever the locale. Errors (a
missing or unwritable file, input that is not UTF-8, a `ConversionError`) print
`Error: ...` and exit with status 1.

### Python API

```python
from ossie_bsl import convert_bsl_to_ossie, convert_ossie_to_bsl

bsl_yaml = convert_ossie_to_bsl(ossie_yaml_str)
ossie_yaml = convert_bsl_to_ossie(bsl_yaml_str, model_name="flights")
```

Losses are issued through Python's `warnings` module as `ConversionWarning` (a
`UserWarning`, exported next to `ConversionError`), each prefixed with the element it
concerns (`[metric 'cumulative_sales'] window function has no Boring Semantic Layer
measure; dropped`). Python's default filter shows an identical message once per process,
so a caller converting several files should record them:

```python
import warnings
from ossie_bsl import ConversionWarning

with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always", ConversionWarning)
    bsl_yaml = convert_ossie_to_bsl(ossie_yaml_str)
```

## Mapping

| Apache Ossie | Boring Semantic Layer | Notes |
|---|---|---|
| `name` | file name | A BSL file has no model name. Import takes `--name`; export does not write one. |
| `dataset` | model | Model order follows the joins: BSL builds joins in file order, so a join target is written before the model that joins it. |
| `dataset.source` | `database` + `table` | `a.b.c` <-> `database: [a, b]`, `table: c`; `a.b` <-> `database: a`, `table: b`. The source is read as a dotted identifier: quotes (`"` or `` ` ``) delimit a part and are removed, since BSL passes each name on as written, and import double-quotes a part that is not a plain name (`"my table"`, `"a.b"`). A `database` that cannot come back from a dotted name (a one-element list, an empty part) is kept with `table` in the stash. |
| `dataset.primary_key` (one field) | `is_entity: true` on that field's dimension | Import derives the key only when it is unambiguous (see [Notes](#notes-and-limitations)). |
| `field` | dimension | `expr`, `description`. |
| `field.dimension.is_time` | `is_time_dimension` | Export uses the effective value: an unset `is_time` on a `Date`/`Time`/`DateTime`/`DateTimeTz` field counts as true, as the spec says. |
| `field.label`, `display_name`, `datatype`, `ai_context`, `dimension`, `extended_metadata`, `nonportable_extensions`; metric `display_name`, `datatype`, `ai_context`, `extended_metadata`, `nonportable_extensions` | `metadata.ossie` on the dimension or measure | Kept under BSL's free-form `metadata`, so BSL loads them and ignores them. BSL has no display name, visibility, grouping or default aggregation of its own, so none of these is mapped to a BSL key. |
| dataset `metrics[]` | `measures` on that model | `SUM(amount)` <-> `_.amount.sum()`. Measure names are per model and dataset-scoped metric names are per dataset, so two models can each have a measure `n`. See [Fields and columns](#fields-and-columns). |
| — | `calculated_measures`, and a measure that names other measures | Imported as a dataset-scoped metric with the measures it names inlined: `_.revenue / _.n` becomes `SUM(amount) / COUNT(*)`. An Ossie metric cannot refer to another metric of its dataset. The BSL text is stashed and written back on export, in the section it came from, while it still gives the metric's SQL. |
| model `metrics[]` over one dataset | `measures` on that model, `metadata.ossie.scope: model` | `SUM(orders.amount)` -> `_.amount.sum()`. The marker and the original expression let import put the metric back at the model root. |
| model `metrics[]` that only evaluate `AGG(dataset.metric)` | `calculated_measures` on that model, `metadata.ossie.scope: model` | `AGG(orders.revenue) / AGG(orders.n)` -> `_.revenue / _.n`. Only in the portable `sql`: no other dialect defines `AGG`. |
| `relationship` (`from` -> `to`) | `joins.<to>` on the `from` model | `from_columns`/`to_columns` <-> `left_on`/`right_on`. The join is named after the target model unless the stash says otherwise. |
| `relationship.cardinality` | join `type` | `ManyToOne` (or absent) <-> `one`; `OneToMany` <-> `many`. `OneToOne` is written as `one` with a warning, and reads back as `ManyToOne`. See [Notes](#notes-and-limitations). |
| `description` (dataset, field, metric) | `description` | |

### Fields and columns

The two formats disagree about what a name means:

- In a BSL dimension or measure, `_.name` is a **column of the model's table** when the
  table has one. Otherwise, in a measure, it is another **measure** of the model, and
  otherwise a **dimension**. A join key is always a table column. (BSL 0.3.19;
  `tests/test_bsl_loads_output.py` pins each of these against BSL itself.)
- An Ossie field expression reads source columns only. An Ossie metric, key and
  relationship name the dataset's declared **fields**, and a dataset-scoped metric
  reaches a column that is not a field as `source.column`.

A BSL file has no schema, so **import** cannot ask whether the table has a column. It
knows a name is a column in three cases: no dimension or measure of the model has that
name; a join uses it as a key; or the dimension (or measure) of that name reads the
name itself, which can only be the column, since nothing can refer to itself. Any other
name that is a dimension is read as that dimension, and in a measure any other name
that is a measure under `measures` is read as that measure. With dimensions
`amount: _.amount`, `net: _.amount - _.discount`, `is_big: _.net > 100`:

| BSL | Ossie | Why |
|---|---|---|
| measure `_.amount.sum()` | `SUM(amount)` | the field `amount` is exactly the column |
| measure `_.discount.sum()` | `SUM(source.discount)` | a column that is not a field |
| measure `_.net.sum()` | `SUM(net)` | a computed dimension: the metric names the field |
| dimension `is_big` | `amount - discount > 100` | a field cannot refer to another field, so the dimension is spelled out |
| measure `average: _.revenue / _.n` | `SUM(source.price) / COUNT(*)` | measures are inlined, as for a calculated measure |

The one case a file cannot show is a table column hidden behind a computed dimension
(or a measure) of the same name: see [Notes](#notes-and-limitations). An entry that
names something import could not translate, dimensions that name each other, a measure
that mixes a measure with a column or an aggregate (BSL cannot evaluate one), and a
name that is both a dimension and a measure are kept in the stash with a warning.

A join key becomes the field that passes the column through (the one of the same name,
else the first declared). When no dimension does, the column is declared as a field of
its own, marked `column_only` in the stash so that export does not write it back as a
dimension.

On **export**, each field a metric names is replaced by that field's expression, so
`SUM(net)` becomes `(_.amount - _.discount).sum()`, and `source.column` becomes the
column. BSL then reads every name in the result as a table column, which is what the
Ossie expression says. Where import would read the same text differently (the column
it names is hidden behind a dimension or measure of that name), the Ossie expression
travels in `metadata.ossie.expression`, and import takes a stored expression that still
matches the BSL text as it is, without resolving any name. A relationship's field must
be a plain column, because `left_on`/`right_on` name one; a relationship on a computed
field is dropped with a warning.

## Expressions

The two translators live in `sql_to_ibis.py` (export) and `ibis_to_sql.py` (import), and
each is driven by tables at the top of its module. These constructs translate in both
directions:

| Ossie SQL | Ibis deferred |
|---|---|
| column `amount`, `orders.amount`, `"odd name"` | `_.amount`, `_["odd name"]` |
| `+ - * /`, unary `-`, `AND OR NOT`, `= <> < <= > >=` | the same operators (`&`, `\|`, `~`, `==`, `!=`) |
| `a \|\| b`, `CONCAT(a, b)` | `a + b` (on import `+` is `\|\|` or addition by its operands: see below) |
| `x IS NULL`, `x IS NOT NULL` | `.isnull()`, `.notnull()` (and `== None` / `!= None` on import) |
| `x IN (1, 2)`, `x NOT IN (...)` | `.isin([1, 2])`, `.notin([...])` |
| `x BETWEEN a AND b`, `x LIKE 'p%'` | `.between(a, b)`, `.like('p%')` |
| `CASE WHEN c THEN a ELSE b END`, `CASE WHEN c THEN a END` | `c.ifelse(a, b)`, `c.ifelse(a, None)` |
| `COALESCE`, `NULLIF`, `ABS`, `ROUND(x, n)`, `FLOOR`, `CEIL` | `.coalesce()`, `.nullif()`, `.abs()`, `.round(n)`, `.floor()`, `.ceil()` |
| `LOWER`, `UPPER`, `LENGTH`, `TRIM`, `SUBSTRING` | `.lower()`, `.upper()`, `.length()`, `.strip()`, `.substr()` |
| `STARTSWITH`, `ENDSWITH`, `CONTAINS` | `.startswith()`, `.endswith()`, `.contains()` |
| `YEAR`, `QUARTER`, `MONTH`, `DAY`, `HOUR`, `MINUTE`, `SECOND` (or `EXTRACT`) | `.year()` ... `.second()` |
| `EXTRACT(WEEK FROM x)` (`ISOWEEK` in a `BIGQUERY` expression) | `.week_of_year()` |
| `DATE_TRUNC('month', x)` | `.truncate('M')` (year to second) |
| `CAST(x AS BIGINT / DOUBLE / DECIMAL / VARCHAR / BOOLEAN / DATE / TIMESTAMP / TIME)` | `.cast('int64' / 'float64' / ...)` |
| `COUNT(*)` (and `COUNT(1)`), `COUNT(x)`, `COUNT(DISTINCT x)` | `_.count()`, `_.x.count()`, `_.x.nunique()` |
| `SUM`, `AVG`, `MIN`, `MAX`, `MEDIAN` | `.sum()`, `.mean()`, `.min()`, `.max()`, `.median()` |
| `SUM(CAST(c AS INT))`, `AVG(CAST(c AS INT))` for a condition `c` | `c.cast('int64').sum()`; import writes the cast for `c.sum()`, `c.mean()`, `c.std()`, `c.var()` |
| `APPROX_COUNT_DISTINCT` | `.approx_nunique()` |
| `STDDEV` / `STDDEV_POP`, `VARIANCE` / `VAR_POP` | `.std()` / `.std(how='pop')`, `.var()` / `.var(how='pop')` |

Refused, with the reason in the warning: window functions, `FILTER (WHERE ...)`,
`WITHIN GROUP`, `DISTINCT` inside anything but `COUNT`, nested aggregates, `x = NULL`
(always unknown in SQL; Ibis would read it as `IS NULL`), day-of-week (Ibis numbers
weekdays from Monday = 0, SQL engines disagree), `EXTRACT(WEEK ...)` in a `BIGQUERY`
expression (BigQuery counts weeks from Sunday; its `ISOWEEK` is what Ibis computes),
`IN` over columns, a `CASE` with several branches or an operand, typed literals
(`DATE '2024-01-01'`) and `CURRENT_DATE` (a BSL expression cannot call `ibis.date`),
method calls on constants, `COUNT` or any aggregate with extra arguments, a constant
`%` or a division by a constant zero (Python would compute it, by its own rules, when
BSL reads the text), expressions that read no column, and on import `_.all(...)`, lambdas,
`ibis.*` calls, struct field access, keyword arguments to `.round()`, and `.min()`,
`.max()` or `.median()` of a condition (Ibis computes a logical AND or OR, which Ossie
SQL has no aggregate for).

Two things in an Ibis expression depend on column types, which a BSL file does not
carry, so import decides them from the expression itself:

- **`+` is addition or concatenation.** It is `||` when an operand is visibly a string
  (a string literal, a string method, a cast to string, a `coalesce`, `nullif` or
  `ifelse` over one) or the result is used as one (`.upper()`, `== 'x'`), and addition
  when an operand or the use is visibly numeric (`_.a + 1`, `(_.a + _.b).sum()`). When
  nothing says, as in `full_name: _.first + _.last`, it is written as addition and
  **warned about**: over string columns the SQL is wrong. Writing
  `_.first + '' + _.last`, or any string literal in the chain, settles it.
- **An aggregate of a condition.** Ibis sums and averages a boolean as an integer, on
  every backend; no SQL engine sums one. Where the aggregated value is visibly a
  condition (a comparison, `&`, `|`, `~`, `.isnull()`, `.isin()`, `.between()`,
  `.like()`, a string predicate, a cast to boolean, or a dimension that is one), import
  writes `SUM(CAST(delay > 15 AS INT))`, which also keeps Ibis's handling of NULL (a
  row where the condition is unknown is not counted). A bare boolean *column* cannot be
  told from a number: `_.is_late.sum()` over a column is written `SUM(source.is_late)`.

Where the two sides differ in meaning, the translation follows BSL, because the BSL
side is what runs:

- **Division:** Ibis `/` always returns a float, which is what `OSSIE_SQL_2026` defines
  `/` to be (true division), so import and the export of a top-level `sql` are exact.
  SQL `/` on two integers truncates on some engines, so an `ANSI_SQL` or warehouse
  expression that export reads can mean something else there.
- **TRIM:** Ibis `.strip()` removes all leading and trailing whitespace, which is what
  the Ossie spec defines `TRIM` to do. Some engines remove only spaces.
- **APPROX_COUNT_DISTINCT:** on backends without an approximate count (Postgres),
  Ibis computes an exact count.
- **CONCAT:** the spec does not say what `CONCAT` does with NULL. Ibis `+` returns NULL
  when any part is NULL, as `||` does and as `CONCAT` does on Snowflake, BigQuery and
  Databricks. On Postgres, DuckDB and SQL Server `CONCAT` treats NULL as an empty
  string, so there the exported dimension is NULL where the SQL was not.
- **ROUND:** the spec rounds a tie away from zero. Ibis `.round()` is the backend's
  `ROUND`, which on some engines rounds a floating-point tie to even.
- **Bitwise operators:** `&`, `|` and `~` are read as `AND`, `OR` and `NOT`, which is
  what they are on booleans. On integer columns Ibis computes bitwise operations, and
  the imported SQL means something else; a file cannot show which it is.

When re-translating an exported expression would not reproduce the original Ossie text
(`EXTRACT(YEAR FROM x)` comes back as `YEAR(x)`, a field reference comes back as the
field's expression), or the expression is anything but a lone top-level `sql`, the
original is kept verbatim in `metadata.ossie.expression` and restored on import, unless
the BSL `expr` has since been edited.

### Dialects

Export reads the top-level `sql` (`OSSIE_SQL_2026`) when an expression has one, then
the `nonportable_dialects`: `OSSIE_SQL_2026`, `ANSI_SQL`, and the first of `SNOWFLAKE`,
`DATABRICKS` or `BIGQUERY`. Any other dialect is opaque and the field or metric is
dropped with a warning.

Import writes the expression's portable top-level `sql`, and nothing else. A BSL
expression is Ibis deferred text, so what import produces is its own translation, and
that translation is written in `OSSIE_SQL_2026`: `source.column`, `STARTSWITH` /
`ENDSWITH` / `CONTAINS`, `MEDIAN`, `APPROX_COUNT_DISTINCT`, `/` as true division and
`TRIM` of all whitespace are that language's, not standard SQL's. Labelling it
`ANSI_SQL`, whose semantics the spec leaves undefined, would claim less than is true
and something different from what is meant. `tests/test_ibis_to_sql.py` checks every
shape import can emit against the spec's validator and looks every function up in
`core-spec/expression_language.md`.

A consumer that reads only `nonportable_dialects` entries sees no expression in a
document this converter imported. The ThoughtSpot importer writes the same string to
`sql` and to an `ANSI_SQL` entry for that reason; this one does not, because the two
labels do not mean the same thing for this SQL.

Export treats a document that uses only `sql` as what import writes, so its dimensions
and measures carry nothing extra (`id: _.id`). An expression with any dialect entry,
including a lone `ANSI_SQL` one, travels through BSL in `metadata.ossie.expression` and
comes back as it was.

### Design rule: expressions are translated by table, not compiled

Ibis can compile a BSL deferred into SQL, so it is tempting to let it do the import.
The converter does not, for four reasons:

- **No column types.** Ibis needs a typed schema to compile anything, and a BSL file
  does not carry one; the types come from the live tables the `profile` points at.
- **No portable target.** Ibis compiles to a specific engine's SQL, and to whole
  `SELECT` statements, not to a portable expression.
- **No reverse path.** Nothing in Ibis renders SQL as deferred text, so export would
  need a table anyway.
- **No runtime dependency.** `ibis-framework` would be far heavier than anything
  another converter here depends on.

A closed table either translates an expression exactly or refuses it. A partial
rewrite fails silently: an unknown function passed through, or an aggregate moved
across a join, produces a model that loads and returns the wrong number.

Ibis and BSL are used instead as test oracles, with the optional `bsl` extra installed
(see [Development](#development)): each row of both translation tables is evaluated
on DuckDB as Ossie SQL and as the Ibis text, and the values must agree; and every Ibis
expression import accepts is compiled by Ibis and compared with the SQL import writes.
The second check found two mistranslations during development, both fixed:
`_.x == None` had become `x = NULL`, and `.round(digits=2)` was accepted although Ibis
takes the digits only positionally.

## Non-portable extensions

Everything BSL has and Ossie does not is stashed in a `nonportable_extensions` entry
with `vendor_name: BORING_SEMANTIC_LAYER` and a structured `data` object, on the element
it belongs to:

| Element | Stashed keys |
|---|---|
| model (document root) | `profile` (a file-level profile) |
| dataset | `profile`, `filter`, `database`/`table` (when the dotted source cannot give them back), `extra_dimensions`, `extra_measures`, `extra_calculated_measures`, `extra_joins` (entries that did not translate, verbatim) |
| field | `is_entity`, `is_event_timestamp`, `is_time_dimension: false`, `smallest_time_grain`, `derived_dimensions`, `metadata` (keys other than `ossie`), `expr` (when not written in the canonical form), `long_form` (written as a mapping with only `expr`), `column_only` (a join key that is not a dimension) |
| metric | `calculated` (it was a calculated measure), `derived` (it was a measure written over other measures), and `expr`, `long_form`, `metadata` as for a field |
| relationship | `alias`, `type: null` (the join had no `type`), `how` |

`data` also carries `_v`, the stash layout version. Values must be JSON, which has no
date and no NaN, while YAML reads an unquoted `2024-01-31` as a date and `.nan` as a
float. Such a value in BSL `metadata` is stored as `{__ossie_bsl__: date, v: "2024-01-31"}`
(or `datetime`, `time`, `float`) and comes back as the value it was.

In the other direction, Ossie-only attributes ride in `metadata.ossie` on the BSL
dimension or measure: `label`, `display_name`, `datatype`, `ai_context`, `dimension`,
`extended_metadata`, `nonportable_extensions`, `expression` and, on a measure,
`scope`. Extensions for other vendors on a model, dataset or relationship are dropped
with a warning on export.

## Requirements

Conversion raises a `ConversionError` (rather than guessing or emitting something
invalid) when an input breaks one of these:

- the input YAML is malformed, nested too deeply to read, or not a mapping;
- any value the converter reads is the wrong kind: a list where a mapping belongs, a
  number where a name does, an expression that is not an object of strings.
  `tests/test_malformed_input.py` replaces every value of the fixtures with every other
  kind of YAML value and requires each result to convert or raise this error;
- import: a model, dimension, measure or join name is not a string; a model has a key
  BSL does not accept, no string `table`, a `database` that is
  neither a string nor a list of strings, or a
  `dimensions`/`measures`/`calculated_measures`/`joins` section that is not a mapping;
  a dimension or measure is neither a string nor a mapping with `expr`; or the file
  defines no models;
- export: the `version` is not `0.3.0.dev0`, the document uses a legacy
  `semantic_model` wrapper or root `dialects`/`vendors`, or has no string `name`;
- export: there are no datasets, two datasets share a name, or a dataset is named
  `profile` (BSL's top-level profile key);
- export: a dataset `source` is a query (a BSL model reads one table) or not a dotted
  table name;
- export: a relationship names an unknown dataset, a field its dataset does not
  declare, or an unknown `cardinality`;
- a `BORING_SEMANTIC_LAYER` extension's `data` is not an object, or one of the keys
  export acts on (`table`, `database`, `alias`, `how`, `expr`, `metadata`, the
  `extra_*` sections and the boolean markers) is the wrong kind. Keys that only carry
  a BSL value through (`profile`, `filter`, `is_entity`, ...) are written back as they
  are, since BSL reads them loosely.

An expression nested too deeply to translate is treated like any other expression
outside the table: parked on import, dropped with a warning on export.

## Notes and limitations

- **A column hidden behind a dimension or measure of the same name.** BSL reads
  `_.name` as a table column before anything else, and a file does not list the
  table's columns. With `net: _.gross - _.tax` and a measure `_.net.sum()`, import
  reads the dimension (`SUM(net)`), which is what BSL computes unless the table also
  has a column `net`, in which case BSL sums that column and the imported metric means
  something else. Import knows the column is there only when the dimension reads its
  own name (`net: _.net - _.tax`) or a join uses it as a key. The same holds for a
  measure whose name another measure uses, and for a dimension named inside another
  dimension. Renaming the dimension, or writing the measure over the dimension's own
  expression, removes the ambiguity.
- **A model `filter` does not reach Ossie.** BSL applies a model's `filter` to its
  table before computing anything, so every measure of the model is over the filtered
  rows. Ossie has no dataset-level filter. Import keeps the filter in the stash, so
  export writes it back, and warns that in Ossie the dataset's rows and metrics are not
  restricted by it: any other consumer of the imported model computes over all rows.
  The Lightdash importer treats `sql_filter` the same way (kept in its extension and
  reported), and the Omni and Snowflake importers keep view and table filters in theirs;
  no importer in this repository folds a row filter into the metric expressions.
- **Cross-dataset metrics are dropped on export.** A metric such as
  `SUM(orders.amount) / COUNT(DISTINCT customers.id)`, or
  `AGG(orders.revenue) / AGG(customers.n)`, would need a calculated measure on `orders`
  that reads a measure of the joined `customers` model. BSL 0.3.19 rejects every
  spelling of that (`_.customers.n`, `_["customers.n"]`, with or without an `orders.`
  prefix) with a `DefinitionError`, even though querying the two measures side by side
  returns fan-out-correct numbers. `test_a_calculated_measure_cannot_reach_a_joined_model`
  pins this behaviour, so it fails when a BSL release adds support
  ([boring-semantic-layer#309](https://github.com/boringdata/boring-semantic-layer/pull/309))
  and the converter can then decompose such metrics.
- **Duplicate names.** Two datasets of one name are an error. A second field of one
  name on a dataset, and a metric whose name its model already uses, are dropped with a
  warning.
- **Metrics BSL cannot hold.** A measure reads a plain table, so a metric that calls
  `AGG(source.measure)` is dropped with a warning, as is a model-scoped metric that
  mixes `AGG(dataset.metric)` with fields or other aggregates. A metric whose name is
  already used on its model (a model-scoped metric named like one of the dataset's own
  metrics or fields) is dropped with a warning.
- **A measure named like a dimension is parked.** A dataset's fields and metrics share
  one namespace in Ossie, so import keeps such a measure in the stash with a warning,
  along with any measure or calculated measure that names it. A model whose dimension
  is named `source` hides the `source.column` form, so a measure there that reads a
  column no dimension passes through is parked too.
- **Calculated measures are inlined.** After an import, a calculated measure is an
  ordinary Ossie metric over the dataset's fields and columns. Editing that metric, or
  one of the measures it named, makes export write it as a measure rather than a
  calculated measure, because the stashed BSL text no longer describes it.
- **No model-level slot.** A BSL file has no model name, description or AI context, so
  export drops the model's `description` and `ai_context` with a warning. The name is
  not warned about, since every import supplies one.
- **Names and case.** BSL names are exact strings. Ossie compares a regular identifier
  without regard to case and a quoted one exactly, so a metric refers to a field named
  `on`, which has to be quoted in SQL, as `"ON"`; import writes that, and export reads
  it back. Two dimensions of one model whose names differ only in case (`Amount`,
  `amount`) are distinct in BSL and one identifier in Ossie: they are imported as two
  fields, and a metric that names either unquoted is ambiguous to an Ossie consumer.
- **Source quoting.** A BSL model has no slot for how a name was quoted. Exporting
  `"DB"."Orders"` writes `database: DB`, `table: Orders`, which BSL reads as exactly
  those names; import then writes `DB.Orders`. Export warns whenever the source would
  not come back as it was written.
- **The stash never overrides a core field.** Export replays what import stashed only
  while the Ossie model still says the same thing: a stashed `database`/`table` only
  while `source` is the one import wrote (otherwise it is dropped with a warning and
  the source is split), a stashed expression text only while it still gives the
  expression's SQL, and a stashed `is_entity: false` not at all once the field is the
  dataset's `primary_key`. A `column_only` field that has since been given a
  description, datatype or any other attribute is exported as a dimension.
- **Keys.** BSL marks entity dimensions, not keys, so a composite `primary_key` and all
  `unique_keys` are dropped with a warning. Import derives `primary_key` only from a
  model's single `is_entity` dimension, and only when every join that treats the model
  as its "one" side uses that dimension; otherwise Ossie's validator would report that
  the relationship does not cover the key, and the flag stays in the stash.
- **Joins and cardinality.** `type: one` says each row of the declaring model matches at
  most one row of the joined model, which is `ManyToOne`, the Ossie default, so import
  leaves `cardinality` unwritten. `type: many` is `OneToMany`. BSL has no one-to-one
  join type, so `OneToOne` is exported as `one` with a warning. BSL supports only left
  joins (`how` other than `left` is rejected by BSL itself) and `cross` joins have no
  Ossie form, so both are kept in the stash on import. Multi-column and self
  relationships, and relationships on a computed field, have no BSL join and are dropped
  with a warning. So is a relationship that closes a cycle (`a` joins `b` and `b` joins
  `a`): BSL builds joins in file order and cannot load models that join each other, so
  the later relationship is dropped and the warning names the cycle. A relationship's
  `ai_context` is dropped. A relationship whose name is not the one import would give it
  back (`<from>_to_<to>`, or the join alias) is warned about.
- **What BSL says when it loads an export.** A dataset's single-field `primary_key`
  becomes `is_entity` on both sides of a join, and for an ordinary many-to-one join BSL
  0.3.19 then prints "Grain mismatch detected ... Upgrading join_one to join_many for
  automatic pre-aggregation". The numbers are right (the gated tests compare them); the
  message is BSL describing how it will compute them. On a model that has joins, BSL
  names every measure `model.measure`, and that is the name to query: a bare measure
  name is computed over the joined rows.
- **Order.** `Ossie -> BSL -> Ossie` keeps every dataset, field, metric and relationship
  it can represent, but returns the datasets in BSL file order (join targets first),
  not in the order the Ossie document listed them.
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
against the core-spec JSON schema and run through everything the spec's own
`validate.py` runs on a file (references, key coverage, metric and field scoping, SQL),
with warnings treated as failures. Without the submodule the run stops with a usage error
rather than skipping.

The suite has table-driven tests for both translators and for the field and column
resolution between them, a seeded check that they agree, golden import and export
fixtures compared both as documents and as text, round trips from both ends
(`BSL -> Ossie -> BSL` must reproduce the model), a seeded generator plus Hypothesis
properties for both directions, a sweep that feeds both directions every fixture with
each value replaced by every other kind of YAML value, a test for each warning and
each error by its message, and CLI tests, including file I/O under a non-UTF-8 locale.

`tests/test_bsl_loads_output.py` additionally needs BSL and Ibis, which are an optional
extra rather than test dependencies, so CI skips it:

```bash
uv sync --extra bsl --python 3.13     # the Python the extra was last run on
uv run pytest tests/test_bsl_loads_output.py
```

It asks four things of BSL and Ibis themselves:

- **Does BSL load what export writes?** Every exported fixture is loaded with
  `from_config` over in-memory DuckDB tables and every model is queried. A join is
  checked by the numbers BSL computes through it, in both directions.
- **Does a translated expression compute the same thing?** Each row of the tables in
  `test_sql_to_ibis.py` (export) and `test_ibis_to_sql.py` (import) is evaluated twice
  on DuckDB, the Ossie SQL as SQL and the Ibis text through Ibis, over rows with NULLs,
  zeros, negatives, duplicates, a rounding tie and whitespace, and the values are
  compared. The one row known to differ (`CONCAT` and NULL) is asserted to differ. A
  further test checks that the rows tell lookalikes apart (`AVG` from `SUM`, sample from
  population, `IN` from `NOT IN`).
- **Does import write the SQL Ibis would?** Every expression import accepts, from the
  table and from the fixtures, is compiled with `ibis.to_sql` and compared with the
  converter's SQL as parsed trees. Named normalisation rules cover spellings that differ
  but mean the same (`EXTRACT(YEAR FROM x)` vs `YEAR(x)`); each must fire at least once.
  This checks the import translator only: the text it starts from is what export wrote.
- **Does BSL resolve names the way import assumes?** See
  [Fields and columns](#fields-and-columns). Each rule is pinned, and the metrics import
  writes for such models are evaluated as SQL and compared with what BSL computes.

The TPC-DS golden test and its exact warning count read
`tests/fixtures/spec_tpcds_semantic_model.yaml`, a copy of the spec's
`examples/tpcds_semantic_model.yaml` that records the spec commit it was taken from, so
a change to the example upstream cannot fail this converter's CI when the submodule is
bumped. The live example is still exported, re-imported and validated, without pinning
what comes out. `tests/fixtures/tpcds_bsl.yml` is the export of the copy; to refresh
both when the example changes:

```bash
cp ../ossie/examples/tpcds_semantic_model.yaml tests/fixtures/spec_tpcds_semantic_model.yaml
uv run ossie-bsl export -i tests/fixtures/spec_tpcds_semantic_model.yaml -o tests/fixtures/tpcds_bsl.yml
```

and restore the ASF header and the note at the top of each file (the note in the copy
names the spec commit).
