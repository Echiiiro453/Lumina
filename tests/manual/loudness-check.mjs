// Verificação da medição de loudness integrada (ITU-R BS.1770-4).
// Sem dependências:
//   node tests/manual/loudness-check.mjs
import assert from 'node:assert/strict';
import { measureIntegratedLoudness } from '../../frontend/src/audio/loudness.js';

const SR = 48000;
// O tom de calibração da norma é de 997 Hz.
const tone = (seconds, amplitude) =>
  Float32Array.from({ length: Math.round(seconds * SR) }, (_, index) => amplitude * Math.sin((2 * Math.PI * 997 * index) / SR));
const silence = (seconds) => new Float32Array(Math.round(seconds * SR));
const measure = (...channels) => measureIntegratedLoudness(channels, SR).loudnessDb;

const results = [];
const check = (name, condition, detail) => results.push({ name, ok: !!condition, detail });

const stereo = measure(tone(3, 0.1), tone(3, 0.1));
check('tom de 997 Hz a -20 dBFS nos dois canais mede -20,0 LUFS', Math.abs(stereo - -20.01) < 0.15, `medido ${stereo.toFixed(2)} LUFS`);

const mono = measure(tone(3, 0.1));
check('o mesmo tom em um canal só mede -23,0 LUFS', Math.abs(mono - -23.01) < 0.15, `medido ${mono.toFixed(2)} LUFS`);

const loud = measure(tone(3, 1.0), tone(3, 1.0));
check('tom 20 dB mais alto mede 20 LUFS mais alto', Math.abs(loud - stereo - 20) < 0.2, `medido ${loud.toFixed(2)} LUFS`);

const withIntro = measure(Float32Array.from([...silence(1), ...tone(3, 0.1)]), Float32Array.from([...silence(1), ...tone(3, 0.1)]));
check(
  '1 segundo de silêncio no início muda a medição em menos de 0,3 dB (porta de -70 LUFS)',
  Math.abs(withIntro - stereo) < 0.3,
  `medido ${withIntro.toFixed(2)} LUFS`
);

const withQuietIntro = measure(Float32Array.from([...tone(2, 0.01), ...tone(3, 0.1)]), Float32Array.from([...tone(2, 0.01), ...tone(3, 0.1)]));
check(
  'uma introdução 20 dB mais baixa puxa a medição para baixo em menos de 0,3 dB (porta relativa)',
  Math.abs(withQuietIntro - stereo) < 0.3,
  `medido ${withQuietIntro.toFixed(2)} LUFS`
);

const quiet = measure(silence(2), silence(2));
check('só silêncio mede -70 LUFS', quiet === -70, `medido ${quiet.toFixed(2)} LUFS`);

assert.equal(measureIntegratedLoudness([], SR).loudnessDb, -70);
const peak = measureIntegratedLoudness([tone(1, 0.5)], SR).peakDb;
check('pico de amostra de um tom de 0.5 é -6,02 dBFS', Math.abs(peak - -6.0206) < 0.01, `medido ${peak.toFixed(2)} dBFS`);

const failed = results.filter((result) => !result.ok);
for (const result of results) console.log(`${result.ok ? 'OK  ' : 'FALHA'}  ${result.name}  [${result.detail}]`);
console.log(`\nloudness-check: ${results.length - failed.length} de ${results.length} verificações passaram`);
if (failed.length) process.exit(1);
