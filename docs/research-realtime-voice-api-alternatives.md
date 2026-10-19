# Research: Real-Time Voice API Alternatives to Gemini Live

**Created**: 2026-08-05
**Context**: Spike #22 ([spike-22-aec-plan.md](spike-22-aec-plan.md)) — hardware
+ software AEC gets residual echo down to the room noise floor by RMS energy
(−0.23 to +1.35 dB margin, `scripts/aec_probe.py`), yet Gemini Live's
server-side VAD/ASR still false-triggers "user started speaking" roughly
every 30-90s during sustained TTS playback, confirmed live with a human
cross-checking every event against real transcripts. §0.3 of that doc
records the one lever tried inside Gemini's own config surface
(`start_of_speech_sensitivity` + `prefix_padding_ms`) — it reduced but did
not eliminate the false-trigger rate. This document asks two questions: (1)
is the underlying mechanism — a low-level echo residual that is
*structurally* speech-shaped, which a level-based measurement can't predict
— a known, named phenomenon elsewhere, and (2) is there a currently-shipping
real-time voice API, including Gemini's own broader feature surface, whose
architecture would actually let Jaapje's existing AEC investment prevent
this, rather than just re-encountering the same failure mode under a new
vendor's logo.

Research date: 2026-08-05. Every non-obvious claim below is sourced inline;
where only a secondary source was found, that is said explicitly.

## 1. Is "quiet echo that still reads as speech to a VAD" a documented failure mode?

No single source states Jaapje's exact framing verbatim, but every
constituent piece of it is independently well documented, from vendor docs,
one production GitHub issue, and the double-talk-detection literature. Taken
together they converge on the same conclusion the spike-22 measurements
already reached.

**Residual echo after linear AEC is not noise-shaped — it's structured.**
WebRTC's AEC3 (the reference open-source AEC used across Chrome, most VoIP
stacks, and countless embedded devices) removes 20-40 dB of echo with its
adaptive linear filter, but what's left over comes from two sources: the
filter's imperfect room model, and *non-linear* effects — loudspeaker
distortion, amplifier and ADC clipping, dynamic-range processing — that a
linear filter cannot model by design regardless of how well it converges
([Switchboard, "How WebRTC AEC3 Works"](https://switchboard.audio/hub/how-webrtc-aec3-works/)).
That's the acoustic story for *why* a residual doesn't just sound like
"quieter version of nothing" — it's a distorted-but-still-recognizable copy
of the far-end signal, which for Jaapje's case is TTS speech.

**Vendors explicitly document that this residual fools VAD/turn-detection,
independent of level.** Deepgram's own barge-in engineering guide states
plainly: *"Echo and background noise can cause false `StartOfTurn` events,
which disrupt the turn lifecycle"* and separately warns that *"aggressive
AEC suppression makes barge-in harder — the system may suppress the
customer's voice along with the echo"*
([Deepgram, Audio Preprocessing & Barge-In](https://developers.deepgram.com/guides/deep-dives/audio-preprocessing-barge-in)) —
i.e. Deepgram's own mitigation is not "cancel harder" (Jaapje already tried
this path via AEC and it plateaus at the noise floor) but application-layer
logic: compare the ASR transcript against the text the agent just spoke via
TTS and discard matches. That is a structural/content-based defense, not a
level-based one — the same conclusion spike-22 §0.2 reached about why an
amplitude gate can't work here.

**Production hardware hits exactly this bug.** A November 2025 GitHub issue
against Espressif's "Echo Ear" speaker/mic reference board, built on OpenAI's
Realtime API, reports the device *"interrupts its own response and begins
replying to itself"* in roughly 90% of interactions, attributed to
insufficient suppression of its own audio output reaching the model's VAD
([espressif/esp-brookesia#70](https://github.com/espressif/esp-brookesia/issues/70)).
This is the same symptom on different hardware and a different vendor's VAD —
evidence that the failure mode is not idiosyncratic to Gemini or to Jaapje's
specific XVF3800 setup.

**The double-talk-detection literature explains why level-only detection was
always going to be insufficient.** The classical Geigel algorithm detects
near-end (user) speech by comparing microphone energy to a scaled estimate
of the far-end (echo) reference — but it's documented to fail whenever the
echo path attenuation is less generous than about 6 dB, and it's known to be
sensitive to near-end noise
([Double-Talk Detection Based on Enhanced Geigel Algorithm, IEEE](https://ieeexplore.ieee.org/document/8751867/)).
That's why the field moved to coherence-based detectors, which compare the
*spectral similarity* between the reference and capture signals rather than
just their levels ([Gänsler & Hansson, "A double-talk detector based on
coherence"](https://www.semanticscholar.org/paper/A-double-talk-detector-based-on-coherence-G%C3%A4nsler-Hansson/41db06165934303b126b72192abc3427f47c79b9)),
and more recently to neural double-talk detectors and joint neural
AEC+detection models that explicitly use learned speech representations
rather than energy thresholds
([Joint Neural AEC and Beamforming with Double-Talk Detection, arXiv:2111.04904](https://arxiv.org/pdf/2111.04904)).
The existence of this entire sub-field is itself evidence that "is this
residual echo or is this a person talking" was never answerable by signal
level alone — which is exactly why Gemini's neural ASR/VAD, built to detect
speech-shaped structure regardless of amplitude, treats Jaapje's attenuated
TTS echo the same way it would treat quiet real speech.

**Terminology note**: this document's search did not turn up an
industry-standard single term for the exact phenomenon (RMS-floor cancellation
≠ VAD-invisible). It appears under "residual echo suppression" (WebRTC/AEC
literature — the acoustic-side term), "double-talk misclassification" or
"false double-talk detection" (the classical DTD literature — the
detection-side term), and, informally, "false `StartOfTurn`" or "the agent
interrupts itself" in vendor voice-agent docs and GitHub issues. Spike-22's
own framing (§0's "a level metric does not imply a structural one") is, as
far as this research found, a reasonable synthesis rather than a term anyone
else has already coined.

## 2. Survey of real-time conversational voice APIs (as of 2026-08-05)

The property that matters for Jaapje, per the framing in the task, is
**who decides "the user started speaking"** — a provider's own raw-audio VAD
(same architecture class as Gemini today, same failure mode expected), or a
mode where the client (which has AEC state, playback state, and could have
its own echo-aware gate) makes or at least gates that call. A secondary,
related axis is **single fused model vs. modular pipeline** — a modular
pipeline (separate ASR/LLM/TTS) is easier to insert a custom gate into
because the "is this a real user turn" decision isn't buried inside one
opaque model.

| Candidate | Full-duplex model type | Turn-taking control | Echo/AEC documentation found |
|---|---|---|---|
| **Gemini Live** (current) | Single speech-to-speech model | **Both** — default is server-side automatic VAD (start/end sensitivity, prefix padding — the lever spike-22 §0.3 tuned), but `RealtimeInputConfig.automaticActivityDetection.disabled=true` + client-sent `activityStart`/`activityEnd` hands turn-taking to the client entirely ([Gemini API, Live API capabilities](https://ai.google.dev/gemini-api/docs/live-api/capabilities); [Live API reference](https://ai.google.dev/api/live)) | None found specific to echo/AEC interaction |
| **OpenAI Realtime API** (`gpt-realtime-2.1` / `-1.5` / mini, GA) | Single speech-to-speech model | **Both** — `server_vad` (energy+silence), `semantic_vad` (content-aware, `eagerness` low/medium/high/auto), or `turn_detection: null` for full manual client control via `input_audio_buffer.commit` + `response.create` ([OpenAI, Voice activity detection](https://developers.openai.com/api/docs/guides/realtime-vad); [OpenAI, Realtime client events](https://developers.openai.com/api/reference/resources/realtime/client-events)) | No AEC built into the API itself — official guidance places the burden entirely on the client ("platform AEC... in browsers... on iOS/Android") ([forasoft, OpenAI Realtime API production guide](https://www.forasoft.com/blog/article/openai-realtime-api-voice-agent-production-guide-2026), secondary source); confirmed failing in production on an open-speaker device with AEC not handled correctly ([espressif/esp-brookesia#70](https://github.com/espressif/esp-brookesia/issues/70)) |
| **Azure AI Foundry Voice Live API** (GA) | Orchestration layer wrapping OpenAI's `gpt-realtime*` and Azure's own models | **Both**, plus more knobs — `server_vad`, `azure_semantic_vad` (content-aware, tuned for noisy environments, multilingual variant available), OpenAI's `semantic_vad` when using a `gpt-realtime` model, or `turn_detection: null` for full manual control (identical mechanism to raw OpenAI Realtime) — settable live via `session.update` | Built-in optional **server-side echo cancellation** (`input_audio_echo_cancellation: {type: server_echo_cancellation}`) and noise reduction, independent of turn detection ([Microsoft Learn, Voice Live API reference 2026-01-01-preview](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/voice-live-api-reference-2026-01-01-preview)) |
| **Amazon Nova (2) Sonic** (Bedrock, GA Dec 2025) | Single speech-to-speech model | **Server-side only** — `turnDetectionConfiguration.endpointingSensitivity` (HIGH/MEDIUM/LOW, a fixed 1.5-2.0s pause-duration dial) is the only exposed control; no documented client override or manual activity-signal mode ([AWS docs, Turn-taking controllability](https://docs.aws.amazon.com/nova/latest/nova2-userguide/sonic-turn-taking.html); [AWS docs, Barge-in](https://docs.aws.amazon.com/nova/latest/nova2-userguide/sonic-barge-in.html)) | AWS's own developer forum has an open, unanswered production question asking for open-speaker echo-cancellation guidance, and a named engineer separately asked in public whether Nova Sonic has any built-in echo handling at all after hitting echo problems on an open-speaker setup — i.e. this is a known unresolved gap, not just an absence of docs ([AWS re:Post thread](https://repost.aws/questions/QUmXA_9VjLSDObqZMcovSzCA/nova-sonic-echo-cancellation-implementation-guidance-for-open-speaker-production-deployments); [practitioner comment thread](https://medium.com/@bane.trajkovic/great-article-sid-rampally-4b3b2d21da7d), both secondary/community sources) |
| **Deepgram Voice Agent API / Flux** | **Modular** — separate streaming ASR (Flux), any LLM, any TTS, one websocket orchestrating them | Flux's `StartOfTurn`/`EndOfTurn` events are model-based on transcribed content, not raw energy, which is inherently more echo-resistant than a pure VAD — but Deepgram's own docs still name echo as a live cause of false `StartOfTurn` (see §1) and its recommended fix is application-layer (compare ASR output against known TTS text, discard matches), not a client-turn-control primitive like Gemini/OpenAI's | Most explicit, most honest vendor documentation of this exact failure mode found in this research: layered guidance (platform AEC first, dual-channel server AEC second, transcript-matching as a last resort) ([Deepgram, Audio Preprocessing & Barge-In](https://developers.deepgram.com/guides/deep-dives/audio-preprocessing-barge-in); [Deepgram, Voice Agent Echo Cancellation](https://developers.deepgram.com/docs/voice-agent-echo-cancellation)) |
| **ElevenLabs Conversational AI 2.0** | Single-vendor pipeline (ElevenLabs ASR/turn model + LLM + ElevenLabs TTS), not much exposed as swappable | Proprietary turn-taking model reasons over conversational cues (fillers, prosody) rather than raw VAD, but exposes no documented sensitivity/threshold tuning and no manual client-commit mode ([ElevenLabs, Conversational AI 2.0](https://elevenlabs.io/blog/conversational-ai-2-0); [ElevenLabs, Conversation flow docs](https://elevenlabs.io/docs/eleven-agents/customization/conversation-flow)) | None found |
| **Hume AI EVI 3** | Single speech-to-speech model | Server-side; always-interruptible by design, no manual/client-gated mode found | Explicitly documented as a known weak spot: guidance is "encourage headset usage" plus generic echo cancellation and explicit input/output device selection — i.e. Hume's own answer to Jaapje's exact scenario (open speaker) is "avoid the scenario" (secondary source: [Hume AI EVI integration guide with operational pitfalls, Medium, Feb 2026](https://medium.com/@leon.lama2002/hume-ai-evi-integration-guide-with-operational-pitfalls-and-failure-modes-based-on-personal-3f2570f5ed1a)) |
| **Kyutai Moshi / Unmute** | **Fully open-source**, self-hostable — Moshi is a native full-duplex dual-stream model; Unmute is a modular wrapper (Kyutai STT-with-built-in-semantic-VAD + any text LLM + Kyutai TTS) | Maximum control of any candidate surveyed: source is available, so turn/VAD logic can be replaced outright rather than configured. Kyutai STT's semantic VAD predicts *probability the user is done talking* from transcribed content, not raw energy ([Kyutai, STT](https://kyutai.org/stt/); [kyutai-labs/unmute](https://github.com/kyutai-labs/unmute)) | None found specific to echo; nothing vendor-provided because there's no managed vendor — AEC is entirely the integrator's responsibility, same as Jaapje already does today |
| Sesame CSM | Not applicable | N/A — it's a TTS/voice-generation model (text+audio → speech), not a listening/turn-taking system | N/A — not a candidate for the ASR/VAD side of this problem at all; kept in the table only to record it was checked and ruled out ([Sesame, csm-1b on Hugging Face](https://huggingface.co/sesame/csm-1b)) |
| Cartesia (Ink STT + Sonic TTS + Line agents) | Modular — Ink (STT) and Sonic (TTS) are separate products, "built-in turn detection" on Ink, typically paired with a third-party LLM | Not enough public detail found on Ink's turn-detection internals (raw VAD vs content-aware) to place it confidently; flagged as under-researched rather than ruled out | None found specific to echo/AEC |
| OpenAI GPT-Live-1 / -1 mini | Single full-duplex model, newly launched (2026-07-08), pitched as OpenAI's Realtime API successor | Unknown — no API access at all as of this research date; ChatGPT-app-only, waitlist for API ([OpenAI, Introducing GPT-Live](https://openai.com/index/introducing-gpt-live/); [VentureBeat](https://venturebeat.com/technology/openai-launches-gpt-live-a-full-duplex-voice-upgrade-that-lets-chatgpt-talk-more-like-a-person)) | Not evaluable yet — **not a viable prototyping target today** regardless of its architecture |
| Microsoft MAI Realtime | Single full-duplex model, hidden preview, no public launch | Reported to combine an endpointer with inline control tokens ("Switchboard mode") or silence+semantic endpointing; positioned to eventually replace OpenAI's model inside Azure Voice Live (secondary source: [testingcatalog.com](https://www.testingcatalog.com/exclusive-microsoft-tests-new-mai-realtime-voice-model/); [progressiverobot.com](https://www.progressiverobot.com/2026/08/02/mai-realtime-voice-model/)) | Not evaluable — no public access |

Frameworks worth naming separately because they aren't providers but change
what "switching providers" even means: **LiveKit Agents** and **Pipecat**
are open-source orchestration layers that sit in front of whichever
ASR/LLM/TTS or speech-to-speech model you choose (including several rows
above) and explicitly document that echo cancellation is a *client*
responsibility handed to them by the device, with barge-in logic built to
consume it — LiveKit's own engineering blog is blunt that this is why they
recommend against building directly on a single model API's raw VAD
([LiveKit, "Why You Shouldn't Build Real-Time Voice Agents Directly on Model
APIs"](https://livekit.com/blog/real-time-voice-agents-vs-model-apis); LiveKit's
turn-detector plugin: [PyPI](https://pypi.org/project/livekit-plugins-turn-detector/)).
These frameworks don't remove the need for AEC — they assume you already
solved it (as Jaapje has) and give you a place to plug a gate in front of
whatever VAD you're using.

## 3. Synthesis and recommendation

**Switching providers, by itself, is not likely to fix this.** Every
single-model, server-VAD-only candidate surveyed (Nova Sonic, ElevenLabs,
Hume EVI) is architecturally the same shape as Gemini Live today: raw audio
in, a provider-controlled classifier decides "user is speaking," no
documented way for the client to gate or override that decision using its
own echo/playback state. Nova Sonic's own community has an open,
unresolved thread asking for exactly the guidance Jaapje needs and getting
generic advice back, and Hume's own integration guidance for this exact
scenario is "use a headset" — i.e. these vendors haven't solved it either,
they've mostly sidestepped it by assuming headset use or telephony (where
there's no acoustic echo path at all). Migrating to any of them would very
plausibly reproduce the same 30-90s false-interrupt pattern, just under
different branding, and Jaapje's Spike #22 AEC/hardware investment
(residual at noise floor, `BargeInPolicy`'s `TURN_GATED` rung) would carry
over for nothing, since none of those APIs have a hook for it to plug into.

**The property that actually matters is client-controlled turn commit —
and Gemini already has it, untried.** `RealtimeInputConfig.automaticActivityDetection.disabled=true`
plus client-sent `activityStart`/`activityEnd` (Gemini's `RealtimeInputConfig`
message; see [Live API capabilities](https://ai.google.dev/gemini-api/docs/live-api/capabilities)
and [Live API reference](https://ai.google.dev/api/live)) is a documented,
currently-shipping feature of the exact provider Jaapje already uses, and
`src/jaapje/agent.py`'s `VadConfig`/`run_session` only ever sets
`start_of_speech_sensitivity` and `prefix_padding_ms` on top of the
*automatic* detector — `disabled` is never set, so this mode has never been
exercised. This is architecturally identical to what OpenAI (`turn_detection:
null` + `input_audio_buffer.commit`) and Azure Voice Live (`turn_detection:
null`, same underlying mechanism, since it proxies OpenAI's models) offer as
their answer to this exact problem class. In other words: the single
architectural feature this research turned up as the right fix for Jaapje's
specific bug already exists in the API Jaapje is paying for. Before
prototyping a provider swap, it is worth spending a session wiring Gemini's
manual-activity mode to `BargeInPolicy` — replace `TURN_GATED`'s current
behavior (withhold mic audio from Gemini entirely while the model is
speaking, so barge-in doesn't exist) with a rung that keeps audio flowing
but only sends `activityStart` when Jaapje's own state (not playing, or a
local energy/onset check well above the measured residual floor) says a
real user turn started. That's a code change within the existing dependency
graph, not a migration, and it's the only option in this survey that lets
the already-proven AEC investment do the deciding instead of a
vendor's raw-audio classifier.

**If Gemini's manual-activity mode turns out to have some unrelated
dealbreaker** (latency, API stability, model quality under manual gating —
untested as of this research), the two candidates worth an actual prototype
spike are, in order:

1. **OpenAI Realtime API (`gpt-realtime-2.1`) with `turn_detection: null`.**
   Same client-controlled-commit architecture as the Gemini fix above, GA
   and API-accessible today (unlike GPT-Live), well-documented client event
   surface (`input_audio_buffer.append`/`commit`, `response.create`/`cancel`).
   Costs a real migration (new SDK, new tool-calling surface, Dutch-language
   TTS quality unverified) to find out if it's any better — and given that
   it has the *same* architectural property as the Gemini fix, prototyping
   it only makes sense if the Gemini-side attempt specifically fails for a
   reason unrelated to turn-taking architecture.
2. **A self-hosted Kyutai Unmute-style modular pipeline** (Kyutai STT with
   built-in content-based semantic VAD, any LLM, any TTS). This is the only
   candidate where Jaapje would own the entire turn-detection logic outright
   rather than configuring someone else's — worth keeping in mind as a
   fallback if every hosted API's "client control" mode turns out to have
   sharp edges in practice, but it's a materially bigger lift (self-hosting,
   likely off-Pi given the model sizes involved, losing Gemini's tool-calling
   integration) and shouldn't be the first thing tried.

**Not worth prototyping for this specific bug**: Nova Sonic, ElevenLabs,
Hume EVI, Cartesia as currently documented — none expose the
client-turn-control property, so switching to them risks spending a
migration's worth of effort to land back on the same failure mode. GPT-Live
and MAI Realtime are not decidable yet (no API access) and shouldn't block
current work — worth re-checking when either opens up API access.
