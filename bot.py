import asyncio
import json
import logging
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Optional, Tuple

import discord
from discord import app_commands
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
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "extract_flat": False,
    "socket_timeout": 6,
    "retries": 1,
    "extractor_retries": 1,
    "fragment_retries": 1,
    "ignoreconfig": True,
    "source_address": None,
}
if YTDL_OPTIONS.get("source_address") is None:
    YTDL_OPTIONS.pop("source_address", None)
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
_ytdl_instance_cache: Dict[Tuple[Optional[str], Optional[Tuple[str, ...]], bool], yt_dlp.YoutubeDL] = {}
TRACK_CACHE_TTL = 900.0
_YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?.*v=|shorts/|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)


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
    fallback_note: str = ""


_track_cache: Dict[str, Track] = {}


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


def _get_ytdl_instance(
    proxy_url: Optional[str],
    clients: Optional[Tuple[str, ...]],
    flat: bool = False,
) -> yt_dlp.YoutubeDL:
    key = (proxy_url, clients, flat)
    if key in _ytdl_instance_cache:
        return _ytdl_instance_cache[key]

    if clients is None and not proxy_url and not flat:
        _ytdl_instance_cache[key] = ytdl
        return ytdl

    opts = dict(YTDL_OPTIONS)
    if proxy_url:
        opts["proxy"] = proxy_url
    if flat:
        opts["extract_flat"] = True
    if clients is not None:
        # Быстрые cookieless-клиенты (например android_vr) работают без JS challenge (~1.1с)
        opts.pop("cookiefile", None)
        opts["extractor_args"] = {"youtube": {"player_client": list(clients)}}
    inst = yt_dlp.YoutubeDL(opts)
    _ytdl_instance_cache[key] = inst
    return inst


def _extract_youtube_id(url: str) -> Optional[str]:
    match = _YT_ID_RE.search(url)
    return match.group(1) if match else None


def _fetch_youtube_oembed_title(video_id: str) -> Optional[str]:
    oembed_url = (
        "https://www.youtube.com/oembed?url="
        + urllib.parse.quote(f"https://www.youtube.com/watch?v={video_id}", safe="")
        + "&format=json"
    )
    req = urllib.request.Request(oembed_url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            title = (data.get("title") or "").strip()
            return title or None
    except Exception as exc:
        print(f"[oEmbed error for {video_id}] {exc}", file=sys.stderr)
        return None


def _extract_with_proxy(query: str, proxy_url: Optional[str]) -> tuple[Optional[dict], Optional[Exception]]:
    last_err: Optional[Exception] = None
    # android_vr идёт первым: не требует cookies/JS challenge и отвечает за ~1.1-1.5с
    client_fallbacks: Tuple[Optional[Tuple[str, ...]], ...] = (
        ("android_vr",),
        None,
        ("tv_simply", "mweb", "web"),
    )

    # Для текстового поиска сначала делаем быстрый flat-поиск, чтобы получить ID видео без лишней загрузки JS
    target_query = query
    is_url = query.startswith(("http://", "https://"))
    if not is_url and not query.startswith(("ytsearch", "scsearch")):
        try:
            flat_ydl = _get_ytdl_instance(proxy_url, ("android_vr",), flat=True)
            s_info = flat_ydl.extract_info(f"ytsearch1:{query}", download=False)
            entries = [e for e in (s_info or {}).get("entries") or [] if e]
            if entries:
                vid = entries[0].get("id") or ""
                cand_url = entries[0].get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
                if cand_url:
                    target_query = cand_url
        except Exception as exc:
            print(f"[Fast search skipped proxy={proxy_url or 'direct'}] {exc}", file=sys.stderr)

    for clients in client_fallbacks:
        try:
            t0 = time.monotonic()
            inst = _get_ytdl_instance(proxy_url, clients, flat=False)
            info = inst.extract_info(target_query, download=False)
            if info:
                print(f"[YTDLP] OK proxy={proxy_url or 'direct'} client={clients} in {time.monotonic() - t0:.2f}s")
                return info, None
        except Exception as exc:
            last_err = _pick_better_error(last_err, exc)
            print(f"[YTDLP proxy={proxy_url or 'direct'} fallback {clients}] failed: {exc}", file=sys.stderr)
            if _is_permanent_video_error(exc):
                break
    return None, last_err


_preferred_proxy_state: dict = {"set": False, "proxy": None}
_yt_block_state: dict = {"until": 0.0}
YT_BLOCK_COOLDOWN = 600.0  # 10 минут без повторных зависаний на заблокированном YouTube IP


def _is_youtube_block_error(exc: Optional[Exception]) -> bool:
    if not exc:
        return False
    msg = str(exc).lower()
    markers = (
        "failed to extract any player response",
        "no player url available",
        "sign in to confirm",
        "bot",
        "http error 429",
        "too many requests",
    )
    return any(m in msg for m in markers)


def _search_soundcloud(title: str) -> tuple[Optional[dict], str]:
    clean = (title or "").strip()
    if not clean:
        return None, ""
    try:
        t0 = time.monotonic()
        sc_ydl = _get_ytdl_instance(None, None, flat=False)
        sc_info = sc_ydl.extract_info(f"scsearch1:{clean}", download=False)
        if sc_info and sc_info.get("entries"):
            print(f"[SoundCloud] OK in {time.monotonic() - t0:.2f}s for {clean!r}")
            return sc_info, "найдено на SoundCloud"
    except Exception as exc:
        print(f"[Fallback scsearch error] {exc}", file=sys.stderr)
    return None, ""


def _try_fallback_by_title(
    failed_video_id: str,
    proxy_url: Optional[str],
    skip_youtube: bool = False,
) -> tuple[Optional[dict], str]:
    title = _fetch_youtube_oembed_title(failed_video_id)
    if not title:
        return None, ""
    print(f"[Fallback] Video {failed_video_id} failed; searching alternatives for: {title}")

    if not skip_youtube:
        # 1) Ищем перезалив на YouTube через flat-поиск (быстро)
        try:
            flat_ydl = _get_ytdl_instance(proxy_url, ("android_vr",), flat=True)
            search_info = flat_ydl.extract_info(f"ytsearch4:{title}", download=False)
            for entry in (search_info or {}).get("entries") or []:
                if not entry:
                    continue
                cand_id = entry.get("id") or ""
                if cand_id and cand_id == failed_video_id:
                    continue
                cand_url = entry.get("url") or (f"https://www.youtube.com/watch?v={cand_id}" if cand_id else "")
                if not cand_url:
                    continue
                cand_info, cand_err = _extract_with_proxy(cand_url, proxy_url)
                if cand_info:
                    return cand_info, "найдена альтернативная загрузка на YouTube"
                if _is_youtube_block_error(cand_err):
                    break
        except Exception as exc:
            print(f"[Fallback ytsearch error] {exc}", file=sys.stderr)

    # 2) Мгновенный фолбэк на SoundCloud (не зависит от YouTube блокировок и bot-check)
    return _search_soundcloud(title)


def _extract_sync(query: str) -> Track:
    cache_key = query.strip()
    cached = _track_cache.get(cache_key)
    if cached and (time.monotonic() - cached.extracted_at) < TRACK_CACHE_TTL and cached.stream_url:
        return Track(
            title=cached.title,
            webpage_url=cached.webpage_url,
            stream_url=cached.stream_url,
            duration=cached.duration,
            is_live=cached.is_live,
            http_headers=dict(cached.http_headers),
            format_info=cached.format_info,
            http_proxy=cached.http_proxy,
            extracted_at=cached.extracted_at,
            fallback_note=cached.fallback_note,
        )

    info: Optional[dict] = None
    last_err: Optional[Exception] = None
    used_proxy: Optional[str] = None
    fallback_note = ""

    yt_in_cooldown = (not YTDLP_PROXY) and (time.monotonic() < _yt_block_state["until"])
    is_url = query.startswith(("http://", "https://"))
    yt_id = _extract_youtube_id(query)

    if yt_in_cooldown and (yt_id or not is_url):
        if yt_id:
            alt_info, alt_note = _try_fallback_by_title(yt_id, None, skip_youtube=True)
        else:
            alt_info, alt_note = _search_soundcloud(query)
        if alt_info:
            info = alt_info
            fallback_note = alt_note
            used_proxy = None

    if not info:
        if YTDLP_PROXY:
            info, last_err = _extract_with_proxy(query, YTDLP_PROXY)
            used_proxy = YTDLP_PROXY
        elif ENABLE_WARP and WGCF_BIN and WIREPROXY_BIN:
            warp_socks = f"socks5://127.0.0.1:{WARP_SOCKS_PORT}"
            routes: list[Optional[str]] = []
            if is_warp_ready():
                if _preferred_proxy_state["set"] and _preferred_proxy_state["proxy"] is None:
                    routes = [None, warp_socks]
                else:
                    routes = [warp_socks, None]
            else:
                routes = [None]

            for route in routes:
                info, last_err_try = _extract_with_proxy(query, route)
                if info:
                    used_proxy = route
                    _preferred_proxy_state["set"] = True
                    _preferred_proxy_state["proxy"] = route
                    break
                if last_err_try:
                    last_err = _pick_better_error(last_err, last_err_try)
                if last_err_try and _is_permanent_video_error(last_err_try):
                    used_proxy = route
                    break
        else:
            info, last_err = _extract_with_proxy(query, None)

    if not info:
        yt_blocked = _is_youtube_block_error(last_err)
        if yt_blocked and not YTDLP_PROXY:
            _yt_block_state["until"] = time.monotonic() + YT_BLOCK_COOLDOWN
            print(f"[YouTube IP blocked] Switching to SoundCloud fallback for {int(YT_BLOCK_COOLDOWN)}s", file=sys.stderr)

        if yt_id:
            fallback_proxy = used_proxy or (_preferred_proxy_state["proxy"] if _preferred_proxy_state["set"] else None)
            alt_info, alt_note = _try_fallback_by_title(yt_id, fallback_proxy, skip_youtube=yt_blocked)
            if alt_info:
                info = alt_info
                fallback_note = alt_note
                if "soundcloud" in alt_note.lower():
                    used_proxy = None
        elif not is_url and yt_blocked:
            alt_info, alt_note = _search_soundcloud(query)
            if alt_info:
                info = alt_info
                fallback_note = alt_note
                used_proxy = None

    if not info:
        raise ValueError(last_err or "Не удалось получить информацию по запросу.")

    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise ValueError("По вашему запросу ничего не найдено.")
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

    track = Track(
        title=info.get("title") or "Без названия",
        webpage_url=info.get("webpage_url") or query,
        stream_url=stream_url,
        duration=info.get("duration"),
        is_live=bool(info.get("is_live")),
        http_headers=dict(info.get("http_headers") or {}),
        format_info=fmt_info,
        http_proxy=ffmpeg_proxy,
        fallback_note=fallback_note,
    )
    _track_cache[cache_key] = track
    return track


async def extract_track(query: str) -> Track:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _extract_sync, query)


intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents)

queues: Dict[int, Deque[Track]] = {}
current_tracks: Dict[int, Optional[Track]] = {}
idle_disconnect_tasks: Dict[int, asyncio.Task] = {}
loop_modes: Dict[int, str] = {}  # "off" | "track" | "queue"
guild_volumes: Dict[int, float] = {}  # 0.0 .. 1.0
text_channels: Dict[int, discord.abc.Messageable] = {}


def get_queue(guild_id: int) -> Deque[Track]:
    if guild_id not in queues:
        queues[guild_id] = deque()
    return queues[guild_id]


def get_loop_mode(guild_id: int) -> str:
    return loop_modes.get(guild_id, "off")


def get_volume(guild_id: int) -> float:
    return guild_volumes.get(guild_id, 1.0)


def loop_mode_label(mode: str) -> str:
    return {"off": "Выкл", "track": "Трек", "queue": "Очередь"}.get(mode, "Выкл")


def build_now_playing_embed(track: Track, guild_id: int, paused: bool = False) -> discord.Embed:
    dur = format_duration(track.duration, track.is_live)
    embed = discord.Embed(
        title="⏸ На паузе" if paused else "▶ Сейчас играет",
        description=f"**[{track.title}]({track.webpage_url})**",
        color=0xFF0000,
    )
    embed.add_field(name="Длительность", value=f"`{dur}`", inline=True)
    embed.add_field(name="Запросил", value=track.requester or "Неизвестно", inline=True)
    embed.add_field(name="В очереди", value=f"`{len(get_queue(guild_id))}`", inline=True)
    if track.fallback_note:
        embed.add_field(name="Источник", value=track.fallback_note, inline=False)
    yt_id = _extract_youtube_id(track.webpage_url)
    if yt_id:
        embed.set_thumbnail(url=f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg")
    vol_pct = int(round(get_volume(guild_id) * 100))
    embed.set_footer(text=f"Повтор: {loop_mode_label(get_loop_mode(guild_id))} • Громкость: {vol_pct}%")
    return embed


class PlayerControlView(discord.ui.View):
    def __init__(self, guild_id: int, paused: bool = False) -> None:
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self._sync_buttons(paused)

    def _sync_buttons(self, paused: bool = False) -> None:
        self.pause_resume.label = "Продолжить" if paused else "Пауза"
        self.pause_resume.emoji = "▶" if paused else "⏸"
        mode = get_loop_mode(self.guild_id)
        self.loop_btn.label = f"Повтор: {loop_mode_label(mode)}"
        self.loop_btn.style = discord.ButtonStyle.danger if mode != "off" else discord.ButtonStyle.secondary

    def _check_voice(self, interaction: discord.Interaction) -> Optional[discord.VoiceClient]:
        vc = interaction.guild.voice_client if interaction.guild else None
        if not vc or not vc.is_connected():
            return None
        return vc

    @discord.ui.button(label="Пауза", emoji="⏸", style=discord.ButtonStyle.primary, row=0)
    async def pause_resume(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        vc = self._check_voice(interaction)
        if not vc:
            await interaction.response.send_message("Бот не подключён к голосовому каналу.", ephemeral=True)
            return
        if vc.is_paused():
            vc.resume()
            paused = False
        elif vc.is_playing():
            vc.pause()
            paused = True
        else:
            await interaction.response.send_message("Сейчас ничего не воспроизводится.", ephemeral=True)
            return
        self._sync_buttons(paused=paused)
        track = current_tracks.get(self.guild_id)
        if track:
            await interaction.response.edit_message(
                embed=build_now_playing_embed(track, self.guild_id, paused=paused),
                view=self,
            )
        else:
            await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Скип", emoji="⏭", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        vc = self._check_voice(interaction)
        if not vc or (not vc.is_playing() and not vc.is_paused()):
            await interaction.response.send_message("Сейчас ничего не воспроизводится.", ephemeral=True)
            return
        if get_loop_mode(self.guild_id) == "track":
            loop_modes[self.guild_id] = "off"
        vc.stop()
        await interaction.response.send_message("⏭ Трек пропущен.", ephemeral=True)

    @discord.ui.button(label="Повтор: Выкл", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def loop_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        order = ("off", "track", "queue")
        curr = get_loop_mode(self.guild_id)
        nxt = order[(order.index(curr) + 1) % len(order)]
        loop_modes[self.guild_id] = nxt
        vc = self._check_voice(interaction)
        paused = bool(vc and vc.is_paused())
        self._sync_buttons(paused=paused)
        track = current_tracks.get(self.guild_id)
        if track:
            await interaction.response.edit_message(
                embed=build_now_playing_embed(track, self.guild_id, paused=paused),
                view=self,
            )
        else:
            await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Перемешать", emoji="🔀", style=discord.ButtonStyle.secondary, row=0)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        q = get_queue(self.guild_id)
        if len(q) < 2:
            await interaction.response.send_message("В очереди недостаточно треков для перемешивания.", ephemeral=True)
            return
        items = list(q)
        random.shuffle(items)
        q.clear()
        q.extend(items)
        await interaction.response.send_message(f"🔀 Очередь перемешана ({len(q)} трек(ов)).", ephemeral=True)

    @discord.ui.button(label="Стоп", emoji="⏹", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        get_queue(self.guild_id).clear()
        current_tracks[self.guild_id] = None
        loop_modes[self.guild_id] = "off"
        vc = self._check_voice(interaction)
        if vc:
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            await vc.disconnect()
        await interaction.response.send_message("⏹ Воспроизведение остановлено, очередь очищена.", ephemeral=True)


def find_ffmpeg_executable() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    return "ffmpeg"


def create_audio_source(track: Track, volume: float = 1.0) -> discord.AudioSource:
    ffmpeg_opts = build_ffmpeg_options(track.http_headers, track.http_proxy)
    raw_source = discord.FFmpegPCMAudio(
        track.stream_url,
        executable=find_ffmpeg_executable(),
        stderr=sys.stderr,
        **ffmpeg_opts,
    )
    return discord.PCMVolumeTransformer(raw_source, volume=volume)


def _start_track_playback(guild: discord.Guild, voice_client: discord.VoiceClient, track: Track) -> None:
    guild_id = guild.id
    current_tracks[guild_id] = track

    def after_playback(error: Optional[Exception]) -> None:
        if error:
            print(f"[Player error] {error}", file=sys.stderr)
        else:
            print(f"[Finished] {track.title}")
        future = asyncio.run_coroutine_threadsafe(play_next_guild(guild), bot.loop)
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
    source = create_audio_source(track, volume=get_volume(guild_id))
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


async def play_next_guild(guild: discord.Guild) -> None:
    guild_id = guild.id
    voice_client = guild.voice_client
    channel = text_channels.get(guild_id)

    if not voice_client or not voice_client.is_connected():
        current_tracks[guild_id] = None
        return

    queue = get_queue(guild_id)
    prev_track = current_tracks.get(guild_id)
    mode = get_loop_mode(guild_id)

    track: Optional[Track] = None
    if mode == "track" and prev_track is not None:
        track = prev_track
    elif mode == "queue" and prev_track is not None:
        queue.append(prev_track)
        if queue:
            track = queue.popleft()
    elif queue:
        track = queue.popleft()

    if track is None:
        current_tracks[guild_id] = None
        return

    if not track.stream_url or (time.monotonic() - track.extracted_at > 3600 * 3):
        try:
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
            if channel:
                await channel.send(f"Не удалось воспроизвести **{track.title}**: `{exc}`")
            current_tracks[guild_id] = None
            await play_next_guild(guild)
            return

    _start_track_playback(guild, voice_client, track)
    if channel:
        await channel.send(
            embed=build_now_playing_embed(track, guild_id),
            view=PlayerControlView(guild_id),
        )


async def play_next(ctx: commands.Context) -> None:
    text_channels[ctx.guild.id] = ctx.channel
    await play_next_guild(ctx.guild)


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
    try:
        synced = await bot.tree.sync()
        print(f"Slash-команды синхронизированы: {len(synced)}")
    except Exception as exc:
        print(f"[Slash sync error] {exc}", file=sys.stderr)
    print("Готов к работе! Команды: /play, /pause, /resume, /skip, /stop, /queue, /nowplaying, /loop, /shuffle, /volume, /clear, /remove")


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
        note = f" ({track.fallback_note})" if track.fallback_note else ""
        await ctx.send(
            f"Добавлено в очередь (#{len(queue)}): **{track.title}** `[{duration_str}]`{note}"
        )
        return

    current_tracks[ctx.guild.id] = track
    text_channels[ctx.guild.id] = ctx.channel
    _start_track_playback(ctx.guild, voice_client, track)
    await ctx.send(
        embed=build_now_playing_embed(track, ctx.guild.id),
        view=PlayerControlView(ctx.guild.id),
    )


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


def build_queue_embed(guild_id: int) -> discord.Embed:
    current = current_tracks.get(guild_id)
    queue = get_queue(guild_id)
    embed = discord.Embed(title="🎵 Очередь воспроизведения", color=0xFF0000)
    if current:
        dur = format_duration(current.duration, current.is_live)
        embed.add_field(
            name="Сейчас играет",
            value=f"**[{current.title}]({current.webpage_url})** `[{dur}]`",
            inline=False,
        )
    if queue:
        lines = []
        total_sec = 0
        for idx, track in enumerate(list(queue)[:15], start=1):
            dur = format_duration(track.duration, track.is_live)
            if track.duration and not track.is_live:
                total_sec += int(track.duration)
            lines.append(f"`{idx}.` [{track.title}]({track.webpage_url}) `[{dur}]`")
        if len(queue) > 15:
            lines.append(f"...и ещё {len(queue) - 15} трек(ов).")
        embed.add_field(name="Далее в очереди", value="\n".join(lines), inline=False)
        embed.set_footer(
            text=f"Треков в очереди: {len(queue)} • Повтор: {loop_mode_label(get_loop_mode(guild_id))}"
            + (f" • Общее время: {format_duration(total_sec)}" if total_sec else "")
        )
    elif not current:
        embed.description = "Очередь пуста. Используйте `/play` чтобы добавить трек!"
    return embed


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
) -> None:
    print(f"[Slash command error] {interaction.command}: {error}", file=sys.stderr)
    msg = f"Ошибка команды: `{error}`"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception as exc:
        print(f"[Slash error send failed] {exc}", file=sys.stderr)


@bot.tree.command(name="play", description="Включить трек или добавить в очередь по ссылке или названию")
@app_commands.describe(query="Ссылка на YouTube/SoundCloud или название трека")
async def slash_play(interaction: discord.Interaction, query: str) -> None:
    print(f"[CMD /play] user={interaction.user} query={query!r}")
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if not member or not member.voice or not member.voice.channel:
        await interaction.response.send_message("Сначала зайдите в голосовой канал!", ephemeral=True)
        return

    await interaction.response.defer(thinking=True)
    user_channel = member.voice.channel
    guild = interaction.guild
    voice_client = guild.voice_client
    text_channels[guild.id] = interaction.channel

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

    voice_task = asyncio.create_task(_ensure_voice())
    extract_task = asyncio.create_task(extract_track(query.strip()))

    try:
        voice_client = await asyncio.wait_for(voice_task, timeout=20.0)
    except Exception as exc:
        extract_task.cancel()
        print(f"[VOICE error] {type(exc).__name__}: {exc}", file=sys.stderr)
        await interaction.followup.send(f"Не удалось подключиться к голосовому каналу: `{exc}`")
        return

    try:
        track = await asyncio.wait_for(extract_task, timeout=18.0)
        track.requester = interaction.user.display_name
        print(f"[YTDLP] Extracted: {track.title}")
    except asyncio.TimeoutError:
        print(f"[Extract timeout] query={query!r}", file=sys.stderr)
        await interaction.followup.send(
            "Таймаут загрузки трека (18 с). YouTube/прокси не ответил — попробуйте ещё раз или отправьте название трека."
        )
        return
    except Exception as exc:
        print(f"[Extract error] {exc}", file=sys.stderr)
        await interaction.followup.send(f"Ошибка при загрузке трека: `{exc}`")
        return

    try:
        queue = get_queue(guild.id)
        if voice_client.is_playing() or voice_client.is_paused():
            queue.append(track)
            duration_str = format_duration(track.duration, track.is_live)
            embed = discord.Embed(
                title="➕ Добавлено в очередь",
                description=f"**[{track.title}]({track.webpage_url})**",
                color=0xFF0000,
            )
            embed.add_field(name="Позиция", value=f"`#{len(queue)}`", inline=True)
            embed.add_field(name="Длительность", value=f"`{duration_str}`", inline=True)
            embed.add_field(name="Запросил", value=track.requester, inline=True)
            if track.fallback_note:
                embed.add_field(name="Источник", value=track.fallback_note, inline=False)
            yt_id = _extract_youtube_id(track.webpage_url)
            if yt_id:
                embed.set_thumbnail(url=f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg")
            await interaction.followup.send(embed=embed)
            return

        _start_track_playback(guild, voice_client, track)
        await interaction.followup.send(
            embed=build_now_playing_embed(track, guild.id),
            view=PlayerControlView(guild.id),
        )
    except Exception as exc:
        print(f"[PLAY error] {type(exc).__name__}: {exc}", file=sys.stderr)
        await interaction.followup.send(f"Не удалось начать воспроизведение: `{exc}`")


@bot.tree.command(name="pause", description="Поставить воспроизведение на паузу")
async def slash_pause(interaction: discord.Interaction) -> None:
    vc = interaction.guild.voice_client if interaction.guild else None
    if not vc or not vc.is_playing():
        await interaction.response.send_message("Сейчас ничего не воспроизводится.", ephemeral=True)
        return
    vc.pause()
    await interaction.response.send_message("⏸ Воспроизведение поставлено на паузу.")


@bot.tree.command(name="resume", description="Продолжить воспроизведение")
async def slash_resume(interaction: discord.Interaction) -> None:
    vc = interaction.guild.voice_client if interaction.guild else None
    if not vc or not vc.is_paused():
        await interaction.response.send_message("Воспроизведение не на паузе.", ephemeral=True)
        return
    vc.resume()
    await interaction.response.send_message("▶ Воспроизведение продолжено.")


@bot.tree.command(name="skip", description="Пропустить текущий трек")
async def slash_skip(interaction: discord.Interaction) -> None:
    vc = interaction.guild.voice_client if interaction.guild else None
    if not vc or (not vc.is_playing() and not vc.is_paused()):
        await interaction.response.send_message("Сейчас ничего не воспроизводится.", ephemeral=True)
        return
    if interaction.guild and get_loop_mode(interaction.guild.id) == "track":
        loop_modes[interaction.guild.id] = "off"
    vc.stop()
    await interaction.response.send_message("⏭ Трек пропущен.")


@bot.tree.command(name="stop", description="Остановить музыку, очистить очередь и выйти из канала")
async def slash_stop(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    guild_id = interaction.guild.id
    get_queue(guild_id).clear()
    current_tracks[guild_id] = None
    loop_modes[guild_id] = "off"
    vc = interaction.guild.voice_client
    if vc and vc.is_connected():
        if vc.is_playing() or vc.is_paused():
            vc.stop()
        await vc.disconnect()
        await interaction.response.send_message("⏹ Воспроизведение остановлено, очередь очищена, бот вышел из канала.")
    else:
        await interaction.response.send_message("Очередь очищена.")


@bot.tree.command(name="queue", description="Показать текущую очередь треков")
async def slash_queue(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    await interaction.response.send_message(embed=build_queue_embed(interaction.guild.id))


@bot.tree.command(name="nowplaying", description="Показать текущий трек и панель управления")
async def slash_nowplaying(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    track = current_tracks.get(interaction.guild.id)
    if not track:
        await interaction.response.send_message("Сейчас ничего не воспроизводится.", ephemeral=True)
        return
    vc = interaction.guild.voice_client
    paused = bool(vc and vc.is_paused())
    await interaction.response.send_message(
        embed=build_now_playing_embed(track, interaction.guild.id, paused=paused),
        view=PlayerControlView(interaction.guild.id, paused=paused),
    )


@bot.tree.command(name="shuffle", description="Перемешать очередь треков")
async def slash_shuffle(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    q = get_queue(interaction.guild.id)
    if len(q) < 2:
        await interaction.response.send_message("В очереди недостаточно треков для перемешивания.", ephemeral=True)
        return
    items = list(q)
    random.shuffle(items)
    q.clear()
    q.extend(items)
    await interaction.response.send_message(f"🔀 Очередь перемешана ({len(q)} трек(ов)).")


@bot.tree.command(name="loop", description="Установить режим повтора")
@app_commands.describe(mode="Режим повтора: off, track или queue")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Выкл", value="off"),
        app_commands.Choice(name="Текущий трек", value="track"),
        app_commands.Choice(name="Вся очередь", value="queue"),
    ]
)
async def slash_loop(interaction: discord.Interaction, mode: app_commands.Choice[str]) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    loop_modes[interaction.guild.id] = mode.value
    await interaction.response.send_message(f"🔁 Режим повтора: **{loop_mode_label(mode.value)}**")


@bot.tree.command(name="volume", description="Изменить громкость бота (0–100%)")
@app_commands.describe(level="Громкость от 0 до 100")
async def slash_volume(
    interaction: discord.Interaction,
    level: app_commands.Range[int, 0, 100],
) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    vol = level / 100.0
    guild_volumes[interaction.guild.id] = vol
    vc = interaction.guild.voice_client
    if vc and vc.source and isinstance(vc.source, discord.PCMVolumeTransformer):
        vc.source.volume = vol
    await interaction.response.send_message(f"🔊 Громкость установлена на **{level}%**")


@bot.tree.command(name="clear", description="Очистить очередь (не останавливая текущий трек)")
async def slash_clear(interaction: discord.Interaction) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    q = get_queue(interaction.guild.id)
    count = len(q)
    q.clear()
    await interaction.response.send_message(f"🗑 Очередь очищена (удалено треков: {count}).")


@bot.tree.command(name="remove", description="Удалить трек из очереди по номеру")
@app_commands.describe(position="Номер трека в очереди (начиная с 1)")
async def slash_remove(
    interaction: discord.Interaction,
    position: app_commands.Range[int, 1, 100],
) -> None:
    if not interaction.guild:
        await interaction.response.send_message("Эта команда работает только на сервере.", ephemeral=True)
        return
    q = get_queue(interaction.guild.id)
    if position > len(q):
        await interaction.response.send_message(f"В очереди только {len(q)} трек(ов).", ephemeral=True)
        return
    items = list(q)
    removed = items.pop(position - 1)
    q.clear()
    q.extend(items)
    await interaction.response.send_message(f"🗑 Удалён трек **#{position}**: {removed.title}")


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
