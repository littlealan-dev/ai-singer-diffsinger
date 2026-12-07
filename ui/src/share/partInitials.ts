/**
 * Each part's short name for its on/off chip on the share page.
 *
 * - the first word's first letter, then the first letter of each further word: "Mezzo Soprano" → "MS"
 * - numbers are kept: "Soprano 1" → "S1", "Part P2" → "P2"
 * - parts that would share a name take more of their first word: "Bass", "Baritone" → "Bas", "Bar"
 */
export function partInitials(labels: readonly string[]): string[] {
  const words = labels.map((label) => label.split(/[^\p{L}\p{N}]+/u).filter(Boolean));
  const short = (index: number, letters: number) =>
    words[index]
      .map((word, at) => {
        if (/^\d+$/.test(word)) return word;
        if (at === 0) return capitalise(Array.from(word).slice(0, letters).join(""));
        return word.match(/\d+$/)?.[0] ?? capitalise(Array.from(word)[0]);
      })
      .join("") || "?";
  let result = labels.map((_, index) => short(index, 1));
  for (let letters = 2; letters <= 3; letters += 1) {
    const shared = new Set(result.filter((value, index) => result.indexOf(value) !== index));
    if (!shared.size) break;
    result = result.map((value, index) => (shared.has(value) ? short(index, letters) : value));
  }
  return result;
}

const capitalise = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);
