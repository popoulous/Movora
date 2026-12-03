import {useEffect, useRef} from 'react';
import {NativeEventEmitter, NativeModules} from 'react-native';

// Headset / Bluetooth / TV-remote media keys. Android sends them to a media session, not to
// the focused view, so the native MovoraMediaButtons module holds one while the player is
// open and reports every key here; the player keeps owning play state and navigation.

export type MediaButtonAction = 'play' | 'pause' | 'stop' | 'next' | 'previous' | 'forward' | 'rewind';

type MediaButtonsNative = {
  activate(): void;
  setPlaying(playing: boolean): void;
  deactivate(): void;
};

const native = NativeModules.MovoraMediaButtons as MediaButtonsNative | undefined;

/** Hold a media session while mounted; `onAction` always sees the latest render's closure. */
export function useMediaButtons(onAction: (action: MediaButtonAction) => void, playing: boolean): void {
  const handlerRef = useRef(onAction);
  handlerRef.current = onAction;

  useEffect(() => {
    if (!native) {
      return;
    }
    const emitter = new NativeEventEmitter(NativeModules.MovoraMediaButtons);
    const sub = emitter.addListener('MovoraMediaButton', (e: {action: MediaButtonAction}) =>
      handlerRef.current(e.action),
    );
    native.activate();
    return () => {
      sub.remove();
      native.deactivate();
    };
  }, []);

  useEffect(() => {
    native?.setPlaying(playing);
  }, [playing]);
}
