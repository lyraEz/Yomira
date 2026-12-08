"""How fast a GPU runs a piece, with the production code (enhance.encode_chunk) on a test clip made on
the spot: Anime4K A+A (HQ) alone, and Anime4K + RIFE to 60 fps. `modal run modal_app.py::benchmark`
runs it on several GPU types at once and compares the pictures they make.

The clip is half moving test pattern and half a zooming fractal, with a scene cut between them:
RIFE's and Anime4K's work does not depend on what the picture shows, and the cut exercises the
scene-cut path.
"""

import os
import resource
import subprocess
import time
from fractions import Fraction

import enhance

CLIP_SIZE = (1920, 1080)
RATE = "24000/1001"


def make_clip(path, seconds):
    half = seconds / 2
    w, h = CLIP_SIZE
    graph = (
        f"testsrc2=size={w}x{h}:rate={RATE}:duration={half}[a];"
        f"mandelbrot=size=640x360:rate={RATE},trim=duration={half},setpts=PTS-STARTPTS,scale={w}:{h}[b];"
        "[a][b]concat=n=2:v=1,format=yuv420p[v]"
    )
    subprocess.run([
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-filter_complex", graph, "-map", "[v]",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", path,
    ], check=True)


def cpu_seconds():
    mine = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return mine.ru_utime + mine.ru_stime + children.ru_utime + children.ru_stime


def run(variants, seconds):
    import rife

    work = "/tmp/a4k-bench"
    os.makedirs(work, exist_ok=True)
    clip = os.path.join(work, "clip.mkv")
    started = time.time()
    make_clip(clip, seconds)
    info = enhance.probe_video(clip)
    enhance._machine = enhance.probe_machine()
    enhance.log(f"benchmark clip: {info['frames']} frames, made in {time.time() - started:.0f}s; machine {enhance._machine}")
    results = []
    for variant in variants:
        os.environ["A4K_RIFE_CHANNELS_LAST"] = "1" if variant.get("channelsLast") else "0"
        interpolate = bool(variant.get("interpolate"))
        ratio = enhance.interpolation_ratio(info["fps"], 60) if interpolate else Fraction(1)
        dst = os.path.join(work, f"{variant['name']}.mkv")
        task = {
            "src": clip, "dst": dst, "preset": "AA_HQ", "width": CLIP_SIZE[0], "height": CLIP_SIZE[1],
            "color": info["color"], "interpolate": interpolate, "rate": info["rate"], "ratio": str(ratio),
            "chunk": {"index": 0, "start": 0, "ss": None, "frames": info["frames"], "startPts": None, "duration": None},
        }
        cpu_before, wall_before = cpu_seconds(), time.time()
        try:
            piece = enhance.encode_chunk(task)
        except enhance.JobError as e:
            results.append({"name": variant["name"], "error": str(e)[:500]})
            continue
        wall = time.time() - wall_before
        cpu = cpu_seconds() - cpu_before
        with open(dst, "rb") as f:
            video = f.read()
        results.append({
            "name": variant["name"],
            "seconds": round(wall, 1),
            "sourceFrames": info["frames"],
            "frames": piece["frames"],
            "sourceFps": round(info["frames"] / wall, 2),
            "cpuCoresBusy": round(cpu / wall, 2),
            "rife": dict(rife.last_stats) if interpolate else None,
            "gpu": piece["gpu"],
            "video": video,
        })
        os.remove(dst)
    return results
