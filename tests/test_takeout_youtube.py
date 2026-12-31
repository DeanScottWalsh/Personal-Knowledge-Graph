import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import takeout_import  # noqa: E402


NOW = datetime(2026, 12, 31, 12, 0, 0)


def make_video(ident, title, watches, likes, when, channel="Channel"):
    watch_times = [when] * watches
    like_times = [when] * likes
    return {
        "id": ident, "title": title, "url": f"https://www.youtube.com/watch?v={ident}",
        "channel_name": channel, "likes": likes, "like_times": like_times,
        "watch_times": watch_times, "last": when,
    }


class TakeoutYouTubeTests(unittest.TestCase):
    def test_default_video_limit_is_larger_and_liked_videos_are_kept(self):
        self.assertEqual(takeout_import.DEFAULT_OPTIONS["youtube_videos"], 1000)
        self.assertEqual(takeout_import.normalize_options({})["youtube_videos"], 1000)
        videos = {}
        # Five recent unliked videos with high scores and one old liked video with a low score.
        for index in range(5):
            videos[f"recent{index}"] = make_video(
                f"recent{index}", f"Recent video {index}", 5, 0, NOW - timedelta(days=index)
            )
        videos["liked_old"] = make_video(
            "liked_old", "Old liked video", 1, 1, NOW - timedelta(days=900)
        )
        options = {"youtube_channels": 10, "youtube_videos": 3}
        _channels, video_list, _channels_selected, selected, excluded = takeout_import._youtube_selection(
            {}, videos, NOW, options
        )
        self.assertEqual(len(video_list), 6)
        self.assertEqual(excluded, [])
        selected_ids = [video["id"] for video in selected]
        self.assertEqual(len(selected_ids), 3)
        self.assertIn("liked_old", selected_ids)

    def test_watch_days_and_channel_id_are_kept_in_video_records(self):
        video = make_video("v1", "Video", 1, 0, NOW)
        video["watch_times"] = [NOW - timedelta(days=2), NOW - timedelta(days=1), NOW]
        video["channel_id"] = "UC123"
        _channels, _video_list, _channels_selected, selected, _excluded = takeout_import._youtube_selection(
            {}, {"v1": video}, NOW, takeout_import.normalize_options({})
        )
        self.assertEqual(selected[0]["watch_days"], 3)
        self.assertEqual(selected[0]["channel_id"], "UC123")
        self.assertEqual(selected[0]["watches"], 3)

    def test_ads_still_excluded_from_video_selection(self):
        videos = {
            "ad": make_video("ad", "Advert", 20, 0, NOW),
            "normal": make_video("normal", "Normal", 2, 0, NOW),
        }
        _channels, _video_list, _channels_selected, selected, excluded = takeout_import._youtube_selection(
            {}, videos, NOW, takeout_import.normalize_options({})
        )
        self.assertEqual([video["id"] for video in selected], ["normal"])
        self.assertEqual([video["id"] for video in excluded], ["ad"])


if __name__ == "__main__":
    unittest.main()
