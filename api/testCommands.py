"""Unit tests for completing the semantic worker's entities."""
import pytest

from commands import correct_action, find_direction, find_item, normalise
from game import fresh


def state(location="reception", inventory=()):
    s = fresh("user-1")
    s["location"] = location
    s["inventory"] = list(inventory)
    return s


@pytest.mark.parametrize(
    "text, expected",
    [
        ("take the access card", "access_card"),
        ("pick up the card", "access_card"),
        ("grab the keycard", "access_card"),
        ("take the key-card", "access_card"),
        ("take the key", "access_card"),
        ("take fragment 2", "fragment_2"),
        ("take fragment_2", "fragment_2"),
        ("take fragment two", "fragment_2"),
        ("take fragment3", "fragment_3"),
        ("pick up fragment #3", "fragment_3"),
        ("take fragment no. 1", "fragment_1"),
        ("take fragment number three", "fragment_3"),
        ("take the second fragment", "fragment_2"),
        ("take the 3rd fragment", "fragment_3"),
        ("take fragment 7", None),
        ("take the fragment", None),
        ("look around", None),
    ],
)
def test_find_item(text, expected):
    assert find_item(text) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("go north", "north"),
        ("head west", "west"),
        ("go north then east", "north"),
        ("go northeast", None),
        ("n", "north"),
        ("go s", "south"),
        ("move e", "east"),
        ("walk w", "west"),
        ("go to the next room", None),
    ],
)
def test_find_direction(text, expected):
    assert find_direction(text) == expected


def test_take_replaces_a_vague_fragment_with_the_named_one():
    e = normalise(
        "TAKE_ITEM", "take fragment two", {"item_type": "fragment"},
        state("laboratory")
    )
    assert e == {"item": "fragment_2"}


def test_take_keeps_a_vague_fragment_when_none_is_named():
    e = normalise(
        "TAKE_ITEM", "take the fragment", {"item_type": "fragment"},
        state("archive")
    )
    assert e == {"item_type": "fragment"}


def test_use_defaults_to_the_card_when_it_is_held():
    e = normalise(
        "USE_ITEM", "unlock the door", {}, state(inventory=["access_card"])
    )
    assert e == {"item": "access_card"}


def test_use_without_the_card_names_nothing():
    assert normalise("USE_ITEM", "unlock the door", {}, state()) == {}


def test_move_corrects_the_worker_direction():
    e = normalise(
        "MOVE", "go northeast", {"direction": "east"}, state("archive")
    )
    assert e == {}


def test_move_through_the_only_exit():
    e = normalise("MOVE", "go through the door", {}, state())
    assert e == {"direction": "north"}


def test_move_never_guesses_with_several_exits():
    e = normalise("MOVE", "walk to the next room", {}, state("archive"))
    assert e == {}


def test_other_actions_are_unchanged():
    e = normalise("LOOK", "look at the card", {"x": 1}, state())
    assert e == {"x": 1}


@pytest.mark.parametrize(
    "action, text, expected",
    [
        ("USE_ITEM", "pick up the card", "TAKE_ITEM"),
        ("USE_ITEM", "grab the keycard", "TAKE_ITEM"),
        ("TAKE_ITEM", "unlock the door", "USE_ITEM"),
        ("TAKE_ITEM", "open the door with the card", "USE_ITEM"),
        ("UNKNOWN", "get fragment two", "TAKE_ITEM"),
        ("USE_ITEM", "take the card and unlock the door", "TAKE_ITEM"),
        ("TAKE_ITEM", "take the access card", "TAKE_ITEM"),
        ("USE_ITEM", "the card on the door", "USE_ITEM"),
        ("UNKNOWN", "hello there", "UNKNOWN"),
        ("MOVE", "go through the open door", "MOVE"),
        ("LOOK", "look at what I can take", "LOOK"),
    ],
)
def test_correct_action(action, text, expected):
    assert correct_action(action, text) == expected
