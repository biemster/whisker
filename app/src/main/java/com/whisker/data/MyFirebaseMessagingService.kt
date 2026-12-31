package com.whisker.data

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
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

        // Only display the generic FCM notification block when the app is backgrounded
        // AND the on-demand sync could not reach the Home Server (e.g., non-root microG in Doze).
        val notification = remoteMessage.notification
        if (notification != null && !CompanionRegistry.isAppInForeground && !fetchCompleted) {
            val isCall = eventType.contains("call")
            val channelId = if (isCall) "calls_channel" else "messages_channel"
            val title = notification.title ?: if (isCall) "Whisker Call" else "Whisker"
            val body = notification.body ?: if (isCall) "Incoming call — tap to answer" else "Open Whisker to view"
            showBasicNotification(title, body, channelId, isCall)
        }
    }

    private fun showBasicNotification(title: String, body: String, channelId: String, isCall: Boolean) {
        val notificationManager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channelName = if (isCall) "Calls" else "Messages and Approvals"
            val channelDesc = if (isCall) "Incoming direct call alerts" else "New message notifications and connection requests"
            val channel = NotificationChannel(
                channelId,
                channelName,
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = channelDesc
                enableLights(true)
                enableVibration(true)
                setShowBadge(true)
            }
            notificationManager.createNotificationChannel(channel)
        }

        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            if (isCall) 2 else 1,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val soundUri = RingtoneManager.getDefaultUri(
            if (isCall) RingtoneManager.TYPE_RINGTONE else RingtoneManager.TYPE_NOTIFICATION
        )
        val builder = NotificationCompat.Builder(this, channelId)
            .setSmallIcon(com.whisker.R.drawable.ic_launcher_foreground)
            .setContentTitle(title)
            .setContentText(body)
            .setAutoCancel(true)
            .setContentIntent(pendingIntent)
            .setPriority(if (isCall) NotificationCompat.PRIORITY_MAX else NotificationCompat.PRIORITY_HIGH)
            .setCategory(if (isCall) NotificationCompat.CATEGORY_CALL else NotificationCompat.CATEGORY_MESSAGE)
            .setSound(soundUri)

        val notifId = if (isCall) 2001 else 2002
        notificationManager.notify(notifId, builder.build())
    }
}
