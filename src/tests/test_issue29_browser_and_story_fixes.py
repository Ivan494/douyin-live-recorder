"""Regression tests for Issue #29 (Argus CDP cookie poisoning, browser uid,
dead mobile post API fallback) and FLV timeline/videoless sliver recovery."""

import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import douyin_media_downloader as media
from recording_segments import _flv_media_bounds_ms, prepare_recording_parts
from security_utils import is_safe_media_download_url
from .test_recording_segments import _flv, _video_nalu, _video_seq
from .test_story_history_retrieval import AUTHOR, UID, mobile_requests, story


class FakeCdpSession:
    def __init__(self, *, existing_cookies=None, events_batches=None, bodies=None):
        self.existing_cookies = list(existing_cookies or [])
        self.events_batches = list(events_batches or [])
        self.bodies = dict(bodies or {})
        self.calls = []
        self.deleted = []
        self.set_cookies = []

    def call(self, method, params=None, timeout=None):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "Network.getAllCookies":
            return {"cookies": list(self.existing_cookies)}
        if method == "Network.deleteCookies":
            self.deleted.append(params)
            return {}
        if method == "Network.setCookie":
            self.set_cookies.append(params)
            return {"success": True}
        if method == "Network.getResponseBody":
            req_id = params["requestId"]
            if req_id not in self.bodies:
                raise RuntimeError("No resource with given identifier found")
            return {"body": self.bodies[req_id], "base64Encoded": False}
        return {}

    def drain_events(self):
        return self.events_batches.pop(0) if self.events_batches else []

    def wait_for_events(self, predicate, timeout=20, poll=0.15):
        return self.events_batches.pop(0) if self.events_batches else []


def test_cdp_apply_session_cookies_heals_httponly_argus_cookies_and_skips_ephemeral():
    existing = [
        {"name": "UIFID", "domain": ".douyin.com", "path": "/", "httpOnly": True},
        {"name": "UIFID_TEMP", "domain": ".douyin.com", "path": "/", "httpOnly": True},
        {"name": "s_v_web_id", "domain": ".douyin.com", "path": "/", "httpOnly": True},
        {"name": "bd_ticket_guard_client_data", "domain": ".douyin.com", "path": "/", "httpOnly": True},
        {"name": "sessionid", "domain": ".douyin.com", "path": "/", "httpOnly": True},
        {"name": "UIFID", "domain": ".example.com", "path": "/", "httpOnly": True},
    ]
    session = FakeCdpSession(existing_cookies=existing)
    cookie_header = (
        "UIFID=stale_uifid; UIFID_TEMP=stale_temp; s_v_web_id=stale_fp; "
        "msToken=stale_ms; __ac_nonce=123; bd_ticket_guard_client_data=stale; "
        "passport_csrf_token=csrf123; sessionid=sess123; uid_tt=uid123"
    )

    applied = media._cdp_apply_session_cookies(session, cookie_header)

    deleted_names = {(d["name"], d["domain"]) for d in session.deleted}
    assert ("UIFID", ".douyin.com") in deleted_names
    assert ("UIFID_TEMP", ".douyin.com") in deleted_names
    assert ("s_v_web_id", ".douyin.com") in deleted_names
    assert ("bd_ticket_guard_client_data", ".douyin.com") in deleted_names
    assert ("sessionid", ".douyin.com") not in deleted_names
    assert ("UIFID", ".example.com") not in deleted_names

    set_by_name = {}
    for entry in session.set_cookies:
        set_by_name.setdefault(entry["name"], []).append(entry)
    assert "UIFID" not in set_by_name
    assert "UIFID_TEMP" not in set_by_name
    assert "s_v_web_id" not in set_by_name
    assert "msToken" not in set_by_name
    assert "__ac_nonce" not in set_by_name
    assert "bd_ticket_guard_client_data" not in set_by_name

    assert all(e["httpOnly"] is True for e in set_by_name["sessionid"])
    assert all(e["httpOnly"] is True for e in set_by_name["uid_tt"])
    assert all(e["httpOnly"] is False for e in set_by_name["passport_csrf_token"])
    assert applied == 6  # 3 cookies * 2 domains


def test_cdp_collect_post_payloads_ignores_preflight_403_stub_and_captures_uid():
    sec_uid = "MS4wLjABAAAA-test-collect-uid"
    media._BROWSER_RESOLVED_UIDS.pop(sec_uid, None)
    post_url = f"https://www.douyin.com/aweme/v1/web/aweme/post/?sec_user_id={sec_uid}"
    profile_url = f"https://www.douyin.com/aweme/v1/web/user/profile/other/?sec_user_id={sec_uid}"

    batch1 = [
        # CORS preflight (must be ignored)
        {"method": "Network.responseReceived", "params": {
            "requestId": "pre", "type": "Preflight",
            "response": {"url": post_url, "status": 200},
        }},
        # Argus 403 (must record argus_blocked, not stop collection)
        {"method": "Network.responseReceived", "params": {
            "requestId": "err403", "type": "XHR",
            "response": {"url": post_url, "status": 403},
        }},
        # Empty 17-byte status stub (must be rejected)
        {"method": "Network.responseReceived", "params": {
            "requestId": "stub", "type": "XHR",
            "response": {"url": post_url, "status": 200},
        }},
        {"method": "Network.loadingFinished", "params": {"requestId": "stub"}},
    ]
    batch2 = [
        # Profile response carrying numeric uid
        {"method": "Network.responseReceived", "params": {
            "requestId": "prof", "type": "XHR",
            "response": {"url": profile_url, "status": 200},
        }},
        {"method": "Network.loadingFinished", "params": {"requestId": "prof"}},
        # Real post list payload
        {"method": "Network.responseReceived", "params": {
            "requestId": "real", "type": "XHR",
            "response": {"url": post_url, "status": 200},
        }},
        {"method": "Network.loadingFinished", "params": {"requestId": "real"}},
    ]
    bodies = {
        "stub": json.dumps({"status_code": 0}),
        "prof": json.dumps({"status_code": 0, "user": {"uid": "987654321", "sec_uid": sec_uid}}),
        "real": json.dumps({"status_code": 0, "has_more": 0, "aweme_list": [{"aweme_id": "111"}]}),
    }
    session = FakeCdpSession(events_batches=[batch1, batch2], bodies=bodies)
    meta = {}

    payloads = media._cdp_collect_post_payloads(session, sec_uid, timeout=5, captured_meta=meta)

    assert len(payloads) == 1
    assert payloads[0]["aweme_list"] == [{"aweme_id": "111"}]
    assert meta["argus_blocked"] is True
    assert meta["user_id"] == "987654321"
    assert media._BROWSER_RESOLVED_UIDS.get(sec_uid) == "987654321"
    media._BROWSER_RESOLVED_UIDS.pop(sec_uid, None)


def test_mobile_post_api_empty_body_raises_empty_api_error_not_json_decode_error():
    empty_resp = httpx.Response(200, content=b"", request=httpx.Request("GET", "https://aweme.snssdk.com/aweme/v1/aweme/post/"))
    with patch.object(media, "_check_mobile_signer", return_value=True), \
         patch.object(media, "_persistent_mobile_device", return_value=("1", "2")), \
         patch.object(media, "_mobile_signed_get", return_value=empty_resp):
        with pytest.raises(media.EmptyApiResponseError, match="empty response body"):
            media.fetch_posts_via_mobile_api(object(), "sec-empty", cookie_header="sessionid=test")

        story_res = media.fetch_stories_via_mobile_post_api(object(), "sec-empty", cookie_header="sessionid=test")
        assert story_res[0] is None
        assert "empty response body" in story_res[1]
        assert "Expecting value" not in story_res[1]


def test_download_profile_uses_browser_uid_and_fetched_posts_for_stories(tmp_path):
    sec_uid = "MS4wLjABAAAA-issue29-e2e"
    media._BROWSER_RESOLVED_UIDS.pop(sec_uid, None)
    profile = {
        "id": "p-issue29",
        "name": "Creator",
        "output_dir": str(tmp_path),
        "original_profile_url": f"https://www.douyin.com/user/{sec_uid}",
        "cookies": "sessionid=test",
    }
    browser_posts = [
        {"aweme_id": "post-1", "desc": "normal", "author": {"sec_uid": sec_uid, "uid": "555666777"}},
    ]

    def author_story_response(path, extra, _host):
        assert extra.get("to_uid") == "555666777"
        if path == media.STORY_PROFILE_LIST_PATH:
            return {"status_code": 0, "active_data": {"data": [], "has_more": False}, "month_list": [], "has_more": False, "next_offset": 0}
        return {"status_code": 0, "data": [], "has_more": False}

    empty_post_resp = httpx.Response(200, content=b"", request=httpx.Request("GET", "https://aweme.snssdk.com/aweme/v1/aweme/post/"))
    with mobile_requests(author_story_response), \
         patch.object(media, "_mobile_signed_get", return_value=empty_post_resp), \
         patch.object(media, "fetch_posts", side_effect=media.EmptyApiResponseError("web 403")), \
         patch.object(media, "fetch_posts_via_browser", return_value=browser_posts), \
         patch.object(media, "fetch_stories_via_mobile_life_feed", return_value=(None, "status_code=4")), \
         patch.object(media, "request_life_feed", return_value=(None, "no life")), \
         patch.object(media, "request_json", side_effect=media.EmptyApiResponseError("web empty")), \
         patch.object(media, "profile_has_active_story", return_value=False), \
         patch.object(media, "download_aweme_items", return_value=media.MediaResult(status="ok", checked=1, skipped=1)):
        summary = media.download_profile(profile, videos=True, stories=True)

    assert summary["videos"]["status"] == "ok"
    assert summary["stories"]["status"] == "no_active_stories"
    assert summary["user_id"] == "555666777"
    saved = json.loads((tmp_path / "douyin_media_state.json").read_text(encoding="utf-8"))
    assert saved["resolved_user_id"] == "555666777"


def test_stories_only_profile_resolves_uid_via_browser_on_identity_failure(tmp_path):
    sec_uid = "MS4wLjABAAAA-stories-only"
    media._BROWSER_RESOLVED_UIDS.pop(sec_uid, None)
    profile = {
        "id": "p-stories-only",
        "name": "StoriesOnly",
        "output_dir": str(tmp_path),
        "original_profile_url": f"https://www.douyin.com/user/{sec_uid}",
        "cookies": "sessionid=test",
    }
    calls = []

    def fake_fetch_stories(_client, _profile, _sec, user_id="", scan_state=None):
        calls.append(user_id)
        if not user_id:
            return media.StoryFetchResult(
                [],
                "https://aweme.snssdk.com/aweme/v1/story/profile/list/ (partial author results: numeric user_id unavailable)",
                True,
                complete=False,
                scan_reason="identity",
            )
        return media.StoryFetchResult(
            [story("s1", author=sec_uid)],
            "https://aweme.snssdk.com/aweme/v1/story/profile/list/ (author endpoints complete)",
            True,
            complete=True,
        )

    with patch.object(media, "_check_mobile_signer", return_value=True), \
         patch.object(media, "fetch_stories", side_effect=fake_fetch_stories), \
         patch.object(media, "resolve_numeric_user_id_via_browser", return_value="888999000") as browser_uid, \
         patch.object(media, "download_aweme_items", return_value=media.MediaResult(status="ok", checked=1, downloaded=1)):
        summary = media.download_profile(profile, videos=False, stories=True)

    browser_uid.assert_called_once()
    assert calls == ["", "888999000"]
    assert summary["stories"]["status"] == "ok"
    assert summary["user_id"] == "888999000"


def test_extract_video_id_reads_nested_play_addr_uri_and_allows_experiment_cdn():
    aweme = {"video": {"play_addr_h264": {"uri": "v0d00fg10000abcdef1234567890"}}}
    assert media._extract_video_id(aweme) == "v0d00fg10000abcdef1234567890"
    assert is_safe_media_download_url("https://v5-dy-ov-experiment.zjcdn.com/video/tos/cn/sample.mp4")


def test_recording_segments_drops_videoless_sliver_and_splits_clock_reset(tmp_path):
    # 1. Videoless sliver right before EOF (video seq header + 1 audio packet, 0 coded video frames)
    frames = lambda start, stop: [(9, ts, _video_nalu(b"frame")) for ts in range(start, stop, 40)]
    sliver_capture = tmp_path / "part-0001.flv"
    sliver_capture.write_bytes(_flv(
        [(9, 0, _video_seq(b"one"))] + frames(0, 440)
        + [(9, 440, _video_seq(b"two")), (8, 440, b"\xaf\x01aac")]
    ))
    notes = []
    stable, _manifest = prepare_recording_parts([sliver_capture], tmp_path / "work1", notes)
    assert len(stable) == 1
    assert any(n.startswith("videoless-sliver-drop:") for n in notes)

    # 2. Clock reset mid-capture split into two clock-stable epochs
    reset_capture = tmp_path / "part-0002.flv"
    reset_capture.write_bytes(_flv(
        [(9, 0, _video_seq(b"one"))] + frames(5000, 6000)
        + frames(100, 1100)
    ))
    reset_notes = []
    epochs, _manifest2 = prepare_recording_parts([reset_capture], tmp_path / "work2", reset_notes, True)
    assert len(epochs) == 2
    assert any(n.startswith("split-at-reset:") for n in reset_notes)
    assert all(_flv_media_bounds_ms(p)[0] is not None for p in epochs)
