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

"""Hypothesis-driven round trips over the same builders as the seeded sweep in
test_roundtrip.py (see _roundtrip_helpers.py)."""

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from _roundtrip_helpers import (
    assert_bsl_roundtrip,
    assert_ossie_roundtrip,
    build_bsl,
    build_ossie,
)

# Alphanumeric text with optional interior spaces: preserved verbatim by YAML.
_safe_text = st.from_regex(r"[A-Za-z0-9]([A-Za-z0-9 ]{0,18}[A-Za-z0-9])?", fullmatch=True)
# A column-style identifier, including Python keywords and `_`-prefixed names.
_colident = st.from_regex(r"[a-z_][a-z0-9_]{0,7}", fullmatch=True)

# Derandomized: CI draws the same examples on every run, so a failure is the change
# under test and not the luck of the draw. The seeded sweep in test_roundtrip.py is
# where coverage is widened deliberately.
_SETTINGS = settings(
    max_examples=200,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


class _HypothesisRnd:
    """The `Rnd` interface backed by a Hypothesis `draw`."""

    def __init__(self, draw):
        self._draw = draw

    def chance(self, p=0.5):
        # A draw from [0, 1) compared with `p`, as the seeded generator does, so both
        # build the same distribution of shapes.
        return self._draw(st.floats(min_value=0, max_value=1, exclude_max=True,
                                    allow_nan=False)) < p

    def count(self, lo, hi):
        return self._draw(st.integers(min_value=lo, max_value=hi))

    def pick(self, seq):
        return self._draw(st.sampled_from(list(seq)))

    def text(self):
        return self._draw(_safe_text)

    def colname(self):
        return self._draw(_colident)


@st.composite
def bsl_files(draw):
    return build_bsl(_HypothesisRnd(draw))


@st.composite
def ossie_models(draw):
    return build_ossie(_HypothesisRnd(draw))


@given(doc=bsl_files())
@_SETTINGS
def test_bsl_to_ossie_to_bsl(doc):
    assert_bsl_roundtrip(doc)


@given(model=ossie_models())
@_SETTINGS
def test_ossie_to_bsl_to_ossie(model):
    assert_ossie_roundtrip(model)
