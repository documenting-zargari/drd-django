"""
ArangoDB connections, one per database name, shared by the whole process.

Each language project has its own database (see ``projects.models.Project``).
The middleware picks the request's database and also sets ``current_db`` so
code that reaches the database through ``ArangoModel.db()`` (model helpers,
serializers) uses the same one. Outside a request (management commands)
``current_db`` is unset and ``ArangoModel.db()`` falls back to
``settings.ARANGO_DB_NAME``, so ``ARANGO_DB_NAME=<db> manage.py ...`` targets
another project's database.
"""

import logging
import threading
from contextvars import ContextVar

from arango import ArangoClient
from arango.http import DefaultHTTPClient
from django.conf import settings

logger = logging.getLogger(__name__)

current_db = ContextVar("arango_db", default=None)

_lock = threading.Lock()
_client = None
_dbs = {}

# Indexes ensured on every database the server connects to. Kept to the set
# the server has always ensured at startup; provisioning a new database adds
# the rest (projects.provision.EXTRA_INDEXES).
STARTUP_INDEXES = [
    ("SamplePhrases", ["phrase_ref"], False),
    ("Samples", ["sample_ref"], False),
    # Category / research-question hierarchy is expressed only by parent_id
    # (the IsParentCategory edge was dropped 2026-09-06); index it so subtree
    # lookups don't full-scan. `id` is what every category lookup filters on.
    ("Categories", ["parent_id"], False),
    ("Categories", ["id"], True),
]


def _get_client():
    global _client
    if _client is None:
        _client = ArangoClient(
            http_client=DefaultHTTPClient(retry_attempts=1),
            hosts=settings.ARANGO_HOST,
            request_timeout=5,
        )
    return _client


def ensure_indexes(db, indexes=STARTUP_INDEXES):
    for collection, fields, unique in indexes:
        try:
            db.collection(collection).add_persistent_index(fields=fields, unique=unique)
        except Exception as e:
            logger.warning(f"Could not ensure index {collection}{fields} on {db.name}: {e}")


def get_db(name):
    """The (cached) database handle for `name`; indexes are ensured once per
    process on first use. Raises on connection/authentication errors."""
    db = _dbs.get(name)
    if db is not None:
        return db
    with _lock:
        db = _dbs.get(name)
        if db is None:
            db = _get_client().db(
                name,
                username=settings.ARANGO_USERNAME,
                password=settings.ARANGO_PASSWORD,
                verify=True,
            )
            ensure_indexes(db)
            _dbs[name] = db
    return db


def forget(name):
    """Drop the cached handle for `name` (after its database was deleted)."""
    with _lock:
        _dbs.pop(name, None)


def reset():
    """Forget all cached handles (tests)."""
    global _client
    with _lock:
        _dbs.clear()
        _client = None
