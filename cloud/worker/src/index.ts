/**
 * Yomira cloud enhancement API (Cloudflare Worker).
 *
 * The app asks for an episode processed with Anime4K v4 A+A (HQ). The Worker keeps the job list in
 * D1, hands the GPU (Modal or RunPod) presigned R2 links to read the source and write the result,
 * receives its progress, and gives the app a download link. Results stay in R2 for good and are keyed
 * by the source's content, so the same episode is never processed twice.
 *
 * The Worker never touches video bytes: the phone and the GPU talk to R2 directly.
 */
import { AwsClient } from "aws4fetch";

export interface Env {
  DB: D1Database;
  /** Comma-separated keys the app sends as "Authorization: Bearer <key>". */
  API_KEYS: string;
  R2_ACCOUNT_ID: string;
  R2_ACCESS_KEY_ID: string;
  R2_SECRET_ACCESS_KEY: string;
  /** Only for local tests (an S3-compatible server); R2's own endpoint otherwise. */
  R2_ENDPOINT?: string;
  RAW_BUCKET: string;
  OUT_BUCKET: string;
  /** "modal" (or any HTTP endpoint taking {token, job}) or "runpod". */
  GPU_PROVIDER: string;
  GPU_TRIGGER_URL?: string;
  TRIGGER_TOKEN?: string;
  RUNPOD_API_KEY?: string;
  RUNPOD_ENDPOINT_ID?: string;
  /** Signs the per-job tokens the GPU uses to report back. */
  CALLBACK_SECRET: string;
  /** Public URL of this Worker, for the GPU callbacks started by the cron. */
  PUBLIC_URL?: string;
  MAX_ACTIVE?: string;
  MAX_ATTEMPTS?: string;
  MONTHLY_GPU_HOURS?: string;
  /** "60": smoother motion jobs are interpolated to 60 fps instead of twice the source rate. */
  SMOOTH_FPS?: string;
}

/** Raise when the GPU command changes (shaders, encoder settings): older results are not reused. */
const ENGINE_VERSION = 1;
const PRESETS = new Set(["AA_HQ"]);
/** Stored preset of a job that also gets RIFE frame interpolation (twice the frame rate). */
const SMOOTH_SUFFIX = "+RIFE2X";
/** The same, interpolated to 60 fps (23.976 fps sources: 59.94) to match a 60 Hz screen. */
const SMOOTH60_SUFFIX = "+RIFE60";
const isSmooth = (preset: string) => preset.endsWith(SMOOTH_SUFFIX) || preset.endsWith(SMOOTH60_SUFFIX);
const basePreset = (preset: string) => preset.replace(SMOOTH60_SUFFIX, "").replace(SMOOTH_SUFFIX, "");
const EXTENSIONS = new Set(["mkv", "mp4", "webm", "ts", "m4v", "avi"]);
const MAX_SOURCE_BYTES = 8 * 1024 ** 3;
const STALE_MS = 20 * 60 * 1000;
const UPLOAD_LINK_S = 6 * 3600;
const GPU_LINK_S = 24 * 3600;
const DOWNLOAD_LINK_S = 12 * 3600;
/** The GPU uploads the result in parts of this size, several at once (R2 wants equal parts). */
const PART_BYTES = 64 * 1024 * 1024;
const MAX_PARTS = 120;

type Status = "awaiting_upload" | "queued" | "processing" | "done" | "failed";

interface Job {
  id: string;
  cache_key: string;
  preset: string;
  max_height: number;
  source_type: "upload" | "url";
  source_sha256: string | null;
  source_size: number | null;
  source_ext: string | null;
  source_url: string | null;
  source_headers: string | null;
  title: string | null;
  status: Status;
  stage: string | null;
  progress: number;
  eta_seconds: number | null;
  fps: number | null;
  error: string | null;
  attempts: number;
  out_key: string | null;
  out_size: number | null;
  out_width: number | null;
  out_height: number | null;
  gpu_seconds: number | null;
  gpu_info: string | null;
  origin: string | null;
  created_at: number;
  updated_at: number;
  heartbeat_at: number | null;
  finished_at: number | null;
}

class HttpError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export default {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    try {
      return await route(request, env, ctx);
    } catch (e) {
      if (e instanceof HttpError) return json({ error: e.message }, e.status);
      console.error(e);
      return json({ error: "internal error" }, 500);
    }
  },

  async scheduled(_event: ScheduledController, env: Env, ctx: ExecutionContext): Promise<void> {
    ctx.waitUntil(maintenance(env));
  },
};

async function route(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, "");
  const method = request.method;

  // GPU callbacks carry their own per-job token.
  const gpu = path.match(/^\/v1\/gpu\/(progress|done|failed)$/);
  if (gpu && method === "POST") return gpuCallback(gpu[1] as "progress" | "done" | "failed", request, env, ctx);

  if (path === "" || path === "/") return json({ service: "yomira-a4k", ok: true });

  await requireApiKey(request, env);

  if (path === "/v1/jobs" && method === "POST") return createJob(request, env, ctx);
  const one = path.match(/^\/v1\/jobs\/([0-9a-f]{32})$/);
  if (one && method === "GET") return json(await view(env, await getJob(env, one[1])));
  const uploaded = path.match(/^\/v1\/jobs\/([0-9a-f]{32})\/uploaded$/);
  if (uploaded && method === "POST") return markUploaded(uploaded[1], env, url.origin);
  if (path === "/v1/health" && method === "GET") return json(await health(env));
  if (path === "/v1/probe" && method === "POST") return json(await probeGpu(env));
  throw new HttpError(404, "not found");
}

// --- App API ------------------------------------------------------------------------------------

async function createJob(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
  const body = (await request.json().catch(() => null)) as Record<string, any> | null;
  if (!body || typeof body !== "object") throw new HttpError(400, "JSON body expected");
  const preset = String(body.preset ?? "AA_HQ");
  if (!PRESETS.has(preset)) throw new HttpError(400, `unknown preset ${preset}`);
  // Smoother motion is a different result: it gets its own job, cache entry and R2 object.
  const smoothSuffix = env.SMOOTH_FPS === "60" ? SMOOTH60_SUFFIX : SMOOTH_SUFFIX;
  const storedPreset = body.interpolate === true ? preset + smoothSuffix : preset;
  const maxHeight = Number(body.maxHeight ?? 2160);
  if (!Number.isInteger(maxHeight) || maxHeight < 480 || maxHeight > 2160) throw new HttpError(400, "maxHeight must be 480-2160");
  const title = typeof body.title === "string" ? body.title.slice(0, 200) : null;
  const source = body.source ?? {};

  let sourceKey: string;
  let fields: Partial<Job>;
  if (source.type === "upload") {
    const sha = String(source.sha256 ?? "").toLowerCase();
    if (!/^[0-9a-f]{64}$/.test(sha)) throw new HttpError(400, "source.sha256 must be 64 hex characters");
    const size = Number(source.size);
    if (!Number.isInteger(size) || size <= 0 || size > MAX_SOURCE_BYTES) throw new HttpError(400, "source.size out of range");
    const ext = String(source.ext ?? "mkv").toLowerCase();
    if (!EXTENSIONS.has(ext)) throw new HttpError(400, `unsupported extension ${ext}`);
    sourceKey = `sha256:${sha}`;
    fields = { source_type: "upload", source_sha256: sha, source_size: size, source_ext: ext };
  } else if (source.type === "url") {
    const link = String(source.url ?? "");
    if (!/^https?:\/\/[^\s]+$/.test(link)) throw new HttpError(400, "source.url must be http(s)");
    const headers = cleanHeaders(source.headers);
    sourceKey = `url:${await sha256Hex(link)}`;
    fields = { source_type: "url", source_url: link, source_headers: JSON.stringify(headers) };
  } else {
    throw new HttpError(400, 'source.type must be "upload" or "url"');
  }

  const cacheKey = `${storedPreset}:${maxHeight}:e${ENGINE_VERSION}:${sourceKey}`;
  const id = (await sha256Hex(cacheKey)).slice(0, 32);
  const origin = new URL(request.url).origin;
  const now = Date.now();
  const existing = await findJob(env, id);

  if (existing && existing.status !== "failed") {
    // Same content, preset and size: reuse (done) or join (in progress). Nothing runs twice.
    if (existing.status === "awaiting_upload" && fields.source_size !== existing.source_size) {
      await env.DB.prepare("UPDATE jobs SET source_size = ?, updated_at = ? WHERE id = ?").bind(fields.source_size, now, id).run();
    }
    return json(await view(env, (await findJob(env, id))!));
  }

  const status: Status = fields.source_type === "upload" ? "awaiting_upload" : "queued";
  if (existing) {
    // A failed job asked again: start over with a fresh attempt count.
    await env.DB.prepare(
      `UPDATE jobs SET status = ?, stage = NULL, progress = 0, eta_seconds = NULL, fps = NULL, error = NULL,
       attempts = 0, source_url = ?, source_headers = ?, source_size = COALESCE(?, source_size), title = COALESCE(?, title),
       origin = ?, updated_at = ?, heartbeat_at = NULL, finished_at = NULL WHERE id = ?`,
    )
      .bind(status, fields.source_url ?? null, fields.source_headers ?? null, fields.source_size ?? null, title, origin, now, id)
      .run();
  } else {
    await env.DB.prepare(
      `INSERT INTO jobs (id, cache_key, preset, max_height, source_type, source_sha256, source_size, source_ext,
       source_url, source_headers, title, status, progress, attempts, origin, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?)`,
    )
      .bind(
        id, cacheKey, storedPreset, maxHeight, fields.source_type, fields.source_sha256 ?? null, fields.source_size ?? null,
        fields.source_ext ?? null, fields.source_url ?? null, fields.source_headers ?? null, title, status, origin, now, now,
      )
      .run();
  }
  if (status === "queued") ctx.waitUntil(pump(env));
  return json(await view(env, (await findJob(env, id))!), existing ? 200 : 201);
}

async function markUploaded(id: string, env: Env, origin: string): Promise<Response> {
  const job = await getJob(env, id);
  if (job.status !== "awaiting_upload") return json(await view(env, job));
  const head = await r2(env).fetch(objectUrl(env, env.RAW_BUCKET, rawKey(job)), { method: "HEAD" });
  if (!head.ok) throw new HttpError(409, "the upload is not in R2 yet");
  const size = Number(head.headers.get("content-length"));
  if (job.source_size && size !== job.source_size) throw new HttpError(409, `uploaded ${size} bytes, expected ${job.source_size}`);
  await env.DB.prepare("UPDATE jobs SET status = 'queued', origin = ?, updated_at = ? WHERE id = ? AND status = 'awaiting_upload'")
    .bind(origin, Date.now(), id)
    .run();
  await pump(env);
  return json(await view(env, await getJob(env, id)));
}

async function view(env: Env, job: Job): Promise<Record<string, unknown>> {
  const out: Record<string, unknown> = {
    id: job.id,
    status: job.status,
    stage: job.stage,
    progress: job.status === "done" ? 1 : job.progress,
    etaSeconds: job.eta_seconds,
    fps: job.fps,
    error: job.error,
    attempts: job.attempts,
    title: job.title,
    interpolate: isSmooth(job.preset),
    interpolateFps: job.preset.endsWith(SMOOTH60_SUFFIX) ? 60 : null,
    width: job.out_width,
    height: job.out_height,
    size: job.out_size,
    queuePosition: null as number | null,
  };
  if (job.status === "awaiting_upload") {
    out.uploadUrl = await presign(env, "PUT", env.RAW_BUCKET, rawKey(job), UPLOAD_LINK_S);
  }
  if (job.status === "queued") {
    const ahead = await env.DB.prepare("SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued' AND created_at < ?")
      .bind(job.created_at)
      .first<{ n: number }>();
    out.queuePosition = (ahead?.n ?? 0) + 1;
  }
  if (job.status === "done" && job.out_key) {
    out.downloadUrl = await presign(env, "GET", env.OUT_BUCKET, job.out_key, DOWNLOAD_LINK_S);
  }
  return out;
}

async function health(env: Env) {
  const counts = await env.DB.prepare("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").all<{ status: string; n: number }>();
  return {
    ok: true,
    provider: env.GPU_PROVIDER,
    jobs: Object.fromEntries(counts.results.map((r) => [r.status, r.n])),
    gpuHoursThisMonth: Math.round((await gpuSecondsThisMonth(env)) / 36) / 100,
    monthlyGpuHoursLimit: Number(env.MONTHLY_GPU_HOURS ?? 20),
  };
}

// --- GPU ----------------------------------------------------------------------------------------

/** Starts queued jobs while fewer than MAX_ACTIVE run and the monthly budget allows. */
async function pump(env: Env, fallbackOrigin?: string): Promise<void> {
  const maxActive = Number(env.MAX_ACTIVE ?? 2);
  for (;;) {
    const active = await env.DB.prepare("SELECT COUNT(*) AS n FROM jobs WHERE status = 'processing'").first<{ n: number }>();
    if ((active?.n ?? 0) >= maxActive) return;
    const job = await env.DB.prepare("SELECT * FROM jobs WHERE status = 'queued' ORDER BY created_at LIMIT 1").first<Job>();
    if (!job) return;
    const limitHours = Number(env.MONTHLY_GPU_HOURS ?? 20);
    if ((await gpuSecondsThisMonth(env)) >= limitHours * 3600) {
      await finish(env, job.id, "failed", { error: `monthly GPU limit of ${limitHours} h reached (MONTHLY_GPU_HOURS)` });
      continue;
    }
    const attempt = job.attempts + 1;
    const now = Date.now();
    const claimed = await env.DB.prepare(
      `UPDATE jobs SET status = 'processing', stage = 'dispatched', attempts = ?, progress = 0, eta_seconds = NULL,
       fps = NULL, error = NULL, updated_at = ?, heartbeat_at = ? WHERE id = ? AND status = 'queued'`,
    )
      .bind(attempt, now, now, job.id)
      .run();
    if (!claimed.meta.changes) continue;
    try {
      await dispatch(env, { ...job, attempts: attempt }, env.PUBLIC_URL || job.origin || fallbackOrigin || "");
    } catch (e) {
      console.error("dispatch failed", e);
      await finish(env, job.id, "failed", { error: `could not start the GPU: ${(e as Error).message}`.slice(0, 500) });
    }
  }
}

async function dispatch(env: Env, job: Job, origin: string): Promise<void> {
  if (!origin) throw new Error("PUBLIC_URL is not set");
  const outKey = outputKey(job);
  const source =
    job.source_type === "upload"
      ? { type: "upload", url: await presign(env, "GET", env.RAW_BUCKET, rawKey(job), GPU_LINK_S) }
      : { type: "url", url: job.source_url, headers: JSON.parse(job.source_headers || "{}") };
  const payload = {
    id: job.id,
    attempt: job.attempts,
    preset: basePreset(job.preset),
    interpolate: isSmooth(job.preset),
    // 0: twice the source rate.
    interpolateFps: job.preset.endsWith(SMOOTH60_SUFFIX) ? 60 : 0,
    maxHeight: job.max_height,
    source,
    output: {
      url: await presign(env, "PUT", env.OUT_BUCKET, outKey, GPU_LINK_S),
      contentType: "video/x-matroska",
      multipart: await startMultipart(env, outKey),
    },
    callback: { url: `${origin}/v1/gpu`, token: await callbackToken(env, job.id, job.attempts) },
  };
  if (env.GPU_PROVIDER === "runpod") {
    const response = await fetch(`https://api.runpod.ai/v2/${env.RUNPOD_ENDPOINT_ID}/run`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.RUNPOD_API_KEY}`, "Content-Type": "application/json" },
      // RunPod stops a job after 10 min by default.
      body: JSON.stringify({ input: payload, policy: { executionTimeout: 4 * 3600 * 1000 } }),
    });
    if (!response.ok) throw new Error(`RunPod answered ${response.status}: ${(await response.text()).slice(0, 200)}`);
  } else {
    const response = await fetch(env.GPU_TRIGGER_URL!, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token: env.TRIGGER_TOKEN, job: payload }),
    });
    const answer = (await response.json().catch(() => ({}))) as { ok?: boolean; error?: string };
    if (!response.ok || !answer.ok) throw new Error(`trigger answered ${response.status}: ${answer.error ?? "no ok"}`);
  }
  await env.DB.prepare("UPDATE jobs SET out_key = ? WHERE id = ?").bind(outKey, job.id).run();
}

async function probeGpu(env: Env) {
  if (env.GPU_PROVIDER === "runpod") {
    const response = await fetch(`https://api.runpod.ai/v2/${env.RUNPOD_ENDPOINT_ID}/runsync`, {
      method: "POST",
      headers: { Authorization: `Bearer ${env.RUNPOD_API_KEY}`, "Content-Type": "application/json" },
      body: JSON.stringify({ input: { probe: true } }),
    });
    return { status: response.status, result: await response.json().catch(() => null) };
  }
  const response = await fetch(env.GPU_TRIGGER_URL!, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: env.TRIGGER_TOKEN, probe: true }),
  });
  return { status: response.status, result: await response.json().catch(() => null) };
}

async function gpuCallback(event: "progress" | "done" | "failed", request: Request, env: Env, ctx: ExecutionContext) {
  const body = (await request.json().catch(() => null)) as Record<string, any> | null;
  if (!body || typeof body.id !== "string") throw new HttpError(400, "bad callback");
  const job = await getJob(env, body.id);
  const attempt = Number(body.attempt);
  const expected = await callbackToken(env, job.id, attempt);
  const given = (request.headers.get("Authorization") ?? "").replace(/^Bearer\s+/i, "");
  if (!(await safeEqual(given, expected))) throw new HttpError(401, "bad token");
  // A late message from an older attempt, or about a job already settled, changes nothing.
  if (attempt !== job.attempts || job.status !== "processing") return json({ ok: true, ignored: true });

  const now = Date.now();
  if (event === "progress") {
    await env.DB.prepare(
      `UPDATE jobs SET stage = ?, progress = ?, eta_seconds = ?, fps = ?, out_width = COALESCE(?, out_width),
       out_height = COALESCE(?, out_height), heartbeat_at = ?, updated_at = ? WHERE id = ?`,
    )
      .bind(
        String(body.stage ?? "processing").slice(0, 32), clamp01(Number(body.progress)), intOrNull(body.etaSeconds),
        numOrNull(body.fps), intOrNull(body.width), intOrNull(body.height), now, now, job.id,
      )
      .run();
    return json({ ok: true });
  }
  if (event === "done") {
    if (body.multipart) {
      const error = await completeMultipart(env, job.out_key ?? outputKey(job), body.multipart);
      if (error) {
        await finish(env, job.id, "failed", { error: `could not finish the upload: ${error}`.slice(0, 500) });
        ctx.waitUntil(pump(env, new URL(request.url).origin));
        return json({ ok: true });
      }
    }
    const head = await r2(env).fetch(objectUrl(env, env.OUT_BUCKET, job.out_key ?? outputKey(job)), { method: "HEAD" });
    if (!head.ok) {
      await finish(env, job.id, "failed", { error: "the GPU said done but the result is not in R2" });
    } else {
      await finish(env, job.id, "done", {
        size: Number(head.headers.get("content-length")),
        width: intOrNull(body.width),
        height: intOrNull(body.height),
        seconds: numOrNull(body.seconds),
        info: JSON.stringify({
          gpu: body.gpu,
          vulkan: body.vulkan,
          encoder: body.encoder,
          sha256: body.sha256,
          pieces: intOrNull(body.pieces),
          wallSeconds: numOrNull(body.wallSeconds),
          // Seconds per stage (download, plan, pieces, join, upload) and RIFE's split, for tuning.
          timeline: body.timeline && typeof body.timeline === "object" ? body.timeline : undefined,
        }),
      });
      if (job.source_type === "upload") ctx.waitUntil(r2(env).fetch(objectUrl(env, env.RAW_BUCKET, rawKey(job)), { method: "DELETE" }).then(() => {}));
    }
  } else {
    await finish(env, job.id, "failed", { error: String(body.error ?? "unknown error").slice(0, 1000), seconds: numOrNull(body.seconds) });
  }
  ctx.waitUntil(pump(env, new URL(request.url).origin));
  return json({ ok: true });
}

async function finish(
  env: Env,
  id: string,
  status: "done" | "failed",
  extra: { error?: string; size?: number; width?: number | null; height?: number | null; seconds?: number | null; info?: string },
) {
  const now = Date.now();
  await env.DB.prepare(
    `UPDATE jobs SET status = ?, stage = NULL, error = ?, progress = CASE WHEN ? = 'done' THEN 1 ELSE progress END,
     eta_seconds = NULL, out_size = COALESCE(?, out_size), out_width = COALESCE(?, out_width), out_height = COALESCE(?, out_height),
     gpu_seconds = COALESCE(gpu_seconds, 0) + COALESCE(?, 0), gpu_info = COALESCE(?, gpu_info),
     source_headers = NULL, finished_at = ?, updated_at = ? WHERE id = ?`,
  )
    .bind(status, extra.error ?? null, status, extra.size ?? null, extra.width ?? null, extra.height ?? null, extra.seconds ?? null,
      extra.info ?? null, now, now, id)
    .run();
}

/** Every 10 minutes: retries jobs whose GPU went silent, forgets abandoned uploads, starts queued jobs. */
async function maintenance(env: Env) {
  const now = Date.now();
  const maxAttempts = Number(env.MAX_ATTEMPTS ?? 2);
  const stale = await env.DB.prepare("SELECT * FROM jobs WHERE status = 'processing' AND heartbeat_at < ?").bind(now - STALE_MS).all<Job>();
  for (const job of stale.results) {
    if (job.attempts < maxAttempts) {
      await env.DB.prepare("UPDATE jobs SET status = 'queued', stage = NULL, updated_at = ? WHERE id = ? AND status = 'processing'")
        .bind(now, job.id)
        .run();
    } else {
      await finish(env, job.id, "failed", { error: "the GPU stopped answering (timeout, out of memory or the container was stopped)" });
    }
  }
  await env.DB.prepare("DELETE FROM jobs WHERE status = 'awaiting_upload' AND updated_at < ?").bind(now - 2 * 24 * 3600 * 1000).run();
  await pump(env);
}

// --- R2 (S3 API) ------------------------------------------------------------------------------

function r2(env: Env) {
  return new AwsClient({ accessKeyId: env.R2_ACCESS_KEY_ID, secretAccessKey: env.R2_SECRET_ACCESS_KEY, service: "s3", region: "auto" });
}

function objectUrl(env: Env, bucket: string, key: string): string {
  const endpoint = env.R2_ENDPOINT || `https://${env.R2_ACCOUNT_ID}.r2.cloudflarestorage.com`;
  return `${endpoint}/${bucket}/${key.split("/").map(encodeURIComponent).join("/")}`;
}

async function presign(
  env: Env,
  method: "GET" | "PUT",
  bucket: string,
  key: string,
  seconds: number,
  query: Record<string, string> = {},
): Promise<string> {
  const url = new URL(objectUrl(env, bucket, key));
  for (const [name, value] of Object.entries(query)) url.searchParams.set(name, value);
  url.searchParams.set("X-Amz-Expires", String(seconds));
  const signed = await r2(env).sign(new Request(url, { method }), { aws: { signQuery: true } });
  return signed.url;
}

/** Opens a multipart upload of the result and signs a link per part. Null when R2 refuses, and the
 * GPU then uses the single upload link. */
async function startMultipart(env: Env, key: string) {
  const response = await r2(env).fetch(`${objectUrl(env, env.OUT_BUCKET, key)}?uploads`, {
    method: "POST",
    headers: { "Content-Type": "video/x-matroska" },
  });
  const uploadId = (await response.text()).match(/<UploadId>([^<]+)<\/UploadId>/)?.[1];
  if (!response.ok || !uploadId) {
    console.error("multipart upload not started", response.status);
    return null;
  }
  const partUrls = await Promise.all(
    Array.from({ length: MAX_PARTS }, (_, i) =>
      presign(env, "PUT", env.OUT_BUCKET, key, GPU_LINK_S, { partNumber: String(i + 1), uploadId: decodeXml(uploadId) }),
    ),
  );
  return { uploadId: decodeXml(uploadId), partSize: PART_BYTES, partUrls };
}

/** Joins the parts the GPU uploaded. Returns an error message, or null when R2 has the object. */
async function completeMultipart(env: Env, key: string, given: unknown): Promise<string | null> {
  const { uploadId, parts } = (given ?? {}) as { uploadId?: unknown; parts?: unknown };
  if (typeof uploadId !== "string" || !Array.isArray(parts) || parts.length === 0 || parts.length > MAX_PARTS) {
    return "bad part list";
  }
  const xml = parts
    .map((p: any, i: number) => {
      if (Number(p?.partNumber) !== i + 1 || typeof p?.etag !== "string" || !/^"?[0-9A-Za-z-]+"?$/.test(p.etag)) return null;
      return `<Part><PartNumber>${i + 1}</PartNumber><ETag>${p.etag}</ETag></Part>`;
    });
  if (xml.includes(null)) return "bad part list";
  const url = new URL(objectUrl(env, env.OUT_BUCKET, key));
  url.searchParams.set("uploadId", uploadId);
  const response = await r2(env).fetch(url.toString(), {
    method: "POST",
    headers: { "Content-Type": "application/xml" },
    body: `<CompleteMultipartUpload>${xml.join("")}</CompleteMultipartUpload>`,
  });
  const text = await response.text();
  // S3 may answer 200 with an error inside.
  if (!response.ok || text.includes("<Error>")) return `R2 answered ${response.status}: ${text.slice(0, 200)}`;
  return null;
}

function decodeXml(text: string): string {
  return text.replace(/&quot;/g, '"').replace(/&apos;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
}

function rawKey(job: Job): string {
  return `${job.source_sha256}.${job.source_ext ?? "mkv"}`;
}

/** yomira-a4k/<preset>/<max height>/<id>.mkv: the id is derived from the source's content. */
function outputKey(job: Job): string {
  return `${job.preset}/${job.max_height}/${job.id}.mkv`;
}

// --- Helpers ----------------------------------------------------------------------------------

async function requireApiKey(request: Request, env: Env) {
  const given = (request.headers.get("Authorization") ?? "").replace(/^Bearer\s+/i, "");
  const keys = (env.API_KEYS ?? "").split(",").map((k) => k.trim()).filter((k) => k.length >= 16);
  for (const key of keys) if (await safeEqual(given, key)) return;
  throw new HttpError(401, "missing or wrong API key");
}

async function getJob(env: Env, id: string): Promise<Job> {
  const job = await findJob(env, id);
  if (!job) throw new HttpError(404, "job not found");
  return job;
}

function findJob(env: Env, id: string): Promise<Job | null> {
  return env.DB.prepare("SELECT * FROM jobs WHERE id = ?").bind(id).first<Job>();
}

async function gpuSecondsThisMonth(env: Env): Promise<number> {
  const start = new Date();
  start.setUTCDate(1);
  start.setUTCHours(0, 0, 0, 0);
  const row = await env.DB.prepare("SELECT COALESCE(SUM(gpu_seconds), 0) AS s FROM jobs WHERE finished_at >= ?")
    .bind(start.getTime())
    .first<{ s: number }>();
  return row?.s ?? 0;
}

function cleanHeaders(raw: unknown): Record<string, string> {
  const out: Record<string, string> = {};
  if (!raw || typeof raw !== "object") return out;
  for (const [k, v] of Object.entries(raw as Record<string, unknown>)) {
    if (/^[A-Za-z0-9-]{1,64}$/.test(k) && typeof v === "string" && v.length <= 4096 && !/[\r\n]/.test(v)) out[k] = v;
  }
  return out;
}

async function callbackToken(env: Env, id: string, attempt: number): Promise<string> {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(env.CALLBACK_SECRET), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${id}:${attempt}`));
  return hex(mac);
}

async function sha256Hex(text: string): Promise<string> {
  return hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text)));
}

function hex(buffer: ArrayBuffer): string {
  return [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function safeEqual(a: string, b: string): Promise<boolean> {
  const [x, y] = await Promise.all([sha256Hex(a), sha256Hex(b)]);
  const ex = new TextEncoder().encode(x);
  const ey = new TextEncoder().encode(y);
  return crypto.subtle.timingSafeEqual(ex, ey) && a.length > 0;
}

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" } });
}

const clamp01 = (n: number) => (Number.isFinite(n) ? Math.min(1, Math.max(0, n)) : 0);
const intOrNull = (v: unknown) => (Number.isFinite(Number(v)) && v !== null && v !== undefined ? Math.round(Number(v)) : null);
const numOrNull = (v: unknown) => (Number.isFinite(Number(v)) && v !== null && v !== undefined ? Number(v) : null);
