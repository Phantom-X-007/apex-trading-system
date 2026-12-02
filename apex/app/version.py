"""Control Center UI/PWA version & shell constants.

Kept separate from `apex/app/server.py` (Lane B auth/RBAC) so routine UI/PWA
version bumps stay cleanly in Lane A without touching security-critical code.
"""

VERSION = "23.0.0"
SHELL = "apex-shell-v23-0-0"
