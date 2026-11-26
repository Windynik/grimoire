"""Deck builder and mana base for the deck forge.

Places owned, legal cards in the deck colors around a backbone, in a fixed
order: required cards, backbone core, role quotas, then a curve-aware fill.
Then builds the mana base from owned lands and basic lands. Basic lands are
the one card the player is assumed to own. Makes no network calls.
"""

import re
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Set, Tuple

from backend.forge.cards import COLORS, OwnedCard, fits_colors
from backend.forge.graph import Backbone, SynergyGraph, card_weight
from backend.forge.playbook import FormatRules, Playbook
from backend.forge.tagging import TRIBAL_PREFIX as TRIBAL, tribe_plural

BASIC_FOR_COLOR = {"W": "Plains", "U": "Island", "B": "Swamp", "R": "Mountain", "G": "Forest"}
COLORLESS_BASIC = "Wastes"
COLOR_NAMES = {"W": "white", "U": "blue", "B": "black", "R": "red", "G": "green"}
CREATURES = "creatures"  # quota key that counts creature cards, not a tagged role
CORE_SHARE = 0.4  # backbone members fill at most this share of the nonland slots
CORE_SHARE_PLAYSETS = 0.6  # the same in formats with copies: a 60-card plan is 4-ofs
WINDOW = 15  # size of borderline_in and of bench
SPLASH_PIPS = 3  # pips of one splash color that make a card hard to cast
SOURCE_RANKS = ("primary", "secondary")  # the third color and after are "splash"
PASSES = 3  # placement passes to settle the land target on the placed cards
LEGAL = ("legal", "restricted")
SHORTFALL = "Only {k} playable nonland cards fit; filled the rest with basic lands."
NO_ROOM = "Couldn't fit {name}: no room left in the deck."
# A wished role or creatures get the playstyle quota plus WISH_EXTRA cards, and
# at least WISH_FLOOR (WISH_CREATURE_FLOOR for creatures). Each is per 60 cards.
WISH_EXTRA = 3
WISH_FLOOR = 6
WISH_CREATURE_FLOOR = 18
WISH_SHORT = "Your wish asks for {want} {noun} cards; only {have} fit."
QUOTA_NOUNS = {"ramp": "ramp", "draw": "card draw", "removal": "removal",
               "counterspell": "counterspell", "boardwipe": "board wipe", "tutor": "tutor",
               "creatures": "creature"}
_FETCH = re.compile(r"search your library for ([^.]*)", re.IGNORECASE)
_BASIC_LAND = re.compile(r"\bbasic lands?\b", re.IGNORECASE)
_BASIC_TYPE = re.compile(r"\b(Plains|Island|Swamp|Mountain|Forest)s?\b", re.IGNORECASE)
# A land that sacrifices other lands (Lotus Field) costs a land drop.
_SACRIFICES_LANDS = re.compile(r"\bsacrifices? (a|an|one|two|three) (untapped )?lands?\b",
                               re.IGNORECASE)
_TYPE_COLOR = {name.lower(): color for color, name in BASIC_FOR_COLOR.items()}
# Nonbasic land tiers, best first.
TIER_DUAL, TIER_ANY, TIER_UTILITY = 1, 2, 3
TIER_FULL = {TIER_ANY: "the any-color land limit is full",
             TIER_UTILITY: "the utility land limit is full"}
ANY_COLOR_LIMIT_100 = 3
ANY_COLOR_LIMIT_60 = 2
ANY_COLOR_MIN_COLORS_60 = 3  # 60-card decks take any-color lands only with 3+ colors


@dataclass
class BuildPlan:
    """What to build: the backbone, the playstyle, and the owner's wishes."""

    backbone: Backbone
    playstyle: str
    prefer: Set[str] = field(default_factory=set)
    required: Set[str] = field(default_factory=set)
    commander: Optional[OwnedCard] = None
    # Roles the wish asks for, in its order ("ramp"), and a wish for creatures.
    # Each raises its quota (see wish_quotas).
    roles: Tuple[str, ...] = ()
    creatures: bool = False


@dataclass
class DeckEntry:
    """One line of a decklist. Basic lands have no card."""

    card: Optional[OwnedCard]
    name: str
    count: int
    role: str
    reason: str
    basic: bool = False


@dataclass
class BuiltDeck:
    """A built deck. The commander is not in entries (see the commander property)."""

    fmt: FormatRules
    plan: BuildPlan
    entries: List[DeckEntry]
    land_target: int
    warnings: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    borderline_in: List[str] = field(default_factory=list)
    bench: List[str] = field(default_factory=list)

    @property
    def commander(self) -> Optional[OwnedCard]:
        """The effective commander: plan.commander in a commander format, else None."""
        return self.plan.commander if self.fmt.commander else None

    def total(self) -> int:
        """Return the number of cards in the deck, the commander included."""
        return sum(entry.count for entry in self.entries) + (1 if self.commander else 0)

    def nonland_entries(self) -> List[DeckEntry]:
        """Return the entries that are not lands (MDFCs with a land back count as nonland)."""
        return [entry for entry in self.entries
                if not entry.basic and entry.card is not None and not entry.card.is_land]

    def names(self) -> Set[str]:
        """Return the lowercase names of every card in the deck, the commander included."""
        names = {entry.name.lower() for entry in self.entries}
        if self.commander is not None:
            names.add(self.commander.name.lower())
        return names


def copies_for(card: OwnedCard, fmt: FormatRules) -> int:
    """Return how many copies of a card a deck can use.

    Args:
        card: Owned card.
        fmt: Format rules.

    Returns:
        1 in singleton formats; else the owned count for "any number" cards;
        else the owned count limited by the format's copy limit.
    """
    if fmt.singleton:
        return 1
    if card.any_number:
        return card.owned
    return min(card.owned, fmt.copies_allowed(card.legality))


def land_target(fmt: FormatRules, avg_cmc: float, mdfc_count: int) -> int:
    """Return the number of land slots for a deck.

    Args:
        fmt: Format rules that give the land range (lo, hi).
        avg_cmc: Average mana value of the nonland cards.
        mdfc_count: Number of nonland cards with a land back face.

    Returns:
        clamp(round(lo + (avg_cmc - 2.5) * 2), lo, hi) - mdfc_count // 2.
    """
    lo, hi = fmt.lands
    return max(lo, min(hi, int(round(lo + (avg_cmc - 2.5) * 2)))) - mdfc_count // 2


def curve_bucket(cmc: float) -> str:
    """Return the curve bucket of a mana value: "1" (0 and 1) to "5", then "6+"."""
    value = int(cmc)
    if value <= 1:
        return "1"
    return "6+" if value >= 6 else str(value)


def deck_colors(plan: BuildPlan, fmt: FormatRules) -> FrozenSet[str]:
    """Return the deck colors: the commander identity in commander formats, else the backbone's."""
    if fmt.commander and plan.commander is not None:
        return frozenset(plan.commander.color_identity)
    return frozenset(plan.backbone.colors)


def _playable(card: OwnedCard, colors: FrozenSet[str], commander_id: Optional[str],
              fmt: FormatRules) -> bool:
    """Lands need their color identity in the colors; nonland cards use fits_colors."""
    if card.is_land:
        in_colors = card.color_identity <= colors
    else:
        in_colors = fits_colors(card, colors, fmt)
    return (card.owned > 0 and card.id != commander_id and card.legality in LEGAL
            and "Token" not in card.types and not card.is_basic and in_colors)


def quota_keys(card: OwnedCard) -> Set[str]:
    keys = set(card.roles)
    if "Creature" in card.types:
        keys.add(CREATURES)
    return keys


def wish_quotas(quotas: Dict[str, int], fmt: FormatRules, roles: Tuple[str, ...] = (),
                creatures: bool = False) -> Dict[str, int]:
    """Return the quotas with the wished roles and creatures raised.

    The wished quotas come first, in the order of the wish, so they fill
    first. See WISH_EXTRA, WISH_FLOOR and WISH_CREATURE_FLOOR.
    """
    scale = fmt.deck_size / 60.0
    extra = int(round(WISH_EXTRA * scale))
    wished = {}  # type: Dict[str, int]
    for role in roles:
        wished[role] = max(quotas.get(role, 0) + extra, int(round(WISH_FLOOR * scale)))
    if creatures:
        wished[CREATURES] = max(quotas.get(CREATURES, 0) + extra,
                                int(round(WISH_CREATURE_FLOOR * scale)))
    wished.update((key, count) for key, count in quotas.items() if key not in wished)
    return wished


def _ordered(colors) -> List[str]:
    return [c for c in COLORS if c in colors]


@dataclass
class _Pick:
    card: OwnedCard
    count: int
    role: str
    reason: str


@dataclass
class _State:
    """Placement state that card_score reads."""

    fmt: FormatRules
    weights: Dict[str, float]
    graph: SynergyGraph
    core: Set[str]
    quotas: Dict[str, int]
    curve: Dict[str, float]
    splash: FrozenSet[str]
    prefer: Set[str]
    slots: int
    synergy: Dict[str, float]
    filled: int = 0
    counts: Dict[str, int] = field(default_factory=dict)
    named: Dict[str, int] = field(default_factory=dict)  # core card id -> fill reasons that name it
    have: Dict[str, int] = field(default_factory=dict)
    buckets: Dict[str, int] = field(default_factory=dict)
    picks: List[_Pick] = field(default_factory=list)
    plurals: Dict[str, str] = field(default_factory=dict)  # playbook tribal_plurals


def _synergy(card: OwnedCard, state: _State) -> float:
    if card.id not in state.synergy:
        state.synergy[card.id] = state.graph.weight_into(card.id, state.core)
    return state.synergy[card.id]


def _card_score(card: OwnedCard, state: _State) -> float:
    """Score a nonland card for the next open slot.

    synergy into the core + role (fills an open quota) + quality prior
    + curve fit (+1 under the bucket's target count, -1 at or over it)
    + mana (-1 for SPLASH_PIPS pips of one splash color) + prefer, each times
    its playbook weight.
    """
    w = state.weights
    open_keys = {key for key, quota in state.quotas.items() if state.have.get(key, 0) < quota}
    fills = 1 if quota_keys(card) & open_keys else 0
    bucket = curve_bucket(card.cmc)
    target = state.curve.get(bucket, 0.0) * state.slots
    curve_fit = 1 if state.buckets.get(bucket, 0) < target else -1
    pips = card.pips
    mana = -1 if any(pips.get(c, 0) >= SPLASH_PIPS for c in state.splash) else 0
    prefer = 1 if card.name.lower() in state.prefer else 0
    return (w["synergy"] * _synergy(card, state)
            + w["role"] * fills
            + w["quality"] * card.quality * state.fmt.quality_weight
            + w["curve"] * curve_fit
            + w["mana"] * mana
            + w["prefer"] * prefer)


def _best(candidates: List[OwnedCard], state: _State) -> OwnedCard:
    """Return the best candidate: score, then quality, then name."""
    return min(candidates, key=lambda c: (-_card_score(c, state), -c.quality, c.name))


def _place(card: OwnedCard, role: str, reason: str, state: _State) -> None:
    """Place as many copies as fit. A card is consumed even when no copy fits."""
    if card.id in state.counts:
        return
    count = min(copies_for(card, state.fmt), state.slots - state.filled)
    state.counts[card.id] = max(0, count)
    if count <= 0:
        return
    state.filled += count
    bucket = curve_bucket(card.cmc)
    state.buckets[bucket] = state.buckets.get(bucket, 0) + count
    for key in quota_keys(card):
        state.have[key] = state.have.get(key, 0) + count
    state.picks.append(_Pick(card, count, role, reason))


def _core_pull(card: OwnedCard, placed: Set[str], state: _State) -> float:
    """Return a member's synergy into the placed cards, times its card_weight.

    With no placed card, the synergy counts into the whole core. So each next
    member is the one that works best with the cards already in the deck:
    enablers and payoffs alternate, and a strong card beats a weak card with
    the same edges.
    """
    synergy = state.graph.weight_into(card.id, placed) if placed else _synergy(card, state)
    return synergy * card_weight(card, state.fmt)


def _open(pool: List[OwnedCard], state: _State) -> List[OwnedCard]:
    return [card for card in pool if card.id not in state.counts]


# What a card does for one hook of the plan, as the start of a sentence.
# A gives text can depend on the card (see _gives_deed); these are the defaults.
HOOK_GIVES = {
    "tokens": "Makes creature tokens",
    "death": "Sacrifices creatures",
    "lifegain": "Gains life",
    "counters": "Puts +1/+1 counters on creatures",
    "graveyard": "Fills the graveyard",
    "landfall": "Puts extra lands onto the battlefield",
    "blink": "Blinks creatures",
    "voltron": "Suits up a creature",
}
HOOK_WANTS = {
    "tokens": "Pays off a wide board",
    "death": "Pays off creatures dying",
    "lifegain": "Pays off life gain",
    "counters": "Pays off +1/+1 counters",
    "enchantments": "Pays off enchantments",
    "spells": "Pays off instants and sorceries",
    "graveyard": "Uses the graveyard",
    "artifacts": "Pays off artifacts",
    "landfall": "Pays off lands entering",
    "blink": "Has an enters ability to reuse",
    "voltron": "Pays off auras and equipment",
}
# What a tagged role does (playbook "roles"), as the start of a sentence.
ROLE_DEEDS = {
    "ramp": "Ramps",
    "draw": "Draws cards",
    "selection": "Smooths the draws",
    "removal": "Removes threats",
    "boardwipe": "Wipes the board",
    "counterspell": "Counters spells",
    "protection": "Protects the board",
    "recursion": "Brings cards back",
    "tutor": "Finds key cards",
    "finisher": "Closes the game",
}
_ARTIFACT_TOKEN = re.compile(
    r"\bcreates? [^.]*?\b(treasure|clue|food|blood|map|powerstone|lander|gold|junk|incubator)\b",
    re.IGNORECASE)


def _article(word: str) -> str:
    return "an" if word[:1].upper() in "AEIOU" else "a"


def _gives_deed(card: OwnedCard, hook: str) -> Optional[str]:
    """What the card adds to a hook of the plan, or None for an unknown hook."""
    if hook.startswith(TRIBAL):
        tribe = hook[len(TRIBAL):]
        if tribe in card.subtypes or "Changeling" in card.keywords:
            return f"Is {_article(tribe)} {tribe}"
        return f"Makes {tribe} tokens"
    if hook == "artifacts":
        token = _ARTIFACT_TOKEN.search(card.oracle_text or "")
        if token:
            return f"Makes {token.group(1).capitalize()}"
        return "Adds an artifact" if "Artifact" in card.types else "Makes artifact tokens"
    if hook == "enchantments":
        return "Adds an enchantment" if "Enchantment" in card.types else "Finds enchantments"
    if hook == "spells":
        for kind in ("Instant", "Sorcery"):
            if kind in card.types:
                return f"Adds {_article(kind)} {kind.lower()}"
        return "Copies or casts spells"
    return HOOK_GIVES.get(hook)


def _wants_deed(hook: str, plurals: Dict[str, str]) -> Optional[str]:
    """What the card pays off for a hook of the plan, or None for an unknown hook."""
    if hook.startswith(TRIBAL):
        tribe = hook[len(TRIBAL):]
        return f"Pays off {tribe_plural(tribe, plurals)}"
    return HOOK_WANTS.get(hook)


def core_reason(card: OwnedCard, plan: BuildPlan,
                plurals: Optional[Dict[str, str]] = None) -> str:
    """One short sentence on what a core card does for the plan.

    The hooks of the plan come first: the first one the card gives and the
    first one it wants. Then the card's first role. The old text "Core card of
    the <plan> plan." stays when nothing better is known.

    Args:
        card: A tagged card (gives, wants and roles are set).
        plan: The build plan; its backbone has the hooks and the name.
        plurals: Irregular plurals of creature types (playbook tribal_plurals).

    Returns:
        For example "Makes Treasure for the Artifacts plan." or "Pays off artifacts."
    """
    plurals = plurals or {}
    name = plan.backbone.name
    gives = next((d for d in (_gives_deed(card, h) for h in plan.backbone.hooks
                              if h in card.gives) if d), None)
    wants = next((d for d in (_wants_deed(h, plurals) for h in plan.backbone.hooks
                              if h in card.wants) if d), None)
    if gives and wants:
        return f"{gives} and {wants[:1].lower()}{wants[1:]}."
    if gives:
        return f"{gives} for the {name} plan."
    if wants:
        return f"{wants}."
    role = next((r for r in sorted(card.roles) if r in ROLE_DEEDS), None)
    if role:
        return f"{ROLE_DEEDS[role]} for the {name} plan."
    return f"Core card of the {name} plan."


def _synergy_reason(card: OwnedCard, state: _State) -> str:
    """Name a core card that this card works with, and what it does there.

    The core card named the fewest times so far wins, so the reasons spread over
    the core. Then the heaviest synergy edge wins, then the core card name, so the
    text is the same on each run.
    """
    best = None
    for edge in state.graph.between(set(state.core) | {card.id}):
        if card.id not in (edge.src, edge.dst):
            continue
        other = edge.dst if edge.src == card.id else edge.src
        if other == card.id or other not in state.core:
            continue
        key = (state.named.get(other, 0), -edge.weight, state.graph.cards[other].name, edge.hook)
        if best is None or key < best[0]:
            best = (key, edge, other)
    if best is None:
        return "Synergy with the core."
    _, edge, other = best
    state.named[other] = state.named.get(other, 0) + 1
    partner = state.graph.cards[other].name
    deed = (_gives_deed(card, edge.hook) if edge.src == card.id
            else _wants_deed(edge.hook, state.plurals))
    if deed:
        return "Works with %s: %s%s." % (partner, deed[:1].lower(), deed[1:])
    return "Works with %s." % partner


def _fill_reason(card: OwnedCard, state: _State) -> Tuple[str, str]:
    if _synergy(card, state) > 0:
        return "synergy", _synergy_reason(card, state)
    if card.roles:
        role = sorted(card.roles)[0]
        return role, f"{ROLE_DEEDS[role]}." if role in ROLE_DEEDS else f"Adds {role}."
    return "synergy", "Strong card for the curve."


def _place_nonland(pool: List[OwnedCard], members: List[OwnedCard],
                   required: List[OwnedCard], plan: BuildPlan, state: _State) -> None:
    """Place nonland cards: required, core, role quotas, then the curve-aware fill.

    Core members go in by _core_pull (ties by card score, quality, name) and
    fill at most CORE_SHARE of the slots (CORE_SHARE_PLAYSETS in formats with
    copies).
    """
    for card in required:
        _place(card, "core", "Required card.", state)
    fmt = state.fmt
    share = CORE_SHARE if fmt.singleton or fmt.max_copies <= 1 else CORE_SHARE_PLAYSETS
    core_cap = state.slots * share
    left = [card for card in members if card.id not in state.counts]
    # The commander and the required cards count as placed.
    placed = (state.core - {card.id for card in members}) | {p.card.id for p in state.picks}
    while state.filled < core_cap and left:
        card = min(left, key=lambda c: (-_core_pull(c, placed, state), -_card_score(c, state),
                                        -c.quality, c.name))
        left.remove(card)
        _place(card, "core", core_reason(card, plan, state.plurals), state)
        placed.add(card.id)
    for key, quota in state.quotas.items():
        while state.have.get(key, 0) < quota and state.filled < state.slots:
            candidates = [c for c in _open(pool, state) if key in quota_keys(c)]
            if not candidates:
                break
            card = _best(candidates, state)
            if key == CREATURES:
                _place(card, "synergy", "Fills the creature quota.", state)
            else:
                _place(card, key, f"Fills the {key} quota.", state)
    while state.filled < state.slots:
        candidates = _open(pool, state)
        if not candidates:
            break
        card = _best(candidates, state)
        _place(card, *_fill_reason(card, state), state)


def _pip_demand(cards: List[Tuple[OwnedCard, int]], colors: FrozenSet[str]) -> Dict[str, int]:
    demand = {}  # type: Dict[str, int]
    for card, count in cards:
        for color, pips in card.pips.items():
            if color in colors:
                demand[color] = demand.get(color, 0) + pips * count
    return demand


def color_ranks(demand: Dict[str, int]) -> List[str]:
    """Deck colors with pip demand, most demanded first (ties in WUBRG order)."""
    return sorted((c for c, n in demand.items() if n > 0),
                  key=lambda c: (-demand[c], COLORS.index(c)))


def _splash_colors(demand: Dict[str, int]) -> FrozenSet[str]:
    return frozenset(color_ranks(demand)[len(SOURCE_RANKS):])


def _split_basics(total: int, colors: FrozenSet[str], demand: Dict[str, int]) -> Dict[str, int]:
    """Split basic lands across the colors by pip share (largest remainder)."""
    if total <= 0:
        return {}
    ordered = _ordered(colors)
    if not ordered:
        return {COLORLESS_BASIC: total}
    weights = {c: demand.get(c, 0) for c in ordered}
    if not sum(weights.values()):
        weights = {c: 1 for c in ordered}
    whole = sum(weights.values())
    shares = {c: total * weights[c] / whole for c in ordered}
    split = {c: int(shares[c]) for c in ordered}
    by_remainder = sorted(ordered, key=lambda c: (-(shares[c] - split[c]), COLORS.index(c)))
    for c in by_remainder[:total - sum(split.values())]:
        split[c] += 1
    return {BASIC_FOR_COLOR[c]: n for c, n in split.items() if n > 0}


def fetch_colors(card: OwnedCard, colors: FrozenSet[str]) -> FrozenSet[str]:
    """Return the deck colors a land can fetch from the library.

    Args:
        card: Land card. Its oracle text is read.
        colors: Deck colors.

    Returns:
        All deck colors when the land searches for a basic land card; the
        colors of the named basic land types ("a Forest or Plains card");
        else an empty set.
    """
    found = set()  # type: Set[str]
    for clause in _FETCH.findall(card.oracle_text or ""):
        if _BASIC_LAND.search(clause):
            return frozenset(colors)
        found.update(_TYPE_COLOR[name.lower()] for name in _BASIC_TYPE.findall(clause))
    return frozenset(found) & colors


def land_colors(card: OwnedCard, colors: FrozenSet[str]) -> FrozenSet[str]:
    """Return the deck colors a land is a source for: the colors it makes or fetches.

    Args:
        card: Land card.
        colors: Deck colors.

    Returns:
        (produced_mana & colors) | fetch_colors(card, colors).
    """
    return (frozenset(card.produced_mana) & colors) | fetch_colors(card, colors)


def sacrifices_lands(card: OwnedCard) -> bool:
    """Return True when a land's text sacrifices other lands (for example Lotus Field)."""
    return bool(_SACRIFICES_LANDS.search(card.oracle_text or ""))


def land_tier(card: OwnedCard, colors: FrozenSet[str]) -> Optional[int]:
    """Return the priority tier of a nonbasic land for the deck colors.

    Args:
        card: Land card (identity already inside the deck colors).
        colors: Deck colors.

    Returns:
        TIER_DUAL for fetch lands and for lands that make 2+ deck colors and
        nothing outside the deck colors and C; TIER_ANY for lands that make a
        deck color and also colors outside the deck; TIER_UTILITY for every
        other land that makes only deck colors or C (one color, colorless,
        none); None for a land that makes only colors outside the deck, and
        for a fetch land that fetches only colors outside the deck.
    """
    if fetch_colors(card, colors):
        return TIER_DUAL
    if fetch_colors(card, frozenset(COLORS)):
        # A fetch land for colors outside the deck (Flooded Strand in a red
        # deck) fetches nothing.
        return None
    made = frozenset(card.produced_mana) & colors
    if card.produced_mana - colors - {"C"}:
        return TIER_ANY if made else None
    return TIER_DUAL if len(made) >= 2 else TIER_UTILITY


def _tier_limits(fmt: FormatRules, colors: FrozenSet[str]) -> Dict[int, float]:
    if fmt.deck_size >= 80:
        any_color = ANY_COLOR_LIMIT_100
    else:
        any_color = ANY_COLOR_LIMIT_60 if len(colors) >= ANY_COLOR_MIN_COLORS_60 else 0
    return {TIER_DUAL: float("inf"), TIER_ANY: any_color,
            TIER_UTILITY: fmt.utility_land_limit}


def _mana_base(lands: List[OwnedCard], colors: FrozenSet[str], demand: Dict[str, int],
               fmt: FormatRules, target: int, land_slots: int,
               required: List[OwnedCard]) -> Tuple[List[DeckEntry], List[str], List[str]]:
    """Choose nonbasic lands and basic lands, then check color sources.

    Args:
        lands: Playable owned lands (identity in the deck colors, legal, not basic).
        colors: Deck colors.
        demand: Pip demand per color of the placed nonland cards.
        fmt: Format rules (utility limit, color sources, copies).
        target: Land target. Nonbasics take at most target - basics floor.
        land_slots: Number of land cards to place (more than target on a shortfall).
        required: Required land cards. They go first, inside their tier limit.

    Returns:
        (land entries, warnings, notes). Lands rank by tier (see land_tier),
        then lands that sacrifice other lands last, then deck colors covered,
        then quality. Any-color lands stop at 3 copies in 100-card decks and
        at 2 in 60-card decks with 3+ colors (0 otherwise); other single-color
        and colorless lands stop at fmt.utility_land_limit. Basic lands fill
        the rest.
    """
    floor = len(colors) * (4 if fmt.deck_size >= 80 else 3)
    cap = max(0, min(target, land_slots) - floor)
    limits = _tier_limits(fmt, colors)
    required_ids = {card.id for card in required}
    warnings = []  # type: List[str]
    tiers = {l.id: land_tier(l, colors) for l in lands}
    for card in required:
        if tiers.get(card.id) is None:
            warnings.append(f"Couldn't fit {card.name}: it makes no mana of the deck colors.")
    ranked = sorted((l for l in lands if tiers[l.id] is not None),
                    key=lambda l: (l.id not in required_ids, tiers[l.id], sacrifices_lands(l),
                                   -len(land_colors(l, colors)), -l.quality, l.name))
    entries = []  # type: List[DeckEntry]
    taken = 0
    per_tier = {}  # type: Dict[int, int]
    for card in ranked:
        tier = tiers[card.id]
        room = limits[tier] - per_tier.get(tier, 0)
        count = int(min(copies_for(card, fmt), cap - taken, room))
        if count <= 0:
            if card.id in required_ids:
                why = (TIER_FULL[tier] if cap > taken and room <= 0
                       else "no room left for nonbasic lands")
                warnings.append(f"Couldn't fit {card.name}: {why}.")
            continue
        taken += count
        per_tier[tier] = per_tier.get(tier, 0) + count
        made = "/".join(_ordered(land_colors(card, colors)))
        if not made:
            reason = "Utility land."
        elif card.produced_mana & colors:
            reason = f"Makes {made} mana."
        else:
            reason = f"Fetches {made} mana."
        entries.append(DeckEntry(card=card, name=card.name, count=count, role="land",
                                 reason=reason))
    split = _split_basics(land_slots - taken, colors, demand)
    for name, count in split.items():
        color = next((c for c, n in BASIC_FOR_COLOR.items() if n == name), None)
        reason = f"Basic land for {COLOR_NAMES[color]}." if color else "Basic land."
        entries.append(DeckEntry(card=None, name=name, count=count, role="basic",
                                 reason=reason, basic=True))
    notes = []
    if split:
        notes.append(f"Add {sum(split.values())} basic lands: "
                     + ", ".join(f"{n} {name}" for name, n in split.items()))
    return entries, warnings + _source_warnings(entries, demand, fmt, colors), notes


def color_sources(entries: List[DeckEntry], colors: FrozenSet[str]) -> Dict[str, int]:
    """Return the land sources per deck color.

    Args:
        entries: Deck entries. A nonbasic land is a source for each deck color
            in land_colors (fetch lands included); a basic land for its own color.
        colors: Deck colors.

    Returns:
        Mapping of color to the number of land copies that make it.
    """
    sources = {}  # type: Dict[str, int]
    for entry in entries:
        if entry.card is not None and not entry.card.is_land:
            continue
        made = land_colors(entry.card, colors) if entry.card is not None else {
            c for c, n in BASIC_FOR_COLOR.items() if n == entry.name}
        for color in made:
            sources[color] = sources.get(color, 0) + entry.count
    return sources


def source_shortfalls(entries: List[DeckEntry], demand: Dict[str, int], fmt: FormatRules,
                      colors: FrozenSet[str]) -> List[Tuple[str, int, int]]:
    """Return the demanded colors with fewer land sources than fmt.color_sources.

    Args:
        entries: Deck entries. A nonbasic land is a source for each deck color
            in land_colors (fetch lands included); a basic land for its own color.
        demand: Pip demand per deck color. Colors with no demand need no sources.
        fmt: Format rules with color_sources.
        colors: Deck colors.

    Returns:
        (color, sources, sources needed) per short color. The most demanded
        color needs the primary count, the second the secondary count, and the
        rest the splash count (ties in WUBRG order).
    """
    sources = color_sources(entries, colors)
    short = []
    for rank, color in enumerate(color_ranks(demand)):
        need = fmt.color_sources[SOURCE_RANKS[rank] if rank < len(SOURCE_RANKS) else "splash"]
        have = sources.get(color, 0)
        if have < need:
            short.append((color, have, need))
    return short


def _source_warnings(entries: List[DeckEntry], demand: Dict[str, int],
                     fmt: FormatRules, colors: FrozenSet[str]) -> List[str]:
    """Warn for each demanded color with fewer sources than fmt.color_sources."""
    return [f"Only {have} {COLOR_NAMES[color]} {'source' if have == 1 else 'sources'}; "
            f"{need} recommended."
            for color, have, need in source_shortfalls(entries, demand, fmt, colors)]


def _avg_cmc(cards: List[Tuple[OwnedCard, int]], fallback: float) -> float:
    copies = sum(count for _, count in cards)
    if not copies:
        return fallback
    return sum(card.cmc * count for card, count in cards) / copies


def _curve_mean(curve: Dict[str, float]) -> float:
    total = sum(curve.values())
    if not total:
        return 2.5
    return sum(share * (6 if bucket == "6+" else int(bucket))
               for bucket, share in curve.items()) / total


def _resolve_required(plan: BuildPlan, pool: List[OwnedCard],
                      all_cards: List[OwnedCard]) -> Tuple[List[OwnedCard], List[str]]:
    """Match required names to playable cards. Unmatched names become warnings."""
    by_name = {card.name.lower(): card for card in pool}
    known = {card.name.lower(): card for card in all_cards}
    commander = plan.commander.name.lower() if plan.commander else None
    found, seen, warnings = [], set(), []  # type: List[OwnedCard], Set[str], List[str]
    for name in sorted(plan.required, key=str.lower):
        key = name.strip().lower()
        if key == commander or (key in known and known[key].is_basic):
            continue
        if key in by_name:
            if by_name[key].id not in seen:  # "Sol Ring" and "sol ring " are one card
                seen.add(by_name[key].id)
                found.append(by_name[key])
        else:
            warnings.append(f"{name.strip()} is not an owned, legal card in the deck colors; "
                            "left it out.")
    return found, warnings


def build_deck(cards: List[OwnedCard], graph: SynergyGraph, playbook: Playbook,
               plan: BuildPlan, fmt: FormatRules) -> BuiltDeck:
    """Build a legal deck from owned cards around a backbone.

    Args:
        cards: Tagged owned cards (hydrated for the format).
        graph: Synergy graph of the cards.
        playbook: Playbook with quotas, curve targets and score weights.
        plan: Backbone, playstyle, preferred and required names, commander.
        fmt: Format rules. Pass the scaled rules for a Casual deck.

    Returns:
        The deck. Every entry is owned (basic lands excepted), legal, inside
        the deck colors, and within copies_for. total() equals fmt.deck_size;
        basic lands fill any slots the pool cannot fill.
    """
    commander = plan.commander if fmt.commander else None
    colors = deck_colors(plan, fmt)
    pool = [c for c in cards if _playable(c, colors, commander.id if commander else None, fmt)]
    nonland = [c for c in pool if not c.is_land]
    lands = [c for c in pool if c.is_land]
    required, warnings = _resolve_required(plan, pool, cards)
    required_nonland = [c for c in required if not c.is_land]
    member_ids = set(plan.backbone.members)
    members = [c for c in nonland if c.id in member_ids]
    core = set(member_ids) | ({commander.id} if commander else set())
    reserved = 1 if commander else 0
    curve = playbook.curve_target(fmt, plan.playstyle)
    seed = [(c, copies_for(c, fmt)) for c in required_nonland + members]
    seed += [(commander, 1)] if commander else []
    splash = _splash_colors(_pip_demand(seed, colors))
    synergy = {}  # type: Dict[str, float]

    target = land_target(fmt, _avg_cmc(seed, _curve_mean(curve)), 0)
    state = None  # type: Optional[_State]
    for _ in range(PASSES):
        state = _State(fmt=fmt, weights=playbook.weights, graph=graph, core=core,
                       quotas=wish_quotas(playbook.quotas(fmt, plan.playstyle), fmt,
                                          plan.roles, plan.creatures), curve=curve,
                       splash=splash, prefer={n.strip().lower() for n in plan.prefer},
                       slots=max(0, fmt.deck_size - target - reserved), synergy=synergy,
                       plurals=dict(playbook.tribal_plurals or {}))
        _place_nonland(nonland, members, required_nonland, plan, state)
        placed = [(p.card, p.count) for p in state.picks]
        mdfc = sum(count for card, count in placed if card.mdfc_land_back)
        settled = land_target(fmt, _avg_cmc(placed, _curve_mean(curve)), mdfc)
        if settled == target:
            break
        target = settled
    # The last pass sized its slots with `target` only when it settled; keep that size.
    target = fmt.deck_size - reserved - state.slots

    if state.filled < state.slots:
        warnings.append(SHORTFALL.format(k=state.filled))
    warnings += [NO_ROOM.format(name=c.name) for c in required_nonland
                 if not state.counts.get(c.id)]
    for key in list(plan.roles) + ([CREATURES] if plan.creatures else []):
        if state.have.get(key, 0) < state.quotas[key]:
            warnings.append(WISH_SHORT.format(want=state.quotas[key], have=state.have.get(key, 0),
                                              noun=QUOTA_NOUNS.get(key, key)))
    placed = [(p.card, p.count) for p in state.picks]
    demand = _pip_demand(placed + ([(commander, 1)] if commander else []), colors)
    land_slots = fmt.deck_size - reserved - state.filled
    land_entries, source_warnings, notes = _mana_base(
        lands, colors, demand, fmt, target, land_slots,
        [c for c in required if c.is_land])
    warnings += source_warnings

    entries = [DeckEntry(card=p.card, name=p.card.name, count=p.count, role=p.role,
                         reason=p.reason) for p in state.picks]
    bench = sorted(_open(nonland, state),
                   key=lambda c: (-_card_score(c, state), -c.quality, c.name))[:WINDOW]
    return BuiltDeck(
        fmt=fmt, plan=plan, entries=entries + land_entries, land_target=target,
        warnings=warnings, notes=notes,
        borderline_in=[p.card.id for p in state.picks[-WINDOW:]],
        bench=[c.id for c in bench],
    )
