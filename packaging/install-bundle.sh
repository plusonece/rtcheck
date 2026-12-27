#!/usr/bin/env bash
set -euo pipefail

bundle_directory="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
python_executable="${PYTHON:-python3.12}"

"$python_executable" "$bundle_directory/check-runtime.py" --require-venv

if ! command -v sha256sum >/dev/null 2>&1; then
    printf 'sha256sum is required to verify this bundle\n' >&2
    exit 2
fi

(
    cd "$bundle_directory"
    sha256sum --check SHA256SUMS
)

"$python_executable" -m pip install \
    --no-index \
    --no-input \
    --find-links "$bundle_directory/wheelhouse" \
    "rtcheck==0.1.0"

"$python_executable" - <<'PY'
from rtcheck.cli import main

raise SystemExit(main(["--version"]))
PY
