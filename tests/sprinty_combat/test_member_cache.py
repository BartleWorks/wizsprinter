"""The round's combatants: read once, and read again once the game has rebuilt them.

The game can rebuild the combatant windows during a planning phase. A member read before
that no longer reads a participant, and every read of it raises MemoryInvalidated, which
failed the whole round when the round's cached read held it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from wizwalker import MemoryInvalidated
from wizwalker.combat import CombatHandler
from wizwalker.extensions.wizsprinter import SprintyCombat, sprinty_combat

from .fakes import Member


class Combatant(Member):
    """A member whose window the game can rebuild: once `gone`, it reads as wizwalker's does."""

    def __init__(self, name: str, *, me: bool = False, **kwargs):
        super().__init__(name, **kwargs)
        self.me = me
        self.gone = False

    async def get_participant(self):
        if self.gone:
            raise MemoryInvalidated("This combat member is no longer valid; you most likely need to reget members")
        return self.participant

    async def is_client(self) -> bool:
        await self.get_participant()
        return self.me


def gone(name: str, **kwargs) -> Combatant:
    member = Combatant(name, **kwargs)
    member.gone = True
    return member


@pytest.fixture(autouse=True)
def quick_settle(monkeypatch):
    monkeypatch.setattr(sprinty_combat, "COMBATANTS_SETTLE_INTERVAL", 0.01)


def combat_reading(monkeypatch, *reads) -> SprintyCombat:
    """A SprintyCombat whose combatant windows read as each of `reads` in turn, then the last.

    `combat.reads` counts the reads of the windows.
    """
    combat = SprintyCombat(SimpleNamespace(), SimpleNamespace(cast_time=0))
    combat.reads = 0
    pending = list(reads)

    async def get_members(self):
        combat.reads += 1
        return list(pending.pop(0) if len(pending) > 1 else pending[0])

    monkeypatch.setattr(CombatHandler, "get_members", get_members)
    return combat


async def in_round(combat: SprintyCombat, body):
    """Run `body` as the round handle_round plays."""
    combat._play_round = body
    await combat.handle_round()


async def test_a_round_reads_the_combatants_once(monkeypatch):
    sinek = Combatant("Sinek", boss=True)
    combat = combat_reading(monkeypatch, [Combatant("P1"), sinek])

    async def body():
        assert await combat.get_boss_or_none() is sinek
        assert await combat.get_boss_or_none() is sinek

    await in_round(combat, body)

    assert combat.reads == 1


async def test_a_combatant_rebuilt_after_the_read_is_read_again(monkeypatch):
    old, new = Combatant("Sinek", boss=True), Combatant("Sinek", boss=True)
    combat = combat_reading(monkeypatch, [Combatant("P1"), old], [Combatant("P1"), new])

    async def body():
        assert await combat.get_boss_or_none() is old
        old.gone = True
        assert await combat.get_boss_or_none() is new

    await in_round(combat, body)


async def test_a_read_made_mid_rebuild_waits_for_a_whole_one(monkeypatch):
    sinek = Combatant("Sinek", boss=True)
    combat = combat_reading(monkeypatch, [Combatant("P1"), gone("Sinek", boss=True)], [Combatant("P1"), sinek])

    async def body():
        assert await combat.get_boss_or_none() is sinek
        assert await combat.get_boss_or_none() is sinek

    await in_round(combat, body)

    assert combat.reads == 2


async def test_a_cached_client_member_rebuilt_since_is_found_again(monkeypatch):
    old, new = Combatant("P1", me=True), Combatant("P1", me=True)
    combat = combat_reading(monkeypatch, [old, Combatant("Sinek")], [new, Combatant("Sinek")])

    async def body():
        assert await combat.get_client_member() is old
        old.gone = True
        assert await combat.get_client_member() is new

    await in_round(combat, body)


async def test_combatants_that_never_read_whole_cost_a_round_one_wait(monkeypatch):
    monkeypatch.setattr(sprinty_combat, "COMBATANTS_SETTLE_TIMEOUT", 0.05)
    stuck = [Combatant("P1"), gone("Sinek")]
    combat = combat_reading(monkeypatch, stuck)
    after_the_wait = []

    async def body():
        assert await combat.get_members() == stuck
        after_the_wait.append(combat.reads)
        assert await combat.get_members() == stuck
        assert await combat.get_members() == stuck
        after_the_wait.append(combat.reads)

    await in_round(combat, body)

    waited, later = after_the_wait
    assert waited > 1  # the first read waited for a whole one
    assert later == waited + 2  # then one read a lookup, and never served from the cache


async def test_each_round_waits_for_its_combatants_again(monkeypatch):
    monkeypatch.setattr(sprinty_combat, "COMBATANTS_SETTLE_TIMEOUT", 0.05)
    combat = combat_reading(monkeypatch, [Combatant("P1"), gone("Sinek")])

    async def body():
        await combat.get_members()

    await in_round(combat, body)
    first_round = combat.reads
    await in_round(combat, body)

    assert first_round > 1
    assert combat.reads - first_round > 1


async def test_outside_a_round_the_combatants_are_read_as_they_are(monkeypatch):
    stuck = [Combatant("P1"), gone("Sinek")]
    combat = combat_reading(monkeypatch, stuck)

    assert await combat.get_members() == stuck
    assert await combat.get_members() == stuck
    assert combat.reads == 2
