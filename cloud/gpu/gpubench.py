"""How fast a GPU runs a piece, with the production code (enhance.encode_chunk), and whether its
pictures match another GPU's. `modal run modal_app.py::benchmark` runs it on several GPU types at
once on a test clip made on the spot; `modal run modal_app.py::verify` runs smoother motion on a
piece of a real episode, without encoding loss, and compares the frames.

The test clip is half moving test pattern and half a zooming fractal, with a scene cut between them:
RIFE's and Anime4K's work does not depend on what the picture shows, and the cut exercises the
scene-cut path.
"""

import math
import os
import resource
import shutil
import subprocess
import time
from fractions import Fraction

import enhance

CLIP_SIZE = (1920, 1080)
RATE = "24000/1001"
# What the pipeline hands NVENC, kept exactly: two runs differ only where the GPUs did.
LOSSLESS = ["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", "yuv420p"]
# A pixel channel off by more than this (out of 255) is a difference one could see.
VISIBLE = 24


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


def cut_clip(path, url, start, seconds):
    """`seconds` of the source's picture from `start`, copied without loss into a clip that starts
    on a whole frame, so every machine gets the same frames."""
    subprocess.run([
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", "-ss", str(start), "-i", url, "-t", str(seconds),
        "-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", path,
    ], check=True)


def picture_hash(path):
    """MD5 of the decoded frames: the same for two clips that show the same pictures."""
    done = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0",
                           "-f", "hash", "-hash", "md5", "-"], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def cpu_seconds():
    mine = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return mine.ru_utime + mine.ru_stime + children.ru_utime + children.ru_stime


def run(variants, seconds, source=None, start=0, max_height=1080, keep=None):
    """Runs each variant on the clip (a test clip, or `seconds` of `source` from `start`). With
    `keep`, the results are copied into that folder instead of returned."""
    import rife

    work = "/tmp/a4k-bench"
    os.makedirs(work, exist_ok=True)
    clip = os.path.join(work, "clip.mkv")
    started = time.time()
    if source:
        cut_clip(clip, source, start, seconds)
    else:
        make_clip(clip, seconds)
    info = enhance.probe_video(clip)
    # Counted, not estimated from the duration: a piece must give exactly the frames expected.
    frames = enhance.count_frames(clip) or info["frames"]
    width, height = enhance.target_size(info["width"], info["height"], max_height) if source else CLIP_SIZE
    clip_hash = picture_hash(clip)
    enhance._machine = enhance.probe_machine()
    enhance.log(f"benchmark clip: {frames} frames of {info['width']}x{info['height']} ({clip_hash}), "
                f"made in {time.time() - started:.0f}s; out {width}x{height}; machine {enhance._machine}")
    results = []
    production_encoder = enhance.encoder_args
    for variant in variants:
        os.environ["A4K_RIFE_CHANNELS_LAST"] = "1" if variant.get("channelsLast") else "0"
        interpolate = bool(variant.get("interpolate"))
        ratio = enhance.interpolation_ratio(info["fps"], 60) if interpolate else Fraction(1)
        dst = os.path.join(work, f"{variant['name']}.mkv")
        task = {
            "src": clip, "dst": dst, "preset": "AA_HQ", "width": width, "height": height,
            "color": info["color"], "interpolate": interpolate, "rate": info["rate"], "ratio": str(ratio),
            "chunk": {"index": 0, "start": 0, "ss": None, "frames": frames, "startPts": None, "duration": None},
        }
        if variant.get("lossless"):
            enhance.encoder_args = lambda use_nvenc: list(LOSSLESS)
        cpu_before, wall_before = cpu_seconds(), time.time()
        try:
            piece = enhance.encode_chunk(task)
        except enhance.JobError as e:
            results.append({"name": variant["name"], "error": str(e)[:500]})
            continue
        finally:
            enhance.encoder_args = production_encoder
        wall = time.time() - wall_before
        cpu = cpu_seconds() - cpu_before
        result = {
            "name": variant["name"],
            "seconds": round(wall, 1),
            "clip": clip_hash,
            "size": f"{width}x{height}",
            "ratio": str(ratio),
            "sourceFrames": frames,
            "frames": piece["frames"],
            "sourceFps": round(frames / wall, 2),
            "cpuCoresBusy": round(cpu / wall, 2),
            "rife": dict(rife.last_stats) if interpolate else None,
            "gpu": piece["gpu"],
        }
        if keep:
            os.makedirs(keep, exist_ok=True)
            result["file"] = os.path.join(keep, f"{variant['name']}.mkv")
            shutil.copyfile(dst, result["file"])
        else:
            with open(dst, "rb") as f:
                result["video"] = f.read()
        os.remove(dst)
        results.append(result)
    return results


def _frames(path, width, height):
    """The frames of a video as RGB arrays, one after another."""
    import numpy as np

    size = width * height * 3
    reader = subprocess.Popen(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0",
                               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE)
    try:
        while True:
            data = reader.stdout.read(size)
            if len(data) < size:
                return
            yield np.frombuffer(data, np.uint8).reshape(height, width, 3)
    finally:
        reader.stdout.close()
        reader.kill()
        reader.wait()


def _png(image):
    height, width, _ = image.shape
    return subprocess.run([
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-i", "-", "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "-",
    ], input=image.tobytes(), capture_output=True, check=True).stdout


def _closeup(a, b, side=360):
    """The square of `side` pixels where the two frames differ most: a, b and their difference
    four times brighter, side by side, as a PNG."""
    import numpy as np

    height, width, _ = a.shape
    error = np.square(a.astype(np.float32) - b.astype(np.float32)).mean(axis=2)
    rows, cols = height // side, width // side
    blocks = error[:rows * side, :cols * side].reshape(rows, side, cols, side).mean(axis=(1, 3))
    row, col = np.unravel_index(int(np.argmax(blocks)), blocks.shape)
    y, x = row * side, col * side
    crop_a, crop_b = a[y:y + side, x:x + side], b[y:y + side, x:x + side]
    difference = np.clip(np.abs(crop_a.astype(np.int16) - crop_b.astype(np.int16)) * 4, 0, 255).astype(np.uint8)
    gap = np.full((side, 8, 3), 255, np.uint8)
    return {"x": int(x), "y": int(y), "png": _png(np.concatenate([crop_a, gap, crop_b, gap, difference], axis=1))}


def compare(a, b, ratio):
    """Frame by frame, how far b is from a: PSNR (dB, inf when identical) and pixels off by more
    than VISIBLE, apart for the source's own frames and the frames RIFE made. Close-ups of the
    frames that differ most."""
    import numpy as np

    info = enhance.probe_video(a)
    width, height = info["width"], info["height"]
    ratio = Fraction(ratio)
    frames = []
    worst = {}
    for index, (x, y) in enumerate(zip(_frames(a, width, height), _frames(b, width, height))):
        difference = np.abs(x.astype(np.int16) - y.astype(np.int16))
        mse = float(np.mean(np.square(difference, dtype=np.float32)))
        value = math.inf if mse == 0 else 10 * math.log10(255 ** 2 / mse)
        visible = int(np.count_nonzero(difference.max(axis=2) > VISIBLE))
        made = (index * ratio.denominator) % ratio.numerator != 0
        frames.append({"psnr": value, "visible": visible, "made": made, "max": int(difference.max())})
        # The frames to show close up: the lowest PSNR, and the most pixels one could see.
        candidates = []
        if not math.isinf(value):
            candidates.append(("lowestPsnr", -value))
        if visible:
            candidates.append(("mostVisible", visible))
        for key, score in candidates:
            if key not in worst or score > worst[key][0]:
                worst[key] = (score, index, x.copy(), y.copy())

    def summary(group):
        if not group:
            return None
        finite = [f["psnr"] for f in group if not math.isinf(f["psnr"])]
        return {
            "frames": len(group),
            "identical": sum(1 for f in group if math.isinf(f["psnr"])),
            "averagePsnr": round(sum(finite) / len(finite), 2) if finite else "inf",
            "lowestPsnr": round(min(finite), 2) if finite else "inf",
            "below45dB": sum(1 for v in finite if v < 45),
            "below40dB": sum(1 for v in finite if v < 40),
            "framesWithVisiblePixels": sum(1 for f in group if f["visible"]),
            "mostVisiblePixels": max(f["visible"] for f in group),
            "largestChannelDifference": max(f["max"] for f in group),
        }

    pixels = width * height
    report = {
        "a": os.path.basename(os.path.dirname(a)), "b": os.path.basename(os.path.dirname(b)),
        "framesA": enhance.count_frames(a), "framesB": enhance.count_frames(b), "pixelsPerFrame": pixels,
        "all": summary(frames),
        "sourceFrames": summary([f for f in frames if not f["made"]]),
        "madeByRife": summary([f for f in frames if f["made"]]),
        "closeups": {},
    }
    for key, (_, index, x, y) in worst.items():
        report["closeups"][key] = {"frame": index, "madeByRife": frames[index]["made"],
                                   "psnr": round(frames[index]["psnr"], 2), "visiblePixels": frames[index]["visible"],
                                   **_closeup(x, y)}
    return report
