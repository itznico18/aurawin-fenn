# AuraWin for Fenn

A halo for windows that reacts to music
Idea and software by @Vernonn077 (Discord @vernonishim)
Plugin by @itznico18 (Discord @nicowookie.)

## Features

- Renders an audio-reactive liquid color infill with rounded bulges, thinner corner fills, fuller edge middles, album-cover colors, and stronger corner glowmist. Bass drives the bottom edge; the color briefly whitens on bass hits.
- Uses a Direct3D 11 compute shader, preferring a discrete AMD or NVIDIA adapter and otherwise using the available hardware adapter.
- Renders at native display resolution. GPU output is copied into the layered-window surface for Windows desktop composition.
- Supports halo mode, moving audio peaks, edge gaps, corner controls, and a frame-rate cap from 8 to 120 FPS (default 60).
- Reads system audio through Core Audio/WASAPI, including a 64-band FFT. Samples the current Windows media-session artwork for the track palette when artwork is available.
- Includes a CPU renderer fallback if Direct3D 11 cannot initialize.

### 1.13.7
- "While playing" now follows the real Windows media-session state (playing / paused / stopped), the same as the app. Sounds from games, notifications or videos without a media session no longer bring the light up. If Windows gives no media information, it falls back to recent music on the output.

### 1.13.6
- The light is put back on top when the taskbar raises itself over it.

### 1.13.5
- Defaults set to the tuned setup: One stretch, Audio response 1.35, Beat punch 1.25, Travelling bumps 1.15, Pull-back 1.00, 120 FPS (plus the earlier values). Applied once on update.
- More sparkles (over twice as many).

### 1.13.4
- Waves and bumps now move like the app: the audio is eased the same way (snaps up with the sound, eases back down), blurred into soft blobs, and read as one continuous curve around the edge instead of separate pop-in peaks.

### 1.13.3
- Defaults now match the app setup: Glow 1.43, Saturation 2.60, Thickness 3.50, Audio response 1.43, Beat punch 1.43, Flow speed 0.85, Travelling bumps 1.43, Roundness 0.80, Haze 0.30, Idle glow 0, One-stretch length 0.45 (applied once on update).
- New slider "Pull-back on quiet moments".
- One stretch now has the app's flat-topped, softly easing ends, so the bumps fade smoothly out along the trail instead of cutting off.

### 1.13.2
- The light now uses the same three layers as the Windows app (soft haze, glow, sharp line) with the same reach, brightness and reaction to the music, so it looks and feels like the app instead of a thin dim line.
- Sparkles are on by default (the PS3-style white dots from the app).

## New in 1.13.1

The notch tile is now a small one (icon over On/Off) so it fits beside other plugins; click it to open the settings page.

## New in 1.13.0

- **Halo style**: Full ring, or One stretch (a single travelling line of light with soft ends; length slider).
- **Sparkles** (tick box, works in both styles): many tiny, sharp white glints that twinkle and drift along the lit edge, like the PS3 XMB. They only appear where the light is lit.
- **Notch** (Fenn's pill): *Through the notch* keeps the light underneath Fenn's window so the pill simply covers it. *Around the notch* measures the pill from Fenn's own window (so the light is never in the measured picture) and wraps the light around it as it grows and shrinks. Needs the Direct3D 11 renderer; the CPU fallback ignores the notch and sparkles.
- Show: While playing / Always.

## What it uses

- It uses Python for the window and the generation of the halo and the window name is Python.
- Caution! If you scroll over 60 FPS, it might use more of your system resources so keep it at 60 recommended.

Thanks for using our plugin!
