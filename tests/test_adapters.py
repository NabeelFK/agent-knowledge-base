"""Deterministic tests for Phase 7 source adapters, unified ingestion, safety, and permissions."""

import contextlib
import io
import json
import stat
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from akb import adapters, cli, collections, ingestion, permissions
from akb.authorization import open_agent
from akb.config import load_config
from akb.config_service import ConfigurationService
from akb.errors import RequestError
from akb.importers.instagram import ImportResult, normalize_url, parse_export, parse_post
from akb.importers.tiktok import parse_tiktok_export
from akb.network_safety import validate_public_url, verify_public_dns
from akb.paths import SOURCE_ID, expected_key
from akb.permissions import PolicyStore
from akb.processing import extraction_mode
from akb.records import decide
from akb.storage import database, save_import


class NetworkSafetyTests(unittest.TestCase):
    def test_rejects_unsafe_schemes_credentials_ports_ips_and_metadata_hosts(self):
        bad_urls = [
            "",
            "file:///etc/passwd",
            "ftp://example.com/file",
            "https://user:pass@example.com/path",
            "https://example.com:8443/path",
            "http://example.com:443/path",
            "https://127.0.0.1/admin",
            "https://169.254.169.254/latest/meta-data/",
            "https://10.0.0.1/internal",
            "https://localhost/test",
            "https://metadata.google.internal/computeMetadata/v1/",
            "https://exämple.com/idn",
            "https://example.com/has space",
        ]
        for url in bad_urls:
            with self.assertRaises(RequestError, msg=f"Should reject {url!r}"):
                validate_public_url(url)

    def test_strips_tracking_parameters_and_preserves_original(self):
        v = validate_public_url(
            "https://example.com/guide?ref=docs&utm_source=ig&fbclid=123&igsh=abc"
        )
        self.assertEqual(v.normalized, "https://example.com/guide?ref=docs")
        self.assertIn("utm_source=ig", v.original)

    def test_dns_check_rejects_private_or_loopback_resolution(self):
        with patch(
            "socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("127.0.0.1", 443))],
        ):
            with self.assertRaises(RequestError) as ctx:
                verify_public_dns("evil.example")
            self.assertEqual(ctx.exception.code, "unsafe_network_destination")


class AdapterAndNormalizationTests(unittest.TestCase):
    def test_registry_and_url_detection(self):
        listed = [item["adapter"] for item in adapters.list_adapters()]
        self.assertEqual(listed, ["instagram", "tiktok", "github", "web"])

        # Instagram variants normalize to identical source_id
        ig1 = adapters.detect_url("https://www.instagram.com/reel/AbC_123/?igsh=xyz")[1]
        ig2 = adapters.detect_url("https://m.instagram.com/reels/AbC_123/?utm_source=share")[1]
        ig3 = adapters.detect_url("https://instagr.am/reel/AbC_123/")[1]
        # A link copied from a profile names the account first.
        ig4 = adapters.detect_url("https://www.instagram.com/synthetic.maker/reel/AbC_123/")[1]
        self.assertEqual((ig4.adapter, ig4.canonical_url), ("instagram", ig3.canonical_url))
        # The code in a share link is not the post's code, so the post stays unknown offline.
        share = adapters.detect_url("https://instagram.com/share/reel/BAsynthetic/?igsh=x")[1]
        self.assertRegex(share.source_id, r"^instagram-share-[a-f0-9]{24}$")
        self.assertRegex(share.source_id, SOURCE_ID)
        self.assertFalse(share.identity_resolved)
        self.assertEqual(share.canonical_url, "https://www.instagram.com/share/reel/BAsynthetic/")
        with self.assertRaises(RequestError):
            adapters.detect_url("https://www.instagram.com/share/a/b/c/")
        with self.assertRaises(ValueError):
            normalize_url("https://www.instagram.com/share/reel/BAsynthetic/")
        # Other Instagram pages stay ordinary web references.
        self.assertEqual(
            adapters.detect_url("https://www.instagram.com/synthetic.maker/")[1].adapter, "web"
        )
        self.assertEqual(ig1.source_id, ig2.source_id)
        self.assertEqual(ig1.source_id, ig3.source_id)
        self.assertEqual(ig1.canonical_url, "https://www.instagram.com/reel/AbC_123/")
        self.assertEqual(ig1.platform, "instagram")

        # TikTok canonical video, photo, and unresolved short URL
        tt_vid = adapters.detect_url(
            "https://www.tiktok.com/@creator_one/video/7123456789012345678?is_from_webapp=1"
        )[1]
        self.assertEqual(tt_vid.source_id, "tiktok-7123456789012345678")
        self.assertEqual(tt_vid.kind, "video")
        self.assertTrue(tt_vid.identity_resolved)
        self.assertEqual(tt_vid.creator, "creator_one")

        tt_photo = adapters.detect_url(
            "https://www.tiktok.com/@creator_one/photo/7123456789012345679"
        )[1]
        self.assertEqual(tt_photo.kind, "photo")
        self.assertTrue(tt_photo.identity_resolved)

        tt_short = adapters.detect_url("https://vm.tiktok.com/ZM8abcXYZ/")[1]
        self.assertTrue(tt_short.source_id.startswith("tiktok-short-"))
        self.assertFalse(tt_short.identity_resolved)

        # GitHub canonical repo and documentation path
        gh_repo = adapters.detect_url("https://github.com/Owner/MyRepo.git")[1]
        gh_repo2 = adapters.detect_url("https://www.github.com/owner/myrepo")[1]
        self.assertEqual(gh_repo.source_id, gh_repo2.source_id)
        self.assertEqual(gh_repo.canonical_url, "https://github.com/owner/myrepo")
        self.assertEqual(gh_repo.kind, "repository")

        gh_doc = adapters.detect_url("https://github.com/Owner/MyRepo/blob/main/docs/README.md")[1]
        self.assertEqual(gh_doc.kind, "documentation")

        # Generic public web reference
        web = adapters.detect_url("https://docs.python.org/3/library/urllib.html?utm_medium=x")[1]
        self.assertEqual(web.platform, "web")
        self.assertEqual(web.canonical_url, "https://docs.python.org/3/library/urllib.html")


class TikTokExportAndSafeArchiveTests(unittest.TestCase):
    def test_tiktok_json_txt_and_zip_separation_of_favorites_vs_likes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # JSON export with Favorite Videos + Like List
            jpath = root / "user_data_tiktok.json"
            jpath.write_text(
                json.dumps(
                    {
                        "Activity": {
                            "Favorite Videos": {
                                "FavoriteVideoList": [
                                    {
                                        "Date": "2026-05-14 15:30:22",
                                        "Link": "https://www.tiktok.com/@dev/video/7000000000000000001",
                                    },
                                    {
                                        "Date": "2026-05-14 15:31:00",
                                        "Link": "https://www.tiktok.com/@dev/video/7000000000000000001",
                                    },
                                ]
                            },
                            "Like List": {
                                "ItemFavoriteList": [
                                    {
                                        "Date": "2026-05-10 10:00:00",
                                        "Link": "https://www.tiktok.com/@other/video/7000000000000000002",
                                    }
                                ]
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            fav_only = parse_tiktok_export(jpath, include_liked=False)
            self.assertEqual(len(fav_only.sources), 1)
            self.assertEqual(fav_only.counts["duplicate_in_export"], 1)
            self.assertEqual(fav_only.sources[0]["evidence_state"], "insufficient_evidence")
            self.assertEqual(fav_only.sources[0]["availability"], "registered")

            with_likes = parse_tiktok_export(jpath, include_liked=True)
            self.assertEqual(len(with_likes.sources), 2)
            origins = {s["provenance"][0]["origin"] for s in with_likes.sources}
            self.assertEqual(origins, {"tiktok_favorites_export", "tiktok_liked_export"})

            # TXT export
            tpath = root / "Favorite Videos.txt"
            tpath.write_text(
                "Date: 2026-05-14 15:30:22\nLink: https://www.tiktok.com/@dev/video/7000000000000000003\n",
                encoding="utf-8",
            )
            txt_res = parse_tiktok_export(tpath)
            self.assertEqual(len(txt_res.sources), 1)
            self.assertEqual(txt_res.sources[0]["id"], "tiktok-7000000000000000003")

            # Safe ZIP archive: reads recognized file, ignores unrelated personal data
            zpath = root / "export.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("Profile/private_phone.txt", "SECRET_PERSONAL_DATA")
                zf.writestr("user_data_tiktok.json", jpath.read_text(encoding="utf-8"))
            zip_res = parse_tiktok_export(zpath)
            self.assertEqual(len(zip_res.sources), 1)
            self.assertNotIn("SECRET_PERSONAL_DATA", json.dumps(zip_res.sources))

            # Unsafe ZIP with path traversal must fail closed
            bad_zip = root / "traversal.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.json", "{}")
            with self.assertRaises(RequestError):
                parse_tiktok_export(bad_zip)

            # Unsafe ZIP with symlink must fail closed
            sym_zip = root / "symlink.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                info = zipfile.ZipInfo("user_data_tiktok.json")
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, "/etc/passwd")
            with self.assertRaises(RequestError):
                parse_tiktok_export(sym_zip)


class IngestionReconciliationAndPermissionTests(unittest.TestCase):
    def test_instagram_export_and_url_reconcile_without_duplicate_or_data_loss(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(ws)}, environ={})
            posts_file = root / "saved_posts.json"
            posts_file.write_text(
                json.dumps(
                    {
                        "saved_saved_media": [
                            {
                                "title": "creator_a",
                                "string_list_data": [
                                    {
                                        "href": "https://www.instagram.com/reel/SyNTh01/",
                                        "timestamp": 1700000000,
                                    }
                                ],
                                "label_values": [
                                    {"label": "Caption", "value": "Original saved caption text"}
                                ],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            imported = parse_export(posts_file, None)
            with database(cfg.database) as conn:
                save_import(conn, imported)
                # Submit same source via individual mobile URL with tracking params
                res = ingestion.register_url(
                    conn, "https://m.instagram.com/reels/SyNTh01/?igsh=track123", dry_run=False
                )
                self.assertEqual(res["action"], "reconciled")
                self.assertEqual(res["source_id"], imported.posts[0]["id"])
                rows = conn.execute("SELECT id, payload FROM sources").fetchall()
                self.assertEqual(len(rows), 1)
                stored = json.loads(rows[0]["payload"])
                # Original caption preserved
                self.assertIn("Original saved caption text", stored["captions"])
                self.assertIn(
                    "https://m.instagram.com/reels/SyNTh01/?igsh=track123", stored["original_urls"]
                )

    def test_tiktok_short_url_resolution_reconciles_existing_and_preserves_collections(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(ws)}, environ={})
            with database(cfg.database) as conn:
                # 1. Register canonical TikTok video and short URL offline
                canon = ingestion.register_url(
                    conn, "https://www.tiktok.com/@alice/video/7999999999999999999"
                )
                short = ingestion.register_url(conn, "https://vm.tiktok.com/ZM9Short01/")
                self.assertFalse(short["identity_resolved"])
                # Add short URL source to a collection
                col = collections.create(conn, "Saved Clips")["id"]
                collections.change_members(conn, col, [("source", short["source_id"])], add=True)

                # Dry-run resolve must make zero network calls
                with patch("akb.ingestion.safe_resolve_redirect", side_effect=AssertionError):
                    dry = ingestion.resolve_source(conn, short["source_id"], dry_run=True)
                self.assertTrue(dry["dry_run"])
                self.assertFalse(dry["network_accessed"])

                # Mocked resolve merges short URL into existing canonical source & preserves collection link
                with patch(
                    "akb.ingestion.safe_resolve_redirect",
                    return_value=(
                        "https://www.tiktok.com/@alice/video/7999999999999999999",
                        [
                            "https://vm.tiktok.com/ZM9Short01/",
                            "https://www.tiktok.com/@alice/video/7999999999999999999",
                        ],
                    ),
                ):
                    resolved = ingestion.resolve_source(conn, short["source_id"], dry_run=False)
                self.assertEqual(resolved["source_id"], canon["source_id"])
                self.assertEqual(resolved["action"], "merged_into_existing")
                # Short ID removed, canonical retains collection membership
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 1)
                members = collections.members(conn, col)
                self.assertEqual(members["members"][0]["id"], canon["source_id"])

    def test_instagram_share_link_becomes_the_post_it_leads_to(self):
        share = "https://www.instagram.com/share/reel/BAsynthetic/"
        post = "https://www.instagram.com/reel/AbC_123/?igsh=synthetic"
        requested = []

        class Opener:
            def __init__(self, location):
                self.location = location

            def open(self, request, timeout):
                requested.append((request.get_method(), request.full_url))
                if self.location is None:
                    return contextlib.nullcontext(Mock(geturl=lambda: request.full_url))
                raise HTTPError(request.full_url, 302, "", {"Location": self.location}, None)

        def resolve(conn, location):
            requested.clear()
            key = ingestion.register_url(conn, share)["source_id"]
            with (
                patch("akb.network_safety.verify_public_dns"),
                patch("akb.network_safety.build_opener", return_value=Opener(location)),
            ):
                return ingestion.resolve_source(conn, key)

        with tempfile.TemporaryDirectory() as td, database(Path(td) / "state.sqlite3") as conn:
            # A login page, another site or no redirect at all leaves the link as it was.
            for location in ("/accounts/login/", "https://example.com/reel/AbC_123/", None):
                with self.subTest(location=location), self.assertRaises(RequestError):
                    resolve(conn, location)
                (row,) = conn.execute("SELECT id FROM sources").fetchall()
                self.assertTrue(row["id"].startswith("instagram-share-"))
            for location in (post, "/reel/AbC_123/"):
                with self.subTest(location=location):
                    conn.execute("DELETE FROM sources")
                    result = resolve(conn, location)
                    # One request finds the address. The post's own page is never requested.
                    self.assertEqual(requested, [("HEAD", share)])
                    (row,) = conn.execute("SELECT id, payload FROM sources").fetchall()
                    stored = json.loads(row["payload"])
                    self.assertEqual(result["source_id"], row["id"])
                    self.assertEqual(expected_key(stored), row["id"])
                    self.assertEqual((stored["kind"], stored["shortcode"]), ("reel", "AbC_123"))
                    self.assertIn(share, stored["original_urls"])
            # The same share link is recognized offline from now on.
            self.assertEqual(ingestion.register_url(conn, share)["source_id"], row["id"])

    def test_an_export_adds_to_a_reel_that_was_first_captured_as_a_link(self):
        link = "https://www.instagram.com/reel/SyNTh01/"
        post = parse_post(
            {
                "timestamp": 1700000000,
                "label_values": [
                    {"label": "URL", "value": link, "href": link},
                    {"label": "Caption", "value": "Synthetic caption"},
                ],
            }
        )
        with tempfile.TemporaryDirectory() as td, database(Path(td) / "state.sqlite3") as conn:
            ingestion.register_url(conn, link)
            for _ in range(2):
                self.assertEqual(save_import(conn, ImportResult([post], [])), (0, 1))
            stored = json.loads(conn.execute("SELECT payload FROM sources").fetchone()[0])
        self.assertEqual(stored["captions"], ["Synthetic caption"])
        self.assertEqual(len(stored["original_entries"]), 1)
        self.assertEqual(stored["saved_at"], post["saved_at"])
        self.assertTrue(stored["provenance"])

    def test_github_public_metadata_acquisition_and_private_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(ws)}, environ={})
            with database(cfg.database) as conn:
                reg = ingestion.register_url(conn, "https://github.com/octocat/Hello-World")
                # Public repo succeeds
                pub_json = json.dumps(
                    {
                        "full_name": "octocat/Hello-World",
                        "private": False,
                        "description": "Synthetic public repository",
                        "default_branch": "main",
                        "language": "Python",
                        "topics": ["cli"],
                    }
                ).encode("utf-8")
                with patch(
                    "akb.ingestion.safe_fetch_public_bytes",
                    return_value=(pub_json, "application/json"),
                ):
                    acq = ingestion.acquire_source(conn, cfg, reg["source_id"], dry_run=False)
                self.assertEqual(acq["availability"], "metadata_available")
                # Private repo fails closed
                priv_json = json.dumps({"full_name": "org/secret", "private": True}).encode("utf-8")
                with patch(
                    "akb.ingestion.safe_fetch_public_bytes",
                    return_value=(priv_json, "application/json"),
                ):
                    with self.assertRaises(RequestError) as ctx:
                        ingestion.acquire_source(conn, cfg, reg["source_id"], dry_run=False)
                self.assertEqual(ctx.exception.code, "authentication_required")

    def test_permission_boundaries_and_cli_smoke(self):
        # New permissions excluded from all default profiles
        for prof in ("disabled", "read-only", "knowledge-editor"):
            self.assertNotIn("sources.register", permissions.PROFILES[prof])
            self.assertNotIn("sources.acquire", permissions.PROFILES[prof])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            settings_path = root / "settings.toml"
            svc = ConfigurationService(settings_path, environ={})
            svc.apply(svc.prepare(updates={"paths.workspace": str(ws)}))
            store = PolicyStore(settings_path, ws)
            rev, pol = store.load()
            store.save(
                rev,
                replace(pol, profile="custom", permissions=frozenset({"sources.register"})),
            )
            gateway, _ = open_agent(settings_path, environ={})
            dry = gateway.invoke(
                "sources.register",
                {"url": "https://github.com/octocat/Hello-World", "dry_run": True},
            )
            self.assertTrue(dry["dry_run"])
            self.assertFalse(dry["network_accessed"])
            # Network acquisition remains direct-CLI-only
            with self.assertRaises(RequestError) as ctx:
                gateway.invoke("sources.acquire", {})
            self.assertEqual(ctx.exception.code, "external_access_denied")

            # CLI smoke: adapters, detect, add --dry-run, add
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(["--workspace", str(ws), "sources", "adapters", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(len(json.loads(out.getvalue())["adapters"]), 4)

            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = cli.main(
                    [
                        "--workspace",
                        str(ws),
                        "sources",
                        "add",
                        "https://www.instagram.com/reel/ClI_01/?igsh=xyz",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["action"], "created")

    def test_captionless_tiktok_processing_eligibility_and_multi_image_attachment(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(ws)}, environ={})
            with database(cfg.database) as conn:
                reg = ingestion.register_url(
                    conn, "https://www.tiktok.com/@creator/video/7111111111111111111"
                )
                row = json.loads(
                    conn.execute(
                        "SELECT payload FROM sources WHERE id = ?", (reg["source_id"],)
                    ).fetchone()["payload"]
                )
                # Captionless TikTok video is eligible for media+transcript processing, not irrelevant
                self.assertEqual(row["evidence_state"], "insufficient_evidence")
                self.assertEqual(
                    extraction_mode(row, captions_only=False, no_transcript=False),
                    "media-and-transcript",
                )
                # User-supplied ordered images for static carousel / slideshow
                photo_reg = ingestion.register_url(
                    conn, "https://www.tiktok.com/@creator/photo/7222222222222222222"
                )
                img1 = root / "slide1.png"
                img2 = root / "slide2.jpg"
                bad = root / "fake.png"
                img1.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 24)
                img2.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 24)
                bad.write_bytes(b"not-a-real-png")
                with self.assertRaises(RequestError):
                    ingestion.attach_source_images(conn, cfg, photo_reg["source_id"], [bad])
                dry = ingestion.attach_source_images(
                    conn, cfg, photo_reg["source_id"], [img1, img2], dry_run=True
                )
                self.assertTrue(dry["dry_run"])
                self.assertEqual(dry["would_attach"], 2)
                attached = ingestion.attach_source_images(
                    conn, cfg, photo_reg["source_id"], [img1, img2], dry_run=False
                )
                self.assertEqual(attached["total_images"], 2)
                self.assertEqual(attached["images"][0]["ordinal"], 1)
                self.assertEqual(attached["images"][1]["ordinal"], 2)
                self.assertTrue((ws / attached["images"][0]["relative_path"]).is_file())
                self.assertTrue((ws / attached["images"][1]["relative_path"]).is_file())
                # Single source identity preserved (no duplicate knowledge entries)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 2)
                # Repeated attachment of identical bytes skips duplicates without overwriting
                repeat = ingestion.attach_source_images(
                    conn, cfg, photo_reg["source_id"], [img1], dry_run=False
                )
                self.assertEqual(repeat["attached"], 0)
                self.assertEqual(repeat["skipped_duplicates"], 1)
                self.assertEqual(repeat["total_images"], 2)

    def test_reconciliation_refuses_when_unresolved_source_has_derived_artifacts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(ws)}, environ={})
            with database(cfg.database) as conn:
                short = ingestion.register_url(conn, "https://vm.tiktok.com/ZM8Art01/")
                (ws / "extractions" / short["source_id"]).mkdir(parents=True)
                with patch(
                    "akb.ingestion.safe_resolve_redirect",
                    return_value=(
                        "https://www.tiktok.com/@bob/video/7777777777777777777",
                        ["https://vm.tiktok.com/ZM8Art01/"],
                    ),
                ):
                    with self.assertRaises(RequestError) as ctx:
                        ingestion.resolve_source(
                            conn, short["source_id"], dry_run=False, workspace=ws
                        )
                self.assertEqual(ctx.exception.code, "reconciliation_conflict")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 1)

    def test_reconciliation_conflict_preserves_both_sources_and_github_identity_distinction(self):
        # Distinct GitHub branches/files/issues/PRs must not collide
        ids = {
            adapters.detect_url("https://github.com/owner/repo")[1].source_id,
            adapters.detect_url("https://github.com/owner/repo/blob/main/README.md")[1].source_id,
            adapters.detect_url("https://github.com/owner/repo/blob/dev/README.md")[1].source_id,
            adapters.detect_url("https://github.com/owner/repo/issues/12")[1].source_id,
            adapters.detect_url("https://github.com/owner/repo/pull/12")[1].source_id,
        }
        self.assertEqual(len(ids), 5)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ws = root / "workspace"
            ws.mkdir()
            cfg = load_config(None, overrides={"paths.workspace": str(ws)}, environ={})
            with database(cfg.database) as conn:
                canon = ingestion.register_url(
                    conn, "https://www.tiktok.com/@bob/video/7888888888888888888"
                )
                short = ingestion.register_url(conn, "https://vm.tiktok.com/ZM8Conf01/")
                decide(conn, canon["source_id"], "relevant", "User marked relevant")
                decide(conn, short["source_id"], "irrelevant", "User marked irrelevant")
                with patch(
                    "akb.ingestion.safe_resolve_redirect",
                    return_value=(
                        "https://www.tiktok.com/@bob/video/7888888888888888888",
                        ["https://vm.tiktok.com/ZM8Conf01/"],
                    ),
                ):
                    with self.assertRaises(RequestError) as ctx:
                        ingestion.resolve_source(conn, short["source_id"], dry_run=False)
                self.assertEqual(ctx.exception.code, "reconciliation_conflict")
                # Both sources remain intact after conflict rollback
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
