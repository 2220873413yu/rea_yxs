"""Track concurrent native player assaults against a single selected city."""
from contextlib import suppress
import time

from bootstrap import ADB
from game_log import HuntRejected
from hunt_reconnect import connection_lost, fence_rejected
from player_assault_log import PlayerAssaultLog
from resource_preferences import parse_coordinates


def choose_assault_hero(roster, allowed=None, reserved=()):
    """Choose the strongest hero who is ready and has no outstanding departure."""
    if not roster.get('fresh'):
        raise RuntimeError('武将和队伍状态尚未确认')
    eligible = [s for s in roster['heroes'] if (allowed is None or s['hero_id'] in allowed) and
                s['hero_id'] not in reserved and s['found'] and s['fresh'] and s['army_known'] and
                not s['busy'] and s['hero_state'] == 0 and s['power'] > 0 and s['remaining_ms'] <= 0]
    return max(eligible, key=lambda s: (s['power'], -s['hero_id']), default=None)


def parse_assault_coordinate(text):
    """Accept one display coordinate, including the parentheses used by the game UI."""
    text = text.strip()
    if text[:1] + text[-1:] in ('()', '（）'):
        text = text[1:-1]
    try:
        points = parse_coordinates(text)
        if len(points) == 1 and len(text.strip().splitlines()) == 1:
            return points[0]
    except ValueError:
        pass
    raise ValueError('请输入一组有效的地图坐标，例如 182,120')


class PlayerAssaultService:
    """Fill free combat slots and track each accepted team independently until it returns."""

    def __init__(self, owner):
        self.owner = owner
        self.enabled = False
        self.generation = None
        self.target = None
        self.pick_requested = None
        self.active = {}
        self.uncertain = False
        self.due = 0
        self.dispatch_due = 0
        self.target_missing = False
        self.map_wait_since = None
        self.log = None

    def request_pick(self, coordinates=None):
        """Queue a read-only target lookup after the previous teams clear."""
        with self.owner.guard:
            if self.enabled or self.active or self.uncertain or self.owner.closing.is_set():
                raise RuntimeError('请先停止讨伐，等已派队伍归队')
            point = () if coordinates is None else parse_assault_coordinate(coordinates)
            self.target = None
            self.pick_requested = point

    def switch(self, enabled):
        """Revoke queued actions immediately and keep observing earlier accepted teams."""
        with self.owner.guard:
            enabled = bool(enabled) and not self.owner.closing.is_set()
            connection = self.owner.connection
            if enabled and (not self.target or connection is None or self.pick_requested is not None):
                raise RuntimeError('请先确认讨伐目标')
            if enabled and self.uncertain:
                raise RuntimeError('有出征回执待核对，请在游戏确认后重新读取当前账号')
            self.enabled = False
            self.pick_requested = None
            self.generation = connection.set_player_assault_enabled(enabled) if connection else None
            self.enabled = enabled
            self.due = self.dispatch_due = 0
            self.target_missing = False
            self.publish('正在核对目标与出征额度…' if enabled else '自动讨伐关闭，已派队伍可在游戏手动撤回')

    def publish(self, text, **event):
        """Show progress without sharing the target's native account identity."""
        self.owner.publish(player_assault_status=text, **event)

    def alive(self, generation):
        """Keep work from an earlier switch generation from authorizing an action."""
        return self.enabled and self.generation == generation and not self.owner.closing.is_set()

    def wait_for_map(self, error):
        """Wait briefly for the same bound world; a real session change still stops the worker."""
        if (not (self.enabled or self.active) or self.uncertain or not fence_rejected(error) or
                '(map_not_loaded)' not in str(error)):
            return False
        now = time.monotonic()
        if self.map_wait_since is None:
            self.map_wait_since = now
            self.publish('游戏地图切换中，等待原地图恢复')
        return now - self.map_wait_since < 30

    def wait(self, connection, delay):
        """Service return notifications inside an existing idle wait without advancing other feature timers."""
        if not self.enabled or not self.active:
            self.owner.closing.wait(delay)
            return
        deadline = time.monotonic() + delay
        while not self.owner.closing.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not connection.player_assault_wake.wait(remaining):
                return
            if not self.enabled or not self.active or self.owner.closing.is_set():
                self.owner.closing.wait(max(0, deadline - time.monotonic()))
                return
            self.tick(connection)

    def begin_round(self, connection, generation, roster=None):
        """Choose one available hero and wait for the exact native departure receipt."""
        garrison = getattr(self.owner, 'city_garrison', None)
        if garrison is not None and garrison.tick(connection):
            self.publish('等待主城补驻守后再出征')
            return
        if roster is None or not roster['fresh']:
            roster = connection.refresh_heroes()
        reserved = {team['hero_id'] for team in self.active.values()}
        chosen = choose_assault_hero(roster, reserved=reserved)
        if chosen is not None and self.alive(generation):
            offered = connection.prepare_player_assault(generation, lambda: not self.alive(generation))
            if offered is None:
                return
            chosen = choose_assault_hero(roster, allowed=set(offered), reserved=reserved)
        if not self.alive(generation) or (garrison is not None and garrison.priority):
            return
        if chosen is None:
            self.dispatch_due = time.monotonic() + 8
            self.publish('等待空闲且可出征的武将')
            return
        name, hero = chosen['name'], chosen['hero_id']
        if self.log is None:
            self.log = PlayerAssaultLog(ADB)
        self.log.drain()
        self.uncertain = True
        try:
            submitted = connection.player_assault_call('depart', (hero,), generation)
            if not submitted['sent']:
                self.uncertain = False
                self.dispatch_due = time.monotonic() + 2
                return
            receipt = self.log.wait_hunt(hero, self.target['city_id'], expected_aim=6)
        except HuntRejected as error:
            connection.player_assault_call('reject', (hero,))
            self.uncertain = False
            raise RuntimeError(f'服务器拒绝讨伐出征（{error.ret}）') from error
        except Exception as error:
            if fence_rejected(error) or 'Player assault switch changed' in str(error):
                self.uncertain = False
            raise
        army = receipt['army_id']
        if army in self.active:
            raise RuntimeError('出征回执队伍编号重复，已暂停')
        self.active[army] = {**receipt, 'name': name, 'won': None, 'bound': False,
                             'skip_attempted': False, 'needs_battle': False, 'confirmed_phase': None,
                             'missing_since': None, 'recheck_at': 0}
        self.uncertain = False
        self.publish(f"{name}已出征，当前有 {len(self.active)} 队在途", player_assault_hero=name,
                     action='player_assault_departed', receipt=receipt)
        connection.player_assault_call('bind', (hero, army))
        self.active[army]['bound'] = True
        return roster

    def advance_round(self, connection, team, generation, can_act, roster, confirmed_only=False):
        """Update one accepted team and share any fresh hero and army response with this pass."""
        army, hero = team['army_id'], team['hero_id']
        if not team['bound']:
            connection.player_assault_call('bind', (hero, army))
            team['bound'] = True
        result = self.log.settlements.pop(army, None)
        if result and result['ret'] == 0:
            team['won'] = result['won']
        state = connection.player_assault_call('watch', (army,))
        if confirmed_only and not state.get('confirmed_return'):
            return roster
        code = state['state']
        now = time.monotonic()
        if not state['present']:
            if not state.get('confirmed_return'):
                if team['missing_since'] is None:
                    team['missing_since'] = now
                if now < team['recheck_at'] or now - team['missing_since'] < .7:
                    return roster
                team['recheck_at'] = now + 3
                if roster is None:
                    roster = connection.refresh_heroes()
            if connection.player_assault_call('finish', (army,))['released']:
                self.active.pop(army)
                self.dispatch_due = 0
                won = team['won']
                outcome = '未收到胜负回执' if won is None else ('胜利' if won else '战败')
                event = dict(player_assault_receipt=outcome, action='player_assault_settled', won=won, army_id=army)
                if self.alive(generation):
                    self.publish(f"{team['name']}已归队，仍有 {len(self.active)} 队在途", **event)
                else:
                    self.owner.publish(**event)
            return roster

        team['missing_since'] = None
        if code == 3 and team['won'] is None and not team['skip_attempted'] and can_act and self.alive(generation):
            if not team['needs_battle']:
                team['needs_battle'] = True
                return roster
            if not state['can_skip']:
                self.publish(f"{team['name']}已到达，请在游戏处理战斗")
                return roster
            team['skip_attempted'] = True
            try:
                if not connection.player_assault_call('skip', (army,), generation)['sent']:
                    team['skip_attempted'] = False
                    return roster
                receipt = self.log.wait_hunt_skip(army, team['target_id'], expected_aim=6)
            except Exception as error:
                if fence_rejected(error) or 'Player assault switch changed' in str(error):
                    team['skip_attempted'] = False
                if connection_lost(error):
                    raise
                self.publish(f"{team['name']}跳过未确认，等待游戏处理本队")
                return roster
            team['won'] = receipt['won']
            self.publish(f"{team['name']}已跳过，等待归队", player_assault_receipt='胜利' if receipt['won'] else '战败',
                         action='player_assault_skipped', receipt=receipt)
            return roster

        if code != 3:
            team['needs_battle'] = False
        phase = (code, state['ends_ms'])
        if (now >= team['recheck_at'] and phase != team['confirmed_phase'] and (code in (7, 10) or
                (state['ends_ms'] > 0 and state['now_ms'] >= state['ends_ms'] and code in (2, 9)))):
            team['recheck_at'] = now + 3
            if roster is None:
                roster = connection.refresh_heroes()
            team['confirmed_phase'] = phase
        return roster

    def tick(self, connection):
        """React to target changes, track accepted armies and fill any remaining slots."""
        with self.owner.guard:
            if self.owner.closing.is_set():
                return False
            point = self.pick_requested
            picking = point is not None
            self.pick_requested = None
            urgent = self.enabled and self.active and connection.player_assault_wake.is_set()
            if urgent:
                connection.player_assault_wake.clear()
            if not picking and (not (self.enabled or self.active) or (not urgent and time.monotonic() < self.due)):
                return self.map_wait_since is not None
            generation = self.generation
            self.due = time.monotonic() + .7
        try:
            if picking:
                selected = (connection.player_assault_call('pick_coordinate', point) if point else
                            connection.player_assault_call('pick'))
                if 'error' in selected:
                    raise RuntimeError(selected['error'])
                with self.owner.guard:
                    if self.pick_requested is None and not self.owner.closing.is_set():
                        self.target = selected
                        self.publish('目标已确认，可手动开启自动讨伐', player_assault_target=selected)
                return False

            capacity = connection.player_assault_call('capacity') if self.alive(generation) else None
            target_state = capacity['target'] if capacity else None
            if target_state == 'gone' and self.target_missing:
                self.switch(False)
                self.target = None
                self.publish('原坐标已没有所选目标，自动讨伐已停止',
                             player_assault_target=None, player_assault_stopped=True)
            self.target_missing = target_state == 'gone'
            roster = None
            earlier = len(self.active)
            if self.active:
                self.log.drain()
                for team in list(self.active.values()):
                    roster = self.advance_round(connection, team, generation, target_state == 'present',
                                                roster, confirmed_only=urgent)
            released = len(self.active) < earlier
            if self.alive(generation):
                if released:
                    capacity = connection.player_assault_call('capacity')
                    target_state = capacity['target']
                if target_state != 'present':
                    self.publish('目标暂不可确认，等待地图更新')
                elif capacity['free'] and time.monotonic() >= self.dispatch_due:
                    if released and roster is None:
                        roster = connection.hero_call('hero_list')
                    attempts = capacity['limit'] - capacity['used'] if released else 1
                    for attempt in range(attempts):
                        roster = self.begin_round(connection, generation, roster)
                        if roster is None or not self.alive(generation) or attempt + 1 == attempts:
                            break
                        capacity = connection.player_assault_call('capacity')
                        if not capacity['free']:
                            break
                elif not capacity['free']:
                    reason = capacity['reason']
                    message = {'full': f"出征额度已满（{capacity['used']}/{capacity['limit']}），等待空位",
                               'battle': '等待目标处的战斗或驻守状态更新',
                               'cooldown': '讨伐冷却中，结束后继续', 'enemy': '目标当前不可讨伐',
                               'unknown': '等待服务器确认出征额度'}.get(reason, '等待出征空位')
                    self.publish(message)
            self.map_wait_since = None
        except Exception as error:
            if picking:
                with self.owner.guard:
                    if self.pick_requested is None and not self.owner.closing.is_set():
                        self.publish('未选定目标：' + str(error).splitlines()[0][:160], player_assault_target=None)
                if connection_lost(error):
                    raise
                return False
            if self.wait_for_map(error):
                return True
            self.map_wait_since = None
            if isinstance(error, TimeoutError) and not self.uncertain:
                self.dispatch_due = time.monotonic() + 5
                self.publish('本次状态查询超时，等待重新核对')
                return False
            if not self.alive(generation) and not connection_lost(error):
                return False
            with suppress(Exception):
                self.switch(False)
            self.publish('自动讨伐已暂停：' + str(error).splitlines()[0][:160], player_assault_stopped=True)
            if connection_lost(error):
                raise
        return False
