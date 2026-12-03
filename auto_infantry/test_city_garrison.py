"""Offline coverage of own-slot replacement, acknowledgement and native chooser guards."""
from pathlib import Path
from threading import Event, RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import json

from lupa.lua51 import LuaRuntime

from city_garrison_service import CityGarrisonService


class CityGarrisonTests(unittest.TestCase):
    def setUp(self):
        self.connection = Mock()
        self.owner = SimpleNamespace(guard=RLock(), closing=Event(), connection=self.connection, publish=Mock())
        self.service = CityGarrisonService(self.owner)
        self.state = {'known': False, 'fresh': False, 'occupied': False, 'incoming': False, 'attack': 0,
                      'missing': False, 'seq': 0, 'city': 90, 'until_ms': 0, 'now_ms': 123000}
        self.connection.city_garrison_call.side_effect = self.game
        self.connection.set_city_garrison_enabled.return_value = 9
        self.connection.prepare_city_garrison.return_value = {'hero_id': 31, 'city': 90}
        self.log = Mock()
        self.log.wait_hunt.return_value = {'hero_id': 31, 'army_id': 81, 'target_id': 90}
        capture = patch('city_garrison_service.GameResponseLog', return_value=self.log)
        capture.start()
        self.addCleanup(capture.stop)
        self.now = 100
        clock = patch('city_garrison_service.time.monotonic', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def game(self, operation, *_args):
        """Return an explicit native observation for each read or scheduled garrison."""
        return dict(self.state) if operation == 'status' else {'sent': True}

    def tick(self, elapsed=1):
        """Advance the serial worker without a real game connection."""
        self.now += elapsed
        return self.service.tick(self.connection)

    def test_defaults_off(self):
        self.assertFalse(self.tick())
        self.connection.city_garrison_call.assert_not_called()

    def test_killed_guard_is_replaced_once_after_confirmed_empty_slot(self):
        self.service.switch(True)
        self.assertTrue(self.tick())
        self.state.update(known=True, fresh=True, seq=1, occupied=True, hero_id=21, army_id=71, power=900)
        self.assertFalse(self.tick())
        self.connection.prepare_city_garrison.assert_not_called()
        self.state.update(attack=1, missing=True, fresh=False)
        self.assertTrue(self.tick())
        self.connection.prepare_city_garrison.assert_not_called()
        self.state.update(seq=2, fresh=True, occupied=False, missing=False)
        self.assertTrue(self.tick())
        self.log.wait_hunt.assert_called_once_with(31, 90, expected_aim=7)
        self.assertTrue(self.tick())
        self.state.update(seq=3, fresh=True, occupied=True, hero_id=31, army_id=81, power=1200, name='守将甲')
        self.assertFalse(self.tick())
        self.assertIsNone(self.service.pending)
        sent = [call for call in self.connection.city_garrison_call.call_args_list if call.args[0] == 'depart']
        self.assertEqual([call.args for call in sent], [('depart', 31, 9)])
        self.owner.publish.assert_called_with(city_garrison_status='本方守军：守将甲 · 战力 1,200',
                                              action='city_garrison_confirmed', army_id=81)

    def test_no_eligible_hero_leaves_slot_empty(self):
        self.service.switch(True)
        self.connection.prepare_city_garrison.return_value = {'hero_id': 0, 'city': 90}
        self.state.update(known=True, fresh=True, seq=1)
        self.assertFalse(self.tick())
        self.log.wait_hunt.assert_not_called()

    def test_ambiguous_departure_stops_without_resend(self):
        self.service.switch(True)
        self.state.update(known=True, fresh=True, seq=1)
        self.log.wait_hunt.side_effect = TimeoutError('回执未确认')
        self.assertFalse(self.tick())
        self.assertFalse(self.tick())
        self.log.wait_hunt.assert_called_once()
        self.assertTrue(self.service.uncertain)


class NativeGarrisonTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime()
        self.lua.execute("""
local function list(rows)
 return setmetatable(rows,{__index={get_Count=function(s)return #s end,
  get_Item=function(s,i)return s[i+1] end,Add=table.insert}})
end
local own,ally={1},{2}
local now=10000
local response, offers
local main={_myActionState={0,list({})},getMyArmyInfoByHeroGroupId=function()return nil end,
 GetMapTimeNow=function()return now end,getMaxSoldierForFight=function()return 8 end}
local building={getTSLGGetDefenceInfoRsp=function()return response end,getTSLGGetBarrackRsp=function()
 return {0,[4]={get_Item=function()return {[3]={8}}end}}
end}
local scene={notifyUpdateData=function() forward=(forward or 0)+1 end}
-- Native map keys expose an enumerator. They do not implement the list's indexed methods.
function CSLEach(enumer) return enumer[1],enumer[2],enumer[3] end
function guards(hasOwn,empty)
 local entries={{21,[3]={ally},[10]=10000,[11]=100000,[15]={33}}}
 if hasOwn then entries[2]={80,[3]={own},[10]=12000,[11]=100000,[15]={31}} end
 local keys=empty and {} or (hasOwn and {1,2} or {1})
 response={0,{[3]={[2]={get_Keys=function()
  return {GetEnumerator=function()return {ipairs(keys)}end}
 end,
  get_Item=function(_,key)return entries[key]end}}}}
end
local function candidate(id,power,star,n) return {{{0,star,id}},list({{411,n}}),0,power} end
offers=list({candidate(31,100,4,6),candidate(32,500,4,6),candidate(33,900,2,6),
             candidate(34,1000,4,6),candidate(35,700,4,6)})
local states={[34]={remaining=3000},[32]={busy=true}}
REA_AUTO_INFANTRY={encode_flat_state=function(out)return out end,read_hero_state=function(id)
 local s=states[id] or {}
 return {name='测试',found=true,fresh=true,army_known=true,busy=s.busy,hero_state=0,remaining_ms=s.remaining or 0}
end}
local T_TSoldierInfo=function()return {}end
package.loaded.SLGChosenSoldier={__instanceDict={
 initialize=function(s)s._soldierInfo=CSLNew(T_TSoldierInfo)end,
 setPosition=function(s,left)s._soldierInfo[3]=left and 5 or 1 end}}
package.loaded.SLGChooseHeroItem={__instanceDict={getActionState=function()return 0 end}}
function CSLNew(schema)return schema()end
local controller={sendTSLGGetAvailHeroListReq=function(id,aim,army,flag)
 assert(id==90 and aim==7 and army==0 and flag==0)
 scene:notifyUpdateData(1060,{0,id,6,offers})
 scene:notifyUpdateData(1060,{0,id,7,offers,nil,0,[11]=0})
end}
REA_CITY_REPAIR={garrison_anchor=function()return 90,'51',0 end,garrison_probe=function()return true end}
CSLTypes={SLGMainModel=main,SLGBuildingsModel=building,MainModel={getMyTUserID=function()return own end},
 ModelManager={sharedInstance=function()return {getModel=function(_,v)return v end}end},
 SceneNotifier={getInstance=function()return scene end},CommonFunc={isSameUserID=function(a,b)return a==b end},
 GlobalVariable={getHeroStarLimiteForGarrison=function()return 3 end},SLGMainController=controller,
 CSLList=function()return list({})end,
 SLGChooseHeroLogicDefenceMainCity=function()return {startTrip=function(self,skip)
  assert(skip==false and self._scene:getContent()[3]==7)
  local rows=self._scene:getSoldierInfoList()
  assert(rows[1][2]==3 and rows[2][2]==3)
  sentHero=self._scene:getSelectedHero()[1][1][3]
 end}end}
""")
        self.lua.execute(Path(__file__).with_name('city_garrison_runtime.lua').read_text(encoding='utf-8'))
        self.g = self.lua.globals()
        self.api = self.g.REA_CITY_GARRISON

    def test_ally_alone_is_vacant_and_chooser_selects_strongest_eligible(self):
        self.g.guards(False)
        self.assertFalse(self.api.status()['occupied'])
        self.assertTrue(json.loads(self.api.prepare())['sent'])
        self.assertEqual(self.api.prepared()['hero_id'], 35)
        self.assertEqual(self.g.forward, 1)
        self.assertTrue(json.loads(self.api.depart(35))['sent'])
        self.assertEqual(self.g.sentHero, 35)
        self.assertFalse(json.loads(self.api.depart(35))['sent'])

    def test_manual_guard_arriving_after_preflight_blocks_submission(self):
        self.g.guards(False)
        self.api.prepare()
        self.g.guards(True)
        self.assertTrue(self.api.status()['occupied'])
        self.assertFalse(json.loads(self.api.depart(35))['sent'])
        self.assertIsNone(self.g.sentHero)

    def test_native_empty_dictionary_is_a_confirmed_empty_slot(self):
        self.g.guards(False, True)
        status = self.api.status()
        self.assertTrue(status['known'])
        self.assertTrue(status['fresh'])
        self.assertFalse(status['occupied'])
