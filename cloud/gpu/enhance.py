"""Runs Anime4K v4 A+A (HQ) on one episode with ffmpeg's libplacebo filter on an NVIDIA GPU.

The job comes from the Worker (see ../worker): where to read the source, where to PUT the result
(presigned R2 URLs) and where to report progress. This file holds no Cloudflare credentials.

    python3 enhance.py probe          # checks Vulkan, libplacebo and NVENC on this machine
    python3 enhance.py run job.json   # processes one job (what Modal and RunPod call)
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from fractions import Fraction
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
SHADERS = {
    # bloc97/Anime4K mpv preset CTRL+4, "Mode A+A (HQ)": Clamp_Highlights, Restore_CNN_VL,
    # Upscale_CNN_x2_VL, Restore_CNN_M, AutoDownscalePre_x2, AutoDownscalePre_x4, Upscale_CNN_x2_M,
    # concatenated unchanged. Identical to Video2X's anime4k-v4-a+a.glsl.
    "AA_HQ": os.path.join(HERE, "shaders", "anime4k-v4-aa-hq.glsl"),
}
NVIDIA_ICD = "/etc/vulkan/icd.d/nvidia_icd.json"
NVIDIA_EGL_ICD = "/tmp/nvidia_egl_icd.json"
MAX_OUTPUT_BYTES = 4_900_000_000  # one presigned PUT to R2 takes at most 5 GB (without multipart)
PROGRESS_EVERY_S = 15


class JobError(Exception):
    """A failure worth showing to the user as is."""


def log(message):
    print(f"[a4k] {message}", flush=True)


def run(cmd, timeout=None, env=None):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: not installed")


# --- GPU checks -------------------------------------------------------------------------------

def vulkan_device(env=None):
    """Name of the Vulkan device ffmpeg picks, or None. Runs one real libplacebo frame."""
    result = run([
        "ffmpeg", "-hide_banner", "-v", "verbose", "-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk",
        "-f", "lavfi", "-i", "color=c=gray:s=64x64:d=0.1", "-frames:v", "1",
        "-vf", "format=yuv420p,hwupload,libplacebo=w=128:h=128:format=yuv420p,hwdownload,format=yuv420p",
        "-f", "null", "-",
    ], timeout=120, env=env)
    if result.returncode != 0:
        log("Vulkan check failed: " + " | ".join(result.stderr.strip().splitlines()[-4:]))
        return None
    found = re.search(r"Device \d+ selected: (.+?)(?: \(|$)", result.stderr, re.M)
    return found.group(1).strip() if found else "unknown Vulkan device"


def install_nvidia_icd():
    """Some containers get the NVIDIA driver libraries but not the Vulkan ICD file: add it."""
    if os.path.exists(NVIDIA_ICD):
        return False
    libs = run(["ldconfig", "-p"]).stdout
    if "libGLX_nvidia.so.0" not in libs:
        log("libGLX_nvidia.so.0 is not in the container: the provider did not mount the graphics driver")
        return False
    os.makedirs(os.path.dirname(NVIDIA_ICD), exist_ok=True)
    with open(NVIDIA_ICD, "w") as f:
        json.dump({"file_format_version": "1.0.0", "ICD": {"library_path": "libGLX_nvidia.so.0", "api_version": "1.3"}}, f)
    log("added the NVIDIA Vulkan ICD file")
    return True


def use_nvidia_egl_icd():
    """Points the Vulkan loader at NVIDIA's EGL library instead of the GLX one.

    Under gVisor (Modal) the GLX library loads but hands out no vkCreateInstance, so the loader finds
    no driver; the same driver reached through libEGL_nvidia works. Every later ffmpeg inherits it.
    """
    if "libEGL_nvidia.so.0" not in run(["ldconfig", "-p"]).stdout:
        return False
    with open(NVIDIA_EGL_ICD, "w") as f:
        json.dump({"file_format_version": "1.0.0", "ICD": {"library_path": "libEGL_nvidia.so.0", "api_version": "1.3"}}, f)
    os.environ["VK_DRIVER_FILES"] = NVIDIA_EGL_ICD
    os.environ["VK_ICD_FILENAMES"] = NVIDIA_EGL_ICD
    log("using the NVIDIA Vulkan driver through libEGL_nvidia")
    return True


def is_software(device):
    return device is None or "llvmpipe" in device.lower() or "lavapipe" in device.lower()


def gpu_name():
    result = run(["nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"])
    return result.stdout.strip() if result.returncode == 0 else None


def nvenc_works():
    """ffmpeg lists hevc_nvenc even when libnvidia-encode is missing: encode one frame to know."""
    result = run([
        "ffmpeg", "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "color=c=gray:s=256x256:d=0.1",
        "-frames:v", "1", "-c:v", "hevc_nvenc", "-f", "null", "-",
    ], timeout=60)
    return result.returncode == 0


def probe_machine():
    device = vulkan_device()
    if is_software(device) and install_nvidia_icd():
        device = vulkan_device()
    if is_software(device) and use_nvidia_egl_icd():
        device = vulkan_device()
    return {
        "gpu": gpu_name(),
        "vulkan": device,
        "vulkanIsGpu": not is_software(device),
        "nvenc": nvenc_works(),
        "ffmpeg": run(["ffmpeg", "-version"]).stdout.splitlines()[0],
    }


# --- Media ------------------------------------------------------------------------------------

def probe_video(path):
    result = run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", path], timeout=120)
    if result.returncode != 0:
        raise JobError("the source is not a readable video: " + result.stderr.strip()[-300:])
    info = json.loads(result.stdout)
    video = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if video is None:
        raise JobError("the source has no video stream")
    num, _, den = (video.get("avg_frame_rate") or video.get("r_frame_rate") or "24000/1001").partition("/")
    fps = float(num) / float(den or 1) if float(den or 1) else 23.976
    duration = float(video.get("duration") or info.get("format", {}).get("duration") or 0)
    frames = int(video.get("nb_frames") or 0) or int(round(duration * fps))
    audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)

    def start_of(stream):
        try:
            return float(stream["start_time"])
        except (KeyError, TypeError, ValueError):
            return None

    rate = video.get("avg_frame_rate") or video.get("r_frame_rate") or "24000/1001"
    if not re.match(r"^\d+/[1-9]\d*$", rate) or rate.startswith("0/"):
        rate = video.get("r_frame_rate") or "24000/1001"
    return {
        "rate": rate,
        "start": float(info.get("format", {}).get("start_time") or 0),
        "videoStart": start_of(video),
        "audioStart": start_of(audio) if audio else None,
        "width": int(video["width"]),
        "height": int(video["height"]),
        "fps": fps,
        "duration": duration,
        "frames": frames,
        "codec": video.get("codec_name"),
        "pix_fmt": video.get("pix_fmt"),
        "color": color_tags(video, int(video["width"]), int(video["height"])),
    }


def color_tags(video, width, height):
    """The source's colour tags; untagged video gets what players assume for its size, so the result
    (which is bigger, and would otherwise be guessed as HD) looks like the source."""
    def tag(key, fallback):
        value = video.get(key)
        return value if value and value not in ("unknown", "reserved", "unspecified") else fallback
    hd = width >= 1280 or height > 576
    matrix = tag("color_space", "bt709" if hd else "smpte170m")
    return {
        "colorspace": matrix,
        "color_primaries": tag("color_primaries", "bt709" if hd else "smpte170m"),
        "color_trc": tag("color_transfer", "bt709" if hd else "smpte170m"),
        "range": "pc" if video.get("color_range") == "pc" else "tv",
    }


def target_size(width, height, max_height):
    """Twice the source (720p -> 1440p, 1080p -> 2160p), never above max_height nor below the source."""
    out_h = max(height, min(height * 2, max_height))
    out_w = int(round(width * out_h / height / 2)) * 2
    return out_w, out_h - out_h % 2


def encoder_args(use_nvenc):
    cq = os.environ.get("A4K_CQ", "19")
    if use_nvenc:
        return [
            "-c:v", "hevc_nvenc", "-preset", "p6", "-tune", "hq", "-rc", "vbr", "-cq", cq, "-b:v", "0",
            "-maxrate", "40M", "-bufsize", "80M", "-spatial-aq", "1", "-rc-lookahead", "32", "-bf", "3",
            "-g", "240", "-profile:v", "main", "-pix_fmt", "yuv420p",
        ]
    # Without NVENC (local tests, or a host that lacks it): correct but many times slower.
    return ["-c:v", "libx265", "-preset", os.environ.get("A4K_X265_PRESET", "medium"), "-crf", "18",
            "-pix_fmt", "yuv420p", "-x265-params", "log-level=error"]


VULKAN_INPUT = ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
TITLE = "Anime4K v4 A+A (HQ)"


def anime4k_filter(shader, out_w, out_h, color):
    tags = ":".join(f"{k}={v}" for k, v in color.items())
    placebo = (
        f"libplacebo=w={out_w}:h={out_h}:custom_shader_path={shader}:"
        f"upscaler=ewa_lanczos:downscaler=ewa_lanczos:format=yuv420p:{tags}"
    )
    return f"setparams={tags},format=yuv420p,hwupload,{placebo},hwdownload,format=yuv420p"


def anime4k_args(shader, out_w, out_h, use_nvenc, color):
    """(arguments before the input, arguments for the picture) of one Anime4K encode."""
    return (
        VULKAN_INPUT,
        ["-vf", anime4k_filter(shader, out_w, out_h, color), *encoder_args(use_nvenc), "-metadata:s:v:0", f"title={TITLE}"],
    )


# swscale's names for the colour matrices ffprobe reports.
SWS_MATRIX = {"bt709": "bt709", "smpte170m": "smpte170m", "bt470bg": "bt601", "smpte240m": "smpte240m",
              "bt2020nc": "bt2020", "bt2020c": "bt2020", "fcc": "fcc"}


def scaled_rate(rate, ratio):
    num, _, den = rate.partition("/")
    scaled = Fraction(int(num), int(den or 1)) * Fraction(ratio)
    return f"{scaled.numerator}/{scaled.denominator}"


def interpolation_ratio(fps, target_fps=None):
    """How many output frames per source frame: 2 by default, or the simple ratio that takes the
    source to target_fps (23.976 fps to 60: 5/2, which gives 59.94 fps; 29.97: 2; 25: 12/5)."""
    if not target_fps or not fps:
        return Fraction(2)
    return max(Fraction(1), Fraction(target_fps / fps).limit_denominator(5))


def interpolated_commands(task, chunk, shader, use_nvenc):
    """(decoder, encoder): Anime4K frames out as RGB for RIFE, and RIFE's frames back into NVENC."""
    w, h, color = task["width"], task["height"], task["color"]
    ratio = Fraction(task.get("ratio", "2"))
    matrix = SWS_MATRIX.get(color["colorspace"], "bt709")
    source_chunk = dict(chunk)
    if chunk["frames"] and chunk["duration"] is not None:
        source_chunk["frames"] = chunk["frames"] + 1  # the next piece's first frame, to interpolate towards
    decoder = chunk_command(task["src"], "-", source_chunk, VULKAN_INPUT, [
        "-vf", f"{anime4k_filter(shader, w, h, color)},scale=in_color_matrix={matrix}:in_range={color['range']},format=rgb24",
        # Every decoded frame exactly once: a raw stream has no timestamps, and ffmpeg would otherwise
        # pad it to a constant rate from 0, repeating the first frame and cutting the last ones.
        "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24",
    ])
    decoder = [a for a in decoder if a not in ("-progress", "pipe:1", "-nostats")]
    encoder = [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-framerate", scaled_rate(task["rate"], ratio), "-i", "-",
        "-vf", f"scale=out_color_matrix={matrix}:out_range={color['range']},format=yuv420p",
        *encoder_args(use_nvenc),
        "-colorspace", color["colorspace"], "-color_primaries", color["color_primaries"],
        "-color_trc", color["color_trc"], "-color_range", color["range"],
        "-metadata:s:v:0", f"title={TITLE} + RIFE v4.25 {ratio_label(ratio)}",
        "-progress", "pipe:1", "-nostats", task["dst"],
    ]
    return decoder, encoder


def output_frames(start, count, ratio):
    """Frames out of a piece of `count` source frames starting at source frame `start` (the same
    count as rife.output_frames, which needs torch to import)."""
    ratio = Fraction(ratio)
    return math.ceil((start + count) * ratio) - math.ceil(start * ratio)


def ratio_label(ratio):
    ratio = Fraction(ratio)
    return f"{ratio.numerator}x" if ratio.denominator == 1 else f"{float(ratio):g}x"


def run_interpolated(decoder_cmd, encoder_cmd, width, height, frames, on_frames, ratio=2, start=0):
    import rife

    decoder = subprocess.Popen(decoder_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    encoder = subprocess.Popen(encoder_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=False)
    errors = {"decoder": deque(maxlen=20), "encoder": deque(maxlen=20)}
    for name, proc in (("decoder", decoder), ("encoder", encoder)):
        threading.Thread(target=lambda p=proc, n=name: [errors[n].append(l.decode(errors="replace").rstrip()) for l in p.stderr],
                         daemon=True).start()

    def progress():
        frame = 0
        for line in encoder.stdout:
            key, _, value = line.decode(errors="replace").strip().partition("=")
            if key == "frame" and value.isdigit():
                frame = int(value)
            elif key == "progress":
                on_frames(int(frame / ratio))

    threading.Thread(target=progress, daemon=True).start()
    try:
        written = rife.interpolate_stream(decoder.stdout, encoder.stdin, width, height, frames, ratio, start)
    except (BrokenPipeError, OSError) as e:
        written = None
        log(f"interpolation stopped: {e!r}")
    finally:
        try:
            encoder.stdin.close()
        except OSError:
            pass
    decoder.stdout.close()
    if decoder.poll() is None:
        decoder.terminate()  # it may still hold the extra frame nobody reads
    decoder.wait()
    if encoder.wait() != 0 or written is None:
        raise JobError("ffmpeg failed: " + " | ".join(list(errors["encoder"])[-4:] + list(errors["decoder"])[-4:]))
    return written


# --- Splitting an episode across GPUs ---------------------------------------------------------
#
# Each piece starts on a keyframe and holds an exact run of the source's frames, so the pieces
# together hold every frame once. A piece keeps the source's own timestamps (-copyts); when the
# pieces are joined, each is placed where its first frame was in the source, so nothing drifts.

def video_timestamps(src):
    """Presentation times of every video packet, in display order, and the keyframe times; None when
    the container does not give a time to every packet (then the episode is not split)."""
    result = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,flags",
                  "-of", "csv=p=0", src], timeout=900)
    if result.returncode != 0:
        return None
    times, keys = [], []
    for line in result.stdout.splitlines():
        pts, _, flags = line.partition(",")
        try:
            t = float(pts)
        except ValueError:
            return None
        times.append(t)
        if "K" in flags:
            keys.append(t)
    if len(times) < 2 or not keys:
        return None
    times.sort()
    return times, sorted(set(keys))


def plan_chunks(src, info, max_chunks, chunk_seconds):
    """Pieces as [{index, ss, frames, startPts, duration}]. ss is the input seek (None for the first
    piece), duration the source time the piece covers (None for the last). One piece when the
    episode is short or its timestamps are unusable."""
    whole = [{"index": 0, "start": 0, "ss": None, "frames": None, "startPts": None, "duration": None}]
    stamps = video_timestamps(src)
    if stamps is None:
        log("no usable timestamps: the episode is processed in one piece")
        return whole
    times, keys = stamps
    span = times[-1] - times[0]
    count = max(1, min(max_chunks, int(round(span / chunk_seconds))))
    starts = [0]
    index_of = {t: i for i, t in enumerate(times)}
    for k in range(1, count):
        target = times[0] + span * k / count
        key = min(keys, key=lambda t: abs(t - target))
        i = index_of.get(key)
        if i is not None and i > starts[-1]:
            starts.append(i)
    if len(starts) == 1:
        return [{"index": 0, "start": 0, "ss": None, "frames": len(times), "startPts": times[0], "duration": None}]
    chunks = []
    file_start = info["start"]
    for n, first in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(times)
        # Half a frame before the first frame, so rounding cannot drop it or keep the one before.
        ss = None if first == 0 else max(0.0, times[first] - file_start - (times[first] - times[first - 1]) / 2)
        chunks.append({
            "index": n,
            "start": first,
            "ss": None if ss is None else round(ss, 6),
            "frames": end - first,
            "startPts": times[first],
            "duration": None if end == len(times) else round(times[end] - times[first], 6),
        })
    return chunks


def chunk_command(src, dst, chunk, input_args, video_args):
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error", *input_args]
    if chunk["ss"] is not None:
        cmd += ["-ss", f"{chunk['ss']:.6f}"]
    cmd += ["-copyts", "-i", src, "-map", "0:v:0"]
    if chunk["frames"]:
        cmd += ["-frames:v", str(chunk["frames"])]
    return cmd + [*video_args, "-an", "-sn", "-dn", "-progress", "pipe:1", "-nostats", dst]


# Subtitles Matroska holds as they are; MP4's text subtitles (mov_text) become SubRip.
MKV_SUBTITLES = {"ass", "ssa", "subrip", "srt", "text", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle",
                 "dvb_subtitle", "hdmv_text_subtitle", "arib_caption"}
TEXT_SUBTITLES = {"mov_text"}


def subtitle_streams(src):
    """(index, codec) of the source's subtitles that go into the result, in order."""
    result = run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries", "stream=index,codec_name",
                  "-of", "json", src], timeout=120)
    try:
        streams = json.loads(result.stdout or "{}").get("streams", [])
    except ValueError:
        streams = []
    kept = []
    for stream in streams:
        codec = stream.get("codec_name")
        if codec in MKV_SUBTITLES or codec in TEXT_SUBTITLES:
            kept.append((stream["index"], codec))
        else:
            log(f"subtitle stream {stream.get('index')} ({codec}) left out: Matroska cannot hold it")
    return kept


def subtitle_maps(src):
    return [arg for index, _ in subtitle_streams(src) for arg in ("-map", f"1:{index}")]


def subtitle_codecs(src):
    """After "-c copy": SubRip for the subtitles Matroska cannot copy."""
    return [arg for n, (_, codec) in enumerate(subtitle_streams(src)) if codec in TEXT_SUBTITLES
            for arg in (f"-c:s:{n}", "srt")]


def assemble(src, info, chunks, pieces, dst, workdir):
    """Joins the pieces' pictures and puts back the source's audio, subtitles, fonts and chapters."""
    listing = os.path.join(workdir, "pieces.txt")
    with open(listing, "w") as f:
        f.write("ffconcat version 1.0\n")
        for chunk, piece in zip(chunks, pieces):
            f.write("file '" + piece.replace("'", "'\\''") + "'\n")
            if chunk["duration"] is not None:
                f.write(f"duration {chunk['duration']:.6f}\n")
    # The joined picture starts at 0; in the source it starts this long after the file does.
    offset = max(0.0, (info["videoStart"] or 0) - info["start"])
    result = run([
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-itsoffset", f"{offset:.6f}", "-f", "concat", "-safe", "0", "-i", listing, "-i", src,
        "-map", "0:v:0", "-map", "1:a?", *subtitle_maps(src), "-map", "1:t?",
        "-map_metadata", "1", "-map_chapters", "1", "-c", "copy", *subtitle_codecs(src), dst,
    ], timeout=3600)
    if result.returncode != 0:
        raise JobError("could not join the pieces: " + result.stderr.strip()[-300:])


def check_result(src_info, dst, out_w, out_h, frames):
    result = probe_video(dst)
    if (result["width"], result["height"]) != (out_w, out_h):
        raise JobError(f"output is {result['width']}x{result['height']}, expected {out_w}x{out_h}")
    if src_info["duration"] and abs(result["duration"] - src_info["duration"]) > 2:
        raise JobError(f"output lasts {result['duration']:.1f}s, the source {src_info['duration']:.1f}s")
    counted = count_frames(dst)
    if frames and counted != frames:
        raise JobError(f"output has {counted} frames, the source {frames}")
    # Picture against sound: the gap between the first frame and the first audio must not move.
    if None not in (src_info["videoStart"], src_info["audioStart"], result["videoStart"], result["audioStart"]):
        before = src_info["videoStart"] - src_info["audioStart"]
        after = result["videoStart"] - result["audioStart"]
        if abs(after - before) > 1.5 / src_info["fps"]:
            raise JobError(f"picture and sound drifted: {before:+.3f}s in the source, {after:+.3f}s in the output")
    return result


def count_frames(path):
    result = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                  "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", path], timeout=900)
    digits = result.stdout.strip().split(",")[0]
    return int(digits) if digits.isdigit() else None


_machine = None


def encode_chunk(task, on_frames=None):
    """Runs Anime4K on one piece (what every GPU does). Returns the piece's numbers."""
    global _machine
    started = time.time()
    if _machine is None:
        _machine = probe_machine()
        log(f"machine: {_machine}")
    machine = _machine
    if not machine["vulkanIsGpu"] and os.environ.get("A4K_ALLOW_SOFTWARE") != "1":
        raise JobError("this GPU has no Vulkan (the provider did not give the container the graphics "
                       f"driver); Anime4K cannot run here. Details: {machine}")
    shader = SHADERS.get(task["preset"])
    if shader is None:
        raise JobError(f"unknown preset {task['preset']}")
    chunk = task["chunk"]
    on_frames = on_frames or (lambda frames: None)
    expected = chunk["frames"]
    if task.get("interpolate"):
        decoder, encoder = interpolated_commands(task, chunk, shader, machine["nvenc"])
        log(" ".join(decoder) + " | rife | " + " ".join(encoder))
        ratio = Fraction(task.get("ratio", "2"))
        start = chunk.get("start", 0)
        run_interpolated(decoder, encoder, task["width"], task["height"], chunk["frames"], on_frames, ratio, start)
        expected = expected and output_frames(start, expected, ratio)
    else:
        input_args, video_args = anime4k_args(shader, task["width"], task["height"], machine["nvenc"], task["color"])
        cmd = chunk_command(task["src"], task["dst"], chunk, input_args, video_args)
        log(" ".join(cmd))
        process_video(cmd, on_frames)
    made = count_frames(task["dst"])
    if expected and made != expected:
        raise JobError(f"piece {chunk['index']} has {made} frames, expected {expected}")
    result = {"index": chunk["index"], "frames": made, "seconds": round(time.time() - started, 1),
              "encoder": "hevc_nvenc" if machine["nvenc"] else "libx265", "gpu": machine["gpu"],
              "vulkan": machine["vulkan"]}
    if task.get("interpolate"):
        import rife

        result["rife"] = dict(rife.last_stats)
    return result


def run_chunks_here(tasks, progress):
    """One GPU, one piece after another (RunPod and local tests). Modal runs them in parallel."""
    results = []
    for task in tasks:
        index = task["chunk"]["index"]
        results.append(encode_chunk(task, lambda frames, i=index: progress(i, frames)))
    return results


class ChunkProgress:
    """Adds up the frames done on every GPU and reports the whole episode's progress. Until the first
    frames come (the GPUs are starting, or busy with an episode sent before), the stage is
    "starting"; the speed, and so the time left, counts from the first frames."""

    def __init__(self, reporter, total_frames):
        self.reporter = reporter
        self.total = total_frames
        self.done = {}
        self.first_frames_at = None
        self.last_sent = 0.0
        self.lock = threading.Lock()

    def __call__(self, index, frames):
        with self.lock:
            self.done[index] = frames
            now = time.time()
            frames_done = sum(self.done.values())
            if frames_done and self.first_frames_at is None:
                self.first_frames_at = now
            if now - self.last_sent < PROGRESS_EVERY_S:
                return
            self.last_sent = now
        if not frames_done:
            self.reporter.send("progress", stage="starting", progress=0)
            return
        elapsed = now - self.first_frames_at
        fps = frames_done / elapsed if elapsed > 0 else 0
        progress = min(frames_done / self.total, 1.0) if self.total else 0
        eta = int((self.total - frames_done) / fps) if fps > 0 and self.total else None
        self.reporter.send("progress", stage="processing", progress=round(progress, 4), fps=round(fps, 2),
                           etaSeconds=eta)


# --- Network ----------------------------------------------------------------------------------

class Reporter:
    """Reports to the Worker. While a long step sends nothing (fetching a link, uploading), the last
    progress is repeated every HEARTBEAT_S so the Worker does not take the GPU for dead."""

    HEARTBEAT_S = 120

    def __init__(self, job):
        self.job = job
        callback = job.get("callback") or {}
        self.url = callback.get("url")
        self.token = callback.get("token")
        self.last = None
        self.last_at = time.time()
        self.stopped = threading.Event()
        threading.Thread(target=self._heartbeat, daemon=True).start()

    def _heartbeat(self):
        while not self.stopped.wait(15):
            if self.last is not None and time.time() - self.last_at >= self.HEARTBEAT_S:
                self.send("progress", **self.last)

    def close(self):
        self.stopped.set()

    def send(self, event, **fields):
        if event == "progress":
            self.last, self.last_at = fields, time.time()
        if not self.url:
            log(f"{event}: {fields}")
            return
        body = {"id": self.job["id"], "attempt": self.job.get("attempt", 1), **fields}
        for attempt in range(4):
            try:
                response = requests.post(f"{self.url}/{event}", json=body, timeout=20,
                                         headers={"Authorization": f"Bearer {self.token}"})
                if response.status_code < 500:
                    if response.status_code >= 400:
                        log(f"callback {event} refused: {response.status_code} {response.text[:200]}")
                    return response
            except requests.RequestException as e:
                log(f"callback {event} failed: {e}")
            time.sleep(2 * (attempt + 1))
        return None


RANGE_BYTES = 64 << 20
PARALLEL = 8


def source_size(url):
    try:
        response = requests.get(url, headers={"Range": "bytes=0-0"}, timeout=60)
        if response.status_code == 206:
            return int(response.headers["Content-Range"].rpartition("/")[2])
    except (requests.RequestException, KeyError, ValueError) as e:
        log(f"could not learn the source size: {e}")
    return None


def download(url, dest):
    """Several ranges at once: one stream from R2 is far slower than the machine's link."""
    size = source_size(url)
    if not size or size <= RANGE_BYTES:
        return download_whole(url, dest)
    with open(dest, "wb") as f:
        f.truncate(size)
    fd = os.open(dest, os.O_WRONLY)

    def fetch(offset):
        end = min(offset + RANGE_BYTES, size) - 1
        for attempt in range(4):
            try:
                response = requests.get(url, headers={"Range": f"bytes={offset}-{end}"}, timeout=120)
                if response.status_code == 206 and len(response.content) == end - offset + 1:
                    os.pwrite(fd, response.content, offset)
                    return
                log(f"range {offset}: status {response.status_code}, {len(response.content)} bytes")
            except requests.RequestException as e:
                log(f"range {offset} failed ({attempt + 1}/4): {e}")
            time.sleep(3 * (attempt + 1))
        raise JobError("could not download the source")

    try:
        with ThreadPoolExecutor(PARALLEL) as pool:
            list(pool.map(fetch, range(0, size, RANGE_BYTES)))
    finally:
        os.close(fd)


def download_whole(url, dest):
    for attempt in range(3):
        try:
            with requests.get(url, stream=True, timeout=60) as response:
                response.raise_for_status()
                with open(dest, "wb") as out:
                    for chunk in response.iter_content(chunk_size=4 << 20):
                        out.write(chunk)
            return
        except requests.RequestException as e:
            log(f"download failed ({attempt + 1}/3): {e}")
            time.sleep(5 * (attempt + 1))
    raise JobError("could not download the source")


def fetch_url_source(source, dest):
    """Source given as a link (mp4 or HLS) with the headers the site needs: ffmpeg copies it."""
    url = source["url"]
    if not re.match(r"^https?://", url):
        raise JobError("only http and https sources are accepted")
    headers = "".join(f"{k}: {v}\r\n" for k, v in (source.get("headers") or {}).items()
                      if re.match(r"^[A-Za-z0-9-]+$", k) and "\n" not in str(v) and "\r" not in str(v))
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error"]
    if headers:
        cmd += ["-headers", headers]
    cmd += ["-i", url, "-map", "0", "-c", "copy", dest]
    result = run(cmd, timeout=3600)
    if result.returncode != 0:
        raise JobError("the server could not fetch the source link (it may be tied to the phone's "
                       "connection): " + result.stderr.strip()[-300:])


def upload(url, path, content_type):
    size = os.path.getsize(path)
    for attempt in range(3):
        try:
            with open(path, "rb") as f:
                response = requests.put(url, data=f, timeout=600,
                                        headers={"Content-Type": content_type, "Content-Length": str(size)})
            response.raise_for_status()
            return
        except requests.RequestException as e:
            log(f"upload failed ({attempt + 1}/3): {e}")
            time.sleep(5 * (attempt + 1))
    raise JobError("could not upload the result")


def upload_parts(multipart, path):
    """R2 multipart upload with the part links the Worker signed; returns what completes it.
    Every part but the last has the same size, as R2 requires."""
    size = os.path.getsize(path)
    part_size = int(multipart["partSize"])
    urls = multipart["partUrls"]
    count = -(-size // part_size)
    if count > len(urls):
        raise JobError(f"the result is {size / 1e9:.1f} GB, more than the upload allows; lower maxHeight")
    fd = os.open(path, os.O_RDONLY)

    def put(number):
        data = os.pread(fd, part_size, (number - 1) * part_size)
        for attempt in range(4):
            try:
                response = requests.put(urls[number - 1], data=data, timeout=300)
                if response.ok and response.headers.get("ETag"):
                    return {"partNumber": number, "etag": response.headers["ETag"]}
                log(f"part {number}: status {response.status_code} {response.text[:200]}")
            except requests.RequestException as e:
                log(f"part {number} failed ({attempt + 1}/4): {e}")
            time.sleep(3 * (attempt + 1))
        raise JobError("could not upload the result")

    try:
        with ThreadPoolExecutor(PARALLEL) as pool:
            return list(pool.map(put, range(1, count + 1)))
    finally:
        os.close(fd)


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- The job ----------------------------------------------------------------------------------

def run_job(job, run_chunks=run_chunks_here, shared_dir=None, max_chunks=None):
    """Processes one episode. run_chunks(tasks, progress) runs Anime4K on the pieces and returns
    their numbers; the pieces are read and written under shared_dir, which every GPU must see."""
    reporter = Reporter(job)
    started = time.time()
    local = tempfile.mkdtemp(prefix="a4k-")
    shared = tempfile.mkdtemp(prefix=f"{job['id']}-{job.get('attempt', 1)}-", dir=shared_dir) if shared_dir else local
    try:
        preset = job.get("preset", "AA_HQ")
        if preset not in SHADERS:
            raise JobError(f"unknown preset {preset}")

        timeline = {}
        reporter.send("progress", stage="downloading", progress=0)
        source = job["source"]
        src = os.path.join(shared, "source.mkv")
        if source.get("type") == "url":
            fetch_url_source(source, src)
        else:
            download(source["url"], src)
        timeline["download"] = round(time.time() - started, 1)
        info = probe_video(src)
        log(f"source: {info} ({time.time() - started:.0f}s)")

        out_w, out_h = target_size(info["width"], info["height"], int(job.get("maxHeight", 2160)))
        if max_chunks is None:
            max_chunks = int(os.environ.get("A4K_MAX_CHUNKS", "8"))
        chunks = plan_chunks(src, info, max_chunks, float(os.environ.get("A4K_CHUNK_SECONDS", "120")))
        frames = sum(c["frames"] for c in chunks) if chunks[0]["frames"] else None
        log(f"{len(chunks)} pieces: {[c['frames'] for c in chunks]}")
        interpolate = bool(job.get("interpolate"))
        # The Worker says which rate (0: twice the source); older Workers leave it to this machine.
        target_fps = job["interpolateFps"] if "interpolateFps" in job else float(os.environ.get("A4K_SMOOTH_FPS") or 0)
        ratio = interpolation_ratio(info["fps"], target_fps) if interpolate else Fraction(1)
        if interpolate:
            log(f"interpolation: {ratio} ({info['fps']:.3f} fps to {info['fps'] * ratio:.3f})")
        tasks = [{"src": src, "dst": os.path.join(shared, f"piece-{c['index']:03d}.mkv"), "chunk": c,
                  "preset": preset, "width": out_w, "height": out_h, "color": info["color"],
                  "interpolate": interpolate, "rate": info["rate"], "ratio": str(ratio)} for c in chunks]

        timeline["plan"] = round(time.time() - started - timeline["download"], 1)
        reporter.send("progress", stage="starting", progress=0, width=out_w, height=out_h)
        processing = time.time()
        results = run_chunks(tasks, ChunkProgress(reporter, frames or info["frames"]))
        encoders = {r["encoder"] for r in results}
        if len(encoders) != 1:
            raise JobError(f"the pieces were encoded differently ({sorted(encoders)}); not joining them")
        log(f"pieces done in {time.time() - processing:.0f}s: {results}")
        timeline["pieces"] = round(time.time() - processing, 1)

        joining = time.time()
        dst = os.path.join(local, "output.mkv")
        assemble(src, info, chunks, [t["dst"] for t in tasks], dst, local)
        size = os.path.getsize(dst)
        timeline["join"] = round(time.time() - joining, 1)

        reporter.send("progress", stage="uploading", progress=1)
        uploading = time.time()
        output = job["output"]
        multipart = output.get("multipart")
        if not multipart and size > MAX_OUTPUT_BYTES:
            raise JobError(f"the result is {size / 1e9:.1f} GB, more than one upload allows; lower maxHeight")
        # The result is checked and hashed while it uploads. The Worker only makes it the episode's
        # result on "done", which is sent once the checks pass.
        with ThreadPoolExecutor(2) as side:
            checked = side.submit(check_result, info, dst, out_w, out_h, frames and output_frames(0, frames, ratio))
            digest = side.submit(sha256_of, dst)
            if multipart:
                completion = {"uploadId": multipart["uploadId"], "parts": upload_parts(multipart, dst)}
            else:
                upload(output["url"], dst, output.get("contentType", "video/x-matroska"))
                completion = None
            checked.result()
            sha256 = digest.result()
        timeline["upload"] = round(time.time() - uploading, 1)
        log(f"uploaded {size / 1e9:.2f} GB in {time.time() - uploading:.0f}s")
        # What the Worker counts against the monthly limit: GPU time at the reference GPU's price
        # when the platform weighs it (Modal: costSeconds), the plain time otherwise.
        gpu_seconds = round(sum(r.get("costSeconds", r["seconds"]) for r in results), 1)
        timeline["gpuSeconds"] = round(sum(r["seconds"] for r in results), 1)
        timeline["rife"] = rife_totals(results)
        log(f"timeline: {timeline}")
        reporter.send("done", size=size, width=out_w, height=out_h, sha256=sha256, multipart=completion,
                      seconds=gpu_seconds, wallSeconds=round(time.time() - started, 1), pieces=len(results),
                      encoder=encoders.pop(), gpu=results[0]["gpu"], vulkan=results[0]["vulkan"], timeline=timeline)
        return {"ok": True, "size": size, "width": out_w, "height": out_h, "gpuSeconds": gpu_seconds}
    except JobError as e:
        log(f"failed: {e}")
        reporter.send("failed", error=str(e)[:1000])
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001 - report every failure, then let the platform log it
        log(f"crashed: {e!r}")
        reporter.send("failed", error=f"internal error: {e!r}"[:1000])
        raise
    finally:
        reporter.close()
        shutil.rmtree(local, ignore_errors=True)
        shutil.rmtree(shared, ignore_errors=True)


def rife_totals(results):
    """RIFE's time split added up over the pieces, or None for a job without RIFE."""
    stats = [r["rife"] for r in results if r.get("rife")]
    if not stats:
        return None
    keys = ("seconds", "waitingForAnime4K", "rife", "waitingForEncoder")
    return {key: round(sum(s.get(key, 0) for s in stats), 1) for key in keys}


def process_video(cmd, on_frames):
    """Runs one ffmpeg, calling on_frames(frames written so far) about every second."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    errors = deque(maxlen=40)
    threading.Thread(target=lambda: [errors.append(line.rstrip()) for line in proc.stderr], daemon=True).start()
    frame = 0
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key == "frame" and value.isdigit():
            frame = int(value)
        elif key == "progress":
            on_frames(frame)
    if proc.wait() != 0:
        raise JobError("ffmpeg failed: " + " | ".join(list(errors)[-6:]))


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "probe":
        print(json.dumps(probe_machine(), indent=2))
    elif len(sys.argv) >= 3 and sys.argv[1] == "run":
        with open(sys.argv[2]) as f:
            result = run_job(json.load(f))
        print(json.dumps(result))
        sys.exit(0 if result.get("ok") else 1)
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
