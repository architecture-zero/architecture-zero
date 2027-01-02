"""az_core: the modules every Architecture Zero backend shares, in one place.

Each backend pins one released version (its backend/requirements-core.txt: the
release's wheel and that wheel's sha256) instead of carrying its own copy, so
a fix to one of these modules is one change here and a version bump there.

The modules run inside a backend and use some of that backend's own modules
by name. host_contract.HOST lists every one, and host_contract.check() proves
a backend offers them all.
"""

__version__ = "1.11.0"
