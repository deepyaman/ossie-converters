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

"""Name resolution between an Ossie dataset and a Boring Semantic Layer model.

The two formats disagree about what a name means. In a BSL dimension or measure,
`_.name` is a column of the model's table when the table has one, otherwise (in a
measure) another measure of the model, otherwise a dimension. A BSL join key is always
a table column. In Ossie, a field expression reads source columns only; a metric, key
or relationship names the dataset's declared *fields*, and a column of the `source`
that is not a field is written `source.column`, only in a dataset-scoped metric
(core-spec, Name Resolution).

A BSL file carries no schema, so import cannot ask whether the table has a column.
It knows a name is a column when no dimension or measure has that name, when a join
uses it as a key, or when the dimension (or measure) of that name reads the name
itself: nothing can refer to itself, so that reference can only be the column. A name that is only a dimension
which does not read itself is taken to be that dimension. That is BSL's reading
unless the table also has a column of the same name, which a file cannot show.

`DimensionScope` translates a model's dimensions under that rule, inlining the
dimensions a dimension names (a field cannot refer to another field).
`DatasetScope` holds one dataset's fields and translates metrics across the
difference:

- export replaces each field reference with the field's own expression, and
  `source.column` with the column, before the expression is translated to Ibis;
- import writes a name that is a computed dimension as the unqualified field name,
  a column as the unqualified field name when a field of that name is exactly that
  column (so both readings agree), and as `source.column` otherwise.
"""

from sqlglot import exp

from . import ibis_to_sql, sql_to_ibis
from ._common import DIALECT_OSSIE_SQL, SOURCE_QUALIFIER, pick_expression


def join_key_columns(configs):
    """Model name -> the names its joins prove to be columns of its table: a BSL join
    key is always a table column, never a dimension."""
    columns = {name: set() for name in configs}
    for name, cfg in configs.items():
        joins = cfg.get("joins")
        for join in (joins.values() if isinstance(joins, dict) else ()):
            if not isinstance(join, dict):
                continue
            if isinstance(join.get("left_on"), str):
                columns[name].add(join["left_on"])
            target = join.get("model")
            if isinstance(target, str) and target in columns and isinstance(
                    join.get("right_on"), str):
                columns[target].add(join["right_on"])
    return columns


class DimensionScope:
    """The dimensions of one BSL model, translated with BSL's name resolution.

    `dimensions` maps each dimension name to its expression text; `columns` holds
    the names known to be table columns because a join uses them as a key.
    """

    def __init__(self, dimensions, columns=()):
        self.exprs = dimensions
        self.columns = frozenset(columns)
        # Dimension name -> what its text alone could not settle (see ibis_to_sql).
        self.notes = {}
        self._built = {}
        self._active = []

    def reads_itself(self, name):
        """True when dimension `name` reads `_.name`, which can only be the column."""
        return name in ibis_to_sql.referenced_names(self.exprs.get(name))

    def sql(self, name):
        """The SQL of dimension `name` over table columns: `(sql, None)` or
        `(None, reason)`."""
        tree, why = self._build(name)
        return (ibis_to_sql.render(tree), None) if why is None else (None, why)

    def _build(self, name):
        if name not in self._built:
            self._active.append(name)
            notes = self.notes[name] = []
            try:
                self._built[name] = ibis_to_sql.build(
                    self.exprs[name], columns=lambda ref: self._reference(name, ref),
                    notes=notes)
            finally:
                self._active.pop()
        return self._built[name]

    def _reference(self, owner, ref):
        if (ref == owner or ref not in self.exprs or ref in self.columns
                or self.reads_itself(ref)):
            return ibis_to_sql.column(ref)
        if ref in self._active:
            raise ibis_to_sql.Untranslatable(
                f"dimensions `{ref}` and `{owner}` name each other, which Boring "
                "Semantic Layer can only load when one of them is also a table column")
        tree, why = self._build(ref)
        if why is not None:
            raise ibis_to_sql.Untranslatable(
                f"it names the dimension `{ref}`, which was not translated")
        # Unparenthesised: the builder brackets an operand by its precedence.
        return tree.copy()


class DatasetScope:
    """The declared fields of one Ossie dataset, parsed for name resolution.

    The other two arguments describe the BSL model, for translating its measures:
    `untranslated` names the dimensions that are not fields because their expression
    has no Ossie form (a measure that names one cannot be translated), and `columns`
    the names known to be table columns because a join uses them as a key.
    """

    def __init__(self, name, fields, untranslated=(), columns=()):
        self.name = name
        self.untranslated = frozenset(untranslated)
        self.columns = frozenset(columns)
        # Field name -> the parsed expression, or None when no dialect is readable.
        self.trees = {}
        self._folded = {}
        for field in fields or []:
            fname = field.get("name")
            if not isinstance(fname, str):
                continue
            self.trees[fname] = self._parse(field.get("expression"))
            # A reference is compared with a declared name in normalized form: a
            # regular identifier upper-cased, anything else as written. Two fields
            # with one normalized form are ambiguous, so neither is found that way.
            folded = ibis_to_sql.declared_name(fname)
            self._folded[folded] = None if folded in self._folded else fname
        # `source` is not reserved: a field of that name takes the qualifier, and the
        # dataset's metrics can then not name a source column (Metric Scoping, rule 3).
        self.source_shadowed = SOURCE_QUALIFIER.upper() in self._folded

    def _parse(self, expression):
        sql, dialect = pick_expression(expression)
        if sql is None:
            return None
        try:
            tree = sql_to_ibis.parse_sql(sql, dialect)
        except sql_to_ibis.Untranslatable:
            return None
        while isinstance(tree, exp.Paren):
            tree = tree.this
        return tree

    # -- fields and columns --------------------------------------------------
    def field(self, identifier):
        """The declared field an identifier names, or None.

        By the spec's rule first: an unquoted identifier is upper-cased and a quoted
        one taken as written, then matched against the normalized declared names (so
        `"ON"` is the field `on`). A reference spelled exactly like a declared name
        is also accepted, quoted or not, as other tools write it.
        """
        name = identifier.name
        found = self._folded.get(name if identifier.args.get("quoted") else name.upper())
        if found is not None:
            return found
        return name if name in self.trees else None

    def column_of(self, field_name):
        """The source column a field passes through, or None for a computed field."""
        tree = self.trees.get(field_name)
        if (isinstance(tree, exp.Column) and not isinstance(tree.this, exp.Star)
                and tree.table in ("", self.name)
                and not tree.args.get("db") and not tree.args.get("catalog")):
            return tree.name
        return None

    def passes_through(self, name):
        """True when field `name` is exactly the column `name`."""
        return self.column_of(name) == name

    def is_column(self, name):
        """True when the BSL model's table is known to have a column `name`: a join
        uses it as a key, or the dimension `name` reads it (a dimension cannot refer
        to itself)."""
        tree = self.trees.get(name)
        return name in self.columns or tree is not None and any(
            column.name == name and column.table in ("", self.name)
            and not column.args.get("db") for column in tree.find_all(exp.Column))

    def field_for(self, column):
        """The field that exposes `column` unchanged: the one of the same name, else
        the first declared. None when no field does."""
        if self.passes_through(column):
            return column
        for name in self.trees:
            if self.column_of(name) == column:
                return name
        return None

    # -- Ossie metric -> Ibis ------------------------------------------------
    def metric_to_ibis(self, sql, dialect, *, model_scoped=False):
        """Translate a metric expression that reads this dataset to Ibis text.

        Dataset-scoped by default: an unqualified name is a declared field and
        `source.column` a column. With `model_scoped`, every reference is
        `<this dataset>.<field>`. Returns `(text, None)` or `(None, reason)`.
        """
        try:
            tree = self.resolve(sql_to_ibis.parse_sql(sql, dialect),
                                model_scoped=model_scoped)
        except sql_to_ibis.Untranslatable as e:
            return None, str(e)
        return sql_to_ibis.translate_tree(tree)

    def resolve(self, tree, *, model_scoped=False):
        """Rewrite a metric expression so every column is a column of the source."""
        if tree.find(exp.Agg) or any(
                isinstance(f, exp.Anonymous) and f.name.upper() == "AGG"
                for f in tree.find_all(exp.Anonymous)):
            raise sql_to_ibis.Untranslatable(
                "AGG(...) evaluates a measure defined elsewhere, which a Boring "
                "Semantic Layer measure cannot do")
        tree = exp.Paren(this=tree.copy())  # so a bare column has a parent to replace it in
        for column in list(tree.find_all(exp.Column)):
            if isinstance(column.this, exp.Star):
                continue
            column.replace(self._resolve_column(column, model_scoped))
        return tree.this

    def _resolve_column(self, column, model_scoped):
        parts = column.parts
        if model_scoped:
            if len(parts) != 2 or parts[0].name != self.name:
                raise sql_to_ibis.Untranslatable(
                    f"{column.sql()} is not a field of dataset '{self.name}' "
                    "(a model-scoped metric names fields as dataset.field)")
            return self._field_tree(parts[1])
        if len(parts) == 1:
            return self._field_tree(parts[0])
        if (len(parts) == 2 and parts[0].name.casefold() == SOURCE_QUALIFIER
                and not self.source_shadowed):
            return exp.Column(this=parts[1].copy())
        raise sql_to_ibis.Untranslatable(
            f"{column.sql()} is neither a declared field nor source.column of "
            f"dataset '{self.name}'")

    def _field_tree(self, identifier):
        name = self.field(identifier)
        if name is None:
            raise sql_to_ibis.Untranslatable(
                f"'{identifier.name}' is not a declared field of dataset '{self.name}'")
        tree = self.trees[name]
        if tree is None:
            raise sql_to_ibis.Untranslatable(
                f"field '{name}' has no SQL dialect this converter reads")
        tree = tree.copy()
        for column in list(tree.find_all(exp.Column)):
            # A field may qualify a column with its own dataset; the model's table
            # has no such prefix.
            if column.table == self.name and not column.args.get("db"):
                column.set("table", None)
        return tree if isinstance(tree, exp.Column) else exp.Paren(this=tree)

    # -- Ibis measure -> Ossie metric ----------------------------------------
    def column(self, name):
        """The reference a dataset-scoped metric makes for `_.name` in a measure.

        BSL reads a table column of that name if there is one, else the dimension. A
        dimension that does not read its own name is taken to be what is meant (see
        the module docstring); anything else is the column.
        """
        known = self.is_column(name)
        if name in self.untranslated and not known:
            raise ibis_to_sql.Untranslatable(
                f"it names the dimension `{name}`, which was not translated")
        if name in self.trees and not known:
            # The field's expression says whether it is, say, a condition, which
            # decides how an aggregate over it is written.
            return ibis_to_sql.field_reference(
                name, kind=ibis_to_sql.kind_of(self.trees[name]))
        if self.passes_through(name):
            return ibis_to_sql.field_reference(name)
        if self.source_shadowed:
            raise ibis_to_sql.Untranslatable(
                f"column `{name}` is not a dimension, and a dimension named "
                f"'{SOURCE_QUALIFIER}' hides the source.column form")
        return ibis_to_sql.column(name, SOURCE_QUALIFIER)

    def metric_to_sql(self, text, notes=None):
        """Translate a BSL measure on this model to a dataset-scoped metric."""
        return ibis_to_sql.translate(text, columns=self.column, notes=notes)

    @staticmethod
    def calculated_to_sql(text, measures, notes=None):
        """Translate a BSL calculated measure, inlining the measures it names.
        `measures` maps each usable measure name to its SQL."""
        trees = {name: sql_to_ibis.parse_sql(sql, DIALECT_OSSIE_SQL)
                 for name, sql in measures.items()}
        return ibis_to_sql.translate(text, measures=trees, calculated=True, notes=notes)

    # -- model-scoped metrics over this dataset's metrics ---------------------
    def calculated_to_ibis(self, sql, dialect, metrics):
        """Translate a model-scoped metric whose only references are
        `AGG(<this dataset>.<metric>)` to a BSL calculated measure. `metrics` maps
        each usable dataset-scoped metric name to the BSL measure it became.

        Returns `(text, None)` or `(None, reason)`.
        """
        try:
            tree = exp.Paren(this=sql_to_ibis.parse_sql(sql, dialect))
            placed = set()
            for agg in list(tree.find_all(exp.Agg)):
                arg = agg.this
                parts = arg.parts if isinstance(arg, exp.Column) else []
                if (len(parts) != 2 or parts[0].name != self.name
                        or agg.expressions or isinstance(agg.parent, exp.Filter)):
                    raise sql_to_ibis.Untranslatable(
                        f"{agg.sql()} is not AGG({self.name}.<metric>)")
                if parts[1].name not in metrics:
                    raise sql_to_ibis.Untranslatable(
                        f"{agg.sql()} names a metric that was not exported")
                reference = exp.Column(this=exp.Identifier(this=metrics[parts[1].name]))
                agg.replace(reference)
                placed.add(id(reference))
            if any(id(c) not in placed for c in tree.find_all(exp.Column)) or tree.find(
                    exp.AggFunc):
                raise sql_to_ibis.Untranslatable(
                    "mixes AGG(dataset.metric) with fields or other aggregates (a "
                    "Boring Semantic Layer calculated measure reads measures only)")
        except sql_to_ibis.Untranslatable as e:
            return None, str(e)
        return sql_to_ibis.translate_tree(tree.this, calculated=True)
