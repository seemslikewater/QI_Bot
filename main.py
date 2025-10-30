import os
import json
import asyncio
from datetime import datetime, date, time, timedelta
from pathlib import Path

import discord
from dotenv import load_dotenv

try:
    # Python 3.9+
    from zoneinfo import ZoneInfo
except ImportError:
    # Fallback if not available (but please use Python ≥3.9)
    from backports.zoneinfo import ZoneInfo  # type: ignore

# ---------- Load environment ----------
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHANNEL_ID = int(os.getenv("TARGET_CHANNEL_ID", "0"))
TIMEZONE = os.getenv("TIMEZONE", "Europe/Zurich")
CYCLE_START_DATE_STR = os.getenv("CYCLE_START_DATE", "2025-10-16")  # must be a Thursday for Day 1
CYCLE_LENGTH = int(os.getenv("CYCLE_LENGTH", "14"))
SCHEDULE_FILE = os.getenv("SCHEDULE_FILE", "messages.json")
SEND_MISSED_WITHIN_MINUTES = int(os.getenv("SEND_MISSED_WITHIN_MINUTES", "10"))

if not DISCORD_TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in .env")
if CHANNEL_ID == 0:
    raise RuntimeError("Missing TARGET_CHANNEL_ID in .env (enable Developer Mode and copy the ID)")

TZ = ZoneInfo(TIMEZONE)
CYCLE_START_DATE = date.fromisoformat(CYCLE_START_DATE_STR)

# ---------- Discord client ----------
intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# ---------- Schedule state ----------
schedule_data = {"days": {}}
schedule_mtime = None
sent_cache = set()  # keys like "YYYY-MM-DD|HH:MM|index"
current_date_str = None

# ---------- Helpers ----------
def load_schedule_if_changed(force=False):
    global schedule_data, schedule_mtime
    p = Path(SCHEDULE_FILE)
    if not p.exists():
        # Create a minimal default if missing
        schedule_data = {"days": {}}
        schedule_mtime = None
        print(f"[schedule] {SCHEDULE_FILE} not found; using empty schedule.")
        return

    mtime = p.stat().st_mtime
    if force or schedule_mtime != mtime:
        with p.open("r", encoding="utf-8") as f:
            schedule_data = json.load(f)
        schedule_mtime = mtime
        print(f"[schedule] Loaded {SCHEDULE_FILE} (mtime changed).")

def cycle_day_for(d: date) -> int:
    delta = (d - CYCLE_START_DATE).days
    # allow negative dates; python % yields positive remainder automatically
    return (delta % CYCLE_LENGTH) + 1

def get_events_for_day(day_number: int):
    days = schedule_data.get("days", {})
    events = days.get(str(day_number), [])
    # Normalize and sort by time
    def parse_hhmm(hhmm: str) -> time:
        return time.fromisoformat(hhmm)
    events_sorted = sorted(events, key=lambda e: parse_hhmm(e["time"]))
    return events_sorted

async def ensure_channel():
    ch = client.get_channel(CHANNEL_ID)
    if ch is None:
        ch = await client.fetch_channel(CHANNEL_ID)
    return ch

async def send_event(channel: discord.abc.Messageable, when_dt: datetime, event: dict, idx: int):
    text = event.get("text", "").strip()
    img_field = event.get("image", None)

    files = []
    if img_field:
        if isinstance(img_field, list):
            for p in img_field:
                fp = Path(p)
                if fp.exists():
                    files.append(discord.File(fp))
                else:
                    print(f"[send] Image not found: {fp}")
        else:
            fp = Path(img_field)
            if fp.exists():
                files.append(discord.File(fp))
            else:
                print(f"[send] Image not found: {fp}")

    key = f"{when_dt.date().isoformat()}|{when_dt.strftime('%H:%M')}|{idx}"
    if key in sent_cache:
        return  # already sent

    try:
        if files:
            await channel.send(content=text or None, files=files)
        else:
            await channel.send(content=text or "(no text)")
        sent_cache.add(key)
        print(f"[send] ✅ Sent {key}")
    except Exception as e:
        print(f"[send] ❌ Failed to send {key}: {e}")

async def send_preview(channel: discord.abc.Messageable, event: dict):
    """Send an event immediately without touching the sent_cache."""
    text = event.get("text", "").strip()
    img_field = event.get("image", None)

    files = []
    if img_field:
        if isinstance(img_field, list):
            for p in img_field:
                fp = Path(p)
                if fp.exists():
                    files.append(discord.File(fp))
                else:
                    print(f"[preview] Image not found: {fp}")
        else:
            fp = Path(img_field)
            if fp.exists():
                files.append(discord.File(fp))
            else:
                print(f"[preview] Image not found: {fp}")

    # Add a small marker so it’s clear this was manual
    header = "*(Preview send)*\n" if text else "*(Preview send — no text)*"
    try:
        if files:
            await channel.send(content=(header + text) if text else header, files=files)
        else:
            await channel.send(content=(header + text) if text else header)
        print(f"[preview] ✅ Sent preview")
    except Exception as e:
        print(f"[preview] ❌ Failed to send preview: {e}")

# ---------- Scheduler loop ----------
async def scheduler_loop():
    global current_date_str, sent_cache

    await client.wait_until_ready()
    channel = await ensure_channel()
    print(f"[init] Bot ready. Posting to #{getattr(channel, 'name', channel.id)}")

    load_schedule_if_changed(force=True)

    while not client.is_closed():
        try:
            # Reload schedule if file changed
            load_schedule_if_changed(force=False)

            now = datetime.now(TZ)
            today = now.date()
            today_str = today.isoformat()

            # Reset daily cache at local midnight
            if current_date_str != today_str:
                sent_cache = set()
                current_date_str = today_str
                print(f"[day] New day {today_str}. Cycle day = {cycle_day_for(today)}")

            # Build today's events
            day_num = cycle_day_for(today)
            events = get_events_for_day(day_num)

            for idx, ev in enumerate(events):
                hhmm = ev.get("time", "00:00")
                try:
                    hh, mm = map(int, hhmm.split(":"))
                except Exception:
                    print(f"[warn] Bad time format '{hhmm}' in event {idx} for day {day_num}")
                    continue

                scheduled = datetime(today.year, today.month, today.day, hh, mm, tzinfo=TZ)

                # Only send if: not yet sent, time passed, and within grace window
                if now >= scheduled:
                    age = now - scheduled
                    if age <= timedelta(minutes=SEND_MISSED_WITHIN_MINUTES):
                        await send_event(channel, scheduled, ev, idx)

            # Sleep a bit
            await asyncio.sleep(30)
        except Exception as e:
            # Never die silently
            print(f"[loop] Error: {e}")
            await asyncio.sleep(5)

# ---------- Discord hooks ----------
@client.event
async def on_ready():
    # Start the scheduler background task
    client.loop.create_task(scheduler_loop())

@client.event
async def on_message(message: discord.Message):
    # Ignore the bot's own messages
    if message.author == client.user:
        return

    ALLOWED_CHANNELS = {1432327080749568000, 1433087490587230349}
    if message.channel.id not in ALLOWED_CHANNELS:
        return

    content = message.content.strip().lower()

    # %today -> current cycle day + all scheduled times for today
    if content == "%today":
        load_schedule_if_changed(force=False)
        now = datetime.now(TZ)
        today = now.date()
        day_num = cycle_day_for(today)
        events = get_events_for_day(day_num)

        if not events:
            await message.channel.send(f"**Today: Day {day_num}** — no messages scheduled.")
            return

        # Collect & sort times
        times = sorted(ev.get("time", "??:??") for ev in events)
        formatted = "\n".join(f"• {t} Uhr" for t in times)

        await message.channel.send(f"**Today: Day {day_num}**\n__Scheduled:__\n{formatted}")
        return

    # %preview d n  -> send the n-th message of day d immediately (preview; does not affect schedule)
    if message.content.strip().lower().startswith("%preview"):
        parts = message.content.strip().split()
        if len(parts) != 3:
            await message.channel.send("Usage: `%send <day> <n>` e.g. `%preview 1 2`")
            return

        try:
            d = int(parts[1])
            n = int(parts[2])
        except ValueError:
            await message.channel.send("Day and index must be integers. Example: `%preview 1 2`")
            return

        # Make sure we have the latest file
        load_schedule_if_changed(force=False)

        events = get_events_for_day(d)
        if not events:
            await message.channel.send(f"No events configured for **Day {d}**.")
            return

        if n < 1 or n > len(events):
            await message.channel.send(
                f"Day {d} has **{len(events)}** event(s). Index **{n}** is out of range."
            )
            return

        ev = events[n - 1]
        hhmm = ev.get("time", "??:??")
        preview_label = f"Sending Day **{d}** – event **#{n}** (scheduled {hhmm})…"
        await message.channel.send(preview_label)
        await send_preview(message.channel, ev)
        return

    # %alldays -> list all days and their scheduled message times
    if content == "%alldays":
        load_schedule_if_changed(force=False)
        days = schedule_data.get("days", {})
        if not days:
            await message.channel.send("No schedule data found.")
            return

        output_lines = []
        for d in sorted(days.keys(), key=lambda x: int(x)):
            events = days[d]
            if not events:
                continue
            times = [ev.get("time", "??:??") for ev in events]
            formatted_times = "\n".join([f"• {t} Uhr" for t in times])
            output_lines.append(f"**Day {d}:**\n{formatted_times}")

        final_msg = "\n\n".join(output_lines)
        await message.channel.send(final_msg if final_msg else "No messages scheduled.")
        return

# ---------- Run ----------
if __name__ == "__main__":
    client.run(DISCORD_TOKEN)
