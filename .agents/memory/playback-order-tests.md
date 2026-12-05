---
name: Playback order tests
description: Verify destination creation/write order rather than Linux directory listing order.
---

Validate playback-order guarantees by observing sequential destination creation
or copy calls, not by asserting the order returned by Linux directory listings.

**Why:** the development filesystem returned a different listing order despite
correct sequential writes. Linux directory enumeration is not a substitute for
the FAT directory-entry ordering used by the target players.

**How to apply:** Keep byte-integrity checks alongside recorded write order.
Use actual FAT-device testing for hardware playback-order claims.
