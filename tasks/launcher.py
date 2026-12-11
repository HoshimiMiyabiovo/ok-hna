import os
import re
import time

import psutil
import win32gui
from ok import BaseTask, TaskDisabledException, og
from ok.device.interaction import PynputInteraction
from ok.util.process import execute, is_admin

GAME_EXE = "NexusAnima.exe"
# 启动器有两层进程：安装根目录的 launcher.exe 只是引导壳，实测启动后 0.2s 就退
# （官方 launcher.log：Application Started → 同秒 Log End），真正带窗口的是版本目录下
# 的 HYP.exe（窗口标题「崩坏：因缘精灵」）。2026-12-03 实机事故：等 launcher.exe 等满
# 120s 判超时，等的进程名根本不对，整轮任务在 2 分 5 秒里白跑。
LAUNCHER_BOOTSTRAP_EXE = "launcher.exe"
LAUNCHER_UI_EXE = "HYP.exe"
# 米哈游系启动器同名（星穹铁道的启动器也是 HYP.exe），靠窗口标题消歧
LAUNCHER_UI_TITLE = "崩坏：因缘精灵"
DEFAULT_LAUNCHER_PATH = r"H:\Program Files\Game\Nexus Anima\launcher.exe"
# 等界面进程超时：引导壳瞬间就退，真正慢的是启动器冷启动（拉起+登录+进主世界）
LAUNCHER_UI_TIMEOUT = 180
# 点「开始游戏」后等游戏进程的上限（热更补丁在启动器阶段下完才起进程）
GAME_START_TIMEOUT = 600
# 点击生效确认窗口：20s 内既没游戏进程、启动器窗口也没隐藏 = 这一下没点进去
CLICK_VERIFY_SEC = 20
# 点不进去就重点，最多 3 次（每次前重新确认交互是 Pynput）
CLICK_START_MAX_ATTEMPTS = 3
# 等交互后端切到 Pynput 的上限：RefreshAdb 线程异步替换 interaction 实例
INTERACTION_READY_TIMEOUT = 10
CLICK_RETRY_INPUT_TIMEOUT = 5
LAUNCHER_UPDATE_PATTERN = re.compile(r"更新")

LOGIN_PAGE_PATTERN = re.compile(r"开始游戏|点击开始")
RESTART_REQUIRED_PATTERN = re.compile(r"需要重启客户端|重启客户端")
MAIN_WORLD_FEATURES = ("main_world_bag", "main_world_esc_badge")
MAIN_WORLD_THRESHOLD = 0.70
MAX_CLIENT_RESTARTS = 2
WM_CLOSE = 0x0010
HEARTBEAT_INTERVAL = 30
# 热更补丁可能在旧客户端退出阶段才落盘（2026-12-02 实机 WM_CLOSE 后进程存活数分钟）
CLIENT_EXIT_TIMEOUT = 300
# 启动器更新耗时不可预估，期间靠心跳日志避免被外部日志停滞熔断误杀
UPDATE_WAIT_TIMEOUT = 900

GAME_CAPTURE_CONFIG = {
    "windows": {
        "exe": GAME_EXE,
        # ensure_capture 的 interaction 只接受字符串（传列表会破坏 interacting 类解析）；
        # 0.75.2 起游戏内 UI 忽略 PostMessage 注入，必须用 Pynput 真实输入；
        # Pynput 要求窗口前台（on_run 会自动切前台），后台状态下不会点击也不会抓帧
        "interaction": "Pynput",
        "capture_method": ["WGC", "BitBlt_RenderFull", "BitBlt"],
    }
}

LAUNCHER_CAPTURE_CONFIG = {
    "windows": {
        # 截图目标必须指向真正持有窗口的 HYP.exe；按引导壳 launcher.exe 找永远没有窗口
        "exe": LAUNCHER_UI_EXE,
        # 同名启动器消歧：find_hwnd 对 str 标题做全等匹配，传编译后的正则走 re.search，
        # 标题带后缀（如「崩坏：因缘精灵 - 更新中」）也不会漏
        "title": re.compile(LAUNCHER_UI_TITLE),
        # 启动器同样走真实点击，保证与游戏内交互方式一致
        "interaction": "Pynput",
        "capture_method": ["WGC", "BitBlt_RenderFull", "BitBlt"],
    }
}


class AutoStartGameTask(BaseTask):
    """任务启动前确保游戏已打开：enable_after_start 会在任何任务之前先执行它。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "自动拉起游戏"
        self.description = "任务开始前检查游戏进程：未打开时用启动器拉起并进入主世界，已打开则跳过"
        self.enable_after_start = True

    def run(self):
        if not is_admin():
            raise TaskDisabledException(
                "游戏进程以管理员权限运行，本程序必须以管理员身份启动才能操作游戏窗口（右键程序 → 以管理员身份运行）")
        launcher = self.get_task_by_class(LauncherTask)
        if launcher is None:
            raise TaskDisabledException("启动任务未注册，无法自动拉起游戏")
        if launcher._find_process(GAME_EXE):
            self.log_info("游戏已在运行，跳过自动拉起")
            return
        self.log_info("未检测到游戏进程，交给启动任务用启动器拉起")
        try:
            launcher.run()
        except Exception:
            self._abort_pending_tasks()
            raise

    def _abort_pending_tasks(self):
        # 拉起失败后同批任务继续跑只会无窗口重复超时，直接停掉
        for task in list(self.executor.onetime_tasks):
            if task is not self and task.enabled:
                task.disable()


class LauncherTask(BaseTask):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "启动游戏"
        self.description = "启动启动器并进入游戏：点击启动器与游戏登录页的开始按钮，确认进入主世界"
        self.default_config.update({"Launcher Path": DEFAULT_LAUNCHER_PATH})
        self._restart_count = 0

    def run(self):
        if not is_admin():
            raise TaskDisabledException(
                "游戏进程以管理员权限运行，本程序必须以管理员身份启动才能操作游戏窗口（右键程序 → 以管理员身份运行）")
        self._restart_count = 0
        if self._find_process(GAME_EXE):
            self.log_info("游戏已在运行，直接切换到游戏窗口")
            self._attach_game()
            self._enter_game(already_running=True)
            return

        self._launch_game_from_launcher()
        self._attach_game()
        self._enter_game()

    def _launch_game_from_launcher(self):
        if self._find_process(GAME_EXE):
            self.log_info("检测到游戏进程已自行重启，直接接管")
            return
        self._start_launcher()
        # 等带窗口的界面进程 HYP.exe，不是 0.2s 就退的引导壳 launcher.exe；
        # 按 exe 路径前缀限定在本站安装根目录，避免命中星穹铁道等同名启动器
        if not self._wait_process(LAUNCHER_UI_EXE, LAUNCHER_UI_TIMEOUT, "启动器进程",
                                  exe_path_prefix=self._launcher_root()):
            # 失败必须落截图 + 全量 OCR：12-03 #633 / 12-05 #666 都只留了一句超时，
            # 现场画面全靠人回忆（#666 的「截图=无」就是这么来的）
            self._raise_enter_game_failed("等待启动器进程超时")
        self._ensure_capture(LAUNCHER_CAPTURE_CONFIG)
        # 点击必须走真实鼠标：set_interaction 只换「待用类」，真正干活的 interaction
        # 实例由 RefreshAdb 线程异步替换，抢在切换前点会退回 PostMessage（2026-12-05 #666）
        self._ensure_real_input()
        self._click_start_until_game_starts()

        self.log_info("等待游戏进程启动（如有热更补丁会先应用）")
        if not self._wait_process(GAME_EXE, GAME_START_TIMEOUT, "游戏进程"):
            self._raise_enter_game_failed(
                "等待游戏进程超时，请确认启动器已登录且没有卡在更新")

    def _ensure_real_input(self, timeout=INTERACTION_READY_TIMEOUT):
        """等设备交互真正切到 Pynput（真实鼠标输入），切不到就强制换上。

        2026-12-05 实机（失败记录 #666）：第一次 ensure_capture 因启动器窗口还没创建
        就失败，第二次成功后 `set_interaction('Pynput')` 只把 win_interaction_class
        换成 Pynput，干活的 interaction 实例仍由 RefreshAdb 线程的 do_start 异步替换。
        这一轮 do_start 的 `update:use WGC capture` 只比点击早 35ms → 点击走了
        PostMessage → HYP.exe（Qt/CEF 启动器）完全不响应 → ok-hna 空等 600s，
        游戏从未启动（游戏 Player.log 当天没有任何新写入）。点之前必须确认交互就绪。
        """
        device_manager = getattr(self.executor, 'device_manager', None)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if isinstance(getattr(self.executor, 'interaction', None), PynputInteraction):
                return True
            if device_manager is not None:
                # set_interaction 在配置值已经等于目标名时整段跳过（见 config.py 注释），
                # 先把配置值改成别的名字才能强制它走重建分支
                if device_manager.config.get('interaction') == 'Pynput':
                    device_manager.config['interaction'] = 'PostMessage'
                device_manager.set_interaction('Pynput')
            self._safe_sleep(0.2)
        device_manager = getattr(self.executor, 'device_manager', None)
        if device_manager is not None and getattr(device_manager, 'hwnd_window', None) is not None:
            # 兜底：照框架 do_start 的做法直接换上真实输入实例，避免整轮白等 600s
            device_manager.win_interaction_class = PynputInteraction
            device_manager.interaction = PynputInteraction(
                device_manager.capture_method, device_manager.hwnd_window)
            self.log_info("交互后端超时未切换，已直接换上 Pynput 实例")
            return True
        self.log_info("交互后端不是 Pynput，点击可能被窗口忽略")
        return False

    def _click_start_until_game_starts(self, verify_timeout=CLICK_VERIFY_SEC,
                                       attempts=CLICK_START_MAX_ATTEMPTS):
        """点「开始游戏」并确认真的生效：没反应就重点，最多 attempts 次。

        12-05 那一轮点完就只等进程，一次性点击没生效就白等 600s；现在每次点完先看
        20s：游戏进程出现、或启动器自己隐藏（在起游戏/热更）都算生效。
        """
        for attempt in range(1, attempts + 1):
            self._click_start()
            if self._wait_game_started(verify_timeout):
                return True
            if self._launcher_updating():
                self.log_info("启动器正在更新游戏，保持等待（不再重复点击）")
                return False
            if attempt < attempts:
                self.log_info(
                    f"点击「开始游戏」后 {verify_timeout}s 游戏进程未启动、启动器窗口仍在，"
                    f"重新点击（第 {attempt + 1}/{attempts} 次）")
                self._ensure_real_input(timeout=CLICK_RETRY_INPUT_TIMEOUT)
        try:
            self.screenshot("launcher_click_no_effect")
            self.ocr(log=True)
        except Exception as exc:
            self.log_info(f"点击无效果取证失败: {exc}")
        self.log_info("多次点击「开始游戏」后游戏仍未启动，按进程预算继续等待")
        return False

    def _wait_game_started(self, timeout):
        """确认点击生效：游戏进程出现，或启动器窗口自己隐藏（游戏/热更启动中）。"""
        start = time.time()
        while time.time() - start < timeout:
            if self._find_process(GAME_EXE):
                return True
            if not self._launcher_window_visible():
                self.log_info("启动器窗口已隐藏，点击已生效，游戏启动中")
                return True
            self._safe_sleep(1)
        return False

    def _launcher_window_visible(self):
        hwnd = getattr(self.hwnd, 'hwnd', 0)
        if not hwnd:
            return False
        try:
            return bool(win32gui.IsWindow(hwnd) and win32gui.IsWindowVisible(hwnd))
        except Exception:
            return False

    def _launcher_updating(self):
        try:
            return bool(self.ocr(match=LAUNCHER_UPDATE_PATTERN,
                                 box=self.box_of_screen(0.55, 0.7, 1.0, 1.0)))
        except Exception as exc:
            self.log_info(f"检查启动器更新状态失败: {exc}")
            return False

    def _attach_game(self):
        self._ensure_capture(GAME_CAPTURE_CONFIG)
        self._ensure_real_input()
        # Pynput 只在前台抓帧/点击，切完截图目标立刻把游戏窗口切到前台
        self.hwnd.bring_to_front()
        self._wait_connection()
        error = og.app.start_controller.check_resolution()
        if error:
            raise TaskDisabledException(error)
        self.log_info("游戏截图已就绪")

    def _enter_game(self, already_running=False):
        deadline = time.time() + (60 if already_running else 300)
        # Pynput 只在前台点击/抓帧，先把游戏窗口切到前台
        self.hwnd.bring_to_front()
        while time.time() < deadline:
            self.next_frame()
            if self._is_in_main_world():
                self.log_info("已进入主世界（HUD 特征已确认）")
                return
            if self._restart_required():
                self._restart_game_client()
                return self._enter_game(already_running=True)
            if self.ocr(match=LOGIN_PAGE_PATTERN):
                self._click_login_until_ingame()
                return
            self.sleep(1)
        self._raise_enter_game_failed("等待登录页或主世界界面超时")

    def _click_login_until_ingame(self, timeout=600):
        deadline = time.time() + timeout
        last_click = 0.0
        while time.time() < deadline:
            self.next_frame()
            if self._is_in_main_world():
                self.log_info("已进入主世界（HUD 特征已确认）")
                return
            if self._restart_required():
                self._restart_game_client()
                return self._click_login_until_ingame(timeout=timeout)
            boxes = self.ocr(match=LOGIN_PAGE_PATTERN)
            if boxes and time.time() - last_click >= 3:
                if not self.hwnd.is_foreground():
                    self.log_info("将游戏窗口切换到前台")
                    self.hwnd.bring_to_front()
                    self.sleep(0.5)
                box = boxes[0]
                self.log_info(f"点击登录页按钮: {box.name} {box}")
                self.click(box, after_sleep=1.5)
                last_click = time.time()
            else:
                self.sleep(1)
        self._raise_enter_game_failed("点击登录页按钮后未确认进入主世界")

    def _is_in_main_world(self):
        return all(self.find_one(name, threshold=MAIN_WORLD_THRESHOLD) for name in MAIN_WORLD_FEATURES)

    def _restart_required(self):
        return bool(self.ocr(match=RESTART_REQUIRED_PATTERN))

    def _restart_game_client(self):
        if self._restart_count >= MAX_CLIENT_RESTARTS:
            self._raise_enter_game_failed(
                f"客户端已连续 {self._restart_count} 次要求重启应用更新，放弃重试")
        self._restart_count += 1
        self.screenshot("client_restart_required")
        self.ocr(log=True)
        process = self._find_process(GAME_EXE)
        if process is None:
            self.log_info("客户端要求重启更新，但进程已退出，直接经启动器重新拉起")
        else:
            pid = process.pid
            self.log_info(f"客户端提示需要重启应用更新（PID {pid}），关闭客户端等待补丁落盘")
            self._close_game_window()
            if not self._wait_pid_gone(pid, CLIENT_EXIT_TIMEOUT):
                self.log_info("旧客户端未在限时内退出，强制结束进程")
                self._terminate_pid(pid)
                if not self._wait_pid_gone(pid, 15):
                    raise TaskDisabledException("关闭游戏进程失败，无法应用客户端更新")
            self.log_info("旧客户端已退出")
        # 补丁由启动器在下次启动时应用，直启 NexusAnima.exe 会绕开更新流程
        self._launch_game_from_launcher()
        self._attach_game()
        self.log_info("客户端已重启，继续进入游戏")

    def _close_game_window(self):
        hwnd = getattr(self.hwnd, "hwnd", None)
        if hwnd:
            self.log_info("发送 WM_CLOSE 关闭游戏窗口")
            try:
                win32gui.PostMessage(hwnd, WM_CLOSE, 0, 0)
            except Exception as exc:
                self.log_info(f"WM_CLOSE 发送失败: {exc}")
        self._safe_sleep(2)

    def _safe_sleep(self, seconds):
        # Pynput 下窗口不存在时 should_capture() 为 False，TaskExecutor.sleep 只在前台才计时，
        # 会无限阻塞（2026-12-02 实机 WM_CLOSE 后 sleep(2) 卡死 721s）；进程级等待改用本方法，
        # check_enabled 保证任务被外部停止时仍能中断
        deadline = time.time() + seconds
        while True:
            self.executor.check_enabled()
            remaining = deadline - time.time()
            if remaining <= 0:
                return
            time.sleep(min(0.5, remaining))

    def sleep(self, timeout):
        """覆盖 BaseTask.sleep：所有 click/send_key 的 after_sleep 都走这里。

        2026-12-04 实机三连（10:09 / 12:54 / 20:25）：启动器 OCR 命中「开始游戏」并点击后，
        启动器窗口立刻隐藏（visible:False）切到游戏启动，紧接着 `click(..., after_sleep=2)`
        里的 `TaskExecutor.sleep(2)` 因为 `interaction.should_capture()` 为 False 永不倒计时
        （ok/task/TaskExecutor.py:460 走 else 分支只 wait 0.1s），任务永久卡在点击后的睡眠里：
        10:09 那轮卡满 GameAuto 的 2400s 判超时（失败记录 #648），12:54 与 20:25 同样卡死，
        而游戏其实早就起来了，停在标题页「开始游戏」等点击。
        改走 `_safe_sleep`：照样计时、仍可被外部停止。
        """
        self._safe_sleep(timeout)
        return True

    def _wait_pid_gone(self, pid, timeout):
        start = time.time()
        next_log = start + HEARTBEAT_INTERVAL
        while time.time() - start < timeout:
            if not self._pid_running(pid):
                return True
            now = time.time()
            if now >= next_log:
                next_log = now + HEARTBEAT_INTERVAL
                self.log_info(f"等待客户端退出以应用补丁，已等待 {int(now - start)}s")
            self._safe_sleep(1)
        return False

    def _pid_running(self, pid):
        try:
            process = psutil.Process(pid)
            return (process.name() or "").lower() == GAME_EXE.lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False

    def _terminate_pid(self, pid):
        try:
            psutil.Process(pid).terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied) as exc:
            self.log_info(f"结束游戏进程失败: {exc}")

    def _raise_enter_game_failed(self, reason):
        self.screenshot("enter_game_failed")
        self.ocr(log=True)
        raise TaskDisabledException(f"{reason}，已保存截图与当前全量 OCR 文本，请检查是否有新弹窗、更新提示或网络异常")

    def _start_launcher(self):
        if self._find_process(LAUNCHER_UI_EXE, self._launcher_root()):
            self.log_info("启动器界面进程已在运行，直接复用窗口")
            return
        launcher_path = self.config.get("Launcher Path") or DEFAULT_LAUNCHER_PATH
        if not os.path.isfile(launcher_path):
            raise TaskDisabledException(f"启动器路径不存在: {launcher_path}")
        self.log_info(f"启动启动器: {launcher_path}")
        # 引导壳 launcher.exe 自己会退，界面由 HYP.exe 承载；
        # --game=abc_cn 与开始菜单快捷方式一致（不传时靠 config.ini 也能兜住）
        if not execute(launcher_path, "--game=abc_cn"):
            raise TaskDisabledException(f"启动器启动失败: {launcher_path}")

    def _launcher_root(self):
        """启动器安装根目录：同名启动器（星穹铁道也是 HYP.exe）按此目录区分。"""
        launcher_path = self.config.get("Launcher Path") or DEFAULT_LAUNCHER_PATH
        return os.path.normcase(os.path.abspath(os.path.dirname(launcher_path)))

    def _click_start(self, timeout=180, update_timeout=UPDATE_WAIT_TIMEOUT):
        self.log_info("在启动器中查找「开始游戏」按钮")
        self.hwnd.bring_to_front()
        start = time.time()
        update_seen_at = None
        last_update_log = 0.0
        while True:
            if update_seen_at is None:
                if time.time() - start >= timeout:
                    raise TaskDisabledException("启动器未找到「开始游戏」按钮，可能未登录或界面有变化")
            elif time.time() - update_seen_at >= update_timeout:
                raise TaskDisabledException(
                    f"启动器更新游戏超过 {update_timeout}s 未完成，请手动确认更新状态")
            # Pynput 下窗口不在前台时 next_frame 会卡在框架 sleep 上，先切前台再取帧
            if not self.hwnd.is_foreground():
                self.log_info("将启动器窗口切换到前台")
                self.hwnd.bring_to_front()
                self._safe_sleep(0.5)
                continue
            self.next_frame()
            boxes = self.ocr(match=["开始游戏", "进入游戏"], log=True)
            if boxes:
                box = max(boxes, key=lambda b: b.y)
                if not self.hwnd.is_foreground():
                    self.log_info("将启动器窗口切换到前台")
                    self.hwnd.bring_to_front()
                    self._safe_sleep(0.5)
                    continue
                self.log_info(f"点击启动器按钮: {box.name} {box}")
                self.click(box, after_sleep=2)
                return
            update = self.ocr(match=LAUNCHER_UPDATE_PATTERN,
                              box=self.box_of_screen(0.55, 0.7, 1.0, 1.0))
            if update:
                now = time.time()
                if update_seen_at is None:
                    update_seen_at = now
                    last_update_log = now
                    self.log_info("启动器正在更新游戏，等待更新完成后再点开始")
                elif now - last_update_log >= HEARTBEAT_INTERVAL:
                    last_update_log = now
                    self.log_info(f"启动器更新进行中，已等待 {int(now - update_seen_at)}s")
            self._safe_sleep(1)

    def _find_process(self, exe_name, exe_path_prefix=None):
        for process in psutil.process_iter(["name", "exe"]):
            try:
                if (process.info["name"] or "").lower() != exe_name.lower():
                    continue
                if exe_path_prefix and not self._exe_under(process, exe_path_prefix):
                    continue
                return process
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return None

    @staticmethod
    def _exe_under(process, exe_path_prefix):
        """进程 exe 是否位于指定目录前缀下（同名启动器消歧）。"""
        try:
            exe = process.info.get("exe")
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False
        if not exe:
            return False
        try:
            norm_exe = os.path.normcase(os.path.abspath(exe))
            norm_prefix = os.path.normcase(os.path.abspath(exe_path_prefix)).rstrip("\\") + "\\"
        except OSError:
            return False
        return norm_exe.startswith(norm_prefix)

    def _wait_process(self, exe_name, timeout, description=None, exe_path_prefix=None):
        description = description or exe_name
        start = time.time()
        next_log = start + HEARTBEAT_INTERVAL
        while time.time() - start < timeout:
            if self._find_process(exe_name, exe_path_prefix):
                return True
            now = time.time()
            if now >= next_log:
                next_log = now + HEARTBEAT_INTERVAL
                self.log_info(f"等待{description}启动，已等待 {int(now - start)}s")
            self._safe_sleep(2)
        return False

    def _ensure_capture(self, capture_config, timeout=120):
        last_error = None
        start = time.time()
        while time.time() - start < timeout:
            try:
                self.log_info(f"切换截图目标: {capture_config['windows']['exe']}")
                self.executor.device_manager.ensure_capture(capture_config)
                return
            except Exception as e:
                last_error = e
                self.log_info(f"切换截图目标失败，重试中: {e}")
                self._safe_sleep(2)
        raise TaskDisabledException(f"无法切换到目标窗口: {last_error}")

    def _wait_connection(self, timeout=30):
        start = time.time()
        while time.time() - start < timeout:
            if self.executor.connected():
                return
            self.executor.device_manager.refresh()
            self._safe_sleep(2)
        raise TaskDisabledException("游戏截图连接超时")
