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
from fractions import Fraction

import torch
import torch.nn as nn
import torch.nn.functional as F

WEIGHTS = os.environ.get("A4K_RIFE_WEIGHTS", "/opt/rife/flownet.pkl")
# Two frames this different are a scene cut: the middle frame repeats the first instead of
# morphing one shot into the next. Mean absolute difference of small greyscale copies, 0-1.
CUT_THRESHOLD = float(os.environ.get("A4K_RIFE_CUT", "0.18"))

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

    def forward(self, img0, img1, t=0.5, scale_list=(16, 8, 4, 2, 1)):
        timestep = img0[:, :1] * 0 + t
        f0, f1 = self.encode(img0), self.encode(img1)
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
        self.device = torch.device("cuda")
        self.width, self.height = width, height
        self.net = IFNet()
        state = torch.load(WEIGHTS, map_location="cpu", weights_only=True)
        self.net.load_state_dict({k.replace("module.", ""): v for k, v in state.items()}, strict=False)
        self.net = self.net.to(self.device).eval().half()
        # The network works on sizes divisible by 128 at scale 1: pad, then crop back.
        self.pad_h = (height + 127) // 128 * 128
        self.pad_w = (width + 127) // 128 * 128

    def to_tensor(self, frame):
        t = torch.frombuffer(frame, dtype=torch.uint8).to(self.device, non_blocking=True)
        t = t.view(self.height, self.width, 3).permute(2, 0, 1).unsqueeze(0).half().div_(255)
        return F.pad(t, (0, self.pad_w - self.width, 0, self.pad_h - self.height))

    @torch.inference_mode()
    def between(self, a, b, t):
        """The frame at position t (0-1) from tensor a towards tensor b, as RGB24 bytes."""
        small_a = F.interpolate(a[:, :, : self.height, : self.width].mean(1, keepdim=True), size=(64, 64), mode="area")
        small_b = F.interpolate(b[:, :, : self.height, : self.width].mean(1, keepdim=True), size=(64, 64), mode="area")
        if (small_a - small_b).abs().mean().item() > CUT_THRESHOLD:
            # A scene cut: the nearer of the two shots, never a blend of both.
            out = a if t < 0.5 else b
        else:
            out = self.net(a, b, float(t))
        # Not in place: at a cut `out` is the source frame itself, which later frames still use.
        out = out[0, :, : self.height, : self.width].clamp(0, 1).mul(255).round().byte().permute(1, 2, 0)
        return out.contiguous().cpu().numpy().tobytes()

    def middle(self, a, b):
        return self.between(a, b, 0.5)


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
    first_bytes = frames.get()
    window = None
    if first_bytes is not None:
        second_bytes = frames.get()
        window = [first_bytes, rife.to_tensor(first_bytes), second_bytes,
                  rife.to_tensor(second_bytes) if second_bytes is not None else None]
    k = math.ceil(start * ratio)
    while window is not None:
        position = Fraction(k) / ratio - start
        i = math.floor(position)
        if count is not None and i >= count:
            break
        while index < i and window[2] is not None:
            following = frames.get()
            window = [window[2], window[3], following, rife.to_tensor(following) if following is not None else None]
            index += 1
        if index < i:
            break  # past the last frame of the stream
        t = position - i
        if t == 0 or window[2] is None:
            out.put(window[0])
        else:
            out.put(rife.between(window[1], window[3], t))
        written += 1
        k += 1
    out.put(None)
    writer_thread.join()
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
