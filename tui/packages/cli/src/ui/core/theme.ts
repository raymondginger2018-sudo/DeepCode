/**
 * UI palette selection.
 *
 * The client paints its accent (prompt arrow, panel titles, selected rows)
 * through one module-level color so `/theme dark|light` re-skins the whole
 * tree without threading settings through every component. The App re-renders
 * on a settings change, which is what makes the new value visible.
 */

export type ThemeName = "dark" | "light";

type ThemePalette = {
  accent: string;
};

const PALETTES: Record<ThemeName, ThemePalette> = {
  // Original TUI accent; optimal contrast on dark terminals.
  dark: { accent: "#229ac3" },
  // Deeper blue that stays readable on white/light terminals.
  light: { accent: "#0b6fa4" },
};

let current: ThemeName = "dark";

export function setThemeName(theme: ThemeName): void {
  current = theme;
}

export function themeName(): ThemeName {
  return current;
}

export function accentColor(): string {
  return PALETTES[current].accent;
}

export function normalizeThemeName(value: unknown): ThemeName | null {
  return value === "dark" || value === "light" ? value : null;
}
