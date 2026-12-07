"""Modal deployment: `modal deploy modal_app.py` (the cloud-deploy GitHub workflow runs it).

- trigger: a small HTTPS endpoint the Worker calls with {"token": ..., "job": {...}} or
  {"token": ..., "probe": true}. The token is the TRIGGER_TOKEN of the "yomira-a4k" Modal secret.
- process: runs one episode on a CPU machine: fetches the source, splits it into pieces, has
  `piece` run Anime4K on them on several GPUs at once, joins the result and uploads it.
- piece: Anime4K on one piece, on one GPU (L4 by default).
- smooth_piece: the same plus RIFE frame interpolation (2x, or to 60 fps), for jobs with "interpolate"; its
  image adds PyTorch and the RIFE weights, so plain jobs keep the smaller image.

Modal may stop a GPU machine at any time (preemption) and start the call again elsewhere; only that
piece is redone. The CPU machine is non-preemptible, so the episode itself never starts over.
"""

import hmac
import os
import threading
import time

import modal

GPU = os.environ.get("A4K_GPU", "L4")
# The Starter plan runs at most 10 GPUs at once.
MAX_GPUS = int(os.environ.get("A4K_MAX_GPUS", "10"))
# Seconds a container stays up with nothing to do, billed: every piece is one call, so none comes next.
IDLE_S = 2
SHARED = "/shared"
# Frame rate of smoother motion for jobs that do not say (the Worker's SMOOTH_FPS sends it): one
# frame per refresh of a 60 Hz screen. Empty for twice the source rate.
SMOOTH_FPS = os.environ.get("A4K_SMOOTH_FPS", "60")

gpu_image = (
    modal.Image.from_dockerfile("Dockerfile", add_python="3.12")
    .pip_install("requests==2.32.3")
    .env({"NVIDIA_DRIVER_CAPABILITIES": "all", "A4K_SMOOTH_FPS": SMOOTH_FPS})
    .add_local_python_source("enhance")
    .add_local_dir("shaders", "/root/shaders")
)
# Practical-RIFE v4.25 weights (MIT), pinned to one revision of a mirror and checked by SHA-256.
RIFE_WEIGHTS_URL = ("https://huggingface.co/MonsterMMORPG/Practical-RIFE/resolve/"
                    "4bbe4c19fb5363333cca83b6e82bb65ee02d741b/train_log/flownet.pkl")
RIFE_WEIGHTS_SHA256 = "6615790efd627772917205db291f51cd392528a157ecbb2ecaeec3bff8eb6de2"
rife_image = (
    modal.Image.from_dockerfile("Dockerfile", add_python="3.12")
    .pip_install("requests==2.32.3", "torch==2.5.1", "numpy==2.1.3")
    .run_commands(
        "mkdir -p /opt/rife && python -c \"import urllib.request; "
        f"urllib.request.urlretrieve('{RIFE_WEIGHTS_URL}', '/opt/rife/flownet.pkl')\" "
        f"&& echo '{RIFE_WEIGHTS_SHA256}  /opt/rife/flownet.pkl' | sha256sum -c -"
    )
    .env({"NVIDIA_DRIVER_CAPABILITIES": "all"})
    .add_local_python_source("enhance", "rife")
    .add_local_dir("shaders", "/root/shaders")
)
web_image = modal.Image.debian_slim(python_version="3.12").pip_install("fastapi[standard]==0.115.6")

app = modal.App("yomira-a4k")
secret = modal.Secret.from_name("yomira-a4k")
# Source and pieces of the episodes in progress; each job removes its own folder when it ends.
volume = modal.Volume.from_name("yomira-a4k-work", create_if_missing=True, version=2)
# Frames done per piece, so the CPU machine can report the episode's progress.
frames_done = modal.Dict.from_name("yomira-a4k-progress", create_if_missing=True)


PIECE_OPTIONS = dict(gpu=GPU, cpu=4.0, memory=8192, timeout=3600, max_containers=MAX_GPUS, scaledown_window=IDLE_S,
                     volumes={SHARED: volume}, retries=modal.Retries(max_retries=2, initial_delay=5.0))


@app.function(image=gpu_image, **PIECE_OPTIONS)
def piece(task: dict) -> dict:
    return run_piece(task)


@app.function(image=rife_image, **PIECE_OPTIONS)
def smooth_piece(task: dict) -> dict:
    return run_piece(task)


def run_piece(task):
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
              scaledown_window=IDLE_S, volumes={SHARED: volume})
def process(job: dict) -> dict:
    import enhance

    prefix = f"{job['id']}:{job.get('attempt', 1)}"

    def run_chunks(tasks, progress):
        volume.commit()  # the source, for the GPUs
        runner_fn = smooth_piece if job.get("interpolate") else piece
        for task in tasks:
            task["progressKey"] = f"{prefix}:{task['chunk']['index']}"
            frames_done.put(task["progressKey"], 0)
        results = []
        runner = threading.Thread(
            target=lambda: results.extend(runner_fn.map(tasks, return_exceptions=True)),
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


@app.function(image=gpu_image, gpu=GPU, timeout=600, scaledown_window=IDLE_S)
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
