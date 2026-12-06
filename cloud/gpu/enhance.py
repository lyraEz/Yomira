"""Runs Anime4K v4 A+A (HQ) on one episode with ffmpeg's libplacebo filter on an NVIDIA GPU.

The job comes from the Worker (see ../worker): where to read the source, where to PUT the result
(presigned R2 URLs) and where to report progress. This file holds no Cloudflare credentials.

    python3 enhance.py probe          # checks Vulkan, libplacebo and NVENC on this machine
    python3 enhance.py run job.json   # processes one job (what Modal and RunPod call)
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque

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
MAX_OUTPUT_BYTES = 4_900_000_000  # one presigned PUT to R2 takes at most 5 GB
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
    return {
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


def enhance_command(src, dst, shader, out_w, out_h, use_nvenc, color):
    tags = ":".join(f"{k}={v}" for k, v in color.items())
    placebo = (
        f"libplacebo=w={out_w}:h={out_h}:custom_shader_path={shader}:"
        f"upscaler=ewa_lanczos:downscaler=ewa_lanczos:format=yuv420p:{tags}"
    )
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
        "-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk",
        "-i", src,
        # Picture: first video stream. Audio, subtitles and fonts (ASS) are copied untouched.
        "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", "-map", "0:t?",
        "-map_metadata", "0", "-map_chapters", "0",
        "-vf", f"setparams={tags},format=yuv420p,hwupload,{placebo},hwdownload,format=yuv420p",
        *encoder_args(use_nvenc),
        "-c:a", "copy", "-c:s", "copy", "-c:t", "copy",
        "-metadata:s:v:0", "title=Anime4K v4 A+A (HQ)",
        "-progress", "pipe:1", "-nostats",
        dst,
    ]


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


def download(url, dest):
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


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --- The job ----------------------------------------------------------------------------------

def run_job(job):
    reporter = Reporter(job)
    started = time.time()
    work = tempfile.mkdtemp(prefix="a4k-")
    try:
        preset = job.get("preset", "AA_HQ")
        shader = SHADERS.get(preset)
        if shader is None:
            raise JobError(f"unknown preset {preset}")

        reporter.send("progress", stage="starting", progress=0)
        machine = probe_machine()
        log(f"machine: {machine}")
        if not machine["vulkanIsGpu"] and os.environ.get("A4K_ALLOW_SOFTWARE") != "1":
            raise JobError("this GPU has no Vulkan (the provider did not give the container the graphics "
                           f"driver); Anime4K cannot run here. Details: {machine}")
        use_nvenc = machine["nvenc"]
        if not use_nvenc:
            log("NVENC unavailable: encoding with libx265 on the CPU (slow)")

        src = os.path.join(work, "source.mkv")
        reporter.send("progress", stage="downloading", progress=0)
        source = job["source"]
        if source.get("type") == "url":
            fetch_url_source(source, src)
        else:
            download(source["url"], src)
        info = probe_video(src)
        log(f"source: {info}")

        out_w, out_h = target_size(info["width"], info["height"], int(job.get("maxHeight", 2160)))
        dst = os.path.join(work, "output.mkv")
        cmd = enhance_command(src, dst, shader, out_w, out_h, use_nvenc, info["color"])
        log(" ".join(cmd))
        reporter.send("progress", stage="processing", progress=0, width=out_w, height=out_h)
        process_video(cmd, info["frames"], reporter)

        result = probe_video(dst)
        if (result["width"], result["height"]) != (out_w, out_h):
            raise JobError(f"output is {result['width']}x{result['height']}, expected {out_w}x{out_h}")
        if info["duration"] and abs(result["duration"] - info["duration"]) > 2:
            raise JobError(f"output lasts {result['duration']:.1f}s, the source {info['duration']:.1f}s")
        size = os.path.getsize(dst)
        if size > MAX_OUTPUT_BYTES:
            raise JobError(f"the result is {size / 1e9:.1f} GB, more than one upload allows; lower maxHeight")

        reporter.send("progress", stage="uploading", progress=1)
        upload(job["output"]["url"], dst, job["output"].get("contentType", "video/x-matroska"))
        reporter.send("done", size=size, width=out_w, height=out_h, sha256=sha256_of(dst),
                      seconds=round(time.time() - started, 1), encoder="hevc_nvenc" if use_nvenc else "libx265",
                      gpu=machine["gpu"], vulkan=machine["vulkan"])
        return {"ok": True, "size": size, "width": out_w, "height": out_h}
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
        shutil.rmtree(work, ignore_errors=True)


def process_video(cmd, total_frames, reporter):
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    errors = deque(maxlen=40)
    threading.Thread(target=lambda: [errors.append(line.rstrip()) for line in proc.stderr], daemon=True).start()
    started = time.time()
    last_sent = 0.0
    frame = 0
    for line in proc.stdout:
        key, _, value = line.strip().partition("=")
        if key == "frame" and value.isdigit():
            frame = int(value)
        elif key == "progress":
            now = time.time()
            if now - last_sent >= PROGRESS_EVERY_S or value == "end":
                last_sent = now
                elapsed = now - started
                fps = frame / elapsed if elapsed > 0 else 0
                progress = min(frame / total_frames, 1.0) if total_frames else 0
                eta = int((total_frames - frame) / fps) if fps > 0 and total_frames else None
                reporter.send("progress", stage="processing", progress=round(progress, 4), fps=round(fps, 2),
                              etaSeconds=eta)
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
