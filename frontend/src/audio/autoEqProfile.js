/**
 * autoEqProfile.js
 * Lumina — pure AutoEQ helpers (no React, no DOM at import time).
 *
 * Extracted from EqualizerModal.jsx so the parsing / safety logic can be
 * unit-checked with plain Node (`node tests/manual/autoeq-profile-check.mjs`).
 *
 * Sources of truth:
 * - AutoEq ParametricEQ.txt files use PK (peaking), LSC (low shelf),
 *   HSC (high shelf), LP (lowpass) and HP (highpass). Older docs mention
 *   LS/HS, which are kept as aliases. LSC/HSC were previously missing
 *   from the type map and silently fell back to "peaking", which
 *   completely changes the curve of every AutoEq profile (they all start
 *   with `LSC Fc 105 Hz` and end with `HSC Fc 10000 Hz`).
 * - AutoEq results INDEX.md lines look like:
 *     - [Moondrop Aria](./oratory1990/in-ear/Moondrop%20Aria) by oratory1990
 *     - [1MORE Aero (ANC Off)](./HypetheSonics/...) by HypetheSonics on GRAS RA0045
 *   The same headphone name appears several times with different
 *   measurement sources, so source/target must be kept, not discarded.
 */

export const AUTOEQ_INDEX_URL =
  'https://raw.githubusercontent.com/jaakkopasanen/AutoEq/master/results/INDEX.md';
export const AUTOEQ_RESULTS_BASE =
  'https://raw.githubusercontent.com/jaakkopasanen/AutoEq/master/results';

const AUTOEQ_TYPE_MAP = {
  PK: 'peaking',
  LSC: 'lowshelf',
  HSC: 'highshelf',
  // Aliases seen in older AutoEq exports / docs.
  LS: 'lowshelf',
  HS: 'highshelf',
  LP: 'lowpass',
  HP: 'highpass',
};

function computeAutoEqCurveMaxBoostDb(filters) {
  try {
    const Ctor =
      typeof window !== 'undefined'
        ? window.OfflineAudioContext || window.webkitOfflineAudioContext
        : null;
    if (!Ctor) throw new Error('No OfflineAudioContext available');
    const ctx = new Ctor(1, 1, 44100);
    const fftSize = 512;
    const freqs = new Float32Array(fftSize);
    for (let i = 0; i < fftSize; i++) {
      const t = i / (fftSize - 1);
      freqs[i] = 20 * Math.pow(1000, t);
    }

    const totalMag = new Float32Array(fftSize).fill(1);
    for (const f of filters) {
      const bq = ctx.createBiquadFilter();
      bq.type = f.type;
      bq.frequency.value = f.freq;
      if (f.gainDb !== undefined) bq.gain.value = f.gainDb;
      if (f.Q !== undefined) bq.Q.value = f.Q;

      const mag = new Float32Array(fftSize);
      const phase = new Float32Array(fftSize);
      bq.getFrequencyResponse(freqs, mag, phase);

      for (let i = 0; i < fftSize; i++) {
        totalMag[i] *= Math.max(mag[i], 1e-9);
      }
    }

    let maxBoostDb = -999;
    for (let i = 0; i < fftSize; i++) {
      const db = 20 * Math.log10(Math.max(totalMag[i], 1e-9));
      if (db > maxBoostDb) maxBoostDb = db;
    }
    return Math.max(0, maxBoostDb);
  } catch {
    return Math.max(0, ...filters.map((f) => f.gainDb));
  }
}

export function sanitizeHeadphoneProfile(profile) {
  const allowed = ['peaking', 'lowshelf', 'highshelf', 'lowpass', 'highpass'];
  const filters = (profile.filters || [])
    .filter((f) => Number.isFinite(f.freq))
    .map((f) => ({
      type: allowed.includes(f.type) ? f.type : 'peaking',
      freq: Math.max(20, Math.min(20000, f.freq)),
      // AutoEq profiles legitimately use up to ~+6.5 dB. Clamping at +6 dB
      // truncated the curve; the preamp adjustment below already
      // protects headroom, so allow up to +12 dB here.
      gainDb: Math.max(-12, Math.min(12, f.gainDb ?? 0)),
      Q: Math.max(0.1, Math.min(8, f.Q ?? 1)),
    }))
    .slice(0, 12);

  const maxBoostDb = computeAutoEqCurveMaxBoostDb(filters);
  const safePreampDb = Math.min(profile.preampDb ?? 0, -(maxBoostDb + 0.7));

  return {
    ...profile,
    filters,
    maxBoostDb,
    preampDb: safePreampDb,
    safety: profile.preampDb <= safePreampDb ? 'OK' : 'ADJUSTED',
  };
}

export function parseAutoEqTxt(text, meta = {}) {
  const lines = text.split(/\r?\n/);
  let preampDb = 0;
  const filters = [];
  for (const line of lines) {
    const preampMatch = line.match(/Preamp:\s*([-+]?\d+(\.\d+)?)\s*dB/i);
    if (preampMatch) {
      preampDb = parseFloat(preampMatch[1]);
      continue;
    }
    const filterMatch = line.match(
      /Filter\s+\d+:\s+ON\s+(\w+)\s+Fc\s+([-+]?\d+(\.\d+)?)\s+Hz\s+Gain\s+([-+]?\d+(\.\d+)?)\s+dB\s+Q\s+([-+]?\d+(\.\d+)?)/i,
    );
    if (filterMatch) {
      const autoEqType = filterMatch[1].toUpperCase();
      filters.push({
        type: AUTOEQ_TYPE_MAP[autoEqType] ?? 'peaking',
        freq: Number(filterMatch[2]),
        gainDb: Number(filterMatch[4]),
        Q: Number(filterMatch[6]),
      });
    }
  }
  return sanitizeHeadphoneProfile({
    id: meta.id ?? 'custom-profile',
    name: meta.name ?? 'Custom AutoEQ Profile',
    brand: meta.brand ?? 'Unknown',
    type: meta.type ?? 'Unknown',
    source: meta.source ?? 'AutoEQ TXT',
    target: meta.target ?? 'Unknown',
    preampDb,
    filters,
  });
}

/**
 * Parse AutoEq results/INDEX.md.
 * Keeps source and target so duplicate headphone names from different
 * measurement rigs stay distinguishable in the UI.
 */
export function parseAutoEqIndex(text) {
  const headphones = [];
  for (const line of text.split('\n')) {
    // - [Name](./path/to/folder) by Source on Target
    // - [Name](./path/to/folder) by Source
    const match = line.match(/^- \[(.+?)\]\(\.\/(.+?)\) by (.+?)(?: on (.+))?$/);
    if (!match) continue;
    const [, name, path, source, target] = match;
    headphones.push({
      name: name.trim(),
      path: path.trim(),
      encodedName: path.trim().split('/').pop(),
      source: (source ?? '').trim() || null,
      target: (target ?? '').trim() || null,
    });
  }
  return headphones;
}

export function buildAutoEqUrls(headphone) {
  const base = `${AUTOEQ_RESULTS_BASE}/${headphone.path}/${headphone.encodedName}`;
  return {
    wavUrl: `${base}%20minimum%20phase%2044100Hz.wav`,
    txtUrl: `${base}%20ParametricEQ.txt`,
  };
}

// In-memory cache for the INDEX (8k+ lines): the modal is opened often,
// the catalogue changes rarely. The modal still re-fetches after a
// failed load (cache is only set on success).
let cachedHeadphones = null;
export function getCachedAutoEqHeadphones() {
  return cachedHeadphones ?? [];
}
export function setCachedAutoEqHeadphones(headphones) {
  cachedHeadphones = headphones;
}
