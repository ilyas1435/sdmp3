---
name: Source folder container selection
description: Why a selected folder can be retained as an empty copy destination while its contents are excluded.
---

A folder-only selection keeps the folder in the selected roots and excludes its immediate children. This lets the copy planner create the folder without traversing or copying its contents. When a user re-includes a deeper descendant, replace each excluded ancestor along that route with exclusions for its siblings. Keep the original selected root so the chosen branch retains its source-relative folder path.

**Why:** The copy planner consumes selected roots plus exact excluded paths and preserves empty directories and traversal order. A separate nested root would lose the original relative path; a recursive scan would add slow filesystem work on Android/FUSE volumes.

**How to apply:** Query only immediate children along the selected route, excluding siblings at each level. Do not recursively scan the subtree, exclude the container itself, or move the re-included descendant into a separate top-level copy root.
