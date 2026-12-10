import os, re, json, shutil, asyncio, subprocess, requests
from shazamio import Shazam
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (ApplicationBuilder, MessageHandler, CommandHandler,
                          CallbackQueryHandler, filters, ContextTypes)

TOKEN = os.getenv("BOT_TOKEN")
WORK = os.path.abspath("work")
os.makedirs(WORK, exist_ok=True)
shazam = Shazam()
UA = {"User-Agent": "lyrics-video-bot/1.0"}

STYLE_LABELS = {
    "classic": "🎤 Classic",
    "karaoke": "🎶 Karaoke",
    "pop": "💥 Pop",
    "neon": "🌈 Neon",
}


# ---------- helpers ----------
def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, **kw)


def probe(path):
    out = run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", path,
    ]).stdout
    d = json.loads(out)
    s = d["streams"][0]
    return int(s["width"]), int(s["height"]), float(d["format"]["duration"])


def extract_audio(src, dst):
    run(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "44100", "-t", "30", dst])


# ---------- lyrics (LRCLIB) ----------
LRC_RE = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")


def parse_lrc(text):
    lines = []
    for raw in text.splitlines():
        stamps = LRC_RE.findall(raw)
        lyric = LRC_RE.sub("", raw).strip()
        if not stamps or not lyric:
            continue
        for m, s in stamps:
            lines.append((int(m) * 60 + float(s), lyric))
    lines.sort()
    return lines


def fetch_lyrics(title, artist):
    clean = re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip()
    queries = [
        {"track_name": title, "artist_name": artist},
        {"track_name": clean, "artist_name": artist},
        {"q": f"{clean} {artist}"},
    ]
    for params in queries:
        try:
            r = requests.get("https://lrclib.net/api/search", params=params,
                             headers=UA, timeout=15)
            r.raise_for_status()
            for item in r.json():
                if item.get("syncedLyrics"):
                    lines = parse_lrc(item["syncedLyrics"])
                    if lines:
                        return lines
        except Exception as e:
            print("lrclib error:", e)
    return None


# ---------- subtitles (ASS) ----------
def ass_time(t):
    cs = int(round(max(t, 0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def clean_text(t):
    return t.replace("{", "(").replace("}", ")").replace("\\", "")


def build_events(lines, offset, shift, video_dur):
    events = []
    for i, (t, text) in enumerate(lines):
        end_song = lines[i + 1][0] - 0.05 if i + 1 < len(lines) else t + 4
        end_song = min(end_song, t + 7)
        start = t - offset + shift
        end = end_song - offset + shift
        if end <= 0 or start >= video_dur:
            continue
        events.append((max(start, 0), min(end, video_dur), clean_text(text)))
    return events


def karaoke_text(text, dur):
    words = text.split()
    if not words:
        return text
    total_cs = int(dur * 100 * 0.9)
    weights = [max(len(w), 1) for w in words]
    s = sum(weights)
    return " ".join(
        f"{{\\kf{max(int(total_cs * wt / s), 1)}}}{w}" for w, wt in zip(words, weights)
    )


def build_ass(style, events, w, h):
    # colours are &HAABBGGRR
    cfg = {
        "classic": dict(fs=0.045, prim="&H00FFFFFF", sec="&H00FFFFFF", out="&H00000000", bold=0, bord=3, shad=1, al=2, mv=0.08),
        "karaoke": dict(fs=0.05, prim="&H0000FFFF", sec="&H00FFFFFF", out="&H00000000", bold=1, bord=3, shad=1, al=2, mv=0.10),
        "pop":     dict(fs=0.07, prim="&H00FFFFFF", sec="&H00FFFFFF", out="&H009314FF", bold=1, bord=5, shad=0, al=5, mv=0.0),
        "neon":    dict(fs=0.055, prim="&H00FFFF00", sec="&H00FFFF00", out="&H00FF00FF", bold=1, bord=3, shad=0, al=2, mv=0.15),
    }[style]
    bord = max(round(cfg["bord"] * h / 1000, 1), 1)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,Noto Sans,{int(h * cfg['fs'])},{cfg['prim']},{cfg['sec']},{cfg['out']},&H80000000,{cfg['bold']},0,0,0,100,100,0,0,1,{bord},{cfg['shad']},{cfg['al']},{int(w * 0.05)},{int(w * 0.05)},{int(h * cfg['mv'])},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    out = []
    for s, e, text in events:
        if style == "classic":
            t = r"{\fad(200,200)}" + text
        elif style == "karaoke":
            t = r"{\fad(100,100)}" + karaoke_text(text, e - s)
        elif style == "pop":
            t = r"{\fad(60,120)\fscx60\fscy60\t(0,180,\fscx100\fscy100)}" + text.upper()
        else:  # neon
            t = r"{\fad(150,150)\blur6}" + text
        out.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Main,,0,0,0,,{t}")
    return header + "\n".join(out) + "\n"


def render(job, style, shift):
    events = build_events(job["lines"], job["offset"], shift, job["dur"])
    if not events:
        raise ValueError("no lyric lines inside this video")
    d = job["dir"]
    with open(os.path.join(d, "subs.ass"), "w", encoding="utf-8") as f:
        f.write(build_ass(style, events, job["w"], job["h"]))
    out_name = f"out_{style}.mp4"
    run([
        "ffmpeg", "-y", "-i", "input", "-vf", "ass=subs.ass",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_name,
    ], cwd=d)
    return os.path.join(d, out_name)


# ---------- telegram handlers ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Video bhejo, main song pehchan ke lyrics laga dunga 🎵\n"
        "Lyrics aage/peeche ho to: /shift 1.5 (der se) ya /shift -1 (jaldi)"
    )


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    media = msg.video or msg.audio or msg.voice or msg.video_note
    if not media:
        return
    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await msg.reply_text("File 20MB se badi hai, chhota clip bhejo.")
        return

    old = context.user_data.get("job")
    if old:
        shutil.rmtree(old["dir"], ignore_errors=True)
    context.user_data["shift"] = 0.0

    status = await msg.reply_text("Sun raha hoon... 🎧")
    try:
        d = os.path.join(WORK, f"{msg.chat_id}_{msg.message_id}")
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, "input")
        wav = os.path.join(d, "audio.mp3")

        tg_file = await media.get_file()
        await tg_file.download_to_drive(src)
        await asyncio.to_thread(extract_audio, src, wav)

        result = await shazam.recognize(wav)
        track = result.get("track")
        if not track:
            await status.edit_text("Song nahi mila 😕 (clean audio wala clip try karo)")
            return

        title, artist = track.get("title"), track.get("subtitle")
        offset = 0.0
        if result.get("matches"):
            offset = float(result["matches"][0].get("offset") or 0)

        await status.edit_text(f"🎵 {title} - {artist}\nLyrics dhundh raha hoon...")
        lines = await asyncio.to_thread(fetch_lyrics, title, artist)
        if not lines:
            await status.edit_text(f"🎵 {title} - {artist}\n\nIs song ke synced lyrics nahi mile 😕")
            return

        w, h, dur = await asyncio.to_thread(probe, src)
        context.user_data["job"] = dict(
            dir=d, title=title, artist=artist, offset=offset,
            lines=lines, w=w, h=h, dur=dur,
        )

        keyboard = [
            [InlineKeyboardButton(STYLE_LABELS["classic"], callback_data="style:classic"),
             InlineKeyboardButton(STYLE_LABELS["karaoke"], callback_data="style:karaoke")],
            [InlineKeyboardButton(STYLE_LABELS["pop"], callback_data="style:pop"),
             InlineKeyboardButton(STYLE_LABELS["neon"], callback_data="style:neon")],
        ]
        await status.edit_text(
            f"🎵 {title}\n👤 {artist}\n\nLyrics style chuno:",
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except Exception as e:
        print("Error:", e)
        await status.edit_text("Kuch gadbad ho gayi, dobara try karo.")


async def on_style(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    style = q.data.split(":")[1]
    job = context.user_data.get("job")
    if not job or not os.path.exists(job["dir"]):
        await q.message.reply_text("Pehle video bhejo.")
        return

    status = await q.message.reply_text(f"{STYLE_LABELS[style]} style mein bana raha hoon... ⏳")
    try:
        shift = context.user_data.get("shift", 0.0)
        out = await asyncio.to_thread(render, job, style, shift)
        if os.path.getsize(out) > 50 * 1024 * 1024:
            await status.edit_text("Output 50MB se bada ho gaya, chhota clip try karo.")
            return
        with open(out, "rb") as f:
            await q.message.reply_video(
                video=f, caption=f"{job['title']} - {job['artist']}",
                supports_streaming=True, read_timeout=120, write_timeout=120,
            )
        await status.delete()
    except ValueError:
        await status.edit_text("Is video ke time pe koi lyric line nahi aayi. /shift try karo.")
    except Exception as e:
        print("Render error:", e)
        await status.edit_text("Video banane mein error aaya.")


async def shift_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        val = float(context.args[0])
    except (IndexError, ValueError):
        await update.message.reply_text("Use: /shift 1.5 (lyrics der se) ya /shift -1 (jaldi)")
        return
    context.user_data["shift"] = val
    await update.message.reply_text(f"Shift = {val}s set. Ab style button dobara dabao.")


app = ApplicationBuilder().token(TOKEN).build()
app.add_handler(CommandHandler("start", start))
app.add_handler(CommandHandler("shift", shift_cmd))
app.add_handler(CallbackQueryHandler(on_style, pattern=r"^style:"))
app.add_handler(MessageHandler(
    filters.VIDEO | filters.AUDIO | filters.VOICE | filters.VIDEO_NOTE, handle_media
))
app.run_polling()
