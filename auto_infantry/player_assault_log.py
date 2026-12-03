"""Witness native city settlement reports without exposing other game traffic."""
from game_log import GameResponseLog, tags
from game_protocol import JceReader


class PlayerAssaultLog(GameResponseLog):
    """Keep the result push even if it arrives in the same read as the departure reply."""

    def __init__(self, adb):
        super().__init__(adb)
        self.settlements = {}

    def drain(self):
        """Index only aim-6 results, preserving the normal send/reply cursor for receipt matching."""
        rows = super().drain()
        for row in rows:
            if not row['tag'].startswith('r_11080_'):
                continue
            data = tags(JceReader(row['body']).fields())
            army = data.get(11)
            if data.get(3) == 6 and type(army) is int and army > 0:
                # The native TSLGPushArmy2ArmyResult schema defaults an omitted bWin to true.
                ret, win = data.get(10, 0), data.get(0, 1)
                self.settlements[army] = {'ret': ret, 'won': bool(win)} if win in (0, 1) else {'ret': -1}
        while len(self.settlements) > 32:
            self.settlements.pop(next(iter(self.settlements)))
        return rows
