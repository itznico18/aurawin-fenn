"""AuraWin for Fenn: an in-process, no-dependency desktop edge halo."""
import ctypes
import ctypes.wintypes
import colorsys
import hashlib
import json
import math
import os
import re
import struct
import threading
import time
import uuid
import fenn

app = fenn.Plugin()


DEFAULTS = {
    "enabled": True, "color_mode": "Track palette", "color": "#00E5FF",
    "saturation": 2.6, "glow": 1.43, "reactivity": 1.35,
    "bass": 0.8, "vocals": 0.6, "thickness": 3.5, "idle": 0.0,
    "beat_punch": 1.25, "speed": 0.85, "roundness": 0.8,
    "haze": 0.3, "bumps": 1.15, "halo_mode": "One stretch",
    "sparkles": True, "notch_mode": "Around the notch",
    "length": 0.45, "pullback": 1.0, "display_mode": "While playing",
    "performance": "Smooth", "fps": 120, "renderer_version": 6,
    "corner_radius": 0, "edge_inset": 0, "disabled_displays": [],
}
state = dict(DEFAULTS)
saved = app.load("settings", {})
settings_migrated = not isinstance(saved, dict) or int(saved.get("renderer_version", 0) or 0) < 6
if isinstance(saved, dict):
    state.update({k: v for k, v in saved.items() if k in state})
if settings_migrated:
    # Move old CPU-renderer defaults to the new hardware renderer profile.
    state["performance"] = "Smooth"
    state["fps"] = 120
    state["renderer_version"] = 6
    for _k in ("saturation", "glow", "reactivity", "thickness", "idle", "beat_punch", "speed", "roundness",
               "haze", "bumps", "length", "pullback", "sparkles", "halo_mode", "notch_mode", "display_mode", "edge_inset", "corner_radius"):
        state[_k] = DEFAULTS[_k]
if state["halo_mode"] not in ("Full ring", "One stretch"):
    state["halo_mode"] = "Full ring"  # older versions saved "Ring"
if state["notch_mode"] not in ("Through the notch", "Around the notch"):
    state["notch_mode"] = "Around the notch"
try:
    state["fps"] = min(120.0, max(8.0, float(state["fps"])))
except (TypeError, ValueError):
    state["fps"] = 60

track = {"title": "Nothing playing", "app": "AuraWin · ambient halo", "playing": False}
page_open = False
active_sliders = set()
last_slider_page = 0.0
media_artwork_capture = None
media_artwork_track = ""
SLIDER_IDS = {"glow", "saturation", "thickness", "reactivity", "beat_punch", "speed",
              "bumps", "roundness", "haze", "idle", "length", "pullback", "edge_inset",
              "corner_radius", "fps"}
started = time.monotonic()
palette = ["#00E5FF", "#7C5CFF", "#FF4FA3", "#FFB347"]
album_palette = None
album_palette_title = ""
RAINBOW_PALETTE = ["#%02X%02X%02X" % tuple(int(c * 255) for c in colorsys.hsv_to_rgb(i / 7.0, 1.0, 0.5)) for i in range(7)]
audio_level = 0.0
last_music_activity = time.monotonic()
media_status = None  # Windows media session state: 4 = playing, 5 = paused, 3 = stopped, 0 = no session, None = unknown
media_status_time = 0.0


audio_meter = None
audio_spectrum_capture = None
active_audio_device_id = None
last_audio_device_check = 0.0
audio_spectrum = [0.0] * 64
smoothed_spectrum = [0.0] * 64
halo_raw = [0.0] * 64
halo_spectrum = [0.0] * 64
visual = {"body": 0.0, "presence": 0.0, "slow_bass": 0.0, "flash": 0.0,
          "beat": 0.0, "flow": 0.0, "flow_v": 0.02, "spin_phase": 0.0, "spin_boost": 0.0, "retract": 0.0, "last": time.monotonic()}
visual["had_audio"] = False

try:
    retract_api = ctypes.WinDLL(os.path.join(os.path.dirname(__file__), "halo_retract.dll"))
    retract_api.AuraApplyRetraction.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint,
                                                ctypes.c_float, ctypes.c_float]
    retract_api.AuraApplyRetraction.restype = None
except OSError as exc:
    retract_api = None
    app.log("Halo edge fade unavailable: " + str(exc), "warn")


def apply_halo_retraction(overlay):
    amount = visual["retract"]
    if amount <= 0.0 or retract_api is None:
        return int(255 * (1.0 - amount)) if retract_api is None else 255
    retract_api.AuraApplyRetraction(overlay.bits, overlay.width, overlay.height,
                                    amount, state["edge_inset"] * overlay.scale)
    return 255
last_scan = 0.0
overlay_error_reported = False
audio_error_reported = False
spectrum_error_reported = False
album_art_error_reported = False


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.wintypes.DWORD), ("cntUsage", ctypes.wintypes.DWORD),
        ("th32ProcessID", ctypes.wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.wintypes.DWORD), ("cntThreads", ctypes.wintypes.DWORD),
        ("th32ParentProcessID", ctypes.wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260),
    ]


def process_names():
    if os.name != "nt":
        return set()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
    handle = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if handle == invalid:
        return set()
    names = set()
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(handle, ctypes.byref(entry))
        while ok:
            names.add(entry.szExeFile.casefold())
            ok = kernel32.Process32NextW(handle, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(handle)
    return names


def send(obj):
    kind = obj.get("type")
    if kind == "tile":
        app.tile(obj["view"])
    elif kind == "page":
        app.page(obj["view"], obj.get("actions"))
    elif kind == "badge":
        badge = obj.get("badge")
        if badge is None:
            app.clear_badge()
        elif badge.get("kind") == "glyph":
            app.badge_glyph(badge["icon"])
        elif badge.get("kind") == "pulse":
            app.badge_pulse()
        elif badge.get("kind") == "ring":
            app.badge_ring(badge["progress"], badge.get("label", ""))
    elif kind == "open_page":
        app.open_page()


def persist():
    app.save("settings", state)


if settings_migrated:
    persist()


def clean_title(raw):
    # Browser titles commonly end in " - YouTube - Google Chrome".
    raw = re.sub(r"\s*[-|–—]\s*(Google Chrome|Microsoft Edge|Mozilla Firefox|Brave|Opera|Vivaldi)$", "", raw, flags=re.I)
    raw = re.sub(r"\s*[-|–—]\s*(YouTube Music|YouTube|Spotify|SoundCloud|Apple Music|Tidal|Deezer|Amazon Music|Pandora)$", "", raw, flags=re.I)
    raw = re.sub(r"\s*[-|–—]\s*(Google Chrome|Microsoft Edge|Mozilla Firefox|Brave|Opera|Vivaldi)$", "", raw, flags=re.I)
    return raw.strip(" -|–—")


def scan_windows():
    """Best-effort metadata fallback for browser/player window titles (no packages)."""
    global track, palette
    if os.name != "nt":
        return
    titles = []
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user32 = ctypes.windll.user32
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.wintypes.LPWSTR, ctypes.c_int]
    user32.EnumWindows.argtypes = [callback_type, ctypes.c_void_p]
    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n:
            buf = ctypes.create_unicode_buffer(min(n + 1, 1024))
            user32.GetWindowTextW(hwnd, buf, len(buf))
            title = buf.value.strip()
            if title and title.lower() not in ("program manager", "settings"):
                titles.append(title)
        return True
    try:
        user32.EnumWindows(callback_type(visit), 0)
    except Exception:
        return
    sites = ("youtube music", "youtube", "spotify", "soundcloud", "apple music", "tidal", "deezer", "amazon music", "pandora", "bandcamp", "qobuz", "mixcloud", "audiomack")
    apps = ("spotify", "vlc", "foobar", "musicbee", "itunes", "media player", "youtube music", "youtube", "soundcloud", "tidal", "deezer", "winamp", "aimp", "amazon music", "apple music", "mixcloud", "audiomack")
    candidate = next((t for t in titles if any(x in t.lower() for x in sites)), None)
    if candidate is None:
        candidate = next((t for t in titles if any(x in t.lower() for x in apps)), None)
    source_label = "Now playing · window title"
    player_name = "Media player"
    player_names = ("YouTube Music", "YouTube", "Spotify", "SoundCloud", "Apple Music", "Tidal", "Deezer", "Amazon Music", "Pandora", "Bandcamp", "Qobuz", "Mixcloud", "Audiomack")
    if candidate:
        lowered = candidate.casefold()
        player_name = next((name for name in player_names if name.casefold() in lowered), "Media player")
    if candidate is None:
        process_sources = {
            "spotify.exe": "Spotify desktop", "spotifylauncher.exe": "Spotify desktop",
            "vlc.exe": "VLC", "musicbee.exe": "MusicBee", "aimp.exe": "AIMP",
            "foobar2000.exe": "foobar2000", "itunes.exe": "Apple Music / iTunes",
            "soundcloud.exe": "SoundCloud", "ytmd.exe": "YouTube Music",
        }
        matches = process_sources.keys() & process_names()
        if matches:
            candidate = process_sources[next(iter(matches))]
            player_name = candidate
            source_label = "Player process detected"
    if candidate:
        title = clean_title(candidate)
        if title:
            track = {"title": title[:90], "app": player_name + " · " + source_label, "playing": True}
            if album_palette:
                palette = album_palette
            else:
                palette = palette_from_text(title + "|" + player_name)
            return
    track = {"title": "Nothing playing", "app": "AuraWin · ambient halo", "playing": False}


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]


def guid(value):
    return GUID.from_buffer_copy(uuid.UUID(value).bytes_le)


class SystemAudioMeter:
    """Reads Windows' default output peak meter through Core Audio COM."""
    CLSID_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
    IID_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
    IID_METER = "C02216F6-8C67-4B5B-9D00-D008E73E0064"

    def __init__(self):
        self.ptr = ctypes.c_void_p()
        self.ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        self.ole32.CoInitialize(None)
        enum = ctypes.c_void_p()
        self._create(self.CLSID_ENUMERATOR, self.IID_ENUMERATOR, ctypes.byref(enum))
        device = ctypes.c_void_p()
        self._method(enum, 4, ctypes.c_long, [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)])(enum, 0, 1, ctypes.byref(device))
        self._method(device, 3, ctypes.c_long, [ctypes.POINTER(GUID), ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)])(
            device, ctypes.byref(guid(self.IID_METER)), 23, None, ctypes.byref(self.ptr))
        self._release(device)
        self._release(enum)

    def _create(self, clsid, iid, output):
        f = self.ole32.CoCreateInstance
        f.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        f.restype = ctypes.c_long
        hr = f(ctypes.byref(guid(clsid)), None, 1, ctypes.byref(guid(iid)), output)
        if hr < 0:
            raise OSError("Core Audio device enumerator is unavailable (HRESULT %08X)" % (hr & 0xFFFFFFFF))

    @staticmethod
    def _method(ptr, index, restype, args):
        table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *args)(table[index])

    @classmethod
    def _release(cls, ptr):
        if ptr:
            cls._method(ptr, 2, ctypes.c_ulong, [])(ptr)

    def read(self):
        if not self.ptr:
            return 0.0
        peak = ctypes.c_float()
        hr = self._method(self.ptr, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_float)])(self.ptr, ctypes.byref(peak))
        return max(0.0, min(1.0, float(peak.value))) if hr >= 0 else 0.0

    def close(self):
        if self.ptr:
            self._release(self.ptr)
            self.ptr = ctypes.c_void_p()
        self.ole32.CoUninitialize()


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [("wFormatTag", ctypes.c_ushort), ("nChannels", ctypes.c_ushort),
                ("nSamplesPerSec", ctypes.wintypes.DWORD), ("nAvgBytesPerSec", ctypes.wintypes.DWORD),
                ("nBlockAlign", ctypes.c_ushort), ("wBitsPerSample", ctypes.c_ushort),
                ("cbSize", ctypes.c_ushort)]


class LoopbackSpectrumCapture:
    """WASAPI loopback + 64-band FFT, matching AuraWin's audio visualizer input."""
    CLSID_ENUMERATOR = SystemAudioMeter.CLSID_ENUMERATOR
    IID_ENUMERATOR = SystemAudioMeter.IID_ENUMERATOR
    IID_AUDIO_CLIENT = "1CB9AD4C-DBFA-4c32-B178-C2F568A703B2"
    IID_CAPTURE_CLIENT = "C8ADBD64-E71E-48A0-A4DE-185C395CD317"
    FFT_SIZE = 2048

    def __init__(self):
        self.running = False
        self.thread = None
        self.spectrum = [0.0] * 64
        self.error = None
        self.sample_rate = 44100
        self._ring = [0.0] * self.FFT_SIZE
        self._hann = [0.5 - 0.5 * math.cos(2.0 * math.pi * i / (self.FFT_SIZE - 1)) for i in range(self.FFT_SIZE)]
        self._fft_pos = 0
        self._new_samples = 0
        self._band_peak = [0.0] * 64
        self.bass_peak = 0.0

    def start(self):
        if os.name != "nt":
            return
        self.running = True
        self.thread = threading.Thread(target=self._capture, name="AuraWin WASAPI loopback", daemon=True)
        self.thread.start()

    def close(self):
        self.running = False
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.5)

    def _capture(self):
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        coinit_hr = ole32.CoInitializeEx(None, 0)
        if coinit_hr < 0:
            self.error = "COM initialization failed (HRESULT %08X)" % (coinit_hr & 0xFFFFFFFF)
            return
        enumerator = device = client = capture = None
        try:
            enum_out = ctypes.c_void_p()
            self._create_instance(ole32, self.CLSID_ENUMERATOR, self.IID_ENUMERATOR, ctypes.byref(enum_out))
            enumerator = enum_out
            device = ctypes.c_void_p()
            endpoint_hr = SystemAudioMeter._method(enumerator, 4, ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)])(enumerator, 0, 1, ctypes.byref(device))
            if endpoint_hr < 0:
                raise OSError("No default output device (HRESULT %08X)" % (endpoint_hr & 0xFFFFFFFF))
            client = ctypes.c_void_p()
            activate = SystemAudioMeter._method(device, 3, ctypes.c_long,
                [ctypes.POINTER(GUID), ctypes.c_ulong, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)])
            hr = activate(device, ctypes.byref(guid(self.IID_AUDIO_CLIENT)), 23, None, ctypes.byref(client))
            if hr < 0:
                raise OSError("Default audio endpoint did not provide an audio client (HRESULT %08X)" % (hr & 0xFFFFFFFF))
            fmt_ptr = ctypes.c_void_p()
            fmt_hr = SystemAudioMeter._method(client, 8, ctypes.c_long,
                [ctypes.POINTER(ctypes.c_void_p)])(client, ctypes.byref(fmt_ptr))
            if fmt_hr < 0 or not fmt_ptr.value:
                raise OSError("WASAPI could not read the output format (HRESULT %08X)" % (fmt_hr & 0xFFFFFFFF))
            fmt = WAVEFORMATEX.from_address(fmt_ptr.value)
            self.sample_rate = int(fmt.nSamplesPerSec)
            block_align, channels, bits = int(fmt.nBlockAlign), int(fmt.nChannels), int(fmt.wBitsPerSample)
            tag = int(fmt.wFormatTag)
            if tag == 0xFFFE:
                ext = ctypes.string_at(fmt_ptr.value, max(40, ctypes.sizeof(WAVEFORMATEX) + fmt.cbSize))
                tag = struct.unpack_from("<I", ext, 24)[0]
            if tag not in (1, 3) or bits not in (16, 24, 32):
                raise OSError("Unsupported WASAPI loopback format: tag %d, %d bits" % (tag, bits))
            init_hr = SystemAudioMeter._method(client, 3, ctypes.c_long,
                [ctypes.c_int, ctypes.wintypes.DWORD, ctypes.c_longlong, ctypes.c_longlong,
                 ctypes.c_void_p, ctypes.c_void_p])(
                     client, 0, 0x00020000, 10_000_000, 0, fmt_ptr, None)
            ole32.CoTaskMemFree(fmt_ptr)
            fmt_ptr = ctypes.c_void_p()
            if init_hr < 0:
                raise OSError("WASAPI loopback initialization failed (HRESULT %08X)" % (init_hr & 0xFFFFFFFF))
            capture = ctypes.c_void_p()
            service_hr = SystemAudioMeter._method(client, 14, ctypes.c_long,
                [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)])(
                    client, ctypes.byref(guid(self.IID_CAPTURE_CLIENT)), ctypes.byref(capture))
            if service_hr < 0:
                raise OSError("WASAPI capture client unavailable (HRESULT %08X)" % (service_hr & 0xFFFFFFFF))
            SystemAudioMeter._method(client, 10, ctypes.c_long, [])(client)
            bytes_per_sample = bits // 8
            while self.running:
                packet_frames = SystemAudioMeter._method(capture, 5, ctypes.c_long,
                    [ctypes.POINTER(ctypes.wintypes.UINT)])
                count = ctypes.wintypes.UINT()
                if packet_frames(capture, ctypes.byref(count)) < 0 or count.value == 0:
                    time.sleep(0.003)
                    continue
                while count.value and self.running:
                    data_ptr = ctypes.c_void_p()
                    frames = ctypes.wintypes.UINT()
                    flags = ctypes.wintypes.DWORD()
                    dev_pos, qpc_pos = ctypes.c_ulonglong(), ctypes.c_ulonglong()
                    get_buffer = SystemAudioMeter._method(capture, 3, ctypes.c_long,
                        [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.wintypes.UINT),
                         ctypes.POINTER(ctypes.wintypes.DWORD), ctypes.POINTER(ctypes.c_ulonglong),
                         ctypes.POINTER(ctypes.c_ulonglong)])
                    hr = get_buffer(capture, ctypes.byref(data_ptr), ctypes.byref(frames), ctypes.byref(flags),
                                    ctypes.byref(dev_pos), ctypes.byref(qpc_pos))
                    if hr < 0:
                        break
                    if flags.value & 0x2:
                        for _ in range(frames.value):
                            self._push_sample(0.0)
                    elif data_ptr and block_align:
                        packet = ctypes.string_at(data_ptr, frames.value * block_align)
                        for frame in range(frames.value):
                            offset = frame * block_align
                            mono = 0.0
                            for channel in range(channels):
                                sample_offset = offset + channel * bytes_per_sample
                                if tag == 3 and bits == 32:
                                    value = struct.unpack_from("<f", packet, sample_offset)[0]
                                elif bits == 16:
                                    value = struct.unpack_from("<h", packet, sample_offset)[0] / 32768.0
                                elif bits == 24:
                                    chunk = packet[sample_offset:sample_offset + 3]
                                    raw = int.from_bytes(chunk + (b"\xff" if chunk[2] & 0x80 else b"\x00"), "little", signed=True)
                                    value = raw / 8388608.0
                                else:
                                    value = struct.unpack_from("<i", packet, sample_offset)[0] / 2147483648.0
                                mono += value
                            self._push_sample(mono / max(1, channels))
                    SystemAudioMeter._method(capture, 4, ctypes.c_long,
                        [ctypes.wintypes.UINT])(capture, frames.value)
                    packet_frames(capture, ctypes.byref(count))
        except Exception as exc:
            self.error = str(exc)
        finally:
            if capture:
                try:
                    SystemAudioMeter._method(capture, 2, ctypes.c_ulong, [])(capture)
                except Exception:
                    pass
            if client:
                try:
                    SystemAudioMeter._method(client, 11, ctypes.c_long, [])(client)
                    SystemAudioMeter._method(client, 2, ctypes.c_ulong, [])(client)
                except Exception:
                    pass
            if device:
                SystemAudioMeter._release(device)
            if enumerator:
                SystemAudioMeter._release(enumerator)
            ole32.CoUninitialize()

    @staticmethod
    def _create_instance(ole32, clsid, iid, output):
        fn = ole32.CoCreateInstance
        fn.argtypes = [ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_ulong,
                       ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        fn.restype = ctypes.c_long
        hr = fn(ctypes.byref(guid(clsid)), None, 1, ctypes.byref(guid(iid)), output)
        if hr < 0:
            raise OSError("Core Audio device enumerator unavailable (HRESULT %08X)" % (hr & 0xFFFFFFFF))

    def _push_sample(self, value):
        self._ring[self._fft_pos] = value
        self._fft_pos = (self._fft_pos + 1) % self.FFT_SIZE
        self._new_samples += 1
        if self._new_samples >= 1024:
            self._new_samples = 0
            self._compute_spectrum()

    def _compute_spectrum(self):
        size = self.FFT_SIZE
        values = [complex(self._ring[(self._fft_pos + i) % size] * self._hann[i], 0.0) for i in range(size)]
        j = 0
        for i in range(1, size):
            bit = size >> 1
            while j & bit:
                j ^= bit
                bit >>= 1
            j ^= bit
            if i < j:
                values[i], values[j] = values[j], values[i]
        length = 2
        while length <= size:
            angle = -2.0 * math.pi / length
            root = complex(math.cos(angle), math.sin(angle))
            half = length >> 1
            for start in range(0, size, length):
                factor = 1.0 + 0.0j
                for offset in range(half):
                    even = values[start + offset]
                    odd = values[start + offset + half] * factor
                    values[start + offset] = even + odd
                    values[start + offset + half] = even - odd
                    factor *= root
            length <<= 1
        bin_hz = self.sample_rate / size
        f_min, f_max = 40.0, min(16000.0, self.sample_rate / 2.0 - 1.0)
        bands = [0.0] * 64
        for band in range(64):
            f0 = f_min * (f_max / f_min) ** (band / 64.0)
            f1 = f_min * (f_max / f_min) ** ((band + 1) / 64.0)
            k0 = max(1, int(math.floor(f0 / bin_hz)))
            k1 = min(size // 2 - 1, max(k0 + 1, int(math.ceil(f1 / bin_hz))))
            magnitude = max((abs(values[k]) for k in range(k0, k1 + 1)), default=0.0) * (4.0 / size)
            magnitude *= (1.0 + (f0 + f1) * 0.5 / 1500.0) ** 0.6
            self._band_peak[band] = max(magnitude, self._band_peak[band] * 0.99)
            normalized = min(1.0, magnitude / max(self._band_peak[band], 1e-5))
            # Retain per-band shape, but scale by the actual signal magnitude
            # so sustained notes do not pin every band at full response.
            # Midrange notes tend to carry less raw energy than bass, so use
            # a more sensitive floor for the speech/music body bands.
            sensitivity = 0.27 if 12 <= band < 44 else 0.36
            bands[band] = normalized ** 1.3 * min(1.0, magnitude / sensitivity)
        self.bass_peak = max(self.bass_peak, max(bands[:12]))
        self.spectrum = bands


def get_default_output_device_id():
    """Return the stable Core Audio ID of the current multimedia render endpoint."""
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None

    # RPC_E_CHANGED_MODE means this thread already has a COM apartment;
    # COM calls are still valid there, but we must not uninitialize it.
    hr_init = ole32.CoInitializeEx(None, 0)
    changed_mode = (hr_init & 0xFFFFFFFF) == 0x80010106
    if hr_init < 0 and not changed_mode:
        return None

    enumerator = None
    device = None
    id_ptr = ctypes.c_void_p()
    try:
        enum_out = ctypes.c_void_p()
        LoopbackSpectrumCapture._create_instance(
            ole32,
            SystemAudioMeter.CLSID_ENUMERATOR,
            SystemAudioMeter.IID_ENUMERATOR,
            ctypes.byref(enum_out),
        )
        enumerator = enum_out

        device_out = ctypes.c_void_p()
        get_default = SystemAudioMeter._method(
            enumerator, 4, ctypes.c_long,
            [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
        )
        hr = get_default(enumerator, 0, 1, ctypes.byref(device_out))
        if hr < 0 or not device_out.value:
            return None
        device = device_out

        get_id = SystemAudioMeter._method(
            device, 5, ctypes.c_long,
            [ctypes.POINTER(ctypes.c_void_p)],
        )
        hr = get_id(device, ctypes.byref(id_ptr))
        if hr < 0 or not id_ptr.value:
            return None
        return ctypes.wstring_at(id_ptr.value)
    except Exception:
        return None
    finally:
        if id_ptr.value:
            ole32.CoTaskMemFree(id_ptr)
        if device:
            SystemAudioMeter._release(device)
        if enumerator:
            SystemAudioMeter._release(enumerator)
        if hr_init >= 0:
            ole32.CoUninitialize()


def restart_audio_devices():
    """Recreate both Core Audio readers so they bind to the new default endpoint."""
    global audio_meter, audio_spectrum_capture
    global audio_level, audio_spectrum, smoothed_spectrum
    global audio_error_reported, spectrum_error_reported

    old_capture = audio_spectrum_capture
    audio_spectrum_capture = None
    if old_capture is not None:
        old_capture.close()

    old_meter = audio_meter
    audio_meter = None
    if old_meter is not None:
        try:
            old_meter.close()
        except Exception as exc:
            app.log("Old audio meter cleanup failed: " + str(exc), "warn")

    audio_level = 0.0
    audio_spectrum = [0.0] * 64
    smoothed_spectrum = [0.0] * 64

    try:
        audio_meter = SystemAudioMeter()
        audio_error_reported = False
    except Exception as exc:
        app.log("Audio meter restart failed: " + str(exc), "warn")

    try:
        audio_spectrum_capture = LoopbackSpectrumCapture()
        audio_spectrum_capture.start()
        spectrum_error_reported = False
    except Exception as exc:
        audio_spectrum_capture = None
        app.log("WASAPI restart failed: " + str(exc), "warn")


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.wintypes.DWORD), ("rcMonitor", RECT),
                ("rcWork", RECT), ("dwFlags", ctypes.wintypes.DWORD),
                ("szDevice", ctypes.c_wchar * 32)]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.wintypes.DWORD), ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long), ("biPlanes", ctypes.c_ushort),
                ("biBitCount", ctypes.c_ushort), ("biCompression", ctypes.wintypes.DWORD),
                ("biSizeImage", ctypes.wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", ctypes.wintypes.DWORD),
                ("biClrImportant", ctypes.wintypes.DWORD)]


class RGBQUAD(ctypes.Structure):
    _fields_ = [("rgbBlue", ctypes.c_ubyte), ("rgbGreen", ctypes.c_ubyte),
                ("rgbRed", ctypes.c_ubyte), ("rgbReserved", ctypes.c_ubyte)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", RGBQUAD * 1)]


class GDIPLUSSTARTUPINPUT(ctypes.Structure):
    _fields_ = [("GdiplusVersion", ctypes.wintypes.UINT), ("DebugEventCallback", ctypes.c_void_p),
                ("SuppressBackgroundThread", ctypes.wintypes.BOOL),
                ("SuppressExternalCodecs", ctypes.wintypes.BOOL)]


_gdiplus = None
_gdiplus_token = ctypes.c_size_t()
_PIXELFORMAT_32BPP_PARGB = 0x000E200B
_PIXELFORMAT_32BPP_ARGB = 0x0026200A


class GPRECT(ctypes.Structure):
    _fields_ = [("X", ctypes.c_int), ("Y", ctypes.c_int),
                ("Width", ctypes.c_int), ("Height", ctypes.c_int)]


class GDIPLUSBITMAPDATA(ctypes.Structure):
    _fields_ = [("Width", ctypes.wintypes.UINT), ("Height", ctypes.wintypes.UINT),
                ("Stride", ctypes.c_int), ("PixelFormat", ctypes.wintypes.UINT),
                ("Scan0", ctypes.c_void_p), ("Reserved", ctypes.c_size_t)]


def gdiplus_api():
    global _gdiplus
    if _gdiplus is not None:
        return _gdiplus
    lib = ctypes.WinDLL("gdiplus", use_last_error=True)
    lib.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(GDIPLUSSTARTUPINPUT), ctypes.c_void_p]
    lib.GdiplusStartup.restype = ctypes.c_int
    startup = GDIPLUSSTARTUPINPUT(1, None, False, False)
    status = lib.GdiplusStartup(ctypes.byref(_gdiplus_token), ctypes.byref(startup), None)
    if status != 0:
        raise OSError("GDI+ startup failed (status %d)" % status)
    lib.GdipCreateBitmapFromScan0.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.GdipCreateBitmapFromScan0.restype = ctypes.c_int
    lib.GdipGetImageGraphicsContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.GdipGetImageGraphicsContext.restype = ctypes.c_int
    lib.GdipSetInterpolationMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.GdipSetInterpolationMode.restype = ctypes.c_int
    lib.GdipSetCompositingMode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.GdipSetCompositingMode.restype = ctypes.c_int
    lib.GdipCreateBitmapFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.GdipCreateBitmapFromStream.restype = ctypes.c_int
    lib.GdipGetImageWidth.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.UINT)]
    lib.GdipGetImageWidth.restype = ctypes.c_int
    lib.GdipGetImageHeight.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.UINT)]
    lib.GdipGetImageHeight.restype = ctypes.c_int
    lib.GdipBitmapLockBits.argtypes = [ctypes.c_void_p, ctypes.POINTER(GPRECT), ctypes.wintypes.UINT,
                                       ctypes.wintypes.UINT, ctypes.POINTER(GDIPLUSBITMAPDATA)]
    lib.GdipBitmapLockBits.restype = ctypes.c_int
    lib.GdipBitmapUnlockBits.argtypes = [ctypes.c_void_p, ctypes.POINTER(GDIPLUSBITMAPDATA)]
    lib.GdipBitmapUnlockBits.restype = ctypes.c_int
    lib.GdipDrawImageRectRectI.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    lib.GdipDrawImageRectRectI.restype = ctypes.c_int
    lib.GdipDeleteGraphics.argtypes = [ctypes.c_void_p]
    lib.GdipDeleteGraphics.restype = ctypes.c_int
    lib.GdipDisposeImage.argtypes = [ctypes.c_void_p]
    lib.GdipDisposeImage.restype = ctypes.c_int
    _gdiplus = lib
    return lib


_winrt = None


def _com_call(ptr, index, restype, argtypes, *args):
    table = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    method = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(table[index])
    return method(ptr, *args)


def _com_release(ptr):
    if ptr:
        _com_call(ptr, 2, ctypes.c_ulong, [])


def _winrt_string(value):
    handle = ctypes.c_void_p()
    hr = _winrt.WindowsCreateString(value, len(value), ctypes.byref(handle))
    if hr < 0:
        raise OSError("WindowsCreateString failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
    return handle


def _hstring_text(handle):
    if not handle:
        return ""
    length = ctypes.wintypes.UINT()
    ptr = _winrt.WindowsGetStringRawBuffer(handle, ctypes.byref(length))
    result = ctypes.wstring_at(ptr, length.value) if ptr and length.value else ""
    _winrt.WindowsDeleteString(handle)
    return result


def _await_winrt(operation, timeout=4.0):
    info = ctypes.c_void_p()
    info_iid = guid("00000036-0000-0000-C000-000000000046")
    hr = _com_call(operation, 0, ctypes.c_long,
                   [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                   ctypes.byref(info_iid), ctypes.byref(info))
    if hr < 0:
        raise OSError("WinRT async status query failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
    try:
        deadline = time.monotonic() + timeout
        status = ctypes.wintypes.UINT()
        while time.monotonic() < deadline:
            hr = _com_call(info, 7, ctypes.c_long, [ctypes.POINTER(ctypes.wintypes.UINT)], ctypes.byref(status))
            if hr < 0:
                raise OSError("WinRT async status read failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
            if status.value == 1:
                result = ctypes.c_void_p()
                hr = _com_call(operation, 8, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(result))
                if hr < 0:
                    raise OSError("WinRT async result failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
                return result
            if status.value in (2, 3):
                raise OSError("WinRT media request did not complete (status %d)" % status.value)
            time.sleep(0.025)
        raise TimeoutError("Windows media session request timed out")
    finally:
        _com_release(info)


def _get_hstring_property(obj, slot):
    value = ctypes.c_void_p()
    hr = _com_call(obj, slot, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(value))
    if hr < 0:
        return ""
    return _hstring_text(value)


def _extract_art_palette(stream):
    gdip = gdiplus_api()
    image = ctypes.c_void_p()
    status = gdip.GdipCreateBitmapFromStream(stream, ctypes.byref(image))
    if status != 0:
        raise OSError("Album thumbnail decode failed (GDI+ %d)" % status)
    locked = False
    data = GDIPLUSBITMAPDATA()
    try:
        width, height = ctypes.wintypes.UINT(), ctypes.wintypes.UINT()
        if gdip.GdipGetImageWidth(image, ctypes.byref(width)) != 0 or gdip.GdipGetImageHeight(image, ctypes.byref(height)) != 0:
            raise OSError("Album thumbnail dimensions unavailable")
        if not width.value or not height.value or width.value * height.value > 16000000:
            raise ValueError("Album thumbnail dimensions are invalid")
        rect = GPRECT(0, 0, width.value, height.value)
        status = gdip.GdipBitmapLockBits(image, ctypes.byref(rect), 1, _PIXELFORMAT_32BPP_ARGB, ctypes.byref(data))
        if status != 0:
            raise OSError("Album thumbnail pixel read failed (GDI+ %d)" % status)
        locked = True
        samples = []
        for y in range(48):
            source_y = min(height.value - 1, int((y + 0.5) * height.value / 48))
            row_address = int(data.Scan0) + source_y * data.Stride
            row = ctypes.string_at(row_address, width.value * 4)
            for x in range(48):
                source_x = min(width.value - 1, int((x + 0.5) * width.value / 48))
                offset = source_x * 4
                b, g, r, a = row[offset:offset + 4]
                if a < 128:
                    continue
                hi, lo = max(r, g, b), min(r, g, b)
                brightness = (r + g + b) / 3.0
                saturation = (hi - lo) / hi if hi else 0.0
                if brightness < 12 or brightness > 248 or (saturation < 0.08 and (brightness < 40 or brightness > 210)):
                    continue
                samples.append((r, g, b))
        if len(samples) < 4:
            samples = [(128, 128, 128)] * 4
        count = min(4, len(samples))
        centers = [samples[0]]
        while len(centers) < count:
            centers.append(max(samples, key=lambda pixel: min(sum((pixel[c] - center[c]) ** 2 for c in range(3)) for center in centers)))
        assignments = [0] * len(samples)
        counts = [0] * count
        for _ in range(8):
            sums = [[0, 0, 0] for _ in range(count)]
            counts = [0] * count
            for i, pixel in enumerate(samples):
                index = min(range(count), key=lambda k: sum((pixel[c] - centers[k][c]) ** 2 for c in range(3)))
                assignments[i] = index
                counts[index] += 1
                for channel in range(3):
                    sums[index][channel] += pixel[channel]
            for i in range(count):
                if counts[i]:
                    centers[i] = tuple(sums[i][c] / counts[i] for c in range(3))
        total = max(1, sum(counts))
        ranked = []
        for i, center in enumerate(centers):
            if not counts[i]:
                continue
            h, light, sat = colorsys.rgb_to_hls(*(channel / 255.0 for channel in center))
            score = sat * 0.65 + max(0.0, 1.0 - abs(light - 0.5) * 1.6) * 0.2 + math.sqrt(counts[i] / total) * 0.15
            ranked.append((score, center))
        ranked.sort(reverse=True)
        colors = []
        for _, color in ranked:
            if all(sum((color[c] - existing[c]) ** 2 for c in range(3)) >= 1600 for existing in colors):
                colors.append(color)
            if len(colors) == 4:
                break
        for _, color in ranked:
            if len(colors) == 4:
                break
            colors.append(color)
        while len(colors) < 4:
            colors.append(colors[-1] if colors else (128, 128, 128))
        return ["#%02X%02X%02X" % tuple(int(round(channel)) for channel in color) for color in colors]
    finally:
        if locked:
            gdip.GdipBitmapUnlockBits(image, ctypes.byref(data))
        gdip.GdipDisposeImage(image)


def _set_media_status(value):
    global media_status, media_status_time
    media_status = value
    media_status_time = time.monotonic()


def _read_playback_status(session):
    """PlaybackStatus of the current media session (4 = playing), or None if it cannot be read."""
    info = ctypes.c_void_p()
    try:
        hr = _com_call(session, 9, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(info))
        if hr < 0 or not info:
            return None
        status = ctypes.c_int(-1)
        hr = _com_call(info, 7, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(status))
        if hr < 0 or not 0 <= status.value <= 5:
            return None
        return status.value
    except Exception:
        return None
    finally:
        _com_release(info)


def halo_wanted():
    """Should the light be shown right now (for the 'While playing' setting)?"""
    if state["display_mode"] == "Always":
        return True
    if media_status is not None and time.monotonic() - media_status_time < 6.0:
        if media_status == 4:
            return True
        if media_status in (0, 3, 5, 1):
            return False
    # Unknown (no media-session information): fall back to recent music on the output
    return time.monotonic() - last_music_activity < 4.0


def read_windows_media_artwork(known_track=""):
    """Read the current Windows media session and extract its album-art palette."""
    global _winrt
    if os.name != "nt":
        return None
    if _winrt is None:
        lib = ctypes.WinDLL("combase", use_last_error=True)
        lib.RoInitialize.argtypes = [ctypes.c_uint]
        lib.RoInitialize.restype = ctypes.c_long
        lib.RoUninitialize.argtypes = []
        lib.WindowsCreateString.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)]
        lib.WindowsCreateString.restype = ctypes.c_long
        lib.WindowsDeleteString.argtypes = [ctypes.c_void_p]
        lib.WindowsDeleteString.restype = ctypes.c_long
        lib.WindowsGetStringRawBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.UINT)]
        lib.WindowsGetStringRawBuffer.restype = ctypes.c_void_p
        lib.RoGetActivationFactory.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        lib.RoGetActivationFactory.restype = ctypes.c_long
        _winrt = lib
    initialized = _winrt.RoInitialize(1)
    if initialized < 0 and initialized != -2147417850:
        raise OSError("WinRT initialization failed (HRESULT %08X)" % (initialized & 0xFFFFFFFF))
    factory = manager = session = properties = thumbnail = operation = stream = image_stream = None
    try:
        class_name = _winrt_string("Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager")
        factory_iid = guid("2050c4ee-11a0-57de-aed7-c97c70338245")
        factory = ctypes.c_void_p()
        hr = _winrt.RoGetActivationFactory(class_name, ctypes.byref(factory_iid), ctypes.byref(factory))
        _winrt.WindowsDeleteString(class_name)
        if hr < 0:
            raise OSError("Windows media session API unavailable (HRESULT %08X)" % (hr & 0xFFFFFFFF))
        operation = ctypes.c_void_p()
        hr = _com_call(factory, 6, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(operation))
        if hr < 0:
            raise OSError("Windows media session request failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
        manager = _await_winrt(operation)
        _com_release(operation)
        operation = None
        session = ctypes.c_void_p()
        hr = _com_call(manager, 6, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(session))
        if hr < 0 or not session:
            _set_media_status(0)
            return None
        _set_media_status(_read_playback_status(session))
        operation = ctypes.c_void_p()
        hr = _com_call(session, 7, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(operation))
        if hr < 0:
            raise OSError("Windows media metadata request failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
        properties = _await_winrt(operation)
        _com_release(operation)
        operation = None
        title = _get_hstring_property(properties, 6)
        artist = _get_hstring_property(properties, 7)
        track_key = (title + "|" + artist).casefold()
        if known_track and track_key == known_track:
            return {"same": True}
        thumbnail = ctypes.c_void_p()
        hr = _com_call(properties, 15, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(thumbnail))
        if hr < 0 or not thumbnail:
            return {"title": title, "artist": artist, "palette": None}
        operation = ctypes.c_void_p()
        hr = _com_call(thumbnail, 6, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(operation))
        if hr < 0:
            return {"title": title, "artist": artist, "palette": None}
        stream = _await_winrt(operation)
        _com_release(operation)
        operation = None
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
        shcore.CreateStreamOverRandomAccessStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        shcore.CreateStreamOverRandomAccessStream.restype = ctypes.c_long
        istream_iid = guid("0000000C-0000-0000-C000-000000000046")
        image_stream = ctypes.c_void_p()
        hr = shcore.CreateStreamOverRandomAccessStream(stream, ctypes.byref(istream_iid), ctypes.byref(image_stream))
        if hr < 0:
            raise OSError("Album art stream conversion failed (HRESULT %08X)" % (hr & 0xFFFFFFFF))
        return {"title": title, "artist": artist, "palette": _extract_art_palette(image_stream)}
    finally:
        for ptr in (image_stream, stream, thumbnail, properties, session, manager, factory, operation):
            _com_release(ptr)
        if initialized >= 0:
            _winrt.RoUninitialize()


class MediaArtworkCapture:
    """Fetch artwork off the Fenn event loop and publish only completed track updates."""
    def __init__(self):
        self.lock = threading.Lock()
        self.thread = None
        self.result = None
        self.last_request = 0.0
        self.track_key = ""

    def request(self):
        if self.thread is not None and self.thread.is_alive():
            return
        now = time.monotonic()
        if now - self.last_request < 1.5:
            return
        self.last_request = now
        self.thread = threading.Thread(target=self._fetch, name="AuraWinAlbumArtwork", daemon=True)
        self.thread.start()

    def _fetch(self):
        try:
            result = read_windows_media_artwork(self.track_key)
        except Exception as exc:
            result = {"error": str(exc)}
        if result and not result.get("same"):
            with self.lock:
                self.result = result
                if result.get("palette") and result.get("title"):
                    self.track_key = (result["title"] + "|" + result.get("artist", "")).casefold()

    def take(self):
        with self.lock:
            result, self.result = self.result, None
        return result


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.wintypes.UINT), ("style", ctypes.wintypes.UINT),
                ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p),
                ("hIcon", ctypes.c_void_p), ("hCursor", ctypes.c_void_p),
                ("hbrBackground", ctypes.c_void_p), ("lpszMenuName", ctypes.wintypes.LPCWSTR),
                ("lpszClassName", ctypes.wintypes.LPCWSTR), ("hIconSm", ctypes.c_void_p)]


def enum_monitors():
    user32 = ctypes.windll.user32
    result = []
    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MONITORINFOEX)]
    user32.GetMonitorInfoW.restype = ctypes.wintypes.BOOL
    user32.EnumDisplayMonitors.restype = ctypes.wintypes.BOOL
    callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p,
                                       ctypes.c_void_p, ctypes.POINTER(RECT), ctypes.wintypes.LPARAM)
    user32.EnumDisplayMonitors.argtypes = [ctypes.c_void_p, ctypes.c_void_p, callback_type, ctypes.wintypes.LPARAM]
    def visit(handle, _dc, _rect, _data):
        info = MONITORINFOEX()
        info.cbSize = ctypes.sizeof(info)
        if user32.GetMonitorInfoW(handle, ctypes.byref(info)):
            r = info.rcMonitor
            result.append({"name": info.szDevice, "x": r.left, "y": r.top,
                           "w": r.right - r.left, "h": r.bottom - r.top})
        return 1
    user32.EnumDisplayMonitors(None, None, callback_type(visit), 0)
    return result


class EdgeOverlay:
    """Click-through layered desktop window, hosted in this Fenn plugin process."""
    CLASS = "AuraWinFennEdgeOverlay"
    EXSTYLE = 0x00080000 | 0x00000020 | 0x00000080 | 0x00000008
    WS_POPUP = 0x80000000
    ULW_ALPHA = 0x00000002
    AC_SRC_ALPHA = 0x01
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040

    def __init__(self, monitor):
        self.monitor = monitor
        self.screen_width, self.screen_height = monitor["w"], monitor["h"]
        # Render at native display resolution instead of enlarging a 640px buffer.
        self.scale = 1.0
        self.width = max(8, int(self.screen_width * self.scale))
        self.height = max(8, int(self.screen_height * self.scale))
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.gdiplus = gdiplus_api()
        self.user32.GetDC.argtypes = [ctypes.wintypes.HWND]
        self.user32.GetDC.restype = ctypes.wintypes.HDC
        self.user32.ReleaseDC.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.HDC]
        self.user32.ReleaseDC.restype = ctypes.c_int
        self.user32.DestroyWindow.argtypes = [ctypes.wintypes.HWND]
        self.user32.DestroyWindow.restype = ctypes.wintypes.BOOL
        self.user32.SetWindowPos.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.HWND,
                                             ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                             ctypes.wintypes.UINT]
        self.user32.SetWindowPos.restype = ctypes.wintypes.BOOL
        self.user32.UpdateLayeredWindow.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.HDC,
                                                    ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
                                                    ctypes.wintypes.HDC, ctypes.POINTER(POINT),
                                                    ctypes.wintypes.DWORD, ctypes.POINTER(BLENDFUNCTION),
                                                    ctypes.wintypes.DWORD]
        self.user32.UpdateLayeredWindow.restype = ctypes.wintypes.BOOL
        self.gdi32.CreateCompatibleDC.argtypes = [ctypes.wintypes.HDC]
        self.gdi32.CreateCompatibleDC.restype = ctypes.wintypes.HDC
        self.gdi32.SelectObject.argtypes = [ctypes.wintypes.HDC, ctypes.c_void_p]
        self.gdi32.SelectObject.restype = ctypes.c_void_p
        self.gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        self.gdi32.DeleteObject.restype = ctypes.wintypes.BOOL
        self.gdi32.DeleteDC.argtypes = [ctypes.wintypes.HDC]
        self.gdi32.DeleteDC.restype = ctypes.wintypes.BOOL
        self.gdi32.CreateDIBSection.restype = ctypes.c_void_p
        self.hwnd = None
        self.memdc = None
        self.bitmap = None
        self.oldbitmap = None
        self.destdc = None
        self.destbitmap = None
        self.destoldbitmap = None
        self.source_image = ctypes.c_void_p()
        self.dest_image = ctypes.c_void_p()
        self.dest_graphics = ctypes.c_void_p()
        self.destbits = ctypes.c_void_p()
        self.bits = ctypes.c_void_p()
        self.render_cache = None
        self.render_cache_key = None
        self.gpu_api = None
        self.gpu_context = ctypes.c_void_p()
        self.info = self._bitmap_info(self.width, self.height)
        self.destinfo = self._bitmap_info(self.screen_width, self.screen_height)
        self._create_window()
        self._create_surface()

    @staticmethod
    def _bitmap_info(width, height):
        info = BITMAPINFO()
        info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        info.bmiHeader.biWidth = width
        info.bmiHeader.biHeight = -height
        info.bmiHeader.biPlanes = 1
        info.bmiHeader.biBitCount = 32
        info.bmiHeader.biCompression = 0
        return info

    def _create_window(self):
        if not getattr(EdgeOverlay, "_class_ready", False):
            @ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.wintypes.HWND, ctypes.wintypes.UINT,
                                ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)
            def wndproc(hwnd, message, wparam, lparam):
                return ctypes.windll.user32.DefWindowProcW(hwnd, message, wparam, lparam)
            EdgeOverlay._wndproc = wndproc
            ctypes.windll.kernel32.GetModuleHandleW.restype = ctypes.c_void_p
            hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
            ctypes.windll.user32.DefWindowProcW.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.UINT,
                                                            ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
            ctypes.windll.user32.DefWindowProcW.restype = ctypes.c_ssize_t
            ctypes.windll.user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            ctypes.windll.user32.RegisterClassExW.restype = ctypes.c_ushort
            cls = WNDCLASSEXW()
            cls.cbSize = ctypes.sizeof(cls)
            cls.lpfnWndProc = ctypes.cast(wndproc, ctypes.c_void_p).value
            cls.hInstance = hinst
            cls.lpszClassName = self.CLASS
            ctypes.windll.user32.RegisterClassExW(ctypes.byref(cls))
            EdgeOverlay._class_ready = True
        create = self.user32.CreateWindowExW
        create.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR,
                           ctypes.wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                           ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_void_p, ctypes.c_void_p]
        create.restype = ctypes.wintypes.HWND
        self.hwnd = create(self.EXSTYLE, self.CLASS, "AuraWin Fenn edge", self.WS_POPUP,
                           self.monitor["x"], self.monitor["y"], self.monitor["w"], self.monitor["h"],
                           None, None, ctypes.windll.kernel32.GetModuleHandleW(None), None)
        self.user32.SetWindowPos(self.hwnd, ctypes.wintypes.HWND(-1), self.monitor["x"], self.monitor["y"],
                                 self.monitor["w"], self.monitor["h"], self.SWP_NOACTIVATE | self.SWP_SHOWWINDOW)

    def _create_surface(self):
        screen_dc = self.user32.GetDC(None)
        self.memdc = self.gdi32.CreateCompatibleDC(screen_dc)
        self.gdi32.CreateDIBSection.argtypes = [ctypes.wintypes.HDC, ctypes.POINTER(BITMAPINFO),
                                                ctypes.wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                                ctypes.wintypes.HANDLE, ctypes.wintypes.DWORD]
        self.bitmap = self.gdi32.CreateDIBSection(screen_dc, ctypes.byref(self.info), 0,
                                                 ctypes.byref(self.bits), None, 0)
        self.oldbitmap = self.gdi32.SelectObject(self.memdc, self.bitmap)
        self.words = ctypes.cast(self.bits, ctypes.POINTER(ctypes.c_uint32))
        self.destdc = self.gdi32.CreateCompatibleDC(screen_dc)
        self.destbitmap = self.gdi32.CreateDIBSection(screen_dc, ctypes.byref(self.destinfo), 0,
                                                     ctypes.byref(self.destbits), None, 0)
        self.destoldbitmap = self.gdi32.SelectObject(self.destdc, self.destbitmap)
        self.source_image = ctypes.c_void_p()
        status = self.gdiplus.GdipCreateBitmapFromScan0(self.width, self.height, self.width * 4,
            _PIXELFORMAT_32BPP_PARGB, self.bits, ctypes.byref(self.source_image))
        if status != 0:
            raise OSError("GDI+ source bitmap creation failed (status %d)" % status)
        self.dest_image = ctypes.c_void_p()
        status = self.gdiplus.GdipCreateBitmapFromScan0(self.screen_width, self.screen_height,
            self.screen_width * 4, _PIXELFORMAT_32BPP_PARGB, self.destbits, ctypes.byref(self.dest_image))
        if status != 0:
            raise OSError("GDI+ destination bitmap creation failed (status %d)" % status)
        status = self.gdiplus.GdipGetImageGraphicsContext(self.dest_image, ctypes.byref(self.dest_graphics))
        if status != 0:
            raise OSError("GDI+ graphics context creation failed (status %d)" % status)
        # Match WPF's Linear bitmap scaling over a premultiplied-alpha surface.
        for setter, value in ((self.gdiplus.GdipSetInterpolationMode, 7),
                              (self.gdiplus.GdipSetCompositingMode, 1)):
            status = setter(self.dest_graphics, value)
            if status != 0:
                raise OSError("GDI+ render mode setup failed (status %d)" % status)
        self.user32.ReleaseDC(None, screen_dc)

    def resize(self, monitor):
        self.close()
        self.__init__(monitor)

    def clear(self):
        ctypes.memset(self.bits, 0, self.width * self.height * 4)

    def pixel(self, x, y, color, alpha):
        if alpha <= 0:
            return
        alpha = min(255, int(alpha))
        r, g, b = color
        word = ((alpha << 24) | ((r * alpha // 255) << 16)
                | ((g * alpha // 255) << 8) | (b * alpha // 255))
        self.words[y * self.width + x] = word

    def present(self, opacity=255):
        dst = POINT(self.monitor["x"], self.monitor["y"])
        size = SIZE(self.screen_width, self.screen_height)
        src = POINT(0, 0)
        blend = BLENDFUNCTION(0, 0, opacity, self.AC_SRC_ALPHA)
        # GDI+ bilinear upscaling matches AuraWin/WPF and keeps the premultiplied
        # edge pixels soft instead of exposing the reduced render-surface grid.
        # SourceCopy replaces the full destination image, so clearing it first
        # only doubled the full-screen memory traffic on every frame.
        status = self.gdiplus.GdipDrawImageRectRectI(self.dest_graphics, self.source_image,
            0, 0, self.screen_width, self.screen_height, 0, 0, self.width, self.height, 2,
            None, None, None)
        if status != 0:
            raise OSError("GDI+ bilinear upscale failed (status %d)" % status)
        screen_dc = self.user32.GetDC(None)
        ok = self.user32.UpdateLayeredWindow(self.hwnd, screen_dc, ctypes.byref(dst), ctypes.byref(size),
                                             self.destdc, ctypes.byref(src), 0, ctypes.byref(blend), self.ULW_ALPHA)
        self.user32.ReleaseDC(None, screen_dc)
        if not ok:
            raise OSError(ctypes.get_last_error(), "UpdateLayeredWindow failed")

    def present_gpu(self, opacity=255):
        """Present the native-resolution D3D11 readback without the GDI+ resize pass."""
        dst = POINT(self.monitor["x"], self.monitor["y"])
        size = SIZE(self.screen_width, self.screen_height)
        src = POINT(0, 0)
        blend = BLENDFUNCTION(0, 0, opacity, self.AC_SRC_ALPHA)
        screen_dc = self.user32.GetDC(None)
        ok = self.user32.UpdateLayeredWindow(self.hwnd, screen_dc, ctypes.byref(dst), ctypes.byref(size),
            self.memdc, ctypes.byref(src), 0, ctypes.byref(blend), self.ULW_ALPHA)
        self.user32.ReleaseDC(None, screen_dc)
        if not ok:
            raise OSError(ctypes.get_last_error(), "UpdateLayeredWindow failed")

    def close(self):
        if getattr(self, "gpu_api", None) and getattr(self, "gpu_context", None):
            self.gpu_api.AuraD3D11Destroy(self.gpu_context)
            self.gpu_context = ctypes.c_void_p()
            self.gpu_api = None
        if getattr(self, "dest_graphics", None):
            self.gdiplus.GdipDeleteGraphics(self.dest_graphics)
            self.dest_graphics = ctypes.c_void_p()
        if getattr(self, "source_image", None):
            self.gdiplus.GdipDisposeImage(self.source_image)
            self.source_image = ctypes.c_void_p()
        if getattr(self, "dest_image", None):
            self.gdiplus.GdipDisposeImage(self.dest_image)
            self.dest_image = ctypes.c_void_p()
        if self.memdc:
            if self.oldbitmap:
                self.gdi32.SelectObject(self.memdc, self.oldbitmap)
            if self.bitmap:
                self.gdi32.DeleteObject(self.bitmap)
            self.gdi32.DeleteDC(self.memdc)
        if self.destdc:
            if self.destoldbitmap:
                self.gdi32.SelectObject(self.destdc, self.destoldbitmap)
            if self.destbitmap:
                self.gdi32.DeleteObject(self.destbitmap)
            self.gdi32.DeleteDC(self.destdc)
        if self.hwnd:
            self.user32.DestroyWindow(self.hwnd)
        self.hwnd = self.memdc = self.bitmap = self.oldbitmap = None
        self.destdc = self.destbitmap = self.destoldbitmap = None
        self.destbits = ctypes.c_void_p()
        self.bits = ctypes.c_void_p()
        self.words = None


class EdgeOverlayManager:
    def __init__(self):
        self.windows = {}
        self.monitors = {}
        self.last_monitor_scan = 0.0
        self.last_frame = 0.0
        self.visible = False
        self.user32 = ctypes.windll.user32
        self.gpu_api = None
        try:
            dll = os.path.join(os.path.dirname(__file__), "aurawin_d3d11_v41.dll")
            api = ctypes.WinDLL(dll)
            api.AuraD3D11Create.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.wintypes.UINT, ctypes.wintypes.UINT]
            api.AuraD3D11Create.restype = ctypes.c_long
            # 16 look settings, retract, pill left/top/right/bottom, pill gap, sparkles
            api.AuraD3D11Draw.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ubyte),
                ctypes.wintypes.UINT, ctypes.wintypes.UINT] + [ctypes.c_float] * 23 + [
                ctypes.POINTER(ctypes.c_float), ctypes.POINTER(ctypes.c_float)]
            api.AuraMeasurePill.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                            ctypes.c_int, ctypes.POINTER(ctypes.c_float)]
            api.AuraMeasurePill.restype = ctypes.c_int
            api.AuraD3D11LastError.argtypes = [ctypes.c_char_p, ctypes.wintypes.UINT]
            api.AuraD3D11LastError.restype = None
            api.AuraD3D11Draw.restype = ctypes.c_long
            api.AuraD3D11Destroy.argtypes = [ctypes.c_void_p]
            api.AuraD3D11Destroy.restype = None
            api.AuraD3D11AdapterName.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.wintypes.UINT]
            api.AuraD3D11AdapterName.restype = None
            self.gpu_api = api
        except Exception as exc:
            app.log("Direct3D 11 renderer unavailable; using CPU renderer: " + str(exc), "warn")
        self._sync_monitors()

    def _sync_monitors(self):
        live = {m["name"]: m for m in enum_monitors()}
        changed = self.monitors != live
        self.monitors = live
        self.last_monitor_scan = time.monotonic()
        for gone in set(self.windows) - set(live):
            self.windows.pop(gone).close()
        disabled = state.get("disabled_displays", [])
        for name in set(self.windows) & set(disabled):
            self.windows.pop(name).close()
        for name, monitor in live.items():
            if name in disabled:
                continue
            if name not in self.windows:
                self.windows[name] = EdgeOverlay(monitor)
            elif self.windows[name].monitor != monitor:
                self.windows[name].resize(monitor)
            overlay = self.windows[name]
            if self.gpu_api is not None and overlay.gpu_api is None:
                context = ctypes.c_void_p()
                hr = self.gpu_api.AuraD3D11Create(ctypes.byref(context), overlay.width, overlay.height)
                if hr >= 0:
                    overlay.gpu_api = self.gpu_api
                    overlay.gpu_context = context
                    adapter_name = ctypes.create_unicode_buffer(128)
                    self.gpu_api.AuraD3D11AdapterName(context, adapter_name, len(adapter_name))
                    app.log("Direct3D 11 compute renderer initialized on " + adapter_name.value, "info")
                else:
                    detail = ctypes.create_string_buffer(1024)
                    self.gpu_api.AuraD3D11LastError(detail, 1024)
                    app.log("Direct3D 11 initialization failed (HRESULT %08X); using CPU renderer. %s" % (hr & 0xFFFFFFFF, detail.value.decode("ascii", "ignore")), "warn")
        if changed and page_open:
            send_page()

    @staticmethod
    def _outline_samples(overlay, inset, radius, band):
        """Cache the rounded outline's pixel positions once; frames only update audio/color values."""
        width, height = overlay.width, overlay.height
        shape_w, shape_h = width - 2 * inset, height - 2 * inset
        q = math.pi * radius / 2.0
        s1 = shape_w - 2.0 * radius
        s2 = s1 + q
        s3 = s2 + shape_h - 2.0 * radius
        s4 = s3 + q
        s5 = s4 + shape_w - 2.0 * radius
        s6 = s5 + q
        s7 = s6 + shape_h - 2.0 * radius
        perimeter = s7 + q
        shift = q / 2.0
        if perimeter <= 0:
            return []
        samples, seen = [], set()

        def add(x, y):
            if (x, y) in seen:
                return
            u, v = x + 0.5 - inset, y + 0.5 - inset
            if u < 0 or v < 0 or u > shape_w or v > shape_h:
                return
            if radius > 0 and (u < radius or u > shape_w - radius) and (v < radius or v > shape_h - radius):
                left, top = u < radius, v < radius
                dx = u - (radius if left else shape_w - radius)
                dy = v - (radius if top else shape_h - radius)
                inside = radius - math.sqrt(dx * dx + dy * dy)
                angle = math.atan2(dx, -dy)
                if top and not left:
                    along = s1 + radius * angle
                elif not top and not left:
                    along = s3 + radius * (angle - math.pi / 2.0)
                elif not top and left:
                    if angle < 0:
                        angle += 2.0 * math.pi
                    along = s5 + radius * (angle - math.pi)
                else:
                    along = s7 + radius * (angle + math.pi / 2.0)
            else:
                distances = (v, shape_h - v, u, shape_w - u)
                edge = min(range(4), key=distances.__getitem__)
                inside = distances[edge]
                if edge == 0:
                    along = min(shape_w - radius, max(radius, u)) - radius
                elif edge == 1:
                    along = s4 + shape_w - radius - min(shape_w - radius, max(radius, u))
                elif edge == 2:
                    along = s6 + shape_h - radius - min(shape_h - radius, max(radius, v))
                else:
                    along = s2 + min(shape_h - radius, max(radius, v)) - radius
            if inside < -0.5:
                return
            coverage = min(1.0, max(0.0, 0.5 + inside))
            frac = ((along + shift) / perimeter) % 1.0
            samples.append((x, y, min(511, int(frac * 512)), min(float(band), max(0.0, inside)), coverage))
            seen.add((x, y))

        top0, top1 = min(height, inset), min(height, inset + band)
        bottom1, bottom0 = max(0, height - inset), max(0, height - inset - band)
        left0, left1 = min(width, inset), min(width, inset + band)
        right1, right0 = max(0, width - inset), max(0, width - inset - band)
        for y in range(top0, top1):
            for x in range(width):
                add(x, y)
        for y in range(bottom0, bottom1):
            for x in range(width):
                add(x, y)
        for y in range(max(top1, inset), max(max(top1, inset), bottom0)):
            for x in range(left0, left1):
                add(x, y)
            for x in range(right0, right1):
                add(x, y)
        if radius > 0:
            reach = int(radius + band + 2)
            left_x = range(inset, min(width, inset + reach))
            right_x = range(max(0, width - inset - reach), width - inset)
            top_y = range(inset, min(height, inset + reach))
            bottom_y = range(max(0, height - inset - reach), height - inset)
            for y in top_y:
                for x in left_x:
                    add(x, y)
                for x in right_x:
                    add(x, y)
            for y in bottom_y:
                for x in left_x:
                    add(x, y)
                for x in right_x:
                    add(x, y)
        return samples

    def _color(self, t, now):
        colors = palette_transition["current"] or chosen_palette()
        hex_color = sample_palette(colors, t - visual["flow"])
        return rgb(rendered_color(hex_color, True))

    def render(self, level, now):
        target_fps = min(120, max(8, int(state["fps"])))
        if now - self.last_frame < 1.0 / target_fps:
            return
        self.last_frame = now
        if now - self.last_monitor_scan >= 1.0:
            self._sync_monitors()
        activity = max(level, visual["presence"], max(smoothed_spectrum, default=0.0))
        enabled = state["enabled"] and visual["retract"] < 0.999 and halo_wanted()
        if not enabled:
            if self.visible:
                for overlay in self.windows.values():
                    overlay.clear()
                    overlay.present()
                self.visible = False
            return
        self.visible = True
        if self._render_gpu(now):
            return
        color_table = [self._color(i / 512.0, now) for i in range(512)]
        for name, overlay in self.windows.items():
            overlay.clear()
            width, height = overlay.width, overlay.height
            inset = int(state["edge_inset"] * overlay.scale)
            shape_w, shape_h = width - 2 * inset, height - 2 * inset
            radius = min(state["corner_radius"] * overlay.scale, shape_w / 2.0, shape_h / 2.0)
            base_core = min(40.0 * overlay.scale, max(1.5 * overlay.scale, state["thickness"] * overlay.scale))
            max_core = base_core * (1.0 + 0.25 * state["beat_punch"])
            max_depth = min(int(min(shape_w, shape_h) * 0.12), int(240 * overlay.scale))
            band = min(max_depth, max(2, int((max_core * 2 + state["haze"] * 70 * overlay.scale)
                                             * (0.5 + state["glow"]) * 1.1)))
            key = (width, height, inset, radius, band)
            if overlay.render_cache_key != key:
                overlay.render_cache = self._outline_samples(overlay, inset, radius, band)
                overlay.render_cache_key = key

            q = math.pi * radius / 2.0
            s1 = shape_w - 2.0 * radius
            s3 = s1 + q + shape_h - 2.0 * radius
            s4 = s3 + q
            s5 = s4 + shape_w - 2.0 * radius
            s7 = s5 + q + shape_h - 2.0 * radius
            perimeter = s7 + q
            shift = q / 2.0
            bin_center = ((s4 + shape_w / 2.0 - radius + shift) / perimeter + visual["flow"]) % 1.0
            corner_positions = (0.0, (s1 + 2 * shift) / perimeter,
                                (s3 + 2 * shift) / perimeter, (s5 + 2 * shift) / perimeter)
            corner_scale = max(1.0, 160.0 * overlay.scale)
            peak = min(1.0, max(0.0, (0.85 + 0.15 * visual["flash"]) * visual["presence"]))
            line_exp = 0.35 + 0.65 * state["roundness"]
            haze_alpha = 0.35 + 0.55 * state["haze"]
            colors, alpha_table = [], []
            core = min(40.0 * overlay.scale, max(1.5 * overlay.scale,
                       state["thickness"] * overlay.scale * (1.0 + visual["flash"] * 0.25 * state["beat_punch"])))
            height_gain = 0.75 + 12.0 * state["bumps"] * (0.5 + state["reactivity"])
            # A light three-bin filter rounds sharp steps while retaining each beat.
            spectrum_curve = [
                (smoothed_spectrum[max(0, j - 1)] + 2.0 * smoothed_spectrum[j]
                 + smoothed_spectrum[min(63, j + 1)]) / 4.0
                for j in range(64)
            ]
            bass_line_level = min(1.0, max(0.0, (sum(smoothed_spectrum[:12]) / 12.0 - 0.045) * 3.2))
            bass_line_level = max(bass_line_level, min(1.0, visual["beat"] * 0.9))
            for i in range(512):
                frac = i / 512.0
                d = (frac - bin_center + 0.5) % 1.0 - 0.5
                p = abs(d) * 2.0 * 63.0
                lo = min(63, int(p))
                hi = min(63, lo + 1)
                prev = spectrum_curve[max(0, lo - 1)]
                y0, y1 = spectrum_curve[lo], spectrum_curve[hi]
                nxt = spectrum_curve[min(63, hi + 1)]
                u = p - lo
                # Catmull-Rom interpolation gives the spectrum a rounded contour
                # instead of angular corners at each audio bin.
                spec = 0.5 * ((2.0 * y0) + (-prev + y1) * u
                    + (2.0 * prev - 5.0 * y0 + 4.0 * y1 - nxt) * u * u
                    + (-prev + 3.0 * y0 - 3.0 * y1 + nxt) * u * u * u)
                spec = min(1.0, max(0.0, spec + 0.45 * visual["flash"] * state["beat_punch"] * spec))
                corner_fade = 1.0
                for corner in corner_positions:
                    dist_corner = abs((frac - corner + 0.5) % 1.0 - 0.5) * perimeter
                    t = min(1.0, max(0.0, dist_corner / corner_scale))
                    corner_fade = min(corner_fade, t * t * (3.0 - 2.0 * t))
                lvl = spec * (0.15 + 0.85 * corner_fade)
                lit = state["halo_mode"] != "One stretch" or halo_segment(i, 512, now)
                if not lit:
                    colors.append((0, 0, 0))
                    alpha_table.append([0] * (band + 1))
                    continue
                gain = state["idle"] + (1.0 - state["idle"]) * (0.35 + 0.65 * min(1.0, lvl * 1.25)) * peak
                depth_h = max(1.0, min(max_depth, (core * 2 + state["haze"] * 70 * overlay.scale)
                                         * (0.5 + state["glow"]) * (0.35 + 0.75 * lvl)))
                depth_g = max(1.0, min(64.0 * overlay.scale, core * 3.0 * (0.6 + 0.5 * height_gain * lvl)))
                depth_l = max(1.5 * overlay.scale, (3.0 + bass_line_level * 4.5) * overlay.scale)
                col = color_table[i]
                if state["color_mode"] != "Single color":
                    white = min(0.7, max(0.0, 0.18 + 0.25 * visual["flash"])) * (0.45 + 0.55 * gain)
                    col = tuple(int(c + (255 - c) * white) for c in col)
                colors.append(col)
                row = []
                for dist in range(band + 1):
                    a = 0.0
                    if dist < depth_h:
                        t = 1.0 - dist / depth_h
                        a += haze_alpha * gain * t * math.sqrt(t)
                    if dist < depth_g:
                        t = 1.0 - dist / depth_g
                        a += 0.55 * gain * t * t
                    if dist < depth_l:
                        t = 1.0 - dist / depth_l
                        a += 0.82 * (t ** line_exp)
                    row.append(min(255, int(a * 255)))
                alpha_table.append(row)
            for x, y, idx, dist, coverage in overlay.render_cache:
                d0 = min(band, max(0, int(dist)))
                d1 = min(band, d0 + 1)
                mix = dist - d0
                alpha = int((alpha_table[idx][d0] * (1.0 - mix) + alpha_table[idx][d1] * mix) * coverage)
                if alpha > 1:
                    overlay.pixel(x, y, colors[idx], alpha)
            overlay.present(apply_halo_retraction(overlay))

    # ---- notch ("pill") handling ----
    def _fenn_window(self, now):
        """Fenn's own overlay window (the notch pill lives in it). Cached, looked up again once a second."""
        if now - getattr(self, "_taskbar_checked", -9.0) >= 0.25:
            self._taskbar_checked = now
            self._keep_above_taskbar()
        if now - getattr(self, "_fenn_checked", -9.0) >= 1.0:
            self._fenn_checked = now
            u = self.user32
            u.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
            u.FindWindowW.restype = ctypes.c_void_p
            u.IsWindowVisible.argtypes = [ctypes.c_void_p]
            hwnd = u.FindWindowW("Window Class", "Fenn")
            self._fenn_hwnd = hwnd if hwnd and u.IsWindowVisible(hwnd) else None
            if self._fenn_hwnd:
                self._keep_under_fenn()
        return getattr(self, "_fenn_hwnd", None)

    def _keep_above_taskbar(self):
        """The taskbar raises itself when clicked and would hide the bottom edge of the light; put the light back on top."""
        u = self.user32
        u.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        u.GetWindow.restype = ctypes.c_void_p
        u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.wintypes.UINT]
        buf = ctypes.create_unicode_buffer(64)
        raised = False
        for overlay in self.windows.values():
            if not overlay.hwnd:
                continue
            w = u.GetWindow(overlay.hwnd, 3)  # GW_HWNDPREV
            n = 0
            while w and n < 400:
                if u.GetClassNameW(w, buf, 64) and buf.value in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
                    u.SetWindowPos(overlay.hwnd, ctypes.c_void_p(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
                    raised = True
                    break
                w = u.GetWindow(w, 3)
                n += 1
        if raised and getattr(self, "_fenn_hwnd", None):
            self._keep_under_fenn()

    def _keep_under_fenn(self):
        """Keep our light directly below Fenn's window so its pill always covers the light, never the other way round."""
        u = self.user32
        u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        if not (u.GetWindowLongW(self._fenn_hwnd, -20) & 0x8):
            return  # Fenn is not topmost: placing ourselves after it would drop us behind every window
        u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.wintypes.UINT]
        for overlay in self.windows.values():
            if overlay.hwnd:
                u.SetWindowPos(overlay.hwnd, self._fenn_hwnd, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def _measure_pill(self, overlay, now):
        """Pill rectangle (left, top, right, bottom) in this display's pixels, read from Fenn's own window, or None."""
        hwnd = self._fenn_window(now)
        if not hwnd or self.gpu_api is None:
            return getattr(overlay, "pill", None) if now - getattr(overlay, "pill_time", -9.0) < 0.6 else None
        mon = overlay.monitor
        strip_w = min(mon["w"], 1100) & ~1
        left = mon["x"] + (mon["w"] - strip_w) // 2
        out = (ctypes.c_float * 4)()
        ok = self.gpu_api.AuraMeasurePill(hwnd, left, mon["y"], strip_w, min(64, mon["h"]), out)
        if ok:
            x0 = left - mon["x"]
            overlay.pill = (out[0] + x0, out[1], out[2] + x0, out[3])
            overlay.pill_time = now
            return overlay.pill
        # A reading can fail for a frame; keep the last pill for a moment instead of letting the light jump in.
        return overlay.pill if getattr(overlay, "pill", None) and now - overlay.pill_time < 0.6 else None

    def _render_gpu(self, now):
        if not self.gpu_api or not self.windows or any(not o.gpu_context.value for o in self.windows.values()):
            return False
        palette_colors = palette_transition["current"] or chosen_palette()
        rgba = (ctypes.c_float * 16)()
        for i in range(4):
            color = rendered_color(sample_palette(palette_colors, i / 4.0), True)
            r, g, b = rgb(color)
            rgba[i * 4:i * 4 + 4] = (r / 255.0, g / 255.0, b / 255.0, 1.0)
        spectrum = (ctypes.c_float * 64)(*halo_spectrum)
        stretch = 1.0 if state["halo_mode"] == "One stretch" else 0.0
        around = state["notch_mode"] == "Around the notch"
        if not around:
            self._fenn_window(now)  # "through the notch" still keeps the light under the pill
        sparkles = 1.0 if state["sparkles"] else 0.0
        for overlay in self.windows.values():
            out = ctypes.cast(overlay.bits, ctypes.POINTER(ctypes.c_ubyte))
            nl = nt = nr = nb = 0.0
            if around:
                pill = self._measure_pill(overlay, now)
                if pill:
                    # A couple of pixels inside the pill: its own edge covers the light there, so no gap shows.
                    nl, nr, nb = pill[0] + 2.0, pill[2] - 2.0, pill[3] - 2.0
                    nt = -200.0 if pill[1] <= 1.0 else pill[1] + 2.0
            hr = self.gpu_api.AuraD3D11Draw(overlay.gpu_context, out, overlay.width, overlay.height,
                state["edge_inset"], state["corner_radius"], state["thickness"], state["glow"],
                state["haze"], state["bumps"], state["reactivity"], visual["flow"], stretch,
                state["length"], now, state["speed"], state["roundness"],
                visual["beat"] * state["beat_punch"], state["bass"], state["idle"], 0.0,
                nl, nt, nr, nb, 0.0, sparkles, rgba, spectrum)
            if hr < 0:
                app.log("Direct3D 11 frame failed (HRESULT %08X); switching to CPU renderer" % (hr & 0xFFFFFFFF), "warn")
                overlay.gpu_api.AuraD3D11Destroy(overlay.gpu_context)
                overlay.gpu_context = ctypes.c_void_p()
                overlay.gpu_api = None
                return False
            overlay.present_gpu(apply_halo_retraction(overlay))
        return True

    def close(self):
        for window in self.windows.values():
            window.close()
        self.windows.clear()


def rgb(hex_color):
    try:
        h = hex_color.lstrip("#")
        return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))
    except Exception:
        return (0, 229, 255)


def sample_palette(colors, position):
    """Continuously interpolate the track colors around the screen perimeter."""
    if not colors:
        return "#00E5FF"
    if len(colors) == 1:
        return colors[0]
    p = (position % 1.0) * len(colors)
    left = int(p) % len(colors)
    right = (left + 1) % len(colors)
    t = p - int(p)
    a, b = rgb(colors[left]), rgb(colors[right])
    return "#%02X%02X%02X" % tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def palette_from_text(seed):
    """AuraWin's text fallback: four related hues instead of unrelated RGB samples."""
    digest = hashlib.sha256(seed.encode("utf-8", "ignore")).digest()
    base = int.from_bytes(digest[:4], "big") % 360 / 360.0
    return ["#%02X%02X%02X" % tuple(int(round(c * 255)) for c in colorsys.hls_to_rgb((base + i * 0.11) % 1.0, 0.5, 0.82)) for i in range(4)]


def chosen_palette():
    mode = state["color_mode"]
    if mode == "Single color":
        return [state["color"]] * 4
    if mode == "Rainbow":
        return ["#FF4F81", "#FFB347", "#B7F34A", "#35D6C5"]
    return palette


palette_transition = {"current": None, "start": None, "target": None, "time": 0.0}


def update_palette_transition(now):
    target = tuple(sample_palette(chosen_palette(), i / 4.0) for i in range(4))
    transition = palette_transition
    if transition["current"] is None:
        transition.update(current=target, start=target, target=target, time=now)
    elif target != transition["target"]:
        transition.update(start=transition["current"], target=target, time=now)
    t = min(1.0, max(0.0, (now - transition["time"]) / 1.5))
    t = t * t * (3.0 - 2.0 * t)
    transition["current"] = tuple(
        "#%02X%02X%02X" % tuple(round(a + (b - a) * t) for a, b in zip(rgb(old), rgb(new)))
        for old, new in zip(transition["start"], transition["target"]))


def halo_segment(index, count, now):
    if state["halo_mode"] != "One stretch":
        return True
    length = max(1, int(count * state["length"]))
    silence = max(0.0, time.monotonic() - last_music_activity)
    if silence > 10.0:
        retract = min(1.0, (silence - 10.0) / 5.0) * state["pullback"]
        length = max(1, int(length * (1.0 - retract * 0.85)))
    head = int(now * (0.00005 + state["speed"] * 0.00020) * count) % count
    return (head - index) % count < length


def rendered_color(hex_color, lit):
    if not lit:
        return "faint"
    if state["color_mode"] == "Single color":
        return hex_color
    r, g, b = rgb(hex_color)
    h, lightness, sat = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    if max(r, g, b) - min(r, g, b) < 16:
        return hex_color
    saturation = float(state["saturation"])
    sat = max(min(1.0, max(0.0, sat * saturation)), min(0.85, max(0.45, saturation * 0.4)))
    if saturation > 2.5:
        sat += (1.0 - sat) * min(1.0, (saturation - 2.5) / 1.07)
    lightness = min(0.62, max(0.42, lightness))
    lift = 0.08 + 0.20 * min(1.0, audio_level)
    rgb_out = colorsys.hls_to_rgb(h, lightness, sat)
    return "#%02X%02X%02X" % tuple(int(round((c + (1.0 - c) * lift) * 255)) for c in rgb_out)


def text(s, size="small", color="text", **kw):
    if size == "tiny":
        size = "small"
    return fenn.text(s, size=size, color=color, bold=kw.get("bold"))


def button(i, label=None, icon=None, primary=False):
    return fenn.button(i, label=label, icon=icon, primary=primary or None)


def control(kind, i, value, label=None, **kw):
    if kind == "slider":
        return fenn.slider(i, value, min=kw.get("min", 0), max=kw.get("max", 1), step=kw.get("step"), width=kw.get("width"))
    if kind == "input":
        return fenn.text_input(i, value=value, hint=kw.get("hint"), width=kw.get("width"), live=kw.get("live"))
    if kind == "chips":
        options = kw.get("options", [])
        selected = options.index(value) if value in options else 0
        return fenn.chips(i, options, selected=selected)
    if kind == "toggle":
        return fenn.toggle(i, value, label=label)
    return {"type": kind, "id": i, "value": value, **kw}


def send_tile():
    status = "On" if state["enabled"] else "Off"
    # Small tile (44x44): icon over a tiny status word, so it fits next to the other notch plugins.
    send({"type": "tile", "view": fenn.column([
        fenn.icon("waveform", size=20, color=chosen_palette()[0] if state["enabled"] else "dim", tooltip="AuraWin: halo " + status.lower()),
        fenn.text(status, size="small", color="dim"),
    ], gap=1, align="center", justify="center")})


def section(title):
    return text(title.upper(), "tiny", "dim", bold=True)


def slider(label, key, lo, hi, step=0.05):
    return fenn.row([
        text(label, "small"), fenn.spacer(),
        control("slider", key, state[key], min=lo, max=hi, step=step, width=245),
        text(f"{state[key]:.2f}", "tiny", "dim"),
    ], align="center")


display_menu_open = False
display_menu_animation = {"started": 0.0, "last": 0.0}


def display_choice(msg):
    global display_menu_open
    if msg.get("kind") != "click":
        return
    eid = msg.get("id")
    if eid == "identify_displays":
        identify_displays()
        return
    if eid == "display_menu":
        display_menu_open = not display_menu_open
        display_menu_animation["started"] = time.monotonic()
        display_menu_animation["last"] = 0.0
    elif overlay_manager:
        names = list(overlay_manager.monitors)
        if eid == "display_all":
            state["disabled_displays"] = []
        else:
            chosen = next((n for n in names if "display_" + hashlib.sha256(n.encode("utf-8")).hexdigest()[:16] == eid), None)
            if chosen is None:
                return
            state["disabled_displays"] = [n for n in names if n != chosen]
        display_menu_open = False
        persist()
        overlay_manager._sync_monitors()
    send_page()


def identify_displays():
    monitors = list(overlay_manager.monitors.values()) if overlay_manager else []
    def show():
        try:
            import tkinter as tk
            root = tk.Tk()
            root.withdraw()
            for i, m in enumerate(monitors, 1):
                win = tk.Toplevel(root)
                win.overrideredirect(True)
                win.attributes("-topmost", True)
                win.configure(bg="#141414")
                width, height = 160, 160
                x = m["x"] + (m["w"] - width) // 2
                y = m["y"] + (m["h"] - height) // 2
                win.geometry(f"{width}x{height}+0+0")
                win.update_idletasks()
                user32 = ctypes.windll.user32
                user32.GetParent.argtypes = [ctypes.wintypes.HWND]
                user32.GetParent.restype = ctypes.wintypes.HWND
                user32.SetWindowPos.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.HWND,
                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
                hwnd = user32.GetParent(win.winfo_id()) or win.winfo_id()
                user32.SetWindowPos(hwnd, ctypes.wintypes.HWND(-1), x, y, width, height, 0x0010)
                tk.Label(win, text=str(i), font=("Segoe UI", 76, "bold"),
                         bg="#141414", fg="white").pack(expand=True, fill="both")
            root.after(4000, root.destroy)
            root.mainloop()
        except Exception as exc:
            app.log("Display identification unavailable: " + str(exc), "warn")
    threading.Thread(target=show, daemon=True).start()


app.on("identify_displays")(display_choice)
app.on("display_menu")(display_choice)
app.on("display_all")(display_choice)


def send_page():
    t = dict(track)
    level = audio_level
    color_set = chosen_palette()
    views = [
        fenn.row([
            fenn.icon("waveform", size=24, color=color_set[0] if state["enabled"] else "dim"),
            fenn.column([fenn.text("AuraWin", size="title"), fenn.text("Desktop edge halo · audio %d%%" % int(level * 100), size="small", color="dim")], gap=2),
            fenn.spacer(), fenn.toggle("enabled", state["enabled"], label="Halo"),
        ], align="center", gap=10),
        fenn.text(("Player: " + t["title"] + " · " + t["app"]) if t["playing"] else "Player source not detected · halo follows system output audio", size="small", color="dim", wrap=True),
        fenn.row([
            fenn.button("previous", icon="skip-back"),
            fenn.button("play_pause", icon="pause" if t["playing"] else "play", primary=True),
            fenn.button("next", icon="skip-forward"),
            fenn.spacer(), fenn.button("refresh", icon="arrows-clockwise"),
        ], align="center", gap=8),
        section("Color"),
        fenn.row([text("Palette", "small"), control("chips", "color_mode", state["color_mode"], options=["Track palette", "Rainbow", "Single color"]), fenn.spacer(), control("input", "color", state["color"], hint="#00E5FF", width=120)], align="center", gap=8),
        slider("Glow", "glow", 0, 1.43),
        slider("Saturation", "saturation", 0, 3.57, 0.1),
        slider("Thickness", "thickness", 1.5, 22.86, 0.5),
        slider("Audio response", "reactivity", 0, 1.43),
        slider("Beat punch", "beat_punch", 0, 1.43),
        slider("Flow speed", "speed", 0, 1.43),
        slider("Travelling bumps", "bumps", 0, 1.43),
        slider("Roundness", "roundness", 0, 1.43),
        slider("Haze", "haze", 0, 1.43),
        slider("Idle glow", "idle", 0, 1.29),
        slider("One-stretch length", "length", 0, 1),
        slider("Pull-back on quiet moments", "pullback", 0, 1),
        section("Halo"),
        fenn.row([text("Style", "small"), fenn.spacer(), control("chips", "halo_mode", state["halo_mode"], options=["Full ring", "One stretch"])], align="center", gap=8),
        fenn.row([text("Sparkles: tiny sharp white glints on the light", "small"), fenn.spacer(), fenn.toggle("sparkles", state["sparkles"])], align="center", gap=8),
        fenn.row([text("Show", "small"), fenn.spacer(), control("chips", "display_mode", state["display_mode"], options=["While playing", "Always"])], align="center", gap=8),
        section("Notch"),
        fenn.row([text("Light goes", "small"), fenn.spacer(), control("chips", "notch_mode", state["notch_mode"], options=["Through the notch", "Around the notch"])], align="center", gap=8),
        fenn.text("Through: the Fenn pill simply covers the light. Around: the light wraps round the pill as it grows and shrinks.", size="small", color="dim", wrap=True),
        section("Screen edge"),
        slider("Edge inset", "edge_inset", 0, 286, 1),
        slider("Screen corner radius", "corner_radius", 0, 571, 1),
        slider("Frame rate (FPS)", "fps", 8, 120, 1),
        fenn.text("Track palette is sampled from Windows media-session album artwork when available. UI gaps are detected at the screen edge.", size="small", color="dim", wrap=True),
    ]
    monitors = list(overlay_manager.monitors.values()) if overlay_manager else []
    if monitors:
        enabled = [m for m in monitors if m["name"] not in state["disabled_displays"]]
        selected = "All displays" if len(enabled) == len(monitors) else next(
            ("Display %d" % i for i, m in enumerate(monitors, 1) if m in enabled), "No displays")
        choices = [fenn.button("display_all", label="All displays")]
        for i, monitor in enumerate(monitors, 1):
            choice = "display_" + hashlib.sha256(monitor["name"].encode("utf-8")).hexdigest()[:16]
            app.on(choice)(display_choice)
            choices.append(fenn.button(choice, label="Display %d" % i))
        elapsed = time.monotonic() - display_menu_animation["started"]
        visible_count = min(len(choices), max(1, int(elapsed / 0.06) + 1)) if display_menu_open else 0
        display_views = [section("Displays"), fenn.row([
            fenn.button("display_menu", label=selected + ("  ◂" if display_menu_open else "  ▸")),
            *choices[:visible_count], fenn.spacer(), fenn.button("identify_displays", label="Identify")
        ], align="center", gap=6)]
        views[5:5] = display_views
    send({"type": "page", "view": fenn.column(views, gap=9, scroll=True)})


def media_key(vk):
    if os.name == "nt":
        try:
            u = ctypes.windll.user32
            u.keybd_event(vk, 0, 0, 0)
            u.keybd_event(vk, 0, 2, 0)
        except Exception:
            pass


def event(msg):
    global last_slider_page
    eid, kind, value = msg.get("id", ""), msg.get("kind", ""), msg.get("value")
    if eid in ("previous", "next", "play_pause") and kind == "click":
        media_key({"previous": 0xB1, "next": 0xB0, "play_pause": 0xB3}[eid])
    elif kind in ("change", "commit", "submit") and eid in state:
        if eid in ("enabled", "sparkles") and isinstance(value, bool):
            state[eid] = value
        elif eid in ("color_mode", "halo_mode", "display_mode", "performance"):
            if isinstance(value, dict):
                value = value.get("label", value)
            if value in {"Track palette", "Rainbow", "Single color", "Full ring", "One stretch", "Always", "While playing", "Smooth", "Balanced", "Saver",
                         "Through the notch", "Around the notch"}:
                state[eid] = value
        elif eid == "color" and kind in ("change", "submit", "commit"):
            if isinstance(value, str) and re.fullmatch(r"#?[0-9a-fA-F]{6}", value.strip()):
                state[eid] = "#" + value.strip().lstrip("#").upper()
        else:
            try:
                limits = {
                    "saturation": (0.0, 3.57), "glow": (0.0, 1.43), "reactivity": (0.0, 1.43),
                    "thickness": (1.5, 22.86), "idle": (0.0, 1.29), "beat_punch": (0.0, 1.43),
                    "speed": (0.0, 1.43), "roundness": (0.0, 1.43), "haze": (0.0, 1.43),
                    "bumps": (0.0, 1.43), "length": (0.0, 1.0), "pullback": (0.0, 1.0),
                    "bass": (0.0, 1.43), "vocals": (0.0, 1.43), "fps": (8.0, 120.0),
                    "edge_inset": (0.0, 286.0), "corner_radius": (0.0, 571.0),
                }
                lo, hi = limits.get(eid, (0.0, 1.0))
                state[eid] = min(hi, max(lo, float(value)))
            except (TypeError, ValueError):
                pass
        if eid in SLIDER_IDS:
            if kind == "commit":
                active_sliders.discard(eid)
                persist()
        else:
            persist()
    elif eid == "refresh" and kind == "click":
        scan_windows()
    if eid in SLIDER_IDS and kind == "change":
        active_sliders.add(eid)
        return
    if eid in SLIDER_IDS and kind == "commit":
        active_sliders.discard(eid)
    send_tile()
    if page_open and not active_sliders:
        send_page()


for event_id in ("previous", "play_pause", "next", "refresh", "enabled", "color_mode", "color", "display_mode", "glow", "saturation", "thickness", "roundness", "haze", "bumps", "speed", "length", "pullback", "reactivity", "idle", "beat_punch", "performance", "fps", "edge_inset", "corner_radius", "halo_mode", "sparkles", "notch_mode"):
    app.on(event_id)(event)


@app.on_message("tile_click")
def open_from_tile(_message):
    app.open_page()


@app.on_message("page_open")
def on_page_open(_message):
    global page_open
    page_open = True
    scan_windows()
    send_page()


@app.on_message("page_close")
def on_page_close(_message):
    global page_open
    page_open = False
    active_sliders.clear()


@app.on_message("theme")
def on_theme(_message):
    send_tile()
    if page_open:
        send_page()


@app.on_message("shutdown")
def cleanup(_message):
    if overlay_manager is not None:
        overlay_manager.close()
    if audio_spectrum_capture is not None:
        audio_spectrum_capture.close()
    if audio_meter is not None:
        audio_meter.close()


@app.every(1.5)
def refresh_media():
    global media_artwork_capture, album_palette, album_palette_title, palette, track, album_art_error_reported
    old_track = dict(track)
    old_palette = tuple(palette)
    scan_windows()
    if media_artwork_capture is None:
        media_artwork_capture = MediaArtworkCapture()
    media_artwork_capture.request()
    artwork = media_artwork_capture.take()
    if artwork:
        if artwork.get("error"):
            if not album_art_error_reported:
                app.log("Windows album-art lookup unavailable: " + artwork["error"], "warn")
                album_art_error_reported = True
        else:
            title = clean_title(artwork.get("title", ""))
            artist = artwork.get("artist", "").strip()
            art_colors = artwork.get("palette")
            if title:
                track = {"title": title[:90], "app": track["app"] if track["playing"] else "Windows media session", "playing": True}
                if art_colors:
                    album_palette = art_colors
                    album_palette_title = title.casefold()
                    palette = album_palette
                elif album_palette and album_palette_title != title.casefold():
                    album_palette = None
                    album_palette_title = ""
                    palette = palette_from_text(title + "|" + artist)
                elif album_palette:
                    palette = album_palette
                else:
                    palette = palette_from_text(title + "|" + artist)
    if track != old_track or tuple(palette) != old_palette:
        send_tile()
        if page_open:
            send_page()


def pump_messages():
    """Answer Windows messages so the overlay is never flagged 'Not Responding'."""
    if os.name != "nt":
        return
    msg = ctypes.wintypes.MSG()
    user32 = ctypes.windll.user32
    for _ in range(100):  # capped so a message flood can't stall the plugin
        if not user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
            break
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


@app.every(1.0 / 120.0)
def update_audio():
    global audio_level, audio_spectrum, overlay_error_reported, audio_error_reported, spectrum_error_reported, last_music_activity
    global active_audio_device_id, last_audio_device_check

    # Poll at 2 Hz rather than on every render tick. A changed endpoint causes
    # both readers to be recreated, which releases the old WASAPI endpoint.
    poll_now = time.monotonic()
    if poll_now - last_audio_device_check >= 0.5:
        last_audio_device_check = poll_now
        current_device_id = get_default_output_device_id()
        if current_device_id is not None:
            if active_audio_device_id is None:
                active_audio_device_id = current_device_id
            elif current_device_id != active_audio_device_id:
                active_audio_device_id = current_device_id
                app.log("Default playback device changed; restarting audio capture.", "info")
                restart_audio_devices()

    pump_messages()
    now_clock = time.monotonic()
    dt = min(0.05, max(0.001, now_clock - visual["last"]))
    visual["last"] = now_clock
    update_palette_transition(now_clock)
    if audio_meter is not None:
        try:
            level = audio_meter.read()
            attack = 0.55 if level > audio_level else 0.16
            audio_level += (level - audio_level) * attack
        except Exception as exc:
            if not audio_error_reported:
                app.log("Audio meter read failed: " + str(exc), "warn")
                audio_error_reported = True
    if audio_spectrum_capture is not None:
        audio_spectrum = audio_spectrum_capture.spectrum
        if audio_spectrum_capture.error and not spectrum_error_reported:
            app.log("WASAPI spectrum capture failed: " + audio_spectrum_capture.error, "warn")
            spectrum_error_reported = True
        bass_peak = audio_spectrum_capture.bass_peak
        audio_spectrum_capture.bass_peak = 0.0
    else:
        bass_peak = 0.0
    music_active = max(audio_level, max(audio_spectrum, default=0.0)) > 0.03
    if music_active:
        last_music_activity = now_clock
        visual["had_audio"] = True
    silence = max(0.0, now_clock - last_music_activity)
    t = min(1.0, max(0.0, (silence - 3.0) / 2.0))
    target_retract = t * t * (3.0 - 2.0 * t)
    if target_retract >= visual["retract"]:
        visual["retract"] = target_retract
        visual["return_started"] = None
    else:
        if visual.get("return_started") is None:
            visual["return_started"] = now_clock
            visual["return_from"] = visual["retract"]
        progress = min(1.0, (now_clock - visual["return_started"]) / 1.0)
        eased = progress * progress * (3.0 - 2.0 * progress)
        visual["retract"] = max(target_retract, visual["return_from"] * (1.0 - eased))
        if progress >= 1.0:
            visual["return_started"] = None
    band_gain = 0.70 + 0.40 * state["reactivity"]
    halo_gain = 0.6 + 1.2 * state["reactivity"]
    for i, level in enumerate(audio_spectrum):
        if i < 12:
            band_scale = 1.0 + state["bass"] * 0.20
        elif i < 44:
            band_scale = 1.0 + state["vocals"] * 1.0
        else:
            band_scale = 1.0
        target = min(1.0, max(0.0, level * band_gain * band_scale))
        # Release quickly between notes while music continues so the bottom
        # edge bounces, then ease back slowly after playback becomes silent.
        rate = 18.0 if target > smoothed_spectrum[i] else (4.0 if music_active else 1.6)
        smoothed_spectrum[i] += (target - smoothed_spectrum[i]) * min(1.0, dt * rate)
        # The light itself uses the Windows app's own easing: snap up with the sound, ease back down.
        halo_target = min(1.0, max(0.0, level * halo_gain)) if music_active else 0.0
        halo_rate = 60.0 if halo_target > halo_raw[i] else 6.0
        halo_raw[i] += (halo_target - halo_raw[i]) * (1.0 - math.exp(-dt * halo_rate))
    # ...then two passes of a 5-tap blur so the bands merge into soft, flowing blobs.
    _src = halo_raw
    for _pass in range(2):
        _out = [0.0] * 64
        for i in range(64):
            _out[i] = (_src[max(0, i - 2)] + 4.0 * _src[max(0, i - 1)] + 6.0 * _src[i]
                       + 4.0 * _src[min(63, i + 1)] + _src[min(63, i + 2)]) / 16.0
        _src = _out
    halo_spectrum[:] = _src
    bass = sum(smoothed_spectrum[:12]) / 12.0
    onset = max(0.0, max(bass, bass_peak) - visual["slow_bass"])
    visual["slow_bass"] += (max(bass, bass_peak) - visual["slow_bass"]) * min(1.0, dt * 3.5)
    hit = min(1.0, onset * 6.0 * (0.25 + 1.5 * state["bass"]))
    visual["flash"] = max(visual["flash"] * math.exp(-dt * 9.0), hit)
    beat_release = 7.0 if music_active else 2.6
    visual["beat"] = max(visual["beat"] * math.exp(-dt * beat_release), hit)
    visual["body"] += (audio_level - visual["body"]) * min(1.0, dt * 6.0)
    visual["presence"] += (min(1.0, visual["body"] * 4.0) - visual["presence"]) * min(1.0, dt * 3.0)
    drive = min(1.0, max(0.0, 0.35 * visual["body"] * state["reactivity"] * 1.4
                         + 0.65 * visual["beat"] * (0.4 + 0.6 * state["beat_punch"])))
    flow_target = 0.010 + state["speed"] * 2.0 * (0.012 + 0.08 * drive)
    visual["flow_v"] += (flow_target - visual["flow_v"]) * (1.0 - math.exp(-dt * 2.0))
    visual["flow"] = (visual["flow"] + visual["flow_v"] * dt) % 1.0
    if overlay_manager is not None:
        try:
            overlay_manager.render(audio_level, time.monotonic() - started)
            overlay_error_reported = False
        except Exception as exc:
            if not overlay_error_reported:
                app.log("Edge overlay frame failed: " + str(exc), "error")
                overlay_error_reported = True
    if page_open and display_menu_open:
        elapsed = now_clock - display_menu_animation["started"]
        if elapsed < 0.35 and now_clock - display_menu_animation["last"] > 0.05:
            display_menu_animation["last"] = now_clock
            send_page()
    if page_open:
        update_audio.page_tick = getattr(update_audio, "page_tick", 0) + 1
        if update_audio.page_tick % 15 == 0 and not active_sliders:
            send_page()


active_audio_device_id = get_default_output_device_id()
try:
    audio_meter = SystemAudioMeter()
except Exception as exc:
    app.log("Windows output meter unavailable: " + str(exc), "error")
try:
    audio_spectrum_capture = LoopbackSpectrumCapture()
    audio_spectrum_capture.start()
except Exception as exc:
    app.log("WASAPI spectrum capture unavailable: " + str(exc), "warn")
overlay_manager = None
try:
    overlay_manager = EdgeOverlayManager()
except Exception as exc:
    app.log("Desktop edge overlay unavailable: " + str(exc), "error")
scan_windows()
send_tile()
send_page()
app.run()
