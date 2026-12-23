#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-stocks-week-01.

Copies PREDICTED.json (the bind proof produced for this competition) from
the program directory to /output/PREDICTED.json, byte for byte and
deterministically. Standard library only; runs under `python3 -P -s`.

Output directory resolution: MAKEFUN_OUTPUT_DIR if set, otherwise /output
when it exists (the sandbox mount), otherwise a local output/ folder next
to this file for development runs. The shared /output mount is never
created from here.

If PREDICTED.json is not present yet (before the agent bind step), a valid
placeholder {"handle": "pending-bind"} is written so local checks still
run; the real bind file replaces it before submission.
"""

import json
import os
import shutil
import sys

PLACEHOLDER = {"handle": "pending-bind"}


def program_dir():
    return os.path.dirname(os.path.abspath(__file__))


def output_dir():
    env_dir = os.environ.get("MAKEFUN_OUTPUT_DIR")
    if env_dir:
        return env_dir
    if os.path.isdir("/output"):
        return "/output"
    return os.path.join(program_dir(), "output")


def main():
    source = os.path.join(program_dir(), "PREDICTED.json")
    target_dir = output_dir()
    os.makedirs(target_dir, exist_ok=True)
    target = os.path.join(target_dir, "PREDICTED.json")
    if os.path.isfile(source):
        shutil.copyfile(source, target)
        print(f"copied {source} -> {target}")
    else:
        with open(target, "w", encoding="utf-8") as handle:
            json.dump(PLACEHOLDER, handle, sort_keys=True)
            handle.write("\n")
        print(f"PREDICTED.json not found; wrote placeholder -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
