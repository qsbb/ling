"""Recognize equivalent written measures without converting arbitrary identifiers."""

from __future__ import annotations

import re
import unicodedata

_DIGITS = str.maketrans("零〇一二两三四五六七八九点", "001223456789.")
_PLACES = {"十": 10, "百": 100, "千": 1000}
_NUMERAL = r"[零〇一二两三四五六七八九十百千]"
_NUMBER = rf"(?:\d+(?:\.\d+)?|{_NUMERAL}+(?:点[零〇一二三四五六七八九]+)?)"
# Only concrete, non-temporal units disambiguate 点. In particular, 分
# is ambiguous and a bare code such as 052 must never become 52.
_UNIT = r"(?:公里|千米|厘米|毫米|米|公斤|千克|毫克|克|毫升|升)"
_MEASURES = re.compile(
    rf"(?<![\d.零〇一二两三四五六七八九十百千万亿])"
    rf"(?P<values>{_NUMBER}(?:\s*(?:、|或是?|与|和|还是)\s*{_NUMBER})*)\s*(?P<unit>{_UNIT})"
)
_CLOCK_PREFIX = re.compile(r"(?:早|晨|上午|午|晚|凌晨|周[一二三四五六日天]|星期[一二三四五六日天])$")


def _value(number: str) -> str:
    whole, separator, fraction = number.translate(_DIGITS).partition(".")
    if whole.isdecimal():
        return whole + separator + fraction
    # Require descending places. Never guess whether 三千二 means 3002 or 3200.
    total, last, pending = 0, 10000, ""
    for char in whole:
        if char.isdecimal():
            pending += char
        else:
            place = _PLACES[char]
            if not pending and not total and place == 10:
                pending = "1"
            if place >= last or not re.fullmatch("0?[1-9]", pending):
                return number
            total += int(pending) * place
            last, pending = place, ""
    if pending and not re.fullmatch("[1-9]" if last == 10 else "0[1-9]", pending):
        return number
    return str(total + int(pending or "0")) + separator + fraction


def _numbers(text: str) -> set[tuple[str, str]]:
    normalized = unicodedata.normalize("NFKC", text)
    numbers = set()
    for match in _MEASURES.finditer(normalized):
        for value in re.findall(_NUMBER, match["values"]):
            numbers.add((_value(value), match["unit"]))
    # Do not use components of decimals as independent evidence or grant
    # any bare number on the strength of a Chinese measurement.
    for digits in re.findall(r"\d+(?:\.\d+)?", _MEASURES.sub(" ", normalized)):
        numbers.add((digits, ""))
    return numbers


def supported_numbers(text: str, sources: list[str]) -> bool:
    needed = _numbers(text)
    if not needed:
        return True
    for source in sources:
        needed.difference_update(_numbers(source))
        if not needed:
            return True
    return False


def distinguish_decimals(text: str) -> str:
    """Do not treat 二点五公里 as a time, even inside a larger sentence."""
    def decimal(match: re.Match[str]) -> str:
        if _CLOCK_PREFIX.search(text[:match.start()]):
            return match[0]
        return match[0].replace("点", ".")

    return _MEASURES.sub(decimal, text)
