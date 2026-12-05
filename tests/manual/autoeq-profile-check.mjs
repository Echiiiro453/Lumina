// Runnable check for the AutoEQ Cloud fix — no test runner needed:
//   node tests/manual/autoeq-profile-check.mjs
import assert from 'node:assert/strict';
import { buildAutoEqUrls, parseAutoEqIndex, parseAutoEqTxt } from '../../frontend/src/audio/autoEqProfile.js';

// Real ParametricEQ.txt for Sennheiser HD 600 (oratory1990), fetched 2026-12-05.
// The first/last filters are the regression: LSC/HSC must stay shelves.
const HD600_TXT = `Preamp: -6.3 dB
Filter 1: ON LSC Fc 105 Hz Gain 6.5 dB Q 0.70
Filter 2: ON PK Fc 125 Hz Gain -2.7 dB Q 0.55
Filter 3: ON PK Fc 8445 Hz Gain 3.3 dB Q 1.61
Filter 4: ON PK Fc 522 Hz Gain 0.7 dB Q 1.02
Filter 5: ON PK Fc 1298 Hz Gain -1.2 dB Q 2.14
Filter 6: ON HSC Fc 10000 Hz Gain -3.1 dB Q 0.70
Filter 7: ON PK Fc 3158 Hz Gain -1.8 dB Q 3.67
Filter 8: ON PK Fc 2166 Hz Gain 0.9 dB Q 3.32
Filter 9: ON PK Fc 6639 Hz Gain 2.2 dB Q 5.82
Filter 10: ON PK Fc 5433 Hz Gain -1.2 dB Q 5.70
`;

const profile = parseAutoEqTxt(HD600_TXT, { name: 'Sennheiser HD 600', id: 'Sennheiser HD 600' });
assert.equal(profile.filters.length, 10, 'expected 10 filters');
assert.equal(profile.filters[0].type, 'lowshelf', 'LSC must map to lowshelf, not peaking');
assert.equal(profile.filters[0].freq, 105);
assert.equal(profile.filters[0].gainDb, 6.5, 'gain +6.5 dB must not be clamped to +6');
assert.equal(profile.filters[5].type, 'highshelf', 'HSC must map to highshelf, not peaking');
assert.equal(profile.filters[5].freq, 10000);
assert.equal(profile.filters[1].type, 'peaking', 'PK stays peaking');
// Headroom: preamp must cover the max boost + 0.7 dB safety margin.
assert.ok(profile.preampDb <= -(profile.maxBoostDb + 0.7) + 1e-9, 'preamp must cover max boost + 0.7 dB');
assert.ok(profile.maxBoostDb > 0, 'max boost must be positive for this profile');

// Aliases still work.
const alias = parseAutoEqTxt('Preamp: -1 dB\nFilter 1: ON LS Fc 100 Hz Gain 2 dB Q 0.7\nFilter 2: ON HS Fc 10000 Hz Gain -2 dB Q 0.7\n', {});
assert.equal(alias.filters[0].type, 'lowshelf');
assert.equal(alias.filters[1].type, 'highshelf');

// INDEX parsing keeps source/target so duplicate names are distinguishable.
const index = parseAutoEqIndex([
  '- [Moondrop Aria](./oratory1990/in-ear/Moondrop%20Aria) by oratory1990',
  '- [Moondrop Aria](./Super%20Review/in-ear/Moondrop%20Aria) by Super Review',
  '- [1MORE Aero (ANC Off)](./HypetheSonics/GRAS%20RA0045%20in-ear/1MORE%20Aero%20(ANC%20Off)) by HypetheSonics on GRAS RA0045',
  '- [1Custom SA02](./crinacle/711%20in-ear/1Custom%20SA02) by crinacle on 711',
  'not an index line',
].join('\n'));
assert.equal(index.length, 4);
assert.equal(index[0].source, 'oratory1990');
assert.equal(index[1].source, 'Super Review');
assert.equal(index[0].name, index[1].name, 'duplicate names are kept, sources differ');
assert.equal(index[2].target, 'GRAS RA0045');
assert.equal(index[3].encodedName, '1Custom%20SA02');

// URL building matches the real AutoEq file names.
const urls = buildAutoEqUrls(index[0]);
assert.equal(
  urls.wavUrl,
  'https://raw.githubusercontent.com/jaakkopasanen/AutoEq/master/results/oratory1990/in-ear/Moondrop%20Aria/Moondrop%20Aria%20minimum%20phase%2044100Hz.wav',
);
assert.ok(urls.txtUrl.endsWith('Moondrop%20Aria%20ParametricEQ.txt'));

console.log('autoeq-profile-check: OK — LSC/HSC, preamp safety, INDEX source/target, URLs');
