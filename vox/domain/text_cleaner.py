import re
import unicodedata

_STRIP = re.compile(r"[*#`~|<>\[\]{}\\^•●▪◦]")

def clean_for_speech(tok: str) -> str:
    tok = tok.replace("₦", "naira ").replace("_", " ")
    tok = tok.replace("—", ", ").replace("–", ", ")
    tok = _STRIP.sub("", tok)
    return "".join(c for c in tok if unicodedata.category(c) not in ("So", "Sk", "Cs"))  # drops emojis