"""Amounts of money as whole cents."""


def format_cents(cents: int) -> str:
    """Return ``cents`` as ``12.34``, with a leading ``-`` when negative."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"cents must be an int, not {type(cents).__name__}")
    whole, part = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{whole}.{part:02d}"
