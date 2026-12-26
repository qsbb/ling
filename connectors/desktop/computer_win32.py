"""Physical pixels, local takeover and foreground Windows input, without a clipboard."""

from __future__ import annotations

import ctypes as ct
import threading
from collections.abc import Callable
from ctypes import wintypes as wt
from itertools import pairwise

from PIL import Image

from connectors.desktop.computer_surface import NotCalled, Partial, Unavailable, segment
from connectors.desktop.windows import WindowsNotepad, _bind
from ling.contracts import computer_use as c

LONG, DWORD, WORD = ct.c_int32, ct.c_uint32, ct.c_uint16


class _Mouse(ct.Structure):
    _fields_ = [
        ("dx", LONG),
        ("dy", LONG),
        ("data", DWORD),
        ("flags", DWORD),
        ("time", DWORD),
        ("extra", ct.c_size_t),
    ]


class _Key(ct.Structure):
    _fields_ = [
        ("vk", WORD),
        ("scan", WORD),
        ("flags", DWORD),
        ("time", DWORD),
        ("extra", ct.c_size_t),
    ]


class _Body(ct.Union):
    _fields_ = [("mouse", _Mouse), ("key", _Key)]


class _Input(ct.Structure):
    _fields_ = [("kind", DWORD), ("body", _Body)]


class _Last(ct.Structure):
    _fields_ = [("size", DWORD), ("tick", DWORD)]


class _Bitmap(ct.Structure):
    _fields_ = [
        ("size", DWORD),
        ("width", LONG),
        ("height", LONG),
        ("planes", WORD),
        ("depth", WORD),
        ("compression", DWORD),
        ("image_bytes", DWORD),
        ("xppm", LONG),
        ("yppm", LONG),
        ("colors", DWORD),
        ("important", DWORD),
    ]


VK = {
    "Enter": 13,
    "Escape": 27,
    "Tab": 9,
    "Space": 32,
    "Backspace": 8,
    "Delete": 46,
    "Home": 36,
    "End": 35,
    "Left": 37,
    "Up": 38,
    "Right": 39,
    "Down": 40,
    "PageUp": 33,
    "PageDown": 34,
    "Ctrl": 17,
    "Shift": 16,
    "A": 65,
    "Z": 90,
    "Y": 89,
    "S": 83,
}


def absolute(value: int, origin: int, length: int) -> int:
    if not origin <= value < origin + length:
        raise NotCalled
    # Windows maps [0, 65535] over the entire virtual monitor area.
    return min(65535, ((value - origin) * 65536 + 32768) // length)


def key_event(vk: int, *, scan=0, up=False) -> _Input:
    flags = (2 if up else 0) | (4 if scan else 0) | (1 if 33 <= vk <= 46 else 0)
    return _Input(1, _Body(key=_Key(vk, scan, flags, 0, 0)))


def mouse(flags: int, dx=0, dy=0, data=0) -> _Input:
    return _Input(0, _Body(mouse=_Mouse(dx, dy, data, flags, 0, 0)))


class Native:
    def __init__(self):
        dll = getattr(ct, "WinDLL", None)
        if not dll:
            raise OSError("Windows desktop required")
        user, gdi = dll("user32", use_last_error=True), dll("gdi32", use_last_error=True)
        self.session = WindowsNotepad()
        self.dpi = _bind(user, "SetThreadDpiAwarenessContext", wt.HANDLE, wt.HANDLE)
        self.foreground = _bind(user, "GetForegroundWindow", wt.HWND)
        self.top = _bind(user, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
        self.activate = _bind(user, "SetForegroundWindow", wt.BOOL, wt.HWND)
        self.visible = _bind(user, "IsWindowVisible", wt.BOOL, wt.HWND)
        self.minimized = _bind(user, "IsIconic", wt.BOOL, wt.HWND)
        self.rect = _bind(user, "GetWindowRect", wt.BOOL, wt.HWND, ct.POINTER(wt.RECT))
        self.hit = _bind(user, "WindowFromPoint", wt.HWND, wt.POINT)
        self.metric = _bind(user, "GetSystemMetrics", ct.c_int, ct.c_int)
        self.last = _bind(user, "GetLastInputInfo", wt.BOOL, ct.POINTER(_Last))
        self.pressed = _bind(user, "GetAsyncKeyState", wt.SHORT, ct.c_int)
        self.ticks = _bind(dll("kernel32"), "GetTickCount", DWORD)
        self.send = _bind(user, "SendInput", wt.UINT, wt.UINT, ct.POINTER(_Input), ct.c_int)
        self.print_window = _bind(user, "PrintWindow", wt.BOOL, wt.HWND, wt.HDC, wt.UINT)
        self.memory_dc = _bind(gdi, "CreateCompatibleDC", wt.HDC, wt.HDC)
        self.delete_dc = _bind(gdi, "DeleteDC", wt.BOOL, wt.HDC)
        self.select = _bind(gdi, "SelectObject", wt.HANDLE, wt.HDC, wt.HANDLE)
        self.delete = _bind(gdi, "DeleteObject", wt.BOOL, wt.HANDLE)
        self.bitmap = _bind(
            gdi,
            "CreateDIBSection",
            wt.HANDLE,
            wt.HDC,
            ct.POINTER(_Bitmap),
            wt.UINT,
            ct.POINTER(ct.c_void_p),
            wt.HANDLE,
            DWORD,
        )
        self._lock = threading.RLock()
        self._active = self._taken = False
        self._last = self._ours = 0

    def physical_thread(self) -> None:
        if not self.dpi(ct.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            raise Unavailable

    def available(self) -> bool:
        return self.session.ready()

    def _input_time(self) -> int:
        info = _Last(ct.sizeof(_Last), 0)
        if not self.last(ct.byref(info)):
            self._taken = True
        return int(info.tick)

    def monitor(self, active: bool):
        with self._lock:
            if active and not self._active:
                self._last = self._input_time()
            self._active = active

    def taken(self) -> bool:
        # Only check two handover keys and the OS idle counter, never record keystrokes.
        with self._lock:
            tick = self._input_time()
            if self.pressed(0x77) & 0x8000:  # F8
                self._taken = True
            elif self.pressed(0x78) & 0x8000 and not self._active:  # F9
                self._taken = False
            elif self._active and tick not in (self._last, self._ours):
                self._taken = True
            self._last = tick
            return self._taken

    def geometry(self, handle: int) -> tuple[int, int, int, int]:
        rect = wt.RECT()
        if (
            not self.visible(handle)
            or self.minimized(handle)
            or not self.rect(handle, ct.byref(rect))
        ):
            raise Unavailable("target_changed")
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if min(w, h) <= 0:
            raise Unavailable("target_changed")
        return rect.left, rect.top, w, h

    def capture(self, handle: int) -> tuple[Image.Image, tuple[int, int]]:
        """Print the specific window into an empty bitmap. No desktop rectangle fallback."""
        x, y, width, height = self.geometry(handle)
        if width * height > 4 * c.MAX_PIXELS:
            raise Unavailable("capture_failed")
        dc = self.memory_dc(None)
        if not dc:
            raise Unavailable("capture_failed")
        dib = previous = None
        try:
            info = _Bitmap(ct.sizeof(_Bitmap), width, -height, 1, 32)
            pixels = ct.c_void_p()
            dib = self.bitmap(dc, ct.byref(info), 0, ct.byref(pixels), None, 0)
            if not dib or not pixels:
                raise Unavailable("capture_failed")
            previous = self.select(dc, dib)
            if not previous or not self.print_window(handle, dc, 2):
                raise Unavailable("capture_failed")
            data = ct.string_at(pixels, width * height * 4)
            image = Image.frombytes("RGB", (width, height), data, "raw", "BGRX")
            if not image.getbbox():
                raise Unavailable("capture_failed")
            if self.geometry(handle) != (x, y, width, height):
                raise Unavailable("target_changed")
            return image, (x, y)
        finally:
            if previous:
                self.select(dc, previous)
            if dib:
                self.delete(dib)
            self.delete_dc(dc)

    def _send(self, events: list[_Input]) -> int:
        with self._lock:
            stamp = self.ticks()
            self._ours = stamp
            for event in events:
                if event.kind:
                    event.body.key.time = stamp
                else:
                    event.body.mouse.time = stamp
            array = (_Input * len(events))(*events)
            return int(self.send(len(events), array, ct.sizeof(_Input)))

    def ready_for_input(self, handle: int) -> bool:
        return self.foreground() == handle and not any(
            self.pressed(code) & 0x8000 for code in (1, 2, 4, 16, 17, 18, 91, 92)
        )

    def _keys(self, pairs: list[tuple[_Input, _Input]]) -> None:
        down, up = zip(*pairs, strict=True)
        sent = self._send([*down, *reversed(up)])
        if sent != len(pairs) * 2:
            remaining = min(sent, len(pairs) * 2 - sent)
            if remaining > 0:
                self._send(list(reversed(up[:remaining])))
            raise Partial

    def keys(self, handle: int, action: c.Edit | c.Key, allowed: Callable[[], bool]):
        if isinstance(action, c.Key):
            if not allowed() or not self.ready_for_input(handle):
                raise NotCalled
            codes = [VK[k] for k in action.key.split("+")]
            self._keys([(key_event(k), key_event(k, up=True)) for k in codes])
            return
        if not action.text or any(ord(char) < 32 for char in action.text):
            raise NotCalled
        for index, char in enumerate(action.text):
            if not allowed() or not self.ready_for_input(handle):
                if index:
                    raise Partial
                raise NotCalled
            # Keep both UTF-16 units of a supplementary character in a single
            # SendInput call. The next character needs a new focus / IME check.
            raw = char.encode("utf-16-le")
            events: list[_Input] = []
            for start in range(0, len(raw), 2):
                unit = int.from_bytes(raw[start : start + 2], "little")
                events.extend((key_event(0, scan=unit), key_event(0, scan=unit, up=True)))
            sent = self._send(events)
            if sent != len(events):
                # Never complete a partially inserted character in a new focus.
                if sent % 2:
                    self._send([events[sent]])
                raise Partial

    def pointer(
        self,
        handle: int,
        action: c.Click | c.Drag | c.Scroll,
        points: list[tuple[int, int]],
        allowed: Callable[[], bool],
    ) -> None:
        if not self.ready_for_input(handle):
            raise NotCalled
        # SM_X/Y/CX/CYVIRTUALSCREEN include negative screen origins.
        x0, y0, width, height = (self.metric(index) for index in (76, 77, 78, 79))

        def check(x, y):
            if self.top(self.hit(wt.POINT(x, y)), 2) != handle:
                raise NotCalled

        def move(x, y):
            check(x, y)
            return mouse(0xC001, absolute(x, x0, width), absolute(y, y0, height))

        def clear(start, end):
            absolute(end[0], x0, width)
            absolute(end[1], y0, height)
            for x, y in segment(start, end):
                check(x, y)

        # Crossing another window or a monitor gap between waypoints also matters.
        for start, end in pairwise(points):
            if not allowed():
                raise NotCalled
            clear(start, end)
        first = move(*points[0])
        if not allowed() or not self.ready_for_input(handle):
            raise NotCalled
        if isinstance(action, c.Scroll):
            if self._send([first, mouse(0x0800, data=action.ticks * 120)]) != 2:
                raise Partial
            return
        down, up = (8, 16) if isinstance(action, c.Click) and action.button == "right" else (2, 4)
        if isinstance(action, c.Click):
            count = self._send([first, mouse(down), mouse(up)])
            if count == 2:
                self._send([mouse(up)])
            if count != 3:
                raise Partial
            return
        if self._send([first, mouse(down)]) != 2:
            raise Partial
        try:
            for start, end in pairwise(points):
                try:
                    clear(start, end)
                    if not allowed() or self.foreground() != handle:
                        raise Partial
                    if self._send([move(*end)]) != 1:
                        raise Partial
                except NotCalled as exc:
                    raise Partial from exc
        finally:
            if self._send([mouse(up)]) != 1:
                raise Partial
