---
name: Touch toggle feedback
description: Avoid sticky hover making an inactive phone control appear enabled.
---

Keep a toggle's enabled appearance exclusive to its actual pressed state.
Touch hover must not look identical to enabled.

**Why:** phone browsers can retain hover after a tap. This made range selection
appear stuck on even though its boolean and aria-pressed already toggled off.

**How to apply:** Restrict optional hover feedback to fine-pointer devices and
verify both the pressed state and computed inactive appearance with touch taps.
