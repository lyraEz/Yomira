package yomira.anime4k

import android.content.Context
import android.net.Uri
import androidx.work.CoroutineWorker
import androidx.work.ForegroundInfo
import androidx.work.WorkerParameters
import com.hippo.unifile.UniFile
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext
import logcat.LogPriority
import tachiyomi.core.common.i18n.stringResource
import tachiyomi.core.common.util.system.logcat
import yomira.i18n.YMR
import java.io.File
import java.io.IOException
import java.security.MessageDigest

/**
 * Cloud jobs: sends the downloaded episode to the cloud server, follows the GPU's progress and
 * downloads the result into the episode folder. Nothing heavy runs on the phone: hashing, network
 * and a file copy. A file the server already processed (same SHA-256) is downloaded right away.
 *
 * Every step resumes: the hash and the server id are saved in the job, the server keeps the upload
 * and the result, and the download continues a partial file.
 */
class CloudEnhanceWorker(context: Context, params: WorkerParameters) : CoroutineWorker(context, params) {

    private val prefs = Anime4KPreferences()
    private var current: EnhanceJob? = null

    override suspend fun getForegroundInfo(): ForegroundInfo =
        Anime4KNotifier.foreground(applicationContext, current, Anime4KNotifier.ID_CLOUD_PROGRESS)

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val context = applicationContext
        EnhanceJobs.load(context)
        if (!prefs.cloudConfigured()) {
            EnhanceJobs.jobs.value.filter { it.cloud && it.state.isActive }.forEach { job ->
                update(job.id) { it.copy(state = JobState.FAILED, message = context.stringResource(YMR.strings.a4k_cloud_not_configured)) }
            }
            return@withContext Result.success()
        }
        runCatching { setForeground(getForegroundInfo()) }
            .onFailure { logcat(LogPriority.WARN, it) { "Cloud Anime4K: not allowed to run in the foreground" } }
        val api = CloudApi(prefs.cloudUrl().get(), prefs.cloudKey().get())

        while (true) {
            val job = EnhanceJobs.next(cloud = true) ?: return@withContext Result.success()
            current = job
            when (runJob(api, job)) {
                Outcome.Done, Outcome.Failed -> EnhanceJobs.get(job.id)?.let { Anime4KNotifier.result(context, it) }
                Outcome.Paused -> continue
                Outcome.Offline -> return@withContext Result.retry()
            }
        }
        @Suppress("UNREACHABLE_CODE")
        Result.success()
    }

    private enum class Outcome { Done, Failed, Paused, Offline }

    private suspend fun runJob(api: CloudApi, job: EnhanceJob): Outcome {
        val context = applicationContext
        return try {
            val source = job.sourceUri?.let { UniFile.fromUri(context, Uri.parse(it)) }?.takeIf { it.exists() }
                ?: throw IOException("the downloaded episode is gone")
            val size = source.length()

            val sha = job.cloudSha256 ?: hash(job.id, source, size).also { sha ->
                update(job.id) { it.copy(cloudSha256 = sha) }
            }

            val title = "${job.animeTitle} · ${job.episodeName}"
            val maxHeight = job.output.toIntOrNull() ?: prefs.cloudMaxHeight().get()
            var remote = api.create(sha, size, job.videoExtension(), maxHeight, title, job.smooth)
            update(job.id) { it.copy(cloudId = remote.id, state = JobState.PROCESSING) }

            if (remote.status == "awaiting_upload") {
                show(job.id, CloudStage.UPLOADING, 0.0)
                var lastShown = 0L
                api.upload(
                    url = remote.uploadUrl ?: throw IOException("no upload link"),
                    file = source,
                    size = size,
                    progress = { sent ->
                        val now = System.currentTimeMillis()
                        if (now - lastShown > UI_UPDATE_MS) {
                            lastShown = now
                            show(job.id, CloudStage.UPLOADING, sent.toDouble() / size)
                        }
                    },
                    stopped = { shouldStop(job.id) },
                )
                remote = api.markUploaded(remote.id)
            }

            while (remote.status == "queued" || remote.status == "processing") {
                showRemote(job.id, remote)
                repeat((POLL_MS / 1_000).toInt()) {
                    if (shouldStop(job.id)) throw TransferStopped()
                    delay(1_000)
                }
                remote = api.get(remote.id)
            }
            when (remote.status) {
                "failed" -> throw ServerFailed(remote.error ?: "unknown error")
                "done" -> Unit
                // awaiting_upload again: the server forgot an upload older than two days. Start over.
                else -> throw IOException("unexpected server state ${remote.status}")
            }

            val workDir = EnhanceJobs.workDir(context, job).also { it.mkdirs() }
            val part = File(workDir, "result.mkv.part")
            var lastShown = 0L
            api.download(
                url = remote.downloadUrl ?: throw IOException("no download link"),
                target = part,
                total = remote.size,
                progress = { done ->
                    val now = System.currentTimeMillis()
                    if (now - lastShown > UI_UPDATE_MS) {
                        lastShown = now
                        show(job.id, CloudStage.DOWNLOADING, remote.size?.let { done.toDouble() / it } ?: 0.0)
                    }
                },
                stopped = { shouldStop(job.id) },
            )
            val result = File(workDir, "result.mkv")
            if (!part.renameTo(result)) throw IOException("could not keep the result")
            // A large result takes a while to copy into the download folder: shown, not stuck at 99%.
            show(job.id, CloudStage.SAVING, 0.0)
            lastShown = 0L
            EnhancedDownloads.deliver(context, job, result) { fraction ->
                val now = System.currentTimeMillis()
                if (now - lastShown > UI_UPDATE_MS) {
                    lastShown = now
                    show(job.id, CloudStage.SAVING, fraction)
                }
            }
            update(job.id) { it.copy(state = JobState.DONE, message = null, stage = null, etaSeconds = null, doneFrames = it.totalFrames) }
            workDir.deleteRecursively()
            Outcome.Done
        } catch (e: CancellationException) {
            update(job.id) { if (it.state == JobState.PAUSED) it else it.copy(state = JobState.QUEUED) }
            throw e
        } catch (e: TransferStopped) {
            if (isStopped) {
                update(job.id) { if (it.state == JobState.PAUSED) it else it.copy(state = JobState.QUEUED) }
                Outcome.Offline
            } else {
                Outcome.Paused
            }
        } catch (e: ServerFailed) {
            fail(job.id, e.message.orEmpty())
        } catch (e: CloudHttpError) {
            if (e.retryable) offline(job.id, e) else fail(job.id, e.message.orEmpty())
        } catch (e: IOException) {
            if (e.message?.startsWith("the downloaded episode") == true) fail(job.id, e.message.orEmpty()) else offline(job.id, e)
        } catch (e: Exception) {
            logcat(LogPriority.ERROR, e) { "Cloud Anime4K: job ${job.id} failed" }
            fail(job.id, e.message ?: e.javaClass.simpleName)
        }
    }

    private class ServerFailed(message: String) : Exception(message)

    private fun fail(id: String, message: String): Outcome {
        update(id) { it.copy(state = JobState.FAILED, message = message, stage = null, etaSeconds = null) }
        return Outcome.Failed
    }

    /** Network or server trouble: the job waits and WorkManager tries again with backoff. */
    private fun offline(id: String, e: Exception): Outcome {
        logcat(LogPriority.WARN, e) { "Cloud Anime4K: job $id waits for the network" }
        val message = applicationContext.stringResource(YMR.strings.a4k_cloud_offline)
        update(id) { if (it.state == JobState.PAUSED) it else it.copy(state = JobState.WAITING, message = message) }
        return Outcome.Offline
    }

    private fun shouldStop(id: String): Boolean {
        val job = EnhanceJobs.get(id) ?: return true
        return isStopped || job.state == JobState.PAUSED
    }

    /** SHA-256 of the episode: the server's cache key, so an episode is uploaded and processed once. */
    private fun hash(id: String, file: UniFile, size: Long): String {
        val digest = MessageDigest.getInstance("SHA-256")
        val buffer = ByteArray(1 shl 20)
        var read = 0L
        var lastShown = 0L
        file.openInputStream().use { input ->
            while (true) {
                if (shouldStop(id)) throw TransferStopped()
                val n = input.read(buffer)
                if (n < 0) break
                digest.update(buffer, 0, n)
                read += n
                val now = System.currentTimeMillis()
                if (now - lastShown > UI_UPDATE_MS) {
                    lastShown = now
                    show(id, CloudStage.HASHING, read.toDouble() / size.coerceAtLeast(1))
                }
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it) }
    }

    private fun showRemote(id: String, remote: CloudJob) {
        when {
            remote.status == "queued" -> show(id, CloudStage.QUEUED, 0.0, position = remote.queuePosition)
            remote.stage == "processing" -> show(id, CloudStage.PROCESSING, remote.progress, eta = remote.etaSeconds)
            remote.stage == "uploading" -> show(id, CloudStage.PROCESSING, 1.0)
            else -> show(id, CloudStage.STARTING, 0.0)
        }
    }

    private fun show(id: String, stage: CloudStage, fraction: Double, position: Int? = null, eta: Long? = null) {
        val percent = (fraction.coerceIn(0.0, 1.0) * 100).toInt()
        val context = applicationContext
        val message = when (stage) {
            CloudStage.HASHING -> context.stringResource(YMR.strings.a4k_cloud_stage_hashing, percent)
            CloudStage.UPLOADING -> context.stringResource(YMR.strings.a4k_cloud_stage_uploading, percent)
            CloudStage.QUEUED -> context.stringResource(YMR.strings.a4k_cloud_stage_queued, position ?: 1)
            CloudStage.STARTING -> context.stringResource(YMR.strings.a4k_cloud_stage_starting)
            CloudStage.PROCESSING -> if (eta != null) {
                context.stringResource(YMR.strings.a4k_cloud_stage_processing_eta, percent, Anime4KNotifier.formatDuration(context, eta))
            } else {
                context.stringResource(YMR.strings.a4k_cloud_stage_processing, percent)
            }
            CloudStage.DOWNLOADING -> context.stringResource(YMR.strings.a4k_cloud_stage_downloading, percent)
            CloudStage.SAVING -> context.stringResource(YMR.strings.a4k_cloud_stage_saving, percent)
        }
        update(id) {
            if (it.state == JobState.PAUSED) {
                it
            } else {
                it.copy(
                    state = JobState.PROCESSING,
                    stage = stage.name,
                    message = message,
                    totalFrames = PROGRESS_SCALE,
                    doneFrames = (fraction.coerceIn(0.0, 1.0) * PROGRESS_SCALE).toLong(),
                    etaSeconds = eta,
                )
            }
        }
    }

    private fun update(id: String, transform: (EnhanceJob) -> EnhanceJob) {
        val updated = EnhanceJobs.update(applicationContext, id, transform) ?: return
        current = updated
        Anime4KNotifier.update(applicationContext, updated)
    }

    companion object {
        private const val POLL_MS = 15_000L
        private const val UI_UPDATE_MS = 1_500L
        private const val PROGRESS_SCALE = 1000L
    }
}

/** What a cloud job is doing, shown in the queue and the notification. */
enum class CloudStage { HASHING, UPLOADING, QUEUED, STARTING, PROCESSING, DOWNLOADING, SAVING }
