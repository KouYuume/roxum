#!/usr/bin/env bash
set -euo pipefail

output=$(mktemp -d "${TMPDIR:-/tmp}/roxum-docs.XXXXXX")
trap 'rm -rf "$output"' EXIT
"${ROC_BIN:-roc}" docs platform/main.roc --output="$output" >/dev/null
