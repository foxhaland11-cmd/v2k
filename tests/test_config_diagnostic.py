import unittest
from unittest.mock import patch

from pydantic import ValidationError

from bili2text.config import Config
from webapp import app as web
from webapp.schemas import ConfigTestIn


class ConfigDiagnosticTest(unittest.TestCase):
    def test_video_target_is_optional_and_part_of_cache_key(self):
        with (
            patch.object(web, "_login_cache", {}),
            patch.object(web, "RequestGovernor") as governor,
            patch.object(web, "BiliClient") as client,
        ):
            governor.return_value.snapshot.return_value = {"paused": False}
            api = client.return_value
            api.get_video_info.return_value = {"pages": [{}]}
            cfg = Config()

            no_video = web._test_config(cfg, ConfigTestIn(sessdata="synthetic"), target="bilibili")
            self.assertEqual(no_video["login_check"]["status"], "ok")
            self.assertEqual(no_video["video_check"]["status"], "skipped")
            api.check_login.assert_called_once()
            api.get_video_info.assert_not_called()

            for bvid in ("BV1aaaaaaaaa", "BV1bbbbbbbbb"):
                result = web._test_config(cfg, ConfigTestIn(test_bvid=bvid), target="bilibili")
                self.assertEqual(result["login_check"]["status"], "skipped")
                self.assertEqual(result["video_check"]["status"], "ok")
                api.get_video_info.assert_called_with(bvid)
            api.check_login.assert_called_once()

    def test_invalid_video_target_is_rejected(self):
        with self.assertRaises(ValidationError):
            ConfigTestIn(test_bvid="invalid")
