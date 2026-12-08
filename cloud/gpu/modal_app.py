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
# Smoother motion's pieces may run on another GPU type than plain Anime4K: RIFE gains more from a
# bigger GPU. The same type when not set.
SMOOTH_GPU = os.environ.get("A4K_SMOOTH_GPU") or GPU
# The Starter plan runs at most 10 GPUs at once.
MAX_GPUS = int(os.environ.get("A4K_MAX_GPUS", "10"))
# Seconds a container stays up with nothing to do, billed: every piece is one call, so none comes next.
IDLE_S = 2
SHARED = "/shared"
# Modal's prices per second (modal.com/pricing): the monthly limit's weights and the benchmark's costs.
GPU_PRICES = {"T4": 0.000150, "L4": 0.000206, "A10": 0.000275, "L40S": 0.000553}
CPU_PRICE = 0.0000131  # per physical core
MEMORY_PRICE = 0.00000222  # per GiB
# What every GPU machine gets besides its GPU.
PIECE_CPU = 4.0
PIECE_MEMORY_GIB = 8


def piece_price(gpu):
    """Dollars per second of a GPU machine: its GPU, CPU and memory."""
    return GPU_PRICES.get(gpu, GPU_PRICES["L4"]) + PIECE_CPU * CPU_PRICE + PIECE_MEMORY_GIB * MEMORY_PRICE


def gpu_type(name):
    """The price list's name of the GPU a machine reports ("NVIDIA L40S, 620.70.06, 46068 MiB" ->
    "L40S"), or None. Read from the machine because A4K_GPU and A4K_SMOOTH_GPU are only set where
    the app is deployed, not in its containers. Modal's A10 reports itself as an A10G."""
    import re

    for gpu in sorted(GPU_PRICES, key=len, reverse=True):
        if re.search(rf"\b{gpu}G?\b", name or ""):
            return gpu
    return None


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
bench_image = rife_image.add_local_python_source("gpubench")

app = modal.App("yomira-a4k")
secret = modal.Secret.from_name("yomira-a4k")
# Source and pieces of the episodes in progress; each job removes its own folder when it ends.
volume = modal.Volume.from_name("yomira-a4k-work", create_if_missing=True, version=2)
# Frames done per piece, so the CPU machine can report the episode's progress.
frames_done = modal.Dict.from_name("yomira-a4k-progress", create_if_missing=True)


PIECE_OPTIONS = dict(gpu=GPU, cpu=PIECE_CPU, memory=PIECE_MEMORY_GIB * 1024, timeout=3600, max_containers=MAX_GPUS, scaledown_window=IDLE_S,
                     volumes={SHARED: volume}, retries=modal.Retries(max_retries=2, initial_delay=5.0))


@app.function(image=gpu_image, **PIECE_OPTIONS)
def piece(task: dict) -> dict:
    return run_piece(task, GPU)


@app.function(image=rife_image, **{**PIECE_OPTIONS, "gpu": SMOOTH_GPU})
def smooth_piece(task: dict) -> dict:
    return run_piece(task, SMOOTH_GPU)


def run_piece(task, gpu=GPU):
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
    # The monthly limit counts GPU time at the price of an L4 machine: a second of a dearer one counts
    # for more (an L40S's for 2.26).
    ran_on = gpu_type(result.get("gpu")) or gpu
    result["costSeconds"] = round(result["seconds"] * piece_price(ran_on) / piece_price("L4"), 1)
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


@app.function(image=bench_image, gpu=GPU, cpu=4.0, memory=8192, timeout=1800, scaledown_window=IDLE_S,
              volumes={SHARED: volume})
def bench(variants: list, seconds: int, source: str = "", start: float = 0, max_height: int = 1080,
          keep: str = "") -> list:
    import gpubench

    try:
        return gpubench.run(variants, seconds, source or None, start, max_height, keep or None)
    finally:
        if keep:
            volume.commit()


@app.function(image=bench_image, cpu=4.0, memory=8192, timeout=1800, scaledown_window=IDLE_S,
              volumes={SHARED: volume})
def bench_compare(folder: str, pairs: list, ratio: str) -> list:
    """Compares the pairs of results `verify` left in `folder`, then removes the folder."""
    import shutil

    import gpubench

    volume.reload()
    try:
        return [gpubench.compare(a, b, ratio) for a, b in pairs]
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        volume.commit()


BENCH_VARIANTS = [
    {"name": "anime4k"},
    {"name": "rife", "interpolate": True},
    {"name": "rife-channels-last", "interpolate": True, "channelsLast": True},
]


@app.local_entrypoint()
def benchmark(gpus: str = "L4,L40S", seconds: int = 30, out: str = "/tmp/a4k-bench"):
    """`modal run modal_app.py::benchmark`: one piece of a test clip on each GPU type at once, then
    how fast each was, what it would cost per episode, and how close the pictures are (PSNR against
    the first GPU's)."""
    import json
    import shutil
    import subprocess

    names = [g.strip() for g in gpus.split(",") if g.strip()]
    calls = {gpu: bench.with_options(gpu=gpu).spawn(BENCH_VARIANTS, seconds) for gpu in names}
    os.makedirs(out, exist_ok=True)
    report = {}
    for gpu, call in calls.items():
        try:
            results = call.get()
        except Exception as e:  # noqa: BLE001 - one GPU failing still reports the others
            report[gpu] = {"error": repr(e)[:500]}
            continue
        for result in results:
            video = result.pop("video", None)
            if video:
                result["file"] = os.path.join(out, f"{gpu}-{result['name']}.mkv")
                with open(result["file"], "wb") as f:
                    f.write(video)
        report[gpu] = results

    # An episode of 24 minutes in pieces of 2: the GPU time of one piece, times twelve.
    for gpu, results in report.items():
        if isinstance(results, dict):
            continue
        per_second = piece_price(gpu)
        for result in results:
            if "seconds" in result:
                episode_seconds = result["seconds"] / seconds * 24 * 60
                result["gpuMinutesPerEpisode"] = round(episode_seconds / 60, 1)
                result["dollarsPerEpisode"] = round(episode_seconds * per_second, 3)

    if shutil.which("ffmpeg") and names:
        reference = names[0]
        for gpu, results in report.items():
            if isinstance(results, dict):
                continue
            for result in results:
                base = os.path.join(out, f"{reference}-{result['name'].replace('-channels-last', '')}.mkv")
                if "file" not in result or not os.path.exists(base) or base == result["file"]:
                    continue
                result["psnrAgainst"] = os.path.basename(base)
                result["psnr"] = psnr(base, result["file"], subprocess)
    print("BENCHMARK " + json.dumps(report, indent=2))


@app.local_entrypoint()
def verify(source: str, start: float = 600, seconds: int = 15, gpus: str = "L4,L40S", max_height: int = 1080,
           out: str = "/tmp/a4k-verify"):
    """`modal run modal_app.py::verify --source <upload in yomira-raw, or a link to a video>`:
    smoother motion on `seconds` of a real episode, from `start`, on each GPU type, kept without
    encoding loss, then compared frame by frame: the first GPU twice (how much two runs on the same
    type differ) and each other type against its first run. An upload's name needs
    CLOUDFLARE_ACCOUNT_ID, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY to read it. Writes the report
    and close-ups of the frames that differ most to `out`."""
    import json

    names = [g.strip() for g in gpus.split(",") if g.strip()]
    reference = names[0]
    url = source if source.startswith("https://") else _presign("yomira-raw", source)
    folder = f"{SHARED}/bench-{int(time.time())}"
    runs = {f"{reference}-1": reference, f"{reference}-2": reference, **{f"{g}-1": g for g in names[1:]}}
    variants = [{"name": "rife", "interpolate": True, "lossless": True}]
    calls = {label: bench.with_options(gpu=gpu).spawn(variants, seconds, url, start, max_height, f"{folder}/{label}")
             for label, gpu in runs.items()}
    report = {"runs": {}, "comparisons": []}
    for label, call in calls.items():
        try:
            report["runs"][label] = call.get()[0]
        except Exception as e:  # noqa: BLE001 - one GPU failing still compares the others
            report["runs"][label] = {"error": repr(e)[:500]}
    done = {label: r for label, r in report["runs"].items() if "file" in r}
    clips = {r["clip"] for r in done.values()}
    first = f"{reference}-1"
    pairs = [(done[first]["file"], done[label]["file"]) for label in done if label != first] if first in done else []
    if len(clips) > 1:
        report["error"] = "the machines did not cut the same clip; nothing to compare"
        pairs = []
    ratio = next(iter(done.values()))["ratio"] if done else "1"
    report["comparisons"] = bench_compare.remote(folder, pairs, ratio)
    os.makedirs(out, exist_ok=True)
    for comparison in report["comparisons"]:
        for key, closeup in comparison["closeups"].items():
            path = os.path.join(out, f"{comparison['a']}-vs-{comparison['b']}-{key}.png")
            with open(path, "wb") as f:
                f.write(closeup.pop("png"))
            closeup["file"] = os.path.basename(path)
    text = json.dumps(report, indent=2)
    with open(os.path.join(out, "report.json"), "w") as f:
        f.write(text)
    print("VERIFY " + text)


def _presign(bucket, key, seconds=3600):
    """A read-only URL to one R2 object, valid for an hour."""
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3", endpoint_url=f"https://{os.environ['CLOUDFLARE_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto", config=Config(signature_version="s3v4"),
    )
    return client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=seconds)


def psnr(a, b, subprocess):
    """Average and lowest per-frame PSNR of b against a (dB; identical pictures: inf), and whether
    both have the same number of frames."""
    import math
    import re

    log = a + ".psnr.log"
    done = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", a, "-i", b, "-lavfi",
                           f"[0:v][1:v]psnr=stats_file={log}", "-f", "null", "-"], capture_output=True, text=True)
    if done.returncode != 0:
        return {"error": done.stderr[-300:]}
    values = []
    with open(log) as f:
        for line in f:
            found = re.search(r"psnr_avg:(\S+)", line)
            if found:
                values.append(float("inf") if found.group(1) == "inf" else float(found.group(1)))
    os.remove(log)
    count = lambda path: subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                                         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path],
                                        capture_output=True, text=True).stdout.strip()
    finite = [v for v in values if not math.isinf(v)]
    return {
        "frames": len(values),
        "sameFrameCount": count(a) == count(b),
        "average": round(sum(finite) / len(finite), 2) if finite else "inf",
        "lowest": round(min(values), 2) if values else None,
        "framesBelow40dB": sum(1 for v in values if v < 40),
    }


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
