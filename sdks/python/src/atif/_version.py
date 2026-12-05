"""Package version constant for ``atif``.

``uv_build`` requires a static ``version`` field in ``pyproject.toml``; parity
between ``__version__`` and ``importlib.metadata.version("atif")`` is enforced
by ``tests/test_import.py``.
"""

__version__ = "2.0.0.dev0"
