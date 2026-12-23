"""Gunicorn settings file, read from the working directory by default
(./gunicorn.conf.py; the image's WORKDIR is /app). The command line in the
Dockerfile keeps every other setting.

Only hooks live here: the AI nutrition worker thread (nutrition/ai_worker.py)
runs in the serving process and nowhere else. Importing app.py starts no
thread, so the unit tests and scripts/smoke-api.py never run it unless a
test starts it on purpose. The image runs one worker process
(--workers 1), so there is one worker thread.
"""


def post_worker_init(worker):
    """The app is loaded in this worker: start the AI nutrition worker (it
    processes the pending recipes at once, then waits for saves)."""
    from nutrition import ai_worker
    ai_worker.start()


def worker_exit(server, worker):
    """Ask the AI nutrition worker to stop (a daemon: it never holds the
    process)."""
    from nutrition import ai_worker
    ai_worker.stop()
