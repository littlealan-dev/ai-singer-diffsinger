import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from "react";
import clsx from "clsx";
import type { OpenSheetMusicDisplay } from "opensheetmusicdisplay";
import { Link, useParams } from "react-router-dom";
import { Check, ChevronDown, Loader2, Mic, Minus, Pause, Piano, Play, Plus, Settings, Share2, Square, Volume2 } from "lucide-react";
import { getGlobalAudioContext, resumeGlobalAudioContext } from "@waveform-playlist/playout";
import {
  ApiError,
  fetchShareAudio,
  fetchShareMidi,
  fetchSharePage,
  fetchShareScore,
  type PerformanceMeasureMapEntry,
  type SharePageData,
  SONG_LICENSES,
  type SongInfoFields,
} from "../api";
import { marketingUrl } from "../constants";
import { useAuth } from "../hooks/useAuth";
import { createPerformanceMeasureLookup, positionNativeScoreCursor } from "../scorePlayback";
import {
  ScorePlayerEngine,
  type ScorePlayerPlaybackControls,
} from "../player/ScorePlayerEngine";
import { ReverbOutput } from "../player/reverb";
import {
  HorizontalScoreRenderer,
  HorizontalViewIcon,
  PageScoreRenderer,
  SHARE_MIN_ZOOM,
  PageViewIcon,
  countParallelScoreStaves,
  getHorizontalScoreIncrementalBatchSize,
  scrollScoreMeasureIntoView,
  type HorizontalScoreRendererHandle,
  type ScorePreviewLayout,
} from "../player/score";
import {
  DEFAULT_INSTRUMENTAL_BUS,
  instrumentalTrackKey,
  vocalsInBothModes,
  type InstrumentalTrackState,
  type MultiTrackAudioTrack,
  type VocalMode,
} from "../player/tracks";
import {
  shareControlUse, shareCtaClick, shareLinkCopied, shareListenProgress, sharePageUnavailable,
  sharePageView, sharePlay, type ShareControl,
} from "../analytics";
import { playThroughSilentSwitch, silentSwitchPlayerState } from "../player/silentSwitch";
import { instrumentsToTurnOn, startRows, type ShareRows } from "./startRows";
import "./SharePage.css";

type Load =
  | { kind: "loading" }
  | { kind: "off" }
  | { kind: "busy" }
  | { kind: "error"; message: string }
  | { kind: "ready"; data: SharePageData };

const decodeShareTake = async (url: string): Promise<AudioBuffer> =>
  getGlobalAudioContext().decodeAudioData(await fetchShareAudio(url));

/** A shared Song: the score and its sung parts, to listen to and follow. Nothing here edits or saves. */
export default function SharePage() {
  const { token = "" } = useParams();
  return <SharedLink key={token} token={token} />;
}

function SharedLink({ token }: { token: string }) {
  const { authReady, user } = useAuth();
  const [load, setLoad] = useState<Load>({ kind: "loading" });
  const pageReported = useRef(false);

  useEffect(() => {
    const meta = document.createElement("meta");
    meta.name = "robots";
    meta.content = "noindex, nofollow";
    document.head.append(meta);
    return () => meta.remove();
  }, []);

  useEffect(() => {
    // The owner is recognised by their sign-in, so wait until it is known.
    if (!authReady) return;
    let cancelled = false;
    fetchSharePage(token)
      .then((data) => {
        if (!cancelled) setLoad({ kind: "ready", data });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404 && err.code === "share_off") setLoad({ kind: "off" });
        else if (err instanceof ApiError && err.status === 429) setLoad({ kind: "busy" });
        else setLoad({ kind: "error", message: err instanceof Error ? err.message : "Couldn't open this song." });
      });
    return () => {
      cancelled = true;
    };
  }, [authReady, token]);

  useEffect(() => {
    if (load.kind === "ready") document.title = `${load.data.title} · SightSinger`;
    if (load.kind === "loading" || pageReported.current) return;
    pageReported.current = true;
    if (load.kind !== "ready") {
      sharePageUnavailable(load.kind);
      return;
    }
    const { player, info, is_owner: isOwner } = load.data;
    sharePageView({
      signedIn: Boolean(user),
      isOwner,
      layout: window.matchMedia("(min-width: 900px) and (orientation: landscape)").matches ? "laptop" : "portrait",
      parts: player.vocals.length,
      bothModes: vocalsInBothModes(player.vocals),
      hasInstruments: Boolean(player.midi_url),
      infoFields: info ? [
        info.subtitle, ...songInfoRows(info).map(([, value]) => value),
        info.score_copyright, info.description,
      ].filter(Boolean).length : 0,
      license: info?.license ?? "all_rights_reserved",
    });
  }, [load, user]);

  return (
    <div className="share-page">
      <header className="share-page-header">
        <Link to="/" className="share-page-brand" onClick={() => shareCtaClick("brand")}>
          <span className="brand-banner-crop" aria-label="SightSinger">
            <img className="brand-banner" src="/content/images/logo-hackaton-white.png" alt="" />
          </span>
        </Link>
        {/* With a song shown, the button sits by its Share button instead. */}
        {load.kind === "ready" ? null : (
          <div className="share-page-header-actions">
            <ShareCta ownSongId={null} />
          </div>
        )}
      </header>
      {load.kind === "loading" ? (
        <p className="share-page-message" role="status">Loading…</p>
      ) : load.kind === "off" ? (
        <p className="share-page-message">This link was turned off</p>
      ) : load.kind === "busy" ? (
        <p className="share-page-message" role="alert">Too many requests. Try again in a minute.</p>
      ) : load.kind === "error" ? (
        <p className="share-page-message" role="alert">{load.message}</p>
      ) : (
        <SharedSong data={load.data} />
      )}
    </div>
  );
}

function SharedSong({ data }: { data: SharePageData }) {
  const summary = data.score.summary;
  const [rows, setRows] = useState<ShareRows>(() => startRows(data.player, summary.performance_midi));
  const [modeShown, setModeShown] = useState<VocalMode>("lyrics");
  const [scoreXml, setScoreXml] = useState<string | null>(null);
  const [scoreError, setScoreError] = useState<string | null>(null);
  const [decoded, setDecoded] = useState<ReadonlyMap<string, AudioBuffer>>(() => new Map());
  const [vocalsRequested, setVocalsRequested] = useState(false);
  const [decoding, setDecoding] = useState(false);
  const [instrumentsArmed, setInstrumentsArmed] = useState(false);
  const [midiUrl, setMidiUrl] = useState<string | null>(null);
  const [controls, setControls] = useState<ScorePlayerPlaybackControls | null>(null);
  const [playing, setPlaying] = useState(false);
  const [engineLoading, setEngineLoading] = useState(false);
  const [playerError, setPlayerError] = useState<string | null>(null);
  // From a Play tap until playback starts: the parts can take a few seconds to load.
  const [starting, setStarting] = useState(false);
  const [volume, setVolume] = useState(1);
  const [engineError, setEngineError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [seekBarHost, setSeekBarHost] = useState<HTMLDivElement | null>(null);
  // The owner's room, as saved with the Song. A room that can't be loaded plays dry.
  const [reverbOutput] = useState(() => new ReverbOutput());
  const controlsRef = useRef<ScorePlayerPlaybackControls | null>(null);
  const assetsReadyRef = useRef(false);
  const playPendingRef = useRef(false);
  const midiPendingRef = useRef(false);
  const firstVocalKey = useRef<string>();
  const sentFirstTrackFlag = useRef(false);
  const playReported = useRef(false);
  const usedControls = useRef(new Set<ShareControl>());
  const listenedMarks = useRef(new Set<number>());
  const timelineDuration = useRef(0);
  const lastPlaybackPosition = useRef(0);
  const wasPlaying = useRef(false);
  const canvasRef = useRef<HTMLDivElement | null>(null);
  const rendererRef = useRef<HorizontalScoreRendererHandle | null>(null);
  const pageOsmdRef = useRef<OpenSheetMusicDisplay | null>(null);
  // The page view by default, as in the app.
  const [layout, setLayout] = useState<ScorePreviewLayout>("page");
  // null until the viewer zooms: the page view fits the zoom to the score and the screen.
  const [zoomLevel, setZoomLevel] = useState<number | null>(null);
  const [fittedZoom, setFittedZoom] = useState<number | null>(null);
  const zoomShown = zoomLevel ?? fittedZoom;
  const layoutRef = useRef(layout);
  layoutRef.current = layout;
  const lookupRef = useRef(createPerformanceMeasureLookup());
  const activeMeasureKeyRef = useRef<string | null>(null);
  // Stable, as in the app; the renderers also read them from a ref, so a new function never redraws the score.
  const handleHorizontalRenderer = useCallback((renderer: HorizontalScoreRendererHandle | null) => {
    rendererRef.current = renderer;
    activeMeasureKeyRef.current = null;
  }, []);
  const handleScoreReady = useCallback(() => setScoreError(null), []);
  const handleScoreRenderError = useCallback(() => setScoreError("Couldn't show the score."), []);

  const bothModes = vocalsInBothModes(rows.vocals);
  const shownVocalRows = useMemo(
    () => (bothModes ? rows.vocals.filter((row) => row.mode === modeShown) : rows.vocals),
    [bothModes, modeShown, rows.vocals]
  );
  const hasInstrumentRows = rows.instruments.length > 0 && Boolean(data.player.midi_url);
  const anyInstrumentOn = hasInstrumentRows && rows.instruments.some((row) => row.on);
  const [ownerInstrumentKeys] = useState(() => instrumentsToTurnOn(rows.instruments));

  const recordControl = useCallback((control: ShareControl) => {
    if (usedControls.current.has(control)) return;
    usedControls.current.add(control);
    shareControlUse(control);
  }, []);

  useEffect(() => {
    if (!seekBarHost) return;
    // The engine portals its range input into this host. Native input events
    // distinguish an explicit seek from the engine updating the displayed value.
    const recordSeek = () => recordControl("seek");
    seekBarHost.addEventListener("input", recordSeek);
    return () => seekBarHost.removeEventListener("input", recordSeek);
  }, [seekBarHost, recordControl]);

  useEffect(() => {
    let cancelled = false;
    fetchShareScore(data.score.url)
      .then((xml) => {
        if (!cancelled) setScoreXml(xml);
      })
      .catch((err: unknown) => {
        if (!cancelled) setScoreError(err instanceof Error ? err.message : "Couldn't load the score.");
      });
    return () => {
      cancelled = true;
    };
  }, [data.score.url]);

  // Start downloading on Play. Request the chosen mode's first track first
  // so passive page views never count as plays.
  useEffect(() => {
    if (!vocalsRequested) return;
    let cancelled = false;
    const vocals = [...data.player.vocals];
    const firstIndex = vocals.findIndex((vocal) => vocal.key === firstVocalKey.current);
    if (firstIndex > 0) vocals.unshift(...vocals.splice(firstIndex, 1));
    void Promise.allSettled(vocals.map(async (vocal, index) => {
      let url = vocal.audio_url;
      if (index === 0 && !data.is_owner && !sentFirstTrackFlag.current) {
        sentFirstTrackFlag.current = true;
        url += `${url.includes("?") ? "&" : "?"}first=1`;
      }
      return [vocal.key, await decodeShareTake(url)] as const;
    })).then((results) => {
      if (cancelled) return;
      const next = new Map<string, AudioBuffer>();
      results.forEach((result) => {
        if (result.status === "fulfilled") next.set(result.value[0], result.value[1]);
      });
      if (next.size < vocals.length) setPlayerError("Some sung parts couldn't be loaded.");
      setDecoded(next);
      setDecoding(false);
    });
    return () => {
      cancelled = true;
    };
  }, [data.is_owner, data.player.vocals, vocalsRequested]);

  // The instruments' MIDI, and with it the soundfont, load only once a Play needs them.
  useEffect(() => {
    if (!instrumentsArmed || !data.player.midi_url) return;
    let cancelled = false;
    let objectUrl: string | null = null;
    fetchShareMidi(data.player.midi_url)
      .then((blob) => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(blob);
        midiPendingRef.current = false;
        setMidiUrl(objectUrl);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setPlayerError(err instanceof Error ? err.message : "Couldn't load the instruments.");
        midiPendingRef.current = false;
        setInstrumentsArmed(false);
        if (playPendingRef.current && assetsReadyRef.current) startPlayback();
      });
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
    // startPlayback reads refs only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [instrumentsArmed, data.player.midi_url]);

  const vocalTracks = useMemo<MultiTrackAudioTrack[]>(
    () =>
      shownVocalRows.map((row) => ({
        key: row.key,
        label: row.label,
        audioUrl: row.audio_url,
        sourceJobId: row.key,
        durationSeconds: row.duration_seconds ?? null,
        scoreZeroSeconds: row.score_zero_seconds,
        mode: row.mode,
        muted: !row.on,
        solo: false,
        volume: row.level,
      })),
    [shownVocalRows]
  );
  const instrumentalTracks = useMemo<InstrumentalTrackState[]>(
    () =>
      instrumentsArmed
        ? [
            ...rows.instruments.map(({ level, on, ...row }) => ({ ...row, muted: !on, solo: false, volume: level })),
            ...rows.silent.map((row) => ({ ...row, muted: true, solo: false })),
          ]
        : [],
    [instrumentsArmed, rows.instruments, rows.silent]
  );
  const instrumentalMidiTrackKeys = useMemo(
    () => (summary.performance_midi?.instrumental_parts ?? []).filter((part) => part.eligible).map(instrumentalTrackKey),
    [summary.performance_midi]
  );
  const measuresPerBatch = useMemo(
    () =>
      getHorizontalScoreIncrementalBatchSize(
        scoreXml ? countParallelScoreStaves(scoreXml, 1) : 1
      ),
    [scoreXml]
  );

  const startPlayback = useCallback(() => {
    const current = controlsRef.current;
    if (!current) return;
    playPendingRef.current = false;
    void current.play().then(() => {
      setStarting(false);
      setPlaying(true);
    }).catch((err: unknown) => {
      setStarting(false);
      setPlayerError(err instanceof Error ? err.message : "Couldn't start playback.");
    });
  }, []);

  const handleControlsChange = useCallback((next: ScorePlayerPlaybackControls | null) => {
    controlsRef.current = next;
    setControls((current) => (next ? current ?? next : null));
  }, []);
  const handleEngineLoading = useCallback(() => {
    assetsReadyRef.current = false;
    setEngineLoading(true);
  }, []);
  const handleEngineReady = useCallback(() => {
    assetsReadyRef.current = true;
    setEngineLoading(false);
    if (playPendingRef.current && !midiPendingRef.current) startPlayback();
  }, [startPlayback]);

  useEffect(() => {
    controls?.setMasterVolume(volume);
  }, [controls, volume]);

  useEffect(() => {
    reverbOutput.set(data.player.reverb ?? null);
  }, [reverbOutput, data.player.reverb]);

  const recordProgress = useCallback((seconds: number) => {
    const duration = timelineDuration.current;
    if (duration <= 0) return;
    for (const percent of [25, 50, 75, 100] as const) {
      if (seconds < duration * percent / 100 || listenedMarks.current.has(percent)) continue;
      listenedMarks.current.add(percent);
      shareListenProgress(percent);
    }
  }, []);

  const handleDuration = useCallback((seconds: number) => {
    timelineDuration.current = seconds;
  }, []);

  const handlePlaybackStateChange = useCallback((isPlaying: boolean) => {
    // The engine can reach the end between animation frames. Explicit pause
    // and stop clear wasPlaying before the engine reports the state change.
    const remaining = timelineDuration.current - lastPlaybackPosition.current;
    if (!isPlaying && wasPlaying.current && remaining <= 0.25) {
      recordProgress(timelineDuration.current);
    }
    wasPlaying.current = isPlaying;
    setPlaying(isPlaying);
    if (isPlaying) setStarting(false);
  }, [recordProgress]);

  const handlePosition = useCallback((seconds: number) => {
    lastPlaybackPosition.current = seconds;
    recordProgress(seconds);
    const map = summary.performance_measure_map;
    const entries = data.player.repeats ? map?.expanded : map?.written;
    const measure: PerformanceMeasureMapEntry | null = lookupRef.current(entries, seconds);
    const horizontal = layoutRef.current === "horizontal";
    const renderer = horizontal ? rendererRef.current : null;
    const osmd = horizontal ? renderer?.osmd : pageOsmdRef.current;
    if (!measure || !osmd) return;
    const key = `${measure.played_measure_index}:${measure.source_measure_index}`;
    if (activeMeasureKeyRef.current === key) return;
    try {
      renderer?.ensureSourceMeasureRendered(measure.source_measure_index);
      if (!positionNativeScoreCursor(osmd, measure.source_measure_index)) return;
      activeMeasureKeyRef.current = key;
      const cursorElement = osmd.cursor.cursorElement;
      cursorElement.classList.add("score-active-measure-highlight");
      cursorElement.dataset.testid = "active-score-measure";
      const canvas = canvasRef.current;
      if (canvas) scrollScoreMeasureIntoView(canvas, cursorElement, layoutRef.current);
    } catch {
      // The cursor is visual only; it never stops playback.
    }
  }, [data.player.repeats, recordProgress, summary.performance_measure_map]);

  const handlePlay = () => {
    setPlayerError(null);
    setStarting(true);
    if (!playReported.current) {
      playReported.current = true;
      const mode = bothModes ? modeShown : shownVocalRows[0]?.mode ?? "lyrics";
      sharePlay(mode, shownVocalRows.filter((row) => row.on).length, anyInstrumentOn);
    }

    // In the user gesture, before waiting for the first audio response: play through the
    // iPhone's silent switch, as a video does, then resume the player's audio context. That is
    // the player's own context, which it would otherwise first create once the parts have
    // loaded: iPhone browsers start a context only inside a tap, so it would stay silent.
    playThroughSilentSwitch();
    void resumeGlobalAudioContext().catch(() => {});
    const loadVocals = !vocalsRequested && data.player.vocals.length > 0;
    if (loadVocals) {
      firstVocalKey.current = (shownVocalRows.find((row) => row.on) ?? shownVocalRows[0])?.key;
      setVocalsRequested(true);
      setDecoding(true);
    }
    const loadInstruments = anyInstrumentOn && !instrumentsArmed;
    if (loadInstruments) {
      midiPendingRef.current = true;
      setInstrumentsArmed(true);
    }
    if (!loadVocals && !loadInstruments && controlsRef.current && assetsReadyRef.current
        && !midiPendingRef.current) {
      startPlayback();
    } else {
      playPendingRef.current = true;
    }
  };
  const handlePause = () => {
    wasPlaying.current = false;
    playPendingRef.current = false;
    setStarting(false);
    controlsRef.current?.pause();
    setPlaying(false);
  };
  const handleZoom = (delta: number) => {
    recordControl("zoom");
    const next = Math.min(2, Math.max(SHARE_MIN_ZOOM, (zoomShown ?? 1) + delta));
    setZoomLevel(Math.round(next * 100) / 100);
  };

  const handleStop = () => {
    wasPlaying.current = false;
    playPendingRef.current = false;
    setStarting(false);
    controlsRef.current?.stop();
    controlsRef.current?.setCurrentTime(0);
    handlePosition(0);
    setPlaying(false);
  };

  const toggleVocal = (key: string) => {
    recordControl("part_toggle");
    setRows((current) => ({
      ...current,
      vocals: current.vocals.map((row) => (row.key === key ? { ...row, on: !row.on } : row)),
    }));
  };
  // One switch for all the instruments, as the app player's All Instruments group; their levels
  // stay as the owner mixed them (see instrumentsToTurnOn).
  const toggleInstruments = () => {
    recordControl("part_toggle");
    const turnOn = !anyInstrumentOn;
    setRows((current) => ({
      ...current,
      instruments: current.instruments.map((row) => ({ ...row, on: turnOn && ownerInstrumentKeys.has(row.key) })),
    }));
    // Instruments turned on after the first Play load then.
    if (turnOn && playing && !instrumentsArmed) setInstrumentsArmed(true);
  };

  const copyLink = async () => {
    shareLinkCopied("share_page");
    try {
      await navigator.clipboard.writeText(window.location.href);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };

  const [overlayShown, setOverlayShown] = useState(true);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const hideTimer = useRef<number | undefined>();
  const playingRef = useRef(playing);
  playingRef.current = playing;
  const settingsOpenRef = useRef(settingsOpen);
  settingsOpenRef.current = settingsOpen;
  const wakeOverlay = useCallback(() => {
    setOverlayShown(true);
    window.clearTimeout(hideTimer.current);
    // The controls stay while the settings are open.
    if (playingRef.current && !settingsOpenRef.current) {
      hideTimer.current = window.setTimeout(() => setOverlayShown(false), 3000);
    }
  }, []);
  useEffect(() => {
    if (!settingsOpen) {
      wakeOverlay();
      return;
    }
    window.clearTimeout(hideTimer.current);
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setSettingsOpen(false);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [settingsOpen, wakeOverlay]);
  useEffect(() => {
    // Playing: the controls fade after 3 seconds. Paused or stopped: they come back.
    if (playing) wakeOverlay();
    else {
      window.clearTimeout(hideTimer.current);
      setOverlayShown(true);
    }
  }, [playing, wakeOverlay]);
  useEffect(() => () => window.clearTimeout(hideTimer.current), []);
  const handleStageClick = (event: MouseEvent) => {
    if ((event.target as Element).closest("button, input, label, a, .share-song-settings")) return;
    if (settingsOpen) {
      setSettingsOpen(false);
      return;
    }
    if (overlayShown) {
      window.clearTimeout(hideTimer.current);
      setOverlayShown(false);
    } else {
      wakeOverlay();
    }
  };

  const canPlay = !decoding && (shownVocalRows.some((row) => !vocalsRequested || decoded.has(row.key))
    || hasInstrumentRows);
  const loadingText = decoding
    ? "Loading the sung parts…"
    : instrumentsArmed && (engineLoading || !midiUrl)
      ? "Loading the instruments…"
      : null;
  // Still loading: playback starts once it is done, even after an error in one part. An error
  // with nothing left to load ends the wait; the message below says what went wrong.
  const waiting = starting && !playing && !engineError && (loadingText !== null || !playerError);


  return (
    <main className="share-song">
      {/* The score on top, as a video is on YouTube, with the player's controls laid over it.
          Tapping the score shows or hides them; while playing they fade after 3 seconds. */}
      <div
        className={clsx("share-song-stage", { "overlay-hidden": !overlayShown })}
        onClick={handleStageClick}
        onPointerMove={(event) => {
          if (event.pointerType === "mouse") wakeOverlay();
        }}
        onFocusCapture={wakeOverlay}
      >
        <div
          ref={canvasRef}
          className={clsx("score-canvas share-song-score", { "horizontal-layout": layout === "horizontal" })}
        >
          {scoreXml && layout === "page" ? (
            <PageScoreRenderer
              scoreData={scoreXml}
              zoomLevel={zoomLevel}
              onFitZoom={setFittedZoom}
              onOsmdChange={(osmd) => {
                pageOsmdRef.current = osmd;
                activeMeasureKeyRef.current = null;
              }}
              onReady={handleScoreReady}
              onRenderError={handleScoreRenderError}
            />
          ) : scoreXml ? (
            <HorizontalScoreRenderer
              scoreData={scoreXml}
              zoomLevel={zoomShown ?? 1}
              measuresPerBatch={measuresPerBatch}
              scrollContainerRef={canvasRef}
              onRendererChange={handleHorizontalRenderer}
              onReady={handleScoreReady}
              onRenderError={handleScoreRenderError}
            />
          ) : null}
          {scoreError ? <p className="share-page-message" role="alert">{scoreError}</p> : null}
        </div>

        <div className="share-song-overlay" aria-label="Player">
          <div className="share-song-overlay-top">
            <div className="share-song-view-tools">
              {/* Starts fitted to the score and the screen; then 30–200% in steps of 10%. */}
              <div className="share-song-zoom" role="group" aria-label="Zoom">
                <button
                  type="button"
                  onClick={() => handleZoom(-0.1)}
                  aria-label="Zoom out"
                  disabled={!scoreXml || Boolean(scoreError)}
                >
                  <Minus size={15} />
                </button>
                <span className="zoom-value">{zoomShown === null ? "…" : `${Math.round(zoomShown * 100)}%`}</span>
                <button
                  type="button"
                  onClick={() => handleZoom(0.1)}
                  aria-label="Zoom in"
                  disabled={!scoreXml || Boolean(scoreError)}
                >
                  <Plus size={15} />
                </button>
              </div>
              <div className="share-song-view-toggle" role="group" aria-label="Score preview layout">
                {(["page", "horizontal"] as const).map((option) => (
                  <button
                    key={option}
                    type="button"
                    aria-pressed={layout === option}
                    aria-label={option === "page" ? "Page view" : "Horizontal view"}
                    title={option === "page" ? "Page view" : "Horizontal view"}
                    disabled={!scoreXml}
                    onClick={() => {
                      if (option !== layout) recordControl("view_toggle");
                      activeMeasureKeyRef.current = null;
                      setLayout(option);
                    }}
                  >
                    {option === "page" ? <PageViewIcon /> : <HorizontalViewIcon />}
                  </button>
                ))}
              </div>
            </div>
          </div>

          <button
            type="button"
            className="share-song-big-play"
            onClick={playing ? handlePause : handlePlay}
            disabled={waiting || (!playing && !canPlay)}
            aria-label={playing ? "Pause" : waiting ? "Loading" : "Play"}
            aria-busy={waiting}
            title={playing ? "Pause" : waiting ? "Loading…" : "Play"}
          >
            {playing ? (
              <Pause size={30} fill="currentColor" />
            ) : waiting ? (
              <Loader2 className="share-song-spinner" size={30} aria-hidden="true" />
            ) : (
              <Play size={30} fill="currentColor" />
            )}
          </button>

          <div className="share-song-bar">
            <button
              type="button"
              className="share-song-overlay-icon share-song-stop"
              onClick={handleStop}
              disabled={!controls}
              aria-label="Stop"
              title="Stop"
            >
              <Square size={14} fill="currentColor" />
            </button>
            <div ref={setSeekBarHost} className="score-player-seek-host share-song-seek" />
            <label className="share-song-volume">
              <Volume2 size={16} aria-hidden="true" />
              <input
                type="range"
                min={0}
                max={1}
                step={0.01}
                value={volume}
                aria-label="Volume"
                onChange={(event) => {
                  recordControl("volume");
                  setVolume(Number(event.target.value));
                }}
              />
            </label>
            <button
              type="button"
              className="share-song-overlay-icon share-song-gear"
              aria-label="Settings"
              title="Settings"
              aria-expanded={settingsOpen}
              aria-controls="share-song-settings"
              onClick={() => setSettingsOpen((open) => !open)}
            >
              <Settings size={17} aria-hidden="true" />
            </button>
          </div>

          {/* As YouTube's settings: the sung mode, and each part's switch with its full name. */}
          {settingsOpen ? (
            <div id="share-song-settings" className="share-song-settings" role="group" aria-label="Settings">
              {bothModes ? (
                <div className="share-song-settings-section">
                  <span className="share-song-settings-heading">Sung in</span>
                  <div className="share-song-mode" role="group" aria-label="Sung in">
                    {(["lyrics", "solfege"] as const).map((mode) => (
                      <button
                        key={mode}
                        type="button"
                        aria-pressed={modeShown === mode}
                        onClick={() => {
                          if (mode !== modeShown) recordControl("mode_switch");
                          handleStop();
                          setModeShown(mode);
                        }}
                      >
                        {mode === "lyrics" ? "Lyrics" : "Solfège"}
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}
              <ul className="share-song-settings-parts" aria-label="Parts">
                {shownVocalRows.length === 0 ? <li className="share-song-empty">No sung parts yet</li> : null}
                {shownVocalRows.map((row) => (
                  <PartSwitch
                    key={row.key}
                    testId={`share-row-${row.key}`}
                    icon={<Mic size={17} aria-hidden="true" />}
                    label={row.label}
                    on={row.on}
                    onToggle={() => toggleVocal(row.key)}
                  />
                ))}
                {hasInstrumentRows ? (
                  <PartSwitch
                    testId="share-row-instruments"
                    icon={<Piano size={17} aria-hidden="true" />}
                    label="All Instruments"
                    on={anyInstrumentOn}
                    onToggle={toggleInstruments}
                  />
                ) : null}
              </ul>
            </div>
          ) : null}
        </div>
      </div>

      {loadingText || playerError || engineError ? (
        <div className="share-song-statuses">
          {loadingText ? <p className="share-song-status" role="status">{loadingText}</p> : null}
          {playerError || engineError ? (
            <p className="share-song-status error" role="alert">{playerError ?? engineError}</p>
          ) : null}
        </div>
      ) : null}

      <section className="share-song-details" aria-label="About this song">
        <div className="share-song-title-row">
          <div className="share-song-heading">
            <h1 className="share-song-title">{data.title}</h1>
            {data.info?.subtitle ? <p className="share-song-subtitle">{data.info.subtitle}</p> : null}
          </div>
          <div className="share-song-actions">
            <ShareCta ownSongId={data.is_owner ? data.song_id : null} />
            <button
              type="button"
              className="share-song-share"
              aria-label={copied ? "Link copied" : "Share"}
              title={copied ? "Link copied" : "Share"}
              onClick={() => void copyLink()}
            >
              {copied ? <Check size={16} aria-hidden="true" /> : <Share2 size={16} aria-hidden="true" />}
            </button>
          </div>
        </div>

        {data.info ? (
          <ShareSongInfo info={data.info} onFold={() => recordControl("info_fold")} />
        ) : data.credits.voices.length ? (
          // A backend from before Song Info.
          <p className="share-song-credits">
            Voices: {data.credits.voices.join(", ")} ·{" "}
            <a href={marketingUrl("/credits-and-ai-voices")} onClick={() => shareCtaClick("credits_page")}>Credits and AI voices</a>
          </p>
        ) : null}
      </section>

      <ScorePlayerEngine
        midiUrl={instrumentsArmed ? midiUrl : null}
        vocalTracks={vocalTracks}
        decodedVocals={decoded}
        vocalsDecoding={decoding}
        instrumentalTracks={instrumentalTracks}
        instrumentalMidiTrackKeys={instrumentalMidiTrackKeys}
        instrumentalBus={DEFAULT_INSTRUMENTAL_BUS}
        reverbOutput={reverbOutput}
        playbackRequestId={0}
        onControlsChange={handleControlsChange}
        onEngineLoading={handleEngineLoading}
        onEngineReady={handleEngineReady}
        onPlaybackStateChange={handlePlaybackStateChange}
        onPlaybackPositionChange={handlePosition}
        onTimelineDurationChange={handleDuration}
        onSoundingChange={silentSwitchPlayerState}
        onAdapterChange={noop}
        onError={setEngineError}
        seekBarHost={seekBarHost}
        seekDisabled={!controls}
      />
    </main>
  );
}

const noop = () => undefined;


/** One button for everyone. A visitor may not know SightSinger yet, so it opens the marketing
 * site's home page rather than sign-in; a signed-in owner goes straight back to this Song. */
function ShareCta({ ownSongId }: { ownSongId: string | null }) {
  return ownSongId ? (
    <Link className="share-page-cta" to={`/app/song/${ownSongId}`} onClick={() => shareCtaClick("open_in_app")}>
      Sign In for Free
    </Link>
  ) : (
    <a className="share-page-cta" href={marketingUrl("/")} onClick={() => shareCtaClick("marketing_home")}>
      Sign In for Free
    </a>
  );
}

function PartSwitch({ testId, icon, label, on, onToggle }: {
  testId: string;
  icon: ReactNode;
  label: string;
  on: boolean;
  onToggle: () => void;
}) {
  return (
    <li className="share-song-part" data-testid={testId}>
      {icon}
      <span className="share-song-part-name">{label}</span>
      <button type="button" role="switch" aria-checked={on} aria-label={label} className="share-song-switch" onClick={onToggle}>
        <span aria-hidden="true" />
      </button>
    </li>
  );
}

function songInfoRows(info: SongInfoFields): Array<[string, string]> {
  return [
    ["Composer", info.composer],
    ["Lyrics by", info.lyricist],
    ["Arranger", info.arranger],
    ["Credits", info.credits ?? ""],
    ["Produced by", info.producer],
  ];
}

/** The Song's credits, license and description, under Parts; empty fields are left out. */
function ShareSongInfo({ info, onFold }: { info: SongInfoFields; onFold: () => void }) {
  const [open, setOpen] = useState(true);
  const license = SONG_LICENSES[info.license] ?? SONG_LICENSES.all_rights_reserved;
  return (
    <div className="share-song-info">
      <button
        type="button"
        className="share-song-parts-toggle"
        aria-expanded={open}
        aria-controls="share-song-info-body"
        onClick={() => {
          onFold();
          setOpen((current) => !current);
        }}
      >
        <ChevronDown size={16} aria-hidden="true" className="share-song-parts-chevron" />
        <span>Song info</span>
      </button>
      <div id="share-song-info-body" className="share-song-info-body" hidden={!open}>
        <dl className="share-song-info-list">
          {songInfoRows(info).filter(([, value]) => value).map(([label, value]) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
          {info.voices.length ? (
            <div>
              <dt>Voices</dt>
              <dd>
                {info.voices.join(", ")} ·{" "}
                <a href={marketingUrl("/credits-and-ai-voices")} onClick={() => shareCtaClick("credits_page")}>Credits and AI voices</a>
              </dd>
            </div>
          ) : null}
          <div>
            <dt>License</dt>
            <dd>
              {license.url ? (
                <a href={license.url} target="_blank" rel="noreferrer license" onClick={() => shareCtaClick("license")}>
                  {license.label}
                </a>
              ) : (
                license.label
              )}
            </dd>
          </div>
          {info.score_copyright ? (
            <div>
              <dt>Score copyright</dt>
              <dd>{info.score_copyright}</dd>
            </div>
          ) : null}
        </dl>
        {info.description ? <p className="share-song-description">{info.description}</p> : null}
      </div>
    </div>
  );
}
