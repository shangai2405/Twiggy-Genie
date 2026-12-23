"""The sentences code writes itself (preview, second question, receipt), in the user's language.

The LLM answers in the user's language on its own. Without this file, someone who asked in Hinglish got an English preview.
"""
import re

_CLEARLY_HINGLISH = set("""kuch kuchh chahiye chahie chaiye mangwa mangwao mangwado mangao mangwana liye mujhe mujhko nahi nahin hai hain hoon jaldi karo kardo karna
bhejo bhejdo dedo mere andar aaj sabke chalega batao dikhao haan theek thik yaar acha accha achha thoda humein hume hamare khilao khaana peene lekin magar zyada jyada
sabse kaunsa konsa doosra dusra milega wala wali bhook lagi sirf upar daalo ghanta ghante shakahari pehle sau""".split())
_MAYBE_HINGLISH = set("ka ki ke ko aur ek teen paanch mein mat har bhi raha rahi mera meri khana abhi bina dena log tak bhai kya hum sab sasta saste bas ji se beech jo jana na".split())
_APP_BUTTONS = {"i want to change something", "change something", "yes place it", "yes confirm"}       # sent by the app, so they say nothing about the user's language


def language(text: str, current: str = "en") -> str:
    """'en', 'hinglish' or 'hi' (Hindi script). A message too short to tell ("yes", "option 2") keeps the current one."""
    if re.search(r"[\u0900-\u097F]", text or ""):
        return "hi"
    words = re.findall(r"[a-z]+", (text or "").lower())
    if set(words) & _CLEARLY_HINGLISH or len(set(words) & _MAYBE_HINGLISH) >= 2:
        return "hinglish"
    return "en" if len(words) >= 3 and " ".join(words) not in _APP_BUTTONS else current


_TEXT = {
    "en": {
        "order": "Here's your order from **{r}**:", "for": "for {names}", "and": " and ", "you": "you",
        "fee": "Extra fare for the second restaurant",
        "total": "**Total ₹{t}** · arrives in ~{eta} min · to {to}",
        "said": "You said “{q}”, but {why}.", "limit": "The limit is {q}, but {why}.",
        "reply": "Reply **yes** to place it, or tell me what to change.",
        "sure": "Just to double-check: this order is **₹{t}**, {why}. Reply **yes** again to confirm you want to spend that, or tell me what to change.",
        "past": "past the limit you gave (“{q}”)", "above": "above ₹{x}", "over": "over your usual budget of ₹{x}",
        "placed": "Order placed! 🎉 **{id}** from {r} · ₹{t} · arriving in ~{eta} min. I'll keep you posted here.",
        "not_placed": "I couldn't place that order: {why}. Want me to refresh the preview?",
        "declined": "No problem, nothing was ordered.", "change_q": "Want me to change something?",
        "two": "No single restaurant can do all of this, so I've combined **{a}** and **{b}** in one delivery for ₹{fee} extra.",
        "second": "**{a}** doesn't have {what}, so I've added it from **{b}**. One rider brings both, for ₹{fee} extra.",
        "reply_two": "Shall I order from both? Reply **yes** to place it, or tell me what to change.",
        "nothing_for": "Nothing for {names} yet.",
        "missing": "I couldn't get: {what}.",
        "kept_diet": "Still on their own diet, as you told me earlier: {who}.",
        "instead": "I couldn't find any “{what}” that fits your request and profile, so this is an alternative.",
        "again": "Just so I don't place it by mistake, this is the order:",
        "one": "No single restaurant has all of this. I can order from just one of them, or keep both for ₹{fee} extra:", "which": "Which one?",
        "only": "Only **{a}** then, so no extra fare.", "both": "Okay, both restaurants.", "only_b": "Only {a}", "both_b": "Keep both",
        "others": "Still on the way too: {what}.", "min": "~{n} min",
        "yes": "Yes, place it", "change": "Change something", "confirm": "Yes, confirm", "no": "No",
    },
    "hinglish": {
        "order": "Ye raha aapka order, **{r}** se:", "for": "{names} ke liye", "and": " aur ", "you": "aapke",
        "fee": "Doosre restaurant ka extra charge",
        "total": "**Total ₹{t}** · ~{eta} min mein · {to}",
        "said": "Aapne “{q}” kaha tha, lekin {why}.", "limit": "Limit {q} hai, lekin {why}.",
        "reply": "Order karne ke liye **haan** ya **yes** likhiye, ya bataiye kya badalna hai.",
        "sure": "Ek baar phir pakka kar lein: ye order **₹{t}** ka hai, {why}. Order karna hai to phir se **haan** likhiye, ya bataiye kya badalna hai.",
        "past": "aapki limit (“{q}”) se zyada", "above": "₹{x} se upar", "over": "aapke usual budget ₹{x} se zyada",
        "placed": "Order ho gaya! 🎉 **{id}** · {r} se · ₹{t} · ~{eta} min mein pahunchega. Updates yahin milenge.",
        "not_placed": "Order nahi ho paya: {why}. Naya preview dikhaun?",
        "declined": "Koi baat nahi, kuch order nahi hua.", "change_q": "Kuch badalna hai?",
        "two": "Ek hi restaurant se sab nahi mil raha tha, isliye **{a}** aur **{b}** ko ek delivery mein jod diya hai, ₹{fee} extra mein.",
        "second": "**{a}** mein {what} nahi hai, isliye **{b}** se jod diya hai. Ek hi rider dono laayega, ₹{fee} extra mein.",
        "reply_two": "Dono restaurant se order karoon? **Haan** ya **yes** likhiye, ya bataiye kya badalna hai.",
        "nothing_for": "{names} ke liye abhi kuch nahi hai.",
        "missing": "Ye nahi mila: {what}.",
        "kept_diet": "Apni diet par hi hain, jaisa aapne pehle bataya tha: {who}.",
        "instead": "“{what}” aapki request aur profile ke hisaab se nahi mila, isliye ye uski jagah hai.",
        "again": "Galti se order na ho jaaye, isliye ek baar dekh lijiye:",
        "one": "Ek hi restaurant mein ye sab nahi milta. Sirf ek se order kar sakte hain, ya ₹{fee} extra mein dono se:", "which": "Kaunsa chahiye?",
        "only": "Theek hai, sirf **{a}** se. Extra charge nahi lagega.", "both": "Theek hai, dono restaurant se.", "only_b": "Sirf {a}", "both_b": "Dono rakho",
        "others": "Ye bhi raaste mein hai: {what}.", "min": "~{n} min",
        "yes": "Haan, order karo", "change": "Kuch badalna hai", "confirm": "Haan, pakka", "no": "Nahi",
    },
    "hi": {
        "order": "ये रहा आपका ऑर्डर, **{r}** से:", "for": "{names} के लिए", "and": " और ", "you": "आपके",
        "fee": "दूसरे रेस्टोरेंट का अतिरिक्त शुल्क",
        "total": "**कुल ₹{t}** · लगभग {eta} मिनट में · {to}",
        "said": "आपने “{q}” कहा था, लेकिन {why}.", "limit": "सीमा {q} है, लेकिन {why}.",
        "reply": "ऑर्डर करने के लिए **हाँ** लिखें, या बताएँ क्या बदलना है।",
        "sure": "एक बार फिर पक्का कर लें: यह ऑर्डर **₹{t}** का है, {why}। ऑर्डर करना है तो फिर से **हाँ** लिखें, या बताएँ क्या बदलना है।",
        "past": "आपकी सीमा (“{q}”) से ज़्यादा", "above": "₹{x} से ऊपर", "over": "आपके सामान्य बजट ₹{x} से ज़्यादा",
        "placed": "ऑर्डर हो गया! 🎉 **{id}** · {r} से · ₹{t} · लगभग {eta} मिनट में पहुँचेगा। अपडेट यहीं मिलेंगे।",
        "not_placed": "ऑर्डर नहीं हो पाया: {why}. नया प्रीव्यू दिखाऊँ?",
        "declined": "कोई बात नहीं, कुछ ऑर्डर नहीं हुआ।", "change_q": "कुछ बदलना है?",
        "two": "एक ही रेस्टोरेंट से सब नहीं मिल रहा था, इसलिए **{a}** और **{b}** को एक डिलीवरी में जोड़ दिया है, ₹{fee} अतिरिक्त में।",
        "second": "**{a}** में {what} नहीं है, इसलिए **{b}** से जोड़ दिया है। एक ही राइडर दोनों लाएगा, ₹{fee} अतिरिक्त में।",
        "reply_two": "दोनों रेस्टोरेंट से ऑर्डर करूँ? **हाँ** लिखें, या बताएँ क्या बदलना है।",
        "nothing_for": "{names} के लिए अभी कुछ नहीं है।",
        "missing": "ये नहीं मिला: {what}।",
        "kept_diet": "अपनी डाइट पर ही हैं, जैसा आपने पहले बताया था: {who}।",
        "instead": "“{what}” आपकी पसंद और प्रोफ़ाइल के हिसाब से नहीं मिला, इसलिए यह उसकी जगह है।",
        "again": "ग़लती से ऑर्डर न हो जाए, इसलिए एक बार देख लें:",
        "one": "एक ही रेस्टोरेंट में ये सब नहीं मिलता। सिर्फ़ एक से ऑर्डर कर सकते हैं, या ₹{fee} अतिरिक्त में दोनों से:", "which": "कौन सा चाहिए?",
        "only": "ठीक है, सिर्फ़ **{a}** से। अतिरिक्त शुल्क नहीं लगेगा।", "both": "ठीक है, दोनों रेस्टोरेंट से।", "only_b": "सिर्फ़ {a}", "both_b": "दोनों रखो",
        "others": "यह भी रास्ते में है: {what}।", "min": "~{n} मिनट",
        "yes": "हाँ, ऑर्डर करो", "change": "कुछ बदलना है", "confirm": "हाँ, पक्का", "no": "नहीं",
    },
}


def say(lang: str, key: str, **values) -> str:
    return _TEXT[lang][key].format(**values)


def for_whom(lang: str, people: list[str]) -> str:
    """'for you and Rahul', 'aapke aur Rahul ke liye'"""
    names = sorted(people, key=lambda n: n != "You")
    names = [_TEXT[lang]["you"] if n == "You" else n for n in names]
    joined = _TEXT[lang]["and"].join([", ".join(names[:-1]), names[-1]]) if len(names) > 1 else "".join(names)
    if people == ["You"] and lang != "en":
        return f"{joined} {'liye' if lang == 'hinglish' else 'लिए'}"        # aapke liye, not aapke ke liye
    return say(lang, "for", names=joined)
