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
import kotlin.concurrent.thread

/** CloudApi against a stand-in of the Worker (cloud/worker), on a local HTTP server. */
class CloudApiTest {

    private val handlers = mutableMapOf<String, (method: String, body: String, auth: String?, range: String?) -> Pair<Int, ByteArray>>()
    private val requests = mutableListOf<String>()
    private val server = ServerSocket(0, 50, InetAddress.getLoopbackAddress())
    private val base = "http://127.0.0.1:${server.localPort}"
    private val key = "test-key-0123456789"

    // A minimal HTTP/1.1 server (unit tests run against android.jar, without the JDK's HttpServer).
    init {
        thread(isDaemon = true) {
            while (!server.isClosed) {
                val socket = runCatching { server.accept() }.getOrNull() ?: break
                socket.use { client ->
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
            }
        }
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

    @Test
    fun `cloud jobs use the A+A HQ preset and never collide with phone jobs`() {
        assertEquals("AA_HQ", EnhancedDownloads.CLOUD_PRESET.id)
        val phone = EnhanceJob.cacheKey(1, "/ep/1", "AA_HQ", "1440", "hevc", "high")
        val cloud = EnhanceJob.cacheKey(1, "/ep/1", "AA_HQ", "1440", "hevc", "CLOUD")
        assertFalse(phone == cloud)
    }
}
