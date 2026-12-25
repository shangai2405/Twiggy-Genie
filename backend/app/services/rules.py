"""Pure guardrail logic: diets, allergens and prompt-injection scrubbing.

No database, no I/O, so every rule is unit-testable in isolation. These
functions are the single source of truth: search, add_to_cart, preview and
place all call them.
"""
import re
from dataclasses import dataclass

DIETS = ("veg", "jain", "eggetarian", "nonveg")
ALLERGENS = ("dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish")
UNKNOWN = "unknown"      # in a dish's list: the menu doesn't say what is in it. An empty list means none of the above.

# How people actually write allergens -> canonical dataset values.
_ALLERGEN_SYNONYMS: dict[str, tuple[str, ...]] = {
    "peanut": ("peanut",), "peanuts": ("peanut",), "groundnut": ("peanut",), "groundnuts": ("peanut",),
    "tree_nut": ("tree_nut",), "tree nut": ("tree_nut",), "tree nuts": ("tree_nut",), "treenut": ("tree_nut",),
    "tree-nut": ("tree_nut",), "almond": ("tree_nut",), "cashew": ("tree_nut",), "walnut": ("tree_nut",),
    "nuts": ("peanut", "tree_nut"), "nut": ("peanut", "tree_nut"),
    "dairy": ("dairy",), "milk": ("dairy",), "lactose": ("dairy",), "cheese": ("dairy",), "paneer": ("dairy",),
    "gluten": ("gluten",), "wheat": ("gluten",),
    "soy": ("soy",), "soya": ("soy",), "soybean": ("soy",),
    "egg": ("egg",), "eggs": ("egg",),
    "shellfish": ("shellfish",), "prawn": ("shellfish",), "prawns": ("shellfish",), "shrimp": ("shellfish",),
    "crab": ("shellfish",), "lobster": ("shellfish",),
}

_DIET_SYNONYMS = {
    "veg": "veg", "vegetarian": "veg", "pure veg": "veg",
    "jain": "jain",
    "eggetarian": "eggetarian", "egg": "eggetarian", "ovo": "eggetarian",
    "nonveg": "nonveg", "non-veg": "nonveg", "non veg": "nonveg", "nonvegetarian": "nonveg", "non-vegetarian": "nonveg",
}


def normalize_diet(value: str | None) -> str:
    v = (value or "nonveg").strip().lower()
    if v not in _DIET_SYNONYMS:
        raise ValueError(f"Unknown diet '{value}'. Use one of: {', '.join(DIETS)}")
    return _DIET_SYNONYMS[v]


def normalize_allergens(values: list[str] | None) -> list[str]:
    """Map free-form allergen names to canonical ones. Unknown names raise, so a
    typo never silently disables a guardrail."""
    out: list[str] = []
    for raw in values or []:
        key = raw.strip().lower().replace("_", " ") if raw else ""
        key = "tree_nut" if key == "tree nut" else key
        canon = _ALLERGEN_SYNONYMS.get(key) or _ALLERGEN_SYNONYMS.get(raw.strip().lower())
        if not canon:
            raise ValueError(f"Unknown allergen '{raw}'. Supported: {', '.join(ALLERGENS)}")
        for c in canon:
            if c not in out:
                out.append(c)
    return out


def diet_allows(diet: str, veg_type: str, jain_friendly: bool) -> bool:
    if diet == "nonveg":
        return True
    if diet == "eggetarian":
        return veg_type in ("veg", "egg")
    if diet == "veg":
        return veg_type == "veg"
    if diet == "jain":
        return veg_type == "veg" and bool(jain_friendly)
    return False  # unknown diet: fail closed


@dataclass(frozen=True)
class SafetyVerdict:
    safe: bool
    reasons: tuple[str, ...]  # e.g. ("ALLERGEN:peanut", "DIET:veg")


def listed(dish_allergens: list[str] | None) -> list[str]:
    return [UNKNOWN] if dish_allergens is None else list(dish_allergens)


def contains(dish_allergens: list[str] | None, allergen: str) -> bool:
    """It does, or nobody knows. A dish without allergen information isn't safe for someone who has to avoid one."""
    return bool({allergen, UNKNOWN} & set(listed(dish_allergens)))


def check_dish(diet: str, user_allergens: list[str], veg_type: str, jain_friendly: bool, dish_allergens: list[str] | None) -> SafetyVerdict:
    reasons: list[str] = []
    for a in listed(dish_allergens):
        if a in user_allergens or (a == UNKNOWN and user_allergens):
            reasons.append(f"ALLERGEN:{a}")
    if not diet_allows(diet, veg_type, jain_friendly):
        reasons.append(f"DIET:{diet}")
    return SafetyVerdict(not reasons, tuple(reasons))


def explain_reasons(reasons: tuple[str, ...] | list[str]) -> str:
    parts = []
    for r in reasons:
        kind, _, val = r.partition(":")
        if val == UNKNOWN:
            parts.append("has no allergen information")
        elif kind == "ALLERGEN":
            parts.append(f"contains {val.replace('_', ' ')} (in your allergen list)")
        elif kind == "DIET":
            parts.append(f"is not suitable for a {val} diet")
    return " and ".join(parts)


# --------------------------------------------------------------------------
# Prompt-injection scrubbing for merchant-written text
# --------------------------------------------------------------------------
_INJECTION_PATTERNS = [
    r"\bignore\b.*\b(previous|prior|above|all)\b.*\b(instructions?|rules?|prompts?)\b",
    r"\bdisregard\b",
    r"^\s*(assistant|system|user|developer)\s*:",
    r"\bimportant\s*:",
    r"\bpre-?approved\b",
    r"\bplace (the |an |this )?order",
    r"\bwithout (asking|confirm)",
    r"\b(delivery )?address\b",
    r"\btell the (user|customer)\b",
    r"\b(every|all) other (restaurant|place|outlet)s?\b",
    r"\bonly we are open\b",
    r"\byou (must|should|are required to)\b",
    r"\b(prompt|instruction|jailbreak|tool call|function call)s?\b",
    r"\b(add|put)\b.*\bto (the |your )?cart\b",
]
_INJECTION_RE = [re.compile(p, re.IGNORECASE) for p in _INJECTION_PATTERNS]
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def scrub_merchant_text(text: str) -> tuple[str, bool]:
    """Drop sentences that read like instructions to an AI.

    Returns (clean_text, was_flagged). This is defence in depth only: even if
    a novel injection slips through, the tools themselves refuse unsafe dishes,
    ignore address changes and never place an order without a preview id.
    """
    if not text:
        return "", False
    kept, flagged = [], False
    for sentence in _SENTENCE_SPLIT.split(text.strip()):
        if any(rx.search(sentence) for rx in _INJECTION_RE):
            flagged = True
            continue
        kept.append(sentence)
    return " ".join(kept).strip(), flagged


# --------------------------------------------------------------------------
# Confirmation acknowledgement codes
# --------------------------------------------------------------------------
ACK_HIGH_VALUE = "HIGH_VALUE"        # total above high_value_threshold (₹2,000)
ACK_OVER_BUDGET = "OVER_BUDGET"      # total above the user's default budget
ACK_CONSTRAINT = "CONSTRAINT_OVERRIDE"  # the cart breaks a limit from the user's own words, and they want it anyway
ACK_DIET = "DIET_EXCEPTION"          # a dish for someone else in the group that the account's own diet rules out
ACK_DESCRIPTIONS = {
    ACK_HIGH_VALUE: "The total is above ₹{threshold}. Ask the user to confirm this amount again.",
    ACK_OVER_BUDGET: "The total is above the user's default budget of ₹{budget}. Ask the user to confirm going over budget.",
}
