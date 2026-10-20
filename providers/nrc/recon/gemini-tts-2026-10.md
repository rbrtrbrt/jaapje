# Gemini 3.8 TTS — October 2026 recon

**Date:** 2026-10-19. **Scope:** official Gemini Developer API speech generation, earlier anonymous probes, and authenticated account discovery/Dutch audio experiments; no runtime changes.

## Outcome and evidence boundary

- **Verified in official documentation:** Gemini 3.8 TTS exists. The exact published model IDs are `gemini-3.8-flash-tts` and `gemini-3.8-flash-lite-tts`; both are listed as stable in Google's model catalog. The flagship `gemini-3.8-flash-tts` is the explicit interpretation used for the user's requested “Gemini 3.8 TTS,” not a substituted older model. [S1, S2, S3]
- **Authenticated follow-up:** the explicitly authorized `/home/robert/jaapje/.env` was loaded in process with `python-dotenv` under `uv run --frozen python`. The configured key works: two paginated model-list requests returned **200** and **63 models**, including the exact `gemini-3.8-flash-tts`. The exact-model original Dutch synthesis also returned **200**. Earlier “missing key” statements described only the original checkout/environment probe, not the authorized main-checkout `.env`. No key, full request headers, or authentication state was printed or written into this report.
- **Actual generated audio:** the original 54-character Dutch sentence produced a valid **205,796-byte RIFF/WAVE**, uncompressed PCM, **24,000 Hz / mono / 16-bit**, **4.16 seconds** long; request round-trip **5.376 seconds**. `ffplay` exercised the downloaded copy and exited **0** without stderr. This is not a claim of human listening.
- **Machine fidelity check:** a separate audio-understanding call to catalog-listed `gemini-3.8-flash` returned **200**, transcribing the generated sentence with identical words after case/punctuation normalization. It was used only for transcription, **not as a substitute TTS model**. No subjective pronunciation/naturalness assessment is claimed.
- **Authorized NRC text succeeded:** both a three-paragraph excerpt and the complete cleaned **7,462-character** editorial body returned **200 / `completed`** with the exact requested TTS model. Full narration is **428.84 seconds (7:08.84)**, generated in **55.564 seconds**, retained for user listening. The full machine transcript reaches the ending, but is **not verbatim-identical**; details below distinguish orthographic differences from possible word substitutions/additions.
- **History retained below:** the earlier anonymous list/synthesis failures were both **403 `PERMISSION_DENIED`**. Those failures did not establish model unavailability and are superseded as an access blocker by the authenticated successes.
- No builds, tests, linters, formatters, dependency installation, lock updates, or runtime modifications were performed. The requested API/audio experiments are recon evidence, not repository test runs.

## Official model catalog, not an account-specific availability list

| Model ID | Official status/use | Evidence |
| --- | --- | --- |
| `gemini-3.8-flash-tts` | Stable; flagship voice fidelity, expressive narration, dialect coverage; selected exact requested family | S1, S2 |
| `gemini-3.8-flash-lite-tts` | Stable; lower-latency/high-throughput read-aloud alternative, same 3.8 schema; not tested | S1, S3 |
| `gemini-3.1-flash-tts-preview` | Legacy TTS preview; Google recommends 3.8 Flash or Flash-Lite | S1, S4 |
| `gemini-2.5-flash-preview-tts` | Older TTS model still present in the overall model catalog | S1 |
| `gemini-2.5-pro-preview-tts` | Older high-fidelity preview TTS; also present in the speech guide's supported-model matrix | S1, S4 |

The speech guide's supported-model matrix does not include 2.5 Flash, whereas the overall catalog does. Preserve that distinction rather than treating the two tables as identical or claiming every model is usable by this account. `GET /v1beta/models` is the documented discovery endpoint; it is paginated (50 models by default, at most 1,000/page, follow `nextPageToken`). The SDK exposes `client.models.list()` and `client.models.get(model=...)`. Listing success would still not prove that generation is authorized or within quota. [S4, S5]

## Earlier anonymous run: commands, requests, errors, and statuses

These historical probes ran through Python subprocess/evaluation, without shell tracing or a secret-bearing URL/header. HTTP requests below intentionally contained **no API key**, because the original probe had not loaded the separately authorized main-checkout `.env`. They are retained as history, not current blockers.

1. `.venv/bin/python -c '<probe importing dotenv, checking availability and SDK package metadata>'` exited **1** with `ModuleNotFoundError: No module named 'dotenv'`. The import failed before its availability/SDK-version prints; no installed SDK version was obtained. This is a local environment prerequisite, not a Gemini API failure. No dependencies were installed to work around it.
2. A dependency-free Python check of `bool(os.environ.get('GEMINI_API_KEY'))` and `Path('.env').is_file()` produced:

   ```json
   {"exported_gemini_api_key_available": false, "repo_dotenv_exists": false}
   {"configured_gemini_api_key_available": false}
   ```

   The evaluation interpreter also reported `eval_dotenv_import_available=false`. Root `.env` was absent, so no dotenv contents were read.
3. `urllib.request.urlopen(Request('https://generativelanguage.googleapis.com/v1beta/models', method='GET'), timeout=30)` returned **403**, **`PERMISSION_DENIED`** in **0.155 seconds**. This is failed-discovery round-trip timing, **not speech latency**.
4. A JSON `POST https://generativelanguage.googleapis.com/v1beta/interactions` with `Content-Type: application/json`, a 30-second timeout, and this exact body returned **403**, **`PERMISSION_DENIED`**:

   ```json
   {
     "model": "gemini-3.8-flash-tts",
     "input": [{
       "type": "user_input",
       "content": [{
         "type": "text",
         "text": "Goedemorgen, ik lees vandaag rustig en duidelijk voor."
       }]
     }],
     "response_format": {"type": "audio"},
     "generation_config": {"speech_config": [{"voice": "Kore"}]}
   }
   ```

   This original Dutch sentence contains no NRC/article text. Both API errors said:

   > Method doesn't allow unregistered callers (callers without established identity). Please use API Key or other form of API consumer identity to call this API.

   The POST error body was a JSON array rather than the GET's object. The probe's initial object-only error parser raised `AttributeError: 'list' object has no attribute 'get'` after receiving the 403. The already-returned body was then normalized to its first element and the error above extracted; the failed network request was not rerun. POST timing was not retained. No generated audio bytes were available to save or validate.

## Authenticated follow-up: executed API shape and evidence

Executed `uv run --frozen python /tmp/nrc_gemini_authenticated_probe.py` from this checkout, with `load_dotenv('/home/robert/jaapje/.env', override=True)`. Python `urllib.request` supplied the configured key solely through an in-process `x-goog-api-key` header, with JSON `Content-Type`; no key in URL, command line, printed headers, or report. Error handling was restricted to HTTP status, API status/message with key redaction, and exception class. No dependencies or SDK versions were changed.

1. `GET https://generativelanguage.googleapis.com/v1beta/models?pageSize=50`, then the same endpoint with the returned `pageToken`, returned **200 / 0.175 s** and **200 / 0.100 s**. Pagination finished with **63 models** and no further page token. The account catalog included `gemini-3.8-flash-tts`, `gemini-3.8-flash-lite-tts`, `gemini-3.1-flash-tts-preview`, `gemini-2.5-flash-preview-tts`, and `gemini-2.5-pro-preview-tts`. The exact requested model advertised input **8,192** / output **16,384** tokens and `generateContent`, `countTokens`, `batchGenerateContent`; actual Interactions synthesis below independently establishes access, despite that method list not naming Interactions.
2. `POST https://generativelanguage.googleapis.com/v1beta/interactions` used exactly the historical short-sentence JSON above, with the authenticated header. The official guide was rechecked before sending: transcript under `input[].content[]`, `response_format: {"type":"audio"}`, and `generation_config.speech_config: [{"voice":"Kore"}]` are the current schema. **200**, **5.376 s**, one returned audio block, `mime_type: audio/wav`. Decoded the last `model_output` audio block in `steps[].content[]` directly, without adding a second WAV header. [S4]
3. Python `wave.open` verified RIFF/WAVE (`52494646…57415645`), **205,796 bytes**, **99,840 frames**, **24,000 Hz**, **1 channel**, **2-byte samples**, compression **NONE**, **4.16 s** duration. Response is complete-container output; request timing is full unary round-trip, **not time-to-first-audio**.
4. Executed `uv run --frozen python /tmp/nrc_gemini_fidelity.py`, which invoked `ffplay -nodisp -autoexit -loglevel error /tmp/nrc-gemini-auth-ecdc232v/original-dutch.wav`: **exit 0**, empty stderr. Human audibility/subjective listening was not observed.
5. The same configured key was used for a separate `POST /v1beta/interactions`, model **`gemini-3.8-flash`**, with a transcription instruction and inline base64 audio (`{"type":"audio","data":"<base64>","mime_type":"audio/wav"}`). It returned **200 in 4.277 s** with `Goedemorgen. Ik lees vandaag rustig en duidelijk voor.` Original: `Goedemorgen, ik lees vandaag rustig en duidelijk voor.` Words match after case/punctuation normalization. The original transcript was **not supplied to the transcriber**. This is a labelled machine cross-check, not independent human quality evaluation. [S8]

Artifacts are retained **outside the repository** under `/tmp/nrc-gemini-auth-ecdc232v/` (directory mode **0700**, audio/results/text **0600**). They contain no API key or headers. **All three WAV copies are retained for the user's listening comparison, not automatically deleted after the experiment:** `original-dutch.wav`, `nrc-excerpt.wav`, `nrc-full-editorial.wav`. Input text, machine transcripts, catalog, result JSONs, and `nrc-full-editorial-word-differences.json` are private adjacent evidence. This is a recon artifact location, not an implemented persistent-cache feature.

Remaining experimental gaps: streaming/time-to-first-audio, multi-request chunk-boundary continuity, maximum accepted length, alternate output rates/codecs, subjective Dutch pronunciation/naturalness, and production quota/tier. The full-article trial demonstrates this bounded input succeeds, not that every article/edition will fit or recite perfectly.

### Authorized NRC article trial

The browser owner established an authenticated NRC subscriber session and extracted rendered article `a4939017` into a private temporary JSON file. This is stronger evidence than anonymous SSR: the authenticated DOM had 25 paragraphs / 8,037 characters rather than the anonymous two paragraphs / 420 characters. The extraction also contained non-editorial blocks (related-link, promotional block, and photo caption), so raw DOM `text` is not automatically clean narration input. The excerpt trial selects only the opening three editorial paragraphs: **1,029 characters / 164 whitespace-separated words**, including material beyond the anonymous preview. Source text stays outside the repository; this report does not reproduce the licensed article.

Executed `uv run --frozen python /tmp/nrc_gemini_article_trial.py /tmp/nrc-gemini-auth-ecdc232v/nrc-excerpt.txt nrc-excerpt`. Same exact model, voice, and unary request shape as above; one text block / one request, no chunking. **200**, interaction **`completed`**, **19.751 s** round-trip. API usage: **265 text-input / 1,512 audio-output tokens**. Returned `audio/wav`: **2,909,158 bytes**, **1,451,520 frames**, **60.48 s**, uncompressed **24 kHz / mono / 16-bit PCM**. `ffplay` played this complete downloaded excerpt, exited **0**, empty stderr; no human listening claim.

Machine transcription with **`gemini-3.8-flash`** returned **200 / 10.928 s**. Both source/transcript contain **163 normalized word tokens**; sequence similarity **98.773%**. The only differences are written `én` → `en` and `twintig` → `20`; opening and closing 12-word sequences match. These are transcription/orthography differences, not evidence of spoken omissions, and the machine check cannot distinguish every synthesis error from transcription error. No excerpt truncation is evident from this check.

The complete cleaned editorial input is **7,462 characters / 1,187 whitespace-separated words**, covering **22 paragraphs plus three headings**, excluding headline, related links, photo caption, and Google promotion. It includes the first rendered body paragraph, but does not separately prepend the JSON-LD lead/description. Executed `uv run --frozen python /tmp/nrc_gemini_article_trial.py /tmp/nrc-gemini-auth-ecdc232v/nrc-full-editorial.txt nrc-full-editorial`: **one text block in one exact-model request**, preserving paragraph boundaries rather than synthesizing or stitching chunks. The generated duration must not be treated as a speed comparison with NRC's native narration: identical narration input/content has not been established.

**Full editorial result:** **200**, interaction **`completed`**, **55.564 s** round-trip, **1,863 text-input / 10,721 audio-output tokens**. One complete `audio/wav` block: **20,590,438 bytes**, **10,292,160 frames**, **428.84 s**, uncompressed **24 kHz / mono / 16-bit PCM**. `ffplay -nodisp -autoexit -t 8 -loglevel error <full-copy.wav>` exercised the first **eight seconds** of the downloaded full copy: **exit 0**, empty stderr. Unlike the excerpt, the full copy was **not played through end-to-end**; no human hearing or quality claim is made.

**Full machine fidelity:** inline WAV transcription by `gemini-3.8-flash` returned **200 / 33.692 s**. Source and transcript each contain **1,196 normalized word tokens** (`re.findall(r'\w+', text.casefold())`); `difflib.SequenceMatcher(..., autojunk=False).ratio()` is **98.6622%**. Opening and closing 12-word sequences match, so this machine check shows no apparent early stopping or missing article ending. It does **not** establish perfect verbatim narration.

There are **15 differing word spans**. Several are accent/digit/spacing changes (`én` → `en`, `twintig` → `20`, `eigen belang` → `eigenbelang`, `bear hugs` → `bearhugs`). Others are potentially substantive: `weer eens` → `wederom`, insertion of `zo`, two insertions of `de`, and `het` → `dit`. This experiment cannot attribute those differences conclusively to synthesis versus transcription; treat exact-recitation fidelity as a remaining gap requiring targeted human/audio review. Private word-offset differences are retained next to the audio without reproducing the article here.

**Length/chunk conclusion:** this **7.1-minute**, 1,863-input-token narration completed below the account catalog's 8,192-input / 16,384-output limits. No retries, model fallback, chunk splitting, or audio joining was used. Longer inputs, output-limit stopping, cross-chunk voice continuity, and whole-edition feasibility remain untested. No bulk edition was sent.

The temporary `/tmp/nrc_gemini_*.py` probe scripts were removed after the experiments; commands above document executed history, not scripts retained for rerunning. Generated WAVs, private source inputs, and result/transcript evidence remain available at the artifact directory above.

## Dutch, speech controls, encoding, and limits

- **Dutch is explicitly supported by both 3.8 TTS models.** Language is detected automatically; Flash advertises 130 languages, Flash-Lite 101. Actual Dutch generation and the labelled short-sentence machine transcription check are recorded above; regional accent, naturalness, and subjective quality remain unmeasured. [S2, S3]
- These are **text-input/audio-output** recitation models, distinct from Gemini Live's interactive multimodal conversation. They do not support Live API or function calling; do not replace the conversation model with a TTS model ID. [S2, S4]
- **Python SDK requirement in the current guide:** `google-genai >= 2.25.0` (JavaScript `@google/genai >= 2.24.0`), or use REST. 3.8 treats text as the **verbatim transcript**. Put sustained style instructions in `speech_metadata` annotations, not “Say cheerfully:” prefixes that may be spoken aloud. Start with an empty style and an explicit voice. [S4]
- Single-speaker configuration uses `speech_config: [{"voice":"Kore"}]`. The guide lists 30 prebuilt voices and an extended library through `GET /v1beta/voices`. Custom voice design/replication is supported, but is unnecessary for this probe and was not attempted. [S4]
- **Unary default:** complete `audio/wav`, RIFF container, mono 24,000 Hz, 16-bit signed little-endian PCM; save decoded bytes directly. **Streaming default:** headerless `audio/l16` chunks, mono 24,000 Hz, 16-bit signed little-endian PCM. These encodings are Google's documented interpretation; do not infer byte order merely from the MIME label. [S4]
- `response_format.mime_type` can explicitly request `audio/wav`, `audio/l16`, `audio/mulaw`, or `audio/alaw`; `sample_rate` can request rates such as 24,000, 16,000, or 8,000 Hz. A hardware-compatible 16 kHz request could avoid client resampling, but its returned format must still be validated. No MP3 output is documented in this format table. [S4]
- Both model cards specify **8,192 input tokens and 16,384 output tokens** as serving limits. At the pricing page's 25 audio tokens/second, 16,384 tokens is approximately **655 seconds / 10.9 minutes** of output **[INFERENCE: arithmetic ceiling, not a guaranteed maximum narration duration]**. Input-token and output-audio limits can bind separately; whole-article/whole-edition success cannot be assumed. [S2, S3, S6]
- Single-request multi-speaker generation supports up to **two speakers using prebuilt voices**. Custom-voice dialogue requires synthesizing turns separately. Do not concatenate independent WAV containers as raw audio; parse containers or request raw PCM. [S4]
- Quotas vary by model/project/tier, are project-wide rather than per-key, and active limits must be inspected in AI Studio. No fixed available RPM/TPM/RPD has been established for this deployment. [S7]

## Pricing and latency caveats

Official standard paid prices, USD per one million tokens, as retrieved on the recon date: [S6]

| Model | Text input through 2026-12-31 | Audio output through 2026-12-31 | Text / audio from 2027-01-01 |
| --- | ---: | ---: | ---: |
| 3.8 Flash TTS | $0.50 | $9.00 | $1.00 / $18.00 |
| 3.8 Flash-Lite TTS | $0.50 | $6.00 | $1.00 / $12.00 |

At Google's 25 output audio tokens/second, **[INFERENCE: output-only arithmetic]** standard Flash costs about **$0.0135/minute**, Flash-Lite **$0.009/minute** through December 2026; these double in January 2027. Add text-input charges and any other service/storage/network costs. The pricing table offers free-tier usage with limits and says free-tier content is used to improve products, while ordinary paid-tier content is not; confirm applicable terms before production processing of licensed or personal material. The earlier anonymous run sent only an original sentence. The authorized follow-up additionally uses article text obtained after a successful NRC subscriber login; successful access is not a legal determination of downstream processing/retention rights. [S6]

Batch and Flex list half the standard token prices; Priority is separately priced. They are not evidence of immediate generation/playback readiness. Flash-Lite is marketed for lower latency and high throughput; it was not synthesized here. Exact Flash unary timing is recorded above; no time-to-first-audio was measured. Unary generation waits for a complete response; streaming can expose chunks earlier, but needs its own end-to-end timing experiment. Network errors, quotas, source-text retrieval, decoding/resampling, and playback buffering all affect perceived latency. Cached downloaded/synthesized audio avoids generation latency on subsequent playback **[INFERENCE: integration consequence, not an implemented feature]**. [S2, S3, S4, S6, S7]

## Repository context and integration requirements

These are historical recommendations recorded before implementation, **not runtime changes shipped by this recon**. The [subsequent rebuilt provider](../README.md) now uses REST for exact-model article synthesis and integrates local playback; dependency/runtime observations below describe the earlier checkout.

1. **Dependency/API seam:** [`pyproject.toml`](../../../pyproject.toml) requires Python >=3.12 and `google-genai>=1.30.0`, plus `python-dotenv>=1.0.0`; [`uv.lock`](../../../uv.lock) currently pins Google GenAI **1.75.0**. The requirement range permits a future version, but the current lock is below Google's documented 2.25.0 requirement for the shown 3.8 SDK schema. Upgrade and verify compatibility deliberately in an implementation change, or use a separate REST TTS adapter. The existing Live SDK usage alone does not demonstrate 3.8 TTS support. [L2, S4]
2. **Separate conversation from narration:** [`src/jaapje/agent.py`](../../../src/jaapje/agent.py) creates `genai.Client(api_key=...)` and connects through `client.aio.live.connect()` with default `gemini-3.1-flash-live-preview`; keep that conversational concern separate from exact-text TTS calls. [`src/jaapje/__main__.py`](../../../src/jaapje/__main__.py) loads the repository-root `.env` and requires `GEMINI_API_KEY`. Don't add credentials to provider payloads or recon notes. [L1, L3]
3. **Preserve the provider distinction:** the removed `NRCClient.get()` returned article paragraphs while `NRCClient.play()` returned an MP3 path with a legacy retrieval fallback. That fallback never authorized paid synthesis. The [rebuilt provider](../README.md) keeps NRC downloads and explicit Gemini narration distinct, with source/configuration provenance and actual local playback. Historical recon evidence remains in the earlier sections. [L4, L5]
4. **Audio contract:** the current [`_play_inline()`](../../../src/jaapje/agent.py) accepts raw PCM plus a source sample rate, applies gain, then calls `hal.enqueue_audio(pcm, sample_rate)`. [`AudioHAL.enqueue_audio(pcm_data, source_rate)`](../../../src/jaapje/audio.py) resamples to the configured hardware playback rate (default 16 kHz, signed 16-bit mono). This reflects the current checkout, not the earlier inline-downsample implementation. Parse the generated WAV or decode NRC MP3 before supplying PCM at its actual source rate; passing a WAV header or compressed MP3 as samples would corrupt playback. Avoid double-resampling, and decode/feed long local files in bounded chunks instead of overflowing the HAL's 50 MB newest-retained playback buffer. [L3, L6, S4]
5. **Download-copy semantics:** cloud TTS generation is not offline generation. To play without a later network request, persist a completed, validated audio artifact plus its model/voice/format, source article identity/version, and ordered text-chunk mapping. Resume/seek should target that local artifact, not re-generate earlier text; cancellation must stop playback and avoid representing partial output as a completed article. These are integration requirements inferred from downloaded-copy playback, not behavior verified or implemented in this stage. Article text must be obtained through authorized access and its processing/retention rights checked separately. [L4; INFERENCE: playback requirements]
6. **Long articles and voice control:** divide authorized text at stable paragraph/sentence boundaries within input and output limits; preserve verbatim text and a stable voice choice. Keep editorial text separate from structured style metadata, and treat literal inline-tag syntax carefully so article text is not accidentally interpreted as performance control. Report generation/auth/quota failures distinctly from missing NRC audio; do not silently switch models or send text to another service. [S2, S4; INFERENCE: application requirements]

## Sources

All external sources below are Google-owned primary documentation retrieved 2026-10-19. Their public catalog claims are not proof of this account's access.

- **S1:** [Gemini API model catalog](https://ai.google.dev/gemini-api/docs/models), page updated 2026-10-13.
- **S2:** [Gemini 3.8 Flash TTS model card](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash-tts), updated 2026-10-09.
- **S3:** [Gemini 3.8 Flash-Lite TTS model card](https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash-lite-tts), updated 2026-10-09.
- **S4:** [Speech-generation guide](https://ai.google.dev/gemini-api/docs/speech-generation), including migration, supported models, languages, formats, streaming, and limitations; updated 2026-10-12.
- **S5:** [Models REST API reference](https://ai.google.dev/api/models), `models.list` / `models.get`.
- **S6:** [Gemini Developer API pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.8-flash-tts), Flash and Flash-Lite TTS sections (including promotional end dates and audio-token conversion).
- **S7:** [Rate limits](https://ai.google.dev/gemini-api/docs/rate-limits), updated 2026-10-15.
- **S8:** [Audio understanding](https://ai.google.dev/gemini-api/docs/audio), rechecked for inline audio/transcription schema, including the 20 MB inline-request limit.
- **L1:** [`src/jaapje/__main__.py:19–36`](../../../src/jaapje/__main__.py) and the executed boolean-only local environment probe described above.
- **L2:** [`pyproject.toml:5–14`](../../../pyproject.toml), [`uv.lock:296–297`](../../../uv.lock), and failed local dotenv import described above.
- **L3:** [`src/jaapje/agent.py`](../../../src/jaapje/agent.py), constructor default, Live client connection, and `_play_inline()`.
- **L4:** Removed `providers/nrc/module/nrc.py`, the historical `get()` / `play()` implementation exercised by this recon; its replacement is documented in the [provider README](../README.md).
- **L5:** [`AGENTS.md:38–59`](../../../AGENTS.md), provider/runtime separation.
- **L6:** [`src/jaapje/audio.py:12–25`](../../../src/jaapje/audio.py), sample rates and PCM conversion.
