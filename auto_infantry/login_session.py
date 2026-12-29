"""Serialize native login and default-off worker replacement without retaining authentication secrets."""
import threading
import time

from bootstrap import FridaServerMissing, adb, download_server, ensure_server
from connection import Connection
from controller import Worker
from pathlib import Path
from account_store import AccountStore
from account_service import AccountService
from hunt_reconnect import log_reconnect
from instance_config import INSTANCE_DIRECTORY


def account_nickname(state):
    """Decode the public nickname for both labels without parsing a formatted role description."""
    raw = bytes.fromhex(state.get('nickname_hex', ''))
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('gb18030', errors='replace')


def instance_title(slot, state):
    """Use only this session's world and nickname, even when the same emulator changes maps."""
    prefix = f'雷电 {slot}'
    if not state.get('logged_in'):
        return f'{prefix} · 未登录'
    world = state.get('world_name') or '等待地图'
    return ' · '.join(filter(None, (prefix, world, account_nickname(state))))


def account_label(state):
    """Keep the full role, level and platform visible in the page header."""
    if not state.get('logged_in'):
        return '当前账号：未登录'
    name = account_nickname(state)
    platform = {0: '微信', 1: 'QQ'}.get(state['open_platform'], '其他平台')
    mobile = {0: '安卓', 1: 'iOS'}.get(state['mobile_platform'], '未知系统')
    return f"当前角色：{name} · {state['level']}级 · {mobile} {platform}"


class SessionEvents:
    """Tag worker events so an old account cannot update a replacement session's UI."""

    def __init__(self, events, epoch):
        self.events, self.epoch = events, epoch

    def put(self, event):
        """Copy before tagging; the original event may still be used for action logging."""
        self.events.put({**event, 'session_epoch': self.epoch})


class LoginSession:
    """Own at most one worker or login bridge, with cancellation and one-attempt QR login."""

    def __init__(self, events):
        self.events = events
        self.worker = None
        self.epoch = 0
        self.cancel = threading.Event()
        self.guard = threading.RLock()
        self.job = None
        self.closed = False
        self.store = AccountStore(INSTANCE_DIRECTORY / 'accounts') if INSTANCE_DIRECTORY is not None else AccountStore()
        self.accounts = AccountService(self.store)

    def request(self, mode='connect', selection=None):
        """Cancel earlier work before serial login, default-off reconnection or local encrypted migration."""
        if mode not in {'connect', 'download_frida', 'hunt_reconnect', 'ios_wechat', 'account_save', 'account_switch', 'account_qr',
                        'account_export', 'account_import', 'account_export_portable'}:
            raise ValueError('Unsupported session mode')
        with self.guard:
            if self.closed:
                return
            self.cancel.set()
            previous, old_job = self.worker, self.job
            self.cancel = cancel = threading.Event()
            self.epoch += 1
            epoch = self.epoch
            self.worker = None
            self.job = threading.Thread(target=self._replace, args=(mode, epoch, cancel, previous, old_job, selection), daemon=True)
            self.job.start()

    def _replace(self, mode, epoch, cancel, previous, old_job, selection=None):
        """Join old owners, publish local secondary profiles, and route login through the guarded service."""
        sink = SessionEvents(self.events, epoch)
        connection = None
        try:
            if previous is not None:
                previous.stop()
                previous.join(timeout=20)
                if previous.is_alive():
                    raise RuntimeError('旧连接仍在退出，请稍后重新读取；尚未发起登录')
            if old_job is not None:
                old_job.join(timeout=20)
                if old_job.is_alive():
                    raise RuntimeError('上次登录操作尚未退出，请稍后重试')
            if cancel.is_set():
                return
            if mode in {'account_export', 'account_import'}:
                # Migration never needs ADB, a running game, SDK writes or an automatic replacement worker.
                from account_migration import export_accounts, import_accounts
                if mode == 'account_export':
                    keys, path, *legacy_password = selection
                    password = legacy_password[0] if legacy_password else None
                    result = export_accounts(self.store, keys, path, password, cancel)
                    message = f"已导出{result['exported']}个账号" + ('（明文 JSON）' if password is None else '（旧版加密格式）')
                else:
                    path, *legacy_password = selection
                    password = legacy_password[0] if legacy_password else None
                    result = import_accounts(self.store, path, password, cancel)
                    message = f"已导入{result['imported']}个账号，跳过{result['skipped']}个本机已有账号；未自动登录"
                sink.put({'profiles': self.store.list(), 'ready': False,
                          'account_status': '当前游戏账号未切换；自动功能全部关闭',
                          'status': message + '。需要使用时请选择账号切换，票据失效请重新扫码。'})
                return
            if mode == 'download_frida':
                sink.put({'frida_needed': False, 'status': '正在下载 Frida…'})
                try:
                    download_server(cancel, lambda percent: sink.put({'status': f'正在下载 Frida… {percent}%'}))
                except InterruptedError:
                    raise
                except Exception as error:
                    sink.put({'frida_needed': True, 'status': 'Frida 下载未完成：' + str(error).splitlines()[0]})
                    return
                if cancel.is_set():
                    return
                sink.put({'status': 'Frida 已下载，正在部署并重新连接…'})
                mode = 'connect'
            if mode != 'hunt_reconnect':
                if INSTANCE_DIRECTORY is not None:
                    # The secondary account list is local and remains available when the game is offline.
                    sink.put({'profiles': self.store.list()})
                if (INSTANCE_DIRECTORY is not None and mode not in {'account_qr', 'account_switch'}
                        and not adb('shell', 'pidof', 'com.qqgame.mic', check=False).stdout.strip()):
                    raise RuntimeError('请先打开游戏并停在登录页，再导出可移植凭据' if mode == 'account_export_portable'
                                       else '请在第二台雷电打开游戏并登录，再点「重新读取」')
                ensure_server()
                if INSTANCE_DIRECTORY is None:
                    legacy = Path(__file__).resolve().parents[1] / 'analysis/evidence'
                    self.store.import_legacy([legacy / 'ios-wechat-ticket-test.dpapi', legacy / 'android-qq-ticket-test.dpapi'])
                    sink.put({'profiles': self.store.list()})
            if mode == 'account_export_portable':
                # Decoding needs only the running client's SDK cipher: no login, restart or account change.
                from account_portable import export_portable
                keys, path = selection
                result = export_portable(self.store, keys, path, cancel)
                sink.put({'profiles': self.store.list(), 'ready': False,
                          'account_status': '当前游戏账号未切换；自动功能全部关闭',
                          'status': f"已导出{result['exported']}个可移植凭据（含明文Token）。另一台电脑导入后"
                                    '选择切换即可，无需重扫；文件请妥善保管，票据过期仍需扫码。'})
                return
            if mode == 'account_save':
                record = self.accounts.save_current(cancel)
                sink.put({'status': '已加密保存当前账号：' + record['name'], 'profiles': self.store.list()})
            elif mode in {'account_switch', 'account_qr', 'ios_wechat'}:
                qr_context = (1, 0) if mode == 'ios_wechat' else selection if mode == 'account_qr' else None
                state, record = self.accounts.login(cancel, lambda **event: sink.put(event),
                    profile_id=selection if mode == 'account_switch' else None,
                    qr_context=qr_context)
                sink.put({'account': state, 'profiles': self.store.list(),
                          'status': '已登录并更新票据：' + record['name'] + '；自动功能全部关闭，请进入世界模式'})
            with self.guard:
                if cancel.is_set() or self.closed or epoch != self.epoch:
                    return
                worker = Worker(sink)
                worker.allow_scheduled_hunt = False
                if mode == 'hunt_reconnect':
                    worker.reconnect_plan = selection
                self.worker = worker
                if mode != 'hunt_reconnect':
                    worker.request_hero_refresh()
                    worker.request_collection_attributes()
                worker.start()
        except FridaServerMissing as error:
            sink.put({'frida_needed': True, 'ready': False, 'status': str(error),
                      'account_status': '当前账号：尚未完成重新读取，自动功能关闭'})
        except InterruptedError:
            pass
        except Exception as error:
            if mode == 'hunt_reconnect':
                log_reconnect('helper_reconnect_failed', str(error).splitlines()[0])
            sink.put({'ready': False, 'status': '登录/连接未完成：' + str(error).splitlines()[0],
                      'account_status': '当前账号：尚未完成重新读取，自动功能关闭'})
        finally:
            if connection is not None:
                connection.close()
            sink.put({'login_busy': False})
            sink.put({'profiles': self.store.list()})

    @staticmethod
    def _wait(connection, cancel, predicate, seconds):
        """Read local login cache only; never repeat QR, logout or game-server requests."""
        deadline = time.monotonic() + seconds
        while not cancel.is_set():
            state = connection.login_call()
            if predicate(state):
                return state
            if time.monotonic() >= deadline:
                raise TimeoutError('等待登录超时；没有自动重试，请核对游戏后手动重试')
            cancel.wait(1)
        raise InterruptedError('登录等待已取消')

    def close(self):
        """Cancel login waits and revoke any worker before the control window disappears."""
        with self.guard:
            self.closed = True
            self.cancel.set()
            worker = self.worker
        if worker is not None:
            worker.stop()

    def pending_shutdown(self):
        """Keep Tk alive until a cancelled SDK file transaction and its worker have safely released ownership."""
        return ((self.job is not None and self.job.is_alive() is True) or
                (self.worker is not None and self.worker.is_alive() is True))
