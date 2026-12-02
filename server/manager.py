"""Runs one FolderBot per user, each on its own thread."""

import collections
import os
import shutil
import threading
import time

import db
import security
from botcore import BotConfig, FolderBot
from providers import FatalProviderError

LOG_LINES = 300
# A crashed bot is restarted after 30s, then 60s, 120s ... up to 10 minutes between tries.
RESTART_BASE_DELAY = 30
RESTART_MAX_DELAY = 600
# A bot that ran this long before crashing starts the delay sequence over.
RESTART_RESET_AFTER = 600
WATCHDOG_INTERVAL = 15


def index_dir(user_id):
    return os.path.join(db.DATA_DIR, "users", str(user_id), "rag_index")


def wipe_user_data(user_id):
    shutil.rmtree(os.path.join(db.DATA_DIR, "users", str(user_id)), ignore_errors=True)


class Runner:
    def __init__(self, user_id, api_key, logs=None, restarts=0):
        self.user_id = user_id
        self._api_key = api_key
        # Kept across automatic restarts so the user still sees why it crashed.
        self.logs = logs if logs is not None else collections.deque(maxlen=LOG_LINES)
        self.bot = None
        self.thread = None
        self.started_at = None
        self.error = None
        self.fatal = False       # the account is unusable; do not restart automatically
        self.crashed_at = None   # set when the thread died from an unexpected error
        self.restarts = restarts

    def sink(self, message):
        # Library errors sometimes echo the key back; never let it reach a log.
        text = str(message).replace(self._api_key, "***")
        self.logs.append(f"{time.strftime('%H:%M:%S')}  {text}")

    @property
    def alive(self):
        return self.thread is not None and self.thread.is_alive()


class Manager:
    def __init__(self):
        self._runners = {}
        self._lock = threading.Lock()
        self._watchdog_stop = threading.Event()
        self._watchdog = None

    # ---- lifecycle ----

    def start(self, user, restarts=0):
        """Start the bot for a user row. Raises ValueError if it is not configured."""
        if not user["active"]:
            raise ValueError("This account is disabled")
        if not user["openai_key_enc"] or not user["share_link"]:
            raise ValueError("Set your API key and DMS URL first")

        with self._lock:
            existing = self._runners.get(user["id"])
            if existing and existing.alive:
                return
            api_key = security.decrypt(user["openai_key_enc"])
            runner = Runner(user["id"], api_key, logs=existing.logs if existing else None, restarts=restarts)
            config = BotConfig(
                api_key=api_key,
                share_link=user["share_link"],
                knowledge_subfolder=user["knowledge_subfolder"],
                index_dir=index_dir(user["id"]),
                provider=user["provider"],
            )
            runner.bot = FolderBot(config, log_sink=runner.sink)
            runner.thread = threading.Thread(
                target=self._run, args=(runner,), name=f"bot-{user['id']}", daemon=True
            )
            runner.started_at = time.time()
            self._runners[user["id"]] = runner
            runner.thread.start()

    def _run(self, runner):
        try:
            runner.bot.run()
        except FatalProviderError as exc:
            # Retrying cannot help, so stop for good and say why in the panel.
            runner.error = str(exc).replace(runner._api_key, "***")
            runner.fatal = True
            db.update_user(runner.user_id, bot_enabled=0)
            runner.sink(f"Bot stopped: {runner.error}")
        except Exception as exc:
            runner.error = f"{exc.__class__.__name__}: {exc}".replace(runner._api_key, "***")
            runner.crashed_at = time.time()
            runner.sink(f"Bot crashed: {runner.error}. It will restart automatically.")

    # ---- watchdog ----

    def _restart_delay(self, runner):
        return min(RESTART_BASE_DELAY * 2 ** runner.restarts, RESTART_MAX_DELAY)

    def _watch(self):
        """Restart bots that crashed, as long as their owner still wants them running."""
        while not self._watchdog_stop.wait(WATCHDOG_INTERVAL):
            for user_id, runner in list(self._runners.items()):
                if runner.alive or runner.fatal or not runner.crashed_at:
                    continue
                if time.time() - runner.crashed_at < self._restart_delay(runner):
                    continue
                user = db.user_by_id(user_id)
                if not user or not user["bot_enabled"] or not user["active"]:
                    runner.crashed_at = None  # stopped or disabled meanwhile; leave it
                    continue
                long_run = runner.started_at and runner.crashed_at - runner.started_at > RESTART_RESET_AFTER
                restarts = 0 if long_run else runner.restarts + 1
                runner.sink("Restarting the bot automatically...")
                try:
                    self.start(user, restarts=restarts)
                except Exception as exc:
                    runner.crashed_at = time.time()
                    runner.restarts = restarts
                    runner.sink(f"Automatic restart failed: {exc}")

    def start_watchdog(self):
        if self._watchdog is None:
            self._watchdog = threading.Thread(target=self._watch, name="bot-watchdog", daemon=True)
            self._watchdog.start()

    def stop(self, user_id, wait=15):
        with self._lock:
            runner = self._runners.get(user_id)
        if not runner or not runner.alive:
            return
        runner.bot.stop()
        runner.thread.join(timeout=wait)

    def restart_if_enabled(self, user_id):
        """Apply changed settings: stop the old bot and start a new one if still wanted."""
        self.stop(user_id)
        user = db.user_by_id(user_id)
        if user and user["bot_enabled"] and user["active"]:
            try:
                self.start(user)
            except ValueError:
                pass

    def reindex(self, user_id):
        runner = self._runners.get(user_id)
        if not runner or not runner.alive:
            raise ValueError("Start the bot first")
        runner.bot.reindex_requested.set()

    def resume_all(self):
        """Called at server start: bring back every bot that was running."""
        self.start_watchdog()
        for user in db.list_users():
            if user["bot_enabled"] and user["active"]:
                try:
                    self.start(user)
                except Exception as exc:
                    print(f"Could not resume bot for user {user['id']}: {exc}")

    def shutdown(self):
        self._watchdog_stop.set()
        with self._lock:
            runners = [r for r in self._runners.values() if r.alive]
        for r in runners:
            r.bot.stop()
        for r in runners:
            r.thread.join(timeout=10)

    # ---- inspection ----

    def status(self, user_id):
        runner = self._runners.get(user_id)
        if runner and runner.alive:
            state = "running"
        elif runner and runner.crashed_at:
            state = "restarting"
        elif runner and runner.error:
            state = "error"
        else:
            state = "stopped"
        return {
            "state": state,
            "error": runner.error if runner else None,
            "started_at": runner.started_at if runner and runner.alive else None,
        }

    def logs(self, user_id, limit=150):
        runner = self._runners.get(user_id)
        return list(runner.logs)[-limit:] if runner else []

    def running_count(self):
        return sum(1 for r in self._runners.values() if r.alive)


manager = Manager()
