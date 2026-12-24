"""Deterministic, code-level decisions that must not depend on the LLM.

- Is this message an explicit "yes" to a pending preview? (only then do we place)
- Is it a "no"?
- Did the user ask to cancel an order in *this* message? (only then may cancel_order run)
- Is a question to the user justified, or is there enough to act on?
"""
import re

from app.services.intent import ParsedIntent

# A yes places an order, so the whole message has to be a yes. Looking for a "but" isn't enough: "yes, option 2", "ok 2 of them"
# and "haan lekin do kar do" all start with a yes and mean something else. Every word must be covered by one of these lists.
_ORDER_IT = [      # a yes that can only be about the order
    r"place(?: it| this| that| the order| my order| order)?", r"order (?:it|this|that|now)", r"order place(?: karo| kar ?do)?", r"book(?: it| this| that)?", r"confirm(?:ed)?(?: it)?",
    r"order kar(?:o|do| ?do| ?de| ?dena| ?dijiye)", r"bhej(?:o|do| ?do| ?de| ?dijiye)", r"man?gwa(?:o|do| ?do| ?de| ?dijiye)", r"laga ?do",
]
_YES = [
    r"y+e+s+", r"y", r"ye+a+h?", r"yep", r"yup", r"ya+", r"sure", r"o+k+", r"okay+", r"k", r"alright", r"all right", r"go ahead", r"go for it", r"do it",
    r"do that", r"please do", r"proceed", r"(?:sounds|looks|all) good", r"perfect", r"absolutely", r"definitely", r"of course", r"correct", r"done",
    r"h+a+n*", r"ji", r"th?(?:ee?|i+)k(?: hai)?", r"kar(?:o|do| ?do| ?de| ?dena| ?dijiye)", r"chalega", r"bilkul", r"pakka", r"sahi(?: hai)?", r"zaroor",
]
_NO = [
    r"no+", r"nope", r"na+h+", r"do ?nt", r"do not", r"stop", r"wait", r"hold on", r"not (?:now|yet|today)", r"later", r"nahi+n?", r"mat", r"ruko?", r"baad mein",
    r"rehne ?do", r"chh?od(?:o| ?do)", r"cancel(?: it| this| that| the order| order)?", r"never ?mind", r"forget it", r"leave it",
]
_AROUND = [        # says nothing by itself
    r"please", r"pls", r"plz", r"bhai", r"yaar", r"bro", r"sir", r"thanks", r"thank you", r"thank u", r"a lot", r"genie", r"the", r"and", r"then", r"now", r"abhi", r"jaldi", r"quickly",
    r"(?:it|this|that)(?: is)?", r"its", r"thats", r"na", r"fine", r"good", r"great", r"nice", r"cool", r"lovely", r"awesome", r"amazing", r"super", r"yummy", r"looks", r"sounds", r"works", r"again", r"phir se", r"so", r"bas", r"for me",
    r"i", r"im", r"am", r"want(?: to| it| this| that)?", r"spend that", r"lets", r"go", r"with", r"order", r"my order", r"karna hai", r"chahiye",
]
_HINDI_YES = r"(?:जी )?(?:हाँ|हां|हा)(?: जी)?|जी|ठीक है|बिल्कुल|पक्का|ओके|(?:ऑर्डर )?(?:कर दो|करो|कर दीजिए|कर दें)"
_HINDI_NO = r"नहीं|नही|ना|मत करो|रुको|रहने दो|नहीं चाहिए"


def _only(*phrases: str) -> re.Pattern:
    return re.compile(r"(?:(?:" + "|".join(phrases) + r")(?: |$))+")


_ALL_YES, _ALL_NO = _only(*_ORDER_IT, *_YES, *_AROUND, _HINDI_YES), _only(*_ORDER_IT, *_YES, *_NO, *_AROUND, _HINDI_YES, _HINDI_NO)
_SOME_YES, _SOME_NO, _SOME_ORDER = (re.compile(r"(?:^| )(?:" + "|".join(p) + r")(?= |$)") for p in ([*_ORDER_IT, *_YES, _HINDI_YES], [*_NO, _HINDI_NO], _ORDER_IT))
_CANCEL_RE = re.compile(r"\bcancel\b|\bband kar\b|\brad kar\b|\bmat bhej\b|\bcall off\b", re.I)


def _norm(text: str) -> str:
    """Lower case, no punctuation or emoji. Digits and ₹ stay: "yes ₹300" is not just a yes."""
    text = re.sub(r"['’]", "", (text or "").lower())
    return " ".join(re.sub(r"[^\w\s₹%\u0900-\u0963]", " ", text).split())


def classify_reply(text: str) -> str:
    """'affirm' | 'deny' | 'other'. Only a message that is nothing but a yes is an 'affirm'."""
    t = _norm(text)
    if not t or len(t.split()) > 10 or "?" in text or re.search(r"\bha+ ha+\b", t):       # "is it done?", "ha ha"
        return "other"
    if _SOME_NO.search(t):
        return "deny" if _ALL_NO.fullmatch(t) else "other"
    return "affirm" if _SOME_YES.search(t) and _ALL_YES.fullmatch(t) else "other"


def means_the_order(text: str) -> bool:
    """"Place it" can only be about the order. A bare "yes" may answer whatever Genie said last."""
    return bool(_SOME_ORDER.search(_norm(text)))


_NTH = {"1": 1, "one": 1, "first": 1, "1st": 1, "pehla": 1, "pehli": 1, "2": 2, "two": 2, "second": 2, "2nd": 2, "doosra": 2, "dusra": 2, "doosri": 2, "dusri": 2,
        "3": 3, "three": 3, "third": 3, "3rd": 3, "teesra": 3, "teesri": 3}
_PICK = (r"(?:(?:" + "|".join(_YES) + r"|please|pls|the|i|ill|will|want|take|use|pick|choose|switch|to|go|with|lets|give|me|make|it) )*")
_AFTER_PICK = r"(?: (?:option|one|wala|wali|please|pls|chahiye|" + "|".join(_ORDER_IT) + r"|karo|kar ?do|lo|le lo))*"
_NTH_RE = re.compile(rf"{_PICK}(?:option(?: no| number)? (?P<a>{'|'.join(_NTH)})|(?P<b>first|second|third|1st|2nd|3rd|pehl[ai]|d(?:oo|u)sr[ai]|teesr[ai])){_AFTER_PICK}")
_KIND_RE = re.compile(rf"{_PICK}(?P<k>cheapest|sabse sast[ai]|quickest|fastest|sabse jaldi(?: wal[ai])?|best rated){_AFTER_PICK}")


def option_asked(text: str, options: list[dict]) -> int | None:
    """Which option of the open plan this message asks for, if that is all it says: "option 2", "yes, the second one", "cheapest please"."""
    t = _norm(text)
    if m := _NTH_RE.fullmatch(t):
        n = _NTH[m["a"] or m["b"]]
        return n if n <= len(options) else None
    if m := _KIND_RE.fullmatch(t):
        kind = {"c": "Cheapest", "q": "Quickest", "f": "Quickest", "b": "Best rated"}.get(m["k"][0]) or ("Cheapest" if "sast" in m["k"] else "Quickest")
        return next((o["option"] for label in (kind, f"{kind} within the hour") for o in options if o["label"] == label), None)
    return None


_TWO = (r"\b(?:both|dono|(?:two|2|second|do|doosr[aei]|dusr[aei]) (?:restaurants?|places?|kitchens?|hotels?|jagah)|extra(?= (?:fee|fare|charge|cost|money|paisa|₹?\d+)|$))")
_ONE_PLACE_RE = re.compile(
    r"\b(?:only|just|single|same|one|1|sirf|ek|ek hi)\s+(?:\w+\s+)?(?:restaurant|place|kitchen|hotel|jagah)\b"
    rf"|\b(?:no|not|dont|do not|without|avoid|bina|nahi+n?|mat)\b.*{_TWO}|{_TWO}.*\b(?:nahi+n?|mat)\b"
    r"|(?:एक ही|(?:सिर्फ़|सिर्फ|केवल) एक) (?:रेस्टोरेंट|जगह)|(?:दोनों|दूसर[ाेी]).*(?:नहीं|मत)")
_BOTH_RE = re.compile(rf"(?:(?:{'|'.join([*_YES, *_AROUND])}|keep|rakho|from|se|restaurants?|both|dono|दोनों|रखो|से) ?)*")
_ONLY_FILLER = set("only just sirf from se the one order keep take with go ok okay yes haan please pls i want ill have then it and no nahi first second "
                   "pehla doosra wala restaurant karo kar do rakho mangwao chahiye theek hai सिर्फ़ सिर्फ से रखो केवल".split())


def both_is_yes(text: str) -> str:
    """"Shall I order from both?" is answered with "yes, both", "from both" or "dono se": there, "both" is the yes."""
    return re.sub(r"\b(?:from |with )?(?:both|dono)\b(?: (?:of them|restaurants?|places?))?(?: se\b)?(?: (?:is|are) (?:fine|ok|okay|good))?"
                  r"|दोनों(?: रेस्टोरेंट)?(?: से)?", "yes", text, flags=re.I)


def one_restaurant_only(text: str) -> bool:
    """"Only one restaurant please", "no second restaurant", "I don't want to pay extra": said about an order from two."""
    return bool(_ONE_PLACE_RE.search(_norm(text)))


def restaurant_chosen(text: str, names: list[str], asked: bool) -> str | None:
    """Which of the two restaurants this message settles for, if that is all it says. "both" for both.
    `asked`: Genie has just listed them, so "the second one" is a restaurant and not an option of the plan."""
    t = _norm(text)
    if re.search(r"\b(?:both|dono)\b|दोनों", t) and _BOTH_RE.fullmatch(t + " "):
        return "both"
    here = [n for n in names if re.search(rf"\b{re.escape(_norm(n))}\b", t)]
    if len(here) == 1:
        return here[0] if set(t.replace(_norm(here[0]), " ").split()) <= _ONLY_FILLER else None
    m = _NTH_RE.fullmatch(t) if asked else None
    return names[_NTH[m["b"]] - 1] if m and m["b"] and _NTH[m["b"]] <= len(names) else None


# A small backup model sometimes thinks aloud in its reply: "Let's check `plan_order` again... Let's explain this to the user politely."
# Tool names and "the user" are never said to the user, so they give such sentences away.
_THINKING_RE = re.compile(r"\b[a-z]+(?:_[a-z]+)+\b|\bthe user\b", re.I)
_SENTENCE_RE = re.compile(r"\n+|(?<=[.!?।])[\"'”’)*]*\s*(?=[^\s\w.,;:!?]|[A-Z\u0900-\u097F\s]|$)")


def spoken(reply: str) -> str:
    """The part of a model's reply that is meant for the user."""
    reply = re.sub(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|$)", "", reply or "", flags=re.S | re.I)
    if not _THINKING_RE.search(reply):
        return reply.strip()
    parts, start = [], 0
    for m in _SENTENCE_RE.finditer(reply):
        if m.end() > start:
            parts.append((start, m.end()))
            start = m.end()
    parts.append((start, len(reply)))
    last = max(i for i, (a, b) in enumerate(parts) if _THINKING_RE.search(reply[a:b]))
    answer = reply[parts[last][1]:].strip()          # the thoughts come first, then the answer
    return answer if len(answer) >= 40 else "".join(reply[a:b] for a, b in parts if not _THINKING_RE.search(reply[a:b])).strip()


def asks_to_cancel(text: str) -> bool:
    return bool(_CANCEL_RE.search(text or ""))


_BROWSE_RE = re.compile(r"\?|\b(?:show|find|search|look(?:ing)? for|browse|recommend|list|menu|options|what|which|suggest|ideas?|tell me|compare|"
                        r"kya|dikhao|dikha|batao|bata|dhoo?ndh?\w*|konsa|kaunsa)\b", re.I)
_ORDER_RE = re.compile(r"\b(?:order|get me|bring|buy|i want|i need|i'd like|give me|mangwa\w*|manga\w*|bhej\w*|chahiye)\b", re.I)


def _covers(words: list[str], hit: dict) -> bool:
    """Does this search hit match every dish, cuisine or restaurant word the user used?"""
    name = f"{hit['dish']} {hit['cuisine']} {hit['restaurant']}".lower()
    return all((w[:-1] if w.endswith("s") and len(w) > 4 else w) in name for w in words)


CLAIMS_ACTION_RE = re.compile(r"\b(?:order preview|preview of your order|i(?:['’]ve| have) (?:gone ahead|added|put|placed|ordered|prepared|set up))\b", re.I)
HINDI_SCRIPT_RE = re.compile(r"[\u0900-\u097F]")
# Orders are placed by code, and code says so. From the LLM, "your order is confirmed" is about an earlier order, or it isn't true.
_ORDERED_RE = re.compile(
    r"\border\b[^.!?\n]{0,40}\b(?:is|has been|was|been|now|successfully|just)\b[^.!?\n]{0,20}\b(?:placed|confirmed|booked|accepted|on (?:its|the) way|out for delivery)\b"
    r"|\b(?:i|we)(?:['’]ve| have)? (?:just |now |successfully |already |gone ahead and )*(?:placed|ordered|booked|confirmed)\b|\border (?:placed|confirmed|booked)\b"
    r"|\border (?:place |confirm |book )?(?:ho (?:gaya|gayi|chuka)|kar di?ya|lag gaya)\b|ऑर्डर[^।!?\n]{0,20}(?:हो गया|हो चुका|कर दिया)", re.I)
_NOT_ORDERED_RE = re.compile(r"n['’]t\b|\b(?:not|no|nothing|never|once|when|after|until|till|before|if|will|would|can|could|should|shall|to (?:get|have|be)|yet|nahi+n?|jab|agar|baad)\b|नहीं|जब|बाद", re.I)
_ONLY_IF_RE = re.compile(r"\b(?:once|when|after|until|if|unless|as soon as|jab|agar|baad)\b|जब|बाद", re.I)


def claims_order(reply: str) -> bool:
    """Does it say that an order has been placed? "Once your order is placed" doesn't."""
    return any((m := _ORDERED_RE.search(s)) and not _NOT_ORDERED_RE.search(s[:m.end()]) and not _ONLY_IF_RE.search(s[m.end():])
               for s in re.split(r"(?<=[.!?।])\s+|\n+", reply or ""))


def reply_problem(user_text: str, reply: str, acted: bool, ordered: bool = False) -> str | None:
    """Things a closing reply must not do, as an instruction to the LLM. `acted`: the cart changed in this turn. `ordered`: there is an order to talk about."""
    if claims_order(reply) and not ordered:
        return ("You wrote that an order is placed, but nothing has been ordered. The app places an order only after the user says yes to a preview. "
                "Reply without claiming it, or call preview_order if the cart is ready.")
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
