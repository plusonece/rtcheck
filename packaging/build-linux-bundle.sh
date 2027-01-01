#!/usr/bin/env bash
set -euo pipefail

repository_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
bundle_name="rtcheck-linux-x86_64-py312"
output_path="${1:-$repository_root/dist/$bundle_name.tar.gz}"
python_executable="${PYTHON:-python3.12}"
uv_executable="${RTCHECK_UV:-uv}"

if [[ "$output_path" != /* ]]; then
    output_path="$repository_root/$output_path"
fi

if ! command -v "$python_executable" >/dev/null 2>&1; then
    printf 'Python 3.12 executable not found: %s\n' "$python_executable" >&2
    exit 2
fi
if ! command -v "$uv_executable" >/dev/null 2>&1; then
    printf 'uv executable not found: %s\n' "$uv_executable" >&2
    exit 2
fi

uv_version="$("$uv_executable" --version)"
case "$uv_version" in
    'uv 0.14.0 '*) ;;
    *)
        printf 'uv 0.14.0 is required, found %s\n' "$uv_version" >&2
        exit 2
        ;;
esac

"$python_executable" "$repository_root/packaging/check-runtime.py"
"$uv_executable" lock \
    --check \
    --project "$repository_root" \
    --python "$python_executable"

scratch_directory="$(mktemp -d)"
trap 'rm -rf "$scratch_directory"' EXIT
bundle_directory="$scratch_directory/$bundle_name"
rt_source_directory="$scratch_directory/rt-source"
shasta_source_directory="$scratch_directory/shasta-source"
mkdir -p "$bundle_directory/wheelhouse" "$bundle_directory/patches"

mkdir -p "$rt_source_directory" "$shasta_source_directory"
curl --fail --location --silent --show-error \
    --output "$scratch_directory/rt-source.tar.gz" \
    "https://github.com/atlas-brown/rt/archive/76d4e58bf7ab1a5cafa1f30be1f41e6f73bad58d.tar.gz"
curl --fail --location --silent --show-error \
    --output "$scratch_directory/shasta-source.tar.gz" \
    "https://github.com/binpash/shasta/archive/63fdd888b2bd69127d9762d87215ac1e9a8a4b53.tar.gz"
tar -xzf "$scratch_directory/rt-source.tar.gz" \
    --strip-components=1 -C "$rt_source_directory"
tar -xzf "$scratch_directory/shasta-source.tar.gz" \
    --strip-components=1 -C "$shasta_source_directory"
"$python_executable" "$repository_root/packaging/verify-build-inputs.py" \
    "$repository_root" \
    "$scratch_directory/rt-source.tar.gz" \
    "$scratch_directory/shasta-source.tar.gz"
(
    cd "$rt_source_directory"
    patch --batch --forward --strip=1 \
        < "$repository_root/packaging/patches/rt-shasta-wheel-dependency.patch"
)

"$uv_executable" export \
    --locked \
    --project "$repository_root" \
    --python "$python_executable" \
    --no-dev \
    --no-emit-project \
    --no-emit-package rt \
    --no-emit-package shasta \
    --no-hashes \
    --output-file "$bundle_directory/runtime-requirements.txt"

"$python_executable" -m pip wheel \
    --no-deps \
    --wheel-dir "$bundle_directory/wheelhouse" \
    --requirement "$bundle_directory/runtime-requirements.txt"

"$uv_executable" build \
    --project "$rt_source_directory" \
    --wheel \
    --out-dir "$bundle_directory/wheelhouse"
"$uv_executable" build \
    --project "$shasta_source_directory" \
    --wheel \
    --out-dir "$bundle_directory/wheelhouse"
"$uv_executable" build \
    --project "$repository_root" \
    --wheel \
    --out-dir "$bundle_directory/wheelhouse"

cp "$repository_root/packaging/install-bundle.sh" "$bundle_directory/install.sh"
cp "$repository_root/packaging/check-runtime.py" "$bundle_directory/check-runtime.py"
cp "$repository_root/packaging/README.md" "$bundle_directory/README.md"
cp "$repository_root/packaging/THIRD_PARTY_NOTICES.md" "$bundle_directory/THIRD_PARTY_NOTICES.md"
cp "$repository_root/src/rtcheck/runtime-manifest.json" "$bundle_directory/runtime-manifest.json"
cp -R "$repository_root/packaging/licenses" "$bundle_directory/licenses"
cp "$repository_root/packaging/patches/rt-shasta-wheel-dependency.patch" \
    "$bundle_directory/patches/"
chmod 755 "$bundle_directory/install.sh"

"$python_executable" "$repository_root/packaging/write-bundle-manifest.py" \
    "$bundle_directory" "$repository_root"
(
    cd "$bundle_directory"
    find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS
)

mkdir -p "$(dirname "$output_path")"
tar -czf "$output_path" -C "$scratch_directory" "$bundle_name"
(
    cd "$(dirname "$output_path")"
    sha256sum "$(basename "$output_path")" > "$(basename "$output_path").sha256"
)
printf 'Bundle written to %s\n' "$output_path"
