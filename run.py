#!/usr/bin/env python3
"""Convenience entrypoint: ``python3 run.py [host] [port]``.

The supported module entrypoint is ``python3 -m service`` (used by the
Docker image and Makefile); this thin wrapper lets operators start the API
directly from the repository root.
"""

from service.server import main

if __name__ == "__main__":
    raise SystemExit(main())
