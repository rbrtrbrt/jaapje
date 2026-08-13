# Handoff — spike #22 (AEC barge-in), continuing past Phase E

**Written**: 2026-08-05, end of a long session
**Repo**: `/home/robert/jaapje` — branch `spike-22-aec-plan`, 5 commits ahead of
`main`, **plus uncommitted work** (see "Exact repo state" at the bottom)
**Next focus**: software AEC as a second-stage cleanup on top of the XVF3800's
hardware AEC — validate it properly (the offline probe built this session is
inconclusive, likely for methodology reasons, not because the idea is dead),
or pursue the cheaper untried DSP-level knobs first.

---

## Read these first, in order

1. `docs/spike-22-aec-plan.md` §0-§0.3 — the full record of what was measured
   this session: hardware AEC status, and three live C1 measurements (rung 1
   FULL, rung 2 BLANKED at 1500ms, FULL+VAD-sensitivity-tuning). Don't
   re-derive these numbers; they're real, hardware-measured, and cross-checked
   with Robert live.
2. `git log --oneline main..HEAD` and `git log -2 -p` on the two newest
   commits (`3ce4339`, `af0f5e2`) — commit messages carry full reasoning.
3. **This document's "Do not repeat" section below** — the previous session
   (this one) made a real process mistake mid-session; know it before you
   also make it.
4. `AGENTS.md`'s Architecture section — updated this session, describes
   current `BargeInPolicy`/`VadConfig` wiring and honestly states barge-in is
   not shippable yet.

---

## The one-line state

Hardware AEC works (§2 C2 passes). Software barge-in (`BargeInPolicy`, all
three rungs tried) does not — Gemini's own VAD still false-triggers on the
residual, which measures at the noise floor by RMS but is still structurally
speech-shaped. **This is an open, active investigation, not a concluded
spike** — see below. Currently mid-experiment: building/validating a
software AEC (speexdsp) second-stage cleanup, prototyped offline with an
inconclusive (not negative) result.

---

## Do not repeat: the mistake this session made

Partway through, after documenting three C1 failures, I declared the spike
"done" and wrote "rung 4 (TURN_GATED) ships" as a final conclusion into
`spike-22-aec-plan.md`'s status line and §0.1-§0.3. **Robert rejected this
directly** — he manually reverted my "C1 measured and failed... confirmed,
not just theorised" edit back to "C1 and C3 unmeasured" in the "Still open"
list (visible in the file; not yet reconciled with the rest of §0, which
still has the old "concluded" language — this inconsistency needs cleanup),
and said explicitly: *"let's not give up on barge-in... I am also not happy
about you declaring the spike done."*

**Do not re-declare this spike concluded.** Treat C1 as an open question
with three negative data points so far, not a settled failure. The right
posture demonstrated by the rest of this session: propose next experiments,
get buy-in, run them, report facts — don't editorialize a stopping point.

Related, don't re-litigate: Robert also specifically pushed on **why**
barge-in works cleanly in Google AI Studio (Safari, same Gemini model) but
not here. Answer, already established and worth remembering: the browser
does client-side echo cancellation (Safari's `AVAudioSession` voice
processing / Chrome's WebRTC AEC3) *before* audio ever reaches Gemini — the
server-side VAD never sees the echo. That's not evidence Gemini's VAD is
smarter; it's evidence that killing the echo client-side (not just tuning
the cloud VAD's sensitivity) is the strategy that actually works — hence the
pivot to software AEC.

---

## Working mode — still applies, unchanged

Same as the previous handoff: **HITL, hands-on-hardware session.** Ask
Robert for anything needing `sudo` or a human body (he installed `swig` +
`libspeexdsp-dev` this session on request, within seconds). Independently
confirm ambiguous audio/transcript evidence with him before concluding
anything from it — this fired for real multiple times this session (see
`docs/xvf3800-notes.md`-adjacent memory in the agent's own memory system:
`require-independent-confirmation-for-ambiguous-measurements.md`, written
this session, has the concrete incidents).

---

## What's built and working (all committed, `task check` green)

- **`src/jaapje/barge_in.py` + `tests/test_barge_in.py`** — `BargeInPolicy`
  (TDD, 11 tests), rungs `FULL`/`BLANKED`/`TURN_GATED` (rung 3 wake-word-only
  deliberately deferred — `wake_word.py` isn't wired into the live audio
  callback). Wired into `AudioHAL._start_full_duplex` and `agent.py`'s
  `turn_complete` handler. `AudioHAL` defaults to `TURN_GATED` (today's exact
  behaviour), so none of this changed production behaviour by itself.
  `--barge-in-rung` / `--blanking-window-ms` CLI flags select a rung for
  measurement.
- **`src/jaapje/agent.py`'s `VadConfig`** — tunes Gemini's own server-side
  VAD (`start_of_speech_sensitivity`, `prefix_padding_ms`) via
  `--vad-start-sensitivity` / `--vad-prefix-padding-ms`. An untried lever
  found mid-session, outside the original plan's AEC/DSP scope. Reduces but
  does not eliminate false interrupts (§0.3).
- **ALSA card-index fragility fix** — `setup-pi.sh`, `audio.py`
  (`find_device_index`/`AudioHAL.find_device`), `__main__.py` all select the
  XVF3800 by name now, not a hardcoded index that had already drifted once.
- **Three live C1 measurements**, fully documented with exact numbers,
  transcripts, and Robert's confirmations in §0.1-§0.3. Don't re-run rung 1
  FULL or rung 2 BLANKED at 1500ms from scratch — the data is real and
  recent (same day).

---

## What's uncommitted (this session's newest work, mid-investigation)

**Software AEC (speexdsp) infrastructure — built, works, but the one
measurement taken with it is inconclusive:**

- **`vendor/speexdsp-python/`** (new, untracked) — a patched vendor copy of
  the `speexdsp` PyPI package (0.1.1, by Yihui Xiong). **Why vendored**:
  PyPI's sdist ships a SWIG-2.0.11-era pre-generated `speexdsp.py` that
  imports the `imp` module, removed in Python 3.12. Confirmed our installed
  SWIG 4.3.0 generates clean modern code, but setuptools' build order means
  a freshly-*generated* wrapper never makes it into the packaged wheel
  (`build_py` enumerates `.py` files before `build_ext` would create one).
  Fix: pre-generate the wrapper once (already done, committed in the vendor
  dir as `src/speexdsp.py` + `src/speexdsp_wrap.cpp`) and point `setup.py`
  at that `.cpp` directly instead of the original `.i` file — no SWIG
  invocation needed at build time at all anymore. Wired via
  `pyproject.toml`'s `[tool.uv.sources]`. `uv sync` builds it cleanly.
  `swig` and `libspeexdsp-dev` are now installed on this Pi (via sudo,
  during this session). `swig` is **no longer needed for future builds** of
  the vendored package (the generated wrapper is committed) — but
  `libspeexdsp-dev` still is: `echo_canceller.cpp` includes its headers and
  the extension links against `libspeexdsp` at build time.
- **`src/jaapje/aec.py`**: `apply_software_aec()` + an `EchoCanceller`
  `Protocol` — TDD'd, tested with a `FakeCanceller` (frames near/far PCM into
  fixed-size chunks, delegates to a speexdsp-shaped canceller, drops a
  trailing partial frame, validates equal-length inputs). This part is solid
  and well-tested.
- **`scripts/aec_probe.py`**: new `software-aec` subcommand
  (`task aec-probe -- software-aec`). Captures `near`/`far` PCM in lockstep
  during playback (`_play_and_capture_both`, refactored out of the existing
  `play_and_capture` to avoid duplication), runs it through a real
  `speexdsp.EchoCanceller`, reports hardware-only vs. hardware+software
  echo-margin side by side using the existing `measure_echo_floor` machinery.
  `--frame-size` / `--filter-length` are exposed for tuning.
- **`docs/spike-22-aec-plan.md`**: Robert's manual revert (see "Do not
  repeat" above) — uncommitted, intentional, don't discard it.

**The measurement itself, twice, both essentially null:**

```
task aec-probe -- software-aec --play-seconds 15 --filter-length 2048   # default tail
  hardware-AEC-only floor -32.60 dBFS  margin  11.28 dB  [partial]
  + software AEC floor    -32.63 dBFS  margin  11.25 dB  [partial]
  improvement: +0.03 dB

task aec-probe -- software-aec --play-seconds 15 --filter-length 8192   # 4x tail (512ms)
  hardware-AEC-only floor -39.98 dBFS  margin   2.98 dB  [cancelling]
  + software AEC floor    -40.06 dBFS  margin   2.90 dB  [cancelling]
  improvement: +0.08 dB
```

**Working hypothesis for why (not confirmed): the probe's own methodology,
not the algorithm.** This probe captures `near`/`far` via a blocking Python
`stream.write()`-then-`stream.read()` loop. That's fine for capturing what
arrives (proven — it's how the original hardware-AEC fix was measured), but
it gives no guarantee about *consistent* timing between what's written and
what's later read back — Python scheduling jitter, PortAudio's internal
buffering, `exception_on_overflow=False` silently tolerating drops. An
adaptive filter (speexdsp's AEC) can tolerate a *fixed* unknown delay within
`filter_length` — quadrupling the tail length and seeing no change is
evidence *against* "the tail is just too short," and mildly suggestive of a
*jittering* (not fixed) delay, which no filter length fixes, since the
filter is trying to learn a moving target. The production pipeline doesn't
have this problem the same way: `_start_full_duplex`'s PyAudio
`stream_callback` gets input and output handled by the driver at precise
hardware-clocked intervals in one invocation — much tighter than this quick
offline loop.

**This has not been tested.** The natural next step is prototyping against
the real callback path (or some other tighter-sync capture method) rather
than trusting this offline probe's null result as final. Don't conclude
"software AEC doesn't help" from this alone.

---

## Untried, cheap alternatives — worth trying before/alongside the callback prototype

Found by reading `xvf_host --list-commands`'s verbatim firmware descriptions
this session (not in `xvf3800-notes.md` yet — worth adding once tried).
Single `xvf_host PARAM value` calls, no code, no sudo:

```
PP_ATTNS_MODE      0     "Additional reduction of AGC gain during non-speech." Currently OFF.
PP_DTSENSITIVE     0     Valid range [0..5, 10..15]. Two-digit values (10-15):
                         "for robustness, an extra near-end speech detector is used."
                         Currently single-digit 0 — that detector has never been enabled.
PP_FMIN_SPEINDEX   1300  "In case of double talk, frequencies below SPEINDEX are more
                         suppressed than frequencies above SPEINDEX." Seeed's factory
                         default — firmware docs explicitly say this "needs to be tuned
                         for a specific device," and never has been on this board.
```

`PP_DTSENSITIVE`'s near-end speech detector is the most directly on-point —
its stated purpose is distinguishing real near-end speech from echo "for
robustness," which is exactly this spike's failure mode, untested. Cheap to
try: change one parameter, re-run `task aec-probe -- echo-floor` and/or a
live C1 measurement with a chosen `--barge-in-rung`.

Also relevant, not yet measured: how large is the gap between the residual
and *real* (not TTS) speech at various distances/volumes from this specific
mic array — the ~33 dB figure quoted in the session was inferred from the
TTS reference level, not measured directly from Robert's voice.

---

## Also still open from before (unchanged, see original spike doc)

C4 (cold-boot persistence, needs a power-cycle), C3 (barge-in success rate,
moot until some rung passes C1), rung 3 (wake-word-only, needs
`wake_word.py` wired into the live callback — separate spike), Phase C's
unvetted AGC/ASR-gain leftovers (`PP_AGCGAIN`/`PP_AGCMAXGAIN`/`AEC_ASROUTGAIN`).

---

## Exact repo state (check before doing anything)

```
git log --oneline main..HEAD
  af0f5e2 refactor(aec): address code-review findings from the Phase E commit
  3ce4339 feat(aec): build Phase E BargeInPolicy, measure C1, conclude turn-gated ships
  b05ec22 docs: simplify project guidance in CLAUDE.md
  3140276 refactor(aec): address code review findings
  5bd4861 fix(aec): restore the XVF3800 echo-canceller's reference signal

git status --short
  M docs/spike-22-aec-plan.md      # Robert's manual revert — keep it
  M pyproject.toml                  # speexdsp dependency + [tool.uv.sources] + ruff exclude "vendor"
  M scripts/aec_probe.py            # software-aec subcommand + _play_and_capture_both refactor
  M src/jaapje/aec.py               # apply_software_aec + EchoCanceller Protocol
  M tests/test_aec.py               # 3 new tests for apply_software_aec
  M uv.lock
  ?? vendor/                        # vendor/speexdsp-python/, patched, see above
```

`task check` was green before this uncommitted work; re-run it before
committing anything (`task lint && task typecheck && task test && task test-audio`
— vendor/ is excluded from ruff, not in pyright's include list, builds via
`uv sync`). This uncommitted state is real, working code (probe runs, tests
pass) attached to an inconclusive measurement — not broken WIP. Whether to
commit it now (as "infrastructure built, measurement inconclusive, here's
why") or keep iterating first is a judgement call for whoever picks this up;
either is defensible, but don't lose Robert's doc revert either way.

---

## Suggested skills

- **`mattpocock-skills:diagnosing-bugs`** — good fit for the "why is the
  offline probe null" question specifically; it's exactly a hard-bug
  diagnosis loop (real symptom, plausible-but-unconfirmed hypothesis, needs
  a controlled experiment to isolate cause).
- **`mattpocock-skills:tdd`** — if the callback-based prototype needs new
  pure logic (e.g. a jitter-tolerant buffering/alignment strategy), same as
  `BargeInPolicy` and `apply_software_aec` this session — agree the seam with
  Robert first.
- **`mattpocock-skills:code-review`** — after any further commits; the
  two-axis (Standards/Spec) review caught real, worthwhile findings on the
  Phase E commit this session (both fixed). Needs a resolvable git ref —
  commit before invoking.
- **`mattpocock-skills:grilling`** — worth considering before committing to
  the callback-prototype approach vs. trying the cheap `PP_DTSENSITIVE`/etc.
  knobs first; it's a real fork with different costs, and stress-testing the
  choice before investing hours beats discovering the wrong one after.

Caveat, unchanged from before: `/handoff`, `/implement`, and
`/setup-matt-pocock-skills` carry `disable-model-invocation` — Robert must
type them himself. `tdd`, `code-review`, and `diagnosing-bugs` were
successfully agent-invoked this session (or are the same kind as ones that
were).

---

## Verification commands

```bash
export PATH="$HOME/.local/bin:$PATH"
task check                                            # lint + pyright strict + tests + audio smoke

task aec-probe -- echo-floor --play-seconds 30                        # A1, hardware-only baseline
task aec-probe -- software-aec --play-seconds 30 --filter-length 8192 # this session's new probe

uv run python -m jaapje --input-device XVF3800 --output-device XVF3800 \
  --barge-in-rung full --vad-start-sensitivity low --vad-prefix-padding-ms 400
  # live barge-in test — needs Robert in the room, talking then going quiet.
  # Log lines to grep: "Onderbroken" (false/real interrupt), "Gebruiker zei" (transcription)
```

No secrets involved anywhere in this session's work. `.env` holds
`GEMINI_API_KEY`; never print it.
