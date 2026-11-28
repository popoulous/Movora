import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { PlaybackInfo } from "../api";

// The hook's collaborators: the API (driven per test), and the app contexts it reads.
const getPlayback = vi.fn<(id: number) => Promise<PlaybackInfo>>();
const recordWatch = vi.fn<(id: number, body: unknown) => Promise<void>>();
vi.mock("../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      getPlayback: (id: number) => getPlayback(id),
      recordWatch: (id: number, body: unknown) => recordWatch(id, body),
      getSeries: () => new Promise(() => undefined), // never needed here
    },
  };
});
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal<typeof import("react-i18next")>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: "en" } }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("../ActivityContext", () => ({ useActivity: () => ({ refreshSoon: vi.fn() }) }));
vi.mock("../AuthContext", () => ({ useAuth: () => ({ user: null }) }));

const { usePlayback } = await import("./usePlayback");

function info(episode: number): PlaybackInfo {
  return {
    media_file_id: episode,
    stream_url: `/stream/${episode}`,
    media_type: "video/mp4",
    direct_play: true,
    variant_status: "direct",
    prepare_progress: 0,
    prepare_eta_seconds: null,
    subtitle_tracks: [],
    audio_tracks: [],
    fonts: [],
    resume_position: 0,
    intro_start: null,
    intro_end: null,
    outro_start: null,
    outro_end: null,
    series_id: 1,
    series_title: "Show",
    season_number: 1,
    episode_number: episode,
    episode_end_number: null,
    episode_title: null,
    banner_image_url: null,
    cover_image_url: null,
    score: null,
  };
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

function playAt(result: { current: ReturnType<typeof usePlayback> }, seconds: number): void {
  const video = { currentTime: seconds, duration: 1400 } as HTMLVideoElement;
  (result.current.videoRef as { current: HTMLVideoElement | null }).current = video;
  act(() => result.current.handleTimeUpdate());
}

describe("usePlayback across a fast episode switch", () => {
  beforeEach(() => {
    getPlayback.mockReset();
    recordWatch.mockReset();
    recordWatch.mockResolvedValue(undefined);
  });

  it("ignores the previous episode's late answer and saves only to the current one", async () => {
    const first = deferred<PlaybackInfo>();
    getPlayback.mockImplementation((id) => (id === 1 ? first.promise : Promise.resolve(info(2))));
    const { result, rerender } = renderHook(({ id }) => usePlayback(id), {
      initialProps: { id: 1 },
    });

    rerender({ id: 2 }); // the user moves on while episode 1 is still loading
    await waitFor(() => expect(result.current.playback?.stream_url).toBe("/stream/2"));

    await act(async () => first.resolve(info(1))); // episode 1's answer arrives late
    expect(result.current.playback?.stream_url).toBe("/stream/2");

    playAt(result, 123);
    expect(recordWatch).toHaveBeenCalledTimes(1);
    expect(recordWatch.mock.calls[0][0]).toBe(2);
  });

  it("shows nothing — and saves nothing — when the stale answer lands first", async () => {
    const first = deferred<PlaybackInfo>();
    const second = deferred<PlaybackInfo>();
    getPlayback.mockImplementation((id) => (id === 1 ? first.promise : second.promise));
    const { result, rerender } = renderHook(({ id }) => usePlayback(id), {
      initialProps: { id: 1 },
    });

    rerender({ id: 2 });
    await act(async () => first.resolve(info(1))); // episode 2 hasn't answered yet
    expect(result.current.playback).toBeNull();

    playAt(result, 123); // a video element still around from before must not report
    expect(recordWatch).not.toHaveBeenCalled();
  });
});
