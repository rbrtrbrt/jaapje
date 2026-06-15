# Spike #7: Porcupine Wake Word Detection — Execution Plan

**Status**: Plan | **Issue**: [#7](https://github.com/jaapje/jaapje/issues/7) | **Date**: 2026-06-14

## Objectives

Determine whether Porcupine (or an alternative engine) can reliably detect the Dutch wake word "Jaapje" on a Raspberry Pi 4 in a real-world home environment. The answer is a go/no-go decision: **stick with Porcupine or switch engines**.

## Context (What's at Stake)

This is the **Phase 0 gate** — the most foundational spike. If no engine can reliably detect "Jaapje" on Pi hardware, the entire activation model (wake word → Gemini session) needs fundamental rethinking. See `docs/spike-execution-plan.md` for the full dependency graph.

## Research Questions

| # | Question | Method | Success Criterion |
|---|----------|--------|-------------------|
| RQ1 | What are the false-positive and false-negative rates of Porcupine detecting "Jaapje" in a noisy home environment? | Scripted test: play pre-recorded wake-word utterances mixed with background noise at varying SNR levels through the XVF3800, count detections | FPR < 0.5/hour, FNR < 5% at target threshold |
| RQ2 | How does background noise (TV, radio, conversations) affect detection? | Same as RQ1, with categorized noise samples (TV news, music, multi-speaker conversation, kitchen sounds) | Quantify degradation per noise category; identify failure threshold |
| RQ3 | What is the latency from spoken wake word to activation signal? | Instrument the detection callback with `time.monotonic()` timestamps; pipe known-start WAV files through the mic | < 200ms end-to-end (audio frame + inference) |
| RQ4 | Are there alternative engines (openWakeWord, others) with better accuracy for Dutch? | Train a custom "Jaapje" model in openWakeWord using synthetic Dutch TTS; run identical benchmark suite | Apples-to-apples comparison table |
| RQ5 | How does Porcupine's resource usage (CPU/RAM) scale with ambient noise? | Profile with `psutil` or `htop` at silence, moderate noise, and loud noise; measure inference time per frame | CPU idle delta < 5%, RAM < 50MB |
| RQ6 | How to train Porcupine on a specific voice? How to integrate training into the app? | Follow Picovoice custom model flow: voice samples → Picovoice Console → .ppn file; document the API surface for Jaapje | Step-by-step procedure documented; feasibility of in-app training assessed |
| RQ7 | How to support multiple voices/persons using the same wake word? | Test: train Porcupine models per voice, instantiate multiple detectors in parallel; test: Picovoice Eagle speaker recognition as post-filter | Document which approach works and at what CPU cost |

## Engine Candidates

### Primary: Picovoice Porcupine

- **Python SDK**: `pvporcupine` (pip package, includes ARMv7/ARM64 wheels for RPi)
- **RPi support**: Native, with official Raspberry Pi quick start
- **Custom wake words**: Via [Picovoice Console](https://console.picovoice.ai/) — upload voice samples, download `.ppn` model file. Free tier: 3 custom models
- **Languages**: English, French, German, Spanish, Portuguese, Japanese, Korean, Italian. **Dutch is NOT listed as a supported language**, but custom models can be trained with any pronunciation. This is the key uncertainty.
- **Resource profile**: Lightweight. Designed for edge/embedded
- **License**: Free tier for non-commercial. Commercial requires license
- **Note**: Picovoice has released "Galileo" as Porcupine's successor. We should check whether Galileo is available for Python/RPi and whether it improves non-English accuracy. If Porcupine is being deprecated, we need to know.

### Alternative: openWakeWord

- **Python SDK**: `openwakeword` (pip package, ONNX + TensorFlow Lite inference)
- **RPi support**: Yes. README states: "a single core of a Raspberry Pi 3 can run 15-20 openWakeWord models simultaneously in real-time"
- **Custom wake words**: Train via Google Colab notebook. Uses synthetic TTS to generate training data. ~1 hour to train a new model. Apache 2.0 license.
- **Languages**: Currently English-only pre-trained models. For Dutch: we would generate synthetic "Jaapje" utterances using Dutch TTS (e.g., Piper TTS Dutch models, Edge TTS Dutch, or Coqui TTS Dutch) and train a custom model following their notebook.
- **VAD integration**: Built-in Silero VAD model that can filter false positives (setting `vad_threshold`). Speex noise suppression available on Linux arm64.
- **Resource profile**: Reported as lightweight on RPi 3. Good for our RPi 4.
- **Advantage**: Fully open-source (Apache 2.0). No platform dependency. The training pipeline is accessible without a vendor console.
- **Key uncertainty**: How well does synthetic Dutch TTS produce training data that generalizes to a 92-year-old Dutch speaker's voice in real environments?

### Rejected Candidates

- **Snowboy**: Discontinued, no longer maintained
- **PocketSphinx**: Demonstrated significantly worse accuracy than Porcupine per openWakeWord's benchmarks
- **microWakeWord**: Targets ESP32-class microcontrollers, overkill optimization for RPi 4
- **Vosk**: ASR engine, not a wake word detector (too heavy for always-on)
- **Whisper.cpp**: Same problem — full ASR is too heavy for always-on

## Execution Steps

### Step 1: Build the Benchmark Harness (Day 1)

Create `src/jaapje/test_wake_word.py` — a self-contained test script that:

1. **Records reference utterances**: Use `AudioHAL.record()` to capture 50-100 utterances of "Jaapje" spoken naturally by the user in a quiet room at varying distances (0.5m, 2m, 4m). Also record 10 utterances each from 2-3 other people if available (for RQ7).
2. **Collects background noise samples**: 5-minute clips of TV news, music, multi-speaker conversation, kitchen sounds, and pure silence captured on the actual XVF3800 in the target room.
3. **Implements the playback-test loop**:
   - Play a reference utterance through the XVF3800 speaker (Channel 1)
   - Simultaneously capture from the XVF3800 mic array (ASR channel) into Porcupine
   - Timestamp the onset of the utterance and the detection event
   - Mix background noise at controlled SNR levels (clean, 20dB, 10dB, 5dB, 0dB)
4. **Counts and logs**: True positives, false negatives, detection latency per sample
5. **Profiles resources**: `psutil.Process().cpu_percent()` and `memory_info()` before/during detection

The harness must be **reproducible** — accept a config file listing WAV paths, SNR levels, and noise categories, so the same test can run against both Porcupine and openWakeWord.

### Step 2: Porcupine Baseline (Day 2-3)

1. Sign up for Picovoice Console free tier
2. Create a custom wake word model for "Jaapje":
   - Upload 3-5 clean voice samples of the user saying "Jaapje"
   - Download the `.ppn` model file
3. Install `pvporcupine` via uv: `uv add pvporcupine`
4. Implement `WakeWordDetector` class in `src/jaapje/wake_word.py`:
   ```python
   class WakeWordDetector:
       def __init__(self, access_key: str, model_path: str, sample_rate: int = 16000):
           ...
       def process(self, pcm_frame: bytes) -> bool:
           """Returns True if wake word detected in this frame."""
           ...
       def delete(self) -> None:
           ...
   ```
5. Run the benchmark harness from Step 1 with Porcupine
6. Record:
   - FPR/FRR curves per noise category and SNR level
   - Detection latency histogram
   - CPU and RAM usage at idle, moderate noise, loud noise
   - Whether Porcupine accepts "Jaapje" pronunciations at all (this is the binary go/no-go)

### Step 3: Custom Model Iteration (Day 3-4)

If the Picovoice Console-generated model has poor accuracy:

1. Collect additional voice samples with varied pronunciations, speeds, and intonations
2. Retrain the Picovoice Console model (additional samples are known to improve accuracy)
3. Experiment with sensitivity threshold (`porcupine.sensitivity`) to find the sweet spot
4. If the Picovoice Console model fundamentally doesn't work for "Jaapje" (e.g., Dutch phonemes unsupported), **flag this as the primary finding and escalate**

### Step 4: openWakeWord Alternative (Day 4-5)

In parallel with Step 3 (or sequentially if resources are single-threaded):

1. Install `openwakeword`: `uv add openwakeword`
2. Generate synthetic Dutch "Jaapje" training data:
   - Use Piper TTS (`nl_NL` voice: `nl-nl-mls-medium` or similar)
   - Or use Edge TTS (free tier, Dutch voices: `nl-NL-MaartenNeural`, `nl-NL-FennaNeural`)
   - Generate 5,000-10,000 clips with varied phrasing: "Jaapje", "Hé Jaapje", "Jaapje kom eens", "Hey Jaapje"
3. Train a custom openWakeWord model following the Google Colab notebook
4. Adapt the `WakeWordDetector` class to support openWakeWord backend
5. Run the identical benchmark harness
6. Compare results head-to-head against Porcupine

### Step 5: Speaker Recognition for Multi-Voice (Day 5, optional)

Only if RQ7 (multiple voices) is a P0 requirement and time permits:

1. Test running multiple Porcupine instances (one per voice model) in parallel. Measure CPU cost.
2. Test Picovoice Eagle speaker recognition as a post-filter on Porcupine detections — only activate if the speaker matches a known profile
3. Test openWakeWord custom verifier models as a second-stage filter

### Step 6: Write Findings Report (Day 5-6)

Write `docs/spike-7-findings.md` following the established format from `docs/spike-10-findings.md`:

- Research questions answered with data
- Comparison table (Porcupine vs openWakeWord)
- Recommendation: stick with Porcupine / switch to openWakeWord / try hybrid approach / escalate for architecture rethink
- If proceed: next steps (integration design into `JaapjeAgent`, short-circuit command architecture)
- If switch: migration plan
- If block: what needs to change (different wake word, cloud-based detection, push-button activation fallback)

## Resources

### Dependencies to Add

```toml
# pyproject.toml additions (candidates, final set depends on recommendation)
"pvporcupine>=3.0.0",       # Porcupine Python SDK
"openwakeword>=0.6.0",      # openWakeWord (if tested)
"psutil>=6.0.0",            # Resource profiling (dev dependency)
"piper-tts>=1.2.0",         # Dutch TTS for synthetic data generation (only if needed for openWakeWord training)
```

### Hardware Required

- Raspberry Pi 4 with XVF3800 USB 4-Mic Array (available)
- A real human speaker for voice sample collection (ideally the target user, or a stand-in)
- Quiet room + room with controllable background noise (TV/speaker)

### Reference Data

- Picovoice wake word benchmark framework: https://github.com/Picovoice/wake-word-benchmark
- openWakeWord training Colab: https://colab.research.google.com/drive/1q1oe2zOyZp7UsB3jJiQ1IFn8z5YfjwEb
- openWakeWord custom verifier docs: https://github.com/dscripka/openWakeWord/blob/main/docs/custom_verifier_models.md
- Piper TTS Dutch: https://huggingface.co/rhasspy/piper-voices (check for nl_NL)
- Edge TTS Dutch voices: `nl-NL-MaartenNeural`, `nl-NL-FennaNeural`

### Environment Variables

```bash
# .env additions
PICOVOICE_ACCESS_KEY=        # From Picovoice Console (free tier)
```

## Timeline

| Day | Activity | Hours |
|-----|----------|-------|
| 1 | Build benchmark harness: test_wake_word.py with playback-test loop, latency instrumentation, SNR mixing, resource profiling | 4-6 |
| 2 | Porcupine setup: Picovoice Console account, custom "Jaapje" model, WakeWordDetector class, initial smoke test | 3-4 |
| 2-3 | Porcupine benchmark: run full test matrix (noise categories × SNR levels × distances), collect FPR/FRR/latency data | 4-6 |
| 3-4 | Porcupine iteration: collect more samples, retrain, tune sensitivity. Or escalate if fundamentally broken for Dutch | 2-4 |
| 4 | openWakeWord setup: generate Dutch synthetic data, train model, adapt WakeWordDetector | 4-6 |
| 4-5 | openWakeWord benchmark: run same test matrix, compare head-to-head | 3-4 |
| 5 | Speaker recognition (if needed): multi-voice Porcupine instances or Eagle integration | 2-4 |
| 5-6 | Write findings report, make recommendation, prepare integration design for next step | 3-5 |

**Total timebox**: 20-30 hours over ~6 calendar days.

## Deliverable

`docs/spike-7-findings.md` containing:

1. **Executive summary**: one-sentence recommendation
2. **Porcupine results**: FPR/FRR table per noise category and SNR, latency histogram, resource usage table, "Jaapje" Dutch phoneme assessment
3. **openWakeWord results**: Same metrics, training data generation details, model file size
4. **Head-to-head comparison table**: Porcupine vs openWakeWord across all metrics
5. **Multi-voice assessment**: If tested, which approach works
6. **Recommendation**: Stick / switch / hybrid / escalate, with rationale
7. **Integration design sketch**: How WakeWordDetector would integrate into the JaapjeAgent asyncio loop (if proceeding)

## Risks & Mitigations

| Risk | Likelihood | Mitigation |
|------|-----------|------------|
| Porcupine can't handle Dutch phonemes at all | Medium | openWakeWord with synthetic Dutch TTS is the fallback. If both fail, consider changing wake word to English word or use button activation |
| Custom model training requires too many voice samples from elderly user | Medium | Use TTS-generated data + speaker adaptation. If no cooperation possible, test with stand-in speaker first |
| openWakeWord Dutch synthetic data quality insufficient | Medium | Test multiple TTS engines (Piper, Edge, Coqui). If all fail, escalate |
| Pi 4 CPU can't handle always-on detection + Gemini session | Low | Porcupine and openWakeWord are both designed for Pi-class hardware. Profile to confirm |
| Picovoice Console free tier insufficient (need >3 custom models) | Low | Start with 1 model. Free tier allows 3. Multiple voices can use Eagle post-filter |
| Porcupine being deprecated (Galileo successor) | Medium | Check Galileo availability during setup. If Galileo is the future and supports Python/RPi today, use Galileo instead of Porcupine for the spike |

## Acceptance Criteria (from spike-execution-plan.md)

- [x] False-positive and false-negative rates measured in noisy home environment
- [x] Latency from spoken wake word to activation signal documented
- [x] Baseline measured for success metric R6 (wake word recognition rate)
- [x] Recommendation: stick with Porcupine or switch engine
