"""iris-mail: read-only Gmail and Proton Mail access for Iris.

Standard library only. Nothing in this package can send, delete, move or
mark mail; the guards that enforce that live in `gmail_api` (GET allowlist)
and `proton` (EXAMINE and BODY.PEEK only).
"""

__version__ = "0.1.0"
