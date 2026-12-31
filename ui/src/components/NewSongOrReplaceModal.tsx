import { useEffect, useRef } from "react";
import "./NewSongOrReplaceModal.css";

interface NewSongOrReplaceModalProps {
  /** The score waiting for the choice. */
  scoreName: string;
  /** Why this Song takes no new score now: work started in it since the popup opened. */
  replaceBlocked?: string;
  onNewSong: () => void;
  onReplace: () => void;
  onCancel: () => void;
}

/** Asked when a score is added to a Song that already has one. */
export default function NewSongOrReplaceModal({
  scoreName,
  replaceBlocked,
  onNewSong,
  onReplace,
  onCancel,
}: NewSongOrReplaceModalProps) {
  const newSongButtonRef = useRef<HTMLButtonElement | null>(null);
  const onCancelRef = useRef(onCancel);
  onCancelRef.current = onCancel;

  useEffect(() => {
    // New song is the default: Enter chooses it.
    newSongButtonRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") onCancelRef.current();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, []);

  return (
    <div className="song-choice-overlay" onClick={onCancel}>
      <div
        className="song-choice-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="song-choice-title"
        onClick={(event) => event.stopPropagation()}
      >
        <h2 id="song-choice-title">New song or replace?</h2>
        <p className="song-choice-file">{scoreName}</p>
        <div className="song-choice-options">
          <button
            type="button"
            ref={newSongButtonRef}
            className="song-choice-option primary"
            onClick={onNewSong}
          >
            <span className="song-choice-option-name">New song</span>
            <span className="song-choice-option-detail">
              {replaceBlocked
                ? "Open this score as a new song. This song stays as it is, and its work keeps running."
                : "Open this score as a new song. This song stays as it is."}
            </span>
          </button>
          <button type="button" className="song-choice-option" disabled={Boolean(replaceBlocked)} title={replaceBlocked} onClick={onReplace}>
            <span className="song-choice-option-name">Replace</span>
            <span className="song-choice-option-detail">
              {replaceBlocked ?? "Put this score in this song. The chat stays and the player's tracks are cleared."}
            </span>
          </button>
        </div>
        <button type="button" className="song-choice-cancel" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </div>
  );
}
