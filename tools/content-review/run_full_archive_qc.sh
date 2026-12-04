#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
  echo "usage: $0 INVENTORY_CSV OUTPUT_ROOT [SOURCE_ROOT]" >&2
  exit 2
fi

inventory=$1
output_root=$2
source_root=${3:-/data1/l00947525}
script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(cd "$script_dir/../.." && pwd)
config=${CONFIG:-$repo_root/config.local.json}
workers=${WORKERS:-512}

manifest_dir=$output_root/manifest
run_dir=$output_root/run
filtered_dir=$output_root/filtered
snapshot=$manifest_dir/source_snapshot.csv

mkdir -p "$manifest_dir"
if [[ -e "$snapshot" ]]; then
  cmp -- "$inventory" "$snapshot" >/dev/null || {
    echo "inventory differs from frozen snapshot: $snapshot" >&2
    exit 1
  }
else
  cp -- "$inventory" "$snapshot"
fi

python3 "$script_dir/run_archive_qc.py" plan \
  --source-csv "$snapshot" --source-root "$source_root" --out "$manifest_dir"

python3 "$script_dir/run_archive_qc.py" run \
  --source-csv "$snapshot" --source-root "$source_root" \
  --config "$config" --out "$run_dir" --workers "$workers"

# A second pass reuses every complete decision and retries only program-level
# failed/incomplete documents before the immutable raw-line export.
python3 "$script_dir/run_archive_qc.py" run \
  --source-csv "$snapshot" --source-root "$source_root" \
  --config "$config" --out "$run_dir" --workers "$workers"

python3 "$script_dir/export_archive_qc.py" \
  --run "$run_dir" --out "$filtered_dir"
