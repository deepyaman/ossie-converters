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
    assert parse(out.read_text(encoding="utf-8")) == parse(
        (FIXTURES / "flights_bsl.yml").read_text(encoding="utf-8"))


def test_warnings_go_to_stderr_as_plain_lines(capsys):
    assert main(["export", "-i", str(TPCDS)]) == 0
    captured = capsys.readouterr()
    assert "store_sales:" in captured.out
    assert "Warning" not in captured.out
    lines = captured.err.splitlines()
    assert "Warning: [model] ai_context dropped" in lines
    # One line per loss: no source path, no line of converter code.
    assert all(line.startswith("Warning: [") for line in lines), lines
    assert len(lines) == 25


def test_a_repeated_loss_is_reported_every_time(tmp_path, capsys):
    """Python's default filter shows an identical message once per process."""
    for _ in range(2):
        assert main(["export", "-i", str(TPCDS)]) == 0
        assert len(capsys.readouterr().err.splitlines()) == 25


def test_the_cli_leaves_the_callers_warning_handling_alone():
    import warnings
    before = warnings.showwarning
    main(["export", "-i", str(TPCDS), "-o", "/dev/null"])
    assert warnings.showwarning is before


def test_losses_are_conversion_warnings():
    import warnings

    from ossie_bsl import ConversionWarning, convert_ossie_to_bsl
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ConversionWarning)
        convert_ossie_to_bsl(TPCDS.read_text(encoding="utf-8"))
    assert len(caught) == 25
    assert all(w.category is ConversionWarning for w in caught)
    assert issubclass(ConversionWarning, UserWarning)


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
    bad.write_text("version: 0.1\nname: x\ndatasets: []\n", encoding="utf-8")
    assert main(["export", "-i", str(bad)]) == 1
    assert "Unsupported Apache Ossie version" in capsys.readouterr().err


def test_input_that_is_not_utf8_exits_1_with_a_message(tmp_path, capsys):
    bad = tmp_path / "latin1.yml"
    bad.write_bytes('t:\n  table: "t\xe9"\n'.encode("latin-1"))
    assert main(["import", "-i", str(bad)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith(f"Error: {bad} is not UTF-8 text")


def test_an_unwritable_output_exits_1_with_a_message(tmp_path, capsys):
    out = tmp_path / "no_such_directory" / "out.yaml"
    assert main(["import", "-i", str(FIXTURES / "flights_bsl.yml"), "-o", str(out)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("Error:") and "no_such_directory" in err
