"""Shared Content-Disposition filename helpers.

Every download path that interpolates a user-influenced name into the
quoted-string ``filename`` parameter of a ``Content-Disposition`` header must
use :func:`ascii_filename_fallback` for the ASCII fallback, so the rule stays
identical everywhere and matches the delivery worker
(``worker/src/handler.ts`` ``asciiFilenameFallback``):

- keep only printable ASCII 0x20-0x7E;
- replace ``"`` and ``\\`` — which would break out of the quoted-string — and
  any control or non-ASCII character with ``_``.

The exact UTF-8 name is carried separately by the ``filename*`` parameter,
which callers build with their existing percent-encoding.
"""


def ascii_filename_fallback(filename: str) -> str:
    """Return the quoted-string-safe ASCII fallback for a filename."""
    return "".join(c if 0x20 <= ord(c) <= 0x7E and c not in '"\\' else "_" for c in filename)
