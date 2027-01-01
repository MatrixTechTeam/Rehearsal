# Design system — Greybox (landing + approval console)

Supersedes the 2026-12-27 dark approval-only system. Revised 2027-01-01 after the
user approved keeping the existing light scheme (cream/ink/green, shared by the
landing page and the approval console) and refining it under hstack-ui.
References captured 2027-01-01 in `.hstack/ui/references/` (Linear, Vercel,
Supabase homepages): principles taken only — the real product screen is the
hero, hairline borders over shadows, small quiet controls, one rare accent,
left-aligned hierarchy, two-tone headings. No site's layout, colors, fonts or
art is copied.

## Product

- **Trade and audience:** the human approver deciding, live, whether an AI
  agent's risky database write may run; and the evaluator reading the landing
  page to understand that gate. A decision surface, not a browsing dashboard.
- **Mood:** precise, sober, strict.
- **The product's own material:** effect reports (rows before/after/deleted),
  the exact SQL, the agent's stated reason, expiry countdowns, request IDs,
  restore points, the audit history.
- **Light or dark:** light (existing scheme, user-approved 2027-01-01). Dark
  `#171a1e` is reserved for code/SQL blocks, where it already lives.

## Choices (each with the product line it follows from)

- **Type:** one sans family (Inter stack, variable weights already on the
  landing page) at display 500 with negative tracking; bold 700 is not used
  for headings. Mono (ui-monospace/JetBrains Mono stack) only for real code
  and data: SQL, table names, request IDs, restore points, counts in tables.
  No mono labels, kickers or uppercase eyebrows anywhere.
- **Color:** the existing scheme, kept because both pages already share it
  and it reads as one product: cream background, ink text, deep green accent
  `#146c4c`, risk orange reserved for risk meaning only. Primary button is
  the inverted neutral (ink) per design-principles §2; the green accent
  appears in status, the live dot and focus, never as decoration. Candidates
  considered: the previous dark graphite/safety-orange system (rejected by
  the user on 2027-01-01 in favour of the existing light scheme).
- **Layout:** one content width per surface. Approval: single column,
  max 1024px, heading left with the Refresh action right, cards below.
  Landing: max 1160px (unchanged in this task except tokens).
- **Imagery:** none on the approval console — the first screen is the real
  queue rendered from API data. No simulated demos, no invented numbers.
- **Brand art:** the existing Greybox bars logo only. No new motifs.
- **Components:** shadcn/ui registry parts only (Button, Card, Badge, Alert,
  Input, Label, Tabs, Table, Separator, Skeleton, Progress), installed in
  `web/src/components/ui/`. One radius family from the registry theme
  (`--radius: 0.625rem`); hairline borders, no shadows on the console.
- **Motion:** registry hover/focus transitions only (150ms); the meter animates
  width once when a card renders; everything off under
  `prefers-reduced-motion` for hand-written CSS. Native scrolling (app
  screen; no Lenis).
- **Icons:** none on the approval console; every action keeps a text label.

## Tokens

Colors (role: value), mirrored in `web/src/index.css` (`:root`) and
`.hstack/ui/theme.css`:

- background: #f5f5f2
- card / popover: #ffffff
- surface-2 (secondary/muted): #e9ebe4 / #eef0e9
- text (foreground): #171a1e — 15.98:1 on background
- muted text: #5b6470 — 5.49:1 on background, 5.22:1 on muted
- border / input: #dcded4 / #d8dbd0
- primary: #171a1e, primary-text: #f5f5f2 (inverted neutral)
- accent (success/status): #146c4c, accent-text #ffffff — 6.40:1
- ring/focus: #159b70 — 3.23:1 on background (large/non-text)
- risk text: #9a3d05 on risk-subtle #fff3ec — 6.34:1; risk border #eec3a3
- destructive: #b3400a — 5.75:1 on white and reverse (errors, confirmations)
- code block: #171a1e ground, #d7f5e3 text (SQL only)

Fonts: sans `Inter, system-ui, sans-serif`; mono `ui-monospace, "JetBrains
Mono", Menlo, monospace` for code and data only.

Type scale (px / line-height / weight): 12/1.4/400 microcopy (IDs),
13/1.45/500 labels and buttons, 14/1.5/400 body, 16/1.55/400 lede,
20/1.3/500 card titles, 30/1.15/500 section headings (tracking -.02em),
48–56/1.0/500 effect figures (tracking -.03em, tabular-nums). Page title
30px on the console (an app screen, not a marketing hero).

Spacing: Tailwind steps 4/8/12/16/24/32/48/64. Radius: registry family
(controls 8–10px, cards 12px). Borders: 1px hairlines, no shadows.

## Layout

- Approval page width 1024px; gutters 16px phone, 32px desktop.
- Section rhythm: heading row, then content; 24–32px between sections.
- Density comfortable: card padding 24px, card gap 20px, buttons h-10/h-11
  with text labels (44px touch target on the decision actions).

## Components (registry parts used)

- **Button:** default (ink) = Approve, one per card; outline = Reject,
  Rollback-secondary, Retry; ghost = quiet secondary; destructive tint =
  high-risk confirm state only. Sizes `lg` for card decisions, `default`/`sm`
  elsewhere.
- **Card:** pending, applied and history entries — composed from
  CardHeader/CardContent/CardFooter slots, hairline ring, no shadow.
  High-risk cards carry the risk border colour, pending cards through an
  added risk badge rather than decoration.
- **Badge:** exactly one per card — risk level (subtle risk colours for
  high, secondary for normal) or "Latest · rollbackable" (accent) on applied.
- **Table:** other-affected-tables inside pending/history cards: hairline
  rows, table names in mono as data, counts tabular right-aligned, non-zero
  counts in risk text.
- **Progress:** before→after meter inside delete cards (decorative; the
  numbers beside it carry the meaning and stay visible, per the old rule).
- **Tabs:** Queue / History sibling views. **Alert:** errors with a Retry
  action; never a browser alert/prompt for the key.
- **Input + Label:** approval key, in-memory only, shown when locked or
  after a 401. **Skeleton:** loading card. **Separator:** section and card
  divisions — no raw `<hr>`.
- States on every view: empty (one muted sentence plus Refresh), loading
  (skeleton, actions disabled), error (destructive Alert with the API
  detail + Retry). Focus-visible ring from the registry theme everywhere.

## Signature (this project's own)

1. **The measured effect is the hero of the card:** the rows deleted/changed
   figure is the largest element, with before → after counts beside it; SQL
   and the agent's reason are subordinate.
2. **Hidden damage is a table, not a warning colour:** cascaded tables get
   rows in a real Table with their own counts, so the damage is readable,
   not just alarming.
3. **The audit receipt:** every applied/history card ends with request ID
   and restore point in mono microcopy — the hash-chain's paper trail.

## Do / don't

- Do judge by effects: rows first, SQL second, agent's words last.
- Do keep the approval key out of URLs, logs and the DOM after entry,
  in-memory state only (unchanged behaviour).
- Don't add simulated demos, invented numbers, mono UI labels, kickers,
  purple/indigo gradients, glass, glows, or a second accent hue.
- Don't collapse before/after into only a "deleted" number.
- Don't hand-build any component a registry part covers; if none does, stop
  and record the decision here first.

## Decisions recorded

- 2027-01-01 (user-approved): light cream/ink/green system replaces the
  2026-12-27 dark graphite/safety-orange system above; the dark tokens and
  the screenshots in `.hstack/ui/screens/approval/` from that system are
  stale and are replaced by fresh captures in this task.
- 2027-01-01: approval console rebuilt from installed shadcn parts only
  (`check-prebuilt.mjs` gate); landing page tokens align to this file in its
  own pass.
- 2027-01-01 landing pass: the demo console and stage terminals render in
  their finished state (no typing effect, ghost cursor, count-up numbers or
  elapsed clock); Approve/Reject/Replay still work. Heading and label
  weights snapped to the 500 scale above. The closing cube art was removed
  (it read as a pause glyph at large size) and the closing panel constrained
  to one text column. Landing scroll stays native smooth: the file is a
  single self-contained document with embedded fonts, so no Lenis bundle is
  added. Landing dark theme tokens are unchanged and verified separately.
- 2027-01-01: high-risk confirm on the console renders as a solid
  destructive button (the registry tint read as disabled at decision size).
- React + Vite app in `web/`, built to `web/dist`, served by the gateway
  (unchanged). Key entry stays inline password + in-memory state.
