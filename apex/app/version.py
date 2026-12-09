"""Control Center UI/PWA version & shell constants.

Kept separate from `apex/app/server.py` (Lane B auth/RBAC) so routine UI/PWA
version bumps stay cleanly in Lane A without touching security-critical code.
"""

VERSION = "26.10.2"
SHELL = "apex-shell-v26-10-2"
