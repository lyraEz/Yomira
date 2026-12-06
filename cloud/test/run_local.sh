#!/usr/bin/env bash
# Runs the whole pipeline on one machine: an S3 stand-in for R2 (moto), the Worker (wrangler dev with
# a local D1), the GPU script on software Vulkan, and e2e_local.py playing the app.
#   VK_ICD_FILENAMES=<lavapipe json> ./run_local.sh <python with moto[server], requests> <video.mkv>
set -euo pipefail
if curl -s -o /dev/null http://127.0.0.1:8787/; then echo "port 8787 is busy (an old wrangler dev?)"; exit 1; fi
here="$(cd "$(dirname "$0")" && pwd)"
py="$1"; video="$2"
key="local-test-key-0123456789"
export TRIGGER_TOKEN="local-trigger-token" A4K_ALLOW_SOFTWARE=1 A4K_X265_PRESET=ultrafast

"$(dirname "$py")/moto_server" -p 5055 >/tmp/a4k-moto.log 2>&1 & moto=$!
"$py" "$here/local_gpu.py" >/tmp/a4k-gpu.log 2>&1 & gpu=$!
# wrangler leaves workerd running when only its npx wrapper is killed: stop the whole group.
trap 'kill $moto $gpu 2>/dev/null; [ -n "${dev:-}" ] && kill -- -"$dev" 2>/dev/null; true' EXIT
sleep 2
curl -sf -X PUT http://127.0.0.1:5055/yomira-raw >/dev/null
curl -sf -X PUT http://127.0.0.1:5055/yomira-a4k >/dev/null

cd "$here/../worker"
cat > .dev.vars <<VARS
API_KEYS=$key
R2_ACCOUNT_ID=local
R2_ACCESS_KEY_ID=test
R2_SECRET_ACCESS_KEY=test
R2_ENDPOINT=http://127.0.0.1:5055
CALLBACK_SECRET=local-callback-secret
GPU_TRIGGER_URL=http://127.0.0.1:8790/
TRIGGER_TOKEN=$TRIGGER_TOKEN
PUBLIC_URL=http://127.0.0.1:8787
VARS
rm -rf .wrangler/state
npx wrangler d1 execute yomira-a4k --local --file schema.sql >/dev/null
setsid npx wrangler dev --local --port 8787 >/tmp/a4k-worker.log 2>&1 & dev=$!
for _ in $(seq 60); do curl -sf http://127.0.0.1:8787/ >/dev/null && break; sleep 1; done
"$py" "$here/e2e_local.py" http://127.0.0.1:8787 "$key" "$video"
