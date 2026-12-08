# Cloud Anime4K (A+A HQ on a rented GPU)

Yomira can send a downloaded episode to your own server, which runs the official Anime4K v4
**Mode A+A (HQ)** on a GPU and gives back a normal video file. The phone only uploads, waits and
downloads; it never runs the shaders. Each result stays in R2 for good, keyed by the source's
content, so an episode is processed once and later requests download it at once.

```
Phone (Yomira)                Cloudflare                         GPU (Modal or RunPod)
──────────────                ──────────                         ─────────────────────
download episode
SHA-256 of the file ──POST /v1/jobs──▶ Worker ──D1: job exists? ──▶ done: download link
                                        │                          (no GPU, no upload)
                     ◀── uploadUrl ─────┘
PUT file ───────────────────────────▶ R2 yomira-raw
POST /v1/jobs/{id}/uploaded ─▶ Worker ──trigger {presigned links}──▶ GET source from R2
                                                                     split into up to 10 pieces
                                                                     ffmpeg + libplacebo (Vulkan),
GET /v1/jobs/{id} every 5 s ◀── Worker ◀── progress callbacks ────── one GPU per piece, in parallel:
                                                                     Anime4K A+A HQ, 2x, NVENC HEVC
                                                                     join, audio/subs copied
                                                                     PUT result in parts ─▶ R2 yomira-a4k
                                 Worker ◀── done ───────────────────┘
GET result (resumable) ◀──────────────── R2 yomira-a4k (presigned link, no egress fees)
into the episode folder, renamed "<episode>.anime4k.mkv" when complete
```

## What runs where

| Piece | Where | Code |
| --- | --- | --- |
| API, job list, budget, retries | Cloudflare Worker + D1 | `cloud/worker` |
| Uploaded sources (deleted after 3 days) | R2 bucket `yomira-raw` | — |
| Results, kept for good | R2 bucket `yomira-a4k`, key `AA_HQ/<max height>/<job id>.mkv` | — |
| Anime4K A+A (HQ) | GPU container (Modal or RunPod) | `cloud/gpu` |
| Sending, following and downloading | The app | `yomira/anime4k/CloudEnhanceWorker.kt`, `CloudApi.kt` |

The Worker never handles video bytes: the phone and the GPU read and write R2 through presigned
links, so Workers' request size limits do not apply. The GPU holds no Cloudflare credentials.

**The phone's queue** runs two episodes at once, staggered: the next one is hashed and sent while the
server works on the first, and a result downloads while the server works on the next. Only one
episode sends at a time and only one downloads at a time, so each gets the whole connection and the
first episode comes back as soon as before. The second waits on the server until the first one's
GPUs are free ("Waiting for the previous episode to free the server"), then gets them already
started. In a batch, each episode then takes about the server's own time, instead of that plus the
sending and the download.

**The result is downloaded straight into the episode folder**, four connections at once, as
`<episode>.anime4k-<job>.part`: not a video, so neither the player nor the app takes it for the
episode. When it is complete it is renamed to `<episode>.anime4k.mkv`, so a 2 GB result is never
copied. The list of pieces written stays in the app's folder, so a stopped download continues; a part
file found without that list starts over. Storage that cannot be written at any position or renamed
gets the old way: download into the app's folder, then copy, with the progress shown.

The job id is the first 32 hex characters of `sha256(preset:maxHeight:engine:sha256:<source sha256>)`.
The same file, preset and size always map to the same job and the same R2 object.

## Exactly what the GPU runs

`cloud/gpu/shaders/anime4k-v4-aa-hq.glsl` is the concatenation of the unchanged bloc97/Anime4K
files of the mpv preset CTRL+4 (Mode A+A, HQ): Clamp_Highlights, Restore_CNN_VL,
Upscale_CNN_x2_VL, Restore_CNN_M, AutoDownscalePre_x2, AutoDownscalePre_x4, Upscale_CNN_x2_M. Its
code is identical to Video2X's `anime4k-v4-a+a.glsl`, checked line by line. The renderer is
libplacebo, the renderer behind mpv, through ffmpeg's `libplacebo` filter. That is the same engine
Video2X's `-p libplacebo` mode uses, so the output is what Video2X gives, with fewer moving parts:

```
ffmpeg -init_hw_device vulkan=vk -filter_hw_device vk -i source.mkv \
  -map 0:v:0 -map 0:a? -map 0:s? -map 0:t? -map_metadata 0 -map_chapters 0 \
  -vf "setparams=<source colour tags>,format=yuv420p,hwupload,
       libplacebo=w=2560:h=1440:custom_shader_path=anime4k-v4-aa-hq.glsl:format=yuv420p:<tags>,
       hwdownload,format=yuv420p" \
  -c:v hevc_nvenc -preset p6 -tune hq -rc vbr -cq 19 -b:v 0 -maxrate 40M -bufsize 80M -spatial-aq 1 \
  -c:a copy -c:s copy -c:t copy output.mkv
```

- **Size:** twice the source, capped by the app's resolution limit and never below the source.
  With the default 1440p limit, 720p becomes 1440p and 1080p is restored at 1440p. With 2160p,
  1080p becomes 2160p. Changing the limit is a different result, cached separately.
- **Streams:** audio, subtitles (ASS/SRT) and attached fonts are copied, never re-encoded. The
  output is MKV, which holds all of them except an MP4's text subtitles (mov_text): those become
  SubRip, same text and times.
- **Colour:** an untagged source gets the tags players assume for its size, so the bigger output
  is not shown with a different matrix.
- **Software fallback:** without NVENC the script encodes with libx265 on the CPU. That is correct
  but slow, and the GPU check reports it.

### Several GPUs per episode

On Modal an episode is split into pieces of about 2 minutes (`A4K_CHUNK_SECONDS`, at most
`A4K_MAX_GPUS` = 10 pieces, the most GPUs the Starter plan runs at once), each run by the command
above on its own L4 at the same time, so a 24-minute episode takes about as long as its longest
piece. Nothing about the picture changes: same shaders, same encoder settings. Each piece is one
call, so its container stops 2 seconds after it (`scaledown_window`) instead of waiting, billed,
for another one for a minute.

- **Exact frames:** each piece starts on a source keyframe and holds an exact run of frames
  (`-ss` half a frame before the first one, `-frames:v`), keeping the source's own timestamps
  (`-copyts`). Pieces are joined with ffmpeg's concat demuxer, each placed where its first frame was
  in the source; audio, subtitles, fonts and chapters come straight from the source. The script
  checks that the result has as many frames as the source and that the gap between the first frame
  and the first audio sample did not move.
- **Preemption:** Modal may stop a GPU machine at any time and runs the call again elsewhere. Only
  that piece is redone. The machine that splits, joins and uploads has no GPU and is
  non-preemptible (CPU and memory billed at 3x, a few cents per episode).
- **Transfers:** the source is fetched in 64 MB ranges and the result uploaded as an R2 multipart
  upload, 8 parts at a time; the Worker opens the upload and signs the part links.
- RunPod and local tests run the same pieces one after another on one GPU.

### Smoother motion (optional, 60 fps)

The download dialog offers "Smoother motion (60 fps)" when the cloud is chosen. Off by default, and
the automatic download setting never turns it on. With it, each piece runs on `smooth_piece`, whose
image adds PyTorch and the RIFE v4.25 weights (Practical-RIFE, MIT, pinned and checked by SHA-256):

```
ffmpeg (Anime4K A+A HQ, RGB frames) → RIFE v4.25 (fp16, the frames in between) → ffmpeg (NVENC, 59.94 fps)
```

- **Rate:** the Worker's `SMOOTH_FPS` (60) asks for one frame per refresh of a 60 Hz screen: 23.976
  fps becomes 59.94 (5 frames for every 2), 29.97 becomes 59.94 (2x), 25 becomes 60 (12 for every 5).
  Without it, twice the source rate.
- The output frames that fall on a source frame are that frame as is; RIFE makes the ones in
  between, so the result has exactly the expected number of frames and the server checks that. Each piece also decodes the next piece's first
  frame, so the frame across a seam is interpolated like any other.
- **Scene cuts:** when two frames differ too much (`A4K_RIFE_CUT`, 0.18), the in-between frame
  repeats the first one instead of morphing one shot into the next.
- **No repeated work:** each source frame's features and the scene-cut test of each pair are
  worked out once, and the frames made between one pair (two of them at 60 fps) go through the
  network in one batch; cuDNN picks its fastest convolutions once per size. The frames are the same
  (at most 1 level in 255 on a few pixels, from rounding).
- **Output:** capped at 1080p, since the extra frames multiply the encoding work and the file size.
- **GPU type:** these pieces run on an L40S (`smooth_gpu` in the deploy workflow,
  `A4K_SMOOTH_GPU`), plain Anime4K stays on the L4. RIFE is limited by the GPU's arithmetic: on an L4,
  95% of a piece's time is the network itself, and the CPU, Anime4K and NVENC keep up. Measured on
  15 seconds of a 1080p episode (a sword fight) at 60 fps: L4 8.9 source frames per second, L40S
  21.6, 2.4 times faster. For a 24-minute episode that is about 65 GPU-minutes and ≈ $1.07 on L4
  machines, or 27 GPU-minutes and ≈ $1.00 on L40S machines, and each piece of 2.4 minutes takes
  about 2.7 minutes instead of 6.5. Plain Anime4K gains less from an L40S (11 s instead of 18 s for
  30 seconds) and costs more, so it stays on the L4.
- **Same picture on either GPU**, checked without encoding loss on that clip: the source's own
  frames (Anime4K) are identical, bit for bit, on the L4 and the L40S. The frames RIFE makes differ
  by a level or two on a few pixels (71.8 dB on average, 57.6 dB at worst, one frame with 9 pixels
  off by more than 24 levels), less than two runs on the same L4 differ from each other (70.7 dB,
  51.6 dB at worst, 35 such frames): cuDNN picks its convolutions afresh in every run. To check
  again: the deploy workflow's *benchmark* target with `bench_source`.
- Interpolation invents frames: fast or complex motion can show warping. It is a separate cached
  result (`AA_HQ+RIFE60`, or `AA_HQ+RIFE2X` at twice the rate), so the plain version of the same
  episode stays as it was.

## Setting it up from a phone

Everything runs from the GitHub website (the mobile app cannot start workflows) and the
Cloudflare and Modal dashboards.

1. **Cloudflare API token** (dash.cloudflare.com → My Profile → API Tokens → Create Token →
   "Edit Cloudflare Workers" template, plus **Account → D1 → Edit** and
   **Account → Workers R2 Storage → Edit**). Save it as repository secret `CLOUDFLARE_API_TOKEN`.
   Save the account id, shown on the Workers & Pages page, as `CLOUDFLARE_ACCOUNT_ID`.
2. **R2 keys for presigning** (R2 → Manage API tokens → Create → Object Read & Write, all buckets
   or `yomira-raw` + `yomira-a4k`). Save the keys as `R2_ACCESS_KEY_ID` and `R2_SECRET_ACCESS_KEY`.
3. **Three random strings**, at least 32 characters each, from any password generator:
   - `A4K_API_KEYS`: what the app sends. Comma-separate one per device.
   - `A4K_CALLBACK_SECRET`
   - `A4K_TRIGGER_TOKEN`
4. **Modal** (modal.com, Starter plan, $30 of free compute every month): Settings → API Tokens →
   New Token. Save the token as `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`.
5. GitHub → Actions → **Cloud enhancement** → Run workflow (provider `modal`, GPU `L4`). It:
   - creates the D1 database and table, both buckets and the 3-day rule for uploads;
   - deploys Modal and the Worker and sets the Worker's secrets;
   - asks the GPU whether it has Vulkan and NVENC.

   The Worker address is printed in the log (`https://yomira-a4k.<name>.workers.dev`).
6. In Yomira: Settings → Anime4K and light AI → Cloud server. Fill in the address and one API key,
   then use "Test the connection".

**RunPod instead of Modal:**
1. Run the workflow with provider `runpod`. It builds `ghcr.io/<owner>/yomira-a4k-gpu:latest`. Make
   the package public, or give RunPod a registry login.
2. In RunPod → Serverless, create an endpoint from that image: a 24 GB GPU (L4, A5000 or 3090),
   20 GB container disk, max workers 2, idle timeout 5 s.
3. Add its id and an API key as `RUNPOD_ENDPOINT_ID` and `RUNPOD_API_KEY`, then run the workflow again.

## Testing with one episode

1. **GPU check.** The last step of the workflow calls `POST /v1/probe`. You want
   `"vulkanIsGpu": true` and `"nvenc": true`. You can call it again any time:
   `curl -X POST https://<worker>/v1/probe -H "Authorization: Bearer <key>"`.
2. **One 720p episode.** Download it in Yomira and choose "Anime4K A+A (HQ) on the server". The
   processing queue shows each step: preparing, sending, waiting in line, on the server (% and time
   left), downloading.
3. **Time.** `GET /v1/jobs/<id>` reports `fps` while it runs. In D1 (`yomira-a4k` → Console):
   `SELECT title, gpu_seconds, out_size, gpu_info FROM jobs;`. `gpu_info.timeline` has the seconds
   of each stage (download, plan, pieces, join, upload) and, with smoother motion, where RIFE's time
   went: waiting for Anime4K's frames, making frames, waiting for the encoder.
4. **Before and after.** Both files sit in the episode folder (`<name>.mkv` and
   `<name>.anime4k.mkv`, unless "Keep the original" is off). Pause both on the same frame. For a
   pixel comparison on a computer: `ffmpeg -i a.mkv -i b.mkv -lavfi "[0]scale=2560:1440[x];[x][1]ssim" -f null -`.
5. **Same episode again.** Delete the enhanced file and download again. The job is `done` at once
   and only the download happens: no upload and no GPU.

**When something fails, the error is shown in the queue and kept in D1 (`jobs.error`):**

| Error | Meaning |
| --- | --- |
| "this GPU has no Vulkan" | The provider does not give containers the graphics driver; see below. |
| "the server could not fetch the source link" | Link-type sources only; uploads do not have this. |
| "the GPU stopped answering" | The container died or hit its timeout. The cron retries once (`MAX_ATTEMPTS`). |
| "monthly GPU limit … reached" | `MONTHLY_GPU_HOURS` in `wrangler.toml`; raise it and redeploy. |

## If the GPU has no Vulkan

This is the main risk. libplacebo needs Vulkan, and serverless GPU containers often get only the
CUDA part of the NVIDIA driver (`NVIDIA_DRIVER_CAPABILITIES=compute,utility`):
- the image asks for `all`;
- the script adds the NVIDIA ICD file itself when `libGLX_nvidia.so.0` is present;
- when the loader still finds no driver, it points the loader at `libEGL_nvidia.so.0` instead. Modal
  needs this: under its sandbox (gVisor) the GLX library loads but gives no `vkCreateInstance`, while
  the same driver through EGL works (checked on an L4: `vulkaninfo` lists the NVIDIA L4, and the A+A
  HQ chain runs);
- the probe shows whether that was enough.

If neither Modal nor RunPod gives a Vulkan device:
- **Other providers:** use a provider that runs full VMs or honours the graphics capability (for
  example Vast.ai, or a spot GPU VM on AWS or GCP started per job). The GPU code is the same; only
  the trigger changes.
- **CUDA port:** port the A+A HQ networks to CUDA (PyTorch), reading the weights from the same GLSL
  files and checking against libplacebo the way `scripts/yomira/anime4k/compare.py` checks the
  phone engine. Some work, but it removes the Vulkan requirement entirely.

Never substitute a lighter model silently. Anime4KCPP (ACNet) and Real-ESRGAN produce different
pictures from A+A HQ.

## Costs (estimates; verify current prices)

A+A HQ at 720p → 1440p is 47.4 GFLOP per frame, counted from the shader files the way the phone
engine counts them. 1080p → 2160p is 106.7 GFLOP. A 24-minute episode is about 34,500 frames. How
much of a GPU's peak these texture-heavy shaders reach is not known until measured. The ranges
below assume 15–30% on L4 and 15–30% on T4, plus decode, copies and NVENC.

| | L4 (Modal) | T4 (Modal) |
| --- | --- | --- |
| Price incl. 4 CPU + 8 GB | ≈ $1.05/h | ≈ $0.84/h |
| 720p → 1440p episode | ≈ 8–18 min → **$0.14–0.32** | ≈ 15–30 min → $0.21–0.42 |
| 1080p → 2160p episode | ≈ 15–35 min → $0.26–0.60 | ≈ 35–70 min → $0.50–1.00 |
| 100 episodes (720p) | $14–32 | $21–42 |
| Covered by Modal's $30/month | ≈ 90–200 episodes | ≈ 70–140 episodes |

**Measured on Modal's L4:** a one-minute 720p clip (1,438 frames) ran at about 46 frames per second
through A+A HQ to 1440p with NVENC, 43 GPU-seconds for the whole job. At that speed a 24-minute
episode takes about 13 minutes, **≈ $0.24**, and the $30 of the month covers about 125 episodes. The
clip was a synthetic test pattern; real episodes should run at a similar speed, since the shader work
does not depend on the picture, but their file size will differ.

- **L4 is the default.** It is faster and also cheaper per episode.
- **R2:** results are 0.5–1.2 GB per 1440p episode, so 100 episodes take 50–120 GB, about
  $0.75–1.80 per month (10 GB are free). Downloads cost nothing: R2 has no egress fees.
- **Uploads:** deleted after 3 days.
- **Workers and D1:** within the Workers paid plan you already have.
- **Smoother motion** (60 fps, on L40S): ≈ $1.00 per 24-minute episode, about four times a plain
  one, and its result is about twice the size.
- **Budget:** `MAX_ACTIVE` (2) caps how many episodes run at once, and `MONTHLY_GPU_HOURS` (20)
  stops new jobs for the month. It counts the time the pieces ran, at the price of an L4 machine (a
  second on an L40S counts as 2.26), not the time lost to preemption or container starts, so it is
  set below the $30 of credit. Set Modal's own spend limit as well: that is the only hard stop.

## Limits and risks

- **Cold start:** the first job after idle waits for a container (Modal: seconds to a minute;
  RunPod: up to a few minutes on a cold image).
- **Worker limits:** none in practice. The Worker sends small JSON and never touches video.
- **File size:** the multipart upload takes up to 7.5 GB (120 parts of 64 MB). Without it (an older
  Worker), one presigned PUT takes up to 5 GB and the script refuses results above 4.9 GB.
- **Failure halfway:**
  - A preempted GPU redoes its piece only. If a job still fails, asking again starts it over.
  - The phone's upload restarts, but the server keeps a finished upload.
  - The download resumes where it stopped.
- **Phone playback:** a 2160p HEVC file needs a phone that decodes 4K. Mid-range chips such as the
  Helio G99 list 2K at 30 fps as their limit, which is why 1440p is the default.
- **Mobile data:** each new episode is about 0.3 GB up and 0.5–1.2 GB down. "Only on Wi-Fi" is on
  by default.
- **Who can use it:** only devices with one of `A4K_API_KEYS`. Opening the server to other people
  turns it into a service that stores and distributes episodes: you pay their GPU time, and
  hosting copyrighted episodes for others is a legal risk with your Cloudflare account. Keep it for
  your own devices.

## Processing on the phone (legacy)

It stays available but out of the way:
- The download dialog offers it only when "Offer processing on this phone" is on, under
  "Other options", with a warning.
- Existing jobs, settings and the "Always on this phone" choice keep working.
- The player's real-time Anime4K and light AI are unrelated and unchanged.

## Local test without any account

`cloud/test/run_local.sh` runs the whole pipeline on one Linux machine:
- moto stands in for R2;
- `wrangler dev` runs the Worker with a local D1;
- the GPU script runs on software Vulkan (lavapipe);
- `e2e_local.py` plays the app.

It checks:
- the API key;
- uploading and starting a job;
- joining a running job;
- progress;
- the 2560x1440 result with audio and subtitles;
- the download link;
- the cache hit.
