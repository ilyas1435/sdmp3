---
name: Source folder container selection
description: Why a selected folder can be retained as an empty copy destination while its contents are excluded.
---

A folder-only selection keeps the folder in the selected roots and excludes its immediate children. This lets the copy planner create the folder without traversing or copying its contents. Selecting a child later removes that child's exact exclusion; users can narrow deeper by repeating the same container-only step at the next level.

**Why:** The copy planner supports exact excluded paths and preserves empty selected directories. A recursive scan just to populate exclusions would add slow filesystem work, especially on Android/FUSE volumes.

**How to apply:** Keep the container-only gesture shallow and use immediate-child entries from the source browser. Do not replace it with a recursive scan or exclude the container itself.
