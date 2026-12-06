"""Modal deployment: `modal deploy modal_app.py` (the cloud-deploy GitHub workflow runs it).

- trigger: a small HTTPS endpoint the Worker calls with {"token": ..., "job": {...}} or
  {"token": ..., "probe": true}. The token is the TRIGGER_TOKEN of the "yomira-a4k" Modal secret.
- process: runs one episode on a CPU machine: fetches the source, splits it into pieces, has
  `piece` run Anime4K on them on several GPUs at once, joins the result and uploads it.
- piece: Anime4K on one piece, on one GPU (L4 by default).

Modal may stop a GPU machine at any time (preemption) and start the call again elsewhere; only that
piece is redone. The CPU machine is non-preemptible, so the episode itself never starts over.
"""

import hmac
import os
import threading
import time

import modal

GPU = os.environ.get("A4K_GPU", "L4")
MAX_GPUS = int(os.environ.get("A4K_MAX_GPUS", "8"))
SHARED = "/shared"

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
# Source and pieces of the episodes in progress; each job removes its own folder when it ends.
volume = modal.Volume.from_name("yomira-a4k-work", create_if_missing=True, version=2)
# Frames done per piece, so the CPU machine can report the episode's progress.
frames_done = modal.Dict.from_name("yomira-a4k-progress", create_if_missing=True)


@app.function(image=gpu_image, gpu=GPU, cpu=4.0, memory=8192, timeout=3600, max_containers=MAX_GPUS,
              volumes={SHARED: volume}, retries=modal.Retries(max_retries=2, initial_delay=5.0))
def piece(task: dict) -> dict:
    import enhance

    volume.reload()
    key = task["progressKey"]
    final = task["dst"]
    task = {**task, "dst": "/tmp/" + os.path.basename(final)}
    last = [0.0]

    def on_frames(frames):
        if time.time() - last[0] >= 5:
            last[0] = time.time()
            frames_done.put(key, frames)

    try:
        result = enhance.encode_chunk(task, on_frames)
    except enhance.JobError as e:
        # Wrong input or no usable GPU: trying again would fail the same way.
        return {"ok": False, "error": str(e)}
    frames_done.put(key, result["frames"])
    copying = time.time()
    _copy(task["dst"], final)
    volume.commit()
    enhance.log(f"piece saved in {time.time() - copying:.0f}s")
    return {"ok": True, **result}


def _copy(src, dst):
    import shutil

    shutil.copyfile(src, dst + ".part")
    os.replace(dst + ".part", dst)
    os.remove(src)


@app.function(image=gpu_image, cpu=2.0, memory=4096, timeout=4 * 3600, nonpreemptible=True,
              volumes={SHARED: volume})
def process(job: dict) -> dict:
    import enhance

    prefix = f"{job['id']}:{job.get('attempt', 1)}"

    def run_chunks(tasks, progress):
        volume.commit()  # the source, for the GPUs
        for task in tasks:
            task["progressKey"] = f"{prefix}:{task['chunk']['index']}"
            frames_done.put(task["progressKey"], 0)
        results = []
        runner = threading.Thread(
            target=lambda: results.extend(piece.map(tasks, return_exceptions=True)),
            daemon=True,
        )
        runner.start()
        while runner.is_alive():
            runner.join(10)
            for task in tasks:
                progress(task["chunk"]["index"], frames_done.get(task["progressKey"], 0))
        for task in tasks:
            frames_done.pop(task["progressKey"], None)
        for result in results:
            if isinstance(result, BaseException):
                raise enhance.JobError(f"a GPU failed: {result!r}"[:900])
            if not result.get("ok"):
                raise enhance.JobError(result.get("error", "a piece failed"))
        volume.reload()  # the pieces, from the GPUs
        return sorted(results, key=lambda r: r["index"])

    clean_old_folders()
    try:
        return enhance.run_job(job, run_chunks=run_chunks, shared_dir=SHARED, max_chunks=MAX_GPUS)
    finally:
        volume.commit()


def clean_old_folders():
    """Folders left by a job whose machine was stopped; a day is longer than any job."""
    import shutil

    for name in os.listdir(SHARED):
        path = os.path.join(SHARED, name)
        if time.time() - os.path.getmtime(path) > 24 * 3600:
            shutil.rmtree(path, ignore_errors=True)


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
