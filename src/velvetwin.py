# -*- coding: utf-8 -*-
# Owns the Velvet window's chrome: no titlebar, no resize, no min/max.
#
# Edge draws its own titlebar for --app windows and gets confused when we
# only remove *some* styles (it can even collapse the window to a tiny
# placeholder) - so we take the whole thing off in one go: caption, resize
# border, minimize and maximize boxes. The page supplies its own close
# button and the drag band instead, and we keep the client area the same
# size the window had, so nothing jumps.
import ctypes
import os
import threading
import time

if os.name == "nt":
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_MINIMIZEBOX = 0x00020000
    WS_MAXIMIZEBOX = 0x00010000
    STRIP = WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_FRAMECHANGED = 0x0020
    SW_HIDE = 0
    SW_SHOW = 5
    SW_MINIMIZE = 6
    SW_RESTORE = 9
    WM_CLOSE = 0x0010
    WM_NCLBUTTONDOWN = 0x00A1
    HTCAPTION = 2


class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _user32():
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetWindowLongW.argtypes = (ctypes.c_void_p, ctypes.c_int)
    u32.GetWindowLongW.restype = ctypes.c_long
    u32.SetWindowLongW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_long)
    u32.SetWindowLongW.restype = ctypes.c_long
    u32.GetWindowRect.argtypes = (ctypes.c_void_p, ctypes.POINTER(_RECT))
    u32.GetClientRect.argtypes = (ctypes.c_void_p, ctypes.POINTER(_RECT))
    u32.SetWindowPos.argtypes = (ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint)
    u32.PostMessageW.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t)
    u32.ShowWindow.argtypes = (ctypes.c_void_p, ctypes.c_int)
    u32.IsIconic.argtypes = (ctypes.c_void_p,)
    u32.IsIconic.restype = ctypes.c_bool
    return u32


def _outer(u32, hwnd):
    rc = _RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(rc))
    return rc.right - rc.left, rc.bottom - rc.top


def _client(u32, hwnd):
    rc = _RECT()
    u32.GetClientRect(hwnd, ctypes.byref(rc))
    return rc.right - rc.left, rc.bottom - rc.top


_DWMWA_BORDER_COLOR = 34
_DWMWA_COLOR_NONE = 0xFFFFFFFE      # Windows 11 draws a light border on borderless windows — make it go away
_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
# COLORREF is 0x00BBGGRR: velvet bar (rgb 24, 10, 8) and warm light text
_CAPTION_REF = 0x00080A18
_TEXT_REF = 0xF5ECFD


def _kill_border(u32, hwnd):
    """Every DWM surface that could show up light gets velveted: the 1px
    border, the caption and the caption text. Cheap calls, safe to repeat."""
    try:
        dwm = ctypes.WinDLL("dwmapi")
        none_val = ctypes.c_uint(_DWMWA_COLOR_NONE)
        dwm.DwmSetWindowAttribute(wt_h(hwnd), _DWMWA_BORDER_COLOR, ctypes.byref(none_val), 4)
        dark_val = ctypes.c_int(1)
        dwm.DwmSetWindowAttribute(wt_h(hwnd), _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark_val), 4)
        cap_val = ctypes.c_uint(_CAPTION_REF)
        dwm.DwmSetWindowAttribute(wt_h(hwnd), _DWMWA_CAPTION_COLOR, ctypes.byref(cap_val), 4)
        txt_val = ctypes.c_uint(_TEXT_REF)
        dwm.DwmSetWindowAttribute(wt_h(hwnd), _DWMWA_TEXT_COLOR, ctypes.byref(txt_val), 4)
    except Exception:
        pass


# ---- the belt-and-braces fix for white edges ---------------------------
# Stripping the styles alone isn't enough: Edge quietly re-adds WS_CAPTION
# now and then, and for a blink the OS paints its white titlebar again (or
# worse, keeps it if our watcher misses the tick). So we also intercept
# WM_NCCALCSIZE on the window itself: "no, there is no non-client area".
# Whatever Edge does with the styles, nothing frame-like can ever be
# painted, and the page fills the window edge to edge.
_WNDPROC = None
_OLD_PROCS = {}                                # hwnd -> previous proc pointer
_PROC_REF = None                               # keep the trampoline alive


def eat_frame(hwnd):
    """Subclass the window so WM_NCCALCSIZE reports zero frame. Once."""
    global _WNDPROC, _PROC_REF
    if hwnd in _OLD_PROCS:
        return True
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    ptr_w = ctypes.c_void_p
    u32.GetWindowLongPtrW.argtypes = (ptr_w, ctypes.c_int)
    u32.GetWindowLongPtrW.restype = ctypes.c_longlong
    u32.SetWindowLongPtrW.argtypes = (ptr_w, ctypes.c_int, ctypes.c_longlong)
    u32.SetWindowLongPtrW.restype = ctypes.c_longlong
    u32.CallWindowProcW.argtypes = (ctypes.c_longlong, ptr_w, ctypes.c_uint,
                                    ctypes.c_size_t, ctypes.c_ssize_t)
    u32.CallWindowProcW.restype = ctypes.c_longlong
    if _WNDPROC is None:
        _WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, ptr_w, ctypes.c_uint,
                                      ctypes.c_size_t, ctypes.c_ssize_t)

        def _proc(h, msg, wp, lp):
            if msg == 0x0083 and wp:            # WM_NCCALCSIZE with a new size: no frame
                return 0
            return u32.CallWindowProcW(_OLD_PROCS.get(h, 0), h, msg, wp, lp)
        _PROC_REF = _WNDPROC(_proc)
    prev = u32.GetWindowLongPtrW(wt_h(hwnd), -4)          # GWLP_WNDPROC
    if not prev:
        return False
    _OLD_PROCS[wt_h(hwnd)] = prev
    u32.SetWindowLongPtrW(wt_h(hwnd), -4, ctypes.cast(_PROC_REF, ctypes.c_void_p).value)
    return True


def wt_h(hwnd):
    return ctypes.c_void_p(hwnd)


def lock(hwnd):
    """Take the whole titlebar off. Returns (w, h) outer size to guard, or None."""
    u32 = _user32()
    style = u32.GetWindowLongW(hwnd, GWL_STYLE)
    if not style:
        return None
    if not (style & STRIP):
        return _outer(u32, hwnd)                 # already clean, just report the size
    old_w, old_h = _client(u32, hwnd)
    ow, oh = _outer(u32, hwnd)
    u32.SetWindowLongW(hwnd, GWL_STYLE, style & ~STRIP)
    u32.SetWindowPos(hwnd, None, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOZORDER | SWP_FRAMECHANGED)
    # the frame used to eat some of the window - give that space back to the
    # page so it keeps the exact same on-screen layout as before
    new_w, new_h = _client(u32, hwnd)
    dw, dh = old_w - new_w, old_h - new_h
    if dw or dh:
        u32.SetWindowPos(hwnd, None, 0, 0, ow + dw, oh + dh, SWP_NOMOVE | SWP_NOZORDER)
    _kill_border(u32, hwnd)
    eat_frame(hwnd)                       # no frame can be painted, ever, even if Edge re-adds styles
    return _outer(u32, hwnd)


def _animate_open(hwnd):
    """Opener: the window is already stripped and sized while hidden, so fading it in
    with the OS's own AnimateWindow looks exactly like a native app window appearing —
    the clean fade Acrux's window had, with no URL bar and no step-by-step stretching.
    The loading splash on the page finishes the welcome inside."""
    u32 = _user32()
    u32.AnimateWindow.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.c_ulong)
    u32.AnimateWindow.restype = ctypes.c_bool
    AW_ACTIVATE, AW_BLEND = 0x00020000, 0x00080000
    if not u32.AnimateWindow(hwnd, 220, AW_ACTIVATE | AW_BLEND):    # 실패하면 그냥 나타나게
        u32.ShowWindow(hwnd, SW_SHOW)


def drag(hwnd):
    """Called the moment the page presses a drag band -> native move loop."""
    _user32().PostMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)
    return True


def close(hwnd):
    _user32().PostMessageW(hwnd, WM_CLOSE, 0, 0)
    return True


def _errlog(msg):
    pass   # debugging hook, kept off by default


def watch(alive=lambda: True, grace=6.0, min_w=600, min_h=350, fit=None):
    """Keep the chromeless window healthy for as long as the app runs.

    - any size change after the first seconds gets snapped back (nobody can
      resize it, but Edge itself sometimes tries)
    - if the window somehow ends up minimized, it pops back after a moment
      (there is no minimize button for a reason)
    - `fit` (w, h): if a window shows up too small (Edge hiccup), put it at
      this size instead of trusting whatever it woke up as
    """
    if os.name != "nt":
        return
    try:
        import winicon
        finder = winicon.find_windows
        resizer = winicon.fit_window
    except Exception:
        def finder():
            return []
        def resizer(hwnd, w, h):
            pass
    seen = {}    # hwnd -> (guarded (w,h) or None while waiting, first_seen_ts)
    started = time.time()

    def run():
        while alive():
            now = time.time()
            try:
                u32 = _user32()
                for h in finder():
                    if h not in seen:
                        # first touch: the window just appeared and Edge is still drawing its
                        # URL titlebar on it — hide, take the chrome off, then open it nicely
                        try:
                            u32.ShowWindow(h, SW_HIDE)
                            lock(h)
                            if fit:
                                resizer(h, *fit)                 # final size while still hidden
                            try:
                                import winicon
                                winicon.set_app_id(h)
                                cur = winicon.current()
                                if cur:
                                    winicon.set_icon(h, cur)
                            except Exception:
                                pass
                            _animate_open(h)                     # fade in like a native window
                        except Exception:
                            try:
                                u32.ShowWindow(h, SW_SHOW)       # whatever went wrong, show it
                            except Exception:
                                pass
                        seen[h] = (tuple(fit) if fit else None, now)
                        continue
                    size, t0 = seen[h]
                    if u32.IsIconic(h):
                        u32.ShowWindow(h, SW_RESTORE)
                        continue
                    w, hh = _outer(u32, h)
                    if u32.GetWindowLongW(h, GWL_STYLE) & STRIP:
                        lock(h)               # Edge re-added the titlebar styles — strip again right away
                        w, hh = _outer(u32, h)
                    _kill_border(u32, h)          # keep the border off (Chromium resets it now and then)
                    # first seconds: Edge keeps re-applying its own idea of the
                    # size, so we just keep re-asserting ours until it gives up
                    if size and now - t0 < grace and (w, hh) != size:
                        if fit:
                            resizer(h, *fit)
                        continue
                    if size is None or w < min_w or hh < min_h:
                        if fit and (w < min_w or hh < min_h) and w and hh:
                            u32.ShowWindow(h, SW_RESTORE)
                            resizer(h, *fit)
                            continue
                        if size is None and w >= min_w and hh >= min_h:
                            seen[h] = ((w, hh), now)      # no fit hint: guard whatever we got
                        continue
                    if (w, hh) != size:
                        if now - t0 < grace:
                            seen[h] = ((w, hh), t0)      # still settling (dpi, fonts, ...)
                        else:
                            u32.SetWindowPos(h, None, 0, 0, size[0], size[1],
                                             SWP_NOMOVE | SWP_NOZORDER)
            except Exception:
                pass
            # right after startup a fast tick matters: every 1.5s the window could sit
            # there showing Edge's own URL titlebar. Once it's been tamed, slow down.
            time.sleep(0.25 if now - started < 20 else 1.5)

    threading.Thread(target=run, daemon=True).start()
