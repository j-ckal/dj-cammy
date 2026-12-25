import asyncio
import logging
import shlex
import os
import sys
import time
from collections import defaultdict

import discord
import yt_dlp
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

log = logging.getLogger("djcammy")

EMBED_CHUNK = 1900
UPDATE_INTERVAL = 24 * 60 * 60
MAX_STREAM_WAIT = 60
# YouTube stream links last about six hours; reuse them well within that.
STREAM_REUSE_SECONDS = 60 * 60


class DiscordLoggingHandler(logging.Handler):
    def __init__(self, bot):
        super().__init__()
        self.bot = bot
        self.buffers = defaultdict(list)
        self.timers = {}

    def emit(self, record):
        # Playback errors arrive from Discord's audio thread.
        if getattr(record, "guild_id", None) is None:
            return
        try:
            self.bot.loop.call_soon_threadsafe(self._buffer_record, record)
        except RuntimeError:
            self.handleError(record)

    def _buffer_record(self, record):
        log_entry = self.format(record).lower()
        guild_id = getattr(record, "guild_id", None)

        if not guild_id:
            return

        self.buffers[guild_id].append(log_entry)

        if self.timers.get(guild_id) is None:
            self.timers[guild_id] = self.bot.loop.call_later(
                1.0, self.flush_guild_logs, guild_id
            )

    def flush_guild_logs(self, guild_id):
        buffer = self.buffers.pop(guild_id, [])
        self.timers[guild_id] = None

        if not buffer:
            return

        channel_id = self.bot.text_channels.get(guild_id)
        if not channel_id:
            return
        channel = self.bot.get_channel(channel_id)
        if not channel:
            return

        for chunk in _chunk_lines(buffer, EMBED_CHUNK):
            embed = discord.Embed(
                description=f"```log\n{chunk}\n```",
                color=0x2B2D31,
            )
            self.bot.submit_background(channel.send(embed=embed))


def _chunk_lines(lines, limit):
    current = ""
    for line in lines:
        if len(line) > limit:
            line = line[: limit - 3] + "..."
        if current and len(current) + 1 + len(line) > limit:
            yield current
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        yield current


YDL_OPTIONS = {
    "format": "bestaudio/best",
    "restrictfilenames": True,
    "noplaylist": True,
    "ignoreerrors": False,
    "logtostderr": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "auto",
    "source_address": "0.0.0.0",
}

# This client needs no JavaScript challenge or ad wait, so it is several seconds faster
# than yt-dlp's default clients, which remain the fallback.
FAST_YDL_OPTIONS = {
    **YDL_OPTIONS,
    "extractor_args": {"youtube": {"player_client": ["visionos"]}},
}

FFMPEG_OPTIONS = {
    "before_options": "-rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


class TrackUnavailable(Exception):
    """An expected extraction failure with a safe message for Discord."""


class CheckedAudio(discord.PCMVolumeTransformer):
    """Keep the first decoded frame and propagate FFmpeg failures through volume control."""

    first_frame = None

    def read(self):
        if self.first_frame is not None:
            frame, self.first_frame = self.first_frame, None
            return frame
        frame = super().read()
        if not frame and getattr(self.original, "_current_error", None):
            raise RuntimeError("the audio stream stopped unexpectedly")
        return frame

    async def prepare(self):
        try:
            self.first_frame = await asyncio.wait_for(asyncio.to_thread(self.read), 20)
            if not self.first_frame:
                raise RuntimeError("YouTube returned no playable audio")
        except BaseException:
            self.cleanup()
            raise


class Track:
    """Lightweight handle to a resolved yt-dlp entry. Creates the ffmpeg source on demand."""

    def __init__(self, data):
        self.data = data
        self.extracted_at = time.time()
        self.title = data.get("title") or "unknown"
        self.webpage_url = data.get("webpage_url") or data.get("original_url")
        self.stream_url = data["url"]
        self.acodec = data.get("acodec", "unknown")
        self.abr = data.get("abr")

    def create_source(self, volume=0.75):
        options = dict(FFMPEG_OPTIONS)
        headers = self.data.get("http_headers") or {}
        if headers:
            # Quote as one FFmpeg argument and reject header injection.
            header_lines = []
            for name, value in headers.items():
                if any(c in str(name) + str(value) for c in "\r\n"):
                    raise ValueError("invalid stream HTTP header")
                header_lines.append(f"{name}: {value}\r\n")
            options["before_options"] += " -headers " + shlex.quote("".join(header_lines))
        return CheckedAudio(
            discord.FFmpegPCMAudio(self.stream_url, **options),
            volume=volume,
        )

    async def refresh(self, *, force=False, fallback=False):
        if force or fallback or time.time() - self.extracted_at >= STREAM_REUSE_SECONDS:
            if not self.webpage_url:
                raise ValueError("track has no reusable video URL")
            refreshed = await self.from_query(
                self.webpage_url, loop=asyncio.get_running_loop(), fallback=fallback
            )
            self.__dict__.update(refreshed.__dict__)
        await self.wait_until_available()

    async def wait_until_available(self):
        """YouTube answers 403 until the pre-roll ad would have ended; yt-dlp only waits in downloads."""
        delay = (self.data.get("available_at") or 0) - time.time()
        if delay > 0:
            await asyncio.sleep(min(delay, MAX_STREAM_WAIT))

    @classmethod
    async def from_query(cls, query, *, loop, fallback=False):
        def extract():
            if not fallback:
                try:
                    with yt_dlp.YoutubeDL(FAST_YDL_OPTIONS) as ydl:
                        return ydl.extract_info(query, download=False)
                except yt_dlp.utils.DownloadError:
                    log.info("fast YouTube lookup failed, trying the default clients")
            with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
                try:
                    return ydl.extract_info(query, download=False)
                except yt_dlp.utils.DownloadError as exc:
                    message = str(exc).lower()
                    if "confirm your age" in message or "age-restricted" in message:
                        raise TrackUnavailable(
                            "that video's age-restricted — try another upload"
                        ) from None
                    raise TrackUnavailable(
                        "ah couldnae fetch that track from YouTube — try another link "
                        "or try again later"
                    ) from None

        data = await loop.run_in_executor(None, extract)
        if "entries" in data:
            data = data["entries"][0]
        return cls(data)


class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)
        self.queues: dict[int, list[Track]] = defaultdict(list)
        self.text_channels: dict[int, int] = {}
        self.play_locks = defaultdict(asyncio.Lock)
        self.state_locks = defaultdict(asyncio.Lock)
        self.generations = defaultdict(int)

    def submit_background(self, coroutine):
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        except RuntimeError:
            coroutine.close()
            log.exception("could not schedule background work")
            return

        def completed(future):
            if future.cancelled():
                return
            try:
                future.result()
            except Exception:
                # No guild ID: relay failures must never relay themselves.
                log.exception("background work failed")

        future.add_done_callback(completed)

    async def disconnect_guild(self, guild):
        self.generations[guild.id] += 1
        self.queues[guild.id].clear()
        async with self.state_locks[guild.id]:
            vc = guild.voice_client
            if vc:
                await vc.disconnect()
            return vc is not None

    async def setup_hook(self):
        handler = DiscordLoggingHandler(self)
        handler.setLevel(logging.WARNING)
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logging.getLogger().addHandler(handler)

        await self.tree.sync()
        log.info("synced slash commands for %s", self.user)
        self.loop.create_task(self.update_yt_dlp_daily())

    async def update_yt_dlp_daily(self):
        """Upgrade yt-dlp once a day; restart into the new version when idle."""
        while True:
            await asyncio.sleep(UPDATE_INTERVAL)
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "pip", "install", "--no-cache-dir",
                "--disable-pip-version-check", "-q", "-U", "yt-dlp[default]",
            )
            if await proc.wait() != 0:
                log.warning("yt-dlp update check failed")
                continue
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "import yt_dlp.version as v; print(v.__version__)",
                stdout=asyncio.subprocess.PIPE,
            )
            out, _ = await proc.communicate()
            latest = out.decode().strip()
            if not latest or latest == yt_dlp.version.__version__:
                continue
            log.info("yt-dlp %s -> %s, restarting when idle", yt_dlp.version.__version__, latest)
            while any(vc.is_connected() for vc in self.voice_clients):
                await asyncio.sleep(60)
            os.execv(sys.executable, [sys.executable, *sys.argv])

    async def on_ready(self):
        log.info("logged in as %s (id: %s)", self.user, self.user.id)

    async def on_voice_state_update(self, member, before, after):
        if member.bot:
            return
        vc = member.guild.voice_client
        if not vc or vc.channel is None:
            return
        humans = [m for m in vc.channel.members if not m.bot]
        if humans:
            return

        guild_id = member.guild.id
        await self.disconnect_guild(member.guild)
        log.info("auto-left empty channel in guild %s", guild_id)
        channel_id = self.text_channels.get(guild_id)
        channel = self.get_channel(channel_id) if channel_id else None
        if channel:
            try:
                await channel.send("naebody here, ah'm awa'")
            except Exception:
                log.exception("could not send auto-leave notification")



bot = MusicBot()


async def play_next(guild: discord.Guild):
    async with bot.play_locks[guild.id]:
        await _play_next(guild)


async def _play_next(guild: discord.Guild):
    guild_id = guild.id
    generation = bot.generations[guild_id]
    while bot.generations[guild_id] == generation:
        vc = guild.voice_client
        if not vc or not vc.is_connected() or vc.is_playing() or vc.is_paused():
            return
        queue = bot.queues[guild_id]
        if not queue:
            return
        track = queue.pop(0)
        source = None
        try:
            # YouTube randomly refuses some streams; a new lookup usually gets a working one.
            for attempt in ({}, {"force": True}, {"fallback": True}):
                await track.refresh(**attempt)
                if bot.generations[guild_id] != generation:
                    return
                source = track.create_source()
                try:
                    await source.prepare()
                    break
                except Exception:
                    if "fallback" in attempt:
                        raise
                    log.info("stream would not open, looking it up again")
            async with bot.state_locks[guild_id]:
                if (bot.generations[guild_id] != generation
                        or guild.voice_client is not vc or not vc.is_connected()):
                    source.cleanup()
                    return

                def after_playing(error):
                    if error:
                        log.error("playback failed for **%s**: %s", track.title, error,
                                  extra={"guild_id": guild_id})
                    bot.submit_background(advance())

                async def advance():
                    if bot.generations[guild_id] == generation:
                        await play_next(guild)

                vc.play(source, after=after_playing)
        except asyncio.CancelledError:
            if source is not None:
                source.cleanup()
            raise
        except TrackUnavailable as exc:
            if source is not None:
                source.cleanup()
            log.warning("skippin **%s**: %s", track.title, exc,
                        extra={"guild_id": guild_id})
            continue
        except Exception:
            if source is not None:
                source.cleanup()
            log.exception("couldnae start **%s**", track.title,
                          extra={"guild_id": guild_id})
            continue

        channel_id = bot.text_channels.get(guild_id)
        channel = bot.get_channel(channel_id) if channel_id else None
        if channel:
            abr_str = f"{round(track.abr)}" if track.abr else "??"
            try:
                await channel.send(
                    f"noo playin **{track.title.lower()}** ({track.acodec} at {abr_str}kbps)"
                )
            except Exception:
                log.exception("could not send playback notification")
        return


@bot.tree.command(name="play", description="play a sang fae youtube")
@discord.app_commands.guild_only()
async def play(interaction: discord.Interaction, query: str):
    if not interaction.user.voice:
        await interaction.response.send_message(
            "ye need tae be in a voice channel ye nugget", ephemeral=True
        )
        return

    guild_id = interaction.guild_id
    generation = bot.generations[guild_id]
    await interaction.response.defer()
    bot.text_channels[guild_id] = interaction.channel_id

    try:
        track = await Track.from_query(query, loop=bot.loop)

        async with bot.state_locks[guild_id]:
            if bot.generations[guild_id] != generation:
                await interaction.followup.send("play cancelled because ah left the channel")
                return
            voice = interaction.user.voice
            if not voice or not voice.channel:
                await interaction.followup.send("ye need tae be in a voice channel ye nugget")
                return
            vc = interaction.guild.voice_client
            if not vc:
                vc = await voice.channel.connect()
            elif vc.channel != voice.channel:
                await vc.move_to(voice.channel)
            if bot.generations[guild_id] != generation:
                await interaction.followup.send("play cancelled because ah left the channel")
                return
            bot.queues[guild_id].append(track)
            queued = vc.is_playing() or vc.is_paused() or bot.play_locks[guild_id].locked()

        try:
            message = f"addit tae the cue **{track.title.lower()}**" if queued else f"loadin **{track.title.lower()}**…"
            await interaction.followup.send(message)
        finally:
            await play_next(interaction.guild)

    except TrackUnavailable as exc:
        await interaction.followup.send(str(exc))
    except Exception as e:
        log.exception("play error: %s", e, extra={"guild_id": guild_id})
        await interaction.followup.send(f"error: {str(e).lower()}")


@bot.tree.command(name="pause", description="stop the sang for a wee bit")
@discord.app_commands.guild_only()
async def pause(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await interaction.response.send_message("pausit")
    else:
        await interaction.response.send_message(
            "naethin playin or already pausit", ephemeral=True
        )


@bot.tree.command(name="resume", description="get the sang goin again")
@discord.app_commands.guild_only()
async def resume(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await interaction.response.send_message("resumit")
    else:
        await interaction.response.send_message("ah'm no pausit", ephemeral=True)


@bot.tree.command(name="skip", description="skip this sang")
@discord.app_commands.guild_only()
async def skip(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
        await interaction.response.send_message("skippit")
    else:
        await interaction.response.send_message("naethin is playin", ephemeral=True)


@bot.tree.command(name="leave", description="awa' we go")
@discord.app_commands.guild_only()
async def leave(interaction: discord.Interaction):
    await interaction.response.defer()
    disconnected = await bot.disconnect_guild(interaction.guild)
    if disconnected:
        await interaction.followup.send("awa' we go then")
    else:
        await interaction.followup.send("ah'm no in a voice channel", ephemeral=True)


@bot.tree.command(name="queue", description="whit's next in the list")
@discord.app_commands.guild_only()
async def queue(interaction: discord.Interaction):
    queue_list = bot.queues.get(interaction.guild_id) or []
    if not queue_list:
        await interaction.response.send_message(
            "the cue is empty, like ma pockets", ephemeral=True
        )
        return

    queue_str = "\n".join(
        f"{i + 1}. {track.title.lower()}" for i, track in enumerate(queue_list[:10])
    )
    if len(queue_list) > 10:
        queue_str += f"\n... and {len(queue_list) - 10} mair"

    embed = discord.Embed(
        title="the cue",
        description=f"```\n{queue_str}\n```",
        color=0x2B2D31,
    )
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="clear", description="bin the hail cue")
@discord.app_commands.guild_only()
async def clear(interaction: discord.Interaction):
    queue_list = bot.queues.get(interaction.guild_id)
    if queue_list:
        queue_list.clear()
        await interaction.response.send_message("cue's bin binned")
    else:
        await interaction.response.send_message("naethin tae clear, boss", ephemeral=True)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not TOKEN:
        log.error("no token funnd — set DISCORD_TOKEN in .env")
        sys.exit(1)
    bot.run(TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
