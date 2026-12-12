/**
 * Lumina — medição de loudness integrada (ITU-R BS.1770-4).
 *
 * Usada pelo nivelamento automático para medir a faixa em LUFS, que é a unidade
 * dos alvos (-16, -14, -20 e -18). A medição anterior usava RMS simples e ficava
 * cerca de 3 dB fora do alvo, variando com o conteúdo da música.
 *
 * Apenas funções puras: verificável com Node (tests/manual/loudness-check.mjs).
 */

// Pesos de canal da norma: L, R e centro valem 1.0; canais laterais valem 1.41.
export function channelWeight(index) {
  return index < 3 ? 1.0 : 1.41;
}

// Filtro de pré-ênfase (K-weighting): agudos reforçados acima de ~1,7 kHz e
// corte em ~38 Hz. Os coeficientes são os mesmos do medidor em tempo real.
export function createKWeighting(sampleRate) {
  const f0 = 1681.97;
  const gain = 3.99984;
  const q1 = 0.7071;
  const k1 = Math.tan((Math.PI * f0) / sampleRate);
  const vh = Math.pow(10, gain / 20);
  const vb = Math.pow(vh, 0.4996667741545416);
  const a0s1 = 1 + k1 / q1 + k1 * k1;
  const stage1 = {
    b0: (vh + (vb * k1) / q1 + k1 * k1) / a0s1,
    b1: (2 * (k1 * k1 - vh)) / a0s1,
    b2: (vh - (vb * k1) / q1 + k1 * k1) / a0s1,
    a1: (2 * (k1 * k1 - 1)) / a0s1,
    a2: (1 - k1 / q1 + k1 * k1) / a0s1,
  };

  const f1 = 38.13;
  const q2 = 0.5003270373238773;
  const k2 = Math.tan((Math.PI * f1) / sampleRate);
  const a0s2 = 1 + k2 / q2 + k2 * k2;
  const stage2 = {
    b0: 1 / a0s2,
    b1: -2 / a0s2,
    b2: 1 / a0s2,
    a1: (2 * (k2 * k2 - 1)) / a0s2,
    a2: (1 - k2 / q2 + k2 * k2) / a0s2,
  };

  return { stage1, stage2 };
}

function biquad(sample, coefficients, state) {
  const output = coefficients.b0 * sample + state[0];
  state[0] = coefficients.b1 * sample - coefficients.a1 * output + state[1];
  state[1] = coefficients.b2 * sample - coefficients.a2 * output;
  return output;
}

const loudnessOf = (power) => -0.691 + 10 * Math.log10(Math.max(power, 1e-20));

/**
 * Mede a loudness integrada de um trecho.
 *
 * Blocos de 400 ms a cada 100 ms, com as portas absoluta (-70 LUFS) e relativa
 * (-10 LU) da norma. Faixas mais curtas que um bloco são medidas pelo que houver.
 *
 * @param {Float32Array[]} channels - um Float32Array por canal
 * @param {number} sampleRate
 * @returns {{ loudnessDb: number, peakDb: number }} loudness em LUFS e pico de amostra em dBFS
 */
export function measureIntegratedLoudness(channels, sampleRate) {
  if (!channels.length || !sampleRate || !channels[0].length) {
    return { loudnessDb: -70, peakDb: -240 };
  }

  const { stage1, stage2 } = createKWeighting(sampleRate);
  const states1 = channels.map(() => [0, 0]);
  const states2 = channels.map(() => [0, 0]);
  const weights = channels.map((_, index) => channelWeight(index));
  const length = channels[0].length;

  const blockSize = Math.max(1, Math.round(sampleRate * 0.4));
  const hopSize = Math.max(1, Math.round(sampleRate * 0.1));
  const window = new Float64Array(blockSize);
  let windowSum = 0;
  let windowFill = 0;
  let position = 0;
  let sinceHop = 0;
  let peak = 0;
  const blockPowers = [];

  for (let index = 0; index < length; index++) {
    let weighted = 0;
    for (let channel = 0; channel < channels.length; channel++) {
      const sample = channels[channel][index];
      const magnitude = Math.abs(sample);
      if (magnitude > peak) peak = magnitude;
      const weightedSample = biquad(biquad(sample, stage1, states1[channel]), stage2, states2[channel]);
      weighted += weights[channel] * weightedSample * weightedSample;
    }

    // Janela deslizante de 400 ms.
    if (windowFill >= blockSize) windowSum -= window[position];
    else windowFill += 1;
    window[position] = weighted;
    windowSum += weighted;
    position = (position + 1) % blockSize;

    sinceHop += 1;
    if (sinceHop >= hopSize) {
      sinceHop = 0;
      if (windowFill >= blockSize) blockPowers.push(windowSum / blockSize);
    }
  }
  if (!blockPowers.length && windowFill > 0) {
    blockPowers.push(windowSum / windowFill);
  }

  let integrated = -70;
  if (blockPowers.length) {
    const absolute = blockPowers.filter((power) => loudnessOf(power) > -70);
    if (absolute.length) {
      const meanAbsolute = absolute.reduce((sum, power) => sum + power, 0) / absolute.length;
      const relativeGate = loudnessOf(meanAbsolute) - 10;
      const gated = absolute.filter((power) => loudnessOf(power) > relativeGate);
      const used = gated.length ? gated : absolute;
      integrated = loudnessOf(used.reduce((sum, power) => sum + power, 0) / used.length);
    }
  }

  return {
    loudnessDb: Math.max(integrated, -70),
    peakDb: 20 * Math.log10(Math.max(peak, 1e-12)),
  };
}
