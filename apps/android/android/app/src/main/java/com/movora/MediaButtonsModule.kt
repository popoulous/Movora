package com.movora

import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.facebook.react.bridge.Arguments
import com.facebook.react.bridge.ReactApplicationContext
import com.facebook.react.bridge.ReactContextBaseJavaModule
import com.facebook.react.bridge.ReactMethod
import com.facebook.react.modules.core.DeviceEventManagerModule

/**
 * A bare media session for the player screen, so headset / Bluetooth / TV-remote media keys
 * reach the app. Android routes those keys to the active media session of the app that is
 * playing audio, never to the focused view, and react-native-video creates no session unless
 * its notification service is on. This one only reports each key to JavaScript as a
 * `MovoraMediaButton` event; the player screen stays the single owner of play state, seeking
 * and episode changes.
 */
class MediaButtonsModule(private val context: ReactApplicationContext) :
    ReactContextBaseJavaModule(context) {

  private val main = Handler(Looper.getMainLooper())
  private var session: MediaSession? = null

  override fun getName(): String = "MovoraMediaButtons"

  @ReactMethod
  fun activate() {
    main.post {
      if (session != null) {
        return@post
      }
      try {
        session = MediaSession(context, "Movora").apply {
          setCallback(callback, main)
          setPlaybackState(state(playing = true))
          isActive = true
        }
      } catch (e: RuntimeException) {
        Log.w(TAG, "media session unavailable", e)
      }
    }
  }

  @ReactMethod
  fun setPlaying(playing: Boolean) {
    main.post { session?.setPlaybackState(state(playing)) }
  }

  @ReactMethod
  fun deactivate() {
    main.post { release() }
  }

  // Required by NativeEventEmitter; events are sent through RCTDeviceEventEmitter.
  @ReactMethod
  fun addListener(@Suppress("UNUSED_PARAMETER") eventName: String) {}

  @ReactMethod
  fun removeListeners(@Suppress("UNUSED_PARAMETER") count: Double) {}

  override fun invalidate() {
    main.post { release() }
    super.invalidate()
  }

  private fun release() {
    session?.let {
      it.isActive = false
      it.release()
    }
    session = null
  }

  private fun state(playing: Boolean): PlaybackState =
      PlaybackState.Builder()
          .setActions(ACTIONS)
          .setState(
              if (playing) PlaybackState.STATE_PLAYING else PlaybackState.STATE_PAUSED,
              PlaybackState.PLAYBACK_POSITION_UNKNOWN,
              if (playing) 1f else 0f,
          )
          .build()

  private fun emit(action: String) {
    if (!context.hasActiveReactInstance()) {
      return
    }
    val payload = Arguments.createMap().apply { putString("action", action) }
    context
        .getJSModule(DeviceEventManagerModule.RCTDeviceEventEmitter::class.java)
        .emit(EVENT, payload)
  }

  // The framework turns a play/pause toggle (or a headset hook tap) into onPlay or onPause
  // from the state set above, and a double hook tap into onSkipToNext.
  private val callback =
      object : MediaSession.Callback() {
        override fun onPlay() = emit("play")

        override fun onPause() = emit("pause")

        override fun onStop() = emit("stop")

        override fun onSkipToNext() = emit("next")

        override fun onSkipToPrevious() = emit("previous")

        override fun onFastForward() = emit("forward")

        override fun onRewind() = emit("rewind")
      }

  companion object {
    private const val TAG = "MovoraMediaButtons"
    private const val EVENT = "MovoraMediaButton"
    private const val ACTIONS =
        PlaybackState.ACTION_PLAY or
            PlaybackState.ACTION_PAUSE or
            PlaybackState.ACTION_PLAY_PAUSE or
            PlaybackState.ACTION_STOP or
            PlaybackState.ACTION_SKIP_TO_NEXT or
            PlaybackState.ACTION_SKIP_TO_PREVIOUS or
            PlaybackState.ACTION_FAST_FORWARD or
            PlaybackState.ACTION_REWIND
  }
}
