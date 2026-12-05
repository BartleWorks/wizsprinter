import asyncio
import logging
import re
from typing import *
from typing import NamedTuple

import wizwalker
from wizwalker.combat import CombatHandler
from wizwalker.combat import CombatMember
from wizwalker.combat.card import CombatCard
from wizwalker.memory import EffectTarget, SpellEffects, DynamicSpellEffect
from wizwalker.memory.memory_objects.spell_effect import CompoundSpellEffect, ConditionalSpellEffect, HangingConversionSpellEffect, RandomSpellEffect, VariableSpellEffect
from wizwalker.memory.memory_objects.enums import DuelPhase, WindowFlags, HangingDisposition, HangingEffectType, EffectTarget
from wizwalker.memory.memory_objects.conditionals import charm_effect_types, ward_effect_types, over_time_effect_types, aura_effect_types

from .combat_backends.combat_config_parser import TargetType, TargetData, MoveConfig, TemplateSpell \
    , NamedSpell, EnchantChoice, SpellType, Spell, DrawSpell, Condition, AllCondition, ConditionTarget, ComparisonOp, AggregationMode \
    , GambitSpec, ClearSpec, EchoSpec, SwapSpec, NotTypeSpec, ExcludeNameSpec, HangingType, HANGING_CATEGORIES \
    , hanging_type_info, POST_FILTER_TYPES, MEMBER_ATTRIBUTES, DECK_ATTRIBUTES, hanging_attributes
from wizwalker.memory.memory_objects.conditionals import ReqHangingAura
from wizwalker.memory.memory_objects.window import window_at_path
from .combat_backends.backend_base import BaseCombatBackend
from .combat_backends.spell_ranking import (
    AllOf, Amount, BestOf, CardFacts, CardSource, CategoryRanker, OneOf,
    ScoreNode, expected_value, rank_facts, ranker_for,
)

from enum import Enum, auto
from collections import Counter


# Toggle to enable [INSPECT]/[REQ-DBG]/[COND-DBG]/[MT-DBG] tracing in this file.
# Off by default; flip to True (or set the env var DEIMOS_COMBAT_DEBUG=1) to
# resurface the verbose verb/predicate/dispatch traces used during development.
import os as _os
_DEBUG = _os.environ.get("DEIMOS_COMBAT_DEBUG", "").lower() in ("1", "true", "yes")


def _dbg(msg: str) -> None:
    if _DEBUG:
        print(msg)


logger = logging.getLogger(__name__)

#: What a turn decided and why, at DEBUG: the hand each round began with, every
#: priority walked and why it was passed over, every fuse with the hand on either
#: side of it, which card was then cast and at whom. Off unless the application
#: enables this logger. A combatant is named by its slot, never its name, since
#: a player's is a wizard's name.
turn_logger = logging.getLogger("wizwalker.extensions.wizsprinter.turns")


async def _flatten_effect(effect, out: List, depth: int = 0):
    """Recursively unwrap container effects (Compound/EffectList, Conditional,
    HangingConversion) so callers see leaf SpellEffects regardless of nesting.
    Without recursion, branch effects wrapped in EffectListSpellEffect surface
    as `invalid_spell_effect` (the wrapper's type) rather than the actual
    damage/hang-applying inner effect."""
    if depth > 8:  # Cycle / pathological-nesting guard.
        return
    cls = type(effect)
    if issubclass(cls, CompoundSpellEffect):  # EffectListSpellEffect inherits this.
        for sub in await effect.effects_list():
            await _flatten_effect(sub, out, depth + 1)
        return
    if issubclass(cls, ConditionalSpellEffect):
        for elem in await effect.elements():
            await _flatten_effect(await elem.effect(), out, depth + 1)
        return
    if issubclass(cls, HangingConversionSpellEffect):
        for sub in await effect.output_effect():
            await _flatten_effect(sub, out, depth + 1)
        return
    out.append(effect)


async def get_inner_card_effects(card: CombatCard) -> List[DynamicSpellEffect]:
    output_effects: List[DynamicSpellEffect] = []
    for effect in await card.get_spell_effects():
        await _flatten_effect(effect, output_effects)
    return output_effects


def enchant_is_optional(spec) -> bool:
    """Whether a missing or uncastable enchant may be skipped.

    Both spell forms carry the flag, and the parser sets it on every enchant it
    builds: `[sharp]` and `[any<mod_damage>]` alike mean "enchant it if the
    enchant is in hand". Read with `getattr` so a spec built in code before the
    flag existed still reads as mandatory rather than raising.
    """
    return getattr(spec, "optional", False)


async def is_enchantable(card: CombatCard) -> bool:
    return not any((
        await card.is_enchanted(),
        await card.is_enchanted_from_item_card(),
        await card.is_treasure_card(),
        await card.is_item_card(),
        await card.is_cloaked(),
    ))


async def _why_not_enchantable(card: CombatCard) -> str:
    """Which of `is_enchantable`'s reads ruled *card* out, for a trace."""
    reads = {
        "enchanted": card.is_enchanted,
        "enchanted from an item card": card.is_enchanted_from_item_card,
        "a treasure card": card.is_treasure_card,
        "an item card": card.is_item_card,
        "cloaked": card.is_cloaked,
    }
    found = []
    for label, read in reads.items():
        try:
            if await read():
                found.append(label)
        except Exception as e:
            found.append(f"{label} unreadable ({type(e).__name__})")
    return ", ".join(found) or "nothing read as ruling it out"


async def _is_enchant(card: CombatCard) -> bool:
    """Whether *card* is an enchant: it acts on a spell, and nothing is fused into it.

    A card an enchant was fused into is never itself an enchant, whatever its
    effects read, and its name carries the enchant's, so a lookup for an enchant
    by name or by template rules it out here.
    """
    if await card.is_enchanted():
        return False
    effects = await card.get_spell_effects()
    return any([await e.effect_target() is EffectTarget.spell for e in effects])


#: The trained enchants that protect a buff from removal: Aegis on a blade or shield,
#: Indemnity on a trap or weakness. Neither has an item or treasure version.
PROTECTING_ENCHANTS = frozenset({"Aegis", "Indemnity"})
_PROTECT_CARD_EFFECTS = frozenset({SpellEffects.protect_card_beneficial, SpellEffects.protect_card_harmful})


async def _is_protecting_enchant(card: CombatCard) -> bool:
    """Whether *card* is Aegis or Indemnity, by its name or by an effect that protects a card.

    False for a card that can't be read, which then counts by its id as any enchant does.
    """
    try:
        if await card.name() in PROTECTING_ENCHANTS:
            return True
        return any([await e.effect_type() in _PROTECT_CARD_EFFECTS for e in await card.get_spell_effects()])
    except Exception:
        return False


async def _is_protected(effect) -> bool:
    """Whether a protecting enchant was fused into what left *effect*: read on a card in hand
    and on a hanging effect alike. False when it can't be read."""
    try:
        return bool(await effect.protected())
    except Exception:
        return False


damage_effects = {
    SpellEffects.damage,
    SpellEffects.damage_no_crit,
    SpellEffects.damage_over_time,
    SpellEffects.damage_per_total_pip_power,
    SpellEffects.deferred_damage,
    SpellEffects.instant_kill,
    SpellEffects.divide_damage,
    SpellEffects.steal_health,
    SpellEffects.max_health_damage
}

# Damage that scales with pips spent rather than a fixed amount, so the
# param is per-pip and not comparable with a fixed-damage spell's.
per_pip_damage_effects = {
    SpellEffects.damage_per_total_pip_power,
}

# Modifiers that add a flat amount rather than a percentage. Both read as a
# bare int, so ranking scores a card on one kind or the other and never
# compares across them — see `card_facts`.
flat_buff_effects = {
    SpellEffects.modify_incoming_damage_flat,
    SpellEffects.modify_outgoing_damage_flat,
    SpellEffects.modify_incoming_heal_flat,
    SpellEffects.modify_outgoing_heal_flat,
}

buff_damage_effects = {
    SpellEffects.modify_incoming_damage,
    SpellEffects.modify_incoming_damage_flat,
    SpellEffects.modify_incoming_damage_over_time,
    SpellEffects.modify_outgoing_damage,
    SpellEffects.modify_outgoing_damage_flat
}

buff_heal_effects = {
    SpellEffects.modify_outgoing_heal,
    SpellEffects.modify_outgoing_heal_flat,
    SpellEffects.modify_incoming_heal,
    SpellEffects.modify_incoming_heal_flat,
    SpellEffects.modify_incoming_heal_over_time
}

heal_effects = {
    SpellEffects.heal,
    SpellEffects.heal_by_ward,
    SpellEffects.heal_over_time,
    SpellEffects.heal_percent,
    SpellEffects.max_health_heal
}
charm_effects = {
    SpellEffects.modify_outgoing_armor_piercing,
    SpellEffects.modify_outgoing_damage,
    SpellEffects.modify_outgoing_damage_flat,
    SpellEffects.modify_outgoing_heal,
    SpellEffects.modify_outgoing_heal_flat,
    SpellEffects.cloaked_charm,
    SpellEffects.modify_accuracy
}
ward_effects = {
    SpellEffects.modify_incoming_armor_piercing,
    SpellEffects.modify_incoming_damage,
    SpellEffects.modify_incoming_damage_flat,
    SpellEffects.modify_incoming_damage_over_time,
    SpellEffects.modify_incoming_heal,
    SpellEffects.modify_incoming_heal_flat,
    SpellEffects.modify_incoming_heal_over_time
}

ally_targets = {
    EffectTarget.friendly_minion,
    EffectTarget.friendly_single,
    EffectTarget.friendly_single_not_me,
    EffectTarget.friendly_team,
    EffectTarget.friendly_team_all_at_once,
    EffectTarget.multi_target_friendly,
    EffectTarget.self
}

enemy_targets = {
    EffectTarget.at_least_one_enemy,
    EffectTarget.enemy_single,
    EffectTarget.enemy_team,
    EffectTarget.enemy_team_all_at_once,
    EffectTarget.multi_target_enemy,
    EffectTarget.preselected_enemy_single
}

aoe_targets = {
    EffectTarget.enemy_team,
    EffectTarget.enemy_team_all_at_once,
    EffectTarget.friendly_team,
    EffectTarget.friendly_team_all_at_once
}

#: How long one enchant may take to fuse before it is given up on. The game
#: refuses an enchant on a card it does not fit by doing nothing at all, and the
#: waits below poll the hand for the fuse, so without a limit a refused enchant
#: hangs the fight.
ENCHANT_TIMEOUT = 5.0

#: How long a draw or a discard may take to show in the hand. A dropped click, or
#: the planning timer running out first, changes nothing there, and the waits for
#: the hand to change had no limit, so either hung the round.
HAND_CHANGE_TIMEOUT = 5.0

#: How long the hand may take to read the same twice after a fuse. It is laid out
#: again, the fused card moving to the front, a little after the fuse first shows in
#: its count, and a card found before that can hold another by the time it is clicked.
HAND_SETTLE_TIMEOUT = 1.0
HAND_SETTLE_INTERVAL = 0.1

#: How long a cast card may take to leave the hand, and how many times one card is cast
#: before it is given up on. The game drops a click now and then, most often just after
#: a fuse, and a cast it dropped leaves the card where it was; the turn then passes
#: with nothing cast, and the round is lost to a fizzle that never happened.
CAST_LAND_TIMEOUT = 3.0
CAST_ATTEMPTS = 3

#: How long a target is waited on when the combatants read as a fight with nobody in
#: it, or the one a cast is aimed at has gone. The game rebuilds their windows during
#: a planning phase now and then (as a Balaur head takes its turn), and a read made
#: before that holds the old ones: aimed at one, a cast picks its card up and clicks
#: nowhere.
COMBATANTS_SETTLE_TIMEOUT = 1.0
COMBATANTS_SETTLE_INTERVAL = 0.1

#: How many times a round is played again when a combatant it read was rebuilt under it,
#: and the pause before each replay. The round's combatants are checked each time they are
#: served (see get_members), but the game can still rebuild one between that check and the
#: read that follows it, and the read raises MemoryInvalidated. A read a moment later is
#: whole. Without a replay the raise ended the wizard's combat, as it did in a Sinek Spawn
#: fight in Monster Chasm. Only a round whose turn is not yet spent is played again: once
#: it has cast at a combatant or passed, it raises as before.
ROUND_REPLAYS = 3
ROUND_REPLAY_PAUSE = 0.2

#: The targets that name an enemy. A miss on one is read again when the fight reads as
#: having no enemy that can be hit.
_ENEMY_TARGET_TYPES = (TargetType.type_boss, TargetType.type_enemy, TargetType.type_enemies)

#: The deck's card count, under the hand (CombatHandler's `_get_hand_window`). Other
#: windows are named `CountText` too, and a search of the whole UI by that name read the
#: first of them, which holds no count: every read retried for two seconds and then
#: answered (0, 0).
DECK_COUNTER_PATH = ("DeckCounter", "CountText")

#: Reads of the count label before it is given up on for the round, and the pause
#: between them. A label that cannot be read is a missing window or text that is not a
#: count, and neither is fixed by waiting long.
CARD_COUNT_READS = 3
CARD_COUNT_RETRY_INTERVAL = 0.05


async def _poll(predicate, timeout: float, interval: float = 0.05) -> bool:
    """Read `predicate` until it holds or `timeout` passes; whether it held.

    Read at least once, and once more at the deadline. wizwalker.utils.poll_until
    does this too, but not in every wizwalker this may be pinned beside.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if await predicate():
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(interval, remaining))


class _Restart:
    """Returned by `try_execute_config` when held enchants must run before the
    card it picked is cast. The round then walks its priorities again, since an
    enchant can fuse the very card that was picked."""

    def __repr__(self) -> str:
        return "RESTART"


RESTART = _Restart()

_SPECIAL_MOVES = ("pass", "none", "willcast", "discard")


def parse_card_count(text: str) -> Optional[Tuple[int, int]]:
    """Cards left to draw and the deck size, from the `CountText` label.

    The label reads `<center>Cards</center>\\n<center>13 of 20</center>` in
    English and `13 sur 20` in French, so only its numbers are read: the first
    and last integers on its last line. Treasure cards count in both.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    numbers = re.findall(r"\d+", re.sub(r"<[^>]*>", "", lines[-1]))
    if len(numbers) < 2:
        return None
    return int(numbers[0]), int(numbers[-1])


def is_enchant_only(move_config: MoveConfig) -> bool:
    """Whether a priority only casts cards onto other cards in hand.

    Such a slot never ends the turn, so it is held rather than run where it
    stands: it runs just before the round's card is cast, and only when that
    card is not an attack (`SprintyCombat._walk_priorities`). `discard`,
    `pass` and `willcast` are not enchants, even aimed at a spell.
    """
    moves = move_config.move if isinstance(move_config.move, list) else [move_config.move]
    targets = move_config.target if isinstance(move_config.target, list) else [move_config.target]
    if not moves or len(moves) != len(targets):
        return False
    for move, target in zip(moves, targets):
        if target is None or target.target_type is not TargetType.type_spell:
            return False
        card = move.card
        if isinstance(card, DrawSpell):
            return False
        if isinstance(card, NamedSpell) and card.name in _SPECIAL_MOVES:
            return False
    return True


async def card_is_attack(card: CombatCard) -> bool:
    """Whether casting this card attacks: any damage effect aimed at an enemy,
    damage over time and health steals included."""
    for effect in await get_inner_card_effects(card):
        if await effect.effect_type() in damage_effects and await effect.effect_target() in enemy_targets:
            return True
    return False


class ReqSatisfaction(Enum):
    true = auto()
    false = auto()
    reject_card = auto()


def get_req_status(req_statement: bool) -> ReqSatisfaction:
    if req_statement:
        return ReqSatisfaction.true
    
    return ReqSatisfaction.false


class EffectFacts(NamedTuple):
    """What a requirement asks of one effect, read from memory once.

    Every requirement reads the same four fields, so a caller testing several
    against one effect reads them here first rather than once per requirement.
    """

    effect_type: SpellEffects
    target: EffectTarget
    param: int
    rounds: int


async def read_effect_facts(effect: DynamicSpellEffect) -> EffectFacts:
    return EffectFacts(
        await effect.effect_type(),
        await effect.effect_target(),
        await effect.effect_param(),
        await effect.num_rounds(),
    )


class EffectReads:
    """A card's effects, each read the first time a requirement asks about it.

    `async for` walks them in order, reading as it goes, so a loop that stops at
    the first match reads no further than it did before; a second loop over the
    same effects reads nothing again.
    """

    def __init__(self, effects: Sequence[DynamicSpellEffect]):
        self._effects = list(effects)
        self._facts: List[Optional[EffectFacts]] = [None] * len(self._effects)

    async def at(self, index: int) -> EffectFacts:
        if self._facts[index] is None:
            self._facts[index] = await read_effect_facts(self._effects[index])
        return self._facts[index]

    def __len__(self) -> int:
        return len(self._effects)

    def __aiter__(self):
        # A plain iterator, not an async generator: a loop that returns early
        # leaves a generator for the event loop to finalize, a task each time
        return _EffectReadsIterator(self)


class _EffectReadsIterator:
    def __init__(self, reads: EffectReads):
        self._reads = reads
        self._index = 0

    def __aiter__(self):
        return self

    async def __anext__(self) -> EffectFacts:
        if self._index >= len(self._reads):
            raise StopAsyncIteration
        facts = await self._reads.at(self._index)
        self._index += 1
        return facts


async def is_req_satisfied(effect: DynamicSpellEffect, req: SpellType, template: TemplateSpell) -> ReqSatisfaction:
    return facts_satisfy(await read_effect_facts(effect), req)


def facts_satisfy(facts: EffectFacts, req: SpellType) -> ReqSatisfaction:
    """Whether an effect, as `read_effect_facts` read it, meets one requirement."""
    eff_type, target, param, rounds = facts

    # Blade, charm, ward and trap match a single-target effect and a team one
    # alike: `any<trap>` includes Mass Feint, and `any<trap & aoe>` is a mass
    # trap. These once took the AoE targets out whenever `aoe` was in the same
    # template, so `any<trap & aoe>` needed a single-target trap *and* some team
    # effect, and never matched a mass trap. Single-target only is
    # `any<trap & !aoe>`.

    def is_blade() -> bool:
        return all((
            eff_type in charm_effects,
            target in ally_targets,
            param > 0,
            rounds == 0,
        ))

    def is_charm() -> bool:
        return all((
            eff_type in charm_effects,
            target in enemy_targets,
            param < 0,
            rounds == 0,
        ))

    def is_ward() -> bool:
        return all((
            eff_type in ward_effects,
            target in ally_targets,
            param < 0,
            rounds == 0,
        ))

    def is_trap() -> bool:
        return all((
            eff_type in ward_effects,
            target in enemy_targets,
            param > 0,
            rounds == 0,
        ))
    
    def is_aura() -> bool:
        return all((
            eff_type in charm_effects.union(ward_effects),
            target is EffectTarget.self,
            rounds > 0,
        ))

    def is_harmful_aura() -> bool:
        # Attenuate: +20% incoming damage, enemy_single, four rounds. A trap or a
        # charm has no rounds, so neither predicate takes it.
        return all((
            eff_type in charm_effects.union(ward_effects),
            target in enemy_targets,
            rounds > 0,
        ))
    
    def is_global() -> bool:
        return all((
            eff_type in charm_effects.union(ward_effects),
            target is EffectTarget.target_global,
        ))
    
    def hits_enemy() -> bool:
        return target in enemy_targets
    
    def hits_ally() -> bool:
        return target in ally_targets
    
    def is_effect_beneficial(neg_is_good: bool = False) -> bool:
        if is_global():
            return True

        if neg_is_good:
            return (hits_ally() and param < 0) or (hits_enemy() and param > 0)
        
        return (hits_ally() and param > 0) or (hits_enemy() and param < 0)
    

    def is_damage() -> bool:
        return eff_type in damage_effects and hits_enemy() and is_effect_beneficial(True)
    
    def is_heal() -> bool:
        return eff_type in heal_effects and hits_ally() and is_effect_beneficial()

    #if is_damage() and SpellType.type_damage not in template.requirements:
    #    return ReqSatisfaction.reject_card
    
    #if is_heal() and SpellType.type_heal not in template.requirements:
    #    return ReqSatisfaction.reject_card

    is_satisfied = True
    match req:
        case SpellType.type_damage:
            is_satisfied = is_damage()
        
        case SpellType.type_inc_damage:
            is_satisfied = eff_type in (SpellEffects.modify_incoming_damage, SpellEffects.modify_incoming_damage_flat, SpellEffects.modify_incoming_damage_over_time) and is_effect_beneficial(True)

        case SpellType.type_out_damage:
            is_satisfied = eff_type in (SpellEffects.modify_outgoing_damage, SpellEffects.modify_outgoing_damage_flat) and is_effect_beneficial()

        case SpellType.type_aoe:
            is_satisfied = target in aoe_targets
        
        case SpellType.type_inc_heal:
            is_satisfied = eff_type in (SpellEffects.modify_incoming_heal, SpellEffects.modify_incoming_heal_flat, SpellEffects.modify_incoming_heal_over_time) and is_effect_beneficial()

        case SpellType.type_out_heal:
            is_satisfied = eff_type in (SpellEffects.modify_outgoing_heal, SpellEffects.modify_outgoing_heal_flat) and is_effect_beneficial()
        
        case SpellType.type_heal:
            is_satisfied = is_heal()
        
        case SpellType.type_heal_self:
            is_satisfied = eff_type in heal_effects and target in (EffectTarget.self, EffectTarget.friendly_team) and is_effect_beneficial()
        
        case SpellType.type_heal_other: #TODO: Figure out why this even exists - slack
            is_satisfied = eff_type in heal_effects and target in (EffectTarget.friendly_single, EffectTarget.friendly_single_not_me) and is_effect_beneficial()
        
        case SpellType.type_blade:
            is_satisfied = is_blade() and hits_ally()
        
        case SpellType.type_charm:
            is_satisfied = is_charm() and hits_enemy()

        case SpellType.type_ward:
            is_satisfied = is_ward() and hits_ally()
        
        case SpellType.type_trap:
            is_satisfied = is_trap() and hits_enemy()
        
        case SpellType.type_enchant:
            is_satisfied = target is EffectTarget.spell
        
        case SpellType.type_aura:
            is_satisfied = is_aura()

        case SpellType.type_harmful_aura:
            is_satisfied = is_harmful_aura()

        case SpellType.type_global:
            is_satisfied = is_global()
        
        case SpellType.type_polymorph:
            is_satisfied = eff_type is SpellEffects.polymorph
        
        case SpellType.type_shadow:
            is_satisfied = eff_type is SpellEffects.shadow_self
        
        case SpellType.type_shadow_creature:
            is_satisfied = eff_type in (SpellEffects.shadow_creature, SpellEffects.select_shadow_creature_attack_target)
        
        case SpellType.type_pierce:
            is_satisfied = eff_type in (SpellEffects.modify_outgoing_armor_piercing, SpellEffects.modify_incoming_armor_piercing) and is_effect_beneficial()
        
        case SpellType.type_prism:
            is_satisfied = eff_type in (SpellEffects.modify_outgoing_damage_type, SpellEffects.modify_incoming_damage_type)
        
        case SpellType.type_dispel:
            is_satisfied = eff_type is SpellEffects.dispel

        case SpellType.type_mod_damage:
            is_satisfied = eff_type is SpellEffects.modify_card_damage and target is EffectTarget.spell

        case SpellType.type_mod_heal:
            is_satisfied = eff_type is SpellEffects.modify_card_outgoing_heal and target is EffectTarget.spell

        case SpellType.type_mod_pierce:
            is_satisfied = eff_type is SpellEffects.modify_card_outgoing_armor_piercing and target is EffectTarget.spell
        
        case _:
            # This should never happen
            is_satisfied = False

    return get_req_status(is_satisfied)
        

def name_matches(written: str, card_name: str, is_literal: bool) -> bool:
    """A name as a DSL writes it against a card's: exact when quoted, otherwise the
    loose, case-insensitive substring match of `get_castable_cards_vaguely_named`."""
    if is_literal:
        return written == card_name
    return written.lower() in card_name.lower()


async def card_is_excluded(card: CombatCard, facts: EffectReads, template: TemplateSpell) -> bool:
    """Whether a `!type` or `!name` inside any<...> rules the card out."""
    negated_types = [r.type for r in template.requirements if isinstance(r, NotTypeSpec)]
    excluded_names = [r for r in template.requirements if isinstance(r, ExcludeNameSpec)]
    if excluded_names:
        card_name = await card.name()
        if any(name_matches(r.name, card_name, r.is_literal) for r in excluded_names):
            return True
    for spell_type in negated_types:
        async for f in facts:
            if facts_satisfy(f, spell_type) is ReqSatisfaction.true:
                return True
    return False


async def does_card_contain_reqs(card: CombatCard, template: TemplateSpell) -> bool:
    # Each effect read once, not once per requirement asked of it
    facts = EffectReads(await get_inner_card_effects(card))
    is_aoe_req = SpellType.type_aoe in template.requirements
    # req_met / stacks / stronger / gambit() / clear() / echo() / swap() are
    # meta-filters checked post-selection, not per-effect. The negations are
    # checked here, but reject rather than count toward a match.
    reqs_to_check = [
        r for r in template.requirements
        if r not in POST_FILTER_TYPES
        and not isinstance(r, (GambitSpec, ClearSpec, EchoSpec, SwapSpec, NotTypeSpec, ExcludeNameSpec))
    ]
    if await card_is_excluded(card, facts, template):
        return False
    matched_reqs = 0
    needed_matches = len(reqs_to_check)

    # Only when tracing: it read the card's name for every damage template matched
    if _DEBUG and SpellType.type_damage in template.requirements:
        card_name = await card.name()
        eff_info = [f"{f.effect_type}@{f.target}" async for f in facts]
        _dbg(f"[MT-DBG] does_card_contain_reqs: card={card_name}, reqs={template.requirements}, effects=[{', '.join(eff_info)}]")

    for req in reqs_to_check:
        async for f in facts:
            req_status = facts_satisfy(f, req)
            match req_status:
                case ReqSatisfaction.true:
                    matched_reqs += 1
                    break

                case ReqSatisfaction.reject_card:
                    break

                case _:
                    pass


    # Multi-target spells use an effect type not in wizwalker's enum (shows as
    # invalid_spell_effect). Infer spell category from the multi-target effect target.
    if matched_reqs < needed_matches:
        async for f in facts:
            eff_target = f.target
            if eff_target == EffectTarget.multi_target_enemy and SpellType.type_damage in template.requirements:
                matched_reqs += 1
                break
            elif eff_target == EffectTarget.multi_target_friendly and SpellType.type_heal in template.requirements:
                matched_reqs += 1
                break

    if matched_reqs == needed_matches and is_aoe_req:
        # Reject cards that have single-target damage effects — they require
        # target selection and are not true AOEs (e.g. Storm Beetle: single-target
        # damage + team blade falsely matches type_aoe via the blade's target).
        async for f in facts:
            if f.effect_type in damage_effects and f.target in enemy_targets and f.target not in aoe_targets:
                return False

    return matched_reqs == needed_matches


async def card_is_per_pip(card: CombatCard) -> bool:
    """Whether the card's damage scales with the pips spent on it.

    Tempest and friends read 80 *per pip*, so their effect_param cannot be
    compared against a fixed-damage spell's. The spell's own rank carries the
    flag; the effect type is checked too because an X-pip cost and a per-pip
    payout are separate facts and either one makes the param incomparable.
    """
    for effect in await get_inner_card_effects(card):
        if await effect.effect_type() in per_pip_damage_effects:
            return True
    try:
        spell = await card.get_graphical_spell()
        rank = await spell.pip_cost()
    except Exception:
        return False
    if rank is None:
        return False
    return await rank.is_xpip_spell()


async def card_pip_cost(card: CombatCard) -> int:
    """Total pips to cast the card, shadow pips included.

    The school-pip requirements are deliberately ignored: they say *which* pips
    the cost has to be paid with, not how many, and the caller only reaches
    ranking with cards that are already castable.
    """
    try:
        spell = await card.get_graphical_spell()
        rank = await spell.pip_cost()
        if rank is None:
            return 0
        return await rank.spell_rank() + await rank.shadow_pips()
    except Exception:
        return 0


async def card_source(card: CombatCard) -> CardSource:
    """Where the card came from, which decides which copy to spend first."""
    try:
        if await card.is_item_card():
            return CardSource.item
        if await card.is_treasure_card():
            return CardSource.treasure
    except Exception:
        pass
    return CardSource.deck


async def card_is_enchanted(card: CombatCard) -> bool:
    """Whether the card already carries an enchant, from either source.

    Not `not is_enchantable(card)`: that is also false for treasure, item and
    cloaked cards, which `card_source` reports separately.
    """
    try:
        return await card.is_enchanted() or await card.is_enchanted_from_item_card()
    except Exception:
        return False


async def _score_node(
    effect, ranker: CategoryRanker, template: TemplateSpell, flat: bool, depth: int = 0
) -> ScoreNode:
    """Build the scoring tree for one effect, keeping its container shape.

    This deliberately does *not* go through `get_inner_card_effects`. That
    flattens every container alike, which is correct for matching — the
    question there is whether any leaf satisfies a requirement — but it erases
    the difference between effects that all land and effects that are
    alternatives. A random-damage spell stores one effect per possible roll, so
    flattening and summing scores Humongofrog as 575+585+595+605+615.
    """
    # How effects that land together combine: damage adds, buffs take the best,
    # since a card's several blades go on different schools. Doubles as the
    # empty node for a leaf that does not count.
    lands_together = AllOf if ranker.effects_stack else BestOf

    if depth > 8:  # Cycle / pathological-nesting guard, as in _flatten_effect.
        return lands_together()
    cls = type(effect)

    async def recurse(sub) -> ScoreNode:
        return await _score_node(sub, ranker, template, flat, depth + 1)

    # Checked before CompoundSpellEffect: both subclass it, and the whole point
    # is that these hold alternatives rather than a list that all lands.
    # RandomPerTargetSpellEffect subclasses RandomSpellEffect, so it is covered.
    if issubclass(cls, (RandomSpellEffect, VariableSpellEffect)):
        return OneOf(tuple([await recurse(sub) for sub in await effect.effects_list()]))

    if issubclass(cls, CompoundSpellEffect):  # EffectList / Shadow / ShadowPact
        return lands_together(tuple([await recurse(sub) for sub in await effect.effects_list()]))

    if issubclass(cls, ConditionalSpellEffect):
        return OneOf(tuple([await recurse(await el.effect()) for el in await effect.elements()]))

    if issubclass(cls, HangingConversionSpellEffect):
        return lands_together(tuple([await recurse(sub) for sub in await effect.output_effect()]))

    # Leaf. The filter is `is_req_satisfied` itself rather than a copy of its
    # conditions, so ranking scores exactly what matching matched — including
    # the sign convention that makes a ward's param negative.
    # The fields read once, for the requirement and the checks after it
    facts = await read_effect_facts(effect)
    if facts_satisfy(facts, ranker.score_type) is not ReqSatisfaction.true:
        return lands_together()

    if (facts.effect_type in flat_buff_effects) is not flat:
        return lands_together()

    if ranker.aoe_only and facts.target not in aoe_targets:
        return lands_together()

    # `effect_param` is used exactly as the game stores it, sign included: on a
    # live client it is the *total* for a damage-over-time effect and it already
    # includes any enchantment on the card, so neither needs correcting for.
    # The sign matters because <inc_damage> and its four siblings match both a
    # trap on the enemy and a shield on us — see `buff_sort_key`.
    return Amount(facts.param)


async def card_facts(
    card: CombatCard, ranker: CategoryRanker, template: TemplateSpell, enchant_bonus: int = 0
) -> CardFacts:
    """Classify one card for `spell_ranking`."""
    effects = await card.get_spell_effects()
    lands_together = AllOf if ranker.effects_stack else BestOf

    async def tree(flat: bool) -> ScoreNode:
        # The card's top-level effects all land, so they combine the same way
        # the children of any other landing container do.
        return lands_together(tuple([await _score_node(e, ranker, template, flat) for e in effects]))

    # Percentage and flat modifiers both read as a bare int, so a card is
    # scored on one kind or the other and never on a sum of the two. A card
    # with any percentage effect is a percentage card; the flat pass is only
    # reached by the rare card that is flat-only.
    # Compared against zero rather than tested for positivity: a flat ward or
    # charm scores negative, and dropping it would leave the card at zero.
    score = await tree(flat=False)
    is_flat = False
    if expected_value(score) == 0:
        flat_score = await tree(flat=True)
        if expected_value(flat_score) != 0:
            score, is_flat = flat_score, True

    # A card that already carries an enchant cannot receive the pending one.
    bonus = enchant_bonus if enchant_bonus and await is_enchantable(card) else 0
    return CardFacts(
        is_per_pip=await card_is_per_pip(card),
        score=score,
        enchant_bonus=bonus,
        is_flat=is_flat,
        pip_cost=await card_pip_cost(card),
        source=await card_source(card),
        is_enchanted=await card_is_enchanted(card),
    )


async def rank_cards_by_template(
    cards: List[CombatCard], template: TemplateSpell, enchant_bonus: int = 0
) -> List[CombatCard]:
    """Order matched cards best-first for their category.

    Templates in a category with no registered ranker come back untouched, so
    this is a no-op for the categories `CATEGORY_RANKERS` does not name.
    """
    ranker = ranker_for(template)
    if ranker is None or len(cards) < 2:
        return cards

    facts = [await card_facts(c, ranker, template, enchant_bonus) for c in cards]
    return [cards[i] for i in rank_facts(facts, ranker)]


async def enchant_damage_bonus(card: CombatCard) -> int:
    """How much damage an enchant card would add to whatever it is cast on.

    Zero for anything that is not a damage enchant, which keeps a non-damage
    enchant clause from perturbing the ranking.
    """
    for effect in await get_inner_card_effects(card):
        if (
            await effect.effect_type() is SpellEffects.modify_card_damage
            and await effect.effect_target() is EffectTarget.spell
        ):
            return max(await effect.effect_param(), 0)
    return 0


async def card_requires_target_selection(card: CombatCard) -> bool:
    """Check if a card requires the player to select a target (i.e. not a true AOE).
    Returns True if any damage/steal effect targets a single enemy rather than a team,
    or if the card is a multi-target enemy spell."""
    effects = await get_inner_card_effects(card)
    for e in effects:
        eff_type = await e.effect_type()
        eff_target = await e.effect_target()
        if eff_type in damage_effects and eff_target in enemy_targets and eff_target not in aoe_targets:
            return True
        # Multi-target enemy spells also require target selection
        if eff_target == EffectTarget.multi_target_enemy:
            return True
    return False


async def card_is_multi_target(card: CombatCard) -> bool:
    """Check if a card uses multi-target selection (select enemies/allies individually).
    Uses top-level effects because multi_target_enemy/friendly is on the outer
    CompoundSpellEffect, not on the unwrapped sub-effects."""
    effects = await card.get_spell_effects()
    for e in effects:
        eff_target = await e.effect_target()
        if eff_target in (EffectTarget.multi_target_enemy, EffectTarget.multi_target_friendly):
            return True
    return False


class SprintyCombat(CombatHandler):
    # The host's team order (see __init__); here too for a combat made without __init__.
    team_order: Optional[List[int]] = None
    # Whether the round handle_round last played did anything with a card: cast one (a
    # fizzle included), fused an enchant, or changed the hand with a discard or a draw.
    # False for a pass or a stun, and for a move that found nothing to act on, which
    # try_execute_config's result does not tell apart. For a host judging a stalled fight.
    turn_acted: bool = False

    def __init__(
        self,
        client: wizwalker.client.Client,
        config_provider: BaseCombatBackend,
        handle_mouseless: bool = False,
        log_tag: str = "",
        team_order: Optional[Sequence[int]] = None,
    ):
        super().__init__(client)
        # Owner ids of our team in the order the host wants it counted from the end, or
        # None for the order the team sat in (see get_team_in_order). A host may set it
        # between rounds, as the team it knows of fills in.
        self.team_order: Optional[List[int]] = list(team_order) if team_order else None
        # Starts every turn_logger line, to tell the clients of one fight apart.
        self.log_tag = log_tag
        self.client: wizwalker.client.Client = client # to restore autocomplete
        self.config = config_provider
        self.turn_adjust = 0
        self.cur_card_count = 0
        self.prev_card_count = 0
        self.was_pass = False
        self.had_first_round = False
        self.rel_round_offset = 0
        self.handle_mouseless = handle_mouseless
        # The hand as each round began, and how many cards it can hold: a hand
        # the refill left short means the main pile is empty (`deck_remaining`).
        self.round_start_hand: Optional[int] = None
        self.max_hand_size: Optional[int] = None
        # Enchant-only slots reached this walk, waiting for the round's cast.
        self.held_enchants: List[MoveConfig] = []
        # The deck counter's label under the hand, found once a fight (see
        # get_card_counts). CombatHandler holds the hand.
        self._count_window = None
        self._warned_count = False
        # The combatants and which of them is this client, read once a round while
        # handle_round runs (see get_members).
        self._caching_members = False
        self._members_cache: Optional[List[CombatMember]] = None
        self._client_member_cache: Optional[CombatMember] = None
        # Whether this round already waited out COMBATANTS_SETTLE_TIMEOUT for the
        # combatants to read whole (see _read_whole_members).
        self._members_settle_spent = False
        # Whether this round has cast at a combatant or passed, which ends the wizard's turn,
        # and whether its start is counted, which a replay does not count again (see
        # handle_round).
        self._turn_spent = False
        self._round_counted = False

    async def handle_combat(self):
        self.turn_adjust = 0
        self.cur_card_count = 0
        self.prev_card_count = 0
        self.rel_round_offset = 0
        self.was_pass = False
        self.had_first_round = False
        self.turn_acted = False
        self.round_start_hand = None
        self.max_hand_size = None
        self.held_enchants = []
        self._did_deck_inspect = False  # one-shot deck dump per fight
        self._count_window = None
        self._warned_count = False
        self._forget_members()
        await super().handle_combat()

    # --- The turn trace ----------------------------------------------------
    # Each describer reads what it can and never raises: a trace must not be
    # what breaks a turn.

    @property
    def tracing(self) -> bool:
        return turn_logger.isEnabledFor(logging.DEBUG)

    def trace(self, msg: str, *args) -> None:
        if self.tracing:
            turn_logger.debug("%s" + msg, self.log_tag and self.log_tag + " ", *args)

    @staticmethod
    async def describe_card(card: CombatCard) -> str:
        """`Storm Blade (template 123, enchant 456)`, as the card's slot reads now."""
        try:
            name = await card.name()
        except Exception:
            return "<unreadable card>"
        ids = []
        try:
            ids.append(f"template {await card.template_id()}")
        except Exception:
            pass
        try:
            enchant = await (await card.get_graphical_spell()).enchantment()
            if enchant:
                ids.append(f"enchant {enchant}")
        except Exception:
            pass
        try:
            if not await card.is_castable():
                ids.append("grayed")
        except Exception:
            pass
        return f"{name} ({', '.join(ids)})" if ids else name

    async def describe_hand(self, cards: Optional[List[CombatCard]] = None) -> str:
        try:
            cards = await self.get_cards() if cards is None else cards
        except Exception:
            return "<unreadable hand>"
        if not cards:
            return "empty"
        return " | ".join([f"{i}: {await self.describe_card(c)}" for i, c in enumerate(cards, 1)])

    @staticmethod
    def _same_slot(a: CombatCard, b: CombatCard) -> bool:
        if a is b:
            return True
        wa, wb = getattr(a, "_spell_window", None), getattr(b, "_spell_window", None)
        if wa is None or wb is None:
            return False
        return getattr(wa, "base_address", None) == getattr(wb, "base_address", object())

    async def slot_of(self, card: CombatCard) -> Optional[int]:
        """The card's 1-based place in the hand as it reads now, or None once it has left."""
        try:
            for i, c in enumerate(await self.get_cards(), 1):
                if self._same_slot(c, card):
                    return i
        except Exception:
            pass
        return None

    async def describe_target(self, target) -> str:
        """Who or what a move is cast at, by slot: `self`, `team slot 2`, `enemy slot 1 (boss)`."""
        if target is None:
            return "no target"
        if isinstance(target, list):
            return ", ".join([await self.describe_target(t) for t in target]) or "nobody"
        if isinstance(target, CombatCard):
            return await self.describe_card(target)
        if isinstance(target, Spell):
            return "a card in hand"
        if isinstance(target, str):
            return target
        try:
            owner = await (await target.get_participant()).owner_id_full()

            async def owner_of(m):
                return await (await m.get_participant()).owner_id_full()

            if owner == await owner_of(await self.get_client_member()):
                return "self"
            for i, m in enumerate(await self.get_team(), 1):
                if await owner_of(m) == owner:
                    return f"team slot {i}"
            for i, m in enumerate(await self.get_enemies(), 1):
                if await owner_of(m) == owner:
                    return f"enemy slot {i}" + (" (boss)" if await m.is_boss() else "")
        except Exception:
            pass
        return "<unreadable combatant>"

    # --- The combatants, read once a round ------------------------------------
    # Each lookup used to search the whole UI for the combatant windows, and
    # get_allies, get_enemies and get_team did it twice, through
    # get_client_member. So within handle_round the first read serves the rest.
    # A lookup that misses forgets them, so its retries still see a member who
    # has only just appeared.
    #
    # The game can rebuild the combatant windows during a planning phase, and a
    # window it has rebuilt no longer reads a participant: every read of that
    # member then raises MemoryInvalidated. So a read is cached only once every
    # member in it reads a participant, and the cache is checked the same way
    # each time it is served. A Sinek Spawn fight in Monster Chasm rebuilt them
    # early in a round, and a cache filled before that failed the round.

    def _forget_members(self) -> None:
        self._members_cache = None
        self._client_member_cache = None

    @staticmethod
    async def _reads_participant(member: CombatMember) -> bool:
        """Whether the game still has the combatant this member was read as."""
        try:
            await member.get_participant()
        except Exception:
            return False
        return True

    async def _all_read_participants(self, members: List[CombatMember]) -> bool:
        for member in members:
            if not await self._reads_participant(member):
                return False
        return True

    async def _read_whole_members(self) -> Tuple[List[CombatMember], bool]:
        """The combatants, read again until every one reads a participant, and whether
        they all did.

        Waits up to COMBATANTS_SETTLE_TIMEOUT once a round. A round that has already
        waited that long without a whole read gets a single read each time instead, so
        combatants that never read whole cannot stall each of its lookups.
        """
        members: List[CombatMember] = []

        async def _whole() -> bool:
            nonlocal members
            members = await super(SprintyCombat, self).get_members()
            return await self._all_read_participants(members)

        if self._members_settle_spent:
            whole = await _whole()
            return members, whole
        if await _poll(_whole, COMBATANTS_SETTLE_TIMEOUT, COMBATANTS_SETTLE_INTERVAL):
            return members, True
        self._members_settle_spent = True
        self.trace("  the combatants did not read whole within %.1f s", COMBATANTS_SETTLE_TIMEOUT)
        return members, False

    async def get_members(self) -> List[CombatMember]:
        if not self._caching_members:
            return await super().get_members()
        if self._members_cache is not None:
            if await self._all_read_participants(self._members_cache):
                return self._members_cache
            self.trace("  a combatant read earlier this round is gone; reading them again")
            self._forget_members()
        members, whole = await self._read_whole_members()
        if members and whole:
            self._members_cache = members
        return members

    async def get_client_member(self, *, retries: int = 5, sleep_time: float = 0.5) -> CombatMember:
        if self._client_member_cache is not None:
            if await self._reads_participant(self._client_member_cache):
                return self._client_member_cache
            self._forget_members()
        for _ in range(retries):
            for member in await self.get_members():
                if await member.is_client():
                    if self._caching_members:
                        self._client_member_cache = member
                    return member
            self._forget_members()
            await asyncio.sleep(sleep_time)

        raise ValueError("Couldn't find client's CombatMember")

    async def get_member_named(self, name: str) -> Optional[CombatMember]:
        # Issue: #4
        async def _inner():
            members: List[CombatMember] = await self.get_members()

            for member in members:
                if name == await member.name() and await self._is_targetable(member):
                    return member
            self._forget_members()
            return None
        try:
            return await wizwalker.utils.maybe_wait_for_any_value_with_timeout(
                _inner,
                timeout=2.0
            )
        except wizwalker.errors.ExceptionalTimeout:
            return None

    async def get_member_vaguely_named(self, name: str) -> Optional[CombatMember]:
        # Issue #4
        async def _inner():
            members = await self.get_members()

            for member in members:
                if name.lower() in (await member.name()).lower() and await self._is_targetable(member):
                    return member
            self._forget_members()
            return None
        try:
            return await wizwalker.utils.maybe_wait_for_any_value_with_timeout(
                _inner,
                timeout=2.0
            )
        except wizwalker.errors.ExceptionalTimeout:
            return None

    async def pass_button(self):
        self.was_pass = True
        self._turn_spent = True
        await super().pass_button()

    async def get_cards(self) -> List[CombatCard]:  # extended to sort by enchanted
        async def _inner() -> List[CombatCard]:
            cards = await super(SprintyCombat, self).get_cards()
            rese, res = [], []
            for card in cards:
                if await card.is_enchanted():
                    rese.append(card)
                else:
                    res.append(card)
            return rese + res
        try:
            return await wizwalker.utils.maybe_wait_for_any_value_with_timeout(_inner, sleep_time=0.2, timeout=2.0)
        except wizwalker.errors.ExceptionalTimeout:
            return []

    async def get_num_card_windows(self) -> int:
        # The hand is found once a fight, as the card windows are (`_get_card_windows`):
        # the draw and discard waits poll this.
        await self._get_hand_window()
        try:
            num = 0
            for i in range(7):
                card = await self._hand_window.get_child_by_name(f"Card{i+1}")
                if await card.is_visible():
                    num += 1
        except Exception:
            self._hand_window = None  # look it up again next time
            raise

        return num

    async def _wait_for_card_count_change(self, before: int) -> bool:
        """Wait until the hand holds other than `before` cards; False after HAND_CHANGE_TIMEOUT."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HAND_CHANGE_TIMEOUT
        while True:
            try:
                if await self.get_num_card_windows() != before:
                    return True
            except (IndexError, ValueError, wizwalker.errors.WizWalkerMemoryError):
                pass  # the hand is being rebuilt, or the fight is over
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.1)

    async def get_card_named(self, name: str) -> Optional[CombatCard]:
        try:
            return await super().get_card_named(name)
        except ValueError:
            return None

    async def get_card_with_predicate(self, pred: Callable) -> Optional[CombatCard]:
        cards = await self.get_cards_with_predicate(pred)
        if len(cards) > 0:
            return cards[0]
        return None

    async def get_card_vaguely_named(self, name: str) -> Optional[CombatCard]:
        async def _pred(card: CombatCard):
            return name.lower() in (await card.name()).lower()

        return await self.get_card_with_predicate(_pred)

    async def get_card_counts(self) -> Tuple[int, int]:
        """Cards left to draw and the deck's size, as the deck counter under the hand reads.

        The label is found once a fight (`DECK_COUNTER_PATH`), and read by its numbers
        alone: the word between them is localized, and stripping "of" read (0, 0) on every
        other language. Both counts take in the treasure pile. (0, 0) when it cannot be
        read in `CARD_COUNT_READS` tries, said once a fight at WARNING.
        """
        for attempt in range(CARD_COUNT_READS):
            if attempt:
                await asyncio.sleep(CARD_COUNT_RETRY_INTERVAL)
            try:
                if self._count_window is None:
                    self._count_window = await window_at_path(await self._get_hand_window(), DECK_COUNTER_PATH)
                if self._count_window is not None:
                    counts = parse_card_count(await self._count_window.maybe_text())
                    if counts is not None:
                        return counts
            except (IndexError, ValueError, wizwalker.errors.WizWalkerMemoryError):
                pass
            # Missing, or read as something other than a count: find it again
            self._hand_window = self._count_window = None
        if not self._warned_count:
            self._warned_count = True
            logger.warning("%sThe deck's card count could not be read; reading it as (0, 0)",
                           self.log_tag and self.log_tag + " ")
        return 0, 0

    async def deck_remaining(self) -> int:
        """Cards left in the main pile, as `?(deck.remaining ...)` reads it.

        The `CountText` label counts the treasure pile too, and nothing on the
        client counts the main pile alone. But the refill at a round's start
        draws only from the main pile, so a hand that began the round short of
        full means the main pile is empty: 0. Otherwise the label's count, which
        is exact for a deck carrying no treasure cards and overcounts by the
        treasure pile until the main pile first runs short.
        """
        if (
            self.round_start_hand is not None
            and self.max_hand_size
            and self.round_start_hand < self.max_hand_size
        ):
            return 0
        return (await self.get_card_counts())[0]

    async def get_castable_cards(self) -> List[CombatCard]:  # extension for castable cards only
        async def _pred(card: CombatCard):
            return await card.is_castable()

        return await self.get_cards_with_predicate(_pred)

    async def get_castable_cards_named(self, name: str) -> List[CombatCard]:
        cards = await self.get_castable_cards()
        res = []

        for card in cards:
            if name == await card.name():
                res.append(card)

        return res

    async def get_castable_cards_vaguely_named(self, name: str) -> List[CombatCard]:
        cards = await self.get_castable_cards()
        res = []
        for card in cards:
            if name.lower() in (await card.name()).lower():
                res.append(card)

        return res

    async def get_castable_card_named(self, name: str, only_enchants=False) -> Optional[CombatCard]:  # extension to get only castable card
        cards = await self.get_castable_cards()

        for card in cards:
            if name == await card.name():
                if only_enchants:
                    for e in await card.get_spell_effects():
                        if await e.effect_target() is EffectTarget.spell:
                            return card
                    else:
                        continue
                return card

        return None

    async def get_castable_card_vaguely_named(self, name: str, only_enchants=False) -> Optional[CombatCard]:
        cards = await self.get_castable_cards()

        for card in cards:
            if name.lower() in (await card.name()).lower():
                if only_enchants:
                    for e in await card.get_spell_effects():
                        if await e.effect_target() is EffectTarget.spell:
                            return card
                    else:
                        continue
                return card

        return None

    async def get_castable_enchanted_card_named(self, name: str) -> Optional[CombatCard]:
        for s in await self.get_castable_cards_named(name):
            if await s.is_enchanted():
                return s
        return None

    async def get_castable_enchanted_card_vaguely_named(self, name: str) -> Optional[CombatCard]:
        for s in await self.get_castable_cards_vaguely_named(name):
            if await s.is_enchanted():
                return s
        return None

    async def get_castable_cards_by_template(self, template: TemplateSpell, enchant_bonus: int = 0) -> List[CombatCard]:
        cards = await self.get_castable_cards()
        res = []
        for c in cards:
            if await does_card_contain_reqs(c, template):
                res.append(c)

        return await rank_cards_by_template(res, template, enchant_bonus)

    async def get_cards_by_template(self, template: TemplateSpell, enchant_bonus: int = 0) -> List[CombatCard]:
        cards = await self.get_cards()
        res = []
        for c in cards:
            if await does_card_contain_reqs(c, template):
                res.append(c)

        return await rank_cards_by_template(res, template, enchant_bonus)


    async def get_boss_or_none(self) -> Optional[CombatMember]:
        for m in await self.get_members():
            if await m.is_boss():
                return m
        return None

    async def get_allies(self) -> List[CombatMember]:
        members = []
        my_client = await self.get_client_member()
        my_participant = await my_client.get_participant()
        my_team_id = await my_participant.team_id()
        my_id = await my_participant.owner_id_full()
        for mem in await self.get_members():
            participant = await mem.get_participant()
            if await participant.team_id() == my_team_id \
                    and await participant.owner_id_full() != my_id:
                members.append(mem)
        return members

    async def get_enemies(self) -> List[CombatMember]:
        members = []
        my_client = await self.get_client_member()
        my_participant = await my_client.get_participant()
        my_team_id = await my_participant.team_id()
        for mem in await self.get_members():
            participant = await mem.get_participant()
            if await participant.team_id() != my_team_id:
                members.append(mem)
        return members

    async def get_team(self) -> List[CombatMember]:
        """My whole team in combat-circle order, myself included.

        `get_allies()` leaves me out, which is what a forward `ally(n)` wants.
        Counting from the end wants the opposite: `ally(-1)` has to name the
        same wizard on every client in the group, and on the client that *is*
        last that wizard is me.
        """
        members = []
        my_client = await self.get_client_member()
        my_participant = await my_client.get_participant()
        my_team_id = await my_participant.team_id()
        for mem in await self.get_members():
            participant = await mem.get_participant()
            if await participant.team_id() == my_team_id:
                members.append(mem)
        return members

    async def get_team_in_order(self) -> List[CombatMember]:
        """`get_team()`, with the host's players reseated in its `team_order` when it gave one.

        A team that isn't an Adventure Party group sits in the order it entered the
        fight, so the seats say nothing about who the host made its hitter. With an
        order, the seats its players hold are filled again in its order, and everyone
        else keeps their own seat: a minion, or someone else's wizard. So `ally(last)`
        is the team's last seat, the same combatant on every client however the team
        sat: the order's last player, unless a minion or another wizard sits after it.
        A player named but not in the fight is skipped. A minion is never one of the
        order's players, whoever's id it carries.
        """
        team = await self.get_team()
        if not self.team_order:
            return team
        rank = {int(owner): i for i, owner in enumerate(self.team_order)}
        seats, named = [], []
        for seat, member in enumerate(team):
            participant = await member.get_participant()
            owner = int(await participant.owner_id_full())
            if owner in rank and not await self._is_minion(participant):
                seats.append(seat)
                named.append((rank[owner], member))
        named.sort(key=lambda pair: pair[0])
        ordered = list(team)
        for seat, (_rank, member) in zip(seats, named):
            ordered[seat] = member
        return ordered

    @staticmethod
    async def _is_minion(participant) -> bool:
        """True only for a participant the game flags a minion. An unreadable flag is a player's."""
        try:
            return bool(await participant.is_minion())
        except Exception:
            return False

    @staticmethod
    async def _is_alive(member: CombatMember) -> bool:
        """False only for a member read at 0 health.

        A killed enemy stays in the circle at 0 health for a while before the game removes
        it, and `CombatMember.is_dead()` still reads False for it, so health is the test.
        An unreadable member counts as alive: failing to read must not remove a target.
        """
        try:
            return await member.health() > 0
        except Exception:
            return True

    @staticmethod
    async def _is_targetable(member: CombatMember) -> bool:
        """False only when the game flags the participant untargetable.

        The Heretical Academy dragon's heads are untargetable until their turn. A dead
        member reads *targetable*, so this says nothing about death; pair it with
        `_is_alive`. An unreadable member counts as targetable, as above.
        """
        try:
            return not await (await member.get_participant()).untargetable()
        except Exception:
            return True

    async def get_living_enemies(self) -> List[CombatMember]:
        """Enemies with health left. Targetable or not: an untargetable enemy still counts
        for `any/all/avg(enemies)`, whose question is about the fight, not about a cast."""
        return [m for m in await self.get_enemies() if await self._is_alive(m)]

    async def get_targetable_enemies(self) -> List[CombatMember]:
        """Enemies a spell can be cast at: alive and not flagged untargetable. This is what
        `enemy(n)` and `enemies` index, so `enemy(0)` is the first head you can actually hit."""
        return [m for m in await self.get_living_enemies() if await self._is_targetable(m)]

    @staticmethod
    def _at_index(members: List[CombatMember], n: int) -> Optional[CombatMember]:
        if n < 0:
            if len(members) < -n:
                return None
        elif len(members) <= n:
            return None
        return members[n]

    async def get_nth_ally_or_none(self, n: int) -> Optional[CombatMember]:
        # A negative index counts back from the last player on the team and so
        # reads the team-inclusive list, in the host's order when it gave one; a
        # non-negative one counts forward from the first *other* player, in seat
        # order, as it always has.
        if n < 0:
            return self._at_index(await self.get_team_in_order(), n)
        return self._at_index(await self.get_allies(), n)

    async def get_nth_enemy_or_none(self, n: int) -> Optional[CombatMember]:
        return self._at_index(await self.get_targetable_enemies(), n)

    async def try_get_spell(self, spell: Spell, only_enchants=False, only_enchantable: bool = False, castable: bool = True, multi: bool = False, enchant_bonus: int = 0) -> Union[CombatCard, str, None, List]:
        if isinstance(spell, EnchantChoice):
            # The first option in hand. Asked for any card, castable or not, it still
            # prefers one that can be cast, so a grayed first choice gives way to a
            # castable second rather than leave the card bare.
            passes = (True,) if castable else (True, False)
            for castable_only in passes:
                for option in spell.options:
                    found = await self.try_get_spell(
                        option, only_enchants=only_enchants, only_enchantable=only_enchantable,
                        castable=castable_only, multi=multi, enchant_bonus=enchant_bonus,
                    )
                    if found:
                        return found
            return None

        if isinstance(spell, NamedSpell):
            spell: NamedSpell
            if spell.name in ("pass", "none", "willcast", "discard"):
                return spell.name

            res = []
            if castable:
                if spell.is_literal:
                    cards = await self.get_castable_cards_named(spell.name)
                else:
                    cards = await self.get_castable_cards_vaguely_named(spell.name)
            else:
                all_cards = await self.get_cards()
                if spell.is_literal:
                    cards = [c for c in all_cards if await c.name() == spell.name]
                else:
                    cards = [c for c in all_cards if spell.name.lower() in (await c.name()).lower()]

            for c in cards:
                if only_enchants and not await _is_enchant(c):
                    continue
                if only_enchantable and not await is_enchantable(c):
                    continue
                res.append(c)

            if len(res) > 0:
                if multi:
                    return res
                return res[0]
            return None

        elif isinstance(spell, TemplateSpell):
            spell: TemplateSpell
            res = None
            if castable:
                res = await self.get_castable_cards_by_template(spell, enchant_bonus)
            else:
                res = await self.get_cards_by_template(spell, enchant_bonus)

            if only_enchantable:
                res = [c for c in res if await is_enchantable(c)]
            if only_enchants:
                res = [c for c in res if await _is_enchant(c)]

            if len(res) > 0:
                if multi:
                    return res
                return res[0]
            return None
        else:
            raise NotImplementedError("Unknown spell config type")

    async def disc_on_target(self, targ: CombatCard):
        pre_discard_count = await self.get_num_card_windows()
        await targ.discard()
        if not await self._wait_for_card_count_change(pre_discard_count):
            logger.warning("A discard did not leave the hand within %.0f s", HAND_CHANGE_TIMEOUT)
            return
        self.turn_acted = True
        self.cur_card_count -= 1

    async def try_get_config_target(self, target: TargetData) -> Union[bool, Optional[CombatMember]]:
        ttype = None
        data = None
        if target is not None:
            ttype = target.target_type
            data = target.extra_data
        else:
            return None

        if ttype is TargetType.type_boss:
            boss = await self.get_boss_or_none()
            if boss and await self._is_alive(boss) and await self._is_targetable(boss):
                return boss
        elif ttype is TargetType.type_self:
            return await self.get_client_member()
        elif ttype is TargetType.type_aoe:
            return None
        elif ttype is TargetType.type_enemy:
            if data is None:
                if enemy := await self.get_nth_enemy_or_none(0):
                    return enemy
            else:
                if enemy := await self.get_nth_enemy_or_none(data):
                    return enemy
        elif ttype is TargetType.type_ally:
            if data is None:
                if ally := await self.get_nth_ally_or_none(0):
                    return ally
            else:
                if ally := await self.get_nth_ally_or_none(data):
                    return ally
        elif ttype is TargetType.type_enemies:
            enemies = await self.get_targetable_enemies()
            return enemies if enemies else False
        elif ttype is TargetType.type_allies:
            allies = [await self.get_client_member()] + await self.get_allies()
            return allies if allies else False
        elif ttype is TargetType.type_named:
            if target.is_literal:
                if res := await self.get_member_named(data):
                    return res
            if res := await self.get_member_vaguely_named(data):
                return res
        elif ttype is TargetType.type_spell:
            #if type(data) is list:
            #    res = []
            #    for item in data:
            #        #if card := await self.try_get_spell(spell=item, castable=False):
            #        res.append(item)
            #    return res
            #else:
            return data
                #if res := await self.try_get_spell(spell=data, castable=False):
                #    return res
                #else:
                #    return None
        elif ttype is TargetType.type_select:
            members = []
            if isinstance(data, list):
                for sub in data:
                    res = await self.try_get_config_target(sub)
                    #if isinstance(sub, tuple):
                    #    sub_type, sub_extra = sub
                    #    print(sub_type)
                    #    print(sub_extra)
                    #    res = await self.try_get_config_target(TargetData(sub_type, sub_extra))
                    #else:
                    #    res = await self.try_get_config_target(TargetData(sub))
                    if res:
                        #if isinstance(res, list):
                        #    members.extend(res)
                        #else:
                        members.append(res)
            return members if members else False

        return False

    async def resolve_condition_target(self, cond_target: ConditionTarget) -> Union[Optional[CombatMember], List[CombatMember]]:
        ttype = cond_target.target_type
        index = cond_target.index
        if ttype is TargetType.type_self:
            return await self.get_client_member()
        elif ttype is TargetType.type_boss:
            return await self.get_boss_or_none()
        elif ttype is TargetType.type_enemy:
            return await self.get_nth_enemy_or_none(index if index is not None else 0)
        elif ttype is TargetType.type_ally:
            return await self.get_nth_ally_or_none(index if index is not None else 0)
        elif ttype is TargetType.type_enemies:
            return await self.get_living_enemies()
        elif ttype is TargetType.type_allies:
            return [await self.get_client_member()] + await self.get_allies()
        return None

    # Predicate-attribute aliases mapped to (category, disposition) pairs. Built
    # from HANGING_CATEGORIES so adding a category there auto-extends predicates,
    # and shared with the parser, which refuses any name not in it or MEMBER_ATTRIBUTES.
    _HANGING_ATTRS = hanging_attributes()

    def _compare(self, actual: float, op: ComparisonOp, val: float) -> bool:
        if op is ComparisonOp.lt:
            return actual < val
        elif op is ComparisonOp.le:
            return actual <= val
        elif op is ComparisonOp.gt:
            return actual > val
        elif op is ComparisonOp.ge:
            return actual >= val
        elif op is ComparisonOp.eq:
            return actual == val
        elif op is ComparisonOp.ne:
            return actual != val
        return False

    async def _read_member_attr(self, member: CombatMember, condition: Condition) -> Optional[float]:
        # Check for hanging effect pseudo-attributes first
        if condition.attribute in self._HANGING_ATTRS:
            category, disposition = self._HANGING_ATTRS[condition.attribute]
            return float(await self._count_member_hanging(member, category, disposition))

        # The parser refuses any other name, but a Condition built in code isn't parsed.
        if condition.attribute not in MEMBER_ATTRIBUTES:
            return None
        actual = await getattr(member, condition.attribute)()
        if condition.is_percent:
            max_name = MEMBER_ATTRIBUTES[condition.attribute]
            if max_name is None:
                return None
            max_fn = getattr(member, max_name)
            max_val = await max_fn()
            if max_val == 0:
                return None
            actual = (actual / max_val) * 100
        return float(actual)

    #: What `deck.<attr>` can read. The parser refuses any other name.
    _DECK_ATTRS = DECK_ATTRIBUTES

    async def _evaluate_deck_condition(self, condition: Condition) -> bool:
        """`?(deck.remaining >= 2)`. A percentage has nothing to be a share of."""
        if condition.attribute not in self._DECK_ATTRS or condition.is_percent:
            _dbg(f"[COND-DBG] unsupported deck condition: {condition}")
            return False
        value = await self.deck_remaining()
        result = self._compare(float(value), condition.op, condition.value)
        _dbg(f"[COND-DBG] evaluate_condition: deck.remaining={value} {condition.op.value} {condition.value} -> {result}")
        return result

    async def evaluate_condition(self, condition) -> bool:
        # AllCondition: short-circuit AND over its clauses.
        if isinstance(condition, AllCondition):
            for clause in condition.clauses:
                if not await self.evaluate_condition(clause):
                    return False
            return True
        try:
            if condition.target.target_type is TargetType.type_deck:
                return await self._evaluate_deck_condition(condition)
            target = await self.resolve_condition_target(condition.target)
            if target is None:
                _dbg(f"[COND-DBG] evaluate_condition: target is None for {condition}")
                return False

            agg = condition.target.aggregation

            # Single member (no aggregation)
            if agg is None:
                if isinstance(target, list):
                    return False
                val = await self._read_member_attr(target, condition)
                if val is None:
                    _dbg(f"[COND-DBG] evaluate_condition: attr read returned None for {condition}")
                    return False
                result = self._compare(val, condition.op, condition.value)
                _dbg(f"[COND-DBG] evaluate_condition: {condition.attribute}={val} {condition.op.value} {condition.value} -> {result}")
                return result

            # Group aggregation
            members = target if isinstance(target, list) else [target]
            if not members:
                return False

            if agg is AggregationMode.agg_any:
                for m in members:
                    val = await self._read_member_attr(m, condition)
                    if val is not None and self._compare(val, condition.op, condition.value):
                        return True
                return False

            elif agg is AggregationMode.agg_all:
                for m in members:
                    val = await self._read_member_attr(m, condition)
                    if val is None or not self._compare(val, condition.op, condition.value):
                        return False
                return True

            elif agg is AggregationMode.agg_avg:
                total = 0.0
                count = 0
                for m in members:
                    val = await self._read_member_attr(m, condition)
                    if val is not None:
                        total += val
                        count += 1
                if count == 0:
                    return False
                return self._compare(total / count, condition.op, condition.value)

            return False
        except Exception as e:
            _dbg(f"[COND-DBG] evaluate_condition EXCEPTION: {type(e).__name__}: {e}")
            return False

    async def _get_member_index(self, member: CombatMember) -> Optional[int]:
        members = await self.get_members()
        for i, m in enumerate(members):
            if await m.owner_id() == await member.owner_id():
                return i
        return None

    _HANGING_TYPE_LISTS = {
        HangingEffectType.charm:     charm_effect_types,
        HangingEffectType.ward:      ward_effect_types,
        HangingEffectType.over_time: over_time_effect_types,
    }

    async def _hanging_conversion_satisfied(self, conv: HangingConversionSpellEffect) -> bool:
        """Check whether a HangingConversionSpellEffect's requirements are met
        against the caster's hanging effects (the conversion source)."""
        try:
            eff_type = await conv.hanging_effect_type()
            min_n = await conv.min_effect_count()
            max_n = await conv.max_effect_count()

            caster = await self.get_client_member()
            participant = await caster.get_participant()
            hanging = await participant.hanging_effects()

            if eff_type is HangingEffectType.any:
                count = len(hanging)
            elif eff_type is HangingEffectType.specific:
                specific = await conv.specific_effect_types()
                count = 0
                for h in hanging:
                    if (await h.effect_type()) in specific:
                        count += 1
            else:
                type_list = self._HANGING_TYPE_LISTS.get(eff_type, [])
                count = 0
                for h in hanging:
                    if (await h.effect_type()) in type_list:
                        count += 1

            satisfied = min_n <= count <= max_n
            _dbg(f"[REQ-DBG] hanging_conversion: type={eff_type}, count={count}, range=[{min_n},{max_n}] -> {satisfied}")
            return satisfied
        except Exception as e:
            _dbg(f"[REQ-DBG] hanging_conversion EXCEPTION: {type(e).__name__}: {e}")
            return False

    async def _inspect_deck_once(self):
        """One-shot dump of every card's full effect tree to verify field semantics
        (especially HangingConversionSpellEffect.apply_to_effect_source). Runs once
        per SprintyCombat instance so it appears at the first round of each fight."""
        if not _DEBUG:
            return
        if getattr(self, "_did_deck_inspect", False):
            return
        self._did_deck_inspect = True
        try:
            cards = await self.get_cards()
            _dbg(f"[INSPECT] === DECK DUMP ({len(cards)} cards) ===")
            for ci, card in enumerate(cards):
                name = await card.name()
                effects = await card.get_spell_effects()
                _dbg(f"[INSPECT] [{ci}] {name} (top-level effects: {len(effects)})")
                for ei, eff in enumerate(effects):
                    await self._dump_effect(eff, depth=1, idx=ei)
            _dbg(f"[INSPECT] === END DECK DUMP ===")
        except Exception as e:
            _dbg(f"[INSPECT] EXCEPTION: {type(e).__name__}: {e}")

    async def _dump_effect(self, eff, depth: int, idx: int):
        pad = "  " * depth
        klass = type(eff).__name__
        try:
            etype = await eff.effect_type()
        except Exception:
            etype = "?"
        try:
            etarget = await eff.effect_target()
        except Exception:
            etarget = "?"
        try:
            edisp = await eff.disposition()
        except Exception:
            edisp = "?"
        header = f"{pad}[{idx}] {klass} type={etype} target={etarget} disposition={edisp}"

        if isinstance(eff, HangingConversionSpellEffect):
            try:
                het = await eff.hanging_effect_type()
                min_n = await eff.min_effect_count()
                max_n = await eff.max_effect_count()
                from_src = await eff.apply_to_effect_source()
                not_dmg = await eff.not_damage_type()
                spec = await eff.specific_effect_types()
                outputs = await eff.output_effect()
                print(header)
                print(f"{pad}  HangingConversion: hanging_type={het} count_range=[{min_n},{max_n}] apply_to_effect_source={from_src} not_damage_type={not_dmg} specific={spec} outputs={len(outputs)}")
                for oi, o in enumerate(outputs):
                    await self._dump_effect(o, depth + 2, oi)
            except Exception as e:
                print(f"{header}  <conversion read error: {type(e).__name__}: {e}>")
            return

        if isinstance(eff, ConditionalSpellEffect):
            try:
                elements = await eff.elements()
                print(f"{header}  Conditional: {len(elements)} branches")
                for bi, elem in enumerate(elements):
                    reqs = await elem.reqs()
                    req_items = await reqs.requirements()
                    elem_eff = await elem.effect()
                    print(f"{pad}    Branch[{bi}]: {len(req_items)} reqs")
                    for ri, r in enumerate(req_items):
                        await self._dump_requirement(r, ri, pad + "      ")
                    print(f"{pad}      output:")
                    await self._dump_effect(elem_eff, depth + 4, 0)
            except Exception as e:
                print(f"{header}  <conditional read error: {type(e).__name__}: {e}>")
            return

        if isinstance(eff, CompoundSpellEffect):
            try:
                sub = await eff.effects_list()
                print(f"{header}  Compound: {len(sub)} sub-effects")
                for si, s in enumerate(sub):
                    await self._dump_effect(s, depth + 2, si)
            except Exception as e:
                print(f"{header}  <compound read error: {type(e).__name__}: {e}>")
            return

        print(header)

    async def _dump_requirement(self, req, idx: int, pad: str):
        klass = type(req).__name__
        fields = []
        for fname in ("apply_not", "operator", "disposition", "target_type",
                      "min_count", "max_count", "min_pips", "max_pips",
                      "min_percent", "max_percent", "magic_school_name"):
            if hasattr(req, fname):
                try:
                    v = await getattr(req, fname)()
                    fields.append(f"{fname}={v}")
                except Exception:
                    pass
        print(f"{pad}Req[{idx}]: {klass} {' '.join(fields)}")

    # Recognized as "hanging-driven" branches for the strict-branch check in
    # card_requirements_met. ReqHangingAura._evaluate always returns False for
    # now, so aura branches are recognized as hanging conditionals but never
    # satisfy req_met until evaluation lands.
    _HANGING_REQ_CLASSES = tuple(
        v[1] for v in HANGING_CATEGORIES.values() if v[1] is not None
    )

    @staticmethod
    async def _branch_has_positive_hanging_req(req_items: list) -> bool:
        """A branch counts as a 'bonus' branch only if it has at least one
        non-negated hanging requirement. Negated reqs (apply_not=True) describe
        the absence-of-bonus fallback path, not the bonus itself."""
        for r in req_items:
            if not isinstance(r, SprintyCombat._HANGING_REQ_CLASSES):
                continue
            try:
                if not await r.apply_not():
                    return True
            except Exception:
                continue
        return False

    async def card_requirements_met(self, card: CombatCard, target_member: Optional[CombatMember]) -> bool:
        """Plain `req_met` predicate (strict): card must have at least one
        currently-active hanging-driven bonus to pass. Cards with no
        hanging-driven effects (e.g. plain damage spells like Supernova) FAIL
        req_met — they fall through to a plain `any<damage>` line. Default /
        non-hanging conditional branches (school checks, pip checks, etc.) don't
        count; only branches with a non-negated hanging requirement do."""
        try:
            card_name = await card.name()
            effects = await card.get_spell_effects()
            saw_relevant = False
            for effect in effects:
                if isinstance(effect, HangingConversionSpellEffect):
                    saw_relevant = True
                    if await self._hanging_conversion_satisfied(effect):
                        _dbg(f"[REQ-DBG] card_requirements_met: card={card_name} -> True (hanging conversion satisfied)")
                        return True
                    continue

                if not isinstance(effect, ConditionalSpellEffect):
                    continue

                target_idx = 0
                if target_member is not None:
                    idx = await self._get_member_index(target_member)
                    if idx is not None:
                        target_idx = idx
                data = {"combat": self, "target_idx": target_idx}

                for element in await effect.elements():
                    req_list = await element.reqs()
                    try:
                        req_items = await req_list.requirements()
                    except Exception as e:
                        # Wizwalker can't promote some requirement classes yet
                        # (e.g. ReqHangingAura). Skip this branch — it neither
                        # satisfies nor disqualifies the card.
                        _dbg(f"[REQ-DBG] card_requirements_met: card={card_name} branch skipped ({type(e).__name__}: {e})")
                        continue
                    if not await self._branch_has_positive_hanging_req(req_items):
                        continue  # ignore fallback branches and non-hanging conditionals
                    saw_relevant = True
                    try:
                        is_met = await req_list._evaluate(data)
                    except Exception as e:
                        _dbg(f"[REQ-DBG] card_requirements_met: card={card_name} branch eval skipped ({type(e).__name__}: {e})")
                        continue
                    if is_met:
                        _dbg(f"[REQ-DBG] card_requirements_met: card={card_name} -> True (hanging-conditional branch met)")
                        return True

            if not saw_relevant:
                _dbg(f"[REQ-DBG] card_requirements_met: card={card_name} -> False (no hanging-driven effects, strict mode)")
                return False
            _dbg(f"[REQ-DBG] card_requirements_met: card={card_name} -> False (no hanging bonus active)")
            return False
        except Exception as e:
            _dbg(f"[REQ-DBG] card_requirements_met EXCEPTION: {type(e).__name__}: {e}")
            return False

    # Category lookup tables derived from the registry — adding a category in
    # combat_api.HANGING_CATEGORIES auto-extends these. None values are kept so
    # callers can distinguish "category unsupported on this path" from
    # "category not present at all" via .get().
    # Union of every category's hanging-applying SpellEffects, used by the echo
    # matcher to decide whether a branch's output effect is "applies a hanging".
    # Includes auras explicitly since they're not in HANGING_CATEGORIES yet.
    _ALL_HANGING_EFFECTS = (
        set(charm_effect_types) | set(ward_effect_types)
        | set(over_time_effect_types) | set(aura_effect_types)
    )

    _CATEGORY_TO_LIST      = {k: v[0] for k, v in HANGING_CATEGORIES.items()}
    _CATEGORY_TO_REQ_CLASS = {k: v[1] for k, v in HANGING_CATEGORIES.items()}
    _CATEGORY_TO_HET       = {k: v[2] for k, v in HANGING_CATEGORIES.items()}
    _CATEGORY_TO_SWAP      = {k: v[4] for k, v in HANGING_CATEGORIES.items()}

    @classmethod
    def _resolve_verb_sides(cls, spec: Union["GambitSpec", "ClearSpec", "EchoSpec"]) -> List[Tuple[str, HangingDisposition]]:
        """Return the list of (side, required_disposition) tuples that satisfy
        the verb. side is 'caster' or 'target'. The disposition baked into the
        hanging type pins which half of the verb's two-sided definition matches;
        an unspecified disposition covers both halves.

        Verb tables (source side the spell reads to fire its bonus):
          gambit: caster-beneficial OR target-harmful   (consume good or strip bad)
          clear:  caster-harmful   OR target-beneficial (cleanse self or strip buff)
          echo:   target-beneficial OR target-harmful   (mirror enemy effect to self)
        """
        _, disp = hanging_type_info(spec.hanging_type)
        if isinstance(spec, EchoSpec):
            if disp is None:
                return [("target", HangingDisposition.beneficial),
                        ("target", HangingDisposition.harmful)]
            return [("target", disp)]
        is_gambit = isinstance(spec, GambitSpec)
        if disp is None:
            if is_gambit:
                return [("caster", HangingDisposition.beneficial),
                        ("target", HangingDisposition.harmful)]
            return [("caster", HangingDisposition.harmful),
                    ("target", HangingDisposition.beneficial)]
        if is_gambit:
            if disp == HangingDisposition.beneficial:
                return [("caster", HangingDisposition.beneficial)]
            return [("target", HangingDisposition.harmful)]
        # Clear
        if disp == HangingDisposition.beneficial:
            return [("target", HangingDisposition.beneficial)]
        return [("caster", HangingDisposition.harmful)]

    async def _count_member_hanging(self, member: CombatMember, category: str, disposition: Optional[HangingDisposition]) -> int:
        """How many of a category's effects ('charms', 'wards', 'over_time', 'auras')
        hang on `member`, on `disposition`'s side, or on either side for None.

        What a condition such as `ally(last).harmful_charms` counts, and what a
        gambit or clear verb reads. Which side an effect is on is
        `_effect_disposition`'s call; one it can't tell counts for either.

        Auras live in their own list. A side holds one at a time, but
        `aura_effects()` gives one entry per effect of it (Punishment's five), so an
        aura counts 0 or 1 and is judged whole, by `_aura_disposition`.
        """
        type_list = self._CATEGORY_TO_LIST[category]
        participant = await member.get_participant()
        if category == "auras":
            effects = [e for e in await participant.aura_effects() if await e.effect_type() in type_list]
            if not effects:
                count = 0
            elif disposition is None:
                count = 1
            else:
                side = await self._aura_disposition(effects)
                count = 1 if side in (HangingDisposition.both, disposition) else 0
        else:
            count = 0
            for effect in await participant.hanging_effects():
                etype = await effect.effect_type()
                if etype not in type_list:
                    continue
                if disposition is not None:
                    side = await self._effect_disposition(effect, etype)
                    if side not in (HangingDisposition.both, disposition):
                        continue
                count += 1
        _dbg(f"[COND-DBG] _count_member_hanging: category={category}, disposition={disposition}, matched={count}")
        return count

    #: Effect types whose side their type alone decides, whatever their param.
    _FIXED_DISPOSITION = {
        SpellEffects.damage_over_time: HangingDisposition.harmful,
        SpellEffects.heal_over_time: HangingDisposition.beneficial,
    }

    @classmethod
    async def _effect_disposition(cls, effect, effect_type: SpellEffects) -> HangingDisposition:
        """Whether a hanging effect helps or hurts whoever holds it.

        Not by its own `disposition`, which reads `both` on a blade as on a weakness:
        `harmful_charms` counted a hitter's blade, so a Purge waiting on a debuff
        was cast on every bladed hitter. A damage or heal over time says by its
        type, and a modifier by the sign of its param, as `_HOLDER_SIGN` reads it: a
        blade and a weakness are both `modify_outgoing_damage`, at + and -. Only an
        effect neither tells (a school conversion, a param of 0) is left to its
        `disposition`, where `both` counts for either side.
        """
        fixed = cls._FIXED_DISPOSITION.get(effect_type)
        if fixed is not None:
            return fixed
        sign = cls._HOLDER_SIGN.get(effect_type)
        if sign is not None:
            value = sign * await effect.effect_param()
            if value > 0:
                return HangingDisposition.beneficial
            if value < 0:
                return HangingDisposition.harmful
        return await effect.disposition()

    @classmethod
    async def _aura_disposition(cls, effects) -> HangingDisposition:
        """Whether an aura, given as its effects, helps or hurts whoever holds it.

        By its strongest effect, as `_aura_value` reads it, so Frenzy, +40% outgoing
        and +30% incoming, is a beneficial aura. One with no signed effect is left to
        its effects' `disposition`: the first that isn't `both`, else `both`.
        """
        value = await cls._aura_value(effects)
        if value > 0:
            return HangingDisposition.beneficial
        if value < 0:
            return HangingDisposition.harmful
        for effect in effects:
            side = await effect.disposition()
            if side != HangingDisposition.both:
                return side
        return HangingDisposition.both

    async def _conversion_matches_verb(
        self,
        conv: HangingConversionSpellEffect,
        target_member: Optional[CombatMember],
        spec: Union[GambitSpec, ClearSpec, EchoSpec],
    ) -> bool:
        """A HangingConversionSpellEffect matches Gambit/Clear if:
        - its category aligns with spec's category, AND
        - at least one of the verb's resolved (side, disposition) pairs has
          >= max(spec.min_count, spell_min) matching hanging effects.
        We scan resolved sides directly because `apply_to_effect_source` doesn't
        reliably identify the consumed-from side (verified empirically — Novus
        Storm has apply_to_effect_source=False but consumes caster's charms)."""
        category, _ = hanging_type_info(spec.hanging_type)
        het = await conv.hanging_effect_type()
        target_het = self._CATEGORY_TO_HET.get(category)  # may be None for new categories
        category_list = self._CATEGORY_TO_LIST[category]

        if het is HangingEffectType.any:
            pass
        elif het is HangingEffectType.specific:
            specific = await conv.specific_effect_types()
            if not any(t in category_list for t in specific):
                return False
        elif target_het is None or het is not target_het:
            # No HET shorthand for this category (or it doesn't match) — only the
            # specific/any paths above can satisfy. Fall through as no-match.
            return False

        threshold = max(spec.min_count, await conv.min_effect_count())
        caster = await self.get_client_member()
        for side, disp in self._resolve_verb_sides(spec):
            member = caster if side == "caster" else target_member
            if member is None:
                continue
            if await self._count_member_hanging(member, category, disp) >= threshold:
                return True
        return False

    async def _conditional_branch_matches_verb(
        self,
        req_items: list,
        spec: Union[GambitSpec, ClearSpec, EchoSpec],
    ) -> bool:
        """A ConditionalSpellEffect branch matches Gambit/Clear if it contains a
        hanging requirement of the matching category whose (target_type,
        disposition) aligns with one of the verb's resolved sides."""
        from wizwalker.memory.memory_objects.enums import RequirementTarget
        category, _ = hanging_type_info(spec.hanging_type)
        req_class = self._CATEGORY_TO_REQ_CLASS.get(category)
        if req_class is None:
            return False  # No wizwalker requirement class for this category yet.
        sides = self._resolve_verb_sides(spec)

        for r in req_items:
            if not isinstance(r, req_class):
                continue
            try:
                if await r.apply_not():
                    continue
                disp = await r.disposition()
                tgt = await r.target_type()
            except Exception:
                continue
            req_side = "caster" if tgt == RequirementTarget.caster else "target"
            for side, want_disp in sides:
                if side != req_side:
                    continue
                if disp == HangingDisposition.both or disp == want_disp:
                    return True
        return False

    async def _branch_output_applies_hanging_to_self(self, branch_effect, depth: int = 0) -> bool:
        """Walk a ConditionalSpellEffect branch's output effect (recursing
        Compound/EffectList wrappers) and return True if any leaf has
        effect_type in a hanging category and effect_target == self. This is
        the echo signature: read enemy hang -> apply hang to caster."""
        if depth > 8:
            return False
        cls = type(branch_effect)
        if issubclass(cls, CompoundSpellEffect):
            for sub in await branch_effect.effects_list():
                if await self._branch_output_applies_hanging_to_self(sub, depth + 1):
                    return True
            return False
        if issubclass(cls, ConditionalSpellEffect):
            for elem in await branch_effect.elements():
                if await self._branch_output_applies_hanging_to_self(await elem.effect(), depth + 1):
                    return True
            return False
        try:
            etype = await branch_effect.effect_type()
            etarget = await branch_effect.effect_target()
        except Exception:
            return False
        return etype in self._ALL_HANGING_EFFECTS and etarget == EffectTarget.self

    async def card_matches_gambit_or_clear(
        self,
        card: CombatCard,
        target_member: Optional[CombatMember],
        spec: Union[GambitSpec, ClearSpec, EchoSpec],
    ) -> bool:
        """Returns True iff the card has at least one currently-active bonus
        matching the Gambit/Clear verb + hanging type + minimum count."""
        verb = "gambit" if isinstance(spec, GambitSpec) else ("clear" if isinstance(spec, ClearSpec) else "echo")
        try:
            card_name = await card.name()
            effects = await card.get_spell_effects()
            for effect in effects:
                if isinstance(effect, HangingConversionSpellEffect):
                    if await self._conversion_matches_verb(effect, target_member, spec):
                        _dbg(f"[REQ-DBG] {verb}({spec.hanging_type.value},{spec.min_count}): card={card_name} -> True (hanging conversion)")
                        return True
                    continue
                if not isinstance(effect, ConditionalSpellEffect):
                    continue

                target_idx = 0
                if target_member is not None:
                    idx = await self._get_member_index(target_member)
                    if idx is not None:
                        target_idx = idx
                data = {"combat": self, "target_idx": target_idx}

                for element in await effect.elements():
                    req_list = await element.reqs()
                    try:
                        req_items = await req_list.requirements()
                    except Exception as e:
                        # Unknown requirement class (e.g. ReqHangingAura before
                        # wizwalker grows it). Skip the branch — neither match
                        # nor disqualify.
                        _dbg(f"[REQ-DBG] {verb}: card={card_name} branch skipped ({type(e).__name__}: {e})")
                        continue
                    if not await self._conditional_branch_matches_verb(req_items, spec):
                        continue
                    try:
                        is_met = await req_list._evaluate(data)
                    except Exception as e:
                        _dbg(f"[REQ-DBG] {verb}: card={card_name} branch eval skipped ({type(e).__name__}: {e})")
                        continue
                    if not is_met:
                        continue
                    if not await self._verb_count_satisfied(req_items, target_member, spec):
                        continue
                    # Echo additionally requires the branch's output to apply a
                    # hanging-category effect to caster (read-target/apply-self).
                    if isinstance(spec, EchoSpec):
                        try:
                            branch_eff = await element.effect()
                        except Exception as e:
                            _dbg(f"[REQ-DBG] echo: card={card_name} branch effect read failed ({type(e).__name__}: {e})")
                            continue
                        if not await self._branch_output_applies_hanging_to_self(branch_eff):
                            _dbg(f"[REQ-DBG] echo({spec.hanging_type.value}): card={card_name} branch req matched but output does not apply hanging to self")
                            continue
                    _dbg(f"[REQ-DBG] {verb}({spec.hanging_type.value},{spec.min_count}): card={card_name} -> True (conditional)")
                    return True
            _dbg(f"[REQ-DBG] {verb}({spec.hanging_type.value},{spec.min_count}): card={card_name} -> False")
            return False
        except Exception as e:
            _dbg(f"[REQ-DBG] {verb} EXCEPTION: {type(e).__name__}: {e}")
            return False

    async def _verb_count_satisfied(
        self,
        req_items: list,
        target_member: Optional[CombatMember],
        spec: Union[GambitSpec, ClearSpec, EchoSpec],
    ) -> bool:
        """For a branch already known to match the verb, verify the actual count
        on the appropriate member meets spec.min_count."""
        from wizwalker.memory.memory_objects.enums import RequirementTarget
        category, _ = hanging_type_info(spec.hanging_type)
        req_class = self._CATEGORY_TO_REQ_CLASS.get(category)
        if req_class is None:
            return False
        sides = self._resolve_verb_sides(spec)
        caster = await self.get_client_member()

        for r in req_items:
            if not isinstance(r, req_class):
                continue
            try:
                if await r.apply_not():
                    continue
                disp = await r.disposition()
                tgt = await r.target_type()
            except Exception:
                continue
            req_side = "caster" if tgt == RequirementTarget.caster else "target"
            for side, want_disp in sides:
                if side != req_side:
                    continue
                if disp != HangingDisposition.both and disp != want_disp:
                    continue
                member = caster if side == "caster" else target_member
                if member is None:
                    continue
                if await self._count_member_hanging(member, category, want_disp) >= spec.min_count:
                    return True
        return False

    async def card_matches_swap(self, card: CombatCard, spec: SwapSpec) -> bool:
        """Match cards whose top-level effect is a swap of the requested
        category+disposition. Swap effects are plain SpellEffects values
        (swap_charm/swap_ward/swap_over_time) carrying a HangingDisposition;
        unlike gambit/clear, they aren't wrapped in conditionals."""
        category, want_disp = hanging_type_info(spec.hanging_type)
        target_eff = self._CATEGORY_TO_SWAP.get(category)
        if target_eff is None:
            return False
        try:
            card_name = await card.name()
            for effect in await card.get_spell_effects():
                try:
                    etype = await effect.effect_type()
                except Exception:
                    continue
                if etype is not target_eff:
                    continue
                try:
                    disp = await effect.disposition()
                except Exception:
                    continue
                if want_disp is not None and disp != HangingDisposition.both and disp != want_disp:
                    continue
                _dbg(f"[REQ-DBG] swap({spec.hanging_type.value},{spec.min_count}): card={card_name} -> True (effect_type={etype}, disposition={disp})")
                return True
            _dbg(f"[REQ-DBG] swap({spec.hanging_type.value},{spec.min_count}): card={card_name} -> False")
            return False
        except Exception as e:
            _dbg(f"[REQ-DBG] swap EXCEPTION: {type(e).__name__}: {e}")
            return False

    async def _landing_members(self, effect_target: EffectTarget, target) -> List[CombatMember]:
        """Who an effect of a card cast at `target` ends up hanging on.

        A team effect lands on every living member of that side, whoever the move
        names; a self effect on the caster; anything else on the move's target.
        Empty when that can't be told, as for a single-target effect cast `@ aoe`.
        """
        if effect_target in (EffectTarget.enemy_team, EffectTarget.enemy_team_all_at_once):
            return await self.get_living_enemies()
        if effect_target in (EffectTarget.friendly_team, EffectTarget.friendly_team_all_at_once):
            return [m for m in await self.get_team() if await self._is_alive(m)]
        if effect_target is EffectTarget.self:
            return [await self.get_client_member()]
        if isinstance(target, list):
            return [m for m in target if not isinstance(m, Spell)]
        if target is None or isinstance(target, Spell):
            return []
        return [target]

    @staticmethod
    async def _hanging_ids(member: CombatMember) -> Set[Tuple[int, int]]:
        """(spell template id, enchant template id) of every effect hanging on a member.

        An effect that can't be read is left out, so it matches nothing: a card is
        never held back by what couldn't be seen, as an unreadable flag never is.
        """
        ids = set()
        try:
            participant = await member.get_participant()
            effects = list(await participant.hanging_effects()) + list(await participant.aura_effects())
        except Exception as e:
            _dbg(f"[REQ-DBG] stacks: hanging effects unreadable ({type(e).__name__}: {e})")
            return ids
        for effect in effects:
            try:
                spell_id = await effect.spell_template_id()
                enchant_id = await effect.enchantment_spell_template_id()
            except Exception as e:
                _dbg(f"[REQ-DBG] stacks: a hanging effect unreadable ({type(e).__name__}: {e})")
                continue
            ids.add((spell_id, 0 if await _is_protected(effect) else enchant_id))
        return ids

    #: The kinds of effect that hang and whose copies don't add up: blades,
    #: weaknesses, shields, traps and auras. A drawback such as the trap a Feint
    #: leaves on its caster is none of these, so it is never what decides.
    _STACKING_KINDS = (
        SpellType.type_blade, SpellType.type_charm, SpellType.type_ward,
        SpellType.type_trap, SpellType.type_aura, SpellType.type_harmful_aura,
    )

    async def would_stack(self, card: CombatCard, target, enchant=None) -> bool:
        """Whether casting `card` at `target` adds to what already hangs there.

        Two effects with the same spell template id and the same enchant template id
        don't stack, whoever cast them; the same spell with another enchant, or none,
        does. `enchant` is the card the move's own `[...]` would fuse in, which counts
        when the card can still take it. A card stacks when any of its buffs, traps,
        charms, wards or auras would land on some member that lacks it, so a mass trap
        stacks while one living enemy is without it. A card that leaves none of those
        has nothing to duplicate, and passes.

        A protecting enchant (Aegis, Indemnity) is the exception: the game stacks its
        buff as the plain spell's, so it counts as no enchant. In game the enchant's id
        rides on the card and on the hanging effect both, each read `protected`.
        """
        try:
            spell_id = await card.template_id()
            enchant_id = await (await card.get_graphical_spell()).enchantment()
            effects = await get_inner_card_effects(card)
            if enchant is not None and not isinstance(enchant, str) and await is_enchantable(card):
                enchant_id = 0 if await _is_protecting_enchant(enchant) else await enchant.template_id()
            elif enchant_id and any([await _is_protected(e) for e in effects]):
                enchant_id = 0
        except Exception as e:
            _dbg(f"[REQ-DBG] stacks: card unreadable, passing it ({type(e).__name__}: {e})")
            return True

        held: Dict[int, Set[Tuple[int, int]]] = {}
        saw_any = False
        for effect in effects:
            # Read once for all six kinds, and the landing: it was read seven times
            facts = await read_effect_facts(effect)
            if not any(facts_satisfy(facts, kind) is ReqSatisfaction.true for kind in self._STACKING_KINDS):
                continue
            saw_any = True
            members = await self._landing_members(facts.target, target)
            if not members:
                return True
            for member in members:
                if id(member) not in held:
                    held[id(member)] = await self._hanging_ids(member)
                if (spell_id, enchant_id) not in held[id(member)]:
                    return True
        return not saw_any

    #: How a modifier's param reads for whoever holds it, aura, charm or ward: positive
    #: helps the holder. More incoming damage hurts (a trap), less helps (a shield);
    #: more outgoing damage or healing helps (a blade), less hurts (a weakness).
    _HOLDER_SIGN = {
        SpellEffects.modify_incoming_damage: -1,
        SpellEffects.modify_incoming_damage_flat: -1,
        SpellEffects.modify_incoming_damage_over_time: -1,
        SpellEffects.modify_incoming_armor_piercing: -1,
        SpellEffects.modify_outgoing_damage: 1,
        SpellEffects.modify_outgoing_damage_flat: 1,
        SpellEffects.modify_outgoing_armor_piercing: 1,
        SpellEffects.modify_outgoing_heal: 1,
        SpellEffects.modify_outgoing_heal_flat: 1,
        SpellEffects.modify_incoming_heal: 1,
        SpellEffects.modify_incoming_heal_flat: 1,
        SpellEffects.modify_incoming_heal_over_time: 1,
    }

    @classmethod
    async def _aura_value(cls, effects) -> int:
        """What an aura is worth to whoever holds it: its strongest effect, signed.

        Positive helps the holder. Only the strongest effect counts, as a buff's
        best effect does in `spell_ranking`: Typhoon Attenuate's +35% Death and +35%
        Storm on a boss read -35, and Frenzy's +40% outgoing and +30% incoming read
        +40, so Frenzy counts as the positive aura it is. Zero for no effects.
        """
        best = 0
        for effect in effects:
            sign = cls._HOLDER_SIGN.get(await effect.effect_type(), 0)
            value = sign * await effect.effect_param()
            if abs(value) > abs(best):
                best = value
        return best

    async def would_replace(self, card: CombatCard, target) -> bool:
        """Whether the aura `card` leaves is better for the caster's side than the
        aura its landing participant already holds.

        A participant holds one aura, and a new one replaces it, so a negative aura
        replaces a boss's own Frenzy and a stronger negative one replaces a weaker.
        Both auras are read for our side: what helps an enemy counts against us. A
        card that leaves no aura, an aura that can't be read and a landing that can't
        be told all pass, as `stacks` lets through what it can't see.
        """
        try:
            effects = await get_inner_card_effects(card)
            auras = []
            aura_target = None
            for effect in effects:
                facts = await read_effect_facts(effect)
                if any(facts_satisfy(facts, kind) is ReqSatisfaction.true
                       for kind in (SpellType.type_aura, SpellType.type_harmful_aura)):
                    auras.append(effect)
                    if aura_target is None:
                        aura_target = facts.target
            if not auras:
                return True
            on_enemy = aura_target in enemy_targets
            members = await self._landing_members(aura_target, target)
            ours = -1 if on_enemy else 1
            card_value = ours * await self._aura_value(auras)
        except Exception as e:
            _dbg(f"[REQ-DBG] stronger: card unreadable, passing it ({type(e).__name__}: {e})")
            return True
        if not members:
            return True
        for member in members:
            try:
                held = await (await member.get_participant()).aura_effects()
                held_value = ours * await self._aura_value(held)
            except Exception as e:
                _dbg(f"[REQ-DBG] stronger: aura unreadable, passing ({type(e).__name__}: {e})")
                return True
            if card_value > held_value:
                return True
        return False

    async def try_execute_config(self, move_config: MoveConfig, willcasted: bool = False) -> bool | Tuple[bool, bool]:
        _dbg(f"[COND-DBG] try_execute_config: condition={move_config.condition}, move={move_config.move}")
        if move_config.condition is not None:
            if not await self.evaluate_condition(move_config.condition):
                self.trace("  condition false: %s", move_config.condition)
                return False

        if type(move_config.move) is list and type(move_config.target) is list:
            success = False
            willcasted = False
            for m, t in zip(move_config.move, move_config.target):
                resp = await self.try_execute_config(MoveConfig(m, t), willcasted=willcasted)
                if resp is RESTART:
                    return RESTART
                if type(resp) is tuple:
                    success, willcasted = resp
                else:
                    success = resp
            return success
        if type(move_config.move.card) is DrawSpell:
            for i in range(move_config.move.card.draw_amount):
                card_count = await self.get_num_card_windows()
                if card_count == 7:
                    break
                if draw_window := await self.get_action_button("Draw"):
                    if await draw_window.is_control_grayed():
                        break
                    await self.draw_button()
                    if not await self._wait_for_card_count_change(card_count):
                        logger.warning("A draw did not reach the hand within %.0f s", HAND_CHANGE_TIMEOUT)
                        break
                    self.turn_acted = True
                    self.cur_card_count += 1
                    await asyncio.sleep(self.config.cast_time*2)

            return True
        # An enchant clause narrows the card pool to cards that can still take
        # an enchant — but only when the clause is mandatory. An *optional*
        # enchant must not exclude an already-enchanted card, or the move casts
        # a weaker bare spell while a stronger enchanted one sits in hand. It
        # must not exclude an item, treasure or cloaked card either: those can
        # never take an enchant, so a narrowed pool drops them outright.
        # Every enchant the parser produces is optional, in either form; the
        # mandatory path is left for a config built in code that asks for it.
        enchant_spec = move_config.move.enchant
        wants_enchant = enchant_spec is not None
        enchant_optional = enchant_is_optional(enchant_spec)
        only_enchantable = wants_enchant and not enchant_optional

        # Looked up before the card is picked so its damage can be weighed
        # against the cards that already carry an enchant. Reused below rather
        # than read a second time.
        enchant_card = None
        enchant_bonus = 0
        if wants_enchant:
            enchant_card = await self.try_get_spell(enchant_spec, only_enchants=False, castable=False)
            if isinstance(enchant_card, CombatCard):
                enchant_bonus = await enchant_damage_bonus(enchant_card)
            if self.tracing:
                found = await self.describe_card(enchant_card) if isinstance(enchant_card, CombatCard) else enchant_card
                self.trace("  the move's enchant %s: %s", enchant_spec, found or "none in hand")

        is_template = isinstance(move_config.move.card, TemplateSpell)
        needs_req_met = is_template and SpellType.type_req_met in move_config.move.card.requirements
        gambit_clear_specs = (
            [r for r in move_config.move.card.requirements if isinstance(r, (GambitSpec, ClearSpec, EchoSpec))]
            if is_template else []
        )
        swap_specs = (
            [r for r in move_config.move.card.requirements if isinstance(r, SwapSpec)]
            if is_template else []
        )
        needs_stacks = is_template and SpellType.type_stacks in move_config.move.card.requirements
        needs_stronger = is_template and SpellType.type_stronger in move_config.move.card.requirements
        needs_post_filter = (
            needs_req_met or needs_stacks or needs_stronger or bool(gambit_clear_specs) or bool(swap_specs)
        )

        target = await self.try_get_config_target(move_config.target)

        if (target == False and move_config.target.target_type in _ENEMY_TARGET_TYPES
                and not await self.get_targetable_enemies()):
            # A planning phase always has an enemy to hit, so a read with none was made
            # while the game rebuilt the combatants: read them again until it is done.
            async def _found(found):
                return found is not False

            again = await self._read_target_again(move_config, until=_found)
            if again is not None:
                target = again

        if target == False:  # Wouldn't want a None to mess it up
            _dbg(f"[MT-DBG] target is False for {move_config.target}")
            self.trace("  no such target: %s", move_config.target)
            return False

        # A card aimed at a spell is itself an enchant or discard, not the cast,
        # so its own lookup takes only enchants: once an earlier slot has fused,
        # a vague name such as `potent` also matches the enchanted card's name.
        aims_at_spell = isinstance(target, Spell) or (
            isinstance(target, list) and bool(target) and all(isinstance(t, Spell) for t in target)
        )

        ttype = move_config.target.target_type if move_config.target else None
        req_t = target[0] if isinstance(target, list) else target
        req_member = req_t if isinstance(req_t, CombatMember) else None

        # When any post-selection filter is active we must iterate candidates
        # so a card whose filter-check fails can be skipped in favor of another
        # castable match (rather than failing the whole clause).
        if needs_post_filter:
            candidates = await self.try_get_spell(
                move_config.move.card, only_enchants=aims_at_spell, only_enchantable=only_enchantable,
                multi=True, enchant_bonus=enchant_bonus,
            )
            if not candidates:
                _dbg(f"[MT-DBG] no candidates for {move_config.move.card}")
                self.trace("  no castable card matches %s", move_config.move.card)
                return False
        else:
            single = await self.try_get_spell(
                move_config.move.card, only_enchants=aims_at_spell, only_enchantable=only_enchantable,
                enchant_bonus=enchant_bonus,
            )
            if single is None:
                _dbg(f"[MT-DBG] cur_card is None for {move_config.move.card}")
                self.trace("  no castable card matches %s", move_config.move.card)
                return False

            if single == "pass":
                if self.held_enchants:
                    # Enchant before giving the turn up: the freed slots refill.
                    self.trace("  pass: running the held enchants first")
                    return RESTART
                self.trace("  pass")
                await self.pass_button()
                return True
            
            if single == "willcast":
                if willcasted:
                    return True
                wnd = await self._get_pet_card_window()

                if await wnd.flags() - WindowFlags.disabled >= 0:
                    return True

                card = CombatCard(self, wnd)
                if await card.is_castable():
                    self._turn_spent = True
                    await card.cast(target)
                    self.turn_acted = True
                    await asyncio.sleep(self.config.cast_time*2)
                    return (True, True)
                return True

            if single == "discard":
                if type(target) is list:
                    for card in target:
                        combat_card = await self.try_get_spell(card, castable=False)
                        if combat_card is not None:
                            await self.disc_on_target(combat_card)
                            await asyncio.sleep(self.config.cast_time*2)
                else:
                    combat_card = await self.try_get_spell(target, castable=False)
                    if combat_card is not None:
                        await self.disc_on_target(combat_card)
                        await asyncio.sleep(self.config.cast_time*2)
                #discard_card = await self.try_get_spell(target, castable=False)
                return True
            
            candidates = [single]

        cur_card = None
        for cand in candidates:
            # Card has single-target damage — only compatible with enemy/boss targeting
            if await card_requires_target_selection(cand):
                if ttype in (TargetType.type_aoe, TargetType.type_self, TargetType.type_ally):
                    if _DEBUG:
                        _dbg(f"[MT-DBG] target_selection rejected: ttype={ttype}, card={await cand.name()}")
                    if self.tracing:
                        self.trace("  skip %s: it needs a target picked, and the move is @ %s",
                                   await self.describe_card(cand), ttype)
                    continue
            if needs_req_met and not await self.card_requirements_met(cand, req_member):
                if self.tracing:
                    self.trace("  skip %s: its requirements are not met", await self.describe_card(cand))
                continue
            if needs_stacks and not await self.would_stack(cand, target, enchant_card):
                if self.tracing:
                    self.trace("  skip %s: it would not stack on %s",
                               await self.describe_card(cand), await self.describe_target(target))
                continue
            if needs_stronger and not await self.would_replace(cand, target):
                if self.tracing:
                    self.trace("  skip %s: the aura on %s is as strong",
                               await self.describe_card(cand), await self.describe_target(target))
                continue
            # All declared gambit/clear specs must hold simultaneously.
            failed_spec = False
            for spec in gambit_clear_specs:
                if not await self.card_matches_gambit_or_clear(cand, req_member, spec):
                    failed_spec = True
                    break
            if failed_spec:
                if self.tracing:
                    self.trace("  skip %s: a gambit, clear or echo does not hold", await self.describe_card(cand))
                continue
            for spec in swap_specs:
                if not await self.card_matches_swap(cand, spec):
                    failed_spec = True
                    break
            if failed_spec:
                if self.tracing:
                    self.trace("  skip %s: a swap does not hold", await self.describe_card(cand))
                continue
            cur_card = cand
            break

        if cur_card is None:
            if needs_post_filter:
                _dbg(f"[REQ-DBG] no candidate passed post-filters for {move_config.move.card}")
            return False

        if self.tracing:
            self.trace("  picked %s (slot %s) for %s", await self.describe_card(cur_card),
                       await self.slot_of(cur_card), await self.describe_target(target))

        # The round's card is picked. Held enchants run first unless it attacks;
        # an attack keeps its hand as it is and takes its own `[...]` enchant.
        if self.held_enchants and not aims_at_spell:
            if await card_is_attack(cur_card):
                if _DEBUG:
                    _dbg(f"[HOLD-DBG] {await cur_card.name()} attacks; held enchants dropped")
                self.trace("  it attacks: %d held enchant slot(s) dropped", len(self.held_enchants))
                self.held_enchants = []
            else:
                self.trace("  it does not attack: running %d held enchant slot(s), then walking again",
                           len(self.held_enchants))
                return RESTART

        # Multi-target spell — wrap single target in list for confirm button flow.
        # Use "enemies" / "allies" targets to select all, or select(...) for specific targets.
        is_mt = await card_is_multi_target(cur_card)
        # Guarded, as the other traces that read memory are: an f-string's awaits
        # run whether or not _dbg prints it
        if _DEBUG:
            _dbg(f"[MT-DBG] card={await cur_card.name()}, is_multi_target={is_mt}, target={target}, target_type={type(target).__name__}")
        if is_mt:
            if target is None:
                _dbg(f"[MT-DBG] multi-target but target is None")
                return False  # Multi-target needs explicit targets
            if isinstance(target, CombatMember):
                target = [target]  # Wrap so cast() uses list branch (clicks confirm)
                _dbg(f"[MT-DBG] wrapped single target in list")

        fused = ""
        fused_ids = []  # (spell, enchant) template ids the fused card is found again by
        # is_enchantable covers the already-enchanted case along with treasure,
        # item and cloaked cards, none of which can take an enchant either. With
        # an optional clause the chosen card may legitimately be one of those,
        # in which case it is cast as-is.
        if wants_enchant and self.tracing and not await is_enchantable(cur_card):
            self.trace("  %s takes no enchant: %s", await self.describe_card(cur_card), await _why_not_enchantable(cur_card))
        if wants_enchant and await is_enchantable(cur_card):
            if enchant_card != "none":
                if enchant_card is not None:
                    # Issue: 5. Casting wasn't that reliable
                    enchant_is_grayed = not await enchant_card.is_castable()
                    if enchant_is_grayed:
                        self.trace("  the enchant %s is grayed; casting bare", await self.describe_card(enchant_card))
                        # An optional enchant that cannot be cast is skipped;
                        # only a mandatory one fails the whole clause.
                        if not enchant_optional:
                            return False
                        enchant_card = None
                if enchant_card is not None:
                    # Read before the fuse: it destroys the picked card's window, so its
                    # handle can't be read, or cast, afterwards.
                    picked_id = await cur_card.template_id()
                    enchant_id = await enchant_card.template_id()
                    previous_cards = await self.get_cards()
                    previous_card_names = Counter([await card.name() for card in previous_cards])
                    # Described now: a card handle reads its slot as it is, so after the fuse
                    # these would show the new hand.
                    hand_before = await self.describe_hand(previous_cards) if self.tracing else ""
                    # A refused enchant leaves the card bare; only a mandatory
                    # one fails the clause.
                    if not await self._fuse_enchant(enchant_card, cur_card, recast=True):
                        if not enchant_optional:
                            return False
                        enchant_card = None
                if enchant_card is not None:
                    self.cur_card_count -= 1
                    new_cards = await self.get_cards()
                    new_card_names = Counter([await card.name() for card in new_cards])
                    diff = list(new_card_names - previous_card_names)
                    if self.tracing:
                        self.trace("  fused the move's enchant. Hand before: %s", hand_before)
                        self.trace("  hand after: %s", await self.describe_hand(new_cards))
                        self.trace("  names new to the hand: %s", diff or "none")
                    # The fused card keeps its spell's name and template, and carries the
                    # enchant's template id as its enchantment, so that pair finds it. The
                    # names are the fallback, for a fuse that does rename.
                    found = await self._find_fused(new_cards, picked_id, enchant_id)
                    how = "found by its template and enchant"
                    if found is None and diff:
                        found = await self.try_get_spell(NamedSpell(name=diff[0], is_literal=True), only_enchantable=only_enchantable)
                        how = f"found by its new name {diff[0]!r}"
                    if found is None:
                        self.trace("  the fused card is not in the hand")
                        return False
                    cur_card = found
                    fused = how
                    fused_ids = [(picked_id, enchant_id)]
                    if move_config.move.second_enchant:
                        second_enchant_card = await self.try_get_spell(move_config.move.second_enchant, only_enchants=False)
                        if second_enchant_card != "none":
                            if second_enchant_card is not None:
                                second_id = await second_enchant_card.template_id()
                                if await self._fuse_enchant(second_enchant_card, cur_card, recast=True):
                                    self.cur_card_count -= 1
                                    # Found again, for the same reason: this fuse replaced it too.
                                    cards = await self.get_cards()
                                    found = (await self._find_fused(cards, picked_id, second_id)
                                             or await self._find_fused(cards, picked_id, enchant_id))
                                    if found is None:
                                        self.trace("  the card fused twice is not in the hand")
                                        return False
                                    cur_card = found
                                    fused_ids.insert(0, (picked_id, second_id))
                                elif not enchant_is_optional(move_config.move.second_enchant):
                                    return False

                            elif second_enchant_card is None and not enchant_is_optional(move_config.move.second_enchant):
                                return False

                elif enchant_card is None and not enchant_optional:
                    return False
                
                #elif enchant_card is None and enchant_is_grayed:
                #    return False

        to_cast = None
        if fused:
            to_cast = cur_card
            source = f"the fused card, {fused}"
        elif needs_post_filter:
            # Use the cur_card we picked above — try_get_spell would return the
            # first template match, which may not be the one that passed our filters.
            to_cast = cur_card
            source = "the card picked before any fuse"
        else:
            to_cast = await self.try_get_spell(move_config.move.card, only_enchants=aims_at_spell)
            source = "the move's card looked up again"
        if to_cast is None:
            self.trace("  nothing to cast (%s)", source)
            return False  # this should not happen
        if self.tracing:
            self.trace("  to cast: %s (slot %s), %s", await self.describe_card(to_cast),
                       await self.slot_of(to_cast), source)
        
        # Issue: 5. Casting wasn't that reliable
        casts = 0
        try:
            while to_cast != None:
                try:
                    if isinstance(target, Spell):
                        target = await self.try_get_spell(target, castable=False, multi=True, only_enchantable=True)
                        if target:
                            if type(target) is list:
                                for targ in target:
                                    if await targ.is_enchanted():
                                        is_enchant = False
                                        for e in await to_cast.get_spell_effects():
                                            if await e.effect_target() is EffectTarget.spell:
                                                is_enchant = True
                                                break
                                        if not is_enchant:
                                            target = targ
                                            break
                                    else:
                                        target = targ
                                        break
                                else:
                                    break
                            else:
                                if await target.is_enchanted():
                                    is_enchant = False
                                    for e in await to_cast.get_spell_effects():
                                        if await e.effect_target() is EffectTarget.spell:
                                            is_enchant = True
                                            break
                                    if is_enchant:
                                        break
                            if self.tracing:
                                self.trace("  enchant %s onto %s", await self.describe_card(to_cast),
                                           await self.describe_card(target))
                            if not await self._fuse_enchant(to_cast, target, recast=False):
                                return False
                            self.cur_card_count -= 1
                            await asyncio.sleep(self.config.cast_time) # give it some time for card list to update
                            if self.tracing:
                                self.trace("  hand after: %s", await self.describe_hand())
                        else:
                            self.trace("  no card in hand to enchant")
                        break
                    target = await self._aim_again(move_config, target)
                    if self.tracing:
                        self.trace("  cast %s (slot %s) at %s", await self.describe_card(to_cast),
                                   await self.slot_of(to_cast), await self.describe_target(target))
                    cards_before = len(await self.get_cards())
                    self._turn_spent = True
                    await to_cast.cast(target, sleep_time=self.config.cast_time*2)
                    self.turn_acted = True
                    await asyncio.sleep(self.config.cast_time) # give it some time for card list to update
                    if fused or needs_post_filter:
                        # This one card again, not a lookup by name: a fused card's name is
                        # its spell's, so the lookup would find a bare copy, and the next
                        # template match may not satisfy the filters this one did.
                        casts += 1
                        if await self._cast_landed(cards_before):
                            to_cast = None
                        elif casts >= CAST_ATTEMPTS:
                            logger.warning("%s was cast %d times and never left the hand",
                                           await self.describe_card(to_cast), casts)
                            to_cast = None
                        else:
                            self.trace("  still in hand after %.0f s; casting it again", CAST_LAND_TIMEOUT)
                            for ids in fused_ids:
                                if again := await self._find_fused(await self.get_cards(), *ids):
                                    to_cast = again
                                    break
                    else:
                        to_cast = await self.try_get_spell(move_config.move.card, only_enchants=aims_at_spell)
                except ValueError:
                    break # Issue: 8
        # A tuple: `A or B` is just A, so this caught WizWalkerMemoryError alone.
        except (wizwalker.errors.WizWalkerMemoryError, ValueError):
            pass # Let it happen if it happens
        return True

    @staticmethod
    async def _find_fused(cards: List[CombatCard], template_id: int, enchant_id: int) -> Optional[CombatCard]:
        """The card in `cards` of spell `template_id` carrying enchant `enchant_id`.

        A fuse replaces the card it lands on: the old window goes, and the fused card,
        same name and template, takes a new one. So the handle picked before a fuse is
        dead after it, and this is how the card is found again. Two such cards are the
        same card to cast, so the first is as good as any.
        """
        for card in cards:
            try:
                if (await card.template_id() == template_id
                        and await (await card.get_graphical_spell()).enchantment() == enchant_id):
                    return card
            except Exception:
                continue
        return None

    async def _fuse_enchant(self, enchant_card: CombatCard, onto: CombatCard, *, recast: bool) -> bool:
        """Cast an enchant onto a card in hand and wait for the two to fuse.

        The fuse shows as the hand shrinking by one. With `recast` the click is
        repeated until it does, for a click the client dropped. False after
        `ENCHANT_TIMEOUT`, when the game has refused the enchant on that card.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ENCHANT_TIMEOUT
        before = len(await self.get_cards())
        if self.tracing:
            self.trace("  fuse %s (slot %s) onto %s (slot %s), %d cards in hand",
                       await self.describe_card(enchant_card), await self.slot_of(enchant_card),
                       await self.describe_card(onto), await self.slot_of(onto), before)
        await enchant_card.cast(onto, sleep_time=self.config.cast_time*2)
        clicks = 1
        now = before

        async def _fused():
            nonlocal now
            now = len(await self.get_cards())
            return now != before

        while True:
            # Each click has until the next would go out, as it did, but the hand
            # is read throughout. The cast has mostly seen the fuse already, and
            # a fixed sleep first spent the whole of it regardless.
            if await _poll(_fused, self.config.cast_time*2 if recast else 0.1):
                self.trace("  fused after %d click(s): %d cards in hand", clicks, now)
                self.turn_acted = True
                await self._wait_for_hand_to_settle()
                return True
            if loop.time() >= deadline:
                break
            if recast:
                if self.tracing:
                    self.trace("  hand unchanged; clicking again: %s (slot %s) onto %s (slot %s)",
                               await self.describe_card(enchant_card), await self.slot_of(enchant_card),
                               await self.describe_card(onto), await self.slot_of(onto))
                await enchant_card.cast(onto, sleep_time=self.config.cast_time*2)
                clicks += 1
        try:
            names = f"{await enchant_card.name()} onto {await onto.name()}"
        except Exception:
            names = "an enchant"
        logger.warning("%s did not fuse within %.0f s; skipping it", names, ENCHANT_TIMEOUT)
        return False

    async def _hand_signature(self) -> Optional[list]:
        """Each card in hand as its window, spell and enchant read now; None if one cannot be read."""
        signature = []
        try:
            for card in await self.get_cards():
                window = getattr(card, "_spell_window", None)
                signature.append((getattr(window, "base_address", None), await card.template_id(),
                                  await (await card.get_graphical_spell()).enchantment()))
        except Exception:
            return None
        return signature

    async def _wait_for_hand_to_settle(self) -> None:
        """Wait, up to HAND_SETTLE_TIMEOUT, for two reads of the hand in a row to agree."""
        previous = await self._hand_signature()

        async def _settled():
            nonlocal previous
            await asyncio.sleep(HAND_SETTLE_INTERVAL)
            now = await self._hand_signature()
            settled = now is not None and now == previous
            previous = now
            return settled

        if not await _poll(_settled, HAND_SETTLE_TIMEOUT, 0):
            self.trace("  the hand was still changing after %.1f s", HAND_SETTLE_TIMEOUT)

    async def _cast_landed(self, cards_before: int) -> bool:
        """Whether a card just cast has left the hand, within CAST_LAND_TIMEOUT.

        Counted by the cards in hand rather than the castable ones: a card picked up and
        still waiting for its target grays the rest of the hand, which looks like a cast.
        The hand's own window hidden counts too, since its cards keep their own flags.
        """
        async def _left():
            if len(await self.get_cards()) < cards_before:
                return True
            try:
                return not await (await self._get_hand_window()).is_visible()
            except Exception:
                return False

        return await _poll(_left, CAST_LAND_TIMEOUT)

    @staticmethod
    def _members_in(target) -> List[CombatMember]:
        """The combatants a cast is aimed at; none for a card, a spell, or no target."""
        if isinstance(target, CombatMember):
            return [target]
        if isinstance(target, list) and target and all(isinstance(t, CombatMember) for t in target):
            return list(target)
        return []

    @staticmethod
    async def _is_whole(member: CombatMember) -> bool:
        """Whether a combatant reads as one the game still has: its participant, and a
        Health window to click when it has a window at all.

        A combatant read before the game rebuilt their windows fails one or the other: its
        participant cannot be read, or its window has lost its children.
        """
        try:
            await (await member.get_participant()).owner_id_full()
            control = getattr(member, "_combatant_control", None)
            if control is not None and not await control.get_windows_with_name("Health"):
                return False
        except Exception:
            return False
        return True

    async def _read_target_again(self, move_config: MoveConfig, *, until):
        """The move's target, read from fresh combatants until `until(result)` holds.

        None when it never does within COMBATANTS_SETTLE_TIMEOUT.
        """
        found = None

        async def _read():
            nonlocal found
            self._forget_members()
            try:
                found = await self.try_get_config_target(move_config.target)
                return await until(found)
            except Exception:
                # A combatant mid-rebuild cannot be read; the next read may find it whole
                found = None
                return False

        if await _poll(_read, COMBATANTS_SETTLE_TIMEOUT, COMBATANTS_SETTLE_INTERVAL):
            return found
        return None

    async def _aim_again(self, move_config: MoveConfig, target):
        """The target a cast at combatants is clicked on: the move's target as it reads now.

        The target was read when the round's line was walked, and an enchant's fuse can
        take seconds after that. Read again from fresh combatants, a target the game has
        rebuilt since is replaced by the one now in its place. When no reading in
        COMBATANTS_SETTLE_TIMEOUT gives whole combatants, the target is kept as it was.
        """
        if not self._members_in(target):
            return target

        async def _whole(found):
            members = self._members_in(found)
            return bool(members) and all([await self._is_whole(m) for m in members])

        found = await self._read_target_again(move_config, until=_whole)
        if found is None:
            self.trace("  the combatants did not read whole within %.1f s; casting at the target as read",
                       COMBATANTS_SETTLE_TIMEOUT)
            return target
        if isinstance(target, list) and isinstance(found, CombatMember):
            found = [found]  # a multi-target card takes a list, as it did when first read
        return found

    async def _walk_priorities(self, priorities: List[MoveConfig]) -> None:
        """Cast the round's card, running held enchant slots first when it is not an attack.

        An enchant-only slot (`is_enchant_only`) never ends the turn, so it is
        held when the walk reaches it, if its condition holds, and the walk goes
        on. When the card the walk picks attacks, the held slots are dropped and
        the hand is left as it is. Otherwise, and before a pass, they run, and
        the walk starts again from the top: an enchant can fuse the very card
        that was picked. They run at most once a round, so the second walk
        always ends in a cast or a pass.
        """
        enchanted = False
        while True:
            self.held_enchants = []
            restart = False
            for n, p in enumerate(priorities, 1):
                if is_enchant_only(p):
                    if enchanted:
                        self.trace("#%d: enchant only; already run this round", n)
                    elif p.condition is None or await self.evaluate_condition(p.condition):
                        self.trace("#%d: enchant only; held", n)
                        self.held_enchants.append(p)
                    else:
                        self.trace("#%d: enchant only; condition false: %s", n, p.condition)
                    continue
                self.trace("#%d:", n)
                resp = await self.try_execute_config(p)
                if resp is RESTART:
                    restart = True
                    break
                if resp:
                    self.trace("#%d ended the turn", n)
                    self.held_enchants = []
                    return
            else:
                # Nothing castable. The enchants still free slots for the
                # refill, and a fused card may be castable where its parts were not.
                restart = bool(self.held_enchants)
            if not restart:
                self.trace("nothing castable: pass")
                await self.pass_button()
                return
            await self._run_held_enchants()
            enchanted = True
            if self.tracing:
                self.trace("held enchants run; walking again. Hand: %s", await self.describe_hand())

    async def _run_held_enchants(self) -> None:
        held, self.held_enchants = self.held_enchants, []
        for n, slot in enumerate(held, 1):
            # Its condition was read when the walk reached it.
            self.trace("held enchant slot %d of %d:", n, len(held))
            await self.try_execute_config(MoveConfig(slot.move, slot.target))

    async def _read_max_hand_size(self, member: CombatMember) -> Optional[int]:
        try:
            return await (await member.get_participant()).max_hand_size()
        except Exception:
            return None

    async def fail_turn(self):
        self.turn_adjust -= 1
        await self.pass_button()

    async def on_fizzle(self):
        self.turn_adjust -= 1

    async def handle_round(self):
        """Play the round, and play it again when a combatant is rebuilt under it (ROUND_REPLAYS).

        A replay keeps what the round did before the raise: a fuse, a draw or a discard is
        in the hand it reads, and the round's start, its fizzle check and card count
        included, is counted once. The priority walk starts over.
        """
        self.turn_acted = False
        self._turn_spent = False
        self._round_counted = False
        replays = 0
        while True:
            # What the walk moves, put back for a replay to walk again from.
            rel_round_offset, held_enchants = self.rel_round_offset, list(self.held_enchants)
            try:
                await self._play_round_reading_members()
                return
            except wizwalker.errors.MemoryInvalidated as exc:
                if self._turn_spent or replays >= ROUND_REPLAYS:
                    raise
                replays += 1
                logger.info("%sA combatant was rebuilt mid-round (%s); playing the round again (%d of %d)",
                            self.log_tag and self.log_tag + " ", exc, replays, ROUND_REPLAYS)
            self.rel_round_offset, self.held_enchants = rel_round_offset, held_enchants
            await asyncio.sleep(ROUND_REPLAY_PAUSE)
            if not await self._still_planning():
                # The planning timer ran out: the round passes on its own, as one with no cast.
                self.trace("the planning phase ended before the round could be played again")
                self._end_round()
                return

    async def _play_round_reading_members(self):
        # The combatants are read once for the round; see get_members.
        self._forget_members()
        self._members_settle_spent = False
        self._caching_members = True
        try:
            await self._play_round()
        finally:
            self._caching_members = False
            self._forget_members()

    async def _still_planning(self) -> bool:
        try:
            return await self.client.duel.duel_phase() == DuelPhase.planning
        except Exception:
            return False

    def _end_round(self) -> None:
        """What a played round leaves for the next one's fizzle check."""
        self.had_first_round = True
        self.prev_card_count = self.cur_card_count

    async def _play_round(self):
        # try:
        #     await self.client.mouse_handler.activate_mouseless()
        # except wizwalker.errors.HookAlreadyActivated:
        #     pass
        async with self.client.mouse_handler:
            self.config.attach_combat(self) # For safety. Could probably also do this in handle_comba

            real_round = await self.round_number()
            if _DEBUG:
                # Every card's castable flag and name, each round: only when tracing
                _dbg_castable = await self.get_castable_cards()
                _dbg_names = [await c.name() for c in _dbg_castable]
                _dbg(f"[MT-DBG] castable cards: {_dbg_names}")
            await self._inspect_deck_once()
            # Counted once a round. A replay (handle_round) would count the first round's
            # offset and the fizzle check twice, and read a hand its own fuse had changed.
            if not self._round_counted:
                # Read before anything is cast: whether the refill filled the hand.
                self.round_start_hand = len(await self.get_cards())
                self.cur_card_count = self.round_start_hand + (await self.get_card_counts())[0]

                if not self.had_first_round:
                    current_round = real_round - 1
                    if current_round > 0:
                        self.turn_adjust -= current_round
                else:
                    if self.cur_card_count >= self.prev_card_count and not self.was_pass:
                        self.trace("round %d: no card left the hand last round; counted as a fizzle", real_round)
                        await self.on_fizzle()
                self.was_pass = False
                self._round_counted = True
            current_round = (real_round - 1 + self.turn_adjust + self.rel_round_offset)
                        
            # Issue: #3. Need to make sure it's valid
            member: CombatMember = None
            try:
                member = await wizwalker.utils.maybe_wait_for_any_value_with_timeout(
                    self.get_client_member,
                    timeout=2.0
                )
            except wizwalker.errors.ExceptionalTimeout:
                # TODO: Maybe make this more dramatic
                await self.fail_turn() # This is quite catastrophic. Use default fail for now
            
            if member is not None:
                if self.max_hand_size is None:
                    self.max_hand_size = await self._read_max_hand_size(member)
                if await member.is_stunned():
                    self.trace("round %d: stunned, passing", real_round)
                    await self.fail_turn()
                else:
                    round_config = await self.config.get_real_round(real_round)
                    if round_config is None:
                        round_config = await self.config.get_relative_round(current_round)
                        line = f"the line for relative round {current_round}"
                    else:
                        self.rel_round_offset -= 1
                        line = f"the {{{real_round}}} line"
                    if self.tracing:
                        self.trace("round %d, %s; deck.remaining %d, hand %d of %s: %s",
                                   real_round, line if round_config is not None else "no line",
                                   await self.deck_remaining(), self.round_start_hand,
                                   self.max_hand_size, await self.describe_hand())
                    if round_config is not None:
                        await self._walk_priorities(round_config.priorities)
                    else:
                        # Raises for a config with no lines at all. One that only runs out of
                        # numbered lines gives the round up: raising ended the wizard's combat,
                        # and it sat in the duel.
                        await self.config.handle_no_cards_given()
                        self.trace("no line for this round: pass")
                        await self.pass_button()

                self._end_round()
