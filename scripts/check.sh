#!/bin/sh
set -eu
python3 -m compileall -q meterbook
python3 -m unittest discover -s tests -v
python3 -m meterbook replay fixtures/settlement.json
