#!/bin/sh
# Run the html-review test suite.
#   tests/run.sh              server (python) + scanner (node) tests
#   BROWSER=1 tests/run.sh    also run headless-Chrome integration tests
set -e
cd "$(dirname "$0")/.."

echo "== server tests (python, stdlib unittest)"
python3 -m unittest discover -s tests -p 'test_*.py' -v

echo "== scanner tests (node)"
node tests/scanner.test.js

if [ "${BROWSER:-0}" = "1" ]; then
  echo "== browser integration tests (headless Chrome)"
  sh tests/browser_test.sh
fi
echo "all test suites passed"
