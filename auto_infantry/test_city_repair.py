"""Synthetic proof of repair ownership, phase ordering and spending cancellation."""
import json
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lupa.lua51 import LuaRuntime

from city_repair_service import CityRepairService


DEFENCE = dict(current=50, maximum=100, repairs=3, remaining=0, seconds=0, building=0)


class SimulatedBridge:
    """Drive the worker with deliberate replies and record each dispatch, without any game connection."""

    def __init__(self):
        self.sent = []
        self.generation = 0
        self.state = {'attack': 0, 'write_pending': False}

    def set_city_repair_enabled(self, enabled):
        """Change the generation every time the test flips either authorization switch."""
        self.generation += 1
        return self.generation

    def city_repair_call(self, call, generation=None):
        """Leave the exchange pending until the fixture explicitly supplies its response."""
        if call == 'status':
            return self.state.copy()
        self.sent.append(call)
        self.state = {'attack': self.state['attack'], 'write_pending': call in ('repair', 'speed')}
        return {'sent': True}


class CityRepairServiceTests(unittest.TestCase):
    """Verify no paid action is emitted for an existing repair, stale toggle or missing receipt."""

    def setUp(self):
        self.bridge = SimulatedBridge()
        self.events = []
        self.owner = SimpleNamespace(guard=threading.RLock(), closing=threading.Event(), connection=self.bridge,
                                     publish=lambda **event: self.events.append(event))
        self.repair = CityRepairService(self.owner)
        clock = patch('city_repair_service.time.monotonic', return_value=100)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def reply(self, ret=0, diamond=None, **city):
        """Set a single native receipt and move the mock clock past the local read cadence."""
        self.bridge.state.update(ret=ret, city={**DEFENCE, **city}, write_pending=False)
        if diamond is not None:
            self.bridge.state['diamond'] = diamond
        self.clock.return_value += .3
        self.repair.tick(self.bridge)

    def test_current_round_sends_once_and_only_reports_actual_spend(self):
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        self.reply()
        self.reply(remaining=50, seconds=90)
        self.reply(current=100, diamond=7)
        self.clock.return_value += 5
        self.repair.tick(self.bridge)
        self.assertEqual(self.bridge.sent, ['query', 'repair', 'speed'])
        self.assertTrue(any(event.get('diamond') == 7 for event in self.events))

    def test_existing_repair_and_manual_read_while_off_do_not_spend(self):
        self.repair.tick(self.bridge)
        self.repair.check()
        self.repair.tick(self.bridge)
        self.reply()
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        self.reply(remaining=50, seconds=2)
        self.assertEqual(self.bridge.sent, ['query', 'query'])

    def test_repair_defers_while_garrison_reads_the_same_city_roster(self):
        self.repair.switch(True)
        self.bridge.state['garrison_pending'] = True
        self.repair.tick(self.bridge)
        self.assertEqual(self.bridge.sent, [])
        self.assertTrue(self.repair.requested)
        self.bridge.state['garrison_pending'] = False
        self.repair.tick(self.bridge)
        self.assertEqual(self.bridge.sent, ['query'])

    def test_explicitly_unsent_repair_rechecks_without_disabling(self):
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        original = self.bridge.city_repair_call

        def invalidate_once(call, generation=None):
            if call == 'repair':
                self.bridge.city_repair_call = original
                return {'sent': False, 'reason': 'stale_defence'}
            return original(call, generation)

        self.bridge.city_repair_call = invalidate_once
        self.reply()
        self.assertTrue(self.repair.enabled)
        self.assertFalse(self.repair.blocked)
        self.assertEqual(self.bridge.sent, ['query'])
        self.clock.return_value += 1
        self.repair.tick(self.bridge)
        self.reply()
        self.assertEqual(self.bridge.sent, ['query', 'query', 'repair'])

    def test_explicitly_unsent_speed_does_not_replay_payment(self):
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        self.reply()
        original = self.bridge.city_repair_call

        def invalidate_speed(call, generation=None):
            if call == 'speed':
                return {'sent': False, 'reason': 'stale_defence'}
            return original(call, generation)

        self.bridge.city_repair_call = invalidate_speed
        self.reply(remaining=50, seconds=90)
        self.assertTrue(self.repair.enabled)
        self.assertFalse(self.repair.blocked)
        self.clock.return_value += 1
        self.repair.tick(self.bridge)
        self.reply(remaining=50, seconds=89)
        self.assertEqual(self.bridge.sent, ['query', 'repair', 'query'])

    def test_stop_then_start_cannot_accelerate_old_reply(self):
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        self.reply()
        self.repair.switch(False)
        self.repair.switch(True)
        self.reply(remaining=50, seconds=90)
        self.clock.return_value += .3
        self.repair.tick(self.bridge)
        self.reply(remaining=50, seconds=87)
        self.assertEqual(self.bridge.sent, ['query', 'repair', 'query'])

    def test_insufficient_diamonds_and_unknown_result_never_resend(self):
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        self.reply()
        self.reply(remaining=50, seconds=90)
        self.reply(ret=403)
        self.assertIn('元宝不足，普通修复继续', [v.get('city_repair_status') for v in self.events])
        self.repair.check()
        self.repair.tick(self.bridge)
        self.reply()
        self.clock.return_value += 9
        self.repair.tick(self.bridge)
        self.repair.tick(self.bridge)
        self.reply(remaining=30, seconds=80)
        self.assertFalse(self.repair.enabled)
        self.assertEqual(self.bridge.sent, ['query', 'repair', 'speed', 'query', 'repair', 'reset', 'query'])

    def test_push_is_a_read_trigger_and_a_late_success_cannot_spend(self):
        self.repair.switch(True)
        self.repair.tick(self.bridge)
        self.reply(current=100)
        self.bridge.state['attack'] += 1
        self.clock.return_value += 2
        self.repair.tick(self.bridge)
        self.reply()
        self.clock.return_value += 9
        self.reply(remaining=40, seconds=90)
        self.assertEqual(self.bridge.sent, ['query', 'query', 'repair'])
        self.assertFalse(self.repair.enabled)


NATIVE_FIXTURE = '''
local handlers={}
for _,id in ipairs({11016,11081,11082,11096}) do
 local list={}
 function list:get_Count() return #self end
 function list:get_Item(i) return self[i+1] end
 function list:Contains(f) for _,x in ipairs(self) do if x==f then return true end end return false end
 function list:Remove(f) for i,x in ipairs(self) do if x==f then table.remove(self,i);return end end end
 handlers[id]=list
end
function CSLNewfunc(obj, f) return function(...) return f(obj, ...) end end
local function replaceHandler(id,fn)
 local list=handlers[id]
 for i=#list,1,-1 do list[i]=nil end
 list[1]=fn
end
local valid, clock=true, 10000
function REA_HELPER_SESSION_VALID() return valid end
function advance(ms) clock=clock+ms end
function change_session() valid=false end
local world={getSignedMapTypeID=function() return 1 end,getCurrentMapId=function() return 500 end}
local map={getMyMainCityId=function() return 123 end,
 getMyMainCityDetailInfo=function() return {[3]={[9]={[2]=123}}} end}
local transmissions={}
local fixtureRepairItems=0
local msg={sendData=function(id,req) transmissions[#transmissions+1]={id,req} end}
package.loaded.MsgManager=msg
package.loaded.MsgDecoder={decodePushMessage=function(msg) return msg.fixture end}
local controller={
 sendTSLGGetDefenceInfoReq=function() msg.sendData(11081,{123}) end,
 sendTSLGCityDefenceRepairReq=function(_,kind,entries)
  msg.sendData(11082,{123,kind,entries or {get_Count=function() return fixtureRepairItems end}})
 end,
 sendTSLGCityDefenceSpeedUpReq=function() msg.sendData(11096,{}) end}
CSLTypes={
 ModelManager={sharedInstance=function() return {getModel=function(_,id) return id end} end},
 SLGMainModel=world, SLGMapObjectModel=map, SLGBuildingsController={getInstance=function() return controller end},
 MsgManager=msg, ProtoController={recvSwitch={get=function(_,id) return handlers[id] end},
 addRecvCallback=function(id,f) table.insert(handlers[id],f) end,
 addRecvCallbackNew=replaceHandler,setRecvCallback=replaceHandler}}
world.GetMapTimeNow=function() return clock end
function frame(id, ret, defence, remaining, seconds, diamond, maximum)
 local rsp={ret, {{3,0}, {defence,maximum or 100,4,remaining,0,seconds}}, {0,0,diamond}}
 for _,fn in ipairs(handlers[id]) do fn(rsp) end
end
function manual(id) msg.sendData(id, {123,0}) end
function push(id) package.loaded.MsgDecoder.decodePushMessage({[2]=100021,fixture={id,'',0,clock}}) end
function view(id, defence, kind)
 local city={[1]={[2]=id},[10]=defence}
 local cities={get_Count=function() return 1 end,get_Item=function() return city end}
 for _,fn in ipairs(handlers[11016]) do fn({kind or 2,{[4]=cities}}) end
end
function sent() return #transmissions end
function normal_args() return transmissions[2][2][2]==0 and transmissions[2][2][3]:get_Count()==0 end
function set_repair_items(count) fixtureRepairItems=count end
function default_speed_args() return next(transmissions[3][2])==nil end
local nativeReplies=0
function rebuild(id,viaSet)
 local p=CSLTypes.ProtoController
 local replace=viaSet and p.setRecvCallback or p.addRecvCallbackNew
 replace(id,function() nativeReplies=nativeReplies+1 end)
end
function native_replies() return nativeReplies end
function handler_count(id) return #handlers[id] end
'''


class NativeCityRepairTests(unittest.TestCase):
    """Exercise the shipped Lua adapter itself against a synthetic client dispatcher."""

    def setUp(self):
        self.lua = LuaRuntime()
        self.lua.execute(NATIVE_FIXTURE)
        self.lua.execute(Path(__file__).with_name('city_repair_runtime.lua').read_text(encoding='utf-8'))
        self.g = self.lua.globals()
        self.api = self.g.REA_CITY_REPAIR

    def begin_repair(self):
        """Authorize one ordinary repair by first delivering a new successful castle query."""
        self.api.start('query')
        self.g.frame(11081, 0, 50, 0, 0, None)
        self.api.start('repair')

    def test_native_arguments_and_diamond_receipt(self):
        self.begin_repair()
        self.assertTrue(self.g.normal_args())
        self.g.frame(11082, 0, 50, 50, 90, None)
        self.api.start('speed')
        self.assertTrue(self.g.default_speed_args())
        self.g.frame(11096, 0, 100, 0, 0, 7)
        self.assertEqual(json.loads(self.api.status())['diamond'], 7)
        with self.assertRaises(Exception):
            self.api.start('speed')
        self.assertEqual(self.g.sent(), 3)

    def test_native_garrison_read_cannot_take_an_inflight_repair_query(self):
        self.assertTrue(self.api.garrison_probe())
        self.assertFalse(self.api.garrison_probe())
        self.assertTrue(json.loads(self.api.status())['garrison_pending'])
        self.g.frame(11081, 0, 50, 0, 0, None)
        self.assertFalse(json.loads(self.api.status())['garrison_pending'])
        self.api.start('query')
        self.assertFalse(self.api.garrison_probe())

    def test_native_listener_replacement_during_garrison_read_unblocks_repair(self):
        self.assertTrue(self.api.garrison_probe())
        self.g.rebuild(11081)
        self.g.rebuild(11081, True)
        self.assertEqual(self.g.handler_count(11081), 2)
        self.g.frame(11081, 0, 108, 0, 0, None, 200)
        self.assertEqual(self.g.native_replies(), 1)
        self.assertFalse(json.loads(self.api.status())['garrison_pending'])
        self.api.start('query')
        self.g.frame(11081, 0, 108, 0, 0, None, 200)
        self.assertTrue(json.loads(self.api.start('repair'))['sent'])
        self.assertEqual(self.g.sent(), 3)

    def test_rebuild_during_repair_preserves_receipt_without_replaying(self):
        self.begin_repair()
        self.g.rebuild(11082)
        self.g.frame(11082, 0, 50, 50, 90, None)
        self.assertEqual(json.loads(self.api.status())['city']['remaining'], 50)
        self.assertEqual(self.g.sent(), 2)
        self.api.close()
        self.assertEqual(self.g.handler_count(11082), 1)
        self.g.rebuild(11082)
        self.assertEqual(self.g.handler_count(11082), 1)

    def test_overlapping_manual_repair_invalidates_automation(self):
        self.begin_repair()
        self.g.manual(11082)
        self.g.frame(11082, 0, 50, 50, 90, None)
        self.assertEqual(json.loads(self.api.status())['error'], 'ambiguous')
        with self.assertRaises(Exception):
            self.api.start('speed')
        self.assertEqual(self.g.sent(), 3)

    def test_nonempty_native_repair_vector_never_approves_speed(self):
        self.g.set_repair_items(1)
        self.begin_repair()
        self.g.frame(11082, 0, 50, 50, 90, None)
        self.assertEqual(json.loads(self.api.status())['error'], 'ambiguous')
        with self.assertRaises(Exception):
            self.api.start('speed')
        self.assertEqual(self.g.sent(), 2)

    def test_passive_push_and_stale_authorization_do_not_send(self):
        self.g.push(42)
        self.g.push(41)
        self.g.push(41)
        self.assertEqual(json.loads(self.api.status())['attack'], 1)
        self.assertEqual(self.g.sent(), 0)
        self.begin_repair()
        self.g.frame(11082, 0, 50, 50, 1, None)
        self.g.advance(1100)
        with self.assertRaises(Exception):
            self.api.start('speed')
        self.g.change_session()
        with self.assertRaises(Exception):
            self.api.start('query')
        self.assertEqual(self.g.sent(), 2)

    def test_view_update_detects_a_new_drop_for_own_city_only(self):
        self.api.start('query')
        self.g.frame(11081, 0, 210, 0, 0, None, 210)
        self.g.view(456, 60)
        self.g.view(123, 135, 3)
        self.assertEqual(json.loads(self.api.status())['attack'], 0)
        self.g.view(123, 135)
        self.g.view(123, 135)
        self.assertEqual(json.loads(self.api.status())['attack'], 1)
        self.g.view(123, 125)
        self.assertEqual(json.loads(self.api.status())['attack'], 2)
        self.assertEqual(self.g.sent(), 1)

    def test_new_attack_allows_one_ordinary_repair_from_fresh_snapshot(self):
        self.api.start('query')
        self.g.frame(11081, 0, 50, 0, 0, None)
        self.g.push(41)
        self.g.view(123, 30)
        self.assertTrue(json.loads(self.api.start('repair'))['sent'])
        self.assertTrue(self.g.normal_args())
        with self.assertRaises(Exception):
            self.api.start('repair')
        self.assertEqual(self.g.sent(), 2)

    def test_expired_defence_requires_recheck_before_repair(self):
        self.api.start('query')
        self.g.frame(11081, 0, 50, 0, 0, None)
        self.g.advance(8100)
        self.assertEqual(json.loads(self.api.start('repair')), {'sent': False, 'reason': 'stale_defence'})
        self.assertEqual(self.g.sent(), 1)
        self.api.start('query')
        self.g.frame(11081, 0, 30, 0, 0, None)
        self.assertTrue(json.loads(self.api.start('repair'))['sent'])
        self.assertEqual(self.g.sent(), 3)

    def test_new_attack_after_repair_receipt_leaves_ordinary_repair_running(self):
        self.begin_repair()
        self.g.frame(11082, 0, 50, 50, 90, None)
        self.g.push(41)
        self.assertEqual(json.loads(self.api.start('speed')), {'sent': False, 'reason': 'stale_defence'})
        self.assertEqual(self.g.sent(), 2)


if __name__ == '__main__':
    unittest.main()
