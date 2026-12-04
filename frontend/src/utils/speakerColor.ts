export interface SpeakerColor {
  index: number;
  dotColor: string;
  bgColor: string;
  borderColor: string;
  textColor: string;
}

interface SpeakerPalette {
  dot: string;
  text: string;
  bg: string;
  border: string;
}

/**
 * Eight soft, low-saturation hues. The translucent backgrounds and mid-tone
 * text colours stay readable on both the light and dark themes.
 */
const SPEAKER_PALETTES: SpeakerPalette[] = [
  {
    dot: "#3B82F6",
    text: "#2563EB",
    bg: "rgba(59, 130, 246, 0.12)",
    border: "rgba(59, 130, 246, 0.30)",
  },
  {
    dot: "#06B6D4",
    text: "#0891B2",
    bg: "rgba(6, 182, 212, 0.12)",
    border: "rgba(6, 182, 212, 0.30)",
  },
  {
    dot: "#22C55E",
    text: "#16A34A",
    bg: "rgba(34, 197, 94, 0.13)",
    border: "rgba(34, 197, 94, 0.30)",
  },
  {
    dot: "#F59E0B",
    text: "#D97706",
    bg: "rgba(245, 158, 11, 0.14)",
    border: "rgba(245, 158, 11, 0.32)",
  },
  {
    dot: "#F43F5E",
    text: "#E11D48",
    bg: "rgba(244, 63, 94, 0.12)",
    border: "rgba(244, 63, 94, 0.30)",
  },
  {
    dot: "#6366F1",
    text: "#4F46E5",
    bg: "rgba(99, 102, 241, 0.12)",
    border: "rgba(99, 102, 241, 0.30)",
  },
  {
    dot: "#64748B",
    text: "#64748B",
    bg: "rgba(100, 116, 139, 0.13)",
    border: "rgba(100, 116, 139, 0.32)",
  },
  {
    dot: "#84CC16",
    text: "#65A30D",
    bg: "rgba(132, 204, 22, 0.15)",
    border: "rgba(132, 204, 22, 0.34)",
  },
];

/** Stable FNV-1a hash so a speaker always receives the same colour slot. */
function hashSpeaker(speaker: string): number {
  let hash = 2166136261;
  for (let index = 0; index < speaker.length; index += 1) {
    hash ^= speaker.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

export function getSpeakerColor(speaker: string): SpeakerColor {
  const key = speaker ?? "";
  const index = hashSpeaker(key) % SPEAKER_PALETTES.length;
  const palette = SPEAKER_PALETTES[index];
  return {
    index,
    dotColor: palette.dot,
    bgColor: palette.bg,
    borderColor: palette.border,
    textColor: palette.text,
  };
}
