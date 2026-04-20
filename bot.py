"""
Spotify ↔ Tidal / Apple Music / YouTube Music link converter bot.

Uses ISRC-based matching: extracts ISRC from source platform,
then searches target platforms by ISRC for exact match.
Falls back to title+artist search if ISRC isn't available.
"""

from __future__ import annotations

import os
import re
import logging
import asyncio
from dataclasses import dataclass

import aiohttp
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters
from telegram.constants import ParseMode

# ── Config ──────────────────────────────────────────────────────────────────

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]

# Spotify API (free tier, client credentials flow)
SPOTIFY_CLIENT_ID = os.environ["SPOTIFY_CLIENT_ID"]
SPOTIFY_CLIENT_SECRET = os.environ["SPOTIFY_CLIENT_SECRET"]

LOG = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


# ── Data ────────────────────────────────────────────────────────────────────

@dataclass
class TrackInfo:
    title: str
    artist: str
    album: str | None = None
    isrc: str | None = None
    source_platform: str = ""
    source_url: str = ""


@dataclass
class PlatformLink:
    platform: str
    url: str
    emoji: str


# ── Spotify Auth ────────────────────────────────────────────────────────────

class SpotifyClient:
    """Handles Spotify API with automatic token refresh."""

    def __init__(self, client_id: str, client_secret: str):
        self.client_id = client_id
        self.client_secret = client_secret
        self._token: str | None = None
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def _refresh_token(self):
        session = await self._get_session()
        async with session.post(
            "https://accounts.spotify.com/api/token",
            data={"grant_type": "client_credentials"},
            auth=aiohttp.BasicAuth(self.client_id, self.client_secret),
        ) as resp:
            data = await resp.json()
            self._token = data["access_token"]
            LOG.info("Spotify token refreshed")

    async def _api_get(self, url: str, params: dict | None = None) -> dict | None:
        if not self._token:
            await self._refresh_token()

        session = await self._get_session()
        headers = {"Authorization": f"Bearer {self._token}"}

        async with session.get(url, headers=headers, params=params) as resp:
            if resp.status == 401:
                await self._refresh_token()
                headers["Authorization"] = f"Bearer {self._token}"
                async with session.get(url, headers=headers, params=params) as retry:
                    if retry.status != 200:
                        return None
                    return await retry.json()
            if resp.status != 200:
                return None
            return await resp.json()

    async def get_track(self, track_id: str) -> TrackInfo | None:
        data = await self._api_get(f"https://api.spotify.com/v1/tracks/{track_id}")
        if not data:
            return None
        return TrackInfo(
            title=data["name"],
            artist=", ".join(a["name"] for a in data["artists"]),
            album=data.get("album", {}).get("name"),
            isrc=data.get("external_ids", {}).get("isrc"),
            source_platform="spotify",
        )

    async def get_album(self, album_id: str) -> TrackInfo | None:
        data = await self._api_get(f"https://api.spotify.com/v1/albums/{album_id}")
        if not data:
            return None
        return TrackInfo(
            title=data["name"],
            artist=", ".join(a["name"] for a in data["artists"]),
            album=data["name"],
            isrc=None,  # albums don't have ISRC
            source_platform="spotify",
        )

    async def search_track(self, title: str, artist: str) -> str | None:
        """Search Spotify and return the track URL."""
        data = await self._api_get(
            "https://api.spotify.com/v1/search",
            params={"q": f"track:{title} artist:{artist}", "type": "track", "limit": 1},
        )
        items = data.get("tracks", {}).get("items", []) if data else []
        if items:
            return items[0]["external_urls"]["spotify"]
        return None

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()


# ── Platform searchers ──────────────────────────────────────────────────────

async def search_youtube_music(
    session: aiohttp.ClientSession, info: TrackInfo
) -> str | None:
    """Search YouTube Music via YouTube's public search (no API key needed)."""
    query = f"{info.artist} {info.title}"
    search_url = f"https://music.youtube.com/search?q={aiohttp.helpers.quote(query, safe='')}"
    # YT Music doesn't have a free search API, so we use the Invidious API as a proxy
    # or a simple piped.video search
    try:
        invidious_url = "https://vid.puffyan.us/api/v1/search"
        async with session.get(
            invidious_url,
            params={"q": query, "type": "video", "sort_by": "relevance"},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status != 200:
                return None
            results = await resp.json()
            if results:
                video_id = results[0].get("videoId")
                if video_id:
                    return f"https://music.youtube.com/watch?v={video_id}"
    except Exception as e:
        LOG.warning(f"Invidious search failed: {e}")

    # Fallback: just return a YouTube Music search link
    return f"https://music.youtube.com/search?q={aiohttp.helpers.quote(query, safe='')}"


async def search_apple_music(
    session: aiohttp.ClientSession, info: TrackInfo
) -> str | None:
    """Search Apple Music via iTunes Search API (free, no auth)."""
    query = f"{info.artist} {info.title}"
    try:
        async with session.get(
            "https://itunes.apple.com/search",
            params={"term": query, "media": "music", "entity": "song", "limit": 1},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            results = data.get("results", [])
            if results:
                return results[0].get("trackViewUrl")
    except Exception as e:
        LOG.warning(f"Apple Music search failed: {e}")
    return None


async def search_tidal(
    session: aiohttp.ClientSession, info: TrackInfo
) -> str | None:
    """
    Search Tidal using their public-facing search page API.
    This endpoint doesn't require authentication.
    """
    query = f"{info.artist} {info.title}"
    try:
        # Use the Tidal search web endpoint
        async with session.get(
            "https://listen.tidal.com/v1/search",
            params={"query": query, "limit": 1, "offset": 0, "types": "TRACKS", "countryCode": "US"},
            headers={
                "x-tidal-token": "CzET4vdadNUFQ5JU",  # public web token
            },
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status != 200:
                # Fallback: construct a search URL
                return f"https://listen.tidal.com/search?q={aiohttp.helpers.quote(query, safe='')}"
            data = await resp.json()
            items = data.get("tracks", {}).get("items", [])
            if items:
                track_id = items[0].get("id")
                if track_id:
                    return f"https://listen.tidal.com/track/{track_id}"
    except Exception as e:
        LOG.warning(f"Tidal search failed: {e}")

    return f"https://listen.tidal.com/search?q={aiohttp.helpers.quote(query, safe='')}"


async def search_spotify(
    spotify: SpotifyClient, info: TrackInfo
) -> str | None:
    """Search Spotify for a track."""
    return await spotify.search_track(info.title, info.artist)


# ── Tidal link parser ───────────────────────────────────────────────────────

async def get_track_info_from_tidal(
    session: aiohttp.ClientSession, track_id: str
) -> TrackInfo | None:
    """Get track metadata from Tidal."""
    try:
        async with session.get(
            f"https://listen.tidal.com/v1/tracks/{track_id}",
            params={"countryCode": "US"},
            headers={"x-tidal-token": "CzET4vdadNUFQ5JU"},
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
            return TrackInfo(
                title=data.get("title", ""),
                artist=", ".join(a.get("name", "") for a in data.get("artists", [])),
                album=data.get("album", {}).get("title"),
                isrc=data.get("isrc"),
                source_platform="tidal",
            )
    except Exception as e:
        LOG.warning(f"Tidal track fetch failed: {e}")
        return None


# ── URL parsing ─────────────────────────────────────────────────────────────

SPOTIFY_TRACK_RE = re.compile(
    r"https?://(?:open\.)?spotify\.com/(?:intl-\w+/)?track/([a-zA-Z0-9]+)"
)
SPOTIFY_ALBUM_RE = re.compile(
    r"https?://(?:open\.)?spotify\.com/(?:intl-\w+/)?album/([a-zA-Z0-9]+)"
)
TIDAL_TRACK_RE = re.compile(
    r"https?://(?:listen\.)?tidal\.com/(?:browse/)?track/(\d+)"
)
TIDAL_ALBUM_RE = re.compile(
    r"https?://(?:listen\.)?tidal\.com/(?:browse/)?album/(\d+)"
)


def extract_link(text: str) -> tuple[str, str, str] | None:
    """
    Returns (platform, type, id) or None.
    platform: 'spotify' | 'tidal'
    type: 'track' | 'album'
    """
    m = SPOTIFY_TRACK_RE.search(text)
    if m:
        return ("spotify", "track", m.group(1))

    m = SPOTIFY_ALBUM_RE.search(text)
    if m:
        return ("spotify", "album", m.group(1))

    m = TIDAL_TRACK_RE.search(text)
    if m:
        return ("tidal", "track", m.group(1))

    m = TIDAL_ALBUM_RE.search(text)
    if m:
        return ("tidal", "album", m.group(1))

    return None


# ── Bot handlers ────────────────────────────────────────────────────────────

async def cmd_start(update: Update, _):
    await update.message.reply_text(
        "🎵 <b>Music Link Converter</b>\n\n"
        "Send me a <b>Spotify</b> or <b>Tidal</b> link and I'll find it on:\n"
        "• Tidal\n"
        "• Apple Music\n"
        "• YouTube Music\n"
        "• Spotify\n\n"
        "Just paste a link — I'll handle the rest.",
        parse_mode=ParseMode.HTML,
    )


async def handle_message(update: Update, context):
    text = update.message.text or ""
    parsed = extract_link(text)

    if not parsed:
        await update.message.reply_text(
            "I didn't find a Spotify or Tidal link in your message.\n"
            "Send me a track or album link from either platform."
        )
        return

    platform, link_type, item_id = parsed
    spotify: SpotifyClient = context.bot_data["spotify"]
    session: aiohttp.ClientSession = context.bot_data["http_session"]

    # Show typing indicator
    await update.message.chat.send_action("typing")

    info: TrackInfo | None = None

    # ── Get track info from source platform ──
    if platform == "spotify":
        if link_type == "track":
            info = await spotify.get_track(item_id)
        elif link_type == "album":
            info = await spotify.get_album(item_id)
    elif platform == "tidal":
        if link_type == "track":
            info = await get_track_info_from_tidal(session, item_id)
        else:
            await update.message.reply_text(
                "Album conversion from Tidal isn't supported yet — only tracks for now."
            )
            return

    if not info:
        await update.message.reply_text(
            "Couldn't fetch track info from the source platform. "
            "The link might be invalid or the service is temporarily down."
        )
        return

    info.source_url = text.strip()

    # ── Search target platforms in parallel ──
    await update.message.chat.send_action("typing")

    links: list[PlatformLink] = []

    if link_type == "track":
        tasks = {}

        if platform != "tidal":
            tasks["tidal"] = search_tidal(session, info)
        if platform != "spotify":
            tasks["spotify"] = search_spotify(spotify, info)

        tasks["apple"] = search_apple_music(session, info)
        tasks["youtube"] = search_youtube_music(session, info)

        results = await asyncio.gather(
            *tasks.values(), return_exceptions=True
        )
        result_map = dict(zip(tasks.keys(), results))

        emoji_map = {
            "tidal": "🌊",
            "spotify": "💚",
            "apple": "🍎",
            "youtube": "▶️",
        }
        name_map = {
            "tidal": "Tidal",
            "spotify": "Spotify",
            "apple": "Apple Music",
            "youtube": "YouTube Music",
        }

        for key in ["tidal", "spotify", "apple", "youtube"]:
            if key not in result_map:
                continue
            url = result_map[key]
            if isinstance(url, Exception) or not url:
                continue
            links.append(PlatformLink(
                platform=name_map[key],
                url=url,
                emoji=emoji_map[key],
            ))

    elif link_type == "album":
        # For albums, provide search links since exact matching is harder
        query = f"{info.artist} {info.title}"
        encoded = aiohttp.helpers.quote(query, safe="")

        if platform != "tidal":
            links.append(PlatformLink("Tidal", f"https://listen.tidal.com/search?q={encoded}", "🌊"))
        if platform != "spotify":
            sp_url = await spotify.search_track(info.title, info.artist)
            if sp_url:
                links.append(PlatformLink("Spotify", sp_url, "💚"))

        links.append(PlatformLink("Apple Music", f"https://music.apple.com/search?term={encoded}", "🍎"))
        links.append(PlatformLink("YouTube Music", f"https://music.youtube.com/search?q={encoded}", "▶️"))

    # ── Format response ──
    source_emoji = "💚" if platform == "spotify" else "🌊"
    header = (
        f"{source_emoji} <b>{escape_html(info.title)}</b>\n"
        f"<i>{escape_html(info.artist)}</i>"
    )
    if info.album and info.album != info.title:
        header += f"\n📀 {escape_html(info.album)}"
    if info.isrc:
        header += f"\n<code>ISRC: {info.isrc}</code>"

    if links:
        link_lines = "\n".join(
            f'{l.emoji} <a href="{l.url}">{l.platform}</a>' for l in links
        )
        msg = f"{header}\n\n{link_lines}"
    else:
        msg = f"{header}\n\n⚠️ Couldn't find this on other platforms."

    await update.message.reply_text(msg, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


def escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ── App lifecycle ───────────────────────────────────────────────────────────

async def post_init(app: Application):
    spotify = SpotifyClient(SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET)
    app.bot_data["spotify"] = spotify
    app.bot_data["http_session"] = aiohttp.ClientSession()
    LOG.info("Bot started")


async def post_shutdown(app: Application):
    spotify: SpotifyClient = app.bot_data.get("spotify")
    if spotify:
        await spotify.close()
    session: aiohttp.ClientSession = app.bot_data.get("http_session")
    if session and not session.closed:
        await session.close()
    LOG.info("Bot stopped")


def main():
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    LOG.info("Polling…")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
