package yomira.anime4k

import com.hippo.unifile.UniFile
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonObject
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okio.BufferedSink
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.util.concurrent.TimeUnit

/** A job on the cloud server, as GET /v1/jobs/{id} returns it (cloud/worker/src/index.ts). */
@Serializable
data class CloudJob(
    val id: String,
    /** awaiting_upload, queued, processing, done or failed. */
    val status: String,
    /** While processing: dispatched, starting, downloading, processing or uploading. */
    val stage: String? = null,
    val progress: Double = 0.0,
    val etaSeconds: Long? = null,
    val fps: Double? = null,
    val error: String? = null,
    val width: Int? = null,
    val height: Int? = null,
    val size: Long? = null,
    val queuePosition: Int? = null,
    val uploadUrl: String? = null,
    val downloadUrl: String? = null,
)

/** The server answered with an error. 4xx (except 408/409/429) will not get better by retrying. */
class CloudHttpError(val code: Int, message: String) : IOException("server error $code: $message") {
    val retryable: Boolean get() = code >= 500 || code == 408 || code == 409 || code == 429
}

/** Thrown from inside a transfer when the job was paused or the worker stopped. */
class TransferStopped : IOException("stopped")

/**
 * Client of the cloud enhancement Worker. The video itself goes straight between the phone and R2
 * through presigned links; the Worker only sees small JSON requests.
 */
class CloudApi(baseUrl: String, key: String) {

    private val key = key.trim()

    private val base = baseUrl.trim().trimEnd('/')
    private val json = Json { ignoreUnknownKeys = true }
    private val jsonType = "application/json".toMediaType()

    // A plain client: the source's interceptors (user agents, Cloudflare challenges) have no business here.
    private val client = OkHttpClient.Builder()
        .connectTimeout(30, TimeUnit.SECONDS)
        .readTimeout(90, TimeUnit.SECONDS)
        .writeTimeout(90, TimeUnit.SECONDS)
        .build()

    fun create(sha256: String, size: Long, extension: String, maxHeight: Int, title: String, smooth: Boolean = false): CloudJob {
        val body = buildJsonObject {
            put("preset", "AA_HQ")
            put("maxHeight", maxHeight)
            if (smooth) put("interpolate", true)
            put("title", title)
            putJsonObject("source") {
                put("type", "upload")
                put("sha256", sha256)
                put("size", size)
                put("ext", extension)
            }
        }
        return call(Request.Builder().url("$base/v1/jobs").post(body.toString().toRequestBody(jsonType)))
    }

    fun get(id: String): CloudJob = call(Request.Builder().url("$base/v1/jobs/$id").get())

    fun markUploaded(id: String): CloudJob =
        call(Request.Builder().url("$base/v1/jobs/$id/uploaded").post(ByteArray(0).toRequestBody(jsonType)))

    /** GET /v1/health as text, for the "test connection" setting. */
    fun health(): String {
        client.newCall(Request.Builder().url("$base/v1/health").header("Authorization", "Bearer $key").build()).execute().use {
            val text = it.body.string()
            if (!it.isSuccessful) throw CloudHttpError(it.code, text.take(200))
            return text
        }
    }

    private fun call(builder: Request.Builder): CloudJob {
        val request = builder.header("Authorization", "Bearer $key").build()
        client.newCall(request).execute().use { response ->
            val text = response.body.string()
            if (!response.isSuccessful) {
                val message = runCatching { json.parseToJsonElement(text).jsonObject["error"]?.jsonPrimitive?.content }.getOrNull()
                throw CloudHttpError(response.code, message ?: text.take(200))
            }
            return json.decodeFromString(CloudJob.serializer(), text)
        }
    }

    /** PUTs the downloaded episode to its presigned R2 link. [progress] gets the bytes sent so far. */
    fun upload(url: String, file: UniFile, size: Long, progress: (Long) -> Unit, stopped: () -> Boolean) {
        val body = object : RequestBody() {
            override fun contentType() = "application/octet-stream".toMediaType()
            override fun contentLength() = size

            override fun writeTo(sink: BufferedSink) {
                val buffer = ByteArray(256 * 1024)
                var sent = 0L
                file.openInputStream().use { input ->
                    while (true) {
                        if (stopped()) throw TransferStopped()
                        val read = input.read(buffer)
                        if (read < 0) break
                        sink.write(buffer, 0, read)
                        sent += read
                        progress(sent)
                    }
                }
            }
        }
        client.newCall(Request.Builder().url(url).put(body).build()).execute().use {
            if (!it.isSuccessful) throw CloudHttpError(it.code, "upload refused: ${it.body.string().take(200)}")
        }
    }

    /** Downloads the result to [target], continuing a partial file where it stopped. */
    fun download(url: String, target: File, total: Long?, progress: (Long) -> Unit, stopped: () -> Boolean) {
        val have = target.length()
        if (total != null && have == total) return
        val request = Request.Builder().url(url).apply { if (have > 0) header("Range", "bytes=$have-") }.build()
        client.newCall(request).execute().use { response ->
            val append = response.code == 206
            if (!response.isSuccessful) throw CloudHttpError(response.code, "download refused")
            RandomAccessFile(target, "rw").use { out ->
                var written = if (append) have else 0L
                out.setLength(written)
                out.seek(written)
                val buffer = ByteArray(256 * 1024)
                response.body.byteStream().use { input ->
                    while (true) {
                        if (stopped()) throw TransferStopped()
                        val read = input.read(buffer)
                        if (read < 0) break
                        out.write(buffer, 0, read)
                        written += read
                        progress(written)
                    }
                }
            }
        }
        if (total != null && target.length() != total) throw IOException("download incomplete: ${target.length()} of $total bytes")
    }
}
