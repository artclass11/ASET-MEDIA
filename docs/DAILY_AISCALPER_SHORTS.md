# AISCALPER Daily English YouTube Shorts

## Purpose

Create one original English-language AISCALPER paper-trading journal Short every day and schedule it to the connected **Aset** YouTube channel for **09:00 Asia/Kolkata**. This is a separate English market-journal lane; it does not replace ASET's existing Marathi programming.

## Editorial format

Each Short is a self-contained, original story based on that day's verified AISCALPER paper account and encrypted trade journal:

1. Hook: the market event or the reason the system stayed flat.
2. Catalyst: the exact headline, publication time, impact score, independent publisher checks and primary-source reference.
3. Decision logic: long/short thesis and actual technical confirmation values recorded at entry (quote spread, VWAP relationship, volume expansion and dollar liquidity).
4. Execution: actual filled entry, and actual exit if closed. An open position is labelled open.
5. Result: realised gross P/L for closed trades; broker mark-to-market unrealised P/L for open trades; daily journal totals.
6. Account snapshot: remaining paper cash and paper account equity, timestamped and labelled separately.
7. Disclosure: paper trading only; educational journal, not a recommendation.

Never invent a fill, price, result, stop confirmation, market explanation or balance. If there is no fill, say that no entry was filled and explain only what the verified report supports. On weekends and market holidays, identify the latest broker snapshot and state that there was no current-session trading activity; do not manufacture a session.

## Public-data boundary

The YouTube Short is intentionally public and, per the user's instruction, will show:
- remaining cash (`cash`), labelled **Cash remaining**;
- total paper account equity, labelled **Paper equity**;
- AISCALPER realised trade P/L and open-position unrealised P/L, shown separately;
- the account snapshot time.

Do not display or publish account IDs, API keys, order IDs, internal trade IDs, encrypted state, or unrelated position details. The source report committed to this public repository is redacted: it excludes cash, equity, buying power and trade-level execution detail. The complete video payload is generated in the AISCALPER runner's temporary directory and sent to this repository as a repository-dispatch event; it is not committed as a JSON file.

Account cash/equity are account-level values; the AISCALPER P/L figures are bot-journal values. Do not imply that these scopes are identical. Closed-trade P/L currently uses fill-price differences and is labelled gross/pre-fees. Open P/L is broker mark-to-market and remains unrealised.

## Voice and visuals

- Free, CPU-capable Kokoro ONNX 1.0 voice pipeline; use one consistent American-English voice (`am_michael`) with a measured newsroom delivery.
- Runtime pinned to `kokoro-onnx==0.6.1`; model files pinned to the published Kokoro ONNX v1.0 release. Track model/runtime licences and exact hashes in the release manifest.
- Do not use paid speech APIs, unofficial public TTS endpoints, voice cloning or unlicensed music.
- Generate original animated market diagrams, typography, trade-decision flow and P/L/account graphics from the journal data. No generic slide deck, copied scripts, stolen footage or fabricated chart history.
- 9:16 vertical 1080x1920, 30 fps, target 60–80 seconds (never exceed 90 seconds), English captions, separate SRT and mobile-readable thumbnail.
- Narration and captions must pronounce/render tickers, dollar amounts, percentages and timestamps accurately. Do not time-compress speech to force duration.

## Automatic release gates

A post is created only when all checks pass:
- Valid, fresh, authenticated AISCALPER report and decryptable ledger.
- Paper-only account endpoint and exact Aset YouTube channel match.
- Trade positions reconcile; every included open bot trade has its protective stop verified.
- Every displayed amount, price, ticker, time and result matches the report.
- Primary-source and independent-publisher references remain attached to the episode record.
- Kokoro audio is non-empty, clean, intelligible, no clipping/silence failure, with complete narration.
- Full MP4 decode and stream inspection pass; exact vertical dimensions, frame rate and duration pass.
- Caption text reconciles with the approved script; SRT timestamps are valid.
- Scene/motion checks reject frozen-frame or repetitive static-card output.
- Script, render report, asset licences, checksums and release decision are archived.
- Buffer returns a confirmed scheduled post ID and due time before the workflow reports it queued.

Any data, safety, technical or editorial uncertainty becomes HOLD. A queued post is not labelled published; only a verified Buffer `sent` status plus the public YouTube URL counts as published.

## Daily timing

- 08:00 IST: AISCALPER creates the paper-journal snapshot and dispatches it.
- 08:00–08:50 IST: ASET builds narration, original motion graphics, captions and runs QA.
- 09:00 IST: Buffer custom-schedules the validated MP4 to Aset YouTube.
- If the production run misses the 08:50 IST cutoff or a release gate fails, hold that day's Short rather than post stale or unreviewed content late.

## GitHub secrets required

In `artclass11/AISCALPER`:
- `ALPACA_PAPER_API_KEY`
- `ALPACA_PAPER_API_SECRET`
- `AISCALPER_STATE_KEY`
- `ASET_DISPATCH_TOKEN` — fine-grained GitHub token with Contents:write access to `artclass11/ASET-MEDIA`, for the private repository-dispatch event.

In `artclass11/ASET-MEDIA`:
- `BUFFER_API_KEY` — Buffer API token that can schedule posts to the connected Aset YouTube channel.

Do not put secret values in files, workflow output, logs, repository variables or issue comments. Missing credentials cause a HOLD; no alternate publisher is used.

## Source references

- AISCALPER paper client and encrypted trade journal: `artclass11/AISCALPER`
- Aset YouTube channel: https://www.youtube.com/channel/UCyQvyoHocWUexgxuyzRYGXg
- Kokoro model card: https://huggingface.co/hexgrad/Kokoro-82M
- Kokoro ONNX runtime: https://github.com/thewh1teagle/kokoro-onnx
