#!/bin/sh
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

set -e

echo "=== swebench-loader runner starting ==="
echo "Arguments: $*"

# Execute swebench-loader run
RUN_STATUS=0
/app/swebench-loader run "$@" || RUN_STATUS=$?

# Determine output file path
OUT_FILE=""
for arg in "$@"; do
  case "$arg" in
    -out=*) OUT_FILE="${arg#*=}" ;;
  esac
done

if [ -z "$OUT_FILE" ]; then
  OUT_FILE="/work/events.jsonl"
fi

if [ -f "$OUT_FILE" ]; then
  WORK_DIR="$(dirname "$OUT_FILE")"
  echo "=== Generating report for ${OUT_FILE} ==="
  /app/swebench-loader report "$OUT_FILE" -json "${WORK_DIR}/summary.json" > "${WORK_DIR}/report.txt" 2>&1 || true
  if [ -f "${WORK_DIR}/report.txt" ]; then
    cat "${WORK_DIR}/report.txt"
  fi
  if [ -f "${WORK_DIR}/summary.json" ]; then
    python3 -c "import json; p='${WORK_DIR}/summary.json'; open('${WORK_DIR}/summary.jsonl', 'w').write(json.dumps(json.load(open(p))) + '\n')" 2>/dev/null || true
  fi
fi

# Upload results to GCS if configured
if [ -n "${BENCHMARK_REPORT_BUCKET:-}" ]; then
  echo "=== Uploading artifacts to GCS ==="
  python3 -c "
import glob, os
from google.cloud import storage

bucket_name = os.environ['BENCHMARK_REPORT_BUCKET']
prefix = os.environ.get('BENCHMARK_REPORT_PREFIX', 'reports')
run_id = os.environ.get('BENCHMARK_RUN_ID', 'swebench')
folder = os.environ.get('BENCHMARK_REPORT_FOLDER', 'swebench')
work_dir = os.environ.get('WORK_DIR', '/work')

client = storage.Client()
bucket = client.bucket(bucket_name)
dest_prefix = f'{prefix}/{run_id}/{folder}'.strip('/')

for path in glob.glob(f'{work_dir}/*'):
    if os.path.isfile(path):
        name = os.path.basename(path)
        blob = bucket.blob(f'{dest_prefix}/{name}')
        blob.upload_from_filename(path)
        print(f'Uploaded {path} to gs://{bucket_name}/{dest_prefix}/{name}')
" || echo "Warning: GCS upload failed"
fi

echo "=== swebench-loader runner finished (exit status: ${RUN_STATUS}) ==="
exit "${RUN_STATUS}"
