"""Unit tests for the provided game engine (game.py is used unmodified)."""
import pytest

import game


@pytest.fixture
def state():
    return game.fresh("user-1")


def test_fresh_state_does_not_share_room_items(state):
    other = game.fresh("user-2")
    state["room_items"]["reception"].clear()

    assert other["room_items"]["reception"] == ["access_card"]
    assert game.WORLD["reception"]["items"] == ["access_card"]


def test_present_adds_room_view(state):
    view = game.present(state)

    assert view["room"] == {
        "id": "reception",
        "name": "Reception",
        "description": "A moonlit console faces a sealed northern door.",
        "exits": ["north"],
        "items": ["access_card"],
    }


def test_full_playthrough_and_hints(state):
    steps = [
        ("LOOK", {}, True, "A moonlit console faces a sealed northern door."),
        ("ASK_FOR_HINT", {}, True, "Look for and take the access card."),
        ("CHECK_INVENTORY", {}, True, "Inventory: empty"),
        ("MOVE", {"direction": "north"}, False, "The door is locked."),
        ("USE_ITEM", {"item": "access_card"}, False,
         "That item has no effect here."),
        ("TAKE_ITEM", {"item": "access_card"}, True,
         "You collected access card."),
        ("TAKE_ITEM", {"item": "access_card"}, False, "That item is not here."),
        ("ASK_FOR_HINT", {}, True, "Try using the access card."),
        ("USE_ITEM", {"item": "access_card"}, True,
         "The northern door unlocks."),
        ("ASK_FOR_HINT", {}, True, "The northern route is open. Move north."),
        ("MOVE", {"direction": "west"}, False,
         "There is no exit in that direction."),
        ("MOVE", {"direction": "north"}, True, "You move north."),
        ("ASK_FOR_HINT", {}, True, "Take fragment 1, then explore east."),
        ("TAKE_ITEM", {"item_type": "fragment"}, True,
         "You collected fragment 1."),
        ("MOVE", {"direction": "east"}, True, "You move east."),
        ("TAKE_ITEM", {"item_type": "fragment"}, False,
         "Please specify fragment 2 or fragment 3."),
        ("MOVE", {"direction": "north"}, False,
         "Three fragments are required."),
        ("ASK_FOR_HINT", {}, True, "Collect fragment 2 and fragment 3."),
        ("TAKE_ITEM", {"item": "fragment_2"}, True, "You collected fragment 2."),
        ("TAKE_ITEM", {}, False, "I could not identify the item."),
        ("TAKE_ITEM", {"item_type": "fragment"}, True,
         "You collected fragment 3."),
        ("ASK_FOR_HINT", {}, True, "All fragments are collected. Move north."),
        ("DANCE", {}, False, "The command was not understood."),
        ("MOVE", {"direction": "north"}, True, "You move north."),
        ("ASK_FOR_HINT", {}, True, "You have completed the archive."),
    ]

    for turn, (action, entities, ok, message) in enumerate(steps, start=1):
        assert game.apply(state, action, entities) == (ok, message), action
        assert state["turn"] == turn

    assert state["status"] == "WON"
    assert state["location"] == "exit"
    assert sorted(state["inventory"]) == [
        "access_card", "fragment_1", "fragment_2", "fragment_3"
    ]


def test_resolve_returns_none_without_a_match(state):
    assert game.resolve(state, {}) is None
    assert game.resolve(state, {"item_type": "fragment"}) is None
