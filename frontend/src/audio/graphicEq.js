/**
 * Lumina — EQ gráfico de 10 bandas: ganhos corrigidos dos filtros.
 *
 * Em cascata, as saias das bandas vizinhas se somam. Usando o valor do fader
 * direto como ganho do filtro, todos os faders em +6 dB produziam +10,8 dB
 * medidos no motor de áudio. Este módulo recalcula os ganhos para que a
 * resposta nas frequências centrais seja a indicada pelos faders, com a mesma
 * ideia das correções de ganho de equalizadores gráficos (Oliver & Jot, 2015;
 * Välimäki & Reiss, 2016).
 *
 * As fórmulas são as clássicas (RBJ) dos BiquadFilterNode de Web Audio. Elas batem
 * com o navegador nos filtros "peaking" e na prateleira de graves; na prateleira
 * de agudos, perto do limite do espectro, o navegador usa uma versão compensada.
 * Por isso o player mede a resposta com createGraphicEqProbe em vez destas fórmulas.
 * As duas pontas são
 * filtros de prateleira: nelas o fader é o nível da prateleira, não o valor na
 * frequência central. Apenas funções puras: verificável com Node
 * (tests/manual/graphic-eq-check.mjs).
 */
import { EQ_BANDS, EQ_PEAKING_Q, EQ_SHELF_SLOPE } from '../components/equalizerConstants.js';

const MAX_FILTER_GAIN_DB = 40;

// Coeficientes de um filtro "peaking" (RBJ).
export function peakingCoefficients(frequency, q, gainDb, sampleRate) {
  const amplitude = Math.pow(10, gainDb / 40);
  const w0 = (2 * Math.PI * frequency) / sampleRate;
  const alpha = Math.sin(w0) / (2 * q);
  const cosW0 = Math.cos(w0);
  return [
    [1 + alpha * amplitude, -2 * cosW0, 1 - alpha * amplitude],
    [1 + alpha / amplitude, -2 * cosW0, 1 - alpha / amplitude],
  ];
}

// Coeficientes de uma prateleira (RBJ); a inclinação S é o parâmetro Q do Web Audio.
export function shelfCoefficients(frequency, slope, gainDb, sampleRate, high) {
  const amplitude = Math.pow(10, gainDb / 40);
  const w0 = (2 * Math.PI * frequency) / sampleRate;
  const alpha = (Math.sin(w0) / 2) * Math.sqrt((amplitude + 1 / amplitude) * (1 / slope - 1) + 2);
  const root = 2 * Math.sqrt(amplitude) * alpha;
  const cosW0 = Math.cos(w0);
  if (high) {
    return [
      [
        amplitude * ((amplitude + 1) + (amplitude - 1) * cosW0 + root),
        -2 * amplitude * ((amplitude - 1) + (amplitude + 1) * cosW0),
        amplitude * ((amplitude + 1) + (amplitude - 1) * cosW0 - root),
      ],
      [
        (amplitude + 1) - (amplitude - 1) * cosW0 + root,
        2 * ((amplitude - 1) - (amplitude + 1) * cosW0),
        (amplitude + 1) + (amplitude - 1) * cosW0 - root,
      ],
    ];
  }
  return [
    [
      amplitude * ((amplitude + 1) - (amplitude - 1) * cosW0 + root),
      2 * amplitude * ((amplitude - 1) - (amplitude + 1) * cosW0),
      amplitude * ((amplitude + 1) - (amplitude - 1) * cosW0 - root),
    ],
    [
      (amplitude + 1) + (amplitude - 1) * cosW0 + root,
      -2 * ((amplitude - 1) + (amplitude + 1) * cosW0),
      (amplitude + 1) + (amplitude - 1) * cosW0 - root,
    ],
  ];
}

// Resposta em dB de um biquad na frequência dada.
function responseDb(coefficients, frequency, sampleRate) {
  const [numerator, denominator] = coefficients;
  const w0 = (2 * Math.PI * frequency) / sampleRate;
  const cosW0 = Math.cos(w0);
  const sinW0 = Math.sin(w0);
  const cos2W0 = Math.cos(2 * w0);
  const sin2W0 = Math.sin(2 * w0);
  const realNumerator = numerator[0] + numerator[1] * cosW0 + numerator[2] * cos2W0;
  const imaginaryNumerator = -(numerator[1] * sinW0 + numerator[2] * sin2W0);
  const realDenominator = denominator[0] + denominator[1] * cosW0 + denominator[2] * cos2W0;
  const imaginaryDenominator = -(denominator[1] * sinW0 + denominator[2] * sin2W0);
  const magnitudeSquared =
    (realNumerator * realNumerator + imaginaryNumerator * imaginaryNumerator) /
    (realDenominator * realDenominator + imaginaryDenominator * imaginaryDenominator);
  return 10 * Math.log10(Math.max(magnitudeSquared, 1e-24));
}

function bandCoefficients(band, gainDb, sampleRate) {
  const center = EQ_BANDS[band];
  const last = EQ_BANDS.length - 1;
  if (band === 0) return shelfCoefficients(center, EQ_SHELF_SLOPE, gainDb, sampleRate, false);
  if (band === last) return shelfCoefficients(center, EQ_SHELF_SLOPE, gainDb, sampleRate, true);
  return peakingCoefficients(center, EQ_PEAKING_Q, gainDb, sampleRate);
}

/**
 * Resposta do EQ (em dB) em uma lista de frequências, para os ganhos dados dos filtros.
 *
 * @param {number[]} filterGains - ganho de cada filtro em dB
 * @param {number[]} frequencies
 * @param {number} sampleRate
 * @returns {number[]} resposta em dB, uma por frequência
 */
export function graphicEqResponseDb(filterGains, frequencies, sampleRate) {
  const coefficients = EQ_BANDS.map((_, band) => bandCoefficients(band, filterGains[band] ?? 0, sampleRate));
  return frequencies.map((frequency) => {
    let total = 0;
    for (const band of coefficients) total += responseDb(band, frequency, sampleRate);
    return total;
  });
}

/**
 * Medidor que usa os filtros de verdade do Web Audio, criados fora do áudio.
 *
 * Garante que a correção use a mesma resposta que o player vai produzir. Nas
 * prateleiras perto do limite do espectro o navegador usa uma fórmula
 * compensada, que difere das fórmulas clássicas usadas em graphicEqResponseDb.
 *
 * @param {BaseAudioContext} audioContext
 * @returns {(filterGains: number[], frequencies: number[]) => number[]} resposta em dB
 */
export function createGraphicEqProbe(audioContext) {
  const last = EQ_BANDS.length - 1;
  const filters = EQ_BANDS.map((center, band) => {
    const filter = audioContext.createBiquadFilter();
    filter.type = band === 0 ? 'lowshelf' : band === last ? 'highshelf' : 'peaking';
    filter.frequency.value = center;
    filter.Q.value = band === 0 || band === last ? EQ_SHELF_SLOPE : EQ_PEAKING_Q;
    return filter;
  });
  let magnitude = new Float32Array(EQ_BANDS.length);
  let phase = new Float32Array(EQ_BANDS.length);
  return (filterGains, frequencies) => {
    if (magnitude.length !== frequencies.length) {
      magnitude = new Float32Array(frequencies.length);
      phase = new Float32Array(frequencies.length);
    }
    const points = Float32Array.from(frequencies);
    const response = new Array(frequencies.length).fill(0);
    filters.forEach((filter, band) => {
      filter.gain.value = filterGains[band];
      filter.getFrequencyResponse(points, magnitude, phase);
      for (let index = 0; index < points.length; index++) {
        response[index] += 20 * Math.log10(Math.max(magnitude[index], 1e-12));
      }
    });
    return response;
  };
}

/**
 * Converte os valores dos faders nos ganhos que os filtros devem usar.
 *
 * As oito bandas do meio são ajustadas até a resposta na frequência central de
 * cada uma ser igual ao fader. As prateleiras das pontas recebem o valor do fader.
 *
 * @param {number[]} faderGains - valor de cada fader em dB
 * @param {number} sampleRate
 * @param {(filterGains: number[], frequencies: number[]) => number[]} [respond] - mede a
 *   resposta do EQ; por padrão usa as fórmulas clássicas. No player, passe um medidor
 *   de createGraphicEqProbe para usar a resposta real dos filtros.
 * @returns {number[]} ganho de cada filtro em dB
 */
export function computeGraphicEqFilterGains(faderGains, sampleRate, respond = graphicEqResponseDb) {
  const clamp = (value) => Math.max(-MAX_FILTER_GAIN_DB, Math.min(MAX_FILTER_GAIN_DB, value));
  const targets = EQ_BANDS.map((_, band) => clamp(Number.isFinite(faderGains[band]) ? faderGains[band] : 0));
  const filterGains = targets.slice();
  const last = EQ_BANDS.length - 1;

  for (let iteration = 0; iteration < 30; iteration++) {
    const response = respond(filterGains, EQ_BANDS, sampleRate);
    let maxError = 0;
    for (let band = 1; band < last; band++) {
      const error = targets[band] - response[band];
      filterGains[band] = clamp(filterGains[band] + error);
      maxError = Math.max(maxError, Math.abs(error));
    }
    if (maxError < 0.005) break;
  }
  return filterGains;
}
