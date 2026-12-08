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

"""Command-line interface for the Apache Ossie <-> Boring Semantic Layer converter.

    ossie-bsl export -i model.yaml [-o models.yml]
    ossie-bsl import -i models.yml [-o model.yaml] [--name my_model]

`export` converts an Apache Ossie semantic model to a Boring Semantic Layer YAML file;
`import` does the reverse. With no `-o`, the result is written to stdout. Conversions
that drop information emit warnings to stderr.
"""

import argparse
import pathlib
import sys
import warnings

from ._common import ConversionError
from .bsl_to_ossie import convert_bsl_to_ossie
from .ossie_to_bsl import convert_ossie_to_bsl


def _build_parser():
    parser = argparse.ArgumentParser(prog="ossie-bsl", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    exp = sub.add_parser("export",
                         help="Apache Ossie semantic model -> Boring Semantic Layer YAML")
    exp.add_argument("-i", "--input", required=True, help="Apache Ossie YAML file")
    exp.add_argument("-o", "--output", help="output Boring Semantic Layer YAML (default: stdout)")

    imp = sub.add_parser("import",
                         help="Boring Semantic Layer YAML -> Apache Ossie semantic model")
    imp.add_argument("-i", "--input", required=True, help="Boring Semantic Layer YAML file")
    imp.add_argument("-o", "--output", help="output Apache Ossie YAML (default: stdout)")
    imp.add_argument("--name",
                     help="Apache Ossie model name (default: the input file name, "
                          "without its extension)")
    return parser


def _show_warning(message, category, filename, lineno, file=None, line=None):
    """Print a conversion warning as one plain stderr line, without the source
    location Python would add."""
    print(f"Warning: {message}", file=sys.stderr)


def main(argv=None):
    args = _build_parser().parse_args(argv)
    try:
        with open(args.input) as fh:
            text = fh.read()
        with warnings.catch_warnings():
            # "always": the default filter shows a repeated message once per process.
            warnings.simplefilter("always")
            warnings.showwarning = _show_warning
            if args.command == "export":
                out = convert_ossie_to_bsl(text)
            else:
                out = convert_bsl_to_ossie(
                    text, model_name=args.name or pathlib.Path(args.input).stem)
    except (ConversionError, OSError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if args.output:
        with open(args.output, "w") as fh:
            fh.write(out)
    else:
        sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
