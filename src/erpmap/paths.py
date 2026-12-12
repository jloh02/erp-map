"""Repository-root paths for the local data/asset workflow.

Resolves from a source checkout or an editable install (``pip install -e .``).
A wheel installed into site-packages has no repository around it; the
pipeline tools that read or write repo-local paths require a checkout.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
