<h1 align="center">Apex Steam Clipper</h1>

<p align="center">
  Turns your Steam recordings of <strong>Apex Legends</strong> into highlight clips automatically. Free, offline, and hands-free.
</p>

<p align="center">
  <a href="https://github.com/jaloliddin-rus/apex-steam-clipper/releases/latest/download/ApexSteamClipper-win64.zip">
    <img src="https://img.shields.io/github/v/release/jaloliddin-rus/apex-steam-clipper?style=for-the-badge&label=Download%20for%20Windows&color=e11d48" alt="Download Apex Steam Clipper for Windows (Latest)" height="44" />
  </a>
</p>

<p align="center">
  Windows 10 / 11 (64-bit) &middot; Free &amp; Open Source &middot; No Python Needed &middot; <a href="https://github.com/jaloliddin-rus/apex-steam-clipper/releases/latest">Release notes &amp; checksum</a>
</p>

## Watch how it works

https://github.com/user-attachments/assets/abb94352-20e2-4dc6-904f-1cfae3181896

*Walkthrough covering setup, hands-free clipping, the sound check, the Clips player, Dark and Light themes, and Steam settings.*

## Quick start

1. **Download and unzip.** Click **Download for Windows** above. Right-click **`ApexSteamClipper-win64.zip`** and choose **Extract All...** into a normal folder (for example, `C:\Apps\ApexClipper`). Keep the **`_internal`** folder right next to **`ApexClipper.exe`**. Do not run the app from inside the ZIP.
2. **Open `ApexClipper.exe`.** Pick your Steam recordings folder in the setup guide. If Windows shows "Windows protected your PC", click **More info**, then **Run anyway**. That prompt appears because this open-source build is not code-signed yet.
3. **Play Apex normally.** Leave Apex Clipper open in the system tray near the clock, or turn on **Start automatically with Windows** in **Settings**. Three minutes after you close Apex, your fights are clipped and a Windows notification appears. Click **Scan now** at the top if you do not want to wait.

Before your first match, check three things:

1. **Set Apex Legends to English.** The app reads English words on screen (`KNOCKED DOWN`, `ELIMINATED`, `SQUAD WIPE`, and `ASSIST`).
2. **Turn on Steam Background Recording with All system audio.** You can change this in Apex Clipper's **Settings** tab while Steam is closed. Steam's default *Game audio only* setting can miss Apex sound. Set a recording length long enough for a session (for example, **480 min** takes about 33 GB at Medium 1080p or 80 GB at High 1440p), because Steam deletes the oldest footage when that limit fills up.
3. **Look for green `Sound OK` at the top.** This catches and repairs a Windows USB headphone clock bug that makes Steam record silence even when you hear the game.

## What it does

- Runs hands-free in the background with no hotkeys or buttons to press while playing.
- Never touches Apex Legends (`r5apex.exe`), its memory, hooks, overlays, or your display. It only reads Steam's saved recording files.
- Waits until **3 minutes** after no game has been recorded by Steam before scanning. If you launch a game mid-scan, the scan stops within about 10 seconds and continues later.
- Clips every **Knock**, **Re-Knock**, **Elimination**, **Squad Wipe**, and **Assist** (leaving out knocks seen while spectating a teammate) into a standard **H.264 MP4** at original resolution and frame rate. Native H.264 recordings copy directly with no re-encoding; H.265/HEVC recordings convert to full-quality H.264 on export so they play on WhatsApp, Discord, phones, and browsers.
- Merges back-to-back moments within **25 seconds** into one clip (default: **15 seconds before** the first moment to **8 seconds after** the last).
- Saves finished fights about every 10 minutes of footage during long scans, remembers scanned sessions, and replaces an older clip on re-scan only after every known moment in it is matched again (keeping your stars).
- Checks and repairs the USB headphone silent-recording bug between games, warns if Steam records silence (including mic-only sessions) or deletes footage before a scan, and plays 3 beeps if sound drops during a match.
- Shows clips as cards with titles like *Squad wipe + 2 knocks*, stars, sorting (**Newest**, **Best**, **Longest**), quick filters (**All**, **Wipes**, **2+ knocks**, **Starred**), and seek-bar marks (white ticks for knocks, eliminations, and assists; gold diamond for squad wipes).
- Switches between Light and Dark themes with one click.
- Works offline with no accounts, no ads, and no telemetry.

## Screenshots

### Clips tab and player
Browse highlights as cards, star favorites, filter or sort them, and jump to each moment with the seek-bar marks. Use `Space` to play or pause, `Left` and `Right` to jump 5 seconds, and `Delete` to move a clip to the Recycle Bin. *(Sample drawn clips shown.)*

![Clips tab with built-in player](docs/screenshots/clips-tab.png)

### Sessions tab
Check which Apex recordings are `Not scanned`, `Partly scanned`, or `Scanned`, scan older matches on demand, scan clips saved inside Steam, or move old recordings to the Recycle Bin.

![Sessions tab with the state of each recording](docs/screenshots/sessions-tab.png)

### Settings and Steam Game Recording
Adjust clip timing, scan speed (**Accurate** vs. **Turbo**), and Steam Game Recording settings, including **All system audio** and **H.264 / H.265**. **Apply** unlocks once Steam is closed, and saves a backup before writing anything.

![Settings tab and Steam Game Recording card](docs/screenshots/settings-tab.png)

### First-time setup guide
Checks your Steam recordings folder live to catch subfolder mistakes, and asks before checking your PC specs locally.

![First-Time Setup dialog](docs/screenshots/setup-dialog.png)

## Common questions

### Can I get banned for using this?
No. Apex Steam Clipper never touches Apex Legends (`r5apex.exe`), its memory, game files, overlays, or your display. It only reads Steam's saved recording files from disk and checks Windows sound output timestamps.

### Does it lower my FPS while playing?
No scanning runs while Steam is recording any game. Auto-Watch waits **3 minutes** after recording stops before scanning, and pauses within about **10 seconds** if Steam starts recording again. If you play a game that Steam does not record, turn Auto-Watch off while playing. Steam's own background recording can cost a few FPS; keeping **GPU Hardware Encoding** on keeps that cost small.

### Can I send clips straight to WhatsApp or Discord?
Yes. Every exported clip is a standard **H.264 MP4** at original resolution and frame rate, so it plays directly on WhatsApp, Discord, phones, and browsers.

- WhatsApp limits inline chat videos to **100 MB** on fast internet (**64 MB** on slower connections). Send longer clips over 100 MB as a **Document** in WhatsApp (up to **2 GB**) to keep full quality.
- **H.264** gives instant clip exports (under a second, no re-encoding) and is the default in **Use Recommended for My PC**. **H.265 / HEVC** can look slightly sharper at **Medium** quality; Apex Clipper still exports those clips as full-quality H.264 automatically.

### What do the sound button messages and 3 beeps mean?
- **`Sound OK`**: Ready to play.
- **`No sound`**: Windows' sound clock bug is active and could not be repaired automatically. Unplug your USB headphones (plug, adapter, or wireless stick), wait 5 seconds, and plug them back in. If it stays red, restart your PC. Restarting Steam or Apex alone does not help until you see **`Sound OK`**.
- **`Check sound`**: Steam is set to *Game audio only*, which can miss Apex sound. Switch it to **All system audio**.
- **`Sound: ?`**: Nothing has been checked yet. Click the button and check again.
- **3 beeps during a match**: Steam is recording silence. You also get a Windows notification, with no window popping over your game. Close Apex, wait for **`Sound OK`**, then reopen it.

### How do I update to a new version?
1. Right-click the Apex Clipper icon in the Windows system tray (near the clock) and choose **Quit**.
2. Download the latest ZIP using the button at the top and extract it to a clean folder, or replace your old **`ApexClipper`** folder completely. Do not mix old and new `_internal` files.
3. Open the new **`ApexClipper.exe`**. Your settings, scan history, stars, and exported `.mp4` clips stay untouched.
4. If **Start automatically with Windows** is on and you put the new version in a different folder, open **Settings**, turn it off and back on, and click **Save App Settings**.

### How do I uninstall?
1. Open **Settings**, turn off **Start automatically with Windows**, and click **Save App Settings**. This removes the Windows startup entry.
2. Right-click the tray icon near the clock and choose **Quit**.
3. Delete your extracted **`ApexClipper`** folder.
4. Optional: delete `%APPDATA%\ApexClipper` to remove saved settings, logs, and Steam setting backups. Your exported clips stay in your clips folder unless you delete them.

<details>
<summary><strong>Privacy, permissions, and local files</strong></summary>

<br />

- Apex Steam Clipper runs locally with no accounts, no analytics, no telemetry (ONNX Runtime telemetry is disabled), and no network connections.
- To locate your recordings folder and check whether Steam Game Recording is enabled, the app reads Steam's install path and active account from Windows Registry (`HKCU\Software\Valve\Steam`), reads Steam's local `loginusers.vdf` and `localconfig.vdf`, and checks the Windows process list only for `steam.exe` and `steamwebhelper.exe` while the Settings tab is open so edits unlock automatically when Steam closes.
- Between games, when a recording starts, and when Steam records silence, the sound check plays a moment of silence on your default sound output and compares Windows timestamps with the PC clock. It also asks Windows whether a program uses sound or fills the screen, and reads Steam's note in the same Registry key for whether Apex is open. It never listens to, saves, or sends audio, and does not save headphone names.
- The local hardware check is off by default. On first launch (and in **Settings**), the app asks before checking your GPU, CPU threads, RAM, screen resolution, and free disk space. If allowed, those details stay in memory only and are never saved to `config.json`, any other file, or logs.
- Edits to `localconfig.vdf` stay locked until Steam closes and releases the file. Before writing, Apex Clipper saves a timestamped backup of the recording settings in `%APPDATA%\ApexClipper\steam_backups\` (capped at 10 per account) and edits only the values you changed inside `GameRecording` and `GameStream`.
- Local files created on your PC:
  - `%APPDATA%\ApexClipper\config.json` (app settings)
  - `%APPDATA%\ApexClipper\apex_clipper.lock` (single-instance lock)
  - `%APPDATA%\ApexClipper\logs\apex_clipper.log` and `.1` to `.3` (rotating logs)
  - `%APPDATA%\ApexClipper\steam_backups\`:
    - `recording_settings_*` holds only the recording settings. It can show folder paths, which may include your Windows user name. Never copy it over `localconfig.vdf`, because that wipes your other Steam settings. To undo a change, close Steam and replace the `GameRecording` and `GameStream` sections in `localconfig.vdf` with the ones from the backup. If the backup lacks a section, remove it from `localconfig.vdf`.
    - `localconfig_*` comes from version 0.1.1 or older. It is a full copy of Steam's settings file, including Steam authorization data and friends' names. Do not share it; you can delete these files yourself. The app does not delete them for you.
  - Inside your Exported Clips folder:
    - one subfolder per recording (for example, `2026-12-17_14-30-12/`) holding exported `.mp4` clips. Folder and clip names use UTC time, matching Steam's own folder names. The app shows your local time.
    - `.clipper_state.json` (what was scanned, and when each event happens in each clip; never opponent names)
    - `starred_clips.json` (clips you starred)
    - `.thumbs/` (preview pictures at about 150 KB each, `durations.json`, and `no_sound.json`)
    - If you pick another clips folder in **Settings**, the scan history is copied there so nothing is scanned twice. Existing clips and stars stay in the old folder.
  - Optional Windows startup entry in `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, created only if you enable **Start automatically with Windows**.

</details>

<details>
<summary><strong>Optional: verify your download (SHA-256 checksum)</strong></summary>

<br />

Run this in PowerShell inside the folder where you downloaded the ZIP, then compare the printed hash with the matching line in **`SHA256SUMS.txt`** on the [latest release page](https://github.com/jaloliddin-rus/apex-steam-clipper/releases/latest):

```powershell
Get-FileHash .\ApexSteamClipper-win64.zip -Algorithm SHA256
```

</details>

<details>
<summary><strong>For developers: run from Python, test, and rebuild</strong></summary>

<br />

### Run from Python 3.13

Install official **Python 3.13** for Windows (64-bit), then run from the repository root:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m apex_clipper.app
```

Note: `rapidocr-onnxruntime` lists `opencv-python` as a transitive dependency. For Windows 10/11 N/KN compatibility (no `MFPlat.DLL` dependency), uninstall `opencv-python` and force-reinstall `opencv-python-headless==5.1.0.95` with `--no-deps`.

### Run unit tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

### Rebuild the standalone Windows app and CLI helpers

Install the build tools (`requirements-build.txt`), close any running `ApexClipper.exe` in the system tray, and run **`build_exe.bat`** (or PyInstaller directly):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\pyinstaller.exe --clean --noconfirm --distpath dist --workpath build ApexClipper.spec
```

Helper scripts in the repository:
- `launch_app.bat` launches `dist\ApexClipper\ApexClipper.exe` if built, or starts from `.venv`.
- `scan_apex.bat` runs command-line scanning (supports `--speed accurate|turbo`).
- `watch_apex.bat` runs command-line Auto-Watch.

</details>

## License

Released under the [MIT License](LICENSE). Provided "as is" for personal, non-commercial local gameplay clipping.

The standalone Windows ZIP also bundles third-party open-source components, including FFmpeg (GNU GPL v3.0) and Qt / PySide6 (GNU LGPL v3.0). Full notices and license texts are in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt) and [licenses/](licenses/).
