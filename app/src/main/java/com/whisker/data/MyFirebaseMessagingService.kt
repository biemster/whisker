package com.whisker.data

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.RingtoneManager
import android.os.Build
import android.util.Log
import androidx.core.app.NotificationCompat
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import com.whisker.MainActivity
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeoutOrNull

class MyFirebaseMessagingService : FirebaseMessagingService() {

    override fun onNewToken(token: String) {
        super.onNewToken(token)
        Log.d("FCMService", "Refreshed token: $token")

        val prefs = getSharedPreferences("whisker_prefs", Context.MODE_PRIVATE)
        prefs.edit().putString("fcm_token", token).apply()

        val networkManager = CompanionRegistry.getOrInitializeManager(applicationContext)
        networkManager.updatePushToken(token)
    }

    override fun onMessageReceived(remoteMessage: RemoteMessage) {
        super.onMessageReceived(remoteMessage)
        Log.d("FCMService", "FCM tickle received from: ${remoteMessage.from}")

        val networkManager = CompanionRegistry.getOrInitializeManager(applicationContext)
        val tickleEventId = remoteMessage.data["eventId"] ?: remoteMessage.data["id"] ?: ""
        val tickleServerAddr = remoteMessage.data["server_address"] ?: ""
        val eventType = (remoteMessage.data["eventType"] ?: "").lowercase()
        val isCallEvent = eventType == "call" ||
            eventType == "webrtc_call_initiate" ||
            (eventType.contains("call") &&
                !eventType.contains("end") &&
                !eventType.contains("hangup") &&
                !eventType.contains("decline") &&
                !eventType.contains("answer"))

        var fetchCompleted = false
        try {
            // Keep the FCM wake window alive until the on-demand sync finishes (or times out).
            val result = runBlocking(Dispatchers.IO) {
                withTimeoutOrNull(8_000L) {
                    networkManager.fetchPendingEventsFromServerSuspended(
                        tickleEventId = tickleEventId.takeIf { it.isNotEmpty() },
                        targetServerUrl = tickleServerAddr.takeIf { it.isNotEmpty() }
                    )
                    true
                }
            }
            fetchCompleted = (result == true && networkManager.serverReachable.value)
        } catch (e: Exception) {
            if (e is java.io.IOException) {
                Log.w("FCMService", "Home Server unreachable after push tickle: ${e.message}")
            } else {
                Log.e("FCMService", "Error pulling tasks from Home Server after push tickle", e)
            }
        }

        if (CompanionRegistry.isAppInForeground || fetchCompleted) {
            return
        }

        // If the Home Server could not be reached in the background (e.g., non-root microG in Doze):
        // - For incoming calls (data-only HIGH priority push): launch a full-screen call intent
        //   on "incoming_calls_channel" so the screen wakes and MainActivity fetches the offer in foreground.
        // - For other events with a notification block: display the generic fallback alert.
        if (isCallEvent) {
            showFallbackIncomingCallNotification(
                tickleEventId = tickleEventId,
                tickleServerAddr = tickleServerAddr
            )
            return
        }

        val notification = remoteMessage.notification
        if (notification != null) {
            val title = notification.title ?: "Whisker"
            val body = notification.body ?: "Open Whisker to view"
            showFallbackAlertNotification(title, body, tickleEventId, tickleServerAddr)
        }
    }

    private fun showFallbackIncomingCallNotification(
        tickleEventId: String,
        tickleServerAddr: String
    ) {
        val notificationManager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channelId = "incoming_calls_channel"

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE)
            val audioAttributes = AudioAttributes.Builder()
                .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                .setUsage(AudioAttributes.USAGE_NOTIFICATION_RINGTONE)
                .build()
            val channel = NotificationChannel(
                channelId,
                "Incoming Calls",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Full screen incoming call alerts"
                enableLights(true)
                enableVibration(true)
                vibrationPattern = longArrayOf(0, 1000, 500, 1000)
                setSound(soundUri, audioAttributes)
                lockscreenVisibility = NotificationCompat.VISIBILITY_PUBLIC
            }
            notificationManager.createNotificationChannel(channel)
        }

        val fullScreenIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra("incoming_call", true)
            if (tickleEventId.isNotEmpty()) putExtra("eventId", tickleEventId)
            if (tickleServerAddr.isNotEmpty()) putExtra("server_address", tickleServerAddr)
        }
        val fullScreenPendingIntent = PendingIntent.getActivity(
            this,
            1002,
            fullScreenIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE)
        val builder = NotificationCompat.Builder(this, channelId)
            .setSmallIcon(com.whisker.R.drawable.ic_launcher_foreground)
            .setContentTitle("Incoming Call")
            .setContentText("Connecting to Home Server...")
            .setPriority(NotificationCompat.PRIORITY_MAX)
            .setCategory(NotificationCompat.CATEGORY_CALL)
            .setFullScreenIntent(fullScreenPendingIntent, true)
            .setContentIntent(fullScreenPendingIntent)
            .setOngoing(true)
            .setAutoCancel(true)
            .setSound(soundUri)
            .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)

        notificationManager.notify(1002, builder.build())
    }

    private fun showFallbackAlertNotification(
        title: String,
        body: String,
        tickleEventId: String,
        tickleServerAddr: String
    ) {
        val notificationManager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channelId = "messages_channel"

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                channelId,
                "Messages and Approvals",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "New message notifications and connection requests"
                enableLights(true)
                enableVibration(true)
                setShowBadge(true)
            }
            notificationManager.createNotificationChannel(channel)
        }

        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
            if (tickleEventId.isNotEmpty()) putExtra("eventId", tickleEventId)
            if (tickleServerAddr.isNotEmpty()) putExtra("server_address", tickleServerAddr)
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            1,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val soundUri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
        val builder = NotificationCompat.Builder(this, channelId)
            .setSmallIcon(com.whisker.R.drawable.ic_launcher_foreground)
            .setContentTitle(title)
            .setContentText(body)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .setSound(soundUri)

        notificationManager.notify(2002, builder.build())
    }
}
