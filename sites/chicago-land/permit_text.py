"""Remove telephone contacts from permit narratives at public export time."""
import re


REDACTION = "[phone redacted]"
SEPARATOR = r"[\s.\-/\u2010-\u2015]"
# A run of seven digits followed by a year can be two construction references.
# A country code is separated, or attached to a full number or formatted area code.
COUNTRY = rf"(?:\+?1(?:{SEPARATOR}|(?=\(|\d{{10}}(?!\d)|[2-9]\d{{2}}{SEPARATOR})))?"
EXTENSION = r"(?:\s*(?:ext(?:ension)?\.?|x)\s*[:.#-]?\s*\d{1,8}\b)?"
PHONE = re.compile(
    rf"(?<!\d)(?<!\d-){COUNTRY}"
    rf"(?:\(\s*[2-9]\d{{2}}\s*\)\s*|[2-9]\d{{2}}){SEPARATOR}?"
    rf"[2-9]\d{{2}}{SEPARATOR}?\d{{4}}(?!\d){EXTENSION}", re.IGNORECASE,
)
LOCAL_PHONE = re.compile(
    rf"(?P<label>\b(?:phone|telephone|tel\.?|fax|cell|call|text|contact)"
    rf"(?:\s+(?:number|no\.?|at))?\s*[:#.=\-]?\s*)"
    rf"[2-9]\d{{2}}{SEPARATOR}?\d{{4}}(?!\d){EXTENSION}", re.IGNORECASE,
)
REFERENCE_LABEL = re.compile(
    r"\b(?:permit|parcel|pin|serial|model|job|project|account|tag|license|application|bacp|land trust)"
    r"\s*(?:number|no\.?)?\s*[:#-]?\s*$", re.IGNORECASE,
)


def public_permit_description(text):
    if not text:
        return text

    def replace(match):
        # Unformatted references can have the same length as a telephone number.
        if match[0].isdigit() and (REFERENCE_LABEL.search(text[:match.start()]) or
                                   re.match(r"\s+job\s+#?\s*\d", text[match.end():], re.IGNORECASE)):
            return match[0]
        return REDACTION

    return LOCAL_PHONE.sub(r"\g<label>" + REDACTION, PHONE.sub(replace, text))
