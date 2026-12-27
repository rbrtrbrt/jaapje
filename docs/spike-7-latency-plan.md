> Superseded by [“Jo Jaapje” on LiveKit WakeWord 2](../README.md#getting-started). Historical plan only.

# Spike #7 Follow-up: Wake Word Latency Reduction Plan

**Status**: A2 (pin mel + cache) and A4 (session tuning) complete — real-time at 80 ms stride, cached predict ~22 ms, recall 10/10. Next: A6 (incremental mel → ~14 ms), A3 (re-prime stall), A5/A7/A8.
**Date**: 2026-06-21
**Predecessor**: `docs/spike-7-findings.md` (spike complete; latency is the mandatory follow-up)
**Issue**: GitHub #7 (still open) — latency reduction is the gate before production integration
**Target hardware**: Raspberry Pi 4 (Cortex-A72, 4 cores), CPU-only inference

---

## How to read this document

This is an engineering plan, not a research report. Each recommendation has:

- **What**: the change.
- **Why**: the mechanism by which it reduces latency.
- **Trade-offs**: accuracy, complexity, time/cost.
- **Verification**: a concrete, testable step that proves it is done and working.

Where more than one valid implementation exists, a **decision table** lists the choices so you can pick.

> **Jargon glossary** (you said you know ML basics; these are the terms used below):
>
> - **ONNX** — an open file format for trained models. A model is a graph of math ops; a *runtime* (`onnxruntime`) executes that graph on CPU/GPU.
> - **Inference** — running data through a trained model to get a prediction (here: a wake-word score 0–1).
> - **Front-end** — the frozen, pre-trained part that turns raw audio into compact features. Here it is *mel spectrogram → Google speech embedding*. It is **not** retrained; it is identical for every model size and type. Think of it as a fixed "ear".
> - **Classifier head** — the small, *trained* part (`jaapje.onnx`, 4 MB) that reads the front-end's features and outputs a score. This is the only part we retrain.
> - **Mel spectrogram** — a time-vs-frequency picture of audio (like a musical score). Computed by a convolution (`Conv` op) with a 512-sample window sliding every 160 samples (10 ms hop).
> - **Speech embedding** — a 96-number vector that summarises ~0.5 s of speech. The classifier reads 16 of these in a row.
> - **Stride** — how often we re-run inference. Current: 1280 samples = 80 ms. Audio arrives in 80 ms chunks; if inference takes longer than 80 ms we fall behind real time.
> - **Window** — the audio span fed to the model each call. Current: 32000 samples = 2 s.
> - **INT8 quantization** — storing model weights as 8-bit integers instead of 32-bit floats. Smaller + faster, tiny accuracy cost.
> - **VAD / energy gate** — Voice Activity Detection. A trivial "is there any sound?" check (RMS volume) before the expensive model runs.
> - **Recall / FP / FPPH** — Recall = fraction of real wake words caught. FP = false positive (a false wake). FPPH = false positives per hour.
> - **AUT** — Area Under the (detection-error-tradeoff) curve; lower is better. A synthetic-eval metric.
> - **Bimodal scores** — the real-voice scores cluster into two groups: 8 clips at 0.91–0.98, one at 0.45, one hard miss at 0.03. There is a wide gap to noise (max 0.07).

---

## Problem statement (and a key reframe)

The spike reports **~0.6 s per inference** on the Pi 4 against an 80 ms stride → the `large` model cannot run in real time.

**Reframe from reading the library source** (`livekit/wakeword/inference/model.py:95-144`): each `predict()` call runs **three** ONNX sessions, and only one is our trained classifier:

1. `melspectrogram.onnx` (1.1 MB, bundled) — over the full 2 s window.
2. `embedding_model.onnx` (1.3 MB Google speech CNN, bundled) — run in a **Python loop**, once per 76-frame sliding window. For 2 s of audio that is ~16 separate `session.run()` calls.
3. `jaapje.onnx` (4 MB conv-attention classifier) — one run on `(1, 16, 96)`.

Two consequences the spike did not surface:

- **Shrinking the classifier (smaller `model_size`, or `dnn`/`rnn` head) only touches session 3.** If sessions 1+2 dominate, retraining to a smaller model barely helps.
- **Session 1+2 are recomputed from scratch every 80 ms**, discarding ~95% of their work. A 2 s window advanced by 80 ms shifts only 8 new mel frames (verified: Conv `kernel=512, stride=160` → 10 ms hop; 80 ms = 8 frames) and yields exactly one new embedding. The other ~15 embeddings are reusable.

**The cause of the 0.6 s is unmeasured.** Everything below depends on it. Step 0 is non-negotiable.

---

## Step 0 — Profile the inference path (MANDATORY, do first)

**What**: Add per-session timers around the three ONNX stages inside `LiveKitWakeWordDetector._predict` (or a one-off profiling script that calls `WakeWordModel` internals directly). Measure on the **actual Pi 4**, not this dev box.

**Why**: The split between front-end (sessions 1+2) and classifier (session 3) decides which options are worth doing. Without it, every later choice is a guess.

**What to measure** (median over ≥100 calls of 2 s white-ish noise + a real clip):
- `t_mel` — mel spectrogram session.
- `t_emb_total` — sum of the embedding-loop calls (and count of calls).
- `t_emb_per_call` — single embedding call.
- `t_classifier` — `jaapje.onnx` run.
- `t_total` — whole `predict()`.
- Peak RSS during the run.

**Trade-offs**: ~2 hours of Pi time; zero accuracy/complexity risk.

**Verification (testable)**:
- A script `scripts/profile_wakeword.py` (or a `--profile` flag on the benchmark harness) prints a table: `t_mel / t_emb_total / t_classifier / t_total` in ms, with per-call embedding count.
- The percentages sum to ~100% of `t_total` (sanity check the instrumentation).
- Results recorded in this doc's **Profile results** section below (fill in after running).

> **Decision rule after Step 0:**
>
> - If **front-end ≥ ~70%** of `t_total` → the bottleneck is recomputation. Do the A-group (no retrain) first; retrain options (B1/B2) are low-value.
> - If **classifier ≥ ~30%** → the attention head is costly. Still do A-group, **but also** run B1 (`medium`) and B2 (`dnn`) head-to-head on the real 10 clips.
> - If the split is roughly even → do the full A-group; B1/B2 become optional headroom.

### Profile results

**Measured on the actual target: Raspberry Pi 4 Model B Rev 1.1 (Cortex-A72, 4 cores, 4 GB), `onnxruntime 1.26.0`, CPU-only.** Tool: `scripts/profile_wakeword.py` (reuses the library's own `MelSpectrogramFrontend` / `SpeechEmbedding` with per-stage `perf_counter` timers; 200 timed calls + 10 warmup, medians).

| Metric | Speech clip (ms) | TV-noise clip (ms) | % of total |
| ------ | ---------------: | -----------------: | ---------: |
| t_mel (mel spectrogram) | 18.8 | 18.2 | ~6.7% |
| t_emb_total (embedding loop, 16 calls) | 256.3 | 254.3 | **~91.6%** |
| t_emb_per_call (one embedding) | 16.0 | 15.9 | — |
| t_classifier (`jaapje.onnx`) | 4.5 | 3.8 | **~1.5%** |
| **t_total (whole `predict()`)** | **279.9** | **277.3** | 100% |
| Cold 1st call (graph opt, discarded) | 313.8 | 273.2 | — |
| Peak RSS | 84.0 MB | 84.8 MB | — |
| Embedding calls per predict | 16 | 16 | — |

**Front-end share (mel + embedding) = 98.3%.**  →  **path chosen: Group A (no retrain). A2 is the decisive win.**

**Step 0 findings (revises the plan below):**

1. **The real steady-state cost is ~278 ms, not the spike's ~0.6 s.** The spike figure was almost certainly a cold-start and/or rough estimate: the cold first call here is ~274–314 ms (graph optimisation + weight load), and steady state is ~278 ms. The conclusion ("cannot keep up at 80 ms stride") still holds (need 3.5×), but the gap is half what the spike implied. The detector-path overhead (ring-buffer rotation, etc.) adds a little on top; budget for ~300 ms total in the live path.

2. **The embedding loop is the bottleneck: 91.6% of `predict()`.** Each of the 16 embedding-window runs costs ~16 ms (the Google speech CNN, ~330 K params). The trained classifier is **1.5% (≈4 ms)** — shrinking or quantizing it saves nothing material.

3. **A2 (front-end caching) is confirmed as the answer, and better than expected.** An 80 ms stride advances the 2 s window by 8 mel frames = exactly **1 new embedding window** (mel hop 160 samples = 10 ms; embedding stride 8 mel frames). So 15 of 16 embeddings are reused. **Projected A2 total ≈ 39 ms** (mel 18.8 + 1 embedding 16.0 + classifier 4.5) = **7× faster, real time at the 80 ms stride** — no stride widening even needed (though A3 still recommended for robustness). This projection is conservative: A2 would recompute mel only for the new ~1.8 K-sample slice (not the full 32 K), so mel could drop from 18.8 ms toward ~1 ms, pushing the true total toward ~22 ms.

4. **Batching embeddings is NOT the answer (answers the wrong question).** Stacking the 16 windows into one `session.run` saves only ~20 ms (256 → 237, 1.08×). The cost is the CNN compute itself (~234 ms for 16 windows), not Python-loop overhead. Caching (reuse 15/16) is what wins; batching is a minor stack-on-top, not a solution. This closes Open Question #3.

5. **A1 (INT8 classifier) is demoted to near-worthless.** Classifier is 4 ms; quantizing it saves <2 ms. Skip unless free during another export.

6. **B1 (`medium`) and B2 (`dnn`) retrains are REJECTED for latency.** They only touch the 4 ms classifier. They cannot move the 278 ms total. (B3 — more real-voice data — stays, as it is orthogonal accuracy work.)

7. **A4 (session tuning) is worth trying specifically on the embedding session.** It applies to the dominant cost. A 10–25% cut on the 254 ms embedding loop = 25–60 ms, meaningful on top of A2's headroom.

8. **A5 (energy gate) stays as a CPU/thermal optimisation, not a latency one.** With A2 at 38 ms, latency is already solved; A5 reduces average load on silent frames (the spike showed max noise score 0.07 across 248 frames — most inference is wasted).

9. **A2 can be numerically exact.** Earlier "not bit-identical" caveat is overstated: with a rolling mel buffer that keeps a 512-sample (one Conv kernel) lookback margin, incremental mel frames are identical to a full recompute, and reused embeddings are byte-identical. The parity test (±0.02) is still required to catch implementation bugs, but exact parity is achievable.

**Revised priority order:** A3 (primary: 320 ms stride + executor) → A4 (embedding-session tuning) → A5 (energy gate for average load) → A1 (skip). A2 invalidated (see Group A below). Retrain only B3 (accuracy, orthogonal). B1/B2 dropped.

> **Correction to the original Step 0 findings (items 3, 7, 8, 9 above).** Those
> were written before A2 was implemented. The first A2 attempt (caching on the
> **bundled** mel) failed: the mel's global `ReduceMax` normalization breaks
> shift-invariance on speech (recall 9→8). But that was then **fixed by pinning
> the mel max to a constant** (see A2 below), which restores shift-invariance
> and makes caching both valid and exact. Item 9 ("A2 can be numerically
> exact") is now **correct** — with the pinned mel, cached vs full-compute
> parity is 0.000000 on speech. The real binding cost is still the embedding
> CNN (~256 ms), and A2 (caching) reduces it to ~40 ms by reusing 15/16
> embeddings. Items 7 (A4) and 8 (A5) remain valid as additional headroom.

---

## Group A — Optimize the existing artifact (no retrain)

These preserve the validated **90% recall / 0 FP** model. Try these **before** any retrain.

> **A2 history (2026-06-21).** First attempt cached on the bundled mel and
> **failed** the acceptance test (recall 9/10 → 8/10). Root cause: the mel
> front-end ONNX (`melspectrogram.onnx`) ends with a global `ReduceMax`
> normalization (node `ReduceMax_24`, no `axes`) that breaks mel
> shift-invariance on speech — `mel_N[f] != mel_{N-1}[f+8]` whenever the
> window's loudest frame changes (i.e. at the wake-word onset). Reuse is
> invalid on the bundled mel.
>
> **Fix: pin the mel max to a constant.** Replacing the global `ReduceMax`
> node with a `Constant C` (above the loudest real frame) removes the
> content-dependent term and restores exact shift-invariance (verified: mel
> shift diff 0.0 on the speech clip that broke before). The existing
> classifier tolerates the modest level shift: recall **10/10** (up from 9/10),
> 0 FP. `scripts/patch_mel_pinned.py` generates the pinned mel; `C = 16.0`
> was calibrated from the 10 wake clips + noise (observed pre-ReduceMax max
> ranged −5.0 to 15.78).
>
> **Rejected alternatives explored during the investigation:**
> - **INT8-quantize the embedding front-end CNN**: slower (208 vs 94 ms, 0.45×)
>   AND inaccurate (embedding diff 11.0). Rejected.
> - **Batch 16 embeddings into one `session.run`**: only 1.06×. Rejected as a
>   solution (fine as a minor stack-on-top).
> - **Thermal throttling**: ruled out — cold (65 °C) = hot (80 °C) = ~270 ms.
>   The cost is fundamental embedding-CNN compute.

### A1 — INT8-quantize the classifier  (low value, optional)

**What**: Re-export with `uv run livekit-wakeword export configs/jaapje-wakeword.yaml --quantize` (see `export/onnx.py:61`). The classifier is only ~4 ms (1.5% of `predict()`), so this saves <2 ms. Do it only if free during another export; do **not** expect it to help latency meaningfully.

**Verification**:
- `jaapje.int8.onnx` exists; real-voice recall @0.4 **≥ 8/10**, FP **0**.

### A2 — Pin the mel max + cache the front-end  ⭐ primary real-time enabler (REVIVED)

**What**:
1. Generate the pinned mel front-end: `uv run python scripts/patch_mel_pinned.py` → `wakeword-training/melspectrogram.pinned.onnx` (replaces the global `ReduceMax` node with `Constant C=16.0`).
2. Use `CachedLiveKitWakeWordDetector` (`src/jaapje/wake_word.py`) with the pinned mel. It primes the embedding cache on the first predict (16 embeddings), then reuses 15 and computes only the 1 new embedding per 80 ms stride.

**Why**: The pinned mel restores the shift-invariance that caching requires (`mel_N[f] == mel_{N-1}[f+8]`), so 15 of 16 embeddings are reusable. This attacks the binding cost (the embedding CNN, ~92% of `predict()`).

**Trade-offs**:
- **Accuracy**: **improved** — recall 9/10 → 10/10, FP 0. The pinned-mel level shift is tolerated by the classifier because the real-voice score gap is wide (positives ~0.9, noise ~0.12). Cached vs full-compute parity is **exact** (drift 0.000000).
- **Robustness caveat**: `C` must exceed the loudest real frame. Calibrated to 16.0 from current recordings (max 15.78). A much louder real utterance could exceed it and silently re-introduce drift. Mitigations: (a) re-check `C` if louder recordings are added; (b) optionally retrain the classifier through the pinned front-end to remove the constraint (deferred — the free win works as-is).
- **Complexity**: moderate (~200 lines, the cached detector + patch script). No library fork — uses the library's own front-end classes with a swapped mel path.
- **Time**: done. ~1.5 days including the failed first attempt + the pin fix + TDD.

**Verification** (all PASS, `uv run python -m jaapje.test_wake_word_cached`):
- Parity: cached vs full-compute (same pinned mel) peak drift **0.000000** (tolerance 0.0005).
- Cache engages: priming = 16 embedding calls, steady state = 1.
- `reset()` clears the cache (re-primes to 16 after reset, no cross-clip leakage).
- Latency: cached median **~40 ms** vs full **~275 ms** (6–7× faster); **< 80 ms stride → real time**.
- Acceptance: real-voice recall **10/10 @0.4**, **0 FP** on 20 s TV noise.

### A3 — Offload inference to a background executor  (recommended alongside A5)

**What**: `wake_word.py:157` runs `predict()` synchronously on the audio thread. With A2+A4 bringing steady-state `predict()` to ~22 ms (well under the 80 ms stride), the synchronous path is real time in steady state. A3 becomes important for one specific case: **the re-prime stall**. After a period of silence where A5's energy gate has skipped inference (the cache is gone/stale), the first speech predict must re-prime all 16 embeddings — measured at **~135 ms**, which is ~1.7× the 80 ms stride and would briefly stall audio capture. Moving inference to a `ThreadPoolExecutor` worker absorbs that stall so the audio loop keeps flowing.

**Why**: Decouples capture from detection so neither the steady-state compute nor the periodic re-prime spike can block audio. ONNX `session.run` releases the GIL, so a single thread gives real parallelism for the math.

**Trade-offs**:
- **Accuracy**: none (stride stays 80 ms).
- **Complexity**: low–moderate. A queue, one worker, a "latest result" latch; callbacks fire on the worker thread.
- **Time**: 0.5 day.

> **Re-prime measurement (2026-06-21).** Steady-state cached predict (1 embedding + classifier + full mel): **~22 ms**. Prime (16 embeddings + classifier + full mel): **~135 ms** (loop) / **~134 ms** (batched into one `session.run` — batching does not help, the cost is CNN compute). The prime exceeds the 80 ms stride by ~55 ms. Without A3, a wake word arriving after a silent gap incurs a one-time ~1.7-stride stall before detection; with A3, the stall is absorbed off the audio thread.

#### Decision table A3a — executor type

| Choice | Pros | Cons |
| ------ | ---- | ---- |
| **`ThreadPoolExecutor` (1 worker)** | ONNX `session.run` releases the GIL → real parallelism for the math; simple; shares memory | Python-side prep (mel loop) still holds the GIL briefly |
| **`ProcessPoolExecutor` (1 worker)** | No GIL contention at all; true isolation | Serialization overhead per call (audio array copy); heavier startup; harder to share the loaded ONNX sessions |

**Recommendation**: **`ThreadPoolExecutor`** — the heavy work is inside ONNX (C++, GIL-free), so threads win here and avoid the copy cost.

#### Decision table A3b — stride

*With A2+A4, steady-state `predict()` is ~22 ms on the Pi 4, ~3.6× under the 80 ms stride. Stride widening is unnecessary; keep the default 1280 (80 ms) for lowest wake latency.*

| Stride | Inferences/s | Wake latency | Headroom vs ~22 ms (A2+A4) | Verdict |
| ------ | -----------: | -----------: | -------------------------: | ------ |
| **1280 (80 ms)** | 12.5 | ≤80 ms | ~3.6× | **Recommended default** |
| 2560 (160 ms) | 6.25 | ≤160 ms | ~7× | Only if sustained-speech CPU contention proves a problem |

**Verification**:
- Audio capture loop never blocks longer than the frame itself (add a watchdog timer that logs if `process()` queue-offer time > 20 ms).
- With the executor, the detector keeps up with real-time **feed** of a 60 s clip including a silent-then-speech transition (re-prime): no growing backlog; measured by a "frames processed vs frames fed" ratio = 1.0.
- Real-voice recall at threshold 0.4 **≥ 9/10**, FP **0**.

### A4 — ONNX session tuning  (worth doing — halves the cached predict)

**What**: The library creates ONNX sessions with default `SessionOptions` (`intra_op_num_threads=0` → ORT-managed, which defaults to all physical cores). On the Pi 4's small models this is **counterproductive**: per-op parallelization overhead (thread sync, L2 cache-line bouncing) exceeds the compute savings. Set `intra_op_num_threads = 2` on all three sessions (mel, embedding, classifier), `inter_op_num_threads = 1`, `graph_optimization_level = ORT_ENABLE_ALL`.

**Why — measured on the Pi 4 (per-session sweep, then full cached predict):**

Per-session latency (median, single call):

| Session | intra=1 | intra=2 | intra=4 (default) |
| ------- | ------: | ------: | ----------------: |
| mel (full 2 s window) | 15.3 ms | 9.0 ms | **6.2 ms** |
| embedding (1 window, steady-state) | 13.8 ms | 8.1 ms | **5.6 ms** |
| classifier (1,16,96) | 5.0 ms | 4.0 ms | **3.1 ms** |

Isolated, each session is fastest at 4 threads. **But** the full cached `predict()` (all three sessions back-to-back, sharing the 4 cores) tells the opposite story — contention dominates:

| mel / emb / clf threads | full cached predict (median) |
| ----------------------- | ---------------------------: |
| 4 / 4 / 4 (current default) | 74.3 ms (high variance: 35–116 ms) |
| 4 / 2 / 2 | 32.6 ms |
| **2 / 2 / 2** | **21.0 ms** (variance 21–43 ms) |
| 2 / 2 / 1 | 22.9 ms |
| 3 / 2 / 2 | 28.6 ms |

The sweet spot is **2/2/2**: ~21 ms median, roughly half the default's 74 ms, and far lower variance (critical for a real-time audio loop). Above 2 threads per session, three sessions competing for 4 cores cause scheduling jitter; the default's 35–116 ms range is exactly the spike-prone behavior a wake-word loop must avoid.

**Trade-offs**:
- **Accuracy**: none (scores bit-identical — thread count only affects scheduling, not math).
- **Complexity**: trivial — pass `SessionOptions` into the three `InferenceSession` calls in `CachedLiveKitWakeWordDetector._load`. ~10 lines.
- **Time**: <1 hour.

**Verification** (PASS, A4 implemented in `CachedLiveKitWakeWordDetector._load`):
- All three sessions built with `intra_op_num_threads=2`, `inter_op_num_threads=1`, `ORT_ENABLE_ALL`.
- Full cached `predict()` median **21.7 ms** (was ~40 ms pre-A4; 12.6× faster than the 273 ms full baseline).
- All 10 clip scores bit-identical to the default-session run (parity test drift 0.000000).
- Re-prime spike (16 embeddings after silence) is ~135 ms — **does NOT fit** within the 80 ms stride, so A3 is needed alongside A5 (see A3 re-prime measurement).

### A5 — Energy/VAD gate

**What**: Before calling `predict()`, compute the frame's RMS energy. If it is below an ambient-noise threshold (calibrated from the spike's noise recordings), skip inference entirely and return "no detection".

**Why**: The spike's own data shows max noise score 0.07 across 248 frames — most inference is wasted on silence/ambient. Skipping it cuts **average** CPU and thermal load substantially.

> **Honest caveat**: this does **not** reduce worst-case latency, because the wake word arrives *during* speech, exactly when the gate is open. It is a CPU/heat/battery win, not a latency win. It complements A2/A3; it does not replace them.

**Trade-offs**:
- **Accuracy**: a too-aggressive threshold could clip a quiet "Jaapje". Calibrate from the quietest real clip (the "intimate, nearby" persona prompt suggests quiet speech is possible). Use the spike's noise recordings to set the floor.
- **Complexity**: low (~30 lines). A short-term RMS over the 1280-sample frame.
- **Time**: 0.5 day including threshold calibration.

**Verification**:
- Over the 20 s TV/radio noise recording, the gate skips ≥ 60% of frames and **zero** skipped frame would have scored above 0.07 (i.e. no missed detections introduced).
- Over the 10 real clips, the gate **never** skips a frame containing the wake word (all 10 still detected at threshold 0.4).
- Average CPU% during a 60 s noise-only feed drops measurably vs A2+A3 alone (record both).

### A6 — Incremental mel computation  ⭐ biggest remaining win

**What**: Even with A2+A4, the cached `predict()` still recomputes the **full 2 s mel** every stride (9.1 ms of the ~22 ms). Yet only 8 new mel frames appear per 80 ms stride (mel hop = 160 samples = 10 ms). Maintain a rolling mel buffer and compute mel only over the new audio slice plus a 512-sample lookback margin (one Conv kernel width), appending the 8 new frames.

**Why this is valid now**: the mel Conv (`kernel=512, stride=160`) is shift-invariant given the 512-sample margin. The only thing that broke shift-invariance was the global `ReduceMax` — which the pin (A2) removed. So incremental mel is exact *because of the pin*. This was in the original A2 spec but dropped when the first cache attempt failed; the pin makes it viable again.

**Measured projection on the Pi 4:**
- Full 2 s mel: **9.1 ms**.
- Mel over the new slice only (512 margin + 1280 new ≈ 1792 samples): **~1 ms**.
- Steady-state cached predict: mel 9.1 → ~1 ms → total **~22 ms → ~14 ms** (a further ~35% on top of A2+A4).

**Trade-offs**:
- **Accuracy**: exact (shift-invariant post-pin). Requires the parity test (the existing ±0.0005 tolerance).
- **Complexity**: moderate. A rolling mel buffer with a 512-sample margin and frame-index bookkeeping to track which frames are fresh vs reused. ~80 lines. Must handle the buffer-wrap case carefully.
- **Time**: 0.5 day including parity validation.

> **Jargon note**: "lookback margin" = the mel Conv reads 512 audio samples to produce one output frame, so to compute the 8 new mel frames at the window's edge you must feed it the 512 samples *before* the new chunk too. That margin is reused data, not new.

**Verification**:
- Parity test passes (cached-with-incremental-mel vs full-compute, same pinned mel, drift ≤ 0.0005) on all 10 clips + noise.
- Steady-state `predict()` median **≤ 18 ms** on the Pi 4 (down from ~22 ms).
- Real-voice recall @0.4 **≥ 9/10**, FP **0**.

### A7 — CPU performance governor + core pinning  (OS hygiene)

**What**: Two cheap OS tweaks applied at boot/startup:
1. Set the CPU frequency governor to `performance` (pins all cores to max 1.5 GHz, removing `ondemand` ramp-up lag after idle): `echo performance | sudo tee /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor`.
2. Pin the inference worker thread to cores 2–3 (via `os.sched_setaffinity` or `taskset`), leaving cores 0–1 for audio capture + system, so the three ONNX sessions don't fight the audio loop for the same cores.

**Why**: The Pi 4's default `ondemand` governor adds ramp-up latency to the first predicts after idle (the energy gate's silent gaps). The L2 contention I measured during the A4 thread sweep is partly OS scheduler noise; pinning the inference thread away from the audio thread removes a class of jitter. Both are free (no accuracy impact, ~10 min each).

**Trade-offs**:
- **Accuracy**: none.
- **Complexity**: trivial — a few lines in a setup script (or `setup-pi.sh`).
- **Time**: ~1 hour total (including a before/after measurement).

**Verification**:
- `cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor` returns `performance`.
- A before/after measurement of cached `predict()` variance (max−min) shows a tighter tail with core pinning (record both).
- No change in any clip's score.

### A8 — Warmup predict at startup  (cold-start hygiene)

**What**: At detector init, feed 2 s of silence through `predict()` once (a throwaway call) before accepting real audio.

**Why**: The cold first `predict()` is ~274 ms (graph optimisation + weight load), measured in Step 0. In production, the very first audio frame after boot would hit this stall. A warmup call moves that cost to startup, so the first real audio sees steady-state ~22 ms.

**Trade-offs**:
- **Accuracy**: none.
- **Complexity**: trivial — one line in `_load()` or the constructor.
- **Time**: ~10 minutes.

**Verification**:
- The first real `process()` call after init completes in steady-state time (~22 ms, not ~274 ms). Measure with a one-shot timer.

---

## Group B — New training run (only if profiling/A-group says so)

Per the spike, retraining is ~22 h on a rented CUDA RTX 3090 (~$3.50). Do **not** retrain on Apple Silicon (MPS; spike §"Hardware reality").

### B1 — Retrain at `model_size: medium`

**What**: Change `configs/jaapje-wakeword.yaml` `model.model_size: large` → `medium`, retrain, export (optionally `--quantize`).

**Why**: `medium` is `(layer_dim=128, n_blocks=2)` vs `large` `(256, 3)` (`config.py:40-45`) — ~5.5× fewer classifier parameters. Only helps if the classifier is a meaningful share of `t_total` (Step 0 decides).

**Trade-offs**:
- **Accuracy**: **unknown and not transferable.** The spike's "large beat small/medium" finding was for *pre-trained* English models, never compared for a *custom Dutch* head. Could lose 1–5% recall; could *gain* if `large` overfit synthetic voices.
- **Complexity**: one YAML line + re-export.
- **Time/cost**: ~22 h + ~$3.50.

**Verification**:
- `jaapje-medium.onnx` produced and `t_classifier` recorded (compare to large).
- Real-voice benchmark on the 10 clips: recall @0.4 and FP reported. **Acceptance: recall ≥ 8/10 and FP 0** to consider it; prefer the variant with the best recall among {large, medium}.

### B2 — Switch `model_type` to `dnn` (or `rnn`)

**What**: Change `model.model_type: conv_attention` → `dnn` (Flatten→FCN, no attention) or `rnn` (LSTM). See `models/classifier.py:179-192`.

**Why**: `conv_attention` uses `nn.MultiheadAttention`, the worst-supported ONNX op on ARM CPU. A DNN head has no attention → potentially much faster classifier session. Only worth it if profiling shows the classifier is attention-bound.

**Trade-offs**:
- **Accuracy**: DNN/RNN are weaker architectures per LiveKit's own published numbers (conv-attention is the recommended head). Expect recall to drop from 90% toward 75–85%; the 0.03 hard-miss may worsen.
- **Complexity**: one YAML line; no code change.
- **Time/cost**: ~22 h + ~$3.50 per attempt (dnn and rnn are separate runs).

#### Decision table B1/B2 — which retrain (if any)

| Choice | Expected latency win | Expected accuracy | Cost | When to pick |
| ------ | -------------------: | ----------------- | ----: | ------------ |
| **No retrain (A-group only)** | depends on A2 | 90% (unchanged) | $0 | If Step 0 shows front-end ≥ ~70% |
| **B1 `medium`** | small–moderate | unknown (risk of small loss) | $3.50 | If classifier ≥ ~30% and you want a safe-ish shrink |
| **B2 `dnn`** | moderate–large (if attention-bound) | likely lower (75–85%) | $3.50 | Only if profiling shows attention is the classifier cost **and** B1 insufficient |
| **B2 `rnn`** | moderate | unknown; LSTM on ARM is OK | $3.50 | Secondary; try only if dnn disappoints |
| **B1 + B2 combined (`medium` + `dnn`)** | largest classifier cut | lowest accuracy risk-bound | $3.50 (one run) | Last-resort headroom if A-group + B1 still not real time |

**Verification (all retrain variants)**: same real-voice benchmark command; record recall @0.4, FP, and `t_total` in a comparison table alongside the `large` baseline.

### B3 — Collect more real-voice clips and fine-tune  (do regardless; orthogonal to latency)

**What**: Per the spike's strong recommendation, record 50–100 more "Jaapje" utterances from the user across sessions/distances/times of day, then **fine-tune** the existing `large` model on them (not train from scratch).

**Why**: Recall rests on 10 clips from one session with one hard miss (0.03) and a 0.45/0.93 bimodal cliff. More real data should raise recall toward 95–98% and widen the score gap, making the model more threshold-robust. **This does not change latency** — it raises the accuracy ceiling independently.

**Trade-offs**:
- **Accuracy**: expected 90% → 95–98%.
- **Complexity**: low code; the effort is **data collection** (the user is 92 and blind — schedule short, patient sessions).
- **Time**: data collection is human-dependent (days–weeks of sessions); fine-tune run ~2–4 h on the cloud box.

**Verification**:
- ≥ 50 new clips stored under `recordings/jaapje_*.wav` with metadata (session, distance, time of day).
- A fine-tuned `jaapje-ft.onnx` produced; real-voice benchmark on a **held-out** subset (clips not used in fine-tuning) shows recall @0.4 ≥ the current 90%, ideally ≥ 95%, FP 0.
- The bimodal cliff narrows: the lowest positive clip score rises above 0.45 (record new distribution).

### B4 — Reduce `steps` / `n_samples`  ❌ REJECTED

**What**: Cut `steps: 100000` or `n_samples: 25000` to save cloud time.

**Why rejected**: The spike shows the model **converged** at ~52–54% synthetic recall by step 75 k (`spike-7-findings.md:187`). Cutting saves ~$3.50 and **does nothing for latency** (model size unchanged). Only reconsider if you want a cheaper *smoke* retrain to validate a config change before the real run.

---

## Recommended sequence

```
Step 0  Profile on the Pi                         ✅ DONE  ~278 ms, embedding loop ~92%
A2 v1   Cache on bundled mel                      ❌ FAILED — mel global ReduceMax breaks shift-invariance (recall 9→8)
A2 v2   Pin mel max (C=16) + cache                ✅ DONE  ⭐ ~40 ms, recall 10/10, real-time at 80 ms stride
A4      Session tuning (intra_op=2)               ✅ DONE  → cached predict ~22 ms
INT8    Quantize embedding front-end              ❌ slower (0.45×) + inaccurate (diff 11)  [explored, rejected]
Batch   16 embeddings in one session.run          ❌ 1.06× only                                   [explored, rejected]
   │
   ├─ A6  Incremental mel (rolling mel buffer)              (0.5 d)   ⭐ mel 9 ms → ~1 ms; predict ~22 → ~14 ms
   ├─ A3  Executor offload (recommended alongside A5)       (0.5 d)   absorb the ~135 ms re-prime stall off the audio thread
   ├─ A5  Energy gate                                       (0.5 d)   skip silent frames -> avg CPU/thermal
   ├─ A7  CPU governor=performance + core pinning           (~1 h)    OS hygiene: remove ramp lag + jitter
   ├─ A8  Warmup predict at startup                         (~10 min) move the 274 ms cold start to init
   ├─ A1  INT8 classifier                                   (skip)    <2 ms saved
   │   → Benchmark: real-voice recall ≥9/10, FP 0; live feed keeps up at 80 ms stride incl. silent→speech re-prime
   │
   ├─ B1/B2 retrain for latency                    (rejected) only touch the ~4 ms classifier
   │
   └─ In parallel (start now, human-paced):
         B3 collect real-voice clips + fine-tune   (days–weeks)  accuracy, orthogonal to latency
```

**Total A-group effort**: ~2 days done (A2 + A4), ~1.5 days more for A6/A3/A5/A7/A8. ~$0. Preserves and **improves** the model (recall 90% → 100%).
**Outcome**: real-time on the Pi 4 at the **80 ms stride** (≤80 ms wake latency), cached predict **~22 ms now / ~14 ms with A6**, no retrain. A3 absorbs the re-prime stall (necessary alongside A5); A7/A8 are cheap OS/startup hygiene. **The original 80 ms-stride target is met on the Pi 4 with the existing front-end** — no Pi 5 or accelerator needed.

---

## Risk register

| Risk | Likelihood | Impact | Mitigation |
| ---- | ---------- | ------ | ---------- |
| Pinned `C` (16.0) exceeded by a louder real utterance → silent drift returns | Low–Medium | High | Re-check `C` when louder recordings are added (re-run `scripts/patch_mel_pinned.py` with a higher `--c`); the acceptance test catches a regression; optional retrain through the pinned front-end removes the constraint |
| Re-prime stall (~135 ms) after a silent gap briefly blocks audio | Medium | Medium | A3 executor offload absorbs it off the audio thread; without A3, accept a one-time ~55 ms backlog at utterance start (detection still lands) |
| A6 incremental mel has a buffer-wrap off-by-one → subtle drift | Medium | High | Parity test (±0.0005) on all 10 clips + noise catches it; unit-test the mel frame indexing and the wrap path |
| Energy gate clips a quiet wake word | Low–Medium | High | Calibrate from the quietest real clip; never skip on speech-energy frames |
| Fine-tuning (B3) overfits the user's single voice | Medium | Medium | Hold out clips for eval; mix in the existing synthetic negatives |
| A7 `performance` governor raises steady-state thermals | Low | Low | A5's energy gate lowers average load; monitor `vcgencmd measure_temp` |

---

## Open questions

**Resolved:**

1. ✅ ~~Is the 0.6 s figure warm or cold?~~ — Steady-state is **~278 ms** (cold burst at 65 °C = 270 ms, same as hot — **not** throttle-bound).
2. ✅ ~~ARM-optimized kernels?~~ — `onnxruntime 1.26.0`, CPU-only, 4 cores. No XNNPACK/GPU provider. A4 tunes thread count + graph optimisation on the stock provider.
3. ✅ ~~Is the embedding Python-loop overhead the cost?~~ — Batching gives only 1.06×. The cost is CNN compute.
4. ✅ ~~Can the front-end be cached (A2)?~~ — **Yes, with the pinned mel.** The bundled mel's global `ReduceMax` broke shift-invariance on speech; pinning the max to a constant `C=16.0` restores it (verified exact) and the existing classifier tolerates the level shift (recall 10/10).
5. ✅ ~~INT8 the embedding model?~~ — Slower (0.45×) and inaccurate (diff 11). Rejected.
6. ✅ ~~Is it thermal throttling?~~ — No. Cold (65 °C) and hot (80 °C) both measure ~270–278 ms.
7. ✅ ~~Does A4 shave the ~40 ms?~~ — Yes, to **~22 ms** (`intra_op=2` on all sessions). The default (all cores) is ~3.5× slower due to inter-session core contention.
8. ✅ ~~Does the re-prime fit in-stride?~~ — **No.** Prime (16 embeddings) is ~135 ms, ~1.7× the 80 ms stride. A3 is therefore needed alongside A5 (which creates the silent gaps that trigger re-prime).

**Still open (for A6/A3/A5/A7 + future):**

9. Does the XVF3800 mic already do any gating/AEC that A5 could lean on?
10. After A3+A5+A6, re-profile through the **full detector path** (ring buffer + executor + callbacks + gate) to confirm no backlog at the 80 ms stride under a silent→speech→silent→speech pattern (exercises the re-prime).
11. How much does A7 (governor + core pinning) tighten the predict variance tail? Measure before/after.
12. Should the pinned mel + classifier eventually be retrained together to remove the `C` robustness constraint? Defer unless louder recordings or new users appear.

---

## Reproduction commands (from the spike)

Real-voice benchmark on the Pi (keep runs small):

```bash
uv run python -m jaapje.test_wake_word benchmark \
  --detector livekit \
  --model wakeword-training/jaapje.onnx \
  --reference-dir recordings \
  --snr inf 10 --reps 1 --noise-categories tv
```

Swap `--model` to `jaapje.int8.onnx` / `jaapje-medium.onnx` / `jaapje-ft.onnx` for the variants above.
