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
