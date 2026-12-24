// The score player's Reverb control: the room list, and the knob for how much of it is heard.

import { useEffect, useId, useRef, useState, type KeyboardEvent, type PointerEvent } from "react";
import { Check, ChevronDown } from "lucide-react";
import clsx from "clsx";
import { REVERB_SPACES, type ReverbSetting } from "./reverb";
import { ROOM_ART } from "./roomArt";

// The knob turns 270°, from 135° left of the top to 135° right of it.
const SWEEP_DEGREES = 270;
/** From this far out, in px from the centre, a drag turns the ring; nearer, it goes up or down. */
const RING_RADIUS = 13;

type Drag = {
  pointerId: number;
  startY: number;
  startAmount: number;
  centreX: number;
  centreY: number;
  ring: boolean;
  angle: number | null;
};

const clampAmount = (amount: number): number => Math.min(100, Math.max(0, Math.round(amount)));

export function ReverbControl({ setting, disabled, onChange }: {
  setting: ReverbSetting;
  disabled: boolean;
  onChange: (setting: ReverbSetting) => void;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [pointed, setPointed] = useState(0);
  const [pointedByKey, setPointedByKey] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const amountRef = useRef<HTMLInputElement>(null);
  const dragRef = useRef<Drag | null>(null);
  // A drag can move twice before the next render.
  const settingRef = useRef(setting);
  settingRef.current = setting;

  const selected = Math.max(0, REVERB_SPACES.findIndex(({ space }) => space === setting.space));
  const on = setting.space !== "off";
  const knobDisabled = disabled || !on;
  const amount = setting.amount_percent;

  const change = (next: Partial<ReverbSetting>) => {
    const changed = { ...settingRef.current, ...next };
    if (changed.space === settingRef.current.space
        && changed.amount_percent === settingRef.current.amount_percent) return;
    settingRef.current = changed;
    onChange(changed);
  };

  const openList = () => {
    setPointed(selected);
    setPointedByKey(false);
    setOpen(true);
  };
  const closeList = (returnFocus: boolean) => {
    setOpen(false);
    if (returnFocus) triggerRef.current?.focus({ preventScroll: true });
  };
  const choose = (index: number) => {
    change({ space: REVERB_SPACES[index].space });
    closeList(true);
  };

  useEffect(() => {
    if (!open) return;
    listRef.current?.focus({ preventScroll: true });
    const closeOutside = (event: globalThis.PointerEvent) => {
      if (event.target instanceof Node && rootRef.current?.contains(event.target)) return;
      setOpen(false);
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [open]);

  useEffect(() => {
    if (!disabled) return;
    setOpen(false);
    dragRef.current = null;
  }, [disabled]);

  const handleListKey = (event: KeyboardEvent) => {
    const last = REVERB_SPACES.length - 1;
    const moves: Record<string, number> = {
      ArrowDown: pointed === last ? 0 : pointed + 1,
      ArrowUp: pointed === 0 ? last : pointed - 1,
      Home: 0,
      End: last,
    };
    if (event.key in moves) {
      setPointed(moves[event.key]);
      setPointedByKey(true);
    } else if (event.key === "Enter" || event.key === " ") {
      choose(pointed);
    } else if (event.key === "Escape") {
      closeList(true);
    } else if (event.key === "Tab") {
      closeList(false);
      return;
    } else {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
  };

  const drag = (event: PointerEvent) => {
    const current = dragRef.current;
    if (!current || current.pointerId !== event.pointerId) return;
    if (!current.ring) {
      change({ amount_percent: clampAmount(current.startAmount + current.startY - event.clientY) });
      return;
    }
    const x = event.clientX - current.centreX;
    const y = current.centreY - event.clientY;
    if (Math.hypot(x, y) < 5) return;
    const angle = (Math.atan2(x, y) * 180) / Math.PI;
    if (current.angle !== null && Math.abs(angle - current.angle) > 180) {
      // Across the gap at the bottom: the knob stays at the end it reached.
      change({ amount_percent: current.angle > 0 ? 100 : 0 });
      return;
    }
    current.angle = angle;
    change({ amount_percent: clampAmount(((angle + SWEEP_DEGREES / 2) / SWEEP_DEGREES) * 100) });
  };

  const startDrag = (event: PointerEvent<HTMLDivElement>) => {
    if (knobDisabled || dragRef.current || event.button !== 0) return;
    event.preventDefault();
    amountRef.current?.focus({ preventScroll: true });
    event.currentTarget.setPointerCapture(event.pointerId);
    const box = event.currentTarget.getBoundingClientRect();
    const centreX = box.x + box.width / 2;
    const centreY = box.y + box.height / 2;
    dragRef.current = {
      pointerId: event.pointerId,
      startY: event.clientY,
      startAmount: settingRef.current.amount_percent,
      centreX,
      centreY,
      ring: Math.hypot(event.clientX - centreX, event.clientY - centreY) >= RING_RADIUS,
      angle: null,
    };
    drag(event);
  };

  const endDrag = (event: PointerEvent) => {
    if (dragRef.current?.pointerId === event.pointerId) dragRef.current = null;
  };

  return (
    <div ref={rootRef} className={clsx("reverb-control", { active: on, open })}
         role="group" aria-label="Reverb" data-testid="reverb-control" data-tour="reverb">
      <button
        ref={triggerRef}
        type="button"
        className="reverb-room"
        disabled={disabled}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={`${id}-rooms`}
        aria-label={`Reverb room: ${REVERB_SPACES[selected].name}`}
        title={`Reverb room: ${REVERB_SPACES[selected].name}`}
        onClick={() => (open ? closeList(true) : openList())}
        onKeyDown={(event) => {
          if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
          event.preventDefault();
          openList();
        }}
      >
        <span>
          <small>Reverb</small>
          <strong>{REVERB_SPACES[selected].name}</strong>
        </span>
        <ChevronDown size={14} aria-hidden="true" />
      </button>
      <div
        ref={listRef}
        id={`${id}-rooms`}
        className="reverb-rooms"
        role="listbox"
        tabIndex={-1}
        aria-label="Reverb room"
        aria-activedescendant={`${id}-${REVERB_SPACES[pointed].space}`}
        hidden={!open}
        onKeyDown={handleListKey}
      >
        {REVERB_SPACES.map(({ space, name }, index) => (
          <div
            key={space}
            id={`${id}-${space}`}
            className={clsx("reverb-option", { pointed: pointedByKey && index === pointed })}
            role="option"
            aria-selected={index === selected}
            onClick={() => choose(index)}
            onPointerMove={() => {
              setPointed(index);
              setPointedByKey(false);
            }}
          >
            <span className="reverb-thumbnail" dangerouslySetInnerHTML={{ __html: ROOM_ART[space] }} />
            {name}
            <Check className="reverb-check" size={16} aria-hidden="true" />
          </div>
        ))}
      </div>
      <div
        className={clsx("reverb-knob", { disabled: knobDisabled })}
        title={on ? "Reverb amount: turn the ring, or drag up or down" : "Choose a room to use reverb"}
        onPointerDown={startDrag}
        onPointerMove={drag}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onLostPointerCapture={endDrag}
      >
        <input
          ref={amountRef}
          type="range"
          min={0}
          max={100}
          step={1}
          value={amount}
          disabled={knobDisabled}
          aria-label="Reverb amount"
          aria-valuetext={on ? `${amount}%` : "Off"}
          onChange={(event) => change({ amount_percent: clampAmount(Number(event.currentTarget.value)) })}
        />
        <svg viewBox="0 0 36 36" aria-hidden="true">
          <defs>
            <linearGradient id={`${id}-metal`} x1="0" y1="0" x2=".25" y2="1">
              <stop stopColor="#544968" />
              <stop offset="1" stopColor="#232031" />
            </linearGradient>
          </defs>
          <circle className="reverb-knob-face" cx="18" cy="18" r="13" fill={`url(#${id}-metal)`} />
          <path className="reverb-knob-track" d="M6.6863 29.3137 A16 16 0 1 1 29.3137 29.3137" />
          {on && amount > 0 && (
            <path className="reverb-knob-level" d="M6.6863 29.3137 A16 16 0 1 1 29.3137 29.3137"
                  pathLength={100} strokeDasharray={100} strokeDashoffset={100 - amount} />
          )}
          <path className="reverb-knob-needle" d="M18 2v6"
                transform={`rotate(${((on ? amount : 0) / 100) * SWEEP_DEGREES - SWEEP_DEGREES / 2} 18 18)`} />
        </svg>
        <span className={clsx("reverb-amount", { full: on && amount === 100 })} aria-hidden="true">
          {on ? `${amount}%` : "–"}
        </span>
      </div>
    </div>
  );
}
