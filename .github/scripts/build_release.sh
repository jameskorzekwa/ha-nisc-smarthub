#!/usr/bin/env bash

set -euo pipefail

rm -f nisc_smarthub.zip

(
  cd custom_components/nisc_smarthub
  zip -r ../../nisc_smarthub.zip . -x '*__pycache__*' '*.pyc'
)

archive_contents="$(unzip -Z1 nisc_smarthub.zip)"
grep -qx "manifest.json" <<<"${archive_contents}"

if grep -q '^nisc_smarthub/' <<<"${archive_contents}"; then
  echo "Release archive must contain integration files at its root." >&2
  exit 1
fi
