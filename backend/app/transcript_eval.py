"""Conservative Hinglish and English transcript evaluator for PourHold.

Parses self-corrected hold requests (e.g., "Dono load rok do--nahi, first truck aa raha hai.
Sirf second load hold karo") and strictly validates explicit confirmations while failing closed
on negation, vagueness, hesitation, ambiguity, or target mismatch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

IntentStatus = Literal[
    "HOLD_SPECIFIED",
    "NEGATED",
    "VAGUE_OR_NO_ACTION",
    "AMBIGUOUS_LOAD",
    "MULTIPLE_LOADS_UNCORRECTED",
    "AMBIGUOUS_ORDER",
]

_ORDER_RE = re.compile(r"\brmc[-_\s]*(\d{2,6})\b", re.IGNORECASE)
_ORDER_PREFIX_RE = re.compile(r"(?<!\w)(?:r[ .]*m[ .]*c|आर[ .]*एम[ .]*सी)(?=[^\w]|\d|$)\.?", re.IGNORECASE)
_SPOKEN_DIGITS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9", "शून्य": "0", "जीरो": "0", "ज़ीरो": "0", "एक": "1",
    "दो": "2", "तीन": "3", "चार": "4", "पाँच": "5", "पांच": "5", "छह": "6", "सात": "7",
    "आठ": "8", "नौ": "9",
}
_DIGIT_TOKEN = r"(?:[0-9]|" + "|".join(_SPOKEN_DIGITS) + r")(?![\w\u0900-\u097f])"
_ORDER_DIGITS_RE = re.compile(rf"\bRMC[-_\s]+({_DIGIT_TOKEN}(?:[ .-]+{_DIGIT_TOKEN}){{1,5}})"
                              rf"(?![ .-]+{_DIGIT_TOKEN})", re.IGNORECASE)
_TEENS = dict(zip(
    "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(), range(10, 20), strict=True
))
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10), strict=True))
_CARDINAL_ORDER_RE = re.compile(
    rf"\bRMC[-_\s]+({_DIGIT_TOKEN})\s+(?:hundred(?:\s+and)?\s+)?"
    rf"([1-9][0-9]|{'|'.join(_TEENS)}|{'|'.join(_TENS)})\b(?:[ -]+({_DIGIT_TOKEN}))?", re.IGNORECASE
)
_NAMED_LOAD_RE = re.compile(r"\b(load|l)\s*[- ]?\s*(?:number\s+)?(one|two|एक|दो)(?![\w\u0900-\u097f])", re.I)
_STT_LOAD_PERIOD_RE = re.compile(
    r"\b(load)\.\s+(?=(?:one|two|first|second|[12])\s+(?:of|for|on)\s+(?:order\s+)?rmc[-_\s]*\d{2,6}\b)",
    re.I,
)
_HOLD_CONDITION_RE = re.compile(
    r"(?<![\w\u0900-\u097f])(?:if|unless|until|in\s+case|agar|yadi|jab\s+tak|अगर|यदि|जब\s+तक)"
    r"(?![\w\u0900-\u097f])", re.IGNORECASE,
)

_CORRECTION_SPLIT_RE = re.compile(
    r"(?:—|--|\.\s*|!\s*|\?\s*|;\s*|\n+|,\s*(?=(?:nahi|no|wait|ruko|sorry|actually|matlab|instead|balki)\b)|(?<=\s)-(?=\s*(?:nahi|no|wait|ruko|sorry|actually|matlab|instead|balki)\b))",
    re.IGNORECASE,
)

_CORRECTION_PREFIX_RE = re.compile(
    r"^\s*(?:nahi|na|no|wait|ruko|sorry|actually|matlab|instead|balki|correction)\b[\s,:-]*",
    re.IGNORECASE,
)

_HOLD_VERBS = (
    "hold",
    "rok",
    "roko",
    "rokna",
    "rokiye",
    "stop",
    "pause",
    "delay karo",
    "delay kardo",
    "band karo",
    "band kardo",
    "rukwa",
)

_GLOBAL_NEGATION_PHRASES = (
    "mat karo",
    "mat kardo",
    "mat roko",
    "mat rok",
    "nahi chahiye",
    "nahi karna",
    "hold nahi",
    "hold mat kar",
    "rokna nahi",
    "rehne do",
    "rehne de",
    "rehnedo",
    "chhod do",
    "cancel",
    "don't hold",
    "dont hold",
    "do not hold",
    "don't stop",
    "dont stop",
    "do not stop",
    "no hold",
    "abort",
    "forget it",
    "sab aane do",
    "dono aane do",
    "kuch hold mat",
    "kuch mat",
    "nothing to hold",
)

_VAGUE_OR_HEDGE_PHRASES = (
    "dekh lenge",
    "dekhte hain",
    "dekhte hai",
    "baad mein",
    "baad me",
    "shayad",
    "maybe",
    "not sure",
    "pata nahi",
    "soch ke",
    "sochta",
    "later",
    "think about",
    "batata hoon",
    "batata hu",
    "confirm nahi",
    "check kar raha",
    "just checking",
)

_AMBIGUOUS_LOAD_PHRASES = (
    "ek load",
    "koi ek",
    "koi bhi",
    "any load",
    "a load",
    "one load",
    "one of the loads",
    "some load",
)

_KEEP_FIRST_PHRASES = (
    "first truck aa raha",
    "first aa raha",
    "first load aa raha",
    "pehla truck aa raha",
    "pehla aa raha",
    "first aane do",
    "pehla aane do",
    "let first come",
    "keep first",
    "first en route",
    "first truck en route",
)

_KEEP_SECOND_PHRASES = (
    "second truck aa raha",
    "second aa raha",
    "second aane do",
    "doosra aane do",
    "dusra aane do",
    "let second come",
    "keep second",
)

_CONFIRM_NEGATION_RE = re.compile(
    r"\b(?:nahi|naa|mat|cancel|rehne\s+do|rehnedo|chhod\s+do|abort|stop|don't|dont|do\s+not|never|no|na)\b",
    re.IGNORECASE,
)

_CONFIRM_AFFIRMATIVE_PHRASES = (
    "haan",
    "haanji",
    "haan ji",
    "hanji",
    "han",
    "yes",
    "yeah",
    "yep",
    "confirm",
    "confirmed",
    "bilkul",
    "pakka",
    "theek hai",
    "thik hai",
    "ok",
    "okay",
    "proceed",
    "go ahead",
    "do it",
    "sahi hai",
)


@dataclass(frozen=True)
class HoldIntentResult:
    status: IntentStatus
    order_id_mention: str | None = None
    site_mention: str | None = None
    target_load_seq: int | None = None
    target_load_id_mention: str | None = None
    correction_detected: bool = False
    superseded_phrase: str | None = None
    keep_first_en_route: bool = False
    normalized_summary: str = ""
    reason_detail: str = ""


@dataclass(frozen=True)
class ConfirmationEvalResult:
    confirmed: bool
    reason_code: str
    message: str


_DEVANAGARI_TERMS = {
    "दोनों": "dono",
    "दोनो": "dono",
    "लोड": "load",
    "लोड़": "load",
    "एल": "l",
    "नंबर": "number",
    "नम्बर": "number",
    "वन": "one",
    "टू": "two",
    "रोक": "rok",
    "रोको": "roko",
    "नहीं": "nahi",
    "नही": "nahi",
    "सिर्फ": "sirf",
    "सिर्फ़": "sirf",
    "केवल": "sirf",
    "सेकंड": "second",
    "दूसरा": "second",
    "दूसरे": "second",
    "फर्स्ट": "first",
    "पहला": "first",
    "पहले": "first",
    "होल्ड": "hold",
    "करो": "karo",
    "मत": "mat",
    "रद्द": "cancel",
    "कैंसल": "cancel",
    "कैंसिल": "cancel",
    "हाँ": "haan",
    "हां": "haan",
    "कन्फर्म": "confirm",
}
_DEVANAGARI_TERMS_RE = re.compile(
    r"(?<![\w\u0900-\u097f])(?:"
    + "|".join(re.escape(term) for term in _DEVANAGARI_TERMS)
    + r")(?![\w\u0900-\u097f])"
)


def _normalize_text(text: str) -> str:
    text = text.translate(str.maketrans("०१२३४५६७८९।॥", "0123456789.."))
    text = _ORDER_PREFIX_RE.sub("RMC", text)
    def cardinal_order(match: re.Match[str]) -> str:
        hundreds, tail, units = (value.lower() if value else None for value in match.groups())
        assert hundreds and tail
        prefix = _SPOKEN_DIGITS.get(hundreds, hundreds)
        if units is not None and tail not in _TENS:
            return match[0]
        number = int(tail) if tail.isdecimal() else _TEENS.get(tail, _TENS.get(tail, 0))
        return f"RMC-{prefix}{number + int(_SPOKEN_DIGITS.get(units, units) or 0):02d}"

    text = _CARDINAL_ORDER_RE.sub(cardinal_order, text)
    text = _ORDER_DIGITS_RE.sub(
        lambda match: "RMC-" + "".join(_SPOKEN_DIGITS.get(part, part)
                                        for part in re.split(r"[ .-]+", match[1].lower())), text
    )
    text = _DEVANAGARI_TERMS_RE.sub(lambda match: _DEVANAGARI_TERMS[match.group()], text)
    text = _STT_LOAD_PERIOD_RE.sub(r"\1 ", text)
    text = _NAMED_LOAD_RE.sub(lambda match: f"{match[1]} {_SPOKEN_DIGITS[match[2].lower()]}", text)
    return re.sub(r"\s+", " ", text.strip())


def _extract_order_id(text: str) -> str | None:
    match = _ORDER_RE.search(text)
    if not match:
        return None
    return f"RMC-{match.group(1)}"


def spoken_order_id(utterance: str) -> str | None:
    numbers = set(_ORDER_RE.findall(_normalize_text(utterance)))
    return f"RMC-{next(iter(numbers))}" if len(numbers) == 1 else None


def order_clarification_answer(utterance: str) -> str | None:
    text = _normalize_text(utterance).lower().strip(" .!,:")
    match = re.fullmatch(r"(?:order\s+)?(?:rmc[-_\s]*)?(\d{2,6})", text)
    return f"RMC-{match[1]}" if match else None


def load_clarification_answer(utterance: str) -> int | None:
    text = _CORRECTION_PREFIX_RE.sub("", _normalize_text(utterance).lower()).strip(" .!,:")
    match = re.fullmatch(r"(?:only\s+|sirf\s+)?(?:load\s*(?:number\s*)?|l\s*)?"
                         r"(1|2|one|two|first|second|pehla|doosra|एक|दो)(?:\s+load)?", text)
    if not match:
        return None
    return 1 if match[1] in {"1", "one", "first", "pehla", "एक"} else 2


def _extract_load_id(text: str) -> str | None:
    match = re.search(r"\brmc[-_\s]*(\d{2,6})[-_\s]*l\s*([12])\b", text, re.IGNORECASE)
    if not match:
        return None
    return f"RMC-{match.group(1)}-L{match.group(2)}"


def _extract_site_mention(text: str) -> str | None:
    lower = text.lower()
    if "tower b annex" in lower or "annex" in lower:
        return "Tower B Annex"
    if match := re.search(r"\btower\s+[a-z0-9]+\b", lower):
        return match.group().title()
    return None


def _has_hold_verb(text: str) -> bool:
    lower = text.lower()
    return any(re.search(rf"\b{re.escape(v)}\b", lower) for v in _HOLD_VERBS)


def mentions_hold_request(utterance: str) -> bool:
    return _has_hold_verb(_normalize_text(utterance))


def mentions_order_status(utterance: str) -> bool:
    text = _normalize_text(utterance).lower()
    if re.match(r"^(?:which loads? (?:can|could|may) (?:i|we) hold|which loads? can (?:still )?be held)\b", text):
        return True
    return not _has_hold_verb(text) and bool(re.search(
        r"\b(?:status|eta|where is|where are|what is happening|when will|kidhar)\b|कहाँ है|कहां है", text,
    ))


def asks_for_eta(utterance: str) -> bool:
    return bool(re.search(r"\b(?:eta|when will|arrival time|kab aa)\b|कब आए", utterance, re.IGNORECASE))


def _extract_seq_tokens(text: str) -> tuple[bool, bool, bool]:
    """Return (mentions_first, mentions_second, mentions_both) for hold intent."""
    lower = text.lower()
    mentions_both = bool(
        re.search(r"\b(?:dono|both|all\s+loads|sabhi|sab\s+load)\b", lower)
    )
    mentions_first = bool(
        re.search(r"\b(?:first|1st|load\s*(?:number\s*)?[- ]?1|l\s*1|pehla|pehle)\b", lower)
    )
    mentions_second = bool(
        re.search(r"\b(?:second|2nd|load\s*(?:number\s*)?[- ]?2|l\s*2|doosra|dusra|doosri|dusri)\b", lower)
    )
    return mentions_first, mentions_second, mentions_both


def evaluate_hold_request(utterance: str) -> HoldIntentResult:
    """Evaluate a Hinglish/English hold request conservatively."""
    clean = _normalize_text(utterance)
    lower = clean.lower()

    if not clean:
        return HoldIntentResult(
            status="VAGUE_OR_NO_ACTION",
            reason_detail="Empty utterance.",
        )

    order_mention = _extract_order_id(clean)
    load_id_mention = _extract_load_id(clean)
    site_mention = _extract_site_mention(clean)

    # Reject explicit hedges anywhere if no clear unconditional command overrides.
    if _HOLD_CONDITION_RE.search(clean) or any(phrase in lower for phrase in _VAGUE_OR_HEDGE_PHRASES):
        return HoldIntentResult(
            status="VAGUE_OR_NO_ACTION",
            order_id_mention=order_mention,
            site_mention=site_mention,
            reason_detail="Utterance is tentative or vague; no hold offer prepared.",
        )

    raw_clauses = [c.strip(" ,.-—") for c in _CORRECTION_SPLIT_RE.split(clean) if c.strip(" ,.-—")]

    # Walk clauses left-to-right to isolate self-corrections.
    active_clauses: list[str] = []
    superseded_clauses: list[str] = []
    correction_detected = False
    keep_first_en_route = any(p in lower for p in _KEEP_FIRST_PHRASES)

    for idx, clause in enumerate(raw_clauses):
        clause_lower = clause.lower()
        is_pivot = bool(_CORRECTION_PREFIX_RE.match(clause_lower))
        if is_pivot and idx > 0 and active_clauses:
            # Check if this pivot introduces a new positive instruction (in this or later clauses)
            remaining = " ".join(raw_clauses[idx:])
            rem_stripped = _CORRECTION_PREFIX_RE.sub("", remaining).strip()
            if _has_hold_verb(rem_stripped) and not any(
                neg in rem_stripped.lower() for neg in _GLOBAL_NEGATION_PHRASES
            ):
                correction_detected = True
                superseded_clauses.extend(active_clauses)
                curr_stripped = _CORRECTION_PREFIX_RE.sub("", clause).strip()
                active_clauses = [curr_stripped] if curr_stripped else []
                continue
        active_clauses.append(clause)

    # Re-join active portion cleanly
    if correction_detected:
        # Take all clauses from the last pivot onward
        active_text = " ".join(active_clauses)
    else:
        active_text = clean

    active_lower = active_text.lower()
    if correction_detected:
        order_mention = _extract_order_id(active_text) or order_mention
        load_id_mention = _extract_load_id(active_text)
        site_mention = _extract_site_mention(active_text) or site_mention
    if len(set(_ORDER_RE.findall(active_text))) > 1:
        return HoldIntentResult(
            status="AMBIGUOUS_ORDER",
            reason_detail="Multiple order IDs were spoken. Specify one order and one load.",
        )

    # Check global negation in active portion
    if any(neg in active_lower for neg in _GLOBAL_NEGATION_PHRASES):
        return HoldIntentResult(
            status="NEGATED",
            order_id_mention=order_mention,
            site_mention=site_mention,
            correction_detected=correction_detected,
            superseded_phrase="; ".join(superseded_clauses) if superseded_clauses else None,
            reason_detail="Caller negated or cancelled the hold request.",
        )

    # Pure "nahi" without any positive hold command after it
    if _CORRECTION_PREFIX_RE.match(active_lower) and not _has_hold_verb(
        _CORRECTION_PREFIX_RE.sub("", active_lower)
    ):
        return HoldIntentResult(
            status="NEGATED",
            order_id_mention=order_mention,
            site_mention=site_mention,
            reason_detail="Caller declined hold without specifying an alternate hold target.",
        )

    if not _has_hold_verb(active_text):
        return HoldIntentResult(
            status="VAGUE_OR_NO_ACTION",
            order_id_mention=order_mention,
            site_mention=site_mention,
            reason_detail="No actionable hold instruction detected.",
        )

    # Strip "first truck aa raha hai" / "keep first" clauses before checking which load to hold
    hold_clauses: list[str] = []
    for clause in active_clauses:
        cl = clause.lower()
        if any(p in cl for p in _KEEP_FIRST_PHRASES):
            keep_first_en_route = True
            # Only exclude if clause doesn't also ask to hold second
            if "second" not in cl and "2nd" not in cl and "doosra" not in cl and "dusra" not in cl:
                continue
        if any(p in cl for p in _KEEP_SECOND_PHRASES):
            if "first" not in cl and "1st" not in cl and "pehla" not in cl:
                continue
        hold_clauses.append(clause)

    hold_text = " ".join(hold_clauses) if hold_clauses else active_text
    hold_lower = hold_text.lower()

    if any(phrase in hold_lower for phrase in _AMBIGUOUS_LOAD_PHRASES):
        return HoldIntentResult(
            status="AMBIGUOUS_LOAD",
            order_id_mention=order_mention,
            site_mention=site_mention,
            reason_detail="Utterance asks to hold an unspecified load ('ek load' / 'any load').",
        )

    mentions_first, mentions_second, mentions_both = _extract_seq_tokens(hold_text)
    if load_id_mention:
        if load_id_mention.endswith("-L1"):
            mentions_first = True
        elif load_id_mention.endswith("-L2"):
            mentions_second = True

    if mentions_both or (mentions_first and mentions_second):
        return HoldIntentResult(
            status="MULTIPLE_LOADS_UNCORRECTED",
            order_id_mention=order_mention,
            site_mention=site_mention,
            reason_detail="Multiple loads requested without narrowing to an eligible single load.",
        )

    if mentions_second and not mentions_first:
        target_seq = 2
        summary = "Hold Load 2"
        if keep_first_en_route:
            summary += "; keep Load 1 en route"
        return HoldIntentResult(
            status="HOLD_SPECIFIED",
            order_id_mention=order_mention,
            site_mention=site_mention,
            target_load_seq=target_seq,
            target_load_id_mention=load_id_mention,
            correction_detected=correction_detected,
            superseded_phrase="; ".join(superseded_clauses) if superseded_clauses else None,
            keep_first_en_route=keep_first_en_route,
            normalized_summary=summary,
        )

    if mentions_first and not mentions_second:
        return HoldIntentResult(
            status="HOLD_SPECIFIED",
            order_id_mention=order_mention,
            site_mention=site_mention,
            target_load_seq=1,
            target_load_id_mention=load_id_mention,
            correction_detected=correction_detected,
            superseded_phrase="; ".join(superseded_clauses) if superseded_clauses else None,
            keep_first_en_route=False,
            normalized_summary="Hold Load 1",
        )

    # Has hold verb, not negated, not vague, but no specific load seq mentioned
    return HoldIntentResult(
        status="AMBIGUOUS_LOAD",
        order_id_mention=order_mention,
        site_mention=site_mention,
        reason_detail="Load number (Load 1 or Load 2) was not specified.",
    )


def evaluate_confirmation(
    transcript: str | None,
    *,
    explicit_confirm: bool,
    target_order_id: str,
    target_load_seq: int,
    target_site: str | None = None,
) -> ConfirmationEvalResult:
    """Conservatively decide whether a confirmation actually authorizes commit.

    Fails closed on any negation, vagueness, hedge, wrong order, or wrong load number.
    """
    if explicit_confirm and (transcript is None or not transcript.strip()):
        return ConfirmationEvalResult(
            confirmed=True,
            reason_code="EXPLICIT_CONFIRM",
            message="Explicit UI confirmation accepted.",
        )

    clean = _normalize_text(transcript or "")
    lower = clean.lower()

    if not clean:
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="EMPTY_CONFIRMATION",
            message="Empty confirmation transcript; load remains unchanged.",
        )

    # 1. Fail closed on uncertainty / hedges (e.g. "Haan dekh lenge")
    if _HOLD_CONDITION_RE.search(clean) or any(phrase in lower for phrase in _VAGUE_OR_HEDGE_PHRASES):
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="AMBIGUOUS_OR_VAGUE_CONFIRMATION",
            message="Tentative or vague confirmation ('dekh lenge' / 'maybe') cannot commit a hold.",
        )
    if "?" in clean or re.search(r"\b(?:or|ya)\b", lower):
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="AMBIGUOUS_OR_VAGUE_CONFIRMATION",
            message="Uncertain alternatives cannot confirm a hold.",
        )

    # 2. Fail closed on explicit negation (even if "haan" appears earlier)
    if _CONFIRM_NEGATION_RE.search(lower) or any(
        neg in lower for neg in _GLOBAL_NEGATION_PHRASES
    ):
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="NEGATED_CONFIRMATION",
            message="Confirmation contained a negation or cancellation.",
        )

    # 3. Fail closed if a different order ID is mentioned
    mentioned_orders = {f"RMC-{match}" for match in _ORDER_RE.findall(clean)}
    if mentioned_orders - {target_order_id.upper()}:
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="TARGET_MISMATCH",
            message=f"Confirmation mentioned a different order. Expected {target_order_id}.",
        )
    mentioned_site = _extract_site_mention(clean)
    if target_site and mentioned_site and mentioned_site.casefold() != target_site.casefold():
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="TARGET_MISMATCH",
            message=f"Confirmation mentioned a different site. Expected {target_site}.",
        )

    # 4. Fail closed if wrong load or "both" is mentioned
    # Strip benign "first aa raha hai" / "first en route" if accompanied by "sirf second"
    check_text = lower
    for phrase in _KEEP_FIRST_PHRASES:
        check_text = check_text.replace(phrase, " ")
    mentions_first, mentions_second, mentions_both = _extract_seq_tokens(check_text)

    if mentions_both:
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="TARGET_MISMATCH",
            message="Confirmation mentioned holding both loads instead of the single proposed load.",
        )
    if target_load_seq == 2 and mentions_first:
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="TARGET_MISMATCH",
            message="Confirmation mentioned Load 1, but the pending offer is for Load 2.",
        )
    if target_load_seq == 1 and mentions_second:
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="TARGET_MISMATCH",
            message="Confirmation mentioned Load 2, but the pending offer is for Load 1.",
        )

    # 5. Require explicit affirmative phrase
    has_affirmative = any(
        re.search(rf"\b{re.escape(p)}\b", lower)
        for p in _CONFIRM_AFFIRMATIVE_PHRASES
    )
    mentions_target = mentions_first if target_load_seq == 1 else mentions_second
    if not has_affirmative or not mentions_target:
        return ConfirmationEvalResult(
            confirmed=False,
            reason_code="AMBIGUOUS_OR_VAGUE_CONFIRMATION",
            message="Confirm the proposed load by number, for example 'Haan, sirf second'.",
        )

    return ConfirmationEvalResult(
        confirmed=True,
        reason_code="AFFIRMATIVE_CONFIRM",
        message="Conservative affirmative confirmation verified.",
    )
