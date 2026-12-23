"""Who wants what, read from the user's own words: "nonveg for everyone except me", "mujhe veg, baaki sabko non veg".

23 Dec, live: "nonveg for evryone excep tme" had to be sent twice. The LLM kept the old dishes, or noted that the others *may* eat
meat and got four vegetarian dishes for them. So code reads such messages itself, slips of the keyboard included, and says whether
it understood every word. If it did, Genie acts on it at once. If not, the message is the LLM's, and nothing here is acted on."""
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

NONVEG, VEG = "non veg", "veg"

_CODES = {
    "A": "everyone everybody all sab sabko sabke sabka sabhi सब सबको सबके",
    "R": "others other rest remaining baaki baki them they their theirs else unko unke unhe unka बाकी बाक़ी उनको उनके",
    "M": "me my mine myself i im mujhe mujhko meko mere mera meri main mai मुझे मेरे मेरा मैं",
    "X": "except excluding besides expect",                                # "everyone expect me"
    "Y": "alawa siwa siwaye chhodkar chodkar chhodke chodke अलावा छोड़कर",     # said after the person: "mere alawa sab"
    "B": "but lekin magar",
    "F": "for to",
    "C": "and aur plus also bhi और",
    "n": "no not dont doesnt didnt nope nahi nahin na mat without never नहीं मत",
    "o": """is are am be eats eat eating wants want wanted needs need will would should can could like likes prefer prefers have has having take takes get gets
            give gives make makes order orders change switch put add include do please pls plz so then ok okay yes yeah hey genie bhai yaar the a an some something
            anything any dish dishes food foods item items stuff one ones only just it its this that these of with in from on instead rather actually too now again
            who those people persons friends guys you we us our said told asked mean meant oh wait hmm sorry thanks thank kindly if possible each every ke ki ka ko se liye khata khate khati khayega khayenge khana hai hain hoon chahiye chahie de dena
            dedo karo kar kardo mangwa mangwao mangwado wala wali wale hi toh kuch bas sirf thing things person meals meal lunch dinner tonight today same
            के को लिए है हैं चाहिए खाते खाता सिर्फ""",
}
_CODE = {word: code for code, words in _CODES.items() for word in words.split()}
_SLIPS = [w for w, code in _CODE.items() if code in "ARXY" and len(w) >= 5 and w not in ("other", "their")] + ["nonveg"]      # worth repairing
_SPEAKER = ("i", "main", "mai", "mujhe", "mujhko")        # "I want non veg for the others": said by me, not for me
_NUMBERS = {"two": 2, "three": 3, "four": 4, "five": 5, "do": 2, "teen": 3}
_TOKEN_RE = re.compile(r"[a-z\u0900-\u097f]+(?:['’][a-z]+)?|\d+|[?]|[.;!\n…]+|[,&:]+|₹")
_GROUP_RE = re.compile(
    r"(?P<a>[AR]o*[XB]F?o*(?P<a_who>[MN](?:C*[MN])*))"                      # everyone except me and raj
    r"|(?P<b>XF?o*(?P<b_who>[MN](?:C*[MN])*)(?P<b_all>[oCSF]*[AR])?)"       # except for me, everybody
    r"|(?P<c>(?P<c_who>[MN](?:C*[MN])*)o*Yo*[AR]?)"                         # mere alawa sab
    r"|(?P<d>[AR](?:o*[AR])*)"                                              # everybody; all the others; the rest of them
    r"|(?P<e>[MN](?:C*[MN])*)")                                             # me, raj and ram


@dataclass
class _Token:
    word: str
    at: int                 # where in the text
    code: str = "?"
    count: int = 1
    more: bool = False      # a food word: the next one belongs to the same dish


@dataclass
class Wishes:
    wants: list[dict] = field(default_factory=list)       # {"dish", "quantity", "at", "for_person"?, "wide"?: said about everybody, not by name}
    complete: bool = False                                # every word was understood, and everybody named gets something


def _one_slip(a: str, b: str) -> bool:
    """One letter missing, extra, wrong, or swapped with its neighbour. The first letter has to be right: "mother" isn't "other"."""
    if a[0] != b[0] or abs(len(a) - len(b)) > 1:
        return False
    i = next((n for n, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), min(len(a), len(b)))
    return a[i + 1:] == b[i + 1:] or a[i:] == b[i + 1:] or a[i + 1:] == b[i:] or (a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:])


def _repair(tokens: list[_Token], known: dict[str, str]) -> list[_Token]:
    """"evryone" -> everyone, "excep tme" and "exceptme" -> except me, "ever yone" -> everyone. Anything less obvious stays unknown."""
    def halves(joined: str, sure: bool = False) -> list[str]:       # not any two words: "forget" isn't "for get"
        return next(([a, b] for k in range(len(joined) - 2, 1, -1) if (a := joined[:k]) in known and (b := joined[k:]) in known
                     and (sure or {known[a], known[b]} & set("ARMXYNT"))), [])
    out, i = [], 0
    while i < len(tokens):
        t, after = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else None
        i += 1
        if not t.word[0].isalpha():
            out.append(t)
            continue
        if after and after.word[0].isalpha() and not (t.word in known and after.word in known):
            joined = t.word + after.word
            if pair := [joined] if known.get(joined, "o") not in "oFCn" else halves(joined, sure=t.word not in known and after.word not in known):
                out += [_Token(w, at) for w, at in zip(pair, (t.at, after.at), strict=False)]
                i += 1
                continue
        if t.word in known:
            out.append(t)
        elif pair := halves(t.word):
            out += [_Token(w, t.at) for w in pair]
        else:
            close = {w for w in _SLIPS if _one_slip(t.word, w)}
            out.append(_Token(close.pop() if len(close) == 1 else t.word, t.at))
    return out


def _tokens(text: str, names: dict[str, str], menu: str) -> list[_Token]:
    def is_food(w: str) -> bool:
        stem = w[:-1] if w.endswith("s") and len(w) > 4 else w
        return len(w) > 2 and w not in _CODE and w not in names and w not in ("veg", "nonveg") and bool(re.search(rf"\b{re.escape(stem)}s?\b", menu))
    words: list[_Token] = []
    for m in _TOKEN_RE.finditer((text or "").lower()):
        w = re.sub(r"['’]s$", "", m[0]).replace("'", "").replace("’", "")
        w = "nonveg" if w in ("meat", "नॉनवेज") else "veg" if w == "वेज" else "non" if w == "नॉन" else re.sub(r"^(non)?(veg)(?:etarians?|gies?)?$", r"\1\2", w)
        before = words[-1].word if words else ""
        if (before, w) == ("non", "veg"):
            words[-1].word = "nonveg"
        elif (before, w) in (("other", "than"), ("apart", "from"), ("aside", "from")):
            words[-1].word = "except"
        else:
            words.append(_Token(w, m.start()))
    known = {**_CODE, **dict.fromkeys(names, "N"), "nonveg": "T", "veg": "T", **{t.word: "T" for t in words if is_food(t.word)}}
    out: list[_Token] = []
    count = 1
    words = _repair(words, known)
    for t, after in zip(words, [t.word for t in words[1:]] + [""], strict=True):
        kind, food = t.word in ("nonveg", "veg"), is_food(t.word)
        number = int(t.word) if t.word.isdigit() else _NUMBERS.get(t.word, 0)
        if food and out and out[-1].more:                              # hakka noodles; veg biryani; non veg biryani
            out[-1].word += f" {t.word}"
        elif kind or food:
            out.append(_Token(NONVEG if t.word == "nonveg" else t.word, t.at, "T", count, more=food or is_food(after)))
        elif 0 < number <= 20 and (is_food(after) or after in ("nonveg", "veg")):
            count = number
            continue
        else:
            sign = "C" if t.word[0] in ",&:" else "S" if t.word[0] in ".;!\n…" else "?"
            out.append(_Token(t.word, t.at, known.get(t.word, "?") if t.word[0].isalpha() else sign))
        count = 1
    return out


def read(text: str, people: list[str], menu: str) -> Wishes:
    """`people`: the names on the order, "You" for the user. `menu`: the words that name food here. The user comes back as "me"."""
    names = {p.split()[0].lower(): p for p in people if p != "You"}
    others = [p for p in people if p != "You"]
    tokens = _tokens(text, names, menu)
    if len(tokens) > 1 and tokens[0].code == "n" and tokens[1].code in "SCXA":       # "No... except for me, everybody eats non veg"
        tokens = tokens[1:]
    codes = "".join(t.code for t in tokens)
    if "T" not in codes:
        return Wishes()
    clear = "?" not in codes and tokens[0].word not in ("is", "are")          # "is raj non veg"
    clear &= not any(t.code == "T" and t.word in ("egg", "eggs", "anda") for t in tokens)          # "raj eats eggs" is a diet, not an order
    given: list[list] = []                     # [people, said about everybody?, dish]
    waiting: list[_Token] = []                 # dishes nobody is named for yet
    group: tuple[list[str], bool] | None = None      # people without a dish yet
    last: tuple[list[str], bool] | None = None
    i, dish_first, speaker = 0, False, False
    while i < len(codes):
        negated = bool(re.search(r"n[Fo]*$", codes[:i]))
        if m := _GROUP_RE.match(codes, i):
            kind = next(k for k in "abcde" if m[k] is not None)
            named = ["me" if t.code == "M" else names[t.word] for t in tokens[slice(*m.span("e" if kind == "e" else f"{kind}_who" if kind != "d" else "d"))] if t.code in "MN"]
            who = named if kind == "e" else [p for p in (others if "R" in m[0] else ["me", *others]) if p not in named]
            i = m.end()
            if last and last[1] and (negated or kind == "b" and not m["b_all"] and not waiting):      # "everyone wants chicken, but not me"
                out_of_it = named or who
                for g in given:
                    g[0] = [p for p in g[0] if p not in out_of_it] if g[1] else g[0]
            elif negated:
                clear = False
            elif waiting:
                given += [[who, kind != "e", t] for t in waiting]
                waiting, last, dish_first = [], (who, kind != "e"), True
            else:
                clear &= group is None or speaker
                group, speaker = (who, kind != "e"), m[0] == "M" and tokens[i - 1].word in _SPEAKER
            continue
        if codes[i] == "T":
            clear &= not negated                                         # "no chicken for raj" isn't a wish for chicken
            if group and speaker and (next_one := re.match(r"T(C+T)?o*F", codes[i:])):
                if next_one[1]:                                          # "I want biryani and naan for raj": is the biryani mine?
                    clear &= tokens[i].word in (NONVEG, VEG)
                else:
                    group = None
            if group:
                given.append([*group, tokens[i]])
                last, group, dish_first = group, None, False
            elif last and not dish_first and codes[:i].rstrip("C").endswith("T") and not re.match(r"To*F", codes[i:]):
                given.append([*last, tokens[i]])                         # "me butter chicken and aloo paratha"
            else:
                waiting.append(tokens[i])
        elif codes[i] in "XY":
            clear = False
        i += 1

    singled = {p for who, wide, _ in given if not wide for p in who}     # "veg for me, non veg for all": for all but me
    wants = {(p, t.word): {"dish": t.word, "quantity": t.count, "at": t.at, "for_person": p, "wide": wide}
             for who, wide, t in given for p in who if not (wide and p in singled)}
    loose = [{"dish": t.word, "quantity": t.count, "at": t.at} for t in waiting if t.word not in (NONVEG, VEG)]
    return Wishes([*wants.values(), *loose], complete=clear and group is None and not waiting)


def _parts(text: str, at: str) -> Iterator[tuple[int, str]]:
    start = 0
    for m in re.finditer(at, text):
        yield start, text[start:m.start()]
        start = m.end()
    yield start, text[start:]


def kinds(text: str, people: list[str], menu: str) -> dict[str, list[tuple[str, int, bool]]]:
    """{person: [("non veg" or "veg", where it was said, was it about everybody?), ...]}, the latest last. Only from messages, or sentences
    in them, that were understood completely: "raj hates non veg" says nothing here. Genie joins the messages of one request with " . "."""
    out: dict[str, list] = {}
    for start, message in _parts(text or "", r" \. "):
        whole = read(message, people, menu)
        for offset, r in [(start, whole)] if whole.complete else [(start + a, read(s, people, menu)) for a, s in _parts(message, r"[.;!\n]+")]:
            for w in r.wants if r.complete else []:
                if w["dish"] in (NONVEG, VEG):
                    out.setdefault(w["for_person"], []).append((w["dish"], offset + w["at"], w["wide"]))
    return out
