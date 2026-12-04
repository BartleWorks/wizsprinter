"""Whether a hanging effect is beneficial or harmful: `SprintyCombat._effect_disposition`.

An effect's own `disposition` reads `both` on a blade as on a weakness, so going by it,
`harmful_charms` counted every charm. A strategy with
`?(ally(last).harmful_charms > 0) "Purge" @ ally(last)` cast Purge on its hitter every
round after a support bladed it, debuff or not. What an effect does to its holder decides
instead: a damage or heal over time by its type, a modifier by the sign of its param.
Every `Hanging` here reads `both`, as in game, unless a test says otherwise.
"""

from __future__ import annotations

import pytest
from lark import Lark
from wizwalker.extensions.wizsprinter.combat_backends.combat_config_parser import (
    TreeToConfig,
    get_sprinty_grammar,
)
from wizwalker.memory import SpellEffects
from wizwalker.memory.memory_objects.enums import HangingDisposition

from .fakes import Hanging, Member, fake_combat

BLADE = Hanging(1, effect_type=SpellEffects.modify_outgoing_damage, param=35)
WEAKNESS = Hanging(2, effect_type=SpellEffects.modify_outgoing_damage, param=-25)
SHIELD = Hanging(3, effect_type=SpellEffects.modify_incoming_damage, param=-50)
TRAP = Hanging(4, effect_type=SpellEffects.modify_incoming_damage, param=30)
HOT = Hanging(5, effect_type=SpellEffects.heal_over_time, param=100)
DOT = Hanging(6, effect_type=SpellEffects.damage_over_time, param=100)
# A school conversion: no sign to read, so its disposition decides.
CONVERSION = Hanging(7, effect_type=SpellEffects.modify_outgoing_damage_type)
FRENZY = [
    Hanging(8, effect_type=SpellEffects.modify_outgoing_damage, param=40),
    Hanging(8, effect_type=SpellEffects.modify_incoming_damage, param=30),
]
ATTENUATE = [Hanging(9, effect_type=SpellEffects.modify_incoming_damage, param=35)]

PURGE_LINE = '?(ally(last).harmful_charms > 0) "Purge" @ ally(last) | "Choke"'


@pytest.fixture(scope="module")
def condition():
    """The condition on the first priority of a one-line DSL. One grammar per module."""
    parser = Lark(get_sprinty_grammar())

    def _parse(dsl: str):
        return TreeToConfig().transform(parser.parse(dsl)).infinite_rounds[0].priorities[0].condition

    return _parse


def _team_with_a_hitter(*hanging, auras=()) -> list[Member]:
    return [Member("P1"), Member("P2"), Member("P3"), Member("P4", *hanging, auras=auras)]


async def _counts(attribute: str, *hanging, auras=()) -> float:
    """What `?(self.<attribute> ...)` reads on a member holding these effects."""
    member = Member("P1", *hanging, auras=auras)
    combat = fake_combat([], team=[member])
    category, disposition = combat._HANGING_ATTRS[attribute]
    return await combat._count_member_hanging(member, category, disposition)


# ---------------------------------------------------------------------------
# The Purge that waits on a debuff
# ---------------------------------------------------------------------------


async def test_a_bladed_hitter_has_no_harmful_charm_to_purge(condition):
    """Captain Nemo: P2 blades P4 in round 1, and P3's Purge waits on a debuff."""
    combat = fake_combat([], team=_team_with_a_hitter(BLADE), me=2)

    assert await combat.evaluate_condition(condition(PURGE_LINE)) is False


@pytest.mark.parametrize("hanging", [(WEAKNESS,), (BLADE, WEAKNESS)], ids=["weakness", "blade and weakness"])
async def test_a_weakness_on_the_hitter_is_purged_blade_or_not(condition, hanging):
    combat = fake_combat([], team=_team_with_a_hitter(*hanging), me=2)

    assert await combat.evaluate_condition(condition(PURGE_LINE)) is True


# ---------------------------------------------------------------------------
# Each category, by what the effect does
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "effect, beneficial, harmful",
    [
        (BLADE, "beneficial_charms", "harmful_charms"),
        (SHIELD, "beneficial_wards", "harmful_wards"),
        (HOT, "beneficial_over_time", "harmful_over_time"),
    ],
    ids=["blade", "shield", "heal over time"],
)
async def test_an_effect_that_helps_its_holder_is_beneficial(effect, beneficial, harmful):
    assert await _counts(beneficial, effect) == 1
    assert await _counts(harmful, effect) == 0


@pytest.mark.parametrize(
    "effect, beneficial, harmful",
    [
        (WEAKNESS, "beneficial_charms", "harmful_charms"),
        (TRAP, "beneficial_wards", "harmful_wards"),
        (DOT, "beneficial_over_time", "harmful_over_time"),
    ],
    ids=["weakness", "trap", "damage over time"],
)
async def test_an_effect_that_hurts_its_holder_is_harmful(effect, beneficial, harmful):
    assert await _counts(beneficial, effect) == 0
    assert await _counts(harmful, effect) == 1


async def test_the_bare_category_counts_both_sides():
    assert await _counts("charms", BLADE, WEAKNESS) == 2


# ---------------------------------------------------------------------------
# An effect with no sign to read
# ---------------------------------------------------------------------------


async def test_an_effect_with_no_sign_reading_both_counts_on_either_side():
    assert await _counts("beneficial_charms", CONVERSION) == 1
    assert await _counts("harmful_charms", CONVERSION) == 1


async def test_an_effect_with_no_sign_keeps_a_disposition_it_does_give():
    harmful = Hanging(7, effect_type=SpellEffects.modify_outgoing_damage_type, disposition=HangingDisposition.harmful)

    assert await _counts("beneficial_charms", harmful) == 0
    assert await _counts("harmful_charms", harmful) == 1


# ---------------------------------------------------------------------------
# Auras, judged whole
# ---------------------------------------------------------------------------


async def test_frenzy_is_a_beneficial_aura_though_it_raises_incoming_damage():
    assert await _counts("beneficial_auras", auras=FRENZY) == 1
    assert await _counts("harmful_auras", auras=FRENZY) == 0


async def test_an_aura_that_raises_incoming_damage_alone_is_harmful():
    assert await _counts("beneficial_auras", auras=ATTENUATE) == 0
    assert await _counts("harmful_auras", auras=ATTENUATE) == 1


async def test_no_aura_counts_on_neither_side():
    assert await _counts("auras") == 0
    assert await _counts("beneficial_auras") == 0
