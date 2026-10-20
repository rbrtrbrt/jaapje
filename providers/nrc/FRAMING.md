# NRC — Framing

> Historical spike framing. The text-only/no-media assumptions below are superseded by the [October 2026 edition-reading recon](recon/edition-reading-2026-10.md). The current target includes dated editions, downloaded NRC MP3 playback, and an explicit Gemini 3.8 text-to-speech alternative; see the [provider index](README.md).

## Print-edition mental-model anchor

The End User's mental model of NRC is the printed edition: an Edition of a given date is divided into Sections (rubrieken) such as Binnenland and Buitenland, each holding a lead story and further Articles, with the Voorpagina naming the day's chosen articles.

## Surface we bind to

This binding targets the **nrc.nl website**. The NRC e-paper / print edition as a separate surface is **out of scope** — print is the mental model, not the surface we bind to. The website is one rendering of the edition; our domain vocabulary comes from print, the technical binding talks to whatever the website exposes.

## Newspaper simplifications vs Passend Lezen (spike #2)

NRC is a **text** provider: article bodies are scraped and read aloud via Gemini TTS (per `AGENTS.md`), then cached to SSD. Compared to the audiobook provider (#2) this means:

- No media delivery (no audio files fetched from NRC).
- No DRM.
- No streaming or seek.

This shrinks the recon surface and lets the spike focus on the recon→spec→skill loop rather than transport mechanics.

## Goal

Prove the recon→spec→skill loop on a newspaper provider whose website is web-first but whose mental model is print-first.
