"""Serial collection planning and property refresh; recovery is delegated to the existing worker."""
from subprocess import TimeoutExpired
import threading
import time
from dataclasses import replace

from collection import CollectionOptions, CollectionRun, CollectionReplan, CollectionBalanceUnavailable, collection_queue_reason, candidate_targets, best_collector, quantity_allowed, collection_slot_available, active_resource_targets, RESOURCE_NAMES
from collection_wakeup import CollectionWakeup, ReadRetry
from collection_display import team_snapshot
from connection import read_collection_schedule, refresh_planning_roster
from game_log import CollectionRejected, ResourceMissing
from resource_preferences import remove_coordinate
from collection_balance import balanced_candidates, collection_resource_order
from hunt_reconnect import connection_lost, SessionUnsent, SessionAccepted


class CollectionService:
    """Own one optional collection run and expose at most one deduplicated recovery demand."""

    def __init__(self, owner):
        self.owner = owner
        self.enabled = False
        self.uncertain = False
        self.epoch = 0
        self.run = None
        self.due = 0
        self.queue_blocked = False
        self.preflight_replans = 0
        self.read_retry_pending = False
        self.attributes_requested = threading.Event()
        self.wakeup = CollectionWakeup()
        self.retry = ReadRetry()

    def switch(self, enabled, options=None):
        """Replace the run and cancel any delayed preflight check from the previous switch."""
        with self.owner.guard:
            prior_enabled = self.enabled
            if enabled:
                if not isinstance(options, CollectionOptions):
                    raise ValueError('采集设置无效')
                self.run = CollectionRun(options)
            else:
                self.run = None
            self.enabled = bool(enabled) and not self.owner.closing.is_set()
            self.epoch += 1
            self.due = 0
            self.queue_blocked = False
            self.preflight_replans = 0
            self.read_retry_pending = False
            self.wakeup = CollectionWakeup()
            self.retry.reset()
            if self.owner.connection is not None and (prior_enabled or self.enabled):
                self.owner.connection.set_collection_enabled(self.enabled)
            self.owner.sync_recovery_gate()

    @property
    def recovery_hero(self):
        """Expose a collection-only recovery authorization while that plan still has a free queue."""
        return self.run.recovery_hero if self.enabled and self.run and not self.queue_blocked else None

    def observe(self, roster):
        """Reconcile a shared recovery snapshot and immediately resume collection when the hero is ready."""
        if self.enabled and self.run:
            prior = self.run.recovery_hero
            self.run.observe(roster)
            if self.queue_blocked:
                self.run.needs_recovery = False
            if prior and not self.run.recovery_hero:
                self.due = 0

    def alive(self, run, epoch):
        """Check that an in-flight read still belongs to the user's current enabled collection run."""
        return self.enabled and self.run is run and self.epoch == epoch and not self.owner.closing.is_set()

    def request_check(self):
        """Let a manual check bypass the backoff without enabling a stopped run."""
        with self.owner.guard:
            if self.enabled:
                self.retry.reset()
                self.preflight_replans = 0
                self.wakeup.pending = True
                self.run.blocked.clear()
                self.run.continuing_discovery = False
                self.read_retry_pending = False

    def remove_missing_target(self, run, epoch, candidate, error):
        """Persist only a matched6001 deletion within this active run; stop if its approved list becomes empty."""
        with self.owner.guard:
            if not self.alive(run, epoch):
                return False
            if run.options.mode != 'list' or error.target_id != candidate['target_id']:
                raise error
            point = (candidate['x'], candidate['y'])
            if point not in run.options.coordinates:
                raise RuntimeError('不存在的资源点不属于当前清单，未删除')
            path = self.owner.resource_path
            saved = remove_coordinate(point, path) if path is not None else remove_coordinate(point)
            remaining = tuple(p for p in run.options.coordinates if p != point)
            self.owner.publish(resource_coordinates=saved, action='resource_removed', coordinate=point,
                               target_id=error.target_id, ret=error.ret,
                               collection_status=f'服务器确认资源田不存在，已删除并保存坐标（{point[0]},{point[1]}）')
            run.plan = None
            run.needs_recovery = False
            self.owner.sync_recovery_gate()
            if not remaining:
                self.switch(False)
                self.owner.publish(collect_enabled=False, collection_status='不存在的资源坐标已删除，清单已空，自动采集关闭')
                return False
            run.options = replace(run.options, coordinates=remaining)
            return True

    def schedule_status(self):
        """Explain the next server-deadline check, or explicitly wait for a push/manual recheck."""
        if self.due == float('inf'):
            return '无新的服务器阶段时间，等待状态推送或点击“立即检查”'
        seconds = max(0, int(self.due - time.monotonic()))
        return f'按服务器时间约{seconds // 60}分{seconds % 60}秒后检查'

    def handle_rejection(self, connection, run, epoch, target, error, started_at):
        """Record a confirmed refusal, refresh activity once, and wait for a new wakeup."""
        with self.owner.guard:
            if not self.alive(run, epoch):
                return
            run.plan = None
            run.needs_recovery = False
            # The same point requires an explicit recheck because the reason for refusal can be ambiguous.
            run.blocked[target['target_id']] = float('inf')
            self.owner.sync_recovery_gate()
        self.owner.publish(action='collection_rejected', stage='departure_receipt', ret=error.ret,
                           target_id=target['target_id'], request_sent=True, receipt_received=True,
                           wait_seconds=round(time.monotonic() - started_at, 2),
                           collection_status=f'服务器拒绝采集（{error.ret}），正在核对英雄和部队')
        try:
            roster = connection.refresh_heroes()
            queue = connection.collection_call('collect_status')
            schedule = read_collection_schedule(connection, 'after_departure_rejection', request_sent=True)
        except Exception as refresh_error:
            if connection_lost(refresh_error):
                raise
            with self.owner.guard:
                if self.alive(run, epoch):
                    self.owner.publish(action='collection_rejection_check_failed', stage='activity_read',
                                       reason=str(refresh_error).partition('\n')[0] or type(refresh_error).__name__,
                                       collection_status=f'服务器拒绝采集（{error.ret}），状态复核未完成；{self.schedule_status()}')
            return
        with self.owner.guard:
            if not self.alive(run, epoch):
                return
            observed_at = time.monotonic()
            self.due = self.wakeup.schedule(schedule, observed_at)
            self.queue_blocked = not queue['queue_free']
            self.owner.publish(hero_roster=roster, collection_queue=queue,
                               collection_teams=team_snapshot(schedule, roster, self.wakeup, observed_at),
                               collection_teams_epoch=epoch,
                               collection_status=f'服务器拒绝采集（{error.ret}），该点等待手动复查；{self.schedule_status()}')

    def refresh_attributes(self, connection):
        """Query three nearby level-two reference points without enabling recovery or dispatch."""
        self.attributes_requested.clear()
        roster = connection.refresh_heroes()
        self.owner.publish(hero_roster=roster)
        for kind in (3, 2, 1):
            if self.owner.closing.is_set():
                return
            rows = connection.collection_candidates(kind, 2, 100)
            if not rows:
                self.owner.publish(collection_attributes_missing=kind)
                continue
            target = min(rows, key=lambda row: (row['distance'], row['target_id']))
            # Refresh activity before each target so even a slow batch cannot make eligibility look idle.
            connection.refresh_heroes()
            metrics = connection.query_collection(target['target_id'])
            self.owner.publish(collection_metrics=metrics)
        self.owner.publish(collection_status='采集参考属性已刷新（未派出）')

    def discover_next_region(self, connection, run, epoch, generation, preferred_kind):
        """Locate one region of saved coordinates and defer selection while discovery is advancing."""
        self.owner.publish(collection_status=f'优先补{RESOURCE_NAMES[preferred_kind]}，正在加载清单内未确认区域…')
        located = connection.collection_list_candidates(
            run.options.coordinates, generation, lambda: not self.alive(run, epoch),
            known_rows=tuple(run.located.values()), skip_regions=run.scanned_regions, max_regions=1)
        with self.owner.guard:
            if not self.alive(run, epoch):
                return True
            saved = set(run.options.coordinates)
            rows = {(row['x'], row['y']): row for row in located['rows'] if (row['x'], row['y']) in saved}
            discovered = bool(rows.keys() - run.located.keys())
            run.located.update(rows)
            run.scanned_regions.update(map(tuple, located['regions_checked']))
            if not located['regions_loaded'] and not discovered:
                return False
            # Continue this scan only after progress so an empty frontier cannot loop.
            run.continuing_discovery = True
            self.due = 0
            self.owner.publish(action='collection_region_loaded', regions_loaded=located['regions_loaded'],
                               located_points=len(run.located),
                               collection_status='区域已确认，将按资源缺口重新核对可采点')
            return True

    def tick(self, connection):
        """Rebuild stale plans with a bounded delay, preserving the stop on uncertain departures."""
        with self.owner.guard:
            if not self.enabled or self.owner.closing.is_set():
                return
            run, epoch = self.run, self.epoch
            generation = connection.collect_generation
        started_at = None
        try:
            self.wakeup.poll(connection, time.monotonic())
            with self.owner.guard:
                now = time.monotonic()
                if not self.alive(run, epoch):
                    return
                # Coalesce pushes while waiting. Every retry starts with new hero and army responses.
                if self.retry.at is not None:
                    if not self.retry.consume(now):
                        return
                    self.wakeup.pending = True
                if not self.wakeup.begin(now, self.due):
                    return
                started_at = now
                rechecking_plan = self.preflight_replans > 0
                self.preflight_replans = 0
                retrying_read = self.read_retry_pending
                self.read_retry_pending = False
                if not run.continuing_discovery:
                    run.scanned_regions.clear()
                run.continuing_discovery = False
                self.due = self.wakeup.next_deadline
            roster = refresh_planning_roster(connection, CollectionReplan)
            self.owner.publish(hero_roster=roster)
            queue = connection.collection_call('collect_status')
            schedule = read_collection_schedule(connection, 'round_start')
            with self.owner.guard:
                if not self.alive(run, epoch):
                    return
                observed_at = time.monotonic()
                self.due = self.wakeup.schedule(schedule, observed_at)
                self.owner.publish(collection_queue=queue)
                self.owner.publish(collection_teams=team_snapshot(schedule, roster, self.wakeup, observed_at),
                                   collection_teams_epoch=epoch)
                self.queue_blocked = not queue['queue_free']
                self.observe(roster)
                if self.queue_blocked:
                    reason = collection_queue_reason(queue)
                    run.needs_recovery = False
                    self.owner.sync_recovery_gate()
                    self.owner.publish(collection_status=f"{reason}（上限 {queue['queue_limit']}）；{self.schedule_status()}")
                    return
                if run.recovery_hero:
                    self.owner.sync_recovery_gate()
                    self.owner.hero_due = 0
                    self.owner.publish(collection_status=f"等待共用恢复队列完成{run.plan['name']}的冷却")
                    return
            # A full queue needs only hero/army confirmation, not another barrack/resource batch.
            connection.prepare_collection()
            if run.options.mode == 'list':
                # Discovery survives the game's single-area cache; each departure still queries live detail.
                saved=set(run.options.coordinates)
                run.located={p:r for p,r in run.located.items() if p in saved}
                for row in connection.collection_candidates(0,0,0):
                    if (row['x'],row['y']) in saved:run.located[(row['x'],row['y'])]=row
                rows=list(run.located.values())
                self.owner.publish(collection_status=f'已定位清单资源{len(rows)}/{len(saved)}点，按资源缺口核对')
            else:
                rows = connection.collection_candidates(run.options.kind, run.options.level, run.options.radius)
            balance = None
            discover_unlocated = False
            held_kind = None
            if run.options.mode == 'list':
                planned = connection.collection_balance(lambda: not self.alive(run, epoch))
                if not self.alive(run, epoch):
                    return
                balance = planned['balance']
                roster = planned['roster'] or roster
                # Income queries can overlap a return or manual dispatch; reconcile before selecting a new target.
                schedule = read_collection_schedule(connection, 'after_resource_balance')
                queue = connection.collection_call('collect_status')
                with self.owner.guard:
                    if not self.alive(run, epoch):
                        return
                    observed_at = time.monotonic()
                    self.due = self.wakeup.schedule(schedule, observed_at)
                    self.queue_blocked = not queue['queue_free']
                    self.owner.publish(collection_balance=balance, hero_roster=roster, collection_queue=queue,
                        collection_teams=team_snapshot(schedule, roster, self.wakeup, observed_at),
                        collection_teams_epoch=epoch)
                    if self.queue_blocked or balance['unknown']:
                        run.plan = None
                        run.needs_recovery = False
                        self.owner.sync_recovery_gate()
                        reason = collection_queue_reason(queue) if self.queue_blocked else '已有采集队伍收益或类型未确认'
                        self.owner.publish(collection_status=reason + '；' + self.schedule_status())
                        return
            candidates = candidate_targets(rows, run.options, run.blocked, time.monotonic(),
                                           active_resource_targets(schedule))
            if balance is not None:
                priority, held_kind = collection_resource_order(balance)
                candidates = balanced_candidates(candidates, balance)
                discover_unlocated = bool(priority) and len(run.located) < len(run.options.coordinates)
            low_stock = 0
            no_eligible_hero = False
            for candidate in candidates:
                with self.owner.guard:
                    if not self.alive(run, epoch):
                        return
                # A richer cached point can only win after the saved list's unknown regions have been checked.
                if discover_unlocated and balance['effective'][candidate['kind']] > balance['effective'][priority[0]]:
                    discover_unlocated = False
                    if self.discover_next_region(connection, run, epoch, generation, priority[0]):
                        return
                try:
                    # Prepare the log cursor first, then refresh activity immediately before target reads.
                    metrics, roster = connection.query_collection_candidate(candidate['target_id'])
                    if not self.alive(run,epoch):return
                except ResourceMissing as error:
                    if not self.remove_missing_target(run, epoch, candidate, error):
                        return
                    continue
                target = metrics['target']
                self.owner.publish(collection_metrics=metrics)
                with self.owner.guard:
                    if not self.alive(run, epoch):
                        return
                    if (not target.get('fresh') or not target.get('rules_known') or
                            target['kind'] != candidate['kind'] or target['level'] != candidate['level'] or
                            target['target_id'] != candidate['target_id'] or target['x'] != candidate['x'] or
                            target['y'] != candidate['y']):
                        raise RuntimeError('采集目标数据或范围不符，未派出')
                    if not target['queue_free']:
                        reason = collection_queue_reason(target)
                        self.queue_blocked = True
                        run.needs_recovery = False
                        self.owner.sync_recovery_gate()
                        self.owner.publish(collection_status=reason + '；' + self.schedule_status())
                        return
                    if not collection_slot_available(target) or target['quantity'] <= 0:
                        run.blocked[candidate['target_id']] = time.monotonic() + 30
                        continue
                    if not quantity_allowed(target['level'], target['quantity']):
                        low_stock += 1
                        run.blocked[candidate['target_id']] = time.monotonic() + 30
                        continue
                    hero = best_collector(metrics, roster, use_hero_recovery=run.options.use_hero_recovery)
                    if hero is None:
                        no_eligible_hero = True
                        continue
                    state = next(row for row in roster['heroes'] if row['hero_id'] == hero['hero_id'])
                    run.reserve(target, hero, state)
                    self.owner.sync_recovery_gate()
                    if run.needs_recovery:
                        self.owner.hero_due = 0
                        self.owner.publish(collection_status=f"{hero['name']}采{RESOURCE_NAMES[target['kind']]}最快，交给共用队列恢复")
                        return
                    self.owner.publish(collection_status=f"正在派出{hero['name']}采{RESOURCE_NAMES[target['kind']]}（{target['x']},{target['y']}）")
                    target['scope_radius'] = 0 if run.options.mode == 'list' else run.options.radius
                    target['balance_guard'] = balance is not None
                    target['use_hero_recovery'] = run.options.use_hero_recovery
                self.uncertain = True
                dispatch_started_at = time.monotonic()
                try:
                    receipt, after = connection.dispatch_collection(metrics, hero['hero_id'], generation)
                except CollectionRejected as error:
                    self.uncertain = False
                    self.handle_rejection(connection, run, epoch, target, error, dispatch_started_at)
                    return
                except (CollectionReplan, SessionUnsent, SessionAccepted):
                    self.uncertain = False
                    raise
                self.uncertain = False
                self.owner.publish(action='collection_dispatch', receipt=receipt, resource_kind=target['kind'],
                                   hero_roster=after)
                with self.owner.guard:
                    if not self.alive(run, epoch):
                        return
                    run.plan = None
                    run.needs_recovery = False
                    self.owner.sync_recovery_gate()
                    self.due = 0
                    self.preflight_replans = 0
                    run.continuing_discovery = True
                self.owner.publish(collection_status=f"已确认{hero['name']}出征采集，继续监控队列")
                return
            with self.owner.guard:
                if self.alive(run, epoch):
                    run.plan = None
                    run.needs_recovery = False
                    self.owner.sync_recovery_gate()
            if run.options.mode == 'list':
                if discover_unlocated and self.discover_next_region(connection, run, epoch, generation, priority[0]):
                    return
                loaded = {(row['x'], row['y']) for row in rows} & set(run.options.coordinates)
                message = f'清单{len(run.options.coordinates)}点，本次已定位{len(loaded)}点'
                message += '；暂无可出征英雄' if no_eligible_hero else '；暂无合格可采点'
                if held_kind is not None:
                    message += f'；{RESOURCE_NAMES[held_kind]}预计存量至少为第二多的两倍，暂缓采集'
                if balance:
                    capped = [RESOURCE_NAMES[k] for k, count in balance['counts'].items()
                              if count >= balance['same_kind_limit']]
                    if capped:
                        message += '；' + '、'.join(capped) + f"已达同类{balance['same_kind_limit']}队上限"
                if low_stock:
                    message += f'，本次跳过{low_stock}个余量未达等级门槛的点'
            else:
                message = '暂无可出征英雄' if no_eligible_hero else '暂无符合条件的可采点'
            self.owner.publish(collection_status=message + '；' + self.schedule_status())
        except CollectionBalanceUnavailable as error:
            with self.owner.guard:
                if not self.alive(run, epoch):
                    return
                run.plan = None
                run.needs_recovery = False
                self.due = self.wakeup.next_deadline
                self.owner.sync_recovery_gate()
                # Balance already attempted its own refresh. Never reuse its incomplete snapshot.
                delay = self.retry.defer(time.monotonic())
                self.owner.publish(action='collection_balance_wait', stage=error.stage, reason=error.reason,
                                   request_sent=False, retry_seconds=delay,
                                   collection_status=f'{error}，本轮未派队，{delay} 秒后重新核对')
        except CollectionReplan as error:
            # Only a typed, definitely-unsent result reaches here; transport/receipt errors still stop below.
            with self.owner.guard:
                if not self.alive(run, epoch):
                    return
                run.plan = None
                run.needs_recovery = False
                self.owner.sync_recovery_gate()
                delay = 0
                if not rechecking_plan:
                    self.preflight_replans = 1
                    run.continuing_discovery = True
                    self.wakeup.pending = True
                    self.due = 0
                    message = str(error)+'；重新核对并选人一次'
                else:
                    self.wakeup.pending = False
                    delay = self.retry.defer(time.monotonic())
                    message = f'{error}，保持开启，{delay} 秒后重新核对'
            self.owner.publish(action='collection_preflight_wait',preflight_reason=error.reason,
                               request_sent=False, retry_seconds=delay,
                               elapsed_ms=round((time.monotonic()-started_at)*1000),
                               preflight_recheck=self.preflight_replans,collection_status=message)
        except Exception as error:
            with self.owner.guard:
                if not self.alive(run, epoch):
                    return
                if connection_lost(error):
                    raise
                if started_at is not None and not self.uncertain and isinstance(error, (TimeoutError, TimeoutExpired)):
                    run.plan = None
                    run.needs_recovery = False
                    self.owner.sync_recovery_gate()
                    if not retrying_read:
                        self.read_retry_pending = True
                        self.wakeup.pending = True
                    next_step = self.schedule_status() if retrying_read else '自动复核一次'
                    self.owner.publish(action='collection_query_timeout', stage='pre_dispatch_read',
                                       request_sent=False, reason=str(error).partition('\n')[0] or type(error).__name__,
                                       wait_seconds=round(time.monotonic() - started_at, 2),
                                       collection_status=f'采集出征前查询超时，尚未派队；{next_step}')
                    return
                self.switch(False)
            self.owner.publish(collect_enabled=False, error=str(error), collection_status='采集已停止：' + str(error))
        finally:
            # A normal round (including a full queue) ends the streak. Old runs cannot reset a new one.
            with self.owner.guard:
                if (started_at is not None and self.alive(run, epoch) and self.retry.at is None
                        and not self.preflight_replans):
                    self.retry.reset()
