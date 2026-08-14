# Spike #22 — AEC Barge-in: Execution Plan

**Created**: 2026-08-02
**Context**: Spike #22 in [spike-execution-plan.md](spike-execution-plan.md); hardware
facts in [xvf3800-notes.md](xvf3800-notes.md)
**Status**: 2026-08-06 — **hardware AEC works** (C2 and C5 pass). Phase A is
partial: only A1 was built. Phase C was not needed. **Phase E is built and
wired in** (`BargeInPolicy`, §8 E1/E2/E4). Eight live C1 measurements — rung 1
FULL (§0.1), rung 2 BLANKED at 1500ms (§0.2), FULL with Gemini's own VAD
sensitivity tuned down (§0.3), that same VAD-tuned FULL with the
XVF3800's `PP_DTSENSITIVE` near-end speech detector (§0.5), `PP_ATTNS_MODE`
(§0.7), or `PP_FMIN_SPEINDEX=3000` (§0.8), FULL with the new streaming
software-AEC second stage in isolation, no firmware knob (§0.9), and that
same software AEC with a 4x longer echo tail (§0.10) — **all fail C1** (§0.8
markedly worse than baseline, not just insufficient): each of the two
firmware knobs in §0.5/§0.7 reduces the false-self-interrupt rate somewhat
but none reaches zero, `PP_FMIN_SPEINDEX=3000` roughly doubled or tripled it
instead, streaming software AEC at the default filter length (§0.9) produced
the fewest *confirmed* false interrupts of any configuration this session (2,
plus 2 unconfirmed) but still nonzero, and lengthening the filter (§0.10)
made it worse again (5/5 confirmed false) rather than better. **Rung 4
(TURN_GATED) ships**, unchanged from today's behaviour; barge-in remains
unavailable. C3 remains unmeasured (moot while no rung passes C1). **This
remains an open investigation — no rung tried so far ships barge-in, and
untried levers remain (§0.3, combining §0.9 with a firmware knob, a
`filter_length` below the 2048 default, the residual-echo-suppression
preprocessor pairing §0.10 notes the vendored speexdsp binding doesn't
expose, and disabling Gemini's own VAD in favour of manually-signalled
activity — §0.12, not yet attempted). An amplitude-based mic noise gate
(§0.11) was tried and **ruled out** on real measured data (2026-08-06):
AEC residual of Jaapje's actual voice and real user speech at ~2-2.5m have
near-indistinguishable frame-level amplitude distributions, so no static
threshold separates them.**

## 0. Results (2026-08-05)

**Root cause: `I2S_DAC_DSP_ENABLE` was set to `1`, which starves the echo
canceller of its reference.** On this board `1` means "take the far-end
reference from I2S", and nothing feeds I2S here — so the AEC was cancelling
against digital silence. The abandoned 2026-08-03 session set it to `1` and
saved it to flash, which is why every later attempt failed. Setting it to `0`
routes the USB playback stream to the reference path.

| Measurement | Before | After |
|---|---|---|
| Reference at the SHF cores (mux cat 12) | −120.00 dBFS (digital silence) | −9.20 dBFS |
| Echo margin over noise floor, 30 s playback | +15.40 dB | **−0.23 dB** |
| §2 C2 (≤ 6 dB) | fail | **pass** |
| §2 C5 (survives USB re-plug) | — | **pass** |

Residual echo now sits *at* the room noise floor, with audible output confirmed
by ear (so this is genuine cancellation, not the muted-speaker artefact of §6
C3). No hardware change was needed — the speaker stays on JST.

**What this changes in the plan below:**

- §3.1's "`SAVE_CONFIGURATION` did not persist" is **withdrawn** — parameters
  do persist to flash; that observation was confounded by a firmware re-flash.
  §7 takes branch **D2b**, not D2a.
- §5 B4's JST hypothesis is **not** what was wrong. §12's "JST bypasses the DSP
  reference path" risk did not materialise.
- §6 Phase C was **not needed** to reach C2. `AUDIO_MGR_SYS_DELAY` is untouched
  at its default of 12.
- The lost tuning script of §3.1 was recovered from the Pi's shell history —
  it was Seeed's own `xvf_host.py`, not an `xvf3800_init.py`. The leftover
  `PP_AGCGAIN 10`, `PP_AGCMAXGAIN 10` and `AEC_ASROUTGAIN 5` it wrote are still
  in flash and are **untuned relative to a working reference path** — the first
  thing Phase C should look at.
- The ALSA card-index fragility noted below (at the time of writing) is now
  **fixed**: `setup-pi.sh` (`find_xvf3800_card`), `audio.py`
  (`find_device_index`/`AudioHAL.find_device`), and `__main__.py`'s
  `--input-device`/`--output-device` all resolve the XVF3800 by name now, not
  a hardcoded index.

**Still open — read this before assuming the spike is finished:**

- **C1 has been measured, for eight configurations, and failed all eight
  (§0.1-§0.3, §0.5, §0.7, §0.8, §0.9, §0.10) — it is not "unmeasured."** Rung
  1 (FULL), rung 2 (BLANKED at 1500ms), FULL with Gemini's own VAD
  sensitivity tuned down, that same VAD-tuned FULL with `PP_DTSENSITIVE`'s
  near-end speech detector, `PP_ATTNS_MODE`, or `PP_FMIN_SPEINDEX=3000`, and
  FULL with the streaming software-AEC second stage at two different
  `filter_length` values (no firmware knob) were each tested live with
  Robert in the room and each produced false self-interrupts confirmed
  against real transcripts (§0.8 markedly more of them, not fewer; §0.9
  fewer *confirmed* false interrupts than any prior configuration, but still
  nonzero; §0.10 — a 4x longer filter — markedly more again, the opposite of
  the predicted direction) — real, hardware-measured data, not a theoretical
  gap. C1 is the gate (§2): hardware AEC working is necessary but not
  sufficient to ship barge-in. **C3 remains genuinely unmeasured**, moot
  until some configuration passes C1. This is not a closed investigation —
  untried levers remain open: §0.3's candidate list, combining §0.9's
  software AEC with a firmware knob (not yet tried together), a
  `filter_length` below the 2048 default, the residual-echo-suppression
  preprocessor pairing §0.10 flags as unexposed by the vendored speexdsp
  binding, and the rest of the firmware-knob space (`PP_DTSENSITIVE=11..15`,
  other `PP_FMIN_SPEINDEX` values, especially below the `1300` baseline —
  see `xvf_host --list-commands`; §0.5/§0.7/§0.8 each tried one value in
  isolation, never combined). An amplitude-based mic noise gate (§0.11) was
  tried and ruled out with real measured data — no static threshold
  separates AEC residual of Jaapje's actual voice from real user speech.
  Still untried: disabling Gemini's own VAD entirely in favour of
  manually-signalled activity (§0.12) — a mechanism-level change, not
  another tuning knob.
- **Phase A is still partial as a *harness*, though A2's measurement now has
  real data.** §4 promised three repeatable commands; only A1 (`echo-floor`)
  exists as a script, plus the B3/B4 probes and now `software-aec`. A2
  (false-interrupt counting) was run live eight times against Phase E's
  rungs (§0.1-§0.3, §0.5, §0.7, §0.8, §0.9, §0.10) rather than as a scripted, repeatable command — a real
  gap in *tooling*, but it no longer means C1 is unmeasured. A3 (barge-in
  success rate, C3) is still genuinely untouched.
- **C4 untested.** Only the USB re-plug (C5) was verified. A cold boot was
  never run, and §7 D1 explicitly warns these are different events.
- **No startup verification.** §7 D2b asks to "verify at startup and log
  loudly if the config didn't take". Nothing in `src/jaapje/` reads DSP config;
  `setup-pi.sh` applies it at provisioning time only.
- **The AGC leftovers are still in flash and untuned.** `PP_AGCGAIN 10`,
  `PP_AGCMAXGAIN 10`, `AEC_ASROUTGAIN 5` were live during the passing
  measurement, so `configs/xvf3800-aec.txt` pins them to keep the file
  reproducing the state that was actually verified — not because they are
  known good. Re-measuring with Seeed's defaults restored is Phase C's first
  job.
- **A1 does not use TTS.** §4 asks for "representative TTS"; the probe defaults
  to `recordings/noise/noise_tv_01.wav` because no offline TTS exists in this
  repo. Pass `--source` to use something closer to Jaapje's actual voice.

### 0.1 Phase E, C1 measurement — rung 1 (FULL) fails (2026-08-05)

`BargeInPolicy` (§8 E1/E2/E4) is built, unit-tested, and wired into
`AudioHAL._start_full_duplex` and `agent.py`, replacing the raw
`not is_playing() and not model_speaking` gate. `AudioHAL` defaults to the
`TURN_GATED` rung (today's exact behaviour) unless a caller explicitly opts
into another rung, so this change alone did not alter production behaviour.
`__main__.py` gained `--barge-in-rung` and `--blanking-window-ms` to select a
rung for measurement.

**A2, run live with Robert in the room, `--barge-in-rung full`:** a ~3.5
minute session produced **9 false self-interrupts** in two rapid clusters (4
in 12s, 5 in 10s), each starting immediately after Jaapje began speaking. The
`sc.interrupted` events line up with ASR transcriptions of incoherent
multi-language fragments — "scheiße fand.", "précise", "是 啊 。", "des
achats", "Zucker", "200" — which Robert confirmed he never said. Two genuine,
coherent Dutch utterances during the same session were *not* followed by an
interrupt. This is Jaapje's own residual echo being hallucinated by Gemini's
ASR into false "user spoke" events — §12's flagged risk ("AEC works but
Gemini's VAD still false-triggers on residual") materialising in practice.

**Conclusion: rung 1 (FULL) fails C1 decisively — do not ship it.** 9
failures in 3.5 minutes settles C1 for this rung; the full 30-minute protocol
wasn't needed to reach that conclusion. The failures cluster right after each
restart of Jaapje's speech, which is exactly what §8 E2's blanking window
targets — so **rung 2 (BLANKED) is the next measurement**, not a rerun of
rung 1 with more data. The fragments quoted above are the complete set of
anomalous transcriptions from that run — there were no others.

### 0.2 Phase E, C1 measurement — rung 2 (BLANKED, 1500ms) also fails (2026-08-05)

Re-tested with `--barge-in-rung blanked --blanking-window-ms 1500` — a
window far more generous than §8 E2's original 150-250ms suggestion, on
Robert's instinct that usability wouldn't suffer much even at that length.
**5 false interrupts in ~7 minutes**, again paired with incoherent
transcriptions Robert confirmed he never said ("Marco", "Sí, hombre", "Is it
bad?", "E come lei?", "khana tika"). One fired **53 seconds** into playback —
long past any plausible blanking window — which falsifies the "it's only an
onset problem" hypothesis: residual-echo false triggers happen throughout
sustained playback, not just at burst restarts, so **no blanking-window
duration fixes this on its own.**

One of the false triggers had a real, user-visible consequence: it fed a
hallucinated fragment to Gemini as if it were genuine speech, and the model
answered a question that was never asked ("hoe laat het was" / what time it
was). Robert had to explicitly correct it ("Ik vroeg niet hoe laat het
was..."). This is not just a log curiosity — a shipped rung 1 or 2 would
visibly malfunction for the user, which is exactly what C1 exists to catch
before shipping.

**New root-cause framing, refining §12's flagged risk:** measured by RMS
energy (§4's A1 metric), the residual sits at/below the noise floor (−0.23
to +1.35 dB margin — see §0). But the residual is not generic noise; it is
Jaapje's own speech, attenuated and acoustically smeared, so it retains
genuine speech-shaped spectral structure. A neural VAD/ASR is built to
detect exactly that structure regardless of level — so "cancelled to the
noise floor" (a level metric) does not imply "invisible to a speech
classifier" (a structural one). **A1's RMS-based measurement cannot predict
C1** — they are measuring different things. This also means a simple
amplitude-based noise gate cannot help (see §0.3): there is no amplitude gap
between the residual and genuine quiet/distant speech to threshold on.

### 0.3 An untried lever found outside the AEC/DSP scope — Gemini's own VAD tuning

`google-genai`'s `RealtimeInputConfig.automatic_activity_detection` exposes
`start_of_speech_sensitivity` (`LOW`/`HIGH`) and `prefix_padding_ms` (how
long speech-like audio must persist before Gemini commits to "user started
speaking"). Neither this plan nor xvf3800-notes.md considered this, since
it's server-side VAD tuning on the Gemini Live session, not an AEC/DSP
parameter — but it directly targets the actual failure mechanism: false
triggers are short-lived echo artifacts, and real speech persists longer.
This is a **duration-based gate**, which works here where an amplitude gate
does not (§0.2).

Wired into `agent.py`'s `LiveConnectConfig` (`JaapjeAgent.vad_start_sensitivity`
/ `vad_prefix_padding_ms`, exposed via `--vad-start-sensitivity` /
`--vad-prefix-padding-ms`), defaulting to `LOW` / `400`. Tested with
`--barge-in-rung full --vad-start-sensitivity low --vad-prefix-padding-ms
400`: **5 false interrupts in ~3 minutes** — a lower rate than the untuned
FULL baseline (9 in ~3.5 min) but, again tightly clustered with incoherent
multi-language transcriptions, still clearly nonzero. **VAD tuning alone
does not pass C1 either.**

**Conclusion after three measurements (FULL, BLANKED 1500ms, FULL+VAD-tuned):
none pass C1.** Each mitigation reduces the false-interrupt rate but none
eliminates it, and the mechanism (structured speech-shaped residual fooling
a speech classifier, at any point during sustained playback) is not fixed by
any single lever tried so far. **Rung 4 (TURN_GATED) ships** — it is
already `AudioHAL`'s default, so this requires no further code change.
Candidates for a future session, not attempted today: combining VAD tuning
with a blanking window (they target different parts of the problem —
duration-gating in general vs. specifically the onset transient); Phase C's
still-untuned AGC/ASR-gain leftovers (`PP_AGCGAIN`/`PP_AGCMAXGAIN`/
`AEC_ASROUTGAIN`, flagged in §0 and configs/xvf3800-aec.txt as unvetted,
which directly affect the residual's absolute level reaching Gemini); rung 3
(wake-word-only barge-in), which needs `wake_word.py` wired into the live
audio callback first — a separate spike, not a Phase E task.

### 0.4 Diagnosing the offline software-AEC probe's near-null result (2026-08-05)

The two `software-aec` measurements above (+0.03 dB, +0.08 dB) were flagged as
inconclusive, not negative — the working hypothesis was capture-loop timing
jitter in `_play_and_capture_both`'s blocking `write()`-then-`read()` loop,
not a dead algorithm. This was run down with the `diagnosing-bugs` loop:
five ranked, falsifiable predictions, tested against both synthetic data and
a fresh real hardware capture.

- **H3 (the speexdsp integration itself is broken, regardless of alignment):
  falsified.** `apply_software_aec` fed a synthetic near/far pair through a
  real `EchoCanceller` — clean fixed 20 ms delay, a residual at the actual
  measured margin (~-33 dB relative to the source) — cancelled **+9.45 dB**.
  The wrapper and framing logic work.
- **H4 (the residual is too far below the noise floor for any linear filter
  to exploit): weakened, not the main driver.** Synthetic tests at this
  plan's actual documented echo margin (~0 dB SNR against the silent-room
  floor, matching §0's -0.23 to +1.35 dB figures) still achieved **+2.48 dB**
  under a perfectly known fixed delay — an order of magnitude more than the
  +0.03/+0.08 dB measured. Low SNR alone doesn't explain a near-total
  absence of improvement.
- **H1 (write/read timing jitter defeats the adaptive filter): supported,
  mechanism only partly pinned down.** A synthetic chunk-quantised
  random-walk delay (desyncing near/far at the probe's 1024-sample/64 ms
  iteration granularity, simulating a dropped or duplicated read) reproduced
  the observed magnitude closely: 5% of chunks desyncing dropped the
  achievable +9 dB to +1.16 dB; 15% dropped it to +0.31 dB — squarely in the
  observed range.
- A fresh real capture, instrumented with `stream.read(...,
  exception_on_overflow=True)` (catching overruns instead of silently
  swallowing them, the probe's normal `exception_on_overflow=False`), found
  **zero** overflow exceptions across 235 iterations, with iteration timing
  within 3.7 ms of the expected 64 ms budget every time. This rules out
  input-buffer-overflow-driven frame drops specifically as the mechanism.
- But re-running `apply_software_aec` on that same real capture at every
  fixed candidate lag from 0-500 ms found none that recovers meaningful
  cancellation (best +0.14 dB) — the real capture reproduced the null result
  directly (+0.03 dB at lag 0, matching the number already on record above).
  Windowed envelope cross-correlation between the real near/far shows a
  weakly-correlated (r ≈ 0.2-0.4), wildly varying best-lag per 1-second
  segment (-480 to +500 ms); integrated over the full 15 s capture, the
  correlation collapses to noise level (best |r| ≈ 0.07, no dominant peak at
  all). That is the signature of a genuinely time-varying — not fixed, not
  simply-offset — near/far correspondence, consistent with H1's mechanism
  class even though the specific input-overflow cause is ruled out. The
  likely remaining candidate is output-side buffering (PortAudio/ALSA
  ring-buffer depth drifting independently of the read loop) rather than
  input-side drops — not confirmed.

**Conclusion: the null result is best explained as a probe-methodology
artifact — near/far alignment genuinely drifts within this offline blocking
capture loop — not evidence that software AEC can't help, and not a bug in
`apply_software_aec` or the vendored speexdsp integration (both validated
working here; this session's software-AEC infrastructure is sound and stays
committed). This does not mean software AEC works** — only that this probe cannot
currently tell us either way. The handoff's suggested next step — prototype
against the real `stream_callback` path (hardware-clocked per invocation,
not blocking write-then-read) — remains the right way to get a trustworthy
measurement, and was not attempted this session.

### 0.5 Phase E, C1 re-measurement — `PP_DTSENSITIVE`'s near-end speech detector tried, still fails C1 (2026-08-05)

`xvf_host`'s firmware description for `PP_DTSENSITIVE` (baseline `0`;
`docs/xvf3800-commands.txt`): "Tradeoff between echo suppression and
doubletalk performance... When the value has 2 digits, for robustness an
extra near-end speech detector is used." Valid range `[0..5, 10..15]`. This
is the most directly on-point untried lever for this spike's actual failure
mode — distinguishing real near-end speech from a speech-shaped echo
residual — and cheap to try: one live parameter, no code, no
`SAVE_CONFIGURATION` (so nothing persists across a power cycle).

Set live to `10` (same base sensitivity as the `0` baseline, detector newly
enabled). Sanity-checked first with `task aec-probe -- echo-floor` — echo
margin 0.86 dB, `CANCELLING`, consistent with §0's established -0.23 to
+1.35 dB range, so nothing broke.

**Re-ran §0.3's exact configuration** (`--barge-in-rung full`, VAD
`LOW`/`400ms` — now `__main__.py`'s default) **with `PP_DTSENSITIVE=10` as
the only change**, live with Robert in the room, for ~3:44 (shorter than
§0.1-§0.3's runs — a smaller sample). 10 `sc.interrupted` ("Onderbroken")
events total. Cross-checked against Robert: at least 3 were paired with an
ASR transcription he confirmed he never said ("您是哪位?", "D'après ce
que", and "boxers" — the last apparently an echo of Jaapje's own word
mid-sentence, firing while Jaapje was itself saying "...de 'Boksers'
waren..."). Three further transcriptions in the same run were also
confirmed not his ("예전엔", "¿Dónde", "¿Y tú qué?") but without an
`Onderbroken` event unambiguously paired to them in this capture window —
plausibly the same phenomenon, not confirmed as such. The remaining
interrupts paired with long, coherent Dutch questions and read as genuine
barge-ins (Robert legitimately cutting Jaapje off to ask something new),
which is correct, wanted behaviour, not a C1 failure.

**Conclusion: `PP_DTSENSITIVE=10` does not clear C1** — the same
foreign-fragment false-trigger signature from §0.1-§0.3 still occurs. At
least 3 confirmed false self-interrupts in ~3:44 is a lower *rate* than
every rung tried so far (§0.1: 9/3.5min, §0.2: 5/~7min, §0.3: 5/~3min), but
this sample is smaller and noisier (a live conversation mixed with real
barge-ins, not an isolated silent-room test), so read "lower rate" as
suggestive, not decisive — a longer, cleaner run would sharpen this.
Reverted live to `0` (the documented baseline) after the test; nothing was
saved to flash, so this doesn't persist across a power cycle either way.
`PP_DTSENSITIVE=11..15` (more doubletalk-favoring, same detector), and the
other two untried knobs (`PP_ATTNS_MODE`, `PP_FMIN_SPEINDEX`), were not
tried this session.

### 0.6 Precise onset-timing re-measurement — false triggers cluster at burst
start, but not exclusively, and onset timing alone doesn't separate them from
real barge-ins (2026-08-05)

Robert's live impression during §0.5 was that the hiccups clustered right at
the start of Jaapje's answers. §0.5 itself has no timing instrumentation to
check this, so `AudioHAL.seconds_since_playback_start()` (a new public
accessor over the existing `_playback_state()`) and a one-line change to
`agent.py`'s `sc.interrupted` handler were added to log elapsed burst time on
every interrupt — `task check` stays green, no new test seam existed for
`agent.py`'s free functions (none of them have pytest coverage yet) so this
wasn't TDD'd, just a small, low-risk logging addition.

Re-ran §0.5's exact configuration (`--barge-in-rung full`, VAD default,
`PP_DTSENSITIVE=10`) live with Robert for ~3:30. **14 `Onderbroken` events.**
Robert reviewed all 14 against their neighbouring ASR transcriptions and
confirmed: **3 were his own genuine barge-ins** (#1, #2, #10 — all,
notably, also under 1 second into their burst), **10 were not his** (false
triggers), and **1 was ambiguous, leaning not-his** (#12).

Of the 10 confirmed-false triggers: **7 (70%) fired under 1 second into the
playback burst**; **3 (30%) fired well into sustained playback** (10.21s,
16.51s, and 10.45s in — the same three events that looked like "later,
maybe-real" outliers before Robert's correction). So onset-clustering is
real and is the dominant pattern, but — matching §0.2's original finding —
it is not the *whole* story; a nonzero share of false triggers still occur
deep into a sustained burst, not just at the transient onset.

**More importantly: onset timing alone does not distinguish false triggers
from Robert's own real barge-ins.** All three of his confirmed genuine
interruptions were themselves under 1 second into the burst (0.35s, 0.59s,
0.49s) — indistinguishable, by this signal alone, from 7 of the 10 false
ones. **This means a short blanking window would suppress some of Robert's
real, wanted interruptions along with the false ones it catches** — not a
free win, a tradeoff, and one that still leaves ~30% of false triggers
untouched (the 10+ second ones). This sharpens, rather than reverses, §0.3's
"combining VAD tuning with a blanking window" candidate below: worth trying,
but do not expect it to clear C1 on its own, and expect some cost to
legitimate barge-in responsiveness.

### 0.7 Phase E, C1 re-measurement — `PP_ATTNS_MODE` tried, still fails C1 (2026-08-05)

`PP_ATTNS_MODE` (baseline `0`; `docs/xvf3800-commands.txt`): "Additional
reduction of AGC gain during non-speech." Valid range `0,1` (off, on).
Tried in isolation — `PP_DTSENSITIVE` reverted to its baseline `0` first,
one change at a time.

Sanity-checked with `task aec-probe -- echo-floor` first — echo margin 0.98
dB, `CANCELLING`, consistent with baseline; nothing broke.

Re-ran the same live configuration as §0.5/§0.6 (`--barge-in-rung full`, VAD
default) with `PP_ATTNS_MODE=1` as the only change, live with Robert. First
attempt produced no usable data — the session connected fine but no real
conversation happened in the 4-minute window, so it was discarded rather
than misread as "zero false interrupts" (the exact muted-speaker-looks-like-
success trap §6/§12 warn about). Second attempt, ~3:48: **11 `Onderbroken`
events.** Robert confirmed **5 as his own genuine barge-ins** (#1, #4, #5,
#6, #9) and **6 as not his**.

**Onset timing (§0.6's instrumentation): all 6 confirmed-false triggers
fired under 1 second into their burst** (0.43-0.66s) — 100% onset-clustered
this run, tighter than §0.6's 70%. Notably, event #6 (39.80s into a burst)
was confirmed *real* despite its ASR transcription ("¿Qué?") looking exactly
like the foreign-fragment pattern seen on false triggers elsewhere — a
reminder that a garbled or foreign-looking transcription is not itself
proof of a false trigger; ASR mangles real speech too, especially over
residual echo. Robert's confirmation, not the transcription's apparent
language, is the only reliable signal — treat any future "this looks
foreign so it must be false" shortcut as unverified until confirmed.

**Conclusion: `PP_ATTNS_MODE=1` does not clear C1**, but 6 confirmed false
interrupts in ~3:48 is a lower raw count than every other configuration
tried this session except §0.2's BLANKED rung (9/3.5min for §0.1, 5/~3min
for §0.3, 10/~3:30 for §0.5/§0.6; §0.2's 5/~7min is a much longer, lower-
rate sample). As with §0.5, this comparison across differently-timed live
conversations is noisy — read as suggestive, not decisive. Reverted live to
`0` after the test; nothing saved to flash. `PP_FMIN_SPEINDEX` remains
untried.

### 0.8 Phase E, C1 re-measurement — `PP_FMIN_SPEINDEX=3000` tried, makes C1
markedly worse (2026-08-05)

`PP_FMIN_SPEINDEX` (baseline `1300`; `docs/xvf3800-commands.txt`): "In case
of double talk, frequencies below SPEINDEX are more suppressed than
frequencies above SPEINDEX... needs to be tuned for a specific device." No
prior baseline for this board. Tried in isolation (`PP_DTSENSITIVE` and
`PP_ATTNS_MODE` both at their baseline `0`). Chose `3000` (more than double
the default) to bias toward suppressing a wider frequency range, matching
§1.1's "if unsure, don't interrupt" asymmetry — an exploratory first probe,
not a swept-and-optimised value; the firmware docs' own "needs to be tuned"
warning means one trial cannot characterise this knob the way a binary
switch like `PP_ATTNS_MODE` can.

Sanity-checked with `task aec-probe -- echo-floor` first — echo margin 0.60
dB, `CANCELLING`, consistent with baseline; nothing broke. Two live attempts
produced no usable data (empty sessions, same as seen with `PP_ATTNS_MODE`
in §0.7) before a real conversation happened — after the second empty
attempt, Robert asked for an audible chime through the XVF3800, and explicit
confirmation before starting, ahead of every subsequent live session (now
standard practice for anyone picking this up). Building that chime also
surfaced a real bug, since fixed: `AudioHAL.record()`/`play()` never passed
`input_device_index`/`output_device_index` to PyAudio, so
`set_input_device()`/`set_output_device()` silently had no effect on those
two methods — only the streaming paths (`_ensure_output_stream`,
`_start_full_duplex`) respected device selection.

Third attempt, ~3:48 (matching §0.7's duration almost exactly): **24
`Onderbroken` events** — markedly more than any other configuration tried
this session (11-14 for the others). Robert confirmed **4 as his own
genuine barge-ins** (out of 24) and **20 as not his**. Of the 20
confirmed-false: 19 fired under 1 second into the burst, 1 fired at 4.30s —
again onset-clustered, and again indistinguishable from real barge-ins by
timing alone (3 of his 4 genuine interruptions were also under 1 second).

**Conclusion: `PP_FMIN_SPEINDEX=3000` does not clear C1 and is a clear
regression** — roughly 2-3x the false-interrupt rate of every other
configuration tried this session, in a comparable time window. Reverted
live to `1300` (the documented baseline) immediately after the test;
nothing saved to flash. This doesn't rule out `PP_FMIN_SPEINDEX` as a lever
entirely — the firmware's own guidance is that it needs per-device tuning,
and `3000` was one untested guess in a `[0..7999]` range, tried in the
direction §1.1's bias suggested rather than the direction that turned out
to help. A value *below* `1300`, or values much closer to the default,
remain untried; on this session's evidence, this knob is not obviously a
promising direction relative to `PP_ATTNS_MODE`.

### 0.9 Phase E, C1 measurement — streaming software AEC in isolation, still fails C1 but fewest confirmed false interrupts this session (2026-08-05)

A later session (`/implement` on the handoff from the session that produced
§0.1-§0.8) built `StreamingEchoCanceller` (`src/jaapje/aec.py`) — a
persistent `speexdsp.EchoCanceller` wrapper that buffers arbitrary-sized
PyAudio-callback chunks up to `frame_size`, unlike `apply_software_aec`
(§0.4) which needs a whole pre-recorded buffer at once — and wired it into
`AudioHAL._start_full_duplex`'s callback: the far reference is the exact
mono chunk about to be written to the speaker that callback, before
`mono_to_stereo`; near is channel 1 of `in_data`; the cleaned result
replaces the raw signal forwarded to Gemini. Gated behind a new
`--software-aec` flag, default off. `frame_size=256`/`filter_length=2048`,
matching `scripts/aec_probe.py`'s software-aec defaults. All three firmware
knobs were at baseline (`PP_DTSENSITIVE=0`, `PP_ATTNS_MODE=0`,
`PP_FMIN_SPEINDEX=1300`) — tested `--barge-in-rung full --software-aec`
alone, per the handoff's "measure alone first, one variable at a time"
plan, deliberately not combined with `PP_ATTNS_MODE` (tonight's best knob)
yet.

Chime-and-confirm protocol followed
([[alert-before-live-audio-tests]]/`alert-before-live-audio-tests.md`).
Session ran ~4:07 total (mic stream start to shutdown); active conversation
~2:34 (first transcript to last).

**6 `Onderbroken` events fired.** Rather than infer from transcript content
alone, each was put to Robert individually for confirmation
([[require-independent-confirmation-for-ambiguous-measurements]]):

| # | Time in burst | Nearby transcript | Robert's confirmation |
|---|---|---|---|
| 1 | 0.43s | "Oh, jaapje, kun je me horen?" (his opening greeting) | **confirmed false** — "No it hadn't said anything" |
| 2 | 0.41s | "Ja, ich" | unconfirmed — "dont know" |
| 3 | 0.51s | "Zeg toch, ik wil de hele lijst..." | **confirmed genuine** — "was me" |
| 4 | 12.03s | none nearby | unconfirmed — "dont know" |
| 5 | 3.48s | "Nee, ho stop. Ik wil niet indelen..." | **confirmed genuine** — "was me" |
| 6 | 23.22s | "Ben." (mid-way through the long Africa country-list reply) | **confirmed false** — "not me" |

Result: **2 confirmed false, 2 confirmed genuine, 2 unconfirmed** (of 6).
Unlike every earlier measurement this session, two events couldn't be
independently confirmed either way — Robert's own recollection ran out, not
a methodology gap — and are recorded as unconfirmed, not folded into either
count. Event #1 (0.43s into a burst) is consistent with §0.6/§0.7's
onset-clustering finding: false triggers concentrate in the first second of
a burst, before there's been time for perceptible speech, which fits
Robert's read that "it hadn't said anything" yet. Event #4, if it turns out
to have been false, would match the minority late-in-burst tail §0.6 also
documented ("some fire 4-16+ seconds into sustained playback") — but it's
unconfirmed, so this is speculative, not a finding.

**Conclusion: streaming software AEC does not clear C1** — 2 confirmed
false self-interrupts in well under 30 minutes fails the §2 gate outright,
same as every other configuration tried. It does have the lowest
*confirmed*-false count of any configuration measured this session (2, vs.
`PP_ATTNS_MODE`'s 6 and `PP_DTSENSITIVE`'s 10 over comparable windows) —
encouraging, but on a much shorter sample (6 total interrupts vs. 11-24 for
the firmware-knob runs) and with 2 of 6 events unconfirmed, so this is a
promising signal, not a settled comparison. Untried: combining this with
`PP_ATTNS_MODE` (deliberately deferred — this measured software AEC alone
first, as the handoff planned); tuning `frame_size`/`filter_length` for the
live path specifically rather than reusing the offline probe's defaults; a
longer session to get past the "unconfirmed" gap on events #2/#4.

### 0.10 Phase E, C1 re-measurement — `filter_length=8192` is worse than the 2048 default, not better (2026-08-05)

A `--software-aec-filter-length` CLI override was added (`SOFTWARE_AEC_FILTER_LENGTH`/`SOFTWARE_AEC_FRAME_SIZE` in `__main__.py`, previously hardcoded) so the echo tail length could be swept live without code edits. `filter_length` is speexdsp's standard first tuning lever — the tail needs to cover the room's real echo path (speaker delay + reverb), and the default 2048 samples (128ms) may be short for it. Tried `8192` (512ms, a 4x jump, matching the value the offline probe used in §0.4) as the first sweep point, `--barge-in-rung full --software-aec --software-aec-filter-length 8192`, everything else identical to §0.9 (frame_size 256, no firmware knob, all three knobs at baseline).

Chime-and-confirm protocol followed, extended this run with two new distinct chimes Robert asked for: a "recording started" double-beep played immediately before launching the live process, and a "recording done" descending tone played once it fully exited — so he no longer has to watch the clock or guess when the window is live. ~3:57 total, ~3:27 of active conversation.

**5 `Onderbroken` events fired — Robert confirmed all 5 as false ("none of the 5 were me").** Per his request, the full transcript was shown before the interrupt table this time (rather than isolated snippets), to help him recall each moment. Several odd/foreign transcription fragments occurred near the interrupts ("viejo", "Ego", "Yo salí.", "でかい です。", "Então.") — consistent with this spike's established ASR-hallucinates-on-residual-echo mechanism, but **not independently confirmed** (Robert didn't answer that part of the question) — recorded as unconfirmed, not assumed.

**Conclusion: `filter_length=8192` does not clear C1, and on this session's evidence is a regression relative to the 2048 default, not an improvement** — 5/5 confirmed false here vs. §0.9's 2 confirmed false (of 6 total, 2 genuine, 2 unconfirmed) over a comparable ~4-minute window. This is the opposite of the predicted direction (a longer tail was expected to help, not hurt) and is a single small sample from a different conversation, so it is not proof `filter_length=8192` is categorically worse — but it does mean the free/cheap parameter-sweep lever did not pay off on its first try. A plausible mechanism, not investigated further this session: a longer filter has more coefficients to adapt and typically needs more echo-only (non-double-talk) signal to converge well; this conversation had near-continuous back-and-forth with short turns, which may leave a longer filter less converged, not more, producing more residual rather than less. Reverted to the `2048` default for any further live testing until a real sweep (multiple values, ideally with a longer or quieter-turn-taking session) says otherwise. Not yet tried: a value *below* 2048; the residual-echo-suppression preprocessor pairing (`SpeexPreprocessState` + `SPEEX_PREPROCESS_SET_ECHO_STATE`) that the vendored `speexdsp-python` binding doesn't currently expose at all (see `vendor/speexdsp-python/src/echo_canceller.h`) — plausibly a bigger lever than either tuning knob, but requires extending the C++/SWIG wrapper, not a config change.

### 0.11 An amplitude-based mic noise gate — measured live: no usable threshold exists (2026-08-05/06)

Robert proposed gating the mic signal to hard silence below a threshold:
true digital zero has no spectral structure for a VAD/ASR to key on, and
with hardware AEC already pushing the residual down near the noise floor
(§0), there may be room for a threshold that sits above the residual but
below real speech at the ~2-2.5m the user is normally within. §0.2's "a
simple amplitude-based noise gate cannot help... there is no amplitude gap"
conclusion was re-examined against this and found to overstate its case: it
was drawn from `measure_echo_floor`'s one aggregate 30s RMS number, not any
per-frame or peak measurement. §0.6/§0.7's onset-clustering finding (70-100%
of confirmed false triggers fire under 1s into a burst) and §0.5's "boxers"
event (ASR transcribing a recognisable fragment of Jaapje's own word
mid-residual) both suggest the residual's *peaks* run higher than its RMS
average implies — whether those peaks still separate from real speech is
the actual open question, and nobody had measured it.

Also re-examined: citing `PP_DTSENSITIVE`'s failure (§0.5) as evidence
against gating in general doesn't hold up on its own. It is one opaque
vendor DSP parameter, tried at a single non-default value, layered on the
AGC/gain leftovers §0 already flags as unvetted, with zero visibility into
its internals — not equivalent to a user-space gate whose every frame-level
decision can be logged and inspected directly, and this project has a
documented history of misjudging what this chip's firmware parameters
actually do (§0's `I2S_DAC_DSP_ENABLE` root cause).

**Built, not yet run live:**

- `jaapje.aec.frame_levels_dbfs` — per-frame (not aggregate) dBFS, the
  finer-grained ruler this question needs.
- `jaapje.aec.percentile` / `jaapje.aec.evaluate_gate_threshold` — leak/pass
  trade-off for a candidate threshold against measured echo and speech
  frames; reports both rates rather than a verdict, since §0.2 already
  showed this can't be assumed to resolve cleanly.
- `scripts/aec_probe.py gate-profile --mode {echo,speech}` — captures
  20ms-frame dBFS of the ASR channel, either during playback (`echo`,
  reporting the first second separately from the rest, since onset is the
  highest-risk region per §0.6/§0.7) or while a person speaks naturally at
  ~2-2.5m (`speech`); saves to `recordings/aec-gate/*.csv`.
- `scripts/aec_probe.py gate-compare --echo <csv> --speech <csv>` — sweeps
  candidate thresholds and prints the leak/pass table for each.

All pure logic is unit-tested in `tests/test_aec.py`; the capture/CLI layer
in `aec_probe.py` is untested like every other probe here (device-dependent,
matching this file's existing split).

**Measured (2026-08-06):**

First attempt used the wrong source. `gate-profile --mode echo`'s default
`--source` is `recordings/noise/noise_tv_01.wav` — TV background noise
recorded for wake-word robustness testing, not TTS — and it was described to
Robert as "Jaapje's TTS playing," which was wrong. Robert caught this by ear
("all I heard was noise") before any conclusion got drawn from it — exactly
the independent-confirmation check this needed (see
[[require-independent-confirmation-for-ambiguous-measurements]]). That run
(`echo-1786004887.csv`) is superseded by the measurement below, not used in
it.

Corrected by capturing real Jaapje TTS from an actual live session:
monkeypatched `agent.py`'s `_play_inline` to tee the exact played 16kHz PCM
to a wav file (`recordings/aec-gate/jaapje-tts-sample.wav`, 3.1s — "Jazeker,
ik kan je prima horen! Wat kan ik voor je doen?", confirmed against Robert's
own recollection of the exchange). Building that capture surfaced a real bug
in `agent.py`, found while diagnosing why the first attempt hung for 120s+
and had to be force-killed: `_receive_messages()`'s `with
contextlib.suppress(asyncio.CancelledError): await receive_task` silently
absorbs cancellation aimed at `run_session()`'s own task, not just the inner
one — asyncio delivers both through the same exception at the same await
point, and a caught-and-not-re-raised `CancelledError` cancels the
cancellation, so the task falls through into its reconnect loop instead of
stopping. **Not currently a product bug** — `__main__.py`'s Ctrl+C handler
drives shutdown via the cooperative `agent.shutdown()` flag, not task
cancellation, so it never hits this path — but a latent one worth fixing
separately; not done here. The capture script was rewritten to shut down the
same cooperative way instead of relying on cancellation.

Re-ran `gate-profile --mode echo --source
recordings/aec-gate/jaapje-tts-sample.wav` (`echo-1786006249.csv`) against
the same `speech-1786004983.csv` captured earlier (that run was valid — real
user speech, correctly captured the first time). Real TTS residual is
markedly louder than the TV-noise stand-in at every percentile (p50 -39.46
dBFS vs. -45.17; max -24.28 dBFS vs. -33.35) — confirming the TV-noise run
would have been methodologically misleading even had it not been caught by
ear.

`gate-compare`'s sweep (full table in the run log; representative rows):

| threshold (dBFS) | echo leak | speech pass |
|---|---|---|
| -45 | 76.0% | 70.1% |
| -40 | 53.1% | 49.1% |
| -38 | 40.9% | 40.9% |
| -35 | 24.8% | 28.1% |
| -30 | 4.2% | 14.9% |
| -25 | 0.4% | 5.3% |

Echo leak and speech pass move in near lockstep across the entire sweep —
at -38 dBFS they are identical (40.9% both). The tool's own "best" pick
under a 95%-speech-pass floor is -48 dBFS, with 89.9% echo leak — i.e. it
blocks essentially nothing.

**Conclusion: no static amplitude threshold separates AEC residual of
Jaapje's real voice from real user speech at ~2-2.5m.** This is not the
"some overlap at the edges" result the (invalid) TV-noise run suggested —
the two frame-level distributions are close to indistinguishable by level
across their whole range, which makes sense stated plainly: the residual
*is* an attenuated copy of Jaapje's own clean, close-mic'd speech, and that
is not reliably quieter than a person talking normally a couple of metres
away. §0.2's original "no amplitude gap" conclusion — walked back earlier in
this section for being under-evidenced — turns out to have been
directionally right, just for the wrong reason (it never had real peak data
either). **A static per-frame amplitude gate is ruled out for C1, on real
measured data, not assumption.** §0.12 (disabling Gemini's own VAD in favour
of manually-signalled activity, driven by something other than raw
amplitude) is the more promising remaining candidate; a duration/hysteresis
gate — closer to what §0.3's `prefix_padding_ms` already showed partial
value in — is a smaller, unexplored variant worth naming but not attempted
here.

### 0.12 Untried lever: disable Gemini's own VAD entirely, drive barge-in from manually-signalled activity (2026-08-06)

§0.3 tuned two knobs on `google.genai.types.AutomaticActivityDetection` —
`start_of_speech_sensitivity` and `prefix_padding_ms`, the only two
`agent.py`'s `VadConfig` wires up (`run_session()`'s
`realtime_input_config=types.RealtimeInputConfig(...)`) — and §0.5 combined
that same tuned pair with the XVF3800's `PP_DTSENSITIVE`. So "hardware AEC +
Gemini VAD tuning" has genuinely been tried, not just AEC in isolation — but
only that one pair of knobs, out of more the SDK actually exposes.

Checked the installed `google-genai` SDK directly (`AutomaticActivityDetection`,
`RealtimeInputConfig` in `google.genai.types`) for what else is there:

- **Untried, likely minor:** `end_of_speech_sensitivity` / `silence_duration_ms`
  — the end-of-turn mirror of the two knobs already tried. C1's failure mode
  is false speech *starts*, not false endings, so these are a lower-priority
  guess, not a strong candidate.
- **Untried, unclear relevance:** `turn_coverage`, hardcoded to the default
  `TURN_INCLUDES_ONLY_ACTIVITY` and never swept to `TURN_INCLUDES_ALL_INPUT`
  — governs what audio is included in a turn's context, not obviously the
  interrupt trigger itself. `activity_handling`, implicitly the default
  `START_OF_ACTIVITY_INTERRUPTS` — governs what happens *once* an interrupt
  fires, not whether one fires, so unlikely to help C1 on its own.
- **Untried, and different in kind rather than another sensitivity dial:**
  `AutomaticActivityDetection(disabled=True)` turns Gemini's server-side VAD
  off entirely. `RealtimeInputConfig` then requires the client to mark
  activity itself, via `session.send_realtime_input(activity_start=
  types.ActivityStart())` / `activity_end=types.ActivityEnd()` (confirmed
  present on `google.genai.live.AsyncSession`). This moves "did the user
  start talking?" out of Gemini's classifier — which this entire spike's
  investigation shows hallucinates on speech-shaped residual regardless of
  level (§0.2) — and into app code, free to use any locally-trusted signal.
  **Not a plain amplitude gate** — §0.11 has since ruled that out with real
  data, so this needs something else driving it: a software VAD, wake-word,
  or a duration/hysteresis-based detector (closer to what §0.3's
  `prefix_padding_ms` already showed partial value in). Under this mode
  Gemini never runs its own VAD over the raw mic feed for barge-in purposes
  at all, sidestepping the failure mechanism rather than tuning around it.

**Not attempted.** This needs new detection logic in `agent.py`/`audio.py`
(deciding locally when activity starts/ends and calling
`send_realtime_input` accordingly) — a real code change, not a config
sweep — and now, per §0.11, needs a non-amplitude-based local detector to
drive it, which doesn't exist yet either.

### 0.13 Resolved via transplant from the sibling repo `aec-jaapje` (2026-08-13)

§0.12's closing line called for exactly this: "a non-amplitude-based local
detector," specifically "a duration/hysteresis-based detector." Independently
of this spike, the sibling repo `/home/robert/aec-jaapje` spent about a week
building precisely that — no software AEC at all, plus `PlaybackSpeechGate`:
a duration/hysteresis gate requiring 280ms of sustained loud 40ms frames
within a 600ms sliding window (not a single-frame amplitude check, which
§0.11 measured has no usable threshold) before releasing an 800ms pre-roll
buffer to Gemini's own server-side VAD. Field-tested and considered
production-ready by its owner.

That design has now been ported into jaapje proper — see
[spike-22-aec-transplant-plan.md](spike-22-aec-transplant-plan.md) for the
full transplant plan and its own record of what was ported, what was
deliberately left out (aec-jaapje's `health.py`/`console.py`/`transcript.py`/
`lifecycle.py` observability layer), and the judgment calls made where the
plan's text didn't fully anticipate jaapje's existing code shape. This
branch (`transplant-aec-poc`) also adds a fail-closed XVF3800 hardware
preflight (`xvf.py`, wired into `__main__.py`) — a capability jaapje didn't
have during this spike's rounds — which passed cleanly against the real
device on first wiring, confirming the SHA-256 pin match noted in the
transplant plan.

**Not yet closed by this note**: whether `PlaybackSpeechGate`'s calibration
constants (measured in aec-jaapje's own 20cm/100%-volume room/speaker setup)
hold for jaapje's actual physical setup is still an open question — this
spike's own C1 protocol (§0.1) is the right re-test once a human is present
to run it, per the transplant plan's verification section.

### 0.14 Phase E, C1 re-measurement — transplanted `PlaybackSpeechGate`, first pass (2026-08-14)

First live C1 re-test of the transplanted architecture (§0.13): no software
AEC, no `BargeInPolicy` rungs — `PlaybackSpeechGate` running with its
untouched aec-jaapje calibration constants (`-26.0`dBFS / 600ms window /
280ms min-active / 800ms preroll), exactly as jaapje ships today (no CLI
flags overriding it). Chime-and-confirm protocol followed
([[alert-before-live-audio-tests]]/`alert-before-live-audio-tests.md`).
Session ran ~3:24 (mic stream start to shutdown), open-ended conversation
throughout (Dutch 20th-century prime ministers) chosen to invite natural
interruption.

**4 `Onderbroken` events fired.** Confirmed with Robert against the full
transcript rather than per-event in real time
([[require-independent-confirmation-for-ambiguous-measurements]]):

| # | Time in burst | Nearby transcript | Robert's confirmation |
|---|---|---|---|
| 1 | 19.09s | "Wacht even, Trousse was geen premier." | **confirmed genuine** |
| 2 | 16.46s | "Was was wem gucken wichtiger als Joop.nl?" | **confirmed genuine** |
| 3 | 18.76s | "Nummer nog maar een paar dan." | **confirmed genuine** |
| 4 | 12.06s | "Torbecke, was dat een minister-president in de 20e eeuw?" | **confirmed genuine** |

Result: **0 confirmed false, 4 confirmed genuine** (of 4) — meets the §2 C1
gate (0 false) for this session, the first configuration in this project's
history to do so.

Notable: two of the four nearby transcripts *looked*, on the page, exactly
like the "incoherent multi-language fragment" fingerprint §0.1 used
(informally) as a tell for residual-echo hallucination — "Trousse" and "Was
was wem gucken wichtiger als Joop.nl?" read as garbled/foreign. Robert
confirmed both were real speech, just badly transcribed: "Trousse" was
"Troelstra" (a name Jaapje itself had just said), and the German-looking
fragment was "Was Wim Kok belangrijker dan Joop Den Uyl" mangled by ASR.
This is a second confirmed instance (see [[spike-22-barge-in-status]]) of
that exact misreading trap — garbled-looking transcript text is not a
reliable tell for false-vs-genuine; only Robert's own confirmation is.

**Caveats, not resolved by this one session:**
- Small sample (4 interrupts, ~3.5 minutes) next to the firmware-knob rounds
  (11-24 interrupts each) — encouraging, not yet a settled pass. Worth at
  least one more session before treating C1 as durably closed.
- Confirmation here was retrospective over the full transcript, not
  per-event in real time the way §0.9 did it — a slightly different
  confirmation method than earlier rounds; worth keeping in mind if
  comparing counts directly.
- `PlaybackSpeechGate`'s calibration constants are still aec-jaapje's own
  room/speaker numbers, unre-derived — this session didn't need to touch
  them to get a clean result (itself informative), but that doesn't confirm
  they're *optimal* for jaapje's setup, only sufficient this once.
- Unrelated bug surfaced in this session's log, not a barge-in finding: a
  double-shutdown race (`_on_sigint`'s callback and `main_async`'s `finally`
  both call `agent.shutdown()`) throws `AssertionError` from
  `pyaudio.stop_stream()` on Ctrl+C. Harmless here (clean exit either way)
  but worth a follow-up fix.

## 1. What "done" means, in user terms

Jaapje is for a 92-year-old daily user. The technical goal (hardware AEC) is a
means, not the end. The end is:

> Jaapje's user can start speaking at any moment — including while Jaapje is
> talking — and be heard, without ever being interrupted by Jaapje's own voice,
> and without a caregiver having to touch anything after a power cut.

Three things fall out of that framing, and they drive every decision below.

**1.1 The failure modes are not symmetric.** These two bugs are not equally bad:

| Failure | User experience | Severity |
|---|---|---|
| **False self-interrupt** — Jaapje hears its own speaker, thinks the user spoke, cuts itself off | Jaapje stutters, truncates sentences, talks over itself, seems broken. Erodes trust in the device. | **Unacceptable** |
| **Missed barge-in** — user speaks, Jaapje keeps talking | User waits for a gap, then repeats. Mildly annoying. | Tolerable — it is today's behaviour |

A missed barge-in is the *status quo* ([AGENTS.md:49](../AGENTS.md#L49)); a false
self-interrupt is a **regression** from it. So every tuning decision, threshold
and fallback in this plan is biased toward "if unsure, don't interrupt." We are
willing to trade a meaningful share of barge-in sensitivity for near-zero false
interrupts.

**1.2 The user must never be asked to configure anything.** Control parameters
may or may not survive a power cycle (see §6 — genuinely unresolved). Whatever
the answer, the device must come up correct after an unattended power cut. If
that needs a re-apply-on-boot step, it goes in `setup-pi.sh`/systemd, never in a
caregiver's hands.

**1.3 A degraded AEC must degrade to today's behaviour, not to broken.** If the
DSP misbehaves at 3am, Jaapje should quietly become turn-gated again, not start
interrupting itself. This is why §8's fallback ladder exists and why the
software gate is *retired in stages*, not deleted in one commit.

## 2. Success criteria

Mapped from spike #22's acceptance criteria in
[spike-execution-plan.md](spike-execution-plan.md#L80-L85), made measurable:

| # | Criterion | Target | How measured |
|---|---|---|---|
| C1 | No false self-interrupts | **0** in 30 min of continuous Jaapje speech in a quiet room | §4 harness, `false_interrupts` counter |
| C2 | Residual echo on the ASR channel | Echo energy during playback ≤ noise floor + 6 dB | §4 harness, energy ratio |
| C3 | Barge-in works | ≥ 80% of interruption attempts detected within 1.5 s | §4 harness, scripted utterances |
| C4 | Survives power cycle | Config verified correct after 3 unattended cold boots | §6 |
| C5 | Survives USB re-plug | Same, after 3 re-plugs | §6 |
| C6 | Graceful degradation | Induced AEC failure falls back to turn-gating, no self-interrupts | §8 |

C1 is the gate. **If C1 cannot be met, we do not ship barge-in** — we take a
lower rung of the §8 ladder instead. C3 is negotiable; C1 is not.

## 3. Current state

- **Hardware**: ReSpeaker XVF3800 USB 4-Mic Array, speaker on the **JST**
  connector. 3.5mm jack unused. PCM2704 DAC disconnected (was present but never
  driving a speaker during the earlier failed attempt — so it is *not* the
  explanation for that failure).
- **Firmware**: `respeaker_xvf3800_usb_dfu_firmware_v2.0.9.bin`, flashed by
  [scripts/setup-pi.sh:84-107](../scripts/setup-pi.sh#L84-L107).
- **Control utility**: **not currently installed** — `xvf_host` appears nowhere
  in the repo or setup script. Obtaining it is step B1.

### 3.1 What the earlier attempt already established

From [issue #22](../../issues/22). This is hard-won evidence and it makes
several otherwise-obvious steps redundant — read before starting.

- A scratch script `xvf3800_init.py` was used to set DSP parameters. It is **not
  in this repo** — verified against all five branches (local and remote, freshly
  fetched), stashes, dangling/unreachable objects, and untracked files, plus a
  filesystem search of the dev Mac. This is precisely the "not reproducible"
  failure, and it is why B2 (commit the baseline) and one-change-at-a-time
  discipline are non-negotiable below.

  🔎 **Recovery lead — check the Pi before anything else.** The script was most
  likely written directly on the Raspberry Pi and never made it into version
  control. If it's still on the Pi's filesystem, it names the exact parameters
  and values that once produced the "louder than default" state:

  ```
  ssh <pi> 'find ~ /opt /usr/local -iname "*xvf*" -o -iname "*init*.py" 2>/dev/null | head -50'
  ssh <pi> 'ls -la ~; grep -rl "AUDIO_MGR\|xvf_host\|SAVE_CONFIGURATION" ~ 2>/dev/null | head'
  ```

  Also worth checking on the Pi: shell history (`~/.bash_history`,
  `~/.zsh_history`) for the `xvf_host`/`dfu-util` invocations actually run, and
  any `xvf_host` binary already installed there — which would partly satisfy B1.
  **If recovered, commit it immediately** (even unmodified, as a historical
  artifact) before experimenting further. A recovered script would meaningfully
  shortcut Phase C by naming a known-interesting region of the parameter space.
- **`I2S_DAC_DSP_ENABLE` was already tried**, together with
  `AUDIO_MGR_FAR_END_DSP_ENABLE` (a parameter that did *not* surface in the
  research pass — add it to [xvf3800-notes.md](xvf3800-notes.md)) and AGC
  settings. That combination produced a "louder than default" output state
  once. So the cheap-win hypothesis in B4 has already been spent.
- **`SAVE_CONFIGURATION` exists as a command and did *not* persist across USB
  re-plug.** This is direct evidence on §7's open question — persistence is a
  real problem, not a hypothetical one, and the D2a (apply-on-boot) branch is
  the likely path.
- **AGC / ASR gain settings muted the speaker path entirely** in later attempts.
  A known, reachable failure mode: some gain combinations kill output. Any
  tuning sweep needs an "is there still sound at all?" check after each change,
  or you will chase an AEC ghost that is actually a dead output path.
- Consequently the earlier session ended with turn-gating as a workaround —
  today's [audio.py:327](../src/jaapje/audio.py#L327) behaviour.

**What this evidence does not tell us**: whether the reference signal was ever
reaching the AEC at all. No tap-based verification (B3) was done. That remains
the unanswered question and the reason B3 is the pivot of this plan.
- **Software gate**: [audio.py:327](../src/jaapje/audio.py#L327) drops mic audio
  entirely while `is_playing() or _model_speaking`.
- **Barge-in machinery already exists and is unused.** `agent.py` already
  handles `sc.interrupted` by calling `clear_playback()`
  ([agent.py:234-236](../src/jaapje/agent.py#L234-L236)), and Gemini Live does
  its own VAD-based interruption detection server-side. We are not building
  barge-in — **we are un-starving it of input.** The whole integration in §7 is
  essentially relaxing one `and` clause, which is why the risk lives in the DSP
  work, not the app code.
- **Playback is mono-duplicated to stereo** before hitting the device
  ([audio.py:91-102](../src/jaapje/audio.py#L91-L102)), so the left channel —
  the one the AEC uses as reference — does carry signal by construction.

## 4. Phase A — Build the measurement harness first

**Rationale**: AEC failures are silent and all look identical (audio works, echo
isn't cancelled). Every step after this one needs a pass/fail signal, and
"listen and judge by ear" won't distinguish "reference missing" from "reference
misaligned" from "gain wrong". Build the ruler before doing any tuning.

**A1. Echo-floor probe** (`scripts/aec_probe.py`)

The key measurement is deliberately simple: **with nobody speaking, play audio
and record what the ASR channel delivers.** That channel is exactly what Gemini
would hear. If AEC works, it should be near-silent during playback.

1. Bypass the software gate (direct PyAudio full-duplex, reusing
   `select_pcm_channel(..., channel_index=1, ...)` from
   [audio.py:77](../src/jaapje/audio.py#L77)).
2. Record 5 s of room silence → **noise floor** (dBFS RMS).
3. Play 30 s of representative TTS at normal listening volume while recording
   the ASR channel → **echo floor**.
4. Report `echo_floor - noise_floor` in dB, plus a per-second time series.

Interpretation: **≤ 6 dB** = AEC working (C2 met). **> 20 dB** = essentially no
cancellation. **6–20 dB** = partial; likely a tuning problem (§5), not a routing
problem.

The time series matters as much as the average — a high first 2–3 s that decays
is the convergence behaviour described in
[xvf3800-notes.md](xvf3800-notes.md#L207-L219), not a failure.

**A2. False-interrupt counter** — run Jaapje with the gate disabled, no human
speaking, 30 min of continuous speech; count `sc.interrupted` events and
non-empty `input_transcription`. This is C1's measurement and it needs no new
infrastructure beyond a log grep.

**A3. Barge-in success probe** — script fixed utterances ("Jaapje, stop") at
known offsets during playback; measure detection rate and latency. This is C3.

**Deliverable**: three repeatable commands, each printing a number. Everything
downstream is "change one thing, re-run, compare."

## 5. Phase B — Control plane, then the decisive fork

**B1. Obtain and verify `xvf_host`.**

Get the `rpi_64bit` build from
[Seeed's repo](https://github.com/respeaker/reSpeaker_XVF3800_USB_4MIC_ARRAY)
(`git clone` or release ZIP — **not** GitHub's "save as" on a raw blob, which
corrupts binaries). Verify with `xvf_host VERSION` (expect something like
`VERSION 2 0 x`, over USB, VID `0x2886`/PID `0x001A`).

- **Fails to connect** → try `sudo` (USB permissions), then a udev rule, then
  the Python fallback `xvf_host.py` (pyusb), then raw pyusb control transfers.
  Four independent paths to the same command set
  ([xvf3800-notes.md](xvf3800-notes.md#L108-L118)) — this is unlikely to be a
  hard blocker.
- **All four fail** → the firmware may not expose USB control. Escalate to §8
  rung 4 and re-examine firmware choice.

**B2. Capture a baseline.** `xvf_host --dump-params > docs/xvf3800-baseline.txt`,
commit it. This is the "known good audio, unknown AEC" reference point and makes
every later change a reviewable diff. Also run `--list-commands` and commit that
— it settles empirically which parameters this specific firmware actually
exposes, replacing several of the doc's uncertain claims.

**B3. THE DECISIVE TEST — is the AEC receiving a reference at all?**

This single test splits the whole plan and should be run before any tuning.

```
xvf_host AUDIO_MGR_OP_R 12 0     # route the AEC's actual reference to the right channel
# play TTS, simultaneously arecord, then inspect the right channel
xvf_host AUDIO_MGR_OP_R <baseline value>   # restore
```

Category 12 is "amplified reference with gain + system delay" — explicitly the
signal handed to the echo-canceller cores
([xvf3800-notes.md](xvf3800-notes.md#L191-L199)). Whatever is on that channel is
precisely what the AEC has to work with.

| Outcome | Meaning | Go to |
|---|---|---|
| **B3-a: Clear audio, healthy level** | Reference is arriving. Any remaining echo is a *tuning* problem. | §5 Phase C |
| **B3-b: Silence** | AEC is cancelling against nothing. Explains total AEC failure. **Most likely root cause of the earlier session's failure.** | §5 B4 |
| **B3-c: Distorted / clipped** | Reference present but unusable; AEC can't converge on a clipped signal. | Reduce playback gain (`output_gain`, [audio.py:115](../src/jaapje/audio.py#L115)) and/or `AUDIO_MGR_REF_GAIN`; re-test |
| **B3-d: Command rejected / mux unsupported** | This firmware doesn't expose the debug tap. | Fall back to indirect diagnosis via `I2S_INACTIVE` and A1's echo floor; §5 B4 |

**B4. If the reference is missing (B3-b) — the JST question.**

The open hardware question from [xvf3800-notes.md](xvf3800-notes.md#L48-L58):
does the JST speaker output carry a signal the audio manager knows about, or is
it a fixed analog path off the onboard amp that the DSP never sees?

Diagnostic sequence, cheapest first:

1. **`I2S_DAC_DSP_ENABLE` and `AUDIO_MGR_FAR_END_DSP_ENABLE`** — these select
   whether the incoming signal feeds the pipeline (i.e. becomes the reference).
   ⚠️ **Both were already tried in the earlier session** (§3.1) without solving
   it — so read their current values for information, but do not expect
   toggling them to be the fix. If they are already enabled, that *strengthens*
   the case that the reference is being lost somewhere physical (JST) rather
   than disabled in software.
2. **Check `I2S_INACTIVE`** — 0 = active, 1 = inactive. A direct read on whether
   the internal path carries samples at all.
3. **Compare taps 4 / 5 / 12** — if 4 (raw far-end) has signal but 12 (what the
   AEC gets) doesn't, the reference is arriving and being lost *inside* the
   chip's gain/delay stage → a gain or routing parameter, recoverable. If 4 is
   also silent, playback never reaches the reference path at all.
4. **Consult Seeed's XVF3800 hardware/pinout wiki page** (not covered by the
   research pass) for the JST port's position in the signal chain.
5. **Empirical cross-check**: temporarily move the speaker to the 3.5mm jack —
   the path Seeed's own AEC documentation is written about. If AEC works on the
   jack but not JST, the question is answered and becomes a hardware-config
   decision rather than a mystery.

Branches:

- **JST is inside the DSP path** → normal tuning, go to Phase C.
- **JST bypasses the DSP path** → decision point, escalate to the user. Options:
  (a) move the speaker to the 3.5mm jack permanently — Seeed's documented,
  supported configuration; (b) find the parameter that brings JST into the
  reference path; (c) accept no hardware AEC and take §8 rung 3/4. **Option (a)
  is the recommendation** unless there's a physical/enclosure reason the JST
  connector was chosen — it converts an unknown into Seeed's own tested setup.

## 6. Phase C — Tuning

Only entered once B3 confirms a healthy reference. Change **one parameter at a
time**, re-running A1 after each; record every step in a table in this doc.

**C1. Convergence first, before touching anything.** Power-cycle, play 30 s of
continuous audio, watch A1's time series. An unconverged AEC over-suppresses and
mimics a broken one. Everything below assumes a converged filter.

**C2. `AUDIO_MGR_SYS_DELAY` — the primary knob.** Aligns the reference with the
mic path; Seeed's documented fix for output-path latency, ships at `12`. The
JST/onboard-amp latency almost certainly differs from the 3.5mm jack this
default was tuned for.

⚠️ The specific range (`-64..256`) and alternate default (`-32`) found during
research were **explicitly refuted** ([xvf3800-notes.md](xvf3800-notes.md#L288-L297)).
Do not assume them. Read the live value, then sweep outward from it, using
`--list-commands` output to establish the real bounds. Sweep coarse (±50% steps)
to find the basin, then fine.

⚠️ **After every gain/AGC change, verify sound still comes out at all.** The
earlier session hit a state where AGC/ASR gain settings *muted the speaker path
entirely* (§3.1) — which then looks exactly like catastrophic AEC failure in
A1's echo-floor measurement (an echo floor of "silence" reads as a perfect
score). Bake an audible-output check into the harness so a dead output path
can never be mistaken for a great AEC result.

**C3. Gain staging.** `AUDIO_MGR_REF_GAIN` (Seeed default `8.0`) and
`AUDIO_MGR_MIC_GAIN` (`90`). XMOS's guidance is that mic peak should sit ~6 dB
below reference. `AEC_FAR_EXTGAIN` communicates host-side volume attenuation to
the AEC — relevant if we ever add software volume control, since the AEC
otherwise won't know the reference no longer matches what's in the room.

**C4. `PP_DTSENSITIVE`** — double-talk sensitivity, the knob for stronger
suppression. Given §1.1's asymmetry, bias this toward suppression even at some
cost to barge-in sensitivity.

**Exit**: C2 met (≤ 6 dB). If stuck at 6–20 dB after a full sweep, that's
*partial* AEC — still useful, but go to §8 rung 2 rather than rung 1.

## 7. Phase D — Persistence

The research left this unresolved (the "everything is volatile" claim was
refuted 0-3, and the opposite isn't established either —
[xvf3800-notes.md](xvf3800-notes.md#L120-L131)), **but the earlier session
supplies real evidence: `SAVE_CONFIGURATION` did not persist across a USB
re-plug** (§3.1). Treat D2a (apply-on-boot) as the expected path and D2b as the
pleasant surprise. Still confirm, because "didn't persist" may have been a
symptom of the command failing rather than of by-design volatility.

**D1. Settle it empirically.** Set a distinctive non-default value,
`--dump-params`, power-cycle, `--dump-params`, diff. Then repeat for USB re-plug
(a different event that may behave differently — the chip may stay powered).
Record the answer in [xvf3800-notes.md](xvf3800-notes.md) and delete the
uncertainty.

**D2a. If volatile** → apply-on-boot. Write the tuned config as an
`--execute-command-list` file, committed to the repo, applied by a systemd unit
ordered before the Jaapje service (and re-applied on USB re-plug via udev).
Jaapje should verify at startup and log loudly if the config didn't take, rather
than silently running with a wrong DSP config.

**D2b. If persistent** → still commit the command-list file and still verify at
startup. Config that lives only in a chip's RAM and nowhere in version control
is unreproducible after a board swap.

Either way the observable outcome is the same, which is the point: **C4/C5 are
satisfied by the same artifact regardless of which branch is true**, so this
phase is not blocked on the uncertainty.

## 8. Phase E — Integration and the barge-in policy

Only after C1/C2 pass. The code change is small; the *policy* is the design work.

**E1. Relax the gate in stages, not at once.** Today:

```python
if in_data and self._input_callback and not self.is_playing() and not self._model_speaking:
```

Rather than deleting both conditions, introduce an explicit, testable policy
object — `BargeInPolicy` — so the fallback rungs below are a config change, not
a code rewrite, and so the behaviour is unit-testable without hardware.

**E2. Keep a short blanking window.** Even with working AEC, do not send mic
audio for the first ~150–250 ms of each playback burst. Rationale: the AEC sees
a path change at each burst start and needs a moment; the beginning of Jaapje's
own speech is the most likely false-interrupt trigger. Costs nothing the user
notices (nobody interrupts within 200 ms of Jaapje starting), removes the
highest-risk window. This is §1.1's asymmetry expressed in code.

**E3. Prime convergence at startup.** The AEC needs seconds of live reference
audio after boot, and the first interaction after a power cut is exactly when a
caregiver isn't watching. Have Jaapje speak a short greeting on startup — it
doubles as the convergence primer *and* as a user-friendly "I'm ready" signal.
One action, two problems, no extra user-visible machinery.

**E4. Retire the `turn_complete` sleep carefully.** The 0.5 s guard at
[agent.py:232](../src/jaapje/agent.py#L232) exists to cover speaker decay. With
AEC working it's redundant latency; without, it's protection. Tie it to the same
policy object, and remove it only after C1 passes with it already at 0.

**E5. Runtime safety net.** Track false-interrupt rate in the running device. If
it exceeds a threshold in a rolling window, automatically drop a rung on the §8
ladder and log it. This is C6, and it's what makes an unattended device safe to
leave with hardware AEC enabled.

## 9. The fallback ladder

Each rung is shippable and strictly better than the one below. **We ship the
highest rung that passes C1.** Being on a lower rung is an acceptable outcome of
this spike, not a failure — the user-facing goal has routes that don't depend on
the DSP.

| Rung | Behaviour | Requires | User experience |
|---|---|---|---|
| **1** | Full barge-in; mic always live | C1+C2+C3 | Natural conversation. Interrupt any time. |
| **2** | Barge-in with blanking window + conservative thresholds | C1, partial C2 | Interrupt any time except the first ~250 ms. Barely distinguishable from rung 1. |
| **3** | Wake-word-only barge-in — mic live during playback but only the wake word interrupts | Working wake word (spike #7, done), partial AEC | "Jaapje, stop" always works. Not fully natural, but a reliable, learnable escape hatch. |
| **4** | Today's turn-gating + UX mitigations | Nothing new | Must wait for Jaapje to finish — **plus** the mitigations below, which are worth doing regardless. |

**Rung 4 mitigations — do these anyway, they're independent of AEC:**

- **Physical stop button** (spike #11, already planned, runs parallel). For a
  92-year-old this may honestly beat voice barge-in: it's tactile, unambiguous,
  works when the room is noisy, and has zero false-trigger rate. **Worth
  treating as a first-class interrupt mechanism, not a consolation prize.**
- **Shorter model responses** — prompt Jaapje toward brief answers. Reduces the
  window in which a user needs to interrupt at all, which is a real fix rather
  than a workaround.
- **Audible ready cue** — a short tone when Jaapje stops speaking and starts
  listening, so the user knows when to talk instead of guessing.

Note that rungs 3 and 4 depend on work that is already planned or done. Even the
worst outcome of this spike leaves the user meaningfully better off.

## 10. Decision tree

```mermaid
flowchart TD
    A[Phase A: build harness] --> B1[B1: xvf_host connects?]
    B1 -->|no, all 4 paths| R4[Rung 4 + mitigations]
    B1 -->|yes| B3[B3: reference on tap 12?]
    B3 -->|clear audio| C[Phase C: tuning]
    B3 -->|clipped| CLIP[reduce gain] --> B3
    B3 -->|silent| B4[B4: JST in DSP path?]
    B4 -->|yes, param fix| C
    B4 -->|no: move to 3.5mm jack| C
    B4 -->|no: JST required| R3[Rung 3: wake-word barge-in]
    C --> M{echo floor?}
    M -->|<= 6 dB| D[Phase D: persistence]
    M -->|6-20 dB| R2[Rung 2: blanking + conservative]
    M -->|> 20 dB| R3
    D --> E[Phase E: integration]
    E --> C1{C1: zero false interrupts?}
    C1 -->|yes| R1[Rung 1: full barge-in]
    C1 -->|no| R2
```

## 11. Sequencing

| Order | Phase | Why here | Blocking? |
|---|---|---|---|
| 0 | **Check the Pi for `xvf3800_init.py` + shell history** (§3.1) | Minutes of effort; may recover the lost good-state parameters and an installed `xvf_host` | No, but do it first |
| 1 | A — harness | Everything downstream needs a pass/fail signal | Yes |
| 2 | B1/B2 — control plane + baseline | Cheap, and B2 replaces doc uncertainty with facts | Yes |
| 3 | **B3 — reference tap** | **Highest information per unit effort. Splits the plan.** | Yes |
| 4 | B4 — JST investigation | Only if B3-b | Conditional |
| 5 | C — tuning | Needs a confirmed reference | Yes |
| 6 | D — persistence | Independent of C's outcome; can overlap | No |
| 7 | E — integration | Needs C1/C2 | Yes |

**If you only do one thing: run B3.** It is two commands and one recording, and
it distinguishes "misconfigured" from "not wired the way we assume" — the
question the earlier failed session never answered.

## 12. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| JST bypasses the DSP reference path | Medium | High — no hardware AEC on current wiring | B4; move to 3.5mm jack (Seeed's documented setup) |
| Refuted `SYS_DELAY` values get used as fact | Medium | Medium — wasted sweep, false conclusions | §6 C2 warning; read live values via `--list-commands` |
| Tuning overfits to a quiet room | Medium | Medium — regressions in real use | Validate in the actual room, with TV/radio noise, before shipping |
| AEC works but Gemini's VAD still false-triggers on residual | Medium | High — C1 fails despite good C2 | Rung 2 blanking window; E5 runtime safety net |
| Config lost on power cut, unattended | **High** — `SAVE_CONFIGURATION` already observed not persisting (§3.1) | High — silent degradation | D1 settles it; D2a apply-on-boot is the expected path |
| Gain/AGC change silently mutes the speaker path | **Observed in the earlier session** (§3.1) | High — reads as perfect AEC in A1 | Audible-output check after every change (§6 C3) |
| Tuning done via uncommitted scratch script, not reproducible | **Already happened once** (§3.1) | High — good state found then lost | B2 baseline committed; command-list file in version control (D2) |
| Firmware update changes parameter semantics | Low | Medium | Baseline committed (B2); pin firmware version |

## 13. Open questions to resolve as you go

Fold answers back into [xvf3800-notes.md](xvf3800-notes.md) as they're settled —
several of these are currently marked uncertain there and this spike is the
natural opportunity to close them.

1. Is the JST speaker output inside the audio-manager signal path? (B3/B4)
2. Do control parameters survive power cycle and USB re-plug? (D1)
3. What is `AUDIO_MGR_SYS_DELAY`'s real range/default on this firmware, and what
   value matches the JST output chain? (B2/C2)
4. Does `I2S_DAC_DSP_ENABLE` affect the reference path in USB configuration?
   (B4 — *medium*-confidence claim, worth confirming or killing)
5. Does Gemini Live's VAD tolerate the residual echo level we achieve, or does
   it need a cleaner signal than C2's threshold assumes? (E, C1)
