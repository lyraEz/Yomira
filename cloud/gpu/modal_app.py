"""Modal deployment: `modal deploy modal_app.py` (the cloud-deploy GitHub workflow runs it).

Two functions:
- process: the GPU job (L4 by default), started in the background by `trigger`.
- trigger: a small HTTPS endpoint the Worker calls with {"token": ..., "job": {...}} or
  {"token": ..., "probe": true}. The token is the TRIGGER_TOKEN of the "yomira-a4k" Modal secret.
"""

import hmac
import os

import modal

GPU = os.environ.get("A4K_GPU", "L4")

gpu_image = (
    modal.Image.from_dockerfile("Dockerfile", add_python="3.12")
    .pip_install("requests==2.32.3")
    .env({"NVIDIA_DRIVER_CAPABILITIES": "all"})
    .add_local_python_source("enhance")
    .add_local_dir("shaders", "/root/shaders")
)
web_image = modal.Image.debian_slim(python_version="3.12").pip_install("fastapi[standard]==0.115.6")

app = modal.App("yomira-a4k")
secret = modal.Secret.from_name("yomira-a4k")


@app.function(image=gpu_image, gpu=GPU, cpu=4.0, memory=8192, timeout=4 * 3600, max_containers=2, retries=0)
def process(job: dict) -> dict:
    import enhance

    return enhance.run_job(job)


@app.function(image=gpu_image, gpu=GPU, timeout=600)
def probe() -> dict:
    import enhance

    return enhance.probe_machine()


@app.function(image=web_image, secrets=[secret])
@modal.fastapi_endpoint(method="POST")
def trigger(body: dict) -> dict:
    expected = os.environ.get("TRIGGER_TOKEN", "")
    if not expected or not hmac.compare_digest(str(body.get("token", "")), expected):
        return {"ok": False, "error": "unauthorized"}
    if body.get("probe"):
        return {"ok": True, "probe": probe.remote()}
    call = process.spawn(body["job"])
    return {"ok": True, "callId": call.object_id}
