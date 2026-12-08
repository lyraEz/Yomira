package yomira

import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.test.currentTime
import kotlinx.coroutines.test.runTest
import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import yomira.anime4k.runAtOnce

/** The cloud queue's two-at-a-time runner (CloudEnhanceWorker), in virtual time. */
class CloudQueueTest {

    private class Queue(vararg ids: String) {
        val waiting = ids.toMutableList()
        fun next(busy: Set<String>): String? = waiting.firstOrNull { it !in busy }?.also { waiting.remove(it) }
    }

    @Test
    fun `at most two jobs run at once, oldest first, each once`() = runTest {
        val queue = Queue("a", "b", "c", "d", "e")
        var now = 0
        var most = 0
        val started = mutableListOf<String>()
        val ended = mutableListOf<String>()
        val stopped = runAtOnce(
            atOnce = 2,
            next = queue::next,
            id = { it },
            run = { id ->
                started += id
                now++
                most = maxOf(most, now)
                delay(if (id == "a") 300L else 100L)
                now--
                id
            },
            finished = { job, result ->
                assertEquals(job, result)
                ended += job
                true
            },
        )
        assertFalse(stopped)
        assertEquals(2, most)
        assertEquals(listOf("a", "b", "c", "d", "e"), started)
        assertEquals(setOf("a", "b", "c", "d", "e"), ended.toSet())
        assertEquals(5, ended.size)
    }

    /**
     * The worker's shape: one job sends at a time, the server (whose GPUs one episode fills) works on
     * one at a time, and one job downloads at a time. Sending 10, the server 80 and downloading 20,
     * four episodes take 350 instead of 440 one after another, and the first is not slowed down.
     */
    @Test
    fun `the next episode is sent while the server works and the first is not delayed`() = runTest {
        val sending = Mutex()
        val server = Mutex()
        val receiving = Mutex()
        val done = mutableMapOf<String, Long>()
        runAtOnce(
            atOnce = 2,
            next = Queue("a", "b", "c", "d")::next,
            id = { it },
            run = { id ->
                sending.withLock { delay(10) }
                server.withLock { delay(80) }
                receiving.withLock { delay(20) }
                done[id] = currentTime
            },
            finished = { _, _ -> true },
        )
        assertEquals(110L, done["a"])
        assertEquals(350L, done.values.max())
    }

    @Test
    fun `after a job goes offline nothing new starts and the running one finishes`() = runTest {
        val queue = Queue("a", "b", "c", "d")
        val ran = mutableListOf<String>()
        val stopped = runAtOnce(
            atOnce = 2,
            next = queue::next,
            id = { it },
            run = { id ->
                delay(if (id == "a") 10L else 50L)
                ran += id
                id != "a"
            },
            finished = { _, online -> online },
        )
        assertTrue(stopped)
        assertEquals(listOf("a", "b"), ran)
        assertEquals(listOf("c", "d"), queue.waiting)
    }

    @Test
    fun `a job added while another runs starts beside it, not after it`() = runTest {
        // The worker's case: an episode joins the queue when its download finishes, while the
        // previous one is already on the server.
        val waiting = mutableListOf("a")
        val started = mutableMapOf<String, Long>()
        launch {
            delay(1_000)
            waiting += "b"
        }
        val stopped = runAtOnce(
            atOnce = 2,
            next = { busy -> waiting.firstOrNull { it !in busy }?.also { waiting.remove(it) } },
            id = { it },
            run = { id ->
                started[id] = currentTime
                delay(60_000)
            },
            finished = { _, _ -> true },
        )
        assertFalse(stopped)
        assertEquals(0L, started["a"])
        // Seen at the next check, 5 s after the start, instead of when "a" ends at 60 s.
        assertEquals(5_000L, started["b"])
    }

    @Test
    fun `nothing new starts after a job goes offline, even at the next check`() = runTest {
        val waiting = mutableListOf("a", "b")
        val ran = mutableListOf<String>()
        launch {
            delay(20_000)
            waiting += "c"
        }
        val stopped = runAtOnce(
            atOnce = 2,
            next = { busy -> waiting.firstOrNull { it !in busy }?.also { waiting.remove(it) } },
            id = { it },
            run = { id ->
                delay(if (id == "a") 1_000L else 60_000L)
                ran += id
                id != "a"
            },
            finished = { _, online -> online },
        )
        assertTrue(stopped)
        assertEquals(listOf("a", "b"), ran)
        assertEquals(listOf("c"), waiting)
    }

    @Test
    fun `a job still marked running is not taken twice`() = runTest {
        // The worker's next() reads the saved list, where a job just started is still queued.
        val all = listOf("a", "b", "c")
        val ran = mutableListOf<String>()
        val finished = mutableSetOf<String>()
        runAtOnce(
            atOnce = 2,
            next = { busy -> all.firstOrNull { it !in busy && it !in finished } },
            id = { it },
            run = { id ->
                delay(10)
                ran += id
            },
            finished = { job, _ ->
                finished += job
                true
            },
        )
        assertEquals(listOf("a", "b", "c"), ran.sorted())
        assertEquals(3, ran.size)
    }
}
