# Jaapje

Voice-first AI assistant device for visually impaired users, built on Raspberry Pi.

## Tech Stack

This project uses Python with the Google GenAI SDK (google-genai). Single-process architecture — no TypeScript or Bun. The software is intended to run on a Raspberry Pi 4 with Tailscale as the security protection.

## Agent skills

### Agent browser

The Agent Browser skill has been installed. Use this skill for all browser interactions.

### Issue tracker

Issues live as GitHub issues. The PRD, spikes, user stories, tasks and bugs all live as issues on the Github issueboard. Use the `gh` CLI. See `docs/agents/issue-tracker.md`.

### PRD

The PRD lives in Github issue #1.

### Triage labels

Five canonical roles mapped to default label strings. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context repo. See `docs/agents/domain.md`.
