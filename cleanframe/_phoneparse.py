"""Phone-number text normalisation, shared by the executor and generated code.

Like :mod:`cleanframe._numparse`, this file is self-contained (``re`` and ``numpy`` only)
because :mod:`cleanframe.codegen` embeds its source verbatim into exported pandas.
"""

from __future__ import annotations

import re

import numpy as np

#: A trailing extension is not part of the number; fusing it corrupts both.
_PHONE_EXT_RE = re.compile(r"[\s,;]*(?:ext|extn|x|#)\.?\s*\d+\s*$", re.IGNORECASE)
#: ``+44 (0)20 ...``: the bracketed trunk zero is dialled only inside the country.
_TRUNK_ZERO_RE = re.compile(r"^(\s*(?:\+|00)\s*\d{1,3}[\s.\-]*)\(\s*0\s*\)")
_TWO_NUMBERS_RE = re.compile(r"[/;,|&\n]|\bor\b", re.IGNORECASE)
#: Digits in a national number, for country codes where that is one fixed length. It tells
#: a local number that happens to start with the country code (``9123456789`` in India)
#: from one that already carries it (``919123456789``).
_NATIONAL_DIGITS = {
    "1": 10, "7": 10, "27": 9, "33": 9, "34": 9, "44": 10, "45": 8, "47": 8, "48": 9,
    "52": 10, "61": 9, "63": 10, "65": 8, "66": 9, "86": 11, "90": 10, "91": 10, "92": 10,
    "94": 9, "234": 10, "254": 9, "351": 9, "880": 10, "966": 9, "971": 9,
}


def phone_text(value):
    """Stringify a phone cell without inventing digits.

    A phone column holding one blank cell is read as float64, and ``str(9876543210.0)``
    would append a spurious trailing zero once the dot is stripped. ``Decimal`` does the same.
    """
    if not isinstance(value, str):
        try:
            whole = int(value)
            if whole == value:
                return str(whole)
        except (TypeError, ValueError, OverflowError):
            pass
    return str(value)


def normalize_phone_text(value, default_cc=None):
    """One non-missing phone cell -> ``+<digits>`` / ``<digits>``, or NaN when it has none."""
    if isinstance(value, bool):
        return np.nan
    s = phone_text(value)
    if s.isascii() and s.isdecimal():
        digits = s  # the usual cell: nothing to take apart
    else:
        s = _PHONE_EXT_RE.sub("", s)
        if _TWO_NUMBERS_RE.search(s) and (
            sum(len(re.sub(r"\D", "", part)) >= 6 for part in _TWO_NUMBERS_RE.split(s)) > 1
        ):
            return np.nan  # two numbers in one cell: joining their digits makes a third one
        if "(" in s:
            s = _TRUNK_ZERO_RE.sub(r"\1", s)
        digits = re.sub(r"\D", "", s)
    if not digits:
        return np.nan
    if s.strip().startswith("+"):
        return "+" + digits
    if digits.startswith("00"):
        # International call prefix: 0044 20 7946 0958 is +44 20 7946 0958, whatever
        # the default country code is.
        return "+" + digits[2:] if digits[2:] else np.nan
    if default_cc:
        cc = re.sub(r"\D", "", str(default_cc))
        if cc and digits.startswith(cc) and len(digits) != _NATIONAL_DIGITS.get(cc):
            return "+" + digits
        local = digits.lstrip("0")
        if len(local) < 7:
            return digits  # too short to be a phone number: never invent a country code
        return "+" + cc + local
    return digits
