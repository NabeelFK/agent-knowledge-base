"""Remote capture with a simulated Discord: credentials, client, synchronization and commands."""

import ast
import contextlib
import ctypes
import getpass
import io
import json
import os
import pickle
import random
import sqlite3
import stat
import subprocess
import sys
import tempfile
import textwrap
import traceback
import unittest
import uuid
import warnings
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from http.client import BadStatusLine, IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from akb import credentials, discord_api, discord_cli, discord_sync, inbox, storage
from akb.authorization import open_agent
from akb.cli import main
from akb.config import DiscordConfig, load_config
from akb.credentials import Secret
from akb.discord_api import Client, DiscordError, Response
from akb.discord_sync import Setup
from akb.errors import AKBError, RequestError
from akb.operations import OPERATIONS
from akb.paths import file_lock
from akb.queue_service import sanitize_error, sanitize_metadata
from akb.storage import database

# Synthetic values in the shape of real ones.
TOKEN = "SYNTHETICxTOKENxVALUExxxx.MARKER.notxaxrealxsecretxnotxaxrealxsecret"
OTHER_TOKEN = TOKEN.replace("MARKER", "SECOND")
CHANNEL, WEBHOOK, OWNER, STRANGER = 900, 501, 502, 503
START = 1000
REAL_TRANSPORT = discord_api.live_transport


class FakeDiscord:
    """Answers like the two documented endpoints and lets a test change the world in between."""

    def __init__(self):
        self.messages = {}
        self.requests = []
        self.before = lambda number, url: None
        self.token = TOKEN
        self.intent = True
        self.history = True
        self.put(START, text="AKB setup")

    def put(self, identity, text="Synthetic", sender=WEBHOOK, files=(), kind=0, bot=False):
        webhook = sender == WEBHOOK
        self.messages[identity] = {
            "id": str(identity),
            "type": kind,
            "content": text,
            "author": {"id": str(sender), "username": "synthetic-name", "bot": webhook or bot},
            "attachments": [
                {
                    "id": str(number),
                    "filename": name,
                    "size": 10,
                    "content_type": "image/png",
                    "url": "https://cdn.discordapp.com/synthetic-signed-url",
                }
                for number, name in enumerate(files, 1)
            ],
            **({"webhook_id": str(sender)} if webhook else {}),
        }

    def fill(self, count, first=START + 1):
        for identity in range(first, first + count):
            self.put(identity, text=f"Message {identity}")

    @staticmethod
    def answer(value, status=200, headers=None):
        return Response(status, headers or {}, json.dumps(value).encode())

    def __call__(self, url, headers):
        self.requests.append(url)
        changed = self.before(len(self.requests), url)
        if isinstance(changed, BaseException):
            raise changed
        if changed is not None:
            return changed
        if headers["Authorization"] != f"Bot {self.token}":
            return self.answer({"message": "401: Unauthorized"}, 401)
        root = f"{discord_api.BASE}/channels/{CHANNEL}/messages"
        if not url.startswith(root):
            return self.answer({"message": "Missing Access"}, 403)

        def shown(raw):
            return raw if self.intent else {**raw, "content": "", "attachments": []}

        if url.startswith(root + "/"):
            found = self.messages.get(int(url.rsplit("/", 1)[1]))
            if not self.history:
                return self.answer({"message": "Missing Access"}, 403)
            return self.answer(shown(found)) if found else self.answer({}, 404)
        query = dict(item.split("=") for item in url.split("?")[1].split("&"))
        newest = sorted(self.messages, reverse=True)
        if "before" in query:
            newest = [item for item in newest if item < int(query["before"])]
        newest = newest[: int(query["limit"])] if self.history else []
        return self.answer([shown(self.messages[item]) for item in newest])


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        workspace = self.root / "workspace"
        workspace.mkdir()
        base = load_config(None, overrides={"paths.workspace": str(workspace)}, environ={})
        self.cfg = replace(base, discord=DiscordConfig(str(CHANNEL), (str(WEBHOOK), str(OWNER))))
        self.fake = FakeDiscord()
        self.now = 1_800_000_000.0

    def client(self, token=TOKEN):
        return Client(Secret(token), self.fake, sleep=lambda seconds: None)

    def prepare(self):
        with database(self.cfg.database) as conn:
            row = discord_sync.channel(conn, CHANNEL)
            found = discord_sync.find_setup(self.client(), self.cfg, row, now=self.now)
            return discord_sync.save_setup(conn, self.cfg, found, now=self.now)

    def sync(self, pages=20, cfg=None):
        cfg = cfg or self.cfg
        with database(cfg.database) as conn:
            return discord_sync.synchronize(
                conn, cfg, self.client(), pages=pages, clock=lambda: self.now
            )

    def rows(self, state="waiting"):
        with database(self.cfg.database, readonly=True) as conn:
            return [
                row[0]
                for row in conn.execute(
                    "SELECT message_id FROM remote_messages WHERE state = ? ORDER BY message_id",
                    (state,),
                )
            ]

    def row(self):
        with database(self.cfg.database, readonly=True) as conn:
            return dict(discord_sync.channel(conn, CHANNEL))

    def assert_code(self, code, call, *args, **kwargs):
        with self.assertRaises(RequestError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertNotIn("MARKER", str(caught.exception))
        return caught.exception


class SynchronizationTests(Case):
    def test_every_message_is_recorded_once_for_each_backlog_size(self):
        for count in (0, 1, 99, 100, 101, 1000):
            with self.subTest(count):
                self.setUp()
                self.assertTrue(self.prepare())
                self.fake.fill(count)
                result = self.sync()
                expected = list(range(START + 1, START + 1 + count))
                self.assertTrue(result["complete"])
                self.assertEqual((result["waiting"], self.rows()), (count, expected))
                self.assertEqual(self.row()["cursor_id"], START + count)
                again = self.sync()
                self.assertEqual((again["waiting"], again["pages"]), (0, 1))
                self.assertEqual(self.rows(), expected)

    def test_bounded_pass_saves_its_place_and_keeps_the_cursor(self):
        self.prepare()
        self.fake.fill(450)
        result = self.sync(pages=2)
        self.assertEqual((result["complete"], result["waiting"]), (False, 200))
        row = self.row()
        self.assertEqual((row["cursor_id"], row["walk_top"]), (START, START + 450))
        with database(self.cfg.database, readonly=True) as conn:
            self.assertTrue(discord_sync.status(conn, self.cfg)["older_messages_remain"])
        self.assertFalse(self.sync(pages=2)["complete"])
        self.assertTrue(self.sync(pages=2)["complete"])
        self.assertEqual(len(self.rows()), 450)
        self.assertEqual(self.row()["cursor_id"], START + 450)

    def test_small_passes_catch_up_while_messages_keep_arriving(self):
        self.prepare()
        self.fake.fill(450)
        for number in range(1, 31):
            if number <= 12:
                self.fake.put(START + 450 + number, text="Later")
            result = self.sync(pages=1)
        self.assertTrue(result["complete"])
        self.assertEqual(self.rows(), list(range(START + 1, START + 463)))
        self.assertEqual(self.row()["cursor_id"], START + 462)

    def choose(self, start=None, cfg=None):
        cfg = cfg or self.cfg
        with database(cfg.database) as conn:
            row = discord_sync.channel(conn, CHANNEL)
            found = discord_sync.find_setup(self.client(), cfg, row, start=start, now=self.now)
            discord_sync.save_setup(conn, cfg, found, now=self.now)
            return found

    def test_several_setup_messages_need_a_decision(self):
        self.fake.put(START - 5, text="Before the first one")
        for distance in (2, 100, 101, 1500):
            # The distance puts the first message on the newest page, on its edge or behind it.
            second = START + distance
            self.fake.fill(distance - 1)
            self.fake.put(second, text="AKB setup")
            for start, earlier, count in ((START, 1, distance - 1), (second, distance, 0)):
                with self.subTest(distance=distance, start=start):
                    self.cfg = replace(self.cfg, workspace=self.root / f"{distance}-{start}")
                    self.cfg.workspace.mkdir()
                    error = self.assert_code("setup_message_ambiguous", self.choose)
                    self.assertIn(str(START), str(error))
                    self.assertIn(str(second), str(error))
                    found = self.choose(start)
                    self.assertEqual((found.earlier, found.older_unchecked), (earlier, False))
                    self.assertEqual((found.reference, found.start), (second, start))
                    self.assertTrue(self.sync()["complete"])
                    self.assertEqual(self.rows(), list(range(start + 1, start + 1 + count)))
            del self.fake.messages[second]

    def test_many_setup_messages_are_summarized(self):
        for number in range(1, 9):
            self.fake.put(START + number, text="AKB setup")
        error = self.assert_code("setup_message_ambiguous", self.choose)
        self.assertIn("9 messages", str(error))
        self.assertIn("4 older", str(error))

    def test_start_must_be_a_setup_message_of_an_allowed_sender(self):
        self.fake.put(START + 1, text="Ordinary")
        self.fake.put(START + 2, text="AKB setup", sender=STRANGER)
        for start in (START + 1, START + 2, START + 3):
            self.assert_code("setup_message_missing", self.choose, start)
        self.assertEqual(self.choose().start, START)

    def test_backlog_after_the_only_setup_message_is_collected(self):
        self.fake.fill(1500)
        self.assertEqual(self.choose().start, START)
        self.assertEqual(self.sync()["waiting"], 1500)

    def test_search_is_bounded_and_says_so(self):
        limit = discord_sync.SETUP_PAGES * discord_api.PAGE
        self.fake.fill(limit)
        sent = len(self.fake.requests)
        self.assert_code("setup_message_missing", self.choose)
        self.assertEqual(len(self.fake.requests) - sent, discord_sync.SETUP_PAGES)
        self.fake.put(START + limit + 1, text="AKB setup")
        found = self.choose()
        self.assertTrue(found.older_unchecked)
        self.assertEqual((found.start, found.earlier), (START + limit + 1, limit - 1))

    def test_permission_lost_during_the_search_is_not_the_end_of_the_channel(self):
        self.fake.fill(150)
        self.fake.put(START + 151, text="AKB setup")
        sent = len(self.fake.requests)

        def lose(number, url):
            if number == sent + 2:
                self.fake.history = False

        self.fake.before = lose
        self.assert_code("access_denied", self.choose)
        with database(self.cfg.database, readonly=True) as conn:
            self.assertIsNone(discord_sync.channel(conn, CHANNEL))

    def test_setup_text_with_a_file_is_a_capture(self):
        self.fake.put(START + 1, text="AKB setup", files=("a.png",))
        self.assertEqual(self.choose().start, START)
        self.sync()
        self.assertEqual(self.rows(), [START + 1])

    def test_time_is_read_from_a_message_id(self):
        self.assertEqual(discord_sync.sent_at(175928847299117063), "2016-04-30T11:18:25+00:00")

    def test_arrivals_during_a_walk_belong_to_the_next_one(self):
        self.prepare()
        self.fake.fill(250)
        self.fake.before = lambda number, url: self.fake.put(START + 250 + number, text="Later")
        self.assertTrue(self.sync()["complete"])
        self.fake.before = lambda number, url: None
        self.assertTrue(self.sync()["complete"])
        self.assertEqual(self.rows(), sorted(self.fake.messages)[1:])

    def test_message_that_appears_below_the_cursor_is_found(self):
        self.prepare()
        self.fake.put(START + 10)
        self.sync()
        self.fake.put(START + 5)
        self.assertEqual(self.sync()["waiting"], 1)
        self.assertEqual(self.rows(), [START + 5, START + 10])
        self.assertEqual(self.row()["cursor_id"], START + 10)

    def test_history_before_the_setup_message_is_not_collected(self):
        self.fake.put(START - 1, text="Older")
        self.prepare()
        self.fake.put(START + 1)
        self.sync()
        self.assertEqual(self.rows(), [START + 1])
        self.assertEqual(self.rows("ignored"), [])

    def test_deleted_boundary_messages_do_not_stop_the_walk(self):
        self.prepare()
        self.fake.fill(150)
        self.sync()
        for identity in range(START, START + 151):
            del self.fake.messages[identity]
        self.fake.fill(120, first=START + 200)
        self.assertTrue(self.sync()["complete"])
        self.assertEqual(len(self.rows()), 270)
        self.assertEqual(self.row()["cursor_id"], START + 319)

    def test_lost_history_permission_never_moves_the_cursor(self):
        self.prepare()
        self.fake.fill(150)
        self.sync(pages=1)
        before = self.row()
        self.fake.history = False
        self.assert_code("access_denied", self.sync)
        after = self.row()
        for name in ("cursor_id", "walk_top", "walk_before"):
            self.assertEqual(after[name], before[name])
        self.assertEqual(after["reason"], "access_denied")
        self.fake.history = True
        self.assertTrue(self.sync()["complete"])
        self.assertEqual(len(self.rows()), 150)
        self.assertIsNone(self.row()["reason"])
        self.fake.history = False
        self.assert_code("history_unreadable", self.sync)
        self.assertEqual(self.row()["cursor_id"], START + 150)

    def test_walk_restarts_when_its_top_was_deleted(self):
        self.prepare()
        self.fake.fill(150)
        self.sync(pages=1)
        for identity in [*range(START, START + 51), START + 150]:
            del self.fake.messages[identity]
        # One page is empty without its reference, so the walk starts again from the newest page.
        self.assertFalse(self.sync(pages=1)["complete"])
        row = self.row()
        self.assertEqual((row["cursor_id"], row["walk_top"]), (START, None))
        self.assertTrue(self.sync()["complete"])
        self.assertEqual(self.row()["cursor_id"], START + 149)

    def test_missing_content_intent_is_not_recorded_as_empty_messages(self):
        self.prepare()
        self.fake.fill(3)
        self.fake.intent = False
        self.assert_code("message_content_unavailable", self.sync)
        self.assertEqual((self.rows(), self.rows("unsupported")), ([], []))
        self.assertEqual(self.row()["cursor_id"], START)
        self.fake.intent = True
        self.assertEqual(self.sync()["waiting"], 3)

    def test_really_empty_message_is_unsupported_and_visible(self):
        self.prepare()
        self.fake.put(START + 1, text="")
        self.assertEqual(self.sync()["unsupported"], 1)
        self.assertEqual(self.rows("unsupported"), [START + 1])
        sent = len(self.fake.requests)
        self.sync()
        self.assertEqual(len(self.fake.requests), sent + 1)

    def test_empty_message_without_the_setup_message_keeps_the_cursor(self):
        self.prepare()
        self.fake.put(START + 1, text="")
        del self.fake.messages[START]
        self.assert_code("message_content_unavailable", self.sync)
        self.assertEqual(self.row()["cursor_id"], START)
        self.fake.put(START + 2, text="AKB setup")
        self.assertFalse(self.prepare())
        self.assertTrue(self.sync()["complete"])
        self.assertEqual(self.rows("unsupported"), [START + 1])

    def test_only_configured_senders_and_ordinary_messages_count(self):
        self.prepare()
        self.fake.put(START + 1, sender=STRANGER, text="Private words of someone else")
        self.fake.put(START + 2, sender=OWNER, text="Mine", files=("a.png",))
        self.fake.put(START + 3, sender=OWNER, kind=6)
        self.fake.put(START + 4, sender=OWNER, kind=19, text="Reply")
        self.fake.put(START + 5, sender=OWNER, bot=True)
        self.fake.put(START + 6, text=" akb SETUP ")
        self.sync()
        self.assertEqual(self.rows(), [START + 2, START + 4])
        self.assertEqual(self.rows("ignored"), [START + 1, START + 3, START + 5, START + 6])
        with database(self.cfg.database, readonly=True) as conn:
            ignored = conn.execute(
                "SELECT sender_id, sender_type, payload FROM remote_messages "
                "WHERE state = 'ignored'"
            ).fetchall()
            payload = conn.execute(
                "SELECT payload FROM remote_messages WHERE message_id = ?", (START + 2,)
            ).fetchone()[0]
        self.assertEqual({tuple(row) for row in ignored}, {(None, None, None)})
        self.assertEqual(
            json.loads(payload),
            {
                "content": "Mine",
                "attachments": [
                    {"id": "1", "filename": "a.png", "size": 10, "content_type": "image/png"}
                ],
            },
        )
        raw = self.cfg.database.read_bytes()
        for text in (b"someone else", b"synthetic-name", b"signed-url", b"MARKER"):
            self.assertNotIn(text, raw)

    def test_added_sender_is_offered_again_and_removed_sender_keeps_rows(self):
        self.prepare()
        self.fake.fill(150)
        self.fake.put(START + 20, sender=STRANGER, text="Second phone")
        self.sync()
        self.assertEqual(len(self.rows()), 149)
        senders = (*self.cfg.discord.sender_ids, str(STRANGER))
        wider = replace(self.cfg, discord=replace(self.cfg.discord, sender_ids=senders))
        self.assertEqual(self.sync(cfg=wider)["waiting"], 1)
        self.assertEqual(len(self.rows()), 150)
        self.assertEqual(self.sync(cfg=wider)["pages"], 1)
        self.sync()
        self.assertEqual(len(self.rows()), 150)

    def test_recorded_message_keeps_its_first_content(self):
        self.prepare()
        self.fake.put(START + 1, text="First")
        self.sync()
        self.fake.put(START + 1, text="Edited")
        self.sync()
        with database(self.cfg.database, readonly=True) as conn:
            payload = conn.execute("SELECT payload FROM remote_messages").fetchone()[0]
        self.assertEqual(json.loads(payload)["content"], "First")

    def test_isolated_surrogates_are_stored(self):
        self.prepare()
        self.fake.put(START + 1, text="broken \ud83d half")
        self.assertEqual(self.sync()["waiting"], 1)

    def test_another_channel_has_its_own_position(self):
        self.prepare()
        self.fake.fill(2)
        self.sync()
        other = replace(self.cfg, discord=replace(self.cfg.discord, channel_id="901"))
        with self.assertRaises(RequestError) as caught:
            self.sync(cfg=other)
        self.assertEqual(caught.exception.code, "discord_not_set_up")
        with database(self.cfg.database) as conn:
            discord_sync.save_setup(conn, other, Setup(5000, 5000), now=self.now)
        self.assertEqual(self.row()["cursor_id"], START + 2)
        self.assertTrue(self.sync()["complete"])

    def test_setup_again_keeps_the_position(self):
        self.prepare()
        self.fake.fill(3)
        self.sync()
        self.fake.put(START + 9, text="AKB setup")
        self.assertFalse(self.prepare())
        row = self.row()
        self.assertEqual(
            (row["start_id"], row["cursor_id"], row["setup_id"]), (START, START + 3, START + 9)
        )

    def test_setup_explains_what_is_wrong(self):
        self.fake.intent = False
        self.assert_code("message_content_unavailable", self.prepare)
        self.fake.intent, self.fake.history = True, False
        self.assert_code("history_unreadable", self.prepare)
        self.fake.history = True
        self.fake.put(START, text="AKB setup", sender=STRANGER)
        self.assert_code("setup_message_missing", self.prepare)


class FailureTests(Case):
    def setUp(self):
        super().setUp()
        self.prepare()
        self.fake.fill(3)

    def test_temporary_failures_grow_the_delay_and_recover(self):
        self.fake.before = lambda number, url: discord_api.offline()
        delays = []
        with patch.object(random, "uniform", return_value=1):
            for _ in range(9):
                self.assert_code("network_unavailable", self.sync)
                delays.append(self.row()["eligible_at"] - self.now)
        self.assertEqual(delays[:3], [15, 30, 60])
        self.assertEqual(delays[-1], discord_sync.LONGEST_DELAY)
        self.fake.before = lambda number, url: None
        self.assertTrue(self.sync()["complete"])
        self.assertEqual((self.row()["failures"], self.row()["eligible_at"]), (0, 0))

    def test_server_errors_and_broken_answers_record_nothing(self):
        valid = self.fake.messages[START + 1]
        answers = [
            (Response(503, {}, b"oops"), "service_unavailable"),
            (Response(302, {"location": "https://example.com"}, b""), "invalid_response"),
            (Response(200, {}, b"<html>"), "invalid_response"),
            (Response(200, {}, b"[" * 100_000), "invalid_response"),
            (Response(200, {}, b"{}"), "invalid_response"),
            (self.fake.answer([valid, valid]), "invalid_response"),
            (self.fake.answer([{**valid, "id": "-1"}]), "invalid_response"),
            (self.fake.answer([{**valid, "id": str(1 << 63)}]), "invalid_response"),
            (self.fake.answer([{**valid, "author": None}]), "invalid_response"),
            (self.fake.answer([{**valid, "content": 5}]), "invalid_response"),
            (self.fake.answer([valid] * 101), "invalid_response"),
        ]
        for number, (answer, code) in enumerate(answers):
            with self.subTest(number):
                self.fake.before = lambda number, url, answer=answer: answer
                self.assert_code(code, self.sync)
                self.assertEqual((self.rows(), self.row()["cursor_id"]), ([], START))

    def test_rate_limit_waits_as_long_as_discord_says(self):
        self.fake.before = lambda number, url: self.fake.answer(
            {"retry_after": 120.5}, 429, {"retry-after": "120"}
        )
        self.assert_code("rate_limited", self.sync)
        self.assertEqual(self.row()["eligible_at"], self.now + 120.5)
        self.fake.before, sent = lambda number, url: None, len(self.fake.requests)
        self.assert_code("rate_limited", self.sync)
        self.assert_code("rate_limited", self.prepare)
        self.assertEqual(len(self.fake.requests), sent)
        self.now += 121
        self.assertTrue(self.sync()["complete"])

    def test_absurd_rate_limit_is_bounded_and_a_wrong_clock_does_not_block(self):
        for value in (b"1e300", b"99999999999"):
            self.setUp()
            body = b'{"retry_after": ' + value + b"}"
            self.fake.before = lambda number, url, body=body: Response(429, {}, body)
            self.assert_code("rate_limited", self.sync)
            self.assertEqual(self.row()["eligible_at"], self.now + discord_api.MAX_RETRY)
            self.assert_code("rate_limited", self.sync)
            with database(self.cfg.database, readonly=True) as conn:
                self.assertTrue(discord_sync.status(conn, self.cfg)["next_attempt_at"])
        self.fake.before = lambda number, url: None
        self.now -= 10 * discord_api.MAX_RETRY
        self.assertTrue(self.sync()["complete"])

    def test_rate_limit_without_a_usable_time(self):
        for body in (b"", b"[]", b'{"retry_after": "NaN"}', b'{"retry_after": -1}'):
            client = Client(Secret(TOKEN), lambda url, headers, b=body: Response(429, {}, b))
            with self.assertRaises(DiscordError) as caught:
                client.page(CHANNEL)
            self.assertEqual(caught.exception.retry_after, discord_api.DEFAULT_RETRY)

    def test_remaining_requests_are_respected(self):
        def client(reset, waits):
            headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset-after": reset}
            return Client(
                Secret(TOKEN),
                lambda url, sent: self.fake.answer([], headers=headers),
                sleep=waits.append,
            )

        waits = []
        short = client("2.5", waits)
        short.page(CHANNEL)
        short.page(CHANNEL)
        self.assertEqual(waits, [2.5])
        long = client("90", waits)
        long.page(CHANNEL)
        self.assert_code("rate_limited", long.page, CHANNEL)
        self.assertEqual(waits, [2.5])

    def test_rejected_token_stops_until_setup_succeeds(self):
        self.fake.token = OTHER_TOKEN
        self.assert_code("token_rejected", self.sync)
        sent = len(self.fake.requests)
        self.assert_code("token_rejected", self.sync)
        self.assertEqual(len(self.fake.requests), sent)
        self.assert_code("token_rejected", self.prepare)
        self.fake.token = TOKEN
        self.assertFalse(self.prepare())
        self.assertEqual(self.sync()["waiting"], 3)

    def test_wrong_channel_names_the_setup_problem(self):
        self.fake.before = lambda number, url: self.fake.answer({}, 404)
        error = self.assert_code("not_found", self.sync)
        self.assertIn("discord.channel_id", str(error))


class InterruptionTests(Case):
    """A stop at any database step or request repeats work, but never loses or doubles it."""

    def test_unexpected_error_shows_no_token_in_its_traceback(self):
        self.prepare()
        self.fake.before = lambda number, url: RuntimeError("synthetic defect")
        try:
            self.sync()
        except RuntimeError:
            text = traceback.format_exc()
        self.assertIn("synthetic defect", text)
        self.assertNotIn("MARKER", text)
        self.assertEqual(self.row()["cursor_id"], START)

    def test_stop_at_every_request(self):
        for stop in range(1, 5):
            with self.subTest(stop):
                self.setUp()
                self.prepare()
                self.fake.fill(350)
                target = len(self.fake.requests) + stop
                self.fake.before = lambda number, url, target=target: (
                    KeyboardInterrupt() if number == target else None
                )
                with self.assertRaises(KeyboardInterrupt):
                    self.sync()
                self.assertEqual(self.row()["cursor_id"], START)
                self.assertTrue(self.sync()["complete"])
                self.assertEqual(len(self.rows()), 350)

    def test_process_end_at_every_transaction_boundary(self):
        """End the process without cleanup before a statement and continue with a new process."""
        script = textwrap.dedent(
            """
            import os, sys
            sys.path[:0] = sys.argv[1:3]
            import test_discord as t
            from pathlib import Path
            from akb import discord_sync
            from akb.storage import database
            case = t.Case()
            case.setUp()
            case.cfg = t.replace(case.cfg, workspace=Path(sys.argv[3]))
            stop, seen = int(sys.argv[4]), []
            def trace(statement):
                word = statement.split()[0]
                if word in {"BEGIN", "INSERT", "UPDATE", "COMMIT"}:
                    seen.append(word)
                    if len(seen) == stop:
                        os._exit(9)
            with database(case.cfg.database) as conn:
                conn.set_trace_callback(trace)
                row = discord_sync.channel(conn, t.CHANNEL)
                found = discord_sync.find_setup(case.client(), case.cfg, row, now=case.now)
                discord_sync.save_setup(conn, case.cfg, found, now=case.now)
                case.fake.fill(150)
                assert discord_sync.synchronize(conn, case.cfg, case.client())["complete"]
            print(" ".join(seen))
            case.doCleanups()
            """
        )
        paths = [str(Path(__file__).parent), str(Path(storage.__file__).parents[1])]

        def run(folder, stop):
            return subprocess.run(
                [sys.executable, "-B", "-c", script, *paths, str(folder), str(stop)],
                capture_output=True,
                text=True,
                timeout=120,
            )

        clean = self.root / "clean"
        clean.mkdir()
        done = run(clean, 0)
        self.assertEqual(done.returncode, 0, done.stderr)
        words = done.stdout.split()
        self.assertEqual((words.count("BEGIN"), words.count("COMMIT")), (3, 3))
        # Before and after every BEGIN and COMMIT, and one row in the middle of each page.
        stops = {60, 130} | {
            number + offset
            for number, word in enumerate(words, 1)
            if word in {"BEGIN", "COMMIT"}
            for offset in (0, 1)
            if number + offset <= len(words)
        }
        for stop in sorted(stops):
            with self.subTest(stop):
                folder = self.root / f"stop-{stop}"
                folder.mkdir()
                self.assertEqual(run(folder, stop).returncode, 9)
                with database(folder / "state.sqlite3") as conn:
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    row = discord_sync.channel(conn, CHANNEL)
                    count = conn.execute("SELECT count(*) FROM remote_messages").fetchone()[0]
                    self.assertIn(count, (0, 100, 150))
                    if row is not None and row["cursor_id"] > START:
                        self.assertEqual(count, 150)
                done = run(folder, 0)
                self.assertEqual(done.returncode, 0, done.stderr)
                with database(folder / "state.sqlite3", readonly=True) as conn:
                    rows = conn.execute(
                        "SELECT message_id FROM remote_messages WHERE state = 'waiting' "
                        "ORDER BY message_id"
                    ).fetchall()
                    self.assertEqual([row[0] for row in rows], list(range(START + 1, START + 151)))
                    self.assertEqual(discord_sync.channel(conn, CHANNEL)["cursor_id"], START + 150)

    def test_no_transaction_is_open_during_a_request(self):
        self.prepare()
        self.fake.fill(150)
        with database(self.cfg.database) as conn:

            def check(number, url):
                self.assertFalse(conn.in_transaction)
                with database(self.cfg.database, timeout=0.1) as other, other:
                    other.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER)")

            self.fake.before = check
            self.assertTrue(discord_sync.synchronize(conn, self.cfg, self.client())["complete"])


class ClientTests(unittest.TestCase):
    def test_release_gate_refuses_before_any_network_use(self):
        self.assertIs(discord_api.RELEASED, False)
        with (
            patch.object(discord_api, "verify_public_dns") as dns,
            patch.object(discord_api, "build_opener") as opener,
            self.assertRaises(RequestError) as caught,
        ):
            discord_api.live_transport(discord_api.BASE + "/channels/1/messages", {})
        self.assertEqual(caught.exception.code, "discord_not_released")
        dns.assert_not_called()
        opener.assert_not_called()

    @contextlib.contextmanager
    def opened(self, result):
        class Opener:
            def open(self, request, timeout):
                if isinstance(result, Exception):
                    raise result
                return result

        with (
            patch.object(discord_api, "RELEASED", True),
            patch.object(discord_api, "verify_public_dns"),
            patch.object(discord_api, "build_opener", return_value=Opener()) as build,
        ):
            yield build

    @staticmethod
    def reply(body):
        class Reply(io.BytesIO):
            headers = {"X-RateLimit-Remaining": "4"}
            status = 200

        return Reply(body)

    def test_live_transport_is_pinned_bounded_and_keeps_error_statuses(self):
        url = discord_api.BASE + "/channels/1/messages"
        with self.opened(self.reply(b"[]")) as build:
            answer = discord_api.live_transport(url, {"Authorization": "Bot x"})
            self.assertEqual((answer.status, answer.headers["x-ratelimit-remaining"]), (200, "4"))
            proxy, redirect = build.call_args.args
            self.assertEqual(proxy.proxies, {})
            self.assertIsInstance(redirect, discord_api.NoRedirect)
            for wrong in (
                "http://discord.com/api/v10/x",
                "https://discord.com.example.com/api/v10/x",
                "https://discord.com/api/v10",
                "https://cdn.discordapp.com/x",
            ):
                with self.assertRaises(RequestError) as caught:
                    discord_api.live_transport(wrong, {})
                self.assertEqual(caught.exception.code, "unsafe_network_destination")
        with self.opened(HTTPError(url, 302, "", {"Location": "x"}, io.BytesIO(b""))):
            self.assertEqual(discord_api.live_transport(url, {}).status, 302)
        with (
            self.opened(self.reply(b"x" * 2048)),
            patch.object(discord_api, "MAX_RESPONSE", 1024),
            self.assertRaises(DiscordError) as caught,
        ):
            discord_api.live_transport(url, {})
        self.assertEqual(caught.exception.code, "invalid_response")
        for failure in (
            URLError("secret detail"),
            TimeoutError(),
            ConnectionResetError(),
            IncompleteRead(b"secret detail"),
            BadStatusLine("secret detail"),
        ):
            with self.opened(failure), self.assertRaises(DiscordError) as caught:
                discord_api.live_transport(url, {})
            self.assertEqual(str(caught.exception), "Discord cannot be reached.")


class FakeFrameworks:
    """The used part of two macOS libraries. References are numbers, and their release is counted."""

    def __init__(self):
        self.objects, self.released, self.items, self.status = {}, [], {}, 0
        self.names = {}
        functions = {
            "CFRelease": self.released.append,
            "CFStringCreateWithCString": lambda _, text, encoding: self.new(text.decode()),
            "CFDataCreate": lambda _, data, size: self.new(data[:size]),
            "CFDataGetLength": lambda ref: len(self.objects[ref]),
            "CFDataGetBytePtr": self.pointer,
            "CFDictionaryCreate": self.dictionary,
            "SecItemAdd": self.add,
            "SecItemCopyMatching": self.copy,
            "SecItemUpdate": self.update,
            "SecItemDelete": self.delete,
        }

        class Library:
            pass

        for name, function in functions.items():
            # Plain functions accept the ctypes attributes that the store sets.
            setattr(Library, name, staticmethod(lambda *args, call=function: call(*args)))
        self.library = Library

    def new(self, value):
        reference = 1000 + len(self.objects)
        self.objects[reference] = value
        return reference

    def constant(self, library, name):
        return self.names.setdefault(name, 1 + len(self.names))

    def pointer(self, reference):
        self.buffer = ctypes.create_string_buffer(self.objects[reference])
        return ctypes.addressof(self.buffer)

    def dictionary(self, _, keys, values, count, key_calls, value_calls):
        names = {number: name for name, number in self.names.items()}
        return self.new(
            {names[keys[i]]: self.objects.get(values[i], values[i]) for i in range(count)}
        )

    def key(self, query):
        found = self.objects[query]
        assert found["kSecClass"] == self.names["kSecClassGenericPassword"]
        return found["kSecAttrService"], found["kSecAttrAccount"]

    def add(self, attributes, result):
        self.items[self.key(attributes)] = self.objects[attributes]["kSecValueData"]
        return self.status

    def copy(self, query, result):
        if self.status or self.key(query) not in self.items:
            return self.status or -25300
        result._obj.value = self.new(self.items[self.key(query)])
        return 0

    def update(self, query, change):
        if self.status or self.key(query) not in self.items:
            return self.status or -25300
        self.items[self.key(query)] = self.objects[change]["kSecValueData"]
        return 0

    def delete(self, query):
        return self.status or (0 if self.items.pop(self.key(query), None) else -25300)


class MemoryStore:
    def __init__(self):
        self.values = {}

    def read(self, account):
        return self.values.get(account)

    def write(self, account, value):
        self.values[account] = value

    def delete(self, account):
        self.values.pop(account, None)


class CredentialTests(Case):
    def test_secret_never_shows_itself(self):
        secret = credentials.parse_token(f"  {TOKEN}\r\n")
        self.assertEqual(secret.reveal(), TOKEN)
        for text in (repr(secret), str(secret), f"{secret}", repr([secret])):
            self.assertNotIn("MARKER", text)
        with self.assertRaises(TypeError):
            pickle.dumps(secret)

    def test_invalid_input_is_refused_without_repeating_it(self):
        webhook = f"https://discord.com/api/webhooks/1/{TOKEN}"
        for text in ("", "MARKER", TOKEN + "\nMARKER", webhook, "Bot " + TOKEN, "MARKER" * 100):
            self.assert_code("invalid_credential", credentials.parse_token, text)

    def test_redaction_covers_tokens_and_webhook_addresses(self):
        for text in (
            TOKEN,
            f"Authorization: Bot {TOKEN}",
            f"https://discord.com/api/webhooks/123/{TOKEN}?wait=true",
            "https://ptb.discordapp.com/api/v10/webhooks/123/MARKER_short",
        ):
            cleaned = sanitize_error(f"failed for {text} again")
            self.assertNotIn("MARKER", cleaned)
            self.assertNotIn("SYNTHETIC", cleaned)
            self.assertTrue(cleaned.startswith("failed for ") and cleaned.endswith(" again"))
        for text in ("Bot answered quickly", "akb.intelligence.providers failed", "v1.2.3"):
            self.assertEqual(sanitize_error(text), text)

    def test_submitted_content_is_not_mistaken_for_a_token(self):
        for text in (
            "https://example.com/a-long-synthetic-folder.release.a-long-synthetic-file-name-here.html",
            "Bot internationalization-and-localization-for-synthetic-apps",
            "https://discord.com/api/webhooks/reference",
            TOKEN,
        ):
            self.assertEqual(sanitize_metadata(text, max_len=512), text)
        self.assertEqual(sanitize_metadata("key sk-synthetic0001"), "key [redacted]")
        url = "https://example.com/a-long-synthetic-folder.release.a-long-synthetic-file-name-here"
        with database(self.cfg.database) as conn:
            inbox.submit_url(conn, self.cfg, url, title="Bot " + "synthetic-" * 5)
            row = conn.execute("SELECT * FROM inbox_submissions").fetchone()
        self.assertEqual((row["original_ref"], row["title"]), (url, "Bot " + "synthetic-" * 5))

    def test_failed_keyring_program_does_not_carry_its_output(self):
        error = subprocess.TimeoutExpired(["secret-tool"], 1, output=TOKEN.encode())
        with (
            patch.object(credentials.shutil, "which", return_value=str(self.root / "secret-tool")),
            patch.object(credentials.subprocess, "run", side_effect=error),
        ):
            found = self.assert_code(
                "credential_store_locked", credentials.SecretServiceStore().read, "one"
            )
        self.assertIsNone(found.__context__)
        self.assertIsNone(found.__cause__)

    def test_environment_token_is_taken_from_children(self):
        self.addCleanup(setattr, credentials, "_claimed", None)
        with patch.dict(os.environ, {credentials.ENVIRONMENT: TOKEN}):
            credentials.claim_environment()
            child = subprocess.run(
                [sys.executable, "-c", "import os; print(sorted(os.environ))"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(child.returncode, 0, child.stderr)
            self.assertNotIn(credentials.ENVIRONMENT, child.stdout)
            found = credentials.load("environment", self.cfg.workspace)
            self.assertEqual(found.reveal(), TOKEN)

    def test_no_other_source_is_tried(self):
        workspace, failure = self.cfg.workspace, credentials.unavailable("No store")
        with (
            patch.object(credentials, "_claimed", TOKEN),
            patch.object(credentials, "system_store", side_effect=failure),
        ):
            for call in (
                lambda: credentials.load("system", workspace),
                lambda: credentials.save(workspace, Secret(TOKEN)),
            ):
                self.assert_code("credential_store_unavailable", call)
        with patch.object(credentials, "_claimed", None):
            self.assertIsNone(credentials.load("environment", workspace))
        self.assertEqual(list(workspace.iterdir()), [])

    def test_macos_keychain_with_simulated_libraries(self):
        fake = FakeFrameworks()
        for name, value in (
            ("frameworks", lambda: (fake.library, fake.library)),
            ("constant", fake.constant),
            ("address", fake.constant),
        ):
            patcher = patch.object(credentials, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        store = credentials.KeychainStore()
        self.assertIsNone(store.read("one"))
        for value in (TOKEN, OTHER_TOKEN):
            store.write("one", value)
            self.assertEqual(store.read("one"), value)
        self.assertIsNone(store.read("two"))
        self.assertEqual(list(fake.items), [(credentials.SERVICE, "one")])
        for status, code in (
            (-25308, "credential_store_locked"),
            (-25293, "credential_store_locked"),
            (-25291, "credential_store_unavailable"),
        ):
            fake.status = status
            for call in (
                lambda: store.read("one"),
                lambda: store.write("one", TOKEN),
                lambda: store.delete("one"),
            ):
                self.assert_code(code, call)
        fake.status = 0
        store.delete("one")
        store.delete("one")
        self.assertIsNone(store.read("one"))
        # Every created object is released exactly once.
        self.assertEqual(sorted(fake.released), sorted(fake.objects))

    def test_missing_macos_libraries_are_reported(self):
        with patch.object(credentials.ctypes, "CDLL", side_effect=OSError("no such library")):
            self.assert_code("credential_store_unavailable", credentials.KeychainStore)

    def test_other_operating_systems_are_refused(self):
        with patch.object(credentials, "SUPPORTED", False):
            for source in ("system", "environment", "systemd"):
                self.assert_code(
                    "credential_store_unsupported", credentials.load, source, self.root
                )

    def test_workspaces_have_separate_entries(self):
        self.assertNotEqual(
            credentials.account(self.root / "one"), credentials.account(self.root / "two")
        )

    @unittest.skipUnless(credentials.LINUX, "systemd is a Linux service")
    def test_systemd_credential(self):
        load = credentials.load
        with patch.dict(os.environ):
            os.environ.pop("CREDENTIALS_DIRECTORY", None)
            self.assert_code("credential_store_unavailable", load, "systemd", self.root)
            os.environ["CREDENTIALS_DIRECTORY"] = str(self.root)
            self.assertIsNone(load("systemd", self.root))
            path = self.root / credentials.SYSTEMD_NAME
            path.write_text(TOKEN + "\n")
            self.assertEqual(load("systemd", self.root).reveal(), TOKEN)
            path.unlink()
            path.symlink_to(self.root / "elsewhere")
            self.assert_code("credential_store_unavailable", load, "systemd", self.root)
            path.unlink()
            os.mkfifo(path)
            self.assert_code("credential_store_unavailable", load, "systemd", self.root)

    @unittest.skipUnless(credentials.LINUX, "secret-tool is a Linux program")
    def test_secret_tool_receives_the_token_only_through_stdin(self):
        tool, kept, log = (self.root / name for name in ("secret-tool", "kept", "log"))
        tool.write_text(
            textwrap.dedent(
                f"""\
                #!/bin/sh
                echo "$@" >> '{log}'
                if [ -e '{self.root}/locked' ]; then echo "is locked" >&2; exit 1; fi
                case "$1" in
                  store) cat > '{kept}' ;;
                  lookup) [ -e '{kept}' ] && cat '{kept}' ;;
                  clear) rm -f '{kept}' ;;
                esac
                """
            )
        )
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
        workspace = self.cfg.workspace
        with patch.dict(os.environ, {"PATH": f"{self.root}:{os.environ['PATH']}"}):
            self.assertIsNone(credentials.load("system", workspace))
            credentials.save(workspace, Secret(TOKEN))
            self.assertEqual(credentials.load("system", workspace).reveal(), TOKEN)
            credentials.remove(workspace)
            self.assertIsNone(credentials.load("system", workspace))
            (self.root / "locked").touch()
            for call in (
                lambda: credentials.load("system", workspace),
                lambda: credentials.save(workspace, Secret(TOKEN)),
                lambda: credentials.remove(workspace),
            ):
                self.assert_code("credential_store_unavailable", call)
            tool.write_text("#!/bin/sh\nexec sleep 5\n")
            with patch.object(credentials, "TOOL_SECONDS", 0.2):
                self.assert_code("credential_store_locked", credentials.load, "system", workspace)
        self.assertNotIn("MARKER", log.read_text())
        with patch.dict(os.environ, {"PATH": str(self.root / "empty")}):
            self.assert_code("credential_store_unavailable", credentials.load, "system", workspace)

    @unittest.skipUnless(
        (os.name == "nt" or credentials.MACOS)
        and os.environ.get("AKB_TEST_CREDENTIAL_STORE") == "1",
        "Opt-in: writes and removes one synthetic entry in the Windows or macOS store",
    )
    def test_real_store_of_this_computer(self):
        store, name = credentials.system_store(), f"test-{uuid.uuid4()}"
        self.addCleanup(store.delete, name)
        self.assertIsNone(store.read(name))
        for value in (TOKEN, OTHER_TOKEN):
            store.write(name, value)
            self.assertEqual(store.read(name), value)
        store.delete(name)
        self.assertIsNone(store.read(name))


def stdin_of(text, terminal=False):
    stream = io.StringIO(text)
    stream.isatty = lambda: terminal
    return stream


class CommandTests(Case):
    def setUp(self):
        super().setUp()
        self.store = MemoryStore()
        self.settings = self.root / "config.toml"
        self.write_settings()
        self.output = ""
        for patcher in (
            patch.object(credentials, "system_store", lambda: self.store),
            patch.object(discord_api, "live_transport", self.fake),
            patch.object(discord_api, "RELEASED", True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write_settings(self, source="system"):
        self.settings.write_text(
            f'[paths]\nworkspace = "{self.cfg.workspace.as_posix()}"\n[discord]\n'
            f'channel_id = "{CHANNEL}"\nsender_ids = ["{WEBHOOK}", "{OWNER}"]\n'
            f'credential_source = "{source}"\n',
            encoding="utf-8",
        )

    def run_main(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            patch.object(sys, "stdin", stdin_of(stdin)),
        ):
            code = main(["--config", str(self.settings), *args])
        self.output += out.getvalue() + err.getvalue()
        return code, out.getvalue(), err.getvalue()

    def akb(self, *args, code=0, stdin=""):
        result, out, err = self.run_main("discord", *args, stdin=stdin)
        self.assertEqual(result, code, out + err)
        return json.loads(out) if "--json" in args else out + err

    def refused(self, *args, stdin=""):
        return self.akb(*args, "--json", code=2, stdin=stdin)["error"]["code"]

    def assert_no_secret(self):
        for marker in ("MARKER", "SECOND"):
            self.assertNotIn(marker, self.output)
            for path in self.root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(marker.encode(), path.read_bytes(), path)

    def test_setup_sync_status_and_disconnect(self):
        result = self.akb("setup", "--token-stdin", "--json", stdin=TOKEN + "\n")
        self.assertEqual((result["created"], result["token_stored"]), (True, True))
        self.fake.fill(150)
        self.assertIn("Older messages remain", self.akb("sync", "--pages", "1"))
        self.assertTrue(self.akb("sync", "--json")["complete"])
        sent = len(self.fake.requests)
        status = self.akb("status", "--json")
        self.assertEqual(status["messages"]["waiting"], 0)
        self.assertEqual(status["messages"]["submitted"], 150)
        self.assertEqual(status["credential"], {"source": "system", "state": "present"})
        self.assertIn("submitted 150", self.akb("status"))
        self.assertEqual(len(self.fake.requests), sent)
        with database(self.cfg.database, readonly=True) as conn:
            for table in ("inbox_submissions", "processing_jobs", "sources"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 150)
        self.assertTrue(self.akb("disconnect", "--json")["token_removed"])
        self.assertEqual(self.store.values, {})
        self.assertEqual(self.refused("sync"), "credential_missing")
        self.assertEqual(self.akb("status", "--json")["messages"]["submitted"], 150)
        self.assert_no_secret()

    def test_token_that_fails_never_replaces_a_working_one(self):
        self.akb("setup", "--token-stdin", stdin=TOKEN)
        before = dict(self.store.values)
        self.assertEqual(
            self.refused("setup", "--new-token", "--token-stdin", stdin=OTHER_TOKEN),
            "token_rejected",
        )
        self.assertEqual(self.store.values, before)
        self.fake.token = OTHER_TOKEN
        self.assertEqual(self.refused("sync"), "token_rejected")
        self.akb("setup", "--token-stdin", stdin=OTHER_TOKEN)
        self.assertTrue(self.akb("sync", "--json")["complete"])
        self.assertFalse(self.akb("setup", "--json")["token_stored"])
        self.assert_no_secret()

    def test_unavailable_store_stops_before_the_token_is_read(self):
        failure = credentials.unavailable("No store")
        with patch.object(credentials, "system_store", side_effect=failure):
            self.assertEqual(
                self.refused("setup", "--token-stdin", stdin=TOKEN), "credential_store_unavailable"
            )
            status = self.akb("status", "--json")
            self.assertEqual(status["credential"]["state"], "unavailable")
        self.assertEqual(self.fake.requests, [])
        self.assert_no_secret()

    def test_headless_source_stores_nothing(self):
        self.addCleanup(setattr, credentials, "_claimed", None)
        self.write_settings("environment")
        self.assertEqual(self.refused("setup", "--token-stdin", stdin=TOKEN), "invalid_request")
        self.assertEqual(self.refused("setup"), "credential_missing")
        for command in ("setup", "sync"):
            with patch.dict(os.environ, {credentials.ENVIRONMENT: TOKEN}):
                self.akb(command)
                self.assertNotIn(credentials.ENVIRONMENT, os.environ)
        self.assertFalse(self.akb("disconnect", "--json")["token_removed"])
        self.assertEqual(self.store.values, {})
        self.assert_no_secret()

    def test_typed_token_is_never_echoed(self):
        def visible(prompt):
            warnings.warn("Can not control echo", getpass.GetPassWarning)
            self.fail("The token would be visible")

        with patch.object(sys, "stdin", stdin_of("", terminal=True)):
            with patch.object(getpass, "getpass", return_value=TOKEN):
                self.assertEqual(discord_cli.ask_token(False).reveal(), TOKEN)
            with patch.object(getpass, "getpass", visible):
                self.assert_code("invalid_credential", discord_cli.ask_token, False)
        with patch.object(sys, "stdin", stdin_of("")):
            self.assert_code("invalid_credential", discord_cli.ask_token, False)

    def test_byte_order_mark_before_a_piped_token_is_accepted(self):
        for mark in ("\ufeff", "\xef\xbb\xbf", "\u2229\u2557\u2510"):
            with patch.object(sys, "stdin", stdin_of(mark + TOKEN + "\r\n")):
                self.assertEqual(discord_cli.ask_token(True).reveal(), TOKEN)

    def test_second_command_is_refused_while_one_runs(self):
        self.akb("setup", "--token-stdin", stdin=TOKEN)
        with file_lock(self.cfg.workspace / "discord.lock", "busy"):
            self.assertIn("Another Discord command", self.akb("sync", code=1))
        self.akb("sync")

    def test_closed_gate_refuses_without_a_token_or_a_request(self):
        with patch.object(discord_api, "RELEASED", False):
            for command in ("setup", "sync"):
                self.assertEqual(self.refused(command), "discord_not_released")
            self.assertFalse(self.akb("status", "--json")["available"])
            self.akb("disconnect")
        self.assertEqual((self.fake.requests, self.store.values), ([], {}))
        self.assertFalse(self.cfg.database.exists())

    def test_real_transport_behind_the_closed_gate_opens_no_connection(self):
        self.store.write(credentials.account(self.cfg.workspace), TOKEN)
        failure = AssertionError("A connection was attempted")
        with (
            patch.object(discord_api, "RELEASED", False),
            patch.object(discord_api, "live_transport", REAL_TRANSPORT),
            patch("socket.socket", side_effect=failure),
            patch("socket.getaddrinfo", side_effect=failure),
        ):
            for command in ("setup", "sync"):
                self.assertEqual(self.refused(command), "discord_not_released")
            # The second barrier holds even if a command forgot the first one.
            with self.assertRaises(RequestError) as caught:
                discord_cli.run_sync(self.cfg, 1)
            self.assertEqual(caught.exception.code, "discord_not_released")
            with self.assertRaises(RequestError) as caught:
                discord_cli.run_setup(self.cfg, new_token=False, from_stdin=False)
            self.assertEqual(caught.exception.code, "discord_not_released")

    def test_choosing_between_setup_messages(self):
        self.fake.put(START + 1, text="Between")
        self.fake.put(START + 2, text="AKB setup")
        self.assertEqual(
            self.refused("setup", "--token-stdin", stdin=TOKEN), "setup_message_ambiguous"
        )
        # The token works and is kept, so the second attempt does not ask for it.
        self.assertEqual(len(self.store.values), 1)
        text = self.akb("setup", "--start-message", str(START + 2))
        self.assertIn("1 earlier message(s) are not collected", text)
        self.assertEqual(self.refused("setup", "--start-message", str(START)), "invalid_request")
        self.assertEqual(self.akb("setup", "--json")["start_message_id"], str(START + 2))
        self.assert_no_secret()

    def test_rate_limit_during_setup_is_remembered(self):
        self.akb("setup", "--token-stdin", stdin=TOKEN)
        self.fake.before = lambda number, url: self.fake.answer({"retry_after": 90}, 429)
        self.assertEqual(self.refused("setup"), "rate_limited")
        sent = len(self.fake.requests)
        self.assertEqual(self.refused("sync"), "rate_limited")
        self.assertEqual(len(self.fake.requests), sent)

    def test_token_typed_in_the_wrong_place_is_not_repeated(self):
        for arguments in (("setup", TOKEN), ("setup", "--token", TOKEN), (TOKEN,)):
            error = io.StringIO()
            with redirect_stderr(error), self.assertRaises(SystemExit):
                main(["discord", *arguments])
            self.assertNotIn("MARKER", error.getvalue())
        webhook = f"https://discord.com/api/webhooks/123456/{TOKEN}"
        for key in ("channel_id", "sender_ids", "credential_source"):
            for value in (TOKEN, webhook):
                self.assertNotEqual(self.run_main("config", "set", f"discord.{key}", value)[0], 0)
        self.assert_no_secret()
        with self.settings.open("a", encoding="utf-8") as handle:
            handle.write(f'token = "{TOKEN}"\n')
        for command in ("show", "validate"):
            self.run_main("config", command)
            self.run_main("config", command, "--json")
        self.akb("status")
        self.assertNotIn("MARKER", self.output)

    def test_agents_see_neither_the_settings_nor_the_state(self):
        self.akb("setup", "--token-stdin", stdin=TOKEN)
        self.assertEqual(self.run_main("permissions", "profile", "read-only", "--yes")[0], 0)
        self.assertEqual(self.run_main("permissions", "grant", "config.read", "--yes")[0], 0)
        self.assertEqual(self.run_main("permissions", "grant", "config.write", "--yes")[0], 0)
        gateway, _ = open_agent(self.settings, environ={})
        settings = {item["key"]: item for item in gateway.invoke("config.get", {})["settings"]}
        for name in ("channel_id", "sender_ids", "credential_source"):
            item = settings[f"discord.{name}"]
            self.assertTrue(item["redacted"])
            self.assertIsNone(item["effective"])
            with self.assertRaises(AKBError):
                gateway.invoke("config.set", {"updates": {f"discord.{name}": "1"}})
        for name in ("setup", "status", "sync", "disconnect"):
            with self.assertRaises(AKBError):
                gateway.invoke(f"discord.{name}", {})
        self.assertFalse([i for i in gateway.discover() if "discord" in i["operation"]])

    def test_only_owner_capture_paths_use_discord(self):
        def discord_import(node):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("akb.discord_"):
                return True
            return isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                item.name.rsplit(".", 1)[-1].startswith("discord_") for item in node.names
            )

        source = Path(storage.__file__).parent
        users = {
            path.name
            for path in source.rglob("*.py")
            if any(discord_import(node) for node in ast.walk(ast.parse(path.read_text("utf-8"))))
        }
        self.assertEqual(
            users,
            {
                "cli.py",
                "discord_attachment.py",
                "discord_cli.py",
                "discord_delivery.py",
                "discord_sync.py",
                "queue_watch.py",
            },
        )

    def test_missing_configuration(self):
        self.settings.write_text(
            f'[paths]\nworkspace = "{self.cfg.workspace.as_posix()}"\n', encoding="utf-8"
        )
        self.assertEqual(self.refused("setup"), "discord_not_configured")
        self.assertIn("No channel is set", self.akb("status"))

    def test_settings_are_validated_and_hidden_from_agents(self):
        ids = "123456789012345678, 42"
        self.assertEqual(self.run_main("config", "set", "discord.sender_ids", ids)[0], 0)
        loaded = load_config(self.settings, environ={})
        self.assertEqual(loaded.discord.sender_ids, ("123456789012345678", "42"))
        for key, value in (
            ("channel_id", "general"),
            ("channel_id", str(1 << 63)),
            ("channel_id", "012"),
            ("sender_ids", "1,x"),
            ("sender_ids", ",".join(map(str, range(1, 30)))),
            ("credential_source", "file"),
        ):
            with self.subTest(key=key, value=value):
                self.assertNotEqual(self.run_main("config", "set", f"discord.{key}", value)[0], 0)
        for key in ("channel_id", "sender_ids", "credential_source"):
            described = self.run_main("config", "describe", f"discord.{key}", "--json")[1]
            self.assertTrue(json.loads(described)["setting"]["sensitive"])
        for name in ("setup", "status", "sync", "disconnect"):
            self.assertFalse(OPERATIONS[f"discord.{name}"].agent)


class MigrationTests(unittest.TestCase):
    def test_every_earlier_version_is_upgraded_without_touching_rows(self):
        parts = [
            storage.SCHEMA,
            storage.KNOWLEDGE_SCHEMA,
            storage.SEARCH_SCHEMA,
            storage.ORGANIZATION_SCHEMA,
            storage.QUEUE_SCHEMA,
            storage.CHECKPOINT_SCHEMA,
            storage.SCHEDULER_SCHEMA,
        ]
        for version in range(1, 8):
            with self.subTest(version), tempfile.TemporaryDirectory() as folder:
                path = Path(folder).resolve() / "state.sqlite3"
                conn = sqlite3.connect(path)
                conn.executescript("".join(parts[:version]))
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)
                conn.execute("INSERT INTO sources(id, payload) VALUES ('instagram-41', '{}')")
                conn.commit()
                names = [
                    row[0]
                    for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
                ]
                before = {n: conn.execute(f'SELECT * FROM "{n}"').fetchall() for n in names}
                conn.close()
                original = path.read_bytes()
                with database(path, readonly=True) as conn:
                    self.assertFalse(storage.remote(conn))
                self.assertEqual(path.read_bytes(), original)
                broken = "BEGIN IMMEDIATE; CREATE TABLE remote_channels(id); SELECT bad; COMMIT;"
                with patch("akb.storage.REMOTE_SCHEMA", broken):
                    with self.assertRaises(sqlite3.Error), database(path):
                        self.fail("The upgrade must not succeed")
                with database(path, readonly=True) as conn:
                    # Each version is complete or absent, so the file stays usable.
                    found = conn.execute("PRAGMA user_version").fetchone()[0]
                    self.assertEqual(found, storage.SCHEDULER_VERSION)
                    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_schema")}
                    self.assertTrue(storage.REMOTE_TABLES.isdisjoint(tables))
                with database(path) as conn:
                    self.assertTrue(storage.remote(conn))
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 11)
                    self.assertEqual(
                        conn.execute("SELECT * FROM telegram_connection").fetchall(), []
                    )
                    self.assertEqual(conn.execute("SELECT * FROM telegram_messages").fetchall(), [])
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                    for name in names:
                        rows = conn.execute(f'SELECT * FROM "{name}"').fetchall()
                        self.assertEqual(list(map(tuple, rows)), before[name], name)

    def version_seven(self, root):
        """A workspace with real inbox, queue and index rows, as the previous version left it."""
        workspace = root / "workspace"
        workspace.mkdir()
        cfg = load_config(None, overrides={"paths.workspace": str(workspace)}, environ={})
        with database(cfg.database) as conn:
            inbox.submit_text(conn, cfg, "Use a 280ms synthetic transition.", title="One")
            inbox.submit_url(conn, cfg, "https://github.com/example/synthetic")
            for table in (
                "remote_messages",
                "remote_channels",
                "telegram_messages",
                "telegram_connection",
                *storage.TELEGRAM_LIFECYCLE_TABLES,
                *storage.TELEGRAM_ENCRYPTED_TABLES,
            ):
                conn.execute(f"DROP TABLE {table}")
            conn.execute("PRAGMA user_version = 7")
            conn.commit()
        return cfg.database

    @staticmethod
    def rows(path):
        conn = sqlite3.connect(path)
        try:
            names = [
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
                if row[0]
                not in storage.REMOTE_TABLES
                | storage.TELEGRAM_TABLES
                | storage.TELEGRAM_LIFECYCLE_TABLES
                | storage.TELEGRAM_ENCRYPTED_TABLES
            ]
            return {name: conn.execute(f'SELECT * FROM "{name}"').fetchall() for name in names}
        finally:
            conn.close()

    def test_process_end_during_the_upgrade_keeps_version_seven(self):
        script = textwrap.dedent(
            """
            import os, sqlite3, sys
            sys.path.insert(0, sys.argv[1])
            from pathlib import Path
            from akb import storage
            stop, seen, connect = int(sys.argv[3]), [], sqlite3.connect
            def trace(statement):
                if statement.split()[0].rstrip(";") in {"BEGIN", "CREATE", "COMMIT"} or "= 8" in statement:
                    seen.append(statement)
                    if len(seen) == stop:
                        os._exit(9)
            def opened(*args, **kwargs):
                conn = connect(*args, **kwargs)
                conn.set_trace_callback(trace)
                return conn
            storage.sqlite3.connect = opened
            storage.TELEGRAM_SCHEMA = ""
            storage.TELEGRAM_LIFECYCLE_SCHEMA = ""
            storage.TELEGRAM_ENCRYPTED_SCHEMA = ""
            with storage.database(Path(sys.argv[2])):
                print(len(seen))
            """
        )
        source = str(Path(storage.__file__).parents[1])

        def run(path, stop):
            return subprocess.run(
                [sys.executable, "-B", "-c", script, source, str(path), str(stop)],
                capture_output=True,
                text=True,
                timeout=60,
            )

        with tempfile.TemporaryDirectory() as folder:
            path = self.version_seven(Path(folder).resolve())
            before, original = self.rows(path), path.read_bytes()
            self.assertEqual(len(before["inbox_submissions"]), 2)
            done = run(path, 0)
            self.assertEqual(done.returncode, 0, done.stderr)
            total = int(done.stdout)
            self.assertEqual(total, 6)
            self.assertEqual(self.rows(path), before)
            for stop in range(1, total + 1):
                with self.subTest(stop):
                    path.write_bytes(original)
                    self.assertEqual(run(path, stop).returncode, 9)
                    conn = sqlite3.connect(path)
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
                    conn.close()
                    self.assertEqual(version, 7)
                    self.assertTrue(storage.REMOTE_TABLES.isdisjoint(names))
                    self.assertEqual(self.rows(path), before)
                    with database(path) as conn:
                        self.assertTrue(storage.remote(conn))
                    self.assertEqual(self.rows(path), before)

    def test_several_processes_can_upgrade_at_once(self):
        script = (
            "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path\n"
            "from akb.storage import database\n"
            "with database(Path(sys.argv[2]), timeout=30): pass"
        )
        with tempfile.TemporaryDirectory() as folder:
            path = self.version_seven(Path(folder).resolve())
            before = self.rows(path)
            command = [sys.executable, "-B", "-c", script, str(Path(storage.__file__).parents[1])]
            running = [
                subprocess.Popen([*command, str(path)], stderr=subprocess.PIPE) for _ in range(4)
            ]
            for process in running:
                self.assertEqual(process.communicate()[1], b"")
                self.assertEqual(process.returncode, 0)
            self.assertEqual(self.rows(path), before)

    def test_incomplete_version_eight_file_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "state.sqlite3"
            with database(path) as conn:
                conn.execute("DROP TABLE remote_messages")
            with self.assertRaises(AKBError), database(path):
                self.fail("An incomplete database must not open")


if __name__ == "__main__":
    unittest.main()
