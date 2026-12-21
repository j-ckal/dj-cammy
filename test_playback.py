import asyncio
import unittest
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import bot as music


class CookieTests(unittest.IsolatedAsyncioTestCase):
    async def test_age_restriction_has_actionable_message(self):
        with patch.dict(os.environ, {"YOUTUBE_COOKIE_FILE": ""}), patch.object(
            music.yt_dlp.YoutubeDL, "extract_info",
            side_effect=music.yt_dlp.utils.DownloadError("Sign in to confirm your age"),
        ):
            with self.assertRaisesRegex(music.TrackUnavailable, "age-restricted"):
                await music.Track.from_query("test", loop=asyncio.get_running_loop())

    async def test_cookie_export_loaded_without_modification(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cookies.txt"
            contents = "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t2147483647\tTEST\tfake-cookie\n"
            path.write_text(contents)
            path.chmod(0o400)
            with patch.dict(os.environ, {"YOUTUBE_COOKIE_FILE": str(path)}):
                with music.yt_dlp.YoutubeDL(music.YDL_OPTIONS) as ydl:
                    music.load_youtube_cookies(ydl)
                    self.assertEqual(ydl.cookiejar.get_cookie_header("https://www.youtube.com/"), "TEST=fake-cookie")
                self.assertEqual(path.read_text(), contents)

    async def test_missing_cookie_export_has_safe_message(self):
        with patch.dict(os.environ, {"YOUTUBE_COOKIE_FILE": "/missing/private-cookie-export"}):
            with music.yt_dlp.YoutubeDL(music.YDL_OPTIONS) as ydl:
                with self.assertRaises(music.TrackUnavailable) as error:
                    music.load_youtube_cookies(ydl)
                self.assertNotIn("/missing/", str(error.exception))


class FakeAudio(discord.AudioSource):
    def __init__(self, frames, error=None):
        self.frames = iter(frames)
        self._current_error = error
        self.cleaned = False

    def read(self):
        return next(self.frames, b"")

    def cleanup(self):
        self.cleaned = True


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        music.bot.queues.clear()
        music.bot.text_channels.clear()
        music.bot.play_locks.clear()
        music.bot.state_locks.clear()
        music.bot.generations.clear()

    async def test_skip_paused_track(self):
        vc = Mock()
        vc.is_playing.return_value = False
        vc.is_paused.return_value = True
        interaction = SimpleNamespace(
            guild=SimpleNamespace(voice_client=vc),
            response=SimpleNamespace(send_message=AsyncMock()),
        )
        await music.skip.callback(interaction)
        vc.stop.assert_called_once()

    async def test_all_commands_are_guild_only(self):
        self.assertTrue(all(c.guild_only for c in music.bot.tree.get_commands()))

    async def test_auto_leave_survives_notification_failure(self):
        vc = Mock(channel=SimpleNamespace(members=[]), disconnect=AsyncMock())
        guild = SimpleNamespace(id=123, voice_client=vc)
        member = SimpleNamespace(bot=False, guild=guild)
        music.bot.text_channels[guild.id] = 456
        channel = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("send failed")))
        with patch.object(music.bot, "get_channel", return_value=channel):
            with self.assertLogs("djcammy", level="ERROR"):
                await music.bot.on_voice_state_update(member, None, None)
        vc.disconnect.assert_awaited_once()

    async def test_leave_during_prepare_prevents_playback(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def prepare():
            started.set()
            await release.wait()

        vc = Mock(disconnect=AsyncMock())
        vc.is_connected.return_value = True
        vc.is_playing.return_value = vc.is_paused.return_value = False
        guild = SimpleNamespace(id=123, voice_client=vc)
        source = Mock(prepare=prepare)
        track = Mock(refresh=AsyncMock())
        track.create_source.return_value = source
        music.bot.queues[guild.id] = [track]
        task = asyncio.create_task(music.play_next(guild))
        await started.wait()
        await music.bot.disconnect_guild(guild)
        release.set()
        await task
        vc.play.assert_not_called()
        source.cleanup.assert_called_once()

    async def test_leave_during_extraction_does_not_reconnect(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def extract(*args, **kwargs):
            started.set()
            await release.wait()
            return Mock(title="track")

        channel = SimpleNamespace(connect=AsyncMock())
        guild = SimpleNamespace(id=123, voice_client=None)
        interaction = SimpleNamespace(
            guild=guild, guild_id=guild.id, channel_id=456,
            user=SimpleNamespace(voice=SimpleNamespace(channel=channel)),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(music.Track, "from_query", side_effect=extract):
            task = asyncio.create_task(music.play.callback(interaction, "track"))
            await started.wait()
            await music.bot.disconnect_guild(guild)
            release.set()
            await task
        channel.connect.assert_not_awaited()
        self.assertFalse(music.bot.queues[guild.id])

    async def test_simultaneous_play_connects_once(self):
        guild = SimpleNamespace(id=123, voice_client=None)
        vc = Mock()
        channel = SimpleNamespace()
        vc.channel = channel

        async def connect():
            await asyncio.sleep(0)
            guild.voice_client = vc
            return vc

        channel.connect = AsyncMock(side_effect=connect)
        interaction = SimpleNamespace(
            guild=guild, guild_id=guild.id, channel_id=456,
            user=SimpleNamespace(voice=SimpleNamespace(channel=channel)),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        with patch.object(music.Track, "from_query", AsyncMock(return_value=Mock(title="track"))):
            with patch.object(music, "play_next", AsyncMock()):
                await asyncio.gather(music.play.callback(interaction, "one"),
                                     music.play.callback(interaction, "two"))
        channel.connect.assert_awaited_once()
        self.assertEqual(len(music.bot.queues[guild.id]), 2)

    async def test_unscoped_logs_are_not_relayed(self):
        import logging
        handler = music.DiscordLoggingHandler(music.bot)
        music.bot.text_channels[123] = 456
        handler._buffer_record(logging.LogRecord("test", logging.ERROR, "", 0, "error", (), None))
        self.assertFalse(handler.buffers)

    async def test_stream_is_refreshed_and_headers_are_forwarded(self):
        import shlex
        track = music.Track({"title": "old", "url": "expired", "webpage_url": "https://video"})
        fresh = music.Track({"title": "new", "url": "fresh", "webpage_url": "https://video",
                             "http_headers": {"User-Agent": "some agent", "Referer": "https://video"}})
        with patch.object(music.Track, "from_query", AsyncMock(return_value=fresh)) as extract:
            await track.refresh()
        self.assertEqual(extract.call_args.args[0], "https://video")
        with patch.object(music.discord, "FFmpegPCMAudio", return_value=FakeAudio([])) as ffmpeg:
            track.create_source()
        self.assertEqual(ffmpeg.call_args.args[0], "fresh")
        args = shlex.split(ffmpeg.call_args.kwargs["before_options"])
        self.assertEqual(args[args.index("-headers") + 1],
                         "User-Agent: some agent\r\nReferer: https://video\r\n")
        self.assertNotIn("nocheckcertificate", music.YDL_OPTIONS)

    async def test_first_audio_frame_is_preserved(self):
        frame = b"\x01\x00" * 1920
        source = music.CheckedAudio(FakeAudio([frame]), volume=1)
        await source.prepare()
        self.assertEqual(source.read(), frame)
        self.assertEqual(source.read(), b"")

    async def test_empty_stream_is_rejected_and_cleaned(self):
        original = FakeAudio([])
        source = music.CheckedAudio(original)
        with self.assertRaisesRegex(RuntimeError, "no playable audio"):
            await source.prepare()
        self.assertTrue(original.cleaned)

    async def test_midstream_failure_crosses_volume_wrapper(self):
        original = FakeAudio([b"\x00" * 3840])
        source = music.CheckedAudio(original)
        await source.prepare()
        source.read()
        original._current_error = RuntimeError("FFmpeg exited with code 8")
        with self.assertRaisesRegex(RuntimeError, "stopped unexpectedly"):
            source.read()

    async def test_failed_track_is_not_announced_and_next_track_plays(self):
        vc = Mock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = False
        vc.is_paused.return_value = False
        guild = SimpleNamespace(id=123, voice_client=vc)
        channel = SimpleNamespace(send=AsyncMock())
        bad = Mock(title="broken", refresh=AsyncMock())
        bad.create_source.return_value.prepare = AsyncMock(side_effect=RuntimeError("no audio"))
        good = Mock(title="working", abr=128, acodec="opus", refresh=AsyncMock())
        good.create_source.return_value.prepare = AsyncMock()
        music.bot.queues[guild.id] = [bad, good]
        music.bot.text_channels[guild.id] = 456
        with patch.object(music.bot, "get_channel", return_value=channel):
            with self.assertLogs("djcammy", level="ERROR"):
                await music.play_next(guild)
        vc.play.assert_called_once()
        channel.send.assert_awaited_once()
        self.assertIn("working", channel.send.call_args.args[0])
        self.assertNotIn("broken", channel.send.call_args.args[0])
        music.bot.queues.clear()
        music.bot.text_channels.clear()


if __name__ == "__main__":
    unittest.main()
