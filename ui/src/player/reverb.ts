// The room the whole mix is heard in (Reverb): its setting, and the audio that plays it.
// The room files are the ones the server uses for downloads (src/backend/reverb_audio.py).

import { Compressor, Convolver, Gain, ToneAudioBuffer, type BaseContext, type ToneAudioNode } from "tone";
import type { EffectsFunction } from "@waveform-playlist/playout";

export type ReverbSpace = "off" | "studio" | "concert_hall" | "church" | "cathedral";

/** As the API sends and saves it. The amount is kept while the room is Off. */
export type ReverbSetting = {
  space: ReverbSpace;
  amount_percent: number;
  preset_version: string;
};

export const REVERB_SPACES: ReadonlyArray<{ space: ReverbSpace; name: string }> = [
  { space: "off", name: "Off" },
  { space: "studio", name: "Studio" },
  { space: "concert_hall", name: "Concert hall" },
  { space: "church", name: "Church" },
  { space: "cathedral", name: "Cathedral" },
];

export const isReverbActive = (setting: ReverbSetting | null): setting is ReverbSetting =>
  setting !== null && setting.space !== "off" && setting.amount_percent > 0;

/** The same text for settings that sound the same: Off and 0% are both the dry mix. */
export const reverbSoundKey = (setting: ReverbSetting | null): string =>
  isReverbActive(setting)
    ? `${setting.space}:${setting.amount_percent}:${setting.preset_version}`
    : "dry";

export type RoomStatus = "ready" | "loading" | "unavailable";

const FADE_SECONDS = 0.03;

type Room = { buffer: AudioBuffer; gain: number };

const rooms = new Map<string, Promise<Room>>();

/** One room at the rate the browser plays at, downloaded once. */
function loadRoom(setting: ReverbSetting, context: BaseContext): Promise<Room> {
  const fileRate = context.sampleRate === 44_100 ? 44_100 : 48_000;
  const url = `/reverb/${setting.preset_version}/${setting.space}-${fileRate}.wav`;
  const key = `${url}@${context.sampleRate}`;
  let room = rooms.get(key);
  if (!room) {
    room = (async () => {
      const response = await fetch(url);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const buffer = await context.decodeAudioData(await response.arrayBuffer());
      if (buffer.numberOfChannels !== 2) throw new Error("A room has two channels.");
      // At another rate the browser resamples the file, and the room then has more or fewer
      // samples per second, so each one counts for less or more. The server does the same.
      return { buffer, gain: fileRate / context.sampleRate };
    })();
    rooms.set(key, room);
    room.catch(() => rooms.delete(key));
  }
  return room;
}

/** One playing room: mix → convolver → level → output. */
class Voice {
  private readonly convolver: Convolver;
  private readonly level: Gain;

  constructor(readonly space: ReverbSpace, readonly room: Room, private readonly mix: ToneAudioNode,
              output: ToneAudioNode) {
    const { context } = mix;
    // A new Convolver for each voice: giving one a second buffer makes Tone replace the node
    // inside, and the new node scales the room by itself again ("normalize").
    this.convolver = new Convolver({ context, normalize: false });
    this.convolver.buffer = new ToneAudioBuffer(room.buffer);
    this.level = new Gain({ context, gain: 0 });
    mix.connect(this.convolver);
    this.convolver.chain(this.level, output);
  }

  fadeTo(amountPercent: number): void {
    const { gain, context } = this.level;
    gain.linearRampTo((amountPercent / 100) * this.room.gain, FADE_SECONDS, context.currentTime);
  }

  /** At once: for a room with nothing in it yet, when playback itself is starting again. */
  setTo(amountPercent: number): void {
    const { gain, context } = this.level;
    gain.setValueAtTime((amountPercent / 100) * this.room.gain, context.currentTime);
  }

  /** Fades out, then lets go of the room and of the music still ringing in it. */
  release(): void {
    this.fadeTo(0);
    window.setTimeout(() => this.dispose(), FADE_SECONDS * 1000 + 50);
  }

  dispose(): void {
    try {
      this.mix.disconnect(this.convolver);
    } catch {
      // The player was rebuilt and its end of the connection is gone already.
    }
    this.convolver.dispose();
    this.level.dispose();
  }
}

/** Peaks are held at about this level, in dB; a sudden very loud one slips a little higher. */
const PEAK_LIMIT_DB = -1;
const LIMITER_RATIO = 20;

/**
 * Turns the whole mix down for a moment where it would go over full scale and distort. It
 * plays everything about 6 ms late, to see a peak coming. All tracks and both sides are turned
 * down together, so their balance stays.
 *
 * Not Tone's own Limiter: its soft knee lets peaks more than 6 dB over full scale through.
 */
class PeakLimiter {
  readonly input: Compressor;
  private readonly level: Gain;

  constructor(output: ToneAudioNode) {
    const { context } = output;
    this.input = new Compressor({
      context, threshold: PEAK_LIMIT_DB, ratio: LIMITER_RATIO, knee: 0, attack: 0.001, release: 0.1,
    });
    // The browser's compressor also turns everything up, by this amount (Web Audio API
    // specification, "makeup gain"). This takes it off again.
    const fullScaleDb = PEAK_LIMIT_DB - PEAK_LIMIT_DB / LIMITER_RATIO;
    this.level = new Gain({ context, gain: 10 ** ((fullScaleDb * 0.6) / 20) });
    this.input.chain(this.level, output);
  }

  dispose(): void {
    this.input.dispose();
    this.level.dispose();
  }
}

/**
 * The end of the score player's audio: the finished mix goes to the limiter as it is, and
 * through the room when one is chosen. The speakers and the WAV recorder both listen after it.
 *
 * It outlives the player's engine, which is rebuilt when a take or an instrument changes.
 */
export class ReverbOutput {
  private setting: ReverbSetting | null = null;
  private ends: { mix: ToneAudioNode; output: ToneAudioNode } | null = null;
  private voice: Voice | null = null;
  /** Counts what was asked for, so that a room that loads late is dropped. */
  private request = 0;
  private loading: Promise<void> | null = null;
  private loadingSpace: ReverbSpace | null = null;
  private status: RoomStatus = "ready";

  constructor(private readonly onStatus: (status: RoomStatus) => void = () => undefined) {}

  /** Given to the player engine, which calls it for each output it builds. */
  readonly effects: EffectsFunction = (mix, output) => {
    this.dropVoice();
    const limiter = new PeakLimiter(output);
    const ends = { mix, output: limiter.input };
    this.ends = ends;
    mix.connect(limiter.input);
    this.update();
    return () => {
      limiter.dispose();
      if (this.ends !== ends) return;
      this.dropVoice();
      this.ends = null;
    };
  };

  set(setting: ReverbSetting | null): void {
    this.setting = setting;
    this.update();
  }

  /** Tries again to load a room that was unavailable. */
  retry(): void {
    this.setStatus("ready");
    this.update();
  }

  /** Silences what still rings, on a seek or Stop. The room stays on for what comes next. */
  clearTail(): void {
    if (!this.voice || !this.ends || !isReverbActive(this.setting)) return;
    const { space, room } = this.voice;
    this.voice.release();
    this.voice = new Voice(space, room, this.ends.mix, this.ends.output);
    this.voice.setTo(this.setting.amount_percent);
  }

  /** How long the room rings after the last sample of the mix. */
  get tailSeconds(): number {
    return this.voice && isReverbActive(this.setting) ? this.voice.room.buffer.duration : 0;
  }

  /** Runs `done` once the room has rung out after a mix that ends now. */
  afterTail(done: () => void): () => void {
    const context = this.ends?.mix.context;
    // The audio clock, because a paused audio context holds the tail too. The mix itself is
    // scheduled `lookAhead` in advance of that clock.
    const endsAt = context ? context.currentTime + context.lookAhead + this.tailSeconds : 0;
    let timer: number | undefined;
    const check = () => {
      const left = context ? endsAt - context.currentTime : 0;
      if (left <= 0) done();
      else timer = window.setTimeout(check, left * 1000);
    };
    check();
    return () => window.clearTimeout(timer);
  }

  /** Whether the output has the chosen room, or needs none. Waits while the room loads. */
  async whenReady(): Promise<boolean> {
    while (this.loading) await this.loading;
    return !isReverbActive(this.setting) || this.voice?.space === this.setting.space;
  }

  private update(): void {
    const { setting, ends } = this;
    if (!ends || !isReverbActive(setting)) {
      this.request += 1;
      this.loading = null;
      this.voice?.release();
      this.voice = null;
      this.setStatus("ready");
      return;
    }
    if (this.voice?.space === setting.space) {
      // Also when another room was asked for in between and is still loading.
      this.request += 1;
      this.loading = null;
      this.voice.fadeTo(setting.amount_percent);
      this.setStatus("ready");
      return;
    }
    if (this.loading && this.loadingSpace === setting.space) return;
    if (this.status === "unavailable" && this.loadingSpace === setting.space) return;
    const request = ++this.request;
    this.loadingSpace = setting.space;
    this.setStatus("loading");
    const loading = loadRoom(setting, ends.mix.context).then(
      (room) => {
        if (this.request !== request || !this.ends || !isReverbActive(this.setting)) return;
        this.voice?.release();
        this.voice = new Voice(setting.space, room, this.ends.mix, this.ends.output);
        this.voice.fadeTo(this.setting.amount_percent);
        this.setStatus("ready");
      },
      (error: unknown) => {
        if (this.request !== request) return;
        console.warn("[score-player] The room could not be loaded; playing without reverb.", error);
        this.voice?.release();
        this.voice = null;
        this.setStatus("unavailable");
      }
    ).finally(() => {
      if (this.loading === loading) this.loading = null;
    });
    this.loading = loading;
  }

  private dropVoice(): void {
    this.request += 1;
    this.loading = null;
    this.voice?.dispose();
    this.voice = null;
  }

  private setStatus(status: RoomStatus): void {
    if (this.status === status) return;
    this.status = status;
    this.onStatus(status);
  }
}
