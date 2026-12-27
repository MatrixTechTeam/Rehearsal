# Design system — Rehearsal approval screen

Written from guides/design-principles/SKILL.md on 2026-12-27; user-named sites: none
Type pairing: `familjen` (Familjen Grotesk); palette: `graphite-safety-orange`

## Product

- **Trade and audience:** the human approver deciding, live, whether an AI agent's risky action may run on the real environment. A decision gate used during the hackathon demo, not a browsing dashboard.
- **Mood:** precise, sober, strict.
- **The product's own material:** effect reports (rows before / after / deleted), the exact SQL request, the agent's stated reason, request IDs, restore points, the audit chain.
- **Light or dark:** dark — developer/operator audience, terminal-adjacent use, legible on a demo screen.

## Choices (each with the product line it follows from)

- **Type:** pairing `familjen` — Familjen Grotesk for display and text (moods technical/calm; one family suffices for a single-purpose screen; not the display face of any site in principles §8, and not an AI-default face). Display weight 500 with negative tracking for headings; text 400, labels/buttons 500. Mono (IBM Plex Mono) only for real code and data: SQL text, request IDs, restore points, hashes, and table numbers — never labels or headings.
- **Color:** palette `graphite-safety-orange` (candidates: `lunar-grey-bronze` accent #a08672 on #111111 = 5.53:1, rejected — muted bronze reads luxury, gives no gate/caution signal; `warm-black-gold` accent #c9a45a on #0c0a08 = 8.41:1, rejected — gold reads finance/premium, wrong semantics). Graphite-safety-orange chosen because safety orange *is* the approval gate in the product's material, and its trades include devtool. Primary button: **inverted neutral** (Approve is near-white on dark text), per principles §2. Accent appears rarely: the pending gate bar, the "latest rollbackable" marker, focus ring, and error text.
- **Layout:** single-column app shell, one pattern repeated per section (section heading left, Refresh action right, cards below). No marketing sections, no sidebar.
- **Imagery:** none. The first screen *is* the product: the pending effect-report card. No stock art, no simulated demo, no fake numbers — cards render only real API data.
- **Brand art:** one motif from the material — a 4px safety-orange gate bar on top of pending cards only, echoed once as the header rule. Applied cards lose the bar.
- **Components:** radius family 8px controls / 12px cards (precise-technical mood); hairline borders on dark, no shadows.
- **Motion:** hover 150ms; cards fade/slide in once (200ms ease-out) when rendered; nothing loops, no typing effects; all motion off under `prefers-reduced-motion`.
- **Icons:** Hugeicons (free set), stroke style, stroke-width 1.5, sizes 16 (buttons) and 20 (section/empty states), color `currentColor`. Icons never sole-label an action (buttons keep text labels). Logo: wordmark "Rehearsal" in the display face. `[NEED: logo]`

## Tokens

Colors (role: value):
- background: #18191b
- surface: #222427
- surface-2: #2b2e31
- text: #eff0f1
- muted: #9c9ea3
- border: #33363b
- primary: #eff0f1 (inverted neutral)
- primary-text: #18191b
- accent: #ff4a1f
- accent-text: #18191b (text on accent)
- danger: #f94318 (thecolorapi analogic from accent FF4A1F; errors only)
- success: #35c163 (thecolorapi triad hue from FF4A1F, lightness/saturation adjusted for dark ground; applied/rolled-back status only)

Fonts:
- display: Familjen Grotesk, 500
- text: Familjen Grotesk, 400 500
- mono: IBM Plex Mono, 400 (SQL, IDs, hashes, table numbers only)

Type scale (px / line-height / weight):
- xs: 12 / 1.4 / 400 (audit-receipt microcopy, IDs)
- sm: 13 / 1.45 / 500 (labels, buttons, badges)
- base: 14 / 1.5 / 400 (body, agent reason)
- lg: 16 / 1.5 / 400 (card body emphasis)
- xl: 20 / 1.3 / 500 (card title — rows-deleted line)
- 2xl: 24 / 1.15 / 500 (section headings)
- display: 30 / 1.1 / 500, tracking -0.03em (page title only)

Spacing scale: 4 8 12 16 24 32 48 64 96 128 (use only these)
Radius: controls 8px, cards 12px, pills none (badges use 8px)
Borders: 1px solid #33363b; shadows: none
Motion: duration 150ms hover / 200ms enter, easing ease-out; what moves: hover state, card enter once. What never moves: numbers, buttons at rest, anything near the decision.
Background: none (flat graphite; a calm operator surface, nothing competes with the effect report)
Scroll: native (app screen)
Palette source: palettes.json `graphite-safety-orange`; semantic danger/success from thecolorapi schemes off accent FF4A1F. Contrast (contrast.mjs, exit 0): text/background 15.42:1, muted/background 6.56:1, accent/background 5.24:1, primary-text/primary 15.42:1, text/surface 13.64:1, success/background 7.51:1, danger/background 4.90:1.
Icons: Hugeicons free, stroke 1.5, sizes 16 and 20, `currentColor`; logos from svgl / Simple Icons (none needed on this screen)

## Layout

Content widths: text 640px, page 960px; gutters: desktop 24px, phone 16px
Shells used: app (single column; header with wordmark, no sidebar, no nav)
Section rhythm: vertical padding desktop 32px, phone 24px (app screen, not marketing sections)
Density: comfortable (card padding 24px, gap between cards 16px, button height 40px)

## Components (variant names this project uses)

Button: primary (inverted neutral — Approve, one per card), secondary (surface-2 + border — Refresh, Rollback), ghost (Reject — text only, never accent, never danger-filled), destructive (danger text on surface-2 — used only inside the error banner's retry, not for Reject). Heights 40px, text 13px/500.
Input: password field for the approval key (replaces the browser `prompt()`; value kept in memory only), height 40px, label above, in an inline sign-in row shown when the key is missing/rejected; error style: danger border + one-line message.
Card: pending (surface, 12px radius, 4px accent gate bar on top), applied (surface, hairline border, no bar).
Table: compact effect table inside cards for other-table damage (hairline rows, sentence-case muted headers, table names mono as data, counts tabular right-aligned, non-zero counts in accent; no surrounding box or left bar).
Badge: "Latest — rollbackable" (accent text on surface-2), "Applied" (muted), none for older applied entries (they show the refusal note instead).
List: vertical stack of cards, gap 16px.
States for every data view: empty (one muted line, e.g. "Nothing waiting.", plus the section's Refresh button), loading (buttons disabled, skeleton card), error (danger banner with the API detail + Retry button; never a browser `alert()`).

## Signature (this project's own)

1. **The effect is the hero of the card:** the rows-deleted count is the largest element (xl, tabular), with "6,000 → 5,000 rows in orders" as its caption; the SQL sits below in a mono block on surface-2, subordinate to the effect.
2. **The gate bar:** pending cards carry a 4px safety-orange top bar — the approval gate made visible. Applied and rolled-back cards lose it.
3. **The audit receipt:** every applied card ends with a mono microcopy line (request ID · restore point · rows before) — the hash-chain's paper trail, in the product's own material. The latest applied card additionally carries the accent "Latest — rollbackable" badge; older ones show why they can't roll back.

## Do / don't (project-specific)

- Do: judge by effects — rows deleted first, SQL second, agent's words last.
- Do: keep the approval key out of the DOM after entry, out of logs, out of URLs.
- Don't: show simulated/demo actions or invented numbers — real API data only.
- Don't: use the accent for Reject, Refresh, or decoration; accent means gate, latest-rollbackable, focus, or error.
- Don't: animate anything while a human is deciding; no looping motion on this screen.
- Don't: collapse the before → after counts into only a "deleted" number; both stay visible.

## Decisions recorded

- Build target (approved 2026-12-27, superseding an earlier same-day inline approval): React + shadcn app under `web/` (Vite), built to `web/dist` and served by the gateway as static files. Prebuilt registry parts only (`check-prebuilt.mjs` must print ok). No icons are used on this screen (all actions are text-labelled); the Hugeicons choice above applies if icons are added later.
- Key entry (approved 2026-12-27): inline password field + in-memory state (above), replacing `prompt()`/`alert()`.
