package yomira

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.int
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive
import org.junit.jupiter.api.AfterEach
import org.junit.jupiter.api.Assertions.assertArrayEquals
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import org.junit.jupiter.api.assertThrows
import org.junit.jupiter.api.io.TempDir
import yomira.anime4k.CloudApi
import yomira.anime4k.CloudHttpError
import yomira.anime4k.EnhanceJob
import yomira.anime4k.EnhancedDownloads
import java.io.File
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import kotlin.concurrent.thread

/** CloudApi against a stand-in of the Worker (cloud/worker), on a local HTTP server. */
class CloudApiTest {

    private val handlers = mutableMapOf<String, (method: String, body: String, auth: String?, range: String?) -> Pair<Int, ByteArray>>()
    private val requests = mutableListOf<String>()
    private val server = ServerSocket(0, 50, InetAddress.getLoopbackAddress())
    private val base = "http://127.0.0.1:${server.localPort}"
    private val key = "test-key-0123456789"

    // A minimal HTTP/1.1 server (unit tests run against android.jar, without the JDK's HttpServer).
    // A client may close its connection before reading the whole answer (a cancelled piece, or a
    // 200 to a range request); that ends only this connection, not the server.
    init {
        thread(isDaemon = true) {
            while (!server.isClosed) {
                val socket = runCatching { server.accept() }.getOrNull() ?: break
                runCatching { socket.use(::serve) }
            }
        }
    }

    private fun serve(client: Socket) {
        val input = client.getInputStream().buffered()
        fun line() = generateSequence { input.read().takeIf { it >= 0 } }
            .takeWhile { it != '\n'.code }.map { it.toChar() }.joinToString("").trimEnd('\r')
        val (method, path) = line().split(" ")
        val headers = generateSequence { line().takeIf { it.isNotEmpty() } }
            .associate { it.substringBefore(':').lowercase() to it.substringAfter(':').trim() }
        val body = ByteArray(headers["content-length"]?.toInt() ?: 0).also { input.readNBytesCompat(it) }.decodeToString()
        requests += "$method $path $body"
        val handler = handlers.entries.firstOrNull { path.substringBefore('?') == it.key }?.value
        val (code, bytes) = handler?.invoke(method, body, headers["authorization"], headers["range"]) ?: (404 to ByteArray(0))
        val out = client.getOutputStream()
        out.write("HTTP/1.1 $code X\r\nContent-Length: ${bytes.size}\r\nConnection: close\r\n\r\n".toByteArray())
        out.write(bytes)
        out.flush()
    }

    private fun java.io.InputStream.readNBytesCompat(target: ByteArray) {
        var read = 0
        while (read < target.size) {
            val n = read(target, read, target.size - read)
            if (n < 0) break
            read += n
        }
    }

    @AfterEach
    fun stop() = server.close()

    private fun respond(path: String, handler: (method: String, body: String, auth: String?, range: String?) -> Pair<Int, ByteArray>) {
        handlers[path] = handler
    }

    @Test
    fun `create sends the source hash, size and limit with the key, and reads the job`() {
        respond("/v1/jobs") { method, _, auth, _ ->
            if (method == "POST" && auth == "Bearer $key") {
                200 to """{"id":"abc","status":"awaiting_upload","uploadUrl":"https://r2/put","progress":0,"extra":1}""".toByteArray()
            } else {
                401 to """{"error":"missing or wrong API key"}""".toByteArray()
            }
        }
        val job = CloudApi("$base/", " $key ").create("a".repeat(64), 1234, "mkv", 1440, "Show \"quoted\" · Ep 1")
        assertEquals("awaiting_upload", job.status)
        assertEquals("https://r2/put", job.uploadUrl)

        val sent = Json.parseToJsonElement(requests.single().substringAfter("/v1/jobs ")).jsonObject
        assertEquals("AA_HQ", sent["preset"]!!.jsonPrimitive.content)
        assertEquals(1440, sent["maxHeight"]!!.jsonPrimitive.int)
        assertEquals("Show \"quoted\" · Ep 1", sent["title"]!!.jsonPrimitive.content)
        val source = sent["source"]!!.jsonObject
        assertEquals("upload", source["type"]!!.jsonPrimitive.content)
        assertEquals(1234, source["size"]!!.jsonPrimitive.int)
    }

    @Test
    fun `server errors carry the message and say whether retrying helps`() {
        respond("/v1/jobs/x") { _, _, _, _ -> 401 to """{"error":"missing or wrong API key"}""".toByteArray() }
        respond("/v1/jobs/y") { _, _, _, _ -> 503 to "busy".toByteArray() }
        val wrongKey = assertThrows<CloudHttpError> { CloudApi(base, key).get("x") }
        assertEquals(401, wrongKey.code)
        assertTrue(wrongKey.message!!.contains("missing or wrong API key"))
        assertFalse(wrongKey.retryable)
        assertTrue(assertThrows<CloudHttpError> { CloudApi(base, key).get("y") }.retryable)
    }

    @Test
    fun `download continues a partial file with a range request`(@TempDir dir: File) {
        val content = ByteArray(700_000) { (it % 251).toByte() }
        respond("/result.mkv") { _, _, _, range ->
            val start = range?.removePrefix("bytes=")?.substringBefore('-')?.toInt()
            if (start == null) 200 to content else 206 to content.copyOfRange(start, content.size)
        }
        val target = File(dir, "result.mkv.part").apply { writeBytes(content.copyOfRange(0, 300_000)) }
        var last = 0L
        CloudApi(base, key).download("$base/result.mkv", target, content.size.toLong(), { last = it }, { false })
        assertArrayEquals(content, target.readBytes())
        assertEquals(content.size.toLong(), last)
        assertTrue(requests.last().startsWith("GET /result.mkv"))
    }

    private fun serveRanges(content: ByteArray, honourRanges: Boolean = true) = respond("/result.mkv") { _, _, _, range ->
        val bounds = range?.removePrefix("bytes=")?.split('-')
        if (bounds == null || !honourRanges) {
            200 to content
        } else {
            val end = bounds[1].toIntOrNull()?.plus(1) ?: content.size
            206 to content.copyOfRange(bounds[0].toInt(), end)
        }
    }

    private fun ranges() = requests.filter { it.startsWith("GET /result.mkv") }

    @Test
    fun `download fetches the pieces over several connections`(@TempDir dir: File) {
        val content = ByteArray(700_000) { (it * 7 % 253).toByte() }
        val seen = mutableListOf<String?>()
        respond("/result.mkv") { _, _, _, range ->
            seen += range
            val (start, end) = range!!.removePrefix("bytes=").split('-').map { it.toInt() }
            206 to content.copyOfRange(start, end + 1)
        }
        val target = File(dir, "result.mkv.part")
        var last = 0L
        CloudApi(base, key).download("$base/result.mkv", target, content.size.toLong(), { last = it }, { false }, 100_000, 3)
        assertArrayEquals(content, target.readBytes())
        assertEquals(content.size.toLong(), last)
        assertEquals((0 until 7).map { "bytes=${it * 100_000}-${minOf(700_000, (it + 1) * 100_000) - 1}" }.toSet(), seen.toSet())
        assertFalse(File(dir, "result.mkv.part.pieces").exists())
    }

    @Test
    fun `download in pieces fetches only the pieces not written yet`(@TempDir dir: File) {
        val content = ByteArray(450_000) { (it % 241).toByte() }
        serveRanges(content)
        val target = File(dir, "result.mkv.part").apply {
            writeBytes(ByteArray(content.size))
            java.io.RandomAccessFile(this, "rw").use {
                it.seek(100_000)
                it.write(content, 100_000, 100_000)
            }
        }
        File(dir, "result.mkv.part.pieces").writeText("1\n")
        CloudApi(base, key).download("$base/result.mkv", target, content.size.toLong(), {}, { false }, 100_000, 2)
        assertArrayEquals(content, target.readBytes())
        assertEquals(4, ranges().size)
        assertFalse(ranges().any { it.contains("100000") })
    }

    @Test
    fun `download in pieces continues a file from a one-connection download`(@TempDir dir: File) {
        val content = ByteArray(450_000) { (it % 239).toByte() }
        serveRanges(content)
        val target = File(dir, "result.mkv.part").apply { writeBytes(content.copyOfRange(0, 250_000)) }
        CloudApi(base, key).download("$base/result.mkv", target, content.size.toLong(), {}, { false }, 100_000, 2)
        assertArrayEquals(content, target.readBytes())
        // Pieces 0 and 1 were complete; piece 2 was only half there, so it is fetched again.
        assertEquals(3, ranges().size)
    }

    @Test
    fun `download falls back to one connection when ranges are ignored`(@TempDir dir: File) {
        val content = ByteArray(450_000) { (it % 233).toByte() }
        serveRanges(content, honourRanges = false)
        val target = File(dir, "result.mkv.part")
        CloudApi(base, key).download("$base/result.mkv", target, content.size.toLong(), {}, { false }, 100_000, 2)
        assertArrayEquals(content, target.readBytes())
        assertFalse(File(dir, "result.mkv.part.pieces").exists())
    }

    @Test
    fun `download into another file continues from the list of pieces kept elsewhere`(@TempDir dir: File) {
        val content = ByteArray(450_000) { (it % 229).toByte() }
        serveRanges(content)
        val target = File(dir, "episode.anime4k-12345678.part").apply {
            writeBytes(ByteArray(content.size))
            java.io.RandomAccessFile(this, "rw").use {
                it.seek(200_000)
                it.write(content, 200_000, 100_000)
            }
        }
        val list = File(dir.resolve("work").apply { mkdirs() }, "part.pieces").apply { writeText("2\n") }
        var opened = 0
        CloudApi(base, key).download(
            "$base/result.mkv",
            {
                opened++
                yomira.anime4k.ResultFile.of(target)
            },
            list,
            content.size.toLong(),
            {},
            { false },
            100_000,
            2,
        )
        assertArrayEquals(content, target.readBytes())
        assertEquals(1, opened)
        assertEquals(4, ranges().size)
        assertFalse(ranges().any { it.contains("bytes=200000-") })
        assertFalse(list.exists())
        assertFalse(File(target.path + ".pieces").exists())
    }

    @Test
    fun `download into another file starts over when the server ignores ranges`(@TempDir dir: File) {
        val content = ByteArray(450_000) { (it % 227).toByte() }
        serveRanges(content, honourRanges = false)
        // Garbage from before: the one-connection download must not keep any of it.
        val target = File(dir, "episode.anime4k-12345678.part").apply { writeBytes(ByteArray(600_000) { 7 }) }
        val list = File(dir, "part.pieces")
        CloudApi(base, key).download("$base/result.mkv", { yomira.anime4k.ResultFile.of(target) }, list, content.size.toLong(), {}, { false }, 100_000, 2)
        assertArrayEquals(content, target.readBytes())
        assertFalse(list.exists())
    }

    @Test
    fun `cloud jobs use the A+A HQ preset and never collide with phone jobs`() {
        assertEquals("AA_HQ", EnhancedDownloads.CLOUD_PRESET.id)
        val phone = EnhanceJob.cacheKey(1, "/ep/1", "AA_HQ", "1440", "hevc", "high")
        val cloud = EnhanceJob.cacheKey(1, "/ep/1", "AA_HQ", "1440", "hevc", "CLOUD")
        assertFalse(phone == cloud)
    }
}
