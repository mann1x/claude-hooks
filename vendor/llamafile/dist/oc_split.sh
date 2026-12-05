#!/bin/bash
# Archive a composite as <file>.tar.gz and cut it into two parts
# (<file>.tar.gz.part0 / .part1), each under GitHub's 2 GiB asset limit
# (ch-37). gzip, so Python's tarfile extracts it on every OS. install.py
# joins the parts, checks them and the extracted llamafile against
# SHA256SUMS.composite, and extracts it.
#
# usage: oc_split.sh <file.llamafile>
set -euo pipefail
src=$1
dir=$(cd "$(dirname "$src")" && pwd)
name=$(basename "$src")
limit=$((2 * 1024 * 1024 * 1024 - 64 * 1024 * 1024))   # 2 GiB less a margin
cd "$dir"
gz=gzip; command -v pigz >/dev/null && gz=pigz
tar -cf - "$name" | "$gz" -6 > "$name.tar.gz"
size=$(stat -c%s "$name.tar.gz")
half=$(( (size + 1) / 2 ))
[ "$half" -lt "$limit" ] || { echo "a half of $name.tar.gz ($half bytes) passes the limit" >&2; exit 1; }
rm -f "$name.tar.gz.part0" "$name.tar.gz.part1"
split -n 2 -d -a 1 "$name.tar.gz" "$name.tar.gz.part"
rm -f "$name.tar.gz"
for p in "$name.tar.gz.part0" "$name.tar.gz.part1"; do
    echo "==> $p ($(stat -c%s "$p") bytes)"
done
sha256sum "$name" "$name.tar.gz.part0" "$name.tar.gz.part1"
