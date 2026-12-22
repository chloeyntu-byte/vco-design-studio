#!/bin/sh
set -eu
base=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$base"
py=${VCO_STUDIO_PYTHON:-python3.11}
export VCO_STUDIO_PYTHON="$py" PYTHONDONTWRITEBYTECODE=1
"$py" -m unittest discover -s tests -p 'test_*.py'
./launch kb check
"$py" tools/check_docs.py
# a private overlay root (docs/OVERLAY.md) may bring its own checks
if [ -z "${VCO_PRIVATE_ROOT+x}" ] && [ -x "$base/private/tools/check.sh" ]; then
  "$base/private/tools/check.sh"
fi
