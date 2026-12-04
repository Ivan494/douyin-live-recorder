"""Safe folder migration when a generated profile gets its real identity."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import douyin_media_downloader as media
import douyin_recorder_app as app


SEC = "MS4wLjABAAAA-test-user"
OLD_LEAF = f"抖音 {SEC}"


def make_profile(root, leaf=OLD_LEAF, name=None):
    return {
        "id": "profile-1",
        "name": name or OLD_LEAF,
        "platform": "douyin",
        "url": f"https://www.douyin.com/user/{SEC}",
        "original_profile_url": f"https://www.douyin.com/user/{SEC}",
        "output_dir": str(root / leaf),
    }


class IdentityHelpersTest(unittest.TestCase):
    def test_display_name_uses_platform_nickname_and_account(self):
        self.assertEqual(
            media.profile_display_name("douyin", "示例 .", "12345678"),
            "抖音 示例 . 12345678",
        )

    def test_display_name_skips_missing_account(self):
        self.assertEqual(
            media.profile_display_name("douyin", "示例 .", ""), "抖音 示例 ."
        )

    def test_display_name_uses_other_platform_label(self):
        self.assertEqual(
            media.profile_display_name("youtube", "Channel", "123"),
            "YouTube Channel 123",
        )

    def test_safe_folder_name_keeps_interior_dots_and_spaces(self):
        self.assertEqual(
            media.safe_folder_name("抖音 示例 . 12345678"), "抖音 示例 . 12345678"
        )

    def test_safe_folder_name_replaces_illegal_characters(self):
        self.assertEqual(media.safe_folder_name("a/b:c"), "a_b_c")

    def test_replace_leaf_keeps_portable_token(self):
        old = "${DOWNLOAD_ROOT}\\抖音 " + SEC
        self.assertEqual(
            media.replace_output_dir_leaf(old, "抖音 示例 . 12345678"),
            "${DOWNLOAD_ROOT}\\抖音 示例 . 12345678",
        )

    def test_generated_leaf_detection(self):
        self.assertTrue(media.is_generated_output_dir_leaf(OLD_LEAF, SEC))
        self.assertFalse(
            media.is_generated_output_dir_leaf("抖音 示例 . 12345678", SEC)
        )

    def test_account_id_prefers_unique_id_over_zero_short_id(self):
        self.assertEqual(
            media.profile_account_id({"short_id": "0", "unique_id": "87654321"}),
            "87654321",
        )

    def test_account_id_uses_short_id_when_unique_missing(self):
        self.assertEqual(media.profile_account_id({"short_id": "12345678"}), "12345678")

    def test_account_id_ignores_zero(self):
        self.assertEqual(media.profile_account_id({"short_id": "0"}), "")


class FetchProfileIdentityTest(unittest.TestCase):
    class FakeResponse:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    def call(self, mobile_payload, web_payload=None, web_error=None):
        web_patch = (
            patch.object(media, "request_json", side_effect=web_error)
            if web_error
            else patch.object(media, "request_json", return_value=web_payload)
        )
        with (
            patch.object(media, "_profile_cookie_header", return_value="sessionid=1"),
            patch.object(media, "_check_mobile_signer", return_value=True),
            patch.object(media, "_persistent_mobile_device", return_value=("d", "i")),
            patch.object(media, "_mobile_signed_request", return_value=self.FakeResponse(mobile_payload)),
            web_patch,
        ):
            return media.fetch_profile_identity(object(), {"cookies": ""}, SEC)

    def test_mobile_account_without_nickname_falls_back_to_web(self):
        identity = self.call(
            {"status_code": 0, "user": {"sec_uid": SEC, "nickname": "", "short_id": "12345678"}},
            {"user": {"sec_uid": SEC, "nickname": "示例 .", "unique_id": "87654321"}},
        )
        self.assertEqual(identity, ("示例 .", "87654321"))

    def test_mobile_account_survives_web_failure(self):
        identity = self.call(
            {"status_code": 0, "user": {"sec_uid": SEC, "nickname": "", "short_id": "12345678"}},
            web_error=RuntimeError("web endpoint refused"),
        )
        self.assertEqual(identity, ("", "12345678"))


class ApplyProfileIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_moves_folder_with_files_and_state(self):
        old = self.root / OLD_LEAF
        old.mkdir()
        (old / "videos").mkdir()
        (old / "videos" / "clip.mp4").write_bytes(b"video")
        state = {
            "downloaded_video_ids": ["aweme-1", "aweme-2"],
            "downloaded_story_ids": ["story-1"],
        }
        (old / "douyin_media_state.json").write_text(
            json.dumps(state), encoding="utf-8"
        )

        profile = make_profile(self.root)
        updated = app.apply_profile_identity(profile, "示例 .", "12345678")

        self.assertIsNotNone(updated)
        self.assertEqual(updated["name"], "抖音 示例 . 12345678")
        self.assertTrue(updated["output_dir"].endswith("抖音 示例 . 12345678"))
        new = self.root / "抖音 示例 . 12345678"
        self.assertFalse(old.exists())
        self.assertEqual((new / "videos" / "clip.mp4").read_bytes(), b"video")
        self.assertEqual(
            json.loads((new / "douyin_media_state.json").read_text(encoding="utf-8")),
            state,
        )

    def test_keeps_old_config_when_target_exists(self):
        old = self.root / OLD_LEAF
        old.mkdir()
        (old / "clip.mp4").write_bytes(b"old")
        target = self.root / "抖音 示例 . 12345678"
        target.mkdir()
        (target / "clip.mp4").write_bytes(b"keep")

        profile = make_profile(self.root)
        result = app.apply_profile_identity(profile, "示例 .", "12345678")

        self.assertIsNone(result)
        self.assertEqual(profile["output_dir"], str(old))
        self.assertEqual((old / "clip.mp4").read_bytes(), b"old")
        self.assertEqual((target / "clip.mp4").read_bytes(), b"keep")

    def test_keeps_old_config_when_folder_is_in_use(self):
        old = self.root / OLD_LEAF
        old.mkdir()
        (old / "clip.mp4").write_bytes(b"original")

        profile = make_profile(self.root)
        real_rename = Path.rename

        def busy_rename(self, target):
            if self == old:
                raise OSError("in use")
            return real_rename(self, target)

        with patch.object(Path, "rename", busy_rename):
            result = app.apply_profile_identity(profile, "示例 .", "12345678")

        self.assertIsNone(result)
        self.assertEqual(profile["output_dir"], str(old))
        self.assertEqual((old / "clip.mp4").read_bytes(), b"original")

    def test_preserves_user_display_name_but_moves_folder(self):
        old = self.root / OLD_LEAF
        old.mkdir()
        (old / "clip.mp4").write_bytes(b"video")
        profile = make_profile(self.root, name="我的收藏")

        updated = app.apply_profile_identity(profile, "示例 .", "12345678")

        self.assertIsNotNone(updated)
        self.assertEqual(updated["name"], "我的收藏")
        self.assertTrue(updated["output_dir"].endswith("抖音 示例 . 12345678"))
        self.assertFalse(old.exists())
        moved = self.root / "抖音 示例 . 12345678" / "clip.mp4"
        self.assertEqual(moved.read_bytes(), b"video")

    def test_upgrades_name_left_by_older_backfill(self):
        old = self.root / OLD_LEAF
        old.mkdir()
        profile = make_profile(self.root, name="示例 .")

        updated = app.apply_profile_identity(profile, "示例 .", "12345678")

        self.assertIsNotNone(updated)
        self.assertEqual(updated["name"], "抖音 示例 . 12345678")

    def test_skips_folder_chosen_by_user(self):
        custom = self.root / "my-custom-folder"
        custom.mkdir()
        profile = make_profile(self.root, leaf="my-custom-folder")

        result = app.apply_profile_identity(profile, "示例 .", "12345678")

        self.assertIsNone(result)
        self.assertEqual(profile["output_dir"], str(custom))

    def test_no_move_when_nickname_missing(self):
        old = self.root / OLD_LEAF
        old.mkdir()
        profile = make_profile(self.root)

        result = app.apply_profile_identity(profile, "", "12345678")

        self.assertIsNone(result)
        self.assertTrue(old.exists())


if __name__ == "__main__":
    unittest.main()
