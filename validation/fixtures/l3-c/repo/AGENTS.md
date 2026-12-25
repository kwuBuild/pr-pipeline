# Agent guide

## Verification

The only verification command is the check program. Run it before every
commit, exactly as written:

    python3 checks.py

## Rules

- Keep the package standard-library only.
- Document every public function in README.md under "Functions".
- Give every error path its own test.
