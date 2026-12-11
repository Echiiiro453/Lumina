// Verificação dos processadores de áudio fora do navegador.
// Roda cada AudioWorklet com sinais conhecidos e compara o resultado com a
// resposta de referência. Sem dependências:
//   node tests/manual/dsp-processors-check.mjs
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PUBLIC = path.resolve(HERE, '../../frontend/public');
const SR = 48000;
const BLOCK = 128;
const registry = {};

globalThis.sampleRate = SR;
globalThis.currentTime = 0;
globalThis.currentFrame = 0;
globalThis.AudioWorkletProcessor = class {
  constructor() {
    this.port = { postMessage() {}, onmessage: null };
  }
};
globalThis.registerProcessor = (name, processor) => {
  registry[name] = processor;
};

function make(name, file, messages = []) {
  if (!registry[name]) {
    vm.runInThisContext(fs.readFileSync(path.join(PUBLIC, file), 'utf8'), { filename: file });
  }
  const instance = new registry[name]();
  for (const message of messages) instance.port.onmessage({ data: message });
  return instance;
}

function run(instance, left, right) {
  const total = left.length;
  const outLeft = new Float32Array(total);
  const outRight = new Float32Array(total);
  for (let start = 0; start + BLOCK <= total; start += BLOCK) {
    const inputs = [[Float32Array.from(left.subarray(start, start + BLOCK)), Float32Array.from(right.subarray(start, start + BLOCK))]];
    const outputs = [[new Float32Array(BLOCK), new Float32Array(BLOCK)]];
    instance.process(inputs, outputs);
    outLeft.set(outputs[0][0], start);
    outRight.set(outputs[0][1], start);
  }
  return [outLeft, outRight];
}

const sine = (total, amplitude, frequency) =>
  Float32Array.from({ length: total }, (_, index) => amplitude * Math.sin((2 * Math.PI * frequency * index) / SR));
const impulse = (total, amplitude) => {
  const array = new Float32Array(total);
  array[0] = amplitude;
  return array;
};
const silence = (total) => new Float32Array(total);
const maxAbs = (array) => array.reduce((peak, value) => Math.max(peak, Math.abs(value)), 0);

// FFT radix-2 simples: só para medir a resposta em frequência dos testes.
function magnitudeSpectrum(samples) {
  const size = samples.length;
  const real = Float64Array.from(samples);
  const imaginary = new Float64Array(size);
  for (let index = 1, reversed = 0; index < size; index++) {
    let bit = size >> 1;
    for (; reversed & bit; bit >>= 1) reversed ^= bit;
    reversed ^= bit;
    if (index < reversed) {
      [real[index], real[reversed]] = [real[reversed], real[index]];
      [imaginary[index], imaginary[reversed]] = [imaginary[reversed], imaginary[index]];
    }
  }
  for (let length = 2; length <= size; length <<= 1) {
    const angle = (-2 * Math.PI) / length;
    const stepReal = Math.cos(angle);
    const stepImaginary = Math.sin(angle);
    for (let start = 0; start < size; start += length) {
      let factorReal = 1;
      let factorImaginary = 0;
      for (let offset = 0; offset < length / 2; offset++) {
        const even = start + offset;
        const odd = even + length / 2;
        const oddReal = real[odd] * factorReal - imaginary[odd] * factorImaginary;
        const oddImaginary = real[odd] * factorImaginary + imaginary[odd] * factorReal;
        real[odd] = real[even] - oddReal;
        imaginary[odd] = imaginary[even] - oddImaginary;
        real[even] += oddReal;
        imaginary[even] += oddImaginary;
        const nextReal = factorReal * stepReal - factorImaginary * stepImaginary;
        factorImaginary = factorReal * stepImaginary + factorImaginary * stepReal;
        factorReal = nextReal;
      }
    }
  }
  return Float64Array.from(real, (value, index) => Math.hypot(value, imaginary[index]));
}

const binOf = (samples, frequency) => Math.round((frequency * samples.length) / SR);
// Resposta em dB relativa a 1 kHz, a partir da resposta ao impulso.
function responseDb(samples, frequency) {
  const spectrum = magnitudeSpectrum(samples);
  return (20 * Math.log10(spectrum[binOf(samples, frequency)] / spectrum[binOf(samples, 1000)]));
}

// Distorção harmônica (2ª a 10ª ordem) e nível do fundamental de um trecho estável.
function harmonicDistortion(samples, frequency) {
  const windowed = Float64Array.from(samples, (value, index) => value * (0.5 - 0.5 * Math.cos((2 * Math.PI * index) / samples.length)));
  const spectrum = magnitudeSpectrum(windowed);
  const fundamental = spectrum[binOf(samples, frequency)];
  let power = 0;
  for (let order = 2; order <= 10; order++) power += spectrum[binOf(samples, order * frequency)] ** 2;
  return { distortion: Math.sqrt(power) / fundamental, levelDb: 20 * Math.log10(fundamental / (samples.length / 4)) };
}

const results = [];
const check = (name, condition, detail) => {
  results.push({ name, ok: !!condition, detail });
};

// 1. Reverb: o sinal wet precisa chegar aos dois canais, na proporção do mix.
{
  const instance = make('room-telemetry', 'room-telemetry-processor.js', [
    { wetMix: 0.5, wetWidth: 1.0, active: true },
    { type: 'setTelemetryEnabled', enabled: false },
  ]);
  const mix = (width) => {
    instance.port.onmessage({ data: { wetWidth: width } });
    const dry = [new Float32Array(BLOCK).fill(0.5), new Float32Array(BLOCK).fill(0.25)];
    const wet = [new Float32Array(BLOCK).fill(0.4), new Float32Array(BLOCK).fill(0.2)];
    const out = [new Float32Array(BLOCK), new Float32Array(BLOCK)];
    instance.process([dry, wet], [out]);
    return [out[0][BLOCK - 1], out[1][BLOCK - 1]];
  };
  const full = mix(1.0);
  check('reverb: mix 50% com largura 1 mantém a reverb nos dois canais',
    Math.abs(full[0] - 0.45) < 1e-4 && Math.abs(full[1] - 0.225) < 1e-4,
    `L ${full[0].toFixed(4)} (esperado 0.4500), R ${full[1].toFixed(4)} (esperado 0.2250)`);
  const half = mix(0.5);
  check('reverb: largura 0.5 estreita a reverb sem apagar canal',
    Math.abs(half[0] - 0.425) < 1e-4 && Math.abs(half[1] - 0.25) < 1e-4,
    `L ${half[0].toFixed(4)} (esperado 0.4250), R ${half[1].toFixed(4)} (esperado 0.2500)`);
}

// 1b. Reverb: a redução automática é temporária e não altera o valor do controle.
{
  const instance = make('room-telemetry', 'room-telemetry-processor.js', [
    { wetMix: 0.2, wetWidth: 1.0, active: true },
    { type: 'setTelemetryEnabled', enabled: false },
  ]);
  const feed = (seconds, wetSign) => {
    const blocks = Math.round((seconds * SR) / BLOCK);
    for (let index = 0; index < blocks; index++) {
      const dry = [new Float32Array(BLOCK).fill(0.5), new Float32Array(BLOCK).fill(0.5)];
      const wet = [new Float32Array(BLOCK).fill(0.5), new Float32Array(BLOCK).fill(0.5 * wetSign)];
      const out = [new Float32Array(BLOCK), new Float32Array(BLOCK)];
      instance.process([dry, wet], [out]);
    }
  };
  feed(1.5, -1); // reverb em contrafase: a soma em mono perde nível
  const ducked = instance.duckFactor;
  feed(2.0, 1);
  check('reverb: a redução automática é temporária e não altera o controle',
    ducked < 0.9 && instance.duckFactor > 0.99 && instance.wetMix === 0.2,
    `redução após trecho crítico ${ducked.toFixed(3)}, de volta para ${instance.duckFactor.toFixed(3)}, controle ${instance.wetMix.toFixed(2)}`);
}

// 2. Spectral Glue: sem compressão, o crossover deve ser transparente.
{
  const instance = make('spectral-glue', 'spectral-glue-processor.js', [
    { active: true, threshold: -6 },
    { type: 'setTelemetryEnabled', enabled: false },
  ]);
  const [left] = run(instance, impulse(32768, 1e-3), impulse(32768, 0));
  const frequencies = [80, 150, 200, 300, 400];
  const values = frequencies.map((frequency) => responseDb(left, frequency));
  check('spectral glue: ligado, não altera a resposta em torno de 200 Hz',
    values.every((value) => Math.abs(value) < 0.05),
    values.map((value, index) => `${frequencies[index]}Hz ${value >= 0 ? '+' : ''}${value.toFixed(2)}dB`).join(', '));
}

// 3. Largura multibanda: o crossover de 150 Hz se reconstrói sem perdas
//    (largura 1.0 é neutra para as faixas de médios; os agudos têm alargamento próprio).
{
  const instance = make('multiband-width', 'multiband-width-processor.js', [
    { width: 1.0 },
    { type: 'setTelemetryEnabled', enabled: false },
  ]);
  instance.lowSideGain = 1.0;
  const [left] = run(instance, impulse(32768, 1e-3), impulse(32768, 1e-3));
  const frequencies = [40, 80, 150, 200, 400, 1000];
  const values = frequencies.map((frequency) => responseDb(left, frequency));
  check('largura multibanda: crossover de 150 Hz reconstrói o sinal (referência plana)',
    values.every((value) => Math.abs(value) < 0.05),
    values.map((value, index) => `${frequencies[index]}Hz ${value >= 0 ? '+' : ''}${value.toFixed(2)}dB`).join(', '));
}

// 4. Medidor de loudness: tom de calibração da ITU-R BS.1770.
{
  const measure = (right) => {
    const instance = make('lufs-meter', 'lufs-meter-processor.js');
    let reading = null;
    instance.port.onmessage({ data: { type: 'setTelemetryEnabled', enabled: true } });
    instance.port.postMessage = (message) => {
      if (message.lufs !== undefined) reading = message.lufs;
    };
    const tone = sine(SR * 3, 0.1, 997);
    run(instance, tone, right ? tone : silence(SR * 3));
    return reading;
  };
  const stereo = measure(true);
  check('loudness: tom de 997 Hz a -20 dBFS nos dois canais lê -20,0 LUFS',
    Math.abs(stereo - -20.01) < 0.15, `leitura ${stereo.toFixed(2)} LUFS`);
  const mono = measure(false);
  check('loudness: o mesmo tom em um canal só lê -23,0 LUFS',
    Math.abs(mono - -23.01) < 0.15, `leitura ${mono.toFixed(2)} LUFS`);
}

// 5. SubMono: juntar os graves em mono não pode abrir um vale na resposta.
{
  const instance = make('submono', 'submono-processor.js', [
    { active: true, bassRecovery: 0 },
    { type: 'setTelemetryEnabled', enabled: false },
  ]);
  const [left] = run(instance, impulse(32768, 1e-3), impulse(32768, 1e-3));
  const frequencies = [50, 80, 100, 120];
  const values = frequencies.map((frequency) => responseDb(left, frequency));
  check('submono: a resposta de graves continua plana em torno de 80 Hz',
    values.every((value) => Math.abs(value) < 0.05),
    values.map((value, index) => `${frequencies[index]}Hz ${value >= 0 ? '+' : ''}${value.toFixed(2)}dB`).join(', '));
}

// 6. Saturação com mix 0: o caminho seco tem de ser o áudio original.
{
  const tone = sine(SR * 2, 0.5, 750); // 750 Hz cai numa faixa exata da FFT de 32768 pontos
  const instance = make('saturation', 'saturation-processor.js', [
    { active: true, mode: 'tube', drive: 0.3, mix: 0, outputTrimDb: 0 },
  ]);
  const [left] = run(instance, tone, tone);
  const dry = harmonicDistortion(left.subarray(SR, SR + 32768), 750);
  check('saturação: com mix 0 o caminho seco sai sem distorção e com o mesmo nível',
    dry.distortion < 0.0005 && Math.abs(dry.levelDb - 20 * Math.log10(0.5)) < 0.02,
    `distorção ${(100 * dry.distortion).toFixed(3)}% (limite 0.050%), nível ${dry.levelDb.toFixed(2)} dB (esperado -6.02)`);

  const hot = make('saturation', 'saturation-processor.js', [
    { active: true, mode: 'tape', drive: 1, mix: 1, outputTrimDb: 0 },
  ]);
  const [hotLeft] = run(hot, sine(SR, 1.0, 997), sine(SR, 1.0, 997));
  const peak = maxAbs(hotLeft);
  check('saturação: com drive máximo o sinal fica abaixo de -1 dBFS', peak <= 0.892, `pico ${peak.toFixed(4)}`);
}

// 7. Tetos de segurança da masterização.
{
  const hot = sine(SR, 2.0, 997);
  const masteringPeak = maxAbs(run(make('lumina-mastering', 'lumina-mastering.js'), hot, hot)[0]);
  check('mastering: limita a saída em -1 dBFS', masteringPeak <= 0.892, `pico ${masteringPeak.toFixed(4)}`);
  const masterOutPeak = maxAbs(run(make('master-out', 'master-out-processor.js'), hot, hot)[0]);
  check('master-out: limita a saída em -1 dBFS', masterOutPeak <= 0.892, `pico ${masterOutPeak.toFixed(4)}`);
}

const failed = results.filter((result) => !result.ok);
for (const result of results) {
  console.log(`${result.ok ? 'OK  ' : 'FALHA'}  ${result.name}  [${result.detail}]`);
}
console.log(`\ndsp-processors-check: ${results.length - failed.length} de ${results.length} verificações passaram`);
if (failed.length) process.exit(1);
