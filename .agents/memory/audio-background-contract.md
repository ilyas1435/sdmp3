---
name: Audio index background
description: Background and intro audio must remain independent features.
---

The user wants optional looping background audio with a default linear gain of
0.02. It must work together with the existing intro feature, without playing
background audio during the intro, including a generated-noise intro.

**Why:** the user explicitly distinguished background audio from an opening
audio clip and required both to work simultaneously with a clean intro.

**How to apply:** Mix the background into narration only, then prepend the intro.
Verify the rendered sound and duration, not just the filter command.
