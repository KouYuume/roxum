#!/usr/bin/env bash
set -euo pipefail

temporary_dir=${1:?expected fuzz working directory}
roc_fuzz_url="https://github.com/lukewilliamboswell/roc-fuzz/releases/download/0.7.0/HBigHQhVZWEF2EkLxpYK35u8P6UNsAmPYxpNFTxXK1Br.tar.zst"
roc_fuzz_sha256="94130c93aa2abb204beb21f06338ecc39c5808e1358d905f219769ecf260e5f2"
roc_fuzz_archive="$temporary_dir/roc-fuzz-0.7.0.tar.zst"

curl -fsSL "$roc_fuzz_url" -o "$roc_fuzz_archive"
if command -v sha256sum >/dev/null; then
    actual_sha256="$(sha256sum "$roc_fuzz_archive" | awk '{print $1}')"
else
    actual_sha256="$(shasum -a 256 "$roc_fuzz_archive" | awk '{print $1}')"
fi
if [[ "$actual_sha256" != "$roc_fuzz_sha256" ]]; then
    echo "roc-fuzz 0.7.0 checksum mismatch" >&2
    exit 1
fi

mkdir "$temporary_dir/runner"
tar -xf "$roc_fuzz_archive" -C "$temporary_dir/runner"
