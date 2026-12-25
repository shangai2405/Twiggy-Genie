"""Reads the limits out of the user's own words. Pure functions, no database, no LLM.

    parse("spicy, under 300, 30 minute mein, no peanuts")
      -> max_total=300 ("under 300"), max_eta=30 ("30 minute mein"),
         avoid_allergen=peanut ("no peanuts"), min_spice=4 ("spicy")

Why a parser when an LLM already reads the message? Because it fails differently.
An LLM can forget a limit, round it up, or be talked out of it by text it reads
along the way. This code can't. It misses unusual phrasings instead, and a miss
only means the older checks apply as before.

So it is built for precision, not recall: a wrong limit would refuse a good order.
An amount counts as a limit only next to a limit word ("under", "max", "ke andar",
"tak"), a time only with a unit, and an ingredient only next to a negation or an
allergy word. Understands English, Hinglish and the common Devanagari forms, and the
usual ways to mix Tamil into English ("300 kulla", "peanut vendam", "30 minutes la").
"""
import re
from dataclasses import asdict, dataclass, field

HARD_KINDS = ("max_total", "max_item_price", "max_eta", "avoid_allergen", "diet", "avoid_name")
SOFT_KINDS = ("min_spice", "max_spice", "quantity")
MIN_PLAUSIBLE_PRICE = 50   # "under 45" with no currency or unit could be anything, so it is ignored
MAX_TEXT = 1000


@dataclass(frozen=True)
class Constraint:
    kind: str                 # one of HARD_KINDS + SOFT_KINDS
    value: int | str
    span: str                 # the user's exact words
    strength: str = "hard"    # hard: can refuse a preview; soft: only warns
    source: str = "user_words"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class ParsedIntent:
    constraints: list[Constraint] = field(default_factory=list)
    releases: list[str] = field(default_factory=list)          # "max_total", "avoid_allergen:egg": limits the user lifted
    loosen: list[Constraint] = field(default_factory=list)     # "500 is fine too": raises a limit already in force
    unchecked: list[str] = field(default_factory=list)         # "no onion": said, but the menu data can't verify it
    wants_meat: bool = False                                   # names a meat dish, so a "veg" remark isn't about everyone
    food_words: list[str] = field(default_factory=list)        # what is left: dish, restaurant and cuisine words
    hints: list[str] = field(default_factory=list)             # "light", "quick": not a limit, but enough to pick by
    is_followup: bool = False                                  # an edit or an answer: there is nothing here to search for by itself
    starts_anew: bool = False                                  # orders a food or a meal, so the last request's budget and time are over

    def get(self, kind: str) -> list[Constraint]:
        return [c for c in self.constraints if c.kind == kind]


# ------------------------------------------------------------------ vocabulary
_CANON = {
    # currency and units
    **dict.fromkeys(["₹", "rs", "inr", "rupee", "rupees", "rupaye", "rupay", "rupaiya", "rupiya", "rupya", "bucks",
                     "रुपये", "रुपए", "रुपया", "रु"], "rs"),
    **dict.fromkeys(["min", "mins", "minute", "minutes", "minat", "minit", "mnt", "मिनट"], "min"),
    **dict.fromkeys(["hr", "hrs", "hour", "hours", "ghanta", "ghante", "ghanton", "घंटा", "घंटे", "घण्टे"], "hr"),
    **dict.fromkeys(["half", "aadha", "aadhe", "adha", "adhe", "aadhi", "आधा", "आधे"], "half"),
    # negation
    **dict.fromkeys(["nahi", "nahin", "nhi", "nahee", "नहीं", "नही"], "nahi"),
    **dict.fromkeys(["mat", "मत"], "mat"), **dict.fromkeys(["na", "ना", "न"], "na"),
    **dict.fromkeys(["bina", "bagair", "बिना", "बगैर"], "bina"),
    **dict.fromkeys(["don't", "dont", "doesn't", "doesnt", "didn't", "do'nt"], "dont"),
    **dict.fromkeys(["can't", "cant", "cannot", "couldn't"], "cant"),
    **dict.fromkeys(["isn't", "isnt", "aren't", "won't", "wont", "shouldn't", "wouldn't", "wouldnt", "mustn't", "not"], "not"),
    # Hindi comparison words
    **dict.fromkeys(["andar", "ander", "अंदर", "अन्दर"], "andar"), **dict.fromkeys(["ke", "के"], "ke"),
    **dict.fromkeys(["se", "से"], "se"), **dict.fromkeys(["kam", "कम"], "kam"), **dict.fromkeys(["tak", "तक"], "tak"),
    **dict.fromkeys(["zyada", "jyada", "zada", "jada", "ज्यादा", "ज़्यादा"], "zyada"),
    **dict.fromkeys(["upar", "uper", "ऊपर"], "upar"), **dict.fromkeys(["neeche", "niche", "नीचे"], "neeche"),
    **dict.fromkeys(["mein", "में"], "mein"), **dict.fromkeys(["sirf", "सिर्फ"], "sirf"),
    # people and preferences
    **dict.fromkeys(["i'm", "im", "i’m"], "iam"), **dict.fromkeys(["we're", "we’re"], "weare"), **dict.fromkeys(["i've", "we've"], "ive"),
    **dict.fromkeys(["allergic", "allergy", "allergies", "alergic", "alergy", "anaphylactic", "anaphylaxis", "एलर्जी"], "allergic"),
    **dict.fromkeys(["intolerant", "intolerance", "sensitive", "sensitivity", "intolerent", "intollerant", "intolerence"], "intolerant"),
    **dict.fromkeys(["vegetarian", "vegetarians", "vegitarian", "vegeterian", "vegatarian", "veggitarian", "shakahari", "शाकाहारी", "satvik", "saatvik"], "vegetarian"), "वेज": "veg",
    **dict.fromkeys(["eggetarian", "eggitarian", "eggtarian"], "eggetarian"), "जैन": "jain",
    **dict.fromkeys(["spicy", "teekha", "tikha", "teekhi", "tikhi", "mirchi", "mirch", "तीखा"], "spicy"),
    **dict.fromkeys(["ok", "okay", "fine", "chalega", "chalegi", "theek", "thik", "allowed"], "ok"),
    **dict.fromkeys(["aur", "और", "&", "+", "plus"], "and"), **dict.fromkeys(["ya", "nor", "/"], "or"),
    "maximum": "max", "upto": "up to", "<": "under", "≤": "under",
    # common typos
    **dict.fromkeys(["undr", "udner", "unnder"], "under"),
    **dict.fromkeys(["budjet", "buget", "bugdet"], "budget"), **dict.fromkeys(["glutten", "gluton"], "gluten"), "diary": "dairy",
    **dict.fromkeys(["penut", "penuts", "peanutes"], "peanut"), **dict.fromkeys(["panner", "paner", "panneer"], "paneer"),
    **dict.fromkeys(["shelfish", "shellfsh", "shelfsh", "shell-fish"], "shellfish"), **dict.fromkeys(["cashewnut", "cashewnuts"], "cashew"),
    # Tamil in English letters. It puts these words after the amount or the food, like Hindi: "300 ku kulla" is "300 ke andar".
    **dict.fromkeys(["kulla", "kullae", "kulle", "kkulla", "ulla", "ullae", "ulle"], "andar"), **dict.fromkeys(["ku", "kku"], "ke"), "mela": "upar",
    **dict.fromkeys(["rubai", "rubaai", "roobai", "rooba", "roova", "rubaikku", "rubaiku", "roobaikku", "roobaiku"], "rs"), "oru": "a", "arai": "half",
    **dict.fromkeys(["vendam", "vendaam", "venda", "illama", "illaama", "illamal", "illaamal", "illa", "illai", "koodadhu", "koodathu", "kudadhu", "kudathu",
                     "maaten", "maatten", "matten"], "nahi"),
    **dict.fromkeys(["kammi", "kammiya"], "kam"), "saivam": "vegetarian", **dict.fromkeys(["kaaram", "kaarama"], "spicy"),
}
_ALLERGEN_WORDS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(["peanut", "peanuts", "groundnut", "groundnuts", "mungfali", "moongfali", "mungphali", "moongphali",
                     "mumfali", "singdana", "shengdana", "मूंगफली", "verkadalai", "verkkadalai", "nilakadalai", "nilakkadalai"], ("peanut",)),
    **dict.fromkeys(["almond", "almonds", "cashew", "cashews", "walnut", "walnuts", "pistachio", "pistachios", "hazelnut",
                     "hazelnuts", "kaju", "badam", "akhrot", "pista", "काजू", "बादाम", "mundhiri", "munthiri"], ("tree_nut",)),
    **dict.fromkeys(["nut", "nuts"], ("peanut", "tree_nut")),
    **dict.fromkeys(["dairy", "milk", "lactose", "doodh", "dudh", "दूध", "paal"], ("dairy",)),
    **dict.fromkeys(["gluten", "wheat", "maida", "gehu", "gehun", "मैदा", "गेहूं", "godhumai", "gothumai"], ("gluten",)),
    **dict.fromkeys(["soy", "soya", "soybean", "soybeans", "सोया"], ("soy",)),
    **dict.fromkeys(["egg", "eggs", "anda", "ande", "andaa", "anday", "अंडा", "अंडे", "अण्डा", "muttai"], ("egg",)),
    **dict.fromkeys(["shellfish", "prawn", "prawns", "shrimp", "shrimps", "crab", "crabs", "lobster", "lobsters", "seafood",
                     "jhinga", "jheenga", "झींगा", "eral", "iral"], ("shellfish",)),
}
_SPLIT_WORDS = {("sea", "food"): "seafood", ("shell", "fish"): "shellfish", ("pea", "nut"): "peanut", ("pea", "nuts"): "peanuts",
                ("ground", "nut"): "groundnut", ("ground", "nuts"): "groundnuts"}
# Allergens only when the user talks about an allergy. "No paneer" is about one ingredient, not all dairy.
_DAIRY_FOODS = {"paneer", "cheese", "butter", "makhan", "curd", "dahi", "cream", "malai", "ghee", "yogurt", "yoghurt"}
# Checkable because it shows up in dish names.
_NAME_WORDS = {"paneer": "paneer", "chicken": "chicken", "mutton": "mutton", "fish": "fish", "murga": "chicken", "kozhi": "chicken", "meen": "fish"}
# Things people ask to leave out that the menu data says nothing about. Reported, never silently dropped.
_UNCHECKABLE = {"onion", "onions", "pyaz", "pyaaz", "garlic", "lehsun", "lahsun", "mushroom", "mushrooms", "sugar", "msg",
                "ajinomoto", "coriander", "dhaniya", "ginger", "adrak", "coconut", "sesame", "til", "mustard", "corn", "potato",
                "potatoes", "aloo", "tomato", "tomatoes", "beef", "pork", "bacon", "mayo", "cheese", "butter", "curd", "dahi",
                "cream", "ghee", "प्याज", "लहसुन", "vengayam", "poondu"}
_NONVEG_WORDS = {"chicken", "mutton", "lamb", "fish", "prawn", "prawns", "shrimp", "crab", "keema", "murga", "machli", "meat", "seafood", "kozhi", "meen"}
_EGG_WORDS = {"egg", "eggs", "anda", "ande", "andaa", "anday", "अंडा", "अंडे", "muttai"}
_DISH_WORDS = {"biryani", "biryanis", "rice", "fried", "curry", "roll", "rolls", "noodles", "noodle", "dosa", "dosas", "thali",
               "masala", "chikki", "salad", "sandwich", "sandwiches", "soup", "khichdi", "paratha", "idli", "vada", "puri", "bhaji",
               "manchurian", "tikka", "bhature", "upma", "brownie", "rasmalai", "jamun", "custard", "dabeli", "chaat", "bowl",
               "makhani", "omelette", "bhurji", "cake", "shake", "butter", "chicken", "mutton", "paneer", "kebab"}
_GENERIC = set("""
a an the some something anything nothing kuch koi kuchh aisa accha acha achha achchha food foods khana khaana meal meals dinner
lunch breakfast snack snacks brunch supper order orders get got give bring send find me my mine us our for to of in on at and or
but with from please pls plz kindly i iam ive we weare you it its is are am be being was want wants wanted need needs like would
can could will should have has having had do does any all just only sirf bas also too very really quite so that this these those
there here now today tonight aaj abhi right away asap soon quick quickly fast faster jaldi jaldise bhej bhejo bhejna bhejdo mangwa
mangwao mangao mangwana manga lao le lo do dena dedo de chahiye chahie hona ho hai hain hoon hu hun main mai mujhe mujhko hum
humko log logon ka ki ke ko mera meri mere liye tak se mein par pe wala wali vala aa jaye jaaye ek batao bata dikhao option options
light lite healthy heavy nice good great best tasty yummy delicious cheap cheaper sasta budget limit rupees rs min hr half max
under below within less than more not no without dont cant avoid skip free allergic intolerant ok up veg jain spicy mild hot
warm cold fresh simple plain home style homestyle filling person people two one guest guests office party team friend friends
family delivered deliver delivery arrive arrives arriving reach reaches time hungry bhook bhookh lagi feeling feel mood craving
near nearby around place restaurant whatever suits fits profile hey hi hello genie thanks thank dish dishes item items thing
things kind type sort variety diet dietary safe strictly pure total bill price cost spend worth again and nahi mat na bina kam
zyada andar upar neeche vegetarian make made add remove change swap replace quantity double per each every open they recommend
recommended suggest suggestion brother sister wife husband son daughter kid kids mom dad mother father boss colleague guest
कुछ भी खाना चाहिए दो भेजो you your yours choose pick decide whichever whichever's either fits suit let let's go
chatpata crispy comfort surprise dono wahi eat eating ate khata khati khaana fried oily
enakku enaku venum vendum venuma iruku irukku iruka mattum podhum konjam romba nalla edhavadhu sollu sollunga kudunga kodunga anuppunga varanum vaanga kondu
enga namma dhaan um la ah saapida sapida poga
""".split())

_HINTS = {"light", "lite", "healthy", "heavy", "fried", "oily", "filling", "simple", "plain", "warm", "cheap", "cheaper", "sasta",
          "quick", "quickly", "fast", "jaldi", "homestyle", "chatpata", "crispy", "comfort"}

_SMALL = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
          "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
          "eighteen": 18, "nineteen": 19}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_SCALE = {"hundred": 100, "thousand": 1000}
_HINDI = {"ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "che": 6, "saat": 7, "aath": 8,
          "nau": 9, "das": 10, "dus": 10, "pandrah": 15, "bees": 20, "pachees": 25, "tees": 30, "chalis": 40, "chalees": 40,
          "pachas": 50, "pachaas": 50, "dedh": 1.5, "derh": 1.5, "dhai": 2.5, "dhaai": 2.5, "dhaayi": 2.5, "dhayi": 2.5, "adhai": 2.5,
          "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "दस": 10, "बीस": 20, "तीस": 30, "डेढ़": 1.5, "ढाई": 2.5}
_HINDI_SCALE = {"sau": 100, "सौ": 100, "hazaar": 1000, "hazar": 1000, "हजार": 1000, "हज़ार": 1000}
_HALF_MORE = {"saadhe", "sadhe", "saade", "sade", "साढ़े"}   # saadhe teen sau = 350
_BEFORE_BARE_SAU = {"", ",", "rs", "sirf", "bas", "max", "under", "below", "within", "budget", "ka", "ki", "ke", "hai"}
_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

_TA_MINUTES_RE = re.compile(r"nimi[sc]h?(?:am|a?th?u(?P<inside>k?k?ulla|la))")
_TA_HOURS_RE = re.compile(r"nera(?:m|th?u(?P<inside>k?k?ulla|la))")

_TOKEN_RE = re.compile(
    r"[0-9०-९]+(?:,[0-9०-९]{2,3})*(?:\.[0-9०-९]+)?(?:[kK](?![A-Za-z]))?"  # 300  2,000  1.5k  ३००
    r"|[\u0900-\u097F]+"                                                    # Devanagari words
    r"|[^\W\d_]+(?:['’][^\W\d_]+)?"                                         # words, don't
    r"|₹|[^\s\w]"
)


# ------------------------------------------------------------------ normalisation
@dataclass(frozen=True)
class _Tok:
    norm: str
    start: int
    end: int


class _Text:
    """Normalised tokens that still know where they came from, so spans quote the user exactly."""

    def __init__(self, raw: str):
        self.raw = raw[:MAX_TEXT]
        self.toks = _merge_ranges(_merge_numbers(_merge_split_words(_tokenise(self.raw))), self.raw)
        self.norm = " ".join(t.norm for t in self.toks)
        self._starts: list[int] = []
        pos = 0
        for t in self.toks:
            self._starts.append(pos)
            pos += len(t.norm) + 1

    def words(self) -> list[str]:
        return [t.norm for t in self.toks]

    def quote(self, first: int, last: int) -> str:
        while last > first and self.toks[last].norm == ",":
            last -= 1
        return self.raw[self.toks[first].start:self.toks[last].end]

    def tokens_of(self, start: int, end: int) -> tuple[int, int]:
        """Token index range covering a match on the normalised string."""
        idx = [i for i, s in enumerate(self._starts) if s < end and s + len(self.toks[i].norm) > start]
        return idx[0], idx[-1]

    def clause(self, first: int, last: int) -> str:
        """The words between the punctuation around a match."""
        w = self.words()
        a, b = first, last
        while a > 0 and w[a - 1] != ",":
            a -= 1
        while b + 1 < len(w) and w[b + 1] != ",":
            b += 1
        return " ".join(w[a:b + 1])


def _tokenise(raw: str) -> list[_Tok]:
    out: list[_Tok] = []
    for m in _TOKEN_RE.finditer(raw):
        t = m.group().lower().replace("’", "'")
        if t.endswith("'s"):                      # "my budget's 300"
            t = t[:-2]
        if t[0].isdigit():
            t = t.translate(_DEVANAGARI_DIGITS).replace(",", "")
            value = float(t[:-1]) * 1000 if t.endswith("k") else float(t)
            t = f"{value:g}" if value < 1e6 else str(int(value))
        elif t in _CANON and not (t == "/" and raw[m.end():m.end() + 1] == "-"):
            t = _CANON[t]
        elif not (t[0].isalpha() or "\u0900" <= t[0] <= "\u097F" or t == "%"):
            if t == "/" and raw[m.end():m.end() + 1] == "-":  # "Rs 150/-"
                continue
            spaced = raw[max(0, m.start() - 1):m.start()].isspace()
            is_break = t in ",;.!?()\n" or (t in "-–—" and spaced and not (out and out[-1].norm == "allergic"))      # "allergies - dairy"
            if not is_break or (t == "." and out and out[-1].norm == "rs"):  # "Rs. 450" is not two clauses
                continue
            t = ","
        before = out[-1].norm if out else ""
        if t == "la" and before in ("min", "hr", "rs"):            # Tamil "in". Elsewhere it may be the Hindi "la do" (bring)
            t = "mein"
        elif m2 := _TA_MINUTES_RE.fullmatch(t) or (before == "mani" and _TA_HOURS_RE.fullmatch(t)):     # "8 mani" by itself is 8 o'clock
            start = out.pop().start if before == "mani" else m.start()
            out.append(_Tok("hr" if before == "mani" else "min", start, m.end()))
            if not m2["inside"]:
                continue
            t = "andar"
        elif t in ("vegetarian", "jain", "eggetarian") and before == "naan" and (len(out) == 1 or out[-2].norm == ","):
            out[-1] = _Tok("iam", out[-1].start, out[-1].end)       # Tamil "I", not the bread
        if t.endswith("free") and t[:-4] in _ALLERGEN_WORDS:      # "glutenfree"
            out.append(_Tok(t[:-4], m.start(), m.end() - 4))
            t = "free"
        out.append(_Tok(t, m.start(), m.end()))
    return out


def _merge_split_words(toks: list[_Tok]) -> list[_Tok]:
    """'sea food' -> seafood"""
    out: list[_Tok] = []
    for t in toks:
        if out and (word := _SPLIT_WORDS.get((out[-1].norm, t.norm))):
            out[-1] = _Tok(word, out[-1].start, t.end)
        else:
            out.append(t)
    return out


def _merge_numbers(toks: list[_Tok]) -> list[_Tok]:
    """'three hundred' -> 300, 'three fifty' -> 350, 'teen sau' -> 300, 'dedh ghante' -> 1.5 hr."""
    out: list[_Tok] = []
    i = 0
    while i < len(toks):
        value, j = _english_number(toks, i)
        if j == i:
            value, j = _hindi_number(toks, i)
        if j == i:
            out.append(toks[i])
            i += 1
        else:
            out.append(_Tok(f"{value:g}", toks[i].start, toks[j - 1].end))
            i = j
    return out


def _merge_ranges(toks: list[_Tok], raw: str) -> list[_Tok]:
    """'300-400', '20 to 30' -> the upper end, which is the actual limit."""
    out: list[_Tok] = []
    i = 0
    while i < len(toks):
        a, j = toks[i], i + 1
        if a.norm.isdigit():
            while j < len(toks) and j - i <= 2 and toks[j].norm in ("to", "se", "rs", ","):
                j += 1
            if j < len(toks) and toks[j].norm.isdigit() and int(a.norm) < int(toks[j].norm) <= 10 * int(a.norm):
                gap = raw[a.end:toks[j].start].strip(" ₹").lower().replace("rs", "").strip(" .")
                if gap in ("-", "–", "—", "to", "se", "से"):
                    out.append(_Tok(toks[j].norm, a.start, toks[j].end))
                    i = j + 1
                    continue
        out.append(a)
        i += 1
    return out


def _english_number(toks: list[_Tok], i: int) -> tuple[float, int]:
    total, current, j, last = 0, 0, i, ""
    while j < len(toks):
        w = toks[j].norm
        if w in _SMALL and last in ("", "tens", "hundred", "thousand"):
            current += _SMALL[w]
            last = "small"
        elif w in _TENS and last in ("", "hundred", "thousand"):
            current += _TENS[w]
            last = "tens"
        elif w in _TENS and last == "small" and j == i + 1 and 1 <= current <= 9:  # "three fifty"
            current = current * 100 + _TENS[w]
            last = "tens"
        elif w == "hundred" and last in ("", "small", "tens"):
            current = max(1, current) * 100
            last = "hundred"
        elif w == "thousand" and (current or not last):
            total, current, last = total + max(1, current) * 1000, 0, "thousand"
        elif re.fullmatch(r"\d+", w) and j == i and j + 1 < len(toks) and toks[j + 1].norm in _SCALE:  # "3 hundred"
            current, last = int(w), "small"
        else:
            break
        j += 1
    return total + current, j


def _hindi_number(toks: list[_Tok], i: int) -> tuple[float, int]:
    """Only when a unit follows, because 'do', 'teen' and 'char' are also ordinary words."""
    w = toks[i].norm
    nxt = toks[i + 1].norm if i + 1 < len(toks) else ""
    if w in _HALF_MORE and nxt in _HINDI and i + 2 < len(toks) and toks[i + 2].norm in _HINDI_SCALE:
        return (_HINDI[nxt] + 0.5) * _HINDI_SCALE[toks[i + 2].norm], i + 3
    # A bare "sau" is 100 only if the word before it can't be a number we failed to recognise.
    if w in _HINDI_SCALE and (toks[i - 1].norm if i else "") in _BEFORE_BARE_SAU:
        return _HINDI_SCALE[w], i + 1
    if (w in _HINDI or re.fullmatch(r"\d+", w)) and nxt in _HINDI_SCALE:
        return (_HINDI[w] if w in _HINDI else int(w)) * _HINDI_SCALE[nxt], i + 2
    if w in _HINDI and nxt in ("min", "hr", "plate", "plates"):
        return _HINDI[w], i + 1
    return 0, i


# ------------------------------------------------------------------ money and time
_N = r"(?P<n>\d+(?:\.\d+)?)(?= |$)"
_AMOUNT = rf"(?:a )?(?:(?P<c1>rs) )?{_N}(?: (?P<c2>rs)(?= |$))?"
_NOT_MONEY = (r"(?! (?:min|hr|half|and a half|calories?|cal|kcal|kms?|gms?|g|grams?|kg|ml|stars?|people|persons?|log|guests|friends|"
              r"items?|dish|dishes|plates?|pieces?|pcs|portions?|servings?|orders?|things?|of us|days?|pm|am|baje|%|percent|rated|m|mtrs?|"
              r"met(?:er|re)s?|kilomet\w+|miles?|cals|carbs|protein|calory|reviews?|ratings?|likes|followers)(?: |$))")
_OVER = r"(?:over|above|beyond|past|more than|exceed|exceeding|cross|upar)"
_AT_MOST = (
    r"(?:(?<!not )(?:under|below|beneath|less than|lesser than|lower than|cheaper than|within|inside|max|max of|up to|till|at most|"
    r"capped at|cap of|cap it at|sub)"
    # "don't want to pay more than". Only these words may stand between, so "don't mind paying more than" isn't a limit.
    r"|(?:not|no|nothing|never|dont|cant)(?: (?:want|wish|plan|like|need|to|let|make|the|my|bill|total|price|it|be|go|going|pay|paying|spend|"
    r"spending|cost|costing|afford|willing|able|looking|feel|feeling|bother|with|show|suggest|me|any|dishes|options|ok|get|this|that|order|much|anything|a|single|rs|penny|paisa|charge|come)){0,6} "
    rf"{_OVER}|not (?:to )?exceed)"
)
_NO_COUPON = r"(?! (?:coupon|voucher|off|discount|cashback|gift|credits?|card|points)\b)"
_ALL_I_HAVE = r"(?:all|the most|about all)(?: (?:that|what))? (?:i|we|ive|iam|weare)\b"
_THE_BUDGET = r"(?:it|that|this|(?:(?:the|my|our) )?(?:budget|limit|cap|total|price|max|bill|spend))"
_MONEY_PATTERNS = [
    # an edit: "actually, make it ₹350", "raise the budget to 600", "no wait, 350 rupees", "350 instead", or just "₹350"
    rf"(?<!\S){_AMOUNT}{_NOT_MONEY} then(?= ,|$)", rf"\b(?:drop|push|bring|take) (?:the|my|our) (?:budget|limit|cap|max)(?: up| down)? to {_AMOUNT}{_NOT_MONEY}",
    rf"\b(?:make|set|change|raise|increase|lower|reduce|decrease|cut|bump) {_THE_BUDGET}(?: up| down)?(?: to| at)? {_AMOUNT}{_NOT_MONEY}(?! (?:one|wala|wali)\b)",
    rf"\b(?:wait|actually|sorry|i mean|rather)(?: ,)? {_AMOUNT}(?= ,|$)", rf"(?<!\S)(?<!the ){_AMOUNT}{_NOT_MONEY} instead\b",
    rf"^(?P<c1>rs) {_N}(?: please)?$", rf"^{_N} (?P<c2>rs)(?: please)?$", rf"(?<!\S)(?P<c1>rs) {_N} only\b", rf"(?<!\S){_N} (?P<c2>rs) only\b",
    rf"\b{_AT_MOST} {_AMOUNT}{_NOT_MONEY}",
    rf"\bkeep (?:it|this|that|the bill|the total|the price|total|bill) (?:to|at) {_AMOUNT}{_NOT_MONEY}",
    rf"\b(?:budget|limit|cap|total|max (?:total|budget|price|spend|amount))"
    rf"(?: (?:is|of|hai|ka|sirf|only|just|should|be|for|today|tonight|this|meal|lunch|dinner|,))* {_AMOUNT}{_NOT_MONEY}",
    rf"\bcap (?:it|this|that|the \w+) at {_AMOUNT}{_NOT_MONEY}", rf"\bsay {_AMOUNT}{_NOT_MONEY}",
    rf"(?<!\S){_AMOUNT} (?:hai|hain) (?:mere|hamare|apne) paas\b",
    rf"\b(?:stretch|extend|push|go)(?: it)?(?: up)? to {_AMOUNT}{_NOT_MONEY}",
    rf"\bbetween (?:rs )?\d+(?: rs)?(?: and)? {_AMOUNT}{_NOT_MONEY}",
    rf"\bbetween {_AMOUNT}{_NOT_MONEY}",
    rf"(?<!\S){_AMOUNT} ke (?:beech|bich)\b",
    rf"\bin (?:(?P<c1>rs) {_N}|(?P<x>\d+)(?= rs) (?P<c2>rs))(?= |$)",
    rf"(?<!\S){_N} (?P<c2>rs) (?:mein|me)\b", rf"(?<!\S)(?P<c1>rs) {_N} (?:mein|me)\b",
    rf"\b(?:only have|have only|only got|got only|i only have|just have|mere paas sirf|mere paas) {_AMOUNT}{_NOT_MONEY}",
    rf"\bsirf {_AMOUNT} (?:hai|hain|hi)\b",
    rf"(?<!\S){_AMOUNT}{_NOT_MONEY}(?: (?:to spend|as (?:the|a|my)|ka|ki|ke|ka hi))? "
    r"(?:max|tops|or less|or under|or below|or cheaper|at most|at max|andar|ke andar|ke under|ke neeche|(?:se|ke) kam|se neeche|tak|"
    r"budget|limit|cap|ka budget|ki limit|total|in total|in all|all in|overall)\b",
    rf"(?<!\S){_AMOUNT}{_NOT_MONEY} (?:se|ke) (?:zyada|upar)(?: (?!aur\b|and\b)\w+){{0,2}} (?:nahi|na|mat)\b",
    rf"(?<!\S){_AMOUNT} is (?:{_ALL_I_HAVE}|(?:my|our|the)(?: absolute| total| upper| max)? (?:limit|max|budget|cap|ceiling)\b)",
    rf"\b(?:wallet|purse|pocket|account|gpay|paytm|upi|jeb)(?: (?:has|have|only|just|mein|me|is|with|got|sirf|there))* {_AMOUNT}{_NOT_MONEY}",
    rf"\b(?:i|we|ive)(?: (?:only|just|have|got))+ (?P<c1>rs) {_N}{_NO_COUPON}", rf"\b(?:i|we|ive)(?: (?:only|just|have|got))+ {_N} (?P<c2>rs){_NO_COUPON}",
    rf"\b(?:can|could|willing to|happy to|ready to|able to|want to)(?: only| just)? (?:afford|spend|pay|manage)(?: (?:about|around|only|just|like))* {_AMOUNT}{_NOT_MONEY}",
    rf"(?<!the 1 )\bfor (?P<c1>rs) {_N}{_NO_COUPON}", rf"(?<!the 1 )\bfor {_N} (?P<c2>rs){_NO_COUPON}",   # not "the one for ₹249"
]
_MONEY_RE = [re.compile(p) for p in _MONEY_PATTERNS]
_EACH_AFTER_RE = re.compile(r"^(?: ,)? (?:rs )?(?:each|apiece|per (?:plate|dish|item|piece)|a plate|har ek)\b")
_EACH_BEFORE_RE = re.compile(r"\b(?:(?:each|every|per)(?: (?:dish|item|plate|piece|one))?(?: (?:is|be|should be))?|(?<!\d )(?:dishes|items|things|desserts|mains)) $")
_PER_PERSON_RE = re.compile(r"^(?: ,)? (?:rs )?(?:per (?:person|head|pax)|a (?:head|person))\b")
_PER_HEAD_RE = re.compile(r"(?<!\S)(?:rs )?(?P<n>\d+)(?: rs)?(?: max| tops)?(?: ,)? (?:(?P<head>per (?:person|head|pax)|a (?:head|person))|each|apiece|har ek)\b(?: max| tops)?"
                          r"|\b(?P<head2>per (?:person|head|pax)) (?:rs )?(?P<n2>\d+)(?= |$)")
_HEADCOUNT_RE = re.compile(r"\b(?:for|we ?are|(?:for )?us) (?P<n>\d+)(?! (?:rs|min|hr|x|plates?|portions?|servings?|pieces?|days?|items?|dish(?:es)?)\b| (?:\w+ ){0,2}(?:"
                           + "|".join(sorted(_DISH_WORDS)) + r")\b)(?= |$)|(?<!\S)(?P<m>\d+) (?:of us|people|persons|log|friends|guests|adults|pax)\b")
_STRETCH_RE = re.compile(r"\b(?:stretch|extend|can go|could go|push|if needed|at worst)\b")

_DUR = (r"(?:(?P<h>\d+(?:\.\d+)?) hr(?: (?:and )?(?P<hm>\d+) min)?|(?P<nh>\d+) and a half hr|(?P<half>half (?:an? )?hr)|"
        r"(?P<an>an? hr)|(?P<m>\d+(?:\.\d+)?) min)(?= |$)")
_ARRIVES = r"(?:here|arrives?|arriving|reach|reaches|come|comes|delivered|with me|at my door|served)"
_TIME_PATTERNS = [
    rf"\b(?:{_AT_MOST}|(?:not|no|never|dont|cant)(?: (?:want|to|take|wait|waiting|be|it|the|delivery|food|like|let|make|me|us|keep|any)){{0,5}} "
    rf"(?:longer than|{_OVER})) {_DUR}",
    # the subject has to be the food: "it needs to be here in 25 min", never "I reach home in 25 min"
    rf"\b(?:it|food|order|this|that|delivery|lunch|dinner|breakfast|meal|something|anything|everything)"
    rf"(?: (?!(?:i|we|iam|he|she|they|my|our)\b)[a-z]+){{0,5}} {_ARRIVES}(?: (?!(?:i|we)\b)[a-z]+){{0,2}} (?:in|before) {_DUR}",
    rf"\b(?:deliver(?:ed|y)?|arriv(?:e|es|ing)|here|(?:need|want|get|bring|send) (?:it|this|that|food))(?: (?!(?:i|we)\b)[a-z]+){{0,2}} by {_DUR}",
    rf"(?<!\S){_DUR} is (?:{_ALL_I_HAVE}|(?:my|the) (?:limit|max)\b)",
    rf"\b(?:i|we|ive)(?: (?:have|got))? (?:only|just)(?: (?:have|got))? {_DUR}",
    rf"(?<!\S){_DUR} delivery\b",
    rf"(?<!\S){_DUR} (?:max|tops|or less|or under|or sooner|or faster|at most|andar|ke andar|ke under|se kam|se pehle|tak)\b",
    rf"(?<!\S){_DUR} se (?:zyada|upar)(?: (?!aur\b|and\b)\w+){{0,2}} (?:nahi|na|mat)\b",
    rf"\breach (?:me|us) (?:in|within|before) {_DUR}",
]
_TIME_RE = [re.compile(p) for p in _TIME_PATTERNS]
# "in 30 minutes" is a delivery limit unless the sentence is about where the user will be.
_LOOSE_TIME_RE = [re.compile(rf"\bin {_DUR}"), re.compile(rf"(?<!\S){_DUR} (?:mein|me|main)\b")]
_SCHEDULE_RE = re.compile(r"\b(?:home|reach|reaching|meeting|flight|train|bus|class|call|leave|leaving|guests?|starts?|starting|"
                          r"back|landing|movie|match|office|free|opens?|opening|closes?|closing|ghar|pahunch\w*(?! ja)|nikal\w*|remind|raha|rahi)\b")
_PAST_RE = re.compile(r"\b(?:last time|yesterday|last week|took|paid|ate|was|tha|thi|the last|ordered)\b")

_NO_BUDGET_RE = re.compile(r"\b(?:no (?:budget |price )?limit|(?:budget|price|money|cost) (?:dont matter|no bar|is no (?:issue|problem|bar)|is not an? (?:issue|problem))|"
                           r"(?:ignore|forget) (?:the |my )?(?:budget|limit|price)|go over (?:the |my )?(?:budget|limit)|over budget is ok|kitna bhi)\b")
_NO_RUSH_RE = re.compile(r"\b(?:no (?:rush|hurry)|not in (?:a )?hurry|take your time|time (?:dont matter|is no issue)|jaldi nahi)\b")
_AMOUNT_OK_RE = re.compile(rf"(?<!\S){_AMOUNT}{_NOT_MONEY}(?: (?:is|also|bhi|too))* ok\b")
_TIME_OK_RE = re.compile(rf"(?<!\S){_DUR}(?: (?:is|also|bhi|too))* ok\b")
_CORRECTION_RE = re.compile(r"\b(?:actually|sorry|instead|i mean|make that|wait|rather)\b")


def _minutes(m: re.Match) -> int:
    g = m.groupdict()
    if g.get("half"):
        return 30
    if g.get("an"):
        return 60
    if g.get("nh"):
        return int(g["nh"]) * 60 + 30
    if g.get("h"):
        return round(float(g["h"]) * 60) + int(g.get("hm") or 0)
    return round(float(g["m"]))


def _money(text: _Text, used: set[int], out: ParsedIntent) -> list[Constraint]:
    totals: list[Constraint] = []
    items: list[Constraint] = []
    for rx in _MONEY_RE:
        for m in rx.finditer(text.norm):
            a, b = text.tokens_of(*m.span())
            if set(range(a, b + 1)) & used:
                continue
            g = m.groupdict()
            value = round(float(g.get("n") or g.get("x")))
            if value < (10 if g.get("c1") or g.get("c2") else MIN_PLAUSIBLE_PRICE) or _PAST_RE.search(text.clause(a, b)):
                continue
            used.update(range(a, b + 1))
            before, after = text.norm[:m.start()], text.norm[m.end():]
            if _PER_PERSON_RE.match(after):                    # we don't know who eats what, so say so instead of guessing
                out.unchecked.append(f"₹{value} per person")
            elif _EACH_AFTER_RE.match(after) or _EACH_BEFORE_RE.search(before):
                items.append(Constraint("max_item_price", value, text.quote(a, b)))
            else:
                totals.append(Constraint("max_total", value, text.quote(a, b)))
    if len({c.value for c in totals}) > 1:
        ordered = sorted(totals, key=lambda c: text.raw.find(c.span))
        if _STRETCH_RE.search(text.norm):                      # "budget 500 but can stretch to 600"
            totals = [max(totals, key=lambda c: c.value)]
        elif _CORRECTION_RE.search(text.norm):
            totals = ordered[-1:]                              # "under 300, actually under 400"
        else:                                                  # "paneer under 200 and a dessert under 100"
            totals = [Constraint("max_total", sum(c.value for c in ordered), " + ".join(c.span for c in ordered))]
    return totals[:1] + items[:1]


def _per_head(text: _Text, used: set[int], out: ParsedIntent) -> None:
    """"Lunch for 4, ₹200 each": whoever eats what, the whole order can't cost more than 4 × ₹200."""
    m = _PER_HEAD_RE.search(text.norm)
    if not m or int(m["n"] or m["n2"]) < MIN_PLAUSIBLE_PRICE or _PAST_RE.search(text.clause(*text.tokens_of(*m.span()))):
        return
    if re.search(r"\b(?:about|around|approx|approximately|roughly|nearly|karib|lagbhag)(?: rs)? $", text.norm[:m.start()]):      # a wish, not a limit
        return
    amount, heads = int(m["n"] or m["n2"]), _HEADCOUNT_RE.search(text.norm)
    count = int(heads["n"] or heads["m"]) if heads else 0
    if not (2 <= count <= 50) and not (m["head"] or m["head2"]):       # "2 rolls, ₹100 each" says nothing about people
        return
    a, b = text.tokens_of(*m.span())
    used.update(range(a, b + 1))
    if (said := f"₹{amount} per person") not in out.unchecked:         # who eats what is only known in a group order
        out.unchecked.append(said)
    if 2 <= count <= 50 and not out.get("max_total"):
        out.constraints.append(Constraint("max_total", count * amount, text.quote(a, b)))


def _time(text: _Text, used: set[int]) -> list[Constraint]:
    found: list[Constraint] = []
    for rx in _TIME_RE + _LOOSE_TIME_RE:
        for m in rx.finditer(text.norm):
            a, b = text.tokens_of(*m.span())
            clause = text.clause(a, b)
            if set(range(a, b + 1)) & used or _PAST_RE.search(clause):
                continue
            if rx in _LOOSE_TIME_RE and _SCHEDULE_RE.search(clause):
                continue
            used.update(range(a, b + 1))
            found.append(Constraint("max_eta", _minutes(m), text.quote(a, b)))
    if len(found) > 1:
        found = found[-1:] if _CORRECTION_RE.search(text.norm) else [max(found, key=lambda c: c.value)]
    return found


# ------------------------------------------------------------------ ingredients
_NEG_BEFORE = [p.split() for p in (
    "not a single thing", "nothing at all", "nothing that contains", "nothing that has", "nothing containing", "nothing with", "dont want any", "dont want", "dont eat",
    "dont like", "dont add", "dont put", "dont include", "dont use", "dont send", "dont give me", "dont give", "dont bring", "dont order", "dont get", "dont pick", "cant have", "cant eat", "cant do", "cant take",
    "cant tolerate", "never eat", "iam off", "staying off", "stay away from", "staying away from", "cut out", "given up", "leave out", "hold the", "free of", "free from", "without", "avoiding", "avoid", "skip", "exclude",
    "excluding", "except for", "except", "other than", "cant digest", "cant stomach", "cant stand", "cant handle", "hate", "hates",
    "dislike", "dislikes", "not a fan of", "not eating", "not having", "not ok to eat", "not ok to have", "no longer eat", "stopped eating",
    "gave up", "dont do", "dont consume", "dont touch", "never touch", "stay off", "keep away from", "steer clear of", "no more", "0", "apart from", "anything but", "everything but", "minus", "sans", "bina", "no")]
_ALLERGY_BEFORE = [p.split() for p in ("allergic to", "intolerant to", "allergic for", "allergic from", "allergic reaction to",
                                       "allergic reactions to", "allergic 2", "allergic", "reaction to", "reactions to", "react to", "reacts to",
                                       "react badly to", "reacts badly to", "hives from", "rash from", "rashes from", "sick from",
                                       "ill from", "break out from", "breaks out from")]
_IF_EATEN = [p.split() for p in ("if i eat", "when i eat", "whenever i eat", "if i have", "when i have", "after eating")]      # "I get hives if I eat egg"
_ILL_RE = re.compile(r"\b(?:hives|rash|rashes|sick|ill|itch\w*|swell\w*|vomit|puke|throw up|cramps|die|hospital|react|reaction|unwell)\b")
_WHO = r"(?:me|us|him|her|them|my \w+)"
_SOFTENER = r"^(?:(?:is|are|will|would|could|can|might|may|literally|actually|really|always|just|also|definitely|strictly|totally|completely|a|an) )*"
# "peanuts could kill me", "shrimp makes me sick"
_HARMS_RE = re.compile(_SOFTENER + rf"(?:kills? {_WHO}|poison|deadly|fatal|lethal|dangerous|(?:make|makes|made) {_WHO}(?: \w+)? "
                       r"(?:sick|ill|itch|itchy|sneeze|swell|vomit|puke|unwell|bloated|hurt|ache)\b|"
                       rf"(?:give|gives|gave) {_WHO}(?: \w+)? (?:hives|rash|rashes|allergic|cramps|gas|acidity|trouble|problems?|pain|headaches?|migraines?)\b|"
                       rf"(?:upset|upsets) (?:me|us|my|his|her)\b|(?:dont|not) (?:agree|sit)(?: well)? with {_WHO}|(?:problem|issue) for {_WHO}|"
                       r"and (?:i|me|we|my \w+) (?:really |just )?dont (?:get along|mix|agree)\b)")
# "gluten is a no-go", "paneer is off limits"
_OFF_LIMITS_RE = re.compile(r"^(?:is|are) out(?= ,|$)|" + _SOFTENER + r"(?:(?:no go|off limits|off the table|not ok|not an option|out of the question|banned|forbidden)\b|(?:strict|big|hard|firm|absolute) no(?= ,|$)|no for " + _WHO + r"\b)")
# Statements that there is no such limit. Those ending in "allergic" deny every allergy, the others only what they name.
_NOT_ALLERGIC = [p.split() for p in (
    "not allergic to", "no allergic to", "dont have any allergic to", "no known allergic to", "no problem with", "no issue with",
    "no issues with", "dont mind", "ok with", "no need to avoid", "allergic to nothing", "no allergic", "no known allergic",
    "not allergic", "dont have any allergic", "dont have allergic", "without any allergic", "zero allergic")]
_LEAD_FILLER = {"any", "the", "a", "an", "added", "all", "kind", "of", "koi", "bhi", "anything", "containing", "contains", "with", "that", "has", "made", "food", "dish", "dishes"}
_LIST_FILLER = {"any", "added", "products", "product", "items", "based", "stuff", "bhi", "ka", "ki", "ke"}
_LIST_START = {",", "a", "an", "the", "and", "or", "have", "has", "with", "severe", "bad", "my"}
_AFTER_NEG_GAP = {"saapida", "sapida", "um", "bilkul", "cheez", "cheeze", "chiz", "cheezein", "wala", "wali", "vala", "to", "bhi", "ka", "ki", "ke", "products", "product", "se", "kuch"}


def _term(w: str) -> bool:
    return w in _ALLERGEN_WORDS or w in _NAME_WORDS or w in _UNCHECKABLE or w in _DAIRY_FOODS


def _starts(words: list[str], i: int, phrase: list[str]) -> bool:
    return words[i:i + len(phrase)] == phrase


def _scan_list(words: list[str], i: int) -> list[int]:
    """'eggs, soy or dairy' -> positions of the three terms. Stops at the first word that isn't part of the list."""
    hits: list[int] = []
    after_bare_comma = False
    while i < len(words):
        w = words[i]
        if w == "tree" and i + 1 < len(words) and words[i + 1] in ("nut", "nuts"):
            i += 1
            continue
        if _term(w):
            nxt = words[i + 1] if i + 1 < len(words) else ""
            # "no peanuts, egg fried rice please": after a bare comma, "egg" must not be the start of a dish
            if after_bare_comma and nxt not in ("", ",", "or", "and", "please"):
                break
            if hits and nxt in _DISH_WORDS:
                break
            hits.append(i)
            after_bare_comma = False
        elif w == ",":
            if not hits:
                break
            after_bare_comma = True
        elif w in ("or", "and"):
            if not hits:
                break
            after_bare_comma = False
        elif w not in (_LIST_FILLER if hits else _LEAD_FILLER):
            break
        i += 1
    return hits


def _classify_term(words: list[str], i: int, allergy: bool) -> list[tuple[str, str]]:
    """What a negated ingredient word means: [(kind, value)], kind 'unchecked' if the data can't tell."""
    w = words[i]
    if w in ("nut", "nuts") and i and words[i - 1] == "tree":
        return [("avoid_allergen", "tree_nut")]
    if w in _ALLERGEN_WORDS:
        out = [("avoid_allergen", a) for a in _ALLERGEN_WORDS[w]]
        return out + ([("unchecked", "fish")] if w == "seafood" else [])
    if allergy and w in _DAIRY_FOODS:
        return [("avoid_allergen", "dairy")]
    nxt = words[i + 1] if i + 1 < len(words) else ""
    if nxt in _DISH_WORDS:                       # "no chicken biryani" rejects one dish, not all chicken
        return []
    if w in _NAME_WORDS:
        return [("avoid_name", _NAME_WORDS[w])]
    return [("unchecked", w)]


def _ingredients(text: _Text, used: set[int], out: ParsedIntent) -> set[int]:
    """Fills in avoid_* constraints. Returns the positions of ingredients the user rejected."""
    words = text.words()
    n = len(words)
    found: dict[tuple[str, str], str] = {}
    by_word: dict[tuple[str, str], str] = {}
    rejected: set[int] = set()

    def add(positions: list[int], first: int, last: int, allergy: bool) -> None:
        for p in positions:
            for kind, value in _classify_term(words, p, allergy):
                if kind == "unchecked":
                    label = text.raw[text.toks[p].start:text.toks[p].end].lower() if value == words[p] else value
                    if label not in out.unchecked:
                        out.unchecked.append(label)
                else:
                    found.setdefault((kind, value), text.quote(first, last))
                    by_word.setdefault((kind, value), words[p])
        rejected.update(positions)
        used.update(range(first, last + 1))

    def release(positions: list[int], first: int, last: int) -> None:
        for p in positions:
            both = _ALLERGEN_WORDS.get(words[p], ())
            for a in both:
                if f"avoid_allergen:{a}" not in out.releases:
                    out.releases.append(f"avoid_allergen:{a}")
                # "no peanuts... wait, peanuts are fine" takes it back. "No peanuts, other nuts are fine" doesn't.
                if len(both) == 1 or by_word.get(("avoid_allergen", a)) == words[p]:
                    found.pop(("avoid_allergen", a), None)
            if words[p] in _NAME_WORDS:
                out.releases.append(f"avoid_name:{_NAME_WORDS[words[p]]}")
                found.pop(("avoid_name", _NAME_WORDS[words[p]]), None)
        used.update(range(first, last + 1))

    i = 0
    while i < n:
        # 1. statements that lift or deny a limit come first: "not allergic to nuts", "no problem with egg"
        phrase = next((p for p in _NOT_ALLERGIC if _starts(words, i, p)), None)
        if phrase:
            hits = [] if phrase[-1] == "allergic" else _scan_list(words, i + len(phrase))
            last = hits[-1] if hits else i + len(phrase) - 1
            release(hits, i, last)
            i = last + 1
            continue
        # 2. "allergic to X", "no X", "without X"
        allergy = next((p for p in _ALLERGY_BEFORE if _starts(words, i, p)), None) or next(
            (p for p in _IF_EATEN if _starts(words, i, p) and _ILL_RE.search(text.clause(i, i))), None)
        phrase = allergy or next((p for p in _NEG_BEFORE if _starts(words, i, p)), None)
        if phrase and i not in used:
            hits = _scan_list(words, i + len(phrase))
            if hits and not (len(hits) == 1 and words[hits[0] + 1:hits[0] + 2] == ["allergic"] and not allergy):
                in_allergy = bool(allergy) or "allergic" in text.clause(i, hits[-1]).split()
                add(hits, i, hits[-1], in_allergy)
                i = hits[-1] + 1
                continue
            if hits:                              # "I don't have a nut allergy"
                release(hits, i, hits[-1] + 1)
                i = hits[-1] + 2
                continue
        # 3. "X free", "X allergy", "X nahi", "X ke bina", and lists before them: "nut and dairy free"
        if _term(words[i]) and i not in used:
            hits, j = [i], i + 1
            # "Kadai Paneer, gluten free" is a dish and a limit. Only a stand-alone allergen joins a list across a comma.
            standalone = words[i] in _ALLERGEN_WORDS and (i == 0 or words[i - 1] in _LIST_START)
            joiners = ("and", "or", "um", ",") if standalone else ("and", "or", "um")        # "cashew um almond um vendam"
            while j < n and (_term(words[j]) or (words[j] in joiners and j + 1 < n and _term(words[j + 1]))):
                if _term(words[j]):
                    hits.append(j)
                j += 1
            if words[j:j + 2] == ["and", "meat"]:            # "anda aur meat bilkul nahi"; the meat is read in _diet
                j += 2
            k = j
            while k < n and k - j < 2 and words[k] in _AFTER_NEG_GAP:
                k += 1
            word = words[k] if k < n else ""
            first = i - 1 if i and words[i - 1] == "tree" else i
            trouble = word in ("problem", "dikkat", "takleef", "pareshani") and words[k - 1] == "se"          # "dairy se problem hai"
            if word in ("allergic", "intolerant") or trouble:
                no_such = words[k + 1:k + 2] == ["nahi"] and (trouble or words[k + 2:k + 3] in ([], [","], ["hai"])) and not {
                    "but", "lekin", "par", "magar", "aana"} & set(words[k:])      # "peanut allergy nahi hai", but not "paneer se allergy nahi hai but doodh se hai"
                denied = no_such or not trouble and i > 0 and (words[i - 1] == "no" or words[max(0, i - 3):i][-3:] in (["dont", "have", "a"], ["dont", "have", "any"]))
                (release(hits, first, k) if denied else add(hits, first, k, True))
                i = k + 1
                continue
            if (word == "free" and k == j) or word in ("nahi", "mat", "bina") or (word == "na" and words[k + 1:k + 2] != ["na"]):
                add(hits, first, k, False)
                i = k + 1
                continue
            if word in ("out", "off", "away") and {"leave", "keep", "take", "leaving"} & set(words[max(0, first - 3):first]):
                add(hits, first, k, False)          # "leave the nuts out"
                i = k + 1
                continue
            while j < n and words[j] in ("products", "product", "items", "stuff"):   # "milk products are a strict no"
                j += 1
            rest = " ".join(words[j:j + 12])
            if bad := _HARMS_RE.match(rest) or _OFF_LIMITS_RE.match(rest):
                last = j + len(bad.group().split()) - 1
                add(hits, first, last, bad.re is _HARMS_RE)
                i = last + 1
                continue
            tail = " ".join(words[j:j + 3])
            if re.match(r"(?:is |are |bhi |also )*ok\b", tail):   # "peanuts are fine"
                release(hits, first, j)
        i += 1

    for w, value, kind in (("eggless", "egg", "avoid_allergen"), ("celiac", "gluten", "avoid_allergen"), ("coeliac", "gluten", "avoid_allergen")):
        if w in words:
            p = words.index(w)
            found.setdefault((kind, value), text.quote(p, p))
            used.add(p)
    for (kind, value), span in found.items():
        out.constraints.append(Constraint(kind, value, span))
    return rejected


# ------------------------------------------------------------------ diet
# "veg" alone is usually part of a dish name (Veg Hakka Noodles), so it only counts when it describes the person or
# the meal: "I'm veg", "veg food", "something veg under 300". "vegetarian" in full always does.
_VEG_NEXT = (r"(?:food|foods|khana|khaana|meals?|dinner|lunch|breakfast|snacks?|options?|dish|dishes|restaurant|place|hona|chahiye|"
             r"please|bhej\w*|mangwa\w*|manga\w*|dila\w*|khila\w*|dedo|dena|lao|bata\w*|dikha\w*|order|khate|khati|khata|only|hi|wala|items?|hoon|hu|hun|hain|hai|diet|person|people|and|but|so|under|below|within|"
             r"max|in|with|without|no|for|that|which|from|today|tonight|,)")
_VEG_RE = re.compile(rf"(?<!non )(?<!not )(?<!not a )\b(?:(?:iam|weare|i am|we are|main|mai)(?: all| a)? )?"
                     rf"(?:vegetarian\b|(?:pure |strictly |only |sirf )?veg(?= {_VEG_NEXT}(?: |$)|$))")
_NO_NONVEG_RE = re.compile(r"\b(?:no|without|avoid|skip|bina|dont want|dont eat|cant eat|not) (?:any )?(?:non veg|nonveg)\b"
                           r"|\b(?:non veg|nonveg)(?: bilkul)? (?:nahi|mat|na)\b")
_NO_MEAT_RE = re.compile(r"\b(?:no|without|avoid|skip|bina|dont want|dont eat|cant eat) (?:any )?meat\b|\bmeat ?(?:free|less)\b|\bmeat(?: bilkul)? (?:nahi|mat|na)\b")
# "don't eat meat or eggs", "no eggs or meat"
_NO_MEAT_NO_EGG_RE = re.compile(r"\b(?:no|without|avoid|skip|bina|dont want|dont eat|cant eat|never eat|not eating) (?:any )?(?:"
                                r"meat(?: ,)?(?: (?:or|and|no|any|fish|chicken|mutton|seafood|,))* eggs?|eggs?(?: ,)?(?: (?:or|and|no|any|,))* meat)\b")
_JAIN_RE = re.compile(r"(?<!not )(?<!non )(?<!mr )(?<!mrs )(?<!ms )(?<!dr )(?<!shri )\b(?:(?:iam|weare|i am|we are)(?: all| a)? )?jain\b")
_ANY_DIET_RE = re.compile(r"\b(?:non veg|nonveg|meat)(?: (?:is|bhi|also|too))* ok\b|\bnot (?:a )?(?:veg|vegetarian)\b")


def _diet(text: _Text, used: set[int], rejected: set[int], out: ParsedIntent) -> None:
    words, norm = text.words(), text.norm
    m = diet = None
    if m := re.search(r"\beggetarian\b", norm):
        diet = "eggetarian"
    elif m := re.search(r"\bvegan\b|\bplant based\b|\bno animal products\b", norm):
        diet = "veg"
        if ("avoid_allergen", "dairy") not in {(c.kind, c.value) for c in out.constraints}:
            out.constraints.append(Constraint("avoid_allergen", "dairy", text.quote(*text.tokens_of(*m.span()))))
    elif m := _JAIN_RE.search(norm):
        diet = "jain"
    elif m := _NO_NONVEG_RE.search(norm):
        diet = "veg"
    elif m := _NO_MEAT_NO_EGG_RE.search(norm):
        diet = "veg"
    elif m := _NO_MEAT_RE.search(norm):
        diet = "eggetarian"
    elif m := _VEG_RE.search(norm):
        diet = "veg"
    a, b = text.tokens_of(*m.span()) if m else (-1, -1)
    asked_for = {w for p, w in enumerate(words) if p not in rejected and not a <= p <= b}
    out.wants_meat = bool(asked_for & _NONVEG_WORDS) or any(
        w in ("veg", "vegetarian") and p and words[p - 1] == "non" and not a <= p <= b for p, w in enumerate(words))
    if _ANY_DIET_RE.search(norm):
        out.releases.append("diet")
    if not m:
        return
    if diet == "veg" and asked_for & _EGG_WORDS:       # "I'm vegetarian, egg fried rice please"
        diet = "eggetarian"
    used.update(range(a, b + 1))
    # A meat dish in the same message means a mixed group: remember the remark, don't enforce it on everyone.
    out.constraints.append(Constraint("diet", diet, text.quote(a, b), "soft" if out.wants_meat else "hard"))


# ------------------------------------------------------------------ soft signals
_MILD_RE = re.compile(r"\b(?:mild|(?:not|no|less|kam|without|bina|avoid|dont want|dont make it|cant eat|cant have|zyada)(?: (?:too|very|so|that|much|zyada|it|be|any))* (?:spicy|spices?)(?: (?:nahi|mat|na|kam))?|spicy (?:kam|nahi|mat|na))\b")
_SPICY_RE = re.compile(r"\bspicy\b")
# "Is it spicy?" asks; it doesn't order spicy food. "Is there anything spicy?" does.
_SPICE_QUESTION_RE = re.compile(r"^(?:is|are|was|were|will|does|how)\b(?!.*\b(?:there|about|possible|make|get)\b).*\bspicy\b|\b(?:ye|yeh|wo|woh|isme|ismein)\b.*\bspicy (?:hai|h|hoga|hota)\b")
_QTY_RE = [re.compile(p) for p in (
    r"\bmake (?:it|that) (?P<q>\d+)(?= |$)(?! rs)", r"\bquantity (?:to |is |of )?(?P<q>\d+)(?= |$)", r"\bx (?P<q>\d+)(?= |$)",
    r"(?<!\S)(?P<q>\d+) (?:x|plates?|portions?|servings?|pieces?)\b",
    r"\bfor (?P<q>\d+)(?= (?:people|persons?|log|of us|friends|guests|adults)\b| ,|$| (?:under|below|max|within|please)\b)",
    rf"(?<!\S)(?P<q>\d+) (?:\w+ ){{0,3}}?(?:{'|'.join(sorted(_DISH_WORDS))})\b")]


def _soft(text: _Text, used: set[int], out: ParsedIntent) -> None:
    if _SPICE_QUESTION_RE.search(text.norm):
        pass
    elif m := _MILD_RE.search(text.norm):
        a, b = text.tokens_of(*m.span())
        out.constraints.append(Constraint("max_spice", 2, text.quote(a, b), "soft"))
    elif m := _SPICY_RE.search(text.norm):
        a, b = text.tokens_of(*m.span())
        out.constraints.append(Constraint("min_spice", 4, text.quote(a, b), "soft"))
    for rx in _QTY_RE:
        if (m := rx.search(text.norm)) and (1 if "make" in m.group() or "quantity" in m.group() else 2) <= int(m["q"]) <= 50:
            a, b = text.tokens_of(*m.span())
            if set(range(a, b + 1)) & used:
                continue
            out.constraints.append(Constraint("quantity", int(m["q"]), text.quote(a, b), "soft"))
            break


# ------------------------------------------------------------------ the same request, or a new one?
# A new request drops the old budget and time limit, so it has to look like one: an order for a named food or a meal ("get me a brownie", "dinner
# for 4 under 2000"). Whatever else people say on the way ("how long will it take?", "less spicy please", "the masala dosa") is about the request
# they already made. A limit kept too long shows in the preview, with the user's words next to it. A limit lost doesn't show anywhere.
_NEW_ORDER_RE = re.compile(r"\b(?:new|fresh|separate|naya|nayi) order\b|\bstart (?:over|again|afresh|from scratch)\b")
_ASIDE_RE = re.compile(r"^(?:what|whats|which|who|when|where|why|how|is|are|was|does|do (?:you|they|u)|did|kya|kitn[aei]|kaun\w*|konsa|kab|kahan|kaise|kyun?|tell me)\b"
                       r"|\b(?:else|others?|(?:less|more)(?! than)|cheaper|costlier|better|faster|quicker|sooner|spicier|milder|lighter|healthier|bigger|larger|smaller|closer|nearer|kuch aur)\b"
                       r"|\b(?:go|going) with\b|\b(?:i'll|ill|i will|we'll|we will) (?:take|have|go|try|eat)\b")
_ORDERS_RE = re.compile(r"\b(?:order|get|bring|send|buy|find|fetch|search|look(?:ing)? for|show|give|want|need|craving|crave|fancy|feel like|in the mood|(?:i'd|would|wud) (?:like|love)|"
                        r"mangwa\w*|manga\w*|bhej\w*|chahiye|chahie|khana hai|khani hai|khila\w*|dila\w*|la do|lao|de do|dedo|venum|vendum|k[uo]dunga|anupp\w*)\b")
_MEAL_RE = re.compile(r"\b(?:dinner|lunch|breakfast|brunch|supper|snacks?|desserts?|nashta)\b")
_POINTING = {"the", "that", "this", "those", "these", "my", "your", "wo", "woh", "ye", "yeh", "wahi", "yahi"}


def allergens_in(word: str) -> tuple[str, ...]:
    """"cashews" -> ("tree_nut",)"""
    return _ALLERGEN_WORDS.get(word, ())


def foods_among(words: list[str], menu: str) -> list[str]:
    """The words that name a food, going by `menu` (catalog.food_words()): ["dosa"] out of ["dosa", "refund"]."""
    return [w for w in words if re.search(rf"\b{re.escape(w[:-1] if w.endswith('s') and len(w) > 4 else w)}s?\b", menu)]


def _starts_anew(text: _Text, out: ParsedIntent, menu: str | None) -> bool:
    if _NEW_ORDER_RE.search(text.norm):
        return True
    if _FOLLOWUP_RE.search(text.norm) or out.releases or out.loosen or _ASIDE_RE.search(text.norm):
        return False
    foods, words = out.food_words if menu is None else foods_among(out.food_words, menu), text.words()
    if any(w in foods and i and words[i - 1] in _POINTING for i, w in enumerate(words)):      # "I want the masala dosa" picks one
        return False
    meal = bool(_MEAL_RE.search(text.norm))
    return bool(foods or meal) and bool(_ORDERS_RE.search(text.norm)) or meal and bool(out.constraints)


# ------------------------------------------------------------------ public API
_FOLLOWUP_RE = re.compile(
    r"^(?:yes|yeah|yep|ok|sure|haan|ha|actually|also|and|but|wait|hmm|instead|same|sorry|that's too)\b|^(?:no|nahi|nope)(?: ,|$)"
    r"|\b(?:make (?:it|that)|keep it|change|swap|replace|remove|add|instead|double it|one more|another|quantity|increase|decrease|reduce|"
    r"badal|hata|hatao|kar do|aur ek|ek and|isko|usko|cheaper one|the first|the second|first one|second one)\b")


def parse(text: str | None, menu: str | None = None) -> ParsedIntent:
    """`menu`: every word that names a food (catalog.food_words()). With it, "I need a refund" isn't taken for a new order."""
    out = ParsedIntent()
    t = _Text(text or "")
    if not t.toks:
        return out
    used: set[int] = set()
    out.constraints += _money(t, used, out)
    _per_head(t, used, out)
    out.constraints += _time(t, used)
    rejected = _ingredients(t, used, out)
    _diet(t, used, rejected, out)
    _soft(t, used, out)
    if _NO_BUDGET_RE.search(t.norm):
        out.releases.append("max_total")
    if _NO_RUSH_RE.search(t.norm):
        out.releases.append("max_eta")
    if not out.get("max_total") and (m := _AMOUNT_OK_RE.search(t.norm)) and float(m["n"]) >= MIN_PLAUSIBLE_PRICE:
        out.loosen.append(Constraint("max_total", round(float(m["n"])), t.quote(*t.tokens_of(*m.span()))))
    if not out.get("max_eta") and (m := _TIME_OK_RE.search(t.norm)):
        out.loosen.append(Constraint("max_eta", _minutes(m), t.quote(*t.tokens_of(*m.span()))))
    out.food_words = [tok.norm for i, tok in enumerate(t.toks)
                      if i not in used and tok.norm not in _GENERIC and tok.norm[0].isalpha() and len(tok.norm) > 1]
    out.hints = [w for w in t.words() if w in _HINTS]
    # Lifting a limit ("peanuts are fine") is an edit; words that ask for nothing new ("you choose") are an answer.
    asks_for_something = bool(out.constraints or out.food_words or out.hints)
    out.is_followup = bool(_FOLLOWUP_RE.search(t.norm) or out.releases or out.loosen or not asks_for_something)
    out.starts_anew = _starts_anew(t, out, menu)
    return out
