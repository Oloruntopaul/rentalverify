"""Phone-number normalisation for RentalVerify.

RentalVerify supports Nigerian numbers only (+234).  Any other country code
is rejected so that the system is not accidentally opened to non-Nigerian
registrations.

The algorithm is kept intentionally simple and mirrors the original inline
logic in ``app/routes/openwa.py`` so that the two are always in sync.
"""

import re
from typing import Optional


def normalize_phone_number(value: str) -> Optional[str]:
    """Return the E.164 representation of a Nigerian phone number.

    Returns ``None`` if the input cannot be mapped to a valid Nigerian number.

    Supported input formats
    -----------------------
    - ``08012345678``          → ``+2348012345678``
    - ``8012345678``           → ``+2348012345678``
    - ``2348012345678``        → ``+2348012345678``
    - ``+2348012345678``       → ``+2348012345678``
    - ``002348012345678``      → ``+2348012345678``
    - Numbers with spaces, dashes, parentheses, or dots are cleaned first.
    """
    if not value:
        return None

    # Strip common formatting characters.
    value = re.sub(r"[\s().\-]", "", value)

    # 00234... → +234...
    if value.startswith("00"):
        value = "+" + value[2:]

    if not value.startswith("+"):
        if value.startswith("234"):
            value = "+" + value
        elif value.startswith("0") and value[1:].isdigit():
            value = "+234" + value[1:]
        elif value.isdigit():
            # Bare 10-digit local number (e.g. 8012345678)
            value = "+234" + value

    # Must be +234 followed by exactly 10 digits (Nigerian mobile: 080x, 090x, 070x …)
    if not re.fullmatch(r"\+234\d{10}", value):
        return None

    return value


def phone_representations(norm: str) -> list[str]:
    """Return all common stored representations of an E.164 Nigerian number.

    Used to query the database for a phone stored in any legacy format without
    altering the stored value.

    Args:
        norm: A validated E.164 Nigerian number (e.g. ``+2348012345678``).

    Returns:
        A list of strings that all represent the same subscriber:
        - ``+2348012345678``
        - ``2348012345678``
        - ``08012345678``
    """
    # +2348012345678  → digits after the country code = 8012345678
    local_10 = norm[4:]          # 10 digits after +234
    return [
        norm,                    # +2348012345678
        norm.lstrip("+"),        # 2348012345678
        "0" + local_10,          # 08012345678
    ]
