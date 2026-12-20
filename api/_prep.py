"""Script preparation: turn a typed script into text Drama 3 reads correctly.

Per sentence:
  1. Pronunciation list: whole-word replacements the user defines ("Pickrr = पिकर").
  2. Language detection (Sarvam text-lid). Languages other than Hindi and English are left as typed.
     - Hindi or Hinglish, in any script -> written fully in Devanagari, English words included,
       numbers spelled out in Hindi (Sarvam transliterate, spoken form). This was the recipe that
       sounded right in testing; Roman Hinglish did not.
     - English -> stays in English; numbers, money, times and ordinals are spelled out here.
  3. Times like "9:30am" are rewritten first, because Sarvam reads "am" as night.

prepare(text, pronunciations) -> list of {"original", "prepared", "lang", "notes"}.
Failure of the Sarvam call for a sentence keeps that sentence as typed and adds a note.
"""
import concurrent.futures as cf, json, os, re, ssl, urllib.error, urllib.request

import certifi
from num2words import num2words

SSL = ssl.create_default_context(cafile=certifi.where())
DEVA = re.compile(r"[ऀ-ॿ]")
LATIN = re.compile(r"[A-Za-z]")


def sarvam(path, body):
    req = urllib.request.Request(f"https://api.sarvam.ai{path}", json.dumps(body).encode(),
                                 {"api-subscription-key": os.environ["SARVAM_API_KEY"],
                                  "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30, context=SSL) as r:
        return json.load(r)


def split_sentences(text):
    out = []
    for para in re.split(r"\n+", text):
        out += [s.strip() for s in re.split(r"(?<=[.!?।])\s+", para) if s.strip()]
    return out


def parse_pronunciations(raw):
    """'word = how to say it' per line (or a dict). Longest words first so phrases win."""
    if isinstance(raw, dict):
        pairs = raw.items()
    else:
        pairs = (line.split("=", 1) for line in str(raw or "").splitlines() if "=" in line)
    clean = [(k.strip(), v.strip()) for k, v in pairs if k.strip() and v.strip()]
    return sorted(clean, key=lambda kv: -len(kv[0]))


def apply_pronunciations(s, pairs):
    hits = []
    for word, say in pairs:
        pat = re.compile(rf"(?<![\wऀ-ॿ]){re.escape(word)}(?![\wऀ-ॿ])", re.I)
        if pat.search(s):
            s = pat.sub(say, s)
            hits.append(f"{word} → {say}")
    return s, hits


# ---------------------------------------------------------------- times (both languages)

TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\b\.?", re.I)


def hindi_time(m):
    h, mins, ap = int(m.group(1)), m.group(2) or "00", m.group(3).lower()
    h24 = h % 12 + (12 if ap == "p" else 0)
    part = ("रात" if h24 < 4 else "सुबह" if h24 < 12 else "दोपहर" if h24 < 16 else "शाम" if h24 < 19 else "रात")
    return f"{part} {h}:{mins}" if mins != "00" else f"{part} {h} बजे"


def english_time(m):
    h, mins, ap = int(m.group(1)), m.group(2), m.group(3).upper()
    words = num2words(h)
    if mins and mins != "00":
        words += (" oh " if mins.startswith("0") else " ") + num2words(int(mins))
    return f"{words} {ap} M"


# ---------------------------------------------------------------- English numbers

def digits(s):
    return " ".join(num2words(int(d)) for d in s)


def english_numbers(s):
    s = TIME.sub(english_time, s)
    money = lambda m: f"{num2words(float(m.group(1).replace(',', '')) if '.' in m.group(1) else int(m.group(1).replace(',', '')), lang='en_IN')} rupees"
    s = re.sub(r"(?:₹|\bRs\.?|\bINR)\s?(\d[\d,]*(?:\.\d+)?)", money, s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s?%", lambda m: f"{m.group(1)} percent", s)
    s = re.sub(r"\b(\d+)(st|nd|rd|th)\b", lambda m: num2words(int(m.group(1)), to="ordinal"), s, flags=re.I)
    s = re.sub(r"\b(19|20)(\d{2})\b(?!\d)", lambda m: num2words(int(m.group(0)), to="year"), s)

    def number(m):
        n = m.group(0)
        if "," in n or "." in n:
            return num2words(float(n.replace(",", "")) if "." in n else int(n.replace(",", "")), lang="en_IN")
        if len(n) >= 4:  # order numbers, phone numbers, OTPs: read digit by digit
            return digits(n)
        return num2words(int(n))
    return re.sub(r"\d[\d,]*(?:\.\d+)?", number, s)


# ---------------------------------------------------------------- per sentence

def prepare_sentence(s, pairs):
    notes = []
    s2, hits = apply_pronunciations(s, pairs)
    if hits:
        notes.append("pronunciation: " + ", ".join(hits))
    if not LATIN.search(s2) and not re.search(r"\d", s2):
        return {"original": s, "prepared": s2, "lang": "hi" if DEVA.search(s2) else "other", "notes": notes}
    try:
        lid = sarvam("/text-lid", {"input": s2[:1000]}).get("language_code") or "en-IN"
    except Exception as e:
        lid = "hi-IN" if DEVA.search(s2) else "en-IN"
        notes.append(f"language detection failed ({e}); guessed {lid}")
    if lid not in ("hi-IN", "en-IN"):
        # Other Indian languages (Marathi, Gujarati, Bengali, Tamil...): Drama 3 speaks them from their own
        # script or from Roman text, so leave them as typed. Converting them to Hindi script changed the words.
        notes.append(f"{lid} detected: kept as typed (only Hindi is converted)")
        return {"original": s, "prepared": s2, "lang": lid.split("-")[0], "notes": notes}
    if lid == "en-IN" and not DEVA.search(s2):
        return {"original": s, "prepared": english_numbers(s2), "lang": "en", "notes": notes}
    hi = TIME.sub(hindi_time, s2)
    # Acronyms (COD, OTP, EMI) are spelled out letter by letter, or Sarvam may read them as words.
    hi = re.sub(r"\b[A-Z]{2,5}\b", lambda m: " ".join(m.group(0)), hi)
    try:
        out = sarvam("/transliterate", {"input": hi, "source_language_code": "auto", "target_language_code": "hi-IN",
                                        "spoken_form": True, "spoken_form_numerals_language": "native"})
        return {"original": s, "prepared": out["transliterated_text"].strip(), "lang": "hi", "notes": notes}
    except Exception as e:
        notes.append(f"conversion to Hindi script failed ({e}); kept as typed")
        return {"original": s, "prepared": hi, "lang": "hi", "notes": notes}


def prepare(text, pronunciations=None):
    pairs = parse_pronunciations(pronunciations)
    sentences = split_sentences(text)
    with cf.ThreadPoolExecutor(8) as ex:
        return list(ex.map(lambda s: prepare_sentence(s, pairs), sentences))
