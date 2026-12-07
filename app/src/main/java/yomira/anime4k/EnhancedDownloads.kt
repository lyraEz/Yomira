package yomira.anime4k

import android.content.Context
import android.net.Uri
import com.hippo.unifile.UniFile
import logcat.LogPriority
import tachiyomi.core.common.preference.PreferenceStore
import tachiyomi.core.common.util.system.logcat
import tachiyomi.domain.anime.model.Anime
import tachiyomi.domain.episode.model.Episode
import uy.kohesive.injekt.Injekt
import uy.kohesive.injekt.api.get
import java.io.File
import java.io.IOException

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
        return dir.findFile("${job.videoBaseName ?: "episode"}$ENHANCED_SUFFIX.mkv")?.exists() == true
    }

    /** Puts the result next to the original, then removes the original if the settings say so. */
    fun deliver(context: Context, job: EnhanceJob, output: File, progress: (Double) -> Unit = {}) {
        val dir = job.targetDir?.let { UniFile.fromUri(context, Uri.parse(it)) }
            ?.takeIf { it.exists() } ?: throw IOException("the download folder is gone")
        val base = job.videoBaseName ?: "episode"
        val name = "$base$ENHANCED_SUFFIX.mkv"
        dir.findFile(name)?.delete()
        val target = dir.createFile(name) ?: throw IOException("could not create $name")
        try {
            val total = output.length().coerceAtLeast(1)
            output.inputStream().use { from ->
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
        if (target.length() != output.length()) {
            target.delete()
            throw IOException("copy of the result is incomplete")
        }
        output.delete()
        if (!Anime4KPreferences().keepOriginal().get()) {
            val original = job.sourceUri?.let { uri -> dir.listFiles().orEmpty().firstOrNull { it.uri.toString() == uri } }
            if (original != null && !isEnhanced(original.name)) {
                original.delete()
                logcat(LogPriority.INFO) { "Anime4K: replaced the original of ${job.episodeName}" }
            }
        }
    }

    /** Order for picking the file to play: the Anime4K version first. */
    fun <T> preferEnhanced(files: List<T>, name: (T) -> String?): List<T> =
        files.sortedBy { if (isEnhanced(name(it))) 0 else 1 }
}
