package yomira.anime4k

import android.content.Context
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.ExistingWorkPolicy
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import java.util.concurrent.TimeUnit

/** Starts and controls the Anime4K workers (this phone's and the cloud's). Every screen goes through here. */
object Anime4KQueue {

    const val WORK_NAME = "yomira-anime4k"
    const val CLOUD_WORK_NAME = "yomira-anime4k-cloud"

    /** True while the player is open; with "prioritize the player" processing waits for it to close. */
    @Volatile var playerOpen = false
        private set

    /** Starts the workers that have something to do. The constraints follow the settings. */
    fun kick(context: Context) {
        EnhanceJobs.load(context)
        kickCloud(context)
        if (EnhanceJobs.next() == null) return
        val prefs = Anime4KPreferences()
        // Jobs work on downloaded files, so no network is needed.
        val constraints = Constraints.Builder()
            .setRequiresCharging(prefs.onlyWhileCharging().get())
            .setRequiresBatteryNotLow(true)
            .setRequiresStorageNotLow(true)
            .build()
        val request = OneTimeWorkRequestBuilder<Anime4KWorker>()
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.LINEAR, 15, TimeUnit.MINUTES)
            .addTag(WORK_NAME)
            .build()
        WorkManager.getInstance(context).enqueueUniqueWork(WORK_NAME, ExistingWorkPolicy.KEEP, request)
    }

    /** Cloud jobs only need the network (Wi-Fi by default): no charger, no GPU, no heat. */
    private fun kickCloud(context: Context) {
        if (EnhanceJobs.next(cloud = true) == null) return
        val wifiOnly = Anime4KPreferences().cloudWifiOnly().get()
        val constraints = Constraints.Builder()
            .setRequiredNetworkType(if (wifiOnly) NetworkType.UNMETERED else NetworkType.CONNECTED)
            .setRequiresStorageNotLow(true)
            .build()
        val request = OneTimeWorkRequestBuilder<CloudEnhanceWorker>()
            .setConstraints(constraints)
            .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 1, TimeUnit.MINUTES)
            .addTag(CLOUD_WORK_NAME)
            .build()
        WorkManager.getInstance(context).enqueueUniqueWork(CLOUD_WORK_NAME, ExistingWorkPolicy.KEEP, request)
    }

    fun pause(context: Context, id: String) {
        EnhanceJobs.update(context, id) { if (it.state.isActive) it.copy(state = JobState.PAUSED, message = null) else it }
    }

    fun resume(context: Context, id: String) {
        EnhanceJobs.update(context, id) { it.copy(state = JobState.QUEUED, message = null) }
        kick(context)
    }

    fun retry(context: Context, id: String) = resume(context, id)

    /** Stops and forgets a job with its pieces. The original video is never touched. */
    fun cancel(context: Context, id: String) {
        EnhanceJobs.update(context, id) { it.copy(state = JobState.PAUSED) }
        EnhanceJobs.remove(context, id)
    }

    fun setPlayerOpen(context: Context, open: Boolean) {
        playerOpen = open
        if (!open) kick(context)
    }
}
