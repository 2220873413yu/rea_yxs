"""Drive one main-city repair and optional diamond payment using native receipts."""
from dataclasses import dataclass
from contextlib import suppress
import time

from hunt_reconnect import connection_lost


@dataclass(frozen=True)
class Attempt:
    """Keep the original switch generation and an absolute acknowledgement deadline in seconds."""

    kind: str
    epoch: int
    generation: int | None
    deadline: float


class CityRepairService:
    """Run city commands on the owning worker without blocking its other tasks on a reply."""

    def __init__(self, owner):
        self.owner = owner
        self.enabled = False
        self.epoch = 0
        self.generation = None
        self.requested = False
        self.attempt = None
        self.next_read = 0
        self.last_attack = None
        self.blocked = False
        self.reset_pending = False

    def switch(self, enabled):
        """Start a fresh manual authorization or revoke payment, including queued Lua work."""
        with self.owner.guard:
            connection = self.owner.connection
            enabled = bool(enabled) and not self.owner.closing.is_set()
            if enabled and connection is None:
                raise RuntimeError('请先连接主雷电地图')
            if enabled and self.blocked:
                raise RuntimeError('上次城防结果不明，请先点「立即检查」核对')
            self.enabled = False
            self.epoch += 1
            self.requested = False
            self.generation = connection.set_city_repair_enabled(enabled) if connection is not None else None
            self.enabled = enabled
            self.requested = enabled
            self.owner.publish(city_repair_status='正在检查主城城防…' if enabled else '自动修城关闭')

    def check(self):
        """Queue one snapshot check; writes still require the currently armed switches."""
        with self.owner.guard:
            if self.owner.connection is None or self.owner.closing.is_set():
                raise RuntimeError('请先连接主雷电地图')
            self.requested = True

    def authorized(self, attempt):
        """Reject late receipts from earlier switch settings or a closing worker."""
        with self.owner.guard:
            return (self.enabled and self.epoch == attempt.epoch and self.generation == attempt.generation
                    and not self.blocked and not self.owner.closing.is_set())

    def start(self, connection, kind, epoch, generation):
        """Recheck confirmed pre-send invalidations, while halting on any ambiguous dispatch."""
        attempt = Attempt(kind, epoch, generation, time.monotonic() + 8)
        self.attempt = attempt
        self.owner.publish(city_repair_status={'query': '正在检查主城城防…', 'repair': '正在提交普通修复…',
                                               'speed': '正在提交元宝加速…'}[kind])
        result = connection.city_repair_call(kind, generation)
        if result.get('sent') is False and result.get('reason') == 'stale_defence' and kind != 'query':
            self.attempt = None
            with self.owner.guard:
                if self.authorized(attempt):
                    self.requested = True
                    note = ('城防已变化，正在重新核对修城条件' if kind == 'repair' else
                            '城防已变化，普通修复继续，正在核对当前状态')
                    self.owner.publish(city_repair_status=note, action='city_repair_rechecking_unsent', operation=kind)
            return
        if result.get('sent') is not True:
            raise RuntimeError('未确认城防请求已发送')
        self.next_read = 0

    def finish(self, connection, attempt, reply):
        """Accept an attributed native result and spend only on a confirmed current-round repair."""
        kind = attempt.kind
        ret = reply['ret']
        city = reply.get('city')
        if type(ret) is not int or (ret == 0 and not isinstance(city, dict)):
            raise RuntimeError('城防回包未通过校验')
        self.attempt = None
        if ret != 0:
            if kind == 'speed':
                reason = '元宝不足' if ret == 403 else f'服务器拒绝元宝加速（{ret}）'
                note = reason + '，普通修复继续'
            elif kind == 'repair':
                note = '修复材料不足' if ret == 6069 else f'服务器拒绝普通修复（{ret}）'
            else:
                note = f'服务器拒绝城防查询（{ret}）'
            self.owner.publish(city_repair_status=note, action='city_repair_rejected', operation=kind, ret=ret)
            return
        self.owner.publish(city_repair_snapshot=city)

        if kind == 'query':
            if self.blocked:
                if not reply.get('write_pending', True):
                    with self.owner.guard:
                        self.blocked = False
                    note = '已复核当前城防，自动修城关闭，请核对后手动开启'
                else:
                    note = '已读取城防，上次修复或加速仍未确认'
            elif city['remaining'] > 0 or city['seconds'] > 0:
                note = '主城已有修复，等待普通修复完成'
            elif city['current'] >= city['maximum']:
                note = '主城城防已满'
            elif city['building'] == 1 or city['repairs'] <= 0:
                note = '主城正在升级或没有剩余修复次数'
            elif reply.get('write_pending', True):
                note = '另有城防操作正在处理，等待回执'
            elif self.authorized(attempt):
                self.start(connection, 'repair', attempt.epoch, attempt.generation)
                return
            else:
                note = '已读取城防，城防开关关闭'
        elif kind == 'repair':
            self.owner.publish(action='city_repair_started', city=city)
            if city['remaining'] > 0 and city['seconds'] > 0 and self.authorized(attempt):
                self.start(connection, 'speed', attempt.epoch, attempt.generation)
                return
            note = '服务器已确认本轮普通修复'
        else:
            diamond = reply.get('diamond')
            note = f'服务器确认元宝加速成功，消耗 {diamond} 元宝' if type(diamond) is int else '服务器确认元宝加速成功'
            self.owner.publish(action='city_repair_speed_confirmed', city=city, diamond=diamond)
        self.owner.publish(city_repair_status=note)

    def tick(self, connection):
        """Advance one receipt, explicit check, or attack notice per worker iteration."""
        with self.owner.guard:
            if self.owner.closing.is_set() or not (self.enabled or self.requested or self.attempt):
                return
            if time.monotonic() < self.next_read and not (self.requested and self.attempt is None):
                return
        try:
            state = connection.city_repair_call('status')
            attack = state['attack']
            with self.owner.guard:
                if self.enabled and self.last_attack is not None and attack != self.last_attack:
                    self.requested = True
                    self.owner.publish(action='city_repair_attack_recheck')
                self.last_attack = attack
                attempt = self.attempt
                self.next_read = time.monotonic() + (.15 if attempt else 1)
                if attempt is None:
                    if not self.requested or state.get('garrison_pending'):
                        return
                    self.requested = False
                    epoch, generation = self.epoch, self.generation if self.enabled and not self.blocked else None
            if attempt is None:
                if self.reset_pending:
                    connection.city_repair_call('reset')
                    self.reset_pending = False
                self.start(connection, 'query', epoch, generation)
            elif time.monotonic() >= attempt.deadline:
                raise TimeoutError('未按时收到可归属的城防回包')
            elif 'error' in state:
                raise RuntimeError('城防回包与本轮操作无法匹配')
            elif 'ret' in state:
                self.finish(connection, attempt, state)
        except Exception as error:
            failed, self.attempt = self.attempt, None
            self.reset_pending = True
            if 'City repair switch changed' in str(error):
                return
            write = failed is not None and failed.kind != 'query'
            # An ambiguous write schedules one read-only reconciliation and withdraws payment authorization.
            with self.owner.guard:
                if write:
                    self.blocked = True
                # The Lua bridge may already be gone; still discard local approval and report the outcome.
                with suppress(Exception):
                    self.switch(False)
                self.requested = write and not connection_lost(error)
            reason = str(error).splitlines()[0][:160] or type(error).__name__
            self.owner.publish(city_repair_stopped=True, city_repair_status='自动修城已停止：' + reason,
                               action='city_repair_uncertain' if write else 'city_repair_check_failed',
                               reason=reason)
            if connection_lost(error):
                raise
