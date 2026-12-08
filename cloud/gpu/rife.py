"""RIFE v4.25 frame interpolation, for the optional "smoother motion" step after Anime4K.

The network below is Practical-RIFE's IFNet_HDv3 v4.25 and its warp, by hzwer, under the MIT
license (https://github.com/hzwer/Practical-RIFE), reduced to inference. The weights are the
official v4.25 flownet.pkl; the Modal image downloads them and checks their SHA-256.

    frames in:  raw RGB24 frames on stdin-like file objects, one after another
    frames out: the input at `ratio` times its rate. Output frame k shows source position k / ratio:
                at 2x frame 0, mid(0, 1), frame 1, ...; at 5/2 (23.976 to 59.94 fps) frame 0,
                0.4, 0.8, 1.2, 1.6, frame 2, ... where a fraction is a frame RIFE makes between
                its two neighbours.

MIT License, Copyright (c) 2021 hzwer. Permission is hereby granted, free of charge, to any person
obtaining a copy of this software and associated documentation files (the "Software"), to deal in
the Software without restriction, including without limitation the rights to use, copy, modify,
merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons
to whom the Software is furnished to do so, subject to the following conditions: The above
copyright notice and this permission notice shall be included in all copies or substantial
portions of the Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND.
"""

import math
import os
import queue
import threading
import time
from fractions import Fraction

import torch
import torch.nn as nn
import torch.nn.functional as F

WEIGHTS = os.environ.get("A4K_RIFE_WEIGHTS", "/opt/rife/flownet.pkl")
# Two frames this different are a scene cut: the middle frame repeats the first instead of
# morphing one shot into the next. Mean absolute difference of small greyscale copies, 0-1.
CUT_THRESHOLD = float(os.environ.get("A4K_RIFE_CUT", "0.18"))
# Where the last piece's time went, in seconds: waiting for Anime4K's frames, making frames on the
# GPU, waiting for the encoder to take them. Logged, and read by the benchmark.
last_stats = {}

_grids = {}


def warp(image, flow):
    # Sampling positions in float32: in half precision a 1920-pixel row would be off by up to half a
    # pixel. The network itself runs in half precision.
    key = (str(flow.device), tuple(flow.size()))
    if key not in _grids:
        n, _, h, w = flow.shape
        horizontal = torch.linspace(-1.0, 1.0, w, device=flow.device).view(1, 1, 1, w).expand(n, -1, h, -1)
        vertical = torch.linspace(-1.0, 1.0, h, device=flow.device).view(1, 1, h, 1).expand(n, -1, -1, w)
        _grids[key] = torch.cat([horizontal, vertical], 1)
    flow = flow.float()
    flow = torch.cat([flow[:, 0:1] / ((image.shape[3] - 1.0) / 2.0), flow[:, 1:2] / ((image.shape[2] - 1.0) / 2.0)], 1)
    grid = (_grids[key] + flow).permute(0, 2, 3, 1)
    sampled = F.grid_sample(image.float(), grid, mode="bilinear", padding_mode="border", align_corners=True)
    return sampled.to(image.dtype)


def conv(in_planes, out_planes, kernel_size=3, stride=1, padding=1):
    return nn.Sequential(nn.Conv2d(in_planes, out_planes, kernel_size, stride, padding, bias=True), nn.LeakyReLU(0.2, True))


class Head(nn.Module):
    def __init__(self):
        super().__init__()
        self.cnn0 = nn.Conv2d(3, 16, 3, 2, 1)
        self.cnn1 = nn.Conv2d(16, 16, 3, 1, 1)
        self.cnn2 = nn.Conv2d(16, 16, 3, 1, 1)
        self.cnn3 = nn.ConvTranspose2d(16, 4, 4, 2, 1)
        self.relu = nn.LeakyReLU(0.2, True)

    def forward(self, x):
        x = self.relu(self.cnn0(x))
        x = self.relu(self.cnn1(x))
        x = self.relu(self.cnn2(x))
        return self.cnn3(x)


class ResConv(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.conv = nn.Conv2d(c, c, 3, 1, 1)
        self.beta = nn.Parameter(torch.ones((1, c, 1, 1)))
        self.relu = nn.LeakyReLU(0.2, True)

    def forward(self, x):
        return self.relu(self.conv(x) * self.beta + x)


class IFBlock(nn.Module):
    def __init__(self, in_planes, c):
        super().__init__()
        self.conv0 = nn.Sequential(conv(in_planes, c // 2, 3, 2, 1), conv(c // 2, c, 3, 2, 1))
        self.convblock = nn.Sequential(*[ResConv(c) for _ in range(8)])
        self.lastconv = nn.Sequential(nn.ConvTranspose2d(c, 4 * 13, 4, 2, 1), nn.PixelShuffle(2))

    def forward(self, x, flow, scale):
        x = F.interpolate(x, scale_factor=1.0 / scale, mode="bilinear", align_corners=False)
        if flow is not None:
            flow = F.interpolate(flow, scale_factor=1.0 / scale, mode="bilinear", align_corners=False) / scale
            x = torch.cat((x, flow), 1)
        tmp = self.lastconv(self.convblock(self.conv0(x)))
        tmp = F.interpolate(tmp, scale_factor=scale, mode="bilinear", align_corners=False)
        return tmp[:, :4] * scale, tmp[:, 4:5], tmp[:, 5:]


class IFNet(nn.Module):
    def __init__(self):
        super().__init__()
        self.block0 = IFBlock(7 + 8, c=192)
        self.block1 = IFBlock(8 + 4 + 8 + 8, c=128)
        self.block2 = IFBlock(8 + 4 + 8 + 8, c=96)
        self.block3 = IFBlock(8 + 4 + 8 + 8, c=64)
        self.block4 = IFBlock(8 + 4 + 8 + 8, c=32)
        self.encode = Head()

    def forward(self, img0, img1, t=0.5, scale_list=(16, 8, 4, 2, 1), f0=None, f1=None):
        # t is a number, or one per frame of the batch; f0 and f1 are encode(img0) and encode(img1)
        # when the caller already has them.
        timestep = img0[:, :1] * 0 + t
        f0 = self.encode(img0) if f0 is None else f0
        f1 = self.encode(img1) if f1 is None else f1
        warped0, warped1 = img0, img1
        flow = mask = feat = None
        for i, block in enumerate((self.block0, self.block1, self.block2, self.block3, self.block4)):
            if flow is None:
                flow, mask, feat = block(torch.cat((img0, img1, f0, f1, timestep), 1), None, scale_list[i])
            else:
                wf0, wf1 = warp(f0, flow[:, :2]), warp(f1, flow[:, 2:4])
                fd, mask, feat = block(torch.cat((warped0, warped1, wf0, wf1, timestep, mask, feat), 1), flow, scale_list[i])
                flow = flow + fd
            warped0, warped1 = warp(img0, flow[:, :2]), warp(img1, flow[:, 2:4])
        mask = torch.sigmoid(mask)
        return warped0 * mask + warped1 * (1 - mask)


class Interpolator:
    def __init__(self, width, height):
        if not torch.cuda.is_available():
            raise RuntimeError("frame interpolation needs CUDA")
        # Every call has the same sizes: let cuDNN time its convolution methods once and keep the fastest.
        torch.backends.cudnn.benchmark = True
        self.device = torch.device("cuda")
        self.dtype = torch.float16
        self.width, self.height = width, height
        self.net = IFNet()
        state = torch.load(WEIGHTS, map_location="cpu", weights_only=True)
        self.net.load_state_dict({k.replace("module.", ""): v for k, v in state.items()}, strict=False)
        self.net = self.net.to(self.device).eval().to(self.dtype)
        # Channels-last memory layout: the same arithmetic, laid out the way the tensor cores read it.
        # Off unless asked for, until measured on the GPU in use.
        self.channels_last = os.environ.get("A4K_RIFE_CHANNELS_LAST") == "1"
        if self.channels_last:
            self.net = self.net.to(memory_format=torch.channels_last)
        # The network works on sizes divisible by 128 at scale 1: pad, then crop back.
        self.pad_h = (height + 127) // 128 * 128
        self.pad_w = (width + 127) // 128 * 128

    def to_tensor(self, frame):
        t = torch.frombuffer(frame, dtype=torch.uint8).to(self.device, non_blocking=True)
        t = t.view(self.height, self.width, 3).permute(2, 0, 1).unsqueeze(0).to(self.dtype).div_(255)
        t = F.pad(t, (0, self.pad_w - self.width, 0, self.pad_h - self.height))
        return t.contiguous(memory_format=torch.channels_last) if self.channels_last else t

    def to_bytes(self, frames):
        """RGB24 bytes of every frame of a batch."""
        out = frames[:, :, : self.height, : self.width].clamp(0, 1).mul(255).round().byte().permute(0, 2, 3, 1)
        out = out.contiguous().cpu().numpy()
        return [frame.tobytes() for frame in out]

    @torch.inference_mode()
    def is_cut(self, a, b):
        small_a = F.interpolate(a[:, :, : self.height, : self.width].mean(1, keepdim=True), size=(64, 64), mode="area")
        small_b = F.interpolate(b[:, :, : self.height, : self.width].mean(1, keepdim=True), size=(64, 64), mode="area")
        return (small_a - small_b).abs().mean().item() > CUT_THRESHOLD

    @torch.inference_mode()
    def features(self, a):
        return self.net.encode(a)

    @torch.inference_mode()
    def between_all(self, a, b, positions):
        """The frames at the positions (each between 0 and 1) from frame a towards frame b, as RGB24
        bytes. a and b are _Frame: the network sees each frame's features once, not once per frame
        it makes, and all the frames of one pair are made in one batch."""
        if a.cut_after is None:
            a.cut_after = self.is_cut(a.tensor, b.tensor)
        if a.cut_after:
            # A scene cut: the nearer of the two shots, never a blend of both.
            return [self.to_bytes(a.tensor if t < 0.5 else b.tensor)[0] for t in positions]
        if a.feat is None:
            a.feat = self.features(a.tensor)
        if b.feat is None:
            b.feat = self.features(b.tensor)
        n = len(positions)
        t = torch.tensor([float(p) for p in positions], dtype=self.dtype, device=self.device).view(n, 1, 1, 1)
        wide = (n, -1, -1, -1)
        out = self.net(a.tensor.expand(wide), b.tensor.expand(wide), t,
                       f0=a.feat.expand(wide), f1=b.feat.expand(wide))
        return self.to_bytes(out)

    def between(self, a, b, t):
        """The frame at position t (0-1) from tensor a towards tensor b, as RGB24 bytes."""
        return self.between_all(_Frame(None, a), _Frame(None, b), [t])[0]

    def middle(self, a, b):
        return self.between(a, b, 0.5)


class _Frame:
    """One source frame: its bytes, its tensor on the GPU, and what is worked out from it once."""

    __slots__ = ("data", "tensor", "feat", "cut_after")

    def __init__(self, data, tensor):
        self.data, self.tensor = data, tensor
        self.feat = None
        self.cut_after = None  # whether the next frame starts another shot, once asked


def output_frames(start, count, ratio):
    """How many frames a piece of `count` source frames starting at source frame `start` gives at
    `ratio`: the output frames k with start <= k / ratio < start + count. Pieces put end to end
    add up to ceil(total * ratio), so the cadence carries on across them."""
    ratio = Fraction(ratio)
    return math.ceil((start + count) * ratio) - math.ceil(start * ratio)


def interpolate_stream(reader, writer, width, height, count=None, ratio=2, start=0):
    """Writes the frames of a piece of `count` source frames (all of the stream when None) at
    `ratio` times their rate; `start` is the piece's first frame in the whole episode, so a piece
    picks up the cadence where the one before stopped. A piece followed by another one is given its
    next piece's first frame as one extra input frame, used only to interpolate towards. Past the
    very last frame, the last frame is held."""
    ratio = Fraction(ratio)
    size = width * height * 3
    rife = Interpolator(width, height)
    frames = queue.Queue(maxsize=8)
    began = time.perf_counter()
    waited = {"in": 0.0, "out": 0.0}

    def take():
        since = time.perf_counter()
        data = frames.get()
        waited["in"] += time.perf_counter() - since
        return data

    def give(data):
        since = time.perf_counter()
        out.put(data)
        waited["out"] += time.perf_counter() - since

    def read():
        while True:
            data = _read_exact(reader, size)
            frames.put(data)
            if data is None:
                return

    threading.Thread(target=read, daemon=True).start()
    out = queue.Queue(maxsize=8)
    errors = []

    def write():
        try:
            while (item := out.get()) is not None:
                writer.write(item)
        except Exception as e:  # noqa: BLE001 - handed to the caller
            errors.append(e)
            while out.get() is not None:
                pass

    writer_thread = threading.Thread(target=write, daemon=True)
    writer_thread.start()
    written = 0
    # A window on the source: frame `index` and the one after it (None past the end).
    index = 0

    def frame(data):
        return _Frame(data, rife.to_tensor(data)) if data is not None else None

    first = frame(take())
    window = [first, frame(take())] if first is not None else None
    made = {}  # output frame -> bytes, for the frames of the current pair made in one batch
    k = math.ceil(start * ratio)
    while window is not None:
        position = Fraction(k) / ratio - start
        i = math.floor(position)
        if count is not None and i >= count:
            break
        while index < i and window[1] is not None:
            window = [window[1], frame(take())]
            index += 1
        if index < i:
            break  # past the last frame of the stream
        t = position - i
        if t == 0 or window[1] is None:
            give(window[0].data)
        else:
            if k not in made:
                # Every output frame that falls between these two source frames, in one batch.
                ks = [k]
                while math.floor(Fraction(ks[-1] + 1) / ratio - start) == i:
                    ks.append(ks[-1] + 1)
                made = dict(zip(ks, rife.between_all(window[0], window[1], [Fraction(n) / ratio - start - i for n in ks])))
            give(made.pop(k))
        written += 1
        k += 1
    out.put(None)
    writer_thread.join()
    total = time.perf_counter() - began
    last_stats.clear()
    last_stats.update(frames=written, seconds=round(total, 1), waitingForAnime4K=round(waited["in"], 1),
                      rife=round(total - waited["in"] - waited["out"], 1), waitingForEncoder=round(waited["out"], 1))
    print(f"[a4k] rife: {written} frames in {total:.0f}s: waiting for Anime4K {waited['in']:.0f}s, "
          f"making frames {last_stats['rife']:.0f}s, waiting for the encoder {waited['out']:.0f}s", flush=True)
    if errors:
        raise errors[0]
    return written


def _read_exact(stream, size):
    chunks, got = [], 0
    while got < size:
        chunk = stream.read(size - got)
        if not chunk:
            return None
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)
