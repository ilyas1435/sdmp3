# ☕ SD Card Coffee / SD-Copy-MP3-Manager

**SD Copy MP3 Manager** — a lightweight **Python / Flask** web app that runs on Android (Termux) to reliably **copy, sequence, and timestamp-spoof** audio files to SD Cards for hardware MP3 players (FAT32 compatibility), complete with **JOC indexing** and **Text-to-Speech (Edge TTS)** audio index generation.

> 💡 Access the web UI from any browser on the same network — the app runs entirely on your device (localhost).

---

## ✨ Features

### 🗂️ File Transfer & Organizing
- 📁 **Multi-storage support** — internal storage, **SD card** and **USB OTG** are detected separately and each gets its own icon, label and colour (MMC vs USB is read from the block device, since Android shows both as `/storage/XXXX-XXXX`).
- 📦 **Fast sequential copying** — `sendfile` when the kernel supports it (about twice as fast on Android FUSE) with a 4 MB fallback buffer, one write pass per file, and destination-only flushes every 256 MB and at completion; playback order comes from writing files in order, not from per-file `fsync`. Real flush errors are surfaced; filesystems where `syncfs` is unsupported or restricted use the fallback without false alarms.
- 🧭 **JOC physical-order sequencing** — files are copied in a natural, physical order (DFS traversal + natural sort) so hardware MP3 players play them reliably in sequence.
- 🗂️ **Copy groups as a folder tree** — open «الملفات المحددة» to create nested folders up to three levels, add a child from its parent, drag a folder onto another folder, or choose its parent from a touch-friendly list. Check several selected files/folders and assign or unassign them together; natural selection order stays unchanged. Groups are created in the destination at copy time only — the source is never modified — and existing destination folders require one merge confirmation before writing.
- 🪄 **«تنظيم ذكي» with a preview** — one tap proposes a folder per source parent (e.g. `الصف الأول/a.mp3` → «الصف الأول», keeping the last three path segments). Nothing is written until you review the list: uncheck the folders you don't want, then «تطبيق على N مجلد» — existing folders are reused instead of duplicated.
- ✅ **Post-copy verification** — the fast default checks only the copied paths in one metadata-only pass, without scanning unrelated files already on the card. An optional content mode reads each source and destination and compares SHA-256, which can detect same-size corruption but takes longer and adds two read passes. Results and mismatching paths appear in the progress report; each mode can be controlled in settings.
- 🖥️ **Built-in file browser** — expandable tree view to browse, select, and exclude folders/files; the destination picker lists files too (with sizes), and every row (folder **or** file, in the tree, the search results and the picker) has rename + delete.
- 🛒 **Selection cart** — view total size of selections and copy everything with one tap. The selection, the groups and the search folder are **remembered**, so an F5 or a restart brings the cart back; a path whose card was pulled out is dropped silently instead of leaving a ghost entry.
- ⏱️ **Instant folder indexing** — cache a folder's contents once for lightning-fast subsequent lookups. The index is **saved to disk**, so refreshing the page or restarting `sdmp3` keeps the folder cached and the source/destination paths restored.
- 🗑️ **Forced delete with a live monitor** — deleting a file or a whole tree runs in the background and shows a sweeping progress bar plus a running "deleted N" count. It retries with loosened permissions and finally hands the job to **Shizuku** (`rish rm -rf`) so even `Android/data` can go; only volume roots and system/app paths are refused.

### 🔍 Search
- ⚡ **Deep instant search in the file browser** — results appear **inside the source tree**, not in a separate lookalike panel: the same row layout, checkboxes, rename/delete actions and file sizes, with a sticky header and a back button. Mutations re-run the last search automatically.
- 📂 **Visible search scope** — the search runs inside the folder shown above it, with a sub-folder menu, «↑ أعلى» and «تحديد مجلد»; narrowing a search never moves the copy source.
- 🗂️ **Folders-only toggle** — restrict search to folder names only.
- 💾 **Persistent index** — a built folder index survives an F5 and a server restart (kept in `~/.local/state/sdmp3/search_cache.json`).

### 🎨 Appearance
- 🎭 **16 contrast-checked themes** — the recalmed **Coffee Blues** default, dark, light, sage/forest and plum variants (`forest-mist`, `dusk-plum`) and the two GitHub palettes, all checked for WCAG contrast when the registry loads. Semantic danger/success and the four storage-kind colours stay identical across themes.
- 🎛️ **Dropdown settings** — colours, font and text size are three labelled selects (with a live font preview) instead of scrolling card grids; changes apply instantly and are saved to the device.
- 🔤 **11 Arabic fonts, self-hosted** — including **IBM Plex Sans Arabic** in its four real weights (400/500/600/700). No `fonts.googleapis.com` request: the page must open instantly on an offline phone.
- 🔍 **Four text sizes** — small, normal, large and extra-large, applied instantly without a reload.
- ✨ **SVG icons everywhere** — one sprite supplies storage, navigation, folder and status icons; no font glyphs drift with the theme.
- 🧭 **Foldable route block** — the source/destination pair folds away (the folded line still names both paths) so the page is about copying, not configuring; the open/closed state is remembered.

### 📝 JOC Index Generator
- 🔢 **Flexible numbering** — configurable start number and max characters per line.
- 🧩 **Multiple templates** — choose among several Arabic output formats:
  - `الرقم : الاسم .` (e.g. `1 : سورة البقرة .`)
  - `الاسم من الرقم` (e.g. `سورة البقرة من 1`)
  - `الاسم من رقم الرقم .`
  - `الاسم : الرقم .`
- ✂️ **Symbol stripping** — optionally remove English letters, numbers, and symbols.
- 🎲 **Random filename** — auto-generates a random 5-character alphanumeric name (shared between `.txt` and `.mp3`).
- ✏️ **Review & edit before export** — optional editor shows the generated index text so you can tweak it before it's downloaded, copied, or converted to MP3. The edited text is exactly what gets used.

### 🔊 Audio Index — Text-to-Speech (Edge TTS)
- 🗣️ **Microsoft Edge neural voices** (free, no API key) with multiple Arabic dialects plus a **multilingual male** voice.
- 🎚️ **Speed control** — normal, ±10%, ±20%.
- 🔢 **Chunked synthesis** — long indexes are split into safe chunks and synthesized **four at a time**, then merged in order into one MP3.
- 🎵 **64 kbps mono output** — small, hardware-player-friendly MP3s.
- 🔇 **Masking / obfuscation** — hide what the audio actually is by prepending a segment:
  - 🌊 **Subtle noise** — 2 minutes of low, non-intrusive soft hum (brown noise, gently filtered).
  - 🎼 **Custom MP3** — prepend a file of your choice (uploaded from your device).
  - 🚫 **None** — start the audio index immediately.
- 📥 **One-click download** — both the `.txt` index and the `.mp3` audio index download with the same base name.
- 🧹 **Automatic cache cleanup** — all temp chunks/files are deleted when the server stops.

### 🕓 Timestamp Spoofing
- 🗓️ **This spoof mode** — obfuscate last-modified/last-accessed dates of all files & folders, and scrub embedded metadata dates (EXIF/XMP, PNG, ID3, MP4, FLAC, WAV, PDF) to the same old date — whole destination, or the entire storage if destination is empty.
- ⚡ **Fast scrub** — the spoof walks inodes directly (fd-based `utime` + in-place metadata patch) and skips opening non-media files, so large MP3 libraries are stamped quickly.
- 🔎 **Metadata viewer** (صندوق الأدوات › معلومات الملف والتواريخ) — reads all available dates (modified, accessed, internal change time, embedded EXIF/recording dates) and marks each date as visible on every device, this device only, or depending on the card/OS, with a portability summary warning if any externally visible date is recent.
- ⚙️ **Automatic after every copy** — enable «تمويه تواريخ كل الوجهة تلقائياً بعد النسخ» in الإعدادات › عام. It spoofs the **whole destination** inside the copy worker, after verification, skipping your selected sources, protected folders and symlinks — and it still runs if Chrome was closed. Failures keep the copy successful and show a calm warning.
- 🎲 **Randomised start date** — auto-generates a random timestamp inside **2023**.
- 🛡️ **Bottom-up traversal** — children are processed before parents so parents' timestamps aren't reset by their own edits.

- 🩺 **MP3 damage checker** (صندوق الأدوات › فاحص ملفات MP3 التالفة) — fast default scan checks the start, middle samples and exact ending frame of each MP3 (a «فحص عميق» switch walks every frame), lists every damaged/truncated file with the reason, and offers a one-tap «حذف التالف» button that only removes files that still fail validation.

### 🚫 Delete Support
- 🗑️ **Force-delete** — remove files/folders directly from the browser, with a background worker, a sweeping progress bar and a running "deleted N" count.
- 🔒 **Shizuku fallback** — when Android denies an entry (`Android/data`, `Android/obb`, read-only files), the delete is handed to the shell user (`rish rm -rf`) instead of giving up.
- 🧾 **Protected-item reporting** — whatever survives is listed name-by-name with its reason, plus a copy-details button.

### 🛡️ Reliability
- 🌐 **Copy continues in the background** — the transfer runs in a Termux worker thread, not in the browser tab. Close Chrome, switch apps or fold the progress dialog: the copy (and optional auto-spoof) finishes with **no loss of speed**, because the writer is one sequential thread either way. Reopen the page and it picks up the same progress.
- ⚡ **Termux wake lock** — keeps the CPU awake during long transfers; `--no-wakelock` never releases a lock owned by another session.
- ♻️ **Safe shutdown** — Ctrl+C / SIGTERM cleans up TTS cache cleanly.
- 🌐 **Network access** — serves on `0.0.0.0:5050` for access from any device.
- 📊 **Honest progress** — live (last-6-seconds) MB/s and ETA, per-file failure reasons, and a calm amber "الكارت بطيء" state that only becomes the red "الكارت لا يستجيب" after 60s of real silence. Unsupported or restricted `syncfs` calls use the global fallback quietly; real flush errors remain visible in the final result.
- 🧾 **Every transfer is logged** — start, per-file failures, finish (with average
  speed) and errors go to `sdmp3.log` under `[sdmp3]`.
- **Readable transfer results** — success, warnings, and failures have distinct report states. Long error paths wrap on mobile, and «نسخ التفاصيل» copies the version and diagnostic details for reporting problems. Android directory-access restrictions fall back to global sync without falsely reporting a damaged card; actual flush errors retain their failing stage and errno.

---

## 🚀 Getting Started (Termux / Android)

### One-line install (Termux)

```bash
curl -fsSL https://raw.githubusercontent.com/ilyas1435/sdmp3/main/install.sh | bash
```

That installs the **`sdmp3`** command into `$PREFIX/bin`, clones the source to
`~/.local/share/sdmp3`, and installs the Python dependencies. `python`, `ffmpeg`
and `git` are installed with `pkg` automatically if they are missing.

Prefer to read the script before running it?

```bash
git clone https://github.com/ilyas1435/sdmp3.git
cd sdmp3 && bash install.sh
```

### Run it

```bash
sdmp3                 # foreground server (Ctrl+C to stop)
sdmp3 start           # run in the background
sdmp3 status          # pid, port and URLs
sdmp3 stop            # stop the background server
sdmp3 --port 8080     # any flag is passed through to the app
```

Then open a browser — `http://localhost:5050` on the phone, or
`http://<device-ip>:5050` from any device on the same Wi-Fi.

> 🔑 `edge-tts` is optional: file-copy / JOC / spoof features work without it,
> but the 🎧 audio-index (TTS) feature requires it.

### Update / diagnose / remove

```bash
sdmp3 update                                # pull the latest version from GitHub
sdmp3 update --restart                      # ... and restart a running server
sdmp3 --version
sdmp3 doctor                                # check python / ffmpeg / edge-tts / storage / port

bash ~/.local/share/sdmp3/install.sh --uninstall          # remove the command
bash ~/.local/share/sdmp3/install.sh --uninstall --purge  # also delete the source
```

| Command            | What it does                                              |
|--------------------|-----------------------------------------------------------|
| `sdmp3` / `run`    | Start the web UI in the foreground                        |
| `start`            | Start detached, with a pidfile and log                    |
| `stop` / `restart` | Manage the background instance                            |
| `status`           | Show version, pid, port, uptime and URLs                  |
| `update`           | `git pull` from GitHub (refuses if you edited the source) |
| `version`          | Print version + git commit                                |
| `doctor`           | Environment check (includes a write probe on each mounted card) |
| `check-card`       | Find folders Android can no longer read (FAT damage)      |
| `unlock`           | Grant SD-card all-files access via Shizuku (optional)      |
| `open`             | Open the UI in the Android browser                        |

### 🔓 SD card write access (optional — Shizuku or settings)

On Android 11+ the SD card is write-protected for apps unless Termux gets
**All files access**. The app works without it, but copies to the card may be
blocked. If you use [Shizuku](https://shizuku.rikka.app/):

```bash
sdmp3 unlock             # grants com.termux MANAGE_EXTERNAL_STORAGE
sdmp3 unlock --revert    # undo
```

Without Shizuku: **Settings → Apps → Termux → Special app access → All files
access → Allow**.

Shizuku is **never required**: if `rish`/Shizuku is missing the app runs exactly
as before, and the UI badge shows `Shizuku: غير مثبت`. The header also shows the
app version and whether the card is writable.

### 🧯 Troubleshooting: "تعذر حذف بعض العناصر المحمية / تعذر إكمال الحذف"

A failed delete opens a dialog that names every blocked item with its reason
(`صلاحية مرفوضة`, `الكارت للقراءة فقط`, `مشغول`, `مجلد غير فارغ`...) and has a
**نسخ التفاصيل** (copy details) button, so the exact problem can be shared.

- `صلاحية مرفوضة` → run `sdmp3 unlock` (or grant All files access in settings).
- Folders under `Android/data` and `Android/obb` belong to other apps and stay
  protected even with All files access — Android does not allow the app to remove
  them. If **Shizuku is running** the delete falls back to `rish rm -rf` and
  succeeds; without it the app says so up front instead of deleting half a tree.
- `الكارت للقراءة فقط` → the card's lock switch is on, or the card is failing.

#### Damaged folder (FAT): "خطأ إدخال/إخراج" + "مجلد غير فارغ"

If a delete reports `خطأ إدخال/إخراج في الكارت` together with `مجلد غير فارغ`
and nothing was deleted, that folder's **FAT directory entry is broken** (usually
written years ago by a Windows PC or an old MP3 player). Android hides the
contents, so no app can read or delete it — not even with all-files access,
Shizuku, or a card remount (all verified). It is *not* a permission problem.

Repair it on a computer (`chkdsk X: /f` on Windows, `sudo fsck.vfat -a /dev/sdX`
on Linux), then delete the folder normally. To find every damaged folder on your
cards:

```bash
sdmp3 check-card
```

Every delete attempt (path, deleted count, blocked items and reasons) is written
to the log, so it can be inspected later:

```bash
tail -f ~/.local/state/sdmp3/sdmp3.log | grep '\[sdmp3\]'
```

### 🧯 Troubleshooting: copy fails or is very slow

Copy problems are almost always the **card**, not the app. The app now checks the
destination before it starts, so the failure names itself instead of hanging:

| Message | Meaning | Fix |
|---|---|---|
| `تعذر الكتابة على الوجهة — الكارت يرفض الكتابة (خطأ إدخال/إخراج)` | The card is mounted and readable, but every write returns `EIO` — broken FAT or a worn-out card | Back up what you can, then repair on a PC (`chkdsk X: /f`, `sudo fsck.vfat -a /dev/sdX`) or format the card; if it still fails, replace it |
| `الوجهة لا تستجيب (الكارت معلّق)` | The card was pulled or died while mounted; even a 5-byte write blocks forever | Remove and reinsert the card, then retry. If the app stays stuck: `sdmp3 restart` |
| `الكارت بطيء — … العملية مستمرة` (amber) | No new bytes for 15s: a busy card or a long flush. This is **not** a failure | Wait; do not remove the card |
| `توقف النقل — … منذ N ثانية` (red) | No bytes for 60s: the card really stopped answering | If the card is working, wait a little; otherwise reinsert it and retry. If the app stays stuck: `sdmp3 restart` |
| `المساحة المتوفرة غير كافية` | Not enough free space for the whole selection | Free space or copy fewer folders |
| `لا يمكن النسخ إلى مجلد داخل المصدر` | Destination is inside the source | Pick a destination outside the copied folders |

`sdmp3 doctor` probes every mounted card with a real write (8s timeout) and
reports `NOT RESPONDING` or `write failed: ...` for a bad one.

Per-file failures are listed with their reason (`name.mp3 — صلاحية مرفوضة`),
unreadable source folders appear as `تم تخطي (غير مقروء)`, and the whole transfer
is logged with its average speed:

```bash
grep '\[sdmp3\]' ~/.local/state/sdmp3/sdmp3.log | tail
```

#### Why a copy of many small MP3s is slower than a big file

Copies are strictly **one file at a time in JOC order** — that is the whole point
of the app (old players follow FAT directory order). Each file costs a create +
write + close round-trip through Android's FUSE layer, so speed is dominated by
the number of files, not their size. Measured on this device:

| Workload | Speed |
|---|---|
| Internal storage, 5 × 40 MB files | ~180 MB/s |
| Internal storage, 150 × 160 KB MP3s | ~28 MB/s (≈190 files/s) |
| Slow Class-4 card | card limited — usually 4–12 MB/s |

The in-app speed test writes 32 MB with the same 4 MB blocks and the same single
end-of-file flush as a real copy, so its number matches what a copy actually
achieves (the old test flushed every 1 MB and always looked slow).

---

## 📦 Dependencies

| Package        | Purpose                              | Required |
|----------------|--------------------------------------|----------|
| **Flask**      | Web server & UI                      | ✅ Yes   |
| **edge-tts**   | Text-to-Speech audio index synthesis | 🔶 For TTS audio only |
| **ffmpeg**     | Combine/encode MP3 chunks            | 🔶 For TTS audio only & obfuscation |

---

## 🧑‍💻 Development

The app is still a single file — everything (Flask server, HTML/CSS/JS UI) lives
in **`project.py`**. The `sdmp3` command is a thin wrapper around it:

| File                | Purpose                                                        |
|---------------------|----------------------------------------------------------------|
| `project.py`        | The whole app (routes + inline HTML/CSS/JS in `HTML_TEMPLATE`) |
| `sdmp3_cli.py`      | `sdmp3` command: run/start/stop/status/update/doctor            |
| `install.sh`        | Installer/updater; generates `$PREFIX/bin/sdmp3`                |
| `requirements.txt`  | Python deps (`flask`, `edge-tts`) — used by install/update      |
| `VERSION`           | Current version, read by both the CLI and the app               |

Run the checkout directly while developing (no install needed):

```bash
python project.py            # same as before
sdmp3 update                 # after committing, to refresh an installed copy
```

Installed copies live in `~/.local/share/sdmp3`; runtime state (pidfile, log)
lives in `~/.local/state/sdmp3`. Stop cleanly with `Ctrl+C` /
`sdmp3 stop` (the TTS temp cache is cleaned automatically).

---

## 📜 License

النسخة العربية:
هذا البرنامج صدقة جارية مجانية بالكامل؛ يُحظر بيعه، أو تأجيره، أو التكسب منه بأي شكل من الأشكال. يُشترط لاستخدامه أو تعديله أو توزيعه ألا يُستعمل في أي عمل يخالف الشريعة الإسلامية أو في نقل ونشر المواد المحرمة.
English Version:
This software is a free, ongoing charity (Sadaqah Jariyah); selling, renting, or commercializing it is strictly prohibited. Use, modification, and distribution are permitted solely for purposes that comply with Islamic Sharia and do not involve prohibited content. 

والحمد لله رب العالمين. 
ilyas/إلياس
