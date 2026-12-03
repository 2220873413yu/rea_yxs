"""Fill only the primary player's vacant main-city defence slot."""
from contextlib import suppress
import time

from bootstrap import ADB
from game_log import GameResponseLog, HuntRejected
from hunt_reconnect import connection_lost, fence_rejected


class CityGarrisonService:
    """Confirm each submitted guard in the city roster before authorizing another one."""

    def __init__(self, owner):
        self.owner = owner
        self.enabled = False
        self.generation = None
        self.priority = False
        self.uncertain = False
        self.pending = None
        self.seq = -1
        self.attack = None
        self.missing = False
        self.poll_at = self.probe_at = self.read_until = self.verify_until = 0

    def switch(self, enabled):
        """Revoke native writes on off, leaving any known accepted defender for later verification."""
        with self.owner.guard:
            enabled = bool(enabled) and not self.owner.closing.is_set()
            connection = self.owner.connection
            if enabled and connection is None:
                raise RuntimeError('请先连接主雷电地图')
            if enabled and self.uncertain:
                raise RuntimeError('上次驻守回执未确认，请在游戏核对后重新读取当前账号')
            self.enabled = self.priority = False
            self.generation = connection.set_city_garrison_enabled(enabled) if connection is not None else None
            self.enabled = self.priority = enabled
            self.poll_at = self.probe_at = self.read_until = 0
            if enabled and self.pending is not None:
                self.verify_until = time.monotonic() + 20
            self.publish('正在检查本方守军…' if enabled else '自动驻守关闭')

    def publish(self, text, **event):
        """Report the defensive slot and outcome without exposing native player identities."""
        self.owner.publish(city_garrison_status=text, **event)

    def alive(self, generation):
        """Fence the current native action against an off/on transition."""
        return self.enabled and self.generation == generation and not self.owner.closing.is_set()

    def assign_guard(self, connection, state, generation):
        """Send one ordinary garrison and retain its attributed accepted team for roster confirmation."""
        connection.refresh_heroes()
        if not self.alive(generation):
            return
        prepared = connection.prepare_city_garrison(generation, lambda: not self.alive(generation))
        if not self.alive(generation):
            return
        if prepared is None:
            self.probe_at = time.monotonic() + 2
            return
        hero = prepared['hero_id']
        if not hero:
            self.priority = False
            self.probe_at = time.monotonic() + 8
            self.publish('本方守军空缺，等待可驻守的空闲武将')
            return
        city = state['city']
        if prepared['city'] != city:
            raise RuntimeError('驻守预检与当前主城不符')
        log = GameResponseLog(ADB)
        log.drain()
        self.uncertain = True
        try:
            if not connection.city_garrison_call('depart', hero, generation)['sent']:
                self.uncertain = False
                self.probe_at = time.monotonic() + 2
                return
            self.pending = log.wait_hunt(hero, city, expected_aim=7)
        except HuntRejected as error:
            self.uncertain = False
            raise RuntimeError(f'服务器拒绝驻守（{error.ret}）') from error
        except Exception as error:
            if fence_rejected(error) or 'City garrison switch changed' in str(error):
                self.uncertain = False
            raise
        self.uncertain = False
        self.probe_at = 0
        self.verify_until = time.monotonic() + 20
        self.publish('驻守请求已接受，等待城防名单确认', action='city_garrison_departed', receipt=self.pending)

    def observe(self, connection, state, generation, now):
        """Use fresh city responses as the only authority for filling or releasing the defensive slot."""
        if ((self.attack is not None and state['attack'] != self.attack) or
                (state['missing'] and not self.missing)):
            self.priority = True
            self.probe_at = 0
        self.attack, self.missing = state['attack'], state['missing']
        if state['seq'] == self.seq:
            return
        initial = self.seq < 0
        self.seq = state['seq']
        self.read_until = 0
        if not state['known'] or not state['fresh']:
            self.probe_at = now if initial else now + 2
            return
        if state['occupied']:
            pending = self.pending
            self.pending = None
            self.priority = False
            remaining = max(0, (state['until_ms'] - state['now_ms']) / 1000)
            self.probe_at = now + (min(15, max(2, remaining)) if state['until_ms'] else 15)
            name = state.get('name') or '守将'
            confirmed = pending and pending['hero_id'] == state['hero_id'] and pending['army_id'] == state['army_id']
            event = {'action': 'city_garrison_confirmed', 'army_id': state['army_id']} if confirmed else {}
            self.publish(f"本方守军：{name} · 战力 {state['power']:,}", **event)
        elif self.pending or state['incoming']:
            self.priority = True
            self.probe_at = now + 3
            self.publish('已派驻守队伍，等待城防名单确认')
        else:
            self.priority = True
            self.assign_guard(connection, state, generation)

    def tick(self, connection):
        """Advance only this feature and report whether new player attacks should wait."""
        if not self.enabled or self.owner.closing.is_set():
            return False
        now = time.monotonic()
        if now < self.poll_at:
            return self.priority
        self.poll_at = now + .65
        generation = self.generation
        try:
            state = connection.city_garrison_call('status')
            if not self.alive(generation):
                return False
            self.observe(connection, state, generation, now)
            if not self.alive(generation):
                return False
            now = time.monotonic()
            if self.pending is not None and now >= self.verify_until:
                self.uncertain = True
                raise RuntimeError('未确认本方守军到位，已停止自动补派')
            if self.read_until and now >= self.read_until:
                self.read_until = 0
                self.probe_at = now + 3
                self.publish('城防名单暂未返回，等待重新核对')
            if not self.read_until and now >= self.probe_at:
                if connection.city_garrison_call('probe')['sent']:
                    self.read_until = now + 6
                else:
                    self.probe_at = now + 1
        except Exception as error:
            if not self.alive(generation) and not connection_lost(error):
                return False
            with suppress(Exception):
                self.switch(False)
            self.publish('自动驻守已暂停：' + str(error).splitlines()[0][:160], city_garrison_stopped=True)
            if connection_lost(error):
                raise
        return self.enabled and self.priority
