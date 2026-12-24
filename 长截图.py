# -*- coding: utf-8 -*-
"""
长截图工具（Windows）
------------------------------------------------------------
用法：
  1. 双击桌面上的「长截图工具」
  2. 点「开始长截图（自动滚动）」，拖动鼠标框选要截的区域
  3. 工具自动向下滚动鼠标滚轮，把每一屏拼成一张长图
  4. 自动保存到 用户目录/Pictures/Screenshots（可在主界面修改保存目录）

也支持「手动滚动模式」：自己慢慢滚轮，按 Esc 结束并自动拼接保存。

命令行（调试 / 自检用）：
  python 长截图.py --region=x,y,w,h --output=out.png [--notches=1] [--trim-right=0] [--mode=auto]
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import datetime
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback

import cv2
import numpy as np
from PIL import Image, ImageGrab

def _get_app_dir():
    """配置文件写在哪里：源码运行时在脚本旁边，打包成 exe 后在 exe 旁边。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _get_resource_dir():
    """只读资源（图标等）在哪里：PyInstaller 单文件模式下资源被解压到 _MEIPASS。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return _get_app_dir()


APP_DIR = _get_app_dir()
RESOURCE_DIR = _get_resource_dir()
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
_ICON_CANDIDATES = (
    os.path.join(RESOURCE_DIR, "app.ico"),
    os.path.join(APP_DIR, "app.ico"),
)
ICON_PATH = next((p for p in _ICON_CANDIDATES if os.path.exists(p)), _ICON_CANDIDATES[-1])
DEFAULT_SAVE_DIR = os.path.join(os.path.expanduser("~"), "Pictures", "Screenshots")
MAX_HEIGHT = 36000  # 最大拼接高度（像素）

# ---------------- DPI 与 Win32 API ----------------
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # 每显示器 DPI 感知，坐标=物理像素
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.mouse_event.argtypes = [wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_void_p]
user32.mouse_event.restype = None
user32.WindowFromPoint.argtypes = [wt.POINT]
user32.WindowFromPoint.restype = wt.HWND
user32.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
user32.GetAncestor.restype = wt.HWND
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.restype = wt.BOOL
user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.SetWindowPos.restype = wt.BOOL

VK_ESCAPE = 0x1B
MOUSEEVENTF_WHEEL = 0x0800

for _s in (sys.stdout, sys.stderr):
    try:
        if _s is not None:
            _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def get_virtual_screen():
    """返回整个虚拟桌面（含多屏）的 x, y, w, h"""
    vx = user32.GetSystemMetrics(76)
    vy = user32.GetSystemMetrics(77)
    vw = user32.GetSystemMetrics(78)
    vh = user32.GetSystemMetrics(79)
    return vx, vy, vw, vh


def focus_window_at(x, y):
    """把鼠标移到 (x, y)，并把该位置所在的顶层窗口切到前台，保证滚轮生效"""
    try:
        user32.SetCursorPos(int(x), int(y))
        pt = wt.POINT(int(x), int(y))
        hwnd = user32.WindowFromPoint(pt)
        if hwnd:
            root = user32.GetAncestor(hwnd, 2)  # GA_ROOT
            if root:
                user32.SetForegroundWindow(root)
    except Exception:
        pass


def send_wheel(notches):
    """发送鼠标滚轮：notches 为正数表示向下滚动"""
    delta = -120 * int(notches)
    user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_uint(delta & 0xFFFFFFFF), None)


# ---------------- 抓屏与拼接核心 ----------------
def grab_region(region):
    """抓取屏幕区域，返回 RGB numpy 数组 (H, W, 3)"""
    x, y, w, h = region
    im = ImageGrab.grab(bbox=(int(x), int(y), int(x + w), int(y + h)), all_screens=True)
    return np.array(im.convert("RGB"))


def find_shift(prev_gray, cur_gray, exclude_right=30):
    """
    在上一帧里取底部的条带做模板，在当前帧里找它移动到了哪里。
    返回 (delta, score)：delta 为画面向上移动的像素数（即新滚出的高度），score 为相似度 0~1。
    """
    h, w = cur_gray.shape[:2]
    if prev_gray.shape[:2] != (h, w):
        return None, 0.0
    wm = w - exclude_right
    if wm < 80:
        wm = w
    k = max(36, min(int(h * 0.30), 220))
    k = min(k, h - 8)
    if k < 8:
        return None, 0.0
    img = np.ascontiguousarray(cur_gray[:, :wm]).astype(np.float32)

    best_delta, best_score = None, 0.0
    # 优先用上一帧最底部的条带；若底部有动画/悬浮按钮，再试中下部的条带
    starts = [h - k]
    if h - 2 * k >= 0:
        starts.append(h - 2 * k)
    for s in starts:
        tmpl = np.ascontiguousarray(prev_gray[s:s + k, :wm]).astype(np.float32)
        if float(tmpl.std()) < 1.5:  # 纯色条带无法匹配
            continue
        try:
            res = cv2.matchTemplate(img, tmpl, cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = cv2.minMaxLoc(res)
        except cv2.error:
            continue
        delta = s - max_loc[1]
        if 0 < delta < h and max_val > best_score:
            best_delta, best_score = int(delta), float(max_val)
    return best_delta, best_score


class Stitcher:
    """逐帧拼接器：把有重叠的连续画面拼成一张长图"""

    def __init__(self, region, trim_right=0, threshold=0.88, max_height=MAX_HEIGHT):
        self.region = region
        self.trim_right = max(0, int(trim_right))
        self.threshold = threshold
        self.max_height = max_height
        self.parts = []
        self.total_h = 0
        self.prev_frame = None
        self.prev_gray = None
        self.capped = False

    def _crop_output(self, frame):
        if self.trim_right > 0 and frame.shape[1] - self.trim_right > 50:
            return frame[:, : frame.shape[1] - self.trim_right]
        return frame

    def add_first(self, frame):
        piece = self._crop_output(frame)
        if piece.shape[0] > self.max_height:
            piece = piece[: self.max_height]
            self.capped = True
        self.parts = [piece.copy()]
        self.total_h = piece.shape[0]
        self.prev_frame = frame
        self.prev_gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        return "first", piece.shape[0], 1.0

    def add(self, frame):
        """
        加入一帧。返回 (状态, 新增高度, 匹配得分)
        状态：first / appended / bottom（画面没动）/ nomatch（没找到重叠）/ capped（达到最大高度）
        """
        if self.prev_frame is None:
            return self.add_first(frame)
        if frame.shape != self.prev_frame.shape:
            return "nomatch", 0, 0.0
        if self.total_h >= self.max_height:
            self.capped = True
            return "capped", 0, 1.0
        gray = cv2.cvtColor(frame, cv2.COLOR_RGB2GRAY)
        if np.array_equal(gray, self.prev_gray):
            return "bottom", 0, 1.0
        delta, score = find_shift(self.prev_gray, gray, exclude_right=30)
        if delta is None or score < self.threshold or delta <= 0 or delta >= frame.shape[0]:
            return "nomatch", 0, score
        # 当前帧最底部 delta 行就是新滚出来的内容
        start = frame.shape[0] - delta
        piece = self._crop_output(frame[start:])
        room = self.max_height - self.total_h
        if piece.shape[0] > room:
            piece = piece[:room]
            self.capped = True
        self.parts.append(piece.copy())
        self.total_h += piece.shape[0]
        self.prev_frame = frame
        self.prev_gray = gray
        if self.capped:
            return "capped", piece.shape[0], score
        return "appended", piece.shape[0], score

    def result(self):
        if not self.parts:
            return None
        if len(self.parts) == 1:
            img = self.parts[0].copy()
        else:
            img = np.concatenate(self.parts, axis=0)
        return Image.fromarray(img)


def wait_for_scroll(region, prev, first_timeout=1.1, stable_timeout=1.2, interval=0.09):
    """
    发完滚轮后等待画面停稳：
    - 在 first_timeout 内画面一直没变化 → 返回 None（到底了 / 不可滚动）
    - 画面变化后，连续两次采样一致（约 0.18s 不变）→ 认为停稳，返回稳定帧
    """
    t0 = time.time()
    moved = None
    while time.time() - t0 < first_timeout:
        time.sleep(interval)
        cur = grab_region(region)
        if not np.array_equal(cur, prev):
            moved = cur
            break
    if moved is None:
        return None
    t0 = time.time()
    last = moved
    stable = 0
    while time.time() - t0 < stable_timeout:
        time.sleep(interval)
        cur = grab_region(region)
        if np.array_equal(cur, last):
            stable += 1
            if stable >= 2:
                return cur
        else:
            stable = 0
            last = cur
    return last


def run_auto(region, stitcher, notches=1, stop_check=None, on_event=None, max_frames=800, max_seconds=300):
    """自动滚动模式：循环发送滚轮 → 等画面停稳 → 拼接，直到到底或按 Esc"""
    x, y, w, h = region
    cx, cy = x + w // 2, y + h // 2
    focus_window_at(cx, cy)
    time.sleep(0.25)
    first = grab_region(region)
    stitcher.add_first(first)
    if on_event:
        on_event(1, stitcher.total_h, None)
    prev = first
    frames = 1
    reason = "已滚动到底部"
    t_start = time.time()
    while frames < max_frames:
        if stop_check and stop_check():
            reason = "已手动结束（Esc）"
            break
        if time.time() - t_start > max_seconds:
            reason = "已达到时间上限，自动结束"
            break
        if stitcher.total_h >= stitcher.max_height:
            reason = "已达到最大长度上限（%d px）" % stitcher.max_height
            break
        send_wheel(notches)
        cur = wait_for_scroll(region, prev)
        if cur is None:
            reason = "画面不再变化（已到底部，或该区域不可滚动）"
            break
        status, added, score = stitcher.add(cur)
        if status == "nomatch":
            time.sleep(0.25)
            cur2 = grab_region(region)
            status, added, score = stitcher.add(cur2)
            if status == "nomatch":
                reason = "未能识别相邻画面的重叠部分（可能单次滚动幅度过大或页面在播放动画），已保存已截取的部分"
                break
            cur = cur2
        frames += 1
        if status == "bottom":
            reason = "已滚动到底部"
            break
        if status == "capped":
            reason = "已达到最大长度上限（%d px）" % stitcher.max_height
            break
        prev = cur
        if on_event:
            on_event(frames, stitcher.total_h, None)
    return reason


def run_manual(region, stitcher, stop_check=None, on_event=None, interval=0.18, max_seconds=600):
    """手动滚动模式：用户自己滚轮，工具持续抓帧，识别到新内容就拼接；按 Esc 结束"""
    x, y, w, h = region
    cx, cy = x + w // 2, y + h // 2
    focus_window_at(cx, cy)
    time.sleep(0.25)
    first = grab_region(region)
    stitcher.add_first(first)
    frames = 1
    if on_event:
        on_event(frames, stitcher.total_h, None)
    t_start = time.time()
    reason = "已手动结束（Esc）"
    miss_streak = 0
    hint = None
    while time.time() - t_start < max_seconds:
        if stop_check and stop_check():
            break
        if stitcher.total_h >= stitcher.max_height:
            reason = "已达到最大长度上限（%d px）" % stitcher.max_height
            break
        time.sleep(interval)
        cur = grab_region(region)
        status, added, score = stitcher.add(cur)
        if status == "appended":
            frames += 1
            miss_streak = 0
            hint = None
            if on_event:
                on_event(frames, stitcher.total_h, hint)
        elif status == "capped":
            reason = "已达到最大长度上限（%d px）" % stitcher.max_height
            break
        elif status == "nomatch":
            miss_streak += 1
            if miss_streak >= 8 and hint is None:
                hint = "滚动有点快，没对上重叠区，请慢一点滚动"
                if on_event:
                    on_event(frames, stitcher.total_h, hint)
    return reason


# ---------------- 保存与剪贴板 ----------------
def next_save_path(save_dir, prefix="长截图"):
    os.makedirs(save_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    p = os.path.join(save_dir, "%s_%s.png" % (prefix, ts))
    i = 1
    while os.path.exists(p):
        p = os.path.join(save_dir, "%s_%s_%d.png" % (prefix, ts, i))
        i += 1
    return p


def save_image(img, save_dir, path=None):
    if path is None:
        path = next_save_path(save_dir)
    else:
        d = os.path.dirname(os.path.abspath(path))
        if d:
            os.makedirs(d, exist_ok=True)
    img.save(path, "PNG", compress_level=6)
    return path


def copy_image_to_clipboard(img):
    """把 PIL 图片放进 Windows 剪贴板（CF_DIB）"""
    out = io.BytesIO()
    img.convert("RGB").save(out, "BMP")
    data = out.getvalue()[14:]  # 去掉 BMP 文件头，保留 DIB 数据
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wt.BOOL
    user32.EmptyClipboard.restype = wt.BOOL
    user32.CloseClipboard.restype = wt.BOOL
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p

    opened = False
    for _ in range(12):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        raise RuntimeError("无法打开剪贴板")
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(0x0002, len(data))
        ptr = kernel32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(8, h):  # CF_DIB = 8
            kernel32.GlobalFree(h)
            raise RuntimeError("写入剪贴板失败")
    finally:
        user32.CloseClipboard()


# ---------------- 全局快捷键 & 系统托盘 ----------------
WM_HOTKEY = 0x0312
WM_APP = 0x8000
WM_TRAY_ICON = WM_APP + 1
WM_APP_CMD = WM_APP + 2
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CLOSE = 0x0010
WM_DESTROY = 0x0002
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 1, 2, 4, 0x10
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 1, 2, 4, 8, 0x4000
HOTKEY_ID = 0xB501
TRAY_UID = 1
DEFAULT_HOTKEY = "Ctrl+Alt+S"

_FKEY_MAP = {"F%d" % _i: 0x6F + _i for _i in range(1, 13)}
KEY_VK = {
    "Backspace": 0x08, "Tab": 0x09, "Enter": 0x0D, "Pause": 0x13, "Space": 0x20,
    "PageUp": 0x21, "PageDown": 0x22, "End": 0x23, "Home": 0x24,
    "Left": 0x25, "Up": 0x26, "Right": 0x27, "Down": 0x28,
    "Insert": 0x2D, "Delete": 0x2E, "ScrollLock": 0x91,
}
KEY_VK.update(_FKEY_MAP)
for _c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789":
    KEY_VK[_c] = ord(_c)
_CANON_KEY = {_k.lower(): _k for _k in KEY_VK}


def normalize_hotkey(spec):
    """
    解析快捷键字符串，例如 'Ctrl+Alt+S' → (mods, vk, 'Ctrl+Alt+S')。
    至少需要一个修饰键（Ctrl/Alt/Shift/Win），不支持纯单键；无效返回 None。
    """
    if not spec:
        return None
    text = str(spec).replace("＋", "+").replace(" ", "+")
    tokens = [t for t in text.split("+") if t]
    mods = 0
    key_name = None
    for tok in tokens:
        low = tok.lower()
        if low in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif low == "alt":
            mods |= MOD_ALT
        elif low == "shift":
            mods |= MOD_SHIFT
        elif low in ("win", "windows", "super", "meta", "cmd"):
            mods |= MOD_WIN
        else:
            canon = _CANON_KEY.get(low)
            if canon is None or key_name is not None:
                return None
            key_name = canon
    if key_name is None or mods == 0:
        return None
    parts = []
    if mods & MOD_CONTROL:
        parts.append("Ctrl")
    if mods & MOD_ALT:
        parts.append("Alt")
    if mods & MOD_SHIFT:
        parts.append("Shift")
    if mods & MOD_WIN:
        parts.append("Win")
    parts.append(key_name)
    return mods, KEY_VK[key_name], "+".join(parts)


def display_hotkey(spec):
    parsed = normalize_hotkey(spec)
    if not parsed:
        return str(spec or "")
    return parsed[2].replace("+", " + ")


def hotkey_safety_problem(spec):
    """
    检查快捷键是否会抢占系统 / 常用编辑快捷键；没问题返回空字符串，否则返回提示文本。
    例如 Ctrl+C、Ctrl+V 这类“单 Ctrl + 字母/数字”被全局注册后，会让其他软件的复制粘贴失效。
    """
    parsed = normalize_hotkey(spec)
    if not parsed:
        return ""
    mods, vk, canon = parsed
    key_name = canon.split("+")[-1]
    if mods == MOD_CONTROL and len(key_name) == 1 and (key_name.isalpha() or key_name.isdigit()):
        return ("Ctrl + %s 是复制 / 粘贴 / 保存等常用快捷键，全局占用后会影响其他软件，"
                "请加上 Alt 或 Shift，例如 Ctrl + Alt + %s。" % (key_name, key_name))
    if mods == (MOD_WIN | MOD_SHIFT) and key_name == "S":
        return "Win + Shift + S 是 Windows 自带的截图快捷键，请换一个组合（如 Ctrl + Alt + S）。"
    if canon in ("Alt+Tab", "Alt+F4", "Alt+Esc", "Alt+F8", "Ctrl+Alt+Delete"):
        return "这是系统保留组合，请换一个组合。"
    return ""


LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint), ("style", ctypes.c_uint), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HICON),
        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
    ]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wt.DWORD), ("Data2", wt.WORD), ("Data3", wt.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("hWnd", wt.HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT), ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128), ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256), ("uVersion", wt.UINT), ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD), ("guidItem", GUID), ("hBalloonIcon", wt.HICON),
    ]


shell32 = ctypes.WinDLL("shell32", use_last_error=True)
user32.DefWindowProcW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = ctypes.c_ushort
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wt.HWND, wt.HMENU, wt.HINSTANCE, ctypes.c_void_p]
user32.CreateWindowExW.restype = wt.HWND
user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_uint, ctypes.c_uint]
user32.RegisterHotKey.restype = wt.BOOL
user32.UnregisterHotKey.argtypes = [wt.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wt.BOOL
user32.PostMessageW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.restype = wt.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostQuitMessage.restype = None
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, ctypes.c_uint, ctypes.c_uint]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.DestroyWindow.argtypes = [wt.HWND]
user32.DestroyWindow.restype = wt.BOOL
user32.LoadImageW.argtypes = [wt.HINSTANCE, wt.LPCWSTR, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.LoadImageW.restype = wt.HANDLE
user32.LoadIconW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
user32.LoadIconW.restype = wt.HICON
user32.CreatePopupMenu.restype = wt.HMENU
user32.AppendMenuW.argtypes = [wt.HMENU, ctypes.c_uint, ctypes.c_size_t, wt.LPCWSTR]
user32.AppendMenuW.restype = wt.BOOL
user32.TrackPopupMenu.argtypes = [wt.HMENU, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, wt.HWND, ctypes.c_void_p]
user32.TrackPopupMenu.restype = wt.BOOL
user32.DestroyMenu.argtypes = [wt.HMENU]
user32.DestroyMenu.restype = wt.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.GetCursorPos.restype = wt.BOOL
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HINSTANCE
shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wt.BOOL

_HOTKEY_ERR_TEXT = {
    1400: "快捷键无效",
    1409: "这个快捷键已被其他程序占用",
}


class HotkeyTray:
    """后台线程：隐藏窗口的消息循环，负责系统托盘图标 + 全局快捷键。"""

    _cls_name = "ChangJieTuTrayWindowClass"

    def __init__(self, event_queue, hotkey, icon_path=ICON_PATH):
        self.q = event_queue
        self.icon_path = icon_path
        self.hotkey = hotkey or ""
        self.hwnd = None
        self.tray_ok = False
        self.hotkey_ok = False
        self.hotkey_err = 0
        self._registered = False
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._pending_hotkey = ""
        self._pending_notify = None
        self._hotkey_result = None
        self._hotkey_done = threading.Event()
        self._icon = None
        self._nid = None
        self._wndproc = WNDPROC(self._wnd_proc)
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()
        self._ready.wait(3.0)
        return self.tray_ok, self.hotkey_ok, self.hotkey_err

    def set_hotkey(self, spec):
        """在托盘线程里重新注册快捷键（会先注销旧的）。返回 (ok, err_code)"""
        hwnd = self.hwnd
        if not hwnd:
            return False, 0
        with self._lock:
            self._pending_hotkey = spec
        self._hotkey_result = None
        self._hotkey_done.clear()
        try:
            user32.PostMessageW(hwnd, WM_APP_CMD, 1, 0)
        except Exception:
            return False, 0
        if not self._hotkey_done.wait(2.0):
            return False, 0
        return self._hotkey_result or (False, 0)

    def notify(self, title, text):
        hwnd = self.hwnd
        if not hwnd or not self.tray_ok:
            return
        with self._lock:
            self._pending_notify = (title, text)
        try:
            user32.PostMessageW(hwnd, WM_APP_CMD, 2, 0)
        except Exception:
            pass

    def stop(self):
        hwnd = self.hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass

    # ---------- 以下都在托盘线程里执行 ----------
    def _tip_text(self):
        return ("长截图工具\n快捷键：%s" % display_hotkey(self.hotkey))[:127]

    def _update_tip(self):
        if not self.tray_ok or self._nid is None:
            return
        try:
            self._nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            self._nid.szTip = self._tip_text()
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
        except Exception:
            pass

    def _notify(self, title, text):
        if not self.tray_ok or self._nid is None:
            return
        try:
            self._nid.uFlags = NIF_INFO
            self._nid.szInfoTitle = title[:63]
            self._nid.szInfo = text[:255]
            self._nid.dwInfoFlags = 1  # NIIF_INFO
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self._nid))
            self._nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        except Exception:
            pass

    def _apply_hotkey(self, hwnd, spec):
        if self._registered:
            try:
                user32.UnregisterHotKey(hwnd, HOTKEY_ID)
            except Exception:
                pass
            self._registered = False
        if not spec:
            self._update_tip()
            return True, 0
        parsed = normalize_hotkey(spec)
        if not parsed:
            self._update_tip()
            return False, 1400
        mods, vk, canon = parsed
        if user32.RegisterHotKey(hwnd, HOTKEY_ID, mods | MOD_NOREPEAT, vk):
            self._registered = True
            self.hotkey = canon
            self._update_tip()
            return True, 0
        err = ctypes.get_last_error()
        self._update_tip()
        return False, err

    def _show_menu(self, hwnd):
        MENU = [
            ("开始长截图", 1),
            ("显示主界面", 2),
            ("-", 0),
            ("退出", 3),
        ]
        hm = user32.CreatePopupMenu()
        for text, cid in MENU:
            if cid == 0:
                user32.AppendMenuW(hm, 0x800, 0, None)  # MF_SEPARATOR
            else:
                user32.AppendMenuW(hm, 0, cid, text)
        pt = wt.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        try:
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        cmd = user32.TrackPopupMenu(hm, 0x0100 | 0x0002, pt.x, pt.y, 0, hwnd, None)  # RETURNCMD|RIGHTBUTTON
        try:
            user32.PostMessageW(hwnd, 0, 0, 0)
        except Exception:
            pass
        user32.DestroyMenu(hm)
        if cmd == 1:
            self.q.put(("hotkey",))
        elif cmd == 2:
            self.q.put(("tray_show",))
        elif cmd == 3:
            self.q.put(("quit",))

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == WM_HOTKEY and wparam == HOTKEY_ID:
                self.q.put(("hotkey",))
                return 0
            if msg == WM_TRAY_ICON:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.q.put(("tray_show",))
                elif ev == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_APP_CMD:
                if int(wparam) == 1:
                    with self._lock:
                        hk = self._pending_hotkey
                    ok, err = self._apply_hotkey(hwnd, hk)
                    self._hotkey_result = (ok, err)
                    self._hotkey_done.set()
                elif int(wparam) == 2:
                    with self._lock:
                        payload = self._pending_notify or ("长截图工具", "")
                    self._notify(payload[0], payload[1])
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run(self):
        hinst = kernel32.GetModuleHandleW(None)
        try:
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc
            wc.hInstance = hinst
            wc.lpszClassName = self._cls_name
            user32.RegisterClassExW(ctypes.byref(wc))
        except Exception:
            pass
        hwnd = user32.CreateWindowExW(0, self._cls_name, "长截图工具", 0, 0, 0, 0, 0, None, None, hinst, None)
        if not hwnd:
            self._ready.set()
            return
        self.hwnd = hwnd
        hicon = None
        try:
            if self.icon_path and os.path.exists(self.icon_path):
                hicon = user32.LoadImageW(None, self.icon_path, 1, 0, 0, 0x0010 | 0x0040)
        except Exception:
            hicon = None
        if not hicon:
            try:
                hicon = user32.LoadIconW(None, ctypes.c_void_p(32512))
            except Exception:
                hicon = None
        self._icon = hicon
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = TRAY_UID
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY_ICON
        nid.hIcon = hicon
        nid.szTip = self._tip_text()
        self._nid = nid
        try:
            self.tray_ok = bool(shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)))
        except Exception:
            self.tray_ok = False
        ok, err = self._apply_hotkey(hwnd, self.hotkey)
        self.hotkey_ok, self.hotkey_err = ok, err
        self._ready.set()

        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        try:
            if self.tray_ok and self._nid is not None:
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
            if self._registered:
                user32.UnregisterHotKey(hwnd, HOTKEY_ID)
                self._registered = False
        except Exception:
            pass
        self.hwnd = None


# ---------------- 配置 ----------------
def load_config():
    cfg = {"save_dir": DEFAULT_SAVE_DIR, "notches": 1, "trim_right": 18,
           "hotkey": DEFAULT_HOTKEY, "capture_mode": "auto"}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for k in list(cfg.keys()):
                if k in data and data[k] is not None:
                    if k == "notches":
                        cfg[k] = min(3, max(1, int(data[k])))
                    elif k == "trim_right":
                        cfg[k] = min(120, max(0, int(data[k])))
                    elif k == "save_dir" and str(data[k]).strip():
                        cfg[k] = str(data[k])
                    elif k == "capture_mode" and str(data[k]) in ("auto", "manual"):
                        cfg[k] = str(data[k])
                    elif k == "hotkey":
                        parsed = normalize_hotkey(data[k])
                        if parsed and not hotkey_safety_problem(parsed[2]):
                            cfg[k] = parsed[2]
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ---------------- 图形界面 ----------------
def make_app():
    import tkinter as tk
    from tkinter import filedialog, messagebox
    from PIL import ImageEnhance, ImageTk

    # 仿 Windows 11 的配色
    BG = "#f3f3f3"
    CARD = "#ffffff"
    TEXT = "#1b1b1b"
    SUB = "#616161"
    LINE = "#e3e3e3"
    ACCENT = "#0067c0"
    ACCENT_H = "#106ebe"
    ACCENT_D = "#005a9e"
    RED = "#c42b1c"
    FONT = "Microsoft YaHei UI"
    # Tk 字体会随 DPI 自动缩放，但窗口尺寸和间距是物理像素，这里统一乘缩放系数
    try:
        S = max(1.0, user32.GetDpiForSystem() / 96.0)
    except Exception:
        S = 1.0

    def P(v):
        return int(round(v * S))

    def rr_points(x1, y1, x2, y2, r):
        """圆角矩形的平滑多边形顶点（配合 create_polygon(smooth=True) 使用）"""
        r = max(0.0, min(float(r), (x2 - x1) / 2.0, (y2 - y1) / 2.0))
        return [
            x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1,
            x2, y1, x2, y1 + r, x2, y1 + r, x2, y2 - r, x2, y2 - r,
            x2, y2, x2 - r, y2, x2 - r, y2, x1 + r, y2, x1 + r, y2,
            x1, y2, x1, y2 - r, x1, y2 - r, x1, y1 + r, x1, y1 + r,
            x1, y1, x1 + r, y1,
        ]

    class RoundButton(tk.Canvas):
        """仿 Windows 11 的圆角按钮（Tk 原生按钮太方，自己用画布画）"""

        def __init__(self, master, text, command, parent_bg=BG, width=420, height=44,
                     radius=8, bg=ACCENT, hover=ACCENT_H, press=ACCENT_D, fg="#ffffff",
                     outline=None, font=None, state="normal"):
            super().__init__(master, width=width, height=height, bg=parent_bg,
                             highlightthickness=0, bd=0, cursor="hand2")
            self._text = text
            self._command = command
            self._bg, self._hover, self._press, self._fg = bg, hover, press, fg
            self._outline = outline
            self._font = font or (FONT, 10, "bold")
            self._radius = radius
            self._state = state
            self._hovered = False
            self._pressed = False
            self.bind("<Configure>", lambda e: self._draw())
            self.bind("<Enter>", self._on_enter)
            self.bind("<Leave>", self._on_leave)
            self.bind("<ButtonPress-1>", self._on_press)
            self.bind("<ButtonRelease-1>", self._on_release)

        def set_state(self, state):
            self._state = state
            if state != "normal":
                try:
                    self.config(cursor="arrow")
                except Exception:
                    pass
            else:
                try:
                    self.config(cursor="hand2")
                except Exception:
                    pass
            self._draw()

        def set_text(self, text):
            self._text = text
            self._draw()

        def _draw(self):
            try:
                self.delete("all")
                w = self.winfo_width()
                h = self.winfo_height()
                if w <= 1:
                    w = int(float(self.cget("width")))
                if h <= 1:
                    h = int(float(self.cget("height")))
                if self._state != "normal":
                    fill = "#c9c9c9"
                elif self._pressed and self._hovered:
                    fill = self._press
                elif self._hovered:
                    fill = self._hover
                else:
                    fill = self._bg
                r = P(self._radius)
                outline = fill if not self._outline else self._outline
                self.create_polygon(*rr_points(1, 1, w - 1, h - 1, r), smooth=True, splinesteps=24,
                                    fill=fill, outline=outline, width=1)
                self.create_text(w / 2.0, h / 2.0, text=self._text, fill=self._fg, font=self._font)
            except Exception:
                pass

        def _on_enter(self, e):
            if self._state != "normal":
                return
            self._hovered = True
            self._draw()

        def _on_leave(self, e):
            self._hovered = False
            self._pressed = False
            self._draw()

        def _on_press(self, e):
            if self._state != "normal":
                return
            self._pressed = True
            self._draw()

        def _on_release(self, e):
            if self._state != "normal":
                return
            fire = self._pressed and self._hovered
            self._pressed = False
            self._draw()
            if fire and self._command:
                self._command()

    class ShotApp:
        def __init__(self):
            self.cfg = load_config()
            self.root = tk.Tk()
            self.root.title("长截图工具")
            self.root.configure(bg=BG)
            self.root.resizable(False, False)
            try:
                if os.path.exists(ICON_PATH):
                    self.root.iconbitmap(ICON_PATH)
            except Exception:
                pass

            self._busy = False
            self._selecting = False
            self._mode = None
            self._status_top = None
            self._status_lbl = None
            self._status_btn = None
            self._stop_event = threading.Event()
            self._preview_win = None
            self._frame_wins = []
            self._was_visible = False
            self._overlay_photo = None
            self._overlay_orig = None
            self._sel_photo = None
            self._ov_icon = None
            self._app_icon_img = None
            self.q = queue.Queue()

            self.notches_var = tk.IntVar(value=int(self.cfg.get("notches", 1)))
            _mode0 = self.cfg.get("capture_mode", "auto")
            self.mode_var = tk.StringVar(value=_mode0 if _mode0 in ("auto", "manual") else "auto")
            self.mode_var.trace_add("write", lambda *a: self._on_mode_changed())
            self.trim_var = tk.StringVar(value=str(self.cfg.get("trim_right", 18)))
            self.save_dir_var = tk.StringVar(value=self.cfg.get("save_dir", DEFAULT_SAVE_DIR))
            parsed = normalize_hotkey(self.cfg.get("hotkey")) or normalize_hotkey(DEFAULT_HOTKEY)
            self.hotkey = parsed[2]

            # ===== 顶部标题 =====
            header = tk.Frame(self.root, bg=BG)
            header.pack(fill="x", padx=P(24), pady=(P(18), P(10)))
            title_row = tk.Frame(header, bg=BG)
            title_row.pack(fill="x")
            try:
                ic = Image.open(ICON_PATH).convert("RGBA").resize((P(38), P(38)), Image.LANCZOS)
                self._app_icon_img = ImageTk.PhotoImage(ic)
                tk.Label(title_row, image=self._app_icon_img, bg=BG).pack(side="left", padx=(0, P(10)))
            except Exception:
                pass
            title_col = tk.Frame(title_row, bg=BG)
            title_col.pack(side="left")
            tk.Label(title_col, text="长截图工具", font=(FONT, 16, "bold"), bg=BG, fg=TEXT).pack(anchor="w")
            tk.Label(title_col, text="像系统截图一样：屏幕微暗，框选区域恢复亮度，自动或手动滚屏拼长图",
                     font=(FONT, 8), bg=BG, fg=SUB).pack(anchor="w", pady=(P(1), 0))

            # ===== 快捷键卡片 =====
            hk_card = tk.Frame(self.root, bg="#eaf3fb", highlightbackground="#cfe3f5", highlightthickness=1)
            hk_card.pack(fill="x", padx=P(20), pady=(P(2), P(8)))
            hk_row = tk.Frame(hk_card, bg="#eaf3fb")
            hk_row.pack(fill="x", padx=P(14), pady=(P(10), P(6)))
            tk.Label(hk_row, text="截图快捷键", font=(FONT, 10, "bold"), bg="#eaf3fb", fg=TEXT).pack(side="left")
            self.hotkey_lbl = tk.Label(hk_row, text=display_hotkey(self.hotkey), font=(FONT, 10, "bold"),
                                       bg="#ffffff", fg=ACCENT, padx=P(12), pady=P(4),
                                       highlightbackground="#bcd6ee", highlightthickness=1)
            self.hotkey_lbl.pack(side="left", padx=P(12))
            tk.Button(hk_row, text="修改快捷键", font=(FONT, 9), bg="#ffffff", fg=TEXT, relief="flat", bd=0,
                      activebackground="#e2eef9", padx=P(12), pady=P(4), cursor="hand2",
                      highlightbackground="#c5d8e8", highlightthickness=1, command=self.change_hotkey).pack(side="left")
            tk.Label(hk_card, text="在任意界面按下快捷键即可开始截图（按下面选择的「截图方式」执行）；关闭窗口后程序留在右下角托盘，右键托盘图标可退出。",
                     font=(FONT, 8), bg="#eaf3fb", fg="#3b5b78", wraplength=P(500), justify="left").pack(
                anchor="w", padx=P(14), pady=(0, P(8)))

            # ===== 设置卡片 =====
            card = tk.Frame(self.root, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            card.pack(fill="x", padx=P(20), pady=P(4))

            # 截图方式（自动 / 手动，点按钮和按快捷键都按这里选的方式执行）
            row0 = tk.Frame(card, bg=CARD)
            row0.pack(fill="x", padx=P(14), pady=(P(14), P(6)))
            tk.Label(row0, text="截图方式", font=(FONT, 10), bg=CARD, fg=TEXT, width=8, anchor="w").pack(side="left")
            tk.Radiobutton(row0, text="自动滚动", variable=self.mode_var, value="auto", font=(FONT, 9),
                           bg=CARD, fg=TEXT, activebackground=CARD, selectcolor=CARD,
                           cursor="hand2").pack(side="left")
            tk.Radiobutton(row0, text="手动滚动", variable=self.mode_var, value="manual", font=(FONT, 9),
                           bg=CARD, fg=TEXT, activebackground=CARD, selectcolor=CARD,
                           cursor="hand2").pack(side="left", padx=(P(8), 0))
            self.mode_hint = tk.Label(
                row0, text="自动滚轮拼接" if self._current_mode() == "auto" else "自己滚轮，Esc / 完成结束",
                font=(FONT, 8), bg=CARD, fg=SUB)
            self.mode_hint.pack(side="left", padx=(P(8), 0))

            # 保存位置
            row1 = tk.Frame(card, bg=CARD)
            row1.pack(fill="x", padx=P(14), pady=(P(2), P(8)))
            tk.Label(row1, text="保存到", font=(FONT, 10), bg=CARD, fg=TEXT, width=8, anchor="w").pack(side="left")
            self.save_entry = tk.Entry(row1, textvariable=self.save_dir_var, font=(FONT, 9), relief="solid", bd=1,
                                       highlightthickness=0, bg="#fbfcfe", fg=TEXT)
            self.save_entry.pack(side="left", fill="x", expand=True, ipady=P(3), padx=(0, P(6)))
            tk.Button(row1, text="更改…", font=(FONT, 9), bg="#f0f0f0", fg=TEXT, relief="flat", bd=0,
                      activebackground="#e5e5e5", padx=P(10), cursor="hand2",
                      command=self.choose_dir).pack(side="left")

            # 滚动步幅
            row2 = tk.Frame(card, bg=CARD)
            row2.pack(fill="x", padx=P(14), pady=(P(2), P(6)))
            tk.Label(row2, text="滚动步幅", font=(FONT, 10), bg=CARD, fg=TEXT, width=8, anchor="w").pack(side="left")
            for val, label in ((1, "小"), (2, "中"), (3, "大")):
                tk.Radiobutton(row2, text=label, variable=self.notches_var, value=val, font=(FONT, 9),
                               bg=CARD, fg=TEXT, activebackground=CARD, selectcolor=CARD,
                               cursor="hand2").pack(side="left")
            tk.Label(row2, text="  （每格滚 1 / 2 / 3 格，默认选小）", font=(FONT, 8), bg=CARD, fg=SUB).pack(side="left")

            # 右侧裁边
            row3 = tk.Frame(card, bg=CARD)
            row3.pack(fill="x", padx=P(14), pady=(P(2), P(12)))
            tk.Label(row3, text="右侧裁边", font=(FONT, 10), bg=CARD, fg=TEXT, width=8, anchor="w").pack(side="left")
            sb = tk.Spinbox(row3, from_=0, to=120, increment=2, width=4, textvariable=self.trim_var,
                            font=(FONT, 9), relief="solid", bd=1, justify="center")
            sb.pack(side="left", ipady=P(2))
            tk.Label(row3, text=" 像素：避开滚动条，没有滚动条就填 0", font=(FONT, 8), bg=CARD, fg=SUB).pack(side="left")

            # ===== 按钮区 =====
            btn_frame = tk.Frame(self.root, bg=BG)
            btn_frame.pack(fill="x", padx=P(20), pady=(P(12), P(4)))
            self.btn_start = RoundButton(btn_frame, self._start_btn_text(), self._start_from_ui,
                                         parent_bg=BG, height=P(46), radius=P(9),
                                         font=(FONT, 12, "bold"))
            self.btn_start.pack(fill="x")
            self.btn_mode_tip = tk.Label(
                btn_frame,
                text=("自己向下滚轮，按 Esc 或点「完成」结束；快捷键同样按「手动滚动」执行"
                      if self._current_mode() == "manual" else
                      "工具自动滚轮逐屏拼接；按快捷键同样按「自动滚动」执行"),
                font=(FONT, 8), bg=BG, fg=SUB)
            self.btn_mode_tip.pack(anchor="center", pady=(P(6), 0))

            small = tk.Frame(self.root, bg=BG)
            small.pack(fill="x", padx=P(22), pady=(P(4), 0))
            tk.Button(small, text="打开截图文件夹", font=(FONT, 9), bg=BG, fg=ACCENT, relief="flat", bd=0,
                      activebackground=BG, cursor="hand2", command=self.open_folder).pack(side="left")
            tk.Button(small, text="退出", font=(FONT, 9), bg=BG, fg=SUB, relief="flat", bd=0,
                      activebackground=BG, cursor="hand2", command=self.quit_app).pack(side="right")

            # 状态栏
            self.status_lbl = tk.Label(
                self.root, text="正在启动后台快捷键…",
                font=(FONT, 9), bg=BG, fg=SUB, wraplength=P(500), justify="left",
            )
            self.status_lbl.pack(anchor="w", padx=P(24), pady=(P(8), P(14)))

            # ===== 启动系统托盘 + 全局快捷键（后台线程） =====
            self.tray = None
            self.tray_ok = False
            self.hotkey_ok = False
            try:
                self.tray = HotkeyTray(self.q, self.hotkey, ICON_PATH)
                self.tray_ok, self.hotkey_ok, self.hotkey_err = self.tray.start()
            except Exception:
                self.tray_ok, self.hotkey_ok, self.hotkey_err = False, False, 0
            if self.hotkey_ok:
                self.status_lbl.config(text=self._ready_text(), fg=SUB)
            else:
                self.status_lbl.config(
                    text="快捷键 %s 注册失败（可能被其他程序占用），请点「修改快捷键」换一个组合。" % display_hotkey(self.hotkey),
                    fg=RED)

            # 按内容自动定宽定高并居中显示（在状态文字设置完后再量一次，避免底部被裁掉）
            self.root.geometry("")
            self.root.update_idletasks()
            self.root.update_idletasks()
            w = max(P(560), self.root.winfo_reqwidth())
            h = self.root.winfo_reqheight() + P(12)
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            self.root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 3)))
            self.root.update_idletasks()

            self.root.protocol("WM_DELETE_WINDOW", self.on_close)
            self._poll_queue()

        # -------- 小工具 --------
        def _current_mode(self):
            try:
                m = self.mode_var.get()
            except Exception:
                m = "auto"
            return m if m in ("auto", "manual") else "auto"

        def _start_btn_text(self):
            return "开始长截图（手动滚动）" if self._current_mode() == "manual" else "开始长截图（自动滚动）"

        def _start_from_ui(self):
            self.start_capture(self._current_mode())

        def _ready_text(self):
            mode_txt = "手动滚动" if self._current_mode() == "manual" else "自动滚动"
            return "就绪：按 %s 可随时开始长截图（当前：%s）。" % (display_hotkey(self.hotkey), mode_txt)

        def _on_mode_changed(self):
            try:
                self.cfg["capture_mode"] = self._current_mode()
                save_config(self.cfg)
            except Exception:
                pass
            try:
                if hasattr(self, "btn_start"):
                    self.btn_start.set_text(self._start_btn_text())
                if hasattr(self, "btn_mode_tip"):
                    if self._current_mode() == "manual":
                        self.btn_mode_tip.config(text="自己向下滚轮，按 Esc 或点「完成」结束；快捷键同样按「手动滚动」执行")
                    else:
                        self.btn_mode_tip.config(text="工具自动滚轮逐屏拼接；按快捷键同样按「自动滚动」执行")
                if hasattr(self, "mode_hint"):
                    self.mode_hint.config(
                        text="自动滚轮拼接" if self._current_mode() == "auto" else "自己滚轮，Esc / 完成结束")
            except Exception:
                pass
            try:
                if self.status_lbl.cget("text").startswith("就绪："):
                    self.status_lbl.config(text=self._ready_text(), fg=SUB)
            except Exception:
                pass

        def choose_dir(self):
            d = filedialog.askdirectory(initialdir=self.save_dir_var.get() or DEFAULT_SAVE_DIR, title="选择长截图保存位置")
            if d:
                self.save_dir_var.set(os.path.normpath(d))

        def open_folder(self):
            d = self.save_dir_var.get().strip().strip('"') or DEFAULT_SAVE_DIR
            try:
                os.makedirs(d, exist_ok=True)
                os.startfile(d)
            except Exception as e:
                messagebox.showerror("打不开文件夹", str(e))

        def show_main(self):
            try:
                self.root.deiconify()
                self.root.state("normal")
                self.root.lift()
                self.root.attributes("-topmost", True)
                self.root.after(350, lambda: self._drop_topmost())
            except Exception:
                pass

        def _drop_topmost(self):
            try:
                self.root.attributes("-topmost", False)
            except Exception:
                pass

        def on_close(self):
            # 点右上角 X：像系统截图一样留在托盘后台，快捷键继续可用
            if getattr(self, "tray_ok", False):
                try:
                    self.root.withdraw()
                except Exception:
                    pass
                try:
                    self.tray.notify("长截图工具仍在后台运行",
                                     "按 %s 随时开始长截图；右键右下角托盘图标可显示主界面或退出。" % display_hotkey(self.hotkey))
                except Exception:
                    pass
            else:
                self.quit_app()

        def quit_app(self):
            try:
                if self.tray is not None:
                    self.tray.stop()
            except Exception:
                pass
            try:
                self.root.destroy()
            except Exception:
                pass

        # -------- 修改快捷键 --------
        def change_hotkey(self):
            if self._busy or self._selecting:
                return
            old = self.hotkey
            # 录入期间先停用旧快捷键，避免按到旧组合直接触发截图
            try:
                if self.tray is not None:
                    self.tray.set_hotkey("")
            except Exception:
                pass

            win = tk.Toplevel(self.root)
            win.title("修改截图快捷键")
            win.configure(bg="#ffffff")
            win.resizable(False, False)
            win.attributes("-topmost", True)
            try:
                win.transient(self.root)
                win.iconbitmap(ICON_PATH)
            except Exception:
                pass
            PAD = P(22)
            tk.Label(win, text="请按下新的快捷键组合", font=(FONT, 13, "bold"), bg="#ffffff", fg=TEXT).pack(
                anchor="w", padx=PAD, pady=(P(18), P(4)))
            tk.Label(win, text="需要包含 Ctrl / Alt / Shift / Win 中至少一个，例如 Ctrl + Alt + S。",
                     font=(FONT, 9), bg="#ffffff", fg=SUB).pack(anchor="w", padx=PAD)
            disp = tk.Label(win, text="等待按键…", font=(FONT, 18, "bold"), bg="#f3f7fb", fg="#8a8a8a",
                            width=20, pady=P(14), highlightbackground="#d6e4f0", highlightthickness=1)
            disp.pack(padx=PAD, pady=P(14), fill="x")
            note = tk.Label(win, text="", font=(FONT, 9), bg="#ffffff", fg=RED, wraplength=P(400), justify="left")
            note.pack(anchor="w", padx=PAD)

            picked = {"spec": None}
            btns = tk.Frame(win, bg="#ffffff")
            btns.pack(fill="x", padx=PAD, pady=(P(12), P(18)))
            btn_row = tk.Frame(btns, bg="#ffffff")
            btn_row.pack(side="right")

            finished = {"flag": False}

            def finish(save):
                if finished["flag"]:
                    return
                finished["flag"] = True
                try:
                    win.grab_release()
                except Exception:
                    pass
                try:
                    win.destroy()
                except Exception:
                    pass
                if save and picked["spec"]:
                    ok, err = (False, 0)
                    try:
                        if self.tray is not None:
                            ok, err = self.tray.set_hotkey(picked["spec"])
                    except Exception:
                        ok, err = (False, 0)
                    if ok:
                        self.hotkey = picked["spec"]
                        self.cfg["hotkey"] = self.hotkey
                        save_config(self.cfg)
                        self.hotkey_lbl.config(text=display_hotkey(self.hotkey))
                        self.status_lbl.config(text=self._ready_text(), fg=SUB)
                        return
                    # 新快捷键注册失败：恢复旧快捷键
                    try:
                        if self.tray is not None:
                            self.tray.set_hotkey(old)
                    except Exception:
                        pass
                    code = _HOTKEY_ERR_TEXT.get(err, "注册失败（错误码 %s）" % err)
                    messagebox.showerror("无法设置快捷键", "%s，请换一个组合再试。" % code, parent=self.root)
                else:
                    try:
                        if self.tray is not None:
                            self.tray.set_hotkey(old)
                    except Exception:
                        pass

            btn_cancel = RoundButton(btn_row, "取消", lambda: finish(False), parent_bg="#ffffff",
                                     width=P(96), height=P(36), radius=P(7), bg="#ffffff", hover="#f3f3f3",
                                     press="#e9e9e9", fg=TEXT, outline="#cfcfcf", font=(FONT, 9))
            btn_cancel.pack(side="right")
            btn_save = RoundButton(btn_row, "保存", lambda: finish(True), parent_bg="#ffffff",
                                   width=P(104), height=P(36), radius=P(7), font=(FONT, 9, "bold"),
                                   state="disabled")
            btn_save.pack(side="right", padx=(0, P(8)))

            def mods_now():
                m = 0
                if user32.GetAsyncKeyState(0x11) & 0x8000:
                    m |= MOD_CONTROL
                if user32.GetAsyncKeyState(0x12) & 0x8000:
                    m |= MOD_ALT
                if user32.GetAsyncKeyState(0x10) & 0x8000:
                    m |= MOD_SHIFT
                if (user32.GetAsyncKeyState(0x5B) & 0x8000) or (user32.GetAsyncKeyState(0x5C) & 0x8000):
                    m |= MOD_WIN
                return m

            def on_key(e):
                ks = e.keysym
                if ks in ("Control_L", "Control_R", "Alt_L", "Alt_R", "Shift_L", "Shift_R",
                          "Win_L", "Win_R", "Super_L", "Super_R", "Meta_L", "Meta_R",
                          "Caps_Lock", "Num_Lock"):
                    return "break"
                alias = {"Prior": "PageUp", "Next": "PageDown", "BackSpace": "Backspace",
                         "Return": "Enter"}
                key_name = alias.get(ks, ks)
                if len(key_name) == 1:
                    key_name = key_name.upper()
                mods = mods_now()
                parts = []
                if mods & MOD_CONTROL:
                    parts.append("Ctrl")
                if mods & MOD_ALT:
                    parts.append("Alt")
                if mods & MOD_SHIFT:
                    parts.append("Shift")
                if mods & MOD_WIN:
                    parts.append("Win")
                if not parts and key_name == "Escape":
                    finish(False)
                    return "break"
                parts.append(key_name)
                parsed = normalize_hotkey("+".join(parts))
                if parsed is None:
                    picked["spec"] = None
                    btn_save.set_state("disabled")
                    disp.config(text="这个按键不支持", fg=RED)
                    note.config(text="请用 字母 / 数字 / F1~F12 / 方向键 等作主键，并至少按住 Ctrl、Alt、Shift 或 Win 中的一个。")
                    return "break"
                canon = parsed[2]
                problem = hotkey_safety_problem(canon)
                if problem:
                    picked["spec"] = None
                    btn_save.set_state("disabled")
                    disp.config(text=display_hotkey(canon), fg=RED)
                    note.config(text=problem)
                    return "break"
                picked["spec"] = canon
                disp.config(text=display_hotkey(canon), fg=ACCENT)
                btn_save.set_state("normal")
                note.config(text="")
                return "break"

            win.bind("<KeyPress>", on_key)
            win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
            win.update_idletasks()
            dw, dh = win.winfo_reqwidth(), win.winfo_reqheight()
            rx, ry = self.root.winfo_x(), self.root.winfo_y()
            rw_, rh_ = self.root.winfo_width(), self.root.winfo_height()
            win.geometry("+%d+%d" % (max(0, rx + (rw_ - dw) // 2), max(0, ry + (rh_ - dh) // 2)))
            try:
                win.grab_set()
                win.focus_force()
            except Exception:
                pass

        # -------- 仿 Windows 截图工具的框选遮罩 --------
        def select_region(self, on_done, on_cancel):
            vx, vy, vw, vh = get_virtual_screen()
            # 先冻结当前屏幕：原图用于让选中区域“恢复亮度”，压暗图做背景
            self._overlay_photo = None
            self._overlay_orig = None
            self._sel_photo = None
            self._ov_icon = None
            try:
                orig = ImageGrab.grab(bbox=(vx, vy, vx + vw, vy + vh), all_screens=True).convert("RGB")
                self._overlay_orig = orig
                dim = ImageEnhance.Brightness(orig).enhance(0.62)
                self._overlay_photo = ImageTk.PhotoImage(dim)
            except Exception:
                pass

            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.configure(bg="#000000")
            top.geometry("%dx%d+%d+%d" % (vw, vh, 0, 0))
            top.update_idletasks()
            try:
                hwnd = user32.GetAncestor(top.winfo_id(), 2)
                user32.SetWindowPos(hwnd, wt.HWND(-1), vx, vy, vw, vh, 0x0040 | 0x0002)
            except Exception:
                pass

            canvas = tk.Canvas(top, bg="#000000", highlightthickness=0, cursor="crosshair")
            canvas.pack(fill="both", expand=True)
            overlay_ui = []
            if self._overlay_photo is not None:
                canvas.create_image(0, 0, image=self._overlay_photo, anchor="nw")

            st = {"sx": None, "sy": None, "ex": None, "ey": None, "rect": None,
                  "sel_img": None, "badge_bg": None, "badge_tx": None, "done": False,
                  "last_photo_t": 0.0, "pill_box": None}

            # ---------- 顶部白色圆角工具条（仿 Windows 11 截图工具） ----------
            ph = P(46)
            py1 = P(16)
            cy = py1 + ph / 2.0
            pw = P(486)
            px1 = (vw - pw) // 2
            px2 = px1 + pw
            st["pill_box"] = (px1, py1, px2, py1 + ph)
            sh_id = canvas.create_polygon(*rr_points(px1, py1 + P(4), px2, py1 + ph + P(4), ph / 2.0),
                                          smooth=True, splinesteps=24, fill="#1f1f1f", outline="")
            pill_id = canvas.create_polygon(*rr_points(px1, py1, px2, py1 + ph, ph / 2.0),
                                            smooth=True, splinesteps=24, fill="#ffffff", outline="#cfcfcf", width=1)
            overlay_ui += [sh_id, pill_id]
            icon_size = P(26)
            ix = px1 + P(16)
            try:
                ic = Image.open(ICON_PATH).convert("RGBA").resize((icon_size, icon_size), Image.LANCZOS)
                self._ov_icon = ImageTk.PhotoImage(ic)
                overlay_ui.append(canvas.create_image(ix, cy, image=self._ov_icon, anchor="w"))
            except Exception:
                overlay_ui.append(canvas.create_polygon(
                    *rr_points(ix, cy - icon_size / 2.0, ix + icon_size, cy + icon_size / 2.0, P(6)),
                    smooth=True, splinesteps=12, fill=ACCENT, outline=""))
            tx_x = ix + icon_size + P(10)
            title_id = canvas.create_text(tx_x, cy, text="长截图", anchor="w", fill=TEXT, font=(FONT, 10, "bold"))
            overlay_ui.append(title_id)
            bb = canvas.bbox(title_id)
            div_x = (bb[2] if bb else tx_x + P(50)) + P(12)
            overlay_ui.append(canvas.create_line(div_x, py1 + P(12), div_x, py1 + ph - P(12), fill="#d6d6d6", width=1))
            overlay_ui.append(canvas.create_text(div_x + P(12), cy, anchor="w", fill="#555555",
                                                 text="拖动鼠标框选区域 · 自动滚动拼长图（Esc 取消）",
                                                 font=(FONT, 9)))
            cr = P(13)
            ccx = px2 - P(12) - cr
            close_oval = canvas.create_oval(ccx - cr, cy - cr, ccx + cr, cy + cr, fill="#f3f3f3", outline="")
            xr = cr * 0.40
            cw_ = max(1, P(1.5))
            close_l1 = canvas.create_line(ccx - xr, cy - xr, ccx + xr, cy + xr, fill="#333333", width=cw_, capstyle="round")
            close_l2 = canvas.create_line(ccx - xr, cy + xr, ccx + xr, cy - xr, fill="#333333", width=cw_, capstyle="round")
            overlay_ui += [close_oval, close_l1, close_l2]

            def _close_style(hover):
                try:
                    if st["done"]:
                        return
                    canvas.config(cursor="hand2" if hover else "crosshair")
                    canvas.itemconfigure(close_oval, fill=RED if hover else "#f3f3f3")
                    canvas.itemconfigure(close_l1, fill="#ffffff" if hover else "#333333")
                    canvas.itemconfigure(close_l2, fill="#ffffff" if hover else "#333333")
                except Exception:
                    pass

            for _it in (close_oval, close_l1, close_l2):
                canvas.tag_bind(_it, "<Enter>", lambda e: _close_style(True))
                canvas.tag_bind(_it, "<Leave>", lambda e: _close_style(False))
                canvas.tag_bind(_it, "<Button-1>", lambda e: cancel())

            # ---------- 选区绘制 ----------
            def _remove_visuals():
                for k in ("sel_img", "rect", "badge_bg", "badge_tx"):
                    if st[k] is not None:
                        try:
                            canvas.delete(st[k])
                        except Exception:
                            pass
                        st[k] = None
                self._sel_photo = None

            def _update_visuals(force=False):
                if st["sx"] is None or st["done"]:
                    return
                x1 = min(st["sx"], st["ex"])
                y1 = min(st["sy"], st["ey"])
                x2 = max(st["sx"], st["ex"])
                y2 = max(st["sy"], st["ey"])
                lx1, ly1 = x1 - vx, y1 - vy
                lx2, ly2 = x2 - vx, y2 - vy
                w, h = lx2 - lx1, ly2 - ly1
                # 1) 选区里显示未压暗的原图 → 只有选中区域恢复亮度
                now = time.time()
                if w >= 1 and h >= 1 and self._overlay_orig is not None and (force or now - st["last_photo_t"] >= 0.012):
                    try:
                        crop = self._overlay_orig.crop((lx1, ly1, lx2, ly2))
                        self._sel_photo = ImageTk.PhotoImage(crop)
                        st["last_photo_t"] = now
                        if st["sel_img"] is None:
                            st["sel_img"] = canvas.create_image(lx1, ly1, anchor="nw", image=self._sel_photo)
                        else:
                            canvas.coords(st["sel_img"], lx1, ly1)
                            canvas.itemconfigure(st["sel_img"], image=self._sel_photo)
                    except Exception:
                        pass
                # 2) 选区边框（Windows 蓝）
                if w >= 1 and h >= 1:
                    if st["rect"] is None:
                        st["rect"] = canvas.create_rectangle(lx1, ly1, lx2, ly2, outline=ACCENT, width=2)
                    else:
                        canvas.coords(st["rect"], lx1, ly1, lx2, ly2)
                # 3) 尺寸小胶囊
                if w >= P(18) and h >= P(18):
                    text = "%d × %d" % (x2 - x1, y2 - y1)
                    bw = P(9) * len(text) + P(20)
                    bh = P(24)
                    bx = max(P(4), min(lx2 - bw, vw - bw - P(4)))
                    by = ly2 + P(8)
                    if by + bh + P(4) > vh:
                        by = ly2 - bh - P(8)
                    if by < P(4):
                        by = ly2 + P(8)
                    pts = rr_points(bx, by, bx + bw, by + bh, P(5))
                    if st["badge_bg"] is None:
                        st["badge_bg"] = canvas.create_polygon(*pts, smooth=True, splinesteps=16,
                                                               fill="#2b2b2b", outline="#555555")
                        st["badge_tx"] = canvas.create_text(bx + bw / 2.0, by + bh / 2.0, text=text,
                                                            fill="#ffffff", font=(FONT, 9, "bold"))
                    else:
                        canvas.coords(st["badge_bg"], *pts)
                        canvas.coords(st["badge_tx"], bx + bw / 2.0, by + bh / 2.0)
                        canvas.itemconfigure(st["badge_tx"], text=text)
                # 工具条永远盖在选区上面
                for _it in overlay_ui:
                    try:
                        canvas.tag_raise(_it)
                    except Exception:
                        pass

            def on_press(e):
                if st["done"]:
                    return
                px_, py_ = e.x_root, e.y_root
                bx1, by1, bx2, by2 = st["pill_box"]
                if bx1 <= px_ - vx <= bx2 and by1 <= py_ - vy <= by2:
                    return  # 点在顶部工具条上，不开始框选
                _remove_visuals()
                st["sx"], st["sy"] = px_, py_
                st["ex"], st["ey"] = px_, py_

            def on_motion(e):
                if st["sx"] is None or st["done"]:
                    return
                st["ex"], st["ey"] = e.x_root, e.y_root
                _update_visuals()

            def on_release(e):
                if st["sx"] is None or st["done"]:
                    return
                st["ex"], st["ey"] = e.x_root, e.y_root
                x1 = min(st["sx"], st["ex"])
                y1 = min(st["sy"], st["ey"])
                x2 = max(st["sx"], st["ex"])
                y2 = max(st["sy"], st["ey"])
                w, h = x2 - x1, y2 - y1
                if w < P(24) or h < P(24):
                    # 太小当成误点：清掉重新框选
                    _remove_visuals()
                    st["sx"] = None
                    return
                st["done"] = True
                _update_visuals(force=True)
                try:
                    top.destroy()
                except Exception:
                    pass
                self._overlay_orig = None
                self.root.after(90, lambda: on_done((int(x1), int(y1), int(w), int(h))))

            def cancel(e=None):
                if st["done"]:
                    return
                st["done"] = True
                try:
                    top.destroy()
                except Exception:
                    pass
                self._overlay_orig = None
                on_cancel()

            canvas.bind("<ButtonPress-1>", on_press)
            canvas.bind("<B1-Motion>", on_motion)
            canvas.bind("<ButtonRelease-1>", on_release)
            canvas.bind("<ButtonPress-3>", cancel)
            top.bind("<Escape>", cancel)
            top.update_idletasks()
            try:
                top.focus_force()
            except Exception:
                pass

        # -------- 启动流程 --------
        def start_capture(self, mode):
            if self._busy or self._selecting:
                return
            if mode not in ("auto", "manual"):
                mode = self._current_mode()
            save_dir = self.save_dir_var.get().strip().strip('"') or DEFAULT_SAVE_DIR
            try:
                os.makedirs(save_dir, exist_ok=True)
            except Exception as e:
                messagebox.showerror("保存位置不可用", "无法创建保存目录：\n%s\n\n%s" % (save_dir, e))
                return
            try:
                trim = max(0, min(120, int(float(self.trim_var.get() or 0))))
            except Exception:
                trim = 0
            self.cfg.update({
                "save_dir": save_dir,
                "notches": int(self.notches_var.get()),
                "trim_right": trim,
                "capture_mode": mode,
            })
            save_config(self.cfg)
            if self._preview_win is not None:
                try:
                    self._preview_win.destroy()
                except Exception:
                    pass
                self._preview_win = None
            self._pending_mode = mode
            try:
                self._was_visible = (self.root.state() == "normal")
            except Exception:
                self._was_visible = True
            self._selecting = True
            self.status_lbl.config(text="在屏幕上拖拽框选要截图的长条区域…", fg=SUB)
            if self._was_visible:
                self.root.withdraw()
            self.root.after(160, lambda: self.select_region(self._region_selected, self._restore_main))

        def _restore_main(self):
            self._selecting = False
            if self._was_visible:
                self.show_main()

        def _region_selected(self, region):
            self._selecting = False
            self._region = region
            x, y, w, h = region
            self.root.after(120, lambda: self._focus_and_run(x + w // 2, y + h // 2))

        def _focus_and_run(self, cx, cy):
            focus_window_at(cx, cy)
            self.root.after(180, self._launch_worker)

        def _finish_early(self):
            self._stop_event.set()

        def _make_status_window(self, region):
            vx, vy, vw, vh = get_virtual_screen()
            sw, sh = P(560), P(46)
            rx, ry, rw, rh = region
            cands = [
                (vx + (vw - sw) // 2, vy + P(14)),
                (vx + (vw - sw) // 2, vy + vh - sh - P(14)),
                (vx + P(14), vy + P(14)),
                (vx + vw - sw - P(14), vy + P(14)),
                (vx + P(14), vy + vh - sh - P(14)),
                (vx + vw - sw - P(14), vy + vh - sh - P(14)),
            ]
            pos = None
            for px, py in cands:
                # 状态条不能压在截图区域上，否则会被截进图里
                if px + sw <= rx or px >= rx + rw or py + sh <= ry or py >= ry + rh:
                    pos = (px, py)
                    break
            if pos is None:
                return None
            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.configure(bg="#ffffff", highlightbackground="#c9c9c9", highlightthickness=1)
            top.geometry("%dx%d+%d+%d" % (sw, sh, pos[0], pos[1]))
            inner = tk.Frame(top, bg="#ffffff")
            inner.pack(fill="both", expand=True, padx=P(8), pady=P(5))
            dot = tk.Canvas(inner, width=P(20), height=P(20), bg="#ffffff", highlightthickness=0)
            dot.pack(side="left", padx=(P(4), P(6)))
            dot.create_oval(P(4), P(4), P(16), P(16), fill=ACCENT, outline="")
            lbl = tk.Label(inner, text="准备开始…", bg="#ffffff", fg=TEXT, font=(FONT, 9), anchor="w")
            lbl.pack(side="left", fill="x", expand=True)
            btn = tk.Button(inner, text="完成", font=(FONT, 9, "bold"), bg="#f0f0f0", fg=TEXT,
                            activebackground="#e0e0e0", relief="flat", bd=0, padx=P(12), pady=P(3),
                            cursor="hand2", command=self._finish_early)
            btn.pack(side="right", padx=(P(6), P(4)))
            return top, lbl, btn

        # -------- 截图区域方框提示（只画在区域外侧，不会被截进图里） --------
        def _create_frame_win(self, x, y, w, h, color):
            """创建一条始终置顶、不抢焦点、鼠标可穿透的色块窗口"""
            top = tk.Toplevel(self.root)
            top.withdraw()
            top.overrideredirect(True)
            try:
                top.attributes("-topmost", True)
            except Exception:
                pass
            top.configure(bg=color)
            top.geometry("%dx%d+%d+%d" % (w, h, x, y))
            top.update_idletasks()
            try:
                hwnd = user32.GetAncestor(top.winfo_id(), 2)
                GWL_EXSTYLE = -20
                user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
                user32.GetWindowLongW.restype = ctypes.c_long
                user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_long]
                user32.SetWindowLongW.restype = ctypes.c_long
                user32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.DWORD, ctypes.c_ubyte, wt.DWORD]
                user32.SetLayeredWindowAttributes.restype = wt.BOOL
                user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                                                ctypes.c_int, ctypes.c_int, ctypes.c_uint]
                user32.SetWindowPos.restype = wt.BOOL
                if hwnd:
                    ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                    # LAYERED | TRANSPARENT(鼠标穿透) | TOOLWINDOW | NOACTIVATE
                    ex |= 0x80000 | 0x20 | 0x80 | 0x08000000
                    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
                    user32.SetLayeredWindowAttributes(hwnd, 0, 255, 0x02)
                    user32.SetWindowPos(hwnd, wt.HWND(-1), x, y, w, h,
                                        0x0010 | 0x0020 | 0x0040 | 0x0200)
            except Exception:
                pass
            top.deiconify()
            try:
                hwnd = user32.GetAncestor(top.winfo_id(), 2)
                if hwnd:
                    user32.SetWindowPos(hwnd, wt.HWND(-1), x, y, w, h,
                                        0x0010 | 0x0040 | 0x0200)
            except Exception:
                pass
            return top

        def _make_capture_frame(self, region):
            """在截图区域四周画一圈蓝色方框（上/下/左/右四条边 + 四个角的小方块）"""
            self._destroy_capture_frame()
            rx, ry, rw, rh = region
            T = P(3)   # 边框粗细
            C = P(9)   # 四角加粗小方块
            COLOR = "#1f9bff"
            rects = [
                (rx - T, ry - T, rw + T * 2, T),
                (rx - T, ry + rh, rw + T * 2, T),
                (rx - T, ry, T, rh),
                (rx + rw, ry, T, rh),
                (rx - C, ry - C, C, C),
                (rx + rw, ry - C, C, C),
                (rx - C, ry + rh, C, C),
                (rx + rw, ry + rh, C, C),
            ]
            for (fx, fy, fw, fh) in rects:
                try:
                    self._frame_wins.append(self._create_frame_win(fx, fy, fw, fh, COLOR))
                except Exception:
                    pass

        def _destroy_capture_frame(self):
            for w in getattr(self, "_frame_wins", []):
                try:
                    w.destroy()
                except Exception:
                    pass
            self._frame_wins = []

        def _launch_worker(self):
            x, y, w, h = self._region
            mode = self._pending_mode
            save_dir = self.cfg["save_dir"]
            notches = self.cfg["notches"]
            trim = self.cfg["trim_right"]
            self._mode = mode
            self._busy = True
            self._status_top = None
            self._status_lbl = None
            self._status_btn = None
            self._stop_event.clear()
            try:
                self._make_capture_frame(self._region)
            except Exception:
                self._frame_wins = []
            try:
                win = self._make_status_window(self._region)
                if win:
                    self._status_top, self._status_lbl, self._status_btn = win
                    if mode == "auto":
                        self._status_lbl.config(text="正在自动滚动拼长图… 已截 1 帧　（Esc / 完成 结束）")
                    else:
                        self._status_lbl.config(text="手动滚屏：在框内慢慢向下滚轮　（Esc / 完成 结束）")
            except Exception:
                self._status_top = None
                self._status_lbl = None
                self._status_btn = None

            # 清掉残留的按键状态
            user32.GetAsyncKeyState(VK_ESCAPE)

            def worker():
                res = {}
                try:
                    stitcher = Stitcher(self._region, trim_right=trim)

                    def on_event(frames, total_h, hint):
                        self.q.put(("progress", frames, total_h, hint))

                    def stop_check():
                        if self._stop_event.is_set():
                            return True
                        return bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)

                    if mode == "auto":
                        reason = run_auto(self._region, stitcher, notches=notches,
                                          stop_check=stop_check, on_event=on_event)
                    else:
                        reason = run_manual(self._region, stitcher,
                                            stop_check=stop_check, on_event=on_event)
                    img = stitcher.result()
                    if img is None:
                        res = {"error": "没有截到任何内容"}
                    else:
                        path = save_image(img, save_dir)
                        res = {"path": path, "size": img.size, "reason": reason, "frames": len(stitcher.parts)}
                except Exception:
                    res = {"error": traceback.format_exc()}
                self.q.put(("done", res))

            threading.Thread(target=worker, daemon=True).start()

        # -------- 消息轮询 --------
        def _update_status(self, frames, total_h, hint):
            lbl = self._status_lbl
            if lbl is None:
                return
            try:
                if hint:
                    txt = "%s（已截 %d 帧 · %d px）" % (hint, frames, total_h)
                elif self._mode == "auto":
                    txt = "自动滚动截图中… 已截 %d 帧 · %d px　（Esc / 完成 结束）" % (frames, total_h)
                else:
                    txt = "手动滚屏中：框内慢慢向下滚轮 · 已截 %d 帧 · %d px　（Esc / 完成 结束）" % (frames, total_h)
                lbl.config(text=txt)
            except Exception:
                self._status_lbl = None

        def _poll_queue(self):
            try:
                while True:
                    msg = self.q.get_nowait()
                    kind = msg[0]
                    if kind == "progress":
                        _, frames, total_h, hint = msg
                        self._update_status(frames, total_h, hint)
                    elif kind == "done":
                        self._on_done(msg[1])
                    elif kind == "hotkey":
                        if not self._busy and not self._selecting:
                            self.start_capture(self._current_mode())
                    elif kind == "tray_show":
                        self.show_main()
                    elif kind == "quit":
                        self.quit_app()
                        return
            except queue.Empty:
                pass
            try:
                self.root.after(100, self._poll_queue)
            except Exception:
                pass

        def _destroy_status(self):
            if self._status_top is not None:
                try:
                    self._status_top.destroy()
                except Exception:
                    pass
            self._status_top = None
            self._status_lbl = None
            self._status_btn = None

        def _on_done(self, res):
            self._busy = False
            self._destroy_status()
            self._destroy_capture_frame()
            if self._was_visible:
                self.show_main()
            if "error" in res:
                self.status_lbl.config(text="出错了：" + res["error"].splitlines()[-1], fg=RED)
                messagebox.showerror("长截图失败", res["error"])
                return
            path = res["path"]
            w, h = res["size"]
            reason = res.get("reason", "")
            self.status_lbl.config(text="已保存：%s（%d × %d）\n%s" % (path, w, h, reason), fg=TEXT)
            self.show_preview(path, reason)

        # -------- 结果预览窗（停靠屏幕右下角，像系统截图的完成通知） --------
        def show_preview(self, path, reason=""):
            if self._preview_win is not None:
                try:
                    self._preview_win.destroy()
                except Exception:
                    pass
            try:
                img = Image.open(path)
                img.load()
            except Exception as e:
                messagebox.showerror("打开图片失败", str(e))
                return
            win = tk.Toplevel(self.root)
            self._preview_win = win
            win.title("长截图已保存")
            win.configure(bg="#ffffff")
            win.attributes("-topmost", True)
            win.resizable(False, False)
            try:
                if os.path.exists(ICON_PATH):
                    win.iconbitmap(ICON_PATH)
            except Exception:
                pass

            max_w, max_h = P(380), P(430)
            iw, ih = img.size
            scale = min(max_w / float(iw), max_h / float(ih))
            if scale < 1.0:
                tw, th = max(1, int(iw * scale)), max(1, int(ih * scale))
                thumb = img.resize((tw, th), Image.LANCZOS)
            else:
                thumb = img
            try:
                photo = ImageTk.PhotoImage(thumb)
            except Exception:
                photo = None

            if photo is not None:
                box = tk.Frame(win, bg="#f0f0f0")
                box.pack(padx=P(14), pady=(P(12), P(6)))
                canvas_box = tk.Canvas(box, width=min(iw, max_w), height=th, bg="#f0f0f0", highlightthickness=0)
                canvas_box.pack()
                canvas_box.create_image(min(iw, max_w) // 2, th // 2, image=photo)
                canvas_box.image = photo

            info = "长截图已保存　%d × %d 像素" % (iw, ih)
            if reason:
                info += "\n" + reason
            tk.Label(win, text=info, font=(FONT, 9), bg="#ffffff", fg=TEXT, justify="left").pack(anchor="w", padx=P(16))
            tk.Label(win, text=path, font=(FONT, 8), bg="#ffffff", fg=SUB, wraplength=P(400),
                     justify="left").pack(anchor="w", padx=P(16), pady=(P(3), P(8)))

            btns = tk.Frame(win, bg="#ffffff")
            btns.pack(fill="x", padx=P(12), pady=(P(2), P(12)))

            def open_img():
                try:
                    os.startfile(path)
                except Exception as e:
                    messagebox.showerror("打开失败", str(e))

            def open_dir():
                try:
                    subprocess.Popen('explorer /select,"%s"' % path)
                except Exception:
                    try:
                        os.startfile(os.path.dirname(path))
                    except Exception:
                        pass

            def copy_img():
                try:
                    copy_image_to_clipboard(img)
                    btn_copy.config(text="已复制 ✓")
                except Exception:
                    btn_copy.config(text="复制失败")

            def close_win():
                try:
                    win.destroy()
                except Exception:
                    pass
                if self._preview_win is win:
                    self._preview_win = None

            def delete_img():
                if not messagebox.askyesno(
                        "删除图片",
                        "确定要删除这张长截图吗？\n删除后无法恢复。\n\n%s" % os.path.basename(path),
                        parent=win):
                    return
                try:
                    try:
                        img.close()
                    except Exception:
                        pass
                    if os.path.exists(path):
                        os.remove(path)
                except Exception as e:
                    messagebox.showerror("删除失败", "无法删除图片：\n%s" % e, parent=win)
                    return
                try:
                    self.status_lbl.config(text="已删除：%s" % path, fg=SUB)
                except Exception:
                    pass
                close_win()

            tk.Button(btns, text="打开图片", font=(FONT, 9), bg=ACCENT, fg="white", relief="flat", bd=0,
                      activebackground=ACCENT_D, activeforeground="white", padx=P(12), pady=P(5),
                      cursor="hand2", command=open_img).pack(side="left")
            tk.Button(btns, text="打开所在文件夹", font=(FONT, 9), bg="#f0f0f0", fg=TEXT, relief="flat", bd=0,
                      activebackground="#e5e5e5", padx=P(12), pady=P(5), cursor="hand2",
                      command=open_dir).pack(side="left", padx=(P(8), 0))
            btn_copy = tk.Button(btns, text="复制图片", font=(FONT, 9), bg="#f0f0f0", fg=TEXT, relief="flat", bd=0,
                                 activebackground="#e5e5e5", padx=P(12), pady=P(5), cursor="hand2", command=copy_img)
            btn_copy.pack(side="left", padx=(P(8), 0))
            tk.Button(btns, text="关闭", font=(FONT, 9), bg="#ffffff", fg=SUB, relief="flat", bd=0,
                      activebackground="#ffffff", padx=P(8), pady=P(5), cursor="hand2",
                      command=close_win).pack(side="right")
            tk.Button(btns, text="删除图片", font=(FONT, 9), bg="#ffffff", fg=RED, relief="flat", bd=0,
                      activebackground="#fdecec", padx=P(8), pady=P(5), cursor="hand2",
                      command=delete_img).pack(side="right", padx=(0, P(6)))

            # 停靠在屏幕右下角（任务栏上方），像 Windows 的截图完成通知
            try:
                win.update_idletasks()
                pw, ph = win.winfo_reqwidth(), win.winfo_reqheight()
                sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
                px = max(P(8), sw - pw - P(18))
                py = max(P(8), sh - ph - P(74))
                win.geometry("+%d+%d" % (px, py))
            except Exception:
                pass

        def run(self):
            self.root.mainloop()

    return ShotApp()


# ---------------- 命令行入口 ----------------
def cli_run(args):
    try:
        parts = [int(float(v.strip())) for v in args.region.split(",")]
        if len(parts) != 4:
            raise ValueError
        region = tuple(parts)
    except Exception:
        print("ERROR: --region 格式应为 x,y,w,h")
        return 2
    stitcher = Stitcher(region, trim_right=args.trim_right, max_height=args.max_height)
    mode = args.mode

    def on_event(frames, total_h, hint):
        print("frame=%d total_h=%d hint=%s" % (frames, total_h, hint), flush=True)

    def stop_check():
        return bool(user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)

    user32.GetAsyncKeyState(VK_ESCAPE)
    if mode == "auto":
        reason = run_auto(region, stitcher, notches=args.notches, stop_check=stop_check,
                          on_event=on_event, max_frames=args.max_frames)
    else:
        reason = run_manual(region, stitcher, stop_check=stop_check, on_event=on_event,
                            max_seconds=args.max_seconds)
    img = stitcher.result()
    if img is None:
        print("ERROR: 没有截到内容")
        return 1
    path = save_image(img, DEFAULT_SAVE_DIR, args.output) if args.output else save_image(img, DEFAULT_SAVE_DIR)
    print("SAVED %s size=%dx%d reason=%s" % (path, img.size[0], img.size[1], reason), flush=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description="长截图工具")
    parser.add_argument("--region", help="x,y,w,h（物理像素），提供后走命令行模式，不显示窗口")
    parser.add_argument("--output", help="输出文件路径（命令行模式）")
    parser.add_argument("--notches", type=int, default=1, help="每次滚动格数 1~3")
    parser.add_argument("--trim-right", type=int, default=0, help="右侧裁掉的像素（滚动条）")
    parser.add_argument("--mode", choices=["auto", "manual"], default="auto")
    parser.add_argument("--max-frames", type=int, default=800)
    parser.add_argument("--max-height", type=int, default=MAX_HEIGHT)
    parser.add_argument("--max-seconds", type=int, default=600)
    args = parser.parse_args()
    if args.region:
        sys.exit(cli_run(args))
    try:
        app = make_app()
        app.run()
    except Exception:
        log = os.path.join(APP_DIR, "error.log")
        try:
            with open(log, "a", encoding="utf-8") as f:
                f.write("\n[%s]\n%s\n" % (datetime.datetime.now().isoformat(), traceback.format_exc()))
        except Exception:
            pass
        try:
            import tkinter.messagebox as mb
            mb.showerror("长截图工具启动失败", traceback.format_exc())
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()