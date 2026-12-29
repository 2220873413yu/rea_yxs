"""Verify actual JCE departure/quick-combat attribution and revocable hunting transport gates."""
import unittest
from unittest.mock import Mock, patch

from connection import Connection
from monster import HuntReplan
from game_log import GameResponseLog, HuntRejected, HuntQueryRejected, HuntQueryReplies
from test_collection_receipts import request,response


def hunt_request(hero=303,target=2792):
    """Change only the ordinary collection aim to the verified ordinary monster aim3."""
    return request(hero,target).replace(bytes.fromhex('190c0b100131'),bytes.fromhex('190c0b100331'))


def hunt_response(hero=303,target=2792,ret=0):
    """Build a normal accepted army packet, or a definite refusal without an army payload."""
    return response(hero,target,ret).replace(bytes.fromhex('500161'),bytes.fromhex('500361'))


def skip_request(army=123,target=2792):
    """Encode the verified target, army, aim3 and native quick-combat flag tags."""
    return bytes([1])+target.to_bytes(2,'big')+bytes([0x10,army,0x20,3,0x40,1])


def skip_response(army=123,target=2792,won=True,ret=0):
    """Encode the native completed/won tags7/8, keeping unrelated reward/user payloads out."""
    if ret:return bytes([1])+ret.to_bytes(2,'big')
    return bytes([0x0c,0x11])+target.to_bytes(2,'big')+bytes([0x20,army,0x30,3,0x70,1,0x80,int(won)])


class MonsterReceiptTests(unittest.TestCase):
    """Accept only one matching request/reply; foreign traffic and ambiguity never permit a retry."""

    def log(self, protocol, sent, received):
        """Exercise production binary parsing over a fake two-record log stream."""
        log=GameResponseLog.__new__(GameResponseLog)
        log.drain=Mock(return_value=[{'tag':f's_{protocol}_1','body':sent},{'tag':f'r_{protocol}_2','body':received}])
        return log

    def test_hunt_matches_hero_target_and_ordinary_aim(self):
        """A successful hunt receipt binds exactly the requested hero and target to its new army."""
        self.assertEqual(self.log(11010,hunt_request(),hunt_response()).wait_hunt(303,2792)['army_id'],123)
        for sent,received in ((request(),hunt_response()),(hunt_request(),response()),
                              (hunt_request(hero=305),hunt_response()),(hunt_request(),hunt_response(target=2793))):
            with self.subTest(sent=sent,received=received),self.assertRaises(RuntimeError):
                self.log(11010,sent,received).wait_hunt(303,2792)
        with self.assertRaises(HuntRejected) as caught:
            self.log(11010,hunt_request(),hunt_response(ret=6109)).wait_hunt(303,2792)
        self.assertEqual(caught.exception.ret,6109)

    def test_hunt_query_refusal_is_read_from_wire_when_native_notification_is_missing(self):
        """Return the exact -1 reason before the timeout and release the read observer."""
        sent = b'\x01' + (2792).to_bytes(2, 'big') + b'\x10\x03'
        refused = b'\x00\xff\x11' + (2792).to_bytes(2, 'big') + b'\x20\x03'
        c = Connection()
        c.response_log = Mock()
        c.response_log.drain.side_effect = [[], self.log(11012, sent, refused).drain()]
        status = dict(target_id=2792, detail_seq=1, available_seq=1, ready=False,
                      detail_ret=-999, available_ret=-999)
        c.hunt_call = Mock(return_value=status)
        with patch('connection.time.monotonic', side_effect=[0, 0, .3, .3]):
            with self.assertRaises(HuntQueryRejected) as caught:
                c.query_monster(2792)
        self.assertEqual((caught.exception.target_id, caught.exception.query, caught.exception.ret), (2792, 'heroes', -1))
        self.assertEqual([call.args[0] for call in c.hunt_call.call_args_list],
                         ['hunt_status', 'hunt_query', 'hunt_status', 'hunt_cancel_query'])

    def test_territory_prompt_during_hero_query(self):
        """Reproduce a successful detail and a missing hero notification with a matching 6011 reply."""
        c = Connection()
        sent = bytes.fromhex('010ae81003')
        refused = bytes.fromhex('01177b110ae82003')
        c.response_log = Mock()
        c.response_log.drain.side_effect = [[], self.log(11012, sent, refused).drain(), []]
        c.refresh_heroes = Mock()
        pending = dict(target_id=2792, detail_seq=1, available_seq=0, ready=False, detail_ret=0, available_ret=-999)
        ready = dict(pending, ready=True, detail_seq=2, available_seq=1, available_ret=0)
        metrics = {'target': {'fresh': True}, 'own_state_fresh': True}
        c.hunt_call = Mock(side_effect=[pending, 'sent', pending, 'cancelled', pending, 'prepared', ready, metrics, 'cancelled'])
        action = Mock()
        candidate = dict(target_id=2792, x=146, y=71)
        with patch('hunt_prompt.capture_frame', return_value=b'before'), patch('hunt_prompt.new_prompt', return_value={'stock':1047}), \
                patch('connection.time.monotonic', side_effect=[0,0,.3,.3,1,1]):
            result = c.query_monster(2792, candidate=candidate, generation=5, order_action=action)
        action.assert_called_once_with({'stock':1047}, 6011)
        self.assertTrue(result['target']['march_order_confirmed'])
        self.assertEqual([call.args[0] for call in c.hunt_call.call_args_list].count('hunt_query'), 1)

    def test_hunt_query_wire_ignores_unowned_and_ambiguous_refusals(self):
        """Unowned, duplicate, or wrong-aim activity cannot become a rejected target."""
        sent = b'\x01' + (2792).to_bytes(2, 'big') + b'\x10\x03'
        refused = b'\x00\xff\x11' + (2792).to_bytes(2, 'big') + b'\x20\x03'
        request_record, reply_record = self.log(11012, sent, refused).drain()
        for records in ([reply_record], [request_record, request_record, reply_record],
                        [request_record, {**reply_record, 'body': refused[:-1] + b'\x01'}],
                        [request_record, {**reply_record, 'body': refused[:3] + (2793).to_bytes(2, 'big') + refused[-2:]}]):
            with self.subTest(records=records):
                HuntQueryReplies(2792).check(records)

    def test_hunt_query_without_a_matching_reply_still_times_out(self):
        """Keep the old timeout when neither the native observer nor the wire log confirms a rejection."""
        c = Connection()
        c.hunt_call = Mock(return_value={'target_id': 2792, 'detail_seq': 1, 'available_seq': 1})
        c.response_log = Mock()
        c.response_log.drain.side_effect = [[], []]
        with self.assertRaises(TimeoutError):
            c.query_monster(2792, timeout=0)
        self.assertEqual([call.args[0] for call in c.hunt_call.call_args_list],
                         ['hunt_status', 'hunt_query', 'hunt_cancel_query'])

    def test_skip_attributes_completion_and_defeat_without_claiming_victory(self):
        """Completed server defeat remains defeat, and another army/target cannot satisfy our skip."""
        for won in (True,False):
            r=self.log(11006,skip_request(),skip_response(won=won)).wait_hunt_skip(123,2792)
            self.assertEqual(r['won'],won)
        for sent,received in ((skip_request(army=124),skip_response()),(skip_request(),skip_response(target=2793)),
                              (skip_request(),skip_response(army=124))):
            with self.subTest(sent=sent,received=received),self.assertRaises(RuntimeError):
                self.log(11006,sent,received).wait_hunt_skip(123,2792)

    def test_uncertainty_never_resubmits(self):
        """Neither departure nor skip has an automatic spending retry path after a missing response."""
        log=GameResponseLog.__new__(GameResponseLog);log.drain=Mock()
        with self.assertRaises(TimeoutError):log.wait_hunt(303,2792,timeout=0)
        with self.assertRaises(TimeoutError):log.wait_hunt_skip(123,2792,timeout=0)
        log.drain.assert_not_called()

    def test_order_confirmation_only_once_after_rejection(self):
        """Require a new prompt, an enabled callback and a second matching receipt without resending."""
        target = dict(target_id=2792, detail_seq=1, available_seq=1, x=146, y=71)
        formation = dict(hero_id=303, soldier_id=411, followers=2)
        for enabled, prompt, accepted in [(False, None, False), (True, None, False),
                                           (True, {'stock': 7}, False), (True, {'stock': 7}, True)]:
            with self.subTest(enabled=enabled, prompt=prompt, accepted=accepted):
                connection = Connection()
                connection.response_log = Mock()
                connection.response_log.drain.return_value = []
                connection.hunt_call = Mock(return_value='hunt_departure_submitted')
                connection.refresh_heroes = Mock()
                second = {'army_id': 123} if accepted else HuntRejected(6011)
                connection.response_log.wait_hunt.side_effect = [HuntRejected(6011), second]
                action = Mock()
                with patch('hunt_prompt.capture_frame', return_value=b'before') as capture, \
                        patch('hunt_prompt.new_prompt', return_value=prompt):
                    args = (target, formation, 20, 1, action if enabled else None)
                    if accepted:
                        receipt, _ = connection.dispatch_hunt(*args)
                        self.assertTrue(receipt['march_order_confirmed'])
                    else:
                        with self.assertRaises(HuntRejected):
                            connection.dispatch_hunt(*args)
                    self.assertEqual(capture.call_count, int(enabled))
                    self.assertEqual(action.call_count, int(enabled and bool(prompt)))
                    calls = [call.args[0] for call in connection.hunt_call.call_args_list]
                    self.assertEqual(calls.count('hunt_dispatch'), 1)

    def test_slow_capture_precedes_hero_refresh_on_stale_query(self):
        """The baseline stays per attempt and precedes the fresh roster on an opt-in recheck."""
        c = Connection()
        events = []
        c.refresh_heroes = Mock(side_effect=lambda: events.append('refresh'))
        reports = iter([{'own_state_fresh': False}, {'own_state_fresh': True, 'target': {'fresh': True}}])
        c._query_monster_once = Mock(side_effect=lambda *_: events.append('query') or next(reports))
        with patch('hunt_prompt.capture_frame', side_effect=lambda: events.append('capture') or b'frame'):
            result = c.query_monster(2792, order_action=Mock())
        self.assertEqual(events, ['capture', 'query', 'capture', 'refresh', 'query'])
        self.assertIn('query_capture_ms', result['target'])

    def test_final_age_diagnostic_and_confirmed_order_are_not_interchangeable(self):
        """Only an unconfirmed unsent plan permits retry. A confirmed order never permits a second tap."""
        c = Connection()
        c.response_log = Mock()
        c.hunt_call = Mock(return_value='hunt_replan:own_age:3150:3100')
        target = dict(target_id=2792, detail_seq=1, available_seq=1, x=101, y=191)
        formation = dict(hero_id=303, soldier_id=411, followers=2)
        with self.assertRaises(HuntReplan) as caught:
            c.dispatch_hunt(target, formation, 20, 8)
        self.assertEqual(caught.exception.reason, 'own_expired')
        self.assertEqual(caught.exception.timings['hero_age_ms'], 3150)
        c.hunt_call.return_value = 'hunt_replan:target_age:-2:-1'
        with self.assertRaises(HuntReplan) as caught:
            c.dispatch_hunt(target, formation, 20, 8)
        self.assertEqual(caught.exception.reason, 'clock_rollback')
        target['march_order_confirmed'] = True
        action = Mock()
        with self.assertRaisesRegex(RuntimeError, '疾行令确认后') as caught:
            c.dispatch_hunt(target, formation, 20, 8, action)
        self.assertNotIsInstance(caught.exception, HuntReplan)
        action.assert_not_called()
        c.response_log.wait_hunt.assert_not_called()

    def test_explicit_native_unsent_status_never_waits_for_a_receipt(self):
        """The connection distinguishes native no-send returns from ambiguous transport failures."""
        c=Connection();c.response_log=Mock();c.hunt_call=Mock(return_value='hunt_replan:hero')
        target=dict(target_id=2792,detail_seq=1,available_seq=1,x=101,y=191)
        formation=dict(hero_id=303,soldier_id=411,followers=2)
        with self.assertRaises(HuntReplan):c.dispatch_hunt(target,formation,20,8)
        c.hunt_call.assert_called_once();c.response_log.wait_hunt.assert_not_called()
        c.hunt_call.side_effect=TimeoutError('RPC result unknown')
        with self.assertRaises(TimeoutError):c.dispatch_hunt(target,formation,20,8)

    def test_transport_spending_categories_are_separate_from_collection(self):
        """Departures and skips both carry hunting generation; reads cannot smuggle Lua or string parameters."""
        c=Connection();c.script=Mock();c.script.exports_sync.query.return_value='sent'
        for op in ('hunt_dispatch','hunt_skip'):
            c.hunt_call(op,(1,303),generation=8,hero_id=303)
            self.assertEqual(c.script.exports_sync.query.call_args.args[1:],('hunt',303,8))
        with self.assertRaises(ValueError):c.hunt_call('hunt_query',('1);evil()',))
        with self.assertRaises(ValueError):c.hunt_call('unknown')

    def test_expired_preflight_refreshes_once_without_changing_the_spending_gate(self):
        """Only known pre-send guards permit one fresh read and another guarded local attempt."""
        for operation, guard, result in (
                ('hunt_schedule', 'Fresh own-army response required', '{}'),
                ('hunt_skip', 'Fresh busy hero required', 'hunt_skip_submitted')):
            with self.subTest(operation=operation):
                c=Connection();c.script=Mock();c.refresh_heroes=Mock()
                c.script.exports_sync.query.side_effect=[RuntimeError('rea-auto-infantry:401: '+guard),result]
                c.hunt_call(operation,(1,303,10),generation=8,hero_id=303)
                c.refresh_heroes.assert_called_once_with()
                calls=c.script.exports_sync.query.call_args_list
                self.assertEqual(len(calls),2)
                self.assertEqual(calls[0],calls[1])

    def test_failed_refresh_or_second_stale_guard_stops_without_unbounded_retry(self):
        """Persistent staleness and refresh failures terminate the original event-triggered check."""
        c=Connection();c.script=Mock();c.refresh_heroes=Mock()
        c.script.exports_sync.query.side_effect=RuntimeError('Fresh busy hero required')
        with self.assertRaises(RuntimeError):c.hunt_call('hunt_skip',(1,303,10),8,303)
        self.assertEqual(c.script.exports_sync.query.call_count,2)
        c.refresh_heroes.assert_called_once_with()
        c.script.exports_sync.query.reset_mock()
        c.refresh_heroes.side_effect=TimeoutError('refresh timed out')
        with self.assertRaises(TimeoutError):c.hunt_call('hunt_skip',(1,303,10),8,303)
        self.assertEqual(c.script.exports_sync.query.call_count,1)

    def test_uncertain_transport_and_other_guards_never_trigger_a_second_attempt(self):
        """A timeout, already-submitted skip or wrong army must never be treated as pre-send staleness."""
        for operation, error in (
                ('hunt_skip',TimeoutError('RPC timed out')),
                ('hunt_skip',RuntimeError('Quick combat was already submitted; do not retry')),
                ('hunt_skip',RuntimeError('Hunt army is not waiting at its target')),
                ('hunt_dispatch',RuntimeError('Fresh busy hero required'))):
            with self.subTest(operation=operation,error=str(error)):
                c=Connection();c.script=Mock();c.refresh_heroes=Mock()
                c.script.exports_sync.query.side_effect=error
                with self.assertRaises(type(error)):c.hunt_call(operation,(1,303,10),8,303)
                c.script.exports_sync.query.assert_called_once()
                c.refresh_heroes.assert_not_called()

    def test_target_check_refreshes_expired_own_state_but_not_real_busy_heroes(self):
        """New monster replies cannot turn expired own-state eligibility into an indefinite busy wait."""
        ready={'own_state_fresh':True,'target':{'fresh':True},'formations':[]}
        stale={**ready,'own_state_fresh':False}
        c=Connection();c.refresh_heroes=Mock()
        c._query_monster_once=Mock(side_effect=[stale,ready])
        self.assertIs(c.query_monster(2792),ready)
        c.refresh_heroes.assert_called_once_with()
        self.assertEqual(c._query_monster_once.call_count,2)
        c.refresh_heroes.reset_mock()
        c._query_monster_once=Mock(return_value=ready)
        self.assertIs(c.query_monster(2792),ready)
        c._query_monster_once.assert_called_once_with(2792,6)
        c.refresh_heroes.assert_not_called()

    def test_target_check_has_a_bounded_freshness_recheck_without_spending(self):
        """Slow target/hero reads get at most two query rounds, with no dispatch or timed polling fallback."""
        for own_fresh in (False,True):
            with self.subTest(own_fresh=own_fresh):
                c=Connection();c.refresh_heroes=Mock();c.hunt_call=Mock()
                c._query_monster_once=Mock(return_value={
                    'own_state_fresh':own_fresh,'target':{'fresh':False},'formations':[]})
                with self.assertRaisesRegex(RuntimeError,'持续过期'):c.query_monster(2792)
                self.assertEqual(c._query_monster_once.call_count,2)
                self.assertEqual(c.refresh_heroes.call_count,0 if own_fresh else 1)
                c.hunt_call.assert_not_called()


if __name__=='__main__':unittest.main()
