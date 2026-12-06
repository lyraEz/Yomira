# Cloud enhancement server

Runs Anime4K v4 A+A (HQ) on a rented GPU for Yomira's "Anime4K A+A (HQ) on the server" downloads.
Setup, costs, testing and limits: [docs/CLOUD_ANIME4K.md](../docs/CLOUD_ANIME4K.md).

- `worker/`: Cloudflare Worker (API, D1 job list, presigned R2 links, retries, budget).
- `gpu/`: the GPU job (`enhance.py`, ffmpeg + libplacebo + NVENC), its Dockerfile, the Modal app
  and the RunPod handler. `shaders/` holds the official Anime4K files (MIT, bloc97).
- `test/`: the whole pipeline on one machine, without any account (`run_local.sh`).

Deploy with the "Cloud enhancement" workflow (Actions → Run workflow).
