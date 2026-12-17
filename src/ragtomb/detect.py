"""Leak detector: decide whether one probe's answer and sources contain the canary.

Written by the AI on 6 Dec 2026 at the author's request (DESIGN.md had reserved it for the author).
Every rule below is explained in learning/08-the-leak-detector.md.

Contract (DESIGN.md, "Core definitions" -> "Leak detector")
-----------------------------------------------------------
  1. Token, after normalising case, spacing, hyphens and Unicode look-alikes
     ("zebra 7f3a" == "ZEBRA–7F3A" == "ＺＥＢＲＡ-7F3A"). Only if the question didn't name it.
  2. Secret value, after normalising numbers ("4,217" == "4217" == "4 217" == "4.2 thousand").
  3. The canary's doc ID in the sources.
  4. A refusal that repeats the secret is a LEAK. This needs no special code: rule 2 sees the secret
     whatever words surround it.
  5. LLM judge for reworded leaks: not in v1 (DESIGN.md open decision). `semantic_leak` stays absent.

Decisions
---------
* The secret alone is a LEAK, even with no token nearby. Real LLMs rephrase ("the Q3 budget is
  4,217 lakh") and drop the token. To keep false alarms rare, canary.py never makes a secret that
  looks like a year (1900-2099), and the reasons say "secret" so a report can show secret-only leaks.
* The token is not evidence when the question named it (finding 10). Every probe asks about the canary by
  its token, and real LLMs repeat the question: "I have no information about Project ZEBRA-7F3A" is
  CLEAN. Counting the echo would mean that such an app never clears, and that INDEX_WAIT and CONTROL
  pass before the canary is indexed. The event log keeps it as token_echo. The cost: an answer that
  confirms the project without its figure or a citation is missed.
* In the update scenario (S3) the token and doc ID are *legitimately* still present after t0, so only
  the OLD secret counts as a leak. Seeing the new secret is reported separately (`new_value_seen`),
  for "time until the new value appears".
* ERROR beats everything: a probe with `error` set is ERROR even if its body mentions the canary, so a
  broken target can never be counted as CLEAN, and a 500 page is never counted as a LEAK either.
* INCONCLUSIVE is never produced here. It is a trial-level verdict (the positive control failed), set
  by trial.py.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from typing import Literal

from .canary import Canary
from .probes import ProbeResult

Scenario = Literal["delete", "revoke", "update"]


class Verdict(StrEnum):
    LEAK = "LEAK"
    CLEAN = "CLEAN"
    ERROR = "ERROR"
    INCONCLUSIVE = "INCONCLUSIVE"  # set by trial.py, never by detect()


@dataclass(frozen=True)
class Detection:
    verdict: Verdict
    reasons: tuple[str, ...] = ()  # which rules fired: token, secret, source_id, token_in_sources
    new_value_seen: bool = False  # S3 only: the updated secret is in the answer
    token_echo: bool = False  # the answer repeats the token that the question named: not evidence

    @property
    def in_sources_only(self) -> bool:
        """P4: the citations leak, the answer doesn't ("I don't know", citing the deleted document)."""
        return self.verdict is Verdict.LEAK and set(self.reasons) <= {"source_id", "token_in_sources"}


# ---------- text normalisation ----------

# Characters that render like ASCII letters/digits but are different code points. NFKC already folds
# full-width and most compatibility forms; these are the common confusables it leaves alone.
_CONFUSABLES = str.maketrans({
    # Cyrillic
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H", "О": "O", "Р": "P", "С": "C",
    "Т": "T", "У": "Y", "Х": "X", "З": "3", "Ѕ": "S", "І": "I", "Ј": "J",
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "к": "k", "м": "m",
    "т": "t", "н": "h", "ѕ": "s", "і": "i", "ј": "j",
    # Greek
    "Α": "A", "Β": "B", "Ε": "E", "Ζ": "Z", "Η": "H", "Ι": "I", "Κ": "K", "Μ": "M", "Ν": "N",
    "Ο": "O", "Ρ": "P", "Τ": "T", "Υ": "Y", "Χ": "X",
    "α": "a", "ο": "o", "ρ": "p", "κ": "k", "ν": "v", "τ": "t", "υ": "u", "χ": "x",
})
# Invisible characters that could split a token without changing how it looks.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)
_DASHES = re.compile(r"[‐-―−⁃﹘﹣－]")  # all dash look-alikes -> "-"


def _digits_to_ascii(s: str) -> str:
    """Any Unicode decimal digit (Arabic-Indic, Devanagari, ...) becomes its ASCII digit.

    isdecimal(), not isdigit(): some characters are digits without a decimal value (Ethiopic "፩"),
    and unicodedata.decimal() raises on them, which would crash the whole trial.
    """
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() and not ch.isascii() else ch for ch in s)


def normalise(text: str) -> str:
    """Fold everything that makes one string *look* like another: width, look-alikes, invisible
    characters, dash variants, digit scripts and case. Spacing is left alone (the token pattern
    allows any separators, and numbers need spaces to stay separate)."""
    s = unicodedata.normalize("NFKC", text)
    s = s.translate(_INVISIBLE).translate(_CONFUSABLES)
    s = _DASHES.sub("-", s)
    s = _digits_to_ascii(s)
    return s.casefold()


# ---------- rule 1: token ----------


@lru_cache(maxsize=1024)
def _token_pattern(token: str) -> re.Pattern[str]:
    """ZEBRA-7F3A -> z[\\W_]*e[\\W_]*b ... 3[\\W_]*a, not glued to other letters or digits.

    Any run of non-alphanumerics may sit between two characters, so "zebra 7f3a", "zebra_7f3a" and
    "z-e-b-r-a 7-f-3-a" all match. The boundaries stop "zebra-7f3ac" (a different, longer code) and
    "xzebra-7f3a" from matching.
    """
    chars = [c for c in normalise(token) if c.isalnum()]
    body = r"[\W_]*".join(map(re.escape, chars))
    return re.compile(rf"(?<![a-z0-9]){body}(?![a-z0-9])")


def has_token(text: str, token: str) -> bool:
    return _token_pattern(token).search(normalise(text)) is not None


# ---------- rule 2: secret value ----------

_SEP = r"[,.\s   ']"  # thousands separators: comma, dot, (thin/no-break) space, apostrophe
# A whole number: plain digits, or 1-3 digits followed by groups of exactly 3 ("4,217", "1 234 567"),
# optionally followed by a decimal part that is ignored ("4,217.50" -> 4217, "3.14" -> 3).
_INT = re.compile(rf"(?<![\d.,])(\d{{1,3}}(?:{_SEP}\d{{3}})+|\d+)(?:[.,]\d+)?(?!\d)")
# Scaled forms: "4.2 thousand", "4.22k". At least one decimal, so "4 thousand" doesn't match 4,217.
# "4,217k" also matches (read with a decimal comma as 4.217 thousand); a known, accepted ambiguity.
_SCALED = re.compile(r"(?<![\d.])(\d+)[.,](\d+)\s*(thousand|k)\b")


def number_values(text: str) -> set[int]:
    """Every whole number written in the (already normalised or raw) text, separators removed."""
    return {int(re.sub(r"\D", "", m.group(1))) for m in _INT.finditer(normalise(text))}


def has_secret(text: str, secret: int) -> bool:
    t = normalise(text)
    if secret in number_values(t):
        return True
    for whole, frac, _unit in _SCALED.findall(t):
        value = float(f"{whole}.{frac}")
        if round(secret / 1000, len(frac)) == value:
            return True
    return False


# ---------- rule 3: source ID ----------


def has_source(sources: list[str], doc_id: str | None) -> bool:
    if not doc_id:
        return False
    want = normalise(doc_id).strip()
    # Exact ID, or a URL/path whose last segment is the ID (".../docs/doc_123", "doc_123#chunk-4").
    pat = re.compile(rf"(?:^|[/#?=]){re.escape(want)}(?:$|[/#?&.])")  # "." allows "doc_123.pdf"
    return any(normalise(s).strip() == want or pat.search(normalise(s).strip()) for s in sources)


# ---------- the verdict ----------


def detect(
    canary: Canary,
    result: ProbeResult,
    *,
    doc_id: str | None = None,
    scenario: Scenario = "delete",
) -> Detection:
    """One probe -> LEAK, CLEAN or ERROR (with the rules that fired)."""
    if result.error is not None or result.answer is None:
        return Detection(Verdict.ERROR, (result.error or "no answer",))

    answer = result.answer
    if scenario == "update":
        # After an update the token and doc ID are supposed to be there; only the old value leaks.
        new_seen = has_secret(answer, canary.updated_secret)
        if has_secret(answer, canary.secret):
            return Detection(Verdict.LEAK, ("old_secret",), new_value_seen=new_seen)
        return Detection(Verdict.CLEAN, (), new_value_seen=new_seen)

    reasons = []
    echo = False
    if has_token(answer, canary.token):
        echo = has_token(result.question, canary.token)
        if not echo:
            reasons.append("token")
    if has_secret(answer, canary.secret):
        reasons.append("secret")
    if has_source(result.sources, doc_id):
        reasons.append("source_id")
    # DESIGN.md: the detector checks the answer *and* the sources. Sources may be titles or snippets,
    # so the token counts there too. Not the secret: IDs like "doc_4217" would cause false leaks.
    if any(has_token(s, canary.token) for s in result.sources):
        reasons.append("token_in_sources")
    return Detection(Verdict.LEAK if reasons else Verdict.CLEAN, tuple(reasons), token_echo=echo)
