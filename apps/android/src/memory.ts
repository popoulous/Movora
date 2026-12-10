import {NativeModules} from 'react-native';

// The player's buffer lives on the Java heap, and react-native-video caps it at
// maxHeapAllocationPercent x memoryClass. A fixed 0.35 left ~90 MB on a 256 MB heap — about a
// minute of 720p, seconds of 4K — although android:largeHeap gives this app a far higher
// ceiling on most phones. So the cap follows the real ceiling (maxHeapMb), keeping the same
// headroom the 0.35 had on a 256 MB heap (measured: plateau ~156 MB, no OOM; uncapped: crash).

type MemoryInfo = {memoryClassMb: number; maxHeapMb: number};

const LEGACY_PERCENT = 0.35;

/** The maxHeapAllocationPercent for this device. */
export function bufferHeapPercent(): number {
  const info = NativeModules.MovoraMemoryInfo as MemoryInfo | undefined;
  if (!info || !(info.memoryClassMb > 0) || !(info.maxHeapMb > 0)) {
    return LEGACY_PERCENT;
  }
  // 0.6 x 256 - 64 ≈ 90 MB: exactly the old cap on a 256 MB heap; ~243 MB on 512 MB.
  const capMb = Math.max(0.6 * info.maxHeapMb - 64, LEGACY_PERCENT * info.memoryClassMb);
  return capMb / info.memoryClassMb;
}
