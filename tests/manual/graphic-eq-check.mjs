// Verificação do EQ gráfico: os ganhos corrigidos devem fazer a resposta nas
// frequências centrais igual ao valor dos faders. Sem dependências:
//   node tests/manual/graphic-eq-check.mjs
import { EQ_BANDS } from '../../frontend/src/components/equalizerConstants.js';
import { computeGraphicEqFilterGains, graphicEqResponseDb } from '../../frontend/src/audio/graphicEq.js';

const SR = 48000;
const PEAKING = EQ_BANDS.slice(1, -1); // as duas pontas são prateleiras
const atBands = (faders) => graphicEqResponseDb(computeGraphicEqFilterGains(faders, SR), EQ_BANDS, SR);
const worstError = (faders) => {
  const response = atBands(faders);
  return Math.max(...PEAKING.map((_, index) => Math.abs(response[index + 1] - faders[index + 1])));
};
const grid = Float64Array.from({ length: 2000 }, (_, index) => 20 * Math.pow(1000, index / 1999));

const results = [];
const check = (name, condition, detail) => results.push({ name, ok: !!condition, detail });

const flat = atBands(new Array(10).fill(0));
check('EQ zerado não altera a resposta', flat.every((value) => Math.abs(value) < 0.001), flat.map((value) => value.toFixed(3)).join(', '));

const all6 = computeGraphicEqFilterGains(new Array(10).fill(6), SR);
const response6 = atBands(new Array(10).fill(6));
check(
  'todos os faders em +6 dB: as oito bandas do meio respondem +6 dB',
  response6.slice(1, -1).every((value) => Math.abs(value - 6) < 0.05),
  response6.map((value, index) => `${EQ_BANDS[index]}Hz ${value.toFixed(2)}`).join(', ')
);
const curve6 = graphicEqResponseDb(all6, grid, SR);
check(
  'todos os faders em +6 dB: nenhum ponto de 40 Hz a 10 kHz passa de +7 dB',
  curve6.every((value, index) => grid[index] < 40 || grid[index] > 10000 || value < 7),
  `máximo ${Math.max(...curve6).toFixed(2)} dB no intervalo completo`
);

const all12 = atBands(new Array(10).fill(12));
check('todos os faders em +12 dB: as oito bandas do meio respondem +12 dB', all12.slice(1, -1).every((value) => Math.abs(value - 12) < 0.1),
  all12.map((value) => value.toFixed(2)).join(', '));

const single = new Array(10).fill(0);
single[5] = 6; // 1 kHz
const responseSingle = atBands(single);
const spreadSingle = graphicEqResponseDb(computeGraphicEqFilterGains(single, SR), [707, 1414], SR);
check(
  'só o fader de 1 kHz em +6 dB: 1 kHz responde +6 dB, os vizinhos ficam em 0 dB e a curva ainda tem largura',
  Math.abs(responseSingle[5] - 6) < 0.01 && Math.abs(responseSingle[4]) < 0.05 && Math.abs(responseSingle[6]) < 0.05 && spreadSingle.every((value) => value > 0.5),
  `500Hz ${responseSingle[4].toFixed(2)}, 707Hz ${spreadSingle[0].toFixed(2)}, 1kHz ${responseSingle[5].toFixed(2)}, 1414Hz ${spreadSingle[1].toFixed(2)}, 2kHz ${responseSingle[6].toFixed(2)}`
);

const bassOnly = new Array(10).fill(0);
bassOnly[0] = 6; // prateleira de graves
const responseBass = graphicEqResponseDb(computeGraphicEqFilterGains(bassOnly, SR), [20, ...EQ_BANDS], SR);
check(
  'só o fader de 32 Hz em +6 dB: a prateleira chega perto de +6 dB nos graves e as bandas do meio ficam em 0 dB',
  responseBass[0] > 4.5 && responseBass[0] < 6.5 && responseBass.slice(2, -1).every((value) => Math.abs(value) < 0.05),
  `20Hz ${responseBass[0].toFixed(2)}, 32Hz ${responseBass[1].toFixed(2)}, ` + responseBass.slice(2, -1).map((value) => value.toFixed(2)).join(', ')
);

const trebleOnly = new Array(10).fill(0);
trebleOnly[9] = 6; // prateleira de agudos
const responseTreble = graphicEqResponseDb(computeGraphicEqFilterGains(trebleOnly, SR), [...EQ_BANDS, 20000], SR);
check(
  'só o fader de 16 kHz em +6 dB: a prateleira chega perto de +6 dB acima de 16 kHz e as bandas do meio ficam em 0 dB',
  responseTreble[10] > 4.5 && responseTreble[10] < 6.5 && responseTreble.slice(1, -2).every((value) => Math.abs(value) < 0.05),
  `8kHz ${responseTreble[8].toFixed(2)}, 16kHz ${responseTreble[9].toFixed(2)}, 20kHz ${responseTreble[10].toFixed(2)}`
);

// Deterministic pseudo-random fader sets (no Math.random, so the check is stable).
let seed = 12345;
const next = () => {
  seed = (seed * 1103515245 + 12345) % 2147483648;
  return seed / 2147483648;
};
let worst = 0;
for (let trial = 0; trial < 200; trial++) {
  worst = Math.max(worst, worstError(Array.from({ length: 10 }, () => Math.round((next() * 24 - 12) * 10) / 10)));
}
check('200 combinações aleatórias de faders: erro máximo nas bandas do meio abaixo de 0,1 dB', worst < 0.1, `erro máximo ${worst.toFixed(4)} dB`);

const curveBassOnly = graphicEqResponseDb(computeGraphicEqFilterGains(bassOnly, SR), grid, SR);
const maxBassOnly = Math.max(...curveBassOnly);
check('só o fader de 32 Hz em +6 dB: nenhum ponto da resposta passa de +6,5 dB', maxBassOnly < 6.5, `máximo ${maxBassOnly.toFixed(2)} dB`);

const failed = results.filter((result) => !result.ok);
for (const result of results) console.log(`${result.ok ? 'OK  ' : 'FALHA'}  ${result.name}  [${result.detail}]`);
console.log(`\ngraphic-eq-check: ${results.length - failed.length} de ${results.length} verificações passaram`);
if (failed.length) process.exit(1);
