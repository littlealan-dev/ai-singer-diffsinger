// iPhone browsers (all of them run Apple's WebKit) treat Web Audio as ambient sound, which the
// silent switch mutes. Media elements count as media playback and play through it, as video
// players do. The score player mixes in Web Audio, so while it plays the page asks for media
// playback: through the Audio Session API where the browser has it, otherwise by playing a silent
// looping <audio> element, which puts the page's Web Audio into media playback too.
//
// Only while playing: once the player stops, the page's other sounds (the job-done chime) obey
// the silent switch again.

type AudioSessionNavigator = Navigator & { audioSession?: { type: string } };

let silentElement: HTMLAudioElement | null = null;
let requested = false;
let playing = false;

const audioSession = () =>
  typeof navigator === "undefined" ? undefined : (navigator as AudioSessionNavigator).audioSession;

// iPadOS reports itself as a Mac, but with touch points.
const isAppleTouchDevice = () =>
  /iPad|iPhone|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

/** Half a second of silence as an 8-bit WAV (silence is the middle value, 128). */
function silentWavUrl(): string {
  const rate = 8000;
  const samples = rate / 2;
  const bytes = new Uint8Array(44 + samples);
  const view = new DataView(bytes.buffer);
  const text = (at: number, value: string) => [...value].forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
  text(0, "RIFF");
  view.setUint32(4, 36 + samples, true);
  text(8, "WAVEfmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true); // PCM
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, rate, true);
  view.setUint32(28, rate, true); // bytes per second
  view.setUint16(32, 1, true); // block align
  view.setUint16(34, 8, true); // bits per sample
  text(36, "data");
  view.setUint32(40, samples, true);
  bytes.fill(128, 44);
  return URL.createObjectURL(new Blob([bytes], { type: "audio/wav" }));
}

/**
 * Call from the Play tap itself, before the player starts: iOS lets a page start an <audio>
 * element only inside a user gesture.
 */
export function playThroughSilentSwitch(): void {
  const session = audioSession();
  if (session) {
    session.type = "playback";
    requested = true;
    return;
  }
  if (!isAppleTouchDevice()) return;
  if (!silentElement) {
    silentElement = new Audio(silentWavUrl());
    silentElement.loop = true;
    silentElement.preload = "auto";
    silentElement.setAttribute("playsinline", "");
    silentElement.disableRemotePlayback = true;
  }
  requested = true;
  void silentElement.play().catch(() => {});
}

/**
 * The player's playing state, as the engine reports it. Stopping after playing hands the page's
 * audio back to the silent switch; a "not playing" while a Play is still loading changes nothing.
 */
export function silentSwitchPlayerState(isPlaying: boolean): void {
  if (isPlaying) {
    playing = true;
    return;
  }
  if (!playing || !requested) return;
  playing = false;
  requested = false;
  const session = audioSession();
  if (session) session.type = "auto";
  silentElement?.pause();
}
