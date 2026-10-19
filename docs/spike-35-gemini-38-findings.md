# Spike #35: opt-in Gemini 3.8 Live findings

**Research date:** 2026-10-19  
**Scope:** Official documentation and SDK-source research, followed by a real-device comparison. The initial trial kept `gemini-3.1-flash-live-preview` as the default. After reviewing the results, the operator explicitly requested `gemini-3.8-live` as the new default; this is not the separate Extended Thinking model.

## Documented migration contract

Google's [3.8 Live model/migration guide](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live) (updated 2026-09-15) and [Live model comparison](https://ai.google.dev/gemini-api/docs/live-api/capabilities#model-comparison) establish:

| Concern | Baseline: `gemini-3.1-flash-live-preview` | Trial: `gemini-3.8-live` |
| --- | --- | --- |
| Function execution | Synchronous/sequential only; the model waits for the tool response. | Defaults to asynchronous `NON_BLOCKING`; explicitly set `behavior: BLOCKING` on every function declaration to preserve synchronous tools. |
| Thinking setup | Supports `thinkingLevel`; documented default is `minimal`. | Omit `thinking_level` **and** `thinking_config`; configurable thinking level is unsupported despite interleaved reasoning being supported. |
| Proactive audio | Unsupported; omit configuration. | Permanently enabled; setting `proactive_audio: false` returns an error. |
| Affective dialogue | Unsupported; omit configuration. | Removed; omit `enable_affective_dialog`. |
| Response | Native audio uses `AUDIO`; use output audio transcription for text. | `AUDIO` is the supported response modality; use output audio transcription for text, not an added `TEXT` response modality. |
| Turn coverage default | `TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO`. | `TURN_INCLUDES_AUDIO_ACTIVITY_AND_ALL_VIDEO`. |
| Client content | Explicit `user`/`model` roles; `turn_complete=true` interrupts generation. | Same lifecycle support; `turn_complete=true` unconditionally interrupts generation; without turn completion the server waits for subsequent messages. |

The [baseline migration guide](https://ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-live-preview#migrating-from-gemini-25-flash-live) independently documents its synchronous-only tool behavior, unsupported proactivity/affective configuration, and turn-coverage default. The documentation establishes synchronous behavior for the baseline, but does **not** separately certify that explicitly sending the `BLOCKING` declaration field is accepted by that model; distinguish baseline setup acceptance from a documented behavioral guarantee.

Keep `TURN_INCLUDES_ONLY_ACTIVITY` explicit for Jaapje rather than inheriting model defaults. The [SDK enum](https://github.com/googleapis/python-genai/blob/v2.31.0/google/genai/types.py) defines it as including activity since the last turn and excluding inactivity such as silence. It is not a switch to disable 3.8's mandatory proactive audio. Do not substitute `gemini-3.8-live-extended-thinking`: the comparison says that model supports async tools only and does not support blocking mode.

**Documentation inconsistency:** The generic [tool guide](https://ai.google.dev/gemini-api/docs/live-api/tools#asynchronous-function-calling) still says function calling is sequential by default and its overview omits 3.8; generic capabilities examples still show optional proactive/affective settings. For 3.8, follow the newer, explicit model migration guide and comparison instead. Generic SDK enum comments about turn-coverage defaults likewise do not override model-specific defaults.

## Audio and turn behavior

The [Live capabilities audio-format specification](https://ai.google.dev/gemini-api/docs/live-api/capabilities#audio-formats) specifies raw, little-endian, 16-bit PCM for Live audio, 24 kHz output, and native 16 kHz input. Other input sample rates are supported through server resampling when the actual rate is declared in the Blob MIME type, for example `audio/pcm;rate=48000`. Thus 48 kHz microphone input does not, by itself, require a new client resampler for 3.8. Google's [tool example](https://ai.google.dev/gemini-api/docs/live-api/tools#function-calling) configures output WAV playback as one channel, two bytes per sample, 24 kHz. These are API/documented format facts, not evidence of a successful local microphone/speaker trial.

The [proactive-audio description](https://ai.google.dev/gemini-api/docs/live-api/capabilities#proactive-audio) says the model can decide **not to respond** when content is irrelevant. It does not promise a reply to every detected speech turn, document a deterministic relevance threshold, or demonstrate whether Dutch addressed speech, room speech, echo, or brief utterances will be ignored. For 3.8 this behavior cannot be disabled through `proactive_audio: false`.

The [VAD guide](https://ai.google.dev/gemini-api/docs/live-api/capabilities#voice-activity-detection-vad) says detected interruptions cancel ongoing generation; clients should stop playback and clear queued audio on `interrupted`. Pending function calls can also be canceled. The [wire reference](https://ai.google.dev/api/live#bidigeneratecontentservercontent) distinguishes `generationComplete` from `turnComplete`: a playback-related delay can separate them, and interrupted turns do not emit `generationComplete`. Audio input, audio output, transcription, and turn completion must not be treated as one interchangeable signal. The model comparison also warns that a server event can contain multiple content parts, which all need processing.

The [generic session limitations](https://ai.google.dev/gemini-api/docs/live-api/capabilities#session-duration) state 15 minutes for audio-only sessions and two minutes for audio+video, extendable using [session-management techniques](https://ai.google.dev/gemini-api/docs/live-session). Both [model pages](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-live) list 131,072 input tokens and 65,536 output tokens. These are documented limits, not measured disconnect thresholds or a guarantee that this project's session/resumption configuration reaches them.

## Python 3.14 and SDK evidence

- The official repository's [latest release API](https://api.github.com/repos/googleapis/python-genai/releases/latest) identified [google-genai v2.31.0](https://github.com/googleapis/python-genai/releases/tag/v2.31.0), published 2026-10-14, when consulted on 2026-10-19.
- Its [version-pinned package metadata](https://github.com/googleapis/python-genai/blob/v2.31.0/pyproject.toml) declares Python `>=3.10` and explicitly includes the Python 3.14 classifier. This is direct upstream evidence for the requested Python 3.14 / google-genai 2.x runtime, not a local installation or service-compatibility test.
- Its [version-pinned schema source](https://github.com/googleapis/python-genai/blob/v2.31.0/google/genai/types.py) includes `Behavior.BLOCKING`, `FunctionDeclaration.behavior`, `TurnCoverage.TURN_INCLUDES_ONLY_ACTIVITY`, and `LiveConnectConfig`. `BLOCKING` is documented as waiting for the function response before continuing; the declaration field is supported by `BidiGenerateContent`.
- The [official connection example](https://ai.google.dev/gemini-api/docs/live-api/capabilities#establishing-a-connection) uses `from google import genai`, `client.aio.live.connect(model="gemini-3.8-live", config=...)`, and `response_modalities=["AUDIO"]`.
- **No minimum SDK version established:** the examined migration/connection documentation does not specify the first google-genai release supporting this model/configuration. Version 2.31.0 is inspected upstream evidence, **not** an inferred minimum, and this research does not claim all 2.x versions work. Local locked-version serialization and API setup acceptance require separate evidence.

## Current pricing and quota guidance

The [Gemini Developer API pricing table](https://ai.google.dev/gemini-api/docs/pricing) currently groups **Gemini 3.8 Live, Gemini 3.8 Live Extended Thinking, and Gemini 3.1 Flash Live Preview** under one Standard price table. Paid-tier rates are USD:

| Modality | Input per 1M tokens | Output per 1M tokens |
| --- | ---: | ---: |
| Text | $0.75 | $4.50, including thinking tokens |
| Audio | $3.00; also quoted as $0.005/min | $12.00; also quoted as $0.018/min |
| Image/video | $1.00; also quoted as $0.002/min | Not listed |

The same table lists free-tier input/output as free of charge, with content used to improve Google's products on free tier and not on paid tier (subject to linked terms). Search grounding has 5,000 free search requests/month shared across Gemini 3 and newer models, then $14/1,000 requests; Google notes one submitted request may produce multiple billable search queries. This is a published tariff, not a measured Jaapje cost: actual usage, context, modality mix, tool interaction, and silence handling must be established separately. Do not infer trial access from free-tier pricing alone.

The [rate-limit guide](https://ai.google.dev/gemini-api/docs/rate-limits) (updated 2026-10-15) says limits are per **project**, not API key, vary by model/tier/account status, and are not guaranteed capacity. It directs users to their authenticated [AI Studio active rate-limit page](https://aistudio.google.com/rate-limit?timeRange=last-28-days) rather than publishing a numeric Live-model RPM/TPM/concurrent-session table. RPD resets at midnight Pacific time. Preview/experimental models generally have tighter limits.

Published spend-based limits, **where applicable depending on billing history/account standing**, are $10 per rolling ten minutes (Tier 1), $50 (Tier 2), and $200 (Tier 3); free tier is N/A. Hitting one returns `429 RESOURCE_EXHAUSTED`. These are general spend limits, **not** 3.8 Live session quotas. Numeric project-specific 3.8/baseline RPM, TPM, daily limits, concurrent-session limits, and access entitlement remain unverified here; do not borrow numbers from old model tables or another project's tier.

## Evidence boundary

This research establishes no real-device observations: no acoustic quality, Dutch intelligibility, echo response, barge-in latency, tool/audio continuity, proactive-silence rate, or billing measurement. Network/model-access probes can establish setup acceptance and protocol behavior only; they cannot establish those hardware results. The implementation's exact locked SDK behavior, project quotas/access, and actual hardware comparison must be reported separately with their own observations. No raw audio, transcripts, or credentials were recorded for this documentation research.

## Observed implementation and access

The following observations are local evidence from 2026-10-19, not promises from the documentation above.

- Installed **Python 3.14.5 / google-genai 2.18.0**, matching `uv.lock`. Both model setup requests received a server `setup_complete` acknowledgement with the full configuration below, including explicit `BLOCKING` on all three tools. **No SDK/dependency/lock change was needed.** The upstream 2.31.0 research is not a requirement to upgrade.
- Selection precedence: `--model`, then `JAAPJE_GEMINI_MODEL` (exported environment takes precedence over `.env`), then the code default. A throwaway CLI-parser smoke exercised all three cases. The default was the baseline during the trial and changed to 3.8 afterward by explicit operator request. Arbitrary model names are passed through, not silently mapped to a different model.
- Rejected setup logs model, exception type, and provider reason with the configured API key redacted. HTTP 400/401/403/404, Live close 1007/1008, and SDK configuration `ValueError` stop after cleanup; transient quota/transport failures keep the existing reconnect policy. No fallback model is selected.
- Real negative smoke: `--model jaapje-issue35-nonexistent` received `APIError` **1008**, “not found for API version v1beta, or ... not supported for bidiGenerateContent”; process exited **1**, without starting capture. The SDK translates setup websocket closes into `APIError`, so HTTP-only error classification would miss this failure.
- Regression coverage exercises permanent versus transient setup failures, cleanup of both SDK client handles, absence of capture on rejection, and credential redaction. An initially failing regression exposed cancellation swallowing a rejected setup when shutdown was signalled before cleanup; signalling only after cleanup preserves the original error and nonzero exit.

## Real-device comparison

### Setup and protocol

The operator explicitly authorized microphone recording and speaker playback before the sessions. Same Pi and XVF3800 input/output, selected by name, resolving to device 1 / ALSA `hw:3,0`. Static preflight passed firmware **2.0.9**, host revision `e4c2073e1470180746580a6ba5468c9bf45026e1`. Speaker volume was not changed by the commands; the operator was instructed to keep the room and volume unchanged. Physical volume, distance, and background SPL were not independently measured.

Common configuration:

- `personality.txt`, SHA-256 `f1417dedbe91d14931e46c162bf84fe4b9e69356a3c6ff3ed45c32d90aa932ca`; output gain **1.0**, debug off.
- Gate **−26 dBFS / 600 ms window / 280 ms active / 800 ms pre-roll**, explicitly passed on both commands.
- Server VAD low start/end sensitivity, **400 ms** prefix padding, **600 ms** silence; `TURN_INCLUDES_ONLY_ACTIVITY`.
- `AUDIO` response modality, input and output audio transcription enabled; no thinking/proactivity/affective fields, client-content updates, video, or new scheduling logic.
- ASR channel 1, mono PCM16 **16 kHz**, **640-sample / 40 ms** capture. Received model audio **24 kHz** (observed directly in the later timing samples); existing streaming resampler renders **16 kHz**, duplicated to stereo for the shared XVF3800 stream/AEC reference.
- All three function declarations explicitly `BLOCKING`. Existing handler execution and response correlation by function `id` and `name` unchanged.
- `--no-transcripts`; no PCM/audio files or persistent application transcript files created. Terminal/tool-session history did contain conversation text; this is not a claim that no transcript exists anywhere.

The two main commands differed only in model:

```bash
task start -- --model gemini-3.1-flash-live-preview \
  --input-device XVF3800 --output-device XVF3800 \
  --gate-threshold-dbfs -26 --gate-window-ms 600 \
  --gate-min-active-ms 280 --gate-preroll-ms 800 --no-transcripts

task start -- --model gemini-3.8-live \
  --input-device XVF3800 --output-device XVF3800 \
  --gate-threshold-dbfs -26 --gate-window-ms 600 \
  --gate-min-active-ms 280 --gate-preroll-ms 800 --no-transcripts
```

Each main session exercised an introduction with Marjolein/'s-Hertogenbosch, current time, NOS news, a long Delft-history reply, and a second long history request interrupted with a sustained “Wacht even Jaapje, ik wil iets anders vragen.” The second history request was actually about Zoetermeer on both models. Requested two-minute replies were not verified to last two minutes. Prompts were spoken live, not replayed from identical recordings; speech timing and wording were not perfectly controlled.

### Listening and runtime observations

Counts below cover the main five-prompt comparison only, not setup probes, reconnect smokes, or later timing sessions.

| Observation | Baseline | Gemini 3.8 Live |
| --- | --- | --- |
| Main process interval (local log time) | 12:43:44–12:50:01; 376.541 s runtime | 12:50:21–12:54:05; 223.937 s runtime |
| Dutch two-way speech | Operator: things went fine, including step-5 barge-in | Operator: “everything OK” |
| Long reply | Operator reported roughly **10 s garbled audio** halfway through Delft answer | No garbling reported; not a guarantee of lossless playback |
| Local playback overflows / discarded bytes | **75 / 536,320** | **5 / 55,360** |
| Confirmed playback underruns | **0** | **3** |
| Capture delivery gaps / callback status events / audio cleanup failures | **0 / 0 / 0** | **0 / 0 / 0** |
| User-confirmed intended sustained barge-in | **1** | **1**, based on operator's overall success report |
| Other interruption events | **1 unclassified**, near the next history question; not labelled self-echo without user confirmation | **0 additional observed** |
| User-confirmed false/self-echo interruptions | **0 reported**; one event above remains unclassified | **0 reported** |
| Gate confirmation PCM duration | **320 ms** | **360 ms** |
| `get_time` handler and spoken text | Returned 12:46; output transcription said 12:46 | Returned **12:51**; output transcription said **12:50** |
| `get_news` handler and spoken text | NOS HTTP 200, returned headlines reflected in output transcription | NOS HTTP 200, returned headlines reflected in output transcription |
| AEC convergence | After **5.040 s** rendered model audio | After **5.03025 s** rendered model audio |
| SIGINT | Exit **0**, capture/playback closed | Exit **0**, capture/playback closed |

Both input and output transcription appeared in the terminal. Marjolein was retained in both introduction transcripts; baseline retained 's-Hertogenbosch while 3.8's transcript used Den Bosch. Both misrecognized the assistant's name in some input text. Without retained source audio, actual spoken-word ground truth is unavailable: this is not a word-error-rate comparison or proof that a changed place name was an ASR mistake.

Gate PCM duration is **not** speech-onset-to-speaker-silence latency. The user confirmed interruption success; no acoustic stop-latency measurement was made. Long-reply overflows discarded queued PCM under the existing bounded-buffer policy (`playback.py:InterruptiblePCMBuffer.append` retains the newest frames). **[INFERENCE]** Those losses can explain the reported baseline garbling, but no synchronized waveform establishes causation. The runtime defect affects both models and was not hidden by changing buffer/gate settings for 3.8.

Tool invocation success does not imply faithful use: 3.8's one-minute time discrepancy means the acceptance criterion “results are used correctly” is **not fully met**. Weather remains the existing unavailable-information stub; no real weather service was added or claimed.

### First-response timing

A separate fresh session per model used the same question, “Wat is de hoofdstad van Frankrijk?”, and common settings above. A throwaway wrapper observed the last capture callback timestamp whose 40 ms ASR frame reached −26 dBFS and the first playback callback reporting emitted model bytes. It did not change the gate, VAD, resampler, or convergence observer. It printed only the timing result and observed model sample rate; it retained no PCM.

| Evidence | Baseline | Gemini 3.8 Live |
| --- | --- | --- |
| Last-loud-capture → first-rendered-model proxy, **n = 1** | **1,801.674 ms** | **1,284.719 ms** |
| Operator perception, no stopwatch | Reply felt immediate | Quick enough; perhaps less than a second later than baseline, not worth fussing about |
| Received model audio rate | **24,000 Hz** | **24,000 Hz** |
| Timing-session shutdown | SIGINT exit **0**, streams closed | SIGINT exit **0**, streams closed |

The instrumented proxy and perception do not establish the same ordering. Threshold-based speech endpoints, 40 ms callback quantization, generated leading silence, device/output buffering, network/server variation, and one sample per model prevent a latency-superiority claim. **Physical first-audible latency was not measured with a stopwatch or external acoustic recording.**

An earlier timing attempt was stopped at the operator's request and excluded from this comparison. It ran about **1,202 s**, reconnected twice after provider GoAway, recorded **65 capture delivery gaps**, and surfaced a **session-close cleanup timeout** on stop; streams nevertheless closed and the process exited 1. This baseline-only interrupted attempt is not a 3.8 regression or a valid paired latency sample. The retries were explicitly reauthorized and bounded to 90 s, then stopped manually after each answer.

### Session boundaries and resource ownership

Separate bounded, real-XVF3800/real-Gemini smokes used the production startup, sender, and cleanup, replacing only the receiver with a two-second normal-completion trigger to force a session boundary. Both selected models established two sessions with distinct capture bridges:

| Capture delivered within each 2 s session | Baseline | Gemini 3.8 Live |
| --- | ---: | ---: |
| First session | 50 frames | 50 frames |
| Second session | 49 frames | 50 frames |

Both smokes exited 0 with streams closed and zero audio cleanup failures. This checks real capture restart rather than inferring it from the `connected` flag. Issue #33 is closed; its old capture-restart defect did not appear in these smokes. These forced normal boundaries do not simulate an involuntary network failure or prove resumed conversational context. The excluded baseline timing attempt additionally observed actual GoAway reconnects, with the timeout caveat above.

## Recommendation and remaining limits

**Initial engineering recommendation: continue evaluating; retain the baseline default. Operator decision after reviewing the trial: make `gemini-3.8-live` the default.** The change is explicit, not a fallback or a claim that the trial established superiority. Model selection still permits rollback to `gemini-3.1-flash-live-preview`; the SDK and audio configuration remain unchanged.

Continuing evaluation is warranted: both models lost long-reply PCM, 3.8 misstated a tool-returned time, and the paired acoustic/latency sample is too small. No controlled TV/background-noise test, independent speaker-volume/SPL measurement, fixed server-revision observation, or production acoustic qualification was performed. Silence intervals produced no reported unsolicited replies, but mandatory proactivity is not thereby qualified against background speech or residual echo.

Project-specific quota and billing-dashboard figures were not available through the API key/probes. The runtime decoder omits provider usage events, so no measured token total or actual charged cost is available; process durations and the published rates above are not invoices. Setup acceptance establishes this key's access **at trial time**, not future quota/capacity. Check authenticated AI Studio before extended trials, and include the excluded long baseline session when reconciling usage.

Rollback is explicit, including when `.env` selects 3.8:

```bash
task start -- --model gemini-3.1-flash-live-preview --input-device XVF3800 --output-device XVF3800
```

Issue #35 was closed as a completed spike by maintainer decision after explicitly selecting 3.8 as the default and accepting the response-delay comparison as sufficient for this trial. Its unchecked acceptance items remain an honest record of the measurement/fidelity limits, not retrospective passing claims. Tool-result discrepancy detection continues in [#40](https://github.com/rbrtrbrt/jaapje/issues/40); playback pacing/backpressure/overflow policy continues in [#41](https://github.com/rbrtrbrt/jaapje/issues/41). Closing this model spike does not certify acoustic qualification or resolution of the documented baseline session-close timeout.

## Final verification

- `task check` passed: Ruff, strict Pyright (**0 errors/warnings**), **278 pytest tests**, and the real audio HAL smoke.
- Audio smoke captured **96,000 bytes in 3.01 s** and completed both test tones; `HAL test geslaagd!`. ALSA/JACK device-enumeration warnings were present but did not prevent success.
- The suite still reports the installed SDK's Python 3.14 `_UnionGenericAlias` deprecation warning. No SDK upgrade was made just to suppress it.
- Model-selection precedence, real rejected-model nonzero exit, paired listening/timing, and real reconnect/capture scenarios above were exercised in addition to the suite. Throwaway timing/reconnect wrappers were removed; no production instrumentation or audio files remain from them.

## Follow-through: default selection and discrepancy monitoring

The operator explicitly selected 3.8 as the default after reviewing the findings. Both the CLI's unset-model path and `JaapjeAgent`'s constructor now select `gemini-3.8-live`; an environment override or explicit `--model gemini-3.1-flash-live-preview` still wins. A fresh Live setup using the constructor default received `setup_complete`, with zero audio/turns sent. The CLI/default/override smoke and `task check` passed after this change (278 tests plus the real audio HAL smoke); no SDK upgrade or audio-policy change was made.

Requested tool-result fidelity monitoring is tracked in [issue #40](https://github.com/rbrtrbrt/jaapje/issues/40), added to the Jaapje project board as Todo / needs-triage. It covers result/reply correlation, Dutch factual claims, explicit tolerances, inconclusive outcomes, interruption boundaries, and non-blocking diagnostics. The one-minute clock mismatch is distinct from the sub-second perceived response-latency difference; detection is requested, not implemented by the default-model change.

### What “playback storage overflow” means

This is a bounded **RAM queue**, not a full SSD/SD card. During the trial, `audio.py` permitted 30 seconds of queued mono hardware-rate PCM: 16,000 samples/s × 2 bytes/sample × 30 s = **960,000 bytes**. A response could exceed 30 seconds without overflowing if playback drained it as fast as it arrived. Overflow occurred when received/resampled audio got more than 30 seconds ahead of physical playback.

`InterruptiblePCMBuffer.append()` currently keeps the newest audio and discards the oldest unplayed frames when the queue fills. That bounds memory/latency but loses words and introduces discontinuities. A deterministic smoke filled the queue, appended one more second, and verified that the oldest **32,000 bytes** disappeared while capacity remained fixed. A bigger buffer delays the threshold but does not resolve sustained producer/consumer imbalance; a production remedy needs an explicit pacing/backpressure or playback-overflow policy, not an unlimited queue.

The observed discarded-byte totals correspond to **16.76 seconds of PCM** for the baseline and **1.73 seconds** for 3.8. These are cumulative lost-audio equivalents, not the length of one continuous dropout, the user-reported garbling duration, or proof of its sole cause. An underrun is the opposite problem: the speaker needs audio before more arrives; the main 3.8 trial recorded three. Neither type of event was fixed or suppressed here.

### Subsequent operator decision: 50 MB queue

After reviewing the allocation and tradeoffs, the operator explicitly requested a **50 MB (50,000,000-byte)** playback queue. The fixed byte budget replaces the duration-derived 960,000-byte limit and is preallocated per `AudioHAL`. At the current 32,000 bytes/s mono format, capacity is **1,562.5 seconds (26 min 2.5 s)**. Hardware format, resampling, interruption, and overflow retention behavior are unchanged. The trial observations above were measured with the old capacity, not this larger queue; [issue #41](https://github.com/rbrtrbrt/jaapje/issues/41) remains open for a deliberate pacing/backpressure/overflow policy.

Verification of the larger bound measured **50,000,057 bytes** for the preallocated bytearray and exercised exact-fill retention, over-capacity oldest-frame discard, and interruption clearing. The existing AEC convergence overflow test now uses an explicit small queue instead of assuming the old production capacity. Both device-mode variants passed, followed by `task check`: lint, strict types, **278 tests**, and the real audio HAL smoke.
