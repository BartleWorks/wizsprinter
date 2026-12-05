"""A round a combatant was rebuilt under is played again, rather than ending the wizard's combat.

The game can rebuild a combatant's window between the round's check of it and the read that
follows, and that read raises MemoryInvalidated. It ended a Sinek Spawn fight in Monster
Chasm, where the same round read whole a moment later.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from lark import Lark
from wizwalker import MemoryInvalidated
from wizwalker.combat import CombatHandler
from wizwalker.extensions.wizsprinter import SprintyCombat, sprinty_combat
from wizwalker.extensions.wizsprinter.combat_backends.combat_config_parser import (
    TreeToConfig,
    get_sprinty_grammar,
)
from wizwalker.extensions.wizsprinter.combat_backends.config_backend import CombatConfigProvider
from wizwalker.memory import EffectTarget, SpellEffects
from wizwalker.memory.memory_objects.enums import DuelPhase

from .fakes import Card, Effect, Member, fake_combat

_ATTACK = [Effect(SpellEffects.damage, EffectTarget.enemy_single, 500)]
_ENCHANT = [Effect(SpellEffects.modify_card_outgoing_damage, EffectTarget.spell)]


class Rebuilt(Member):
    """A combatant whose first `stale` participant reads raise, as one the game rebuilt does."""

    def __init__(self, name: str, *, stale: int = 1, **kwargs):
        super().__init__(name, **kwargs)
        self.stale = stale
        self.raised = 0

    async def get_participant(self):
        if self.stale:
            self.stale -= 1
            self.raised += 1
            raise MemoryInvalidated("This combat member is no longer valid; you most likely need to reget members")
        return self.participant


def stale_round():
    return MemoryInvalidated("This combat member is no longer valid; you most likely need to reget members")


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(sprinty_combat, "ROUND_REPLAY_PAUSE", 0)
    monkeypatch.setattr(sprinty_combat, "COMBATANTS_SETTLE_TIMEOUT", 0.05)
    monkeypatch.setattr(sprinty_combat, "HAND_SETTLE_INTERVAL", 0.02)


@pytest.fixture(scope="module")
def move():
    """The first priority of a one-line DSL. One grammar per module: Lark costs ~77 ms to build."""
    parser = Lark(get_sprinty_grammar())

    def _parse(dsl: str):
        return TreeToConfig().transform(parser.parse(dsl)).infinite_rounds[0].priorities[0]

    return _parse


def fight(dsl: str, hand: list, sinek: Member, **kwargs):
    return fake_combat(hand, enemies=[sinek], provider=CombatConfigProvider.from_string(dsl, cast_time=0), **kwargs)


async def test_a_round_a_combatant_was_rebuilt_under_is_played_again():
    hand = []
    shark = Card("Storm Shark", _ATTACK, hand)
    sinek = Rebuilt("Sinek", boss=True)
    combat = fight('"Storm Shark" @ boss', hand, sinek)

    await combat.handle_round()

    assert sinek.raised == 1
    assert shark.casts == [sinek]


async def test_a_round_is_played_again_only_so_many_times():
    hand = []
    Card("Storm Shark", _ATTACK, hand)
    sinek = Rebuilt("Sinek", boss=True, stale=99)
    combat = fight('"Storm Shark" @ boss', hand, sinek)

    with pytest.raises(MemoryInvalidated):
        await combat.handle_round()

    assert sinek.raised == sprinty_combat.ROUND_REPLAYS + 1


async def test_a_round_that_has_spent_its_turn_is_not_played_again():
    combat = fake_combat([])
    plays = []

    async def play():
        plays.append(1)
        await combat.pass_button()
        raise stale_round()

    combat._play_round = play

    with pytest.raises(MemoryInvalidated):
        await combat.handle_round()

    assert len(plays) == 1


async def test_a_round_whose_planning_phase_ended_is_not_played_again():
    combat = fake_combat([])
    combat.cur_card_count = 21
    plays = []

    async def play():
        plays.append(1)
        combat.client.duel.phase = DuelPhase.execution
        raise stale_round()

    combat._play_round = play
    await combat.handle_round()

    assert len(plays) == 1
    # As a round with no cast: the next one's fizzle check sees no card left the hand.
    assert combat.had_first_round
    assert combat.prev_card_count == 21


async def test_a_replay_counts_the_first_round_offset_once():
    hand = []
    Card("Storm Shark", _ATTACK, hand)
    combat = fight('"Storm Shark" @ boss', hand, Rebuilt("Sinek", boss=True), round_number=3)

    await combat.handle_round()

    # Joined in round 3: two rounds were never played, counted once.
    assert combat.turn_adjust == -2


async def test_a_replay_counts_a_fizzle_once():
    hand = []
    Card("Storm Shark", _ATTACK, hand)
    combat = fight('"Storm Shark" @ boss', hand, Rebuilt("Sinek", boss=True), round_number=2)
    combat.had_first_round = True
    combat.prev_card_count = 21  # the hand and deck read as many as last round ended with

    await combat.handle_round()

    assert combat.turn_adjust == -1


async def test_a_replay_moves_a_numbered_line_offset_once():
    hand = []
    Card("Storm Shark", _ATTACK, hand)
    combat = fight('{2} "Storm Shark" @ boss', hand, Rebuilt("Sinek", boss=True), round_number=2)

    await combat.handle_round()

    assert combat.rel_round_offset == -1


async def test_what_the_round_did_before_the_rebuild_still_counts():
    combat = fake_combat([])
    plays = []

    async def play():
        plays.append(1)
        if len(plays) == 1:
            combat.turn_acted = True  # a fuse or a draw, which leaves the turn open
            raise stale_round()

    combat._play_round = play
    await combat.handle_round()

    assert len(plays) == 2
    assert combat.turn_acted


async def test_a_cast_at_a_combatant_spends_the_turn(move):
    hand = []
    Card("Storm Shark", _ATTACK, hand)
    combat = fake_combat(hand)

    await combat.try_execute_config(move('"Storm Shark"'))

    assert combat._turn_spent


async def test_a_fuse_does_not_spend_the_turn(move):
    hand = []
    Card("Sharpened Blade", _ENCHANT, hand)
    Card("Storm Shark", _ATTACK, hand)
    combat = fake_combat(hand)

    await combat.try_execute_config(move('sharp @ spell("Storm Shark")'))

    assert combat.turn_acted
    assert not combat._turn_spent


async def test_a_pass_spends_the_turn(monkeypatch):
    async def click(self):
        pass

    monkeypatch.setattr(CombatHandler, "pass_button", click)
    combat = SprintyCombat(SimpleNamespace(), SimpleNamespace(cast_time=0))

    await combat.pass_button()

    assert combat._turn_spent
