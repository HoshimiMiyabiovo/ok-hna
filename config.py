import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent

version = "0.1.0"


def reset_saved_device_interaction(config_folder: Path):
    """把 devices.json 记住的交互重置为 PostMessage。

    关键原因：框架的 set_interaction 在配置值已经等于目标名时会直接跳过、
    连交互类都不换。保存值若还是 Pynput，进入游戏后的 ensure_capture("Pynput")
    就成了空操作，点击会一直走 PostMessage（0.75.2 下游戏 UI 不响应）。
    另外也是冷启动双保险：顶层 interaction 只列 PostMessage 时启动已不会选中
    Pynput；若以后列表又加回 Pynput，无窗口时 should_capture() 恒为 False，
    TaskExecutor.sleep 不计时，第一个任务永远轮不到执行（11-29/30 实机 12 分钟
    停滞）。游戏内再由 launcher/daily 的 ensure_capture 显式切到 Pynput。
    """
    path = config_folder / "devices.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or data.get("interaction") == "PostMessage":
        return
    data["interaction"] = "PostMessage"
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding="utf-8")
    except OSError:
        pass


reset_saved_device_interaction(ROOT / "configs")

config = {
    "version": version,
    "gui_title": "ok-hna",
    "game_name": "崩坏：因缘精灵",
    "gui": {"type": "qt"},
    "debug": False,
    "custom_tasks": True,
    "config_folder": str(ROOT / "configs"),
    "screenshots_folder": str(ROOT / "screenshots"),
    "ocr": {
        "lib": "onnxocr",
        "auto_simplify": True,
        "params": {
            "use_npu": False,
        },
    },
    "windows": {
        "exe": ["NexusAnima.exe"],
        # 游戏以管理员运行，程序需管理员权限。启动/设备准备阶段必须用 PostMessage：
        # 后台也能抓帧，且无窗口冷启动时框架取首帧不会死等前台（devices.json 保存的
        # Pynput 已在上面重置为 PostMessage）；进入游戏后的点击由 launcher/daily 的
        # ensure_capture 切到 Pynput（0.75.2 起游戏内 UI 只接受真实输入，窗口必须前台）
        "interaction": ["PostMessage"],
        "capture_method": ["WGC", "BitBlt_RenderFull", "BitBlt"],
        "check_hdr": False,
        "force_no_hdr": False,
        "require_bg": False,
        "start_exe": False,
    },
    "start_timeout": 120,
    "supported_resolution": {
        "ratio": "16:9",
        "min_size": (1280, 720),
    },
    "template_matching": {
        "template_folder": str(ROOT / "assets" / "templates"),
        "default_threshold": 0.8,
    },
    "onetime_tasks": [
        ["tasks.launcher", "LauncherTask"],
        ["tasks.launcher", "AutoStartGameTask"],
        ["tasks.daily", "DailyActivityTask"],
        ["tasks.welfare", "WelfareTask"],
    ],
    "trigger_tasks": [],
    "mcp": {
        "enabled": False,
        "port": 8765,
        "artifact_directory": str(ROOT / "logs" / "mcp"),
    },
}
