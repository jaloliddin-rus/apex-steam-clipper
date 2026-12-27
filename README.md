# Apex Steam Clipper

A **100% local, offline Windows desktop app** (`ApexClipper.exe`) that watches your **Steam Game Recording** folder for **Apex Legends** and automatically saves lossless MP4 highlight clips whenever you get a **Knock**, **Re-Knock**, **Elimination**, **Squad Wipe**, or **Assist**.

**Set it once, then never click anything again.** Leave Apex Clipper running in the system tray (or turn on **Start automatically with Windows**), play Apex normally, and your highlights are clipped automatically after your game closes — no hotkeys, no accounts, no cloud uploads, and no scanning while Steam records your game.

---

## Video Walkthrough

https://github.com/user-attachments/assets/fc33b7e6-f4ac-4337-9b9d-0adde30d9db9

*2-minute 1080p60 walkthrough with voiceover, made with version 0.1.0 (some buttons look different now) — covers guided setup, zero-click hands-free Auto-Watch, manual session scanning, lossless highlight playback, Dark/Light themes, and safe Steam Game Recording configuration.*

---

## Highlights

- **Truly Hands-Free (Zero Clicks Required):** As long as Apex Clipper is open (or running quietly in the Windows system tray with **Start automatically with Windows**), you never need to press a clip hotkey or click a button. Auto-Watch detects finished Apex Legends recordings, exports your highlight MP4s, and pops up a Windows notification automatically. *(To start at once, click **Scan now** at the top.)*

- **100% Local & Offline:** Zero accounts, zero analytics, zero crash-upload telemetry, ONNX Runtime telemetry explicitly disabled, and zero outbound network connections.
- **No Scanning While Steam Records a Game:** Auto-Watch waits until *no* game has been recorded for **3 minutes (180 seconds)** before it scans. If Steam starts recording a game during a scan, the scan stops within about 10 seconds, and Auto-Watch goes on after the game. A game that Steam does not record is not noticed: turn Auto-Watch off while you play it. While a game is recorded, the app only looks at the names, dates and sizes of Steam's recording files, at the small text file that describes the running recording, and at Windows' sound output. Steam's own recording can cost a few FPS; **GPU Hardware Encoding** keeps that small.
- **Zero Anti-Cheat Risk:** Never touches Apex Legends (`r5apex.exe`), its memory, hooks, overlays, or your display. It only uses Steam's saved recording files and, for the sound check, Windows' own sound output.
- **Lossless MP4 Highlight Clips:** Detects your **Knocks**, **Re-Knocks**, **Eliminations**, **Squad Wipes**, and **Assists** (knocks you see while spectating a teammate are left out) and copies the matching video and audio streams directly into clean `.mp4` files with no re-encoding quality loss.
- **Smart No-Overlap Fight Merging:** Consecutive knocks, eliminations, wipes, and assists within **25 seconds** (or whose clip windows overlap) merge automatically into one continuous clip (default: **15s before** the first event to **8s after** the last).
- **Saves As It Goes:** Finished fights are saved about every 10 minutes of footage during a scan. If you start a new game in the middle, those clips are kept and the rest is scanned later.
- **Sound Check Before You Play:** Windows can give the sound of some USB headphones a wrong time. Steam then records silence although you hear the game. Apex Clipper looks for this between games and repairs it by itself. The button at the top shows **Sound OK** or **No sound**. **Check sound** means that Steam records game audio only, and that can miss Apex: choose **All system audio**. **Sound: ?** means that nothing could be checked yet. If the repair fails, you get an alarm and a window with the steps. Three beeps during a game mean that Steam records it without sound. You also get a Windows notification then, but no window opens while Steam is recording.
- **Problem Warnings:** While Auto-Watch is on, it also tells you when Steam has recorded 2 minutes of silence, and when Steam deleted footage before it could be scanned.
- **Scan History:** Remembers what was scanned, so nothing is scanned twice unless you tick **Scan again** or click **Forget scan history**. If a repeated scan saves a fight again under another name, the older clip goes to the Recycle Bin as soon as everything that happens in it is in the new clips. Its star is kept. An older clip stays if the new scan did not recognize everything in it again, if Steam has deleted the start of the fight, if it is open in a player, or if you renamed the file.
- **Opt-In Local Hardware Auto-Tuning:** Off by default. If you allow it, the app checks your GPU, CPU threads, RAM, display, and free disk space **in memory only** (never saved to files or sent anywhere) to suggest optimal decode and Steam recording defaults.
- **Clips Page with Player:** Every clip is a card with a picture, its length, a title such as *Squad wipe + 2 knocks*, and the time you played it. Sort by **Newest**, **Best** (squad wipe 4 points, knock 3, elimination and assist 1) or **Longest**. Show only wipes, clips with 2 or more knocks, or your starred clips. Marks on the seek bar show where each knock, elimination, wipe (gold diamond) and assist happens. Plays H.264 and H.265/HEVC: click or drag the seek bar, `Space` to play or pause, `Left`/`Right` to jump 5 seconds, `Delete` to move the clip to the Recycle Bin. Use **Save for WhatsApp / Discord (H.264)** to save a compatible H.264 copy under 16 MB, copy the file to your clipboard, and open it in Explorer.
- **Light & Dark Themes:** Switch themes anytime from the header bar; your preference is saved automatically.
- **Safe Steam Game Recording Controls:** View and configure Steam's recording mode, length, quality, resolution, FPS, GPU hardware encoding, **H.265 / H.264** codec, audio source, microphone, and folder right inside the app. Edits stay strictly locked until Steam completely exits and releases `localconfig.vdf`. Only the values you changed are written, and an automatic timestamped backup of these settings (up to 10 per account) is saved before every write.

---

## Screenshots

### Clips Tab & Built-In Player
Your highlights as cards with title, time and length. Sort and filter them, give the best ones a star, and jump to the action with the marks on the seek bar. (The pictures show drawn sample clips.)

![Clips tab with built-in player](docs/screenshots/clips-tab.png)

### Sessions Tab
See which Apex Legends recordings are scanned (`Not scanned`, `Partly scanned`, `Scanned, 12 clips`), scan single ones again, scan clips that you saved in Steam, or move old recordings to the Recycle Bin.

![Sessions tab with the state of each recording](docs/screenshots/sessions-tab.png)

### Settings & Safe Steam Game Recording Card
Tune clip timing, scan speed (`Accurate` vs. `Turbo`), and Steam Game Recording settings, including the audio source and H.265/H.264. **Apply** unlocks by itself once Steam is closed and you have changed something.

![Settings tab and Steam Game Recording card](docs/screenshots/settings-tab.png)

### First-Time Setup Guide
Validates your Steam recordings folder automatically (catching common subfolder mistakes) and lets you choose whether to enable opt-in local hardware auto-tuning.

![First-Time Setup dialog](docs/screenshots/setup-dialog.png)

---

## Download & Quick Start (Windows 10 / 11, 64-bit)

No Python installation is required for the standalone Windows download.

1. **Download the release ZIP:**
   Open the **Releases** page on the right side of this GitHub repository and download **`ApexSteamClipper-v0.2.0-win64.zip`** (and optionally **`SHA256SUMS.txt`**).

2. **Extract the entire ZIP folder:**
   Right-click `ApexSteamClipper-v0.2.0-win64.zip` and choose **Extract All...** to a normal folder (for example, `C:\Apps\ApexClipper`).
   - **Important:** Do not run `ApexClipper.exe` from inside the ZIP, and always keep the **`_internal`** folder right next to **`ApexClipper.exe`**.

3. **Launch the app:**
   Open the extracted `ApexClipper` folder and double-click **`ApexClipper.exe`**.

4. **Windows SmartScreen notice (first launch):**
   Because this free, open-source build is not digitally code-signed yet, Windows Defender SmartScreen may show **"Windows protected your PC"**.
   Click **More info** → **Run anyway**.

5. **Optional — Verify the download checksum (PowerShell):**
   ```powershell
   Get-FileHash .\ApexSteamClipper-v0.2.0-win64.zip -Algorithm SHA256
   ```
   Compare the printed hash with the value in `SHA256SUMS.txt` from the same GitHub Release.

6. **Set up Steam Game Recording for Apex Legends:**
   - Open **Steam → Settings → Game Recording** (or use the **Steam Game Recording** card in Apex Clipper's **Settings** tab while Steam is closed).
   - Set Recording Mode to **Record in Background** (recommended: long enough for a whole evening, for example **480 min**, which takes about 33 GB at Medium 1080p or 80 GB at High 1440p, **60 fps**, **GPU Hardware Encoding** on, **H.265 / HEVC** for a sharper picture).
   - **H.265 vs. H.264:** Apex Clipper copies Steam's recording directly without re-encoding, so your fast clips use the same **Recording Codec** Steam records in (**Steam Viewer Export** only affects manual exports inside Steam). Use **H.265 / HEVC** for a sharper picture, or **H.264** if you want clips ready for WhatsApp, phones, and Discord without converting. You can also convert any existing clip on the **Clips** tab with **Save for WhatsApp / Discord (H.264)**.
   - **Important Apex Legends audio tip:** Under **Record audio from**, choose **All system audio**. Steam's default **Game audio only** option can miss Apex Legends game sound.
   - **Why the length matters:** Steam deletes the oldest footage when the limit is full, and all your Apex sessions share that limit. Footage that Steam deleted before a scan cannot be clipped.
   - **Missing sound:** Before you start Apex, check that Apex Clipper shows **Sound OK**. If you hear three beeps during a game, close it, wait for **Sound OK** and start it again. If it stays at **No sound**, unplug your headphones from the PC (the USB plug, adapter or stick), wait 5 seconds and plug them in again. If that does not help, restart the PC. Restarting Steam or the game does not help before you see **Sound OK**.

7. **Set Apex Legends to English:**
   The app reads the English words on the screen, such as `KNOCKED DOWN`, `ELIMINATED` and `SQUAD WIPE`. With another game language it finds no highlights.

8. **Play Apex Legends (hands-free):**
   Leave Apex Clipper open (or enable **Start automatically with Windows** in **Settings** so it launches quietly in the Windows system tray near the clock before you play). You never have to press a hotkey or click anything — three minutes after your game closes, Auto-Watch scans your new Apex session automatically, exports your lossless highlight clips, and pops up a Windows notification when they are ready. To start at once, click **Scan now**.

### How to Update
1. Right-click the Apex Clipper icon in the Windows system tray (near the clock) and choose **Quit**.
2. Extract the new release ZIP into a clean folder, or replace your old `ApexClipper` folder completely (do not mix old and new `_internal` files).
3. Launch the new **`ApexClipper.exe`**. Your saved settings (`%APPDATA%\ApexClipper`), scan history, starred clips, and exported `.mp4` clips stay untouched.
4. If you enabled **Start automatically with Windows** and placed the new version in a different folder, open **Settings**, turn **Start automatically with Windows** off and back on, and click **Save App Settings** so Windows launches the new path.

### How to Uninstall
1. Open **Settings**, turn off **Start automatically with Windows**, and click **Save App Settings** (this removes the Windows startup entry).
2. Right-click the tray icon near the clock and choose **Quit**.
3. Delete the extracted **`ApexClipper`** folder.
4. Optional: delete `%APPDATA%\ApexClipper` to remove saved app settings, logs, and Steam setting backups. Your exported clips remain in your clips folder unless you delete them yourself.

---

## Privacy, Permissions & Local Files

- **Strictly a local clipping tool:** Apex Steam Clipper only scans your local Steam recordings and saves highlight MP4 clips to your chosen folder. It has no accounts, no analytics, no telemetry, disables ONNX Runtime telemetry events, and makes **no network connections**.
- **What local Steam info is read (read-only):** To locate your recordings folder and show whether Steam Game Recording is enabled, the app reads Steam's install path and which Steam account is in use from Windows Registry (`HKCU\Software\Valve\Steam`), Steam's local `loginusers.vdf` and `localconfig.vdf`, and checks the Windows process list only for `steam.exe` and `steamwebhelper.exe` while the Settings tab is open so edits unlock automatically when Steam closes.
- **Sound check:** Between games, when a recording starts, and when Steam records silence, the app plays a moment of silence on your sound output and compares Windows' time stamps with the PC's clock. It also asks Windows whether a program uses the sound or fills the screen, and reads Steam's note in the same Registry key whether Apex is open. It never listens to, saves or sends any sound, and it does not save the name of your headphones.
- **Opt-in local hardware check:** On first launch (and anytime in **Settings**), the app asks your permission before checking your GPU, CPU threads, RAM, screen resolution, and free disk space.
  - **If off (default):** No hardware probing runs; standard safe defaults are used out of the box.
  - **If allowed:** Hardware specs are checked **locally in memory only** and are **never saved** to `config.json`, any other file, or logs.
- **Safe local Steam config edits:** Edits to `localconfig.vdf` are blocked until Steam completely exits and releases the file. A timestamped backup of the recording settings is saved in `%APPDATA%\ApexClipper\steam_backups\` (capped at 10 per account) before any write, and only the values that you changed in the `GameRecording` and `GameStream` sections are written. Everything else in the file stays as it is.
- **Local files created on your PC:**
  - `%APPDATA%\ApexClipper\config.json` — app settings
  - `%APPDATA%\ApexClipper\apex_clipper.lock` — single-instance lock
  - `%APPDATA%\ApexClipper\logs\apex_clipper.log` (and `.1`–`.3`) — rotating troubleshooting logs
  - `%APPDATA%\ApexClipper\steam_backups\` — automatic backups, made before the app changes Steam's recording settings:
    - `recording_settings_*` holds only the recording settings. It can show folder paths, which may include your Windows user name. **Never copy it over `localconfig.vdf`:** that would wipe your other Steam settings. To undo a change, close Steam, then replace the `GameRecording` and `GameStream` sections in `localconfig.vdf` with the ones from the backup. If the backup has no such section, remove it from `localconfig.vdf`.
    - `localconfig_*` comes from version 0.1.1 or older. **Private, do not share:** it is a full copy of Steam's settings file, including Steam authorization data and friends' names. You can delete these files. The app does not delete them for you.
  - Inside your Exported Clips folder:
    - one subfolder per recording (for example, `2026-12-17_14-30-12/`) with the exported `.mp4` clips. **The names of these folders and files hold the time in UTC**, as in Steam's own folder names. The app shows your local time.
    - `.clipper_state.json` — what was scanned, and when which kind of event happens in each clip (never the names of other players)
    - `starred_clips.json` — the clips you gave a star
    - `.thumbs/` — a preview picture of each clip (about 150 KB each), `durations.json` and `no_sound.json`
    - `shared/` — H.264 copies under 16 MB created when you click **Save for WhatsApp / Discord (H.264)** (hidden from the Clips list so they do not duplicate your originals)
    - If you choose another clips folder in **Settings**, the scan history is copied there, so nothing is scanned twice. Your clips and stars stay in the old folder.
  - Optional Windows Startup entry in `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` only if you enable **Start automatically with Windows**

---

## For Developers: Run from Python, Test & Rebuild

### Run from Python 3.13

Install official **Python 3.13** for Windows (64-bit), then run from the repository root:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m apex_clipper.app
```

> Note: `rapidocr-onnxruntime` lists `opencv-python` as a transitive dependency. For Windows 10/11 N/KN compatibility (zero `MFPlat.DLL` dependency), uninstall `opencv-python` and force-reinstall `opencv-python-headless==5.1.0.95` with `--no-deps`.

### Run Unit Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

### Rebuild the Standalone Windows App & CLI Helpers

Install the build tools (`requirements-build.txt`), close any running `ApexClipper.exe` instance in the system tray, and run **`build_exe.bat`** (or PyInstaller directly):

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\pyinstaller.exe --clean --noconfirm --distpath dist --workpath build ApexClipper.spec
```

Additional helper scripts included in the repository:
- **`launch_app.bat`** — launches `dist\ApexClipper\ApexClipper.exe` if built, otherwise starts from `.venv`
- **`scan_apex.bat`** — command-line scan helper (supports `--speed accurate|turbo`)
- **`watch_apex.bat`** — command-line Auto-Watch helper

---

## License

Released under the [MIT License](LICENSE). Provided "as is" for personal, non-commercial local gameplay clipping.

The standalone Windows ZIP also bundles third-party open-source components, including FFmpeg (GNU GPL v3.0) and Qt / PySide6 (GNU LGPL v3.0). Full notices and license texts are included in [THIRD_PARTY_LICENSES.txt](THIRD_PARTY_LICENSES.txt) and the [licenses/](licenses/) folder.
