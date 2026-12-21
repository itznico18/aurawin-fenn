# AuraWin for Fenn

A self-contained Fenn plugin using the included `fenn.py` SDK. The plugin process creates transparent, click-through overlay windows and does not launch a separate AuraWin executable.

## Features

- Renders an audio-reactive liquid color infill with rounded bulges, thinner corner fills, fuller edge middles, album-cover colors, and stronger corner glowmist. Bass drives the bottom edge; the color briefly whitens on bass hits.
- Uses a Direct3D 11 compute shader, preferring a discrete AMD or NVIDIA adapter and otherwise using the available hardware adapter.
- Renders at native display resolution. GPU output is copied into the layered-window surface for Windows desktop composition.
- Supports one-stretch mode, moving audio peaks, edge gaps, corner controls, and a frame-rate cap from 8 to 120 FPS (default 60).
- Reads system audio through Core Audio/WASAPI, including a 64-band FFT. Samples the current Windows media-session artwork for the track palette when artwork is available.
- Includes a CPU renderer fallback if Direct3D 11 cannot initialize.

The Direct3D 11 renderer is implemented in `aurawin_d3d11.cpp` and built as a versioned DLL. Python dependencies are not required beyond the Fenn SDK.

## Install

Copy this folder to `%APPDATA%\Fenn\plugins\AuraWin-Fenn`, then enable the plugin in Fenn.
