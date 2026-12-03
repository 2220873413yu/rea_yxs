"""Offline coverage for the continuous player assault workflow."""
from pathlib import Path
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from lupa.lua51 import LuaError, LuaRuntime

from game_log import GameResponseLog
from player_assault_log import PlayerAssaultLog
from player_assault_service import PlayerAssaultService, choose_assault_hero, parse_assault_coordinate


def hero(hero_id, power, remaining=0, busy=False):
    """Produce a hero whose army and cooldown data have already been verified."""
    return {'hero_id': hero_id, 'power': power, 'remaining_ms': remaining, 'busy': busy,
            'found': True, 'fresh': True, 'army_known': True, 'hero_state': 0,
            'name': f'武将{hero_id}', 'items': 10}


class PlayerAssaultTests(unittest.TestCase):
    def setUp(self):
        self.connection = Mock()
        self.connection.player_assault_wake = Event()
        self.owner = SimpleNamespace(guard=RLock(), closing=Event(), publish=Mock(), connection=self.connection)
        self.connection.set_player_assault_enabled.side_effect = [17, 18, 19, 20]
        self.heroes = [hero(10, 200), hero(11, 300), hero(12, 150), hero(13, 100)]
        self.connection.refresh_heroes.return_value = {'fresh': True, 'heroes': self.heroes}
        self.connection.hero_call.return_value = self.connection.refresh_heroes.return_value
        self.connection.prepare_player_assault.return_value = [10, 11, 12, 13]
        self.limit, self.manual, self.target_state = 4, 0, 'present'
        self.target = {'city_id': 73, 'x': 15, 'y': 20, 'name': '测试主城'}
        self.army = {'present': True, 'state': 2, 'can_skip': True, 'ends_ms': 100000, 'now_ms': 2000}
        self.armies = {}
        self.released = set()
        self.sent = []
        self.connection.player_assault_call.side_effect = self.game
        self.log = Mock(settlements={})
        self.log.wait_hunt.side_effect = self.accept_departure
        self.log.wait_hunt_skip.return_value = {'won': False}
        log_patch = patch('player_assault_service.PlayerAssaultLog', return_value=self.log)
        log_patch.start()
        self.addCleanup(log_patch.stop)
        self.now = 0
        clock_patch = patch('player_assault_service.time.monotonic', side_effect=lambda: self.now)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)
        self.service = PlayerAssaultService(self.owner)

    def accept_departure(self, hero_id, target, expected_aim):
        """Assign unique army IDs while deliberately leaving the roster cache unchanged."""
        self.assertEqual((target, expected_aim), (73, 6))
        army = 49 + len(self.armies)
        self.armies[army] = dict(self.army)
        return {'army_id': army, 'hero_id': hero_id, 'target_id': target}

    def game(self, operation, args=(), generation=None):
        """Track the server's used slots independently from the helper's hero roster."""
        if operation == 'capacity':
            used = self.manual + len(self.armies.keys() - self.released)
            return {'target': self.target_state, 'used': used, 'limit': self.limit, 'free': used < self.limit,
                    'reason': 'full'}
        if operation == 'watch':
            return self.armies[args[0]]
        if operation == 'finish':
            army = args[0]
            released = not self.armies[army]['present']
            if released:
                self.released.add(army)
            return {'released': released}
        if operation in ('depart', 'skip'):
            self.sent.append((operation, args, generation))
        return {'pick': self.target, 'pick_coordinate': self.target,
                'depart': {'sent': True, 'followers': 6}, 'skip': {'sent': True}}.get(operation, {})

    def tick(self, count=1):
        """Advance the clock and the worker deterministically."""
        for _ in range(count):
            self.now += 1
            self.service.tick(self.connection)

    def start(self):
        """Select a city and arm the feature without starting a round."""
        self.service.request_pick()
        self.tick()
        self.service.switch(True)

    def test_hero_order_skips_cooldown_busy_and_reserved(self):
        roster = {'fresh': True, 'heroes': [hero(8, 500, busy=True), hero(7, 350, 300000),
                                           hero(9, 300), hero(6, 150)]}
        self.assertEqual(choose_assault_hero(roster)['hero_id'], 9)
        self.assertEqual(choose_assault_hero(roster, reserved={9})['hero_id'], 6)

    def test_manual_coordinate_confirmation_only_resolves_target(self):
        self.service.request_pick('（15，20）')
        self.tick()
        self.connection.player_assault_call.assert_called_once_with('pick_coordinate', (15, 20))
        self.connection.set_player_assault_enabled.assert_not_called()
        self.assertEqual(self.service.target, self.target)
        self.assertFalse(self.service.enabled)
        self.assertEqual(self.sent, [])

    def test_unavailable_entered_coordinate_clears_previous_target(self):
        self.service.request_pick()
        self.tick()
        self.connection.player_assault_call.side_effect = None
        self.connection.player_assault_call.return_value = {'error': '该坐标当前没有视野'}
        self.service.request_pick('15,20')
        self.tick()
        self.owner.publish.assert_called_with(player_assault_status='未选定目标：该坐标当前没有视野',
                                              player_assault_target=None)
        with self.assertRaisesRegex(RuntimeError, '先确认讨伐目标'):
            self.service.switch(True)
        self.connection.set_player_assault_enabled.assert_not_called()

    def test_coordinate_input_accepts_one_pair(self):
        for value in ('182,120', '(182, 120)', '（182，120）', '182 120'):
            self.assertEqual(parse_assault_coordinate(value), (182, 120))
        for value in ('', 'Spring', '-1,120', '10001,120', '182,120\n182,120', '182,120,4'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, '一组有效的地图坐标'):
                parse_assault_coordinate(value)

    def test_fills_available_slots_while_first_team_is_marching(self):
        self.start()
        self.tick(5)
        self.assertEqual(self.sent, [('depart', (11,), 17), ('depart', (10,), 17),
                                     ('depart', (12,), 17), ('depart', (13,), 17)])
        self.assertEqual(len(self.service.active), 4)

    def test_waits_for_enabled_garrison_before_dispatch(self):
        garrison = Mock(priority=True)
        garrison.tick.return_value = True
        self.owner.city_garrison = garrison
        self.start()
        self.tick()
        self.assertEqual(self.sent, [])
        self.connection.refresh_heroes.assert_not_called()
        garrison.tick.return_value = garrison.priority = False
        self.tick()
        self.assertEqual(self.sent, [('depart', (11,), 17)])

    def test_respects_manual_teams_and_two_or_three_combat_slots(self):
        self.manual, self.limit = 2, 2
        self.start()
        self.tick()
        self.connection.refresh_heroes.assert_not_called()
        self.assertEqual(self.sent, [])
        self.limit = 3
        self.tick(2)
        self.assertEqual(self.sent, [('depart', (11,), 17)])

    def test_confirms_return_and_refills_with_next_ready_hero_without_outcome(self):
        self.limit = 2
        self.start()
        self.tick(3)
        self.connection.refresh_heroes.reset_mock()
        self.heroes[1]['remaining_ms'] = 300000
        self.armies[49]['present'] = False
        self.tick(2)
        self.connection.refresh_heroes.assert_called_once_with()
        self.assertEqual(self.sent, [('depart', (11,), 17), ('depart', (10,), 17), ('depart', (12,), 17)])
        self.assertNotIn(49, self.service.active)
        self.assertTrue(self.service.enabled)

    def test_confirmed_return_wakes_poll_and_reuses_roster(self):
        self.limit = 2
        self.start()
        self.tick(2)
        self.connection.refresh_heroes.reset_mock()
        self.heroes[1]['remaining_ms'] = 300000
        self.armies[49].update(present=False, confirmed_return=True)
        self.service.active[49]['recheck_at'] = self.now + 3
        self.service.due = self.now + .7
        self.service.dispatch_due = self.now + 8
        self.connection.player_assault_wake.set()
        self.service.tick(self.connection)
        self.assertEqual(self.sent[-1], ('depart', (12,), 17))
        self.connection.refresh_heroes.assert_not_called()
        self.connection.refresh_hero.assert_not_called()

    def test_two_confirmed_returns_fill_two_slots_with_one_refresh_if_hero_cache_is_stale(self):
        self.limit = 2
        self.start()
        self.tick(2)
        self.connection.refresh_heroes.reset_mock()
        self.connection.hero_call.return_value = {'fresh': False, 'heroes': []}
        for army in self.armies.values():
            army.update(present=False, confirmed_return=True)
        self.heroes[0]['remaining_ms'] = self.heroes[1]['remaining_ms'] = 300000
        self.connection.player_assault_wake.set()
        self.service.tick(self.connection)
        self.assertEqual(self.sent[-2:], [('depart', (12,), 17), ('depart', (13,), 17)])
        self.connection.refresh_heroes.assert_called_once_with()

    def test_return_wake_does_not_shorten_worker_wait(self):
        self.start()
        self.tick()
        wake = Mock()
        wake.wait.side_effect = [True, False]
        self.connection.player_assault_wake = wake

        def run_assault_only(connection):
            self.assertIs(connection, self.connection)
            self.now += .25

        with patch.object(self.service, 'tick', side_effect=run_assault_only) as assault_tick:
            self.service.wait(self.connection, .5)
        assault_tick.assert_called_once_with(self.connection)
        self.assertEqual([call.args[0] for call in wake.wait.call_args_list], [.5, .25])

    def test_uses_highest_power_hero_allowed_at_this_city(self):
        self.connection.prepare_player_assault.return_value = [10]
        self.start()
        self.tick()
        self.assertEqual(self.sent, [('depart', (10,), 17)])

    def test_skips_each_arrived_team_once_and_keeps_receipts_separate(self):
        self.limit = 2
        self.start()
        self.tick(2)
        self.armies[49]['state'] = self.armies[50]['state'] = 3
        self.log.settlements[50] = {'ret': 0, 'won': True}
        self.tick(3)
        self.assertEqual(self.sent, [('depart', (11,), 17), ('depart', (10,), 17), ('skip', (49,), 17)])
        self.log.wait_hunt_skip.assert_called_once_with(49, 73, expected_aim=6)
        self.assertFalse(self.service.active[49]['won'])
        self.assertTrue(self.service.active[50]['won'])

    def test_waits_when_target_is_hidden_and_stops_when_original_target_is_gone(self):
        self.start()
        self.tick()
        self.target_state = 'unknown'
        self.tick(3)
        self.assertTrue(self.service.enabled)
        self.assertEqual(len(self.sent), 1)
        self.target_state = 'gone'
        self.tick(2)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.service.enabled)
        self.assertIsNone(self.service.target)

    def test_resumes_after_temporary_map_transition_without_resending_first_team(self):
        self.start()
        self.tick()
        failure = RuntimeError('rea-auto-infantry:1: Account session changed; reconnect the helper (map_not_loaded)')
        self.connection.player_assault_call.side_effect = failure
        self.now += 1
        self.assertTrue(self.service.tick(self.connection))
        self.connection.player_assault_call.side_effect = self.game
        self.tick()
        self.assertEqual(self.sent, [('depart', (11,), 17), ('depart', (10,), 17)])

    def test_stop_revokes_work_and_preserves_active_teams(self):
        self.start()
        self.tick()
        self.service.switch(False)
        self.connection.set_player_assault_enabled.assert_called_with(False)
        self.armies[49]['state'] = 3
        self.tick(2)
        self.assertEqual(self.sent, [('depart', (11,), 17)])
        self.assertIn(49, self.service.active)

    def test_departure_timeout_does_not_repeat(self):
        self.start()
        self.log.wait_hunt.side_effect = TimeoutError('出征回执未确认')
        self.tick(2)
        self.assertEqual(self.sent, [('depart', (11,), 17)])
        self.assertFalse(self.service.enabled)
        self.assertTrue(self.service.uncertain)


class TargetIdentityTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime()
        self.lua.execute("""
local identity = {__eq = function(a,b)
 return a[1]==b[1] and a[2]==b[2] and a[3]==b[3] and a[4]==b[4]
end}
local own = setmetatable({20,'own',1,2},identity)
local scene = {notifyUpdateData=function() end}
local map = {
 getCellX=function() return 182 end,
 getCellY=function() return 120 end,
 GetMapInfo=function() return {[10]=250,[11]=250} end,
 getMainCity=function(_,x,y) return x==182 and y==120 and city or nil end,
 mInViewDataChunkCacheManager={getChunkData=function() return loaded end},
}
loaded=true
visible=true
enemy=true
cooldown=0
local main = {
 isEnemyLeague=function() return enemy end,
 getAttackCDEndTime=function() return cooldown end,
 getSignedMapTypeID=function() return 1 end,
 _myActionState={0,{get_Count=function() return 0 end}},
 getMaxCombateArmyCount=function() return 2 end,
 checkMaxCombateArmyCount=function() return false end,
 isAttackAimType=function(aim) return aim==6 end,
 notifyStateChange=function() forwarded=(forwarded or 0)+1 end,
}
function armyAtTarget(state)
 main._myActionState[2]={
  get_Count=function() return 1 end,
  get_Item=function() return {49,[4]=state,[5]=6,[6]=73} end,
 }
end
function setCity(id,x,y,uin,open,platform,mobile)
 city={{{x,y},id},nil,{setmetatable({uin,open,platform,mobile},identity),'Test',[5]=0}}
end
REA_HELPER_SESSION_VALID=function() return true end
REA_AUTO_INFANTRY={encode_flat_state=function(v) return v end}
CSLTypes={
 SLGMainModel=main,SLGMapObjectModel=map,SLGWarFogModel={isCellVisible=function()return visible end},
 MainModel={getMyTUserID=function()return own end},SLGBuildingsModel={},
 ModelManager={sharedInstance=function()return {getModel=function(_,v)return v end}end},
 SceneNotifier={getInstance=function()return scene end},
 CommonFunc={isSameUserID=function(a,b)return a==b end},
 RefreshTimer={getServerNatureTimeNow=function()return 0 end},
 SLGMapUtils={logicToDisplay=function(p)return {p[1],250-p[2]} end,
  createKey=function(x,y)return x*1000+y end},YXSUtils={GBK2UTF8=function(v)return v end},
}
setCity(73,182,120,30,'target',1,2)
""")
        source = Path(__file__).with_name('player_assault_runtime.lua').read_text(encoding='utf-8')
        self.lua.execute(source)
        self.api = self.lua.globals().REA_PLAYER_ASSAULT

    def test_same_target_survives_native_city_refresh(self):
        self.assertEqual(self.api.pick()['city_id'], 73)
        self.assertTrue(self.api.capacity()['free'])
        self.lua.globals().setCity(73, 182, 120, 30, 'target', 1, 2)
        self.assertTrue(self.api.capacity()['free'])

    def test_entered_display_coordinate_matches_map_pick_and_locks_original_player(self):
        by_map = self.api.pick()
        by_coordinate = self.api.pick_coordinate(182, 130)
        self.assertEqual(dict(by_coordinate), dict(by_map))
        self.assertEqual((by_coordinate['name'], by_coordinate['x'], by_coordinate['y']), ('Test', 182, 130))
        self.lua.globals().setCity(73, 182, 120, 31, 'another', 1, 2)
        self.assertEqual(self.api.capacity()['target'], 'gone')

    def test_manual_coordinate_explains_invalid_targets(self):
        self.assertIn('超出', self.api.pick_coordinate(182, 0)['error'])
        self.assertIn('没有玩家主城', self.api.pick_coordinate(181, 130)['error'])
        self.lua.globals().visible = False
        self.assertIn('没有视野', self.api.pick_coordinate(182, 130)['error'])
        self.lua.globals().visible = True
        self.lua.globals().enemy = False
        self.assertIn('不可讨伐', self.api.pick_coordinate(182, 130)['error'])
        self.lua.globals().setCity(73, 182, 120, 20, 'own', 1, 2)
        self.assertIn('自己的', self.api.pick_coordinate(182, 130)['error'])

    def test_changed_city_or_player_is_rejected(self):
        self.api.pick()
        for changed in ((74, 182, 120, 30, 'target', 1, 2), (73, 183, 120, 30, 'target', 1, 2),
                        (73, 182, 120, 31, 'target', 1, 2), (73, 182, 120, 30, 'other', 1, 2),
                        (73, 182, 120, 30, 'target', 3, 2), (73, 182, 120, 30, 'target', 1, 3)):
            with self.subTest(changed=changed):
                self.lua.globals().setCity(*changed)
                self.assertEqual(self.api.capacity()['target'], 'gone')

    def test_uncached_cell_does_not_prove_the_target_left(self):
        self.api.pick()
        self.lua.execute('city=nil; loaded=false')
        self.assertEqual(self.api.capacity()['target'], 'unknown')
        self.lua.execute('loaded=true')
        self.assertEqual(self.api.capacity()['target'], 'gone')

    def test_own_city_cannot_be_selected(self):
        self.lua.globals().setCity(73, 182, 120, 20, 'own', 1, 2)
        with self.assertRaisesRegex(LuaError, '请选择视野里另一位玩家的主城'):
            self.api.pick()

    def test_native_city_rules_allow_marching_team_and_wait_during_battle_or_cooldown(self):
        self.api.pick()
        self.lua.globals().armyAtTarget(2)
        self.assertTrue(self.api.capacity()['free'])
        self.assertEqual(self.api.capacity()['used'], 1)
        self.lua.globals().armyAtTarget(3)
        self.assertEqual(self.api.capacity()['reason'], 'battle')
        self.lua.globals().armyAtTarget(9)
        self.lua.globals().cooldown = 60
        self.assertEqual(self.api.capacity()['reason'], 'cooldown')
        self.assertEqual(self.api.depart(11), '{"sent":false}')

    def test_native_counts_acknowledged_teams_before_the_game_cache_catches_up(self):
        self.lua.execute("""
local function list(rows)
 return setmetatable(rows,{__index={get_Count=function(s)return #s end,
  get_Item=function(s,i)return s[i+1] end,Add=table.insert}})
end
local main=CSLTypes.SLGMainModel
function publishArmy(status,id,...)
 main._myActionState={status,list({...})}
 main:notifyStateChange(id)
end
function nativeArmy(id,hero) return {id,[4]=9,[5]=6,[6]=73,[15]={hero}} end
function main:getMyArmyInfoByHeroGroupId(hero)
 local rows=self._myActionState[2]
 for i=0,rows:get_Count()-1 do
  local army=rows:get_Item(i)
  if army[15][1]==hero then return army end
 end
end
function main:isSLGMonthCardEnabled()return false end
local function candidate(id,kind,n) return {{{0,0,id}},list({{kind,n}})} end
local offered=list({candidate(11,411,6),candidate(10,412,7),candidate(12,411,1)})
CSLTypes.SLGMainModel.GetMapTimeNow=function()return 2000 end
CSLTypes.SLGMainModel.getMaxSoldierForFight=function()return 10 end
CSLTypes.SLGBuildingsModel.getTSLGGetBarrackRsp=function()
 return {0,[4]={get_Item=function()return {[3]={10}}end}}
end
CSLTypes.SLGMainController={sendTSLGGetAvailHeroListReq=function(id,aim)
 CSLTypes.SceneNotifier.getInstance():notifyUpdateData(1060,{0,id,aim,offered,{182,120},0,[11]=0})
end}
package.loaded.SLGChooseHeroItem={__instanceDict={getActionState=function()return 0 end}}
local T_TSoldierInfo=function()return {} end
package.loaded.SLGChosenSoldier={__instanceDict={
 initialize=function(s)s._soldierInfo=CSLNew(T_TSoldierInfo)end,
 setPosition=function(s,left)s._soldierInfo[3]=left and 5 or 1 end}}
CSLTypes.CSLList=function()return list({})end
function CSLNew(schema)return schema()end
departures={}
CSLTypes.SLGChooseHeroLogicAttackMainCity=function()return {startTrip=function(self)
 table.insert(departures,self._scene:getSelectedHero()[1][1][3])
 assert(self._scene:getSoldierInfoList():get_Count()==2)
end}end
REA_AUTO_INFANTRY.read_hero_state=function()
 return {found=true,fresh=true,army_known=true,busy=false,hero_state=0,remaining_ms=0}
end
""")
        self.api.pick()
        self.api.query()
        self.assertEqual(self.api.query_status(), '{"ready":true,"heroes":[11,10]}')
        self.assertTrue(self.api.depart(11)['sent'])
        self.api.bind(11, 49)
        self.assertEqual(self.api.capacity()['used'], 1)
        self.api.query()
        self.assertEqual(self.api.query_status(), '{"ready":true,"heroes":[10]}')
        self.assertTrue(self.api.depart(10)['sent'])
        self.api.bind(10, 50)
        self.assertFalse(self.api.capacity()['free'])
        self.assertEqual(list(self.lua.globals().departures.values()), [11, 10])
        self.lua.execute('publishArmy(0,-9988,nativeArmy(50,10))')
        self.assertEqual(self.lua.globals().REA_PLAYER_ASSAULT_RETURN_SEQ, 0)
        self.assertFalse(self.api.watch(49)['confirmed_return'])
        self.lua.execute('publishArmy(0,-9988,nativeArmy(49,11),nativeArmy(50,10))')
        self.lua.execute('publishArmy(1,-9988,nativeArmy(50,10))')
        self.assertFalse(self.api.watch(49)['confirmed_return'])
        self.lua.execute('publishArmy(0,-9988,nativeArmy(50,10))')
        self.assertTrue(self.api.watch(49)['confirmed_return'])
        self.assertEqual(self.lua.globals().REA_PLAYER_ASSAULT_RETURN_SEQ, 1)
        self.lua.execute('publishArmy(0,-9988,nativeArmy(50,10))')
        self.assertEqual(self.lua.globals().REA_PLAYER_ASSAULT_RETURN_SEQ, 1)
        self.lua.execute("REA_AUTO_INFANTRY.read_hero_state=function()error('归队快速确认无需额外英雄快照')end")
        self.assertEqual(self.api.finish(49), '{"released":true}')
        self.assertTrue(self.api.capacity()['free'])
        self.assertEqual(self.lua.globals().forwarded, 5)
        self.api.close()
        self.lua.execute('publishArmy(0,-9988)')
        self.assertIsNone(self.lua.globals().REA_PLAYER_ASSAULT_RETURN_SEQ)
        self.assertEqual(self.lua.globals().forwarded, 6)


class SettlementLogTests(unittest.TestCase):
    def test_captures_only_player_settlements_and_preserves_original_rows(self):
        log = PlayerAssaultLog.__new__(PlayerAssaultLog)
        log.settlements = {}
        rows = [
            {'tag': 'r_11080_abc', 'body': bytes((0x00, 1, 0x30, 3, 0xA0, 0, 0xB0, 40))},
            {'tag': 'r_11080_def', 'body': bytes((0x00, 0, 0x30, 6, 0xA0, 0, 0xB0, 49))},
            {'tag': 'r_11080_def', 'body': bytes((0x30, 6, 0xB0, 51))},
            {'tag': 'r_11010_ghi', 'body': b''},
        ]
        with patch.object(GameResponseLog, 'drain', return_value=rows):
            self.assertIs(log.drain(), rows)
        self.assertEqual(log.settlements, {49: {'ret': 0, 'won': False}, 51: {'ret': 0, 'won': True}})


if __name__ == '__main__':
    unittest.main()
