# UX Reference

This is a flow reference, not a visual clone. Do not copy ACE Music or ACE Studio branding, assets, or code.

---

## 1. What ACE Music does well

Source: `https://acemusic.ai/create/` and its help center.

### Creation modes
- **Idea** — start with a text description, a hummed melody, a recording, a song reference, an image/video, or sheet music/MIDI.
- **Custom** — separate **Style** and **Lyrics** fields, plus optional reference audio.
- **Cover** — one authorized song as reference for a new version.
- **Mashup** — 2–3 song references (not supported by ACE-Step; later).
- **Edit** — select a region on the waveform and rewrite it.

### Core flow
1. Describe the song: genre, mood, subject, instruments.
2. Generate.
3. Two versions are created by default.
4. Listen in the result panel or Library.
5. Open a song to cover/edit/download.
6. Library keeps results without requiring a download.

### Details worth stealing (the flow, not the pixels)
- The prompt is the hero. Lyrics are optional at first.
- "Idea" vs "Custom" is a clear mental model: develop a fragment vs supply your own words/style.
- Advanced controls are tucked away: audio influence, style influence, cover strength, remix strength, key.
- Generation produces multiple versions; the user picks one.
- The Library is the home for results; a separate download step is not required to keep a song.
- Help copy is plain and task-oriented.
- Model picker shows the model and its cost. In our app, show the model and its **license** instead of credits.

### Copy hints
- "Describe your song — style, mood, subject, instruments."
- "Add lyrics (optional)."
- "Instrumental."
- "2 versions per run."
- "Cover strength."
- "Edit a section."
- "Your songs are saved in Library."

---

## 2. What ACE Studio does well

Source: `https://acestudio.ai/` and `https://docs.acestudio.ai/`.

### Vocal workflow
1. Open the Voice Library.
2. Drag a singer onto the canvas → creates a vocal clip.
3. Double-click the clip → piano roll.
4. Enter MIDI notes and lyrics.
5. Shape pitch, vibrato, and emotion per note.
6. Export the vocal or stems.

### Other patterns
- DAW-like canvas with tracks/clips.
- Multilingual voices with native-language strengths.
- Voice cloning from samples.
- Generative helpers: Layer Generator, Music Enhancer, Inspire Starter.
- Stem export.

### What to borrow
- A **Voice Library** with clear voice cards.
- A **piano roll** for MIDI + lyrics.
- Per-note pitch/vibrato controls.
- A clear separation between "generate a whole song" and "edit a vocal performance".

### What not to build in the music release
- A full DAW.
- A full mixer.
- A full MIDI editor with automation lanes.
- A clone of ACE Studio's proprietary workflow.

The Vocal Lab (Phase 4) is a lightweight sketchpad, not a DAW.

---

## 3. Screen map for OpenMusic Studio

### 3.1 Studio (`/`)
The creation screen.

Layout:
```
┌─────────────────────────────────────────────────────────────┐
│ Project: Demo ▾     Backend: ACE-Step ●     GPU: RTX 4090   │
├─────────────────────────────────────────────────────────────┤
│  [ Idea ]  [ Custom ]                                       │
│                                                             │
│  Describe your song                                         │
│  ┌───────────────────────────────────────────────────────┐  │
│  │ warm indie pop, acoustic guitar, hopeful vocals...    │  │
│  └───────────────────────────────────────────────────────┘  │
│                                                             │
│  [ ] Instrumental        Model: ACE-Step 1.5  [MIT] ▾       │
│                                                             │
│  ▸ Advanced  (duration, BPM, key, seed, variants)           │
│                                                             │
│  [ Generate ]                                               │
│                                                             │
│  ── Generation ──────────────────────────────────────────   │
│  queued → planning → diffusion → decoding                   │
│  ████████████░░░░░░  62%   cancel                           │
└─────────────────────────────────────────────────────────────┘
```

Custom mode adds:
```
Style:  ┌──────────────────────────────────────────────────┐
        │ dreamy synthwave, female vocal, 110 BPM          │
        └──────────────────────────────────────────────────┘
Lyrics: ┌──────────────────────────────────────────────────┐
        │ [Verse]                                          │
        │ ...                                              │
        └──────────────────────────────────────────────────┘
Reference audio: [ Choose file ] or [ From Library ]
```

### 3.2 Song workspace (`/songs/:id`)
```
┌─────────────────────────────────────────────────────────────┐
│ ← Library   Untitled Song ✎      ACE-Step 1.5 [MIT]   Export│
│ Seed 42 · 0:30 · 2 versions                                 │
├─────────────────────────────────────────────────────────────┤
│ [V1] [V2] [V3]  + New version                               │
│                                                             │
│ ~~~~~~~~~~~~ waveform ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~       │
│        ██████ selection ██████                              │
│                                                             │
│ [▶ Play]  [Repaint selection] [Extend] [Cover] [Variation]  │
├───────────────────────────┬─────────────────────────────────┤
│ Lyrics                    │ Generation history              │
│ [Verse]                   │ V3  succeeded  0:30  seed 42    │
│ ...                       │ V2  succeeded  0:30  seed 17    │
│                           │ V1  succeeded  0:30  seed 9     │
└───────────────────────────┴─────────────────────────────────┘
```

Rules:
- Switching a version updates the player, waveform, seed, model, and lyrics.
- Repaint requires a selection; show the selected time range.
- Extend is disabled with a tooltip if the backend/model does not support it.
- Export opens a small menu: WAV, MP3, FLAC, stems (Phase 3), sidecar JSON.

### 3.3 Library (`/library`)
- Song cards: color cover, title, duration, model badge, date, favorite.
- Filters: project, model, instrumental/vocal, date.
- Search by title/prompt.
- Actions: open, play, reveal in folder, delete.

### 3.4 Models (`/models`)
- Installed / Available tabs.
- Card: name, task, size, license badge, commercial status, restrictions, source.
- Tier B section collapsed with a warning.
- "View license" opens the archived text.
- Install/remove disabled until Phase 3.

### 3.5 Settings (`/settings`)
- Data directory + open folder.
- ACE-Step API URL + test connection.
- FFmpeg path + status.
- Commercial mode, annual revenue, MAU, country.
- Clear cache, delete all data.

### 3.6 Vocal Lab (`/vocal`, Phase 4)
- Voice Library sidebar.
- Piano roll center.
- Lyrics lane under the notes.
- Per-note inspector: pitch, vibrato, gain.
- Transport: play, loop, metronome.
- "Generate vocal" + "Export stem".
- Banner: "Experimental — not a full DAW."

---

## 4. Control inventory

| Control | Type | Default | Notes |
|---|---|---|---|
| Mode | segmented | Idea | Idea / Custom |
| Prompt | textarea | empty | Hero control; 512-char backend limit |
| Style | textarea | empty | Custom mode |
| Lyrics | textarea | empty | Section tags; 4096-char backend limit |
| Instrumental | switch | off | Sets `[Instrumental]` |
| Model | select | ACE-Step 1.5 | License badge |
| Duration | slider | 30 s | 10–600 s |
| BPM | number | auto | 30–300 |
| Key | text | auto | e.g. C Major |
| Seed | number | random | Fixed seed for reproducibility |
| Variants | stepper | 2 | 1–8 |
| Thinking | switch | on | LM enhancement; ignored for cover/repaint |
| Cover strength | slider | 1.0 | 0.0–1.0 |
| Repaint range | waveform selection | none | Required for repaint |

---

## 5. Microcopy

### Empty states
- Studio: "Describe a song to get started. Lyrics are optional."
- Library: "Your generated songs will appear here."
- Models: "No models installed. Start with ACE-Step 1.5 (MIT)."
- Song history: "No generations yet."

### Errors
- Backend down: "ACE-Step isn't running. Start it with `uv run acestep-api`, then retry."
- Model blocked: "This model is restricted to non-commercial use. Enable restricted models in Settings to use it."
- Missing FFmpeg: "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg."
- Repaint without selection: "Select a region on the waveform first."
- Extend unsupported: "This model doesn't support extend. Try the base model or a new generation."

### Progress stages
- `queued` → "Queued"
- `planning` → "Planning arrangement"
- `diffusion` → "Generating audio"
- `decoding` → "Decoding"
- `downloading` → "Downloading result"
- `done` → "Done"

Do not show a fake diffusion percentage. Estimate from elapsed time and label it as approximate if needed.

---

## 6. Design tokens

```css
--bg: #0A0B0D;
--surface: #121419;
--surface-2: #181B22;
--border: #232833;
--text: #E8EAF0;
--muted: #8A91A3;
--accent: #C8F560;        /* acid lime, primary actions */
--accent-2: #7C5CFF;      /* purple, selection/secondary */
--danger: #FF5C5C;
--warning: #FFB84D;
--success: #4ADE80;
```

Typography:
- UI: Inter (or system-ui).
- Metadata: JetBrains Mono.

Radii: 8px controls, 12px cards.
Spacing: 4/8/12/16/24/32.
Motion: 150–200 ms ease-out; no gratuitous animation.

---

## 7. Keyboard shortcuts

| Key | Action |
|---|---|
| Space | Play/pause |
| Ctrl+Enter | Generate |
| Esc | Cancel generation / close modal |
| Ctrl+K | Command palette (later) |
| 1–9 | Switch version tabs |

---

## 8. Accessibility

- All controls keyboard reachable.
- Focus ring visible on dark background.
- Waveform has an accessible summary (duration, selection range).
- Color is never the only signal for license status; include text labels.
- Errors are announced in a live region.
