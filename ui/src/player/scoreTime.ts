// Score time and the player's transport time.
//
// A take can carry a lead before its score zero (a CHIMERA take starts score zero
// 0.4 s into its file, so a starting consonant can sound before the beat). The
// player lays every track on one transport: the take with the largest lead starts
// at transport 0, and score zero sits at transport `origin` for every track and
// the MIDI. The app speaks in score time; these map it onto the transport.

/**
 * The transport time for a score time. The beginning (score time 0) is transport
 * 0, so a start from the beginning plays every take's lead. A later point lines up
 * with the score at `seconds + origin`.
 */
export const scoreToTransportTime = (seconds: number, origin: number): number =>
  seconds > 0 ? seconds + origin : 0;

type TransportControls = {
  play: (startTime?: number) => Promise<void>;
  pause: () => void;
  stop: () => void;
  seekTo: (time: number) => void;
  setCurrentTime: (time: number) => void;
  setMasterVolume: (volume: number) => void;
};

/**
 * Score-time controls over the transport's. Read through the getters on every
 * call, so they stay stable while the transport controls and the origin change.
 */
export const scoreTimeControls = (
  transport: () => TransportControls,
  origin: () => number
): TransportControls => ({
  // No start time resumes from where the transport is.
  play: (startTime) =>
    transport().play(startTime === undefined ? undefined : scoreToTransportTime(startTime, origin())),
  pause: () => transport().pause(),
  stop: () => transport().stop(),
  seekTo: (time) => transport().seekTo(scoreToTransportTime(time, origin())),
  setCurrentTime: (time) => transport().setCurrentTime(scoreToTransportTime(time, origin())),
  setMasterVolume: (volume) => transport().setMasterVolume(volume),
});
