import asyncio
import logging
import os
import sys
from collections import defaultdict

import discord
import yt_dlp
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

log = logging.getLogger("djcammy")

EMBED_CHUNK = 1900


class DiscordLoggingHandler(logging.Handler):
    def __init__(self, bot):
        super().__init__()
        self.bot = bot
        self.buffers = defaultdict(list)
        self.timers = {}

    def emit(self, record):
        # Playback errors arrive from Discord's audio thread.
        self.bot.loop.call_soon_threadsafe(self._buffer_record, record)

    def _buffer_record(self, record):
        log_entry = self.format(record).lower()
        guild_id = getattr(record, "guild_id", None)

        if not guild_id and self.bot.text_channels:
            guild_id = next(iter(self.bot.text_channels))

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
            asyncio.run_coroutine_threadsafe(channel.send(embed=embed), self.bot.loop)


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
    "nocheckcertificate": True,
    "ignoreerrors": False,
    "logtostderr": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "auto",
    "source_address": "0.0.0.0",
}

FFMPEG_OPTIONS = {
    "before_options": "-rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn",
}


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
        self.title = data.get("title") or "unknown"
        self.stream_url = data["url"]
        self.acodec = data.get("acodec", "unknown")
        self.abr = data.get("abr")

    def create_source(self, volume=0.5):
        return CheckedAudio(
            discord.FFmpegPCMAudio(self.stream_url, **FFMPEG_OPTIONS),
            volume=volume,
        )

    @classmethod
    async def from_query(cls, query, *, loop):
        def extract():
            with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
                return ydl.extract_info(query, download=False)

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

    async def setup_hook(self):
        handler = DiscordLoggingHandler(self)
        handler.setLevel(logging.WARNING)
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logging.getLogger().addHandler(handler)

        await self.tree.sync()
        log.info("synced slash commands for %s", self.user)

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
        self.queues[guild_id].clear()

        channel_id = self.text_channels.get(guild_id)
        if channel_id:
            channel = self.get_channel(channel_id)
            if channel:
                await channel.send("naebody here, ah'm awa'")

        await vc.disconnect()
        log.info("auto-left empty channel in guild %s", guild_id)


bot = MusicBot()


async def play_next(guild: discord.Guild):
    async with bot.play_locks[guild.id]:
        await _play_next(guild)


async def _play_next(guild: discord.Guild):
    guild_id = guild.id
    vc = guild.voice_client
    if not vc or not vc.is_connected() or vc.is_playing() or vc.is_paused():
        return

    queue = bot.queues[guild_id]
    if not queue:
        return

    track = queue.pop(0)
    source = None
    try:
        source = track.create_source()
        await source.prepare()
    except Exception as e:
        log.error("couldnae start **%s**: no playable audio received; try again or use another track (%s)",
                  track.title, e or "audio timed out", extra={"guild_id": guild_id})
        await _play_next(guild)
        return

    def after_playing(error):
        if error:
            log.error("playback failed for **%s**: %s — try again or use another track",
                      track.title, error, extra={"guild_id": guild_id})
        asyncio.run_coroutine_threadsafe(play_next(guild), bot.loop)

    try:
        vc.play(source, after=after_playing)
    except Exception:
        source.cleanup()
        raise

    channel_id = bot.text_channels.get(guild_id)
    if channel_id:
        channel = bot.get_channel(channel_id)
        if channel:
            abr_str = f"{round(track.abr)}" if track.abr else "??"
            await channel.send(
                f"noo playin **{track.title.lower()}** ({track.acodec} at {abr_str}kbps)"
            )


@bot.tree.command(name="play", description="play a sang fae youtube")
async def play(interaction: discord.Interaction, query: str):
    if not interaction.user.voice:
        await interaction.response.send_message(
            "ye need tae be in a voice channel ye nugget", ephemeral=True
        )
        return

    await interaction.response.defer()
    guild_id = interaction.guild_id
    bot.text_channels[guild_id] = interaction.channel_id

    try:
        track = await Track.from_query(query, loop=bot.loop)

        vc = interaction.guild.voice_client
        if not vc:
            vc = await interaction.user.voice.channel.connect()
        elif vc.channel != interaction.user.voice.channel:
            await vc.move_to(interaction.user.voice.channel)

        bot.queues[guild_id].append(track)

        if vc.is_playing() or vc.is_paused() or bot.play_locks[guild_id].locked():
            await interaction.followup.send(f"addit tae the cue **{track.title.lower()}**")
        else:
            await interaction.followup.send(f"loadin **{track.title.lower()}**…")
            await play_next(interaction.guild)

    except Exception as e:
        log.error("play error: %s", e, extra={"guild_id": guild_id})
        await interaction.followup.send(f"error: {str(e).lower()}")


@bot.tree.command(name="pause", description="stop the sang for a wee bit")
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
async def resume(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await interaction.response.send_message("resumit")
    else:
        await interaction.response.send_message("ah'm no pausit", ephemeral=True)


@bot.tree.command(name="skip", description="skip this sang")
async def skip(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc and vc.is_playing():
        vc.stop()
        await interaction.response.send_message("skippit")
    else:
        await interaction.response.send_message("naethin is playin", ephemeral=True)


@bot.tree.command(name="leave", description="awa' we go")
async def leave(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if vc:
        bot.queues[interaction.guild_id].clear()
        await vc.disconnect()
        await interaction.response.send_message("awa' we go then")
    else:
        await interaction.response.send_message("ah'm no in a voice channel", ephemeral=True)


@bot.tree.command(name="queue", description="whit's next in the list")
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
