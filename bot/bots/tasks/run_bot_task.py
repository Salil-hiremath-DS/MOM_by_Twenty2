import logging
import os
import signal

from celery import shared_task
from celery.signals import worker_shutting_down

from bots.bot_controller import BotController

logger = logging.getLogger(__name__)


@shared_task(bind=True, soft_time_limit=int(os.getenv("BOT_SOFT_TIME_LIMIT_S", "3600")))
def run_bot(self, bot_id):
    # M.O.M: with late acknowledgement a task comes back when its worker died. That meeting's bot is gone; never start it a second time.
    if (self.request.delivery_info or {}).get("redelivered"):
        logger.warning(f"Not running bot {bot_id} again: its worker stopped while it was running")
        return
    logger.info(f"Running bot {bot_id}")
    bot_controller = BotController(bot_id)
    bot_controller.run()


def kill_child_processes():
    # Get the process group ID (PGID) of the current process
    pgid = os.getpgid(os.getpid())

    try:
        # Send SIGTERM to all processes in the process group
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass  # Process group may no longer exist


@worker_shutting_down.connect
def shutting_down_handler(sig, how, exitcode, **kwargs):
    # Just adding this code so we can see how to shut down all the tasks
    # when the main process is terminated.
    # It's likely overkill.
    logger.info("Celery worker shutting down, sending SIGTERM to all child processes")
    kill_child_processes()
