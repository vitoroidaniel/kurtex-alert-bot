"""Deprecated compatibility entry point. The application is composed in api.app."""
import importlib
import logging
import sys

_implementation = importlib.import_module("api.app")

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    _implementation.run_api_server()
else:
    sys.modules[__name__] = _implementation
