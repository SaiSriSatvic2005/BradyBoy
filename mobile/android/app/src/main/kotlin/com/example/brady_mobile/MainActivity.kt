package com.example.brady_mobile

import android.content.Context
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {
    private val channelName = "com.example.brady_mobile/prefs"

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, channelName)
            .setMethodCallHandler { call, result ->
                val prefs = getSharedPreferences("brady_prefs", Context.MODE_PRIVATE)
                when (call.method) {
                    "loadConnection" -> {
                        result.success(
                            mapOf(
                                "baseUrl" to prefs.getString("base_url", null),
                                "apiToken" to prefs.getString("api_token", null),
                            )
                        )
                    }
                    "saveConnection" -> {
                        val baseUrl = call.argument<String>("baseUrl") ?: ""
                        val apiToken = call.argument<String>("apiToken") ?: ""
                        prefs.edit()
                            .putString("base_url", baseUrl)
                            .putString("api_token", apiToken)
                            .apply()
                        result.success(true)
                    }
                    else -> result.notImplemented()
                }
            }
    }
}
