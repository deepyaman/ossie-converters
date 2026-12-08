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

"""Input that is valid YAML but the wrong shape fails cleanly.

The README promises a ConversionError for input the converter cannot read, and the CLI
reports only those (and I/O errors) as clean errors; anything else reaches the user as
a traceback. Rather than test the places someone thought to check, this sweeps the
contract: every value in a real document is replaced, one at a time, with a value of
each other YAML kind, and each result must either convert or raise a ConversionError.
Any other exception is a bug.
"""

import copy
import datetime
import warnings

import pytest
import yaml
from _util import load_fixture

from ossie_bsl import (
    ConversionError,
    bsl_to_ossie,
    convert_bsl_to_ossie,
    convert_ossie_to_bsl,
    ossie_to_bsl,
)
from ossie_bsl._common import VENDOR, dump_yaml, load_yaml

# One value of every kind the YAML loader produces, plus the containers in shapes that
# are easy to mistake for the expected one.
REPLACEMENTS = {
    "string": "x",
    "integer": 7,
    "float": 1.5,
    "boolean": True,
    "null": None,
    "date": datetime.date(2024, 1, 1),
    "list of strings": ["a"],
    "list of mappings": [{"a": 1}],
    "list of lists": [["a"]],
    "empty list": [],
    "mapping": {"k": "v"},
    "mapping of mappings": {"k": {"a": 1}},
    "empty mapping": {},
}

# The same kinds, as the JSON of a stash can hold them.
STASH_REPLACEMENTS = {kind: value for kind, value in REPLACEMENTS.items()
                      if kind != "date"} | {
    # ... plus the shapes a typed value takes when it is malformed.
    "typed date with a non-string value": {"__ossie_bsl__": "date", "v": 5},
    "typed date that is not a date": {"__ossie_bsl__": "date", "v": "soon"},
    "typed float that is not one": {"__ossie_bsl__": "float", "v": []},
    "tag that is not a string": {"__ossie_bsl__": [], "v": "2024-01-01"},
}

BSL_FIXTURES = ("flights_bsl.yml", "features_bsl.yml")
# Two documents this converter produced, so the sweep reaches every stash, and one
# written by hand.
OSSIE_FIXTURES = ("flights_ossie.yaml", "features_ossie.yaml", "hand_authored_ossie.yaml")


def _paths(node, prefix=()):
    """Every path into `node`, visiting only the first item of each list.

    Items of one list share a shape, so the first stands for the rest and keeps the
    sweep small enough to run on every push.
    """
    if prefix:
        yield prefix
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _paths(value, (*prefix, key))
    elif isinstance(node, list) and node:
        yield from _paths(node[0], (*prefix, 0))


def _at(document, path):
    for key in path:
        document = document[key]
    return document


def _replaced(document, path, value):
    mutated = copy.deepcopy(document)
    target = mutated
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = copy.deepcopy(value)
    return mutated


def _mutations(document):
    """(label, mutated document) for every value replaced by every other kind."""
    for path in _paths(document):
        for kind, value in REPLACEMENTS.items():
            yield f"{'.'.join(map(str, path))} := {kind}", _replaced(document, path, value)


def _stashes(node, prefix=()):
    """The path of every stash this converter wrote, anywhere in the document."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _stashes(value, (*prefix, key))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            if (prefix[-1] == "nonportable_extensions" and isinstance(item, dict)
                    and item.get("vendor_name") == VENDOR):
                yield (*prefix, index, "data")
            else:
                yield from _stashes(item, (*prefix, index))


def _stash_mutations(document):
    """The same, inside each stash this converter wrote."""
    for path in _stashes(document):
        data = _at(document, path)
        for inner in _paths(data):
            for kind, value in STASH_REPLACEMENTS.items():
                mutated = copy.deepcopy(document)
                _at(mutated, path[:-1])["data"] = _replaced(data, inner, value)
                yield (f"{'.'.join(map(str, path))}:"
                       f"{'.'.join(map(str, inner))} := {kind}"), mutated


def _sweep(convert, mutations):
    """Convert each mutated document, as parsed YAML: the YAML text of several
    thousand documents would take most of the run to write and read back, and every
    replacement is already a value the loader produces."""
    failures, count = [], 0
    for label, mutated in mutations:
        count += 1
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                convert(mutated)
        except ConversionError:
            pass
        except Exception as e:  # noqa: BLE001 - any other exception is the bug
            failures.append(f"{label}: {type(e).__name__}: {e}")
    return failures, count


@pytest.mark.parametrize("name", BSL_FIXTURES)
def test_any_malformed_bsl_file_imports_or_raises_a_conversion_error(name):
    failures, count = _sweep(bsl_to_ossie.convert_document,
                             _mutations(load_yaml(load_fixture(name))))
    assert count > 300
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("name", OSSIE_FIXTURES)
def test_any_malformed_ossie_model_exports_or_raises_a_conversion_error(name):
    failures, count = _sweep(ossie_to_bsl.convert_document,
                             _mutations(load_yaml(load_fixture(name))))
    assert count > 300
    assert not failures, "\n".join(failures)


def test_any_malformed_stash_exports_or_raises_a_conversion_error():
    """A hand-edited stash: valid JSON, with any value inside it of the wrong kind."""
    failures, count = _sweep(
        ossie_to_bsl.convert_document,
        _stash_mutations(load_yaml(load_fixture("features_ossie.yaml"))))
    assert count > 300, "the stash sweep found too few stashes to mutate"
    assert not failures, "\n".join(failures)


def test_the_sweep_reaches_every_part_of_both_documents():
    """Guard against the sweep silently covering less than it claims."""
    bsl = {path[1:3] for path in _paths(load_yaml(load_fixture("features_bsl.yml")))
           if len(path) >= 3}
    for section in ("dimensions", "measures", "calculated_measures", "joins"):
        assert any(path[0] == section for path in bsl), section
    assert ("database", 0) in bsl
    ossie = {path[:3] for path in _paths(load_yaml(load_fixture("features_ossie.yaml")))}
    for expected in [("datasets", 0, "fields"), ("datasets", 0, "metrics"),
                     ("datasets", 0, "nonportable_extensions"),
                     ("relationships", 0, "from_columns"),
                     ("nonportable_extensions", 0, "data")]:
        assert expected in ossie, expected
    assert ("metrics", 0, "expression") in {
        path[:3] for path in _paths(load_yaml(load_fixture("hand_authored_ossie.yaml")))}


# -- shapes the sweep cannot reach ---------------------------------------------------

@pytest.mark.parametrize(
    "document",
    [
        {"datasets": [{"name": "t", "source": "t", "fields": {"x": 1}}]},
        {"datasets": [{"name": "t", "source": "t", "fields": ["x"]}]},
        {"datasets": [{"name": "t", "source": "t",
                       "fields": [{"name": "x", "expression": "x"}]}]},
        {"datasets": [{"name": "t", "source": "t", "nonportable_extensions": ["abc"]}]},
        {"datasets": [{"name": "t", "source": "t",
                       "fields": [{"name": "x", "expression": {"sql": "x"}}]}],
         "relationships": [{"name": "r", "from": "t", "to": "t",
                            "from_columns": [["x"]], "to_columns": ["x"]}]},
    ],
)
def test_a_misshapen_ossie_model_is_a_conversion_error(document):
    text = dump_yaml({"version": "0.3.0.dev0", "name": "m", **document})
    with pytest.raises(ConversionError):
        convert_ossie_to_bsl(text)


@pytest.mark.parametrize(
    "text",
    [
        "t:\n  table: t\n  database: 5\n",
        "t:\n  table: t\n  database: true\n",
        "t:\n  table: t\n  joins:\n    j: {model: [], left_on: a, right_on: b}\n",
        "t:\n  table: t\n  dimensions:\n    x: {expr: _.x, metadata: {ossie: {expression: 5}}}\n",
    ],
)
def test_a_misshapen_bsl_file_converts_or_is_a_conversion_error(text):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            convert_bsl_to_ossie(text)
        except ConversionError:
            pass


def _stashed(**data):
    return [{"vendor_name": VENDOR, "data": {"_v": 1, **data}}]


def _one_dataset(**dataset):
    fields = dataset.pop("fields", [{"name": "x", "expression": {"sql": "x"}}])
    return dump_yaml({"version": "0.3.0.dev0", "name": "m", "datasets": [
        {"name": "t", "source": "t", "fields": fields, **dataset}]})


@pytest.mark.parametrize(
    "text",
    [
        _one_dataset(nonportable_extensions=_stashed(extra_dimensions="foo")),
        _one_dataset(nonportable_extensions=_stashed(extra_measures=["a"])),
        _one_dataset(nonportable_extensions=_stashed(table=5)),
        _one_dataset(fields=[{"name": "x", "expression": {"sql": "x"},
                              "nonportable_extensions": _stashed(metadata=[1])}]),
        _one_dataset(fields=[{"name": "x", "expression": {"sql": "x"},
                              "nonportable_extensions": _stashed(metadata="abc")}]),
        _one_dataset(fields=[{"name": "x", "expression": {"sql": "x"},
                              "nonportable_extensions": _stashed(column_only="maybe")}]),
        dump_yaml({"version": "0.3.0.dev0", "name": "m", "datasets": [
            {"name": name, "source": name,
             "fields": [{"name": "x", "expression": {"sql": "x"}}]} for name in "ab"],
            "relationships": [{"name": "r", "from": "a", "to": "b", "from_columns": ["x"],
                               "to_columns": ["x"],
                               "nonportable_extensions": _stashed(alias=5)}]}),
    ],
)
def test_a_stash_value_of_the_wrong_kind_is_a_conversion_error(text):
    with pytest.raises(ConversionError, match="BORING_SEMANTIC_LAYER"):
        convert_ossie_to_bsl(text)


# -- nesting ---------------------------------------------------------------------------

def test_a_deeply_nested_expression_is_dropped_not_a_crash():
    sql = "(" * 400 + "x" + ")" * 400
    text = _one_dataset(fields=[{"name": "x", "expression": {"sql": sql}}])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        convert_ossie_to_bsl(text)
    assert any("nested" in str(w.message) for w in caught)


@pytest.mark.parametrize("convert", [convert_bsl_to_ossie, convert_ossie_to_bsl])
def test_deeply_nested_yaml_is_a_conversion_error(convert):
    with pytest.raises(ConversionError, match="nested too deeply"):
        convert("t: " + "[" * 3000 + "]" * 3000 + "\n")


@pytest.mark.parametrize("depth", [20, 60, 150, 400, 1500, 6000])
def test_an_expression_nested_to_any_depth_converts_or_is_parked(depth):
    """Somewhere between a few dozen and a few thousand levels the parser, the
    translator or the writer runs out of stack; wherever that is, it is not a crash."""
    nested = "(" * depth + "x" + ")" * depth
    ossie = _one_dataset(fields=[{"name": "x", "expression": {"sql": nested}}])
    bsl = f"t:\n  table: t\n  dimensions:\n    x: {nested.replace('x', '_.x')}\n"
    chained = "t:\n  table: t\n  dimensions:\n    x: _.x" + " + 1" * depth + "\n"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for convert, text in ((convert_ossie_to_bsl, ossie), (convert_bsl_to_ossie, bsl),
                              (convert_bsl_to_ossie, chained)):
            try:
                convert(text)
            except ConversionError:
                pass
