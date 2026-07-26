"""Turning a salon's name into its public URL slug.

The slug is what appears in ``/{slug}`` on the booking page and in the sign-in
payload, so it has to be stable, lowercase, and free of anything that would need
percent-encoding.

**Turkish is transliterated explicitly, not stripped.** Unicode NFKD followed by
an ASCII filter is the usual trick and it mangles exactly the characters this
domain is full of: ``ı`` and ``İ`` carry no combining accent to decompose, and
``ğ``/``ş`` would survive NFKD only to be dropped by the ASCII filter — turning
"Şişli Güzellik" into "isli-uzellik". The table below is short, and it is correct.
"""

from __future__ import annotations

import re
import secrets
import unicodedata
from typing import Final

MAX_SLUG_LENGTH: Final = 63
"""Matches ``businesses.slug``, and one DNS label — slugs may become subdomains."""

MAX_COLLISION_ATTEMPTS: Final = 25
"""How many numbered suffixes to try before falling back to a random one.

A salon name shared by twenty-five businesses is a chain, and "chain-26" is a
worse slug than a short random suffix anyway.
"""

_RANDOM_SUFFIX_BYTES: Final = 3

_TURKISH: Final[dict[str, str]] = {
    "ı": "i",
    "İ": "i",
    "i": "i",
    "I": "i",
    "ş": "s",
    "Ş": "s",
    "ğ": "g",
    "Ğ": "g",
    "ü": "u",
    "Ü": "u",
    "ö": "o",
    "Ö": "o",
    "ç": "c",
    "Ç": "c",
}
"""Dotted and dotless i are both mapped to plain ``i``.

That deliberately loses a distinction Turkish considers meaningful. It is the
right call for a URL: the two are visually near-identical in most fonts, so
keeping them apart would produce slugs that are impossible to read out over the
phone or type from a business card.
"""

_SEPARATORS = re.compile(r"[\s_]+")
_DISALLOWED = re.compile(r"[^a-z0-9-]+")
_RUNS = re.compile(r"-{2,}")

FALLBACK_SLUG: Final = "salon"
"""Used when a name transliterates to nothing at all — an emoji-only name, say."""


def slugify(name: str) -> str:
    """Reduce ``name`` to a URL-safe slug.

    Always returns a non-empty string of at most :data:`MAX_SLUG_LENGTH`
    characters, matching ``^[a-z0-9][a-z0-9-]*$``.
    """
    transliterated = "".join(_TURKISH.get(character, character) for character in name)
    # NFKD still earns its place for the accents it *can* decompose (é, ñ, å);
    # the table above has already handled the ones it cannot.
    decomposed = unicodedata.normalize("NFKD", transliterated)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))

    slug = _SEPARATORS.sub("-", stripped.strip().lower())
    slug = _DISALLOWED.sub("", slug)
    slug = _RUNS.sub("-", slug).strip("-")[:MAX_SLUG_LENGTH].strip("-")

    return slug or FALLBACK_SLUG


def numbered_variant(base: str, attempt: int) -> str:
    """Return ``base-{attempt}``, trimming ``base`` so the result still fits.

    The suffix is what disambiguates, so it is the part that must survive
    truncation.
    """
    suffix = f"-{attempt}"
    return f"{base[: MAX_SLUG_LENGTH - len(suffix)].rstrip('-')}{suffix}"


def random_variant(base: str) -> str:
    """Return ``base`` with a short random suffix.

    The escape hatch for a base that is contended past
    :data:`MAX_COLLISION_ATTEMPTS`, and for losing an insert race: unlike a
    counter, it does not need to know what else exists.
    """
    suffix = f"-{secrets.token_hex(_RANDOM_SUFFIX_BYTES)}"
    return f"{base[: MAX_SLUG_LENGTH - len(suffix)].rstrip('-')}{suffix}"
