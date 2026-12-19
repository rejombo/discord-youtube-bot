import asyncio
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Optional

import discord
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

discord.utils.setup_logging(level=logging.INFO)
logging.getLogger("discord.voice_client").setLevel(logging.INFO)
logging.getLogger("discord.voice_state").setLevel(logging.INFO)


def patch_dave_transitions() -> None:
    """Исправляет баг discord.py 2.7.1 (#10557): передаёт prepare_transition/execute_transition в davey.DaveSession."""
    from discord.gateway import DiscordVoiceWebSocket
    from discord.voice_state import VoiceConnectionState

    orig_send_ready = DiscordVoiceWebSocket.send_transition_ready
    orig_execute = VoiceConnectionState._execute_transition

    async def patched_send_transition_ready(self, transition_id: int) -> None:
        conn = self._connection
        if conn.dave_session is not None and transition_id in conn.dave_pending_transitions:
            proto_ver = conn.dave_pending_transitions[transition_id]
            try:
                conn.dave_session.prepare_transition(transition_id, proto_ver)
            except Exception as exc:
                print(f"[DAVE prepare_transition({transition_id}, {proto_ver}) error] {exc}", file=sys.stderr)
        await orig_send_ready(self, transition_id)

    async def patched_execute_transition(self, transition_id: int) -> None:
        if self.dave_session is not None:
            if transition_id == 0 and transition_id in self.dave_pending_transitions:
                proto_ver = self.dave_pending_transitions[0]
                try:
                    self.dave_session.prepare_transition(0, proto_ver)
                except Exception as exc:
                    print(f"[DAVE prepare_transition(0, {proto_ver}) error] {exc}", file=sys.stderr)
            try:
                self.dave_session.execute_transition(transition_id)
            except Exception as exc:
                print(f"[DAVE execute_transition({transition_id}) error] {exc}", file=sys.stderr)
        await orig_execute(self, transition_id)

    DiscordVoiceWebSocket.send_transition_ready = patched_send_transition_ready
    VoiceConnectionState._execute_transition = patched_execute_transition


patch_dave_transitions()

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "").strip()

DENO_PATH = shutil.which("deno") or (
    "/usr/local/bin/deno" if os.path.exists("/usr/local/bin/deno") else None
)
NODE_PATH = shutil.which("node") or (
    r"C:\Program Files\nodejs\node.exe"
    if os.name == "nt" and os.path.exists(r"C:\Program Files\nodejs\node.exe")
    else None
)

def resolve_cookies_path() -> Optional[str]:
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt"),
        "/etc/secrets/cookies.txt",
    ]
    for path in candidates:
        if os.path.isfile(path):
            # Копируем во временный файл, если исходник в read-only (например /etc/secrets на Render)
            if path.startswith("/etc/secrets/"):
                tmp_path = "/tmp/yt_cookies.txt"
                try:
                    shutil.copyfile(path, tmp_path)
                    return tmp_path
                except Exception:
                    pass
            return path
    return None


COOKIES_PATH = resolve_cookies_path()

WGCF_BIN = shutil.which("wgcf") or (
    "/usr/local/bin/wgcf" if os.path.exists("/usr/local/bin/wgcf") else None
)
WIREPROXY_BIN = shutil.which("wireproxy") or (
    "/usr/local/bin/wireproxy" if os.path.exists("/usr/local/bin/wireproxy") else None
)
WARP_SOCKS_PORT = 8086
WARP_HTTP_PORT = 8087
YTDLP_PROXY = os.getenv("YTDLP_PROXY", "").strip()
ENABLE_WARP = (
    os.getenv("ENABLE_WARP", "").strip().lower() in ("1", "true", "yes")
    or bool(os.getenv("PORT", "").strip())
)
_warp_proc: Optional[subprocess.Popen] = None


def is_warp_ready(timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", WARP_SOCKS_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def start_warp_process() -> None:
    global _warp_proc
    if not (WGCF_BIN and WIREPROXY_BIN):
        return
    if _warp_proc is not None and _warp_proc.poll() is None:
        return

    wg_dir = "/tmp/wgcf"
    os.makedirs(wg_dir, exist_ok=True)
    conf_path = os.path.join(wg_dir, "wireproxy.conf")

    if not os.path.exists(conf_path):
        try:
            if not os.path.exists(os.path.join(wg_dir, "wgcf-account.toml")):
                print("[WARP] Registering wgcf account...")
                subprocess.run([WGCF_BIN, "register", "--accept-tos"], cwd=wg_dir, check=True, timeout=20)
            print("[WARP] Generating wgcf profile...")
            subprocess.run([WGCF_BIN, "generate"], cwd=wg_dir, check=True, timeout=20)
            with open(os.path.join(wg_dir, "wgcf-profile.conf"), "r", encoding="utf-8") as f:
                profile = f.read()
            with open(conf_path, "w", encoding="utf-8") as f:
                f.write(
                    profile
                    + f"\n[Socks5]\nBindAddress = 127.0.0.1:{WARP_SOCKS_PORT}\n"
                    + f"\n[http]\nBindAddress = 127.0.0.1:{WARP_HTTP_PORT}\n"
                )
        except Exception as exc:
            print(f"[WARP setup error] {exc}", file=sys.stderr)
            return

    print(f"[WARP] Starting wireproxy on 127.0.0.1:{WARP_SOCKS_PORT} (SOCKS5) / :{WARP_HTTP_PORT} (HTTP)")
    _warp_proc = subprocess.Popen([WIREPROXY_BIN, "-c", conf_path])


def wait_for_warp(max_wait: float = 12.0) -> bool:
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        if is_warp_ready():
            return True
        time.sleep(0.5)
    return is_warp_ready()

YTDL_OPTIONS: dict = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": False,
    "no_warnings": False,
    "default_search": "ytsearch",
    "extract_flat": False,
    "socket_timeout": 15,
    "ignoreconfig": True,
}
try:
    import yt_dlp_ejs  # noqa: F401
except ImportError:
    YTDL_OPTIONS["remote_components"] = ["ejs:github"]
if DENO_PATH:
    YTDL_OPTIONS["js_runtimes"] = {"deno": {"path": DENO_PATH}}
elif NODE_PATH:
    YTDL_OPTIONS["js_runtimes"] = {"node": {"path": NODE_PATH}}
if COOKIES_PATH:
    YTDL_OPTIONS["cookiefile"] = COOKIES_PATH

ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)
_ytdl_proxy_cache: Dict[str, yt_dlp.YoutubeDL] = {}


@dataclass
class Track:
    title: str
    webpage_url: str
    stream_url: Optional[str] = None
    duration: Optional[int] = None
    requester: str = ""
    is_live: bool = False
    http_headers: Dict[str, str] = field(default_factory=dict)
    format_info: str = ""
    http_proxy: Optional[str] = None
    extracted_at: float = field(default_factory=time.monotonic)


def format_duration(seconds: Optional[int], is_live: bool = False) -> str:
    if is_live:
        return "LIVE"
    if not seconds:
        return "?:??"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def build_ffmpeg_options(
    http_headers: Optional[Dict[str, str]] = None,
    http_proxy: Optional[str] = None,
) -> dict:
    before_parts = [
        "-reconnect 1",
        "-reconnect_streamed 1",
        "-reconnect_delay_max 5",
    ]
    if http_proxy:
        safe_proxy = http_proxy.replace('"', '\\"')
        before_parts.append(f'-http_proxy "{safe_proxy}"')
    if http_headers:
        ua = http_headers.get("User-Agent")
        if ua:
            safe_ua = ua.replace('"', '\\"')
            before_parts.append(f'-user_agent "{safe_ua}"')
    return {
        "before_options": " ".join(before_parts),
        "options": "-vn -loglevel warning",
    }


def _is_permanent_video_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    permanent_markers = (
        "video unavailable",
        "private video",
        "this video has been removed",
        "blocked due to the claimed content",
        "copyright",
        "members-only content",
        "join this channel to get access",
        "this live event will begin in",
        "premieres in",
    )
    return any(marker in msg for marker in permanent_markers)


def _pick_better_error(prev_err: Optional[Exception], new_err: Exception) -> Exception:
    if prev_err is None:
        return new_err
    new_msg = str(new_err).lower()
    prev_msg = str(prev_err).lower()
    generic_markers = ("failed to extract any player response", "unable to extract")
    if any(m in new_msg for m in generic_markers) and not any(m in prev_msg for m in generic_markers):
        return prev_err
    return new_err


def _extract_with_proxy(query: str, proxy_url: Optional[str]) -> tuple[Optional[dict], Optional[Exception]]:
    last_err: Optional[Exception] = None
    client_fallbacks = [
        None,
        ["android_vr"],
        ["tv_simply", "mweb", "web"],
    ]

    for clients in client_fallbacks:
        try:
            if clients is None and not proxy_url:
                info = ytdl.extract_info(query, download=False)
            elif clients is None and proxy_url:
                if proxy_url not in _ytdl_proxy_cache:
                    opts = dict(YTDL_OPTIONS)
                    opts["proxy"] = proxy_url
                    _ytdl_proxy_cache[proxy_url] = yt_dlp.YoutubeDL(opts)
                info = _ytdl_proxy_cache[proxy_url].extract_info(query, download=False)
            else:
                opts = dict(YTDL_OPTIONS)
                if proxy_url:
                    opts["proxy"] = proxy_url
                opts.pop("cookiefile", None)
                opts["extractor_args"] = {"youtube": {"player_client": clients}}
                info = yt_dlp.YoutubeDL(opts).extract_info(query, download=False)
            if info:
                return info, None
        except Exception as exc:
            last_err = _pick_better_error(last_err, exc)
            print(f"[YTDLP proxy={proxy_url or 'direct'} fallback {clients}] failed: {exc}", file=sys.stderr)
            if _is_permanent_video_error(exc):
                break
    return None, last_err


def _extract_sync(query: str) -> Track:
    info: Optional[dict] = None
    last_err: Optional[Exception] = None
    used_proxy: Optional[str] = None

    if YTDLP_PROXY:
        info, last_err = _extract_with_proxy(query, YTDLP_PROXY)
        used_proxy = YTDLP_PROXY
    elif ENABLE_WARP and WGCF_BIN and WIREPROXY_BIN:
        if not is_warp_ready():
            start_warp_process()
            wait_for_warp(10.0)
        if is_warp_ready():
            warp_socks = f"socks5://127.0.0.1:{WARP_SOCKS_PORT}"
            info, last_err = _extract_with_proxy(query, warp_socks)
            if info:
                used_proxy = warp_socks
        if not info and not (last_err and _is_permanent_video_error(last_err)):
            direct_info, direct_err = _extract_with_proxy(query, None)
            if direct_info:
                info = direct_info
            elif direct_err:
                last_err = _pick_better_error(last_err, direct_err)
    else:
        info, last_err = _extract_with_proxy(query, None)

    if not info:
        raise ValueError(last_err or "Не удалось получить информацию по запросу.")

    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise ValueError("По вашему запросу ничего не найдено на YouTube.")
        info = entries[0]

    stream_url = info.get("url")
    if not stream_url:
        raise ValueError("Не удалось получить прямую аудиоссылку.")

    fmt_info = f"ext={info.get('ext')} acodec={info.get('acodec')} proto={info.get('protocol')}"
    ffmpeg_proxy: Optional[str] = None
    if used_proxy:
        if used_proxy.startswith("socks5://127.0.0.1:"):
            ffmpeg_proxy = f"http://127.0.0.1:{WARP_HTTP_PORT}"
        elif used_proxy.startswith(("http://", "https://")):
            ffmpeg_proxy = used_proxy

    return Track(
        title=info.get("title") or "Без названия",
        webpage_url=info.get("webpage_url") or query,
        stream_url=stream_url,
        duration=info.get("duration"),
        is_live=bool(info.get("is_live")),
        http_headers=dict(info.get("http_headers") or {}),
        format_info=fmt_info,
        http_proxy=ffmpeg_proxy,
    )


async def extract_track(query: str) -> Track:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _extract_sync, query)


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

queues: Dict[int, Deque[Track]] = {}
current_tracks: Dict[int, Optional[Track]] = {}
idle_disconnect_tasks: Dict[int, asyncio.Task] = {}


def get_queue(guild_id: int) -> Deque[Track]:
    if guild_id not in queues:
        queues[guild_id] = deque()
    return queues[guild_id]


def find_ffmpeg_executable() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    return "ffmpeg"


def create_audio_source(track: Track) -> discord.AudioSource:
    ffmpeg_opts = build_ffmpeg_options(track.http_headers, track.http_proxy)
    raw_source = discord.FFmpegPCMAudio(
        track.stream_url,
        executable=find_ffmpeg_executable(),
        stderr=sys.stderr,
        **ffmpeg_opts,
    )
    return discord.PCMVolumeTransformer(raw_source, volume=1.0)


async def play_next(ctx: commands.Context) -> None:
    guild_id = ctx.guild.id
    voice_client = ctx.voice_client

    if not voice_client or not voice_client.is_connected():
        current_tracks[guild_id] = None
        return

    queue = get_queue(guild_id)
    if not queue:
        current_tracks[guild_id] = None
        return

    track = queue.popleft()

    if not track.stream_url or (time.monotonic() - track.extracted_at > 3600 * 3):
        try:
            # Обновляем прямую ссылку только если она могла протухнуть (>3 часов в очереди)
            fresh = await extract_track(track.webpage_url)
            track.stream_url = fresh.stream_url
            track.title = fresh.title
            track.duration = fresh.duration
            track.is_live = fresh.is_live
            track.http_headers = fresh.http_headers
            track.format_info = fresh.format_info
            track.http_proxy = fresh.http_proxy
            track.extracted_at = fresh.extracted_at
        except Exception as exc:
            print(f"[Extract error] {exc}", file=sys.stderr)
            await ctx.send(f"Не удалось воспроизвести **{track.title}**: `{exc}`")
            await play_next(ctx)
            return

    current_tracks[guild_id] = track

    def after_playback(error: Optional[Exception]) -> None:
        if error:
            print(f"[Player error] {error}", file=sys.stderr)
        else:
            print(f"[Finished] {track.title}")
        future = asyncio.run_coroutine_threadsafe(play_next(ctx), bot.loop)
        try:
            future.result()
        except Exception as exc:
            print(f"[Queue callback error] {exc}", file=sys.stderr)

    conn = getattr(voice_client, "_connection", None)
    dave_ver = getattr(conn, "dave_protocol_version", None)
    dave_sess = getattr(conn, "dave_session", None)
    can_enc = getattr(conn, "can_encrypt", None)
    print(
        f"[PLAY] {track.title} ({track.format_info}) | "
        f"dave_ver={dave_ver} dave_ready={getattr(dave_sess, 'ready', None)} "
        f"dave_status={getattr(dave_sess, 'status', None)} dave_epoch={getattr(dave_sess, 'epoch', None)} "
        f"can_encrypt={can_enc}"
    )
    source = create_audio_source(track)
    voice_client.play(source, after=after_playback)

    async def _log_dave_later():
        await asyncio.sleep(2.0)
        if voice_client.is_connected():
            ds = getattr(conn, "dave_session", None)
            print(
                f"[DAVE +2s] dave_ver={getattr(conn, 'dave_protocol_version', None)} "
                f"dave_ready={getattr(ds, 'ready', None)} "
                f"dave_status={getattr(ds, 'status', None)} "
                f"dave_epoch={getattr(ds, 'epoch', None)} "
                f"can_encrypt={getattr(conn, 'can_encrypt', None)}"
            )

    asyncio.create_task(_log_dave_later())

    duration_str = format_duration(track.duration, track.is_live)
    await ctx.send(f"Сейчас играет: **{track.title}** `[{duration_str}]`")


async def start_health_server_if_needed() -> None:
    """Запускает минимальный HTTP-сервер, если хостинг (например, Render/Koyeb) задаёт переменную PORT."""
    port_str = os.getenv("PORT", "").strip()
    if not port_str:
        return
    try:
        from aiohttp import web

        app = web.Application()
        app.router.add_get("/", lambda _req: web.Response(text="YouTube Bot is running"))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "0.0.0.0", int(port_str))
        await site.start()
        print(f"Health-check HTTP сервер запущен на порту {port_str}")
    except Exception as exc:
        print(f"[Health server error] {exc}", file=sys.stderr)


@bot.event
async def on_ready() -> None:
    print(f"Бот запущен как {bot.user} (ID: {bot.user.id})")
    print(f"FFmpeg: {find_ffmpeg_executable()}")
    print(f"JS runtime: {DENO_PATH or NODE_PATH or 'не найден'}")
    print(f"Cookies: {COOKIES_PATH or 'не используются'}")
    for guild in bot.guilds:
        try:
            if guild.me and guild.me.nick != "YouTube Bot":
                await guild.me.edit(nick="YouTube Bot")
        except Exception as exc:
            print(f"[Nick update skipped on {guild.name}] {exc}")
    print("Готов к работе! Команды: !play, !skip, !stop, !queue")


@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    guild = member.guild
    voice_client = guild.voice_client
    if not voice_client or not voice_client.is_connected() or not voice_client.channel:
        return

    channel = voice_client.channel
    human_members = [m for m in channel.members if not m.bot]

    existing_task = idle_disconnect_tasks.get(guild.id)
    if human_members:
        if existing_task and not existing_task.done():
            existing_task.cancel()
            idle_disconnect_tasks.pop(guild.id, None)
        return

    if existing_task and not existing_task.done():
        return

    async def _disconnect_if_empty() -> None:
        try:
            await asyncio.sleep(5)
            vc = guild.voice_client
            if not vc or not vc.is_connected() or not vc.channel:
                return
            if any(not m.bot for m in vc.channel.members):
                return
            ch_name = vc.channel.name
            get_queue(guild.id).clear()
            current_tracks[guild.id] = None
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect()
            print(f"[VOICE] Left empty channel {ch_name} in {guild.name}")
        except asyncio.CancelledError:
            pass
        finally:
            idle_disconnect_tasks.pop(guild.id, None)

    idle_disconnect_tasks[guild.id] = asyncio.create_task(_disconnect_if_empty())


@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError) -> None:
    print(f"[Command error] {ctx.command}: {error}", file=sys.stderr)
    await ctx.send(f"Ошибка команды: `{error}`")


@bot.command(name="play", aliases=["p"])
async def play(ctx: commands.Context, *, query: str = "") -> None:
    print(f"[CMD !play] user={ctx.author} query={query!r}")
    if not query.strip():
        await ctx.send("Укажите ссылку на YouTube или поисковый запрос: `!play <ссылка или запрос>`")
        return

    if not ctx.author.voice or not ctx.author.voice.channel:
        await ctx.send("Сначала зайдите в голосовой канал!")
        return

    user_channel = ctx.author.voice.channel
    voice_client = ctx.voice_client

    async def _ensure_voice():
        vc = voice_client
        if vc is None:
            print(f"[VOICE] Connecting to {user_channel.name}...")
            vc = await user_channel.connect(timeout=20.0)
            print("[VOICE] Connected!")
        elif vc.channel != user_channel:
            print(f"[VOICE] Moving to {user_channel.name}...")
            await vc.move_to(user_channel)
            print("[VOICE] Moved!")
        return vc

    async with ctx.typing():
        print(f"[YTDLP] Extracting: {query.strip()}")
        voice_task = asyncio.create_task(_ensure_voice())
        extract_task = asyncio.create_task(extract_track(query.strip()))

        try:
            voice_client = await voice_task
        except Exception as exc:
            extract_task.cancel()
            print(f"[VOICE error] {type(exc).__name__}: {exc}", file=sys.stderr)
            await ctx.send(f"Не удалось подключиться к голосовому каналу: `{exc}`")
            return

        try:
            track = await extract_task
            track.requester = ctx.author.display_name
            print(f"[YTDLP] Extracted: {track.title}")
        except Exception as exc:
            print(f"[Extract error] {exc}", file=sys.stderr)
            await ctx.send(f"Ошибка при загрузке трека: `{exc}`")
            return

    queue = get_queue(ctx.guild.id)

    if voice_client.is_playing() or voice_client.is_paused():
        queue.append(track)
        duration_str = format_duration(track.duration, track.is_live)
        await ctx.send(
            f"Добавлено в очередь (#{len(queue)}): **{track.title}** `[{duration_str}]`"
        )
        return

    current_tracks[ctx.guild.id] = track

    def after_playback(error: Optional[Exception]) -> None:
        if error:
            print(f"[Player error] {error}", file=sys.stderr)
        else:
            print(f"[Finished] {track.title}")
        future = asyncio.run_coroutine_threadsafe(play_next(ctx), bot.loop)
        try:
            future.result()
        except Exception as exc:
            print(f"[Queue callback error] {exc}", file=sys.stderr)

    conn = getattr(voice_client, "_connection", None)
    dave_ver = getattr(conn, "dave_protocol_version", None)
    dave_sess = getattr(conn, "dave_session", None)
    can_enc = getattr(conn, "can_encrypt", None)
    print(
        f"[PLAY] {track.title} ({track.format_info}) | "
        f"dave_ver={dave_ver} dave_ready={getattr(dave_sess, 'ready', None)} "
        f"dave_status={getattr(dave_sess, 'status', None)} dave_epoch={getattr(dave_sess, 'epoch', None)} "
        f"can_encrypt={can_enc}"
    )
    source = create_audio_source(track)
    voice_client.play(source, after=after_playback)

    async def _log_dave_later():
        await asyncio.sleep(2.0)
        if voice_client.is_connected():
            ds = getattr(conn, "dave_session", None)
            print(
                f"[DAVE +2s] dave_ver={getattr(conn, 'dave_protocol_version', None)} "
                f"dave_ready={getattr(ds, 'ready', None)} "
                f"dave_status={getattr(ds, 'status', None)} "
                f"dave_epoch={getattr(ds, 'epoch', None)} "
                f"can_encrypt={getattr(conn, 'can_encrypt', None)}"
            )

    asyncio.create_task(_log_dave_later())

    duration_str = format_duration(track.duration, track.is_live)
    await ctx.send(f"Сейчас играет: **{track.title}** `[{duration_str}]`")


@bot.command(name="skip", aliases=["s"])
async def skip(ctx: commands.Context) -> None:
    voice_client = ctx.voice_client
    if not voice_client or (not voice_client.is_playing() and not voice_client.is_paused()):
        await ctx.send("Сейчас ничего не воспроизводится.")
        return

    voice_client.stop()
    await ctx.send("Трек пропущен.")


@bot.command(name="stop", aliases=["leave", "dc"])
async def stop(ctx: commands.Context) -> None:
    guild_id = ctx.guild.id
    get_queue(guild_id).clear()
    current_tracks[guild_id] = None

    voice_client = ctx.voice_client
    if voice_client and voice_client.is_connected():
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()
        await voice_client.disconnect()
        await ctx.send("Воспроизведение остановлено, очередь очищена, бот вышел из канала.")
    else:
        await ctx.send("Очередь очищена.")


@bot.command(name="queue", aliases=["q"])
async def queue_cmd(ctx: commands.Context) -> None:
    guild_id = ctx.guild.id
    current = current_tracks.get(guild_id)
    queue = get_queue(guild_id)

    if not current and not queue:
        await ctx.send("Очередь пуста.")
        return

    lines = []
    if current:
        dur = format_duration(current.duration, current.is_live)
        lines.append(f"**Сейчас играет:** {current.title} `[{dur}]`")

    if queue:
        lines.append("\n**Далее в очереди:**")
        for idx, track in enumerate(list(queue)[:15], start=1):
            dur = format_duration(track.duration, track.is_live)
            lines.append(f"{idx}. {track.title} `[{dur}]`")
        if len(queue) > 15:
            lines.append(f"...и ещё {len(queue) - 15} трек(ов).")

    await ctx.send("\n".join(lines))


async def main() -> None:
    if not DISCORD_TOKEN:
        raise SystemExit(
            "Ошибка: переменная DISCORD_TOKEN не задана в файле .env. "
            "Откройте .env и вставьте токен вашего бота."
        )

    await start_health_server_if_needed()

    if ENABLE_WARP and WGCF_BIN and WIREPROXY_BIN and not YTDLP_PROXY:
        asyncio.get_running_loop().run_in_executor(None, start_warp_process)

    delay = 60
    while True:
        try:
            async with bot:
                await bot.start(DISCORD_TOKEN)
            break
        except discord.HTTPException as exc:
            if exc.status == 429:
                print(
                    f"[Discord 429 Rate Limit] Повторная попытка входа через {delay} сек...",
                    file=sys.stderr,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)
            else:
                raise


if __name__ == "__main__":
    asyncio.run(main())
