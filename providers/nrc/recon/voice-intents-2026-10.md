# NRC voice commands and questions — edition-first catalogue

**Date:** 19 October 2026. Companion evidence: [edition recon](edition-reading-2026-10.md), [Gemini 3.8 TTS recon](gemini-tts-2026-10.md).

This is a comprehensive **capability/intent inventory for the requested article-reading scope**, not a finite list of every possible Dutch sentence and not a claim that all capabilities are implemented. Users may combine constraints or paraphrase any example. The selected edition is the default scope; “NRC” does not silently mean the current homepage. Games, video, podcasts, shopping, subscription/account management and unrelated website features are excluded.

The [seven-tool interface](../spec/tool-calling-api.md) maps every intention below to tool contracts or explicit conversational/capability handling. The [rebuilt provider](../README.md) now implements and registers that interface. Evidence markers below retain the original reconnaissance context; use the provider's verification record for exercised implementation behavior.

## Reading the catalogue

Each row is one distinguishable intention; command and question forms share that intention. A dash means no useful separate imperative or question is needed.

**Required evidence/implementation:**

- **E** — edition/section/page/article membership. Relevant source data rechecked live; provider limitations still apply.
- **M** — article metadata or actual audio availability. Fetch it; absent metadata means unknown, not an invented answer.
- **T** — authorized, complete editorial text. Subscriber access and extraction were exercised; captions/promotions/inline spacing and heading/list structure require deliberate cleaning.
- **P** — local player, queue, download/cache or listening history. These are now provided by the rebuilt Jaapje module; the original recon exercised native-site controls and local files separately.
- **G** — generated summary, explanation, translation or recommendation. Label it as generated; ground it in retrieved sources.
- **S** — configured synthesis source/voice and generated local audio. Exact `gemini-3.8-flash-tts` generated a Dutch sentence, NRC excerpt and complete cleaned editorial body successfully; subjective quality and perfect recitation are not established.

Combined letters mean combined requirements, not additional website capabilities. **E does not prove a particular request's coverage**: validate its actual edition-local membership, source access and unknown/excluded counts. The old binding's Weekend whitelist defect was removed by the rebuild.

Authenticated evidence now covers the two requested editions, unblocked section navigation, full articles, return-to-edition links, native pause/resume/seek/skip/mute/speed controls, saved-login restoration, local MP3 playback, PDF article export, global search and exact-model Gemini generation. The [edition report](edition-reading-2026-10.md#authenticated-completion-using-the-main-checkout-credentials) records the actual actions and remaining limits. A native website feature or successful recon experiment is not a shipped voice command.

## 1. Choose and understand an edition

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| E01 | “Open de NRC.” / “Open de nieuwste krant.” | “Wat is de nieuwste beschikbare NRC?” | E |
| E02 | “Open de krant van vandaag.” | “Is de krant van vandaag al beschikbaar?” | E |
| E03 | “Open de krant van gisteren.” | “Was er gisteren een krant?” | E |
| E04 | “Pak de krant van zaterdag.” / “De weekendkrant graag.” | “Van welke datum is de laatste zaterdagkrant?” | E |
| E05 | “Open de editie van 4 september 2025.” | “Heb je de krant van 4 september 2025?” | E |
| E06 | “Ga een editie terug.” | “Wat is de vorige beschikbare editie?” | E |
| E07 | “Ga naar de volgende editie.” | “Is er na deze krant nog een nieuwere editie?” | E |
| E08 | “Noem de kranten van afgelopen week.” | “Welke edities zijn er tussen 1 en 6 september 2025?” | E |
| E09 | “Ga naar september 2025.” | “Welke kranten kan ik in die maand kiezen?” | E |
| E10 | “Zoek de dichtstbijzijnde krant vóór die datum.” | “Welke krant ligt het dichtst bij deze ontbrekende datum?” | E |
| E11 | “Vertel welke krant ik heb geopend.” | “Welke datum en weekdag heeft deze editie?” | E |
| E12 | “Noem de omvang van deze krant.” | “Hoeveel katernen en leesbare artikelen bevat deze editie?” | E |
| E13 | “Leg het verschil uit tussen de krant en het laatste nieuws.” | “Is dit de gedrukte editie of de actuele website?” | E |
| E14 | “Controleer of dit nog de editie van zaterdag is.” | “Ben je ongemerkt naar een andere krant gegaan?” | E,P |
| E15 | “Vertel hoe ver het archief teruggaat.” | “Kan ik ook een krant uit 1970 kiezen?” | E,M |

**Rules:** local calendar and relative dates use Europe/Amsterdam; announce the resolved date. An exact missing Sunday is not an excuse to silently open Saturday. Archive selectors prove that a year can be selected, not that every old issue has readable text/audio. Report that uncertainty. A yearless “4 september” needs context or a short clarification when multiple plausible years remain.

## 2. Front page, contents, sections and supplements

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| K01 | “Lees de koppen van de voorpagina.” | “Wat staat er op de voorpagina van deze krant?” | E |
| K02 | “Noem de katernen.” / “Lees de inhoudsopgave.” | “Welke rubrieken en bijlagen heeft deze editie?” | E |
| K03 | “Open Weekend.” / “Ga naar Opinie & Debat.” | “Zit Weekend in deze zaterdagkrant?” | E |
| K04 | “Open het Cultureel Supplement van 4 september 2025.” | “Welke culturele bijlage hoort bij die editie?” | E |
| K05 | “Ga naar het volgende katern.” | “Welk katern komt hierna?” | E,P |
| K06 | “Ga terug naar het vorige katern.” | “Welk katern stond hiervoor?” | E,P |
| K07 | “Ga naar de achterpagina.” | “Wat staat er op de achterpagina?” | E |
| K08 | “Lees de koppen van Economie.” | “Welke artikelen staan in dit katern?” | E |
| K09 | “Vertel hoeveel stukken er in Weekend staan.” | “Hoeveel leesbare artikelen heeft dit katern?” | E |
| K10 | “Begin bij het openingsartikel.” | “Wat is het hoofdartikel van dit katern?” | E,M |
| K11 | “Sla advertenties en puzzels over.” | “Welke onderdelen kunnen niet worden voorgelezen?” | E,M,P |
| K12 | “Vertel welke katernen ontbreken.” | “Heeft deze editie een apart katern Binnenland?” | E |
| K13 | “Open de economische stukken binnen In het nieuws.” | “Staat er toch binnenlands nieuws in deze editie zonder apart katern Binnenland?” | E,M,T |
| K14 | “Vergelijk de inhoudsopgaven van deze twee edities.” | “Welke bijlagen had zaterdag wel en donderdag niet?” | E,G |

**Rules:** names come from the selected edition, not a fixed weekday list or current website menu. Do not silently translate a web topic into print-section membership. “Hoofdartikel” needs a documented editorial/visual rule or an explicit admission that the available data does not designate one. Advertisements, commercial supplements, service links, games and images without readable text are not ordinary narrated articles. Family announcements are not automatically equivalent to advertising; if asked, report actual supported content rather than inventing articles from an empty document list.

## 3. Browse and select articles and pages

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| B01 | “Lees vijf koppen tegelijk.” | “Wat zijn de eerste vijf artikelen?” | E,P |
| B02 | “Ga door met de volgende koppen.” | “Welke artikelen volgen daarna?” | E,P |
| B03 | “Herhaal die koppen.” | “Welke drie keuzes noemde je net?” | E,P |
| B04 | “Open nummer drie.” / “Lees het tweede artikel.” | — | E,P |
| B05 | “Open het stuk over de paspoortscans.” | “Welk artikel bedoel je met die korte titel?” | E,M,P |
| B06 | “Open ‘De ict-man let soms niet op’.” | “Is ‘De ict-beheerder…’ hetzelfde artikel als in de krant?” | E,M |
| B07 | “Ga naar het volgende artikel.” | “Wat komt na dit artikel in mijn huidige selectie?” | E,P |
| B08 | “Ga naar het vorige artikel.” | “Welk artikel stond hiervoor?” | E,P |
| B09 | “Terug naar de artikelenlijst.” | “Waar was ik in de inhoudsopgave?” | E,P |
| B10 | “Terug naar de krant.” | “Op welke editiepagina kwam ik dit artikel tegen?” | E,P |
| B11 | “Ga naar pagina twee.” | “Welke artikelen staan op die pagina?” | E |
| B12 | “Ga naar de volgende pagina.” / “Een pagina terug.” | “Zijn dit twee pagina's naast elkaar?” | E,P |
| B13 | “Vertel waar dit stuk verdergaat.” | “Komt dit artikel ook op een andere pagina of in een ander katern voor?” | E |
| B14 | “Open het hele artikel, niet alleen de voorpagina-aankondiging.” | “Is dit de complete tekst of alleen een verwijzing?” | E,T |
| B15 | “Noem de nog niet genoemde stukken.” | “Heb je alle artikelen uit deze selectie al opgenoemd?” | E,P |
| B16 | “Zet de lijst in krantvolgorde.” | “In welke volgorde noem je de artikelen?” | E,P |
| B17 | “Toon eerst de korte stukken.” | “Welke artikelen duren minder dan vijf minuten?” | E,M,P |
| B18 | “Haal het filter weg en ga terug naar alle artikelen.” | “Welke selectie is nu actief?” | E,P |

**Rules:** ordinals belong to the last spoken, stable result list; retain that list during a detour. “Volgende” must resolve to article/page/section/edition using context, asking when ambiguous. Do not replay the same article merely because several clipping boxes or page occurrences refer to it. A geometric box array is not guaranteed reading order. Distinguish original print page numbers, viewer page/spread IDs and queue positions.

## 4. Find material inside an edition or explicit date range

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| F01 | “Zoek in deze krant naar Oekraïne.” | “Staat er in deze editie iets over Oekraïne?” | E,M,T |
| F02 | “Zoek in Weekend naar onderwijs.” | “Welke stukken in dit katern gaan daarover?” | E,M,T |
| F03 | “Zoek het stuk van Michel Kerres.” | “Welke artikelen van die auteur staan in deze krant?” | E,M |
| F04 | “Noem alle columns.” | “Welke columns bevat deze editie?” | E,M |
| F05 | “Zoek het commentaar van de redactie.” | “Wat is het hoofdredactionele commentaar?” | E,M |
| F06 | “Geef alleen interviews.” / “Zoek de recensies.” | “Staat er een interview of boekrecensie in deze editie?” | E,M |
| F07 | “Zoek die vaste rubriek.” | “Heeft deze editie een aflevering van die rubriek?” | E,M |
| F08 | “Zoek het artikel waarin deze zin staat.” | “In welk artikel las je die passage?” | E,T |
| F09 | “Zoek daarover in de kranten van vorige week.” | “In welke editie uit dat bereik stond dit onderwerp?” | E,M,T |
| F10 | “Zoek alleen binnen de zaterdagkrant, niet op de website.” | “Komen deze resultaten allemaal uit de gekozen editie?” | E,M,T |
| F11 | “Noem alleen artikelen met een luisterversie.” | “Welke van deze artikelen heeft NRC-audio?” | E,M |
| F12 | “Geef alleen artikelen die nog niet beluisterd zijn.” | “Welke stukken in deze editie heb ik nog niet gehoord?” | E,P |
| F13 | “Zoek iets van ongeveer tien minuten over wetenschap.” | “Wat past binnen mijn beschikbare luistertijd?” | E,M,P |
| F14 | “Vergroot de zoekactie naar alle beschikbare edities.” | “Vind je niets in deze krant of is de bron niet toegankelijk?” | E,M,T |

**Rules:** combine filters as stated: edition/date range, section, topic, author, genre, duration, audio and listening status. Say whether searching headlines, metadata or full text. Do not claim full-text absence after searching only titles. Authenticated global search and a publication-date backend range were rechecked; they are not edition-membership filters. Crossing beyond the selected edition must be explicit. Metadata missing from listings must be fetched before claiming author/genre matches.

## 5. Ask about an article, its origin and its availability

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| A01 | “Herhaal de titel.” | “Wat is de volledige titel?” | E,M |
| A02 | “Lees de inleiding.” | “Waar gaat dit artikel volgens de inleiding over?” | M,T |
| A03 | “Noem de schrijver.” | “Wie heeft dit geschreven? Zijn er meerdere auteurs?” | M |
| A04 | “Vertel wanneer het verscheen.” | “Wanneer is het online gepubliceerd?” | M |
| A05 | “Noem de krantdatum.” | “In welke editie hebben we dit artikel gevonden?” | E |
| A06 | “Controleer de laatste wijziging.” | “Is dit artikel later bijgewerkt?” | M |
| A07 | “Leg uit welke versie je gaat voorlezen.” | “Hoor ik de oorspronkelijke kranttekst of de huidige websiteversie?” | E,M,T |
| A08 | “Noem het genre en het onderwerp.” | “Is dit nieuws, analyse, opinie, een column of een recensie?” | E,M |
| A09 | “Vertel waar het in de krant staat.” | “In welk katern en op welke pagina('s) staat het?” | E |
| A10 | “Controleer de luisterversie.” | “Kan dit artikel beluisterd worden?” | M |
| A11 | “Noem de luisterduur.” | “Hoe lang duurt de NRC-versie?” | M |
| A12 | “Leg uit wat je kunt openen.” | “Is de volledige tekst toegankelijk met mijn huidige toegang?” | M,T |
| A13 | “Vertel waarom dit niet kan worden voorgelezen.” | “Is dit een cartoon, een puzzel, een advertentie of ontbreekt de tekst?” | E,M,T |
| A14 | “Controleer of de download klaar is.” | “Is dit artikel al lokaal beschikbaar?” | P |
| A15 | “Noem de bron van de stem.” | “Luister ik naar NRC-audio of naar Gemini?” | M,P,S |
| A16 | “Vertel of dezelfde tekst op meerdere plekken voorkomt.” | “Heb ik dit artikel net al via de voorpagina geopend?” | E,P |

**Rules:** retain unknowns. A page's `isAccessibleForFree: false` is not a decision about this user's active subscription. “Luisterduur” from player metadata differs from actual probed file length and from an estimated Gemini duration. Unless the original print text is available and compared, do not claim that current online text/audio exactly reproduces the dated paper. Do not call NRC TTS a human narrator without evidence.

## 6. Start listening and navigate local playback

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| L01 | “Lees dit artikel voor.” / “Speel de luisterversie.” | “Kun je dit voorlezen?” | M,P |
| L02 | “Begin opnieuw.” / “Vanaf het begin.” | — | P |
| L03 | “Pauze.” / “Wacht even.” | — | P |
| L04 | “Ga verder.” / “Hervat.” | “Kun je doorgaan waar je stopte?” | P |
| L05 | “Stop met voorlezen.” | — | P |
| L06 | “Tien seconden terug.” / “Een minuut vooruit.” | — | P |
| L07 | “Ga naar minuut vijf.” | — | P |
| L08 | “Herhaal het laatste stukje.” | “Wat zei je vlak voordat ik je onderbrak?” | P |
| L09 | “Lees de vorige alinea opnieuw.” | — | T,P |
| L10 | “Ga naar de volgende tussenkop.” | “Welke tussenkoppen heeft dit artikel?” | T,P |
| L11 | “Lees vanaf ‘Vriendentournee’.” | “Kun je naar die passage springen?” | T,P |
| L12 | “Lees langzamer.” / “Op anderhalve snelheid.” | “Op welke snelheid speel je nu?” | P |
| L13 | “Lees weer op normale snelheid.” | — | P |
| L14 | “Iets harder.” / “Zachter.” | “Hoe hard staat het geluid?” | P |
| L15 | “Vertel mijn positie.” | “Waar ben ik in dit artikel? Hoeveel minuten zijn er nog?” | P |
| L16 | “Vertel welke tekst er nu speelt.” | “Welk artikel hoor ik en uit welke krant komt het?” | E,M,P |
| L17 | “Sla de inleiding over.” / “Lees ook de bijschriften.” | “Wat laat je weg bij het voorlezen?” | T,P |
| L18 | “Pauzeer zodat ik een vraag kan stellen.” | “Kun je na je antwoord verder lezen?” | P,G |
| L19 | “Ga terug naar het punt vóór mijn vraag.” | — | P |
| L20 | “Stop na dit artikel.” | “Ga je daarna automatisch verder?” | P |

**Rules:** stopping output is immediate; discovery/network work must not block interruption. Pause preserves the position. Stop policy must be explicit about clearing a queue versus merely ending playback. For unaligned NRC MP3, seconds-based seek is viable; exact paragraph/sentence navigation is **not** promised without alignment. A source change has no exact timestamp correspondence. Speed changes affect remaining time; distinguish elapsed source time and wall-clock time.

## 7. Continuous listening, queues and time limits

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| Q01 | “Lees de hele krant voor.” | “Kun je deze editie achter elkaar voorlezen?” | E,M,P |
| Q02 | “Lees het hele katern Weekend.” | “Kun je alle stukken in dit katern achter elkaar afspelen?” | E,M,P |
| Q03 | “Lees alleen de voorpagina-artikelen.” | — | E,M,P |
| Q04 | “Lees alle columns uit deze editie.” | — | E,M,P |
| Q05 | “Lees eerst alle koppen, daarna kies ik.” | “Kun je eerst een kort keuzemenu geven?” | E,P |
| Q06 | “Zet dit artikel achteraan.” / “Bewaar dit om straks te luisteren.” | — | E,P |
| Q07 | “Speel dit als volgende.” | — | E,P |
| Q08 | “Haal dat artikel uit de wachtrij.” | — | P |
| Q09 | “Noem de wachtrij.” | “Wat staat er nog klaar en hoeveel stukken zijn dat?” | E,P |
| Q10 | “Sla dit artikel over.” | — | P |
| Q11 | “Sla alle al beluisterde artikelen over.” | “Krijg ik een stuk dat op twee pagina's staat maar één keer?” | E,P |
| Q12 | “Maak de wachtrij leeg.” | — | P |
| Q13 | “Stop over twintig minuten.” | “Kun je me waarschuwen als er twintig minuten voorbij zijn?” | P |
| Q14 | “Vertel hoe lang de rest duurt.” | “Past deze selectie nog in een halfuur?” | M,P |
| Q15 | “Sla niet-beschikbare stukken over en zeg welke.” | “Welke artikelen in de rij kunnen nu niet worden afgespeeld?” | M,P |
| Q16 | “Lees deze krant morgen verder.” | “Waar was ik gebleven in deze editie?” | E,P |

**Rules:** “de hele krant” means supported editorial articles, not a promise to narrate advertisements, games, every illustration or unlicensed text. State exclusions/access failures; never silently call an incomplete queue complete. Preserve edition context even if different article versions are fetched. Queue de-duplication must not erase page membership from browsing. Large pre-downloads must be explicit, not an incidental consequence of opening an edition.

## 8. Local downloads, offline listening and history

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| D01 | “Download dit artikel om later te luisteren.” | “Kun je dit zonder internet afspelen?” | M,P |
| D02 | “Maak dit katern offline beschikbaar.” | “Welke geselecteerde artikelen zijn al gedownload?” | E,M,P |
| D03 | “Download de luisterrij.” | “Zijn alle downloads klaar of ontbreken er nog stukken?” | M,P |
| D04 | “Annuleer deze download.” | “Wordt er nog iets binnengehaald?” | P |
| D05 | “Speel de gedownloade versie.” | “Gebruik je nu echt het lokale bestand?” | P |
| D06 | “Werk de lokale versie bij.” | “Is er nieuwere tekst of audio dan mijn download?” | M,P |
| D07 | “Verwijder alleen de lokale kopie van dit artikel.” | “Hoeveel ruimte gebruiken de NRC-downloads?” | P |
| D08 | “Hervat mijn laatst beluisterde artikel.” | “Welk artikel luisterde ik de vorige keer?” | E,P |
| D09 | “Markeer dit artikel als beluisterd.” | “Heb ik dit stuk al afgeluisterd?” | P |
| D10 | “Markeer dit weer als ongelezen.” | “Welke artikelen heb ik gedeeltelijk beluisterd?” | P |
| D11 | “Bewaar mijn plek hier.” | “Kan ik na opnieuw opstarten op dit punt verder?” | P |
| D12 | “Vergeet mijn lokale luistergeschiedenis voor deze krant.” | “Gaat dit alleen over Jaapje of ook over mijn NRC-account?” | P |
| D13 | “Sla dit artikel ook op als pdf.” | “Is de downloadknop voor tekst of voor geluid?” | M,P |

**Rules:** these are **local Jaapje** operations, not NRC account management or remote leeslijst synchronization. Clarify destruction scope before an ambiguous deletion; never erase unrelated cached material. Only completed, validated artifacts are offline-ready. Losing internet must not stop a valid local file; generation/discovery still require network. Refreshing must not replace the file under an active player without a deliberate version transition.

## 9. Choose NRC audio or Gemini narration

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| S01 | “Gebruik de luisterversie van NRC.” | “Heeft NRC hiervoor zelf audio?” | M,P |
| S02 | “Lees de artikeltekst met Gemini 3.8 voor.” | “Kun je dit met Gemini 3.8 Flash TTS laten voorlezen?” | T,P,S |
| S03 | “Gebruik Gemini als NRC geen luisterversie heeft.” | “Kun je tekst voorlezen wanneer er geen NRC-audio is?” | T,P,S |
| S04 | “Wissel voor dit artikel naar de andere stembron.” | “Kan ik terug naar de NRC-versie?” | M,T,P,S |
| S05 | “Gebruik dezelfde Gemini-stem voor deze selectie.” | “Welke stem gebruik je voor het voorlezen?” | P,S |
| S06 | “Lees rustiger en duidelijker met Gemini.” | “Kun je de uitspraak of spreekstijl aanpassen?” | T,P,S |
| S07 | “Vergelijk een kort stukje met NRC en Gemini.” | “Welke versie vind ik beter verstaanbaar?” | M,T,P,S |
| S08 | “Vertel de geschatte kosten vóór je deze hele selectie omzet.” | “Hoeveel kost de Gemini-voorleesversie ongeveer?” | T,M,P,S |
| S09 | “Gebruik de al gemaakte Gemini-versie opnieuw.” | “Moet je dit opnieuw genereren of staat het lokaal?” | P,S |
| S10 | “Stop de spraakgeneratie.” | “Waarom duurt het maken van de voorleesversie zo lang?” | P,S |
| S11 | “Vertel waarom Gemini niet werkt.” | “Ontbreekt de sleutel, is er een quotafout of is het model niet toegankelijk?” | S |
| S12 | “Controleer of de voorleesversie de oorspronkelijke woorden behoudt.” | “Is de Gemini-versie letterlijk, of is er tekst veranderd?” | T,P,S |

**Rules:** exact requested model is `gemini-3.8-flash-tts`. Voice/style selection applies to synthesis, not to changing the already-generated NRC narrator. Never silently downgrade to another model or send text to another provider. A complete WAV is not raw PCM. A long article may need several generation chunks. Generated audio is downloaded/stored before playback under the same local-copy policy. Cloud generation is not an offline capability. The recon produced playable comparison copies and a labelled machine-fidelity check; it did not establish human-perceived quality or perfect word-for-word recitation.

## 10. Understand the article while preserving its source

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| U01 | “Vat dit artikel kort samen.” | “Wat is de kern van dit artikel?” | T,G |
| U02 | “Geef een uitgebreidere samenvatting.” | “Wat zijn de belangrijkste argumenten en conclusies?” | T,G |
| U03 | “Leg die laatste alinea eenvoudiger uit.” | “Wat bedoelt de schrijver met die passage?” | T,P,G |
| U04 | “Leg dat woord uit.” | “Wat betekent ‘staatsnoodrecht’ hier?” | T,P,G |
| U05 | “Vertel wie die genoemde persoon is volgens dit artikel.” | “Wie is die persoon en welke rol speelt die in het stuk?” | T,G |
| U06 | “Herhaal de genoemde cijfers.” | “Welke aantallen, bedragen of datums noemt de auteur?” | T,G |
| U07 | “Zoek het antwoord in dit artikel.” | “Waarom gebeurde dit, wie wordt geciteerd en wat is de bron volgens de tekst?” | T,G |
| U08 | “Lees de oorspronkelijke zin waarop je antwoord steunt.” | “Waar zegt het artikel dat precies?” | T,G |
| U09 | “Vertel het onderscheid tussen feit en mening in dit stuk.” | “Is dat jouw uitleg, de mening van de schrijver of een geciteerde uitspraak?” | T,G |
| U10 | “Vat de artikelen over dit onderwerp in deze editie samen.” | “Wat schrijft deze krant over dit onderwerp, en spreken de stukken elkaar tegen?” | E,T,G |
| U11 | “Vergelijk dit met het artikel uit de editie van vorige week.” | “Wat is er volgens deze twee stukken veranderd?” | E,T,G |
| U12 | “Lees dit stukje in eenvoudiger Nederlands terug.” | “Kun je dit voor me vertalen?” | T,G,S |
| U13 | “Vertel welke andere stukken in deze krant hiermee samenhangen.” | “Wat kan ik hierover nog meer uit deze editie luisteren?” | E,M,T,G |
| U14 | “Kies iets uit deze krant dat past bij mijn interesse in wetenschap.” | “Wat raad je aan binnen deze editie en waarom?” | E,M,T,G |
| U15 | “Ga terug naar letterlijk voorlezen.” | “Lees je nu de tekst zelf of jouw samenvatting?” | T,P,G |

**Rules:** generated answers must be labelled and grounded. Quote/locate evidence where possible; if absent, say “Dat staat niet in de tekst die ik heb.” Do not imply current outside-world fact verification from a dated article. Do not claim a summary of an entire edition when only previews or a subset were accessible. External background lookup is a separate, explicit task; do not mix it into “volgens dit artikel”. Translation/rephrasing is not the NRC original and is not a prerequisite for the core reading module.

## 11. Clarification, recovery and help

| ID | Command examples | Question examples | Requires |
| --- | --- | --- | --- |
| H01 | “Ik bedoel zaterdag 17 oktober, niet vorige week.” | “Welke zaterdag bedoel je?” | E,P |
| H02 | “Het tweede van de drie zoekresultaten, niet het tweede van de krant.” | “Welke lijst gebruik je voor ‘nummer twee’?” | E,P |
| H03 | “Nee, het andere artikel met die titel.” | “Zijn er meerdere artikelen die aan mijn vraag voldoen?” | E,M,P |
| H04 | “Laat dat katern maar, ga terug.” | “Wat kan ik in plaats daarvan kiezen?” | E,P |
| H05 | “Probeer het opnieuw.” | “Is NRC niet bereikbaar of ontbreekt juist deze editie?” | E,M,P |
| H06 | “Speel iets dat al is gedownload.” | “Wat kan ik nu zonder verbinding luisteren?” | P |
| H07 | “Vertel wat er misgaat met de toegang.” | “Ben ik niet ingelogd of heeft deze toegang geen recht op dit artikel?” | M,T |
| H08 | “Herhaal je laatste vraag.” / “Noem mijn keuzes opnieuw.” | — | P |
| H09 | “Help me door deze krant bladeren.” | “Wat kan ik nu zeggen?” | E,P |
| H10 | “Annuleer wat ik net vroeg.” | “Ben je nog aan het zoeken, downloaden, genereren of al aan het spelen?” | P,S |

**Rules:** report access/network/no-result/no-audio/no-text/model/quota errors distinctly. Human authentication setup may be required, but do not launch account-management flows or ask the user to speak a password. Repeating a failed request is an explicit user action here, not evidence that retries are always safe. Help is contextual and short; do not read this whole catalogue to the user.

## Implementation coverage and priority

The current provider is registered through the seven-tool interface linked above. Its contract groups these intentions by reading responsibility, not one tool per Dutch command. The provider README records exercised behavior; catalogue coverage alone does not prove every archive edition, utterance or capability.

The core user journey remains: select a real edition → hear its contents → select an article → validate/download its NRC audio (or explicitly choose authorized-text Gemini synthesis) → play the local copy → pause/seek/resume → return to the same edition. Dynamic sections, honest access/version/availability reporting and exclusion of games/advertisements/duplicate clippings are core correctness, not optional polish.

Queue/history/offline operations and generated understanding share that interface, with explicit unavailable outcomes where needed. Source-based paragraph navigation remains conditional on alignment; native alignment and a configured fidelity checker are not established. Open-ended content questions cannot be enumerated individually; U07 represents their general, evidence-grounded form.
