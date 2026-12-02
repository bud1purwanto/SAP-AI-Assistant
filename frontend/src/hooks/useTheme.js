import { useCallback, useEffect, useState } from 'react';

export const THEME_KEY = 'sap_assistant_theme';
/** Penanda bahwa tema di THEME_KEY dipilih sendiri oleh pengguna (bukan default lama). */
export const THEME_EXPLICIT_KEY = 'sap_assistant_theme_explicit';

/** Pilihan tema: hanya light dan dark. */
export const THEME_OPTIONS = ['light', 'dark'];

const isValid = (value) => value === 'light' || value === 'dark';

const DARK_QUERY = '(prefers-color-scheme: dark)';

function systemTheme() {
  try {
    return window.matchMedia && window.matchMedia(DARK_QUERY).matches ? 'dark' : 'light';
  } catch {
    return 'light';
  }
}

/**
 * Tema pilihan pengguna, atau null bila belum pernah memilih.
 * Versi lama selalu menyimpan 'light' sebagai default; nilai itu tanpa penanda
 * eksplisit tidak dianggap pilihan pengguna. 'dark' selalu merupakan pilihan sendiri.
 */
export function readStoredTheme() {
  try {
    const saved = localStorage.getItem(THEME_KEY);
    if (saved === 'dark') return 'dark';
    return 'light';
  } catch {
    return 'light';
  }
}

/** Tema yang aktif ('light' atau 'dark'). */
export function resolveTheme(theme) {
  return theme === 'dark' ? 'dark' : 'light';
}

/**
 * Menerapkan tema ke <html> & <body>.
 * Meta color-scheme & supported-color-schemes disetel ke "only light" pada Light Mode
 * agar Samsung Internet Browser tidak memaksa Auto-Dark ketika HP dalam mode gelap.
 */
export function applyTheme(theme) {
  const root = document.documentElement;
  const target = resolveTheme(theme);
  const isSamsung = typeof navigator !== 'undefined' && /SamsungBrowser/i.test(navigator.userAgent || '');
  const schemeVal = target === 'dark' ? 'dark' : (isSamsung ? 'light dark' : 'only light');

  root.setAttribute('data-theme', target);
  root.classList.toggle('dark', target === 'dark');
  root.style.colorScheme = schemeVal;
  if (document.body) {
    document.body.style.colorScheme = schemeVal;
  }

  try {
    const metaTheme = document.getElementById('meta-theme-color') || document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      metaTheme.setAttribute('content', target === 'dark' ? '#181b21' : '#f8fafc');
    }
    const metaScheme = document.querySelector('meta[name="color-scheme"]');
    if (metaScheme) {
      metaScheme.setAttribute('content', schemeVal);
    }
    const metaSupported = document.querySelector('meta[name="supported-color-schemes"]');
    if (metaSupported) {
      metaSupported.setAttribute('content', schemeVal);
    }
  } catch {}
}

/**
 * Sumber kebenaran tunggal untuk tema (Dark & Light).
 * Default selalu Light Mode agar tidak dibajak oleh Dark Mode OS HP (terutama Samsung Internet).
 */
export function useTheme() {
  const [theme, setThemeState] = useState(readStoredTheme);

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  const choose = useCallback((next) => {
    const value = isValid(next) ? next : 'light';
    setThemeState(value);
    try {
      localStorage.setItem(THEME_KEY, value);
      localStorage.setItem(THEME_EXPLICIT_KEY, '1');
    } catch {
      /* penyimpanan tidak tersedia (mode privat) — tema tetap berlaku untuk sesi ini */
    }
  }, []);

  const setTheme = useCallback((next) => choose(next), [choose]);

  const cycleTheme = useCallback(() => {
    choose(theme === 'light' ? 'dark' : 'light');
  }, [choose, theme]);

  return { theme, resolvedTheme: resolveTheme(theme), setTheme, cycleTheme };
}
