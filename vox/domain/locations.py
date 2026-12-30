"""Nigeria's 36 states + FCT (Abuja), capitals, major cities, and fuzzy STT matcher."""
from __future__ import annotations

import difflib
import re
from typing import Any

# Canonical mapping: State -> {capital, cities}
NIGERIA_LOCATIONS: dict[str, dict[str, Any]] = {
    "Abia": {
        "capital": "Umuahia",
        "cities": ["Umuahia", "Aba", "Ohafia", "Arochukwu", "Bende", "Osisioma"],
    },
    "Adamawa": {
        "capital": "Yola",
        "cities": ["Yola", "Jimeta", "Mubi", "Numan", "Ganye", "Gombi", "Michika"],
    },
    "Akwa Ibom": {
        "capital": "Uyo",
        "cities": ["Uyo", "Eket", "Ikot Ekpene", "Oron", "Abak", "Ikot Abasi", "Etinan"],
    },
    "Anambra": {
        "capital": "Awka",
        "cities": ["Awka", "Onitsha", "Nnewi", "Ekwulobia", "Ihiala", "Otuocha", "Agulu"],
    },
    "Bauchi": {
        "capital": "Bauchi",
        "cities": ["Bauchi", "Azare", "Misau", "Jama'are", "Katagum", "Ningi"],
    },
    "Bayelsa": {
        "capital": "Yenagoa",
        "cities": ["Yenagoa", "Brass", "Ogbia", "Sagbama", "Amassoma", "Kaiama"],
    },
    "Benue": {
        "capital": "Makurdi",
        "cities": ["Makurdi", "Gboko", "Otukpo", "Katsina-Ala", "Zaki Biam", "Vandeikya"],
    },
    "Borno": {
        "capital": "Maiduguri",
        "cities": ["Maiduguri", "Biu", "Bama", "Monguno", "Gwoza", "Konduga", "Dikwa"],
    },
    "Cross River": {
        "capital": "Calabar",
        "cities": ["Calabar", "Ikom", "Ogoja", "Obudu", "Ugep", "Odukpani", "Akamkpa"],
    },
    "Delta": {
        "capital": "Asaba",
        "cities": ["Asaba", "Warri", "Sapele", "Ughelli", "Agbor", "Effurun", "Ozoro", "Abraka"],
    },
    "Ebonyi": {
        "capital": "Abakaliki",
        "cities": ["Abakaliki", "Afikpo", "Onueke", "Ezza", "Ishielu", "Ishiagu"],
    },
    "Edo": {
        "capital": "Benin City",
        "cities": ["Benin City", "Auchi", "Ekpoma", "Uromi", "Irrua", "Igarra", "Okada"],
    },
    "Ekiti": {
        "capital": "Ado-Ekiti",
        "cities": ["Ado-Ekiti", "Ikole", "Ijero", "Ikere", "Oye", "Aramoko", "Igede"],
    },
    "Enugu": {
        "capital": "Enugu",
        "cities": ["Enugu", "Nsukka", "Oji River", "Agbani", "Awgu", "Udi", "9th Mile"],
    },
    "FCT": {
        "capital": "Abuja",
        "cities": ["Abuja", "Gwagwalada", "Kubwa", "Nyanya", "Karu", "Bwari", "Kuje", "Lugbe", "Garki", "Wuse", "Maitama"],
    },
    "Gombe": {
        "capital": "Gombe",
        "cities": ["Gombe", "Kumo", "Billiri", "Kaltungo", "Bajoga", "Dukku"],
    },
    "Imo": {
        "capital": "Owerri",
        "cities": ["Owerri", "Orlu", "Okigwe", "Mbaise", "Oguta", "Nkwerre"],
    },
    "Jigawa": {
        "capital": "Dutse",
        "cities": ["Dutse", "Hadejia", "Gumel", "Kazaure", "Birnin Kudu", "Ringim"],
    },
    "Kaduna": {
        "capital": "Kaduna",
        "cities": ["Kaduna", "Zaria", "Kafanchan", "Kagoro", "Soba", "Birnin Gwari", "Saminaka"],
    },
    "Kano": {
        "capital": "Kano",
        "cities": ["Kano", "Wudil", "Gaya", "Rano", "Bichi", "Dambatta", "Dawakin Tofa"],
    },
    "Katsina": {
        "capital": "Katsina",
        "cities": ["Katsina", "Daura", "Funtua", "Malumfashi", "Dutsin-Ma", "Kankia"],
    },
    "Kebbi": {
        "capital": "Birnin Kebbi",
        "cities": ["Birnin Kebbi", "Argungu", "Yauri", "Zuru", "Jega", "Koko"],
    },
    "Kogi": {
        "capital": "Lokoja",
        "cities": ["Lokoja", "Okene", "Idah", "Kabba", "Ankpa", "Anyigba", "Ajaokuta"],
    },
    "Kwara": {
        "capital": "Ilorin",
        "cities": ["Ilorin", "Offa", "Omu-Aran", "Jebba", "Lafiagi", "Patigi"],
    },
    "Lagos": {
        "capital": "Ikeja",
        "cities": [
            "Lagos",
            "Ikeja",
            "Lekki",
            "Victoria Island",
            "Ikoyi",
            "Yaba",
            "Surulere",
            "Ikorodu",
            "Badagry",
            "Epe",
            "Agege",
            "Oshodi",
            "Mushin",
            "Ajah",
            "Alimosho",
        ],
    },
    "Nasarawa": {
        "capital": "Lafia",
        "cities": ["Lafia", "Keffi", "Akwanga", "Karu", "Nasarawa", "Wamba"],
    },
    "Niger": {
        "capital": "Minna",
        "cities": ["Minna", "Bida", "Suleja", "Kontagora", "New Bussa", "Mokwa", "Lapai"],
    },
    "Ogun": {
        "capital": "Abeokuta",
        "cities": ["Abeokuta", "Ijebu-Ode", "Sagamu", "Ota", "Ilaro", "Sango Ota", "Mowe", "Ibafo"],
    },
    "Ondo": {
        "capital": "Akure",
        "cities": ["Akure", "Ondo", "Owo", "Ikare", "Ore", "Okitipupa", "Idanre"],
    },
    "Osun": {
        "capital": "Osogbo",
        "cities": ["Osogbo", "Ile-Ife", "Ilesa", "Ede", "Iwo", "Ikirun", "Ejigbo"],
    },
    "Oyo": {
        "capital": "Ibadan",
        "cities": ["Ibadan", "Ogbomosho", "Oyo", "Iseyin", "Saki", "Eruwa", "Kishi"],
    },
    "Plateau": {
        "capital": "Jos",
        "cities": ["Jos", "Bukuru", "Pankshin", "Shendam", "Mangu", "Barkin Ladi", "Langtang"],
    },
    "Rivers": {
        "capital": "Port Harcourt",
        "cities": ["Port Harcourt", "Obio-Akpor", "Bonny", "Eleme", "Okrika", "Ahoada", "Omoku", "Degema"],
    },
    "Sokoto": {
        "capital": "Sokoto",
        "cities": ["Sokoto", "Tambuwal", "Wurno", "Gwadabawa", "Illela", "Bodinga"],
    },
    "Taraba": {
        "capital": "Jalingo",
        "cities": ["Jalingo", "Wukari", "Takum", "Bali", "Gembu", "Ibi", "Serti"],
    },
    "Yobe": {
        "capital": "Damaturu",
        "cities": ["Damaturu", "Potiskum", "Gashua", "Nguru", "Geidam", "Buni Yadi"],
    },
    "Zamfara": {
        "capital": "Gusau",
        "cities": ["Gusau", "Kaura Namoda", "Talata Mafara", "Anka", "Bungudu", "Zurmi"],
    },
}

# Common shorthand / spoken aliases -> canonical index key
_ALIASES: dict[str, str] = {
    "ph": "port harcourt",
    "phc": "port harcourt",
    "benin": "benin city",
    "ado ekiti": "ado ekiti",
    "fct abuja": "abuja",
    "federal capital territory": "fct",
    "f c t": "fct",
    "vi": "victoria island",
    "ife": "ile ife",
    "ogbomoso": "ogbomosho",
    "oshogbo": "osogbo",
    "sango": "sango ota",
    "ijebu ode": "ijebu ode",
    "katsina ala": "katsina ala",
    "nassarawa": "nasarawa",
    "kwara state": "kwara",
    "river state": "rivers",
    "akwaibom": "akwa ibom",
    "crossriver": "cross river",
    "birnin kebi": "birnin kebbi",
    "enugwu": "enugu",
    "maidugri": "maiduguri",
    "ibandn": "ibadan",
}


def _norm(text: str) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", (text or "").lower())
    s = re.sub(r"\bstate\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


# Build flat lookup index: normalized_name -> info dict
_INDEX: dict[str, dict[str, str]] = {}

for _state, _meta in NIGERIA_LOCATIONS.items():
    _cap = _meta["capital"]
    _state_label = "FCT" if _state == "FCT" else f"{_state} State"
    # Index state itself
    _INDEX[_norm(_state)] = {
        "canonical": f"{_cap}, FCT" if _state == "FCT" else _state_label,
        "state": _state,
        "capital": _cap,
        "city": _cap,
        "kind": "state",
    }
    # Index capital + major cities
    for _city in [_cap, *_meta["cities"]]:
        _key = _norm(_city)
        if not _key:
            continue
        _canonical = f"{_city}, FCT" if _state == "FCT" else (
            f"{_state} State" if _norm(_city) == _norm(_state) else f"{_city}, {_state}"
        )
        # Prefer capital / state match if duplicate city names appear (e.g. Karu in FCT & Nasarawa)
        if _key not in _INDEX:
            _INDEX[_key] = {
                "canonical": _canonical,
                "state": _state,
                "capital": _cap,
                "city": _city,
                "kind": "capital" if _norm(_city) == _norm(_cap) else "city",
            }

_ALL_KEYS = list(_INDEX.keys())


def resolve_location(raw: str, cutoff: float = 0.72) -> dict[str, Any]:
    """Match a spoken Nigerian state, capital, or major city (handling STT typos).

    Returns a dict with:
      - matched: bool
      - exact: bool
      - needs_confirmation: bool
      - canonical: str | None
      - state / capital / city: str | None
      - confirm_prompt: str | None
      - suggestions: list[str]
    """
    text = (raw or "").strip()
    if not text:
        return {"matched": False, "exact": False, "needs_confirmation": False, "canonical": None, "suggestions": []}

    norm = _norm(text)
    norm = _ALIASES.get(norm, norm)

    # 1. Exact lookup
    if norm in _INDEX:
        hit = _INDEX[norm]
        return {
            "matched": True,
            "exact": True,
            "needs_confirmation": False,
            "canonical": hit["canonical"],
            "state": hit["state"],
            "capital": hit["capital"],
            "city": hit["city"],
            "confirm_prompt": None,
            "suggestions": [hit["canonical"]],
        }

    # 2. Check if caller gave "<city>, <state>" or phrase containing an exact location
    for part in re.split(r"[,;/]|(?:\bin\b)", text, flags=re.IGNORECASE):
        pk = _norm(part)
        pk = _ALIASES.get(pk, pk)
        if pk and pk in _INDEX:
            hit = _INDEX[pk]
            return {
                "matched": True,
                "exact": True,
                "needs_confirmation": False,
                "canonical": hit["canonical"],
                "state": hit["state"],
                "capital": hit["capital"],
                "city": hit["city"],
                "confirm_prompt": None,
                "suggestions": [hit["canonical"]],
            }

    # 3. Fuzzy match against all states, capitals, and major cities
    close = difflib.get_close_matches(norm, _ALL_KEYS, n=3, cutoff=cutoff)
    if close:
        seen: list[str] = []
        for k in close:
            c = _INDEX[k]["canonical"]
            if c not in seen:
                seen.append(c)
        best = _INDEX[close[0]]
        return {
            "matched": True,
            "exact": False,
            "needs_confirmation": True,
            "canonical": best["canonical"],
            "state": best["state"],
            "capital": best["capital"],
            "city": best["city"],
            "confirm_prompt": f"Do you mean {best['canonical']}?",
            "suggestions": seen,
        }

    return {
        "matched": False,
        "exact": False,
        "needs_confirmation": False,
        "canonical": None,
        "state": None,
        "capital": None,
        "city": None,
        "confirm_prompt": None,
        "suggestions": [],
    }
