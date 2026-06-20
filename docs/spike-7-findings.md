# Spike #7: Wake Word Detection — Engine Choice, Custom Dutch Model & Findings

**Status**: Complete (with required follow-ups before production integration)
**Date**: 2026-06-20
**Issue**: GitHub #7 — "Spike: Porcupine wake word detection accuracy and reliability"
**Branch**: `spike-7-livekit-wake-word`

---

## TL;DR

- **Engine**: LiveKit WakeWord (`livekit-wakeword`, Apache 2.0, conv-attention ONNX, Dutch via VoxCPM2). Porcupine, DaVoice, and bare openWakeWord were rejected.
- **A custom-trained Dutch "Jaapje" model is viable — conditionally.** On the real user's voice it reaches **90% recall with 0 false positives** at a tuned threshold (~0.4). This is *usable*, not excellent.
- **Two findings overturned earlier conclusions during this spike**:
  1. A reported "0/27 detections, accent mismatch, custom training mandatory" was caused by a **detector bug** (score-key mismatch), not accent. Once fixed, a **pre-trained English `en_large` model** detected the Dutch speaker's "hey buddy" at **100% clean / 78% @10 dB SNR** with zero false positives.
  2. The custom model's **synthetic eval (53% recall, FPPH 1.16) badly understated** its real-voice performance (90% recall, 0 FP). Synthetic VoxCPM Dutch voices are harder than the real user.
- **Biggest production blocker is not accuracy — it is latency.** The `large` model runs at roughly **0.6 s per inference on the Pi 4 CPU**, far slower than the 80 ms stride. It **cannot run in real time as-is** and must be shrunk/quantized before integration.

---

## Research Questions & Answers

The issue asked specific questions. Answers below; details in later sections.

### 1. False-positive / false-negative rate detecting "Jaapje" in a noisy home environment

On the real user's voice through the realistic detector path:

| Threshold | Recall (TPR) | False positives (real TV/radio noise) |
| --------- | ------------ | ------------------------------------- |
| 0.5 (default) | 80% (8/10) | 0 |
| **0.4 (recommended)** | **90% (9/10)** | **0** |
| 0.3 | 90% (9/10) | 0 |

The model's positive scores are strongly **bimodal**: 8/10 utterances score 0.91–0.98, one scores 0.45, one is a hard miss at 0.03. Pure-noise frames never exceed **0.07**, leaving a wide, safe signal/noise gap.

### 2. How does background noise affect detection?

Negligible false-positive impact: across 20 s of TV + radio noise (248 inference frames), the maximum "Jaapje" score was **0.07** — nowhere near any usable threshold. Recall on utterances mixed with TV noise at 10 dB SNR held at ~80% at threshold 0.5 (same as clean), indicating the model is robust to moderate ambient noise. This was helped by training with `augmentation.rounds: 3` over the MUSAN background set.

### 3. Latency from spoken wake word to activation

**This is the critical concern.** A single model inference (`predict()` over a 2 s window) takes **~0.6 s on the Pi 4 CPU**. The detector calls `predict()` every `stride` (1280 samples = 80 ms of audio). Because inference (~600 ms) is far slower than the stride it is meant to keep up with (80 ms), the `large` model **cannot run in real time on the Pi as configured**. Detection still works offline (the benchmark harness feeds audio faster than real time), but live use requires reducing inference cost — see [Production blockers](#production-blockers--required-follow-ups).

### 4. Baseline for success metric R6 (wake word recognition rate)

Two baselines established:

- **Pre-trained English `en_large` on "hey buddy"** (Dutch speaker): 100% clean / 78% @10 dB SNR, 0 FP. *Upper bound* for what the engine can do with this speaker on an English-phonetic phrase.
- **Custom Dutch "Jaapje"** (real voice, threshold 0.4): 90% recall, 0 FP. *The actual production candidate.*

### 5. Resource usage (CPU/RAM) under noise

- **Peak RAM**: ~72–76 MB across all benchmark runs (well within Pi 4 budget). Stable regardless of noise.
- **CPU**: the binding constraint (see latency above). RAM is a non-issue.

### 6. How to train on a voice; how to integrate the training facility

Training is **fully off-device** via the `livekit-wakeword` CLI driven by a single YAML config. It is **not** run on the Pi. The pipeline is `setup → generate → augment → train → export → eval`. See [Training pipeline](#training-pipeline). Synthetic data (VoxCPM2 TTS) means **no recordings of the target word are required to train** — recordings are only needed to *benchmark*. The "training facility" is therefore a developer/cloud workflow, not an on-device feature.

### 7. How to support more than one person/voice

Not required for Jaapje (single 92-year-old user). The architecture supports it: `target_phrases` and `voice_design_prompts` already synthesize many speaker personas. Multiple real speakers would be handled by adding their voices to the validation/fine-tuning set, or by training per-speaker classifiers and loading several ONNX models into one `WakeWordModel`. Deferred as out of scope.

---

## Engine Decision

**Chosen: LiveKit WakeWord** (`livekit-wakeword` on PyPI, Apache 2.0).

- Conv-attention ONNX classifier on a frozen mel → Google-speech-embedding → openWakeWord-embedding front-end producing a `(16, 96)` feature matrix.
- Multilingual training data via **VoxCPM2** TTS (Dutch + 30 languages), no reference audio needed.
- Train-anywhere CLI; runs inference as a small ONNX model on the Pi.
- The improved successor to openWakeWord (same front-end, better classification head: published English numbers AUT 0.0012 / FPPH 0.08 / Recall 86.1%).

### Rejected alternatives

| Engine | Why rejected |
| ------ | ------------ |
| **Porcupine / Picovoice** | Free tier discontinued; ~$6K/yr floor for commercial custom wake words. |
| **DaVoice** | Single developer, closed binary, license-walled, an expired key was committed in their own repo. Unacceptable supply-chain risk. |
| **openWakeWord** | Viable fallback, but LiveKit WakeWord is the improved successor (same front-end, superior conv-attention head, lower FPPH). |

Full rationale also in `docs/spike-execution-plan.md` and the earlier planning notes.

---

## Implementation Delivered

### Code (committed on `spike-7-livekit-wake-word`)

- **`src/jaapje/wake_word.py`** — `WakeWordDetector` base class, `StubDetector` (predictable test fixture), and `LiveKitWakeWordDetector` (ONNX conv-attention with a 2 s sliding-window ring buffer over 16 kHz mono audio).
- **`src/jaapje/test_wake_word.py`** — benchmark harness with three modes:
  - `record` — capture wake-word utterances via the XVF3800 mic.
  - `record-noise` — capture ambient noise by category (tv, radio, …).
  - `benchmark` — full matrix: mix utterances with noise at controlled SNR (numpy RMS mixing), feed frame-by-frame through a detector, and measure TP/FN/FP, recall, latency, and `/proc`-based peak RAM.
- **`configs/jaapje-wakeword.yaml`** — production Dutch training config (reconciled against the maintainers' `prod_voxcpm.yaml`).
- **`configs/jaapje-wakeword-smoke.yaml`** — fast pipeline-validation config.

### Trained artifact

- **`jaapje.onnx`** — 3.95 MB conv-attention classifier, model name/score-key `jaapje`. Trained on a cloud RTX 3090; copied to the Pi under `wakeword-training/`. (Both `models/` and `wakeword-training/` ONNX artifacts are git-ignored.)

---

## The Detector Bug (root cause of the false "accent mismatch" conclusion)

A prior session reported **0/27 detections** with pre-trained German/English models and concluded the failure was a Dutch-accent mismatch requiring mandatory custom training. **That conclusion was wrong.**

### Root cause

`WakeWordModel.predict()` returns scores keyed by the **ONNX filename stem** (e.g. `"hey_buddy_de_medium"`). The detector compared those against `self._model_names`, which had been set to the **full `Path` objects** (e.g. `models/de_medium/hey_buddy_de_medium.onnx`). The lookup `scores.get(name, 0.0)` therefore **never matched** and always returned `0.0`, so the detector returned "no detection" for *every* frame regardless of the audio.

### Fix

`src/jaapje/wake_word.py` — derive names from the filename stem:

```python
self._model_names = [p.stem for p in self._model_paths]
```

### Impact after the fix

Re-running the corrected detector on the original recordings:

- The pre-trained German/English `medium` models scored low but non-zero (max ~0.22) — model-size limited, not accent-walled.
- The pre-trained **English `en_large`** model scored **0.767** on the cleanest clip and, through the full harness, achieved **100% recall clean / 78% @10 dB SNR with 0 false positives** on the Dutch speaker's "hey buddy" utterances.

**Lesson**: an extreme 0/27 with scores pinned near 0.00 is the signature of a pipeline bug, not a perception problem. The "accent mismatch" narrative was never written to an artifact precisely because it was unverified — and it turned out to be false.

A second claimed bug from the handoff — that the `"hey buddy"` label with a space mis-parsed in `_load_clips` — was investigated and found **not** to exist; `"hey buddy_user1_…".split("_")` yields the label `"hey buddy"` correctly.

---

## Training Pipeline

Training is fully off-device, CLI-driven, single-YAML. Run on a CUDA box (Apple MPS is unusably slow — see below).

```
setup    → download VoxCPM2 (~5 GB), ACAV100M features (~16 GB), MUSAN backgrounds, RIRs
generate → VoxCPM2 synthesizes positive + adversarial-negative clips (the slow stage)
augment  → mix with noise/RIR, extract (16,96) features through the frozen front-end
train    → 3-phase adaptive training of the conv-attention classifier
export   → write jaapje.onnx
eval     → DET curve, AUT, FPPH, recall on the synthetic validation set
```

### Production config (`configs/jaapje-wakeword.yaml`), reconciled with maintainer `prod_voxcpm.yaml`

| Setting | Value | Notes |
| ------- | ----- | ----- |
| `target_phrases` | "Jaapje", "Hé Jaapje", "Hey Jaapje" | |
| `tts_backend` | voxcpm | Dutch; Piper is English-only |
| `model_size` | large | Beat small/medium empirically — but see latency blocker |
| `n_samples` / `n_samples_val` | 25000 / 5000 | Matches proven prod scale |
| `n_background_samples` | 2000 | Was defaulting to 200 (10× too low) before reconciliation |
| `augmentation.rounds` | 3 | Was 1 (under-augmenting) before reconciliation |
| `steps` | 100000 | |
| `target_fp_per_hour` | 0.1 | |
| `custom_negative_phrases` | 16 Dutch near-misses | Jaap, Aapje, Paatje, Hallo, Ja, Nee, Stop, … |
| `voice_design_prompts` | 16 Dutch personas | Skewed toward elderly male (target user) |

The **Dutch `custom_negative_phrases`** were added per the library's explicit warning that auto-generated adversarial negatives are English/CMUdict-biased and inadequate for non-English wake words.

### Hardware reality: do not train on Apple Silicon

VoxCPM2 diffusion TTS on Apple **MPS** runs with `torch.compile` **disabled** (CUDA-only). Observed throughput on an M5 MacBook Pro was minutes-per-clip and unstable under GPU oversubscription — the full run extrapolated to **days–weeks**.

On a rented **CUDA RTX 3090** (Vast.ai, ~$0.15/hr) with `torch.compile` engaged: ~**1.2 s/clip**, full `generate` ~20 h, complete `run` ~22 h, total cost ~**$3.50**. This is the recommended venue for any retrain.

Practical notes for retraining on cloud CUDA:
- Need host driver supporting **CUDA ≥ 12.4** (12.6+ preferred). PyTorch ships its own CUDA runtime; `torch.cuda.is_available()` must return `True` before committing.
- ~16 GB VRAM is comfortable; ~32 GB+ system RAM (16 GB ACAV100M feature load); ~80 GB disk.
- Memory bandwidth, not raw TFLOPS, predicts `generate` time (VoxCPM is bandwidth/latency-bound). Avoid sub-12 GB VRAM and pre-Ampere cards.
- Run under `tmux`; the `generate` stage resumes on restart, but `train` does not checkpoint-resume cleanly.

---

## Evaluation Results

### Synthetic eval (on-cloud, `livekit-wakeword eval`)

```
AUT = 0.0262   FPPH = 1.16   Recall = 53.5%   Threshold = 0.50
```

The training curve shows recall **plateaued at ~52–54%** from step 75 k through 120 k across all three phases — i.e. it **converged**; more steps would not help. The eval's reported "optimal_threshold" of 0.01 is a trap: it gives 90% recall but **FPPH 141.9** (a false wake every ~25 s) — unusable.

This is the documented multilingual penalty: the frozen Google speech-embedding front-end is English-biased, and synthetic VoxCPM Dutch is less speaker-diverse than the English Piper pool. **Against synthetic Dutch voices, the model is weak.**

### Real-voice benchmark (on Pi, 10 recorded "Jaapje" utterances from the actual user)

Through the realistic detector path (sliding ring buffer, as in live use):

Per-clip peak scores (descending): `0.979, 0.971, 0.965, 0.962, 0.952, 0.937, 0.932, 0.915, 0.447, 0.025`

| Threshold | Recall | FP (20 s real TV/radio noise) |
| --------- | ------ | ----------------------------- |
| 0.5 | 8/10 (80%) | 0 |
| **0.4** | **9/10 (90%)** | **0** |
| 0.3 | 9/10 (90%) | 0 |

Max negative (noise) score across 248 frames: **0.07**.

### Synthetic vs. real — the gap

Real-voice recall (90% @0.4) is **far better** than synthetic (53%). The synthetic VoxCPM voices were *harder* than the real user, so `livekit-wakeword eval` is **pessimistic** for this deployment. **Decisions should be based on the real-voice benchmark, not the synthetic eval.**

### A methodological note (why intermediate numbers conflicted)

Three measurement methods gave different answers; only one is trustworthy:

1. **Synthetic eval (53%)** — pessimistic; different (synthetic, harder) voices and a 26-hour hard-negative set.
2. **Naïve whole-clip max-score scan (1/10 above 0.5)** — **wrong method**. A fixed 2 s slide misaligns the window; it does not reflect live detection. Discarded.
3. **Harness detector path (80–90%)** — **correct**; mirrors the live ring-buffer behavior.

The same clip scored 0.45 under the naïve scan but **0.94** through the detector's ring buffer, because the sliding buffer aligns a better 2 s window onto the utterance. The "FP=2 @10 dB" seen in an early harness run was an artifact of mixing the *utterance* into noise at 10 dB and counting detections outside the labelled window — **not** the model firing on pure noise (which is 0).

---

## Production Blockers & Required Follow-ups

Before `LiveKitWakeWordDetector` is integrated into the `JaapjeAgent` asyncio loop, two items are **required**:

1. **Latency / real-time feasibility (mandatory).** The `large` model at ~0.6 s/inference cannot keep up with an 80 ms stride on the Pi 4 CPU. Options to evaluate:
   - Train a **`medium` or `small`** model (the `large` advantage was established for *pre-trained* models; a custom small model may suffice and was never compared head-to-head for "Jaapje").
   - **Quantize** the ONNX (`livekit-wakeword export` supports embedded quantization).
   - **Widen the stride** (fewer inferences/sec) and/or run inference in a background thread/executor so it doesn't block the audio loop.
   - Re-benchmark latency after each change; target inference comfortably below the chosen stride.

2. **More real-voice data (strongly recommended).** Recall rests on **10 clips from one session**. One was a hard miss (0.03). Collect more utterances from the user across sessions/distances/times of day to confirm 90% holds and ideally to fine-tune upward. For a blind user who relies on voice as the sole activation path, every miss means repeating himself.

### Optional / deferred

- **English-phonetic wake word** as an alternative: the pre-trained `en_large` "hey buddy" baseline (100%/78%) shows the English-biased engine handles English-phonetic phrases far better. This is now *optional* rather than necessary, since real-voice "Jaapje" is acceptable — and "Jaapje" is the name the user actually wants. Keep in reserve if real-world recall disappoints.
- **Multi-voice support** (Q7) — deferred; not needed for a single user.

---

## Recommendation

**Adopt LiveKit WakeWord with the custom `jaapje.onnx` at threshold ≈ 0.4**, which delivers **90% recall and 0 false positives on the real user's voice**.

Treat the work as **complete for the spike's decision purpose** (the engine and approach are validated and de-risked), with **latency reduction as a mandatory engineering follow-up** and **more real-voice data as a strong recommendation** before shipping. The default threshold of 0.5 should be overridden to ~0.4 in the production detector config.

---

## Artifacts & Reproduction

- Detector / harness: `src/jaapje/wake_word.py`, `src/jaapje/test_wake_word.py`
- Configs: `configs/jaapje-wakeword.yaml`, `configs/jaapje-wakeword-smoke.yaml`
- Trained model + eval: `wakeword-training/jaapje.onnx`, `jaapje_eval.json`, `jaapje_metrics.json`, `jaapje_det.png` (git-ignored)
- Real-voice clips: `recordings/jaapje_*.wav`; noise: `recordings/noise/*.wav`

Re-run the real-voice benchmark on the Pi (keep `reference-dir` pointed at a folder containing only `jaapje_*` clips):

```bash
uv run python -m jaapje.test_wake_word benchmark \
  --detector livekit \
  --model wakeword-training/jaapje.onnx \
  --reference-dir recordings \
  --snr inf 10 --reps 1 --noise-categories tv
```

> Performance caveat: the full benchmark matrix exceeds ~10 min on the Pi CPU. Keep runs small (≤3 SNR levels, 1 rep, 1 noise category) or move inference benchmarking off the critical path.
