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

The two formats disagree about what a name in a measure means. A BSL measure and a
BSL join key read the columns of the model's table; BSL does not resolve a dimension
name there. An Ossie metric and an Ossie key or relationship name the dataset's
declared *fields*; a column of the `source` that is not a field is written
`source.column`, and only in a dataset-scoped metric (core-spec, Name Resolution).

`DatasetScope` holds one dataset's fields and translates across that difference:

- export replaces each field reference with the field's own expression, and
  `source.column` with the column, before the expression is translated to Ibis;
- import writes a column as the unqualified field name when the dataset has a field of
  that name which is exactly that column (so both readings agree), and as
  `source.column` otherwise.
"""

from sqlglot import exp

from . import ibis_to_sql, sql_to_ibis
from ._common import DIALECT_ANSI, SOURCE_QUALIFIER, pick_expression


class DatasetScope:
    """The declared fields of one Ossie dataset, parsed for name resolution."""

    def __init__(self, name, fields):
        self.name = name
        # Field name -> the parsed expression, or None when no dialect is readable.
        self.trees = {}
        self._folded = {}
        for field in fields or []:
            fname = field.get("name")
            if not isinstance(fname, str):
                continue
            self.trees[fname] = self._parse(field.get("expression"))
            # Unquoted names resolve case-insensitively; two fields that differ only
            # in case are ambiguous, so neither is found that way.
            folded = fname.casefold()
            self._folded[folded] = None if folded in self._folded else fname
        # `source` is not reserved: a field of that name takes the qualifier, and the
        # dataset's metrics can then not name a source column (Metric Scoping, rule 3).
        self.source_shadowed = SOURCE_QUALIFIER in self._folded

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
        """The declared field an identifier names, or None."""
        name = identifier.name
        if name in self.trees:
            return name
        if identifier.args.get("quoted"):
            return None
        return self._folded.get(name.casefold())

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
        """The reference a dataset-scoped metric makes to the source column `name`."""
        if self.passes_through(name):
            return ibis_to_sql.column(name)
        if self.source_shadowed:
            raise ibis_to_sql.Untranslatable(
                f"column `{name}` is not a dimension, and a dimension named "
                f"'{SOURCE_QUALIFIER}' hides the source.column form")
        return ibis_to_sql.column(name, SOURCE_QUALIFIER)

    def metric_to_sql(self, text):
        """Translate a BSL measure on this model to a dataset-scoped metric."""
        return ibis_to_sql.translate(text, columns=self.column)

    @staticmethod
    def calculated_to_sql(text, measures):
        """Translate a BSL calculated measure, inlining the measures it names.
        `measures` maps each usable measure name to its SQL."""
        trees = {name: sql_to_ibis.parse_sql(sql, DIALECT_ANSI)
                 for name, sql in measures.items()}
        return ibis_to_sql.translate(text, measures=trees, calculated=True)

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
