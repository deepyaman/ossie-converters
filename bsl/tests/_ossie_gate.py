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

"""Validation gate for every Ossie document the converter emits.

`assert_ossie_is_valid` runs the apache/ossie repo's own `validation/validate.py`
over a document: JSON Schema, unique names, relationship references and arity, and
SQL parseability of every expression. The field-by-field assertions cannot notice a
document that is *shaped* wrong; this can.

The validator comes from the `ossie` submodule, which conftest.py requires, and
`jsonschema` is a dev dependency, so nothing here skips: a validator that cannot load
fails the test that asked for it.
"""

import importlib.util
import json

import yaml

from _util import OSSIE_REPO_ROOT

_VALIDATOR = OSSIE_REPO_ROOT / "validation" / "validate.py"
_SCHEMA_PATH = OSSIE_REPO_ROOT / "core-spec" / "ossie-schema.json"


def _load_validator():
    """Import `validation/validate.py` as a module.

    It is a standalone script, but its checks are plain functions over a parsed
    document, so they can be called directly. In-process matters: the property tests
    validate hundreds of generated documents.
    """
    spec = importlib.util.spec_from_file_location("ossie_validate", _VALIDATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_MODULE = None
_SCHEMA = None


def _validator():
    global _MODULE, _SCHEMA
    if _MODULE is None:
        _SCHEMA = json.loads(_SCHEMA_PATH.read_text())
        _MODULE = _load_validator()
    return _MODULE, _SCHEMA


def assert_ossie_is_valid(ossie_yaml, label=""):
    """Fail unless the apache/ossie validator accepts this Ossie document."""
    v, schema = _validator()
    data = yaml.safe_load(ossie_yaml) if isinstance(ossie_yaml, str) else ossie_yaml
    errors = (v.validate_schema(data, schema)
              + v.validate_unique_names(data)
              + v.validate_references(data)
              + v.validate_relationship_column_arity(data)
              + v.validate_sql(data))
    assert not errors, (
        f"validation/validate.py rejected the Ossie for {label}:\n  "
        + "\n  ".join(str(e) for e in errors))
