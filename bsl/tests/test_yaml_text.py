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

"""What the converter writes, as text.

The other tests compare parsed documents, which cannot see key order, quoting, escaping
or a truncated file. These compare the text itself.
"""

import warnings

import pytest
import yaml
from _util import FIXTURES, TPCDS, load_fixture

from ossie_bsl import convert_bsl_to_ossie, convert_ossie_to_bsl
from ossie_bsl.cli import main

YAML_1_1_BOOLEANS = ["y", "n", "yes", "no", "on", "off", "Yes", "NO", "On", "OFF"]


def _quiet(convert, *args, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return convert(*args, **kwargs)


def _body(name):
    """A fixture without its leading comment block."""
    lines = load_fixture(name).splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines)
                 if line.strip() and not line.startswith("#"))
    return "".join(lines[start:])


@pytest.mark.parametrize("stem", ["flights", "features"])
def test_import_writes_exactly_the_golden_text(stem):
    out = _quiet(convert_bsl_to_ossie, load_fixture(f"{stem}_bsl.yml"), model_name=stem)
    assert out == _body(f"{stem}_ossie.yaml")


def test_export_writes_exactly_the_golden_text():
    assert _quiet(convert_ossie_to_bsl, TPCDS.read_text(encoding="utf-8")) == _body(
        "tpcds_bsl.yml")


def test_a_bsl_model_is_written_in_the_order_bsl_documents_its_keys():
    out = yaml.safe_load(_quiet(convert_ossie_to_bsl, load_fixture("features_ossie.yaml")))
    order = ["table", "database", "profile", "description", "filter", "dimensions",
             "measures", "calculated_measures", "joins"]
    seen = set()
    for model in (m for name, m in out.items() if name != "profile"):
        assert list(model) == [key for key in order if key in model]
        seen |= set(model)
    assert seen == set(order)
    assert next(iter(out)) == "profile"


def test_an_ossie_object_is_written_in_the_order_the_spec_lists_its_keys():
    out = _quiet(convert_bsl_to_ossie, load_fixture("flights_bsl.yml"), model_name="f")
    assert out.startswith("version: 0.3.0.dev0\nname: f\ndatasets:\n- name: ")
    dataset = yaml.safe_load(out)["datasets"][-1]
    assert list(dataset)[:2] == ["name", "source"]
    assert list(dataset).index("fields") < list(dataset).index("metrics")
    field = next(f for f in dataset["fields"] if "dimension" in f)
    assert list(field)[:3] == ["name", "expression", "dimension"]
    assert list(yaml.safe_load(out)).index("datasets") < list(
        yaml.safe_load(out)).index("relationships")


def test_export_quotes_names_a_yaml_1_1_reader_would_take_for_booleans():
    """BSL reads its file with `yaml.safe_load`, which is YAML 1.1: an unquoted `on`
    there is the key True."""
    fields = "".join(f"  - {{name: '{name}', expression: {{sql: c{i}}}}}\n"
                     for i, name in enumerate(YAML_1_1_BOOLEANS))
    ossie = ("version: 0.3.0.dev0\nname: m\ndatasets:\n- name: 'on'\n  source: t\n"
             "  fields:\n" + fields)
    out = _quiet(convert_ossie_to_bsl, ossie)
    assert out.startswith("'on':\n  table: t\n")
    for name in YAML_1_1_BOOLEANS:
        assert f"\n    '{name}': _.c" in out, name
    # The reader BSL uses sees the names, not True and False.
    assert list(yaml.safe_load(out)["on"]["dimensions"]) == YAML_1_1_BOOLEANS


def test_import_reads_a_bare_boolean_word_as_the_name_bsl_authors_quote():
    """In this converter's reader `on` is a string, as in YAML 1.2; what it writes is
    quoted, so a YAML 1.1 reader agrees."""
    bsl = "t:\n  table: t\n  dimensions:\n    'on': _.a\n    'no': _.b\n    yes: _.c\n"
    out = _quiet(convert_bsl_to_ossie, bsl, model_name="m")
    assert "- name: 'on'\n" in out and "- name: 'no'\n" in out and "- name: 'yes'\n" in out
    assert [f["name"] for f in yaml.safe_load(out)["datasets"][0]["fields"]] == [
        "on", "no", "yes"]


def test_true_and_false_stay_booleans():
    bsl = "t:\n  table: t\n  dimensions:\n    d: {expr: _.d, is_time_dimension: true}\n"
    out = _quiet(convert_bsl_to_ossie, bsl, model_name="m")
    assert "is_time: true\n" in out


def test_non_ascii_text_is_written_as_itself():
    bsl = ("t:\n  table: t\n  description: Ventes en \u20ac \u2014 r\u00e9sum\u00e9 \U0001f600\n"
           "  dimensions:\n    'pr\u00e9nom': _['pr\u00e9nom']\n")
    ossie = _quiet(convert_bsl_to_ossie, bsl, model_name="m")
    assert "description: Ventes en \u20ac \u2014 r\u00e9sum\u00e9 \U0001f600\n" in ossie
    assert "- name: pr\u00e9nom\n" in ossie
    back = _quiet(convert_ossie_to_bsl, ossie)
    assert "\\u" not in back and "\\x" not in back
    assert yaml.safe_load(back) == yaml.safe_load(bsl)


@pytest.mark.parametrize(
    ("command", "source", "convert", "kwargs"),
    [("export", "flights_ossie.yaml", convert_ossie_to_bsl, {}),
     ("import", "flights_bsl.yml", convert_bsl_to_ossie, {"model_name": "flights_bsl"})],
)
def test_the_cli_writes_exactly_what_the_api_returns(tmp_path, capsys, command, source,
                                                     convert, kwargs):
    expected = _quiet(convert, load_fixture(source), **kwargs)
    assert expected.endswith("\n")
    out = tmp_path / "out.yaml"
    assert main([command, "-i", str(FIXTURES / source), "-o", str(out)]) == 0
    assert out.read_text(encoding="utf-8") == expected
    assert main([command, "-i", str(FIXTURES / source)]) == 0
    assert capsys.readouterr().out == expected
