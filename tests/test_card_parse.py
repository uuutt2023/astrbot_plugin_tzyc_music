# -*- coding: utf-8 -*-
"""音乐分享卡片（OneBot Json 段）解析与视频模式回归测试。

不联网：API / 下载 / ffmpeg 合成 / 协议端发送都用替身；
真实 ffmpeg 合成单测在未安装 ffmpeg 时自动跳过。
"""

import importlib
import io
import json
import os
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from .support import Config, Event, StarTools, api_module, main_module

card_extractor = importlib.import_module("_ncm_test_plugin.core.card_extractor")
card_video = importlib.import_module("_ncm_test_plugin.core.card_video")


def card_component(meta, app="com.tencent.music.lua"):
    """AstrBot 的 Json.data 是解析后的卡片 dict；这里造一个同形替身。"""
    return types.SimpleNamespace(data={"app": app, "meta": meta})


def composer_card(meta, app="com.tencent.music.lua"):
    """带 data 字符串包装的 OneBot 原始 json 段形态。"""
    payload = json.dumps({"app": app, "meta": meta}, ensure_ascii=False)
    return types.SimpleNamespace(data={"data": payload})


def netease_card(song_id=347230):
    return card_component(
        {"music": {"jumpUrl": f"https://y.music.163.com/m/song?id={song_id}"}}
    )


async def _aiter(values):
    for value in values:
        yield value


class CardExtractorTests(unittest.TestCase):
    def test_extracts_music_card_urls(self):
        card = card_component(
            {"music": {"jumpUrl": "https://y.music.163.com/m/song?id=123"}}
        )
        event = Event()
        event.components = [card]
        links = card_extractor.extract_card_music_links(event)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].platform, "netease")
        self.assertIn("id=123", links[0].url)

    def test_accepts_wrapped_data_string_and_detail_qqdocurl(self):
        event = Event()
        event.components = [
            composer_card(
                {"detail_1": {"qqdocurl": "https://music.163.com/song?id=42"}}
            )
        ]
        links = card_extractor.extract_card_music_links(event)
        self.assertEqual([link.platform for link in links], ["netease"])
        self.assertIn("id=42", links[0].url)

    def test_tencent_card_is_reported_as_tencent(self):
        event = Event()
        event.components = [
            card_component(
                {"music": {"musicUrl": "https://y.qq.com/n/ryqq/songDetail/abc"}}
            )
        ]
        links = card_extractor.extract_card_music_links(event)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].platform, "tencent")

    def test_non_music_cards_are_ignored(self):
        event = Event()
        event.components = [
            card_component({"detail_1": {"qqdocurl": "https://example.com/page"}}),
            card_component({"news": {"jumpUrl": "https://mp.weixin.qq.com/s/x"}}),
        ]
        self.assertEqual(card_extractor.extract_card_music_links(event), [])

    def test_malformed_card_data_is_ignored(self):
        event = Event()
        event.components = [
            types.SimpleNamespace(data="{not json"),
            types.SimpleNamespace(data={"data": "still not json"}),
            types.SimpleNamespace(data=None),
            types.SimpleNamespace(text="no data attr"),
        ]
        self.assertEqual(card_extractor.extract_card_music_links(event), [])

    def test_multiple_music_urls_in_one_card_count_as_one(self):
        # 一张卡片里 jumpUrl / musicUrl / detail_1 常指向同一首歌、查询参数不同。
        event = Event()
        event.components = [
            card_component(
                {
                    "music": {
                        "jumpUrl": "https://y.music.163.com/m/song?id=123&a=1",
                        "musicUrl": "https://y.music.163.com/m/song?id=123&b=2",
                    },
                    "detail_1": {"qqdocurl": "https://music.163.com/song?id=123"},
                }
            )
        ]
        links = card_extractor.extract_card_music_links(event)
        self.assertEqual(len(links), 1)
        # 优先取 meta.music.jumpUrl（第一个候选）
        self.assertIn("a=1", links[0].url)

    def test_event_without_get_messages_is_safe(self):
        class Bare:
            pass

        self.assertEqual(
            card_extractor.extract_card_music_links(Bare()), []
        )


class CardParseFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        self.cfg = Config(
            ncm_api_external_enabled=True,
            ncm_api_base="http://external.invalid",
            ncm_web_enabled=False,
            send_play_card=False,
            send_comment_card=False,
            send_lyrics_forward=False,
            load_mode="file",
            typst_enabled=False,
        )
        with patch.object(StarTools, "get_data_dir", return_value=self.data):
            self.plugin = main_module.NcmPlayerPlugin(None, self.cfg)
        self.addAsyncCleanup(self.plugin.terminate)
        self.song = api_module.Song(
            id=347230,
            name="海阔天空",
            artists="Beyond",
            album="乐与怒",
            duration=324000,
            pic_url="https://example.test/cover.jpg",
        )

    # ---------- 默认关闭回归 ----------

    async def test_card_ignored_when_feature_is_default_off(self):
        event = Event()
        event.components = [netease_card()]
        self.plugin.api.fetch_song_detail = AsyncMock()
        await self.plugin.auto_parse(event)
        self.assertEqual(event.messages, [])
        self.assertFalse(event.stopped)
        self.plugin.api.fetch_song_detail.assert_not_awaited()

    async def test_text_link_still_only_renders_card_when_feature_enabled(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        self.plugin._render_playing_card = AsyncMock(return_value="/tmp/card.png")
        event = Event()
        event.message_str = "分享 https://music.163.com/song?id=347230"
        await self.plugin.auto_parse(event)
        self.assertEqual(len(event.messages), 2)
        self.assertIn("播放", event.messages[1])
        self.assertTrue(event.stopped)

    # ---------- 卡片解析各模式 ----------

    async def test_audio_mode_reuses_play_pipeline(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin._play = AsyncMock(return_value="语音")
        event = Event()
        event.components = [netease_card()]
        await self.plugin.auto_parse(event)
        self.assertTrue(event.stopped)
        self.plugin.api.fetch_song_detail.assert_awaited_once_with(347230)
        self.plugin._play.assert_awaited_once_with(event, self.song, prefer_video=False)

    async def test_link_mode_renders_card_without_playing(self):
        self.cfg["enable_card_video_parse"] = True
        self.cfg["card_parse_mode"] = "link"
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        self.plugin._render_playing_card = AsyncMock(return_value="/tmp/card.png")
        self.plugin._play = AsyncMock()
        event = Event()
        event.components = [netease_card()]
        await self.plugin.auto_parse(event)
        self.assertEqual(len(event.messages), 2)
        self.plugin._play.assert_not_awaited()

    async def test_video_mode_sends_video_and_skips_audio(self):
        self.cfg["enable_card_video_parse"] = True
        self.cfg["card_parse_mode"] = "video"
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=b"cover-bytes")
        audio = self.data / "song.mp3"
        audio.write_bytes(b"audio")
        play = api_module.PlayInfo(
            url="https://example.test/a.mp3", ext="mp3", source="outer"
        )
        self.plugin.api.iter_play_info = lambda *args, **kwargs: _aiter([play])
        self.plugin._download = AsyncMock(return_value=str(audio))
        self.plugin.sender.send = AsyncMock(return_value="语音")
        seen = {}

        async def fake_synth(**kwargs):
            seen.update(kwargs)
            Path(kwargs["output_path"]).write_bytes(b"mp4" * 1024)
            return True, "bytes"

        event = Event()
        event.bot = AsyncMock()
        event.components = [netease_card()]
        with patch.object(
            main_module, "synthesize_cover_audio_video", side_effect=fake_synth
        ):
            await self.plugin.auto_parse(event)

        self.assertEqual(seen["cover_bytes"], b"cover-bytes")
        self.assertEqual(int(seen["fps"]), 2)
        self.assertEqual(int(seen["max_width"]), 1920)
        self.assertEqual(int(seen["max_height"]), 1080)
        self.plugin.sender.send.assert_not_awaited()
        event.bot.send_private_msg.assert_awaited_once()
        payload = event.bot.send_private_msg.call_args.kwargs["message"]
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]["type"], "video")
        self.assertTrue(payload[0]["data"]["file"].startswith("file://"))
        self.assertIn("视频", self.plugin._last_playback)

    async def test_video_mode_skips_play_card_even_when_enabled(self):
        self.cfg["enable_card_video_parse"] = True
        self.cfg["card_parse_mode"] = "video"
        self.cfg["send_play_card"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        self.plugin._render_playing_card = AsyncMock(return_value="/tmp/card.png")
        audio = self.data / "song.mp3"
        audio.write_bytes(b"audio")
        play = api_module.PlayInfo(
            url="https://example.test/a.mp3", ext="mp3", source="outer"
        )
        self.plugin.api.iter_play_info = lambda *args, **kwargs: _aiter([play])
        self.plugin._download = AsyncMock(return_value=str(audio))
        self.plugin.sender.send = AsyncMock(return_value="语音")
        event = Event()
        event.bot = AsyncMock()
        event.components = [netease_card()]

        async def fake_synth(**kwargs):
            Path(kwargs["output_path"]).write_bytes(b"mp4" * 1024)
            return True, "bytes"

        with patch.object(
            main_module, "synthesize_cover_audio_video", side_effect=fake_synth
        ):
            await self.plugin.auto_parse(event)

        self.plugin._render_playing_card.assert_not_awaited()
        event.bot.send_private_msg.assert_awaited_once()

    async def test_video_payload_uses_path_convert_mapping(self):
        self.cfg["enable_card_video_parse"] = True
        self.cfg["card_parse_mode"] = "video"
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        audio = self.data / "song.mp3"
        audio.write_bytes(b"audio")
        play = api_module.PlayInfo(
            url="https://example.test/a.mp3", ext="mp3", source="outer"
        )
        self.plugin.api.iter_play_info = lambda *args, **kwargs: _aiter([play])
        self.plugin._download = AsyncMock(return_value=str(audio))
        self.plugin.sender.send = AsyncMock(return_value="语音")
        event = Event()
        event.bot = AsyncMock()
        event.components = [netease_card()]
        source = str(Path(self.data).resolve())

        async def fake_synth(**kwargs):
            Path(kwargs["output_path"]).write_bytes(b"mp4" * 1024)
            return True, "bytes"

        with patch.object(
            main_module, "synthesize_cover_audio_video", side_effect=fake_synth
        ), patch.dict(os.environ, {"PATH_CONVERT": f"{source}=>/shared/astrbot"}):
            await self.plugin.auto_parse(event)

        payload = event.bot.send_private_msg.call_args.kwargs["message"]
        file_field = payload[0]["data"]["file"]
        self.assertTrue(
            file_field.startswith("file:///shared/astrbot/cache/"), file_field
        )
        self.assertTrue(file_field.endswith(".cover.mp4"), file_field)

    async def test_video_synthesis_failure_degrades_to_audio(self):
        self.cfg["enable_card_video_parse"] = True
        self.cfg["card_parse_mode"] = "video"
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        audio = self.data / "song.mp3"
        audio.write_bytes(b"audio")
        play = api_module.PlayInfo(
            url="https://example.test/a.mp3", ext="mp3", source="outer"
        )
        self.plugin.api.iter_play_info = lambda *args, **kwargs: _aiter([play])
        self.plugin._download = AsyncMock(return_value=str(audio))
        self.plugin.sender.send = AsyncMock(return_value="语音")
        event = Event()
        event.bot = AsyncMock()
        event.components = [netease_card()]
        with patch.object(
            main_module,
            "synthesize_cover_audio_video",
            AsyncMock(return_value=(False, "no ffmpeg")),
        ), self.assertLogs("ncm-tests", level="WARNING") as logs:
            await self.plugin.auto_parse(event)

        self.assertTrue(
            any("降级到音频模式" in line for line in logs.output), logs.output
        )
        self.assertTrue(any("no ffmpeg" in line for line in logs.output), logs.output)
        self.plugin.sender.send.assert_awaited_once()
        event.bot.send_private_msg.assert_not_awaited()

    async def test_video_send_failure_degrades_to_audio(self):
        self.cfg["enable_card_video_parse"] = True
        self.cfg["card_parse_mode"] = "video"
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.fetch_bytes = AsyncMock(return_value=None)
        audio = self.data / "song.mp3"
        audio.write_bytes(b"audio")
        play = api_module.PlayInfo(
            url="https://example.test/a.mp3", ext="mp3", source="outer"
        )
        self.plugin.api.iter_play_info = lambda *args, **kwargs: _aiter([play])
        self.plugin._download = AsyncMock(return_value=str(audio))
        self.plugin.sender.try_video = AsyncMock(
            side_effect=RuntimeError("retcode=100 fetch failed")
        )
        self.plugin.sender.send = AsyncMock(return_value="语音")
        event = Event()
        event.bot = AsyncMock()
        event.components = [netease_card()]

        async def fake_synth(**kwargs):
            Path(kwargs["output_path"]).write_bytes(b"mp4" * 1024)
            return True, "bytes"

        with patch.object(
            main_module, "synthesize_cover_audio_video", side_effect=fake_synth
        ), self.assertLogs("ncm-tests", level="WARNING") as logs:
            await self.plugin.auto_parse(event)

        self.assertTrue(
            any("降级到音频模式" in line for line in logs.output), logs.output
        )
        self.assertTrue(
            any("retcode=100 fetch failed" in line for line in logs.output),
            logs.output,
        )
        self.plugin.sender.send.assert_awaited_once()
        event.bot.send_private_msg.assert_not_awaited()

    # ---------- 失败与边界 ----------

    async def test_tencent_card_reports_unsupported(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock()
        event = Event()
        event.components = [
            card_component(
                {"music": {"musicUrl": "https://y.qq.com/n/ryqq/songDetail/abc"}}
            )
        ]
        await self.plugin.auto_parse(event)
        self.assertTrue(event.stopped)
        self.assertEqual(len(event.messages), 1)
        self.assertIn("QQ 音乐", event.messages[0])
        self.plugin.api.fetch_song_detail.assert_not_awaited()

    async def test_unparseable_card_url_reports_readable_notice(self):
        self.cfg["enable_card_video_parse"] = True
        event = Event()
        event.components = [
            card_component({"music": {"jumpUrl": "https://music.163.com/"}})
        ]
        await self.plugin.auto_parse(event)
        self.assertEqual(len(event.messages), 1)
        self.assertIn("无法解析该分享卡片", event.messages[0])

    async def test_song_detail_failure_reports_readable_notice(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=None)
        event = Event()
        event.components = [netease_card(999999999)]
        await self.plugin.auto_parse(event)
        self.assertEqual(len(event.messages), 1)
        self.assertIn("无法解析该分享卡片", event.messages[0])

    async def test_card_audio_failure_reports_readable_notice(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin.api.iter_play_info = lambda *args, **kwargs: _aiter([])
        self.plugin.sender.send = AsyncMock()
        event = Event()
        event.components = [netease_card()]
        await self.plugin.auto_parse(event)
        self.plugin.sender.send.assert_not_awaited()
        self.assertEqual(len(event.messages), 1)
        self.assertIn("未能获取", event.messages[0])
        self.assertIn("海阔天空", event.messages[0])

    async def test_play_exception_reports_readable_notice(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin._play = AsyncMock(side_effect=RuntimeError("boom"))
        event = Event()
        event.components = [netease_card()]
        await self.plugin.auto_parse(event)
        self.assertEqual(len(event.messages), 1)
        self.assertIn("无法解析该分享卡片", event.messages[0])

    async def test_short_link_is_resolved_before_play(self):
        self.cfg["enable_card_video_parse"] = True
        self.plugin.api.fetch_song_detail = AsyncMock(return_value=self.song)
        self.plugin._play = AsyncMock(return_value="语音")
        self.plugin._resolve_short_music_url = AsyncMock(
            return_value="https://music.163.com/song?id=347230"
        )
        event = Event()
        event.components = [
            card_component({"music": {"jumpUrl": "https://163cn.tv/abc123"}})
        ]
        await self.plugin.auto_parse(event)
        self.plugin._resolve_short_music_url.assert_awaited_once_with(
            "https://163cn.tv/abc123"
        )
        self.plugin.api.fetch_song_detail.assert_awaited_once_with(347230)

    async def test_non_music_card_does_not_trigger_anything(self):
        self.cfg["enable_card_video_parse"] = True
        event = Event()
        event.components = [
            card_component({"detail_1": {"qqdocurl": "https://example.com/post"}})
        ]
        await self.plugin.auto_parse(event)
        self.assertEqual(event.messages, [])
        self.assertFalse(event.stopped)

    async def test_feature_is_off_unless_explicitly_enabled(self):
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertFalse(schema["enable_card_video_parse"]["default"])
        self.assertEqual(schema["card_parse_mode"]["default"], "audio")
        self.assertEqual(
            schema["card_parse_mode"]["options"], ["audio", "video", "link"]
        )
        self.assertEqual(schema["card_video_fps"]["default"], 2)
        self.assertEqual(schema["card_video_max_width"]["default"], 1920)
        self.assertEqual(schema["card_video_max_height"]["default"], 1080)


def _make_wav(path: Path, seconds: float = 1.0) -> None:
    rate = 8000
    frames = int(rate * seconds)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(b"\x00\x00" * frames)


def _make_cover() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=(200, 50, 50)).save(buf, "PNG")
    return buf.getvalue()


@unittest.skipUnless(card_video.find_ffmpeg(), "需要 ffmpeg 才能跑真实合成")
class CardVideoSynthTests(unittest.IsolatedAsyncioTestCase):
    async def test_synthesizes_mp4_with_cover_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "a.wav"
            _make_wav(audio)
            out = Path(tmp) / "out.mp4"
            ok, info = await card_video.synthesize_cover_audio_video(
                audio_path=audio,
                cover_bytes=_make_cover(),
                output_path=out,
                fps=2,
                max_width=64,
                max_height=64,
            )
            self.assertTrue(ok, info)
            self.assertEqual(info, "bytes")
            self.assertTrue(out.exists())
            self.assertGreater(out.stat().st_size, 1024)
            self.assertIn(b"ftyp", out.read_bytes()[:64])
            self.assertEqual(list(Path(tmp).glob("*.cover.jpg")), [])

    async def test_placeholder_cover_when_no_cover_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "a.wav"
            _make_wav(audio)
            out = Path(tmp) / "out.mp4"
            ok, info = await card_video.synthesize_cover_audio_video(
                audio_path=audio,
                cover_bytes=None,
                output_path=out,
                fps=1,
                max_width=64,
                max_height=64,
            )
            self.assertTrue(ok, info)
            self.assertEqual(info, "placeholder")

    async def test_missing_audio_fails_softly(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.mp4"
            ok, info = await card_video.synthesize_cover_audio_video(
                audio_path=Path(tmp) / "missing.wav",
                cover_bytes=_make_cover(),
                output_path=out,
            )
            self.assertFalse(ok)
            self.assertIn("audio not found", info)


class CardVideoSizeTests(unittest.TestCase):
    def test_size_is_scaled_without_upscaling_or_odd_dims(self):
        calc = card_video._calc_video_size
        self.assertEqual(calc(4000, 4000, 1920, 1080), (1080, 1080))
        self.assertEqual(calc(1920, 1080, 1920, 1080), (1920, 1080))
        self.assertEqual(calc(1080, 1920, 1920, 1080), (608, 1080))
        self.assertEqual(calc(1000, 1000, 1920, 1080), (1000, 1000))
        self.assertEqual(calc(0, 0, 1920, 1080), (1920, 1080))
        w, h = calc(1279, 719, 1920, 1080)
        self.assertEqual((w % 2, h % 2), (0, 0))


if __name__ == "__main__":
    unittest.main()
