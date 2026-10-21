# Memory release acceptance (#31 §11, #57)

Operator checklist for the memory system built in #42–#56 and #32. For each release
scenario of #31 §11 and its Testing Decisions it lists what automated tests already
prove, which throwaway smokes were run during implementation (from the ticket notes),
and the device or live-speech steps that remain, with the expected observations.

**Status:** none of the device/live-speech steps below has been run as part of this
checklist. Record each outcome, its date, the commit, the Live model and any limits as a
comment on #57. A hermetic test or a synthetic-log run is not evidence of live recall,
Dutch ASR quality or semantic extraction quality.

## Setup on the device

1. Work on a disposable memory root, or back up the real one first
   (`cp -a memory memory.bak-$(date +%F)`, including `memory/.state`).
2. Start the learning deployment:

   ```bash
   task start -- --input-device XVF3800 --output-device XVF3800 \
     --diagnostic-log-dir /mnt/ssd/jaapje/logs --diagnostic-mount /mnt/ssd
   ```

   Add `--memory-root`/`--memory-state-dir` for a disposable root. Check the startup
   log for the admin panel line `[Beheer] Paneel op http://100.x.y.z:8080/ (tailscale0)`.
3. Observe with: the memory files (or the panel's **Geheugen**/**Voorkeuren** pages),
   the `[Health]` lines (`memory`, `transcript`, `habit_analysis`), and the
   diagnostic log's `tool_call`/`tool_result` records
   (`jq 'select(.event=="tool_call" or .event=="tool_result")'`
   over `/mnt/ssd/jaapje/logs/diagnostic-*.jsonl`).
4. "Reconnect" below means: end the Live session (Ctrl+C) and start again, so the
   next connection gets freshly assembled context.

## Measurements (2026-10-20, Raspberry Pi 4, `addin-memory`)

A throwaway script (deleted afterwards) built a temporary memory root through the
public `MemoryStore` commands: 12 people (3 pinned), 6 books, 40 notes (20 pinned),
6 preference topics with three explicit settings, 6 habit topics with 1–3 evidence
lines each plus one `!!!` and one `xxx` line, today's newspaper edition, the starter
attribute registry; 72 Markdown files. It used the repository's `personality.txt`
(934 characters).

| Quantity | Result |
|---|---|
| Memory section of the instruction | 14,154 characters (pinned bodies ≈5.7k, filename index ≈4.9k, rules/policy ≈2.2k, progress summaries ≈0.4k) |
| Full system instruction (personality + memory) | 15,090 characters, ≈3.8k tokens estimated as characters/4 (not counted by a tokenizer) |
| Context assembly, `MemoryStore.session_context` | median 14–16 ms, p95 16–24 ms (2 runs × 100) |
| Context assembly through `MemoryWorker.instruction_provider` | median 15–16 ms, p95 17–20 ms |
| `readMemory` through `MemoryWorker.read` | median 0.8–1.8 ms, p95 ≤ 2.3 ms, max 5.6 ms (person, book, note, habit topic; 200 reads each) |

#44 measured 10.5k characters and 4.4 ms on 71 files before people, notes, progress and
habit sections existed. Local filesystem work stays negligible next to a model round
trip; the real cost of an unpinned lookup is the extra Gemini tool exchange, which only
a live session can measure (see L2).

## Scenarios from #31 §11

### S1 — Fallbacks, reconnect, ambiguity, pinning and renames

- **Automated:** `tests/test_memory.py`
  (`test_fresh_install_uses_fallbacks_without_storing_them`,
  `test_unpinned_preference_survives_reconnect_and_is_read_on_demand`,
  `test_live_session_write_is_in_the_rebuilt_context_after_reconnect`,
  `test_context_seeds_only_pinned_bodies_and_indexes_every_record`,
  `test_empty_and_unloaded_domains_render_differently`,
  `test_unpinned_defaults_seed_their_path_and_read_instruction_not_settings`);
  `tests/test_memory_people.py` (`test_ambiguous_names_and_relationships_never_pick_or_mutate`,
  `test_full_name_alias_and_relationship_update_the_same_pinned_record`,
  `test_simulated_live_fact_is_read_back_after_reconnect`);
  `tests/test_memory_renames.py` (`test_identity_changes_rename_the_record_keeping_pin_and_contents`,
  `test_external_renames_and_pin_toggles_are_visible_on_the_next_read`,
  `test_administrator_pins_and_unpins_any_record_keeping_its_bytes`);
  `tests/test_memory_progress.py` (`test_current_book_is_the_latest_played_and_ties_are_surfaced`).
- **Smokes done:** #48 integration smoke on the public `MemoryStore` (registry writes,
  updating a caregiver-named book with a literal `%` without duplication).
- **Remaining (live speech):** L1–L9 below.

### S2 — Storage failures, caregiver edits, interrupted renames

- **Automated:** `tests/test_memory.py` (`test_failure_before_replacement_reports_nothing_changed`
  with injected `EIO`/`ENOSPC`, `test_failure_after_replacement_reports_uncertain_outcome`
  with `EIO` on the directory fsync,
  `test_cooperative_advisory_lock_blocks_writes`,
  `test_worker_timeouts_report_truthfully_and_bar_mutations_until_settled`,
  `test_symlinked_records_are_refused`);
  `tests/test_memory_renames.py` (`test_a_crash_at_each_rename_step_is_diagnosed_and_recovered_at_startup`,
  `test_storage_failures_during_a_rename_are_reported_truthfully_and_recovered`,
  `test_an_edit_during_a_rename_leaves_a_pending_intent_that_blocks_only_its_domain`,
  `test_a_caregiver_edit_between_plan_and_publish_is_a_conflict_without_overwrite`);
  `tests/test_memory_habit_merge.py` (`test_partial_multi_topic_failure_is_reported_and_replay_safe`,
  `test_a_caregiver_edit_during_extraction_invalidates_the_plan`);
  `tests/test_admin_editor.py` (stale-revision and deadline tests).
- **Not covered by a dedicated test:** a read-only, missing or truly full memory root on
  the device filesystem (`ENOSPC`/`EIO` are injected in tests). Health never shows the
  storage category (`storage_denied` etc.); it reports `failures.initialize: unavailable`
  and `failures.write: write_unavailable`, while the tool result's Dutch message states
  the cause.
- **Remaining (device; steps 1 and 3 need a spoken request):**
  1. Start once on a disposable root so the skeleton exists, stop, `chmod -R a-w` that
     root and start again → startup cannot open `memory/.lock`, so health shows
     `memory` degraded with `failures.initialize: unavailable`; voice keeps working. Ask
     Jaapje to store a preference → it says it could not store it and why, nothing changes
     on disk, and health adds `failures.write: write_unavailable`. Restore permissions
     and restart → health is `ready` again (a successful write alone does not clear the
     startup failure).
  2. Delete the disposable root and start → the skeleton is recreated (missing parent
     directories too; empty domains, starter registry, no fictional records). Then point
     `--memory-root` below a directory the runtime account cannot write (e.g. a
     root-owned `/opt/jaapje-test/`) → health shows `failures.initialize: unavailable`
     and voice still works; a voice write is refused truthfully
     (`failures.write: write_unavailable`).
  3. While Jaapje runs, `flock memory/.lock sleep 30` and ask it to store a preference →
     Jaapje says the memory is busy; nothing is written.

### S3 — Replay, partial publication, corroboration, pending lines

- **Automated:** `tests/test_memory_habit_merge.py`
  (`test_a_replayed_day_or_overlapping_window_does_not_double_count`,
  `test_partial_multi_topic_failure_is_reported_and_replay_safe`,
  `test_three_dates_corroborate_one_challenger_without_deleting_either_line`,
  `test_three_same_day_events_or_different_alternatives_do_not_supersede`,
  `test_corroboration_never_supersedes_a_protected_predecessor`);
  `tests/test_memory_habits.py` (`test_session_context_shows_caregiver_habits_but_not_rejected_or_pending_lines`);
  `tests/test_habit_analysis.py` (`test_scheduled_fixture_visible_in_next_connection_and_replay_deduplicated`,
  `test_partial_publication_counts_once_and_persists_topic_results`).
- **Remaining:** none beyond the real-log run in S5; this logic is deterministic.

### S4 — Markers, protection, semantic assessments, metadata, resets

- **Automated:** `tests/test_memory_habit_merge.py` (`test_nested_marked_lines_keep_every_byte`,
  `test_known_rejected_identities_and_text_are_blocked_across_topics`,
  `test_a_doubtful_candidate_is_excluded_while_an_unrelated_one_publishes`,
  `test_removed_metadata_cannot_fabricate_or_receive_evidence`,
  `test_deleting_a_learned_habit_floors_its_pre_reset_evidence`);
  `tests/test_memory_habits.py` (`test_marker_after_any_whitespace_and_structural_tokens`,
  `test_rejection_wins_over_authority`); `tests/test_admin_editor.py`
  (`test_habit_reset_recreates_empty_topics_and_blocks_pre_reset_evidence`).
- **Sigils `???`/`~~~` and prompted answers (automated):** `tests/test_memory_habits.py`
  (`test_review_sigils_combine_in_any_order_and_hide_the_line`,
  `test_rejection_beats_every_sigil`, `test_sigils_count_only_at_the_line_start`);
  `tests/test_memory_habit_merge.py`
  (`test_an_add_starts_tentative_and_only_unprompted_evidence_lets_it_go_live`,
  `test_prompted_answers_alone_never_let_a_challenger_supersede`,
  `test_a_stale_tentative_line_is_removed_and_its_old_evidence_floored`,
  `test_a_proposal_stays_hidden_through_promotion_and_updates`);
  `tests/test_habit_extraction.py` (`test_prompted_answers_need_a_heard_completed_suggestion`,
  `test_sensitive_inferred_and_derived_candidates_become_proposals`);
  `tests/test_admin_editor.py` (`test_review_decisions_in_the_editor_never_add_authority`,
  `test_accept_and_reject_actions_on_a_proposal`); `tests/test_admin_mission.py`
  (`test_dashboard_counts_proposals_per_record_and_tentative_lines`). Sensitivity and
  inference flags are the model's best-effort judgement; only `???` inheritance from a cited
  `???` line is enforced in Python.
- **Smokes done:** #32/#52 real-Gemini harness runs on the synthetic fixture
  (`tests/fixtures/habit_analysis/`, 21 completed turns, 3 dates): 3 valid candidates;
  the protected paraphrase, changed-key duplicate and cross-topic contradiction did not
  appear, and in the #32 evaluation 2 `rejected_match` + 1 `protected_conflict` were
  excluded. Later runs with the final #32 mission ended in Gemini `ServerError`, so the
  final mission's behaviour is **not observed**. Details: [runtime operations
  §#52](issue-34-runtime-operations.md#issue-52-habit-extraction-inspection).
- **#57 rerun (2026-10-20 20:42 CEST, `gemini-3.8-flash`, current `habit-mission.txt`,
  temporary copy of the synthetic fixture, `--since 2026-10-01 --until 2026-10-20`):**
  the log read was clean (21 completed user turns, 3 source dates, no skipped lines, gaps
  or damaged turns), then extraction failed with `extraction_error:ServerError` after
  about two minutes. No retry; the copied inputs stayed byte-identical.
- **Sigil mission run (2026-10-21 10:16 CEST, `gemini-3.8-flash`, the `???`/`~~~` mission
  and schema, temporary copy of the synthetic fixture, same window):** clean log read
  (21 turns, 3 dates), one chunk, **3 validated, 0 rejected, 0 merge-rejected**: ADDs
  for Mulisch after dinner, "Vraagt na het uitlezen van Trouw om NRC" (the transition's
  condition preserved) and 15-second rewinds, each pooling all three dates, so the dry
  run created them live (no `~~~`). No candidate was flagged sensitive, inferred or
  prompted, and none cited a derived line (the fixture has no such material). The
  protected paraphrase, changed-key phone duplicate, cross-topic radio contradiction,
  jazz suggestion, generated Volkskrant arguments and interrupted Telegraaf did not
  appear. Inputs stayed byte-identical.
- **Remaining (network, no speech):** on real logs, check that health/finance-type
  conclusions arrive flagged `sensitive`, rhythm inferences `inferred`, and `ja`/`nee`
  answers in `prompted_evidence_event_ids`; list every missed paraphrase, new-key
  duplicate and cross-topic contradiction. These flags and semantic protection stay
  best-effort; report misses, do not claim coverage.

### S5 — Evidence provenance and opt-out

- **Automated:** `tests/test_habit_extraction.py`
  (`test_recorded_response_never_uses_generated_or_unfinished_evidence`,
  `test_reconstructs_deltas_in_ledger_order_and_excludes_sequence_gaps`,
  `test_gap_evidence_and_out_of_chunk_citations_are_rejected`);
  `tests/test_transcript.py` (`test_tool_events_are_agent_actions_linked_to_their_turn`,
  `test_learning_reader_ignores_opt_in_segments_in_the_same_directory`);
  `tests/test_habit_analysis.py` (`test_optout_disables_learning_not_existing_memory`).
- **Remaining (device):**
  1. L10 (tagged tool records on the SSD).
  2. After at least 10 completed user turns on 3 separate dates of real use, let the
     03:00 run happen (or press **Analyse nu starten**). Expect on the Dashboard either
     `success` with published topics or a healthy skip; in `habits/` only lines grounded in
     the user's own completed words, with absolute dates; nothing from Jaapje's replies or
     generated tool arguments. No such run has been observed yet (#53, #56 runs ended in
     `extraction_provider_error`).
  3. Start with `--no-transcripts`: health shows `learning: false`, the Dashboard shows
     analysis disabled, and memory still answers (ask for a stored phone number).

### S6 — Clock, scheduling, alerts, cancellation

- **Automated:** `tests/test_habit_analysis.py` (`test_local_midnight_and_dst_wall_schedule`,
  `test_restart_late_catchup_runs_only_current_date`,
  `test_manual_timer_and_direct_triggers_share_single_admission`,
  `test_failure_alert_survives_restart_skips_preserve_and_success_clears`,
  `test_shutdown_during_extraction_cancels_manual_task_and_closes_both_handles`,
  `test_timer_waits_before_three_and_cutoff_frozen_across_midnight`);
  `tests/test_memory_notes.py` (`test_request_crossing_midnight_uses_input_time_not_handler_time`,
  `test_weekdays_and_unsupported_date_wording_require_clarification`);
  `tests/test_admin_mission.py` (`test_run_is_admitted_immediately_and_a_concurrent_trigger_is_refused`,
  `test_failure_alert_persists_across_restart_and_clears_only_on_success`).
- **Smokes done:** #53 device run on copied synthetic logs and #56 headless Chromium run:
  admission, refusal of a second trigger and a truthful `failed / extraction_provider_error`
  with nothing published or retried.
- **Remaining (device):** leave Jaapje running over a night and confirm one attempt at
  ~03:00 Europe/Amsterdam in the Dashboard; restart late in the morning and confirm no
  second attempt for that date. Measurements: see above.

## Testing Decisions seam (#31)

| Requirement | Automated evidence |
|---|---|
| Seven mutation tools, assert file contents | `test_memory.py`, `test_memory_people.py`, `test_memory_notes.py`, `test_memory_progress.py` |
| Pure merge with counts, marked bytes, blocking | `test_memory_habit_merge.py` |
| Marker parsing across whitespace/structural tokens | `test_memory_habits.py` |
| Prompt assembly (pinned only, empty vs. unloaded, `xxx`/backups excluded, summaries) | `test_memory.py`, `test_memory_habits.py`, `test_memory_progress.py` |
| Person discovery, ambiguity, alias updates | `test_memory_people.py` |
| Renames, pin changes, stale paths | `test_memory_renames.py`, `test_memory.py` (`test_stale_path_returns_not_found_with_the_refreshed_domain_index`) |
| One-record reads, out-of-root paths, symlinks | `test_memory.py` (`test_read_memory_*`) |
| Skeleton, resets, atomic writes, `.bak`, below-threshold no-op | `test_memory.py`, `test_admin_editor.py`, `test_memory_habit_merge.py`, `test_habit_analysis.py` (`test_volume_threshold_counts_completed_turns_and_distinct_dates`) |
| Attribute registry | `test_memory_people.py` (`test_registry_*`) |
| Registry/declaration guard, no habit writer | `test_memory_habits.py` (`test_no_live_tool_writes_habits`) |
| Extraction harness | `task test-habit-analysis` (manual, network; see S4) |

Code check (#57): every memory file write goes through `jaapje.memory._storage`; no other
module writes under the memory root, `tools.py` registers exactly the seven writers plus
`readMemory`, and there is no `recordHabit` or legacy single-file writer.

## Live-speech steps (collected from #43–#56)

Each needs someone speaking to the device. Expected observation follows the arrow.

- **L1 (#43)** Say "Trouw wil ik altijd op 80% snelheid" and "praat wat korter"; reconnect →
  `preferences/_kranten.md` has `newspaper_speed: 0.8`, `_defaults.md` has
  `personality: kort`, and the reply style is short after reconnect. On a fresh root,
  before any such request, `_defaults.md` holds only its heading (no stored gezellig/Trouw).
- **L2 (#44)** Unpin `preferences/_kranten.md` (panel **Losmaken**); ask about the paper speed →
  a `readMemory` `tool_call` for `preferences/kranten.md` precedes the answer; note the extra
  response delay.
- **L3 (#44)** Ask for a personal fact that is not stored → after any lookup, "Dat weet ik
  niet"; no invented value.
- **L4 (#44)** Unpin `preferences/_defaults.md`, reconnect, say "Jaapje" → `readMemory` of
  `preferences/defaults.md` before the first answer, then the stored personality.
- **L5 (#45)** "Het nummer van Wim is 06 12345678"; reconnect; "Wat is het nummer van Wim?" →
  `+31612345678` from `people/…Wim….md`. Ask for an unknown person's number → honest
  "weet ik niet". With two people matching "Wim" → Jaapje asks which one; no file changes.
- **L6 (#46)** "Wim wordt ook Willy genoemd", then "Mijn zoon heet eigenlijk Willem Jansen";
  reconnect → found by the new name, the file keeps its pin, and Jaapje uses the new path.
- **L7 (#47)** "Onthoud dat de tandarts morgen belt"; reconnect; ask about it → the ISO date of
  tomorrow. "Vergeet dat" → only that note file is gone. "De tandarts komt dinsdag" → Jaapje
  offers next Tuesday's ISO date and saves only after confirmation. Pinned notes are never
  announced unprompted.
- **L8 (#48)** Store book progress by voice; reconnect → the current-book summary resumes it.
  With two books tied for the latest play time → Jaapje asks which one. A newspaper article
  marked read is not offered again after reconnect. (No playback/scraping produces these
  calls yet; they are spoken requests only.)
- **L9 (#50, #55)** With a caregiver `!!!` line and an `xxx` line in `habits/_dagritme.md`,
  ask about the daily routine → the `!!!` line is used, the `xxx` line is never mentioned.
  After a panel correction of a phone number, a reconnect gives the corrected number.
- **L10 (#49)** Hold a conversation with a tool call under the SSD profile → the diagnostic
  log has `tool_call`/`tool_result` records with `actor: "agent"` and `caused_by_turn_id`.
- **L11 (#54–#56)** The tailnet browser and audio-health comparisons in
  [admin panel § Verification](admin-panel.md#verification), its editor checklist (#55) and
  the mission/analysis checklist (#56).
