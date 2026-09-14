import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

import bot as music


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
        bad = Mock(title="broken")
        bad.create_source.return_value.prepare = AsyncMock(side_effect=RuntimeError("no audio"))
        good = Mock(title="working", abr=128, acodec="opus")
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
