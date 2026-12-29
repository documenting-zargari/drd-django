"""
Create the ArangoDB database of a new language project: the same collections,
indexes and search views as the Romani database, plus the root category.
Idempotent: running it again on an existing database only adds what's missing.
"""

from arango import ArangoClient
from django.conf import settings

from data.management.commands.ensure_search_views import ensure_search_views
from roma.arango import STARTUP_INDEXES, ensure_indexes

COLLECTIONS = [
    "Answers",
    "Categories",
    "CategoryEdits",
    "ImportBatches",
    "MasterPhrases",
    "Meta",
    "SamplePhrases",
    "Samples",
    "Sources",
    "Transcriptions",
    "Translations",
    "Views",
]

# The rest of the indexes the Romani database has (created there by the old
# ETL pipeline), so a new project's queries perform the same.
EXTRA_INDEXES = [
    ("Samples", ["sample_ref"], True),
    ("SamplePhrases", ["sample"], False),
    ("Answers", ["sample"], False),
    ("Answers", ["question_id"], False),
    ("MasterPhrases", ["question_ids[*]"], False),
    ("MasterPhrases", ["category_ids[*]"], False),
    ("Transcriptions", ["sample"], False),
    ("Transcriptions", ["question_ids[*]"], False),
    ("Transcriptions", ["category_ids[*]"], False),
]

ROOT_CATEGORY_ID = 1


def provision(project, username=None, password=None, write=lambda line: None):
    """Create `project`'s database (if missing) and everything in it. Needs
    an ArangoDB user allowed to create databases; defaults to the server's."""
    username = username or settings.ARANGO_USERNAME
    password = password if password is not None else settings.ARANGO_PASSWORD
    client = ArangoClient(hosts=settings.ARANGO_HOST)

    sys_db = client.db("_system", username=username, password=password)
    name = project.db_name
    if sys_db.has_database(name):
        write(f"database {name}: exists")
    else:
        sys_db.create_database(name)
        write(f"database {name}: created")

    db = client.db(name, username=username, password=password)
    for collection in COLLECTIONS:
        if not db.has_collection(collection):
            db.create_collection(collection)
            write(f"collection {collection}: created")
    ensure_indexes(db, STARTUP_INDEXES + EXTRA_INDEXES)
    write("indexes: ensured")
    ensure_search_views(db, write=write)

    categories = db.collection("Categories")
    if categories.find({"id": ROOT_CATEGORY_ID}, limit=1).count() == 0:
        categories.insert({"id": ROOT_CATEGORY_ID, "name": project.name, "parent_id": None})
        write(f"root category {ROOT_CATEGORY_ID} '{project.name}': created")
    return db


def drop_database(project, username=None, password=None):
    """Drop `project`'s database. Never the default (Romani) database."""
    if not project.arango_db or project.arango_db == settings.ARANGO_DB_NAME:
        raise ValueError("Refusing to drop the default database")
    client = ArangoClient(hosts=settings.ARANGO_HOST)
    sys_db = client.db(
        "_system",
        username=username or settings.ARANGO_USERNAME,
        password=password if password is not None else settings.ARANGO_PASSWORD,
    )
    if sys_db.has_database(project.arango_db):
        sys_db.delete_database(project.arango_db)
