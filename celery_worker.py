#!/usr/bin/env python
"""
    flaskbb.celery_worker
    ~~~~~~~~~~~~~~~~~~~~~

    Prepares the celery app for the celery worker.
    To start celery, enter this in the console::

        celery -A celery_worker.celery worker --loglevel=info

    :copyright: (c) 2016 by the FlaskBB Team.
    :license: BSD, see LICENSE for more details.
"""
from celery.signals import worker_ready, worker_shutdown

from flaskbb.app import create_app
from flaskbb.extensions import celery, scheduler

app = create_app(enable_scheduler=True)


@worker_ready.connect
def start_scheduler(sender, **kwargs):
    # Start the scheduler in the worker after Celery has started its pool.
    if sender.app is celery and not scheduler.running:
        scheduler.start()


@worker_shutdown.connect
def stop_scheduler(**kwargs):
    if scheduler.running:
        scheduler.shutdown(wait=False)
