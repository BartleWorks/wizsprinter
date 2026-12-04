# Conditional Expressions for Combat Config

Conditions let you gate combat priorities on runtime state. They are optional
and purely additive -- existing configs work unchanged.

The rest of the config language -- lines, moves, targets -- is in `DSL.md`.

## Syntax

```
?(target.attribute op value) spell @ target
```

A condition is placed before the spell/move in a priority. If it evaluates to
`false`, that priority is skipped and the next one in the `|` chain is tried.

Conditions are per-priority, not per-line. Each priority in a `|` chain can
have its own condition, or none at all.

## Targets

### Single targets

| Target      | Description                          |
|-------------|--------------------------------------|
| `self`      | Your own wizard                      |
| `boss`      | The boss enemy (if present)          |
| `enemy`     | First enemy (same as `enemy(0)`)     |
| `enemy(N)`  | Nth enemy (0-indexed)                |
| `ally`      | First ally (same as `ally(0)`)       |
| `ally(N)`   | Nth ally (0-indexed)                 |
| `enemy(-N)` | Nth enemy from the end               |
| `ally(-N)`  | Nth player from the end of your team |
| `last`      | Spelled in place of an index: `ally(last)`, `enemy(last)` |

### Which enemies count

`enemy`, `enemy(N)` and `enemies` skip an enemy that is dead (0 health) or that
the game has flagged untargetable, so `enemy(0)` is the first enemy a spell can
actually be cast at. A killed enemy stays in the circle at 0 health for a while
before the game removes it, which is why health is checked and not only the flag.

In the Heretical Academy dragon fight only one head is targetable at a time, so
`enemy(0)` is the current head in every phase, and `enemy(1)` is the next
targetable one, if there is one.

- `boss`, and a target given by name, are skipped the same way. A line like
  `any<damage> @ boss | any<damage> @ enemy` falls through to its second
  priority while the boss cannot be hit.
- A condition on a single enemy (`?(enemy.health < 50%)`) reads the same enemy
  the cast would hit.
- `any(enemies)`, `all(enemies)` and `avg(enemies)` count every enemy with
  health left, targetable or not: they describe the fight, not a cast. A dead
  enemy is left out so it cannot drag an average down.
- If the game's flags cannot be read for an enemy, it counts as alive and
  targetable, as before.

### Counting from the end

`last` is `-1`, so `ally(last)` and `ally(-1)` are the same target, as are
`ally(-2)` and "second from the end".

For enemies this is plain indexing: `enemy(-1)` is the last enemy in the
circle.

For allies it is not, and the difference is deliberate. A forward `ally(N)`
counts through the *other* players and leaves you out, so on a full team
`ally(2)` is the fourth wizard. A backward `ally(-N)` counts through the
whole team **including yourself**, so that one line means the same wizard on
every client in the group:

```
any<blade> @ ally(last)
```

Team order `P1 P2 P3 P4`, everyone running that line: P1, P2 and P3 blade P4,
and P4 blades itself.

Written as `ally(2)` instead, the first three still blade P4 -- but P4's own
ally list is one shorter and holds `P1 P2 P3`, so P4 blades P3 and the group
no longer agrees on who the hitter is. Including yourself when counting from
the end is what removes that disagreement.

The practical consequence: `ally(-1)` is not the same as `ally(<count-1>)`,
and is not meant to be. Use a forward index to name a specific *other*
player, and a backward one to name a team position.

#### Whose order the team is counted in

By default the team is counted in the order it sits in the circle. A team
that isn't an Adventure Party group sits in the order it walked in, so who
is last depends on who arrived last.

A host that knows its team's order can hand it over as `team_order`, the
owner ids of its players in that order, to `SprintyCombat(...)` or by
setting the attribute between rounds. A backward `ally(-N)` then counts
the seats with the order's players reseated: the seats they hold are filled
again in its order, and everyone else keeps their own seat, a minion or
someone else's wizard. So `ally(last)` is the team's last seat, the same
combatant on every client however the team sat: the order's last player,
unless a minion or another wizard sits after it. A minion is never one of
the order's players, whoever's id it carries, and a player the order names
who isn't in the fight is skipped. A forward `ally(N)` still counts the
other players in seat order. With no `team_order`, nothing changes.

### Group targets (require aggregation)

Group targets check a condition across multiple members. You must wrap them
in an aggregation function:

| Syntax                | Evaluates to true when...                         |
|-----------------------|---------------------------------------------------|
| `any(enemies)`        | **At least one** enemy satisfies the comparison   |
| `all(enemies)`        | **Every** enemy satisfies the comparison          |
| `avg(enemies)`        | The **mean** of the attribute satisfies it        |
| `any(allies)`         | **At least one** ally satisfies the comparison    |
| `all(allies)`         | **Every** ally satisfies the comparison           |
| `avg(allies)`         | The **mean** of the attribute satisfies it        |

Note: `allies` includes yourself (the client wizard).

### Your deck

`deck` is not a combatant. It reads one attribute, `remaining`: the cards left
in your **main** pile, the one the hand refills from at the start of each round.

```
?(deck.remaining >= 2) sharp @ spell(any<blade>) & potent @ spell(any<trap>) | ...
```

The game's `Cards  13 of 20` label counts the treasure pile too, and nothing on
the client counts the main pile alone. So `remaining` is the label's first
number, except that a hand that **began the round short of full** means the
refill ran out, and the main pile is empty: `0`.

- Without treasure cards in the deck, `remaining` is exact.
- With them, it overcounts by the treasure cards left until the main pile first
  runs short; from that round on it reads `0`.
- The label is read by its numbers alone, so any client language works.

`deck.remaining` takes no `%`, and `deck` has no other attribute: either one is a
parse error.

## Attributes

### Member attributes

A condition reads the `CombatMember` method of the same name. These are the only
names it accepts: any other, such as `boss.hp`, is a parse error that names it, since
it would otherwise read false on every turn and look like a condition that doesn't
hold. The table is `MEMBER_ATTRIBUTES` in `combat_api.py`.

| Attribute       | Type  | Has `max_`? | Notes                         |
|-----------------|-------|-------------|-------------------------------|
| `health`        | int   | Yes         | Current hit points            |
| `max_health`    | int   | --          | Maximum hit points            |
| `mana`          | int   | Yes         | Current mana                  |
| `max_mana`      | int   | --          | Maximum mana                  |
| `normal_pips`   | int   | No          | White pips                    |
| `power_pips`    | int   | No          | Power pips                    |
| `shadow_pips`   | int   | No          | Shadow pips                   |
| `level`         | int   | No          | Creature level                |
| `is_boss`       | bool  | No          | 1 if boss, 0 otherwise        |
| `is_dead`       | bool  | No          | 1 if dead, 0 otherwise        |
| `is_stunned`    | bool  | No          | 1 if stunned, 0 otherwise     |
| `is_player`     | bool  | No          | 1 if player wizard             |
| `is_monster`    | bool  | No          | 1 if monster                   |
| `is_minion`     | bool  | No          | 1 if minion                    |

Booleans compare numerically: `True == 1`, `False == 0`.

### Hanging effect attributes

These count active hanging effects on a member by reading their participant's
effect list at runtime. No `max_` counterpart (don't use with `%`).

| Attribute             | Counts                                                |
|-----------------------|-------------------------------------------------------|
| `charms`              | All charm effects (blades, weaknesses, etc.)          |
| `beneficial_charms`   | Positive charms only (blades, damage boosts)          |
| `harmful_charms`      | Negative charms only (weaknesses, mantle)             |
| `wards`               | All ward effects (shields, traps, etc.)               |
| `beneficial_wards`    | Positive wards only (shields, absorbs)                |
| `harmful_wards`       | Negative wards only (traps)                           |
| `over_time`           | All over-time effects (DOTs and HOTs)                 |
| `beneficial_over_time`| Heals over time only                                  |
| `harmful_over_time`   | Damage over time only                                 |
| `auras`               | 1 while any aura is up, else 0                        |
| `beneficial_auras`    | 1 while a positive aura is up (Amplify, Fortify)      |
| `harmful_auras`       | 1 while a negative aura is up                         |

Whether an effect is beneficial or harmful is read from what it does to whoever
holds it, not from its own disposition, which reads `both` on a blade as on a
weakness. A damage or heal over time is harmful or beneficial by its type. A
modifier goes by the sign of its value: a blade and a weakness are both outgoing
damage, at +35% and -25%, and a shield and a trap both incoming damage, at -50%
and +30%. Only an effect neither tells apart, such as a school conversion,
counts for both `beneficial_` and `harmful_`. So
`?(ally(last).harmful_charms > 0) "Purge" @ ally(last)` waits for a real debuff,
however many blades the hitter carries.

An aura counts once however many effects it carries, since a side holds one
aura at a time: `?(self.beneficial_auras == 0) any<aura> @ self` casts an aura
only while none is up. It is judged by its strongest effect, so Frenzy, +40%
outgoing and +30% incoming, is a beneficial aura. Each name also takes a singular form (`charm`, `ward`,
`ot`, `aura`, with or without the prefix).

## Operators

| Op   | Meaning                |
|------|------------------------|
| `<`  | Less than              |
| `<=` | Less than or equal     |
| `>`  | Greater than           |
| `>=` | Greater than or equal  |
| `==` | Equal                  |
| `!=` | Not equal              |

## Values

- **Hard number**: `2000`, `0`, `3.5`
- **Percentage**: `50%` -- computes `(current / max) * 100` using the
  corresponding `max_` attribute (e.g. `health` uses `max_health`).
  Only `health` and `mana` have one (see table above); a `%` on any other
  attribute is a parse error.

## Enchanting ahead: slots that are held

A priority made only of moves aimed at a card in hand, `X @ spell(Y)`, never
ends the turn: fusing an enchant into a card is free. Fusing also frees a hand
slot, which the next refill draws into, so enchanting ahead of time cycles a
large deck faster.

Such a priority is **held** rather than run where it stands:

1. The walk down the `|` chain reaches it. If its condition holds, it is noted,
   and the walk goes on.
2. The walk picks the card it will cast. If that card **attacks** -- any damage
   effect aimed at an enemy, damage over time and health steals included -- the
   held slot is dropped and the hand is left as it is. The attack's own
   `[...]` enchant still applies.
3. Otherwise, and before a `pass` or a round where nothing can be cast, the held
   slot runs, and the walk starts again from the top. An enchant can fuse the
   very card that was picked, so it is found again the ordinary way.

A held slot runs at most once a round, so the second walk always ends in a cast
or a pass. It covers only the casts below it: put it first.

```
?(deck.remaining >= 2) any<mod_damage> @ spell(any<damage & aoe>) & any<mod_damage> @ spell(any<damage>)
  & sharp @ spell(any<blade>) & potent @ spell(any<trap>)
| any<trap>[potent] @ enemy | any<blade>[sharp] @ self | any<damage>[any<mod_damage>] @ enemy
```

`discard @ spell(...)` is not an enchant, and a chain that ends in a real cast
(`sharp @ spell(any<blade>) & any<blade> @ self`) is an ordinary priority, run
where it stands as before.

An enchant the game refuses on a card does nothing at all, so the fuse is
waited for for at most 5 seconds (`ENCHANT_TIMEOUT`), then skipped and logged.

## Spell type: `req_met`

The `req_met` keyword can be added to any `any<...>` spell template to filter
cards by whether their built-in `ConditionalSpellEffect` requirements are
satisfied given the current combat state.

Many spells in Wizard101 have conditional branches -- they do extra damage if
the target has traps, heal more if you have blades, or unlock bonus effects
based on hanging effects, pips, health, school, etc. Without `req_met`, the
bot picks any matching card regardless of whether its conditions would trigger.
With `req_met`, only cards whose conditional requirements are actually met
will be selected.

```
any<damage&req_met> @ enemy
```

This finds a damage card whose `ConditionalSpellEffect` requirements are
satisfied for the target. If no card meets its own requirements, the priority
fails and falls through to the next `|` alternative.

`req_met` works with all other spell types and can be combined with conditions:

```
?(enemy.harmful_wards >= 3) any<damage&req_met> @ enemy
```

Cards that have no `ConditionalSpellEffect` always pass the `req_met` check.

## Spell type: `stacks`

Two buffs with the same spell and the same enchant don't stack, whoever cast
them: a second plain Stormblade on a wizard already holding one adds nothing to
the next hit. The same spell with a different enchant, or none, does stack, and
so do two copies enchanted by different cards (a trained Sharpened Blade and the
item-card one). `stacks` keeps only the cards that would add to what is already
there:

```
any<blade & stacks>[sharp] @ ally(last)
```

A card passes when some effect it would leave is not already hanging on where
that effect lands, with the same spell template id and the same enchant
template id. Like `req_met`, it is checked after selection, so a card that
fails is skipped for the next match, and a line with no card that passes falls
through to the next `|` alternative.

- **The enchant counts.** The move's own `[...]` enchant is part of the card
  when the card can still take one, so `any<blade & stacks>[sharp]` passes a
  plain Stormblade onto a wizard holding a plain one. An already enchanted card
  counts with the enchant it carries.
- **A protecting enchant doesn't.** An Aegis Stormblade doesn't stack with a plain
  one, either way round, though the game lets both hang: the next hit uses only
  the one placed first, and the other stays for a later hit. Aegis or Indemnity
  still rides on the card and on the hanging effect as its enchant id, so `stacks` counts an effect that reads `protected` as the
  plain spell's, and the move's own `[...]` Aegis or Indemnity as no enchant. An
  Aegis copy and a Sharpened one still stack.
- **Where it lands.** A blade, weakness, shield, trap or harmful aura lands on
  the move's target, and an aura on the caster. A mass card lands on every living
  member of its side, and stacks while at least one of them lacks it.
- **What counts.** Blades, weaknesses, shields, traps, auras and harmful auras. A drawback,
  such as the trap Feint leaves on its own caster, does not decide anything. A
  card that leaves none of these (a hit, a heal, a global) has nothing to
  duplicate, and always passes.
- **What can't be read** counts as no match: a hanging effect whose ids can't be
  read never holds a card back, and neither does a card whose own ids can't be.

`stacks` can't be negated: `!stacks` is a parse error, as `!req_met` is.

## Spell type: `harmful_aura`

`aura` is an aura on the caster: an effect that lasts rounds and targets the
caster, such as Amplify, Stabilize or Mend. `harmful_aura` is the other kind,
an effect that lasts rounds and targets an enemy. Attenuate is one: +20%
incoming damage on its target for four rounds, which a hit doesn't use up, as
it would a trap. A trap or a weakness has no rounds, so neither `trap` nor
`charm` matches one.

```
any<harmful_aura & inc_damage> @ boss
```

Ranked as `inc_damage`, so Typhoon Attenuate (+35%) comes before Attenuate
(+20%). The school of a school-specific one isn't read: Typhoon Attenuate's
halves are Death and Storm, and it ranks first for a Fire hitter too.

## Spell type: `stronger`

A participant holds one aura, and a new one replaces it. A negative aura cast on
a boss replaces the boss's own Frenzy, and a weak one replaces a strong one just
as readily. `stronger` keeps only the aura cards that leave their landing
participant better for the caster's side than the aura it already holds:

```
any<harmful_aura & inc_damage & stronger> @ boss
?(self.beneficial_auras == 0) any<aura & inc_damage & stronger>
```

An aura is worth its strongest effect, signed for whoever holds it: more
incoming damage hurts, more outgoing damage or healing helps. Frenzy's +40%
outgoing and +30% incoming read +40, a positive aura. Both are then read for the
caster's side, where what helps an enemy counts against us. So Attenuate passes
onto a boss with no aura or with its own Frenzy, Typhoon Attenuate passes onto a
boss holding Attenuate, and Attenuate fails onto a boss holding either.

Like `stacks`, it is checked after selection. A card that leaves no aura passes,
and so does one whose landing or whose target's aura can't be read.
`!stronger` is a parse error.

## Examples

---

### Basic: heal when low

```
?(self.health < 50%) any<heal> @ self | any<damage> @ enemy
```

If your health is below 50%, try to heal yourself. If the condition fails
(health is fine) or no heal card is available, fall through to attacking.

---

### Hard number threshold

```
?(self.health < 2000) any<heal> @ self
```

Heal when health drops below 2000 absolute, regardless of your max HP.

---

### Prioritize the boss

```
?(boss.health > 0) any<damage> @ boss | any<damage> @ enemy
```

Hit the boss if one exists and is alive. If there's no boss in this fight
the condition safely returns false (no crash) and falls through.

---

### Heal a specific ally

```
?(ally(0).health < 30%) any<heal> @ ally(0)
```

Heal your first ally if they drop below 30% HP. If you're solo (no allies),
the condition fails silently and this priority is skipped.

---

### Blade up when healthy, heal when not

```
?(self.health > 70%) any<blade> @ self | any<heal> @ self | any<damage> @ enemy
```

If you're above 70% HP, buff yourself with a blade. Otherwise try to heal.
Last resort: just attack.

---

### Pip-gated finisher

```
?(self.power_pips >= 4) any<damage&aoe> @ aoe | any<damage> @ enemy
```

Only attempt the big AoE if you have at least 4 power pips. Otherwise
single-target.

---

### Shadow pip check

```
?(self.shadow_pips >= 1) Shadow Shrike @ self | any<blade> @ self
```

Cast Shadow Shrike if you have a shadow pip, otherwise blade up.

---

### Full support rotation

```
?(ally(0).health < 40%) any<heal> @ ally(0)
?(ally(1).health < 40%) any<heal> @ ally(1)
?(ally(2).health < 40%) any<heal> @ ally(2)
?(self.health < 40%) any<heal> @ self
any<blade> @ self | any<damage> @ enemy
```

Check each ally in order, then yourself, and heal whoever is low. If nobody
needs healing, blade or attack. Each line is a separate round priority --
only the first successful cast happens per round.

---

### Only AoE non-boss mob fights

```
?(all(enemies).is_boss == 0) any<damage&aoe> @ aoe | any<damage> @ enemy
```

Only use AoE if none of the enemies are bosses (i.e. a pure mob fight).
Otherwise single-target. Useful for street fights where you don't want to
waste a big AoE when there's a boss to focus down.

---

### AoE when enemies are mostly healthy

```
?(avg(enemies).health > 60%) any<damage&aoe> @ aoe | any<damage> @ enemy
```

AoE if the average enemy HP is above 60%. Once they're low enough that
single-target would finish them off, switch to single-target.

---

### Heal when any teammate is hurt

```
?(any(allies).health < 40%) any<heal> @ ally | any<damage> @ enemy
```

If any member of your team (including yourself) is below 40%, try to heal.
The `@ ally` target then picks which ally to actually cast on.

---

### Team-wide low HP emergency

```
?(all(allies).health < 30%) any<heal&aoe> @ aoe | ?(any(allies).health < 30%) any<heal> @ ally | any<damage> @ enemy
```

If everyone is below 30%, use an AoE heal. If only some are low, single heal.
Otherwise attack.

---

### Finish off a weak enemy

```
?(enemy(0).health < 20%) any<damage> @ enemy(0) | any<damage&aoe> @ aoe | any<damage> @ enemy
```

If the first enemy is nearly dead, focus them down. Otherwise AoE or
attack normally.

---

### Multiple conditions in one line

```
?(self.health < 50%) any<heal> @ self | ?(boss.health > 0) any<damage> @ boss | any<damage> @ enemy
```

Each `|`-separated priority can have its own condition (or none). They are
evaluated left to right. The first priority whose condition passes *and*
whose spell successfully casts is used.

---

### Round-specific with conditions

```
{1} ?(self.shadow_pips >= 1) Shadow Shrike @ self | any<blade> @ self
?(self.health < 50%) any<heal> @ self | any<damage> @ enemy
```

Round 1: use Shadow Shrike if shadow pip is available, else blade.
All other rounds: heal if low, else attack.

---

### Enchanted spell with condition

```
?(self.power_pips >= 3) any<damage> [any<enchant>] @ boss | any<damage> @ enemy
```

If you have enough pips, cast an enchanted damage spell at the boss.
Otherwise just attack any enemy without enchanting.

---

### Conditional pass (stall for pips)

```
?(self.power_pips < 3) pass | any<damage&aoe> @ aoe
```

If you don't have enough pips yet, pass. Once you do, AoE.

---

### Nuke when traps are stacked

```
?(enemy.harmful_wards >= 3) any<damage> @ enemy | any<trap> @ enemy
```

If the enemy has 3 or more traps on them, hit. Otherwise keep stacking traps.

---

### Detonate when enemy has a DOT

```
?(enemy.harmful_over_time >= 1) Detonate @ enemy | any<damage> @ enemy
```

If the enemy has a DOT ticking, detonate it for burst damage. Otherwise
just attack normally.

---

### Blade stack then hit

```
?(self.beneficial_charms >= 3) any<damage> @ enemy | any<blade> @ self
```

Keep blading until you have 3+ blades stacked, then attack.

---

### Cleanse weakness before attacking

```
?(self.harmful_charms >= 1) any<charm> @ self | any<damage> @ enemy
```

If you have a weakness (harmful charm), cleanse it first. Otherwise attack.
(Assumes you have a cleanse charm card.)

---

### Shield up when no shields

```
?(self.beneficial_wards == 0) any<ward> @ self | any<damage> @ enemy
```

If you have no shields, put one up. Otherwise attack.

---

### Wait for traps before nuking (group)

```
?(all(enemies).harmful_wards >= 2) any<damage&aoe> @ aoe | any<trap> @ enemy
```

Only AoE if every enemy has at least 2 traps. Otherwise keep trapping.

---

### Only use conditional damage cards when requirements are met

```
any<damage&req_met> @ enemy | any<damage> @ enemy
```

Try to use a damage card whose built-in conditional effects (extra damage
if target has traps, etc.) would actually trigger. If none qualify, fall
back to any damage card.

---

### Conditional spell + hanging effect gate

```
?(enemy.harmful_wards >= 3) any<damage&req_met> @ enemy | any<trap> @ enemy
```

Only attempt a damage card that benefits from traps when the enemy actually
has 3+ traps. Double-gated: the condition checks the trap count, and
`req_met` ensures the card's own requirements are satisfied too.

---

### Full combo: trap, blade, nuke

```
?(self.beneficial_charms >= 2) ?(enemy.harmful_wards >= 2) any<damage&req_met> @ enemy | any<blade> @ self | any<trap> @ enemy | any<damage> @ enemy
```

Only go for the big hit when you have 2+ blades AND the enemy has 2+ traps
AND the card's requirements are met. Otherwise blade, trap, or just attack.
Note: two conditions on the same priority is not supported -- use separate
lines for multi-gate logic:

```
?(self.beneficial_charms >= 2) ?(enemy.harmful_wards >= 2) ...   <-- WRONG (only one condition per priority)

?(self.beneficial_charms < 2) any<blade> @ self                  <-- RIGHT
?(enemy.harmful_wards < 2) any<trap> @ enemy
any<damage&req_met> @ enemy | any<damage> @ enemy
```

The first two lines handle buffing. Once both fail (you have enough blades
and the enemy has enough traps), the third line fires.

---

## Error handling

Three mistakes are refused when the config is parsed, each with a message that
names it, because at run time they would read false on every turn:

- **An unknown attribute**: `?(boss.hp > 0)`. The message suggests a close name when
  there is one, and lists the valid ones.
- **A `%` on an attribute with no `max_` counterpart**: `?(self.power_pips < 50%)`.
- **A deck attribute other than `remaining`, or `deck.remaining` with a `%`**; and
  `remaining` read on a combatant.

Everything else that can't be evaluated silently skips the priority (returns false):

- **Member not found**: no boss in fight, not enough allies/enemies for the
  index, solo fight with `ally(0)`, etc. A backward index off the end of the
  team (`ally(-4)` in a two-player fight) is the same non-answer. Solo,
  `ally(last)` is you, because you are the only player on the team.
- **Division by zero**: max value is 0
- **Hanging effect read failure**: participant not accessible, memory error
- **`req_met` evaluation failure**: card has no conditional effects (passes),
  or requirement evaluation throws (treated as not met, skips card)
- **Any other exception**: caught and treated as false
- **Deck label unreadable**: `deck.remaining` reads `0`, as the label's
  reader does after its 2 second wait

This means conditions are always safe -- they never crash the bot. A
condition that can't be evaluated just skips that priority.

## Backward compatibility

Conditions are fully optional. Every existing config parses and runs
identically -- the `condition?` in the grammar is optional, and
`MoveConfig.condition` defaults to `None`. No changes are needed to any
existing config files.

The `req_met` spell type is also optional. Existing `any<damage>` templates
work exactly as before. Only configs that explicitly include `req_met` will
trigger the card requirement check.
