/**
 * Lumina Room Telemetry Processor
 * 
 * Atua como um Mixer Inteligente de 2 entradas (Dry e Wet).
 * Coleta métricas rigorosas de acústica de ambientes (Salas/Reverbs).
 */
class RoomTelemetryProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.telemetryEnabled = true;

    this.preset = "Estúdio";
    this.material = "Madeira";
    this.preDelayMs = 0;
    this.rt60 = 0;
    this.wetMix = 0.0;
    this.duckFactor = 1.0; // Redução temporária do wet (auto-ducking)
    this.wetWidth = 0.80;
    this.active = true;

    this._frames = 0;
    
    // Telemetry Accumulators
    this._drySq = 0;
    this._wetSq = 0;
    this._mixSq = 0;
    
    // Mono Loss Accumulators
    this._sumDryMid = 0;
    this._sumWetMid = 0;
    this._sumMixMid = 0;
    
    // ER vs Tail estimation (Envelope followers)
    this._erEnv = 0.0;
    this._tailEnv = 0.0;
    this._sumEr = 0.0;
    this._sumTail = 0.0;
    
    // 85ms Delay Line para separação física da Cauda do Reverb
    this._tailBufferL = new Float32Array(4096);
    this._tailBufferR = new Float32Array(4096);
    this._tailPtr = 0;

    function toFiniteNumber(v, fallback = 0) {
      const n = Number(v);
      return Number.isFinite(n) ? n : fallback;
    }

    this.port.onmessage = (e) => {
      if (e.data?.type === 'setTelemetryEnabled') { this.telemetryEnabled = !!e.data.enabled; return; }
      const d = e.data || {};
      if (d.preset !== undefined) this.preset = d.preset;
      if (d.material !== undefined) this.material = d.material;
      if (d.preDelayMs !== undefined) this.preDelayMs = toFiniteNumber(d.preDelayMs, this.preDelayMs);
      if (d.rt60 !== undefined) this.rt60 = toFiniteNumber(d.rt60, this.rt60);
      if (d.wetMix !== undefined) this.wetMix = Math.min(1, Math.max(0, toFiniteNumber(d.wetMix, this.wetMix)));
      if (d.wetWidth !== undefined) this.wetWidth = Math.min(2.0, Math.max(0, toFiniteNumber(d.wetWidth, this.wetWidth)));
      if (d.active !== undefined) this.active = !!d.active;
    };
  }

  _getChannel(input, ch) {
    if (!input || input.length === 0) return null;
    // canal exato
    if (input[ch] && input[ch].length) return input[ch];
    // fallback mono -> stereo
    if (input[0] && input[0].length) return input[0];
    return null;
  }

  process(inputs, outputs) {
    const output = outputs[0];

    if (!output || output.length === 0) {
      return true;
    }

    const dry = inputs[0];
    const wet = inputs[1];

    const configuredWetMix = Number.isFinite(this.wetMix) ? Math.min(1, Math.max(0, this.wetMix)) : 0.0;
    const wetMix = configuredWetMix * this.duckFactor;
    const dryGain = this.active ? (1.0 - wetMix) : 1.0;
    const wetGain = this.active ? wetMix : 0.0;

    let frameCount = 0;
    let drySq = 0;
    let wetSq = 0;
    let mixSq = 0;
    
    let sumDryMid = 0;
    let sumWetMid = 0;
    let sumMixMid = 0;
    
    let sumEr = 0;
    let sumTail = 0;
    
    const size = output[0].length;
    
    for (let i = 0; i < size; i++) {
      let dL = 0.0, dR = 0.0;
      let wL = 0.0, wR = 0.0;
      // A largura estéreo da reverb compara L com R: as duas amostras precisam ser
      // lidas antes do cálculo. Antes eram lidas só depois, e a reverb sumia em estéreo.
      if (output.length > 1) {
        const wetLeft = this._getChannel(wet, 0);
        const wetRight = this._getChannel(wet, 1);
        wL = wetLeft ? wetLeft[i] : 0.0;
        wR = wetRight ? wetRight[i] : 0.0;
      }
      let yL = 0.0, yR = 0.0;
      
      for (let ch = 0; ch < output.length; ch++) {
        const out = output[ch];
        const dryCh = this._getChannel(dry, ch);
        const wetCh = this._getChannel(wet, ch);

        const d = dryCh ? dryCh[i] : 0.0;
        const w = wetCh ? wetCh[i] : 0.0;

        // Proteção de Largura Estéreo no Reverb (Largura Dinâmica)
        let fW_L = w;
        let fW_R = w;
        if (output.length > 1) {
           const wMid = (wL + wR) * 0.5;
           const wSide = (wL - wR) * 0.5 * this.wetWidth;
           fW_L = wMid + wSide;
           fW_R = wMid - wSide;
        }

        let y;
        if (!this.active) {
          y = d;
        } else {
          const finalW = (ch === 0) ? fW_L : fW_R;
          y = d * dryGain + finalW * wetGain;
        }
        if (!Number.isFinite(y)) y = 0.0;

        out[i] = y;

        drySq += d * d;
        wetSq += w * w;
        mixSq += y * y;
        
        if (ch === 0) { dL = d; wL = w; yL = y; }
        if (ch === 1) { dR = d; wR = w; yR = y; }
      }
      
      // Mono Compatibility processing
      const dMid = (dL + dR) * 0.5;
      const wMid = (wL + wR) * 0.5;
      const yMid = (yL + yR) * 0.5;
      
      sumDryMid += dMid * dMid;
      sumWetMid += wMid * wMid;
      sumMixMid += yMid * yMid;
      
      // Separação Acústica: ER vs Tail
      // O ER captura a frente de onda bruta
      const erEnergy = wL * wL + wR * wR;
      
      // O Tail captura o campo difuso 85ms depois
      const dTailL = this._tailBufferL[this._tailPtr];
      const dTailR = this._tailBufferR[this._tailPtr];
      this._tailBufferL[this._tailPtr] = wL;
      this._tailBufferR[this._tailPtr] = wR;
      this._tailPtr = (this._tailPtr + 1) & 4095; // 4096 power of 2 mask
      
      const tailEnergy = dTailL * dTailL + dTailR * dTailR;
      
      // Early Reflections track the peak transient energy fast
      if (erEnergy > this._erEnv) {
        this._erEnv = erEnergy; 
      } else {
        this._erEnv = 0.99 * this._erEnv + 0.01 * erEnergy;
      }
      
      this._tailEnv = 0.999 * this._tailEnv + 0.001 * tailEnergy; // Slow follower (~200ms)
      
      sumEr += this._erEnv;
      sumTail += this._tailEnv;
      
      frameCount++;
    }

    this._frames += frameCount;
    this._drySq += drySq;
    this._wetSq += wetSq;
    this._mixSq += mixSq;
    
    this._sumDryMid += sumDryMid;
    this._sumWetMid += sumWetMid;
    this._sumMixMid += sumMixMid;
    this._sumEr += sumEr;
    this._sumTail += sumTail;

    if (this._frames >= (typeof sampleRate !== 'undefined' ? sampleRate : 44100) * 0.5) {
      const nTotal = this._frames || 1;
      // Because we accumulate over channels (left+right), for RMS we divide by total frames * channels
      const channels = output.length || 2;
      const nCh = nTotal * channels;

      const dryRMS = Math.sqrt(this._drySq / nCh);
      const wetRMS = Math.sqrt(this._wetSq / nCh);
      const drySilent = dryRMS < 0.0001;
      const wetSilent = wetRMS < 0.0001;
      
      if (drySilent && wetSilent) {
        // Envia log silencioso para limpar UI e não calcula Mono Loss falso
        if (this.telemetryEnabled) this.port.postMessage({ type: 'telemetry',
          name: "Room",
          preset: this.preset,
          material: this.material,
          active: this.active,
          hasSignal: false,
          tailResidual: false,
          validMonoLoss: false,
          dryRMS: "0.000",
          wetRMS: "0.000",
          earlyReflections: "0.000",
          tailRMS: "0.000",
          monoLossDb: "0.0"
        });
        this._frames = 0;
        this._drySq = 0;
        this._wetSq = 0;
        this._mixSq = 0;
        this._sumDryMid = 0;
        this._sumWetMid = 0;
        this._sumMixMid = 0;
        this._sumEr = 0;
        this._sumTail = 0;
        return true;
      }
      
      const erRMS = Math.sqrt(this._sumEr / nCh);
      const tailRMS = Math.sqrt(this._sumTail / nCh);

      let monoLossDb = 0.0;
      let validMonoLoss = true;
      let duckedWetMix = wetMix;

      if (drySilent) {
        monoLossDb = 0.0;
        validMonoLoss = false;
      } else {
        const dryMonoEnergy = Math.sqrt(this._sumDryMid / nTotal) + 1e-12;
        const mixMonoEnergy = Math.sqrt(this._sumMixMid / nTotal) + 1e-12;
        monoLossDb = 20 * Math.log10(mixMonoEnergy / dryMonoEnergy);

        // Auto-ducking temporário: reduz a reverb enquanto a soma em mono perde nível
        // e volta ao valor do controle quando o trecho passa. Antes o valor configurado
        // era reduzido para sempre, e a reverb ia sumindo sem o controle acompanhar.
        if (monoLossDb < -1.5) {
          this.duckFactor = Math.max(0.5, this.duckFactor * 0.92);
        } else {
          this.duckFactor = Math.min(1.0, this.duckFactor / 0.92);
        }
        duckedWetMix = configuredWetMix * this.duckFactor;
      }

      const tailResidual = drySilent && !wetSilent;

      if (this.telemetryEnabled) this.port.postMessage({ type: 'telemetry',
        name: "Room",
        preset: this.preset,
        material: this.material,
        active: this.active,
        hasSignal: !drySilent,
        tailResidual: tailResidual,
        validMonoLoss: validMonoLoss,
        preDelayMs: Number(this.preDelayMs).toString(),
        rt60: Number(this.rt60).toString() + "s",
        wetMix: duckedWetMix.toFixed(2),
        dryRMS: dryRMS.toFixed(3),
        wetRMS: wetRMS.toFixed(3),
        earlyReflections: erRMS.toFixed(3),
        tailRMS: tailRMS.toFixed(3),
        monoLossDb: validMonoLoss ? monoLossDb.toFixed(1) : "0.0"
      });

      this._frames = 0;
      this._drySq = 0;
      this._wetSq = 0;
      this._mixSq = 0;
      this._sumDryMid = 0;
      this._sumWetMid = 0;
      this._sumMixMid = 0;
      this._sumEr = 0;
      this._sumTail = 0;
    }

    return true;
  }
}

registerProcessor("room-telemetry", RoomTelemetryProcessor);
