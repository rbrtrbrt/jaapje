# Rich diagnostic logging, not privacy minimisation

Jaapje's diagnostic log deliberately records full ASR transcripts, system responses,
tool calls and results — it is not privacy-minimised, despite the user being a
vulnerable 92-year-old whose daily conversation touches health, money and family.
The sole reader of this data is the administrator, who is the user's son, lives
inside those same matters as his father's day-to-day assistant, and needs rich
real-world data to tune the system. Usability and usefulness take precedence over
privacy minimisation here; a reasonable reader would assume the opposite, hence this
record.

## Consequences

Logging breadth and learning breadth are deliberately separate knobs. The log
captures everything; what the nightly habit analysis is permitted to *derive* from it
is governed by a mission prompt kept as an editable artifact alongside
`personality.txt`. The mission starts broad and is expected to narrow over time based
on observed real-world usage — a decision that cannot responsibly be made up-front
without data, and which must therefore be changeable by editing text rather than
code.

Transcript text is sent to Gemini by the nightly analysis job. This adds no new
data-egress surface for those activated conversations, since Gemini Live already
processes their speech in real time. Global wake-word-only listening is local:
[issue #59](https://github.com/rbrtrbrt/jaapje/issues/59) requires no open Live session
or microphone upload between conversations; it is not passive transcript collection.

Logs live on the SSD rather than the SD card. Space is not the reason — write
endurance is. Steady per-utterance logging to the SD card would wear out the one
component whose failure bricks a device its user cannot recover himself.

## Optional conversation audio (R1, #117)

The administrator requested audio during the first days/weeks because the user cannot
reliably describe failures afterward. A separate, initially disabled conversation archive
retains processed microphone and actually rendered device speech/cues for activated
interactions only, including diagnostic evidence of failed/incomplete interactions.
It does not archive idle-room listening or turn generated-but-unplayed model audio into
hearing evidence. The persistent tailnet administrator switch starts on the next
activation and stops new capture immediately when disabled; old recordings remain.

Audio stays on private SSD storage with independent 14-day/20-GiB retention and native
administrator playback/download. It is not sent to a second transcription service or
read by habit analysis; canonical text JSONL remains the sole learning source.
Recorded audio is especially sensitive and may include nearby people, cue echo and
speech that the Live playback gate did not forward. Obtain participants' consent.
Tailscale/private filesystem permissions remain the access boundary, not encryption;
downloaded copies and backups are outside automatic retention.
