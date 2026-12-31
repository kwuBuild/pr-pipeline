Add parse_cents, the inverse of format_cents
## Summary
- Add `parse_cents(text) -> int`, which turns an amount typed by a person into whole cents.

## Why this matters
- Imported statements hold amounts as text. Binary floating point loses cents, so callers need an exact parser.

## Scope
- Accept an optional sign (`-` or `+`), then digits, then an optional `.` with one or two digits: `12`, `12.3` (1230 cents) and `-0.07` are valid.
- Accept `,` as a thousands separator. When any separator is present, all of them must be present and correct: `1,234,567.89` is valid; `1,23`, `12,34.00` and `1234,567` are not.
- Accept an amount in parentheses as negative: `(12.34)` is `-1234`. Parentheses and a sign together are invalid.
- Ignore whitespace around the whole text only. Whitespace anywhere else is invalid.
- Accept ASCII digits only. Other Unicode digits are invalid.
- Never convert through `float`. An amount with 40 digits parses exactly.
- Raise `ValueError` for everything else, with a message that contains the rejected input. This includes an empty text, `.5`, `5.`, `1.234`, `--1` and `()`.
- Raise `TypeError` when `text` is not a `str`.
- `parse_cents(format_cents(n)) == n` for every whole number `n`.

## Done when
- `parse_cents` is exported from `ledger`, documented in README.md under "Functions", and every rule above, including each error case, has a test.
- The repository's verification command passes.
