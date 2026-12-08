# Review: Boring Semantic Layer converter (`bsl/`)

Independent review of `upstream/main..bsl-converter-ossie-0.3` (15 commits, head `3059cab`),
against `upstream/main` at `b5b08ac` and the pinned `ossie` submodule (`0d83b6d`, spec
`0.3.0.dev0`). Environment: Python 3.13, `uv sync --locked --extra bsl`, BSL 0.3.19,
Ibis 11.0.0, sqlglot 30.38.0, DuckDB as the engine for evaluation.

The correctness, conformance, round-trip and robustness findings are from my own reading
and runs. The test-suite audit (83 mutants) and the repository-fit and compliance checks
were run by two parallel reviewers on the same checkout; I relay their reproduced results
and did not re-run their mutants.

Every finding is marked **CONFIRMED** (reproduced with the input shown) or **SUSPECTED**
(reasoned from reading, not run). Ranks: **blocking**, **should fix**, **minor**.

## Summary

The converter is careful and, in most of what it claims, correct. The expression
translators in particular held up: about 230 expressions evaluated on both sides against
DuckDB data with NULLs, negatives and mixed types agreed on operator precedence,
NULL handling in `IN`/`NOT IN`/`BETWEEN`/`CASE`, `SUBSTRING` offsets, date parts and
truncation, casts and every aggregate in the table. Export (Ossie to BSL) is the stronger
direction: every loss I could construct was either warned about or raised.

The problems are concentrated in import (BSL to Ossie), and they share a cause: the
importer has no schema, and in three places it resolves the ambiguity silently rather
than warning or refusing, which is the opposite of what the README promises ("never
guessed").

| Rank | CONFIRMED | SUSPECTED |
|---|---|---|
| Blocking | 3 | 0 |
| Should fix | 12 | 1 |
| Minor | 19 | 1 |

The three that matter most:

1. **B1.** BSL *does* resolve dimension names inside measures and other dimensions. The
   README and `scoping.py` say it does not, and import is built on that premise, so
   `_.is_delayed.sum()` over a computed dimension is imported as
   `SUM(source.is_delayed)`: a column that does not exist.
2. **B2.** A model-level `filter` is moved to the stash with no warning, so every imported
   metric silently aggregates rows the BSL model excludes.
3. **B3.** The CLI opens files without `encoding="utf-8"`. Under a non-UTF-8 locale it
   crashes on any non-ASCII model; the repository has a shared test for exactly this
   (`test_support/cli_encoding.py`) that this converter does not run and would fail.

---

## Blocking

### B1. Import assumes BSL measures cannot see dimensions; BSL 0.3.19 can — CONFIRMED

`bsl/src/ossie_bsl/scoping.py:172-180` (`DatasetScope.column`), `bsl/src/ossie_bsl/bsl_to_ossie.py:255`,
claim at `bsl/README.md:102-104` and `bsl/src/ossie_bsl/scoping.py:20-22`.

The README states: "A BSL measure and a BSL join key read the columns of the model's
table. BSL does not resolve a dimension name there (checked against BSL 0.3.19)." For join
keys that is true (`left_on: d` naming a dimension fails with `'Table' object has no
attribute 'd'`). For measures, and for dimensions that name other dimensions, it is false.

Input, loaded with BSL 0.3.19 over a table with only `carrier` and `dep_delay`
(`[30, 0, 120]`):

```yaml
flights:
  table: flights
  dimensions:
    carrier: _.carrier
    is_delayed: _.dep_delay > 15
    delay_hours: _.dep_delay / 60
    delay_bucket: _.delay_hours.round()
  measures:
    delayed_flights: _.is_delayed.sum()
    total_delay_hours: _.delay_hours.sum()
```

BSL evaluates it: `delayed_flights = 2`, `total_delay_hours = 2.5`, and groups by
`delay_bucket`. So `_.is_delayed` in a measure is the dimension, and `_.delay_hours` in
another dimension is the dimension. (When a column and a computed dimension share a name
the column wins: with dimension `amount: _.amount - _.discount`, `_.amount.sum()` returned
150, the raw column, not 147. So the rule is "column first, then dimension".)

What import produces:

```yaml
- name: delay_bucket
  expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: ROUND(delay_hours)}]}
metrics:
- name: delayed_flights
  expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: SUM(source.is_delayed)}]}
- name: total_delay_hours
  expression: {nonportable_dialects: [{dialect: ANSI_SQL, expression: SUM(source.delay_hours)}]}
```

No converter warning. `source.is_delayed` and `source.delay_hours` name source columns that
do not exist, and `ROUND(delay_hours)` in a field expression means the source column
`delay_hours` (the spec forbids field-to-field references). The spec validator notices the
field case and warns (`'delay_hours' is the source column, not the field 'delay_hours'
defined as 'dep_delay / 60'`), which the suite's own gate would treat as a failure; no
fixture or generated model contains the shape, so nothing fails.

What should happen: a name that is a computed dimension and not a pass-through is, absent
a schema, ambiguous between "column of that name" and "the dimension". The meaning BSL
gives it when the file loads at all without such a column is the dimension, so the
faithful translation is the field reference `SUM(is_delayed)` in a metric and the inlined
expression in a field (`ROUND(dep_delay / 60)`), or at the least a warning and a parked
entry. Writing measures over named boolean or derived dimensions is ordinary BSL style, so
this is not an exotic input. The README sentence and the `scoping.py` docstring need
correcting either way, and a gated test should pin the BSL behaviour the design relies on
(there is none: the "checked against BSL 0.3.19" claim has no test behind it).

### B2. A model `filter` is stashed without a warning; imported metrics lose it — CONFIRMED

`bsl/src/ossie_bsl/bsl_to_ossie.py:171-173`.

```yaml
orders:
  table: orders
  filter: _.status == 'active'
  dimensions: {status: _.status}
  measures: {revenue: _.amount.sum(), n: _.count()}
```

Import emits `revenue = SUM(source.amount)` and `n = COUNT(*)` over `source: orders`, puts
`filter` in the dataset stash, and issues **no warning**. In BSL every measure of this model
is computed over active orders only; in the Ossie document they are computed over all
orders. Any consumer other than this converter's own export gets different numbers.

The README lists `filter` among the stashed keys but does not list it as a loss, and its
headline rule is that what cannot be represented is warned about. Minimum fix: warn that
the dataset's metrics no longer carry the filter. Better: the filter is a scalar predicate
the importer can already translate, so it can be folded into each metric
(`SUM(amount) FILTER (WHERE status = 'active')`, which `OSSIE_SQL_2026` requires engines
to support) or the model refused when the filter does not translate.

### B3. CLI reads and writes with the locale encoding — CONFIRMED

`bsl/src/ossie_bsl/cli.py:61`, `bsl/src/ossie_bsl/cli.py:72`.

```
$ printf 'a:\n  table: t\n  dimensions:\n    "café": _.x\n' > ok.yml
$ LC_ALL=C PYTHONUTF8=0 ossie-bsl import -i ok.yml
...
UnicodeDecodeError: 'ascii' codec can't decode byte 0xc3 in position 36: ordinal not in range(128)
```

Same failure with `-o`. On Windows (cp1252 default) the read does not crash, it silently
produces mojibake, and the write can fail on characters cp1252 lacks, because `dump_yaml`
uses `allow_unicode=True`.

This is a repository convention, not a preference: `solid/src/ossie_solid/cli.py:79,86`,
`cube/src/ossie_cube/cli.py:169,193,224` and `snowflake/src/ossie_snowflake/cli.py:40,43`
all pass `encoding="utf-8"` (Snowflake `utf-8-sig`), and `test_support/cli_encoding.py`
exists to run each CLI under `LC_ALL=C` with Korean text and an emoji. Seven converters
have a `tests/test_cli_encoding.py` that uses it; `bsl` has none. Fix: `encoding="utf-8"`
on both opens and add the shared test.

Related, same lines, CONFIRMED (counted under S8): a `UnicodeDecodeError` on a non-UTF-8 file
(`table: "t\xe9"` in Latin-1) and any `OSError` from the output path
(`-o /nonexistent/dir/out.yaml`) escape as tracebacks, because only the read is inside the
`try` and only `ConversionError`/`OSError` are caught. The README says errors print
`Error: ...` and exit 1.

---

## Should fix

### S1. Boolean aggregates are imported as SQL most engines reject — CONFIRMED

`bsl/src/ossie_bsl/ibis_to_sql.py:415-446` (`aggregate`).

`(_.delay > 15).sum()` becomes `SUM(source.delay > 15)` and `(_.delay > 15).mean()`
becomes `AVG(source.delay > 15)`, labelled `ANSI_SQL`. Ibis itself does not compile them
that way: on DuckDB, Postgres, Snowflake and BigQuery it emits
`SUM(CAST(x > 0 AS INT))` / `AVG(CAST(x > 0 AS INT))`. Evaluated on DuckDB, the
converter's `AVG(n > 0)` fails (`No function matches ... avg(BOOLEAN)`) while the BSL
expression returns `0.5`. Counting or averaging a predicate is one of the most common BSL
measure shapes. Where the receiver is visibly boolean (a comparison, `&`, `|`, `~`,
`isnull`, `isin`, `between`, `like`, a string predicate), emit
`SUM(CASE WHEN ... THEN 1 ELSE 0 END)`; where it is a bare column the type is unknown and
the README should say so. The Ibis oracle in `test_bsl_loads_output.py` does not catch
this because the corpus has no aggregate over a predicate.

### S2. String concatenation of two columns is imported as arithmetic, silently — CONFIRMED

`bsl/src/ossie_bsl/ibis_to_sql.py:337-339`, `:539-546` (`_is_string`).

| BSL | Imported SQL | On DuckDB |
|---|---|---|
| `_.first + _.last` | `first + last` | Binder error (`+(VARCHAR, VARCHAR)`) |
| `_.first.coalesce('') + _.last` | `COALESCE(first, '') + last` | same |
| `_.a + _.b + 'x'` | `a + b \|\| 'x'` | mixed |

The module docstring and one clause in the README table acknowledge that `+` is read as
addition unless an operand is "visibly a string", but no warning is issued, the limitation
is not in "Notes and limitations", and the string heuristic is narrower than it could be
(`coalesce`/`ifelse`/`nullif` with a string literal argument are not recognised). A full
name built from two columns is the canonical example of a computed dimension. At minimum
warn on `+` between two operands of unknown type, or park the entry; better, widen
`_is_string`.

### S3. `EXTRACT(WEEK FROM x)` in a `BIGQUERY` expression changes meaning — CONFIRMED (translation), semantics from BigQuery documentation

`bsl/src/ossie_bsl/sql_to_ibis.py:111`, `:518-522`.

A `BIGQUERY` dialect entry `EXTRACT(WEEK FROM d)` exports as `_.d.week_of_year()`. Ibis
compiles that for BigQuery to `EXTRACT(isoweek FROM d)`. BigQuery's `WEEK` is the
Sunday-based week number 0 to 53; `ISOWEEK` is the ISO week 1 to 53. For 2021-01-03 they
are 1 and 53. The README refuses day-of-week for exactly this class of reason. Refuse
`WEEK` when the dialect is `BIGQUERY` (and accept `ISOWEEK` there).

### S4. Stashed `database`/`table` override an edited `source` — CONFIRMED

`bsl/src/ossie_bsl/ossie_to_bsl.py:151-154`.

```yaml
- name: orders
  source: prod.sales.orders_v2          # edited after import
  nonportable_extensions:
  - vendor_name: BORING_SEMANTIC_LAYER
    data: {_v: 1, database: [dev], table: orders_old}
```

Export writes `table: orders_old`, `database: [dev]`, no warning. The expression stash is
guarded (it is replayed only while it still translates to the same SQL, which I confirmed
for fields, measures and calculated measures); this one is not. Replay the stashed pair
only when it still joins to the current `source` (import already computes that join at
`bsl_to_ossie.py:156-164`).

The same pattern, smaller: `ossie_to_bsl.py:221` lets a stashed `is_entity: false` win over
a `primary_key` added later (the key field is written `is_entity: false`, no warning), and
`ossie_to_bsl.py:177` skips a `column_only` field as a dimension even after a description,
label or datatype was added to it, dropping those without a warning. Both CONFIRMED.

### S5. A quoted or unusual `source` is split on every dot — CONFIRMED

`bsl/src/ossie_bsl/_common.py:301-320`.

| Ossie `source` | Exported |
|---|---|
| `"DB"."My Schema"."Orders"` | `database: ['"DB"', '"My Schema"']`, `table: '"Orders"'` (quote characters kept) |
| `"my db"."sch.ema".tbl` | `database: ['"my db"', '"sch', 'ema"']` |
| `read_csv('x.csv')` | `database: read_csv('x`, `table: csv')` |
| `VALUES (1)`, `TABLE(fn())` | accepted as a table name |
| `with.t` (schema named `with`) | `ConversionError: source is a query` |

No warning in any accepting case. Ibis receives the strings as identifiers, so a table
literally named `"Orders"` with the quotes is looked up. Parse the source as a dotted
identifier (sqlglot is already a dependency: `exp.to_table`), unquote the parts, and
decide "query" from the parse rather than a `select|with` prefix regex. The regex also
makes import produce a document its own export rejects: a BSL model with
`table: select` imports cleanly and then fails export with "source is a query", although
the stash holds the original `table`.

### S6. `CONCAT` is translated to `+`, which propagates NULL — CONFIRMED

`bsl/src/ossie_bsl/sql_to_ibis.py:558-567`.

`CONCAT(s, g)` exports as `_.s + _.g`. On DuckDB, with one side NULL, SQL `CONCAT`
returns the other side (`'y'`) and the BSL expression returns NULL; Postgres and SQL
Server `CONCAT` behave like DuckDB. `CONCAT` is also not in the README's table of
translated constructs, so this is an undocumented translation as well as an inexact one.
Either refuse it or document it next to the `TRIM` and division notes.

### S7. Import output is labelled `ANSI_SQL` but is written in Ossie's own dialect — CONFIRMED

`bsl/src/ossie_bsl/_common.py:253-255` (`expression_of`).

What import emits is not ANSI SQL in several ways, all visible in output above:
`source.column` qualifiers (an Ossie scoping construct), `STARTSWITH`/`ENDSWITH`/`CONTAINS`
"spelled as core-spec/expression_language.md does" (DuckDB: `Scalar Function with name
startswith does not exist`), `MEDIAN`, `APPROX_COUNT_DISTINCT`, and `/` meaning true
division (`_.n.sum() * (1/2)` imports as `SUM(n) * (1 / 2)`, which is `0` under ANSI
integer division and `0.5` in BSL). The README itself argues that Ibis division "is what
`OSSIE_SQL_2026` defines `/` to be" and then labels the result `ANSI_SQL`, where the spec
says the semantics are "undefined to Ossie itself".

The stated reason (other exporters read only dialect entries) is real, and `ANSI_SQL`-only
is common in this repository, so this is not a conformance failure. But the honest form is
the top-level `sql` (optionally with the `ANSI_SQL` entry beside it for those exporters).
It would also remove the largest piece of noise in the exported BSL: because import only
recognises a lone `ANSI_SQL` entry as "plain" (`is_plain`, `_common.py:282-292`), exporting any
spec-idiomatic model that uses `sql:` attaches a `metadata.ossie.expression` copy to every
dimension and measure, including `id: {expr: _.id, metadata: {ossie: {expression: {sql: id}}}}`.
`tests/fixtures/tpcds_bsl.yml` is 538 lines largely for this reason, and that is the first
file a reviewer will open.

### S8. Malformed input reaches the user as a Python traceback — CONFIRMED

The README promises a `ConversionError` for malformed input. These raise something else:

| Input | Exception | Where |
|---|---|---|
| Ossie `fields: {x: 1}` or `fields: [x]` | `AttributeError` | `scoping.py:50` |
| Ossie field `expression: x` (a string) | `AttributeError` | `_common.py:267` |
| Ossie `from_columns: [[x]]` | `TypeError: unhashable type` | `ossie_to_bsl.py:467` |
| Ossie `nonportable_extensions: [abc]` | `AttributeError` | `ossie_to_bsl.py:169` |
| Ossie field `sql` with 400 nested parentheses | `RecursionError` | `sql_to_ibis.py:235-236` (only `ParseError`/`TokenError` caught around `parse_one`) |
| stash `extra_dimensions: foo` / `extra_measures: [a]` | `AttributeError` | `ossie_to_bsl.py:484` |
| field stash `metadata: [1]` or `metadata: abc` | `TypeError` / `ValueError` | `ossie_to_bsl.py:549` |
| BSL `database: 5` | `TypeError` | `bsl_to_ossie.py:162` |
| BSL `metadata: {ossie: {expression: 5}}` | `AttributeError` | `bsl_to_ossie.py:320` |

The CLI catches only `ConversionError` and `OSError`, so each is a stack trace. Stash
values are also passed through unvalidated when they have the right container type:
`table: 5`, `how: sideways`, `is_entity: maybe`, `alias: 5` all reach the BSL output
without a warning.

A sweep that replaced every node of four fixtures with thirteen other YAML values (9,802
conversions) found 1,409 non-`ConversionError` exceptions from 24 sites on export and 55
from 2 sites on import (`database: true` at `bsl_to_ossie.py:162`; join `model: []` at
`bsl_to_ossie.py:547`). A model value of 3,000 nested `[` is a `RecursionError` out of
PyYAML (`load_yaml`, `_common.py:164`, catches only `yaml.YAMLError`). Solid fixed this
class during review and keeps `solid/tests/test_malformed_input.py` as a permanent sweep.

### S9. Nothing checks what an exported expression means — CONFIRMED

`bsl/tests/test_bsl_loads_output.py:479-510`, `:221-263`; claim at `bsl/README.md:203-207`.

The README says "every expression in the test corpus is compiled by Ibis and compared with
what the converter produced". The gated test takes the Ibis text that *export produced*,
runs it back through `ibis_to_sql`, and compares that with Ibis's compile of the same text.
The original Ossie SQL is never compared with anything, so the oracle exercises only the
import translator. Single-line mutants of `sql_to_ibis.py` confirm it: `AVG` mapped to
`sum`, `STDDEV_POP` to sample, `VARIANCE` to population, `SUBSTRING` start not shifted,
`NOT IN` emitted as `isin`, comparison parentheses dropped, and `COUNT(DISTINCT)` mapped to
`approx_nunique` each leave the gate file at 192 passed. Flipping the join type on export,
flipping cardinality on import, and swapping `left_on`/`right_on` also pass the gate.
Those mutants are killed in CI, but only by the hand-written expected strings in
`test_sql_to_ibis.py`, so export correctness rests on one human-written string per shape.

No test compares numbers. `_query_every_model` calls `.execute()` and discards the result;
the only numeric assertion on converter output in the suite is
`df["flight_count"].sum() == 3` (line 244). The sample tables are three rows with no NULLs,
zeros, negatives or duplicates. Calculated measures, where division lives, are not in the
oracle corpus at all, and 87 of the 114 fixture oracle cases are a bare column or
`_.count()`. That is why S1 (no aggregate over a predicate in the corpus) and B1 (no
measure over a dimension name) went unnoticed.

Two of the oracle's normalisation rules also remove exactly the differences that matter
for S7: `float-division` (line 434) strips Ibis's `CAST(... AS DOUBLE)` and
`trim-whitespace` (line 370) strips its explicit whitespace set, both justified by
`OSSIE_SQL_2026` semantics although the output is labelled `ANSI_SQL`. Reproduced: a
calculated measure `_.n / _.buyers` and a measure `_.note.strip().length().sum()` give 1.5
and 3 in BSL on DuckDB; the imported SQL (`COUNT(*) / COUNT(DISTINCT source.customer_id)`,
`SUM(LENGTH(TRIM(source.note)))`) gives 1 and 4 on SQLite. A rule counts as "needed" when
it fires on either side, and `approx-distinct` and `not-like` fire only on the converter's
side, so `test_every_normalization_rule_was_needed` does not show a rule reconciles a real
Ibis difference.

What should exist: for each row of the `test_sql_to_ibis.py` table, evaluate the SQL and
the emitted Ibis over data with NULLs and compare values (the harness I used for this
review is about sixty lines over DuckDB).

### S10. Round-trip and property tests agree by construction; goldens ignore text — CONFIRMED

`bsl/tests/_roundtrip_helpers.py:111-121`, `:234-237`, `:397`; `bsl/tests/test_bsl_to_ossie.py:45`;
`bsl/tests/test_ossie_to_bsl.py:89,120`; `bsl/tests/test_cli.py:40`.

- The Ossie generator builds every SQL string by calling `ibis_to_sql.translate` on one of
  six scalar and six aggregate shapes, so `Ossie -> BSL -> Ossie` only ever sees SQL the
  converter writes itself. Names are always `m0`/`d0`/`f0` or from a fixed pool: no
  uppercase, unicode, spaces, quotes or dots, no hand-spelled SQL, no composite keys,
  self-joins, cycles or empty models.
- `ibis_to_sql` derives its unit and part tables from `sql_to_ibis`, so a wrong entry is
  wrong the same way in both directions: `"HOUR": "h"` changed to `"H"` survives the whole
  suite.
- `test_translator_roundtrip.py` asserts invertibility, not meaning.
- In 83 mutants the Hypothesis tests were never the only killer; they cost 31 of the 73
  seconds.
- Every golden and round-trip comparison is on parsed dicts. Reversing `_ordered_model`,
  making `_reorder` a no-op, `allow_unicode=False`, truncating the CLI's output by one
  character, removing the YAML 1.1 boolean quoting (`style = None` in `_represent_str`) and
  loading with plain `yaml.SafeLoader` all survive. The README's `on`/`off`/`yes`/`no`
  behaviour therefore has no test (it does work: I checked it by hand).
- `flights_ossie.yaml` and `features_ossie.yaml` are converter output pinned and used as
  the expectation in both directions. Only `hand_authored_ossie.yaml` and the TPC-DS
  warning list state an expectation independently.

### S11. Behaviours, warnings and errors with no test that would notice — CONFIRMED

36 of 83 single-change mutants survive the CI configuration (35 with the gate). Beyond
those above, the ones a user would feel:

- Translator rows: `EXTRACT(DAY ...)` mapped to `day_of_year`, `CAST AS TIME` to
  `timestamp`, `CAST AS FLOAT` to `int64`, `.minute()` imported as `SECOND`, a NULL literal
  exported as `0` (`sql_to_ibis.py:352` is never executed).
- Refusals removed without a failure: `isin([])`, negative `substr` start, `_.count()`
  inside a calculated measure, `AGG(...) FILTER`.
- `pick_expression` preference order swapped; a warehouse dialect parsed with the default
  reader.
- Stash handling: a stale *measure* `expr` always trusted (`ossie_to_bsl.py:389` never
  executed; only fields and calculated measures have a stale-stash test), a parked entry
  overwriting a live one, `column_only` trusted on a computed field, the stashed
  `table`/`database` replay (`ossie_to_bsl.py:152` never executed, which is S4).
- Warnings never asserted: `bsl_to_ossie.py:308, 442, 445, 470`;
  `ossie_to_bsl.py:169, 283, 319, 324, 422, 487`. Five more
  (`ossie_to_bsl.py:135, 138, 140, 167, 420`) are pinned only by `len(caught) == 25`.
- `ConversionError`s never raised in a test: `_common.py:110, 118, 185, 296, 313, 317`;
  `bsl_to_ossie.py:102, 240, 305, 343`; `ossie_to_bsl.py:76, 437`.
- CLI: only a missing input file and one `ConversionError` are tested.
  `test_warnings_go_to_stderr` (`test_cli.py:43-46`) wraps the call in `pytest.warns`,
  which intercepts the warning, and asserts on stdout; it cannot fail on the behaviour it
  is named for.

Line coverage in the CI configuration is 93%. What the tests do well is listed under
"sound" below.

### S12. Loss warnings are raw `UserWarning`s — CONFIRMED

`bsl/src/ossie_bsl/_common.py:95`; `bsl/src/ossie_bsl/cli.py` (no handler).

Each loss prints two stderr lines from the CLI: an absolute path into the installed
package, then a line of converter source.

```
/.../ossie_bsl/bsl_to_ossie.py:257: UserWarning: [a.y] dimension not translated (...); kept in the stash
  warn(f"{model}.{name}", f"dimension not translated ({why}); kept in the stash")
```

The interop harness turns each stderr line into a diagnostic, so the TPC-DS export shows
two "issues" per loss, half of them source code. For library callers the category is plain
`UserWarning`, nothing is exported from `__init__.py` to filter on, and Python's default
filter shows a repeated message once per process, so converting several files in one
process hides later losses. The Solid converter changed exactly this during its review
(commit 5e25276 on the #83 branch: "They are now a ConversionWarning, exported with
ConversionError") and its CLI prints `Warning: <msg>`.

### S13. The TPC-DS golden and its exact warning count read the live submodule example — fact CONFIRMED, objection SUSPECTED

`bsl/tests/test_ossie_to_bsl.py:87-114`; `bsl/README.md:299`, `:338`.

`test_golden_tpcds_export` and the `len(caught) == 25` assertion read
`ossie/examples/tpcds_semantic_model.yaml` from the submodule, which Dependabot bumps
weekly and which the workflow triggers on. Any upstream edit to that example fails this
converter's CI on the bump PR with the converter unchanged. Solid met this in review and
moved to a fixture copy noting the spec commit
(`solid/tests/fixtures/spec_tpcds_semantic_model.yaml`); the BSL fixture's comment "the
input is read from there, never copied" is the opposite choice. Copying an apache/ossie
example raises no licence question.

---

## Minor

- **M1. Duplicate field names in a dataset: last one wins, silently** — CONFIRMED.
  `ossie_to_bsl.py:182`. Two fields `x` (`sql: x`, `sql: y`) export one dimension
  `x: _.y`. Duplicate datasets raise; duplicate metrics warn; fields do neither.
- **M2. `COUNT(a, b)` exports as `_.a.count()`** — CONFIRMED. `sql_to_ibis.py:467-480`
  never checks `node.expressions`; the second argument is dropped without a warning.
  `MIN(a, b)` is correctly refused.
- **M3. `COUNT(1)` and `SUM(1)` are refused** ("expression references no column") —
  CONFIRMED. `sql_to_ibis.py:280-282`. Safe, since the metric is dropped with a warning,
  but `COUNT(1)` is a very common spelling of `COUNT(*)` and translating it is exact.
- **M4. Constant sub-expressions are evaluated by Python on export** — CONFIRMED.
  `x + (1/0)` exports as `_.x + 1 / 0`, which raises `ZeroDivisionError` when BSL
  evaluates the text, rather than producing a per-row result or SQL error.
- **M5. `d > DATE '2020-01-01'` is refused with a misleading reason** ("method call on the
  constant '2020-01-01'") — CONFIRMED. Typed date literals, `CURRENT_DATE`, and `CASE`
  without `ELSE` (`SUM(CASE WHEN c THEN x END)`) are all refused; each is common in metric
  definitions and each has an exact Ibis form. This limits usefulness rather than
  correctness, but the README's "Refused" list does not mention them.
- **M6. Bitwise operators on integers import as boolean logic** — CONFIRMED.
  `_.n & 3` -> `n AND 3`, `~_.n` -> `NOT n`, `_.n | 1` -> `n OR 1`
  (`ibis_to_sql.py:333-336`, `:352-356`); DuckDB returns booleans where BSL returns
  integers. Rare, and unknowable without types; worth a line in the README.
- **M7. Mixed-case identifiers are not quoted on import** — SUSPECTED. `_.Amount`
  becomes unquoted `Amount`, which the expression language normalises to `AMOUNT`
  ("Regular identifiers are upper cased"), while the Ibis column name is exact-case.
  With dimensions `Amount`, `amount` and `AMOUNT` on one model, import emits
  `SUM(Amount)` and `SUM(amount)` against three fields that all normalise to the same
  identifier. The validator accepts it; I did not evaluate it on a case-folding engine.
- **M8. Non-string dimension and measure keys are stringified silently** — CONFIRMED.
  A dimension keyed `null` becomes a field named `None`; a date key becomes its `str()`.
  Non-string *model* names raise (`bsl_to_ossie.py:102`); the inconsistency is the issue.
- **M9. `BSL -> Ossie -> BSL` does not always "reproduce the input file"** (README:32-33) —
  CONFIRMED. Model order changes when a model is declared before its join target
  (`a` then `b` comes back `b` then `a`; BSL 0.3.19 accepts either order for a one-hop
  join), and empty sections (`dimensions:` null, `joins: {}`) disappear. Both harmless;
  the claim should say "reproduces the model, up to model order and empty sections".
  Likewise `Ossie -> BSL -> Ossie` reorders `datasets` (TPC-DS: `store_sales` moves from
  first to last) without a warning or a README note.
- **M10. The stash layout version is written and never read** — CONFIRMED.
  `_common.py:201` pops `_v`; a stash with `_v: 99` is replayed as if current.
- **M11. Parked entries are replayed without checking they still fit** — CONFIRMED.
  `ossie_to_bsl.py:477-489`: a parked join to a model that no longer exists
  (`model: nowhere`) and a parked `filter` naming a removed column are written back with
  no warning. They are BSL-only text, so this is defensible, but the result does not load.
- **M12. A relationship cycle rejects the whole model** — CONFIRMED.
  `ossie_to_bsl.py:508-513`. I verified the premise (BSL 0.3.19 raises "Joined semantic
  models must have unique names" for mutual joins, and silently loses two-hop dimensions
  when a join target is declared after its user), so the ordering logic is right. But a
  cyclic relationship graph is valid Ossie, and every other unrepresentable relationship is
  dropped with a warning; raising here is inconsistent, and it means a BSL file with two
  models that join each other imports and then cannot be exported.
- **M13. Foreign-vendor extensions on a model, dataset or relationship are dropped** —
  CONFIRMED, warned, documented. The spec says "Consumers MUST preserve `data` they do
  not understand". Fields and metrics do preserve them (in `metadata.ossie`); the other
  three have no BSL slot. Other converters here do the same, so I note it only because a
  reviewer may quote the sentence.
- **M14. Two tests are order- or seed-dependent** — CONFIRMED.
  `test_every_normalization_rule_was_needed` (`test_bsl_loads_output.py:513`) fails when
  run alone or under `-k`, because it reads a module-global filled by other tests. The
  Hypothesis settings (`test_roundtrip_properties.py:36-40`) set no `derandomize` or
  seed, so CI draws different examples each run; and `_HypothesisRnd.chance(p)` (line 49)
  ignores `p`, so the Hypothesis distribution is not the seeded one.
- **M15. Exported star schemas trigger a BSL warning on load** — CONFIRMED. With
  `primary_key` on both sides exported as `is_entity`, BSL prints "Grain mismatch detected
  ... Upgrading join_one to join_many for automatic pre-aggregation" for an ordinary
  many-to-one join (visible in the suite's own output). The numbers were right in every
  case I checked; it is worth a README note so users are not alarmed.
- **M16. `ROUND` is absent from the README's "where the two sides differ" list** —
  CONFIRMED by reading. The spec fixes half-away-from-zero; Ibis delegates to the
  backend. DuckDB agreed on the values I tried.

---

- **M17. `BORING_SEMANTIC_LAYER` is not in the spec's vendor catalogue** — CONFIRMED.
  `ossie/extensions/vendors.md` at the pinned commit does not list it, while root
  `README.md:141` adds it under "The Ossie specification currently defines extensions for
  the following vendors". `vendor_name` is free-form, so nothing is invalid;
  `CONTRIBUTING.md` anticipates a companion registration in apache/ossie. Also, the
  "Registered adapters and capabilities" table in `interop/README.md` has no BSL row
  (Solid is missing there too).
- **M18. `flights_bsl.yml` follows the skeleton of BSL's shipped example** — CONFIRMED
  comparison, the judgement is mine. Against `share/bsl/doc/yaml_example.yaml` in the
  boring-semantic-layer 0.3.19 wheel (MIT): the same table names (`flights_tbl`,
  `carriers_tbl`), the same `carriers` model (`code`/`name`/`nickname`,
  `carrier_count: _.count()`), `flight_count`, `total_distance: _.distance.sum()`, the
  `joins.carriers` block key for key, and a time dimension on `_.arr_time` with
  `TIME_GRAIN_DAY`. Every description is rewritten, no comment text is shared, and three
  models and two joins are added. I read it as independently written over a public
  schema, with overlap in functional identifiers only. But the file's own header (lines
  18-19) says it uses the dataset "BSL's own examples and Malloy's samples use", which
  invites the question; renaming the tables and the two measures would close it. BSL's
  GitHub `examples/` directory was not compared (see below).
- **M19. `hypothesis` (dev group) is MPL-2.0, ASF Category B** — CONFIRMED. Test-only, not
  distributed, and `cube`, `omni` and `tableau` already use it. Informational, for the PR
  template's dependency checkbox.
- **M20. Dates and non-finite floats in BSL `metadata` come back as strings** — CONFIRMED,
  and documented (`README.md:223-224`). Solid's review led it to tag such values so the
  type survives a round trip; a reviewer who remembers #83 may ask for the same.

---

## Fit with the repository

Checked against `solid`, `cube`, `snowflake` and `microsoft`. Findings are B3, S8, S12,
S13 and M17 to M20 above. Sound:

- **Registration is complete.** `labeler.yml`, `dependabot.yml`, both issue forms,
  `converter-bsl-ci.yml`, the `interop-ci.yml` paths, the root README table,
  `interop/manifest.yaml`, `interop/manifest.py`, `interop/checks.py` and both lists in
  `interop/tests/test_registration.py` match Solid's registration point for point.
  `dev/check-issue-templates` passes. `pytest interop/tests` on a rebased clone: 451
  passed, 15 skipped. `python -m interop --converters bsl` shows no FAIL or EMPTY.
- **CI workflow** is Solid's with the name and paths changed: same triggers, permissions,
  Python 3.11 to 3.14, `submodules: true`. Action pins match `upstream/main` after
  `b5b08ac`. CI does not install the `bsl` extra.
- **Dependency policy holds.** `bsl/src` imports only the standard library, `yaml` and
  `sqlglot`; no `ibis` or `boring_semantic_layer` import anywhere. Runtime dependencies are
  `PyYAML>=6.0` and `sqlglot>=30.19.0`. `uv lock --check` passes. The suite passes at the
  sqlglot floor 30.19.0.
- **Layout and CLI shape** (package `apache-ossie-bsl`, module `ossie_bsl`, script
  `ossie-bsl`, `import`/`export` with `-i`/`-o`/`--name`, `_common.py`,
  `<x>_to_ossie.py`/`ossie_to_<x>.py`, hatchling, version `0.3.0.dev0`) follow the accepted
  converters.

**Maintainer comments.** I could not read them: the GitHub API returned 403 for
`apache/ossie-converters` from this session, authenticated and not. As a substitute, the
head refs of #83, #263 and #112 were fetched over git and the commits pushed during review
were read. What follows is therefore inferred from commit messages, not comment text.

| PR | Changed during review | BSL converter |
|---|---|---|
| #83 solid | explicit UTF-8 I/O, clean message for non-UTF-8 input | fails (B3) |
| #83 solid | wrong-shape YAML raises `ConversionError`; a permanent sweep test | fails (S8) |
| #83 solid | deep nesting fails cleanly | fails (S8) |
| #83 solid | `ConversionWarning` class, plain CLI warning lines | fails (S12) |
| #83 solid | golden tests read a fixture copy of the spec example | differs (S13) |
| #83 solid | stash keeps dates and non-finite floats typed | differs, documented (M20) |
| #83 solid | sqlglot floor is a tested version; action pins aligned; interop registered; issue templates; no internal ticket numbers | complies |
| #112 semantido | issue-form dropdowns, `interop-ci.yml` paths, CI workflow | complies |
| #263 rdfs | issue-form dropdowns | complies |
| #263 rdfs | use the `ossie.models` DTOs | not applicable (ontology converters; `solid`, `cube` and `snowflake` use plain dicts) |

## Apache compliance

- **Licence headers.** Every added file has the ASF header except `bsl/uv.lock`, which
  `dev/.rat-excludes` covers. `dev/check-license` (Apache RAT 0.17) passes.
- **Third-party content.** No vendored code. `tpcds_bsl.yml` regenerates identically from
  the submodule example, apart from the header. `flights_bsl.yml` is M18. `NOTICE` and
  `LICENSE` need no change.
- **Dependency licences.** No GPL, LGPL or AGPL among the 34 packages in `bsl/uv.lock`.
  Runtime: PyYAML and sqlglot, both MIT. Dev: MIT, BSD, Apache-2.0, PSF-2.0, and hypothesis
  MPL-2.0 (M19). Optional `bsl` extra: boring-semantic-layer MIT, ibis-framework
  Apache-2.0, duckdb MIT, pandas/numpy/toolz/python-dateutil/returns BSD,
  pyarrow/tzdata/atpublic Apache-2.0, the rest MIT. `colorama` is Windows-only and was not
  installed, so its metadata was not read.

## Branch currency

The branch is one commit behind `upstream/main` (`b5b08ac`, action-pin bumps in the
holistics, lightdash and semantido workflows). `git merge-tree` and a real rebase in a
throwaway clone are both clean: 15 of 15 commits apply with no conflict, and nothing under
`bsl/` needs to change. On the rebased clone without the extra, the suite is 1525 passed,
1 skipped on Python 3.11 and 3.14.

---

## What I checked and found sound

- **Operator precedence and parenthesisation, both directions.** `a = 1 AND b = 2 OR NOT c`,
  `NOT a AND b`, `a - (b - c)`, `a / (b * c)`, `(n + 1) * 2 % 3`, `-n % 3`, `- -x`,
  `x - -1`, comparisons of comparisons, `NOT` over `IS NULL`/`IN`/`LIKE`/`BETWEEN`:
  the emitted text parses to the same tree and evaluates to the same values.
- **NULL handling.** `x = NULL` is refused on export; `== None` becomes `IS NULL` on
  import; `IN (1, 7, NULL)` and `NOT IN (1, 7, NULL)` evaluate identically on both sides
  (including the never-true `NOT IN` with a NULL); `COALESCE`, `NULLIF`, `CASE` with a
  NULL condition, aggregates over NULLs and `COUNT(x)` versus `COUNT(*)` all agree.
- **`SUBSTRING` offsets** (1-based to 0-based and back, with and without a length, zero
  length), **date parts, `DATE_TRUNC` for every unit, `EXTRACT(WEEK)` on DuckDB**, every
  cast in the table, `STDDEV`/`VARIANCE` sample versus population, `MEDIAN`,
  `APPROX_COUNT_DISTINCT`, `LIKE` with `%`, `_` and a backslash, `NOT LIKE`.
- **Quoting and hostile names on export.** Columns named `count`, `select`, `a b`, `_x`,
  `é`, `schema`, `yes`; measures named `all`, `known`, `tbl`, `filter`, `sum of é`; a
  calculated measure over them. BSL loaded the output and every number matched a hand
  computation. YAML 1.1 booleans (`on`, `yes`, `n`, `off`) are quoted on output.
- **Name resolution on export.** A field reference in a metric is replaced by the field's
  expression; `source.column` (any case) becomes the column; a computed field that shadows
  a column of the same name is handled correctly (BSL reads the column for
  `SUM(source.amount)` and the expression for `SUM(amount)`: 150 versus 147 on my data);
  own-dataset qualifiers in a dataset-scoped metric and unqualified names in a model-scoped
  one are refused as the spec requires; unquoted names resolve case-insensitively.
- **Model-scoped metrics.** Single-dataset metrics and `AGG(dataset.metric)` compositions
  land on the right model and return the right numbers, including when the joined model
  has measures of the same name. Cross-dataset metrics are dropped with a warning.
- **Relationship direction and cardinality** against the spec text: `ManyToOne` (and
  absent) to `type: one` on the `from` model, `OneToMany` to `type: many`, `OneToOne`
  warned. Two relationships between the same pair get distinct join aliases and BSL loads
  them. Numbers through a join, grouped by a joined dimension, matched.
- **The README's claims about BSL**: join keys are table columns; `how` other than `left`
  is rejected by BSL; nested joins need target-first file order; a cycle cannot be loaded.
  All four reproduced. (The fifth, about measures, is B1.)
- **`pick_expression` order** (top-level `sql`, then `OSSIE_SQL_2026`, `ANSI_SQL`, first
  readable warehouse dialect) matches the spec's "top-level `sql` is authoritative".
- **The stale-expression guards.** A hand-edited BSL `expr` under a stored
  `metadata.ossie.expression`, a stored model-scoped expression that no longer matches,
  `scope: model` with no expression, and a calculated-measure stash whose inputs changed
  are all detected and warned about or safely downgraded.
- **Export losses.** A model using every property in the JSON schema exported with a
  warning for each thing dropped and nothing dropped silently. The TPC-DS example emits
  exactly 25 warnings, as the README says. `Ossie -> BSL -> Ossie` on the five semantic-model
  examples loses only what was warned about, and every re-imported document passes
  `validate.py`.
- **The tests, where they are good.** No `xfail`, no swallowed exceptions, no empty
  parametrisation; the only skip is the documented `importorskip` for the extra. Every
  generated Ossie document goes through `validate.py` with warnings as failures. A missing
  submodule aborts the run with a usage error rather than skipping. The oracle compares
  parsed trees, so a missing parenthesis is still caught. The stale-stash guards for
  fields, calculated measures and `metadata.ossie.expression` are each killed by a test.
  47 of 83 mutants are killed in CI.
- **Loader safety.** Both directions use a `SafeLoader` subclass; Python in a BSL
  expression is parsed with `ast` and never evaluated (`__import__('os').system('id')` and
  `_.__class__.__mro__` are parked as text). No file paths are taken from input documents.

## What I did not get to

- The maintainers' review comments on #83, #263 and #112: the GitHub API was not
  reachable for `apache/ossie-converters` from this session. Commit histories of those PR
  branches were read instead.
- BSL's GitHub `examples/` directory, for M18; only the files in the wheel were compared.
- Engines other than DuckDB. Every "evaluates the same" statement above is on DuckDB, where
  `/` is already true division and `TRIM` strips only spaces. The Snowflake, Databricks and
  BigQuery readers were exercised for translation only.
- sqlglot at the declared floor (30.19.0); everything ran at the locked 30.38.0.
- Python 3.11 and 3.12.
- BSL features outside the YAML loader's keys (`derived_dimensions` and
  `smallest_time_grain` are only round-tripped as opaque stash values; I did not check
  their semantics).
- Performance on very large models; `_order` is quadratic and `_key_field` rebuilds a
  `DatasetScope` per join, neither of which mattered at TPC-DS size.

---

## Comparison with the earlier draft (boring-semantic-layer #229)

Read only after the sections above were pushed (`174ddf3`), so it did not shape them. Read
over git (`refs/pull/229/head`, four commits, head `a57744b`), since the GitHub API was not
reachable; I did not see the PR's discussion. This compares designs only and quotes no
code beyond identifiers.

### Where the designs differ

| | Draft #229 | This converter |
|---|---|---|
| Where it lives | Inside BSL: an `osi.py` export module, and import folded into BSL's own `from_config`/`from_yaml`, which auto-detect the format | A standalone package that never imports BSL or Ibis |
| What it converts | Live `SemanticModel` objects to and from an OSI document | A BSL YAML file to and from an Ossie YAML file |
| Spec version | OSI 0.1.1: `semantic_model` list wrapper, `dialects`, `custom_extensions`, no cardinality | Ossie 0.3.0.dev0: root-level model, `sql`/`nonportable_dialects`, `nonportable_extensions`, `cardinality`, dataset-scoped metrics |
| Expressions | A handful of regular expressions over the text of an expression: bare column, `SUM`/`AVG`/`MIN`/`MAX` of one column, `COUNT(*)`, `COUNT(DISTINCT col)` | A parsed, closed table in each direction (sqlglot tree, Python `ast`), with refusal reasons |
| Untranslatable expression | Falls back to the element's own *name* as its SQL on export, and to evaluating the SQL text behind a `_.` prefix on import | Refused: parked in the stash (import) or dropped with a warning (export) |
| Metrics | All at model level, columns prefixed `dataset.` by regex; on import assigned to a dataset by substring match, unqualified ones to the first dataset | Dataset-scoped by default with `source.column` resolution; model-scoped only when export wrote one |
| Extensions | One vendor name, `COMMON`, with `data` as a JSON *string* | Own vendor name, structured `data`, layout version, per-element placement |
| Joins | Relationship columns recovered by evaluating the join predicate against the tables and walking the expression; cardinality kept in an extension | Read from `left_on`/`right_on`; cardinality mapped to the core field |
| BSL changes needed | Yes: new `ai_context` and `label` attributes on dimensions, measures and the table op | None; Ossie-only attributes ride in `metadata.ossie` |
| Tests | One test module in BSL, with BSL and Ibis available | Table tests, goldens, seeded and property round trips, the spec validator as a gate, an optional BSL/Ibis gate |

### Things the draft handles that this converter does not

- **Multi-column relationships on the way into BSL.** The draft builds a compound join
  predicate from every `from_columns`/`to_columns` pair, because it targets BSL's Python
  API. This converter drops them with a warning, because BSL's YAML `left_on`/`right_on`
  take one column. That is a limit of the YAML target, correctly documented, but it is the
  most visible capability gap between the two, and worth one sentence in the README
  pointing users with composite keys at the Python API.
- **Access to real schemas and real joins.** Working from live objects, the draft can see
  column names and types. Three findings above come from not having them: B1 (is a name a
  column or a dimension), S1 (is the aggregated value boolean) and S2 (is `+` addition or
  concatenation). The draft does not actually exploit this (its expression handling is
  regex over text), but the design could; this one cannot, and so must warn or refuse in
  those cases rather than guess.
- **Dataset-level `ai_context` and field `label` as first-class BSL attributes.** They
  survive in the draft because it adds the attributes to BSL. Here, field and metric
  attributes survive in `metadata.ossie`, but dataset-, relationship- and model-level
  `ai_context` are dropped with a warning (a BSL model has no `metadata` slot). Nothing to
  fix without a BSL change; noted for completeness.
- **`is_event_timestamp` as a time role.** The draft exports `is_time: true` when either
  `is_time_dimension` or `is_event_timestamp` is set. This converter maps only
  `is_time_dimension` and stashes `is_event_timestamp`. Whether an event timestamp is a
  time dimension in the Ossie sense is a fair question to settle deliberately.
- **Loading with no conversion step.** `from_yaml` on an OSI file "just works" in the
  draft. Out of scope for an offline converter, but it is the user experience BSL users
  were offered, and a short README example of `ossie-bsl export` followed by BSL's
  `from_yaml` would cover it.

Neither design translates a model-level `filter`: the draft's gap analysis plans to store
it in an extension, which is what this converter does (B2). Neither says so to the user.

### Things the draft gets wrong that this converter should be sure to avoid

Checked against this converter; where it already avoids the mistake I say so.

1. **Emitting a plausible placeholder instead of refusing.** The draft writes the
   element's name as its expression when translation fails, writes the literal column
   name `unknown` for join keys it cannot recover, and writes a calculated measure as its
   text with the `_.` prefixes removed, which yields bare metric names in a SQL
   expression. Each produces a valid-looking document that means something else. This
   converter's central rule is the opposite, and it holds on export. The places it does
   not hold on import are exactly B1, B2, S1 and S2: fix those and the rule is kept
   everywhere.
2. **Regex over expression text.** The draft's prefixing and stripping of dataset
   qualifiers uses a pattern that matches one function call with no nested parentheses, so
   anything nested is left half-rewritten. This converter parses; keep it that way,
   including for `source` (S5 is the one place it still splits a string on dots).
3. **Evaluating input as code.** The draft's import fallback passes SQL text to BSL's
   evaluator behind a `_.` prefix. This converter never evaluates input (verified).
4. **Assigning metrics by substring.** `"orders."` is also a substring of
   `"preorders.amount"`, and unqualified metrics go to whichever dataset is first. This
   converter resolves qualifiers from the parsed tree and refuses ambiguity (verified).
5. **Taking the first dialect when the preferred one is absent.** The draft falls back to
   `dialects[0]` whatever it is. This converter treats unknown dialects as opaque and
   drops the element with a warning (verified).
6. **Primary key written as column expressions.** The draft puts the dimension's SQL in
   `primary_key`; the spec wants field names. This converter writes field names and
   derives the key only when unambiguous (verified against the validator).
7. **Core semantics in extensions.** The draft keeps cardinality in a vendor extension and
   reads it back to choose the join. Under 0.3 the spec says core semantics must not
   depend on extensions. This converter uses the core `cardinality` field. The same
   principle is why S4 matters: a stash must never override a core field (`source`,
   `primary_key`) that has since been edited.
8. **Extension `data` as a JSON string under a shared vendor name.** 0.3 requires an
   object, and `COMMON` collides with anyone else's. This converter is right on both.
9. **De-duplicating relationships by a `left_right` name.** Two joins between the same
   pair (role-playing dimensions) collapse to one in the draft. This converter keeps both
   with distinct aliases (verified in BSL).
10. **Swallowing every exception.** The draft wraps predicate and source introspection in
    bare `except Exception` and substitutes a default. This converter has the opposite
    problem (S8: too few exceptions converted), which is the better side to err on, but
    the fix for S8 should be validation at the boundary, not a blanket catch.
11. **A documented strategy the code does not implement.** The draft's document says
    complex expressions are serialised "via Ibis's SQL compiler"; the code does not do
    that. This README is far more accurate, with B1's "checked against BSL 0.3.19" and
    S9's "every expression ... compared" as the two claims to correct.

---

## Resolution

Fixes are 19 commits on `bsl-converter-ossie-0.3`, `3059cab..60936d1`, each pushed
fast-forward. Nothing was rebased or force-pushed; `bsl-converter` and `main` were not
touched; no pull request or issue was opened or commented on. This section is the only
change to this branch.

**Totals: 32 findings fixed, 4 not changed (M10 and M11 skipped by choice; M13 and M19
need no change), 0 disputed.** Every finding that was run reproduced. Two fixes go less
far than the review's stronger suggestion, with reasons (S2, S8), and three are partial
(M3, M5, M7).

### Per finding

"Reproduced" means I ran the review's input, or a failing test of it, before changing
anything.

| | Reproduced | Outcome | Commit |
|---|---|---|---|
| **B1** | Yes, and BSL's rule is wider than stated (see below) | Fixed | `0569a35` |
| **B2** | Yes | Fixed: stash kept, import now warns. Not folded into metrics (no precedent) | `779411d` |
| **B3** | Yes (5 failing tests incl. the shared locale test) | Fixed | `a7bd856` |
| **S1** | Yes | Fixed: `SUM(CAST(c AS INT))`, as Ibis compiles it | `5cc56ee` |
| **S2** | Yes | Fixed: `+` decided from context; warns where nothing decides. Not parked | `5cc56ee` |
| **S3** | Yes | Fixed: `WEEK` refused in `BIGQUERY`, `ISOWEEK` accepted | `c697cd7` |
| **S4** | Yes (all three cases) | Fixed | `dcc6db6` |
| **S5** | Yes (every row of the table) | Fixed | `dcc6db6` |
| **S6** | Yes | Fixed by documenting, the review's second option; the value test asserts the difference | `5cc56ee`, `8fbd470` |
| **S7** | Yes | Fixed, in its own commit | `79897fa` |
| **S8** | Yes: 26 failing tests, 814 escapes in my sweep | Fixed, except pass-through stash values (below) | `472c974` |
| **S9** | Yes (mutants survived the gate) | Fixed | `8fbd470` |
| **S10** | Yes (text mutants survived) | Fixed, except the generator still builds SQL with the converter's own translator | `3f7064d`, `fe17ca5` |
| **S11** | Yes | Fixed | `3f7064d`, `8fbd470` |
| **S12** | Yes | Fixed | `cd354c3` |
| **S13** | Fact yes | Fixed, following Solid | `3f46354` |
| **M1** | Yes | Fixed: later field dropped with a warning | `3ba2dbc` |
| **M2** | Yes | Fixed: refused | `13e3b9e` |
| **M3** | Yes | Partly: `COUNT(1)` is `_.count()`; `SUM(1)` is still refused | `13e3b9e` |
| **M4** | Yes | Fixed: constant `/ 0` and constant `%` refused | `13e3b9e` |
| **M5** | Yes | Partly: `CASE` without `ELSE` translates; typed literals and `CURRENT_DATE` stay refused (a BSL expression cannot call `ibis.date`), now with an accurate reason and a README entry | `13e3b9e` |
| **M6** | By reading | Documented in the README | `5cc56ee` |
| **M7** | Yes, a concrete case: a field named `on` was referenced as `"on"`, which the spec validator rejects | Partly: that case fixed; two names differing only in case are documented, not solved | `fe17ca5` |
| **M8** | Yes | Fixed: non-string names raise | `3ba2dbc` |
| **M9** | Yes | README corrected | `60936d1` |
| **M10** | Yes | Skipped: Solid, Cube, Snowflake and Omni all write `_v` and ignore it on read | — |
| **M11** | Yes | Skipped: a join is parked *because* its target is missing, so replaying it is the faithful output | — |
| **M12** | Yes | Fixed: the relationship closing a cycle is dropped with a warning | `3ba2dbc` |
| **M13** | — | No code change | — |
| **M14** | Yes | Fixed: order-independent rule test, derandomized Hypothesis, `chance(p)` honours `p` | `8fbd470`, `3f7064d` |
| **M15** | Yes (visible in the suite's output) | README note | `60936d1` |
| **M16** | By reading | README note | `5cc56ee` |
| **M17** | Yes | BSL row added to the interop README. The apache/ossie registration is out of scope and not done | `8edbdad` |
| **M18** | By reading the fixture | Fixed: tables and three measures renamed, time dimension moved, header reworded | `05c139b` |
| **M19** | — | No code change | — |
| **M20** | Yes | Fixed, following Solid: typed tags in the stash | `037ce1a` |

### What the fixes found that the review did not

1. **BSL resolves measure names too.** Pinned against BSL 0.3.19: a name is a table
   column first, then (in a measure) another measure, then a dimension. A measure may
   name a measure declared later, may not mix one with an aggregate or a column, and may
   not name a calculated measure. Import inlines such a measure like a calculated one and
   writes it back under `measures`.
2. **A join key proves a column.** Join keys are always columns, so import uses them as
   schema evidence alongside "a dimension that reads its own name".
3. **`_.late.sum()` over a boolean dimension** hit S1 through B1 (`SUM(late)`); it is
   now `SUM(CAST(late AS INT))`.
4. **A field named with a keyword** (`on`) produced a metric the spec validator rejects.
5. **The "negative `substr` start" refusal was unreachable**: `-1` is a unary minus.
6. **Ibis floors `SECOND` on Postgres**; the oracle needed a rule once every date part
   had a row.
7. **BSL computes a bare measure name over joined rows.** On a model with joins,
   `credit` gave 300 where `customers.credit` gave 100. This is BSL, not the converter;
   the README now says to query `model.measure`.

### Test counts

Verified by running, in this session:

| Suite | Before | After |
|---|---|---|
| `bsl`: `uv sync --locked`, `uv run pytest` (Python 3.13) | 1525 passed, 1 skipped | 1778 passed, 1 skipped (the gated module) |
| same on Python 3.11 and 3.14 | not run | 1778 passed, 1 skipped on each |
| `bsl` with `--extra bsl --python 3.13` | 1717 passed | 2252 passed |
| `interop`: `uv run pytest tests` | not run | 414 passed, 52 skipped (skips are other converters' prerequisites and a missing `duckdb`) |
| `python -m interop --converters bsl` | not run | no FAIL, no EMPTY |
| `dev/check-issue-templates` | — | passed |
| `dev/check-license` (RAT 0.17, JDK 21) | — | passed |
| `uv lock --check` in `bsl/` | — | passed |
| `ossie/validation/validate.py` on four converter outputs | — | PASSED, no warnings |

`tests/fixtures/tpcds_bsl.yml` went from 537 lines to 471. The three
`metadata.ossie.expression` copies left are model-scoped metrics, which always carry
theirs.

Mutants: the 15 I took from S9 to S11 and 8 text/refusal mutants from S10 and S11 are
all killed without the extra. A ninth (a YAML 1.1 word list in the loader's regex) is
equivalent, because the resolver never consults it for `y`, `n` or `o`. I did not
re-run the reviewers' 83.

### Design choices and the precedent for each

- **B1.** Known column: no dimension or measure has the name, a join uses it as a key,
  or the dimension or measure of that name reads it. Otherwise a dimension name is the
  dimension (field reference in a metric, inlined in a field). No precedent; this is the
  default in the brief, extended to measures. Export stores the Ossie expression whenever
  import would read the text differently, and import takes a stored expression that
  still matches as it is, so `Ossie -> BSL -> Ossie` does not depend on the rule.
- **B2.** Stash and warn. Lightdash keeps `sql_filter` in its extension and reports
  `ROW_FILTER_NOT_PORTABLE`; Omni and Snowflake keep view and table filters in theirs.
  Databricks has no import of a view-level filter: `wrap` keeps the metric view as the
  dataset's source. No accepted converter folds a row filter into metrics.
- **B3.** Solid's CLI shape, `encoding="utf-8"`. The shared test is wired as Omni's is.
- **S1.** `CAST(c AS INT)`, not `CASE ... ELSE 0`: it is what Ibis emits on DuckDB,
  Postgres, Snowflake and BigQuery, it keeps Ibis's NULL handling for `mean`, and export
  can read it back. `MIN`/`MAX`/`MEDIAN` of a condition are refused.
- **S2.** Warn, not park. Parking would park every `_.price + _.tax`. The warning fires
  only when neither an operand nor the use decides.
- **S5.** Solid's `split_source` and `is_query`: quote-aware parts, query decided by
  parsing. Unquoted parts stay permissive (BigQuery project ids have hyphens).
- **S6.** Documented, not refused: `CONCAT` and `+` agree on Snowflake, BigQuery and
  Databricks, and the spec does not define `CONCAT` with NULL.
- **S7.** Top-level `sql` only. The spec calls it the primary portable form and other
  dialect entries undefined to Ossie. ThoughtSpot (#215) writes the same string to `sql`
  *and* `ANSI_SQL`; Cube (#186) writes native SQL under a dialect entry, which is a
  different case. Omni and Sigma, which #215 cites as reading only dialect entries, read
  `sql` today (inferred from their source, not run).
- **S8.** Shape checked once at the boundary; no blanket `except`. The sweep follows
  Solid's, but converts parsed documents: YAML took three quarters of the time.
- **S12, S13, M20.** Solid, as it stood after #83.
- **M10.** Left alone, as four accepted converters do.
- **M12.** Warn and drop, like every other relationship BSL cannot hold.

### Decisions that still need the author

1. **S7: `sql` alone, or `sql` plus an `ANSI_SQL` copy as ThoughtSpot does?** A consumer
   that reads only dialect entries sees no expression in an imported document. `79897fa`
   is its own commit, but it does not revert cleanly now: one conflict in the regenerated
   `flights_ossie.yaml`, and tests written after it read the top-level `sql`. I did not
   run the suite on a revert.
2. **B1's remaining assumption** (a column hidden behind a computed dimension or a
   measure of the same name) is documented, not warned about. A warning on every measure
   over a named dimension seemed too noisy to be read.
3. **B2: fold the filter into metrics?** It would make imported numbers match BSL, and
   no accepted converter does it.
4. **S2: warn or park** an undecided `+`.
5. **S8: `is_entity`, `is_event_timestamp`, `is_time_dimension`, `smallest_time_grain`,
   `derived_dimensions`, `profile` and `filter` in a stash are written back unvalidated.**
   BSL reads them loosely (any truthy value), and import stashes what the file had, so
   rejecting them on export would break files import accepts.
6. **M17.** `BORING_SEMANTIC_LAYER` is still not in apache/ossie's `extensions/vendors.md`,
   while the root README lists it under vendors the spec defines.
7. **`STASH_VERSION` is still 1** although the stash gained `derived` and typed tags.
   Nothing is released, so I did not bump it.
8. **Two module-level functions were added**, `bsl_to_ossie.convert_document` and
   `ossie_to_bsl.convert_document`, for the sweep. They are not exported from the package.
9. **The branch is one commit behind `upstream/main`** (`b5b08ac`), as when reviewed.
10. **Not done, from the draft comparison:** a README sentence pointing composite keys
    at BSL's Python API, an `export` then `from_yaml` example, and whether
    `is_event_timestamp` is a time role.

### Verified by running, and inferred

Run here: every reproduction above; both `bsl` suites; the three Python versions; the
interop tests and the `bsl` interop run; both `dev/` checks; `uv lock --check`;
`validate.py`; the mutants listed; BSL's name rules, filter behaviour and join numbers
on BSL 0.3.19, Ibis 11.0.0 and DuckDB.

Inferred, not run: that Omni and Sigma read a top-level `sql`; what Lightdash, Omni,
Snowflake and Databricks do with a filter; everything about Solid, Cube and ThoughtSpot
(read from this checkout and commit messages, as the review did; maintainer comments
were not read). Value checks ran on DuckDB only, where `/` is already true division.
The `bsl` extra was run on Python 3.13 only. In the interop run the two `flights` cases
show LOSSY because `uv` prints a deprecation warning to stderr in this sandbox; the
TPC-DS case shows 26 issues for the same reason (25 losses plus that line).
