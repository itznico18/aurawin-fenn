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

## What it uses

- It uses Python for the window and the generation of the halo and the window name is Python.
- Caution! If you scroll over 60 FPS, it might use more of your system resources so keep it at 60 recommended.

Thanks for using our plugin!
