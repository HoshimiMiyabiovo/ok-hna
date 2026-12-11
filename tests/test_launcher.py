import copy
import json
import shutil
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tasks.launcher as launcher_module
from config import config, reset_saved_device_interaction
from ok import og
from ok.device.interaction import PynputInteraction
from ok.task.exceptions import TaskDisabledException
from ok.test.TaskTestCase import TaskTestCase
from tasks.launcher import (GAME_CAPTURE_CONFIG, LAUNCHER_CAPTURE_CONFIG, LOGIN_PAGE_PATTERN,
                            RESTART_REQUIRED_PATTERN, AutoStartGameTask, LauncherTask)


class TestLauncherLoginPage(TaskTestCase):
    task_class = LauncherTask
    config = copy.deepcopy(config)

    @classmethod
    def setUpClass(cls):
        cls.config['gui'] = None
        # 测试运行会保存设备/任务配置，隔离到临时目录避免污染项目 configs
        # 本机沙箱禁止删除临时目录里的子目录，tempfile.TemporaryDirectory 的清理会硬报错；
        # 这里用 mkdtemp + 忽略错误的 rmtree，隔离等价但清理失败不算测试失败
        cls._tmp_config = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls._tmp_config, True)
        cls.config['config_folder'] = str(cls._tmp_config)
        cls.config['screenshots_folder'] = str(cls._tmp_config / 'screenshots')
        super().setUpClass()

    def test_start_game_page_detected_as_login(self):
        self.set_image(str(ROOT / 'ok_templates' / 'login_start_game.png'))
        boxes = self.task.ocr(match=LOGIN_PAGE_PATTERN)
        self.assertTrue(boxes, '未识别到「开始游戏」按钮')
        self.assertFalse(self.task._is_in_main_world(), '登录页不应被判定为主世界')

    def test_click_start_page_detected_as_login(self):
        self.set_image(str(ROOT / 'ok_templates' / 'login_click_start.png'))
        boxes = self.task.ocr(match=LOGIN_PAGE_PATTERN)
        self.assertTrue(boxes, '未识别到「点击开始」')
        self.assertFalse(self.task._is_in_main_world(), '登录页不应被判定为主世界')

    def test_cutscene_not_main_world(self):
        self.set_image(str(ROOT / 'ok_templates' / 'in_game_cutscene.png'))
        self.assertFalse(self.task._is_in_main_world(), '过场剧情阶段不应被判定为主世界')
        self.assertFalse(self.task.ocr(match=LOGIN_PAGE_PATTERN), '过场阶段不应识别到登录页按钮')

    def test_updated_main_world_detected_by_hud(self):
        self.set_image(str(ROOT / 'ok_templates' / 'in_game_main_world_updated.png'))
        self.assertTrue(self.task._is_in_main_world(), '旧版主世界画面应同时匹配到背包和 Esc HUD 特征')
        self.assertFalse(self.task.ocr(match=LOGIN_PAGE_PATTERN), '主世界不应残留登录页按钮')

    def test_live_hud_main_world_detected(self):
        self.set_image(str(ROOT / 'ok_templates' / 'in_game_main_world_hud.png'))
        self.assertTrue(self.task._is_in_main_world(), '实机主世界帧应命中背包与 Esc HUD 特征')
        self.assertFalse(self.task.ocr(match=RESTART_REQUIRED_PATTERN), '主世界不应识别到重启提示')

    def test_restart_required_modal_detected(self):
        self.set_image(str(ROOT / 'ok_templates' / 'in_game_restart_required.png'))
        self.assertTrue(self.task._restart_required(), '应识别到「需要重启客户端」提示')
        self.assertFalse(self.task._is_in_main_world(), '重启提示页不是主世界')

    def test_game_uses_foreground_pynput(self):
        # 0.75.2 起游戏内 UI 忽略 PostMessage，必须用前台真实输入
        self.assertEqual(GAME_CAPTURE_CONFIG['windows']['interaction'], 'Pynput')
        self.assertEqual(LAUNCHER_CAPTURE_CONFIG['windows']['interaction'], 'Pynput')

    def test_startup_interaction_guards_no_window_cold_start(self):
        # 无窗口冷启动时顶层 interaction 不能落到 Pynput：否则框架取首帧前
        # TaskExecutor.sleep 会死等前台（2026-11-29/30 实机 12 分钟停滞）
        self.assertNotIn('Pynput', config['windows']['interaction'])
        self.assertIn('PostMessage', config['windows']['interaction'])

    def test_reset_saved_device_interaction(self):
        # devices.json 记住的 Pynput 必须在载入配置前重置，否则游戏内
        # set_interaction('Pynput') 因配置值相同被跳过，点击一直走 PostMessage
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'devices.json'
            path.write_text(json.dumps({'interaction': 'Pynput', 'preferred': 'pc_1'}),
                            encoding='utf-8')
            reset_saved_device_interaction(Path(tmp))
            data = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(data['interaction'], 'PostMessage')
        self.assertEqual(data['preferred'], 'pc_1', '重置交互不能动其它设备字段')

    def _auto_start_task(self):
        task = AutoStartGameTask(og.executor, None)
        task.after_init(executor=og.executor, scene=None)
        return task

    def test_safe_sleep_not_blocked_by_background_window(self):
        # 2026-12-02 实机事故回归：窗口关闭后 Pynput 的 should_capture() 为 False，
        # TaskExecutor.sleep 会无限等待前台窗口；进程级等待必须用 _safe_sleep
        with mock.patch.object(LauncherTask, 'sleep', autospec=True) as blocking_sleep:
            started = time.time()
            self.task._safe_sleep(0.1)
            elapsed = time.time() - started
        blocking_sleep.assert_not_called()
        self.assertLess(elapsed, 2.0)

    def test_task_sleep_bypasses_executor_sleep(self):
        # 2026-12-04 实机三连回归（10:09 / 12:54 / 20:25）：启动器点「开始游戏」后窗口立刻
        # 隐藏（visible:False），click(after_sleep=2) 走 TaskExecutor.sleep 会因
        # should_capture()==False 永不倒计时而永久死等（10:09 那轮白等满 2400s 记失败 #648）。
        # LauncherTask.sleep 必须统一绕开它走 _safe_sleep。
        with mock.patch.object(LauncherTask, '_safe_sleep') as safe_sleep, \
                mock.patch.object(self.task.executor, 'sleep') as executor_sleep:
            self.task.sleep(2)
        safe_sleep.assert_called_once_with(2)
        executor_sleep.assert_not_called()

    def test_restart_goes_through_launcher_not_direct_exe(self):
        process = mock.Mock(pid=4321)
        with mock.patch.object(LauncherTask, '_find_process', return_value=process), \
                mock.patch.object(LauncherTask, 'screenshot'), \
                mock.patch.object(LauncherTask, 'ocr'), \
                mock.patch.object(LauncherTask, '_close_game_window') as close_window, \
                mock.patch.object(LauncherTask, '_wait_pid_gone', return_value=True), \
                mock.patch.object(LauncherTask, '_launch_game_from_launcher') as launch, \
                mock.patch.object(LauncherTask, '_attach_game') as attach, \
                mock.patch.object(launcher_module, 'execute') as direct_execute:
            self.task._restart_count = 0
            self.task._restart_game_client()
        close_window.assert_called_once()
        launch.assert_called_once()
        attach.assert_called_once()
        direct_execute.assert_not_called()
        self.assertEqual(self.task._restart_count, 1)

    def test_launch_from_launcher_takes_over_self_restarted_game(self):
        with mock.patch.object(LauncherTask, '_find_process', return_value=object()), \
                mock.patch.object(LauncherTask, '_start_launcher') as start_launcher, \
                mock.patch.object(LauncherTask, '_wait_process') as wait_process:
            self.task._launch_game_from_launcher()
        start_launcher.assert_not_called()
        wait_process.assert_not_called()

    def test_launch_from_launcher_starts_launcher_then_waits_game(self):
        calls = []
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, '_start_launcher') as start_launcher, \
                mock.patch.object(LauncherTask, '_ensure_capture') as ensure_capture, \
                mock.patch.object(LauncherTask, '_ensure_real_input',
                                  side_effect=lambda **_: calls.append('input') or True) as ensure_input, \
                mock.patch.object(LauncherTask, '_click_start_until_game_starts',
                                  side_effect=lambda: calls.append('click') or True) as click_until, \
                mock.patch.object(LauncherTask, '_wait_process', side_effect=[True, True]) as wait_process:
            self.task._launch_game_from_launcher()
        start_launcher.assert_called_once()
        ensure_capture.assert_called_once()
        ensure_input.assert_called_once()
        click_until.assert_called_once()
        self.assertEqual(calls, ['input', 'click'], '必须先确认交互是 Pynput 再点「开始游戏」')
        self.assertEqual(wait_process.call_count, 2)

    def test_launch_waits_for_ui_process_not_bootstrap_shell(self):
        # 2026-12-03 实机事故回归：引导壳 launcher.exe 启动后 0.2s 就退，等它必然超时
        # （当天整轮 2 分 5 秒白跑）；必须等真正带窗口的 HYP.exe
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, '_start_launcher') as start_launcher, \
                mock.patch.object(LauncherTask, '_ensure_capture'), \
                mock.patch.object(LauncherTask, '_ensure_real_input'), \
                mock.patch.object(LauncherTask, '_click_start_until_game_starts'), \
                mock.patch.object(LauncherTask, '_wait_process', side_effect=[True, True]) as wait_process:
            self.task._launch_game_from_launcher()
        start_launcher.assert_called_once()
        waited_exe = wait_process.call_args_list[0].args[0]
        self.assertEqual(waited_exe, launcher_module.LAUNCHER_UI_EXE)
        self.assertEqual(waited_exe.lower(), 'hyp.exe')
        self.assertNotEqual(waited_exe.lower(), launcher_module.LAUNCHER_BOOTSTRAP_EXE.lower())
        self.assertEqual(wait_process.call_args_list[1].args[0], launcher_module.GAME_EXE)
        # 同名启动器消歧：等待必须限定在本站安装根目录
        self.assertEqual(wait_process.call_args_list[0].kwargs.get('exe_path_prefix'),
                         self.task._launcher_root())

    def test_launcher_ui_timeout_saves_screenshot_and_ocr(self):
        # 12-03 #633 / 12-05 #666 的失败记录都只留一句「超时」+ 截图=无，现场画面
        # 事后无从查证；启动器超时出口必须先落截图与全量 OCR
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, '_start_launcher'), \
                mock.patch.object(LauncherTask, '_wait_process', return_value=False), \
                mock.patch.object(LauncherTask, 'screenshot') as screenshot, \
                mock.patch.object(LauncherTask, 'ocr') as ocr:
            with self.assertRaises(TaskDisabledException):
                self.task._launch_game_from_launcher()
        screenshot.assert_called_once()
        ocr.assert_called_once()

    def test_game_process_timeout_saves_screenshot_and_ocr(self):
        # 点击后游戏进程始终没出现（12-05 #666）时同样要留证，别只写超时
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, '_start_launcher'), \
                mock.patch.object(LauncherTask, '_ensure_capture'), \
                mock.patch.object(LauncherTask, '_ensure_real_input'), \
                mock.patch.object(LauncherTask, '_click_start_until_game_starts'), \
                mock.patch.object(LauncherTask, '_wait_process', side_effect=[True, False]), \
                mock.patch.object(LauncherTask, 'screenshot') as screenshot, \
                mock.patch.object(LauncherTask, 'ocr') as ocr:
            with self.assertRaises(TaskDisabledException):
                self.task._launch_game_from_launcher()
        screenshot.assert_called_once()
        ocr.assert_called_once()

    def test_launcher_capture_targets_ui_process_with_title(self):
        windows = LAUNCHER_CAPTURE_CONFIG['windows']
        self.assertEqual(windows['exe'], launcher_module.LAUNCHER_UI_EXE)
        self.assertEqual(windows['exe'].lower(), 'hyp.exe')
        # find_hwnd 对 str 标题做全等匹配，必须传编译后的正则才能容忍标题后缀
        self.assertTrue(hasattr(windows['title'], 'search'))
        self.assertTrue(windows['title'].search('崩坏：因缘精灵'))
        self.assertTrue(windows['title'].search('崩坏：因缘精灵 - 更新中'))
        self.assertIsNone(windows['title'].search('崩坏：星穹铁道'))

    def test_start_launcher_reuses_running_ui_process(self):
        with mock.patch.object(LauncherTask, '_find_process', return_value=object()) as find_process, \
                mock.patch.object(launcher_module, 'execute') as launcher_execute:
            self.task._start_launcher()
        find_process.assert_called_once()
        self.assertEqual(find_process.call_args.args[0], launcher_module.LAUNCHER_UI_EXE)
        launcher_execute.assert_not_called()

    def test_start_launcher_passes_game_argument(self):
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(launcher_module, 'execute', return_value=True) as launcher_execute:
            self.task._start_launcher()
        launcher_execute.assert_called_once()
        passed = ' '.join(str(arg) for arg in launcher_execute.call_args.args)
        self.assertIn('--game=abc_cn', passed)

    def test_find_process_ignores_same_name_launcher_of_other_game(self):
        # 星穹铁道的启动器也是 HYP.exe：按 exe 路径前缀限定在本站安装根目录才不误命中
        def make_proc(name, exe):
            proc = mock.Mock()
            proc.info = {'name': name, 'exe': exe}
            return proc

        other = make_proc('HYP.exe', r'D:\Program Files\Game\miHoYo Launcher\1.0.0\HYP.exe')
        own = make_proc('HYP.exe', r'H:\Program Files\Game\Nexus Anima\1.20.1.392\HYP.exe')
        with mock.patch.object(launcher_module.psutil, 'process_iter', return_value=[other, own]):
            found = self.task._find_process('HYP.exe', r'H:\Program Files\Game\Nexus Anima')
        self.assertIs(found, own, '必须跳过其它游戏的同名启动器')

    def test_click_start_waits_through_launcher_update(self):
        start_box = types.SimpleNamespace(name="开始游戏", x=900, y=860, width=150, height=40)
        update_box = types.SimpleNamespace(name="更新", x=1600, y=980, width=80, height=30)
        hwnd = mock.Mock()
        hwnd.is_foreground.return_value = True
        with mock.patch.object(LauncherTask, 'hwnd', new=hwnd), \
                mock.patch.object(LauncherTask, 'next_frame'), \
                mock.patch.object(LauncherTask, 'box_of_screen', return_value=mock.Mock()), \
                mock.patch.object(LauncherTask, 'ocr', side_effect=[[], [update_box], [start_box]]) as ocr, \
                mock.patch.object(LauncherTask, 'click') as click, \
                mock.patch.object(LauncherTask, '_safe_sleep'):
            self.task._click_start(timeout=5, update_timeout=5)
        self.assertEqual(ocr.call_count, 3, '应先看到更新提示继续等待，更新结束后才点击开始')
        click.assert_called_once()
        self.assertIs(click.call_args.args[0], start_box)

    def _fake_input(self):
        """构造一个真实的 PynputInteraction 实例（不依赖窗口/管理员）。"""
        return PynputInteraction(mock.Mock(), mock.Mock())

    def test_ensure_real_input_waits_for_async_pynput_switch(self):
        # 2026-12-05 实机 #666 回归：ensure_capture 返回后 interaction 实例还要等
        # RefreshAdb 线程的 do_start 异步替换；抢在这之前点「开始游戏」会退回
        # PostMessage，HYP.exe 不响应 → 空等 600s。
        fake_executor = mock.Mock()
        fake_executor.interaction = mock.Mock(spec=[])  # 还不是 Pynput
        device_manager = mock.Mock()
        device_manager.config = {'interaction': 'PostMessage'}

        def switch(_name):
            fake_executor.interaction = self._fake_input()  # do_start 完成

        device_manager.set_interaction.side_effect = switch
        fake_executor.device_manager = device_manager
        with mock.patch.object(type(self.task), 'executor',
                               new_callable=mock.PropertyMock, return_value=fake_executor), \
                mock.patch.object(LauncherTask, '_safe_sleep'):
            ready = self.task._ensure_real_input(timeout=5)
        self.assertTrue(ready, '交互切到 Pynput 后必须返回就绪')
        device_manager.set_interaction.assert_called()
        self.assertEqual(device_manager.set_interaction.call_args.args[0], 'Pynput')

    def test_ensure_real_input_forces_switch_when_config_already_pynput(self):
        # 框架 set_interaction 在配置值已经等于目标名时整段跳过（config.py 注释），
        # 这时必须先改配置值再切，否则永远切不过去 → 点击一直走 PostMessage
        fake_executor = mock.Mock()
        fake_executor.interaction = mock.Mock(spec=[])
        device_manager = mock.Mock()
        device_manager.config = {'interaction': 'Pynput'}
        device_manager.hwnd_window = mock.Mock()
        device_manager.capture_method = mock.Mock()
        fake_executor.device_manager = device_manager
        seen = []

        def record(_name):
            seen.append(device_manager.config['interaction'])

        device_manager.set_interaction.side_effect = record
        with mock.patch.object(type(self.task), 'executor',
                               new_callable=mock.PropertyMock, return_value=fake_executor), \
                mock.patch.object(LauncherTask, '_safe_sleep'):
            ready = self.task._ensure_real_input(timeout=0.2)
        self.assertTrue(seen, '必须尝试强制切换')
        self.assertEqual(seen[0], 'PostMessage', '配置值相同时必须先改成别的名字才能触发重建')
        self.assertTrue(ready, '切换超时必须兜底直接换上 Pynput 实例')

    def test_click_start_reclicks_when_launcher_ignores_click(self):
        # 12-05：点完就只等进程，一次性没点进去就白等 600s；现在没反应就重点
        with mock.patch.object(LauncherTask, '_click_start') as click_start, \
                mock.patch.object(LauncherTask, '_wait_game_started',
                                  side_effect=[False, False, True]) as wait_started, \
                mock.patch.object(LauncherTask, '_launcher_updating', return_value=False), \
                mock.patch.object(LauncherTask, '_ensure_real_input') as ensure_input:
            started = self.task._click_start_until_game_starts(verify_timeout=1, attempts=3)
        self.assertTrue(started)
        self.assertEqual(click_start.call_count, 3, '点不进去必须重点')
        self.assertEqual(wait_started.call_count, 3)
        self.assertEqual(ensure_input.call_count, 2, '每次重点前都要重新确认交互已就绪')

    def test_click_start_does_not_reclick_while_launcher_updating(self):
        # 启动器在更新时重复点「开始游戏」会干扰更新，只能等
        with mock.patch.object(LauncherTask, '_click_start') as click_start, \
                mock.patch.object(LauncherTask, '_wait_game_started', return_value=False), \
                mock.patch.object(LauncherTask, '_launcher_updating', return_value=True):
            started = self.task._click_start_until_game_starts(verify_timeout=1, attempts=3)
        self.assertFalse(started)
        click_start.assert_called_once()

    def test_wait_game_started_detects_process_or_hidden_launcher(self):
        with mock.patch.object(LauncherTask, '_find_process', return_value=object()), \
                mock.patch.object(LauncherTask, '_safe_sleep'):
            self.assertTrue(self.task._wait_game_started(1), '游戏进程出现即算点击生效')
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, '_launcher_window_visible', return_value=False), \
                mock.patch.object(LauncherTask, '_safe_sleep'):
            self.assertTrue(self.task._wait_game_started(1), '启动器自己隐藏（在起游戏）也算生效')
        with mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, '_launcher_window_visible', return_value=True), \
                mock.patch.object(LauncherTask, '_safe_sleep'):
            self.assertFalse(self.task._wait_game_started(0.2), '窗口还在、进程没起 = 这一下没点进去')

    def test_attach_game_waits_for_real_input(self):
        with mock.patch.object(LauncherTask, 'hwnd', mock.Mock()), \
                mock.patch.object(LauncherTask, '_ensure_capture'), \
                mock.patch.object(LauncherTask, '_wait_connection'), \
                mock.patch.object(LauncherTask, '_ensure_real_input') as ensure_input, \
                mock.patch.object(launcher_module.og.app.start_controller,
                                  'check_resolution', return_value=None):
            self.task._attach_game()
        ensure_input.assert_called_once()

    def test_auto_start_registered_as_enable_after_start(self):
        self.assertIn(['tasks.launcher', 'AutoStartGameTask'], config['onetime_tasks'],
                      '自动拉起游戏必须注册在 onetime_tasks')
        registered = og.executor.get_task_by_class(AutoStartGameTask)
        self.assertIsNotNone(registered, '自动拉起游戏应由 TaskManager 实例化')
        self.assertTrue(registered.enable_after_start, '自动拉起游戏必须以 enable_after_start 排在任务前')

    def test_auto_start_skips_when_game_running(self):
        task = self._auto_start_task()
        with mock.patch.object(launcher_module, 'is_admin', return_value=True), \
                mock.patch.object(LauncherTask, '_find_process', return_value=object()), \
                mock.patch.object(LauncherTask, 'run') as launcher_run:
            task.run()
        launcher_run.assert_not_called()
        self.assertIn('游戏已在运行', task.info.get('Log', ''))

    def test_auto_start_launches_when_game_closed(self):
        task = self._auto_start_task()
        with mock.patch.object(launcher_module, 'is_admin', return_value=True), \
                mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, 'run') as launcher_run:
            task.run()
        launcher_run.assert_called_once()

    def test_auto_start_aborts_pending_tasks_when_launch_fails(self):
        task = self._auto_start_task()
        pending = task.get_task_by_class(LauncherTask)
        pending._enabled = True
        with mock.patch.object(launcher_module, 'is_admin', return_value=True), \
                mock.patch.object(LauncherTask, '_find_process', return_value=None), \
                mock.patch.object(LauncherTask, 'run', side_effect=TaskDisabledException('launcher failed')):
            with self.assertRaises(TaskDisabledException):
                task.run()
        self.assertFalse(pending.enabled, '拉起失败后同批任务不应继续无窗口空跑')


if __name__ == '__main__':
    unittest.main()
