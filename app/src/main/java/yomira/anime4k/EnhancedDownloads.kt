package yomira.anime4k

import android.content.Context
import android.net.Uri
import android.system.ErrnoException
import android.system.Os
import com.hippo.unifile.UniFile
import logcat.LogPriority
import tachiyomi.core.common.preference.PreferenceStore
import tachiyomi.core.common.util.system.logcat
import tachiyomi.domain.anime.model.Anime
import tachiyomi.domain.episode.model.Episode
import uy.kohesive.injekt.Injekt
import uy.kohesive.injekt.api.get
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.nio.channels.FileChannel

/**
 * Enhanced Downloads: an episode downloaded as "Enhanced" is processed after the download finishes
 * (Anime4K or light AI), and the result goes into the same episode folder as "<name>.anime4k.mkv".
 */
object EnhancedDownloads {

    const val ENHANCED_SUFFIX = ".anime4k"

    /** What the cloud server runs: the official Anime4K v4 A+A (HQ) preset. */
    val CLOUD_PRESET: Enhancer = Anime4KPreset(Anime4KMode.AA, EnhanceQuality.HIGH)

    private const val CLOUD = "CLOUD"
    private const val CLOUD_SMOOTH = "CLOUD_SMOOTH"

    /** Smoother motion doubles the frame rate: kept at 1080p, which mid-range phones decode at 48 fps. */
    const val SMOOTH_MAX_HEIGHT = 1080

    private fun store(): PreferenceStore = Injekt.get()

    /** Episode ids waiting for their download to finish, with the preset chosen for them. */
    private fun requests() = store().getStringSet("yomira_a4k_requests", emptySet())

    /** Remembers the choice made when the download was started. */
    fun request(episodeIds: Collection<Long>, preset: Enhancer) = remember(episodeIds, preset.id)

    /** The episodes go to the cloud server once downloaded, with smoother motion if asked. */
    fun requestCloud(episodeIds: Collection<Long>, smooth: Boolean = false) =
        remember(episodeIds, if (smooth) CLOUD_SMOOTH else CLOUD)

    private fun remember(episodeIds: Collection<Long>, value: String) {
        val ids = episodeIds.map { it.toString() }.toSet()
        val others = requests().get().filterNot { it.substringBefore('=') in ids }
        requests().set(others.toSet() + ids.map { "$it=$value" })
    }

    fun forget(episodeId: Long) {
        requests().set(requests().get().filterNot { it.substringBefore('=') == episodeId.toString() }.toSet())
    }

    private fun requested(episodeId: Long): String? = requests().get()
        .firstOrNull { it.substringBefore('=') == episodeId.toString() }
        ?.substringAfter('=')

    /** Called by the downloader when an episode is in its folder. Queues the processing if asked. */
    fun onDownloaded(context: Context, anime: Anime, episode: Episode, episodeDir: UniFile?) {
        val prefs = Anime4KPreferences()
        val choice = requested(episode.id)
        // Smoother motion only when chosen in the dialog: the automatic setting never adds its cost.
        val smooth = choice == CLOUD_SMOOTH
        val cloud = if (choice != null) {
            choice == CLOUD || smooth
        } else {
            prefs.downloadChoice().get() == "cloud" && prefs.cloudConfigured()
        }
        val preset = when {
            cloud -> CLOUD_PRESET
            choice != null -> Enhancer.fromId(choice)
            prefs.enhancedDownloads().get() && prefs.downloadChoice().get() == "always" -> Enhancer.fromId(prefs.downloadPreset().get())
            else -> null
        } ?: return
        forget(episode.id)
        val dir = episodeDir ?: return
        val video = originalVideo(dir) ?: return
        val job = if (cloud) {
            cloudJob(anime, episode, video, dir, prefs.cloudMaxHeight().get(), smooth)
        } else {
            phoneJob(anime, episode, video, dir, preset, prefs.settings(preset.id))
        }
        EnhanceJobs.add(context, job)
        Anime4KQueue.kick(context)
    }

    private fun cloudJob(anime: Anime, episode: Episode, video: UniFile, dir: UniFile, maxHeight: Int, smooth: Boolean) = EnhanceJob(
        id = EnhanceJobs.newId(),
        animeId = anime.id,
        episodeId = episode.id,
        sourceId = anime.source,
        episodeUrl = episode.url,
        animeTitle = anime.title,
        episodeName = episode.name,
        presetId = CLOUD_PRESET.id,
        output = (if (smooth) minOf(maxHeight, SMOOTH_MAX_HEIGHT) else maxHeight).toString(),
        codec = OutputCodec.HEVC.key,
        quality = if (smooth) CLOUD_SMOOTH else CLOUD,
        sourceUri = video.uri.toString(),
        targetDir = dir.uri.toString(),
        videoBaseName = video.name.orEmpty().substringBeforeLast('.'),
        cloud = true,
        smooth = smooth,
    )

    private fun phoneJob(anime: Anime, episode: Episode, video: UniFile, dir: UniFile, preset: Enhancer, settings: ExportSettings) =
        EnhanceJob(
            id = EnhanceJobs.newId(),
            animeId = anime.id,
            episodeId = episode.id,
            sourceId = anime.source,
            episodeUrl = episode.url,
            animeTitle = anime.title,
            episodeName = episode.name,
            presetId = preset.id,
            output = settings.output.key,
            codec = settings.codec.key,
            quality = settings.quality.key,
            sourceUri = video.uri.toString(),
            targetDir = dir.uri.toString(),
            videoBaseName = video.name.orEmpty().substringBeforeLast('.'),
        )

    /** The downloaded video that is not an Anime4K result. */
    fun originalVideo(dir: UniFile): UniFile? = dir.listFiles().orEmpty()
        .filter { isVideo(it.name) && !isEnhanced(it.name) }
        .maxByOrNull { it.length() }

    fun isVideo(name: String?): Boolean {
        val lower = name.orEmpty().lowercase()
        return lower.endsWith(".mkv") || lower.endsWith(".mp4")
    }

    fun isEnhanced(name: String?): Boolean = name.orEmpty().lowercase().contains("$ENHANCED_SUFFIX.")

    /** Whether the result of a done [job] is still in its episode folder. */
    fun isDelivered(context: Context, job: EnhanceJob): Boolean {
        val dir = job.targetDir?.let { UniFile.fromUri(context, Uri.parse(it)) }?.takeIf { it.exists() } ?: return false
        return dir.findFile(resultName(job))?.exists() == true
    }

    private fun folder(context: Context, job: EnhanceJob): UniFile =
        job.targetDir?.let { UniFile.fromUri(context, Uri.parse(it)) }?.takeIf { it.exists() }
            ?: throw IOException("the download folder is gone")

    private fun resultName(job: EnhanceJob) = "${job.videoBaseName ?: "episode"}$ENHANCED_SUFFIX.mkv"

    /** Puts the result next to the original, then removes the original if the settings say so. */
    fun deliver(context: Context, job: EnhanceJob, output: File, progress: (Double) -> Unit = {}) {
        val dir = folder(context, job)
        copyInto(dir, resultName(job), output.length(), { output.inputStream() }, progress)
        output.delete()
        removeOriginal(dir, job)
    }

    /** Writes [size] bytes from [open] into [dir] as [name], replacing a file of that name. */
    private fun copyInto(dir: UniFile, name: String, size: Long, open: () -> InputStream, progress: (Double) -> Unit) {
        dir.findFile(name)?.delete()
        val target = dir.createFile(name) ?: throw IOException("could not create $name")
        try {
            val total = size.coerceAtLeast(1)
            open().use { from ->
                target.openOutputStream().use { to ->
                    val buffer = ByteArray(1 shl 20)
                    var copied = 0L
                    while (true) {
                        val read = from.read(buffer)
                        if (read < 0) break
                        to.write(buffer, 0, read)
                        copied += read
                        progress(copied.toDouble() / total)
                    }
                }
            }
        } catch (e: Exception) {
            target.delete()
            throw e
        }
        if (target.length() != size) {
            target.delete()
            throw IOException("copy of the result is incomplete")
        }
    }

    private fun removeOriginal(dir: UniFile, job: EnhanceJob) {
        if (Anime4KPreferences().keepOriginal().get()) return
        val original = job.sourceUri?.let { uri -> dir.listFiles().orEmpty().firstOrNull { it.uri.toString() == uri } }
        if (original != null && !isEnhanced(original.name)) {
            original.delete()
            logcat(LogPriority.INFO) { "Anime4K: replaced the original of ${job.episodeName}" }
        }
    }

    // --- A cloud result downloaded straight into the episode folder ---------------------------

    /**
     * The file a cloud result downloads into, in the episode folder: renamed to the result once
     * complete, so 2 GB are not copied after the download. Its name is not a video's, so neither
     * the player nor this app takes it for the episode, and it is the job's own.
     */
    fun partName(job: EnhanceJob) = "${job.videoBaseName ?: "episode"}$ENHANCED_SUFFIX-${job.id.take(8)}.part"

    /**
     * The job's part file, ready to write, or null where the download folder cannot be written at
     * any position (the result then downloads into the app's folder and is copied, as before).
     * [workDir] holds the list of pieces written; a part file found without its mark there is from a
     * try whose list was lost, so it starts over.
     */
    fun partInFolder(context: Context, job: EnhanceJob, workDir: File, pieces: File): UniFile? {
        val dir = folder(context, job)
        val mark = File(workDir, "part.mark")
        return runCatching {
            var part = dir.findFile(partName(job))
            if (part != null && !mark.exists()) {
                part.delete()
                part = null
            }
            if (part == null) {
                pieces.delete()
                mark.delete()
                part = dir.createFile(partName(job)) ?: return@runCatching null
            }
            val writable = runCatching { openForWriting(context, part).close() }.isSuccess
            if (!writable) {
                part.delete()
                return@runCatching null
            }
            mark.createNewFile()
            part
        }.onFailure { logcat(LogPriority.WARN, it) { "Anime4K: the download folder cannot take the result directly" } }
            .getOrNull()
    }

    /** Opens a file of the download folder for writing at any position. */
    fun openForWriting(context: Context, file: UniFile): ResultFile {
        val descriptor = context.contentResolver.openFileDescriptor(file.uri, "rw")
            ?: throw IOException("could not open ${file.name}")
        val stream = FileOutputStream(descriptor.fileDescriptor)
        return object : ResultFile {
            override val channel: FileChannel = stream.channel
            override fun setLength(length: Long) {
                try {
                    Os.ftruncate(descriptor.fileDescriptor, length)
                } catch (e: ErrnoException) {
                    throw IOException("could not size ${file.name}", e)
                }
            }
            override fun close() {
                stream.close()
                descriptor.close()
            }
        }
    }

    /**
     * Gives the complete part file the result's name, then removes the original if the settings say
     * so. Storage that does not rename gets a copy, as before.
     */
    fun finishPart(context: Context, job: EnhanceJob, part: UniFile, progress: (Double) -> Unit) {
        val dir = folder(context, job)
        val name = resultName(job)
        val size = part.length()
        dir.findFile(name)?.delete()
        val renamed = runCatching { part.renameTo(name) }.getOrDefault(false)
        if (!renamed || dir.findFile(name)?.length() != size) {
            logcat(LogPriority.WARN) { "Anime4K: could not rename the result of ${job.episodeName}, copying it" }
            copyInto(dir, name, size, { part.openInputStream() }, progress)
            part.delete()
        }
        removeOriginal(dir, job)
    }

    /** Removes what a stopped cloud job left in the episode folder. */
    fun removePart(context: Context, job: EnhanceJob) {
        if (!job.cloud) return
        val dir = job.targetDir?.let { UniFile.fromUri(context, Uri.parse(it)) }?.takeIf { it.exists() } ?: return
        dir.findFile(partName(job))?.delete()
    }

    /** Order for picking the file to play: the Anime4K version first. */
    fun <T> preferEnhanced(files: List<T>, name: (T) -> String?): List<T> =
        files.sortedBy { if (isEnhanced(name(it))) 0 else 1 }
}
