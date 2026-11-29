#!/usr/bin/env python3
"""Точка входа для Bothost: публикатор работает в цикле."""

import sys

from poster import main

if __name__ == "__main__":
    print("AI channel bot: start", flush=True)
    sys.argv = ["poster.py", "--loop", "600"]
    main()
