"""Settings for running Attendee as M.O.M's private meeting bot (docker compose, no public address).
Unlike development.py: DEBUG is off, the database password comes from the environment and bots have their own queue."""
import os

from .base import *
from .base import CELERY_TASK_ROUTES
from .db import default_database

DEBUG = False
ALLOWED_HOSTS = os.getenv("ALLOWED_HOSTS", "localhost").split(",")
SITE_DOMAIN = os.getenv("SITE_DOMAIN", "attendee-app:8000")
DATABASES = {"default": default_database(ssl_require=os.getenv("POSTGRES_SSL_REQUIRE", "false") == "true")}

# One bot = one long task. Late acknowledgement with prefetch 1 means a full worker never holds back a bot that another worker
# could start; run_bot refuses a task that comes back after a crash, so a meeting never gets a second bot.
BOT_TASK = "bots.tasks.run_bot_task.run_bot"
CELERY_TASK_ROUTES = {**CELERY_TASK_ROUTES, BOT_TASK: {"queue": "bots"}}
CELERY_TASK_ANNOTATIONS = {BOT_TASK: {"acks_late": True, "reject_on_worker_lost": False}}
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_BROKER_TRANSPORT_OPTIONS = {"visibility_timeout": 8 * 3600}  # longer than the longest meeting
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": os.getenv("LOG_LEVEL", "INFO")},
    "loggers": {"xmlschema": {"level": "WARNING"}},
}
