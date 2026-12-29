#!/usr/bin/env python3
"""v2.7.3 entry point: Answer Contract + explicit deliverable-scope resolution."""

from __future__ import annotations

import sys

from keen_overall_v2_7.answer_first_v271 import main


if __name__ == "__main__":
    for flag in ("--answer-contract-v272", "--deliverable-scope-v273"):
        if flag not in sys.argv:
            sys.argv.append(flag)
    main()
