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

import pathlib
import sys

import pytest

# Make the converter modules in ../src, and this directory's own helpers,
# importable from the tests.
_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parent / "src"))

# tests/ -> bsl -> <repo root>; the apache/ossie checkout (the `ossie` git submodule)
OSSIE_REPO_ROOT = _HERE.parents[1] / "ossie"


def pytest_sessionstart(session):
    # The spec schema, the validator and the TPC-DS example all come from the
    # submodule. Fail the run outright rather than skipping those tests, so a
    # missing checkout cannot pass as green.
    if not (OSSIE_REPO_ROOT / "core-spec" / "ossie-schema.json").is_file():
        raise pytest.UsageError(
            f"the apache/ossie submodule is not checked out at {OSSIE_REPO_ROOT}; "
            "run `git submodule update --init` from the repository root")
