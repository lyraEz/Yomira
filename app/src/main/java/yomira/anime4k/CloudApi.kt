package yomira.anime4k

import com.hippo.unifile.UniFile
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import kotlinx.serialization.json.put
import kotlinx.serialization.json.putJsonObject
import logcat.LogPriority
import okhttp3.Call
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.RequestBody.Companion.toRequestBody
import okio.BufferedSink
import tachiyomi.core.common.util.system.logcat
import java.io.Closeable
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.nio.channels.FileChannel
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference
import kotlin.concurrent.thread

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

    // One TCP connection per piece: over HTTP/2 the pieces would share a single connection.
    private val pieceClient = client.newBuilder().protocols(listOf(Protocol.HTTP_1_1)).build()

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

    /**
     * Downloads the result to [target], continuing a partial download where it stopped. With a known
     * size the file comes in pieces over [connections] connections at once, which is faster when a
     * single connection cannot fill the phone's bandwidth. A side file lists the pieces written.
     */
    fun download(
        url: String,
        target: File,
        total: Long?,
        progress: (Long) -> Unit,
        stopped: () -> Boolean,
        pieceBytes: Long = PIECE_BYTES,
        connections: Int = CONNECTIONS,
    ) = download(url, { ResultFile.of(target) }, File(target.path + ".pieces"), total, progress, stopped, pieceBytes, connections)

    /**
     * The same into a file that [open] opens for writing at any position, such as one in the
     * download folder. [list] is the side file of the pieces written, kept where the app keeps its
     * own files.
     */
    fun download(
        url: String,
        open: () -> ResultFile,
        list: File,
        total: Long?,
        progress: (Long) -> Unit,
        stopped: () -> Boolean,
        pieceBytes: Long = PIECE_BYTES,
        connections: Int = CONNECTIONS,
    ) {
        if (total == null || total <= pieceBytes) return open().use { downloadStream(url, it, total, progress, stopped) }
        try {
            open().use { downloadPieces(url, it, list, total, progress, stopped, pieceBytes, connections) }
        } catch (e: RangesIgnored) {
            logcat(LogPriority.WARN) { "Cloud Anime4K: ${e.message}, downloading over one connection" }
            // Nothing is kept. The list is emptied first, so stopping anywhere here starts over
            // instead of taking a full-size file for a complete one.
            list.writeText("")
            open().use {
                it.setLength(0)
                list.delete()
                downloadStream(url, it, total, progress, stopped)
            }
        }
    }

    private fun downloadPieces(
        url: String,
        file: ResultFile,
        listFile: File,
        total: Long,
        progress: (Long) -> Unit,
        stopped: () -> Boolean,
        pieceBytes: Long,
        connections: Int,
    ) {
        val count = ((total + pieceBytes - 1) / pieceBytes).toInt()
        fun size(index: Int) = minOf(total, (index + 1) * pieceBytes) - index * pieceBytes
        val channel = file.channel
        val done = mutableSetOf<Int>()
        if (listFile.exists()) {
            listFile.readLines().mapNotNullTo(done) { line -> line.trim().toIntOrNull()?.takeIf { it in 0 until count } }
        } else {
            // No list: either nothing yet, or a file from a one-connection download, whose first
            // bytes are in order. The list is written before the file is extended to its full size,
            // so a full-size file without a list is always complete.
            var have = channel.size()
            if (have == total) return
            if (have > total) {
                // Not from this download (a result is never longer than its size): start over.
                file.setLength(0)
                have = 0
            }
            (0 until count).filterTo(done) { (it + 1) * pieceBytes <= have }
            listFile.writeText(done.joinToString("") { "$it\n" })
        }
        val left = ConcurrentLinkedQueue((0 until count).filterNot { it in done })
        val bytes = AtomicLong(done.sumOf { size(it) })
        val failure = AtomicReference<Throwable?>()
        val calls = ConcurrentHashMap.newKeySet<Call>()
        fun fail(e: Throwable) {
            if (failure.compareAndSet(null, e)) calls.forEach { it.cancel() }
        }
        if (channel.size() != total) file.setLength(total)
        val workers = List(minOf(connections, left.size)) { n ->
            thread(name = "cloud-download-$n") {
                try {
                    while (failure.get() == null) {
                        val index = left.poll() ?: break
                        val start = index * pieceBytes
                        val end = start + size(index) - 1
                        val call = pieceClient.newCall(Request.Builder().url(url).header("Range", "bytes=$start-$end").build())
                        calls += call
                        if (failure.get() != null) call.cancel()
                        call.execute().use { response ->
                            if (!response.isSuccessful) throw CloudHttpError(response.code, "download refused")
                            if (response.code != 206) throw RangesIgnored()
                            var position = start
                            val buffer = ByteArray(256 * 1024)
                            response.body.byteStream().use { input ->
                                while (position <= end) {
                                    val read = input.read(buffer, 0, minOf(buffer.size.toLong(), end + 1 - position).toInt())
                                    if (read < 0) break
                                    val chunk = ByteBuffer.wrap(buffer, 0, read)
                                    while (chunk.hasRemaining()) position += channel.write(chunk, position)
                                    bytes.addAndGet(read.toLong())
                                }
                            }
                            if (position != end + 1) throw IOException("piece $index of the result is incomplete")
                        }
                        calls -= call
                        synchronized(listFile) { listFile.appendText("$index\n") }
                    }
                } catch (e: Throwable) {
                    fail(e)
                }
            }
        }
        while (workers.any { it.isAlive }) {
            workers.first { it.isAlive }.join(500)
            progress(bytes.get())
            if (stopped()) fail(TransferStopped())
        }
        failure.get()?.let { throw it }
        val have = channel.size()
        if (have != total) throw IOException("download incomplete: $have of $total bytes")
        listFile.delete()
        progress(total)
    }

    private class RangesIgnored : IOException("the server ignored the range request")

    private fun downloadStream(url: String, file: ResultFile, total: Long?, progress: (Long) -> Unit, stopped: () -> Boolean) {
        val channel = file.channel
        val have = channel.size()
        if (total != null && have == total) return
        val request = Request.Builder().url(url).apply { if (have > 0) header("Range", "bytes=$have-") }.build()
        client.newCall(request).execute().use { response ->
            val append = response.code == 206
            if (!response.isSuccessful) throw CloudHttpError(response.code, "download refused")
            var written = if (append) have else 0L
            file.setLength(written)
            val buffer = ByteArray(256 * 1024)
            response.body.byteStream().use { input ->
                while (true) {
                    if (stopped()) throw TransferStopped()
                    val read = input.read(buffer)
                    if (read < 0) break
                    val chunk = ByteBuffer.wrap(buffer, 0, read)
                    while (chunk.hasRemaining()) written += channel.write(chunk, written)
                    progress(written)
                }
            }
        }
        val size = channel.size()
        if (total != null && size != total) throw IOException("download incomplete: $size of $total bytes")
    }

    companion object {
        const val PIECE_BYTES = 16L shl 20
        const val CONNECTIONS = 4
    }
}

/**
 * A file the result is written into at any position: one of the app's own, or one in the download
 * folder opened through the storage framework.
 */
interface ResultFile : Closeable {
    val channel: FileChannel

    /** Grows (with zeros) or shrinks the file to [length] bytes. */
    fun setLength(length: Long)

    companion object {
        fun of(file: File): ResultFile = object : ResultFile {
            private val raf = RandomAccessFile(file, "rw")
            override val channel: FileChannel get() = raf.channel
            override fun setLength(length: Long) = raf.setLength(length)
            override fun close() = raf.close()
        }
    }
}
