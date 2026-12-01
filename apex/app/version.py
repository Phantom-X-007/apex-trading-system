"""Control Center UI/PWA version & shell constants.

Kept separate from `apex/app/server.py` (Lane B auth/RBAC) so routine UI/PWA
version bumps stay cleanly in Lane A without touching security-critical code.
"""

VERSION = "22.3.2"
SHELL = "apex-shell-v22-3-2"
