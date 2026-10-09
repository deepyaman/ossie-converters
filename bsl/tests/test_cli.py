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

"""Tests for the `ossie-bsl` command line."""

import pytest
from _util import FIXTURES, TPCDS, parse

from ossie_bsl.cli import main


def test_import_names_the_model_after_the_input_file(capsys):
    assert main(["import", "-i", str(FIXTURES / "flights_bsl.yml")]) == 0
    assert parse(capsys.readouterr().out)["name"] == "flights_bsl"


def test_import_name_flag(capsys):
    assert main(["import", "-i", str(FIXTURES / "flights_bsl.yml"), "--name", "air"]) == 0
    assert parse(capsys.readouterr().out)["name"] == "air"


def test_export_writes_the_output_file(tmp_path, capsys):
    out = tmp_path / "flights.yml"
    assert main(["export", "-i", str(FIXTURES / "flights_ossie.yaml"), "-o", str(out)]) == 0
    assert capsys.readouterr().out == ""
    assert parse(out.read_text()) == parse((FIXTURES / "flights_bsl.yml").read_text())


def test_warnings_go_to_stderr(capsys):
    with pytest.warns(UserWarning):
        assert main(["export", "-i", str(TPCDS)]) == 0
    assert "store_sales:" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["export", "-i", "missing.yaml"], "No such file"),
        (["import", "-i", "missing.yml"], "No such file"),
    ],
)
def test_errors_exit_1_with_a_message(argv, message, capsys):
    assert main(argv) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error:") and message in err


def test_a_conversion_error_exits_1(tmp_path, capsys):
    bad = tmp_path / "bad.yaml"
    bad.write_text("version: 0.1\nname: x\ndatasets: []\n")
    assert main(["export", "-i", str(bad)]) == 1
    assert "Unsupported Apache Ossie version" in capsys.readouterr().err
