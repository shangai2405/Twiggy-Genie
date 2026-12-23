"""Deterministic, code-level decisions that must not depend on the LLM.

- Is this message an explicit "yes" to a pending preview? (only then do we place)
- Is it a "no"?
- Did the user ask to cancel an order in *this* message? (only then may cancel_order run)
- Is a question to the user justified, or is there enough to act on?
"""
import re

from app.services.intent import ParsedIntent

_AFFIRM = [
    r"yes", r"y", r"yeah", r"yep", r"yup", r"ya", r"yess+", r"sure", r"ok", r"okay", r"okk+", r"k",
    r"confirm(ed)?", r"place( it| the order| order)?", r"go ahead", r"do it", r"please do", r"go for it",
    r"sounds good", r"perfect", r"absolutely", r"correct", r"done", r"order it", r"book it",
    r"haan?", r"ha+n*", r"han ji", r"haan ji", r"ji", r"theek hai", r"thik hai", r"kar do", r"order kar do",
    r"chalega", r"bilkul",
]
_DENY = [r"no", r"nope", r"nah", r"don'?t", r"do not", r"stop", r"wait", r"hold on", r"not now",
         r"nahi?n?", r"mat", r"ruk(o)?", r"cancel( it)?", r"never ?mind"]
_MODIFIERS = re.compile(
    r"\b(but|instead|change|swap|remove|add|make it|less|more|without|except|also|replace|different|another|"
    r"spicier|milder|cheaper|extra|only|just one|two|three|four|five|double|half)\b",
    re.I,
)
_AFFIRM_RE = re.compile(r"^(?:" + "|".join(_AFFIRM) + r")\b", re.I)
_DENY_RE = re.compile(r"^(?:" + "|".join(_DENY) + r")\b", re.I)
_CANCEL_RE = re.compile(r"\bcancel\b|\bband kar\b|\brad kar\b|\bmat bhej\b|\bcall off\b", re.I)


_FILLER = {"please", "pls", "plz", "bhai", "yaar", "thanks", "thank", "you", "genie", "the"}


def _norm(text: str) -> str:
    words = re.sub(r"[^\w\s'₹]", " ", (text or "").lower()).split()
    kept = [w for w in words if w not in _FILLER]
    return " ".join(kept or words)


def classify_reply(text: str) -> str:
    """'affirm' | 'deny' | 'other'. Conservative: anything that also asks for a
    change is 'other', so "yes but make it two" never places the old cart."""
    t = _norm(text)
    if not t or len(t.split()) > 8:
        return "other"
    if _MODIFIERS.search(t):
        return "other"
    if _DENY_RE.match(t):
        return "deny"
    if _AFFIRM_RE.match(t):
        return "affirm"
    return "other"


def asks_to_cancel(text: str) -> bool:
    return bool(_CANCEL_RE.search(text or ""))


_BROWSE_RE = re.compile(r"\?|\b(?:show|list|menu|what|which|suggest|ideas?|tell me|compare|kya|dikhao|dikha|batao|bata|konsa|kaunsa)\b", re.I)
_ORDER_RE = re.compile(r"\b(?:order|get me|bring|buy|i want|i need|i'd like|give me|mangwa\w*|manga\w*|bhej\w*|chahiye)\b", re.I)


def _covers(words: list[str], hit: dict) -> bool:
    """Does this search hit match every dish, cuisine or restaurant word the user used?"""
    name = f"{hit['dish']} {hit['cuisine']} {hit['restaurant']}".lower()
    return all((w[:-1] if w.endswith("s") and len(w) > 4 else w) in name for w in words)


CLAIMS_ACTION_RE = re.compile(r"\b(?:order preview|preview of your order|i(?:['’]ve| have) (?:gone ahead|added|put|placed|ordered|prepared|set up))\b", re.I)
HINDI_SCRIPT_RE = re.compile(r"[\u0900-\u097F]")


def reply_problem(user_text: str, reply: str, acted: bool) -> str | None:
    """Things a closing reply must not do, as an instruction to the LLM. `acted`: the cart changed in this turn."""
    if CLAIMS_ACTION_RE.search(reply) and not acted:
        return ("You wrote that you added or previewed something, but no tool did that in this turn. Call add_to_cart and preview_order now, "
                "or reply without claiming it.")
    if HINDI_SCRIPT_RE.search(reply) and not HINDI_SCRIPT_RE.search(user_text):
        return "The user didn't write in Hindi script. Say the same in the language and script of their message."
    return None


def should_act(text: str, parsed: ParsedIntent, hits: list[dict]) -> bool:
    """True when a question would only slow the user down: the request says enough, and a safe match was found.

    `hits` are this turn's safe search results. The preview is itself a question ("reply yes, or tell me what to
    change"), so "shall I add it?" first is one round trip too many. Asking stays right when the request is empty
    ("something nice"), when what they named isn't available or isn't safe for them, or when they're browsing.
    """
    if not hits or parsed.is_followup or (_BROWSE_RE.search(text) and not _ORDER_RE.search(text)):
        return False
    if parsed.food_words:
        return any(_covers(parsed.food_words, h) for h in hits)
    return bool(parsed.constraints or parsed.hints)
