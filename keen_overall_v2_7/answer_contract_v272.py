#!/usr/bin/env python3
"""v2.7.2 entry point: Answer Contract Resolver + Answer-First + SQL Realizer."""

from __future__ import annotations

import sys

from keen_overall_v2_7.answer_first_v271 import main


if __name__ == "__main__":
    if "--answer-contract-v272" not in sys.argv:
        sys.argv.append("--answer-contract-v272")
    main()
