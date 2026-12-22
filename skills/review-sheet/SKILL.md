---
name: review-sheet
description: >-
  Builds a local keyboard-first sheet for a person to review many comparable
  items, then validate and record the exported decisions. Use when a person
  must inspect many similar candidates, compare them side by side, and export
  one decision per item for later processing.
---

# Review sheet

Use a review sheet when a person must judge several items by eye or ear and
the same small set of questions repeats. For one decision, ask directly.
Keep the questions sharp. Mark only decisions that truly block progress as
required. Group items when comparing them helps; add caveats so a preference
cannot be mistaken for release or purchase approval. Start audio at low gain.

Write a JSON description using `review-sheet schema` and the
[command reference](../../bin/review-sheet.md). Choose stable item IDs and
include current caller evidence when decisions depend on revisions, files or
views. Reuse a shipped or repository preset when it fits; save a new preset
only for fields reusable across batches. A project component is executable
code: review its files, then trust its exact bundle digest with
`review-sheet component trust PATH`. Never let a description grant trust.

Explain what each single-layout question judges in `help`. Use `criteria`
to distinguish adjacent options with observable examples. For instance,

```json
{
  "kind": "choice", "question": "Is the lettering readable?",
  "required": true, "options": ["Yes", "Revise"], "keys": "12",
  "help": "Read the smallest line at normal size, without zooming.",
  "criteria": {
    "Yes": "Every letter is distinct on the first pass.",
    "Revise": "Any letters merge or need a second look."
  }
}
```

Hover, focus or tap the question mark for details. Press `?` to toggle
all criteria on the item and Escape to close them.

When the project supplies its own decision editor, inspect that executable
bundle and trust its exact digest with `review-sheet editor trust PATH`.
Build the description with its editor binding. The host import checks the
recovery envelope and reports `project_validation: "not-run"`. Run the
project's canonical importer on the editor's exported decisions before
recording them. Editor recovery files cannot be merged or checked with
`--require-complete`.

For one item at a time, choose `"settings": {"layout": "single"}` with
top-level `items` and item decisions. Use `settings.brand` for an optional
heading, `keys` for choices and flags, and a text decision for notes.
Give each item pictures or audio. Use image `alt` labels and optional
item `views` to switch multiple pictures together. Give each view a plain
label such as "Shape only (no textures)" and explain the visible change
in its caption. Audio `clips` take a label and start time in seconds.
See the command reference for examples and reserved keys. Keep groups,
side-by-side comparisons and review-wide decisions on the ordinary page.

For question-first cards, use item `presentation.prompt` to name the question
field, and `before_media` / `after_media` arrays to order the visible fields.
Unlisted fields collapse into Details after the answers; the original item
title also moves there when a prompt is supplied. Reference existing fields
once, without copying or dropping their text. Omit presentation to retain the
original card order. See the command reference for the additive format.

Keep media local. Build to an ignored, private output location and preserve
the page with its `review.resolved.json`. Spot-check a sample in Chrome
before handing it to the person. For synchronized frame comparisons, verify
the adapter's extracted source indices, crops, image fidelity, page size,
and browser memory on the actual review cases. The generic builder does not
extract video frames. Tell the person the page path, what they will judge,
estimated time, and where results download. Never publish a private page or
send its media to a third-party service.

The downloaded `<review>-results.json` is the handoff, not the browser draft.
The page shows its exact filename (the review ID is percent encoded).
Use backticks to set commands or paths apart as safe inline code in text
fields. The introduction scrolls away while the compact controls stay
pinned. In a text or number answer, Cmd/Ctrl+Enter saves and Escape returns
to the card's answer keys; authority choices still require confirmation.
Run `review-sheet import RESULTS --resolved PAGE.resolved.json
--check-current`, using `--require-complete` when required answers must be
present. Embedded media verification is separate from a decision's authority;
a verified visual preference is still only a preference. Treat stale,
invalid, inherited and unanswered entries as needing work. Check current
input currency and caller evidence against the project's own authority,
then put confirmed results in its catalogue or record. Remove temporary
review output only after that record and any needed evidence are preserved.
