---
name: Nested archive behavior
description: The user's requirement for supported archives inside other archives.
---

Supported archives inside other archives must be unpacked recursively, not
silently copied as compressed files.

**Why:** the user explicitly rejected extracting the outer archive while leaving
its internal archives compressed.

**How to apply:** Preserve this behavior when changing extraction, resume or
adding archive formats. If an internal archive cannot be opened safely, report
the problem rather than silently treating it as an ordinary file.
