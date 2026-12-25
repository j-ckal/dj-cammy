import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import bot as music


class LookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_age_restriction_has_actionable_message(self):
        with patch.object(
            music.yt_dlp.YoutubeDL, "extract_info",
            side_effect=music.yt_dlp.utils.DownloadError("Sign in to confirm your age"),
        ):
            with self.assertRaisesRegex(music.TrackUnavailable, "age-restricted"):
                await music.Track.from_query("test", loop=asyncio.get_running_loop())

    async def test_fast_lookup_falls_back_to_default_clients(self):
        used = []

        def extract(ydl, query, download):
            used.append("extractor_args" in ydl.params and bool(ydl.params["extractor_args"]))
            if len(used) == 1:
                raise music.yt_dlp.utils.DownloadError("Sign in to confirm you're not a bot")
            return {"url": "stream"}

        with patch.object(music.yt_dlp.YoutubeDL, "extract_info", extract):
            track = await music.Track.from_query("test", loop=asyncio.get_running_loop())
        self.assertEqual(track.stream_url, "stream")
        self.assertEqual(used, [True, False])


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
        track.extracted_at -= music.STREAM_REUSE_SECONDS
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

    async def test_refresh_waits_until_stream_is_available(self):
        for available_at, expected in ((1003, 3), (9999, music.MAX_STREAM_WAIT), (999, None), (None, None)):
            with self.subTest(available_at=available_at):
                with patch.object(music.Track, "from_query", AsyncMock()) as extract, \
                        patch.object(music.time, "time", return_value=1000), \
                        patch.object(music.asyncio, "sleep", AsyncMock()) as sleep:
                    track = music.Track({"url": "fresh", "webpage_url": "https://video",
                                         "available_at": available_at})
                    await track.refresh()
                extract.assert_not_awaited()
                if expected is None:
                    sleep.assert_not_awaited()
                else:
                    sleep.assert_awaited_once_with(expected)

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

    async def test_unopenable_stream_is_looked_up_again(self):
        vc = Mock()
        vc.is_connected.return_value = True
        vc.is_playing.return_value = vc.is_paused.return_value = False
        guild = SimpleNamespace(id=123, voice_client=vc)
        broken = Mock(prepare=AsyncMock(side_effect=RuntimeError("no audio")))
        working = Mock(prepare=AsyncMock())
        track = Mock(title="track", refresh=AsyncMock())
        track.create_source.side_effect = [broken, broken, working]
        music.bot.queues[guild.id] = [track]
        await music.play_next(guild)
        self.assertEqual([call.kwargs for call in track.refresh.await_args_list],
                         [{}, {"force": True}, {"fallback": True}])
        self.assertIs(vc.play.call_args.args[0], working)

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
