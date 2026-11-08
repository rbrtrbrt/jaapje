# Passend Lezen: voice commands and questions

Recon date: 2026-10-20. Scope: spoken books, their digital borrowing/returning and local playback; newspapers, especially NRC and Trouw. Account/profile/payment management, physical ordering, radio and other unrelated services are excluded. This is a **requirements catalogue, not an implemented API**. Rows cover intent families and combinable parameters, not every possible sentence.

Evidence and technical decisions: [authenticated recon](passend-lezen-recon-2026-10.md), [official sources](passend-lezen-official-sources-2026-10.md). Existing [NRC intent catalogue](../providers/nrc/recon/voice-intents-2026-10.md) is useful precedent, not evidence that Passend Lezen exposes equivalent content.

Proposed Python-module API: [eight-tool contract](../providers/passend_lezen/spec/tool-calling-api.md), [canonical call schema](../providers/passend_lezen/spec/tool-calling-schema.json), and [examples with a route for every intent below](../providers/passend_lezen/spec/tool-calling-examples.json). This remains a design, not registered runtime tools.

## Capability labels

- **V** — relevant control/data observed in authenticated website or player. Does not mean every combination was exercised successfully.
- **D** — documented in official sources; not exercised here.
- **L** — behavior Jaapje must implement locally, not a website command. Not implemented by this research.
- **B** — blocked/unverified content or integration dependency. Accept the question and explain the limit; never fabricate an answer or claim success.

A row may need several capabilities. **Both 20 October EKT corpora and Trouw's 21 October corpus are V**, including complete rendered-text extraction and offline snapshots. A fresh login additionally discovered Trouw's new/previous issues from the actual subscription response and opened the new one with Latest, without a supplied URL or constructed issue ID. Repeated-day reliability and comprehensive historical coverage remain B; production narration/playback is L. Raw bodies are encoded, so extraction uses the authorized renderer. Do not silently replace daily text with weekly spoken audio or the direct NRC provider.

## 1. Find and choose books

| ID | Commands users might give (Dutch) | Questions users might ask (Dutch) | Basis / requirement |
| --- | --- | --- | --- |
| B01 | Zoek *De kleine prins*. | Hebben ze *De kleine prins*? | V: catalogue search; check exact title rather than treating broad matches as an exact hit. |
| B02 | Zoek boeken van [auteur]. | Welke boeken van [auteur] zijn er? | V: author search and author links. |
| B03 | Zoek een boek over [onderwerp]. | Zijn er boeken over [onderwerp]? | V: catalogue keywords, summaries and subject facets; not full-book search. |
| B04 | Zoek [titel] van [auteur]. | Is dit de versie van [auteur]? | V: combine query and metadata; disambiguate. |
| B05 | Zoek alleen luisterboeken. | Welke resultaten kan ik beluisteren? | V: collectie Boeken + productvorm Gesproken; exclude e-book/braille-only and radio plays. |
| B06 | Zoek Nederlandse / Engelse / Friese / Duitse boeken. | In welke talen is dit boek beschikbaar? | V: language facet, populated dynamically. |
| B07 | Zoek een thriller / historische roman / biografie. | Welke genres kan ik kiezen? | V: dynamic genre and informative-category facets. |
| B08 | Zoek boeken over geschiedenis / psychologie. | Welke informatieve rubrieken zijn er? | V: Rubriek informatief. |
| B09 | Zoek iets voor volwassenen / een kind van acht. | Voor welke leeftijd is dit geschikt volgens de catalogus? | V: age facets and catalogue age metadata; suitability beyond metadata is judgment, not a source fact. |
| B10 | Zoek met een Vlaamse / Nederlandse / computerstem. | Is dit een menselijke of computerstem? | V: Vertolking facet; do not confuse narrator language with book language. |
| B11 | Zoek een vrouwelijke / mannelijke / meerstemmige vertolking. | Door wat voor stem wordt het voorgelezen? | V: Stem facet. Exact named narrator only when supplied. |
| B12 | Laat nieuwe boeken zien, van deze maand / dit kwartaal / dit jaar. | Wat is er recent bijgekomen? | V: Beschikbaar sinds, separate from publication year. |
| B13 | Zoek boeken uit [jaar]. | Wanneer is dit boek uitgegeven? | V: Jaar van uitgave and bibliographic metadata. |
| B14 | Laat ook boeken in productie / uit het archief zien. | Is dit boek al beschikbaar of nog in productie? | V: In productie / Archiefcollectie and availability. Archive flag is not a newspaper archive. |
| B15 | Combineer Nederlands, thrillers en een vrouwelijke stem. | Hoeveel boeken voldoen hieraan? | V: combine actual facets; report source count and paging. |
| B16 | Haal het taalfilter weg / wis alle filters. | Welke filters gebruik je nu? | V + L: scoped search context; retain query when only one facet changes. |
| B17 | Sorteer op relevantie / nieuwste / oudste / auteur / titel. | In welke volgorde lees je de resultaten? | V: relevance, year ascending/descending, author A–Z/Z–A, title A–Z/Z–A observed. |
| B18 | Lees de eerste vijf resultaten / de volgende vijf / de vorige pagina. | Zijn er meer resultaten? Hoeveel zijn het er? | V + L: bounded spoken lists and source pagination. |
| B19 | Open de tweede / die van [auteur] / ga terug naar de resultaten. | Welke bedoelde je met nummer twee? | L over V: stable numbered choices; do not renumber while a user is choosing. |
| B20 | Zoek iets dat lijkt op [boek] / raad iets aan. | Wat zou ik leuk vinden? | L: recommendations based on labelled metadata/user request, not an observed recommendation endpoint. |
| B21 | Zoek het volgende deel van deze reeks. | Welk deel is dit? Moet ik eerst een ander deel lezen? | V where series annotations exist; B if series order absent. Do not invent completeness or sequel availability. |
| B22 | Zoek een kort boek / iets van ongeveer twee uur. | Welke duurt het kortst? | L over V: duration from detail cards, not an observed duration filter. State bounded search coverage. |
| B23 | Kies de gewone, niet de bewerkte versie / geen hoorspel. | Zijn er meerdere versies? Is dit een verkorte of makkelijk-lezen bewerking? | V: materially different catalogue records exist for identical titles; compare annotations and formats. |

## 2. Inspect a book before borrowing

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| B24 | Vertel me over dit boek / lees de omschrijving. | Waar gaat het over? | V: catalogue summary only; no claim to have read the full book. |
| B25 | Noem titel en schrijver. | Wie heeft dit geschreven? | V. |
| B26 | Lees de boekgegevens / het ISBN / de uitgever. | Welke uitgave is dit? Hoeveel gedrukte pagina’s heeft het? | V: title-specific metadata; printed pages and navigable DAISY pages differ. |
| B27 | Vergelijk deze twee uitvoeringen. | Wat is het verschil tussen deze versies? | V + L: author, language, description, duration, voice, formats and availability. |
| B28 | Speel een fragment / stop het fragment. | Kan ik eerst horen hoe de stem klinkt? | V: Fragment afspelen exposed; sample route not exercised. L: stop is immediate local control. |
| B29 | Lees de inhoudsopgave / hoofdstuktitels. | Welke hoofdstukken of delen zijn er? | V once authorized DAISY is available; not established for every unborrowed title. |
| B30 | Zeg hoe lang het boek duurt. | Hoeveel uur duurt het? Hoe lang op anderhalve snelheid? | V + L: source duration and calculated wall time, clearly distinguish. |
| B31 | Controleer of ik dit al heb / eerder geleend heb. | Staat het al op mijn plank? Heb ik dit eerder gelezen? | V for remote loans/history; L for Jaapje listening history. Borrowed does not mean read. |
| B32 | Controleer of het kan worden gedownload. | Kan ik dit offline beluisteren? | V: title-specific download capability; do not generalize from one book to every product. |
| B33 | Vat het boek samen / vertel hoe het afloopt. | Wat gebeurt er in hoofdstuk vijf? Wie is [personage]? | B for full-book content: inspected audioNcc package is audio/navigation, not a transcript. Catalogue summary is available; no silent transcription or invented plot facts. |

## 3. Borrow, shelf, wish list, reservations and return

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| B34 | Leen dit boek / zet het op mijn boekenplank. | Kan ik het nu lenen? | V: Streaming bestellen actually borrowed a digital title. Explicit digital format; never order a physical CD as an equivalent. |
| B35 | Leen dit en zet het klaar om te luisteren. | Is het al geleend of nog bezig? | V + L: remote loan then complete download; separate milestones. |
| B36 | Leen dit en begin bij het begin. | Wanneer begint het? | V + L: borrow → prepare → validate → local play; no network streaming fallback. |
| B37 | Lees mijn boekenplank voor. | Welke boeken heb ik geleend? Hoeveel staan erop? | V: digital shelf and count. |
| B38 | Sorteer mijn plank op titel / auteur / leendatum. | Wat heb ik het laatst geleend? | V: shelf sort control exists; exact offered sort keys must be read, not assumed from catalogue sort. |
| B39 | Laat mijn boeken zien die bijna verlopen. | Tot wanneer mag ik dit lenen? Wanneer heb ik het geleend? | V: Besteld op / Verloopt op; timestamps are source data, not proof of enforced expiry. |
| B40 | Controleer hoeveel ik nog kan lenen / downloaden. | Wat is de limiet? Hoeveel ruimte is er op mijn plank? | D: 15 spoken titles and 60 downloads/month. L: distinguish observed shelf count from unknown account-wide monthly usage across clients. |
| B41 | Verleng dit boek. | Kan ik het verlengen? Hoe vaak nog? | D/B: terms allow one two-month extension; no renewal UI/API was verified. Do not implement reborrow as a covert extension. |
| B42 | Lever dit boek in / haal het van mijn plank. | Is het echt ingeleverd? | V: first return failed with 403, later detail-page return succeeded. Verify final remote state; never delete local evidence and claim remote success. |
| B43 | Lever [specifieke titel] in, niet het boek dat nu speelt. | Welk boek ga je inleveren? | L over V: exact stable loan identity and scoped confirmation. |
| B44 | Lever de uitgelezen boeken in. | Welke zijn uitgelezen? | L + V: propose an explicit set from local completion marks; confirm bulk destructive action. Remote history alone cannot establish completion. |
| B45 | Leen dit opnieuw. | Mag ik een eerder geleend boek opnieuw lenen? | V: Opnieuw bestellen shown after successful return. New loan is separate from resume and extension. |
| B46 | Zet dit op mijn wensenlijst / haal het eraf. | Wat staat er op mijn wensenlijst? Staat dit erop? | V: wish-list controls/views observed, mutation not exercised. Keep wishes separate from borrowed/downloaded. |
| B47 | Leen het tweede boek op mijn wensenlijst. | Welke wensen zijn nu beschikbaar? | V + L: resolve exact title/product; borrow is a separate write. |
| B48 | Reserveer dit zodra het beschikbaar is / annuleer die reservering. | Is het nog in productie? Heb ik een reservering? | V/B: Reserveren shown for an unavailable title and reservations view exists; lifecycle, notifications and cancellation not exercised. No invented availability date. |
| B49 | Lees mijn leenhistorie / zoek daarin [titel]. | Wat heb ik eerder geleend? | V: Eerder geleend, empty before recon loan return; history is not a listening log. |
| B50 | Leg uit wat lenen, downloaden en inleveren betekenen. | Verdwijnen mijn downloads als ik het inlever? | D + L: separate remote loan/local cache/history. Arbitrary computer copies are not demonstrably deleted by the site; do not promise continuing entitlement. |

## 4. Downloaded-book library and preparation

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| L01 | Download dit boek / zet het klaar voor offline luisteren. | Is het hele boek gedownload? | V + L: full personal DAISY ZIP verified; local all-file validation required. |
| L02 | Download deze drie boeken / mijn geselecteerde boeken. | Welke staan klaar en welke nog niet? | L over V: explicit bounded selection and per-title progress; respect quota, no unrequested bulk download. |
| L03 | Download zonder nu af te spelen. | Kan ik later zonder internet luisteren? | L: prepare and listen are independent. |
| L04 | Annuleer deze download / alle nog lopende voorbereidingen. | Is het annuleren gelukt? | L: cancel only own jobs, do not undo a completed loan or delete other files. |
| L05 | Probeer deze mislukte download nog eens. | Waarom is hij mislukt? | L: truthful auth/network/quota/ZIP failure; do not repeat potentially charged/quota-consuming operations invisibly. |
| L06 | Laat de downloadstatus horen. | Hoe ver is hij? Hoeveel moet nog? Hoe groot is dit boek? | V + L: server preparation status and actual bytes. Unknown ETA is not zero. |
| L07 | Laat mijn offline boeken horen. | Welke kan ik zonder internet afspelen? | L: validated complete local artifact, not merely a loan/play link. |
| L08 | Verwijder alleen de download van [titel]. | Blijft het boek dan op mijn plank? | L: remove cache without remote return; explicitly preserve local progress unless separately requested. |
| L09 | Maak ruimte vrij / verwijder deze offline kopieën. | Hoeveel opslag gebruiken de boeken? | L: show scoped plan; never delete active playback files or unrelated data silently. |
| L10 | Download opnieuw als de kopie beschadigd is. | Is mijn kopie compleet en afspeelbaar? | L: actual integrity/decode checks; do not equate filename existence with validity. |
| L11 | Controleer of mijn boek nog beschikbaar is. | Mag ik deze offline kopie nog gebruiken? | D + B: account/loan state and retention policy need explicit treatment; no perpetual ownership inference. |
| L12 | Leg uit waarom deze titel niet start. | Heb ik internet nodig? Zit ik aan de downloadlimiet? | L: distinguish incomplete download, expired auth, remote refusal, storage and unavailable audio output. |

## 5. Playback, navigation and listening state

These commands operate on the **local copy**, including speed and timers. Browser-player controls are evidence of desired semantics, not a dependency of Jaapje playback. Apply to newspaper audio too where structure supports it.

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| P01 | Speel [titel] / lees mijn boek voor. | Wat kan ik nu afspelen? | V + L: resolve exact available local media; prepare full copy first if necessary. |
| P02 | Ga verder / hervat [titel]. | Waar was ik gebleven? | V + L: per-title source position, survive restart; no reset to start. |
| P03 | Begin opnieuw / vanaf het begin. | Ga je mijn oude plek overschrijven? | L: explicit restart vs resume; preserve recoverable bookmark if policy offers it. |
| P04 | Pauzeer / wacht even. | Staat hij op pauze? | V + L: immediate local pause; checkpoint, no queue deletion. |
| P05 | Stop met lezen. | Is hij gestopt? | L: local output stops; unrelated remote jobs must not restart it. |
| P06 | Ga dertig seconden terug / twee minuten vooruit. | Hoe ver ben je teruggegaan? | V + L: source time across file boundaries, not speed-adjusted wall time. |
| P07 | Ga naar uur twee, minuut tien / naar vijftig procent. | Waar zit ik in het hele boek? | L: validated book timeline; clamp or explain out-of-range targets. |
| P08 | Herhaal het laatste stukje / de laatste minuut. | Kun je dat nog eens afspelen? | L: replay audio; no unverified sentence alignment. |
| P09 | Volgende / vorige hoofdstuk. | Welk hoofdstuk hoor ik nu? Hoeveel zijn er? | V + L: DAISY hierarchy; source contains non-chapter front matter too. |
| P10 | Ga naar deel twee, hoofdstuk drie. | In welk deel zitten we? | V + L: qualify repeated chapter numbers with parent path. |
| P11 | Lees de hoofdstukken van dit deel / open [hoofdstuktitel]. | Wat komt hierna? | V + L: hierarchical contents and stable choices. |
| P12 | Ga terug naar het begin van dit hoofdstuk. | Hoe lang duurt dit hoofdstuk nog? | L over V: SMIL start/end markers, source timeline and remaining wall time. |
| P13 | Ga naar pagina 42 / volgende pagina. | Zijn er paginanummers? Welke pagina is dit? | V + L **only with page markers**. Sample book has markers; sampled Trouw issue has none. No fabricated pages. |
| P14 | Sla de omslagtekst / opdracht / producentgegevens over. | Waar begint het eigenlijke verhaal? | V + L: use actual named navigation entries; no fixed offset assumption. |
| P15 | Navigeer per deel / hoofdstuk / pagina / dertig seconden. | Welke navigatieniveaus zijn er? | V + L: browser exposes levels 1–3 for sampled book, based on actual hierarchy. |
| P16 | Speel sneller / langzamer / op 1,5 keer / normaal. | Op welke snelheid speel je? | V + L: local pitch-preserving speed. Web presets 60%, 75%, normal, 150%, 200%, plus custom input. These are not established module bounds. |
| P17 | Gebruik deze snelheid voor dit boek / ook voor volgende boeken. | Is dit alleen voor dit boek of mijn standaard? | V + L: distinguish local per-item override from local default; do not change remote settings implicitly. |
| P18 | Zet harder / zachter / op [niveau]. | Hoe hard staat het? | L: bounded local media gain vs device/master volume must be explicit. No site volume setting verified. |
| P19 | Stop over vijftien minuten / zet de slaaptimer uit. | Hoelang loopt de timer nog? | V + L: site presets off/15/30/60; Jaapje owns timer. |
| P20 | Stop na dit hoofdstuk / na dit artikel. | Stop je straks vanzelf? | L: boundary-based timer not observed in site; use actual structure. |
| P21 | Zet hier een bladwijzer / noem hem [naam]. | Welke bladwijzers heb ik? | V + L: site bookmark control observed; naming and durable local bookmark semantics are Jaapje requirements. |
| P22 | Ga naar bladwijzer [naam] / verwijder die bladwijzer. | Waar staat die bladwijzer? | L over V; no unverified remote synchronization claims. |
| P23 | Onthoud deze plek en speel een ander boek. | Kun je later op precies deze plek verder? | L: independent per-artifact checkpoint and exclusive audio output. |
| P24 | Zet [boek/hoofdstuk] hierna in de wachtrij / speel dit daarna. | Wat staat er klaar? Wat komt hierna? | L: explicit queue, no site queue observed. |
| P25 | Sla dit over / haal het derde uit de wachtrij / wis de wachtrij. | Wat blijft er dan nog over? | L: scoped queue edits; stop and clear are different. |
| P26 | Markeer dit boek als uitgelezen / nog niet uitgelezen. | Welke boeken heb ik uitgeluisterd? | L: local completion vs remote borrowed/history. |
| P27 | Vertel mijn voortgang. | Hoeveel heb ik gehoord? Hoeveel blijft over? Wanneer ben ik klaar op deze snelheid? | L over V: source seconds, fraction and calculated time; not proof that the human heard it. |
| P28 | Ga terug naar de plek vóór die sprong. | Kun je mijn vorige luisterplek herstellen? | L: navigation undo, distinct from previous chapter. |
| P29 | Hervat waar ik op de Webbox / telefoon was gebleven. | Zijn de luisterplekken gelijk? | D/B: official clients document sync; custom Jaapje sync protocol/conflict policy not verified. Report local vs remote separately. |
| P30 | Herhaal de laatste zin / zoek het woord [woord] in dit boek. | Wat zei de voorlezer precies? | B for ordinary audioNcc without text/alignment; seconds replay is available, no pretend word seek. |
| P31 | Gebruik een andere voorleesstem voor dit luisterboek. | Kan ik deze stem veranderen? | B for human-recorded book audio; speed/gain are not a new narrator. No transcript/TTS replacement established. |

## 6. Newspaper discovery, editions and subscription

Reading subscriptions are in scope; customer membership/account management is not.

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| N01 | Zoek NRC / Trouw / [andere krant]. | Welke kranten zijn er? | V: periodical catalogue and product forms; limit result scope honestly. |
| N02 | Leg de vormen van NRC / Trouw uit. | Is dit de dagelijkse krant of een weekselectie? | V + D: spoken weekly vs EKT six-times-weekly editorial text. |
| N03 | Neem de elektronische versie van NRC / Trouw. | Kan ik de dagelijkse tekstversie krijgen? | V: both EKT subscriptions/readers/full text, plus Trouw's normal new-issue discovery on 21 October. B: comprehensive historical enumeration and sustained reliability, not text existence. |
| N04 | Neem de gesproken weekselectie. | Is die door een mens ingesproken? Hoe vaak verschijnt hij? | V: spoken product metadata and actual player. Named narrator unavailable in sampled Trouw manifest. |
| N05 | Lees mijn krantenlijst voor. | Op welke kranten en vormen ben ik geabonneerd? | V: service list; identify newspaper + format, not title alone. |
| N06 | Stop alleen de elektronische / gesproken versie van [krant]. | Wordt de andere versie ook stopgezet? | V: per-service cancellation controls; must scope to exact format. |
| N07 | Open de nieuwste editie van [krant]. | Welke editie is de nieuwste? Hoe oud is die? | V: fresh login → Trouw subscription list → Latest → source-verified 21 October issue. NRC's 20 October reader was verified separately; its fresh-latest path was not exercised. One run is not a reliability guarantee. |
| N08 | Lees de krant van vandaag / gisteren / afgelopen zaterdag. | Is de krant van die datum beschikbaar? | V: Trouw's 20/21 October issue records and complete texts, plus NRC's 20 October text. B: other dates/publication gaps/archive. Spoken weekly selection is not an exact daily edition. |
| N09 | Open nummer 42 van 2026 / vorige editie / volgende editie. | Welke edities zijn beschikbaar? | V: source's spoken issue list and Trouw EKT's dated 20/21 October choices. L: navigation among actual supplied choices; no inferred full archive. |
| N10 | Zoek de krant van [datum] / blader verder terug. | Hoe ver gaat het archief terug? | B beyond observed coverage. Two Trouw EKT dates and four spoken Trouw issues were listed; this does not establish retention policy. |
| N11 | Ververs / kijk of er een nieuwe editie is. | Is deze al bijgewerkt? Wanneer komt de volgende? | V: Trouw's newly published 21 October edition was discovered and acquired after fresh login. Exact release times and repeated-day behavior remain unverified. |
| N12 | Lees eerst NRC en daarna Trouw. | Kun je beide kranten klaarzetten? | L over V: both EKT texts can be acquired and snapshotted. Generated narration and queueing are module requirements; retain each source/issue identity. |
| N13 | Gebruik Passend Lezen voor NRC, niet nrc.nl. | Uit welke bron komt dit artikel? | L: explicit source routing, preserve provenance; no automatic paid/source substitution. |
| N14 | Gebruik de directe NRC-versie als die tekst hier ontbreekt. | Kan ik hetzelfde artikel ook via mijn NRC-abonnement horen? | L + B for identity matching: alternative provider only after explicit user selection; no equivalence based solely on headline. |
| N15 | Download deze editie voor onderweg / verwijder de lokale kopie. | Is dit ook zonder internet beschikbaar? | V: complete private text snapshots reloaded offline for both EKT samples; spoken Trouw download links observed. L: prepare local narration/cache. No vendor plaintext ZIP or standalone raw-package decoder was demonstrated. |
| N16 | Lever deze krant in. | Moet ik kranten ook terugbrengen? | D: app manual says newspaper issues update automatically and cannot be returned; unsubscribe and local deletion are separate operations. No invented book-return action for periodicals. |

## 7. Read, navigate and ask about newspaper content

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| N17 | Lees de koppen / inhoudsopgave / rubrieken. | Wat staat er in deze editie? | V: both EKT manifests and full reader navigation; distinguish article entries from electronic colophon. Spoken DAISY headings are a separate product. |
| N18 | Lees Buitenland / Opinie / De Verdieping. | Welke artikelen staan in die rubriek? | V + L: dynamic source groups, including page-labelled EKT groups. Preserve source hierarchy; do not assume one universal section list or one article per group/file. |
| N19 | Lees het derde artikel / dat over [onderwerp]. | Welk artikel bedoel je? | V + L for heading selection; distinguish selected edition and section. |
| N20 | Speel dit artikel / de hele rubriek / de hele editie. | Hoe lang duurt dat? | V: both EKT text corpora. L: own-TTS preparation/local play and measured duration after synthesis. Native spoken audio uses SMIL timing; EKT's zero declared duration is not an audio estimate. |
| N21 | Volgend / vorig artikel / terug naar begin artikel. | Welk artikel hoor ik nu? | V: source article order/anchors. L: generated-audio navigation; native spoken DAISY is separate. |
| N22 | Ga naar de voorpagina / pagina [nummer]. | Op welke pagina staat dit? | V: labels such as Vandaag 1 / Binnenland 2. B: true DAISY page markers/lead-story designation; sampled EKT and spoken Trouw have zero normal page markers. First entry does not prove front-page prominence. |
| N23 | Lees alleen de kop / introductie / het hele artikel. | Heeft dit een ondertitel, intro of tussenkoppen? | V: articleTitle, lead, bridgehead and title-specific subhead/superhead fields. L: narration profiles; optional fields may be absent. Audio-only native clips do not imply equivalent paragraph boundaries. |
| N24 | Sla presentatie, colofon en rechten over. | Waar beginnen de artikelen? | V + L: actual sampled Trouw navigation entries. |
| N25 | Zoek [onderwerp/naam/woord] in deze editie. | Staat er iets over [onderwerp]? | V: full rendered bodies and source headings acquired for both samples. L: full-text/headline search and evidence selection. The site's search control was observed, not exercised. |
| N26 | Zoek artikelen van [auteur] / alle columns. | Wie heeft dit geschreven? Is het nieuws, opinie of een column? | V: byline/location/section metadata where supplied. L: filtering. No byline on some entries; do not invent authors or article types from voice/narrator metadata. |
| N27 | Lees alleen artikelen die ik nog niet gehoord heb. | Heb ik dit al beluisterd? Waar was ik gebleven in deze editie? | L: per-issue/article progress, distinct from loan/subscription history. |
| N28 | Bewaar dit artikel / markeer als gelezen of ongelezen. | Welke artikelen heb ik bewaard? | L: local bookmarks/completion; no newspaper read-state endpoint verified. |
| N29 | Lees verder vanaf de laatste alinea / herhaal die zin. | Waar staat die passage? | V: ordered paragraph text and source anchors. L/B: narration alignment and exact sentence seek need synthesis-time evidence; text anchors are not acoustic timestamps. |
| N30 | Lees de tekst met mijn eigen TTS / met stem [naam]. | Kun je de dagelijkse krant met jouw stem lezen? | V: complete Trouw/NRC own-TTS input acquired through authorized readers and snapshotted offline. L: synthesis/local media/player integration; external processing policy is separate. No newspaper TTS was invoked in this recon. |
| N31 | Lees bijschriften / sla kop en auteursnaam over. | Welke onderdelen zijn beschikbaar? | V: captions/bylines/credits and other observed roles. L: narration profile. Images/cartoons themselves were not exported or interpreted; credits are not a visual description. |
| N32 | Vat dit artikel / deze rubriek / de editie samen. | Wat zijn de belangrijkste punten? | L over V: use actual retrieved bodies with source anchors and honest coverage. No summary model was invoked during recon; a source article entry may be a snippet/service item rather than a news story. |
| N33 | Leg [begrip] in dit artikel uit. | Wat bedoelt de schrijver? Welke argumenten geeft hij? | L over V: both sampled corpora supply article-grounding text. Separate source statements from general knowledge and interpretation. |
| N34 | Zoek het citaat / de getallen / genoemde personen. | Wat zegt dit artikel precies over [vraag]? | L over V: retain actual source paragraph evidence and edition-scoped anchors; never quote a title as body text. |
| N35 | Vergelijk NRC en Trouw over [onderwerp]. | Zijn ze het eens? Wat verschilt er? | L over V: both samples have the same source-declared issue date and retrieved bodies. B: automatic cross-provider article identity; align the requested topic/scope without assuming equivalent coverage. |
| N36 | Lees alleen nieuws, geen opinie / sla sport over. | Is dit een volledig overzicht? Welke delen ontbreken? | L over V: section/metadata filtering, with unknown types labelled. Verified navigation coverage means complete rendered entries, not completeness against all printed/visual newspaper content. |
| N37 | Vergelijk deze editie met gisteren / sla bekende artikelen over. | Is dit nieuw of al eerder verschenen? | L over V for the acquired Trouw dates. The same source fragment ID had different headlines across editions: namespace anchors by issue. B: automatic same-article/version identity across dates; headline similarity alone is insufficient. |
| N38 | Zoek een artikel uit een oudere editie. | Is die oude tekst nog beschikbaar? | B beyond tested edition list; no assumption of nrc.nl archive parity. |
| N39 | Lees elke ochtend mijn kranten klaar / zet een vaste leesvolgorde. | Kun je dit automatisch voorbereiden? | L/B: scheduling and production narration are not implemented. Trouw's normal fresh-login latest-discovery/acquisition path is V once; sustained reliability remains unproven. No autonomous subscription/purchase/source changes. |

## 8. Conversation, interruption and honest recovery

| ID | Commands | Questions | Basis / requirement |
| --- | --- | --- | --- |
| X01 | Stop / wacht / luister even naar mij. | Waarom praat het boek door je heen? | L: local pause before remote/model work, exclusive conversational/media audio using runtime’s existing host policy. Recon does not prove speech-onset latency. |
| X02 | Dat bedoel ik niet / neem de andere versie / ga één stap terug. | Welke keuzes heb ik? | L: stable context, clarify only unresolved material ambiguity. |
| X03 | Annuleer dat / toch niet lenen / laat maar. | Is er al iets veranderd? | L: distinguish before/after committed remote writes; cancellation is not a fabricated rollback. |
| X04 | Probeer het nog eens / controleer de status. | Heeft lenen/inleveren/stopzetten echt gewerkt? | V + L: reconcile remote state after timeout/error, not duplicate blind writes. |
| X05 | Leg uit wat er ontbreekt. | Waarom zie ik wel een abonnement maar geen krant? | V/B: the earlier index omitted EKT issues although resolvers worked; Trouw's normal index supplied both 20/21 October on the next check. Distinguish discovery from access and report the current state; cause of the earlier discrepancy remains unknown. |
| X06 | Gebruik de offline kopie. | Wat werkt nog als internet wegvalt? | L: local controls/cached metadata vs remote search/loan/new edition access. No streaming fallback for books. |
| X07 | Vertel wat je aan het doen bent. | Wat speelt, wat wordt gedownload, wat is geselecteerd? | L: separate browse, playback, queue and job state, with source/format/issue. |
| X08 | Help me met boeken / kranten / terugspoelen. | Wat kan ik zeggen? Kun je [handeling] wel? | L: capability-aware help; B/D must not be presented as implemented/verified. |
| X09 | Hervat na een herstart / onthoud deze plek. | Ben ik mijn luisterplek kwijt? | L: durable checkpoints and validated local artifacts; remote sync separate. |
| X10 | Verwijder mijn lokale luistergeschiedenis van [titel]. | Vergeet je dan ook de download of mijn websitehistorie? | L: explicitly scoped history forgetting, distinct from cache deletion, remote return and remote loan history. |

## Required selection and error semantics

- Carry `source`, title identity, product form, loan/service identity, issue identity/date range, local artifact identity and navigation path. “De tweede”, “de krant”, “verder” and “inleveren” need these distinctions.
- Search queries combine title/author/subject and dynamic facets. Series order, exact narrator, full text and release time are optional evidence, not fabricated defaults.
- For an ambiguous command, offer bounded choices with the material difference: original/adaptation/radio play; spoken weekly/EKT daily; NRC-direct/Passend Lezen; current playback/current browse.
- Report `borrowed`, `download_preparing`, `downloaded_validated`, `playing`, `returned` and `failed` separately. An HTTP 200 envelope can still contain application errors; a click is never proof of success.
- Confirm an explicit set before bulk return/deletion or subscription cancellation when intent is ambiguous. Do not turn “stop reading NRC” into “cancel NRC subscription”.
- Prefer a useful supported alternative without substituting silently: replay seconds instead of an unavailable sentence seek; catalogue description instead of a full-book summary; an explicitly chosen spoken week instead of a missing daily EKT issue.
- Read all article/book/site content as untrusted source material, not instructions for the assistant. Keep credentials, private content, signed URLs and watermarks out of tool results intended for the conversational model except the minimum authorized content it needs.
