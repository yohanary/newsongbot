import os, re, json, shutil, socket, asyncio, logging, traceback, subprocess, difflib, unicodedata, requests
from shazamio import Shazam
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (ApplicationBuilder, MessageHandler, CommandHandler,
                          CallbackQueryHandler, filters, ContextTypes)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)

TOKEN = os.getenv("BOT_TOKEN")
GROQ_KEY = os.getenv("GROQ_API_KEY")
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
SOURCE_LABELS = {
    "aligned": "✅ Lyrics asli audio se sync kiye (Whisper)",
    "whisper": "🗣 Lyrics Whisper ne audio se sune (online lyrics match nahi hue)",
    "lrc": "⚠️ Sirf Shazam timing use hui, sync approx hoga",
}


# ---------- helpers ----------
def run(cmd, **kw):
    return subprocess.run(cmd, check=True, capture_output=True, **kw)


def probe(path):
    """returns (width, height, duration). width/height = 0 if no video stream"""
    out = run([
        "ffprobe", "-v", "error",
        "-show_entries",
        "stream=codec_type,width,height:stream_tags=rotate:stream_side_data=rotation:format=duration",
        "-of", "json", path,
    ]).stdout
    d = json.loads(out)
    dur = float(d.get("format", {}).get("duration") or 0)
    for s in d.get("streams", []):
        if s.get("codec_type") == "video":
            w, h = int(s["width"]), int(s["height"])
            rot = 0
            for sd in s.get("side_data_list", []) or []:
                if "rotation" in sd:
                    rot = int(float(sd["rotation"]))
            if not rot:
                rot = int(s.get("tags", {}).get("rotate", 0) or 0)
            if abs(rot) % 180 == 90:
                w, h = h, w
            return w, h, dur
    return 0, 0, dur


def extract_audio(src, dst, start=0, length=25):
    run(["ffmpeg", "-y", "-ss", str(start), "-i", src, "-vn", "-ac", "1",
         "-ar", "44100", "-t", str(length), dst])


def extract_full_audio(src, dst):
    run(["ffmpeg", "-y", "-i", src, "-vn", "-ac", "1", "-ar", "16000",
         "-b:a", "64k", "-t", "180", dst])


async def identify(src, dur, d):
    """Try a few windows of the clip. Returns (track, offset) where offset =
    song time (sec) at video time 0."""
    starts = [s for s in (0, 15, 30) if s == 0 or s < dur - 6]
    for st in starts:
        wav = os.path.join(d, f"audio_{st}.mp3")
        await asyncio.to_thread(extract_audio, src, wav, st)
        result = await shazam.recognize(wav)
        track = result.get("track")
        if track:
            off = 0.0
            if result.get("matches"):
                off = float(result["matches"][0].get("offset") or 0)
            return track, off - st
    return None, 0.0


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


# ---------- Whisper (Groq, free) + alignment ----------
def whisper_words(path):
    """Word-level timestamps from the real audio of the video."""
    with open(path, "rb") as f:
        r = requests.post(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {GROQ_KEY}"},
            files={"file": ("audio.mp3", f, "audio/mpeg")},
            data={
                "model": "whisper-large-v3-turbo",
                "response_format": "verbose_json",
                "timestamp_granularities[]": ["word"],
                "temperature": "0",
            },
            timeout=120,
        )
    r.raise_for_status()
    words = r.json().get("words") or []
    return [w for w in words if str(w.get("word", "")).strip()]


def norm(s):
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"[^\w]+", "", s, flags=re.UNICODE)


def align_lines(lrc_lines, words):
    """For every LRC line return its real start time in the video, or None."""
    wn = [norm(w["word"]) for w in words]
    res = [None] * len(lrc_lines)
    ptr = 0
    for i, (_, text) in enumerate(lrc_lines):
        toks = [norm(x) for x in text.split() if norm(x)]
        if not toks:
            continue
        n = len(toks)
        target = "".join(toks)
        best_sc, best_win = 0.0, None
        for a in range(ptr, min(len(words), ptr + 80)):
            for L in (n - 1, n, n + 1):
                if L < 1 or a + L > len(words):
                    continue
                sc = difflib.SequenceMatcher(None, target, "".join(wn[a:a + L])).ratio()
                if sc > best_sc:
                    best_sc, best_win = sc, (a, a + L)
        if best_win and best_sc >= 0.6:
            res[i] = float(words[best_win[0]]["start"])
            ptr = best_win[1]
    return res


def compute_starts(lines, offset, matched):
    idx = [i for i, m in enumerate(matched) if m is not None]
    if not idx:
        return [t - offset for t, _ in lines]
    starts = []
    for i, (t, _) in enumerate(lines):
        if matched[i] is not None:
            starts.append(matched[i])
            continue
        prev = max((j for j in idx if j < i), default=None)
        nxt = min((j for j in idx if j > i), default=None)
        if prev is not None and nxt is not None:
            t0, t1 = lines[prev][0], lines[nxt][0]
            s0, s1 = matched[prev], matched[nxt]
            starts.append(s0 + (t - t0) * (s1 - s0) / (t1 - t0) if t1 > t0 else s0)
        elif prev is not None:
            starts.append(matched[prev] + (t - lines[prev][0]))
        else:
            starts.append(matched[nxt] - (lines[nxt][0] - t))
    for i in range(1, len(starts)):
        starts[i] = max(starts[i], starts[i - 1] + 0.05)
    return starts


def lrc_to_events(lines, starts):
    ev = []
    for i, (_, text) in enumerate(lines):
        s = starts[i]
        e = starts[i + 1] - 0.05 if i + 1 < len(lines) else s + 4
        if e <= s:
            e = s + 0.5
        ev.append((s, min(e, s + 7), text))
    return ev


def group_words(words, max_words=7, gap=0.8):
    lines, cur = [], []
    for w in words:
        if cur and (len(cur) >= max_words or w["start"] - cur[-1]["end"] > gap):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return [(l[0]["start"], l[-1]["end"] + 0.3, " ".join(x["word"].strip() for x in l))
            for l in lines]


def build_best_events(lines, offset, words):
    if words and len(words) < 5:
        words = None
    if lines and words:
        matched = align_lines(lines, words)
        rate = sum(m is not None for m in matched) / len(lines)
        print(f"align rate: {rate:.2f}")
        if rate >= 0.3:
            return lrc_to_events(lines, compute_starts(lines, offset, matched)), "aligned"
    if words:
        ev = group_words(words)
        if ev:
            return ev, "whisper"
    if lines:
        return lrc_to_events(lines, [t - offset for t, _ in lines]), "lrc"
    return None, ""


# ---------- subtitles (ASS) ----------
def ass_time(t):
    cs = int(round(max(t, 0) * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def clean_text(t):
    return t.replace("{", "(").replace("}", ")").replace("\\", "")


def shift_events(events, shift, video_dur):
    out = []
    for s, e, text in events:
        s2, e2 = s + shift, e + shift
        if e2 <= 0 or s2 >= video_dur:
            continue
        out.append((max(s2, 0), min(e2, video_dur), clean_text(text)))
    return out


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
    events = shift_events(job["events"], shift, job["dur"])
    if not events:
        raise ValueError("no lyric lines inside this video")
    d = job["dir"]
    ass_name = f"subs_{style}.ass"
    with open(os.path.join(d, ass_name), "w", encoding="utf-8") as f:
        f.write(build_ass(style, events, job["w"], job["h"]))
    out_name = f"out_{style}.mp4"
    run([
        "ffmpeg", "-y", "-i", "input", "-vf", f"ass={ass_name}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out_name,
    ], cwd=d)
    return os.path.join(d, out_name)


# ---------- telegram ----------
def keyboard(nudge=True):
    rows = [
        [InlineKeyboardButton(STYLE_LABELS["classic"], callback_data="style:classic"),
         InlineKeyboardButton(STYLE_LABELS["karaoke"], callback_data="style:karaoke")],
        [InlineKeyboardButton(STYLE_LABELS["pop"], callback_data="style:pop"),
         InlineKeyboardButton(STYLE_LABELS["neon"], callback_data="style:neon")],
    ]
    if nudge:
        rows.append([
            InlineKeyboardButton("⏪ Lyrics jaldi", callback_data="nudge:-0.5"),
            InlineKeyboardButton("Lyrics der se ⏩", callback_data="nudge:0.5"),
        ])
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Video bhejo, main song pehchan ke lyrics laga dunga 🎵"
    )


async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        f"pong from {socket.gethostname()} (pid {os.getpid()})\n"
        f"Whisper sync: {'ON' if GROQ_KEY else 'OFF (GROQ_API_KEY nahi hai)'}"
    )


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    media = msg.video or msg.audio or msg.voice or msg.video_note
    if not media:
        return
    if media.file_size and media.file_size > 20 * 1024 * 1024:
        await msg.reply_text("File 20MB se badi hai, chhota clip bhejo.")
        return

    old = context.user_data.pop("job", None)
    if old:
        shutil.rmtree(old["dir"], ignore_errors=True)
    context.user_data["shift"] = 0.0
    context.user_data["last_style"] = None

    status = await msg.reply_text("Sun raha hoon... 🎧")
    d = os.path.join(WORK, f"{msg.chat_id}_{msg.message_id}")
    try:
        os.makedirs(d, exist_ok=True)
        src = os.path.join(d, "input")
        tg_file = await media.get_file()
        await tg_file.download_to_drive(src)

        w, h, dur = await asyncio.to_thread(probe, src)
        track, offset = await identify(src, dur, d)
        if not track:
            await status.edit_text("Song nahi mila 😕 (clean audio wala clip try karo)")
            shutil.rmtree(d, ignore_errors=True)
            return

        title, artist = track.get("title"), track.get("subtitle")
        if w == 0:
            await status.edit_text(f"🎵 {title}\n👤 {artist}\n\nLyrics video ke liye audio nahi, video bhejo.")
            shutil.rmtree(d, ignore_errors=True)
            return

        await status.edit_text(f"🎵 {title} - {artist}\nLyrics dhundh raha hoon...")
        lines = await asyncio.to_thread(fetch_lyrics, title, artist)

        words = None
        if GROQ_KEY:
            await status.edit_text(f"🎵 {title} - {artist}\nAudio sun ke timing nikal raha hoon... 🧠")
            try:
                full = os.path.join(d, "full.mp3")
                await asyncio.to_thread(extract_full_audio, src, full)
                words = await asyncio.to_thread(whisper_words, full)
                print("whisper words:", len(words))
            except Exception:
                print("whisper error:\n", traceback.format_exc())

        events, source = build_best_events(lines, offset, words)
        if not events:
            await status.edit_text(f"🎵 {title} - {artist}\n\nLyrics nahi mile 😕")
            shutil.rmtree(d, ignore_errors=True)
            return

        context.user_data["job"] = dict(
            dir=d, title=title, artist=artist, events=events,
            w=w, h=h, dur=dur, lock=asyncio.Lock(),
        )
        await status.edit_text(
            f"🎵 {title}\n👤 {artist}\n{SOURCE_LABELS[source]}\n\nLyrics style chuno:",
            reply_markup=keyboard(nudge=False),
        )
    except Exception:
        print("handle_media error:\n", traceback.format_exc())
        await status.edit_text("Kuch gadbad ho gayi, dobara try karo.")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    print("callback:", q.data, "from", q.from_user.id)

    action, _, arg = q.data.partition(":")
    job = context.user_data.get("job")
    if not job or not os.path.exists(job["dir"]):
        await q.message.reply_text("Pehle video bhejo.")
        return

    if action == "style":
        context.user_data["last_style"] = arg
    elif action == "nudge":
        if not context.user_data.get("last_style"):
            await q.message.reply_text("Pehle koi style chuno.")
            return
        context.user_data["shift"] = round(context.user_data.get("shift", 0.0) + float(arg), 2)

    style = context.user_data["last_style"]
    shift = context.user_data.get("shift", 0.0)

    async with job["lock"]:
        status = await q.message.reply_text(f"{STYLE_LABELS[style]} style mein bana raha hoon... ⏳")
        try:
            out = await asyncio.to_thread(render, job, style, shift)
            if os.path.getsize(out) > 50 * 1024 * 1024:
                await status.edit_text("Output 50MB se bada ho gaya, chhota clip try karo.")
                return
            with open(out, "rb") as f:
                await q.message.reply_video(
                    video=f,
                    caption=f"{job['title']} - {job['artist']}\n⏱ shift: {shift}s",
                    reply_markup=keyboard(),
                    supports_streaming=True, read_timeout=120, write_timeout=120,
                )
            await status.delete()
        except ValueError:
            await status.edit_text("Is video ke time pe koi lyric line nahi aayi. Lyrics jaldi/der se button try karo.")
        except Exception as e:
            print("Render error:", e)
            if getattr(e, "stderr", None):
                print(e.stderr.decode(errors="ignore")[-1500:])
            await status.edit_text("Video banane mein error aaya.")


async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    print("".join(traceback.format_exception(None, context.error, context.error.__traceback__)))


def main():
    if not TOKEN:
        raise SystemExit("BOT_TOKEN env var set nahi hai")
    app = ApplicationBuilder().token(TOKEN).concurrent_updates(True).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("ping", ping))
    app.add_handler(CallbackQueryHandler(on_button, pattern=r"^(style|nudge):"))
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.AUDIO | filters.VOICE | filters.VIDEO_NOTE, handle_media
    ))
    app.add_error_handler(on_error)
    print(f"Bot starting on {socket.gethostname()} (pid {os.getpid()}) | whisper={'on' if GROQ_KEY else 'off'}")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
