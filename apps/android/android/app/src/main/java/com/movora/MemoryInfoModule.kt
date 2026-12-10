package com.movora

import android.app.ActivityManager
import android.content.Context
import com.facebook.react.bridge.ReactApplicationContext
import com.facebook.react.bridge.ReactContextBaseJavaModule

/**
 * The app's Java-heap figures, so the player can size its buffer cap per device:
 * react-native-video multiplies its `maxHeapAllocationPercent` by [memoryClassMb], while the
 * real ceiling (raised by `android:largeHeap`) is [maxHeapMb].
 */
class MemoryInfoModule(private val context: ReactApplicationContext) :
    ReactContextBaseJavaModule(context) {

  override fun getName(): String = "MovoraMemoryInfo"

  override fun getConstants(): Map<String, Any> {
    val activityManager = context.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
    return mapOf(
        "memoryClassMb" to activityManager.memoryClass,
        "maxHeapMb" to (Runtime.getRuntime().maxMemory() / (1024 * 1024)).toInt(),
    )
  }
}
