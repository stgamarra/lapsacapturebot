import os
import re
import uuid
import asyncio
import subprocess
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime
from dotenv import load_dotenv
from telegram import Update, InputMediaPhoto, InputMediaVideo, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationBuilder, MessageHandler, CommandHandler, CallbackQueryHandler, filters, ContextTypes
import yt_dlp
import imageio_ffmpeg

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")

# ==========================================
# VERSION & CHANGELOG
# ==========================================
VERSION = "1.5.0"

CHANGELOG = {
    "1.5.0": [
        "🔗 Added support for Instagram share links (instagram.com/share/...)",
    ],
    "1.4.0": [
        "📐 Reels now always download in 9:16 portrait (no more square crops)",
        "🎵 Fixed photo carousels with background music failing to send",
        "🙈 Instagram profile links are now silently ignored",
    ],
    "1.3.0": [
        "🔄 Added retry button when downloads fail due to network/timeout",
    ],
    "1.2.0": [
        "🥚 Added easter egg responses",
    ],
    "1.1.1": [
        "🎞️ Fixed vertical videos showing as squares (aspect ratio fix)",
        "📐 Videos now include correct dimensions and duration",
    ],
    "1.1.0": [
        "➕ Added support for Threads links",
        "➕ Added support for Facebook Reels and fb.watch links",
        "🔁 Added automatic retry on failed downloads",
        "📢 Added /updates command to see latest changes",
    ],
    "1.0.0": [
        "🎉 Initial release",
        "📥 Auto-download from Instagram, TikTok, Facebook, X/Twitter, YouTube",
        "🖼️ Carousel support sent as Telegram albums",
        "🔒 Graceful handling of private/unavailable content",
    ],
}

# ==========================================
# PLATFORMS
# ==========================================
SUPPORTED_PLATFORMS = [
    "youtube.com", "youtu.be",
    "tiktok.com",
    "instagram.com",
    "twitter.com", "x.com",
    "facebook.com", "fb.watch", "fb.com",
    "threads.net", "threads.com",
]

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp'}
VIDEO_EXTS = {'.mp4', '.mov', '.webm', '.mkv'}
ALBUM_MAX = 10

NON_RETRYABLE_KEYWORDS = [
    'login', 'private', 'not available', '404', 'restricted', 'unavailable',
    'cookies', 'logged-in', 'empty media', 'ip address is blocked', 'blocked from accessing',
]


# ==========================================
# HELPERS
# ==========================================
def extract_url(text):
    pattern = r'(https?://[^\s]+)'
    urls = re.findall(pattern, text)
    return urls[0] if urls else None


def is_supported(url):
    return any(platform in url for platform in SUPPORTED_PLATFORMS)


def is_youtube(url):
    return any(domain in url for domain in ["youtube.com", "youtu.be"])


def is_profile_url(url):
    """Detect profile/account pages that have no downloadable content."""
    if "instagram.com" in url:
        # Content paths: /p/, /reel/, /tv/, /stories/ — anything else is a profile
        return not any(segment in url for segment in ["/p/", "/reel/", "/tv/", "/stories/"])
    return False


def is_instagram_share_url(url):
    """Instagram share links (/share/<id>, /share/reel/<id>, /share/p/<id>) redirect to the real post."""
    return "instagram.com/share/" in url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def resolve_instagram_share_url(url, max_hops=3):
    """Follow an Instagram share link's redirects to the real /p/ or /reel/ URL.

    Instagram only sends the redirect to simple user agents (a full browser UA gets a
    200 HTML page instead), so we use a minimal UA and read the Location header ourselves.
    Returns the original URL if it can't be resolved.
    """
    opener = urllib.request.build_opener(_NoRedirect)
    current = url
    for _ in range(max_hops):
        req = urllib.request.Request(current, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
        try:
            opener.open(req, timeout=10)
            break  # 2xx — no redirect to follow
        except urllib.error.HTTPError as e:
            location = e.headers.get("Location")
            if e.code not in (301, 302, 303, 307, 308) or not location:
                break
            current = urllib.parse.urljoin(current, location)
            if not is_instagram_share_url(current):
                break
        except Exception:
            break

    if is_instagram_share_url(current):
        return url  # couldn't resolve — let yt-dlp have a go with the original
    # Drop tracking query params (e.g. ?evlk=...)
    parts = urllib.parse.urlsplit(current)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def is_retryable_error(error_msg):
    err = str(error_msg).lower()
    return not any(keyword in err for keyword in NON_RETRYABLE_KEYWORDS)


def format_download_error(error, url):
    """Return (message, reply_markup) for a download failure."""
    err = str(error).lower()

    if any(k in err for k in ('login', 'private', 'cookies', 'logged-in', 'empty media')):
        return (
            "🔒 This content requires login.\n\n"
            "Stories, private accounts, and many Instagram/TikTok posts need a "
            "cookies.txt session file on the server.",
            None,
        )

    if any(k in err for k in ('ip address is blocked', 'blocked from accessing')):
        return (
            "🚫 Platform blocked this server's IP.\n\n"
            "Instagram/TikTok often block cloud hosts. Upload a fresh "
            "cookies.txt (Netscape format) next to the bot and redeploy.",
            None,
        )

    if any(k in err for k in ('not available', '404', 'unavailable', 'restricted')):
        return ("❌ Content unavailable (deleted or region-locked).", None)

    if 'rate' in err:
        return ("⏳ Rate limited by the platform. Try again in a bit.", make_retry_keyboard(url))

    # Network/timeout/unknown — retry might work
    return (f"❌ Couldn't download: {str(error)[:150]}", make_retry_keyboard(url))


def get_video_info(path):
    """Extract width, height, and duration from a video file using ffmpeg."""
    try:
        # imageio-ffmpeg ships only ffmpeg (not ffprobe), and a naive
        # path.replace('ffmpeg', 'ffprobe') also corrupts 'imageio_ffmpeg'.
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        result = subprocess.run(
            [ffmpeg_exe, '-i', path],
            capture_output=True, text=True, timeout=10,
        )
        # ffmpeg writes probe info to stderr and exits non-zero without an output file
        stderr = result.stderr or ''

        duration = 0
        dur_match = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', stderr)
        if dur_match:
            hours, minutes, seconds = dur_match.groups()
            duration = int(float(hours) * 3600 + float(minutes) * 60 + float(seconds))

        dim_match = re.search(r'Video:.*?(\d{2,5})x(\d{2,5})', stderr)
        if not dim_match:
            return None

        return {
            'width': int(dim_match.group(1)),
            'height': int(dim_match.group(2)),
            'duration': duration,
        }
    except Exception:
        return None


def classify_file(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXTS:
        return 'image'
    elif ext in VIDEO_EXTS:
        return 'video'
    return 'unknown'

# In-memory store for retry URLs (keyed by message ID)
RETRY_STORE = {}

def make_retry_keyboard(url):
    """Create an inline keyboard with a retry button."""
    # We can't put the URL directly in callback_data (64 byte limit)
    # So we store it and pass a short ID
    retry_id = str(uuid.uuid4())[:8]
    RETRY_STORE[retry_id] = url
    
    keyboard = [[InlineKeyboardButton("🔄 Retry", callback_data=f"retry:{retry_id}")]]
    return InlineKeyboardMarkup(keyboard)

async def send_as_album_from_query(query, files):
    """Same as send_as_album but for callback queries."""
    valid_files = []
    skipped = 0
    for path in files:
        size_mb = os.path.getsize(path) / (1024 * 1024)
        if size_mb > 50:
            skipped += 1
            continue
        valid_files.append(path)
    
    if skipped > 0:
        await query.message.reply_text(f"⚠️ Skipped {skipped} oversized file(s) (>50MB)")
    
    if not valid_files:
        return
    
    if len(valid_files) == 1:
        path = valid_files[0]
        kind = classify_file(path)
        with open(path, 'rb') as f:
            if kind == 'image':
                await query.message.reply_photo(f, write_timeout=60)
            elif kind == 'video':
                info = get_video_info(path)
                if info and info['width'] and info['height']:
                    await query.message.reply_video(
                        f, width=info['width'], height=info['height'],
                        duration=info['duration'], supports_streaming=True, write_timeout=60,
                    )
                else:
                    await query.message.reply_video(f, supports_streaming=True, write_timeout=60)
        return

    for i in range(0, len(valid_files), ALBUM_MAX):
        chunk = valid_files[i:i + ALBUM_MAX]
        media_group = []
        open_files = []
        try:
            for path in chunk:
                kind = classify_file(path)
                f = open(path, 'rb')
                open_files.append(f)
                if kind == 'image':
                    media_group.append(InputMediaPhoto(f))
                elif kind == 'video':
                    info = get_video_info(path)
                    if info and info['width'] and info['height']:
                        media_group.append(InputMediaVideo(
                            f, width=info['width'], height=info['height'],
                            duration=info['duration'], supports_streaming=True,
                        ))
                    else:
                        media_group.append(InputMediaVideo(f, supports_streaming=True))
            if media_group:
                await query.message.reply_media_group(media_group, write_timeout=120)
        finally:
            for f in open_files:
                f.close()


# ==========================================
# DOWNLOAD
# ==========================================
class _YtdlpErrorLogger:
    """Collect yt-dlp errors while keep quiet=True for normal output."""

    def __init__(self):
        self.errors = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        # Instagram photo posts warn "no video" — not a hard failure
        if 'no video in this post' in str(msg).lower():
            return
        pass

    def error(self, msg):
        self.errors.append(str(msg))


HTTP_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
        'AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/120.0.0.0 Safari/537.36'
    ),
    'Referer': 'https://www.instagram.com/',
}


def _entries_from_info(info):
    """Yield single-item info dicts from a flat result or playlist."""
    if not info:
        return []
    entries = info.get('entries')
    if entries is not None:
        return [entry for entry in entries if entry]
    return [info]


def _best_image_url(entry):
    """Pick the best image URL from yt-dlp thumbnails (used for IG photo posts)."""
    best_url = entry.get('thumbnail')
    best_score = -1
    for thumb in entry.get('thumbnails') or []:
        url = thumb.get('url')
        if not url:
            continue
        score = (thumb.get('width') or 0) * (thumb.get('height') or 0)
        if score >= best_score:
            best_score = score
            best_url = url
    return best_url


def _download_image_url(image_url, path):
    """Download an image URL to path; adjust extension from Content-Type when needed."""
    req = urllib.request.Request(image_url, headers=HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = resp.read()
        content_type = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()

    ext = {
        'image/jpeg': '.jpg',
        'image/jpg': '.jpg',
        'image/png': '.png',
        'image/webp': '.webp',
    }.get(content_type, os.path.splitext(path)[1] or '.jpg')

    if not path.endswith(ext):
        path = os.path.splitext(path)[0] + ext

    with open(path, 'wb') as f:
        f.write(data)
    return path


def _download_photo_entries(info, session_id):
    """
    yt-dlp's Instagram extractor only fills video formats; photo posts put images
    in thumbnails and raise 'There is no video in this post'. Download those images.
    """
    saved = []
    for idx, entry in enumerate(_entries_from_info(info), start=1):
        # Entries with real formats were handled by yt-dlp's downloader
        if entry.get('formats'):
            continue
        image_url = _best_image_url(entry)
        if not image_url:
            continue

        path = os.path.join(DOWNLOAD_DIR, f"{session_id}_img{idx}.jpg")
        try:
            path = _download_image_url(image_url, path)
            if classify_file(path) == 'image' and os.path.getsize(path) > 0:
                saved.append(path)
            elif os.path.exists(path):
                os.remove(path)
        except Exception:
            if os.path.exists(path):
                os.remove(path)
    return saved


def download_media(url, session_id):
    output_template = os.path.join(DOWNLOAD_DIR, f"{session_id}_%(playlist_index)s.%(ext)s")
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    logger = _YtdlpErrorLogger()

    ydl_opts = {
        # Prefer progressive mp4 under Telegram's 50MB limit; merge A/V when needed.
        'format': (
            'best[ext=mp4][filesize<50M]/'
            'best[ext=mp4]/'
            'best[filesize<50M]/'
            'bestvideo*+bestaudio/best'
        ),
        'merge_output_format': 'mp4',
        'outtmpl': output_template,
        'quiet': True,
        'no_warnings': True,
        'socket_timeout': 30,
        # Don't abort carousels if one item fails (e.g. music-backed slide)
        'ignoreerrors': True,
        # Instagram photo posts have thumbnails but no video formats
        'ignore_no_formats_error': True,
        # Don't try to merge music tracks into images — we only want the raw media
        'postprocessors': [],
        # Required on hosts without system ffmpeg (e.g. Render) when formats need merge/remux
        'ffmpeg_location': ffmpeg_exe,
        'logger': logger,
        'http_headers': HTTP_HEADERS,
    }

    if os.path.exists('cookies.txt'):
        ydl_opts['cookiefile'] = 'cookies.txt'

    # Metadata first: photo-only Instagram posts have thumbnails but no video formats,
    # and download=True would still abort with "No video formats found!".
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        entries = _entries_from_info(info)
        if any(entry.get('formats') for entry in entries):
            try:
                ydl.extract_info(url, download=True)
            except yt_dlp.utils.DownloadError:
                # ignoreerrors / partial carousels may still leave files on disk
                pass

    files = []
    for f in os.listdir(DOWNLOAD_DIR):
        if f.startswith(session_id):
            path = os.path.join(DOWNLOAD_DIR, f)
            if classify_file(path) in ('image', 'video'):
                files.append(path)

    # Photo-only posts (esp. Instagram): pull images from thumbnail metadata
    if info:
        for path in _download_photo_entries(info, session_id):
            if path not in files:
                files.append(path)

    # ignoreerrors swallows extractor failures as None/empty — surface a real error
    if not files:
        err_msg = 'No media could be downloaded from this link.'
        if logger.errors:
            err_msg = logger.errors[-1]
        elif isinstance(info, dict):
            err_msg = info.get('errmsg') or info.get('error') or err_msg
        raise yt_dlp.utils.DownloadError(err_msg)

    return sorted(files)


async def download_with_retry(url, session_id, max_retries=1):
    loop = asyncio.get_running_loop()
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            return await loop.run_in_executor(None, download_media, url, session_id)
        except Exception as e:
            last_error = e
            if attempt < max_retries and is_retryable_error(e):
                await asyncio.sleep(2)
                continue
            raise last_error


# ==========================================
# SEND
# ==========================================
async def send_as_album(update, files):
    valid_files = []
    skipped = 0
    for path in files:
        size_mb = os.path.getsize(path) / (1024 * 1024)
        if size_mb > 50:
            skipped += 1
            continue
        valid_files.append(path)
    
    if skipped > 0:
        await update.message.reply_text(f"⚠️ Skipped {skipped} oversized file(s) (>50MB)")
    
    if not valid_files:
        return
    
    # Single item — send directly (albums require 2+ items)
    if len(valid_files) == 1:
        path = valid_files[0]
        kind = classify_file(path)
        with open(path, 'rb') as f:
            if kind == 'image':
                await update.message.reply_photo(f, write_timeout=60)
            elif kind == 'video':
                info = get_video_info(path)
                if info and info['width'] and info['height']:
                    await update.message.reply_video(
                        f,
                        width=info['width'],
                        height=info['height'],
                        duration=info['duration'],
                        supports_streaming=True,
                        write_timeout=60,
                    )
                else:
                    await update.message.reply_video(f, supports_streaming=True, write_timeout=60)
        return

    # Multiple items — send as album(s) of up to 10
    for i in range(0, len(valid_files), ALBUM_MAX):
        chunk = valid_files[i:i + ALBUM_MAX]
        media_group = []
        open_files = []

        try:
            for path in chunk:
                kind = classify_file(path)
                f = open(path, 'rb')
                open_files.append(f)

                if kind == 'image':
                    media_group.append(InputMediaPhoto(f))
                elif kind == 'video':
                    info = get_video_info(path)
                    if info and info['width'] and info['height']:
                        media_group.append(InputMediaVideo(
                            f,
                            width=info['width'],
                            height=info['height'],
                            duration=info['duration'],
                            supports_streaming=True,
                        ))
                    else:
                        media_group.append(InputMediaVideo(f, supports_streaming=True))

            if media_group:
                await update.message.reply_media_group(media_group, write_timeout=120)
        finally:
            for f in open_files:
                f.close()


# ==========================================
# COMMANDS
# ==========================================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"👋 Hey! I'm LapsaCaptureBot v{VERSION}\n\n"
        "Send me a link from Instagram, TikTok, Facebook, X, Threads, or YouTube "
        "and I'll fetch the media for you!\n\n"
        "Type /updates to see the latest changes."
    )


async def updates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send only the latest version's changelog."""
    latest_version = next(iter(CHANGELOG))
    latest_changes = CHANGELOG[latest_version]
    
    message = f"📢 *What's new in v{latest_version}*\n\n"
    for change in latest_changes:
        message += f"{change}\n"
    
    await update.message.reply_text(message, parse_mode='Markdown')


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    
    # Support "@lapsacapturebot updates" mention
    bot_username = context.bot.username.lower()
    if f"@{bot_username}" in text.lower() and "updates" in text.lower():
        await updates(update, context)
        return
    
    url = extract_url(text)
    if not url:
        return
    
    # Silently ignore YouTube links (will revisit with a better approach)
    if is_youtube(url):
        return

    # Resolve Instagram share links (/share/...) to the real post/reel URL
    if is_instagram_share_url(url):
        url = await asyncio.to_thread(resolve_instagram_share_url, url)

    # Silently ignore profile/account pages — no media to download
    if is_profile_url(url):
        return

    if not is_supported(url):
        return

    status_msg = await update.message.reply_text("⏳ Fetching media...")
    session_id = str(uuid.uuid4())[:8]
    files = []

    try:
        files = await download_with_retry(url, session_id, max_retries=1)

        if not files:
            await status_msg.edit_text("❌ No media found at that link.")
            return

        await status_msg.edit_text(f"📦 Found {len(files)} item(s), sending...")
        await send_as_album(update, files)
        await status_msg.delete()

    except yt_dlp.utils.DownloadError as e:
        message, markup = format_download_error(e, url)
        await status_msg.edit_text(message, reply_markup=markup)

    except Exception as e:
        await status_msg.edit_text(
            f"❌ Unexpected error: {str(e)[:150]}",
            reply_markup=make_retry_keyboard(url),
        )

    finally:
        for path in files:
            if os.path.exists(path):
                os.remove(path)

async def handle_retry(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle the retry button tap."""
    query = update.callback_query
    await query.answer()  # Removes the loading state on the button
    
    # Extract retry ID from callback data
    callback_data = query.data
    if not callback_data.startswith("retry:"):
        return
    
    retry_id = callback_data.split(":", 1)[1]
    url = RETRY_STORE.get(retry_id)
    
    if not url:
        await query.edit_message_text("❌ Retry expired. Please send the link again.")
        return
    
    # Remove the retry button and show "retrying"
    await query.edit_message_text("🔄 Retrying download...")
    
    session_id = str(uuid.uuid4())[:8]
    files = []
    
    try:
        files = await download_with_retry(url, session_id, max_retries=1)
        
        if not files:
            await query.edit_message_text("❌ No media found at that link.")
            return
        
        await query.edit_message_text(f"📦 Found {len(files)} item(s), sending...")
        await send_as_album_from_query(query, files)
        await query.delete_message()
        
        # Clean up the retry store
        RETRY_STORE.pop(retry_id, None)
    
    except yt_dlp.utils.DownloadError as e:
        message, markup = format_download_error(e, url)
        # Prefix so retries are distinguishable from the first failure
        if message.startswith("❌ Couldn't download:"):
            message = message.replace("❌ Couldn't download:", "❌ Still failing:", 1)
        await query.edit_message_text(message, reply_markup=markup)

    except Exception as e:
        await query.edit_message_text(
            f"❌ Error: {str(e)[:150]}",
            reply_markup=make_retry_keyboard(url),
        )
    
    finally:
        for path in files:
            if os.path.exists(path):
                os.remove(path)


FLAGGED_FILE = "flagged_links.txt"

async def flag(update: Update, _context: ContextTypes.DEFAULT_TYPE):
    replied = update.message.reply_to_message
    if not replied:
        await update.message.reply_text("↩️ Reply to a message containing the link you want to flag.")
        return

    # Try the replied message first; if it's a bot error, check its parent
    text = replied.text or replied.caption or ""
    url = extract_url(text)
    if not url and replied.reply_to_message:
        parent_text = replied.reply_to_message.text or replied.reply_to_message.caption or ""
        url = extract_url(parent_text)

    if not url:
        await update.message.reply_text("❌ No URL found in that message.")
        return

    user = update.message.from_user
    username = f"@{user.username}" if user.username else user.full_name
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with open(FLAGGED_FILE, "a") as f:
        f.write(f"[{timestamp}] {url} — flagged by {username}\n")

    await update.message.reply_text("🚩 Flagged! I'll take a look at it.")


# ==========================================
# EASTER EGGS 🥚
# ==========================================
EASTER_EGG_STICKERS = {
    "AgAD4gEAAjlmLwAB": "Chúpate tu esa, cachón. ¿Tú no respetas?",
}

async def handle_sticker(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Respond to specific stickers, but only when replying to the bot."""
    sticker = update.message.sticker
    if not sticker or sticker.file_unique_id not in EASTER_EGG_STICKERS:
        return
    
    # Only respond if this sticker is a REPLY to one of the bot's messages
    replied_to = update.message.reply_to_message
    if not replied_to or not replied_to.from_user:
        return
    
    if replied_to.from_user.id != context.bot.id:
        return
    
    response = EASTER_EGG_STICKERS[sticker.file_unique_id]
    await update.message.reply_text(response)

# ==========================================
# MAIN
# ==========================================
app = ApplicationBuilder().token(BOT_TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(CommandHandler("updates", updates))
app.add_handler(CommandHandler("flag", flag))
app.add_handler(MessageHandler(filters.Sticker.ALL, handle_sticker))
app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
app.add_handler(CallbackQueryHandler(handle_retry, pattern=r'^retry:')) 

print(f"🤖 LapsaCaptureBot v{VERSION} is running...")
app.run_polling()