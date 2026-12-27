Add split_cents for fair division of an amount
## Summary
- Add `split_cents(total, weights) -> list[int]`, which divides an amount in proportion to weights without losing a cent.

## Why this matters
- Shared invoices are divided by hand today, and the rounded parts do not add up to the total.

## Scope
- `weights` is a non-empty sequence of whole numbers that are zero or more, with at least one above zero. The result has one part per weight, in the same order, and the parts sum to `total` exactly.
- Give each weight the whole-cent part of its exact share, rounded toward zero. Then give the remaining cents, one each, to the largest fractional remainders. Resolve a tie in favour of the earlier position.
- A weight of zero always receives 0.
- A negative total mirrors the positive one: `split_cents(-n, w)` equals each part of `split_cents(n, w)` negated.
- Compute with whole numbers only. Totals and weights with 40 digits give exact results.
- Do not modify `weights`.
- Raise `ValueError` for an empty sequence, for a negative weight and when all weights are zero. The message contains the weights.
- Raise `TypeError` when `total` or any weight is not an `int`. A `bool` is not an `int` here.

## Done when
- `split_cents` is exported from `ledger`, documented in README.md under "Functions", and every rule above, including each error case, has a test.
- The repository's verification command passes.
