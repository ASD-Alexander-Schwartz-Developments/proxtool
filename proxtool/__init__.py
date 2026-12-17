# Copyright 2026 A.S.D - Alexander Schwartz Developments
# SPDX-License-Identifier: Apache-2.0
"""proxtool: PC tool for ProxTit BLE tags (firmware 02.00.x) and the bench peer simulator."""
__version__ = "0.5.0"

# Build id (short commit) of a packaged build: packaging/proxtool.spec writes
# proxtool/_build.py. Empty when run from a source tree.
try:
    from ._build import BUILD
except ImportError:
    BUILD = ""
COPYRIGHT = "© 2026 A.S.D - Alexander Schwartz Developments"
LICENSE = "Apache License 2.0 (see LICENSE); the ASD name and logo are not licensed"
CONTACT = "info@asd-tech.com"
