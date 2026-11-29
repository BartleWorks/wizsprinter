"""Counting the team from the end in the host's order (`SprintyCombat.team_order`).

A team that isn't an Adventure Party group sits in the order it walked in, so a host that
knows who its hitter is hands the order over, and the seats its players hold are filled
again in that order. Everyone else keeps their own seat, so `ally(last)` is the team's last
seat: the order's last player unless a minion or someone else's wizard sits after it.
`fake_combat()` gives each team member the owner id of its seat, 1 up.
"""

import pytest

from .fakes import Member, fake_combat


def _team(n: int = 4) -> list[Member]:
    return [Member(f"seat {i}") for i in range(1, n + 1)]


@pytest.mark.parametrize("me", range(4))
async def test_with_a_team_order_every_client_counts_the_orders_last_as_last(me):
    team = _team()
    combat = fake_combat([], team=team, me=me)
    # Seat 1 walked in first, but the host's order puts it last: it is the hitter.
    combat.team_order = [4, 3, 2, 1]

    assert await combat.get_nth_ally_or_none(-1) is team[0]
    assert await combat.get_nth_ally_or_none(-2) is team[1]
    assert await combat.get_nth_ally_or_none(-4) is team[3]


@pytest.mark.parametrize("me", range(4))
async def test_without_one_the_seats_decide(me):
    team = _team()
    combat = fake_combat([], team=team, me=me)

    assert await combat.get_nth_ally_or_none(-1) is team[3]


async def test_the_order_is_taken_at_construction_too():
    team = _team(2)
    combat = fake_combat([], team=team)
    plain = type(combat)(combat.client, combat.config, team_order=(1, 2))

    assert plain.team_order == [1, 2]
    assert type(combat)(combat.client, combat.config).team_order is None


async def test_a_player_the_order_names_but_who_is_not_in_the_fight_is_skipped():
    team = _team(3)
    combat = fake_combat([], team=team)
    combat.team_order = [4, 3, 2, 1]  # seat 4's owner is not in this fight

    assert await combat.get_nth_ally_or_none(-1) is team[0]
    assert await combat.get_nth_ally_or_none(-3) is team[2]
    assert await combat.get_nth_ally_or_none(-4) is None


async def test_a_player_the_order_does_not_name_keeps_its_own_seat():
    team = _team()
    combat = fake_combat([], team=team)
    # Only seats 2 and 4 are ours, and the order swaps them; seats 1 and 3 are someone
    # else's wizards, and stay where they sit.
    combat.team_order = [4, 2]

    assert [m.name_ for m in await combat.get_team_in_order()] == ["seat 1", "seat 4", "seat 3", "seat 2"]
    assert await combat.get_nth_ally_or_none(-1) is team[1]


@pytest.mark.parametrize("me", range(3))
async def test_a_minion_in_the_last_seat_is_ally_last_on_every_client(me):
    # P1-P3 in, and a minion spawned into the fourth seat: the order's last player is
    # second from the end.
    team = [*_team(3), Member("minion", minion=True)]
    combat = fake_combat([], team=team, me=me)
    combat.team_order = [1, 2, 3]

    assert await combat.get_nth_ally_or_none(-1) is team[3]
    assert await combat.get_nth_ally_or_none(-2) is team[2]


async def test_a_minion_carrying_a_players_id_keeps_its_seat():
    team = [*_team(3), Member("minion", minion=True)]
    combat = fake_combat([], team=team)
    team[3].participant.owner_id = 1  # as if P1 had summoned it
    combat.team_order = [3, 2, 1]

    assert [m.name_ for m in await combat.get_team_in_order()] == ["seat 3", "seat 2", "seat 1", "minion"]


async def test_an_unreadable_minion_flag_counts_as_a_player():
    team = _team(2)
    team[1].participant.minion = RuntimeError("unreadable")
    combat = fake_combat([], team=team)
    combat.team_order = [2, 1]

    assert [m.name_ for m in await combat.get_team_in_order()] == ["seat 2", "seat 1"]


async def test_a_forward_index_still_counts_the_others_in_seat_order():
    team = _team()
    combat = fake_combat([], team=team, me=0)
    combat.team_order = [4, 3, 2, 1]

    assert await combat.get_nth_ally_or_none(0) is team[1]
    assert await combat.get_nth_ally_or_none(2) is team[3]


async def test_a_combat_made_without_init_has_no_order():
    combat = fake_combat([], team=_team(2))
    bare = object.__new__(type(combat))

    assert bare.team_order is None
