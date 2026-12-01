# Feed error recovery and NCD precision

## Authorized outcome

The user reported many recent workflow errors and NCD pushes that were not
what they wanted, and asked for both to be investigated and fixed. Historical
pushes are not replayed and no extra DeepSeek run is started for the repair.

## Evidence

- The daily digest failed on 2026-11-18, 11-26 and 11-27 with `invalid model
  response`. One schema-invalid batch aborted the whole run, so the day's digest
  and Bark report were lost.
- Collection failed on 2026-11-24 when GitHub rejected the push with an
  Internal Server Error.
- The saved OpenAlex continuation repeatedly returned HTTP 401; anonymous
  clients can read the first cursor page but cannot follow `next_cursor`.
  Anonymous numbered pages 1 and 2 both returned 200 with distinct records.
- NCD sent 238 messages by 2026-11-27. 231 were sent from 11-15 to 11-17, and
  228 of them were published between 1997 and 2025; the 11-17 recency rule
  already stops that. #001 and #091 are one paper: a DOI record dated
  2027-01-01 and a ScienceDirect RSS item dated 2026-11-15. ScienceDirect RSS
  descriptions hold only publication date, source and author paragraphs, so
  the journal name "Diamond and Related Materials" made unrelated papers with
  "nano" in the title prefilter candidates. A broad review of diamond materials
  in neuroscience (#235) was selected although NCD was not its subject.

## Design

1. Model responses that fail validation raise `InvalidModelResponse` with a
   fixed diagnostic code and never include model output or credentials. An
   invalid batch is split in half and retried until single papers remain. A
   single paper that is still invalid stays pending for the next digest and the
   rest of the day's work is published. Transport or authentication errors stop
   the run as failed, as does a multi-paper batch in which no paper receives a
   valid decision. An entirely undecidable run is not a successful digest.
   Transport, JSON and field validation share three actual attempts per
   logical screening batch. Candidate usage counts only papers sent to the model.
2. Collection, digest and NCD publication steps retry `git pull --rebase` and
   `git push` up to three times, 15 and 30 seconds apart, aborting any
   unfinished rebase between attempts. A failed collection archives only its
   fresh diagnostics and keeps the previous feed/state. Complete and partial
   digest outputs must both validate; on validation failure, retain the usage
   artifact and publish only a separately validated ledger, never RSS or Bark.
3. OpenAlex searches titles and abstracts (`title_and_abstract.search`) using
   up to 100 records per page. With `OPENALEX_API_KEY`, use cursor paging
   and send the credential only in a non-forwardable HTTPS authorization
   header. Otherwise use numbered pages; the anonymous 10,000-match limit
   is an explicit incomplete harvest, not a successful end. On a mode or
   query change, restart at the original window start and deduplicate.
4. NCD keeps the existing inclusion scope and adds:
   - A normalized title of at least six words identifies a paper across years,
     so RSS and DOI copies of one paper produce one message. Shorter titles are
     not merged across years.
   - ScienceDirect bibliographic paragraphs are removed before the prefilter
     and from the abstract sent to DeepSeek. A journal name is not evidence.
   - Only primary NCD/UNCD evidence qualifies; a broad review merely listing
     electrodes of several materials is not itself an NCD review. Preserve
     focused films, coatings, growth, thermal and mechanical research.
   - Revalidate old unsent approvals before delivery. Do not replay receipts.
   - At most 10 Bark messages are attempted per six-hour run, oldest first;
     the rest wait for later runs.

## Verification and limits

Regression tests cover every diagnostic code, traceback safety, batch splitting
and charging, deferral with the daily report still sent, transport and
systemic stops, publish retry shape, OpenAlex page tokens and legacy cursor
reset, cross-year title dedup inside one run and across runs, bibliography
stripping, the review rule and the delivery cap. A repeatedly invalid paper can
incur shared attempts while splitting, then up to three as a singleton. Delivery
stays at-least-once. Two different papers with an identical title of six or
more words would produce one message.

Offline replay against 237 non-test historical pushes using the stored
title/abstract and previous positive decisions retained 233. The vetoes were
the neuroscience survey `10.1016/j.actbio.2026.10.054` and three title-only
records with insufficient material evidence. The latter are not established
false positives; this is a before/after check, not a precision estimate.
