"""界面执行器：把配方里的可见子动作落到真实的点击/键入上。

这一层刻意做得很薄：
- 真正的窗口与输入库由 `backend` 注入（正式实现是 `PyAutoGuiBackend`，测试用 `ScriptedBackend`）；
- **没有标定就不执行**：`CalibrationProfile.source != "human_reference"` 时直接拒绝，
  避免用"猜出来的坐标与等待时长"跑出看起来成功、实际不可复现的演示；
- 找不到窗口就报错，不"看不见也继续点"。

`step_runner` 只要求 `perform(subaction, step, *, calibration)` 这一件事，
所以本模块可以在 GUI 库未安装时被导入与测试。
"""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from ..core.errors import PlatformError
from .step_runner import CalibrationProfile, FieldRegion

# 每个子动作在当前实现里对应什么界面操作。
SUBACTION_METHODS: dict[str, str] = {
    "open_panel": "open_menu",
    "select_object": "select_in_hierarchy",
    "expand_field": "expand_field",
    "input_value": "input_value",
    "submit": "press_enter",
    "read_back": "read_back",
    "show_result": "show_result",
    "click_menu": "click_menu",
}

# 按矩形点开菜单：先点菜单标题展开，再点菜单项。中文界面的菜单没有可用的
# Alt+字母助记键，只能照着标定档里量出来的矩形去点。
MENU_FIELD_DEFAULTS: tuple[str, ...] = ("file_menu", "save_item")

DEFAULT_WINDOW_TITLE = "Unity"

# 要往界面里"输入"的子动作必须前台，否则按键会落进别的窗口。
FOCUS_REQUIRED_SUBACTIONS = frozenset(
    {"open_panel", "select_object", "expand_field", "input_value", "submit", "save_scene", "click_menu"}
)
# 只"看"的子动作不要求前台：证据是截到的画面本身，不是焦点状态。
READ_ONLY_SUBACTIONS = frozenset({"read_back", "show_result"})


def _jsonable(value: Any) -> Any:
    """诊断字段要能原样塞进证据 JSON：tuple 转 list，矩形对象转 dict。"""

    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    as_dict = getattr(value, "as_dict", None)
    if callable(as_dict):
        return _jsonable(as_dict())
    return value


def _refuse(
    code: str,
    message: str,
    *,
    detail_code: str,
    field: str = "",
    value: str = "",
    extra: Mapping[str, Any] | None = None,
) -> PlatformError:
    """构造一次拒绝。

    `extra` 是给读回类失败准备的诊断键（`field`/`region`/`raw`/`expected`/`match`…）：
    证据里只留一个错误码，跑完一遍真机预演也判断不出是框选偏了、值不对还是字段选错，
    所以这些键必须与错误码一起进 `details`，由 step_runner 原样带进 step_summary。
    """

    detail: dict[str, Any] = {"code": detail_code, "field": field, "message": value or message}
    if extra:
        detail.update({str(key): _jsonable(item) for key, item in extra.items()})
    return PlatformError(
        code,
        message,
        side_effect_state="not_started",
        retry_policy="after_fix",
        details=[detail],
    )


def _readback_diagnostics(
    field_name: str,
    *,
    region: Any = None,
    regions: Any = None,
    raw: Any = None,
    normalised: Any = None,
    expected: Any = None,
    match: Any = None,
) -> dict[str, Any]:
    """读回诊断键的单一来源：成功与失败都按同一组键记录。

    读回是唯一"平台自己判断看见了什么"的动作，它的证据必须能回答四个问题：
    看的是哪块矩形（`region`/`regions`）、OCR 读出什么（`raw`）、
    归一化后是什么（`normalised`）、与配方期望（`expected`）是否一致（`match`）。
    """

    diagnostics: dict[str, Any] = {
        "field": field_name,
        "raw": raw,
        "normalised": normalised,
        "expected": expected,
        "match": match,
    }
    if region is not None:
        diagnostics["region"] = region
    if regions is not None:
        diagnostics["regions"] = regions
    return diagnostics


def _window_class(hwnd: int) -> str:
    """取窗口类名（`UnityWndClass` 这类）。

    为什么光看标题不够：本机的聊天窗口标题里就带着"Unity案例可视化…"，
    只按标题子串匹配会把别人的窗口当成 Unity，标定档写进去的窗口标题也就是错的。
    类名由程序注册、用户改不了，比标题可靠。
    """

    if not hwnd:
        return ""
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(256)
        length = ctypes.windll.user32.GetClassNameW(int(hwnd), buffer, 256)
        return buffer.value if length else ""
    except Exception:  # noqa: BLE001 - 非 Windows / 无权限时就当没有类名
        return ""


def _normalise_title(title: str) -> str:
    """去掉标题里的"改动未保存"星号与多余空白，其余原样保留。

    Unity 一旦改了场景，标题会从 `Text - SampleScene …` 变成 `Text* - SampleScene …`；
    标定档里存的是改之前那份干净标题，不归一化就会出现"刚改完就找不到窗口"。
    """

    cleaned = (title or "").replace("*", "")
    return " ".join(cleaned.split()).lower()


def _editor_version_token(title: str) -> str:
    """抓出 `unity 2022.3.62f3c1` 这样的编辑器版本号；抓不到返回空串。"""

    match = re.search(r"unity\s*\d+\.\d+\.\d+[0-9a-z]*", (title or "").lower())
    return match.group(0).replace(" ", "") if match else ""


@dataclass(frozen=True)
class WindowInfo:
    title: str
    left: int = 0
    top: int = 0
    width: int = 0
    height: int = 0
    focused: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
            "focused": self.focused,
        }


class GuiBackend(Protocol):
    """窗口与输入后端。实现者负责"怎么点"，不负责"该不该点"。"""

    def find_window(self, title_hint: str) -> WindowInfo | None: ...

    def focus(self, window: WindowInfo) -> None: ...

    def open_menu(self, menu_path: Sequence[str]) -> None: ...

    def select_in_hierarchy(self, name: str) -> None: ...

    def expand_field(self, field_name: str) -> None: ...

    def click_field(self, region: Any) -> None: ...

    def select_all(self) -> None: ...

    def input_value(self, field_name: str, value: str) -> None: ...

    def press_enter(self) -> None: ...

    def read_back(self, field_name: str) -> str: ...

    def screenshot(self, region: Any) -> Any: ...

    def show_result(self) -> None: ...

    def wait(self, milliseconds: int) -> None: ...


@dataclass
class ScriptedBackend:
    """测试与预演用的后端：只记录动作，不碰真实界面。"""

    # 脚本后端可以自己"回答"读回（它本来就是假的）；真实后端不行。
    supports_backend_readback = True
    # 脚本后端没有真的坐标可点，所以"按键入前必须点中字段"对它是可选项。
    supports_field_click = False

    window: WindowInfo | None = field(default_factory=lambda: WindowInfo(title=DEFAULT_WINDOW_TITLE))
    calls: list[tuple[str, Any]] = field(default_factory=list)
    reads: dict[str, str] = field(default_factory=dict)
    images: dict[str, Any] = field(default_factory=dict)

    def find_window(self, title_hint: str) -> WindowInfo | None:
        self.calls.append(("find_window", title_hint))
        return self.window

    def focus(self, window: WindowInfo) -> bool:
        self.calls.append(("focus", window.title))
        return True

    def open_menu(self, menu_path: Sequence[str]) -> None:
        self.calls.append(("open_menu", list(menu_path)))

    def select_in_hierarchy(self, name: str) -> None:
        self.calls.append(("select_in_hierarchy", name))

    def expand_field(self, field_name: str) -> None:
        self.calls.append(("expand_field", field_name))

    def click_field(self, region: Any) -> None:
        self.calls.append(("click_field", region))

    def select_all(self) -> None:
        self.calls.append(("select_all", None))

    def input_value(self, field_name: str, value: str) -> None:
        self.calls.append(("input_value", (field_name, value)))

    def press_enter(self) -> None:
        self.calls.append(("press_enter", None))

    def read_back(self, field_name: str) -> str:
        self.calls.append(("read_back", field_name))
        return self.reads.get(field_name, "")

    def screenshot(self, region: Any) -> Any:
        self.calls.append(("screenshot", region))
        return self.images.get(getattr(region, "kind", "text"), b"stub-image")

    def show_result(self) -> None:
        self.calls.append(("show_result", None))

    def wait(self, milliseconds: int) -> None:
        self.calls.append(("wait", milliseconds))


class PyAutoGuiBackend:
    """真实后端：第一次使用时才导入 `pyautogui`，没装就明确报错。"""

    supports_backend_readback = False
    # 真实后端有坐标，可以点到字段值区再键入。
    supports_field_click = True

    def __init__(self, *, screenshot_dir: str = "", editor_pid: int | None = None) -> None:
        try:  # pragma: no cover - 依赖外部库
            import pyautogui  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                "未安装 pyautogui，无法执行真实界面操作；未开始执行。",
                detail_code="GUI_LIBRARY_MISSING",
                field="backend",
                value=str(exc),
            ) from exc
        # 角落急停对人工操作是保险，对"照着标定矩形点窗口"是纯噪声：
        # 一次意外移到 (0,0) 之后每条调用都抛 FailSafeException，整轮直接判失败。
        # 默认关掉，需要时用 TEACHING_GUI_FAILSAFE=1 打开。
        import os as _os

        if _os.environ.get("TEACHING_GUI_FAILSAFE", "") != "1":
            pyautogui.FAILSAFE = False
        self._pyautogui = pyautogui
        self._screenshot_dir = screenshot_dir
        self.editor_pid = editor_pid
        self._origin: tuple[int, int] = (0, 0)

    def _matches_editor(self, window: Any) -> bool:
        if self.editor_pid is None:
            return True
        import ctypes

        pid = ctypes.c_ulong()
        hwnd = int(getattr(window, "_hWnd", 0) or 0)
        if not hwnd:
            return False
        ctypes.windll.user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(pid))
        return pid.value == self.editor_pid

    @staticmethod
    def _win32_rect(hwnd: int) -> tuple[int, int, int, int] | None:  # pragma: no cover
        """用 Win32 读窗口矩形；最小化时返回 None。

        为什么不用 pygetwindow 的 left/top：窗口最小化时 pygetwindow 报的是
        (-32000, -32000) 这种占位矩形（Windows 把最小化窗口放在那里），拿它当
        截图/点击的换算原点，所有坐标都会偏到屏幕外。
        """

        try:
            import ctypes
            from ctypes import wintypes

            rect = wintypes.RECT()
            if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None
            if int(rect.left) <= -30000 or int(rect.top) <= -30000:
                return None
            return (
                int(rect.left),
                int(rect.top),
                int(rect.right - rect.left),
                int(rect.bottom - rect.top),
            )
        except Exception:  # noqa: BLE001 - 读不到就交给调用方用旧值兜底
            return None

    def find_window(self, title_hint: str) -> WindowInfo | None:  # pragma: no cover - 依赖外部库
        try:
            import pygetwindow  # type: ignore
        except Exception:  # noqa: BLE001
            return None
        hint = (title_hint or "").lower()
        if not hint:
            return None
        hint_clean = _normalise_title(hint)
        hint_version = _editor_version_token(hint)
        scored: list[tuple[int, int, int, Any]] = []
        for window in pygetwindow.getAllWindows():
            if not self._matches_editor(window):
                continue
            title = (window.title or "").lower()
            if not title:
                continue
            class_name = _window_class(getattr(window, "_hWnd", 0)).lower()
            # 类名命中优先：`unity` 能命中 `UnityWndClass`，而标题里恰好带
            # "Unity" 的聊天窗口类名是别的，不会被当成 Unity。
            class_hit = hint.replace(" ", "") in class_name
            title_hit = hint in title
            # 场景一改，Unity 标题前面就多一个 `*`（Text* - SampleScene …），
            # 标定档里存的是干净标题，于是"改完就找不到窗口"。去掉星号再比一次。
            clean_hit = hint_clean in _normalise_title(title)
            # 编辑器版本号（Unity 2022.3.62f3c1）比标题其余部分稳定得多。
            version_hit = bool(hint_version) and hint_version == _editor_version_token(title)
            if not (class_hit or title_hit or clean_hit or version_hit):
                continue
            scored.append((1 if class_hit else 0, 1 if (title_hit or clean_hit) else 0, 1 if version_hit else 0, window))
        if not scored:
            return None
        # 类名命中 > 标题命中 > 版本号命中 > 面积大的（Unity 主窗口比浮动面板大）。
        scored.sort(
            key=lambda item: (
                item[0],
                item[1],
                item[2],
                int(getattr(item[3], "width", 0)) * int(getattr(item[3], "height", 0)),
            ),
            reverse=True,
        )
        window = scored[0][3]
        # 记住窗口原点：标定档里的字段坐标是窗口内相对坐标，截图要换算成屏幕坐标。
        # 先用 Win32 矩形，最小化/隐藏时它给不出真实值，此时先把窗口还原再读一次——
        # P6 真机踩过：窗口最小化时这里缓存了 (-32000, -32000)，后续 click_menu 全
        # 点在屏幕外、read_back 截图区域也偏出屏幕（OCR 只读出 "ns"）。
        hwnd = int(getattr(window, "_hWnd", 0) or 0)
        rect = self._win32_rect(hwnd) if hwnd else None
        if rect is None and hwnd:
            try:
                import ctypes

                ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                time.sleep(0.2)
            except Exception:  # noqa: BLE001 - 还原失败时退回 pygetwindow 的旧值
                pass
            rect = self._win32_rect(hwnd)
        if rect is not None:
            left, top, width, height = rect
        else:
            left, top = int(window.left), int(window.top)
            width, height = int(window.width), int(window.height)
        self._origin = (left, top)
        return WindowInfo(
            title=window.title,
            left=left,
            top=top,
            width=width,
            height=height,
            focused=bool(getattr(window, "isActive", False)),
        )

    def focus(self, window: WindowInfo) -> bool:  # pragma: no cover
        """尽力把窗口切到前台，返回是否真的到了前台。

        为什么不用 `pygetwindow.activate()`：它把 `SetForegroundWindow` 返回的 0
        （在 Win32 里表示成功）当成失败抛异常，而且前台受限时它什么也不做。
        这里直接用 Win32：还原窗口 → 允许抢前台 → 抢 → 用 `GetForegroundWindow` 核对。
        """

        import pygetwindow  # type: ignore

        matches = [w for w in pygetwindow.getAllWindows()
                   if (w.title or "") == window.title and self._matches_editor(w)]
        if not matches:
            raise _refuse(
                "NOT_READY",
                f"找不到窗口「{window.title}」；未执行点击。",
                detail_code="WINDOW_NOT_FOUND",
                field="window",
                value=window.title,
            )
        target = matches[0]
        hwnd = int(getattr(target, "_hWnd", 0) or 0)
        if not hwnd:
            return bool(getattr(target, "isActive", False))

        try:
            import ctypes

            user32 = ctypes.windll.user32
            user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
            # SW_RESTORE 会把已最大化窗口还原到先前尺寸；只有最小化时才调用，
            # 否则 P6 的窗口尺寸会偏离标定布局。
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            # 窗口还原后才回到屏幕内：必须重读矩形，否则最小化时缓存的
            # (-32000, -32000) 会继续当换算原点，后面所有点击/截图都偏出屏幕。
            rect = self._win32_rect(hwnd)
            if rect is not None:
                self._origin = (rect[0], rect[1])
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
            if int(user32.GetForegroundWindow()) == hwnd:
                return True

            # 前台锁定时借前台线程的输入队列再抢一次。
            foreground = int(user32.GetForegroundWindow())
            if foreground:
                current_thread = ctypes.windll.kernel32.GetCurrentThreadId()
                foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
                if foreground_thread:
                    user32.AttachThreadInput(current_thread, foreground_thread, True)
                    user32.SetForegroundWindow(hwnd)
                    user32.BringWindowToTop(hwnd)
                    user32.AttachThreadInput(current_thread, foreground_thread, False)
            rect = self._win32_rect(hwnd)
            if rect is not None:
                self._origin = (rect[0], rect[1])
            return int(user32.GetForegroundWindow()) == hwnd
        except Exception:  # noqa: BLE001 - 拿不到前台不算崩溃，交给调用方判定
            return bool(getattr(target, "isActive", False))

    def is_visible(self, window: WindowInfo) -> bool:  # pragma: no cover
        """窗口是否真的在屏幕上（没最小化、没被隐藏）——截图读回要求这一条。"""

        import pygetwindow  # type: ignore

        for candidate in pygetwindow.getAllWindows():
            if (candidate.title or "") == window.title and self._matches_editor(candidate):
                return bool(getattr(candidate, "visible", False)) and not bool(getattr(candidate, "isMinimized", False))
        return False

    def open_menu(self, menu_path: Sequence[str]) -> None:  # pragma: no cover
        # 菜单结构没标定前不用坐标：Alt 唤出菜单栏 + 首字母，再交给调用方核对。
        self._pyautogui.press("alt")
        for entry in menu_path:
            self._pyautogui.press(entry[0].lower())

    def select_in_hierarchy(self, name: str) -> None:  # pragma: no cover
        self._pyautogui.hotkey("ctrl", "f")
        self._pyautogui.typewrite(name)
        self._pyautogui.press("enter")

    def expand_field(self, field_name: str) -> None:  # pragma: no cover
        self._pyautogui.press("tab")

    def click_field(self, region: Any) -> None:  # pragma: no cover
        """点到字段值区的中心：键入之前必须先让焦点落在这个输入框上。"""

        left, top = self._origin
        try:
            self._pyautogui.click(
                left + int(region.x) + max(int(region.w) // 2, 1),
                top + int(region.y) + max(int(region.h) // 2, 1),
            )
        except Exception as exc:  # noqa: BLE001
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"点不到字段区域（{region.x},{region.y},{region.w},{region.h}）；未继续键入。",
                detail_code="CLICK_UNAVAILABLE",
                field="click",
                value=f"{type(exc).__name__}: {exc}",
            ) from exc

    def select_all(self) -> None:  # pragma: no cover
        self._pyautogui.hotkey("ctrl", "a")

    def input_value(self, field_name: str, value: str) -> None:  # pragma: no cover
        self._pyautogui.typewrite(value)

    def press_enter(self) -> None:  # pragma: no cover
        self._pyautogui.press("enter")

    def read_back(self, field_name: str) -> str:  # pragma: no cover
        raise _refuse(
            "UNSUPPORTED_CAPABILITY",
            "真实读回尚未实现（需要先标定 Inspector 字段位置）；未执行。",
            detail_code="READBACK_NOT_CALIBRATED",
            field="read_back",
            value=field_name,
        )

    def screenshot(self, region: Any) -> Any:  # pragma: no cover - 依赖外部库
        """按窗口内相对坐标截一块区域，返回 PIL 图像对象。"""

        left, top = self._origin
        try:
            return self._pyautogui.screenshot(
                region=(left + int(region.x), top + int(region.y), int(region.w), int(region.h))
            )
        except Exception as exc:  # noqa: BLE001
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"截不到字段区域（{region.x},{region.y},{region.w},{region.h}）；未当作读回成功。",
                detail_code="SCREENSHOT_UNAVAILABLE",
                field="screenshot",
                value=f"{type(exc).__name__}: {exc}",
            ) from exc

    def show_result(self) -> None:  # pragma: no cover
        self._pyautogui.press("f")

    def wait(self, milliseconds: int) -> None:  # pragma: no cover
        self._pyautogui.sleep(max(milliseconds, 0) / 1000.0)


class TextRecognizer(Protocol):
    """把一张字段截图读成文本。`available=False` 时必须让执行器明确拒绝，而不是返回空串。"""

    available: bool

    def read(self, image: Any, kind: str) -> str: ...


class NullRecognizer:
    """没有识别引擎时的占位：明确不可用。"""

    available = False

    def read(self, image: Any, kind: str) -> str:  # pragma: no cover - 不应被调用
        raise RuntimeError("没有可用的文字识别引擎")


def _tesseract_candidates() -> tuple[str, ...]:
    """Windows 上常见的 Tesseract 安装位置；装完不等于在 PATH 里。"""

    return (
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
        os.path.expandvars(r"%PROGRAMFILES%\Tesseract-OCR\tesseract.exe"),
    )


#: 语言包的平台约定目录。刻意放在仓库之外、且路径全 ASCII：
#: tesseract 读不了中文路径，而仓库目录名可能带中文。
TESSDATA_HOME = Path(r"D:\project\Environment\tessdata")


def _is_ascii_path(path: Path) -> bool:
    """tesseract 的命令行参数按系统代码页传参，非 ASCII 路径会直接报 Illegal byte sequence。"""

    try:
        str(path).encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def _tessdata_candidates() -> tuple[Path, ...]:
    """语言包目录：显式环境变量 → 平台约定目录 → 仓库自带。

    为什么不全放仓库：仓库路径可能带中文（例如 `D:\\project\\大挑`），tesseract
    按系统代码页传参，读不了非 ASCII 路径，会报
    `filesystem error: Cannot convert character sequence: Illegal byte sequence`。
    所以默认放在纯 ASCII 的 `D:\\project\\Environment\\tessdata`，与仓库解耦：
    换分支、清仓库都不会把语言包带走。
    """

    candidates: list[Path] = []
    explicit = os.environ.get("TEACHING_TESSDATA_DIR", "").strip()
    if explicit:
        candidates.append(Path(explicit))
    env_dir = os.environ.get("TESSDATA_PREFIX", "")
    if env_dir:
        prefix = Path(env_dir)
        candidates.extend([prefix, prefix / "tessdata"])
    candidates.append(TESSDATA_HOME)
    candidates.append(Path(__file__).resolve().parents[3] / "models" / "tessdata")
    return tuple(item for item in candidates if _is_ascii_path(item))


def _prepare_image(image: Any, factor: int = 2) -> Any:
    """放大字段小图再交给 tesseract。

    为什么必须放大：Unity Inspector 的字号约 12—14px，tesseract 在这个尺寸上
    会把 `Z 0` 读成 `Z\\0`（同一行三个 0 只认出两个），实测放大后同一块区域
    读成 `X 0 Y 0 Z 0`。灰度 + 自动对比度是为了压掉深色主题的底色。

    为什么用 BICUBIC 而不是 LANCZOS：同一张 `1.25` 的截图，2 倍 LANCZOS 会被
    读成 `25)`（首字符被吃掉），BICUBIC、NEAREST 都是 `1.25`；3 倍 LANCZOS 也
    正常。放大插值会影响笔画边缘，这里选实测更稳的那个。
    """

    try:
        from PIL import Image, ImageOps
    except Exception:  # noqa: BLE001 - 没有 Pillow 就把原图交出去，让 read 自己报错
        return image
    try:
        grey = image.convert("L")
    except Exception:  # noqa: BLE001
        return image
    try:
        grey = ImageOps.autocontrast(grey)
        if 0 < grey.height <= 32 and factor > 1:
            grey = grey.resize((grey.width * factor, grey.height * factor), Image.BICUBIC)
    except Exception:  # noqa: BLE001
        return image
    return grey


def _looks_clean(text: str, kind: str) -> bool:
    """判断一次识别结果是否已经"够干净"，用来决定要不要换预处理再试。

    标量字段只有一个数，界面上也就只有那一个数，所以除了数字与符号不该有别的东西：
    `1.25` 干净，`25)`（少了小数点前的 1）、`-0.75 |`（把左边的标签也框进来了）不干净。
    向量字段则是 `X 1.25 Y 2 Z -0.75` 这种带标签的行，只要凑够三个数就算可用。
    """

    cleaned = " ".join(str(text or "").split())
    if kind == "text":
        return bool(cleaned)
    numbers = _NUMBER_RE.findall(cleaned)
    if kind == "scalar":
        return len(numbers) == 1 and cleaned.replace(" ", "") == numbers[0]
    return len(numbers) >= 3


class TesseractRecognizer:
    """基于 pytesseract 的识别器：库、二进制或语言包缺失时 `available=False`，不伪造结果。

    三样东西缺一不可，所以这里把"为什么不可用"写进 `reason`，
    免得界面上只看到 `READBACK_OCR_UNAVAILABLE` 却不知道是没装引擎还是没装中文包。
    """

    def __init__(
        self,
        *,
        lang: str = "chi_sim+eng",
        psm: int = 7,
        tesseract_cmd: str | None = None,
        tessdata_dir: str | Path | None = None,
    ) -> None:
        self._lang = lang
        self._psm = psm
        self._pytesseract: Any = None
        self._config = f"--psm {psm}"
        self.available = False
        self.reason = ""
        self.tesseract_cmd = ""
        self.tessdata_dir = ""
        self.languages: tuple[str, ...] = ()

        try:  # pragma: no cover - 依赖外部库
            import pytesseract  # type: ignore
        except Exception as exc:  # noqa: BLE001
            self.reason = f"pytesseract 未安装：{exc}"
            return

        self._pytesseract = pytesseract

        command = tesseract_cmd or os.environ.get("TESSERACT_CMD") or shutil.which("tesseract") or ""
        if not command:
            command = next((item for item in _tesseract_candidates() if Path(item).exists()), "")
        if not command:
            self.reason = "找不到 tesseract 可执行文件（未安装或不在 PATH）"
            return
        pytesseract.pytesseract.tesseract_cmd = command
        self.tesseract_cmd = command

        data_dir = Path(tessdata_dir) if tessdata_dir else None
        if data_dir is None:
            data_dir = next((item for item in _tessdata_candidates() if (item / "eng.traineddata").exists()), None)
        if data_dir is not None:
            self.tessdata_dir = str(data_dir)
            # 不用 `--tessdata-dir "路径"`：pytesseract 拼命令行时会把引号和路径粘成
            # `"C:\..."/eng.traineddata`，tesseract 就打不开语言包。用环境变量最稳。
            os.environ["TESSDATA_PREFIX"] = str(data_dir)

        try:  # pragma: no cover - 依赖外部库
            pytesseract.get_tesseract_version()
        except Exception as exc:  # noqa: BLE001
            self.reason = f"tesseract 无法执行：{exc}"
            return

        available_langs: set[str] = set()
        probed = False
        try:  # pragma: no cover - 依赖外部库
            available_langs = set(pytesseract.get_languages(config=self._config))
            probed = True
        except Exception:  # noqa: BLE001
            if data_dir is not None and data_dir.is_dir():
                available_langs = {item.stem for item in data_dir.glob("*.traineddata")}
                probed = True

        wanted = [item for item in lang.split("+") if item]
        if probed:
            usable = [item for item in wanted if item in available_langs]
        else:
            # 探测失败不等于没有语言包：退回按请求的语言去识别，错误留给 read() 暴露。
            usable = wanted
        if not usable:
            self.reason = f"语言包缺失：需要 {lang}，可用 {sorted(available_langs) or '无'}"
            return

        self.languages = tuple(usable)
        self._lang = "+".join(usable)
        self.available = True

    def read(self, image: Any, kind: str) -> str:  # pragma: no cover - 依赖外部库
        if not self.available:
            raise RuntimeError(f"Tesseract 不可用：{self.reason}")
        # 一次不干净就换预处理重来：先 2 倍，再原图，最后 3 倍。三种都试过仍不干净
        # 时把最后一次的结果交回去——下游会按"读数不合期望"报 READBACK_MISMATCH，
        # 比吞掉结果或伪造一个数好。
        attempts = (
            (_prepare_image(image, factor=2), "2x"),
            (image, "raw"),
            (_prepare_image(image, factor=3), "3x"),
        )
        last = ""
        for prepared, _label in attempts:
            text = str(
                self._pytesseract.image_to_string(
                    prepared, lang=self._lang, config=self._config_for(kind)
                )
            )
            last = text
            if _looks_clean(text, kind):
                return text
        return last

    def _config_for(self, kind: str) -> str:
        """数值字段按单行读，别的保持原配置。

        这里刻意不用 `tessedit_char_whitelist` 限定字符集：白名单里放不进空格，
        一旦启用，"0.25 2 -0.75" 会被粘成 ".252-0.75"，反而把分隔信息丢了。
        数字误读改在下游 `_normalise_readback` 用固定对照表纠正，并记进证据。
        """

        if kind in {"vector", "scalar"}:
            return f"{self._config} --psm 6"
        return self._config


_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
VECTOR_TOLERANCE = 1e-3

# 向量的三个分量在界面上是三个独立输入框，必须逐个点中再打。
VECTOR_FIELDS = ("position", "rotation_euler", "scale")
AXES = ("x", "y", "z")
# 点中之后到能输入之间的稳定时间（Unity 的输入框要一帧左右才接键盘）。
CLICK_SETTLE_MS = 120


def _numbers(text: str) -> list[float]:
    return [float(match.group()) for match in _NUMBER_RE.finditer(str(text or ""))]


# 数值字段的固定混淆对照：OCR 把 0 认成 @/O/o、把 1 认成 l/I、把 , 认成 . 是常态。
# 只对 vector/scalar 生效，且纠正前后的文本都会写进证据（`ocr_corrections`）。
_NUMERIC_CONFUSION_MAP: dict[str, str] = {
    "@": "0",
    "O": "0",
    "o": "0",
    "Q": "0",
    "l": "1",
    "I": "1",
    "|": "1",
    "S": "5",
    "B": "8",
    ",": ".",
}
_NUMERIC_CONFUSIONS = str.maketrans(_NUMERIC_CONFUSION_MAP)


def _correct_numeric_text(text: str) -> tuple[str, list[str]]:
    notes = [f"{source}->{target}" for source, target in _NUMERIC_CONFUSION_MAP.items() if source in text]
    return text.translate(_NUMERIC_CONFUSIONS), notes


def _normalise_readback(raw: str, kind: str) -> Any:
    """按字段类型把识别结果收敛成可比较的值：文本去空白、向量取前三个数、标量取第一个数。"""

    text = " ".join(str(raw or "").split())
    if kind in {"vector", "scalar"}:
        text, _ = _correct_numeric_text(text)
    if kind == "vector":
        values = _numbers(text)
        return tuple(values[:3]) if len(values) >= 3 else text
    if kind == "scalar":
        tokens = _NUMBER_RE.findall(text)
        if not tokens:
            return text
        if len(tokens) == 1:
            return float(tokens[0])
        # 一个数值框里出现两个数，多半是把左边的轴标签（X/Y/Z）读成了数字
        # （`Z -0.75` → `|-0.75` → 1 和 -0.75）。取更长的那一个：标签只会
        # 读成单个字符，数值不会。
        return float(max(tokens, key=len))
    return "".join(text.split())


def _expected_value(step: Mapping[str, Any], field_name: str, kind: str) -> Any:
    parameters = step.get("parameters") if isinstance(step.get("parameters"), Mapping) else {}
    if field_name not in parameters:
        return None
    value = parameters[field_name]
    if kind == "vector" and isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        try:
            return tuple(float(item) for item in value)[:3]
        except (TypeError, ValueError):
            return str(value)
    if kind == "scalar":
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _values_match(expected: Any, actual: Any, kind: str) -> bool:
    if kind == "vector":
        if not (isinstance(actual, tuple) and isinstance(expected, tuple) and len(actual) == len(expected)):
            return False
        return all(abs(float(a) - float(b)) <= VECTOR_TOLERANCE for a, b in zip(expected, actual))
    if kind == "scalar":
        try:
            return abs(float(expected) - float(actual)) <= VECTOR_TOLERANCE
        except (TypeError, ValueError):
            return str(expected) == str(actual)
    return str(expected) == str(actual)


def _region_payload(region: Any) -> Any:
    """事件流里的矩形：能转 dict 就转，保证 events 可 JSON 序列化。"""

    as_dict = getattr(region, "as_dict", None)
    return dict(as_dict()) if callable(as_dict) else region


@dataclass
class GuiExecutor:
    """把子动作映射到底层后端，并在未标定时拒绝执行。

    `allow_draft` 是给"手工标定"开的一扇窄门：坐标是人对着窗口框出来的，
    但等待时长与操作路径还没用人工参考录像核对过。开了它，动作照做，
    结果里带 `calibration_draft=True` 与 `calibration_source`，
    证据不会被记成"已标定"。默认关，避免不知不觉把草稿当成品。
    """

    backend: Any
    window_title: str | None = None
    require_calibration: bool = True
    recognizer: Any = None
    allow_draft: bool = False
    calls: list[str] = field(default_factory=list)
    # 可选采集回调：菜单矩形点完并等刷新后调用（参数是矩形名），只用于拍"菜单已
    # 展开"的画面给帧窗口当入口证据；回调抛错不影响动作结果，只记一条
    # ``probe_failed`` 事件。
    probe: Any = None
    # 本步键鼠事件流：perform() 入口清空并重置基准时钟，供时间线 L2 渲染。
    events: list[dict[str, Any]] = field(default_factory=list, init=False, repr=False)
    _event_clock: float = field(default=0.0, init=False, repr=False)

    def _window_title(self, calibration: CalibrationProfile) -> str:
        return self.window_title or calibration.window_title or DEFAULT_WINDOW_TITLE

    def _record(self, kind: str, **fields: Any) -> None:
        """记一条键鼠事件；`t` 是相对本步开始（perform 入口）的秒数，保留 3 位小数。"""

        self.events.append(
            {
                "t": round(time.monotonic() - self._event_clock, 3),
                "kind": kind,
                **fields,
            }
        )

    def perform(
        self,
        subaction: str,
        step: Mapping[str, Any],
        *,
        calibration: CalibrationProfile,
    ) -> Mapping[str, Any]:
        """执行一个子动作；入口重置事件流与时钟，返回体顶层带本步 events。"""

        self.events = []
        self._event_clock = time.monotonic()
        draft = not calibration.calibrated
        if self.require_calibration and draft and not self.allow_draft:
            raise _refuse(
                "NOT_READY",
                "界面执行尚未用人工参考录像标定；未执行任何点击或键入，也不会用隐藏 API 代替。",
                detail_code="CALIBRATION_MISSING",
                field="calibration",
                value=str(subaction),
            )

        method_name = SUBACTION_METHODS.get(subaction)
        if method_name is None:
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"未知的可见子动作「{subaction}」；未执行。",
                detail_code="SUBACTION_UNKNOWN",
                field="subaction",
                value=subaction,
            )

        window = self.backend.find_window(self._window_title(calibration))
        if window is None:
            title = self._window_title(calibration)
            raise _refuse(
                "NOT_READY",
                f"找不到标题包含「{title}」的窗口；未执行点击。",
                detail_code="WINDOW_NOT_FOUND",
                field="window",
                value=title,
            )
        focused = bool(getattr(window, "focused", False))
        if not focused:
            focused = bool(self.backend.focus(window))
        if not focused and subaction in FOCUS_REQUIRED_SUBACTIONS:
            raise _refuse(
                "NOT_READY",
                f"窗口「{window.title}」没能切到前台，键入会落到别的窗口上；未执行。",
                detail_code="FOCUS_FAILED",
                field="window",
                value=window.title,
            )
        if subaction in READ_ONLY_SUBACTIONS:
            visible = getattr(self.backend, "is_visible", None)
            if callable(visible) and not visible(window):
                raise _refuse(
                    "NOT_READY",
                    f"窗口「{window.title}」不可见（已最小化或被遮挡），截不到真实画面；未执行。",
                    detail_code="WINDOW_NOT_VISIBLE",
                    field="window",
                    value=window.title,
                )

        self.calls.append(subaction)
        extra = self._dispatch(method_name, subaction, step, calibration)
        result: dict[str, Any] = {
            "ok": True,
            "detail": f"{subaction} 已执行",
            "window": window.as_dict(),
            "focused": focused,
            "calibration_source": calibration.source,
            "calibration_draft": draft,
        }
        if isinstance(extra, Mapping):
            result.update(dict(extra))
        result["events"] = list(self.events)
        return result

    def _click_menu(
        self,
        step: Mapping[str, Any],
        calibration: CalibrationProfile,
        step_id: str,
    ) -> Mapping[str, Any]:
        """照着标定矩形把菜单点开：一级菜单点一下，菜单项再点一下。

        为什么不用 open_menu：那是按 Alt+首字母走的助记键路径，中文界面
        （"文件""保存"）没有对应字母。坐标来自标定档，所以这里缺矩形就拒跑，
        不猜位置。
        """

        fields = _menu_fields(step)
        if not getattr(self.backend, "supports_field_click", False):
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                "当前后端不支持按矩形点击，菜单路径无法执行；未执行。",
                detail_code="CLICK_UNAVAILABLE",
                value=step_id,
            )
        regions: list[tuple[str, Any]] = []
        for name in fields:
            region = calibration.field_region(name)
            if region is None:
                raise _refuse(
                    "NOT_READY",
                    f"标定档里没有「{name}」的矩形，菜单无法按位置点击；未执行。",
                    detail_code="FIELD_NOT_CALIBRATED",
                    field=name,
                    value=step_id,
                )
            regions.append((name, region))

        clicked: list[str] = []
        for index, (name, region) in enumerate(regions):
            self.backend.click_field(region)
            self._record("click", field=name, region=_region_payload(region))
            wait_ms = calibration.menu_open_wait_ms if index == 0 else calibration.inspector_refresh_wait_ms
            self.backend.wait(wait_ms)
            clicked.append(name)
            self._probe_after_click(name)
        return {"click_menu": {"fields": clicked, "step_id": step_id}}

    def _probe_after_click(self, name: str) -> None:
        """点完一个菜单矩形后请外部拍一帧（菜单展开态）。

        画面采集是证据层的事，不是动作本身：回调失败只能让证据缺一帧，不能让
        已经点下去的菜单变成"动作失败"。
        """

        callback = self.probe
        if callback is None:
            return
        try:
            callback(name)
        except Exception as exc:  # noqa: BLE001 - 见上
            self._record("probe_failed", field=name, error=f"{type(exc).__name__}: {exc}")

    def _dispatch(
        self,
        method_name: str,
        subaction: str,
        step: Mapping[str, Any],
        calibration: CalibrationProfile,
    ) -> Mapping[str, Any] | None:
        step_id = str(step.get("step_id") or "")

        if method_name == "click_menu":
            return self._click_menu(step, calibration, step_id)

        if method_name == "open_menu":
            menu_path = _menu_path(step)
            self.backend.open_menu(menu_path)
            self.backend.wait(calibration.menu_open_wait_ms)
            return

        if method_name == "select_in_hierarchy":
            target = str(step.get("target") or "")
            if not target:
                raise _refuse(
                    "INVALID_ARGUMENT",
                    f"步骤 {step_id} 需要选择对象，但配方没有给 target；未执行。",
                    detail_code="TARGET_MISSING",
                    field="target",
                    value=step_id,
                )
            self.backend.select_in_hierarchy(target)
            self.backend.wait(calibration.inspector_refresh_wait_ms)
            return

        if method_name == "expand_field":
            self.backend.expand_field(_field_name(step))
            self.backend.wait(calibration.inspector_refresh_wait_ms)
            return

        if method_name == "input_value":
            return self._input_value(step, calibration, step_id)

        if method_name == "press_enter":
            self.backend.press_enter()
            self.backend.wait(calibration.inspector_refresh_wait_ms)
            return

        if method_name == "read_back":
            return self._read_back(step, calibration, step_id)

        if method_name == "show_result":
            self.backend.show_result()
            self.backend.wait(calibration.inspector_refresh_wait_ms)
            return

        raise _refuse(
            "UNSUPPORTED_CAPABILITY",
            f"子动作「{subaction}」没有对应实现；未执行。",
            detail_code="SUBACTION_UNKNOWN",
            field="subaction",
            value=subaction,
        )

    def _input_value(
        self,
        step: Mapping[str, Any],
        calibration: CalibrationProfile,
        step_id: str,
    ) -> Mapping[str, Any]:
        """键入：先点中字段值区，再全选覆盖，再输入。

        为什么必须点中：真实界面上"当前焦点"是上一次操作的残留，盲打会把数值
        写进别的框（Unity 里上一次点的可能是 Hierarchy 搜索框）。标定档给了
        区域就必须点；没有区域又没有点击能力的后端（脚本后端）保持盲打，
        并在结果里标明这次没有点。
        """

        field_name, values = _input_values(step)
        can_click = bool(getattr(self.backend, "supports_field_click", False)) and callable(
            getattr(self.backend, "click_field", None)
        )
        plan: list[tuple[str, str, Any]] = []
        if field_name in VECTOR_FIELDS:
            for axis, text in zip(AXES, values):
                name = f"{field_name}.{axis}"
                plan.append((name, text, calibration.field_region(name)))
            missing = [name for name, _, region in plan if region is None]
            if missing and can_click:
                raise _refuse(
                    "NOT_READY",
                    f"向量字段「{field_name}」缺少分量区域（{', '.join(missing)}），点不中就不敢打；未键入。",
                    detail_code="VECTOR_COMPONENT_NOT_CALIBRATED",
                    field="fields",
                    value=",".join(missing),
                )
        else:
            plan.append((field_name, values[0], calibration.field_region(field_name)))

        typed: list[dict[str, Any]] = []
        for name, text, region in plan:
            clicked = False
            if region is not None and can_click:
                self.backend.click_field(region)
                self._record("click", field=name, region=_region_payload(region))
                self.backend.wait(CLICK_SETTLE_MS)
                select_all = getattr(self.backend, "select_all", None)
                if callable(select_all):
                    select_all()
                    self._record("key", keys=["ctrl", "a"], purpose="select_all")
                clicked = True
            self.backend.input_value(name, text)
            self._record("type", text=text, field=name)
            self.backend.wait(CLICK_SETTLE_MS)
            self.backend.press_enter()
            self._record("key", keys=["enter"], purpose="commit")
            self.backend.wait(calibration.inspector_refresh_wait_ms)
            typed.append({"field": name, "value": text, "clicked": clicked})

        return {
            "input": {
                "field": field_name,
                "clicked": all(item["clicked"] for item in typed),
                "typed": typed,
                "step_id": step_id,
            }
        }

    def _recognise_region(
        self, region: Any, field_name: str, step_id: str, *, expected: Any = None
    ) -> tuple[str, Any, list[str]]:
        """截一块区域并识别，返回 (原始文本, 归一化值, 数字纠错记录)。

        `expected` 只用于失败诊断：截不到图/没有识别引擎时也要说明本可以拿什么去比。
        """

        screenshot = getattr(self.backend, "screenshot", None)
        if not callable(screenshot):
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"后端没有截图能力，读回「{field_name}」无法证明界面可读；未当作成功。",
                detail_code="SCREENSHOT_UNAVAILABLE",
                field=field_name,
                value=step_id,
                extra=_readback_diagnostics(field_name, region=region, expected=expected)
                | {"capability": "screenshot"},
            )
        try:
            image = screenshot(region)
        except PlatformError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"截取「{field_name}」区域失败；未当作读回成功。",
                detail_code="SCREENSHOT_UNAVAILABLE",
                field=field_name,
                value=f"{type(exc).__name__}: {exc}",
                extra=_readback_diagnostics(field_name, region=region, expected=expected)
                | {"capability": "screenshot"},
            ) from exc
        if image is None:
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"截取「{field_name}」区域没有返回图像；未当作读回成功。",
                detail_code="SCREENSHOT_UNAVAILABLE",
                field=field_name,
                value=step_id,
                extra=_readback_diagnostics(field_name, region=region, expected=expected)
                | {"capability": "screenshot"},
            )

        recognizer = self.recognizer
        if recognizer is None or not bool(getattr(recognizer, "available", False)):
            raise _refuse(
                "UNSUPPORTED_CAPABILITY",
                f"没有可用的文字识别引擎，读回「{field_name}」无法证明界面可读；未当作成功。",
                detail_code="READBACK_OCR_UNAVAILABLE",
                field=field_name,
                value=step_id,
                extra=_readback_diagnostics(field_name, region=region, expected=expected)
                | {"capability": "ocr"},
            )

        raw = recognizer.read(image, region.kind)
        normalised = _normalise_readback(raw, region.kind)
        corrections = (
            _correct_numeric_text(" ".join(str(raw or "").split()))[1]
            if region.kind in {"vector", "scalar"}
            else []
        )
        return raw, normalised, corrections

    def _read_back_components(
        self,
        step: Mapping[str, Any],
        calibration: CalibrationProfile,
        step_id: str,
        field_name: str,
        components: list[tuple[str, Any]],
    ) -> Mapping[str, Any]:
        """向量字段逐个分量读回再拼起来。

        为什么不直接读整行：一行里塞着 X/Y/Z 标签和三个框的边框，OCR 很容易把
        `Z 0` 读成 `Zio`，三个数字只认出两个——分量各有自己的矩形就没有这个问题。
        """

        values: list[float] = []
        raws: list[str] = []
        corrections: list[str] = []
        expected = _expected_value(step, field_name, "vector")
        region_payloads = [region.as_dict() for _, region in components]
        for index, (name, region) in enumerate(components):
            axis_expected = (
                expected[index] if isinstance(expected, tuple) and index < len(expected) else None
            )
            raw, normalised, fixes = self._recognise_region(
                region, name, step_id, expected=axis_expected
            )
            raws.append(str(raw or "").strip())
            corrections.extend(fixes)
            if not isinstance(normalised, (int, float)):
                raise _refuse(
                    "VERIFICATION_FAILED",
                    f"读回「{name}」没有得到数字（界面显示「{raw}」）；未当作成功。",
                    detail_code="READBACK_MISMATCH",
                    field=name,
                    value=str(raw),
                    extra=_readback_diagnostics(
                        name,
                        regions=region_payloads,
                        raw=str(raw),
                        normalised=normalised,
                        expected=axis_expected,
                        match=False,
                    )
                    | {"ocr_corrections": corrections},
                )
            values.append(float(normalised))

        matched: bool | None = None
        if expected is not None:
            matched = _values_match(expected, tuple(values), "vector")
        if matched is False:
            raise _refuse(
                "VERIFICATION_FAILED",
                f"读回「{field_name}」与期望不一致：界面显示「{' '.join(raws)}」，期望「{list(expected)}」；未当作成功。",
                detail_code="READBACK_MISMATCH",
                field=field_name,
                value=f"{values} != {list(expected)}",
                extra=_readback_diagnostics(
                    field_name,
                    regions=region_payloads,
                    raw=" ".join(raws),
                    normalised=values,
                    expected=list(expected) if isinstance(expected, tuple) else expected,
                    match=False,
                )
                | {"ocr_corrections": corrections},
            )
        return {
            "read_back": {
                "field": field_name,
                "channel": "screenshot+ocr",
                "regions": [region.as_dict() for _, region in components],
                "raw": " ".join(raws),
                "normalised": values,
                "expected": list(expected) if isinstance(expected, tuple) else expected,
                "match": matched,
                "ocr_corrections": corrections,
            }
        }

    def _read_back(
        self,
        step: Mapping[str, Any],
        calibration: CalibrationProfile,
        step_id: str,
    ) -> Mapping[str, Any]:
        """读回：有字段矩形就走"截图 → 识别 → 比对"，没有就退回后端自带读回。

        三段能力缺一段都明确拒绝，不降级成 API 读值——那会变成"没看见却声称看得见"。
        """

        field_name = _field_name(step)
        region = calibration.field_region(field_name)
        # 失败时也要说清"本来期望什么"，所以先把期望值算出来，成功/失败共用。
        expected_hint = _expected_value(
            step, field_name, "vector" if field_name in VECTOR_FIELDS else "text"
        )

        if region is None:
            if not bool(getattr(self.backend, "supports_backend_readback", False)):
                raise _refuse(
                    "NOT_READY",
                    f"字段「{field_name}」在标定档里没有区域，真实后端无法读回；未当作成功。",
                    detail_code="FIELD_NOT_CALIBRATED",
                    field=field_name,
                    value=field_name,
                    extra=_readback_diagnostics(
                        field_name, raw=None, expected=expected_hint, match=None
                    ),
                )
            legacy = getattr(self.backend, "read_back", None)
            value = legacy(field_name) if callable(legacy) else None
            if value is None:
                raise _refuse(
                    "NOT_READY",
                    f"步骤 {step_id} 读回「{field_name}」没有结果；未当作成功。",
                    detail_code="READBACK_EMPTY",
                    field=field_name,
                    value=step_id,
                    extra=_readback_diagnostics(
                        field_name, raw=None, expected=expected_hint, match=None
                    ),
                )
            return {
                "read_back": {
                    "field": field_name,
                    "channel": "backend",
                    "region": None,
                    "regions": [],
                    "raw": str(value),
                    "normalised": None,
                    "expected": None,
                    "match": None,
                    "ocr_corrections": [],
                }
            }

        components = _component_regions(calibration, field_name)
        if components and callable(getattr(self.backend, "screenshot", None)):
            return self._read_back_components(step, calibration, step_id, field_name, components)

        raw, normalised, corrections = self._recognise_region(
            region, field_name, step_id, expected=expected_hint
        )
        expected = _expected_value(step, field_name, region.kind)
        matched: bool | None = None
        if expected is not None:
            matched = _values_match(expected, normalised, region.kind)
        if matched is False:
            raise _refuse(
                "VERIFICATION_FAILED",
                f"读回「{field_name}」与期望不一致：界面显示「{raw}」，期望「{expected}」；未当作成功。",
                detail_code="READBACK_MISMATCH",
                field=field_name,
                value=f"{raw} != {expected}",
                extra=_readback_diagnostics(
                    field_name,
                    region=region,
                    raw=raw,
                    normalised=normalised,
                    expected=expected,
                    match=False,
                )
                | {"ocr_corrections": corrections},
            )
        return {
            "read_back": {
                "field": field_name,
                "channel": "screenshot+ocr",
                "region": region.as_dict(),
                "raw": raw,
                "normalised": normalised if not isinstance(normalised, tuple) else list(normalised),
                "expected": list(expected) if isinstance(expected, tuple) else expected,
                "match": matched,
                "ocr_corrections": corrections,
            }
        }


def _menu_fields(step: Mapping[str, Any]) -> tuple[str, ...]:
    """本步要点的矩形名：配方可用 menu_fields 指定，默认"菜单标题+菜单项"。"""

    raw = step.get("menu_fields")
    if isinstance(raw, str) and raw.strip():
        return tuple(part.strip() for part in raw.split(",") if part.strip())
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        names = tuple(str(part).strip() for part in raw if str(part).strip())
        if names:
            return names
    return MENU_FIELD_DEFAULTS


def _menu_path(step: Mapping[str, Any]) -> list[str]:
    raw = step.get("menu_path")
    if isinstance(raw, str) and raw.strip():
        return [part.strip() for part in raw.split("/") if part.strip()]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [str(part) for part in raw if str(part).strip()]
    raise _refuse(
        "INVALID_ARGUMENT",
        "配方没有给出菜单路径，无法在界面上打开面板；未执行。",
        detail_code="MENU_PATH_MISSING",
        field="menu_path",
        value=str(step.get("step_id") or ""),
    )


def _component_regions(
    calibration: CalibrationProfile, field_name: str
) -> list[tuple[str, Any]]:
    """向量字段的三个分量矩形；缺一个就返回空列表（改用整行矩形）。"""

    if field_name not in VECTOR_FIELDS:
        return []
    found: list[tuple[str, Any]] = []
    for axis in AXES:
        name = f"{field_name}.{axis}"
        region = calibration.field_region(name)
        if region is None:
            return []
        found.append((name, region))
    return found


def _input_values(step: Mapping[str, Any]) -> tuple[str, list[str]]:
    """这一步要输入哪个字段、输入哪几个值。

    标量字段给一个值；`position`／`rotation_euler`／`scale` 给三个分量值，
    执行器按 `字段.x/.y/.z` 找各自的矩形逐框点进去。
    """

    parameters = step.get("parameters") if isinstance(step.get("parameters"), Mapping) else {}
    for key in ("name", "primitive", "component_type"):
        if key in parameters:
            return key, [str(parameters[key])]
    for key in VECTOR_FIELDS:
        value = parameters.get(key)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return key, [str(item) for item in value]
    raise _refuse(
        "INVALID_ARGUMENT",
        "配方这一步没有可输入的参数；未执行。",
        detail_code="INPUT_VALUE_MISSING",
        field="parameters",
        value=str(step.get("step_id") or ""),
    )


def _input_field(step: Mapping[str, Any]) -> tuple[str, str]:
    parameters = step.get("parameters") if isinstance(step.get("parameters"), Mapping) else {}
    for key in ("name", "primitive", "component_type"):
        if key in parameters:
            return key, str(parameters[key])
    for key in ("position", "rotation_euler", "scale"):
        value = parameters.get(key)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return key, ",".join(str(item) for item in value)
    raise _refuse(
        "INVALID_ARGUMENT",
        "配方这一步没有可输入的参数；未执行。",
        detail_code="INPUT_VALUE_MISSING",
        field="parameters",
        value=str(step.get("step_id") or ""),
    )


def _field_name(step: Mapping[str, Any]) -> str:
    """读回/展开字段名：有参数就用参数名，场景动作用固定字段。"""

    parameters = step.get("parameters") if isinstance(step.get("parameters"), Mapping) else {}
    for key in ("name", "primitive", "component_type", "position", "rotation_euler", "scale"):
        if key in parameters:
            return key
    action = str(step.get("action") or "")
    if action.endswith("scene.save"):
        return "is_dirty"
    if action.endswith("scene.reopen"):
        return "active_scene"
    return "value"
