# Research: Passend Lezen official newspaper and download sources

**Research date**: 2026-10-20  
**Scope**: Public first-party Passend Lezen, Dedicon and Webbox manufacturer documentation for Jaapje. No authenticated account access, subscriber publication downloads, credentials or implementation. Public title metadata and manuals only. Sources describe supported use, not a tested Jaapje integration.

Separate [authenticated recon](passend-lezen-recon-2026-10.md) and [voice-intent catalogue](passend-lezen-voice-intents-2026-10.md) record verified Trouw/NRC EKT readers, the authenticated EKT resolver, DAISY 2.02 `textOnly` and complete rendered-text/offline snapshots. A further fresh-login check on 21 October discovered Trouw's new issue from the normal subscription list and acquired its full text without a supplied URL or constructed issue ID. These observations supersede the earlier access/latest-discovery blockers for the exercised cases; repeated-day reliability, archive coverage and production TTS remain unverified.

## 1. Findings that matter for Jaapje

- **Electronic newspapers (Elektronische Kranten en Tijdschriften, EKT) are text-based; spoken newspapers are a separate audio product.** The current [Passend Lezen newspaper overview](https://nieuw.passendlezen.nl/kranten-en-tijdschriften) calls EKT a text file, with adjustable text size and speech-software playback. It explicitly lists the Online Player, Passend Lezen app and other reading aids. It calls EKT the complete paper edition, but **the NRC/Trouw catalog records qualify this as editorial articles only**, not an unqualified facsimile including every visual/advertisement.
- **For both NRC and Trouw the spoken product is a weekly selection; EKT appears six times weekly.** These are not two clients for an identical daily audiobook. See the title-specific evidence below.
- **A text-bearing product is documented; public developer/export support is not.** The separate authenticated recon demonstrates an EKT-specific play-link resolver and complete text extraction through the authorized Dedicon renderer. Raw content bodies use an opaque `data-enc` wrapper, not immediately readable article HTML. Public docs do not establish a supported arbitrary export interface or permission to send text to any cloud TTS vendor. Spoken-product headings still must not be substituted for EKT article bodies.
- **Full offline spoken-book use outside the Passend Lezen app is explicitly documented.** The [21 January 2026 announcement](https://nieuw.passendlezen.nl/nieuws/2026/01/wist-je-dat...-je-boeken-kunt-streamen-en-downloaden) says a spoken book downloaded on a computer can play in another program, “bijvoorbeeld als mp3.” Electronic **books**, by contrast, download only inside the app. EKT is a separate product and must not inherit the book-export claim.
- The Webbox manufacturer found is **Sensotec**, not “Sensis”: [webbox.nl](https://www.webbox.nl/) currently redirects to its [Sensotec product page](https://nl.sensotec.com/sensotec-webbox-3-audioboekspeler-en-gesproken-tv-ondertiteling/). Searches for Sensis did not locate relevant first-party documentation.

## 2. Exact NRC/Trouw products

Public catalog records, retrieved without login:

| Title | Spoken streaming / Daisy-cd | Electronic K&T |
| --- | --- | --- |
| [NRC Handelsblad](https://nieuw.passendlezen.nl/zoeken/periodieken/2.91482/nrc-handelsblad/) | `a000060`; “Verschijnt elke week - Weekselectie”; duration field `3:30`; “Nederlandse stem”; available | `t000627`; “Verschijnt zes keer per week - Bevat alleen redactionele artikelen”; available |
| [Trouw](https://nieuw.passendlezen.nl/zoeken/periodieken/2.91488/trouw/) | `a000057`; “Verschijnt elke week - Weekselectie”; duration field `3:30`; “Nederlandse stem”; available | `t000616`; “Verschijnt zes keer per week - Bevat alleen redactionele artikelen”; available |

The format-specific detail cards expose **Abonneer**, **Nieuwste editie afspelen**, **Naar alle edities** and **Abonnement opzeggen**. Their presence is public UI evidence, not evidence that this research subscribed or played an edition. The NRC static extractor initially omitted the dynamic cards; the [rendered public-page extraction](https://r.jina.ai/https://nieuw.passendlezen.nl/zoeken/periodieken/2.91482/nrc-handelsblad/) exposed them. Public catalog lists independently show both “Gesproken” and “Elektronisch K&T” for [NRC (page 4)](https://nieuw.passendlezen.nl/zoeken?&readingforms%40book=%5B%22Kranten%20en%20Tijdschriften%22%5D&page%40pagination=4) and [Trouw (page 6)](https://nieuw.passendlezen.nl/zoeken?&readingforms%40book=%5B%22Kranten%20en%20Tijdschriften%22%5D&page%40pagination=6).

**Source inconsistency:** The [general newspaper overview](https://nieuw.passendlezen.nl/kranten-en-tijdschriften) places both “Verschijnen 1 keer per week met items uit de papieren versie van die week” and “Worden net zo vaak uitgebracht als de papieren versie” under spoken publications. Those bullets cannot define one universal cadence. For NRC/Trouw use the explicit weekly-selection detail cards, not the generic same-frequency bullet. Likewise, “complete edition” in the overview does not erase the title-specific “editorial articles only” restriction. Exact publication times, missing-article behavior, editions retained and weekend/supplement coverage were not established.

The [overview](https://nieuw.passendlezen.nl/kranten-en-tijdschriften) states newspaper/magazine subscriptions are included free within membership. This is not the same as a separate commercial NRC/Trouw website subscription. The [current homepage](https://nieuw.passendlezen.nl/) says the free route through an ordinary public-library membership gives **only spoken books**; do not assume it includes newspapers/EKT.

## 3. Delivery and client constraints

### Current website and iOS app

The current [newspaper overview](https://nieuw.passendlezen.nl/kranten-en-tijdschriften) explicitly advertises EKT reading through the Online Player, Passend Lezen app or another aid, with speech software. Therefore a blanket claim that EKT is Webbox-only, or unavailable in the current iOS app, is **not supported by these current sources**. This research did not establish when any earlier restriction changed.

The [current app FAQ](https://nieuw.passendlezen.nl/veelgestelde-vragen/app) describes:

- Passend Lezen account login; free app for members on iOS and Android.
- Newspaper/magazine access under **Abonnementen**, then a title and available editions.
- Subscription management via **Wijzigen** (iOS) / **abonnementen beheren** (Android).
- Only electronic newspaper/magazine subscriptions can be cancelled by the user **in the app**; other titles require Klantencontact. This is an app-specific constraint, not a conclusion about every website cancellation path.
- Pre-downloaded titles can play without internet; **meer opties → downloaden** and **download verwijderen** are distinct operations from **inleveren**.

The official [iOS manual, July 2026](https://3eeb8fe9-6553-11e7-b33e-0287636382f5.s3.eu-west-1.amazonaws.com/passendlezen__prod/uploads/945b5072716203d1557a3b90.docx), linked from that FAQ, adds:

- Bookshelf contents, reading position and bookmarks sync online; it names connected DAISY players including the Webbox as other clients.
- Newspaper/magazine editions cannot be returned; they update automatically when a new edition appears. Books can be returned from the shelf.
- Removing a download and returning a loan are separate controls. **Afmelden** removes downloads and forgets login details.
- “Tekst zoeken” searches the digital text actually present, but “Meestal bevatten onze titels geen tekst.” In “Audio en tekst” mode the large display is described as the **table of contents**. Neither label establishes a full transcript for an audio title.

The developer's [Apple listing](https://apps.apple.com/nl/app/passend-lezen/id1596256421) documents streaming, optional offline downloads, DAISY navigation, background audio and VoiceOver. At retrieval it lists version 5.13.3 and iOS/iPadOS 12 or later. It explicitly mentions downloading books and magazines; it does not resolve offline EKT support per newspaper/edition. Its generic audio-oriented description is less specific about EKT than the current newspaper overview.

**Verified in the authenticated recon:** both NRC and Trouw readers expose article bodies/navigation through DAISY 2.02 `textOnly` with encoded raw content rendered as HTML. Complete text snapshots reloaded offline. Trouw's normal latest-discovery path additionally worked after fresh login on 21 October. **Still unresolved:** browser-independent decoding, sustained reliability, comprehensive archive coverage, production TTS and physical iOS/Webbox behavior. No official portable plaintext download was demonstrated.

### Webbox3

- Current [Passend Lezen reading-aids FAQ](https://nieuw.passendlezen.nl/veelgestelde-vragen/leeshulpmiddelen): an internet DAISY player can download and/or stream books, newspapers and magazines. Webbox must first be coupled to the account by giving Passend Lezen its **five-digit device serial number**. Thus ordinary website credentials alone are not documented as sufficient for that hardware client.
- The [Sensotec Webbox3 program guide, November 2023](https://download.solrad.nl/Gesproken_programmagids.pdf), still linked from the current manufacturer page, lists under **Lectuur → Passend Lezen (apart lidmaatschap)** a **Leesmap met gesproken en dagelijkse elektronische kranten en tijdschriften**. It separately lists **Actualiteiten → Online kranten** (400+ public newspaper/news websites). Those two sources of news must not be conflated.
- The [current product page](https://nl.sensotec.com/sensotec-webbox-3-audioboekspeler-en-gesproken-tv-ondertiteling/) advertises online DAISY playback over Wi-Fi/cable, a spoken menu and USB/SD connections. It is evidence of the current product offer, not a current title-level EKT compatibility matrix.
- The linked [Dutch Webbox3 manual, copyright 2024](https://downloads.sensotec.com/Manuals/NL/Sensotec_Webbox_manual-NL.pdf), §5.9, says the synthetic voice reads menus, websites and other texts; voice choice can be adjusted. §5.12–5.13 describes local USB/SD/internal-memory playback and downloading an eligible current file or all files in a structure; live radio/subtitles cannot download. **This generic capability does not prove NRC/Trouw EKT text export or offline EKT availability.** The manual's library subscription examples are Belgian (Luisterpunt, Kamelego, Transkript/Anderslezen), so do not apply those account conditions to Dutch Passend Lezen.

**Historical/current distinction:** The dated 2023 guide directly documents Passend Lezen electronic newspapers on Webbox, but expressly says it is a snapshot. The 2024 manual is currently linked yet is not a fresh 2026 validation of that service. Current Passend Lezen FAQ confirms account pairing and general playback; no physical Webbox was exercised.

## 4. DAISY does not automatically mean article text

The [Passend Lezen reading-aids FAQ](https://nieuw.passendlezen.nl/veelgestelde-vragen/leeshulpmiddelen) describes **spoken** books, newspapers and magazines as DAISY, including chapter/paragraph/page navigation and bookmarks. [Dedicon's DAISY explanation](https://www.dedicon.nl/artikel/cases/lezen-met-een-daisy-speler/) describes human-recorded audio with a navigation structure, while noting that some pocket players separately use TTS for text files (`txt`, `xml`, `html`, `doc`). [Dedicon production](https://www.dedicon.nl/productie/) separately describes accessible digital text and human-voiced audio, including daily/weekly spoken newspapers.

Consequently:

1. DAISY/audio navigation, headings or an NCX/table of contents are **not evidence of a full article transcript**.
2. EKT's explicit text-based product description is positive evidence that newspaper text exists in the delivery chain.
3. These public pages do not specify the actual package or document an open developer interface. The subsequent authenticated recon does establish DAISY 2.02 `textOnly`, EKT-specific authorized link issuance and complete browser-rendered text extraction for both sampled issues; public documentation and observed private website implementation must remain distinct.

## 5. Official book download and loan conditions

The [21 January 2026 streaming/download article](https://nieuw.passendlezen.nl/nieuws/2026/01/wist-je-dat...-je-boeken-kunt-streamen-en-downloaden) explicitly separates:

| Product | Stream | Download/offline |
| --- | --- | --- |
| Spoken book | App and website Online Player | App offline; **computer download playable with another program, e.g. as MP3** |
| Electronic book | App and website Online Player | **App only**; no computer download; offline in app |

The [7 July 2026 announcement](https://nieuw.passendlezen.nl/nieuws/2026/07/boeken-downloaden-in-de-passend-lezen-app) reiterates downloaded books can be read without internet, including abroad. This supports complete offline book use; no public source inspected established the exact computer archive layout, codec/bitrate, per-file URLs, watermarks, or a headless retrieval interface.

[Adult lending conditions](https://nieuw.passendlezen.nl/uitleenvoorwaarden/volwassen), currently published but internally dated **5 April 2022**, specify:

- At most **15** spoken books/radio plays/lectures on the shelf; **60 titles/month** downloaded via website, app or other players (excluding karaoke books).
- Unlimited newspaper/magazine streaming and unlimited EKT-package use.
- At most **10 electronic books** and **5 karaoke books** on their shelves.
- Spoken literature/electronic books: **two-month loan**, extendable once by two months.
- Streaming books/electronic books must be removed from the shelf; electronic books are automatically returned after two months.
- Physical DAISY book CDs must be returned. Physical newspaper/magazine subscriptions have a five-subscription limit across DAISY CD/braille/large print.

The 2026 download article confirms the 15/10 shelf and 60/month book limits. No inspected source says a computer download is owned permanently, or that removing its shelf loan automatically deletes copies on an arbitrary computer. Retention/deletion obligations for those copies need clarification rather than assuming indefinite ownership.

## 6. Usage, copyright and own TTS boundary

The current [Passend Lezen usage conditions](https://nieuw.passendlezen.nl/gebruiksvoorwaarden) are the controlling first-party constraint evidence, not a legal opinion:

| Clause | Relevant constraint |
| --- | --- |
| 3.5 | Login data must be handled carefully and kept secret. |
| 4.3 | Digital publications supplied through streaming or **secured downloads**; not every title is available through every method. |
| 4.10 | No guarantee that publications always fully/correctly reproduce source documents, including newspapers/magazines. |
| 5.1–5.2 | Publications remain BPL/supplier property; use must follow the agreement and restrictions. |
| 8.1 | Temporary, non-exclusive, non-transferable, non-sublicensable right; ordinarily only **own personal, non-commercial use**. |
| 8.3 | No copying, alteration, lending, making available to third parties, or other acts exceeding the granted right. |
| 8.4 | Technical protections may include watermarks and device/type/count restrictions; protection must not be removed or circumvented. |
| 8.5 | Violations can result in blocked digital access, immediate termination and damages. |

**What can be concluded:** Supported speech-software reading of EKT and supported computer downloads of spoken books are explicitly offered. Personal accessibility use is the relevant context; the material is not an unrestricted reusable corpus.

**What cannot be concluded:** An unconditional right to scrape/export/rehost complete newspapers, retain them indefinitely, share credentials, bypass a device restriction, or upload article text to an external TTS/LLM provider. Own local TTS through an authorized accessible-text path might fit the intended reading use `[INFERENCE]`; these public pages do not explicitly authorize a custom Jaapje connector or describe whether an external processor counts as permitted personal use. Do not characterize all assistive TTS as forbidden either: that would contradict the advertised speech-software use.

## 7. Explicit remaining unknowns

1. Repeated-day latest-acquisition reliability and comprehensive historical coverage. Trouw's fresh-login subscription-list/Latest path worked on 21 October, without a supplied reader link or constructed issue ID; the earlier index had omitted EKT issues and its cause remains unknown.
2. Browser-independent decoding and portable raw-package behavior, production generated narration/alignment, and identity stability across issue updates. Fresh authorized links, rendered bodies/structure and complete offline text snapshots are already verified for both sampled issues.
3. Edition release times/retention, supplements and any gaps in editorial coverage.
4. Exact offline behavior for **EKT newspapers** on iOS and Webbox3; book/magazine/generic hardware download claims are insufficient to assert it.
5. Permission and supported integration path for Jaapje-managed storage, automation and own local or remote TTS, including copy retention after returning a loan. The published support contact is [klanten@passendlezen.nl / contact page](https://nieuw.passendlezen.nl/contact).

No tests, builds, linters, authenticated UI operations or subscriber-content downloads were performed for these notes.
