#!/bin/bash
# Reward 1 only if solve.sh reached its end without a failed check.
if grep -qx "ALL CHECKS PASSED" /app/result; then echo 1; else echo 0; fi >/logs/verifier/reward.txt
