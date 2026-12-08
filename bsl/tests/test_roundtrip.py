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

"""Round trips over the fixtures and a seeded sweep of generated models.

Every Ossie document produced on the way goes through the apache/ossie validator.
"""

import copy
import warnings

import pytest
from _ossie_gate import assert_ossie_is_valid
from _roundtrip_helpers import (
    RandomRnd,
    assert_bsl_roundtrip,
    assert_ossie_roundtrip,
    build_bsl,
    build_ossie,
    by_name_model,
    strip_bsl,
)
from _util import LIVE_TPCDS, TPCDS, load_fixture, parse

from ossie_bsl import convert_bsl_to_ossie, convert_ossie_to_bsl


def _quiet(fn, *args, **kwargs):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return fn(*args, **kwargs)


@pytest.mark.parametrize("stem", ["flights", "features"])
def test_bsl_to_ossie_to_bsl_is_lossless(stem):
    assert_bsl_roundtrip(parse(load_fixture(f"{stem}_bsl.yml")))


def strip_dropped(model, *, metrics=(), relationships=(), renamed=None):
    """What an Ossie -> BSL -> Ossie trip documents as lost (README, "Notes and
    limitations"): model description/ai_context/extensions, dataset ai_context,
    unique keys and composite primary keys, relationship ai_context, unrepresentable
    relationships and their names, and the named metrics."""
    model = copy.deepcopy(model)
    for key in ("description", "ai_context", "nonportable_extensions"):
        model.pop(key, None)
    for ds in model["datasets"]:
        for key in ("ai_context", "unique_keys", "nonportable_extensions"):
            ds.pop(key, None)
        if len(ds.get("primary_key") or []) > 1:
            ds.pop("primary_key")
    rels = []
    for rel in model.get("relationships") or []:
        if rel["name"] in relationships:
            continue
        rel.pop("ai_context", None)
        rel["name"] = (renamed or {}).get(rel["name"], rel["name"])
        rels.append(rel)
    if rels:
        model["relationships"] = rels
    else:
        model.pop("relationships", None)
    model["metrics"] = [m for m in model.get("metrics") or [] if m["name"] not in metrics]
    return model


def _ossie_trip(text, name):
    bsl = _quiet(convert_ossie_to_bsl, text)
    back = _quiet(convert_bsl_to_ossie, bsl, model_name=name)
    assert_ossie_is_valid(back, name)
    return bsl, parse(back)


def test_tpcds_ossie_to_bsl_to_ossie_loses_only_what_is_documented():
    original = parse(TPCDS.read_text(encoding="utf-8"))
    bsl, back = _ossie_trip(TPCDS.read_text(encoding="utf-8"), original["name"])
    expected = strip_dropped(
        original,
        metrics={"customer_lifetime_value", "store_productivity", "cumulative_sales",
                 "brand_rank_in_store", "monthly_sales_change"},
        renamed={"store_sales_to_date": "store_sales_to_date_dim"})
    assert by_name_model(strip_bsl(back)) == by_name_model(expected)
    # A second cycle changes nothing.
    assert parse(_quiet(convert_ossie_to_bsl, convert_bsl_to_ossie(
        bsl, model_name=original["name"]))) == parse(bsl)


def test_the_live_spec_example_still_converts():
    """The example in the submodule, whatever it says today: it exports, what comes
    back is valid Ossie, and a second cycle changes nothing. What exactly is exported
    and warned about is pinned on the fixture copy."""
    text = LIVE_TPCDS.read_text(encoding="utf-8")
    bsl, back = _ossie_trip(text, parse(text)["name"])
    assert {ds["name"] for ds in back["datasets"]} == {
        ds["name"] for ds in parse(text)["datasets"]}
    assert parse(_quiet(convert_ossie_to_bsl, convert_bsl_to_ossie(
        bsl, model_name="m"))) == parse(bsl)


def test_hand_authored_ossie_to_bsl_to_ossie_loses_only_what_is_documented():
    text = load_fixture("hand_authored_ossie.yaml")
    _, back = _ossie_trip(text, "shop")
    assert_ossie_is_valid(text, "shop")
    expected = strip_dropped(
        parse(text),
        metrics={"revenue_per_customer"},
        relationships={"orders_regions"})
    assert by_name_model(strip_bsl(back)) == by_name_model(expected)


@pytest.mark.parametrize("seed", range(250))
def test_property_bsl_to_ossie_to_bsl_seeded(seed):
    assert_bsl_roundtrip(build_bsl(RandomRnd(seed)))


@pytest.mark.parametrize("seed", range(250))
def test_property_ossie_to_bsl_to_ossie_seeded(seed):
    assert_ossie_roundtrip(build_ossie(RandomRnd(seed)))


HOSTILE_NAMES = """
"Sales 2024":
  table: "Fact Sales"
  database: [Prod, "My Schema"]
  dimensions:
    "Region Name": _["Region Name"]
    "prix €": _["prix €"].round(2)
    'on': _["on"]
    "a.b": _["a.b"]
    'say "hi"': _['say "hi"'].upper()
    select: _["select"]
    UPPER: _.UPPER
    count: _["count"]
    _hidden: _["_hidden"]
  measures:
    "Total €": _["prix €"].sum()
    'no': _["on"].nunique()
    "by.dot": _["a.b"].max()
    Mixed_Case: _.UPPER.sum() / _.count()
  joins:
    "dim one":
      model: "Dim-1"
      type: one
      left_on: "Region Name"
      right_on: "Région"
"Dim-1":
  table: dim
  dimensions:
    "Région": _["Région"]
"""


def test_names_with_spaces_case_unicode_quotes_and_dots_round_trip():
    """The generators draw names from `[a-z0-9_]`. These are the others: every name is
    one a SQL identifier or a YAML scalar has to quote, and none may be lost, renamed
    or re-cased on the way through Ossie and back."""
    text = _quiet(convert_bsl_to_ossie, HOSTILE_NAMES, model_name="hostile")
    assert_ossie_is_valid(text, "hostile names")
    model = parse(text)
    sales = model["datasets"][0]
    assert sales["name"] == "Sales 2024"
    assert sales["source"] == 'Prod."My Schema"."Fact Sales"'
    assert [f["name"] for f in sales["fields"]] == [
        "Region Name", "prix €", "on", "a.b", 'say "hi"', "select", "UPPER", "count",
        "_hidden"]
    assert [m["name"] for m in sales["metrics"]] == ["Total €", "no", "by.dot",
                                                    "Mixed_Case"]
    assert model["relationships"][0]["from_columns"] == ["Region Name"]
    assert model["relationships"][0]["to_columns"] == ["Région"]
    assert parse(_quiet(convert_ossie_to_bsl, text)) == parse(HOSTILE_NAMES)
