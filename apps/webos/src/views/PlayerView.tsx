/* eslint-disable react/jsx-no-bind -- inline handlers are idiomatic for this list-heavy TV UI */
import React, { useEffect, useRef, useState } from "react";
import {
  type PlaybackInfo,
  type Episode,
  HttpError,
  type SeriesDetail,
  mediaUrl,
} from "../api/client";
import { useDevice } from "../context/DeviceContext";
import { useI18n, type Key } from "../i18n";
import { theme } from "../theme";
import { aspectHeight } from "../util";
import { Icon } from "../components/Icon";
import { BackButton } from "../components/BackButton";
import { Loader } from "../components/Loader";

interface Props {
  episodeId: number;
  onBack: () => void;
  onNext: (id: number) => void;
}

type SkipZone = "intro" | "outro" | null;
type Row = "scrub" | "controls" | "episodes";

const SAVE_INTERVAL_S = 10;
const SKIP_LANDING_MARGIN_S = 0.75; // skip lands a beat past the marker, never inside it
const COUNTDOWN_START = 10;
const PANEL_TIMEOUT = 6000;
const PREPARE_POLL_MS = 4000; // re-ask while a device variant is being built
const SUB_PREF_KEY = "movora_sub_pref";
const AUDIO_PREF_PREFIX = "movora_audio_pref_"; // + seriesId -> remembered audio language
const EP_W = 200;
const EP_H = aspectHeight(EP_W, "16/9");

// Media keys by DOM key name, and by keyCode for the LG remote (415/19/413/417/412, track
// 425/424) and for Chromium's generic media keys (176-179).
type MediaKey = "play" | "pause" | "toggle" | "stop" | "forward" | "rewind" | "next" | "previous";
const MEDIA_KEY_NAMES: Record<string, MediaKey> = {
  MediaPlay: "play",
  MediaPause: "pause",
  MediaPlayPause: "toggle",
  MediaStop: "stop",
  MediaFastForward: "forward",
  MediaRewind: "rewind",
  MediaTrackNext: "next",
  MediaTrackPrevious: "previous",
};
const MEDIA_KEY_CODES: Record<number, MediaKey> = {
  415: "play",
  19: "pause",
  179: "toggle",
  413: "stop",
  178: "stop",
  417: "forward",
  412: "rewind",
  425: "next",
  176: "next",
  424: "previous",
  177: "previous",
};
const mediaKey = (e: KeyboardEvent): MediaKey | undefined =>
  MEDIA_KEY_NAMES[e.key] ?? MEDIA_KEY_CODES[e.keyCode];

type SubSize = "s" | "m" | "l" | "xl" | "xxl" | "xxxl";
type SubBg = "none" | "box" | "solid";
type SubPos = "low" | "mid" | "high";
interface SubStyle {
  size: SubSize;
  bg: SubBg;
  pos: SubPos;
}

const SUB_STYLE_KEY = "movora_sub_style";
const SIZES: SubSize[] = ["s", "m", "l", "xl", "xxl", "xxxl"];
const BGS: SubBg[] = ["none", "box", "solid"];
const POSS: SubPos[] = ["low", "mid", "high"];
const SIZE_VH: Record<SubSize, string> = {
  s: "2.6vh",
  m: "3.4vh",
  l: "4.4vh",
  xl: "5.6vh",
  xxl: "6.8vh",
  xxxl: "8.2vh",
};
const BG_COLOR: Record<SubBg, string> = {
  none: "transparent",
  box: "rgba(0,0,0,0.5)",
  solid: "#000000",
};
// Move the whole cue container up from its default bottom position: bottom ->
// roughly screen centre -> near the top.
const POS_BASE: Record<SubPos, string> = { low: "-2vh", mid: "-42vh", high: "-82vh" };
const SIZE_KEY: Record<SubSize, Key> = {
  s: "player.size_s",
  m: "player.size_m",
  l: "player.size_l",
  xl: "player.size_xl",
  xxl: "player.size_xxl",
  xxxl: "player.size_xxxl",
};
const BG_KEY: Record<SubBg, Key> = {
  none: "player.bg_none",
  box: "player.bg_box",
  solid: "player.bg_solid",
};
const POS_KEY: Record<SubPos, Key> = {
  low: "player.pos_low",
  mid: "player.pos_mid",
  high: "player.pos_high",
};

function loadSubStyle(): SubStyle {
  try {
    const raw = localStorage.getItem(SUB_STYLE_KEY);
    if (raw) return { size: "m", bg: "box", pos: "mid", ...JSON.parse(raw) };
  } catch {
    /* ignore */
  }
  return { size: "m", bg: "box", pos: "mid" };
}

function cycle<T>(arr: T[], cur: T, dir: number): T {
  const i = arr.indexOf(cur);
  return arr[(i + dir + arr.length) % arr.length];
}

function fmt(sec: number): string {
  if (!isFinite(sec) || sec < 0) return "0:00";
  const s = Math.floor(sec % 60);
  const m = Math.floor(sec / 60) % 60;
  const h = Math.floor(sec / 3600);
  const mm = h > 0 ? String(m).padStart(2, "0") : String(m);
  return (h > 0 ? `${h}:` : "") + `${mm}:${String(s).padStart(2, "0")}`;
}

// HTMLMediaElement.audioTracks is non-standard and absent from the TS DOM lib (and from
// many browsers). We feature-detect it: where the platform exposes it (the webOS TV),
// the player can switch tracks; elsewhere the audio selector simply doesn't appear.
interface AudioTrackLike {
  language: string;
  label: string;
  enabled: boolean;
}
interface AudioTrackListLike {
  readonly length: number;
  [index: number]: AudioTrackLike;
}
interface AudioMeta {
  language: string;
  label: string;
}

function videoAudioTracks(v: HTMLVideoElement): AudioTrackListLike | null {
  const at = (v as unknown as { audioTracks?: AudioTrackListLike }).audioTracks;
  return at && typeof at.length === "number" ? at : null;
}

function audioTrackLabel(meta: AudioMeta, index: number): string {
  return meta.label || meta.language || `#${index + 1}`;
}

export default function PlayerView({ episodeId, onBack, onNext }: Props): React.JSX.Element {
  const { api, config } = useDevice();
  const { t } = useI18n();
  const [info, setInfo] = useState<PlaybackInfo | null>(null);
  const [series, setSeries] = useState<SeriesDetail | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [preparing, setPreparing] = useState(false); // a device variant is being built
  const [blocked, setBlocked] = useState(false); // unplayable here & optimization is off
  const [paused, setPaused] = useState(false);
  const [cur, setCur] = useState(0);
  const [dur, setDur] = useState(0);
  const [skip, setSkip] = useState<SkipZone>(null);
  const [skipFocused, setSkipFocused] = useState(false);
  const [ended, setEnded] = useState(false);
  const [endFocused, setEndFocused] = useState(true); // the end screen's button starts selected
  const [countdown, setCountdown] = useState(COUNTDOWN_START);
  const [subIdx, setSubIdx] = useState(-1);
  const [trackSrcs, setTrackSrcs] = useState<Record<string, string>>({}); // trackId -> blob URL
  const [audioList, setAudioList] = useState<AudioMeta[]>([]);
  const [audioIdx, setAudioIdx] = useState(-1);
  const [toast, setToast] = useState<string | null>(null);
  const [panelOpen, setPanelOpen] = useState(false);
  const [panelH, setPanelH] = useState(0);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [setFocus, setSetFocus] = useState(0); // which setting row is focused
  const [subStyle, setSubStyle] = useState<SubStyle>(loadSubStyle);
  const [row, setRow] = useState<Row>("controls");
  const [col, setCol] = useState(2); // default: play/pause
  const [epFocus, setEpFocus] = useState(0);

  const videoRef = useRef<HTMLVideoElement>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const barRef = useRef<HTMLDivElement>(null);
  const panelRef = useRef<HTMLDivElement>(null);
  const lastSaved = useRef(0);
  const creditsSavedFor = useRef<number | null>(null); // episode whose credits-entry save went out
  const autoAdvanced = useRef(false); // the end-screen countdown has already fired its jump
  // Which episode the on-screen playback info belongs to. During an episode switch the OLD
  // video keeps playing until the new info arrives — its timeupdate/ended events must not
  // be attributed to the NEW episode id, or the old episode's end position gets saved as
  // the new episode's resume point (and it "resumes" at the end of an unwatched episode).
  const loadedFor = useRef<number | null>(null);
  const cdTimer = useRef<ReturnType<typeof setInterval> | null>(null);
  const panelTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const handlerRef = useRef<(e: KeyboardEvent) => void>(() => undefined);
  const popRef = useRef<() => void>(() => undefined);

  const base = config?.serverUrl ?? "";
  const token = config?.deviceToken ?? null;

  useEffect(() => {
    if (!api) return undefined;
    // Reset the end-of-episode state SYNCHRONOUSLY on every episode change — not in ready().
    // Waiting for the fetch left the previous episode's end screen "live" during the load:
    // its countdown kept ticking against the NEW episode's next-id, so reaching zero (or a
    // re-render with countdown already 0) advanced one episode further — in the worst case
    // chaining through the whole season in one burst.
    setEnded(false);
    setSkip(null);
    setSkipFocused(false);
    setCountdown(COUNTDOWN_START);
    // The previous episode's video keeps rendering until the new playback info arrives;
    // stop it and detach its events from this episode id (see loadedFor above).
    loadedFor.current = null;
    videoRef.current?.pause();
    let cancelled = false;
    let timer = 0;
    let seriesFetched = false;
    const fetchSeries = (id: number): void => {
      if (seriesFetched) return;
      seriesFetched = true;
      api.getSeries(id).then((s) => {
        if (!cancelled) setSeries(s);
      }).catch(() => undefined);
    };
    const ready = (i: PlaybackInfo): void => {
      setPreparing(false);
      setBlocked(false);
      setInfo(i);
      setError(null);
      setEnded(false);
      setSkip(null);
      setCountdown(COUNTDOWN_START);
      setSubIdx(-1);
      setPanelOpen(false);
      lastSaved.current = 0;
      loadedFor.current = episodeId; // the video now (re)loads this episode's stream
    };
    const load = (): void => {
      api
        .getPlayback(episodeId)
        .then((i) => {
          if (cancelled) return;
          fetchSeries(i.series_id);
          if (i.variant_status === "preparing") {
            // The TV can't Direct Play this yet; a variant is building. Wait and re-ask.
            setPreparing(true);
            setBlocked(false);
            setInfo(i);
            setError(null);
            timer = window.setTimeout(load, PREPARE_POLL_MS);
            return;
          }
          if (i.variant_status === "unavailable") {
            // Can't play directly and optimization is off — don't spin; tell the user.
            setBlocked(true);
            setPreparing(false);
            setInfo(i);
            setError(null);
            return;
          }
          ready(i);
        })
        .catch((e: unknown) => {
          if (cancelled) return;
          // 503 is the one failure worth naming: the share holding the file is gone,
          // which says nothing about the episode and everything about the storage.
          setError(
            e instanceof HttpError && e.status === 503
              ? t("storage.playbackOffline")
              : String(e),
          );
        });
    };
    load();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
    // `t` is deliberately not a dependency: it changes identity on every render, and
    // re-running this would restart playback loading.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api, episodeId]);

  // <track> elements can't load cross-origin (the backend is on another origin than the TV
  // app), which the browser blocks ("Domains, protocols and ports must match"). CORS does
  // allow a fetch, so we fetch each subtitle (always VTT: SRT auto-converted, ASS via
  // &as=vtt) and hand <track> a same-origin blob URL — leaving the working <video> untouched.
  useEffect(() => {
    const tracks = info?.subtitle_tracks ?? [];
    let cancelled = false;
    const created: string[] = [];
    void (async () => {
      const next: Record<string, string> = {};
      for (const tr of tracks) {
        const url = mediaUrl(base, token, tr.format === "ass" ? `${tr.url}&as=vtt` : tr.url);
        if (!url) continue;
        try {
          const res = await fetch(url);
          if (!res.ok) continue;
          const text = await res.text();
          const blobUrl = URL.createObjectURL(new Blob([text], { type: "text/vtt" }));
          next[tr.id] = blobUrl;
          created.push(blobUrl);
        } catch {
          /* skip a track that fails to load; the others still work */
        }
      }
      if (cancelled) {
        created.forEach((u) => URL.revokeObjectURL(u));
        return;
      }
      setTrackSrcs(next); // replaces the prior episode's map (clears stale/colliding ids)
    })();
    return () => {
      cancelled = true;
      created.forEach((u) => URL.revokeObjectURL(u));
    };
  }, [info, base, token]);

  const flat: Episode[] = series ? series.seasons.flatMap((s) => s.episodes) : [];
  const curIdx = flat.findIndex((e) => e.id === episodeId);
  const prevEpisodeId = curIdx > 0 ? flat[curIdx - 1].id : null;
  const nextEpisodeId = curIdx >= 0 && curIdx + 1 < flat.length ? flat[curIdx + 1].id : null;

  const flashToast = (text: string): void => {
    setToast(text);
    setTimeout(() => setToast((prev) => (prev === text ? null : prev)), 2000);
  };

  const handleLoadedMetadata = (): void => {
    const v = videoRef.current;
    if (!v || !info) return;
    setDur(v.duration);
    // Resume only to a mid-episode position: a saved point in the closing seconds is
    // either credits the viewer walked away from or a leftover of the stale-save bug —
    // "resuming" there would start an unwatched episode at its end.
    if (info.resume_position > 5 && info.resume_position < v.duration - 30) {
      v.currentTime = info.resume_position;
    }
    // Re-apply the remembered subtitle choice on every episode.
    const pref = localStorage.getItem(SUB_PREF_KEY);
    let chosen = -1;
    if (pref && pref !== "off") {
      for (let i = 0; i < v.textTracks.length; i++) {
        const tt = v.textTracks[i];
        if (tt.language === pref || tt.label === pref) {
          chosen = i;
          break;
        }
      }
    }
    for (let i = 0; i < v.textTracks.length; i++) v.textTracks[i].mode = i === chosen ? "showing" : "disabled";
    setSubIdx(chosen);

    // Audio tracks (where the platform exposes them): apply the series' remembered language.
    const at = videoAudioTracks(v);
    if (at && at.length > 0) {
      const list: AudioMeta[] = [];
      for (let i = 0; i < at.length; i++) list.push({ language: at[i].language || "", label: at[i].label || "" });
      const audioPref = localStorage.getItem(AUDIO_PREF_PREFIX + info.series_id);
      let picked = -1;
      if (audioPref) {
        for (let i = 0; i < at.length; i++) if ((at[i].language || "") === audioPref) { picked = i; break; }
      }
      if (picked === -1) {
        for (let i = 0; i < at.length; i++) if (at[i].enabled) { picked = i; break; }
        if (picked === -1) picked = 0;
      }
      for (let i = 0; i < at.length; i++) at[i].enabled = i === picked;
      setAudioList(list);
      setAudioIdx(picked);
    } else {
      setAudioList([]);
      setAudioIdx(-1);
    }
  };

  const handleTimeUpdate = (): void => {
    const v = videoRef.current;
    if (!v || !info || !api) return;
    if (loadedFor.current !== episodeId) return; // stale event from the previous episode
    const pos = v.currentTime;
    setCur(pos);
    if (info.intro_start != null && info.intro_end != null && pos >= info.intro_start && pos < info.intro_end) {
      setSkip("intro");
    } else if (info.outro_start != null && pos >= info.outro_start) {
      setSkip("outro");
      if (creditsSavedFor.current !== episodeId) {
        // Reaching the credits marks the episode watched — save the moment it happens,
        // not on the 10s cadence, so leaving right away still counts.
        creditsSavedFor.current = episodeId;
        lastSaved.current = pos;
        void api.recordWatch(episodeId, { position_seconds: pos, duration_seconds: dur > 0 ? dur : undefined });
      }
    } else {
      setSkip(null);
      setSkipFocused(false); // the skip window passed
    }
    if (pos - lastSaved.current >= SAVE_INTERVAL_S) {
      lastSaved.current = pos;
      void api.recordWatch(episodeId, { position_seconds: pos, duration_seconds: dur > 0 ? dur : undefined });
    }
  };

  const handleEnded = (): void => {
    if (loadedFor.current !== episodeId) return; // the OLD episode finishing mid-switch
    if (api && info) void api.recordWatch(episodeId, { watched: true });
    autoAdvanced.current = false; // a fresh end screen may auto-advance exactly once
    setEndFocused(true);
    setEnded(true);
  };

  // The end screen's single action: Next episode, or Back when the season is over. Marks
  // the auto-advance as spent so the still-running countdown can't fire a second jump.
  const endAction = (): void => {
    autoAdvanced.current = true;
    if (nextEpisodeId !== null) onNext(nextEpisodeId);
    else onBack();
  };

  useEffect(() => {
    if (!ended) {
      if (cdTimer.current) clearInterval(cdTimer.current);
      return;
    }
    cdTimer.current = setInterval(() => setCountdown((c) => (c <= 1 ? 0 : c - 1)), 1000);
    return () => {
      if (cdTimer.current) clearInterval(cdTimer.current);
    };
  }, [ended]);

  useEffect(() => {
    // Guarded by a ref, not just state: this effect re-runs whenever nextEpisodeId changes,
    // and after advancing, `countdown` is still 0 for a render or two — without the ref the
    // recomputed next-id re-fired the advance (the runaway next-next-next chain).
    if (!ended || countdown !== 0 || autoAdvanced.current) return;
    endAction();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ended, countdown, nextEpisodeId, onBack, onNext]);

  useEffect(() => {
    if (info) rootRef.current?.focus();
  }, [info]);

  // Warm the episode thumbnails into the browser cache as soon as the series
  // loads, so the bottom panel opens instantly instead of fetching ~a dozen
  // images the first time it is shown.
  useEffect(() => {
    if (!series) return;
    for (const season of series.seasons) {
      for (const ep of season.episodes) {
        const src = mediaUrl(base, token, ep.thumbnail_url);
        if (src) {
          const im = new Image();
          im.src = src;
        }
      }
    }
  }, [series, base, token]);

  // Keep the focused episode card visible.
  useEffect(() => {
    if (!panelOpen || row !== "episodes") return;
    const el = document.querySelector(`[data-ep-idx="${epFocus}"]`);
    if (el instanceof HTMLElement) el.scrollIntoView({ inline: "center", block: "nearest" });
  }, [panelOpen, row, epFocus]);

  // Measure the panel so subtitles can slide just above it.
  useEffect(() => {
    if (panelOpen && panelRef.current) setPanelH(panelRef.current.offsetHeight);
  }, [panelOpen, flat.length]);



  const armPanelTimer = (): void => {
    if (panelTimer.current) clearTimeout(panelTimer.current);
    panelTimer.current = setTimeout(() => setPanelOpen(false), PANEL_TIMEOUT);
  };

  const openPanel = (): void => {
    setRow("controls");
    setCol(audioList.length > 0 ? 3 : 2); // focus play/pause (shifts when the audio button shows)
    setEpFocus(curIdx >= 0 ? curIdx : 0);
    setPanelOpen(true);
    armPanelTimer();
  };

  const closePanel = (): void => {
    if (panelTimer.current) clearTimeout(panelTimer.current);
    setPanelOpen(false);
    setSettingsOpen(false);
  };

  const persistStyle = (next: SubStyle): SubStyle => {
    localStorage.setItem(SUB_STYLE_KEY, JSON.stringify(next));
    return next;
  };

  const changeSetting = (rowIdx: number, dir: number): void => {
    setSubStyle((s) => {
      const next: SubStyle = { ...s };
      if (rowIdx === 0) next.size = cycle(SIZES, s.size, dir);
      else if (rowIdx === 1) next.bg = cycle(BGS, s.bg, dir);
      else next.pos = cycle(POSS, s.pos, dir);
      return persistStyle(next);
    });
  };

  const applySetting = (rowIdx: number, value: string): void => {
    setSetFocus(rowIdx);
    setSubStyle((s) => {
      const next: SubStyle = { ...s };
      if (rowIdx === 0) next.size = value as SubSize;
      else if (rowIdx === 1) next.bg = value as SubBg;
      else next.pos = value as SubPos;
      return persistStyle(next);
    });
  };

  const togglePlay = (): void => {
    const v = videoRef.current;
    if (!v) return;
    if (v.paused) void v.play();
    else v.pause();
  };

  const seekTo = (target: number): void => {
    const v = videoRef.current;
    if (v) v.currentTime = Math.max(0, Math.min(target, v.duration || target));
  };

  const seekBy = (d: number): void => {
    const v = videoRef.current;
    if (v) v.currentTime += d;
  };

  const cycleSubtitle = (): void => {
    const v = videoRef.current;
    if (!v) return;
    const n = v.textTracks.length;
    if (n === 0) {
      flashToast(t("player.noSubtitles"));
      return;
    }
    const next = subIdx + 1 >= n ? -1 : subIdx + 1;
    for (let i = 0; i < n; i++) v.textTracks[i].mode = i === next ? "showing" : "disabled";
    setSubIdx(next);
    // Remember the choice (by language/label) so the next episode applies it too.
    const tt = next === -1 ? null : v.textTracks[next];
    localStorage.setItem(SUB_PREF_KEY, next === -1 ? "off" : tt?.language || tt?.label || String(next));
    flashToast(
      next === -1
        ? t("player.subtitlesOff")
        : t("player.subtitles", { label: tt?.label || `#${next + 1}` }),
    );
  };

  const cycleAudio = (): void => {
    const v = videoRef.current;
    if (!v || !info) return;
    const at = videoAudioTracks(v);
    if (!at || at.length < 2) return;
    const next = (audioIdx + 1) % at.length;
    for (let i = 0; i < at.length; i++) at[i].enabled = i === next;
    setAudioIdx(next);
    // Remember the language for this series so the next episode keeps the same track.
    localStorage.setItem(AUDIO_PREF_PREFIX + info.series_id, at[next].language || "");
    flashToast(t("player.audio", { label: audioTrackLabel(audioList[next] ?? { language: "", label: "" }, next) }));
  };

  // With the credits running to (nearly) the file's end, skipping the outro and "next
  // episode" are the same act; a larger gap means post-credits content, so the chip must
  // only seek past the credits and keep playing.
  const outroLeadsToNext =
    info?.outro_end == null || dur <= 0 || dur - info.outro_end <= 10;

  const doSkip = (): void => {
    const v = videoRef.current;
    if (!v || !info) return;
    // Land a beat AFTER the marker: the fingerprint-matched end is soft by up to a
    // second where the theme crossfades into the episode, and landing inside that
    // tail would still show a flash of the intro/outro.
    if (skip === "intro" && info.intro_end != null) {
      v.currentTime = info.intro_end + SKIP_LANDING_MARGIN_S;
    } else if (skip === "outro") {
      if (outroLeadsToNext && nextEpisodeId !== null) onNext(nextEpisodeId);
      else if (info.outro_end != null) v.currentTime = info.outro_end + SKIP_LANDING_MARGIN_S;
    }
  };

  const runControl = (id: string): void => {
    if (id === "sub") cycleSubtitle();
    else if (id === "audio") cycleAudio();
    else if (id === "prev") {
      if (prevEpisodeId !== null) onNext(prevEpisodeId);
    } else if (id === "rew") seekBy(-10);
    else if (id === "play") togglePlay();
    else if (id === "fwd") seekBy(10);
    else if (id === "next") {
      if (nextEpisodeId !== null) onNext(nextEpisodeId);
    } else if (id === "skip") doSkip();
    else if (id === "set") {
      if (panelTimer.current) clearTimeout(panelTimer.current);
      setSetFocus(0);
      setSettingsOpen(true);
    }
  };

  // The transport buttons, in ←/→ focus order. Skip appears only inside its window.
  type Ctrl = { id: string; icon: string; big?: boolean; on?: boolean };
  const controls: Ctrl[] = [
    { id: "sub", icon: "subtitles", on: subIdx >= 0 },
    // Shown whenever the platform exposes a selectable audio track (kept visible even for a
    // single track so the controls layout stays stable and the feature is discoverable).
    ...(audioList.length > 0 ? [{ id: "audio", icon: "audio" } as Ctrl] : []),
    { id: "prev", icon: "prev" },
    { id: "play", icon: paused ? "play" : "pause", big: true },
    { id: "next", icon: "next" },
    // Skip-intro is its own action; skip-outro would duplicate the Next button, so only intro.
    ...(skip === "intro" ? [{ id: "skip", icon: "skip" }] : []),
    { id: "set", icon: "settings" },
  ];

  const playEpisode = (ep: Episode | undefined): void => {
    if (!ep) return;
    if (ep.id === episodeId) closePanel();
    else onNext(ep.id);
  };

  // Remote / Bluetooth-headset media keys do what the matching on-screen control does, in
  // every state of the player. Play and Pause are explicit rather than toggles, so a key the
  // platform's media layer also acts on can't flip the state back.
  const handleMediaKey = (key: MediaKey): void => {
    const v = videoRef.current;
    if (ended) {
      if (key === "play" || key === "toggle" || key === "next") endAction();
      return;
    }
    if (key === "play") void v?.play();
    else if (key === "pause" || key === "stop") v?.pause();
    else if (key === "toggle") togglePlay();
    else if (key === "forward") seekBy(10);
    else if (key === "rewind") seekBy(-10);
    else if (key === "next") {
      if (nextEpisodeId !== null) onNext(nextEpisodeId);
    } else if (prevEpisodeId !== null) onNext(prevEpisodeId);
  };

  const handleKeyDown = (e: KeyboardEvent): void => {
    const k = e.key;
    // Route every Back through history.back() -> our popstate handler (on webOS the
    // remote Back fires history.back() rather than a keydown). keyCode 461 = Back.
    if (k === "Escape" || k === "Backspace" || k === "GoBack" || e.keyCode === 461) {
      e.preventDefault();
      history.back();
      return;
    }

    const media = mediaKey(e);
    if (media) {
      e.preventDefault();
      handleMediaKey(media);
      return;
    }

    if (settingsOpen) {
      // Don't auto-close the panel while the settings sub-view is open.
      if (panelTimer.current) clearTimeout(panelTimer.current);
      if (k === "ArrowUp") {
        e.preventDefault();
        setSetFocus((f) => Math.max(0, f - 1));
      } else if (k === "ArrowDown") {
        e.preventDefault();
        setSetFocus((f) => Math.min(2, f + 1));
      } else if (k === "ArrowLeft") {
        e.preventDefault();
        changeSetting(setFocus, -1);
      } else if (k === "ArrowRight") {
        e.preventDefault();
        changeSetting(setFocus, 1);
      } else if (k === "Enter" || k === " ") {
        e.preventDefault();
        setSettingsOpen(false);
        armPanelTimer();
      }
      return;
    }

    if (ended) {
      // The end screen has a single button; it starts selected so plain remote stepping
      // works like the skip chip: Enter activates, Up releases, Down re-selects.
      if (k === "Enter" || k === " ") {
        e.preventDefault();
        if (endFocused) endAction();
        else setEndFocused(true);
      } else if (k === "ArrowDown") {
        e.preventDefault();
        setEndFocused(true);
      } else if (k === "ArrowUp") {
        e.preventDefault();
        setEndFocused(false);
      }
      return;
    }

    if (!panelOpen) {
      if (k === "Enter" || k === " ") {
        e.preventDefault();
        if (skipFocused) {
          doSkip(); // the user chose to skip
          setSkipFocused(false);
        } else togglePlay();
      } else if (k === "ArrowLeft") {
        if (!skipFocused) seekBy(-10);
      } else if (k === "ArrowRight") {
        if (!skipFocused) seekBy(10);
      } else if (k === "ArrowDown") {
        e.preventDefault();
        // First Down focuses the skip chip (if shown); a second Down opens the panel.
        if (skip !== null && !skipFocused) setSkipFocused(true);
        else {
          setSkipFocused(false);
          openPanel();
        }
      } else if (k === "ArrowUp") {
        e.preventDefault();
        if (skipFocused) setSkipFocused(false);
        else openPanel();
      }
      return;
    }

    // Panel open
    armPanelTimer();
    if (k === "ArrowUp") {
      e.preventDefault();
      if (row === "episodes") setRow("controls");
      else if (row === "controls") setRow("scrub");
      else closePanel(); // up from the scrubber closes
      return;
    }
    if (k === "ArrowDown") {
      e.preventDefault();
      if (row === "scrub") setRow("controls");
      else if (row === "controls") setRow("episodes");
      return;
    }
    if (k === "ArrowLeft") {
      e.preventDefault();
      if (row === "scrub") seekBy(-10);
      else if (row === "controls") setCol((c) => Math.max(0, c - 1));
      else setEpFocus((i) => Math.max(0, i - 1));
      return;
    }
    if (k === "ArrowRight") {
      e.preventDefault();
      if (row === "scrub") seekBy(10);
      else if (row === "controls") setCol((c) => Math.min(controls.length - 1, c + 1));
      else setEpFocus((i) => Math.min(flat.length - 1, i + 1));
      return;
    }
    if (k === "Enter" || k === " ") {
      e.preventDefault();
      if (row === "scrub") togglePlay();
      else if (row === "controls") {
        const c = controls[Math.min(col, controls.length - 1)];
        if (c) runControl(c.id);
      } else playEpisode(flat[epFocus]);
    }
  };

  const handleBarClick = (e: React.MouseEvent): void => {
    const bar = barRef.current;
    if (!bar || dur <= 0) return;
    const rect = bar.getBoundingClientRect();
    seekTo(((e.clientX - rect.left) / rect.width) * dur);
  };

  // Refresh the handlers the document-level listeners call (avoids stale closures).
  useEffect(() => {
    handlerRef.current = handleKeyDown;
    popRef.current = () => {
      if (settingsOpen) {
        setSettingsOpen(false);
        armPanelTimer();
        history.pushState({ mvPlayer: true }, "");
      } else if (panelOpen) {
        setPanelOpen(false);
        history.pushState({ mvPlayer: true }, "");
      } else {
        if (videoRef.current) {
          void api?.recordWatch(episodeId, { position_seconds: videoRef.current.currentTime });
        }
        onBack();
      }
    };
  });

  // A focused <div> is unreliable on webOS, so capture keys at the document level;
  // and the remote Back fires history.back() (not a keydown), so handle it via
  // popstate, with a pushed entry to consume instead of exiting the app.
  useEffect(() => {
    const onKey = (e: KeyboardEvent): void => handlerRef.current(e);
    const onPop = (): void => popRef.current();
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("popstate", onPop);
    history.pushState({ mvPlayer: true }, "");
    return () => {
      document.removeEventListener("keydown", onKey, true);
      window.removeEventListener("popstate", onPop);
    };
  }, []);

  if (error) {
    return (
      <div style={{ position: "fixed", top: 0, left: 0, right: 0, bottom: 0, background: theme.bg, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", color: "#f87171", gap: "1rem" }}>
        <p>{t("player.loadError", { error })}</p>
        <BackButton onClick={onBack} />
      </div>
    );
  }

  const streamUrl = info ? mediaUrl(base, token, info.stream_url) : undefined;
  const tracks = info?.subtitle_tracks ?? [];
  const pct = dur > 0 ? (cur / dur) * 100 : 0;
  const prepProgress = info?.prepare_progress ?? 0;
  const prepEta = info?.prepare_eta_seconds ?? null;
  const prepareLabel =
    prepProgress > 0
      ? `${prepProgress}%${prepEta ? ` · ${t("player.etaApprox", { minutes: Math.max(1, Math.round(prepEta / 60)) })}` : ""}`
      : t("player.queued");
  const subShift = panelOpen ? (panelH > 0 ? `-${panelH + 20}px` : "-46vh") : POS_BASE[subStyle.pos];
  const cueCss = `video::cue { font-size: ${SIZE_VH[subStyle.size]}; background-color: ${BG_COLOR[subStyle.bg]}; color: #fff; text-shadow: -1px -1px 2px #000, 1px -1px 2px #000, -1px 1px 2px #000, 1px 1px 2px #000, 0 2px 5px rgba(0,0,0,0.9); }`;
  const rootStyle = {
    position: "fixed",
    top: 0, left: 0, right: 0, bottom: 0,
    background: "#000",
    outline: "none",
    "--sub-shift": subShift,
  } as React.CSSProperties;

  return (
    <div ref={rootRef} style={rootStyle}>
      <style>{cueCss}</style>
      {!info && !preparing && !blocked && (
        <div style={{ position: "absolute", top: 0, left: 0, right: 0, bottom: 0, display: "flex", alignItems: "center", justifyContent: "center" }}>
          <Loader />
        </div>
      )}

      {blocked && (
        <div style={{ position: "absolute", top: 0, left: 0, right: 0, bottom: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: "1.1rem", background: theme.bg, textAlign: "center", padding: "2rem" }}>
          <div style={{ fontSize: "1.5rem", fontWeight: 800, color: "#fff" }}>{t("player.blockedTitle")}</div>
          <div style={{ fontSize: "1rem", color: theme.muted, maxWidth: 680, lineHeight: 1.5 }}>
            {t("player.blockedBody")}
          </div>
          <BackButton onClick={onBack} />
        </div>
      )}

      {preparing && (
        <div style={{ position: "absolute", top: 0, left: 0, right: 0, bottom: 0, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", gap: "1.1rem", background: theme.bg, textAlign: "center", padding: "2rem" }}>
          <div style={{ fontSize: "1.5rem", fontWeight: 800, color: "#fff" }}>{t("player.preparingTitle")}</div>
          <div style={{ fontSize: "1rem", color: theme.muted, maxWidth: 680, lineHeight: 1.5 }}>
            {t("player.preparingBody")}
          </div>
          <div style={{ width: 440, marginTop: "0.2rem" }}>
            <div style={{ height: 12, borderRadius: 999, background: "rgba(255,255,255,0.1)", overflow: "hidden" }}>
              <div style={{ width: `${info?.prepare_progress ?? 0}%`, height: "100%", background: theme.gradient, transition: "width 0.5s ease" }} />
            </div>
            <div style={{ marginTop: "0.7rem", fontSize: "1.15rem", fontWeight: 700, color: "#fff" }}>{prepareLabel}</div>
          </div>
          <BackButton onClick={onBack} />
        </div>
      )}

      {info && !preparing && !blocked && (
        <video
          ref={videoRef}
          src={streamUrl}
          style={{ width: "100%", height: "100%", objectFit: "contain" }}
          autoPlay
          onClick={() => (panelOpen ? closePanel() : togglePlay())}
          onLoadedMetadata={handleLoadedMetadata}
          onTimeUpdate={handleTimeUpdate}
          onEnded={handleEnded}
          onPlay={() => setPaused(false)}
          onPause={() => setPaused(true)}
        >
          {/* Always render the <track> (even before its blob is ready) so textTracks
              indices stay aligned with subtitle_tracks for the selector/cycle. */}
          {tracks.map((tr) => (
            <track key={tr.id} kind="subtitles" label={tr.label} src={trackSrcs[tr.id]} srcLang={tr.language ?? undefined} />
          ))}
        </video>
      )}

      {toast && (
        <div style={{ position: "absolute", top: "2.5rem", left: "50%", transform: "translateX(-50%)", background: "rgba(0,0,0,0.85)", color: "#fff", padding: "0.5rem 1.3rem", borderRadius: 999, fontSize: "1rem" }}>{toast}</div>
      )}

      {/* Skip chip on the video (when the panel is closed) */}
      {skip !== null && !ended && !panelOpen && (
        <div
          onClick={() => {
            doSkip();
            setSkipFocused(false);
          }}
          style={{
            position: "absolute",
            right: "3rem",
            bottom: "3rem",
            display: "flex",
            alignItems: "center",
            gap: "0.5rem",
            background: theme.gradient,
            color: "#fff",
            padding: "0.7rem 1.3rem",
            borderRadius: theme.radius,
            fontWeight: 700,
            cursor: "pointer",
            border: `3px solid ${skipFocused ? "#fff" : "transparent"}`,
            boxShadow: skipFocused ? "0 0 22px rgba(122,77,255,0.9)" : "none",
            transform: skipFocused ? "scale(1.05)" : "none",
            transition: "transform 0.12s ease, box-shadow 0.12s ease",
          }}
        >
          <Icon name="skip" size={18} />
          {(skip === "intro"
            ? t("player.skipIntro")
            : outroLeadsToNext && nextEpisodeId !== null
              ? t("player.nextEpisode")
              : t("player.skipOutro")) + (skipFocused ? " ⏎" : " ▼")}
        </div>
      )}

      {/* Bottom panel (▼) — Plex-style */}
      {info && panelOpen && (
        <div
          ref={panelRef}
          style={{
            position: "absolute",
            left: 0,
            right: 0,
            bottom: 0,
            padding: "1.6rem 3rem 1.8rem",
            background: "linear-gradient(to top, rgba(5,6,11,0.97) 30%, rgba(5,6,11,0.6) 80%, transparent)",
          }}
        >
          {/* Title + meta */}
          <div style={{ marginBottom: "0.9rem" }}>
            <div style={{ fontSize: "1.5rem", fontWeight: 800, color: "#fff" }}>{info.series_title}</div>
            <div style={{ fontSize: "0.95rem", color: theme.muted, marginTop: 2 }}>
              {t("ep.seasonEpisode", { season: info.season_number, episode: info.episode_number })}
              {info.episode_title ? ` — ${info.episode_title}` : ""}
            </div>
          </div>

          {/* Scrubber (margins, not flex gap — gap is unreliable on webOS Chrome 87) */}
          <div style={{ display: "flex", alignItems: "center", color: "#fff", marginBottom: "1.5rem", height: 24 }}>
            <span style={{ fontSize: "0.95rem", fontVariantNumeric: "tabular-nums", width: 74, textAlign: "right", marginRight: "1.3rem" }}>{fmt(cur)}</span>
            <div
              ref={barRef}
              onClick={handleBarClick}
              style={{ flex: 1, height: 8, background: "rgba(255,255,255,0.22)", borderRadius: 999, cursor: "pointer", position: "relative", boxShadow: row === "scrub" ? `0 0 0 3px ${theme.accent}` : "none" }}
            >
              <div style={{ width: `${pct}%`, height: "100%", background: theme.gradient, borderRadius: 999 }} />
              <div style={{ position: "absolute", left: `${pct}%`, top: "50%", transform: "translate(-50%,-50%)", width: row === "scrub" ? 20 : 14, height: row === "scrub" ? 20 : 14, borderRadius: "50%", background: "#fff", boxShadow: "0 0 8px rgba(122,77,255,0.8)" }} />
            </div>
            <span style={{ fontSize: "0.95rem", fontVariantNumeric: "tabular-nums", width: 74, marginLeft: "1.3rem" }}>{fmt(dur)}</span>
          </div>

          {/* Transport controls — fixed box size + margins so focus never reflows */}
          <div style={{ display: "flex", justifyContent: "center", alignItems: "center", marginBottom: "1.5rem", height: 66 }}>
            {controls.map((c, i) => {
              const active = row === "controls" && Math.min(col, controls.length - 1) === i;
              const size = c.big ? 62 : 50;
              return (
                <div
                  key={c.id}
                  onClick={() => {
                    setRow("controls");
                    setCol(i);
                    runControl(c.id);
                    armPanelTimer();
                  }}
                  style={{
                    width: size,
                    height: size,
                    flexShrink: 0,
                    margin: "0 0.55rem",
                    boxSizing: "border-box",
                    borderRadius: "50%",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    cursor: "pointer",
                    color: active ? "#fff" : c.on ? theme.accent : "#e8e8f0",
                    background: active ? theme.gradient : "rgba(255,255,255,0.1)",
                    border: `2px solid ${active ? "transparent" : "rgba(255,255,255,0.18)"}`,
                    boxShadow: active ? "0 0 20px rgba(122,77,255,0.7)" : "none",
                    transition: "background 0.12s ease, box-shadow 0.12s ease, color 0.12s ease",
                  }}
                >
                  <Icon name={c.icon} size={c.big ? 28 : 22} />
                </div>
              );
            })}
          </div>

          {/* Subtitle settings sub-view (gear) replaces the episode strip */}
          {settingsOpen ? (
            <div>
              <div style={{ fontSize: "0.95rem", fontWeight: 700, color: "#fff", marginBottom: "0.7rem" }}>{t("player.subtitleSettings")}</div>
              {[
                { label: t("player.size"), options: SIZES.map((v) => ({ v: v as string, l: t(SIZE_KEY[v]) })), cur: subStyle.size as string },
                { label: t("player.background"), options: BGS.map((v) => ({ v: v as string, l: t(BG_KEY[v]) })), cur: subStyle.bg as string },
                { label: t("player.position"), options: POSS.map((v) => ({ v: v as string, l: t(POS_KEY[v]) })), cur: subStyle.pos as string },
              ].map((def, ri) => (
                <div
                  key={def.label}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    marginBottom: "0.55rem",
                    padding: "0.45rem 0.7rem",
                    borderRadius: 10,
                    border: `2px solid ${setFocus === ri ? theme.accent : "transparent"}`,
                    background: setFocus === ri ? "rgba(122,77,255,0.14)" : "transparent",
                  }}
                >
                  {/* rem-based min-width (not a fixed 100px) so the label scales with the TV's
                      font size and long labels (Background/Position) can't slide under the pills */}
                  <span style={{ minWidth: "7rem", flexShrink: 0, whiteSpace: "nowrap", marginRight: "1rem", color: theme.muted, fontSize: "0.92rem" }}>{def.label}</span>
                  <div style={{ display: "flex", flexWrap: "wrap", flex: 1, minWidth: 0 }}>
                    {def.options.map((opt) => {
                      const sel = opt.v === def.cur;
                      return (
                        <span
                          key={opt.v}
                          onClick={() => applySetting(ri, opt.v)}
                          style={{
                            marginRight: "0.6rem",
                            marginBottom: "0.35rem",
                            padding: "0.32rem 0.95rem",
                            borderRadius: 999,
                            fontSize: "0.9rem",
                            fontWeight: 600,
                            cursor: "pointer",
                            color: sel ? "#fff" : theme.muted,
                            background: sel ? theme.gradient : "rgba(255,255,255,0.08)",
                          }}
                        >
                          {opt.l}
                        </span>
                      );
                    })}
                  </div>
                </div>
              ))}
              <div style={{ marginTop: "0.5rem", color: theme.muted, fontSize: "0.78rem" }}>{t("player.settingsHint")}</div>
            </div>
          ) : (
            <>
              <div style={{ fontSize: "0.9rem", fontWeight: 700, color: "#fff", marginBottom: "0.6rem" }}>{t("player.episodes")}</div>
              <div className="mv-row" style={{ display: "flex", overflowX: "auto", paddingBottom: "0.3rem" }}>
                {flat.map((ep, i) => {
              const focused = row === "episodes" && i === epFocus;
              const isCurrent = ep.id === episodeId;
              const thumb = mediaUrl(base, token, ep.thumbnail_url);
              const label =
                ep.end_number != null
                  ? t("ep.episodeRange", { from: ep.number, to: ep.end_number })
                  : t("ep.episodeOnly", { episode: ep.number });
              return (
                <div
                  key={ep.id}
                  data-ep-idx={i}
                  onClick={() => {
                    setRow("episodes");
                    setEpFocus(i);
                    playEpisode(ep);
                  }}
                  style={{
                    width: EP_W,
                    flexShrink: 0,
                    marginRight: "0.8rem",
                    background: theme.surface,
                    border: `3px solid ${focused ? theme.accent : isCurrent ? "rgba(122,77,255,0.5)" : "transparent"}`,
                    borderRadius: theme.radius,
                    cursor: "pointer",
                    color: ep.watched ? theme.muted : theme.text,
                    overflow: "hidden",
                    boxShadow: focused ? "0 0 16px rgba(122,77,255,0.6)" : "none",
                  }}
                >
                  {thumb ? (
                    <img src={thumb} alt="" style={{ width: "100%", height: EP_H, objectFit: "cover", display: "block" }} />
                  ) : (
                    <div style={{ width: "100%", height: EP_H, background: "#11131f" }} />
                  )}
                  <div style={{ padding: "0.45rem 0.6rem" }}>
                    <div style={{ fontWeight: 600, fontSize: "0.82rem" }}>
                      {label}{isCurrent ? " ●" : ""}{ep.watched ? " ✓" : ""}
                    </div>
                    {ep.title && (
                      <div style={{ fontSize: "0.7rem", color: theme.muted, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{ep.title}</div>
                    )}
                  </div>
                </div>
              );
            })}
              </div>
            </>
          )}
        </div>
      )}

      {/* Ended overlay */}
      {ended && (
        <div style={{ position: "absolute", top: 0, left: 0, right: 0, bottom: 0, background: "rgba(5,6,11,0.82)", display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", color: "#fff", gap: "1rem" }}>
          <p style={{ fontSize: "1.6rem", fontWeight: 800 }}>{t("player.episodeEnded")}</p>
          <p style={{ color: theme.muted }}>
            {nextEpisodeId !== null
              ? t("player.nextIn", { seconds: countdown })
              : t("player.backIn", { seconds: countdown })}
          </p>
          <button
            onClick={endAction}
            style={{
              ...pillStyle,
              background: theme.gradient,
              border: `3px solid ${endFocused ? "#fff" : "transparent"}`,
              boxShadow: endFocused ? "0 0 22px rgba(122,77,255,0.9)" : "none",
              transform: endFocused ? "scale(1.05)" : "none",
              transition: "transform 0.12s ease, box-shadow 0.12s ease",
            }}
          >
            {(nextEpisodeId !== null ? t("player.nextEpisode") : t("common.back")) + (endFocused ? " ⏎" : "")}
          </button>
        </div>
      )}
    </div>
  );
}

const pillStyle: React.CSSProperties = {
  background: "rgba(255,255,255,0.08)",
  border: "1px solid rgba(255,255,255,0.15)",
  borderRadius: 999,
  color: "#fff",
  padding: "0.6rem 1.5rem",
  cursor: "pointer",
  fontWeight: 700,
  fontSize: "1rem",
};
