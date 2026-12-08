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

"""Shared test helpers: fixture loading and structural normalization."""

import pathlib

from ossie_bsl._common import VENDOR, load_yaml  # src is on sys.path via conftest.py

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures"
# tests/ -> bsl -> <repo root>; the apache/ossie checkout (the `ossie` git submodule)
OSSIE_REPO_ROOT = pathlib.Path(__file__).resolve().parents[2] / "ossie"
# The spec's TPC-DS example: a copy taken at a known spec commit, for the tests that
# pin exact output, and the live one in the submodule, which is only checked loosely
# so that an upstream edit to the example cannot fail this converter's CI.
TPCDS = FIXTURES / "spec_tpcds_semantic_model.yaml"
LIVE_TPCDS = OSSIE_REPO_ROOT / "examples" / "tpcds_semantic_model.yaml"


def load_fixture(name):
    with open(FIXTURES / name, encoding="utf-8") as fh:
        return fh.read()


def parse(yaml_str):
    return load_yaml(yaml_str)


def by_name(items):
    """Index a list of named Ossie objects by `name`."""
    return {item["name"]: item for item in items or []}


def expr_of(item, dialect=None):
    """The expression string of an Ossie field or metric: its portable top-level
    `sql`, which is what import writes, or the entry for `dialect`."""
    expression = item["expression"]
    if dialect is None:
        return expression["sql"]
    for entry in expression.get("nonportable_dialects") or []:
        if entry["dialect"] == dialect:
            return entry["expression"]
    raise AssertionError(f"{item['name']} has no {dialect} expression")


def stash_of(item, vendor=VENDOR):
    """The vendor stash on an Ossie object, or {} when absent."""
    for ext in item.get("nonportable_extensions") or []:
        if ext["vendor_name"] == vendor:
            data = dict(ext["data"])
            data.pop("_v", None)
            return data
    return {}
