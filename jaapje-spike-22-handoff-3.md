# Handoff — spike #22 (AEC barge-in), continuing past six C1 measurements

**Written**: 2026-08-05, end of a long session (continues from
`jaapje-spike-22-handoff-2.md`, also in this repo's root — that one is now
stale; this one supersedes it)
**Repo**: `/home/robert/jaapje` — branch `spike-22-aec-plan`, 13 commits
ahead of `main`, all this session's work is committed. Working tree has
exactly one change: `personality.txt`, edited live by Robert himself during
a test session (not mine, do not touch/revert it — see "What's uncommitted"
below).
**Next focus**: build a *streaming* software-AEC integration into the
production audio callback path — proposed, agreed in principle, not yet
started. See "Where this session left off."

---

## Read these first, in order

1. `docs/spike-22-aec-plan.md` §0 (Status line) and §0.4-§0.8 — everything
   measured this session, in full detail with real numbers. Don't
   re-derive these; they're real, hardware-measured, and Robert-confirmed.
   §0.1-§0.3 are the *previous* session's three C1 failures (already known
   before this session started).
2. `git log --oneline main..HEAD` and read commit messages top-to-bottom —
   they carry full reasoning for each change, in order. Particularly:
   `8e4992c` (probe-methodology diagnosis), `f6630a7` (a real mistake this
   session made and fixed — see "Do not repeat" below), `ee43182`
   (onset-timing instrumentation), `74def5d` (a real `AudioHAL` bug fix).
3. This document's "Do not repeat" section.
4. Your own memory: `spike-22-barge-in-status.md` (updated this session — the
   compressed current-state summary), `require-independent-confirmation-for-
   ambiguous-measurements.md` (updated with a sharp new example),
   `alert-before-live-audio-tests.md` (new this session).
5. `AGENTS.md`'s Architecture section (the `AudioHAL` paragraph), updated
   this session to match.

---

## The one-line state

Hardware AEC works. Barge-in still doesn't ship — **six** live C1
measurements now (three from before, three new this session, one being a
clear regression), all fail. Software AEC exists and is unit-tested but has
only ever been proven in *offline batch* mode; a live *streaming*
integration into the real audio path is the agreed next step, not started.

---

## Do not repeat: the mistake this session made

Early this session, the previous handoff (`jaapje-spike-22-handoff-2.md`)
claimed *"Robert manually reverted [an overclaiming] edit... visible in the
file; not yet reconciled."* I initially took that claim at face value and
preserved the "reverted" text when committing — but I never actually
verified it against git history. Robert later said *"I did not do a manual
revert (I think)."* Checking `git log -p 3ce4339` and `git show af0f5e2`
showed the accurate text ("C1 measured and failed... confirmed") was
committed in `3ce4339` and never touched by any later commit — the
"unmeasured" wording only ever existed as an *uncommitted* working-tree
edit that got folded into my own commit (`8e4992c`) without me checking it
against the rest of the document. **The previous handoff's account of its
own session's events was not reliable, and I propagated it uncritically.**

**Lesson: verify claims about *what happened* (who edited what, why) against
actual git history before repeating them — including claims in a handoff
document you were told to trust.** A handoff's job is to save you
re-deriving *findings*; it is not itself ground truth about process. Fixed
in `f6630a7`.

Related, smaller pattern that recurred correctly this time (i.e. don't
introduce this mistake either): two live test sessions this session
produced *zero* transcriptions/interrupts because Robert wasn't actually
in a live conversation when the timer ran (once before the alert protocol
existed, once — separately — from bad timing). Both were explicitly
discarded as "no data," not misread as "zero false interrupts = great
result." That's the same muted-speaker-looks-like-perfect-AEC trap
`spike-22-aec-plan.md` §6/§12 warn about, just in the C1 domain instead of
A1's. Keep doing that.

---

## Working mode — HITL, with one new rule this session

Same base mode as before (ask Robert for `sudo`/physical actions;
independently confirm ambiguous audio/transcript evidence — see the memory
files, not repeated here). **New this session, at Robert's explicit
request:** before starting any live Jaapje session that needs him to
actually talk to it, play an audible chime through the XVF3800 and wait for
his typed confirmation before starting the timed measurement. He is
physically in the room during these sessions but not always paying
attention. See `alert-before-live-audio-tests.md` for the pattern (uses
`AudioHAL` + `jaapje.test_audio.generate_tone`, output device set to the
XVF3800 by name). This does not apply to offline/background probes
(`task aec-probe -- echo-floor`) that don't need his real-time
participation.

---

## What happened this session, in commit order

Full detail is in each commit message and the doc sections they touch —
not re-explained here.

1. `8e4992c`, `2812e53` — committed the previous session's uncommitted
   software-AEC infrastructure (`apply_software_aec`, vendored `speexdsp`,
   the `aec_probe.py software-aec` subcommand), plus a diagnosis (§0.4) of
   why its offline measurement was a near-null +0.03/+0.08 dB: synthetic
   tests falsified "the wrapper is broken" and weakened "SNR too low";
   a fresh real hardware capture reproduced the null result and showed a
   genuinely time-varying (not fixed) near/far correspondence in the
   offline probe's blocking capture loop — a probe-methodology artifact,
   not evidence against the algorithm.
2. `f6630a7` — the git-history-verification fix described above, plus two
   other stale "Still open" bullets found while auditing (ALSA card-index
   claim already fixed in code; Phase A's A2 status).
3. `71c1b66` — §0.5: `PP_DTSENSITIVE` (XVF3800 near-end speech detector,
   `0`→`10`) tried live. Still fails C1.
4. `ee43182` — added `AudioHAL.seconds_since_playback_start()` (public,
   reads existing `_playback_state()`) and logged it on every
   `sc.interrupted` in `agent.py`, to precisely test Robert's onset-timing
   hunch instead of estimating from proxy timestamps. §0.6: re-ran
   `PP_DTSENSITIVE=10` with the new logging — most false triggers cluster
   under 1 second into the burst, but **so do Robert's own genuine
   barge-ins** — onset timing alone can't separate them.
5. `78e4bdb` — §0.7: `PP_ATTNS_MODE` (`0`→`1`) tried live in isolation.
   Best result of the three knobs (6 confirmed false in ~3:48). Still fails
   C1.
6. `74def5d` — real bug fix, found while building the alert chime:
   `AudioHAL.record()`/`play()` never passed the selected device index to
   PyAudio, so `set_input_device()`/`set_output_device()` silently had no
   effect on those two methods (only the streaming paths respected
   selection). Fixed; `task check` green.
7. `b356810` — §0.8: `PP_FMIN_SPEINDEX` (`1300`→`3000`, an exploratory
   first guess, not a swept value) tried live in isolation. **A clear
   regression** — 20 confirmed false in ~3:48, 2-3x every other
   configuration. Reverted to baseline.

All three firmware knobs are back at their documented baselines right now
(`PP_DTSENSITIVE=0`, `PP_ATTNS_MODE=0`, `PP_FMIN_SPEINDEX=1300` — verified
live via `xvf_host` immediately before writing this handoff). Nothing was
ever saved to flash, so this is also true after a power cycle regardless.

---

## What's uncommitted

- `personality.txt` — **Robert's own live edit, not generated by me.**
  Softens the tone, explicitly removes condescending "do you understand?"
  checking, and changes the "I don't know" behavior to attempt a lookup
  first. This looks like a direct reaction to a real, frustrating moment
  during the `PP_ATTNS_MODE` live test (§0.7) where he told Jaapje *"zou je
  willen stoppen met steeds checken of ik het snap?"* — worth pointing out
  to him if it comes up, but **do not commit, revert, or otherwise touch
  this file** without him asking; it's his in-progress work, unrelated to
  the AEC investigation.
- `jaapje-spike-22-handoff-2.md` (repo root, untracked) — the previous
  handoff. Now superseded by this document. Not committed by either
  session; presumably intentional (a scratch note, not a repo artifact).
  Leave it unless Robert asks to clean it up.

---

## Where this session left off

Robert asked to move past firmware-knob tuning and get the software-AEC
*second stage* actually working, live. I proposed a 4-step plan and he had
not yet confirmed it when this handoff was requested:

1. **TDD a streaming echo-canceller wrapper** (new — the existing
   `apply_software_aec` in `src/jaapje/aec.py` only handles a complete
   pre-recorded buffer in one call; production needs one that holds a
   *persistent* `speexdsp.EchoCanceller` instance across many small
   PyAudio-callback-sized chunks, buffering up to speexdsp's `frame_size`
   as they arrive). Same `FakeCanceller` testing pattern already in
   `tests/test_aec.py`.
2. **Wire it into `AudioHAL._start_full_duplex`'s callback**
   (`src/jaapje/audio.py`): the "far" reference is the exact mono PCM chunk
   already being written to the speaker that callback, before
   `mono_to_stereo` — no new capture needed, it's already right there. The
   "near" is channel 1 of `in_data`. Feed both through the canceller,
   forward the *cleaned* result to `input_callback` instead of the raw
   signal.
3. **Gate behind a new CLI flag** (matching the existing `--barge-in-rung`
   pattern), so default behaviour is untouched and it's easy to A/B.
   Working name: `--software-aec`.
4. **Measure the same way as every knob tonight**: live C1 test with
   `--barge-in-rung full --software-aec`, alert-and-confirm first, compare
   against tonight's best baseline (`PP_ATTNS_MODE`: 6 false in ~3:48).

**Why the production callback path specifically, not another offline
probe**: §0.4's diagnosis found the offline probe's blocking
write-then-read loop produces a near/far correspondence that drifts over
time (no stable lag in real captured data), which defeats an adaptive
filter — but PortAudio's `stream_callback` mode (what `_start_full_duplex`
already uses for everything else) is driven by the hardware clock at fixed
intervals, which should give a *stable*, learnable delay instead. This is
the whole point of building it into the real path rather than fixing the
offline probe.

**Not yet decided**: whether to combine software AEC with `PP_ATTNS_MODE`
(tonight's best knob) once it's built, or measure it alone first — probably
worth measuring alone first, one-variable-at-a-time, matching this
session's practice throughout.

If Robert confirms, start at step 1. If he's redirected to something else
by the time you're reading this, disregard the plan above — it's proposed,
not agreed.

---

## Suggested skills

- **`mattpocock-skills:tdd`** — directly applicable to step 1 above (the
  streaming echo-canceller wrapper is new pure logic with a clear seam,
  same shape as `apply_software_aec`/`BargeInPolicy` earlier this spike).
  Agree the exact interface with Robert before writing tests if anything
  about the design above seems off to you.
- **`mattpocock-skills:diagnosing-bugs`** — this session's diagnosis work
  (§0.4, and really every C1 re-measurement) followed this skill's
  discipline (build a tight loop, rank falsifiable hypotheses, instrument
  precisely). If the streaming integration's first live measurement is
  ambiguous or surprising, use it again rather than eyeballing logs.
- **`mattpocock-skills:code-review`** — used successfully twice this
  session (`8e4992c`'s review caught the broken cross-reference fixed in
  `2812e53`; worth running again after the streaming-AEC work lands).
  Needs a resolvable git ref — commit before invoking.
- **`mattpocock-skills:grilling`** — the previous handoff suggested this for
  the "callback prototype vs. cheap knobs" fork; that fork is now resolved
  (cheap knobs tried, all still fail C1, moving to the callback prototype
  by explicit request) so it's less urgent now, but could still be useful
  before committing to the exact streaming-wrapper design in step 1 if it
  turns out to be more architecturally involved than expected.

Caveat, unchanged from before: `/handoff`, `/implement`, and
`/setup-matt-pocock-skills` carry `disable-model-invocation` — Robert must
type them himself. `tdd`, `code-review`, `diagnosing-bugs`, and
`code-review` were all successfully agent-invoked this session.

---

## Verification commands

```bash
export PATH="$HOME/.local/bin:$PATH"
task check                                            # lint + pyright strict + tests + audio smoke — green as of b356810

export LD_LIBRARY_PATH="$(pwd)/tools/xvf3800"
./tools/xvf3800/xvf_host PP_DTSENSITIVE                # expect 0 (baseline)
./tools/xvf3800/xvf_host PP_ATTNS_MODE                 # expect 0 (baseline)
./tools/xvf3800/xvf_host PP_FMIN_SPEINDEX              # expect 1300 (baseline)

task aec-probe -- echo-floor --play-seconds 30                        # A1, hardware-only baseline
task aec-probe -- software-aec --play-seconds 30 --filter-length 8192 # offline probe — expect near-null, this is diagnosed (§0.4), not a bug to chase

# Live C1-style test (needs Robert: play the alert chime first, wait for his
# confirmation, THEN run this):
uv run python -m jaapje --input-device XVF3800 --output-device XVF3800 \
  --barge-in-rung full
  # Log lines to grep: "Onderbroken" (interrupted, now with "(%.2fs in burst)"),
  # "Gebruiker zei" (transcription). Always get Robert to confirm which
  # transcriptions/interrupts were actually his before writing anything down.
```

No secrets involved anywhere in this session's work. `.env` holds
`GEMINI_API_KEY`; never print it.
