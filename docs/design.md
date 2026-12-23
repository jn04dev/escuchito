# Escuchito 1.0.0 Design Reference

Design system, layout, typography, theming, and interaction rules for the Escuchito 1.0.0 macOS shell (`shell/ui/`).

## Identity

- **Mark:** Double-curl wave mark (`shell/ui/brand.js`, `viewBox="-3.5 -6 130 120"`), rendered in `--ember` in the main window sidebar and monochrome template style in the macOS menu bar.
- **Typography:**
  - Headings and brand wordmark (`--font-serif`): `"Iowan Old Style", Palatino, Georgia, serif`.
  - Interface copy, controls, metadata, and transcript text (`--font-sans`): `-apple-system, system-ui, "Helvetica Neue", sans-serif`.
  - Scale: `--text-small: 12px`, `--text-body: 14px`, `--text-large: 17px`, `--text-title: 22px`.
- **Icons:** All UI icons are inline 24x24 SVGs generated centrally by `svgIcon()` in `shell/ui/ui/dom.js` (`aria-hidden="true"`, `focusable="false"`), using `currentColor` stroke/fill with no icon fonts and no `innerHTML` injection.

## Window sizes and panes

- **Main window (`shell/src-tauri/tauri.conf.json`):** Default `1280x820`, minimum `960x600` (`UI-16`).
- **Compact menu-bar panel (`shell/ui/compact.html`):** `360x480` utility popover anchored to the tray icon for quick recording controls, status, and opening the main window.
- **Main layout (`shell/ui/css/layout.css`, `UI-1`):**
  1. **Left sidebar (`--sidebar-width: 250px`):** Brand wordmark (56 px tall), interactive month calendar with activity shading/rings, and footer holding the pendant status card, audio import button, and circular record mark button.
  2. **Top bar (`--topbar-height: 56px`):** Bilingual search bar (dates, people, words, removable chips), theme toggle button (System / Light / Dark), and three-dots overflow menu (Settings, Deleted, Health Check).
  3. **Global banners:** Stacked below the top bar when attention is needed (no speech model, model failed to load, transcription stopped with Restart action, core stopped with Retry connection, low disk space).
  4. **Main column:** People strip, Voices to name queue (newest first, clip play, name field, suggestions, Dismiss + Undo), and Recent recordings grouped by logical day with tinted day-part strips (Morning, Afternoon, Evening, Night).
  5. **Sliding reader layer (`--reader-width: 62%`):** Slides in from the right over the main column when a recording is opened (`#/rec/<id>` or `#/rec/<id>/<segment_id>:<start_s>`), showing header actions (rename, Copy transcript, Export, close), collapsible Apple on-device summary with status flags, audio timeline player, speaker chips with clips and Undo, and selectable transcript turns with all non-speech row markers.
  6. **Full-area pages:** Settings (`#/settings/<section>`), Deleted (`#/deleted`), Health Check (`#/health`), plus First-run Setup (shown automatically as a gated view while onboarding is incomplete).

## Settings sections (`UI-13`)

Every valid change saves immediately with inline feedback (`Saving`, `Saved`, or `Not saved: <reason>`). Sections:

1. **General:** App language (English / Spanish) and Appearance (System / Light / Dark).
2. **Day parts:** Configurable start times for Morning, Afternoon, Evening, and Night, live range preview, validation, and Reset to defaults (`04:00`, `12:00`, `17:00`, `22:00`).
3. **Transcription:** Model catalogue status (Parakeet Ultra Q8_0, Nemotron 3 Diarization Q8_0, pyannote segmentation 3.0, 3D-Speaker CAM++), install location (app folder or shared read-only `HF_HUB_CACHE`), user-triggered download sheet showing each model's licence notice (and CAM++ Apache text), progress bar, and Cancel. Nemotron 3 carries a "Recommended" mark, here and in first-run setup; while only the backup is installed its row says that the backup labels who spoke. A download follows a redirect only to the hosts the catalogue lists by name; for Hugging Face these are the `hf.co` hosts in its published list. No model picker.
4. **Audio:** Kept audio retention (`30`, `90`, `365` days, or `Forever`), free-space warning floor (`disk_free_floor_gb`), storage usage breakdown (with pre-1.0.0 kept audio shown separately), and confirmed removal of obsolete 0.2.10 MLX models.
5. **Speakers:** "Suggest names for voices I have named" toggle (off by default), speaker clustering threshold slider for the backup speaker model (`0.70` to `1.10`, default `0.80`) with Reset, People management (rename, delete with confirm, and while names are suggested how well each voice is known: new, growing or mature), and "Delete all saved voices" with confirm.
6. **Pendant:** Embedded pendant controls (standby switch, paired pendant details, Check pendant, Empty pendant, rename, pair/replace, and Other devices recognition panel).
7. **Files:** Export folder picker (`transcripts_dir`), watched folders list, and Days before Mac Trash (`deleted_retention_days`).
8. **Licences:** Reads bundled `shell/ui/third_party/licences/index.json` via `'self'` in `connect-src` and displays every shipped component's licence and full ONNX Runtime notices.

## Theme and native chrome

- `shell/ui/theme-bootstrap.js` runs before paint to prevent light/dark flash using cached preference and `prefers-color-scheme`.
- `shell/ui/theme.js` synchronizes `data-theme="dark"` on `<html>` across both the main window and compact panel and calls Tauri's `setTheme` and `setBackgroundColor` on the native window chrome.
- Kept audio (`<home>/kept/`) and speaker clips (`<home>/clips/`) reach `<audio>` elements exclusively through Tauri's runtime asset protocol (`shell/src-tauri/src/asset_scope.rs`), scoped to the active home directory with symlink checks and no HTTP listener.

## Colour tokens, contrast, and motion (`shell/ui/css/tokens.css`)

All colours are defined as CSS custom properties in `tokens.css` and verified by automated contrast tests (`css.test.mjs`) and browser sweeps: body text reaches at least `4.5:1` on every surface in both themes, focus rings reach at least `3:1`, `user-select: none` is forbidden across the entire front end, and `prefers-reduced-motion: reduce` zeros all transitions (`--motion-fast: 120ms`, `--motion-slide: 220ms`, `--easing: cubic-bezier(0.2, 0.7, 0.2, 1)`).

```css
:root {
  --bg: #F5F1E9;        --sidebar: #EDE7DC;    --surface: #FCFAF6;
  --line: #DDD5C6;      --ink: #211C17;        --muted: #5B5348;
  --accent: #8C5015;    --accent-fill: #A5611F; --on-accent: #FFFFFF;
  --ember: #C4863B;     --dusk: #44606C;       --ok: #4D6A37;
  --danger: #A2432C;    --danger-fill: #A2432C; --on-danger: #FFFFFF;
  --danger-tint: #F8E5DF;
  --warning: #845A0A;   --warning-tint: #F7EBCF;
  --focus: #8C5015;     --selection: #EAD3B6;  --shadow: #211C17;
}

:root[data-theme="dark"] {
  --bg: #1A1714;        --sidebar: #211D19;    --surface: #27221C;
  --line: #3A342D;      --ink: #EDE7DC;        --muted: #BDB4A6;
  --accent: #E3B076;    --accent-fill: #D08F42; --on-accent: #1A1714;
  --ember: #C4863B;     --dusk: #9DB8C4;       --ok: #A9C68E;
  --danger: #F0A08A;    --danger-fill: #E08A72; --on-danger: #1A1714;
  --danger-tint: #3B231C;
  --warning: #E6BE73;   --warning-tint: #342A17;
  --focus: #E3B076;     --selection: #5A4127;  --shadow: #000000;
}
```
