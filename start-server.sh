#!/usr/bin/env bash
# start-server.sh
echo "Hello from DRD Django"
python manage.py collectstatic --no-input
python manage.py migrate --no-input
# Provision the ArangoSearch analyzers/views the search + concordance endpoints
# need (concord / concord_fold tokenisers). Idempotent — a no-op once done.
python manage.py ensure_search_views || echo "ensure_search_views failed (non-fatal) — whole-word search / concordance / word list will 400 until it runs"
# Category order, former names (aliases) and the id counter for every project
# (category editor). Idempotent — a migrated project is left untouched.
python manage.py migrate_categories --all-projects --apply || echo "migrate_categories failed (non-fatal) — run it by hand; the category editor needs it"

# Threaded workers: a long request (an audio zip download of a whole project)
# runs in a thread, so the worker keeps answering gunicorn's heartbeat and
# isn't killed after the 30 s timeout as a sync worker would be.
gunicorn roma.wsgi --user www-data --bind 0.0.0.0:8010 --workers 3 --worker-class gthread --threads 4 & nginx -g "daemon off;"
