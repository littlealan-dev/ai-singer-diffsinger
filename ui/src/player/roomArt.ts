// Miniature room illustrations for the Reverb list, drawn from the listening position.

import type { ReverbSpace } from "./reverb";

const repeat = (count: number, draw: (index: number) => string): string =>
  Array.from({ length: count }, (_, index) => draw(index)).join("");

const line = (d: string, opacity = 1, width = 1): string =>
  `<path d="${d}" opacity="${opacity}" stroke-width="${2 * width}"/>`;

/** The left half, and its mirror image. */
const twin = (half: string): string => `${half}<g transform="translate(160 0) scale(-1 1)">${half}</g>`;

const waveform = (): string =>
  repeat(17, (j) => {
    const height = [3, 6, 11, 6, 16, 25, 9, 15, 33, 20, 8, 14, 22, 8, 13, 6, 3][j];
    return line(`M${24 + j * 7} ${52 - height / 2}v${height}`, 1, 2.6);
  });

const studio = (): string =>
  twin(
    line("M0 0L41 22V77L0 102M41 22H80M41 77H80M0 16L34 29V65L0 80Z", 0.7) +
      repeat(6, (j) => line(`M${3 + j * 5.5} ${17 + j * 2.1}V${78 - j * 2.4}`, 0.65)) +
      line("M47 32h33M47 68h33M48 36h32M48 36v29h32M0 93L41 72M19 0L48 16H80M27 4H80", 0.5) +
      line("M52 67v-7h13v17M58 78l-9 25M50 85h30M23 94h57", 0.6)
  ) +
  '<rect x="75" y="41" width="10" height="18" rx="5" stroke-width="1.6"/>' +
  line("M71 50v4a9 9 0 0 0 18 0v-4M80 63v19m-9 0h18", 1, 1.7);

const concertHall = (): string =>
  twin(
    repeat(5, (j) => line(`M${3 + j * 7} ${10 + 4 * j}Q45 ${2 + 6 * j} 80 ${3 + 6 * j}`, 0.75)) +
      line(
        "M0 12L37 31V68L0 82M0 25L37 38M0 31L37 41M0 49L37 53M0 55L37 56M37 31Q50 25 80 27M37 68H80M26 72H80",
        0.9
      ) +
      repeat(8, (j) => line(`M${44 + j * 4.6} 65V${34 + Math.round(Math.sin(j * 0.55) * 8)}`, 0.7, 2)) +
      repeat(5, (j) => line(`M0 ${83 + 5 * j}Q33 ${74 + 5.5 * j} 80 ${76 + 5.5 * j}`, 0.9, 1.6)) +
      repeat(5, (j) => line(`M${4 + j * 7} ${27 + 2.65 * j}v3m0 ${19 - j * 1.7}v3`, 0.85, 1.8))
  );

const nave = (gothic: boolean): string =>
  twin(
    line(
      gothic
        ? "M0 6Q19 2 47 30L80 0M0 12Q22 3 42 34L80 4M2 0L46 25M24 0L52 19"
        : "M0 28L40 30Q80 -11 120 30M0 17L35 24Q55 5 80 2",
      0.76
    ) +
      repeat(3, (j) => {
        const x = 5 + j * 18;
        const y = 82 - j * 5;
        return line(
          `M${x} ${y}v-${y - 30 - j * 5}q3 -12 8 -16q8 8 8 17V${y - 4}M${x - 3} ${y}h6m-5 3V${31 + j * 5}`,
          0.7
        );
      }) +
      line("M0 90L54 70V38Q56 24 80 13M0 94L55 74H80M48 103L71 75M54 70H80", 0.9) +
      repeat(4, (j) => line(`M0 ${92 + j * 7}L${64 - j * 6} ${77 + 6 * j}H${59 - j * 7}`, 0.75, 1.7)) +
      repeat(2, (j) => line(`M${62 + j * 10} 63v-16l3-6 3 6v16z`, 0.85, 1.4))
  ) +
  '<circle cx="80" cy="31" r="8"/><circle cx="80" cy="31" r="5" opacity=".6"/>' +
  repeat(8, (j) => line(`M80 31L${80 + 7 * Math.cos(j * 0.785)} ${31 + 7 * Math.sin(j * 0.785)}`, 0.8)) +
  (gothic
    ? twin(line("M0 66L52 57M0 71L52 59M0 38L50 45M0 41L50 47M56 6L62 14M25 6L33 17", 0.7))
    : "");

const drawing = (space: ReverbSpace, ink: string, wall: string, art: string): string =>
  `<svg class="reverb-art" viewBox="0 0 160 104" preserveAspectRatio="xMidYMid slice" aria-hidden="true">` +
  `<defs><radialGradient id="reverb-light-${space}"><stop stop-color="${ink}" stop-opacity=".23"/>` +
  `<stop offset="1" stop-color="${ink}" stop-opacity="0"/></radialGradient></defs>` +
  `<rect width="160" height="104" fill="${wall}"/>` +
  `<ellipse cx="80" cy="57" rx="95" ry="62" fill="url(#reverb-light-${space})"/>` +
  `<g fill="none" stroke-linecap="round" stroke-linejoin="round" stroke="${ink}">${art}</g></svg>`;

export const ROOM_ART: Record<ReverbSpace, string> = {
  off: drawing("off", "#a6b2ce", "#22273a", waveform()),
  studio: drawing("studio", "#93cfcf", "#20343f", studio()),
  concert_hall: drawing("concert_hall", "#ffcb9b", "#482d38", concertHall()),
  church: drawing("church", "#e2b7ff", "#39294f", nave(false)),
  cathedral: drawing("cathedral", "#a4caff", "#222d52", nave(true)),
};
