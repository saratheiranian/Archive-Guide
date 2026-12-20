"""Turn the semantic worker's entities into entities the game can act on.

The semantic worker's entities() function (provided, and kept as the brief
describes it) only recognises exact phrases such as "access card" or
"fragment 2". Players also type "use the card", "unlock the door",
"take fragment two", "take the second fragment" or "take fragment3". This
module fills those gaps using the command text and the current game state,
so game.py stays unmodified.
"""
import re

from game import WORLD


DIRECTIONS = ("north", "south", "east", "west")

CARD = re.compile(r"\b(?:access[\s_-]*card|key[\s_-]*card|card|pass|badge|key)\b")

FRAGMENT_AFTER = re.compile(
    r"\bfragments?[\s_#]*(?:no\.?\s*|number\s*)?(\d|one|two|three)\b"
)
FRAGMENT_BEFORE = re.compile(
    r"\b(first|second|third|1st|2nd|3rd)\s+fragment"
)
NUMBERS = {
    "1": 1, "one": 1, "first": 1, "1st": 1,
    "2": 2, "two": 2, "second": 2, "2nd": 2,
    "3": 3, "three": 3, "third": 3, "3rd": 3
}

DIRECTION_WORD = re.compile(r"\b(north|south|east|west)\b")
DIRECTION_LETTER = re.compile(r"^(?:go|move|walk|head)?\s*([nsew])$")
LETTERS = {"n": "north", "s": "south", "e": "east", "w": "west"}


VERB_ACTIONS = [
    (re.compile(r"\b(?:take|pick(?:\s+up)?|grab|collect|get|lift)\b"),
     "TAKE_ITEM"),
    (re.compile(r"\b(?:use|unlock|open|activate|swipe|insert)\b"),
     "USE_ITEM"),
]
ITEM_ACTIONS = ("TAKE_ITEM", "USE_ITEM")


def correct_action(action: str, text: str) -> str:
    """Return the action, trusting a clear verb over a TAKE/USE mix-up.

    Only TAKE_ITEM and USE_ITEM are swapped (and UNKNOWN filled in), so the
    model's decisions for MOVE, LOOK, hints and the inventory are untouched.
    The verb that appears first in the text wins.
    """
    if action not in ITEM_ACTIONS + ("UNKNOWN",):
        return action

    x = text.lower()
    found = [
        (m.start(), verb_action)
        for pattern, verb_action in VERB_ACTIONS
        for m in [pattern.search(x)]
        if m
    ]

    return min(found)[1] if found else action


def find_item(text: str) -> str | None:
    """Return the item a command names, or None."""
    for pattern in (FRAGMENT_AFTER, FRAGMENT_BEFORE):
        match = pattern.search(text)
        if match:
            number = NUMBERS.get(match.group(1))
            return f"fragment_{number}" if number else None

    if CARD.search(text):
        return "access_card"

    return None


def find_direction(text: str) -> str | None:
    """Return the first whole-word direction in a command, or None.

    "go northeast" has no valid direction (the game has no diagonal exits),
    and "go north then east" moves north: one command, one move.
    """
    match = DIRECTION_WORD.search(text)
    if match:
        return match.group(1)

    match = DIRECTION_LETTER.match(text.strip())
    return LETTERS[match.group(1)] if match else None


def normalise(action: str, text: str, entities: dict, state: dict) -> dict:
    """Return the entities the game should use for this action."""
    e = dict(entities)
    x = text.lower()

    if action in ("TAKE_ITEM", "USE_ITEM"):
        item = find_item(x)
        if item:
            e.pop("item_type", None)
            e["item"] = item

        if (
            action == "USE_ITEM"
            and not e.get("item")
            and "access_card" in state["inventory"]
        ):
            e["item"] = "access_card"

    if action == "MOVE":
        direction = find_direction(x)
        exits = list(WORLD[state["location"]]["exits"])

        if direction:
            e["direction"] = direction
        else:
            e.pop("direction", None)

            if len(exits) == 1 and not any(d in x for d in DIRECTIONS):
                e["direction"] = exits[0]

    return e
