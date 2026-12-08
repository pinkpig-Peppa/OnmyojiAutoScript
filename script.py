# This Python file uses the following encoding: utf-8
# @author runhey
# github https://github.com/runhey

from functools import wraps
import zerorpc
import zmq
import msgpack
import random
import re
import cv2
import time
import os
import inflection
import asyncio
import json

from datetime import date
import threading
from typing import Callable
from datetime import datetime, timedelta
from pathlib import Path
from cached_property import cached_property
from pydantic import BaseModel, ValidationError
from threading import Thread
from multiprocessing.queues import Queue


from module.config.utils import convert_to_underscore
from module.config.config import Config
from module.config.config_model import ConfigModel
from module.config.instance_guard import InstanceGuard
from module.config.anti_ban import AntiBanGuard
from module.device.device import Device
from module.device.env import IS_WINDOWS
from module.base.utils import load_module
from module.base.decorator import del_cached_property
from module.logger import logger
from module.exception import *
from module.server.i18n import I18n
from module.image.rpc import set_image_low_spec_mode
from module.ocr.rpc import ensure_ocr_server_ready, set_ocr_low_spec_mode, set_ocr_model_size
from module.script.daily_stats import DailyStatsRecorder
from module.script.task_completion import TaskCompletionGate
from module.script.task_flow_guard import TaskFlowGuard



_log_switch_lock = threading.Lock()#线程锁


class Script:
    def __init__(self, config_name: str ='oas') -> None:
        logger.hr('Start', level=0)
        self.server = None
        self.state_queue: Queue = None
        self._emulator_down = False
        self.gui_update_task: Callable = None  # 回调函数, gui进程注册当每次config更新任务的时候更新gui的信息
        self.config_name = config_name
        # Skip first restart
        self.is_first_task = True
        # Failure count of tasks
        # Key: str, task name, value: int, failure count
        self.failure_record = {}
        # 上一次任务是否因为“游戏卡死/页面未知”而失败。失败时只 task_call('Restart') 是不够的：
        # get_next_task 取 next_run 最早的任务，过期任务（如 next_run 停在几小时前）永远优先，
        # Restart 抢不到执行权，于是会反复跑同一个失败任务。置位后由 loop 强制下一轮跑 Restart。
        self._force_restart = False
        # 运行loop的线程
        self.loop_thread: Thread = None
        # 跨进程排队管理器（仅在 queue_mode=True 时初始化）
        self.instance_guard: InstanceGuard = None
        self.anti_ban_guard: AntiBanGuard = AntiBanGuard()
        self.daily_stats: DailyStatsRecorder = DailyStatsRecorder(
            config_name=config_name,
            warn=logger.warning,
        )
        self.completion_gate = TaskCompletionGate(Path('log/task_retry') / f'{config_name}.json')
        self._last_failure_scheduled = None
        self._task_failure_deadlines: dict[str, datetime] = {}
        self.low_spec_mode: bool = False

    def _apply_low_spec_settings(self, config: "Config") -> None:
        low_spec = bool(getattr(config.script.device, 'low_spec_mode', False))
        self.low_spec_mode = low_spec
        set_image_low_spec_mode(low_spec)
        set_ocr_low_spec_mode(low_spec)
        set_ocr_model_size('medium')
        if low_spec:
            logger.info(
                'Low spec mode enabled: frame cache=10s, '
                'OCR model=medium, OCR timeout=30s, OCR cache=2s, '
                'image threshold unchanged; idle timeout=180s, login budget=900s, '
                'screenshot interval>=0.8s, combat>=1.5s, control interval>=1.2s'
            )

    @cached_property
    def config(self) -> "Config":
        try:
            from module.config.config import Config
            config = Config(config_name=self.config_name)
            self._apply_low_spec_settings(config)
            return config
        except RequestHumanTakeover:
            logger.critical('Request human takeover')
            exit(1)
        except Exception as e:
            logger.exception(e)
            exit(1)

    @cached_property
    def device(self) -> "Device":
        try:
            from module.device.device import Device
            device = Device(config=self.config)
            return device
        except RequestHumanTakeover:
            logger.critical('Request human takeover')
            exit(1)
        except Exception as e:
            logger.exception(e)
            exit(1)

    @cached_property
    def checker(self):
        """
        占位函数，在alas中是检查服务器是否正常的
        :return:
        """
        return None

    def save_error_log(self):
        """
        Save last 60 screenshots in ./log/error/<timestamp>
        Save logs to ./log/error/<timestamp>/log.txt
        """
        from module.base.utils import save_image
        from module.handler.sensitive_info import (handle_sensitive_image,
                                                   handle_sensitive_logs)
        if self.config.script.error.save_error:
            os.makedirs('./log/error', exist_ok=True)
            folder_name = str(int(time.time() * 1000))
            folder = f'./log/error/{folder_name}'
            logger.warning(f'Saving error: {folder}')
            logger.info('保存详细错误的日志和截图到路径:')
            logger.info(f'{str( Path.cwd() / "log" / "error" / folder_name)}')
            os.makedirs(folder, exist_ok=True)
            for data in list(self.device.screenshot_deque):
                image_time = datetime.strftime(data['time'], '%Y-%m-%d_%H-%M-%S-%f')
                image = handle_sensitive_image(data['image'])
                save_image(image, f'{folder}/{image_time}.png')
            with open(logger.log_file, 'r', encoding='utf-8') as f:
                lines = f.readlines()
                start = 0
                for index, line in enumerate(lines):
                    line = line.strip(' \r\t\n')
                    if re.match('^═{15,}$', line):
                        start = index
                lines = lines[max(0, start - 2):]
                lines = handle_sensitive_logs(lines)
            with open(f'{folder}/log.txt', 'w', encoding='utf-8') as f:
                f.writelines(lines)

    def init_server(self, port: int) -> int:
        """
        初始化zerorpc服务，返回端口号
        :return:
        """
        self.server = zerorpc.Server(self)
        try:
            self.server.bind(f'tcp://127.0.0.1:{port}')
            return port
        except zmq.error.ZMQError:
            logger.error(f"Ocr server cannot bind on port {port}")
            return None

    def run_server(self) -> None:
        """
        启动zerorpc服务
        :return:
        """
        self.server.run()

    def gui_args(self, task: str) -> str:
        """
        获取给gui显示的参数
        :return:
        """
        return self.config.gui_args(task=task)

    def gui_menu(self) -> str:
        """
        获取给gui显示的菜单
        :return:
        """
        return self.config.gui_menu

    def gui_task(self, task: str) -> str:
        """
        获取给gui显示的任务 的参数的具体值
        :return:
        """
        return self.config.model.gui_task(task=task)

    def gui_set_task(self, task: str, group: str, argument: str, value) -> bool:
        """
        设置给gui显示的任务 的参数的具体值
        :return:
        """
        # 验证参数
        task = convert_to_underscore(task)
        group = convert_to_underscore(group)
        argument = convert_to_underscore(argument)
        # pandtic验证
        if isinstance(value, str):
            if len(value) == 8:
                try:
                    value = datetime.strptime(value, '%H:%M:%S').time()
                except ValueError:
                    pass


        path = f'{task}.{group}.{argument}'
        task_object = getattr(self.config.model, task, None)
        group_object = getattr(task_object, group, None)
        argument_object = getattr(group_object, argument, None)

        if argument_object is None:
            logger.error(f'Set arg {task}.{group}.{argument}.{value} failed')
            return False

        try:
            setattr(group_object, argument, value)
            argument_object = getattr(group_object, argument, None)
            logger.info(f'Set arg {task}.{group}.{argument}.{argument_object}')
            self.config.save()  # 我是没有想到什么方法可以使得属性改变自动保存的
            return True
        except ValidationError as e:
            logger.error(e)
            return False

    @zerorpc.stream
    def gui_mirror_image(self):
        """
        获取给gui显示的镜像
        :return: cv2的对象将 numpy 数组转换为字节串。接下来MsgPack 进行序列化发送方将图像数据转换为字节串
        """
        # return msgpack.packb(cv2.imencode('.jpg', self.device.screenshot())[1].tobytes())
        img = cv2.cvtColor(self.device.screenshot(), cv2.COLOR_RGB2BGR)
        self.device.stuck_record_clear()
        ret, buffer = cv2.imencode('.jpg', img)
        yield buffer.tobytes()

    def _gui_update_tasks(self) -> None:
        """
        获取更新任务后 pending waiting 的任务 和 当前的任务的数据。打包给gui显示
        :return:
        """
        data = {}
        pending = []
        waiting = []
        task = {}
        if self.config.task is not None and self.config.task.next_run < datetime.now():
            task["name"] = self.config.task.command
            task["next_run"] = str(self.config.task.next_run)
        data["task"] = task

        for p in self.config.pending_task[1:]:
            item = {"name": p.command, "next_run": str(p.next_run)}
            pending.append(item)

        for w in self.config.waiting_task:
            item = {"name": w.command, "next_run": str(w.next_run)}
            waiting.append(item)


        data["pending"] = pending
        data["waiting"] = waiting

        if self.gui_update_task is not None:
            self.gui_update_task(data)

    def _gui_set_status(self, status: str) -> None:
        """
        设置给gui显示的状态
        :param status: 可以在gui中显示的状态 有 "Init", "Empty"(不显示), "Run"(运行中), "Error", "Free"(空闲)
        :return:
        """
        data = {"status": status}
        if self.gui_update_task is not None:
            self.gui_update_task(data)

    def gui_task_list(self) -> str:
        """
        获取给gui显示的任务列表
        :return:
        """
        result = {}
        for key, value in self.config.model.dict().items():
            if isinstance(value, str):
                continue
            if key == "restart":
                continue
            if "scheduler" not in value:
                continue

            scheduler = value["scheduler"]
            item = {"enable": scheduler["enable"],
                    "next_run": str(scheduler["next_run"])}
            key = self.config.model.type(key)
            result[key] = item
        return json.dumps(result)

    def _release_token_before_wait(func):
        @wraps(func)
        def wrapper(self, future):
            if self.instance_guard and self.instance_guard.should_release(
                pending_task=self.config.pending_task,
                waiting_task=self.config.waiting_task,
                idle_threshold_minutes=self.config.script.optimization.queue_idle_threshold
            ):
                self.instance_guard.release()
            return func(self, future)
        return wrapper

    @_release_token_before_wait
    def wait_until(self, future):
        """
        Wait until a specific time.

        Args:
            future (datetime):

        Returns:
            bool: True if wait finished, False if config changed.
        """
        future = future + timedelta(seconds=1)
        self.config.start_watching()
        while 1:
            if datetime.now() > future:
                return True
            # if self.stop_event is not None:
            #     if self.stop_event.is_set():
            #         logger.info("Update event detected")
            #         logger.info(f"[{self.config_name}] exited. Reason: Update")
            #         exit(0)

            time.sleep(5)

            if self.config.should_reload():
                return False

    def get_next_task(self) -> str:
        """
        获取下一个任务的名字, 大驼峰。
        :return:
        """
        while True:
            gate = getattr(self, 'completion_gate', None)
            task = gate.select(self.config) if gate is not None else self.config.get_next()
            self.config.task = task
            if self.state_queue:
                self.state_queue.put({"schedule": self.config.get_schedule_data()})
            now = datetime.now()
            antiban_wake = self.anti_ban_guard.wake_time(now, self.config.script.anti_ban)
            if antiban_wake is not None:
                task.next_run = max(task.next_run, antiban_wake)
            if not self._try_acquire_queue_token():
                del_cached_property(self, "config")
                continue
            # 任务时间到了返回任务名称
            if task.next_run <= now:
                return task.command
            # 根据策略执行等待逻辑
            if not self._handle_wait_during_idle(task.next_run):
                # 若等待被打断, 则刷新配置
                del_cached_property(self, "config")

    def _try_acquire_queue_token(self) -> bool:
        """
        尝试获取排队执行权。
        如果排队模式未启用，返回 True。
        如果排队模式启用但未能获取到执行权，进入等待循环直到获取成功或配置变更。

        Returns:
            True: 获取得执行权，可以执行任务
            False: 等待被配置变更打断，调用方应重新加载配置后重试
        """
        # 是否开启排队模式
        if not self.config.script.optimization.queue_mode:
            if self.instance_guard:
                self.instance_guard.remove_from_queue()
                self.instance_guard = None
            return True

        # 懒加载instance_guard
        if self.instance_guard is None:
            try:
                self.instance_guard = InstanceGuard(self.config_name)
                logger.info(f"[Queue] Queue mode enabled for '{self.config_name}'")
            except Exception:
                self.instance_guard = None
                return True

        # 尝试获取执行权
        if self.instance_guard.try_acquire():
            return True

        # 执行权获取失败，关闭模拟器并进入等待循环
        logger.info(f"[Queue] '{self.config_name}' waiting for execution token...")
        if (self.config.script.optimization.when_task_queue_empty == 'close_game'
                and not self._emulator_down
                and 'device' in self.__dict__):
            try:
                self.device.emulator_stop()
                self._emulator_down = True
                logger.info(f"[Queue] Emulator closed during queue wait")
            except Exception:
                pass
        self.config.start_watching()
        while True:
            time.sleep(30)

            if self.config.should_reload():
                logger.info(f"[Queue] Config changed, re-evaluating")
                return False

            if self.instance_guard.try_acquire():
                return True

    def _handle_wait_during_idle(self, next_run: datetime) -> bool:
        """
        处理任务空闲期间的行为策略
        :param next_run: 下一个任务的时间
        :return: True 表示等待成功完成, False 表示等待被中断
        """
        method = self.config.script.optimization.when_task_queue_empty
        strategy_map = {
            "close_game": self._wait_close_game,
            "goto_main": self._wait_goto_main,
        }
        func = strategy_map.get(method)
        if func is None:
            logger.warning(f"Invalid Optimization_WhenTaskQueueEmpty: {method}, fallback to stay_there")
            func = self._wait_stay_there
        return func(next_run)

    @staticmethod
    def _time_to_timedelta(value) -> timedelta:
        if value is None:
            return timedelta(0)
        return timedelta(hours=value.hour, minutes=value.minute, seconds=value.second)

    def _wait_until_with_emulator_preheat(self, next_run: datetime) -> bool:
        """Wait until next_run; if emulator is down, preheat startup before next task."""
        if not self._emulator_down:
            return self.wait_until(next_run)

        startup_lead = self._time_to_timedelta(self.config.script.optimization.emulator_startup_lead_time)
        now = datetime.now()
        wake_time = next_run - startup_lead if startup_lead > timedelta(0) else next_run
        if wake_time < now:
            wake_time = now

        now = datetime.now()
        if wake_time > now:
            logger.info(f"Wait before wake emulator: {wake_time.strftime('%Y-%m-%d %H:%M:%S')}")
            if not self.wait_until(wake_time):
                return False

        if self._emulator_down:
            logger.info("Wake emulator before next task")
            if not self._try_acquire_queue_token():
                return False
            self.device = Device(self.config)
            self._emulator_down = False

        if wake_time < next_run:
            return self.wait_until(next_run)
        return True

    def _wait_close_game(self, next_run: datetime) -> bool:
        if self._emulator_down:
            logger.info("Emulator is down, skip close_game/goto_main action and wait with preheat")
            return self._wait_until_with_emulator_preheat(next_run)

        close_game_wait_duration = self.config.script.optimization.close_game_wait_duration
        close_game_wait = self._time_to_timedelta(close_game_wait_duration)
        close_emulator_wait_duration = self.config.script.optimization.close_emulator_wait_duration
        close_emulator_wait = self._time_to_timedelta(close_emulator_wait_duration)

        if close_emulator_wait > timedelta(0) and next_run > datetime.now() + close_emulator_wait:
            logger.info("Close emulator during wait")
            self.device.emulator_stop()
            self._emulator_down = True

            if not self._wait_until_with_emulator_preheat(next_run):
                return False

            self.run("Restart")
            return True

        if close_game_wait <= timedelta(0):
            logger.info("Close game during wait")
            self.device.app_stop()
            self.device.release_during_wait()
            if not self.wait_until(next_run):
                return False
            self.run("Restart")
            return True

        if next_run > datetime.now() + close_game_wait:
            logger.info("Close game during wait")
            self.device.app_stop()
            self.device.release_during_wait()
            if not self.wait_until(next_run):
                return False
            self.run("Restart")
            return True

        logger.info("Wait without closing game (close_game wait duration not reached)")
        self.device.release_during_wait()
        if not self.wait_until(next_run):
            return False
        return True

    def _wait_goto_main(self, next_run: datetime) -> bool:
        if self._emulator_down:
            logger.info("Emulator is down, skip goto_main and wait with preheat")
            return self._wait_until_with_emulator_preheat(next_run)

        close_emulator_wait_duration = self.config.script.optimization.close_emulator_wait_duration
        close_emulator_wait = self._time_to_timedelta(close_emulator_wait_duration)
        if close_emulator_wait > timedelta(0) and next_run > datetime.now() + close_emulator_wait:
            logger.info("Close emulator during wait")
            self.device.emulator_stop()
            self._emulator_down = True

            if not self._wait_until_with_emulator_preheat(next_run):
                return False

            self.run("Restart")
            return True

        logger.info("Goto main page during wait")
        if not self.run("GotoMain"):
            # 空闲期回主界面失败（典型原因：庭院镜头偏移导致页面识别全灭）时不要直接
            # wait_until(next_run)，否则会静默等待几个小时、日志毫无输出。先重启游戏恢复画面。
            logger.warning('GotoMain during wait failed, run `Restart` to recover the game')
            self.config.task_call('Restart')
            self._force_restart = False  # 已就地重启；若 Restart 也失败，run() 会重新置位
            self.run("Restart")
        self.device.release_during_wait()
        return self.wait_until(next_run)

    def _wait_stay_there(self, next_run: datetime) -> bool:
        if self._emulator_down:
            logger.info("Stay_there during wait (emulator is down, with preheat)")
            return self._wait_until_with_emulator_preheat(next_run)

        logger.info("Stay_there (no action) during wait")
        self.device.release_during_wait()
        return self.wait_until(next_run)

    def exception_handler(self, e: Exception, command: str) -> None:
        # 处理御魂溢出
        from tasks.Utils.post_diagnotor import PostDiagnotor, AnalyzeType
        image = getattr(self.device, 'image', None)
        # image为None则不做处理
        if image is None:
            return
        analyse_type = PostDiagnotor().handle(e=e, command=command, image=image)
        if analyse_type == AnalyzeType.SoulOverflow:
            self.config.task_call('SoulsTidy')
            time.sleep(1)

    def _defer_failed_task(self, command: str) -> datetime | None:
        """Apply scheduler.failure_interval once per failed attempt and persist checkpoint wait."""
        if not command:
            return None
        previous = getattr(self, '_last_failure_scheduled', None)
        if previous is not None and previous[0] == command:
            if previous[1] is None or previous[1] > datetime.now():
                return previous[1]
        gate = getattr(self, 'completion_gate', None)
        deadlines = getattr(self, '_task_failure_deadlines', None)
        if deadlines is None:
            deadlines = self._task_failure_deadlines = {}
        if command == 'GotoMain':
            retry_at = datetime.now().replace(microsecond=0) + timedelta(minutes=5)
            deadlines['GotoMain'] = retry_at
            self._last_failure_scheduled = (command, retry_at)
            if gate is not None:
                gate.release_recovery('GotoMain')
                gate.defer_recovery('GotoMain', retry_at)
            logger.warning(f'Home recovery failed; retry at {retry_at}; business retries unchanged')
            return retry_at

        task_key = convert_to_underscore(command)
        task_model = getattr(self.config.model, task_key, None)
        if task_model is None or not hasattr(task_model, 'scheduler'):
            logger.warning(f'Cannot defer failed task `{command}`: scheduler is missing')
            return None
        self.config.task_delay(task=command, success=False, server=False)
        task_model = getattr(self.config.model, task_key, None)
        if task_model is None or not hasattr(task_model, 'scheduler'):
            return None
        retry_at = task_model.scheduler.next_run
        deadlines[command] = retry_at
        self._last_failure_scheduled = (command, retry_at)
        if gate is not None:
            if command == 'Restart':
                gate.defer_recovery('Restart', retry_at)
                if gate.task:
                    gate.defer(gate.task, retry_at)
            elif gate.task == command:
                gate.defer(command, retry_at)
        self._remember_failed_stage(command)
        logger.warning(f'Task `{command}` failed; retry at {retry_at} using scheduler.failure_interval')
        return retry_at

    def _remember_failed_stage(self, command: str) -> None:
        if command in ('Restart', 'GotoMain'):
            return
        profile = getattr(self, 'config_name', None)
        device = self.__dict__.get('device')
        config = self.__dict__.get('config')
        if not isinstance(profile, str) or not profile or device is None:
            return
        try:
            from module.script.failed_task_recovery import remember
            remember(config, device, profile, command)
        except Exception as error:
            logger.warning(f'Cannot save failed-page identity: {error}')

    def _bounded_home_retry_at(self, retry_at: datetime) -> datetime:
        maximum_wait = datetime.now().replace(microsecond=0) + timedelta(minutes=5)
        if retry_at > maximum_wait:
            self._clear_recovery_failure('GotoMain')
            deadlines = getattr(self, '_task_failure_deadlines', None)
            if deadlines is None:
                deadlines = self._task_failure_deadlines = {}
            deadlines['GotoMain'] = maximum_wait
            gate = getattr(self, 'completion_gate', None)
            if gate is not None:
                gate.defer_recovery('GotoMain', maximum_wait)
            logger.warning('Legacy home recovery wait shortened to five minutes; other task retries unchanged')
            return maximum_wait
        return retry_at

    def _record_task_failure_strike(self, task: str, success: bool) -> bool:
        """Return True if task reached 3 consecutive failures and escalated to takeover."""
        failed = 0 if success else self.failure_record.get(task, 0) + 1
        self.failure_record[task] = failed
        if failed < 3:
            return False
        logger.critical(f"Task `{task}` failed 3 or more times.")
        logger.critical("Possible reason #1: You haven't used it correctly. "
                        "Please read the help text of the options.")
        logger.critical("Possible reason #2: There is a problem with this task. "
                        "Please contact developers or try to fix it yourself.")
        logger.critical('Request human takeover')
        self.config.notifier.push(
            title=f'{I18n.trans_zh_cn(task)}{task}',
            content=f"<{self.config_name}> 任务连续失败三次，请上线查看"
        )
        if self.config.script.error.error_repeated:
            self.device.emulator_stop()
        state_queue = getattr(self, 'state_queue', None)
        if state_queue is not None:
            state_queue.put({"state": 2})
        return True

    def _ensure_failed_task_switch_ready(self, command: str) -> tuple[bool, bool]:
        """Verify home before switching away from a failed business task.

        Returns:
            (ready_to_run, fatal_stop)
        """
        profile = getattr(self, 'config_name', None)
        if not isinstance(profile, str) or not profile or command in ('Restart', 'GotoMain'):
            return True, False
        from module.script.failed_task_recovery import prepare_switch, read_switch, write_switch
        try:
            state = read_switch(profile)
        except Exception as error:
            # 检查点损坏不应让整个调度线程退出；read_switch 已尽量自愈，这里再兜一层。
            logger.warning(f'Ignore unreadable failed-task switch checkpoint: {error}')
            state = None
        if not state or state['task'] == command:
            return True, False
        retry_iso = state.get('not_before')
        if state.get('policy') == 2 and retry_iso is not None:
            parsed = datetime.fromisoformat(retry_iso)
            if datetime.now() < parsed:
                retry_time = self._bounded_home_retry_at(parsed)
                if retry_time != parsed:
                    state['not_before'] = retry_time.isoformat()
                    write_switch(profile, state)
                self.wait_until(retry_time)
                return False, False
        self._last_failure_scheduled = None
        try:
            if prepare_switch(self.config, self.device, profile) is not True:
                raise RuntimeError('Task switch home was not verified')
        except (GameNotRunningError, GameStuckError) as error:
            logger.warning(
                f'Game unavailable while leaving failed task `{state["task"]}` for `{command}`: {error}; '
                'schedule `Restart` first'
            )
            task_call = getattr(self.config, 'task_call', None)
            if callable(task_call):
                task_call('Restart')
            self._force_restart = True
            return False, False
        except Exception as error:
            logger.warning(f'Keep task `{command}` queued: cannot leave failed task `{state["task"]}` via main: {error}')
            retry_at = self._defer_failed_task('GotoMain')
            if retry_at is not None:
                write_switch(profile, {'task': state['task'], 'not_before': retry_at.isoformat(), 'policy': 2})
            if self._record_task_failure_strike('GotoMain', False):
                return False, True
            if retry_at is not None:
                self.wait_until(retry_at)
            return False, False
        self._clear_recovery_failure('GotoMain')
        self._record_task_failure_strike('GotoMain', True)
        logger.info(f'Verified main before switching from failed `{state["task"]}` to `{command}`')
        return True, False

    def _clear_recovery_failure(self, command: str) -> None:
        if command not in ('Restart', 'GotoMain'):
            return
        getattr(self, '_task_failure_deadlines', {}).pop(command, None)
        gate = getattr(self, 'completion_gate', None)
        if gate is not None:
            gate.release_recovery(command)

    def _finish_error_learning(self, success: bool, error: Exception | None = None) -> None:
        device = self.__dict__.get('device')
        learning = getattr(device, '_error_learning', None) if device is not None else None
        if learning is not None:
            try:
                learning.finish(success, error=error)
            except Exception as exc:
                logger.warning(f'Unable to save error experience; task outcome unchanged: {exc}')

    def _record_daily_stat(self, method_name: str, *args, **kwargs) -> None:
        recorder = getattr(self, 'daily_stats', None)
        if recorder is None:
            return
        fn = getattr(recorder, method_name, None)
        if not callable(fn):
            return
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            logger.warning(f'[DailyStats] Unable to record {method_name}: {exc}')

    def _finalize_task_daily_stats(
        self,
        command: str,
        started_mono: float,
        success: bool,
        *,
        seen_escape_before: int = 0,
        error_type: str | None = None,
    ) -> None:
        duration = max(0.0, time.monotonic() - started_mono)
        self._record_daily_stat('record_task_run', command, duration, success, error_type=error_type)
        device = self.__dict__.get('device')
        seen_escape_after = getattr(device, '_escape_generation', 0) if device is not None else 0
        if (
            isinstance(seen_escape_before, int)
            and isinstance(seen_escape_after, int)
            and seen_escape_after > seen_escape_before
        ):
            self._record_daily_stat(
                'record_error_recovery',
                command,
                success=success,
                reason='escape_recovery',
                count=seen_escape_after - seen_escape_before,
            )
        if command in ('Restart', 'GotoMain'):
            self._record_daily_stat(
                'record_error_recovery',
                command,
                success=success,
                reason=error_type or f'{command.lower()}_recovery',
            )

    def _ensure_task_buffs_closed(
        self,
        task_instance,
        command: str,
        *,
        reason: str,
        exc: Exception | None = None,
    ) -> dict[str, str]:
        """Best-effort anti-leak guard ensuring declared or opened buffs are closed before exit."""
        if not command or command in ('Restart', 'GotoMain'):
            return {}
        try:
            from tasks.Component.GeneralBuff.general_buff import (
                CANONICAL_BUFFS,
                GeneralBuff,
                resolve_declared_task_buffs,
            )
        except Exception as import_err:
            logger.warning(f'[BuffGuard] Unable to import GeneralBuff helper: {import_err}')
            return {}

        config = self.__dict__.get('config')
        device = self.__dict__.get('device')
        declared = resolve_declared_task_buffs(config, command)

        raw_active = getattr(task_instance, '_active_buffs', None) if task_instance is not None else None
        task_active = set(raw_active) if isinstance(raw_active, set) else set()
        raw_dev_active = getattr(device, '_active_buffs', None) if device is not None else None
        dev_active = set(raw_dev_active) if isinstance(raw_dev_active, set) else set()
        raw_closed = getattr(task_instance, '_confirmed_closed_buffs', None) if task_instance is not None else None
        confirmed_closed = set(raw_closed) if isinstance(raw_closed, set) else set()

        pending_set = task_active | dev_active
        if task_instance is not None:
            for buff_name in declared:
                if buff_name not in confirmed_closed:
                    pending_set.add(buff_name)

        pending = [name for name in CANONICAL_BUFFS if name in pending_set]
        if not pending:
            return {}

        if isinstance(exc, GameNotRunningError) or device is None:
            logger.warning(
                f'[BuffGuard] Skip UI buff cleanup for `{command}` (reason={reason}): '
                f'game/device unavailable, pending={pending}'
            )
            return {name: 'skipped_unavailable' for name in pending}

        for clear_attr in ('stuck_record_clear', 'click_record_clear'):
            clear_fn = getattr(device, clear_attr, None)
            if callable(clear_fn):
                try:
                    clear_fn()
                except Exception:
                    pass

        try:
            if task_instance is not None and callable(getattr(task_instance, 'ensure_buffs_closed', None)):
                runner = task_instance
            else:
                from tasks.GameUi.game_ui import GameUi

                class _FallbackBuffGuard(GameUi, GeneralBuff):
                    pass

                runner = _FallbackBuffGuard(config=config, device=device)
            return runner.ensure_buffs_closed(pending, reason=f'{command}:{reason}')
        except Exception as cleanup_err:
            logger.warning(
                f'[BuffGuard] Fallback buff cleanup failed for `{command}` '
                f'(reason={reason}, pending={pending}): {cleanup_err}'
            )
            return {name: 'cleanup_error' for name in pending}

    def run(self, command: str) -> bool:
        """
        :param command:  大写驼峰命名的任务名字
        :return:
        """
        if command == 'start' or command == 'goto_main':
            logger.error(f'Invalid command `{command}`')
            return False

        if not self._try_acquire_queue_token():
            return False

        if self.instance_guard and self.instance_guard.token_lost:
            logger.warning(f'Token lost, stopping emulator and rejoining queue')
            try:
                self.device.emulator_stop()
            except Exception:
                pass
            self._emulator_down = True
            self.instance_guard.release()
            return False

        self._last_failure_scheduled = None
        from module.atom.click import RuleClick
        from module.device.human_click import set_account_bias_seed
        RuleClick.reset_task_points()
        _serial = getattr(getattr(getattr(self.config, 'script', None), 'device', None), 'serial', '') or ''
        if getattr(self, 'config_name', None) or _serial:
            set_account_bias_seed(f'{getattr(self, "config_name", "")}:{_serial}')
        task_instance = None
        run_started_mono = time.monotonic()
        seen_escape_before = getattr(self.__dict__.get('device'), '_escape_generation', 0)
        try:
            reset_recovery = getattr(self.device, 'reset_task_recovery', None)
            if callable(reset_recovery):
                reset_recovery()
            seen_escape_before = getattr(self.device, '_escape_generation', 0)
            self.device._failed_original_page = None
            self.device._failed_original_page_captured = False
            self.device._active_buffs = set()
            self.device._daily_stats = getattr(self, 'daily_stats', None)
            self.device._stats_task_name = command
            self.config._learning_task_outcomes = {}
            self.device._error_learning = None
            try:
                from module.device.error_learning import create_session
                self.device._error_learning = create_session(self.config, command, logger.warning, self.device)
            except Exception as exc:
                logger.warning(f'Error learning unavailable; original behavior retained: {exc}')
            try:
                self.device.screenshot()
            except GameNotRunningError:
                # 桌面版窗口不在时预截图必抛；Restart 的职责就是拉起客户端，
                # 不能让它被这层拦住（实测恢复循环里 Restart 永远跑不到）
                if command != 'Restart':
                    raise
                logger.info('Client window gone, skip pre-screenshot and let Restart recover it')
            if command not in ('Restart', 'GotoMain') and getattr(self, 'config_name', None):
                from module.script.failed_task_recovery import clear, prepare
                route = prepare(self.config, self.device, self.config_name, command)
                clear(self.config_name, command)
                logger.info(f'Failed-stage entry for {command}: {route}')
            module_name = 'script_task'
            module_path = str(Path.cwd() / 'tasks' / command / (module_name+'.py'))
            logger.info(f'module_path: {module_path}, module_name: {module_name}')
            task_module = load_module(module_name, module_path)
            task_instance = task_module.ScriptTask(config=self.config, device=self.device)
            task_instance._seen_escape_generation = getattr(self.device, '_escape_generation', 0)
            task_instance._anti_ban_guard = getattr(self, 'anti_ban_guard', None)
            task_instance._daily_stats = getattr(self, 'daily_stats', None)
            task_instance._stats_task_name = command
            with TaskFlowGuard(task_instance, self.device, command=command):
                task_instance.run()
        except TaskEnd:
            self._ensure_task_buffs_closed(task_instance, command, reason='task_end')
            self._clear_recovery_failure(command)
            if command not in ('Restart', 'GotoMain') and getattr(self, 'config_name', None):
                from module.script.failed_task_recovery import clear
                clear(self.config_name, command)
            gate = getattr(self, 'completion_gate', None)
            if gate is not None and command not in ('Restart', 'GotoMain'):
                gate.release(command)
            declared = getattr(self.config, '_learning_task_outcomes', {}).get(convert_to_underscore(command))
            verified = declared is True or command == 'GotoMain'
            self._finish_error_learning(bool(verified and declared is not False))
            self._finalize_task_daily_stats(
                command, run_started_mono, True, seen_escape_before=seen_escape_before
            )
            return True
        except TaskRecoveryFailed as e:
            self._finish_error_learning(False, error=e)
            logger.warning(f'Task `{command}` recovery/verification failed: {e}')
            self.save_error_log()
            self._ensure_task_buffs_closed(task_instance, command, reason='TaskRecoveryFailed', exc=e)
            self.exception_handler(e=e, command=command)
            self.config.notifier.push(
                title=f'{I18n.trans_zh_cn(command)}{command}',
                content=f"<{self.config_name}> TaskRecoveryFailed: {e}",
            )
            self._defer_failed_task(command)
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            return False
        except GameNotRunningError as e:
            self._finish_error_learning(False, error=e)
            logger.warning(e)
            self._ensure_task_buffs_closed(task_instance, command, reason='GameNotRunningError', exc=e)
            self.exception_handler(e=e, command=command)
            self.config.task_call('Restart')
            if command == 'Restart':
                self._defer_failed_task(command)
            else:
                self._force_restart = True
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            return command != 'Restart'
        except (GameStuckError, GameTooManyClickError) as e:
            self._finish_error_learning(False, error=e)
            logger.error(e)
            self.save_error_log()
            self._ensure_task_buffs_closed(task_instance, command, reason=type(e).__name__, exc=e)
            self.exception_handler(e=e, command=command)
            logger.warning(f'Game stuck, {self.device.package} will be restarted in 10 seconds')
            logger.warning('If you are playing by hand, please stop Alas')
            self.config.notifier.push(title=f'{I18n.trans_zh_cn(command)}{command}', content=f"<{self.config_name}> GameStuckError or GameTooManyClickError")
            self.config.task_call('Restart')
            self._force_restart = True
            self._defer_failed_task(command)
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            self.device.sleep(10)
            return False
        except GameBugError as e:
            self._finish_error_learning(False, error=e)
            logger.warning(e)
            self.save_error_log()
            self._ensure_task_buffs_closed(task_instance, command, reason='GameBugError', exc=e)
            self.exception_handler(e=e, command=command)
            logger.warning('An error has occurred in Azur Lane game client, Alas is unable to handle')
            logger.warning(f'Restarting {self.device.package} to fix it')
            self.config.task_call('Restart')
            self._defer_failed_task(command)
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            self.device.sleep(10)
            return False
        except GamePageUnknownError as e:
            self._finish_error_learning(False, error=e)
            logger.info('Game server may be under maintenance or network may be broken, check server status now')
            # 这个还不重要 留着坑填
            logger.critical('Game page unknown')
            self.save_error_log()
            self._ensure_task_buffs_closed(task_instance, command, reason='GamePageUnknownError', exc=e)
            self.exception_handler(e=e, command=command)
            self.config.notifier.push(title=f'{I18n.trans_zh_cn(command)}{command}', content=f"<{self.config_name}> GamePageUnknownError")
            self.config.task_call('Restart')
            self._force_restart = True
            self._defer_failed_task(command)
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            self.device.sleep(10)
            return False
        except ScriptError as e:
            self._finish_error_learning(False, error=e)
            logger.critical(e)
            self._ensure_task_buffs_closed(task_instance, command, reason='ScriptError', exc=e)
            self.exception_handler(e=e, command=command)
            logger.critical('This is likely to be a mistake of developers, but sometimes just random issues')
            self.config.notifier.push(title=f'{I18n.trans_zh_cn(command)}{command}', content=f"<{self.config_name}> ScriptError")
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            state_queue = getattr(self, 'state_queue', None)
            if state_queue is not None:
                state_queue.put({"state": 2})
            return False
        except RequestHumanTakeover as e:
            self._finish_error_learning(False, error=e)
            logger.critical(e)
            self._ensure_task_buffs_closed(task_instance, command, reason='RequestHumanTakeover', exc=e)
            self.exception_handler(e=e, command=command)
            logger.critical('Request human takeover')
            self.config.notifier.push(title=f'{I18n.trans_zh_cn(command)}{command}', content=f"<{self.config_name}> RequestHumanTakeover")
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            # G13: 不再直接 exit(1) 静默杀进程，改为上报状态并受控返回
            state_queue = getattr(self, 'state_queue', None)
            if state_queue is not None:
                state_queue.put({"state": 2})
            return False
        except Exception as e:
            self._finish_error_learning(False, error=e)
            logger.exception(e)
            self.exception_handler(e=e, command=command)
            self.save_error_log()
            self._ensure_task_buffs_closed(task_instance, command, reason=type(e).__name__, exc=e)
            self.config.notifier.push(title=f'{I18n.trans_zh_cn(command)}{command}', content=f"<{self.config_name}> Exception occured")
            self._defer_failed_task(command)
            self._finalize_task_daily_stats(
                command, run_started_mono, False,
                seen_escape_before=seen_escape_before, error_type=type(e).__name__,
            )
            return False
        self._ensure_task_buffs_closed(task_instance, command, reason='task_return')
        self._clear_recovery_failure(command)
        if command not in ('Restart', 'GotoMain') and getattr(self, 'config_name', None):
            from module.script.failed_task_recovery import clear
            clear(self.config_name, command)
        gate = getattr(self, 'completion_gate', None)
        if gate is not None and command not in ('Restart', 'GotoMain'):
            gate.release(command)
        declared = getattr(self.config, '_learning_task_outcomes', {}).get(convert_to_underscore(command))
        verified = declared is True or command == 'GotoMain'
        self._finish_error_learning(bool(verified and declared is not False))
        self._finalize_task_daily_stats(
            command, run_started_mono, True, seen_escape_before=seen_escape_before
        )
        return True

    def loop(self):
        """
        Main loop of scheduler.
        :return:
        """
        with _log_switch_lock:
            logger.set_file_logger(self.config_name, do_cleanup=True)
        start_day = date.today()
        logger.info(f'Start scheduler loop: {self.config_name}')
        self.config.model.running_task = ''
        self.anti_ban_guard.reset()

        # Update GUI 防呆, 读取设置并立刻显示后台模拟器到前台
        if not self.config.script.device.run_background_only and IS_WINDOWS:
            from module.device.platform2.platform_windows import minimize_by_name, show_window_by_name
            target_window_name = self.config.script.device.handle  # 在这里输入你的具体窗口名称
            if self.config.script.device.emulator_window_minimize:
                minimize_by_name(target_window_name)
                logger.info(f'重新显示: {target_window_name}')
            else:
                show_window_by_name(target_window_name)
                
        while 1:
            if date.today() > start_day:
                recorder = getattr(self, 'daily_stats', None)
                if recorder is not None:
                    try:
                        logger.info(recorder.format_summary(day=start_day))
                    except Exception:
                        pass
                with _log_switch_lock:
                    logger.set_file_logger(self.config_name, do_cleanup=True)
                start_day = date.today()
            # Check update event from GUI
            # if self.stop_event is not None:
            #     if self.stop_event.is_set():
            #         logger.info("Update event detected")
            #         logger.info(f"Alas [{self.config_name}] exited.")
            #         break

            # Check game server maintenance
            # self.checker.wait_until_available()
            # if self.checker.is_recovered():
            #     # There is an accidental bug hard to reproduce
            #     # Sometimes, config won't be updated due to blocking
            #     # even though it has been changed
            #     # So update it once recovered
            #     del_cached_property(self, 'config')
            #     logger.info('Server or network is recovered. Restart game client')
            #     self.config.task_call('Restart')

            # Get task
            task = self.get_next_task()
            # 上一轮因游戏卡死/页面未知而失败：此时 task_call('Restart') 把 Restart 的 next_run 设成
            # “现在”，但 get_next_task 取的是 next_run 最早的任务，过期任务的 next_run 更早，Restart
            # 依旧排不上号。这里直接改写成 Restart，保证游戏能先被重启恢复。
            if self._force_restart:
                self._force_restart = False
                logger.info('Last task failed with a game error, run `Restart` before the next task')
                task = 'Restart'
                self.is_first_task = False
            # Skip first restart
            gate = getattr(self, 'completion_gate', None)
            if self.is_first_task and task == 'Restart' and not (gate and gate.task):
                logger.info('Skip task `Restart` at scheduler start')
                self.config.task_delay(task='Restart', success=True, server=True)
                del_cached_property(self, 'config')
                continue

            if gate is not None and task not in ('Restart', 'GotoMain'):
                gate.retain(task)

            if self._emulator_down:
                self.device = Device(self.config)
                self._emulator_down = False
            else:
                _ = self.device

            # 桌面模式：客户端刚被自动拉起时停在登录页（_desktop_login_done=False），
            # 此时 app_is_running() 返回 False。若下一个任务是 gameplay，先强制走 Restart
            # 登录流程把游戏带到庭院主界面，避免 gameplay 在登录页盲点后被迫重启。
            # 注意：不能只靠 task_call('Restart') 排队，因为 get_next_task 按 next_run 取最早
            # 到期的任务，Exploration 等的 next_run 是 2023 永远更优先，Restart 永远排不上去，
            # 所以这里直接把 task 改写成 Restart 并落进下方 Run 分支执行。
            if task != 'Restart' and getattr(self.device, 'is_desktop', False) \
                    and not self.device.app_is_running():
                logger.info('Desktop client not logged in, run `Restart` to login first')
                task = 'Restart'
                self.is_first_task = False

            # Run
            camel_task = inflection.camelize(task)
            ready, fatal_stop = self._ensure_failed_task_switch_ready(camel_task)
            if fatal_stop:
                return
            if not ready:
                del_cached_property(self, 'config')
                continue

            logger.info(f'Scheduler: Start task `{task}`')
            self.device.stuck_record_clear()
            self.device.click_record_clear()
            logger.hr(task, level=0)
            self.config.model.running_task = task
            _task_start = datetime.now()
            self.anti_ban_guard.mark_task_start()
            success = self.run(camel_task)
            self.config.model.running_task = ''
            logger.info(f'Scheduler: End task `{task}`')
            self.is_first_task = False
            self.anti_ban_guard.record_active((datetime.now() - _task_start).total_seconds())
            if camel_task not in ('Restart', 'GotoMain'):
                _rest_sec = self.anti_ban_guard.check_burst_rest(self.config.script.anti_ban)
                if _rest_sec > 0:
                    logger.info(f'Anti-ban safe task-boundary micro-break: {_rest_sec:.1f}s')
                    self._record_daily_stat('record_micro_break', _rest_sec, task=camel_task, boundary='task')
                    self.device.stuck_record_clear()
                    self.wait_until(datetime.now() + timedelta(seconds=_rest_sec))
                    self.anti_ban_guard.mark_rest_complete()

            # Check failures
            if self._record_task_failure_strike(task, success):
                return

            if success:
                del_cached_property(self, 'config')
                continue
            elif self.config.script.error.handle_error:
                # self.config.task_delay(success=False)
                del_cached_property(self, 'config')
                # self.checker.check_now()
                continue
            else:
                break

    def start_loop(self) -> None:
        """
        创建一个线程，运行loop
        :return:
        """
        if self.loop_thread is None:
            self.loop_thread = Thread(target=self.loop, name='Script_loop')
            self.loop_thread.start()


if __name__ == "__main__":
    ensure_ocr_server_ready()
    script = Script("oas1")
    script.loop()
