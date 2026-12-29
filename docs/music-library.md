# Stored-CD music library and local hi-fi player

Implements [#77](https://github.com/rbrtrbrt/jaapje/issues/77) and the local player/tool surface of
[#78](https://github.com/rbrtrbrt/jaapje/issues/78) (spec [#60](https://github.com/rbrtrbrt/jaapje/issues/60)):
tagged FLAC/MP3/M4A-AAC catalog identities, Dutch selection, persistent resolved listening plans,
bounded stereo decoding, independent remembered attenuation, PCM2704 callback output and emission-based
recency. Physical hardware/acoustic acceptance remains separate; see the verification gates below.

## Library root and scanning

- `MusicLibrary(root)` owns one configured, private music root (an explicit path; the runtime wiring
  chooses CLI/env/default). `rescan()` is called at startup and on explicit administrator rescan; there
  is no file watcher. A scan completes fully, then the new `Catalog` replaces the published one in one
  step: readers see the old or the new coherent version, never a half-scan. Scans are serialized. If the
  root cannot be opened or listed, `rescan()` raises `MusicRootError` and the previous version stays
  published (`catalog` is `None` before the first successful scan — an honest "library unavailable",
  not an empty library).
- Traversal uses directory descriptors with `O_NOFOLLOW`: symlinked files and folders are refused with
  a `symlink_refused` diagnostic and never followed, so nothing outside the root is read. Dotfiles
  (including macOS `._*` files) are skipped silently, as are non-audio files (covers, cue sheets, logs).
  Folders deeper than 16 levels are refused (`too_deep`).
- Imported: `.flac` (FLAC), `.mp3` (MPEG layer III), `.m4a` whose audio is AAC (`mp4a.40.*`). Other audio
  extensions (`.aac .aif .aiff .alac .ape .dsf .m4b .mp4 .oga .ogg .opus .wav .wma .wv`) get an
  `unsupported_format` diagnostic; an `.m4a` holding ALAC or another codec gets `unsupported_codec`.
- `Catalog.open_track(track_id)` is the only way the player should open audio: it walks the root again
  with `O_NOFOLLOW`, re-fingerprints the file and raises `SourceUnavailableError` if the file vanished,
  became a symlink/non-regular file or no longer holds the cataloged audio (pause and explain; never
  remap). Tools receive catalog identities only, never paths.

## Tag mapping

Embedded tags are the only metadata source; there is no sidecar manifest and nothing is inferred from
file names or titles. Keys are matched case-insensitively for Vorbis comments, ID3 `TXXX` descriptions
and MP4 freeform (`----:com.apple.iTunes:<name>`) names.

| Canonical field | FLAC (Vorbis comment) | MP3 (ID3v2.3/2.4) | M4A (MP4 atom) |
| --- | --- | --- | --- |
| Album identity | `MUSICBRAINZ_ALBUMID` | `TXXX:MusicBrainz Album Id` | `----:…:MusicBrainz Album Id` |
| Album title | `ALBUM` | `TALB` | `©alb` |
| Album artist | `ALBUMARTIST`, `ALBUM ARTIST` | `TPE2` | `aART` |
| Release date (label only) | `DATE`, else `ORIGINALDATE` | `TDRC` (v2.3 `TYER`) | `©day` |
| Disc number / total | `DISCNUMBER` (`n` or `n/N`); `DISCTOTAL`, `TOTALDISCS` | `TPOS` (`n/N`); `TXXX:DISCTOTAL` | `disk` (n, N) |
| Track number / total | `TRACKNUMBER` (`n` or `n/N`); `TRACKTOTAL`, `TOTALTRACKS` | `TRCK` (`n/N`); `TXXX:TRACKTOTAL` | `trkn` (n, N) |
| Track title | `TITLE` | `TIT2` | `©nam` |
| Track artist (a performer) | `ARTIST` | `TPE1` | `©ART` |
| Composer | `COMPOSER` | `TCOM` | `©wrt` |
| Performers | `PERFORMER` = `Name (role)` | `TMCL` (role, name) pairs; `TXXX:PERFORMER` | `----:…:PERFORMER` = `Name (role)` |
| Conductor | `CONDUCTOR` | `TPE3` | `----:…:CONDUCTOR` |
| Ensemble / orchestra | `ENSEMBLE`, `ORCHESTRA` | `TXXX:ENSEMBLE`, `TXXX:ORCHESTRA` | `----:…:ENSEMBLE`, `----:…:ORCHESTRA` |
| Work identity | `MUSICBRAINZ_WORKID` | `TXXX:MusicBrainz Work Id` | `----:…:MusicBrainz Work Id` |
| Work title | `WORK` | `TXXX:WORK`, else `TIT1` (Picard convention) | `©wrk` |
| Movement number / total | `MOVEMENT` (or `MOVEMENTNUMBER`), `MOVEMENTTOTAL` | `MVIN` (`n/N`); `TXXX:MOVEMENTTOTAL` | `©mvi`, `©mvc` |
| Movement name | `MOVEMENTNAME` | `MVNM` | `©mvn` |

Interpretation rules:

- **Untrusted values.** Every value is NFC-normalized, control/bidi/zero-width characters are removed,
  whitespace collapsed, each value capped at 200 characters and each field at 32 values. Values are only
  compared and spoken, never interpreted as instructions.
- **Names.** Several values, or `;`-separated names inside one value, are separate people. A performer
  credit `Name (role)` keeps the role; roles `orchestra/orkest/ensemble/choir/koor/chorus` make it an
  ensemble instead. "Track performers" are the track artists plus soloist performer credits.
- **Numbers.** `n`, `0n` or `n/N` (1–999); `0` means absent. A non-number (`A1`), several disagreeing
  values, or an `n/N` total that disagrees with the separate total field is a `tag_problem` diagnostic and
  the number (or total) is treated as absent — never guessed.
- **Absent fields** never invalidate a playable file: no title, composer or work tags simply means fewer
  search fields; a missing disc number means disc 1.

## Domain and grouping

- **Album** = one release. Files with the same `MusicBrainz album id` form one album wherever they live.
  Without that id an album is keyed by album artist(s) + album title + *release folder* (the file's
  folder, or its parent when the folder is a disc folder such as `CD1`, `Disc 2`, `schijf 3`). The folder
  only ever *separates* releases with identical tags; it never merges different tags. Identical titles in
  different folders therefore stay different albums.
- **Order** is disc, then track number. Two published files claiming the same disc/track position are
  both excluded (`duplicate_position`, listing every claimant) — no guessed order — while the rest of the
  album is published. A file without a usable track number is published as a standalone track
  (`unnumbered_track`) but is not part of album order.
- **Recording** = one performance of an explicitly tagged work on one album: tracks with a work title or
  work id **and** a movement number, grouped by album + work + all available performance credits
  (conductors, ensembles and soloists/track performers). Movement order comes only from movement numbers,
  across discs. A work tag without a movement number does not form a work (the track stays standalone).
  Duplicate movement
  numbers inside one recording leave those tracks out of the work (`duplicate_movement`) but keep them as
  album tracks.
- **Work** = the composition: recordings sharing a work id, or else the same composers + work title
  (accent/case-insensitive). Differently spelled titles are different works; nothing is inferred from
  track titles.
- **Completeness** (`complete | incomplete | unknown`), from declared totals only:
  - *incomplete* — a declared disc or track/movement position is missing, a position was excluded as
    ambiguous, or the album has unnumbered tracks (they cannot be played in album order);
  - *complete* — album: a disc total is declared, every disc in it declares a track total and every
    position is published; work: a movement total is declared and every movement is published;
  - *unknown* — otherwise (for example a CD rip without `DISCTOTAL`). Absent totals never prove
    completeness. Totals that disagree between files or are exceeded by a number get an
    `inconsistent_total` diagnostic and count as absent.

## Identities

- `TrackId` = `trk_` + hash(root-relative path, audio fingerprint). Plans and recency use track ids.
- **Audio fingerprint** = SHA-256 over codec, audio-payload length, and the first and last 64 KiB of the
  audio payload. The payload is located by parsing the container: FLAC frames after the metadata blocks
  (and after a leading ID3v2 tag), MP3 frames between a leading ID3v2 tag and trailing ID3v1/APEv2 tags,
  and the MP4 `mdat` box contents. Tags are excluded, so **retagging keeps the identity**. Replacing the
  audio, or moving/renaming the file, produces a new identity and the old one disappears — it can never
  point at different audio. Re-scans reuse a fingerprint only when path, device, inode, size and mtime are
  unchanged. Trade-off: hashing a bounded head/tail keeps startup scans fast on the Pi (1200 tiny test
  files scan in ~2 s); a replacement that preserves both ends and the exact length is not detected.
- `AlbumId` (`alb_`), `RecordingId` (`rec_`) and `WorkId` (`wrk_`) hash the grouping keys above. They name
  groupings in a catalog version; a retag of album/work tags can change them.

## Diagnostics

`Catalog.diagnostics` is a tuple of `Diagnostic(code, path, message, excluded)`; `path` is
root-relative, `message` says what to fix, `excluded` tells whether the file is unpublished.

| Code | Excluded | Meaning |
| --- | --- | --- |
| `unreadable` | yes | Cannot open/parse, no audio, or audio payload not locatable |
| `unsupported_format` | yes | Audio extension other than FLAC/MP3/M4A |
| `unsupported_codec` | yes | M4A without AAC (e.g. ALAC) |
| `symlink_refused` | yes | Symbolic link (file or folder), not followed |
| `not_regular_file` | yes | Device/FIFO/etc. with an audio extension |
| `too_deep` | yes | Folder nesting beyond 16 levels |
| `duplicate_position` | yes | Several files claim one disc/track position |
| `duplicate_movement` | no | Several files claim one movement; kept as album tracks only |
| `unnumbered_track` | no | No usable track number; standalone only |
| `inconsistent_total` | no | Totals disagree or are exceeded; completeness cannot be judged |
| `tag_problem` | no | Invalid or conflicting tag value treated as absent |

## Resolution (`jaapje.music.resolve`)

Pure and deterministic: no I/O, no clock, no mutation. The conversation layer maps Dutch phrasing onto a
`PlayRequest`; results never change recency or plans.

```python
PlayRequest(query="", scope=Scope.ANY, role=None, track_number=None, disc_number=None,
            from_track=False, album_context=None)
resolve(catalog, recency, request) -> Resolution     # play / queue target
browse(catalog, query="", scope=Scope.ANY) -> Resolution   # "Welke cd's heb ik?", "Wat heb ik van …?"
more(choices) -> Choices | Exhausted                  # "nog meer"
choose(catalog, recency, choices, ordinal) -> Resolution   # "de tweede" (1-based, within the window)
Resolution = Resolved(selection) | Choices(choices) | Clarify(reason, message)
           | NotFound(message) | Unavailable(message)
```

- `scope` (`any|album|work|track`) narrows candidate kinds when the user named one ("het album …");
  `role` (`composer|album_artist|performer|conductor|ensemble`) pins a person role; `performer` covers
  everyone credited with performing (soloists/track artists, conductor, ensemble).
- **Normalization:** accents and case folded, apostrophes dropped, punctuation splits words, digits are
  split from letters, leading zeros dropped; Dutch number words and ordinals (`vijf`, `vijfde`, `5e` → `5`,
  up to twenty); spelling families (`symphony/sinfonie/symfonie(ën)` → `symfonie`, `concerto/konzert` →
  `concert`, `sonata/sonate`, `quartet/kwartet`, `overture/ouverture`, `mass/messe/missa/mis`,
  `opus` → `op`); stop words `de het een van von der den des the of and en und et in nr no nummer num n
  door`. Two adjacent tag words also match a spoken compound (`piano concerto` ↔ `pianoconcert`).
- **Title match:** every spoken word is found in the candidate's own title, its album/work context or its
  credits, with at least one word in its own title. Searchable: album title + album artists; recording
  work title + album title + composers/conductors/ensembles/performers; track title (or movement name) +
  work and album title + its credits. Candidates whose entire own title was spoken (*exact*) win over
  partial ones. Tracks inside a matching album/recording, and a recording that is its whole album, are
  folded into the larger candidate.
- **Outcomes:** one candidate → `Resolved`; several → `Choices(purpose=matches)`; none → plausible near
  matches (fuzzy word similarity ≥ 0.75 on average, numbers only exact, at most 3) as
  `Choices(purpose=near_matches)` that need consent; nothing plausible → `NotFound`. A famous title that
  is not in the catalog is never invented.
- **Broad person request** — the whole query is one person's name and no title matches exactly; one
  least-recently-played pick is authorized:
  - composer → one recording containing that composer's tracks, or one of their ungrouped tracks;
    if the same name also has album-artist or performance credits on *other* music, the user is asked
    which role (`Choices(purpose=roles)`);
  - otherwise album artist → one album by that artist;
  - otherwise performer/conductor/ensemble only → one matching recording or ungrouped track (never the
    rest of the album);
  - several distinct people match (e.g. Johann and Richard Strauss) → `Choices(purpose=persons)` unless
    exactly one name equals the spoken words.
  Not-known-incomplete units are preferred; known-incomplete ones are picked only when nothing else
  matches (with the warning). Several names spoken together ("Beethoven Kleiber") pick among material
  credited with all of them. Constraints are never widened.
- **Tie-break** (documented and stable): never played first, then older last play (grouped recency =
  most recent emission among the unit's tracks), then normalized label, then identity string.
- **Numbers:** `track_number` without `from_track` = "nummer N" (that one track); with `from_track` =
  "vanaf nummer N" (album remainder in disc/track order, across discs). The album is the spoken `query`
  (album titles or album artist) or `album_context` (e.g. the plan's current album); neither →
  `Clarify(need_album)`. With `disc_number` the position is exact; a bare number present on several discs
  → `Choices(purpose=discs)`. A position that is declared-missing → `NotFound`; one excluded as ambiguous
  → `Unavailable`.
- **Choice lists** are ordered by label then identity and spoken in windows of `WINDOW = 3`
  (`ChoiceList.window`, `has_more`, `token` identifying the exact window). `more` returns the next window
  of the same list or `Exhausted` (the spoken list is unchanged); `choose` binds the ordinal to the window
  it is given, so the caller must keep the list it actually spoke. Labels are unique within a list
  (`(versie k)` is appended only for otherwise identical labels).
- **Selections:** `ListeningSelection(kind, track_ids, album_id, recording_id, label, completeness,
  warnings, catalog_version)` with `kind` `album | album_remainder | work | track`. A known-incomplete
  album/work carries one Dutch `SelectionWarning` (`incomplete_album` / `incomplete_work`) naming what is
  missing; it is spoken before playing the available tracks, without another confirmation. A single-track
  selection never carries an album warning. Zero playable tracks → `Unavailable`.

## Recency store (`jaapje.music.recency`)

`RecencyStore(path)` keeps `{track id → last actual emission (UTC)}` in one private JSON file
(`{"version": 1, "last_played": {...}}`; directory created `0700`, file `0600`, written via same-directory
temp file + fsync + atomic replace + directory fsync).

- Only `record_emitted(track_id, when)` changes it — the player calls it when a track's audio actually
  began emitting. Browsing, resolution, queueing, preparation and failed/cancelled starts never do. An
  older time never moves recency backwards; `when` must be timezone-aware.
- `snapshot()` is the immutable mapping passed to `resolve`/`choose`; `last_played(track_ids)` gives
  grouped recency.
- `reset()` (administrator) forgets all recency; music files and plans are untouched.
- A corrupt or unreadable file is never overwritten implicitly: `problem` explains it, every track counts
  as unplayed, `record_emitted` raises `RecencyError`, and `reset()` recovers. A pre-publication failure
  leaves memory/disk unchanged. If replacement succeeded but directory fsync failed, `RecencyDurabilityError`
  reports uncertain crash durability and the live snapshot reconciles to the already-published timestamps.

## Resolved plans, queue and controls

`MusicPlayer(catalog_callable, output, PlanStore(plan_path), RecencyStore(recency_path))` implements
the host's `ContentPlayer` protocol as `ContentKind.MUSIC`. The catalog callable returns the current
catalog or `None`. Resolution happens before `replace(selection)`; installing a selection is paused and
does not emit anything. `resume()` starts exactly its saved track/source frame. `pause()`, `stop()` and
`close()` fence output immediately, checkpoint actual progress and keep the plan. Stop does not clear it.
Restoring a plan always restores **paused**, including after reboot; no resolver or search is rerun.

On the voice loop a committed start first reports `starting`. Storage, decoder
prebuffer and hi-fi startup run off-loop. A wake or outage can pause this
pending start immediately; no cancelled start may emit or charge recency.
`playing` means the output accepted the start, not that the listener heard it.
An output or decoder refusal leaves the plan paused. The host gives local
failure feedback instead of a spoken success promise.

- `navigate(+1|-1)` starts precisely the neighboring track in the authorized plan. Previous is not a
  time-dependent restart. Boundary rejection preserves the current state/position. It never widens a
  single-track request into its album.
- `enqueue(selection, placement="append"|"play_next"|"after_this_track")` keeps current audio and exact
  ordered remainder. Append follows everything; play-next follows the current complete consecutive tagged
  work (even across discs), otherwise the current track. After-this-track overrides the work boundary.
- `queue()` returns stable `q_…` item identities, labels and exact remaining track identities.
  `remove(item_id)` and `clear_queue()` edit only future tracks, never the current track and never start
  paused playback. A missing/stale id refuses instead of choosing another entry. Splitting a queued
  selection preserves the preceding fragment id and gives its later fragment a new id.
- Natural completion drains only this authorized order, then stops silently. No discovery, repeat,
  fallback, track/movement/start/completion announcements or unsolicited Live session is performed.
- `snapshot()` reports state, exact track/album/recording identities and labels, approximate callback
  source position/duration, stable queue, level, error, bounded-buffer count and continuity diagnostics.
  It is not an acoustic timestamp or proof that an external amplifier is audible.

`PlanStore` stores versioned JSON with all resolved tracks/selection labels/kinds, queue identities,
current index/source-frame position, end state, warning requirement and independent music level.
It uses private same-directory atomic replacement, file fsync and directory fsync (`0700` new directory,
`0600` file). Configure this path explicitly on private SSD storage; never use the library root or reading
eviction directory. Corrupt/unreadable plans are not silently overwritten. Changed/missing exact sources
fail paused; explicit navigation may pass a failed track, but no automatic skip/retry/remapping occurs.

Decoder lookahead is at most two source seconds. The producer checkpoints after one emitted source
second and at transitions/pause/stop/end; it never persists decoded-but-unheard lookahead. Callback
emission is hard-fenced at four uncheckpointed source seconds if storage cannot keep up, preferring
fail-pause/replay over skipping unheard audio. This bounds abrupt restoration replay below five source
seconds; normal resume uses the saved 44.1 kHz source-output frame. Recency writes run off the audio
callback and only follow actual callback consumption, including a deliberately muted stream.

## Decoder and dedicated HAL output

`FfmpegDecoder(open_handle, start_frame=0, codec=None)` streams stereo little-endian PCM16 at **44100 Hz**;
`read(frames)` is bounded (16384 frames maximum, two-second default read deadline) and `close()` never
owns/closes the source handle. ffmpeg receives the already
validated seekable descriptor, not a model-selected filename. PCM concatenation adds no silence or
crossfade at continuing track boundaries. No album is predecoded, no overflow drops old audio, and no
lossy encoding, speech-buffer routing, mono downmix or speaker fallback is performed.

FLAC needs no lossy encoder-delay correction. MP3 continuity is verified only with consistent
Xing/LAME-compatible delay/padding or validated `iTunSMPB`; AAC uses validated MP4 priming/edit-list
and sample-duration data (or consistent `iTunSMPB`). Missing, invalid or contradictory metadata is
reported as `continuity_unverified` in decoder/player diagnostics, not advertised as gapless.
Trimming removes only established codec priming/padding, never intentional recorded silence.
Lossy sources remain lossy: fixture qualification requires exact intended frame counts and zero-frame
best alignment at joins, with less than 700 PCM16 RMS error overall and less than 1500 at boundaries;
FLAC concatenation is sample-exact. Those numerical tolerances are decoder tests, not acoustic proof.

The HAL constructs `HiFiOutput(shared_pyaudio, device_name_fragment="PCM2704", on_emit=observer)`.
It borrows AudioHAL's single PyAudio owner, opens only a matching stereo-capable output at 44.1 kHz PCM16,
and exposes `start(render, on_error, on_emitted=receipt)`, `stop()`, `close()`, `set_level(level)` and `emitted_frames`.
Its callback is the sole consumer of music frames. The physical activity observer receives only
post-attenuation nonzero frames, while source emission accounting correctly includes mute. Callback
status/device loss/stopped-stream failures fence further rendering and require a fresh explicit resume.
For host outage silence accounting, optional `on_activity(seconds)` reports the complete non-silent
callback duration plus `max(0, output_buffer_dac_time - current_time)`, not merely the number of
nonzero samples. Muted/zero callbacks do not extend this DAC-aware silence deadline.
AudioHAL closes its retained hi-fi outputs before terminating PyAudio; per-conversation SDK cleanup
does not own or close music.

Music level starts at **50% digital amplitude**, persists independently of speech/reading and uses
**10 percentage points** for relative up/down, clamped to 0–100. Zero is valid mute; 100 is unity,
never added gain. There is no normalization or amplifier control. The amplifier determines acoustic
loudness: a percentage is not a loudness/safety guarantee.

## Voice tools and host authorization

`MusicTools(player, catalog_callable, recency, host, activation_for=trusted_lookup,
volume_only=trusted_classifier)` registers the music player once. Install both `handlers()` and
`declarations()` in the process-wide tool registry:

| Tool | Surface |
| --- | --- |
| `music_find` | Query/scope browse, stable three-choice list ids, `more` pagination |
| `music_play` | Resolve query or list ordinal; explicit consent for near matches |
| `music_queue` | append/play_next/after_this_track/list/remove/clear |
| `music_control` | pause/stop/resume/next/previous |
| `music_volume` | absolute level or relative up/down |
| `music_status` | requested local snapshot, no start |

Choice windows bind to their exact catalog version; stale windows are refused instead of selecting
replacement audio. All starts use generation-fenced host tickets, deferred until function response,
closing cue and SDK teardown finish. Successful start tools request conversation closure and suppress
generic acknowledgment. Incomplete selections attach the bundled `MUSIC_INCOMPLETE` host warning:
physical warning completion is required before start; missing/failed/stale receipt prevents it.
Persisted queued incomplete selections retain this requirement for resume/navigation. The model cannot
assert that it delivered the warning.

Queue mutations/errors report activation events and forfeit volume-only resumption. The optional
volume-only classifier uses trusted dispatcher context, **not model arguments** (a `volume_only`
argument is rejected). The host resumes at closure only music playing immediately before that same
activation, with no intervening queue/error/ownership/unrelated request. Already-paused and stale/mixed
requests remain paused. Global host outage suspension fences music; connectivity recovery never resumes it.

## Verification

Hermetic checks (no hardware playback/recording):

```sh
uv run pytest -q tests/test_music_catalog.py tests/test_music_recency.py tests/test_music_resolve.py
uv run pytest -q tests/test_music_player.py tests/test_music_decode.py tests/test_music_tools.py tests/test_audio_hifi.py
uv run ruff check src/jaapje/music src/jaapje/audio_hifi.py tests/test_music_*.py tests/test_audio_hifi.py
uv run pyright src/jaapje/music src/jaapje/audio_hifi.py
```

Tiny real ffmpeg fixtures exercise supported codecs and exact decoded sample counts; fake callbacks
exercise controls, gapless PCM concatenation, bounded lookahead, queue identity, muted emission,
independent level, paused restart, progress/recency receipts, output failure, deferred starts,
required warning receipts and trusted volume-only positive/negative cases. A discarded callback
render never advances progress or recency: only the output's post-fence emitted receipt does.
`HiFiOutput.render_diagnostic(pcm, sample_rate=44100, channels=2, sample_width=2)` is an asynchronous,
at-most-two-second callback-evidenced route test for the trusted admin adapter; it bypasses music
recency, temporarily uses the pre-bounded signal unchanged and restores music attenuation.
Cancellation fences output. Its returned frame count is not acoustic acceptance.

Remaining operator gates, requiring the present user's fresh explicit go-ahead:
representative administrator-library import; PCM2704 stereo separation/format and real-output
gapless continuity; 500 ms local-detection/resolved-pause silence and one-second ready start;
unplug/replug, storage/reboot, outage grace/cutoff/recovery and reading/music handoffs on device;
the single external-hi-fi 30-minute/twenty-wake trial (zero false activations, at least 19/20
recognized and silenced within one second of keyword end). No physical/acoustic result is claimed.

