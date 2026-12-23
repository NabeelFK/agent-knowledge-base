"""What AKB says about the monitor and Telegram, and how it behaves in and after an outage."""

import errno
import io
import json
import socket
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from test_failure_isolation import INSTAGRAM, Case, Claude, Tools
from test_queue_worker import _cfg
from test_telegram import NOW, OWNER, TOKEN, URL, EncryptedCase, Response, message

from akb import (
    connectivity,
    inbox,
    queue_watch,
    queue_worker,
    telegram_api,
    telegram_cli,
    telegram_crypto,
    tray,
    tray_state,
)
from akb import telegram_sync as sync
from akb.cli import main
from akb.intelligence.providers import ProviderError
from akb.paths import file_lock
from akb.storage import database

NO_ROUTE = OSError(errno.ENETUNREACH, "synthetic")
UNREACHABLE = telegram_api.TelegramError("telegram_unreachable", temporary=True, offline=True)


NO_NAME = "ERROR: Failed to resolve 'www.instagram.com' (getaddrinfo failed)"


class WorkspaceCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.cfg = _cfg(self.root)
        self.workspace = self.cfg.workspace

    def describe(self, now, active=True):
        return connectivity.describe(self.workspace, active=active, now=now)


class TelegramStateTests(WorkspaceCase):
    def test_a_running_monitor_alone_proves_no_connection(self):
        self.assertEqual(self.describe(NOW)["state"], "unconfirmed")
        connectivity.reached(self.workspace, NOW)
        self.assertEqual(self.describe(NOW + 5)["state"], "connected")
        # Nobody has reported since, so the last success is history.
        stale = self.describe(NOW + connectivity.STALE_SECONDS + 1)
        self.assertEqual((stale["state"], stale["network"]), ("stale", "unknown"))
        stopped = self.describe(NOW + 5, active=False)
        self.assertEqual(stopped["state"], "not_polling")
        self.assertIsNotNone(stopped["last_reached_at"])

    def test_an_outage_is_reported_as_an_outage_and_ends_by_itself(self):
        connectivity.reached(self.workspace, NOW)
        connectivity.failed(self.workspace, NOW + 30, "telegram_unreachable", offline=True)
        short = self.describe(NOW + 31)
        self.assertEqual((short["state"], short["network"]), ("reconnecting", "unavailable"))
        connectivity.failed(self.workspace, NOW + 200, "telegram_unavailable")
        long = self.describe(NOW + 201)
        self.assertEqual((long["state"], long["network"]), ("disconnected", "uncertain"))
        self.assertIn("last reached 3 min ago", long["label"])
        self.assertEqual(long["last_reached_at"], connectivity.iso(NOW))
        connectivity.reached(self.workspace, NOW + 230)
        self.assertEqual(self.describe(NOW + 231)["state"], "connected")

    def test_refusals_and_limits_have_their_own_states(self):
        for code, state in (
            ("telegram_authentication_failed", "authentication_failed"),
            ("telegram_forbidden", "authentication_failed"),
            ("telegram_rate_limited", "cooldown"),
            ("telegram_invalid_response", "error"),
        ):
            connectivity.failed(self.workspace, NOW, code)
            self.assertEqual(self.describe(NOW)["state"], state, code)

    def test_a_damaged_file_is_no_status(self):
        for text in ("", "[]", "{", '{"checked_at": "now", "reached_at": true}'):
            (self.workspace / connectivity.FILE).write_text(text, encoding="utf-8")
            self.assertEqual(self.describe(NOW)["state"], "unconfirmed", text)


class ConnectTests(unittest.TestCase):
    def test_a_failed_connection_has_sent_nothing(self):
        for error, offline in (
            (NO_ROUTE, True),
            (socket.gaierror(), True),
            (TimeoutError(), False),
        ):
            with (
                patch.object(telegram_api.HTTPSConnection, "connect", side_effect=error),
                patch.object(telegram_api.HTTPSConnection, "request", side_effect=AssertionError),
                self.assertRaises(telegram_api.TelegramError) as found,
                telegram_api.live_request("POST", "/synthetic", b"{}"),
            ):
                pass
            self.assertEqual(found.exception.code, "telegram_unreachable")
            self.assertEqual((found.exception.offline, found.exception.answered), (offline, False))


class MonitorStateTests(WorkspaceCase):
    def test_a_silent_monitor_is_not_shown_as_healthy(self):
        now = datetime.now(timezone.utc)
        path = self.workspace / "watch.status.json"

        def health(age, **fields):
            beat = (now - timedelta(seconds=age)).isoformat()
            path.write_text(json.dumps({"heartbeat_at": beat, **fields}), encoding="utf-8")
            return queue_watch.monitor_health(self.workspace, now=now)

        busy = {"state": "processing", "stage": "media_acquisition", "waiting_for_network": 2}
        self.assertEqual(health(1, **busy)["stage"], "")
        with file_lock(self.workspace / "watch.lock", "busy"):
            good = health(1, **busy)
            self.assertEqual((good["responding"], good["waiting_for_network"]), (True, 2))
            self.assertEqual(good["stage"], "media_acquisition")
            silent = health(queue_watch.SILENT_SECONDS + 5, **busy)
            self.assertEqual(
                (silent["active"], silent["responding"], silent["stage"]), (True, False, "")
            )
        self.assertFalse(health(1)["responding"])

    def test_tray_keeps_paused_stopped_and_network_apart(self):
        snap = tray_state.collect_status(self.cfg, self.root / "config.toml")
        self.assertEqual(snap["monitor"]["state"], "stopped")
        connectivity.failed(self.workspace, NOW, "telegram_unreachable", offline=True)
        with file_lock(self.workspace / "watch.lock", "busy"):
            snap = tray_state.collect_status(self.cfg, self.root / "config.toml")
            self.assertEqual(snap["monitor"]["state"], "running")
            queue_watch.pause_monitor(self.workspace)
            snap = tray_state.collect_status(self.cfg, self.root / "config.toml")
            self.assertEqual(snap["monitor"]["state"], "paused")

    def test_monitor_status_command_names_the_connection(self):
        path = self.root / "config.toml"
        path.write_text(f'[paths]\nworkspace = "{self.workspace.as_posix()}"\n', encoding="utf-8")
        output = io.StringIO()
        with redirect_stdout(output):
            main(["--config", str(path), "queue", "monitor-status", "--json"])
        self.assertIn("responding", json.dumps(json.loads(output.getvalue())))


class IconTests(unittest.TestCase):
    def icon(self, *, telegram="connected", queue=(), providers=(), **monitor):
        status = {
            "monitor": {"state": "running", "responding": True, **monitor},
            "queue": dict(queue),
            "telegram": {"state": telegram},
            "ai_providers": [{"held": held} for held in providers],
            "unattended_external": {"enabled": True},
        }
        return tray._status_icon(status).stem

    def test_green_needs_every_configured_service(self):
        for state in ("connected", "disabled", "not_configured"):
            self.assertEqual(self.icon(telegram=state), "running", state)
        for state in ("reconnecting", "disconnected", "stale", "unconfirmed", "not_paired"):
            self.assertEqual(self.icon(telegram=state), "attention", state)
        self.assertEqual(self.icon(responding=False), "attention")
        self.assertEqual(self.icon(queue={"waiting_for_network": 1}), "attention")
        self.assertEqual(self.icon(providers=(False, True)), "attention")
        self.assertEqual(self.icon(state="stopped"), "stopped")

    def test_a_failure_that_a_later_job_resolved_is_history(self):
        self.assertEqual(self.icon(queue={"failed": 2, "unresolved_failed": 0}), "running")
        self.assertEqual(self.icon(queue={"failed": 2, "unresolved_failed": 1}), "attention")


class AlertTests(unittest.TestCase):
    def snap(self, state, label="", completed=0):
        return {
            "notifications_enabled": True,
            "queue": {"completed": completed},
            "telegram": {"state": state, "label": label},
        }

    def test_a_fluctuating_connection_is_announced_once(self):
        now = [0.0]
        alerts = tray_state.AlertFilter(clock=lambda: now[0])
        shown, previous = [], self.snap("connected")
        for step in range(20):
            now[0] += 20
            current = self.snap(("disconnected", "connected")[step % 2])
            if found := alerts.check(previous, current):
                shown.append(found[0])
            previous = current
        self.assertEqual(shown, [tray_state.LOST_TITLE, tray_state.BACK_TITLE])
        now[0] += tray_state.ALERT_SECONDS
        self.assertEqual(
            alerts.check(previous, self.snap("disconnected"))[0], tray_state.LOST_TITLE
        )

    def test_a_short_interruption_is_not_announced(self):
        alerts = tray_state.AlertFilter(clock=lambda: 0.0)
        connected, trying = self.snap("connected"), self.snap("reconnecting")
        self.assertIsNone(alerts.check(connected, trying))
        self.assertIsNone(alerts.check(trying, connected))


class NetworkGateTests(WorkspaceCase):
    ENTRY = {"potential_external_operations": ["media_acquisition:instagram"]}

    def gate(self, reachable):
        self.probed, self.seconds = [], 0.0

        def connect(host):
            self.probed.append(host)
            if not reachable[0]:
                raise NO_ROUTE

        return connectivity.Gate(connect=connect, monotonic=lambda: self.seconds, clock=lambda: NOW)

    def test_nothing_is_probed_without_evidence_of_an_outage(self):
        gate = self.gate([False])
        self.assertFalse(gate.blocked(self.workspace, self.ENTRY))
        connectivity.failed(self.workspace, NOW, "telegram_authentication_failed")
        self.assertFalse(gate.blocked(self.workspace, self.ENTRY))
        self.assertEqual(self.probed, [])

    def test_network_jobs_wait_and_continue(self):
        reachable = [False]
        gate = self.gate(reachable)
        connectivity.failed(self.workspace, NOW, "telegram_unreachable", offline=True)
        self.assertTrue(gate.blocked(self.workspace, self.ENTRY))
        self.assertTrue(gate.blocked(self.workspace, self.ENTRY))
        self.assertEqual(self.probed, ["www.instagram.com"])
        self.assertFalse(gate.blocked(self.workspace, {"potential_external_operations": []}))
        reachable[0], self.seconds = True, connectivity.PROBE_INTERVAL
        self.assertFalse(gate.blocked(self.workspace, self.ENTRY))

    def test_a_telegram_only_outage_does_not_hold_other_jobs(self):
        gate = self.gate([True])
        connectivity.failed(self.workspace, NOW, "telegram_unreachable")
        self.assertFalse(gate.blocked(self.workspace, self.ENTRY))

    def test_admission_leaves_the_waiting_job_untouched(self):
        with database(self.cfg.database) as conn:
            inbox.submit_url(conn, self.cfg, INSTAGRAM.format(1))
            before = [tuple(row) for row in conn.execute("SELECT * FROM processing_jobs")]
        gate = self.gate([False])
        gate.suspect = True
        with patch.object(connectivity, "needed_host", return_value="www.instagram.com"):
            entry = queue_watch.admit(
                self.cfg, None, {"decision": "ready"}, write_note=False, network=gate
            )
        self.assertEqual(entry["decision"], "deferred_network")
        with database(self.cfg.database) as conn:
            self.assertEqual(
                [tuple(row) for row in conn.execute("SELECT * FROM processing_jobs")], before
            )


class OfflineAttemptTests(Case):
    def left(self, job):
        found = self.job(job)
        return found["max_attempts"] - found["attempts"]

    def test_an_outage_uses_no_attempt_and_blames_no_provider(self):
        job = self.video(INSTAGRAM.format(1))
        before = self.left(job)
        tools = Tools(ytdlp=NO_NAME)
        for _ in range(queue_worker.OFFLINE_ATTEMPTS):
            (result,) = self.run_queue(Claude(), tools)
            self.assertEqual(
                (result["outcome"], result["error_code"]), ("retry_wait", "download_dns")
            )
            self.assertEqual(self.left(job), before)
            self.due(job)
        self.assertEqual(self.health()[1:], (0, False))
        # The host answers when AKB asks, so this is no confirmed outage. The exception is bounded.
        self.run_queue(Claude(), tools)
        self.assertEqual(self.left(job), before - 1)

    def test_a_confirmed_outage_never_uses_up_a_source(self):
        self.reach.side_effect = socket.gaierror()
        job = self.video(INSTAGRAM.format(1))
        before = self.left(job)
        for text in (NO_NAME, "ERROR: Connection reset", "ERROR: temporary network problem"):
            for _ in range(queue_worker.OFFLINE_ATTEMPTS):
                (result,) = self.run_queue(Claude(), Tools(ytdlp=text))
                self.assertEqual(result["outcome"], "retry_wait", text)
                self.assertEqual(self.left(job), before)
                self.due(job)
        self.reach.side_effect = lambda host: None
        self.assertEqual(self.run_queue(Claude())[0]["job"]["state"], "completed")

    def test_one_unreachable_host_still_ends_in_a_failure(self):
        def only_telegram(host):
            if host != connectivity.TELEGRAM_HOST:
                raise socket.gaierror

        self.reach.side_effect = only_telegram
        job = self.video(INSTAGRAM.format(1))
        for _ in range(queue_worker.OFFLINE_ATTEMPTS + 3):
            connectivity.reached(self.config.workspace, time.time())
            self.run_queue(Claude(), Tools(ytdlp=NO_NAME))
            self.due(job)
        self.assertEqual(self.job(job)["state"], "failed")

    def test_a_short_link_waits_out_an_outage_of_any_length(self):
        failures = {}
        link = (self.config, "tiktok-short-synthetic", failures)
        with patch("akb.queue_watch.acquisition.resolve_link", return_value="network_unavailable"):
            self.reach.side_effect = socket.gaierror()
            for _ in range(queue_watch.LINK_ATTEMPTS * 3):
                self.assertEqual(queue_watch._prepare_link(*link), ("network_unavailable", True))
            self.assertEqual(failures, {})
            self.reach.side_effect = lambda host: None
            held = [queue_watch._prepare_link(*link)[1] for _ in range(queue_watch.LINK_ATTEMPTS)]
            self.assertEqual(held, [True, True, False])

    def test_a_provider_failure_in_an_outage_stays_a_provider_failure(self):
        connectivity.failed(self.config.workspace, NOW, "telegram_unreachable", offline=True)
        job = self.video(INSTAGRAM.format(2))
        limited = ProviderError("Limit.", "rate_limited", provider="claude-cli")
        self.run_queue(Claude(topic=limited))
        self.assertEqual(self.markers(job), [("external_relevance", "failed", 0)])
        self.assertEqual(self.health(), (1, 1, True))


@unittest.skipUnless(telegram_crypto.available(), "needs agent-knowledge-base[telegram]")
class TelegramOutageTests(EncryptedCase):
    def sent(self, update, number, at, **fields):
        item = message(update, number, **fields)
        item["message"]["date"] = at
        return item

    def state(self):
        return connectivity.describe(self.cfg.workspace, active=True, now=self.now)["state"]

    def link(self):
        return self.rows("telegram_link")[0]

    def outage(self, minutes, error=UNREACHABLE):
        """Poll as the receiver does while every request fails. Return the longest pause."""
        end, longest = self.now + minutes * 60, 0
        while self.now < end:
            self.bot.errors["getUpdates"] = error
            self.run_pass()
            longest = max(longest, self.link()["eligible_at"] - self.now)
            self.now += 5
        self.bot.errors.clear()
        return longest

    def recover(self):
        self.now += sync.RECONNECT_SECONDS[1]
        for _ in range(3):
            self.run_pass()

    def test_a_long_outage_recovers_within_a_minute_and_replies_once(self):
        self.run_pass()
        start = self.now
        longest = self.outage(30)
        self.assertLessEqual(longest, 60)
        self.assertEqual(self.state(), "disconnected")
        self.bot.updates = [self.sent(1, 1, start + 600, text=URL)]
        self.recover()
        self.assertEqual(self.state(), "connected")
        texts = [item["text"] for item in self.bot.receipts]
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[0].startswith("AKB has reconnected to Telegram."), texts)
        self.assertNotIn("reply_parameters", self.bot.receipts[0])
        self.assertTrue(
            texts[1].startswith("Your submission was received after a connectivity interruption"),
            texts,
        )
        self.assertTrue(all(item["chat_id"] == OWNER for item in self.bot.receipts))
        self.assertEqual(len(self.rows("processing_jobs")), 1)
        # Telegram repeats an update whose offset it did not see confirmed.
        self.bot.updates = [self.sent(1, 1, start + 600, text=URL)]
        self.recover()
        self.assertEqual(len(self.bot.receipts), 2)
        self.assertEqual(len(self.rows("processing_jobs")), 1)

    def test_a_dropped_answer_backs_off_like_an_outage(self):
        self.run_pass()
        self.assertLessEqual(self.outage(20, ConnectionResetError(TOKEN)), 60)
        self.assertEqual(self.state(), "disconnected")

    def test_wrong_credentials_are_not_an_outage(self):
        self.run_pass()
        self.bot.errors["getUpdates"] = Response(401, {"ok": False, "error_code": 401})
        self.run_pass()
        self.assertEqual(self.state(), "authentication_failed")

    def test_repeated_outages_notify_the_owner_once_an_hour(self):
        self.run_pass()
        for _ in range(3):
            self.outage(10)
            self.recover()
        self.assertEqual(len(self.bot.receipts), 1)

    def test_a_notice_that_never_left_is_sent_later_and_an_uncertain_one_is_not(self):
        def notice():
            return connectivity.read(self.cfg.workspace)["notice"]

        self.run_pass()
        self.outage(10)
        self.now += 60
        self.bot.errors["sendMessage"] = UNREACHABLE
        self.run_pass()
        self.assertEqual((notice(), self.bot.receipts), ("not_sent", []))
        self.now += 60
        self.run_pass()
        self.assertEqual((notice(), len(self.bot.receipts)), ("sent", 1))
        self.now += connectivity.NOTICE_INTERVAL_SECONDS
        self.run_pass()
        self.assertEqual(len(self.bot.receipts), 1)
        self.outage(10)
        self.now += 60
        self.bot.errors["sendMessage"] = ConnectionResetError(TOKEN)
        self.recover()
        self.assertEqual((notice(), len(self.bot.receipts)), ("uncertain", 1))

    def test_status_tells_uncertain_from_undelivered_replies(self):
        for state, reason, expected in (
            ("receipt_failed", "telegram_receipt_uncertain", "uncertain"),
            ("receipt_failed", "telegram_unavailable", "not_sent"),
            ("receipt", "invalid_attachment", "waiting"),
            ("pending", "telegram_unavailable", "waiting"),
            ("failed", "invalid_attachment", "sent"),
        ):
            self.assertEqual(telegram_cli.receipt_outcome(state, reason), expected)

    def test_a_stopped_monitor_is_not_called_an_interruption(self):
        self.run_pass()
        sent, self.now = self.now + 60, self.now + 3600
        self.bot.updates = [self.sent(1, 1, sent, text=URL)]
        self.recover()
        (receipt,) = self.bot.receipts
        self.assertNotIn("connectivity interruption", receipt["text"])
        self.assertIn("Queued in AKB", receipt["text"])

    def test_nothing_is_confirmed_or_acknowledged_before_it_is_stored(self):
        self.run_pass()
        self.outage(10)
        self.bot.updates = [self.sent(1, 1, self.now - 300, text=URL)]
        self.now += 60
        with (
            patch.object(sync, "record_updates", side_effect=RuntimeError("synthetic crash")),
            self.assertRaises(RuntimeError),
        ):
            self.run_pass()
        self.assertEqual((self.offset(), self.bot.receipts), (None, []))
        # The outage is still open, so the message is recognized as delayed after a restart.
        self.bot.inspect_receipt = lambda: self.assertTrue(
            "reply_parameters" not in self.current or self.rows("processing_jobs")
        )
        receipt = self.client._send

        def send(fields):
            self.current = fields
            return receipt(fields)

        with patch.object(self.client, "_send", side_effect=send):
            self.recover()
        self.assertIn("connectivity interruption", self.bot.receipts[-1]["text"])
        self.assertEqual(self.offset(), 2)

    def test_an_unreachable_receipt_waits_without_using_an_attempt(self):
        self.bot.updates = [message(1, 1, text="note")]
        self.run_pass()
        for _ in range(sync.MAX_ATTEMPTS + 2):
            self.bot.errors["sendMessage"] = UNREACHABLE
            self.run_pass()
            self.assertEqual(self.rows("telegram_captures")[0]["attempts"], 0)
            self.now += 90
        self.bot.errors.clear()
        self.assertEqual(self.run_pass()["states"], {"sent": 1})
        self.assertEqual(len(self.bot.receipts), 1)

    def test_a_stop_while_replying_never_sends_a_second_reply(self):
        self.bot.updates = [message(1, 1, text="note")]
        self.run_pass()
        send = self.client.receipt

        def crash(*args):
            send(*args)
            raise KeyboardInterrupt

        with (
            patch.object(self.client, "receipt", side_effect=crash),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_pass()
        self.assertEqual(self.run_pass()["states"], {"receipt_failed": 1})
        self.assertEqual(len(self.bot.receipts), 1)
        self.assertEqual(len(self.rows("inbox_submissions")), 1)

    def test_the_health_file_holds_no_private_detail(self):
        self.bot.updates = [message(1, 1, text="private words")]
        self.run_pass()
        self.outage(5)
        self.recover()
        text = (self.cfg.workspace / connectivity.FILE).read_text(encoding="utf-8")
        for private in (TOKEN, str(OWNER), "private", "example.com"):
            self.assertNotIn(private, text)


if __name__ == "__main__":
    unittest.main()
