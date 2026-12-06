"""End-to-end check of the API as the app uses it, against `wrangler dev` (see run_local.sh).

    python3 e2e_local.py http://127.0.0.1:8787 <api key> <video file>
"""

import hashlib
import json
import os
import subprocess
import sys
import time

import requests

base, key, video = sys.argv[1], sys.argv[2], sys.argv[3]
auth = {"Authorization": f"Bearer {key}"}


def check(condition, message):
    print(("ok   " if condition else "FAIL ") + message)
    if not condition:
        sys.exit(1)


r = requests.post(f"{base}/v1/jobs", json={}, headers={"Authorization": "Bearer wrong-key-wrong-key"})
check(r.status_code == 401, "a wrong key is refused")

sha = hashlib.sha256(open(video, "rb").read()).hexdigest()
size = os.path.getsize(video)
body = {"preset": "AA_HQ", "maxHeight": 1440, "title": "Test · Episode 1",
        "source": {"type": "upload", "sha256": sha, "size": size, "ext": "mkv"}}
job = requests.post(f"{base}/v1/jobs", json=body, headers=auth).json()
check(job["status"] == "awaiting_upload" and job.get("uploadUrl"), f"new job waits for the upload ({job['id']})")

r = requests.post(f"{base}/v1/jobs/{job['id']}/uploaded", headers=auth)
check(r.status_code == 409, "'uploaded' before the upload is refused")

with open(video, "rb") as f:
    r = requests.put(job["uploadUrl"], data=f, headers={"Content-Length": str(size)})
check(r.ok, "the phone uploads straight to R2 with the presigned link")

job = requests.post(f"{base}/v1/jobs/{job['id']}/uploaded", headers=auth).json()
check(job["status"] in ("queued", "processing"), f"after the upload the job starts ({job['status']})")

again = requests.post(f"{base}/v1/jobs", json=body, headers=auth).json()
check(again["id"] == job["id"] and again["status"] == "processing", "asking again joins the running job")

seen = set()
deadline = time.time() + 1800
while time.time() < deadline:
    job = requests.get(f"{base}/v1/jobs/{job['id']}", headers=auth).json()
    seen.add(job.get("stage"))
    if job["status"] in ("done", "failed"):
        break
    print(f"     {job['status']} {job.get('stage')} {job['progress']:.0%} eta={job.get('etaSeconds')} fps={job.get('fps')}")
    time.sleep(5)
check(job["status"] == "done", f"the job finishes: {job.get('error') or 'done'}")
check("processing" in seen, f"progress was reported (stages seen: {sorted(s for s in seen if s)})")
check(job["width"] == 2560 and job["height"] == 1440 and job["size"] > 0, f"result is {job['width']}x{job['height']}, {job['size']} bytes")

out = os.path.join(os.path.dirname(os.path.abspath(video)), "e2e_result.mkv")
with requests.get(job["downloadUrl"], stream=True) as r, open(out, "wb") as f:
    for chunk in r.iter_content(1 << 20):
        f.write(chunk)
streams = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", out],
                                    capture_output=True, text=True).stdout)["streams"]
kinds = sorted(s["codec_type"] for s in streams)
check(os.path.getsize(out) == job["size"] and kinds == ["audio", "subtitle", "video"],
      f"download link works; streams kept: {kinds}")

t = time.time()
cached = requests.post(f"{base}/v1/jobs", json=body, headers=auth).json()
check(cached["status"] == "done" and cached.get("downloadUrl"), f"the same episode again is instant ({time.time() - t:.2f}s, no GPU)")

health = requests.get(f"{base}/v1/health", headers=auth).json()
check(health["jobs"].get("done") == 1, f"health: {health}")
print("all checks passed")
