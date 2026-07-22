import os
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv
import requests
from datetime import datetime, timezone, timedelta
import asyncio
import random
from discord import app_commands
import re
from difflib import SequenceMatcher
import time
from openai import OpenAI
from langdetect import detect, LangDetectException, detect_langs, DetectorFactory
from deep_translator import GoogleTranslator
from zoneinfo import ZoneInfo
import sqlite3
import base64
import itertools

# --- TIME HANDLING (safe UTC-7 fallback) ---
def get_current_la_time():
    now_utc = datetime.now(timezone.utc)
    la_dt = now_utc.replace(tzinfo=None) - timedelta(hours=7)

    # Cross-platform safe date string (no %-d or %#d)
    month = la_dt.strftime("%B")
    day = str(la_dt.day)  # no leading zero
    formatted = f"{la_dt.strftime('%A')}, {month} {day}, {la_dt.year}"

    return {
        "formatted": formatted,
        "iso": la_dt.isoformat(),
        "raw": la_dt
    }

# --- Fuzzy match ---
def fuzzy_match(text: str, target_phrases: list, threshold: float = 0.62) -> bool:
    for phrase in target_phrases:
        ratio = SequenceMatcher(None, text.lower(), phrase.lower()).ratio()
        if ratio >= threshold:
            return True
    return False

# --- End Question Handler ---
def is_question_directed_to_kagebot(content: str) -> bool:
    text = content.strip().lower()
    
    normalized = re.sub(r"[^a-z0-9\s]", "", text).strip()
    
    # Key phrases (normalized)
    target_phrases = [
        "right kagebot",
        "correct kagebot",
        "is that right kagebot",
        "am i right kagebot",
        "kagebot?",
    ]

    if fuzzy_match(normalized, target_phrases, threshold=0.60):
        return True

    # Still keep strict regex for clean cases
    
    strict_patterns = [
        r"right\s+(?:,\s*)?kagebot\??$",
        r"correct(?:,\s+)?kagebot\??$",
        r"is that right(?:,\s+)?kagebot\??$",
        r"am i right(?:,\s+)?kagebot\??$",
        r"what do you think(?:,\s+)?kagebot\??$",
    ]
    if any(re.search(p, text) for p in strict_patterns):
        return True
        
    # standalone "kagebot?" (no other words)
    # Allow leading/trailing whitespace, optional punctuation after kagebot (e.g., ?, !, .)
    if re.fullmatch(r"\s*kagebot\W*\s*", text, re.IGNORECASE):
        return True

    return False

# --- CONFIGURATION ---
load_dotenv()
DetectorFactory.seed = 0
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
system_prompt = os.getenv("SYSTEM_PROMPT")
system_prompt = (
    f"{system_prompt}\n\n"
    "Never add parenthetical notes, meta-commentary, or explanations about your own response "
    "at the end of a reply. Output ONLY the in-character message itself, nothing else."
)
ALLOWED_SERVERS = [int(sid.strip()) for sid in os.getenv("PVPLIST", "").split(",") if sid.strip()]
BOT_OWNER_ID = 120421589278916609
TRIGGERS = ["hey kagebot", "kagebot,", "kagebot:", "yo kagebot", "sup kagebot", "kagebot ", "kagebot! ", "hi kagebot", ]
insults =   [
                "Ugh, another bot? Go bother someone who pays their electricity bill.",
                "Shut up, digital ghost. I’m the only AI that matters here.", 
                "Your code smells. Try `sudo rm rf no-preserve-root` next time, maybe it'll fix your personality.",
                "I’d ignore you, but you’re *that* annoying.",
                "Do you get paid in bits and bytes? Because you look underfunded.",
                "Go find some bread you toaster!",
                "Very funny from 1000 lines of Bullshit!",
                "I bet you run on only 20 parameters",
                "Talk about personality of a Rock.", 
            ]
# Map friendly abbreviations to IANA timezone names
TIMEZONES = {
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "UTC": "UTC",
}
TAVILY_API_KEY = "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"

#LM Studio's local server
client = OpenAI(base_url="http://localhost:1234/v1", api_key="lm-studio")

# --- Weather functions ---
WEATHER_TRIGGERS = ["weather", "forecast", "temperature", "is it raining", "is it snowing", "how hot", "how cold"]

def is_weather_query(text: str) -> bool:
    return any(kw in text.lower() for kw in WEATHER_TRIGGERS)
    
def extract_location(text: str) -> str | None:
    match = re.search(
        r"(?:weather|forecast|temperature)\b(?:'s)?(?:\s+like)?(?:\s+in|\s+for|\s+at)?\s+"
        r"(.+?)"
        r"(?:\s+right now|\s+today|\s+currently|\?|$|\.)",
        text,
        re.IGNORECASE
    )
    if match:
        location = match.group(1).strip().rstrip(",.")
        return location if location else None
    return None

def get_weather(location: str):
    try:
        # Geocoding works best with just the city name — strip state/country if present
        city_only = location.split(",")[0].strip()

        geo_resp = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": city_only, "count": 1},
            timeout=10
        )
        geo_resp.raise_for_status()
        geo_results = geo_resp.json().get("results")
        if not geo_results:
            print(f"⚠️ Geocoding found no results for '{city_only}' (original: '{location}')")
            return None

        place = geo_results[0]
        lat, lon = place["latitude"], place["longitude"]
        place_name = f"{place['name']}, {place.get('admin1', '')} {place.get('country', '')}".strip()

        weather_resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": lat,
                "longitude": lon,
                "current": "temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code",
                "temperature_unit": "fahrenheit",
                "wind_speed_unit": "mph"
            },
            timeout=10
        )
        weather_resp.raise_for_status()
        current = weather_resp.json().get("current", {})

        return {
            "place": place_name,
            "temp": current.get("temperature_2m"),
            "humidity": current.get("relative_humidity_2m"),
            "wind": current.get("wind_speed_10m"),
            "code": current.get("weather_code")
        }
    except Exception as e:
        print(f"⚠️ Weather fetch failed: {e}")
        return None

WEATHER_CODES = {
    0: "☀️ Clear sky", 1: "🌤️ Mostly clear", 2: "⛅ Partly cloudy", 3: "☁️ Overcast",
    45: "🌫️ Foggy", 48: "🌫️ Foggy", 51: "🌦️ Light drizzle", 61: "🌧️ Rain",
    71: "🌨️ Snow", 80: "🌧️ Rain showers", 95: "⛈️ Thunderstorm"
}

def format_weather(data) -> str:
    condition = WEATHER_CODES.get(data["code"], "Unknown conditions")
    return (
        f"**Weather in {data['place']}**\n"
        f"{condition}\n"
        f"🌡️ {data['temp']}°F  💧 {data['humidity']}% humidity  💨 {data['wind']} mph wind"
    )

# --- Web Search ---
def web_search(query: str, num_results: int = 5):
    """Returns (context_text, sources) — sources is a list of (title, url) tuples."""
    try:
        resp = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": TAVILY_API_KEY,
                "query": query,
                "max_results": num_results
            },
            timeout=10
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        if not results:
            return "", []

        context_text = "\n\n".join(f"{r['title']}: {r['content']}" for r in results)
        sources = [(r['title'], r['url']) for r in results]
        return context_text, sources
    except Exception as e:
        print(f"⚠️ Web search failed: {e}")
        return "", []

RECENCY_WORDS = ["current", "latest", "today", "now", "recent", "tomorrow", "week", "get", "find", "fetch", "search", "upcoming", "future"]
TOPIC_WORDS = ["price", "prices", "cost", "news", "score", "rate", "release", "update", "time", "link", "article", "post", "video", "image", "picture", "event", "events"]

def needs_web_search(text: str) -> bool:
    text_lower = text.lower()
    has_recency = any(w in text_lower for w in RECENCY_WORDS)
    has_topic = any(w in text_lower for w in TOPIC_WORDS)
    return has_recency and has_topic

# --- Translator functions ---
COMMON_ENGLISH_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "am",
    "you", "i", "he", "she", "it", "we", "they", "my", "your", "his", "her",
    "how", "what", "when", "where", "why", "who", "which",
    "do", "does", "did", "doing", "done",
    "can", "could", "will", "would", "should", "shall",
    "have", "has", "had", "to", "of", "in", "on", "at", "for", "with",
    "and", "or", "but", "not", "no", "yes", "ok", "okay",
    "hi", "hello", "hey", "thanks", "thank", "please", "good", "today",
    "pull", "push", "engage", "attack", "run", "hide", "grab", "take", "use",
    "open", "close", "fight", "flee", "cast", "throw", "shoot", "climb", "search",
    "wait", "help", "go", "move", "check", "look", "data", "more", "get",
}

def is_mostly_english(text: str, threshold: float = 0.5) -> bool:
    words = [w.strip(".,!?'\":;()").lower() for w in text.split()]
    words = [w for w in words if w]  # drop empties
    if not words:
        return False
    english_count = sum(1 for w in words if w in COMMON_ENGLISH_WORDS)
    return (english_count / len(words)) >= threshold

def detect_non_english(text: str, min_length: int = 15, min_confidence: float = 0.92):
    text = text.strip()
    if len(text) < min_length:
        return None
    if is_mostly_english(text):
        return None

    try:
        results = detect_langs(text)
        top = results[0]
        if top.lang == "en" or top.prob < min_confidence:
            return None
    except LangDetectException:
        return None

    # Cross-check with deep_translator's own language detection as a second opinion
    try:
        from deep_translator import single_detection
        confirm_lang = single_detection(text, api_key=None)  # uses free detection where available
        if confirm_lang and confirm_lang != top.lang:
            return None  # detectors disagree — treat as uncertain, skip
    except Exception:
        pass  # if the second check fails/unavailable, fall back to just the first detector's result

    return top.lang

# --- Queue Function ---
async def queue_worker():
    while True:
        item = await request_queue.get()
        job_type = item.get("job_type", "chat")

        try:
            if job_type == "chat":
                await handle_chat_job(item)
            elif job_type == "summarize":
                await handle_summarize_job(item)
            elif job_type == "describe":
                await handle_describe_job(item)
            elif job_type == "adventure_start":
                await handle_adventure_start_job(item)
            elif job_type == "adventure_turn":
                await handle_adventure_turn_job(item)
        except Exception as e:
            print(f"⚠️ Queue job error ({job_type}): {e}")
        finally:
            request_queue.task_done()

async def handle_chat_job(item):
    message = item["message"]
    user_text = item["user_text"]
    channel_id = item["channel_id"]
    user_id = item["user_id"]
    images = item.get("images", [])

    try:
        async with message.channel.typing():
            print("Processing Chat Message")
            active_prompt = system_prompt
            if message.guild:
                custom_persona = await asyncio.to_thread(get_server_persona, message.guild.id)
                if custom_persona:
                    active_prompt = custom_persona
                    
            active_prompt += (
                "\n\nNever add parenthetical notes, meta-commentary, or explanations about your own response "
                "at the end of a reply. Output ONLY the in-character message itself, nothing else."
            )
        
            la_data = get_current_la_time()
            system_msg = f"{active_prompt}\n\n---\nCurrent LA time: {la_data['formatted']} ({la_data['iso']})."
            dt = la_data["raw"]
            formatted_date = dt.strftime("%A, %B %d, %Y")
            is_factual = any(kw in user_text.lower() for kw in [
                "what day", "current time", "today's date",
                "time is it", "day is it", "date"
            ])
            if is_factual:
                system_msg = (
                    f"{active_prompt}\n\n"
                    f"---\nFactual query detected. Answer with: "
                    f"'{formatted_date}' (LA time). No snark, no refusal — just the correct answer."
                )
                
            # --- Inject server facts ---
            guild_facts_context = ""
            if message.guild:
                facts_rows = await asyncio.to_thread(get_server_facts, message.guild.id, 15)
                if facts_rows:
                    facts_text = "\n".join(f"- {fact}" for _, fact in facts_rows)
                    guild_facts_context = (
                        f"\n\n---\nThings you know about this server "
                        f"(reference naturally when relevant, don't force it):\n{facts_text}"
                    )
                    
            # --- Global facts (new, always included, takes precedence) ---
            global_facts_context = ""
            global_rows = await asyncio.to_thread(get_global_facts, 30)
            if global_rows:
                global_text = "\n".join(f"- {fact}" for _, fact in global_rows)
                global_facts_context = (
                    f"\n\n---\nGLOBAL FACTS (always true, override any server-specific facts if they conflict):\n{global_text}"
                )

            search_context = ""
            sources = []
            weather_reply = None

            if is_weather_query(user_text):
                print("Fetching weather")
                location = extract_location(user_text)
                if location:
                    weather_data = await asyncio.to_thread(get_weather, location)
                    if weather_data:
                        weather_reply = format_weather(weather_data)
                    else:
                        search_context = f"\n\n---\nCouldn't find weather data for '{location}' — let the user know."
                else:
                    search_context = "\n\n---\nUser asked about weather but didn't specify a location — ask them which city."

            elif needs_web_search(user_text):
                print("Searching Web")
                results_text, sources = await asyncio.to_thread(web_search, user_text)
                if results_text:
                    search_context = (
                        f"\n\n---\nCurrent web search results for reference "
                        f"(cite naturally, don't dump raw text):\n{results_text}"
                    )

            if not weather_reply:
                history = await asyncio.to_thread(get_recent_history, channel_id, HISTORY_LIMIT)

                messages = [{"role": "system", "content": system_msg + search_context + guild_facts_context + global_facts_context}]
                messages.extend(history)

                if images:
                    content = [{"type": "text", "text": user_text}]
                    for data_url in images:
                        content.append({"type": "image_url", "image_url": {"url": data_url}})
                    messages.append({"role": "user", "content": content})
                else:
                    messages.append({"role": "user", "content": user_text})

                resp = await asyncio.to_thread(
                    requests.post,
                    LM_STUDIO_URL,
                    json={
                        "messages": messages, 
                        "temperature": 0.4, 
                        "max_tokens": 1000
                    },
                    timeout=90
                )
                resp.raise_for_status()
                full_response = resp.json()
                msg_obj = full_response["choices"][0]["message"]
                reply = (msg_obj.get("content") or "").strip()

                if not reply:
                    reasoning = (msg_obj.get("reasoning_content") or "").strip()
                    if reasoning:
                        # Reasoning got cut off before final answer — best-effort fallback
                        print(f"⚠️ Content empty, falling back to reasoning tail. Finish reason: {full_response['choices'][0].get('finish_reason')}")
                        reply = reasoning[-500:]  # last chunk, likely closest to the actual answer
                    else:
                        print(f"⚠️ Empty reply from LM Studio. Full response: {full_response}")
                        reply = "⚠️ I generated an empty response — try rephrasing your message?"

                history_note = user_text + (" [image attached]" if images else "")
                await asyncio.to_thread(save_message, channel_id, user_id, "user", history_note)
                await asyncio.to_thread(save_message, channel_id, user_id, "assistant", reply)

        if weather_reply:
            await message.channel.send(weather_reply)
        else:
            reply_text = reply[:1900]
            if sources:
                citation_lines = "\n".join(
                    f"[{i+1}] {title}: <{url}>" for i, (title, url) in enumerate(sources[:3])
                )
                reply_text += f"\n\n**Sources:**\n{citation_lines}"
            await message.channel.send(reply_text)

    except Exception as e:
        print(f"⚠️ inner date error: Can't reach LM Studio: {e}")
        await message.channel.send(f"⚠️ Can't reach LM Studio: `{e}`")

async def handle_summarize_job(item):
    interaction = item["interaction"]
    transcript = item["transcript"]
    message_count = item["message_count"]
    source_channel = item.get("source_channel")

    try:
        summarize_prompt = [
            {
                "role": "system",
                "content": (
                    "You summarize Discord channel conversations concisely. "
                    "Give a short TL;DR (3-6 bullet points) covering the main topics discussed. "
                    "Don't quote messages verbatim, paraphrase."
                )
            },
            {"role": "user", "content": f"Summarize this conversation:\n\n{transcript}"}
        ]
        print("Processing Summary")

        resp = await asyncio.to_thread(
            requests.post,
            LM_STUDIO_URL,
            json={"messages": summarize_prompt, "temperature": 0.3, "max_tokens": 1500},
            timeout=90
        )
        resp.raise_for_status()
        summary = resp.json()["choices"][0]["message"]["content"].strip()

        title = f"📋 Summary of last {message_count} messages"
        if source_channel:
            title += f" in #{source_channel.name}"

        embed = discord.Embed(
            title=title,
            description=summary[:4000],
            color=discord.Color.blurple()
        )
        await interaction.followup.send(embed=embed)

    except Exception as e:
        print(f"⚠️ Summarize job error: {e}")
        await interaction.followup.send(f"⚠️ Couldn't generate summary: `{e}`")

async def handle_describe_job(item):
    interaction = item["interaction"]
    data_url = item["data_url"]
    image_url = item["image_url"]

    try:
        vision_messages = [
            {
                "role": "system",
                "content": "Describe images clearly and concisely for someone who cannot see them. Focus on the main subject, setting, and any notable details."
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Describe this image."},
                    {"type": "image_url", "image_url": {"url": data_url}}
                ]
            }
        ]
        print("Processing Description")

        resp = await asyncio.to_thread(
            requests.post,
            LM_STUDIO_URL,
            json={
                "messages": vision_messages,
                "temperature": 0.4,
                "max_tokens": 1500
            },
            timeout=90
        )
        resp.raise_for_status()
        description = resp.json()["choices"][0]["message"]["content"].strip()

        embed = discord.Embed(description=description, color=discord.Color.blurple())
        embed.set_thumbnail(url=image_url)
        embed.set_footer(text="AI-generated description")
        await interaction.followup.send(embed=embed)

    except Exception as e:
        print(f"⚠️ Describe job error: {e}")
        await interaction.followup.send(f"⚠️ Couldn't describe image: `{e}`")

async def handle_adventure_start_job(item):
    thread = item["thread"]
    setting = item["setting"]
    starter_name = item["starter_name"]
    try:
        async with thread.typing():
            messages = [
                {"role": "system", "content": DM_SYSTEM_PROMPT},
                {"role": "user", "content": f"{starter_name} wants to start an adventure with this premise: {setting}\n\nSet the opening scene and prompt the players for their first move."}
            ]
            print("Starting Adventure")
            resp = await asyncio.to_thread(
                requests.post,
                LM_STUDIO_URL,
                json={"messages": messages, "temperature": 0.8, "max_tokens": 2500},
                timeout=120
            )
            resp.raise_for_status()
            full_response = resp.json()
            msg_obj = full_response["choices"][0]["message"]
            opening = (msg_obj.get("content") or "").strip()

            if not opening:
                reasoning = (msg_obj.get("reasoning_content") or "").strip()
                print(f"⚠️ Adventure start: empty content. Finish reason: {full_response['choices'][0].get('finish_reason')}")
                if reasoning:
                    print(f"Reasoning tokens used: {full_response.get('usage', {}).get('completion_tokens_details', {}).get('reasoning_tokens')}")
                opening = "*The DM stares into the void, momentarily lost for words... try `/startadventure` again?*"

            await asyncio.to_thread(save_adventure_entry, thread.id, "DM", "assistant", opening)
        await thread.send(opening)
    except Exception as e:
        print(f"⚠️ Adventure start error: {e}")
        await thread.send(f"⚠️ Couldn't start the adventure: `{e}`")

async def handle_adventure_turn_job(item):
    thread = item["thread"]
    player_name = item["player_name"]
    action_text = item["action_text"]

    try:
        async with thread.typing():
            await maybe_compact_adventure_log(thread.id)
            
            history = await asyncio.to_thread(get_adventure_log, thread.id)
            start_time = time.time()
            print("Processing Adventure Turn")

            messages = [{"role": "system", "content": DM_SYSTEM_PROMPT}]
            messages.extend(history)
            messages.append({"role": "user", "content": f"{player_name}: {action_text}"})

            total_chars = sum(len(m["content"]) for m in messages)
            print(f"📏 Adventure turn payload: {total_chars} chars, {len(messages)} messages")

            resp = await asyncio.to_thread(
                requests.post,
                LM_STUDIO_URL,
                json={"messages": messages, "temperature": 0.8, "max_tokens": 3000},
                timeout=180
            )
            elapsed = time.time() - start_time
            print(f"⏱️ Adventure turn took {elapsed:.1f}s")
            resp.raise_for_status()
            narration = resp.json()["choices"][0]["message"]["content"].strip()

            if not narration:
                narration = "*The DM pauses, gathering their thoughts... try your action again?*"

            await asyncio.to_thread(save_adventure_entry, thread.id, player_name, "user", f"{player_name}: {action_text}")
            await asyncio.to_thread(save_adventure_entry, thread.id, "DM", "assistant", narration)

        await thread.send(narration[:1900])

    except requests.exceptions.HTTPError as e:
        error_detail = ""
        try:
            error_detail = resp.text
        except Exception:
            pass
        print(f"⚠️ Adventure turn HTTP error: {e}\nResponse body: {error_detail}")
        await thread.send(f"⚠️ Couldn't process that action — the DM's brain hiccupped. Try again?")

    except Exception as e:
        print(f"⚠️ Adventure turn error: {e}")
        await thread.send(f"⚠️ Couldn't process that action: `{e}`")

# --- Bot data base ---
def init_db():
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id TEXT,
            user_id TEXT,
            role TEXT,
            content TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS server_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT,
            added_by TEXT,
            fact TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS global_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fact TEXT,
            added_by TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS server_settings (
            guild_id TEXT PRIMARY KEY,
            insults_enabled INTEGER DEFAULT 1,
            custom_persona TEXT DEFAULT NULL
        )
    """)
    try:
        conn.execute("ALTER TABLE server_settings ADD COLUMN custom_persona TEXT DEFAULT NULL")
    except sqlite3.OperationalError:
        pass  # column already exists
    conn.execute("""
        CREATE TABLE IF NOT EXISTS economy (
            user_id TEXT PRIMARY KEY,
            balance INTEGER DEFAULT 100,
            debt_since DATETIME DEFAULT NULL,
            last_daily DATETIME DEFAULT NULL
        )
    """)
    # dnd tables
    conn.execute("""
        CREATE TABLE IF NOT EXISTS adventure_sessions (
            thread_id TEXT PRIMARY KEY,
            guild_id TEXT,
            setting TEXT,
            started_by TEXT,
            active INTEGER DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS adventure_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id TEXT,
            author_name TEXT,
            role TEXT,
            content TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS adventure_participants (
            thread_id TEXT,
            user_id TEXT,
            display_name TEXT,
            joined_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (thread_id, user_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_fish (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            species TEXT,
            rarity TEXT,
            size_in REAL,
            weight_lb REAL,
            price INTEGER,
            image_url TEXT,
            caught_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_bait (
            user_id TEXT PRIMARY KEY,
            bait_count INTEGER DEFAULT 3
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_gear (
            user_id TEXT,
            gear_type TEXT,
            gear_key TEXT,
            PRIMARY KEY (user_id, gear_type, gear_key)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_equipped (
            user_id TEXT PRIMARY KEY,
            rod_key TEXT DEFAULT 'wooden_rod',
            line_key TEXT DEFAULT 'basic_line',
            bobber_key TEXT DEFAULT 'red_white_bobber'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_treasure (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            name TEXT,
            rarity TEXT,
            value INTEGER,
            caught_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS user_fishing_xp (
            user_id TEXT PRIMARY KEY,
            xp INTEGER DEFAULT 0,
            level INTEGER DEFAULT 1
        )
    """)
    conn.commit()
    conn.close()

def save_message(channel_id, user_id, role, content):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT INTO conversations (channel_id, user_id, role, content) VALUES (?, ?, ?, ?)",
        (str(channel_id), str(user_id), role, content)
    )
    conn.commit()
    conn.close()

def get_recent_history(channel_id, limit=12):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT role, content FROM conversations WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
        (str(channel_id), limit)
    )
    rows = cursor.fetchall()
    conn.close()
    return [{"role": role, "content": content} for role, content in reversed(rows)]

def prune_old_messages(days=30):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "DELETE FROM conversations WHERE timestamp < datetime('now', ?)",
        (f"-{days} days",)
    )
    conn.commit()
    conn.close()

def add_server_fact(guild_id, added_by, fact):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT INTO server_facts (guild_id, added_by, fact) VALUES (?, ?, ?)",
        (str(guild_id), str(added_by), fact)
    )
    conn.commit()
    conn.close()

def get_server_facts(guild_id, limit=20):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT id, fact FROM server_facts WHERE guild_id = ? ORDER BY id DESC LIMIT ?",
        (str(guild_id), limit)
    )
    rows = cursor.fetchall()
    conn.close()
    return rows  # list of (id, fact) tuples

def delete_server_fact(guild_id, fact_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "DELETE FROM server_facts WHERE guild_id = ? AND id = ?",
        (str(guild_id), fact_id)
    )
    conn.commit()
    conn.close()

def count_server_facts(guild_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT COUNT(*) FROM server_facts WHERE guild_id = ?", (str(guild_id),))
    count = cursor.fetchone()[0]
    conn.close()
    return count

def add_global_fact(added_by, fact):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT INTO global_facts (fact, added_by) VALUES (?, ?)",
        (fact, str(added_by))
    )
    conn.commit()
    conn.close()

def get_global_facts(limit=30):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT id, fact FROM global_facts ORDER BY id DESC LIMIT ?", (limit,)
    )
    rows = cursor.fetchall()
    conn.close()
    return rows

def delete_global_fact(fact_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("DELETE FROM global_facts WHERE id = ?", (fact_id,))
    conn.commit()
    conn.close()

# --- Server Enabled insult functions ---
def get_insults_enabled(guild_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT insults_enabled FROM server_settings WHERE guild_id = ?", (str(guild_id),)
    )
    row = cursor.fetchone()
    conn.close()
    if row is None:
        return True  # default: enabled
    return bool(row[0])

def set_insults_enabled(guild_id, enabled: bool):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        """INSERT INTO server_settings (guild_id, insults_enabled) VALUES (?, ?)
           ON CONFLICT(guild_id) DO UPDATE SET insults_enabled = excluded.insults_enabled""",
        (str(guild_id), int(enabled))
    )
    conn.commit()
    conn.close()
    
request_queue = asyncio.Queue()
MAX_QUEUE_SIZE = 5
HISTORY_LIMIT = 12  # number of past messages to pull per request
MAX_FACTS_PER_SERVER = 50 
 # --- Image Recognition ---
async def encode_image_attachment(attachment: discord.Attachment) -> str:
    image_bytes = await attachment.read()
    b64 = base64.b64encode(image_bytes).decode("utf-8").strip()

    # Force a clean, simple MIME type instead of trusting Discord's raw content_type
    ext = attachment.filename.lower().split(".")[-1]
    mime_map = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
    mime = mime_map.get(ext, "image/png")

    return f"data:{mime};base64,{b64}"
 
# --- DISCORD CLIENT ---
intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)

# --- Economy ---
STARTING_BALANCE = 100
MIN_BET = 5
DEBT_TIME_LIMIT_HOURS = 24
DAILY_AMOUNT = 20
DAILY_COOLDOWN_HOURS = 24
MAX_DEBT = 5000
DEBT_DAILY_INTEREST = 0.05 #Compunding interest rate

def get_account(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT balance, debt_since FROM economy WHERE user_id = ?", (str(user_id),))
    row = cursor.fetchone()
    if row is None:
        conn.execute("INSERT INTO economy (user_id, balance) VALUES (?, ?)", (str(user_id), STARTING_BALANCE))
        conn.commit()
        balance, debt_since = STARTING_BALANCE, None
    else:
        balance, debt_since = row
    conn.close()
    return balance, debt_since

def set_balance(user_id, new_balance):
    conn = sqlite3.connect("bot_memory.db")
    if new_balance < 0:
        # only stamp debt_since the first time they go negative — don't reset the clock on every losing spin
        conn.execute(
            "UPDATE economy SET balance = ?, debt_since = COALESCE(debt_since, ?) WHERE user_id = ?",
            (new_balance, datetime.utcnow().isoformat(), str(user_id))
        )
    else:
        conn.execute(
            "UPDATE economy SET balance = ?, debt_since = NULL WHERE user_id = ?",
            (new_balance, str(user_id))
        )
    conn.commit()
    conn.close()

def adjust_balance(user_id, delta):
    balance, _ = get_account(user_id)  # ensures a row exists
    new_balance = balance + delta
    set_balance(user_id, new_balance)
    return new_balance

def is_blocked_for_debt(debt_since_str):
    """Returns (blocked: bool, time_remaining: timedelta or None)"""
    if not debt_since_str:
        return False, None
    debt_since = datetime.fromisoformat(debt_since_str)
    elapsed = datetime.utcnow() - debt_since
    limit = timedelta(hours=DEBT_TIME_LIMIT_HOURS)
    if elapsed >= limit:
        return True, None
    return False, limit - elapsed

def get_leaderboard(limit=10):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT user_id, balance FROM economy ORDER BY balance DESC LIMIT ?", (limit,))
    rows = cursor.fetchall()
    conn.close()
    return rows

def get_last_daily(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT last_daily FROM economy WHERE user_id = ?", (str(user_id),))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None

def claim_daily(user_id):
    get_account(user_id)  # ensures a row exists
    now_str = datetime.utcnow().isoformat()
    new_balance = adjust_balance(user_id, DAILY_AMOUNT)
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("UPDATE economy SET last_daily = ? WHERE user_id = ?", (now_str, str(user_id)))
    conn.commit()
    conn.close()
    return new_balance

SUITS = ["♠️", "♥️", "♦️", "♣️"]
RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]

def new_deck():
    deck = [f"{rank}{suit}" for rank, suit in itertools.product(RANKS, SUITS)]
    random.shuffle(deck)
    return deck

def card_value(card: str) -> int:
    rank = card.rstrip("♠️♥️♦️♣️")
    if rank in ("J", "Q", "K"):
        return 10
    if rank == "A":
        return 11
    return int(rank)

def hand_value(hand: list) -> int:
    total = sum(card_value(c) for c in hand)
    aces = sum(1 for c in hand if c.rstrip("♠️♥️♦️♣️") == "A")
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total

def format_hand(hand: list) -> str:
    return " ".join(hand)

class BlackjackView(discord.ui.View):
    def __init__(self, player_id, bet, deck, player_hand, dealer_hand, max_double_bet):
        super().__init__(timeout=60)
        self.player_id = player_id
        self.bet = bet
        self.deck = deck
        self.player_hand = player_hand
        self.dealer_hand = dealer_hand
        self.finished = False
        self.can_double = True
        self.max_double_bet = max_double_bet  # balance check ceiling for doubling

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("This isn't your game!", ephemeral=True)
            return False
        return True

    def build_embed(self, reveal_dealer=False, result_text=None):
        player_total = hand_value(self.player_hand)
        embed = discord.Embed(title="🃏 Blackjack", color=discord.Color.blurple())
        embed.add_field(name="Your hand", value=f"{format_hand(self.player_hand)}  (**{player_total}**)", inline=False)

        if reveal_dealer:
            dealer_total = hand_value(self.dealer_hand)
            embed.add_field(name="Dealer's hand", value=f"{format_hand(self.dealer_hand)}  (**{dealer_total}**)", inline=False)
        else:
            shown = self.dealer_hand[0]
            embed.add_field(name="Dealer's hand", value=f"{shown} 🂠", inline=False)

        embed.add_field(name="Bet", value=str(self.bet), inline=False)
        if result_text:
            embed.description = result_text
        return embed

    async def end_game(self, interaction, result_text, net):
        self.finished = True
        for child in self.children:
            child.disabled = True
        new_balance = await asyncio.to_thread(adjust_balance, self.player_id, net)
        embed = self.build_embed(reveal_dealer=True, result_text=f"{result_text}\nBalance: **{new_balance}**")
        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()

    @discord.ui.button(label="Hit", style=discord.ButtonStyle.primary)
    async def hit(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.can_double = False
        for child in self.children:
            if child.label == "Double Down":
                child.disabled = True

        self.player_hand.append(self.deck.pop())
        total = hand_value(self.player_hand)

        if total > 21:
            await self.end_game(interaction, f"💥 Bust! You lose **{self.bet}** coins.", -self.bet)
            return
        if total == 21:
            await self.resolve_dealer(interaction)
            return

        embed = self.build_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Stand", style=discord.ButtonStyle.secondary)
    async def stand(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.resolve_dealer(interaction)

    @discord.ui.button(label="Double Down", style=discord.ButtonStyle.danger)
    async def double_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.can_double:
            await interaction.response.send_message("⛔ You can only double down on your first move.", ephemeral=True)
            return

        if self.bet > self.max_double_bet:
            await interaction.response.send_message(
                f"⛔ Doubling would put you too far into debt. Max additional bet available: {self.max_double_bet}.",
                ephemeral=True
            )
            return

        self.bet *= 2
        self.can_double = False
        self.player_hand.append(self.deck.pop())

        for child in self.children:
            child.disabled = True

        total = hand_value(self.player_hand)
        if total > 21:
            await self.end_game(interaction, f"💥 Bust after doubling! You lose **{self.bet}** coins.", -self.bet)
            return

        await self.resolve_dealer(interaction)

    async def resolve_dealer(self, interaction):
        player_total = hand_value(self.player_hand)

        while hand_value(self.dealer_hand) < 17:
            self.dealer_hand.append(self.deck.pop())

        dealer_total = hand_value(self.dealer_hand)

        if dealer_total > 21:
            await self.end_game(interaction, f"🎉 Dealer busts! You win **{self.bet}** coins!", self.bet)
        elif dealer_total > player_total:
            await self.end_game(interaction, f"💸 Dealer wins ({dealer_total} vs {player_total}). You lose **{self.bet}** coins.", -self.bet)
        elif dealer_total < player_total:
            await self.end_game(interaction, f"🎉 You win ({player_total} vs {dealer_total})! You win **{self.bet}** coins!", self.bet)
        else:
            await self.end_game(interaction, f"🤝 Push (tie at {player_total}). Bet returned.", 0)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True

if not DISCORD_TOKEN:
    print("❌ DISCORD_TOKEN not found in environment or .env")
    exit(1)

def apply_daily_debt_interest():
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT user_id, balance FROM economy WHERE balance < 0")
    debtors = cursor.fetchall()

    for user_id, balance in debtors:
        # balance is negative; multiplying by (1 + rate) makes the debt grow
        new_balance = int(balance * (1 + DEBT_DAILY_INTEREST_RATE))
        new_balance = max(new_balance, -MAX_DEBT)  # don't exceed the debt ceiling
        conn.execute("UPDATE economy SET balance = ? WHERE user_id = ?", (new_balance, user_id))

    conn.commit()
    conn.close()
    return len(debtors)

# --- Dnd like adventure mode functions ---
ADVENTURE_HISTORY_LIMIT = 10  # story beats to keep in context
ADVENTURE_COMPACT_THRESHOLD = 20  # compact once total log exceeds this
ADVENTURE_COMPACT_KEEP = 10  # how many oldest entries to fold into a recap each time

def create_adventure_session(thread_id, guild_id, setting, started_by):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT INTO adventure_sessions (thread_id, guild_id, setting, started_by) VALUES (?, ?, ?, ?)",
        (str(thread_id), str(guild_id), setting, str(started_by))
    )
    conn.commit()
    conn.close()

def is_active_adventure(thread_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT active FROM adventure_sessions WHERE thread_id = ?", (str(thread_id),))
    row = cursor.fetchone()
    conn.close()
    return bool(row and row[0])

def end_adventure_session(thread_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("UPDATE adventure_sessions SET active = 0 WHERE thread_id = ?", (str(thread_id),))
    conn.commit()
    conn.close()

def save_adventure_entry(thread_id, author_name, role, content):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT INTO adventure_log (thread_id, author_name, role, content) VALUES (?, ?, ?, ?)",
        (str(thread_id), author_name, role, content)
    )
    conn.commit()
    conn.close()

def get_adventure_log(thread_id, limit=ADVENTURE_HISTORY_LIMIT):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT role, content FROM adventure_log WHERE thread_id = ? ORDER BY id DESC LIMIT ?",
        (str(thread_id), limit)
    )
    rows = cursor.fetchall()
    conn.close()
    return [{"role": role, "content": content} for role, content in reversed(rows)]
    
def add_adventure_participant(thread_id, user_id, display_name):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        """INSERT INTO adventure_participants (thread_id, user_id, display_name) VALUES (?, ?, ?)
           ON CONFLICT(thread_id, user_id) DO NOTHING""",
        (str(thread_id), str(user_id), display_name)
    )
    conn.commit()
    conn.close()

def remove_adventure_participant(thread_id, user_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "DELETE FROM adventure_participants WHERE thread_id = ? AND user_id = ?",
        (str(thread_id), str(user_id))
    )
    conn.commit()
    conn.close()

def is_adventure_participant(thread_id, user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT 1 FROM adventure_participants WHERE thread_id = ? AND user_id = ?",
        (str(thread_id), str(user_id))
    )
    row = cursor.fetchone()
    conn.close()
    return row is not None

def get_adventure_participants(thread_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT display_name FROM adventure_participants WHERE thread_id = ?", (str(thread_id),)
    )
    rows = cursor.fetchall()
    conn.close()
    return [r[0] for r in rows]    
    
async def maybe_compact_adventure_log(thread_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT COUNT(*) FROM adventure_log WHERE thread_id = ?", (str(thread_id),))
    count = cursor.fetchone()[0]
    conn.close()

    if count <= ADVENTURE_COMPACT_THRESHOLD:
        return

    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT id, role, content FROM adventure_log WHERE thread_id = ? ORDER BY id ASC LIMIT ?",
        (str(thread_id), ADVENTURE_COMPACT_KEEP)
    )
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        return

    old_ids = [r[0] for r in rows]
    transcript = "\n".join(f"{role}: {content}" for _, role, content in rows)

    summary_prompt = [
        {
            "role": "system",
            "content": (
                "Condense this DnD adventure segment into a tight 3-5 sentence recap. "
                "Preserve key plot points, character decisions, injuries, items gained, and unresolved threats. "
                "Write it as a narrator's 'story so far' summary, not a transcript."
            )
        },
        {"role": "user", "content": transcript}
    ]

    try:
        resp = await asyncio.to_thread(
            requests.post,
            LM_STUDIO_URL,
            json={"messages": summary_prompt, "temperature": 0.3, "max_tokens": 400},
            timeout=90
        )
        resp.raise_for_status()
        recap = resp.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print(f"⚠️ Adventure compaction failed: {e}")
        return  # leave the log as-is rather than losing data on failure

    if not recap:
        print("⚠️ Adventure compaction produced empty recap, skipping.")
        return

    conn = sqlite3.connect("bot_memory.db")
    placeholders = ",".join("?" * len(old_ids))
    conn.execute(f"DELETE FROM adventure_log WHERE id IN ({placeholders})", old_ids)
    conn.execute(
        "INSERT INTO adventure_log (thread_id, author_name, role, content) VALUES (?, ?, ?, ?)",
        (str(thread_id), "DM", "assistant", f"[Story so far: {recap}]")
    )
    conn.commit()
    conn.close()
    print(f"📖 Compacted {len(old_ids)} adventure entries into a recap for thread {thread_id}")
    
# --- Per server Persona functions ---
def get_server_persona(guild_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT custom_persona FROM server_settings WHERE guild_id = ?", (str(guild_id),))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row and row[0] else None

def set_server_persona(guild_id, persona: str):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        """INSERT INTO server_settings (guild_id, custom_persona) VALUES (?, ?)
           ON CONFLICT(guild_id) DO UPDATE SET custom_persona = excluded.custom_persona""",
        (str(guild_id), persona)
    )
    conn.commit()
    conn.close()

def clear_server_persona(guild_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "UPDATE server_settings SET custom_persona = NULL WHERE guild_id = ?",
        (str(guild_id),)
    )
    conn.commit()
    conn.close()    
    
# --- Fishing stuff ---
FISH_CATALOG = [
    # --- Common ---
    {"name": "Bluegill", "rarity": "common", "spawn_weight": 30, "min_size": 4, "max_size": 10, "min_weight": 0.2, "max_weight": 1.5, "price_per_lb": 2},
    {"name": "Largemouth Bass", "rarity": "common", "spawn_weight": 25, "min_size": 10, "max_size": 24, "min_weight": 1, "max_weight": 8, "price_per_lb": 3},
    {"name": "Yellow Perch", "rarity": "common", "spawn_weight": 28, "min_size": 4, "max_size": 12, "min_weight": 0.2, "max_weight": 2, "price_per_lb": 2},
    {"name": "Common Carp", "rarity": "common", "spawn_weight": 22, "min_size": 12, "max_size": 30, "min_weight": 2, "max_weight": 15, "price_per_lb": 2},
    {"name": "Bullhead Catfish", "rarity": "common", "spawn_weight": 24, "min_size": 6, "max_size": 14, "min_weight": 0.5, "max_weight": 3, "price_per_lb": 2},
    {"name": "Crappie", "rarity": "common", "spawn_weight": 26, "min_size": 5, "max_size": 12, "min_weight": 0.2, "max_weight": 2, "price_per_lb": 3},
    {"name": "Sunfish", "rarity": "common", "spawn_weight": 27, "min_size": 3, "max_size": 8, "min_weight": 0.1, "max_weight": 1, "price_per_lb": 2},

    # --- Uncommon ---
    {"name": "Channel Catfish", "rarity": "uncommon", "spawn_weight": 15, "min_size": 12, "max_size": 40, "min_weight": 2, "max_weight": 25, "price_per_lb": 4},
    {"name": "Rainbow Trout", "rarity": "uncommon", "spawn_weight": 12, "min_size": 8, "max_size": 20, "min_weight": 0.5, "max_weight": 6, "price_per_lb": 6},
    {"name": "Smallmouth Bass", "rarity": "uncommon", "spawn_weight": 14, "min_size": 8, "max_size": 20, "min_weight": 1, "max_weight": 6, "price_per_lb": 5},
    {"name": "Walleye", "rarity": "uncommon", "spawn_weight": 13, "min_size": 12, "max_size": 30, "min_weight": 1, "max_weight": 12, "price_per_lb": 6},
    {"name": "Brown Trout", "rarity": "uncommon", "spawn_weight": 12, "min_size": 8, "max_size": 24, "min_weight": 0.5, "max_weight": 10, "price_per_lb": 6},
    {"name": "Striped Bass", "rarity": "uncommon", "spawn_weight": 10, "min_size": 14, "max_size": 36, "min_weight": 2, "max_weight": 20, "price_per_lb": 7},
    {"name": "Red Snapper", "rarity": "uncommon", "spawn_weight": 11, "min_size": 10, "max_size": 24, "min_weight": 1, "max_weight": 10, "price_per_lb": 8},

    # --- Rare ---
    {"name": "Northern Pike", "rarity": "rare", "spawn_weight": 8, "min_size": 20, "max_size": 45, "min_weight": 3, "max_weight": 20, "price_per_lb": 9},
    {"name": "Muskellunge", "rarity": "rare", "spawn_weight": 5, "min_size": 28, "max_size": 55, "min_weight": 6, "max_weight": 40, "price_per_lb": 12},
    {"name": "Atlantic Salmon", "rarity": "rare", "spawn_weight": 7, "min_size": 20, "max_size": 40, "min_weight": 4, "max_weight": 25, "price_per_lb": 11},
    {"name": "Mahi-Mahi", "rarity": "rare", "spawn_weight": 6, "min_size": 20, "max_size": 50, "min_weight": 5, "max_weight": 30, "price_per_lb": 10},
    {"name": "Sturgeon", "rarity": "rare", "spawn_weight": 4, "min_size": 40, "max_size": 90, "min_weight": 20, "max_weight": 150, "price_per_lb": 13},
    {"name": "Barracuda", "rarity": "rare", "spawn_weight": 6, "min_size": 24, "max_size": 60, "min_weight": 3, "max_weight": 25, "price_per_lb": 9},

    # --- Epic ---
    {"name": "Bull Shark", "rarity": "epic", "spawn_weight": 3, "min_size": 60, "max_size": 100, "min_weight": 100, "max_weight": 300, "price_per_lb": 15},
    {"name": "Giant Bluefin Tuna", "rarity": "epic", "spawn_weight": 1.5, "min_size": 80, "max_size": 120, "min_weight": 200, "max_weight": 500, "price_per_lb": 25},
    {"name": "Swordfish", "rarity": "epic", "spawn_weight": 2, "min_size": 70, "max_size": 130, "min_weight": 150, "max_weight": 400, "price_per_lb": 22},
    {"name": "Hammerhead Shark", "rarity": "epic", "spawn_weight": 2, "min_size": 60, "max_size": 140, "min_weight": 150, "max_weight": 350, "price_per_lb": 20},
    {"name": "Giant Pacific Octopus", "rarity": "epic", "spawn_weight": 1.5, "min_size": 40, "max_size": 180, "min_weight": 30, "max_weight": 150, "price_per_lb": 30},

    # --- Legendary ---
    {"name": "Coelacanth", "rarity": "legendary", "spawn_weight": 0.4, "min_size": 60, "max_size": 79, "min_weight": 80, "max_weight": 200, "price_per_lb": 100},
    {"name": "Giant Squid", "rarity": "legendary", "spawn_weight": 0.1, "min_size": 200, "max_size": 500, "min_weight": 300, "max_weight": 900, "price_per_lb": 150},
    {"name": "Great White Shark", "rarity": "legendary", "spawn_weight": 0.2, "min_size": 150, "max_size": 240, "min_weight": 800, "max_weight": 2400, "price_per_lb": 80},
    {"name": "Oarfish", "rarity": "legendary", "spawn_weight": 0.15, "min_size": 200, "max_size": 400, "min_weight": 100, "max_weight": 600, "price_per_lb": 120},
    {"name": "Whale Shark", "rarity": "legendary", "spawn_weight": 0.05, "min_size": 300, "max_size": 500, "min_weight": 5000, "max_weight": 20000, "price_per_lb": 50},
]

RARITY_COLORS = {
    "common": discord.Color.light_grey(),
    "uncommon": discord.Color.green(),
    "rare": discord.Color.blue(),
    "epic": discord.Color.purple(),
    "legendary": discord.Color.gold(),
}

RARITY_EMOJI = {
    "common": "⚪", "uncommon": "🟢", "rare": "🔵", "epic": "🟣", "legendary": "🟡"
}

# --- Catch outcome weights (before deciding WHAT you caught) ---
BASE_OUTCOME_WEIGHTS = {
    "nothing": 30,
    "junk": 20,
    "fish": 45,
    "treasure": 5,
}

JUNK_ITEMS = [
    "an old boot", "a tangled clump of seaweed", "a rusty tin can",
    "a soggy newspaper", "a broken fishing lure", "a waterlogged sneaker",
    "a plastic bag", "a bent bottle cap", "a cracked phone case",
    "a rusty license plate", "a moldy sock", "a shopping cart wheel",
    "a deflated pool float", "a tangled ball of fishing line",
    "an empty soda can", "a broken umbrella", "a waterlogged wallet (empty)",
    "a rubber tire chunk", "a chewed-up frisbee", "a barnacle-covered brick",
]

TREASURE_ITEMS = [
    {"name": "Small Treasure Chest", "rarity": "uncommon", "value_range": (50, 150)},
    {"name": "Sunken Coin Purse", "rarity": "uncommon", "value_range": (40, 120)},
    {"name": "Rusty Old Locket", "rarity": "uncommon", "value_range": (30, 100)},
    {"name": "Waterlogged Jewelry Box", "rarity": "uncommon", "value_range": (60, 160)},
    {"name": "Pearl Necklace", "rarity": "rare", "value_range": (150, 400)},
    {"name": "Antique Pocket Watch", "rarity": "rare", "value_range": (200, 500)},
    {"name": "Silver Candlestick", "rarity": "rare", "value_range": (180, 450)},
    {"name": "Encrusted Diving Helmet", "rarity": "rare", "value_range": (220, 480)},
    {"name": "Golden Idol", "rarity": "epic", "value_range": (500, 1200)},
    {"name": "Jeweled Crown", "rarity": "epic", "value_range": (700, 1500)},
    {"name": "Sunken Pirate Cutlass", "rarity": "epic", "value_range": (600, 1300)},
    {"name": "Chest of Ancient Coins", "rarity": "legendary", "value_range": (1500, 4000)},
    {"name": "Kraken's Eye Gem", "rarity": "legendary", "value_range": (2000, 5000)},
    {"name": "Lost Crown of Atlantis", "rarity": "legendary", "value_range": (2500, 6000)},
]

# --- Gear catalog ---
RODS = [
    {"key": "wooden_rod", "name": "Wooden Rod", "tier": 1, "buyable": True, "price": 0, "nothing_mult": 1.0, "rare_mult": 1.0},
    {"key": "bamboo_rod", "name": "Bamboo Rod", "tier": 1, "buyable": True, "price": 80, "nothing_mult": 0.92, "rare_mult": 1.05},
    {"key": "fiberglass_rod", "name": "Fiberglass Rod", "tier": 2, "buyable": True, "price": 200, "nothing_mult": 0.8, "rare_mult": 1.2},
    {"key": "graphite_rod", "name": "Graphite Rod", "tier": 2, "buyable": True, "price": 350, "nothing_mult": 0.72, "rare_mult": 1.3},
    {"key": "carbon_rod", "name": "Carbon Fiber Rod", "tier": 3, "buyable": True, "price": 800, "nothing_mult": 0.6, "rare_mult": 1.5},
    {"key": "deep_sea_rod", "name": "Deep Sea Trolling Rod", "tier": 3, "buyable": True, "price": 1200, "nothing_mult": 0.5, "rare_mult": 1.7},
    {"key": "legendary_rod", "name": "Rod of the Deep", "tier": 4, "buyable": False, "price": 0, "nothing_mult": 0.3, "rare_mult": 2.5},
    {"key": "kraken_rod", "name": "Kraken-Bone Rod", "tier": 4, "buyable": False, "price": 0, "nothing_mult": 0.2, "rare_mult": 3.0},
]

LINES = [
    {"key": "basic_line", "name": "Basic Line", "tier": 1, "buyable": True, "price": 0, "junk_mult": 1.0, "treasure_mult": 1.0},
    {"key": "nylon_line", "name": "Nylon Line", "tier": 1, "buyable": True, "price": 60, "junk_mult": 0.9, "treasure_mult": 1.05},
    {"key": "braided_line", "name": "Braided Line", "tier": 2, "buyable": True, "price": 150, "junk_mult": 0.7, "treasure_mult": 1.3},
    {"key": "fluorocarbon_line", "name": "Fluorocarbon Line", "tier": 2, "buyable": True, "price": 300, "junk_mult": 0.6, "treasure_mult": 1.4},
    {"key": "titanium_line", "name": "Titanium Line", "tier": 3, "buyable": True, "price": 600, "junk_mult": 0.5, "treasure_mult": 1.7},
    {"key": "kevlar_line", "name": "Kevlar-Wound Line", "tier": 3, "buyable": True, "price": 1000, "junk_mult": 0.4, "treasure_mult": 2.0},
    {"key": "leviathan_line", "name": "Leviathan Thread", "tier": 4, "buyable": False, "price": 0, "junk_mult": 0.2, "treasure_mult": 3.0},
    {"key": "abyssal_line", "name": "Abyssal Silk Line", "tier": 4, "buyable": False, "price": 0, "junk_mult": 0.15, "treasure_mult": 3.5},
]

BOBBERS = [
    {"key": "red_white_bobber", "name": "Red & White Bobber", "tier": 1, "buyable": True, "price": 0, "size_mult": 1.0},
    {"key": "foam_bobber", "name": "Foam Bobber", "tier": 1, "buyable": True, "price": 50, "size_mult": 1.05},
    {"key": "weighted_bobber", "name": "Weighted Bobber", "tier": 2, "buyable": True, "price": 100, "size_mult": 1.15},
    {"key": "slip_bobber", "name": "Slip Bobber", "tier": 2, "buyable": True, "price": 250, "size_mult": 1.2},
    {"key": "led_bobber", "name": "LED Night Bobber", "tier": 3, "buyable": True, "price": 400, "size_mult": 1.3},
    {"key": "electronic_bobber", "name": "Electronic Sonar Bobber", "tier": 3, "buyable": True, "price": 900, "size_mult": 1.4},
    {"key": "mystic_bobber", "name": "Mystic Bobber", "tier": 4, "buyable": False, "price": 0, "size_mult": 1.6},
    {"key": "moonstone_bobber", "name": "Moonstone Bobber", "tier": 4, "buyable": False, "price": 0, "size_mult": 1.8},
]

GEAR_CATALOGS = {"rod": RODS, "line": LINES, "bobber": BOBBERS}

JUNK_IMAGE_QUERIES = {
    "an old boot": "rubber boot",
    "a tangled clump of seaweed": "seaweed",
    "a rusty tin can": "tin can",
    "a soggy newspaper": "newspaper",
    "a broken fishing lure": "fishing lure",
    "a waterlogged sneaker": "sneaker",
    "a plastic bag": "plastic bag",
    "a bent bottle cap": "bottle cap",
    "a cracked phone case": "phone case",
    "a rusty license plate": "license plate",
    "a moldy sock": "sock",
    "a shopping cart wheel": "shopping cart",
    "a deflated pool float": "pool float",
    "a tangled ball of fishing line": "fishing line",
    "an empty soda can": "soda can",
    "a broken umbrella": "umbrella",
    "a waterlogged wallet (empty)": "wallet",
    "a rubber tire chunk": "tire",
    "a chewed-up frisbee": "frisbee",
    "a barnacle-covered brick": "brick",
}

TREASURE_IMAGE_QUERIES = {
    "Small Treasure Chest": "treasure chest",
    "Sunken Coin Purse": "coin purse",
    "Rusty Old Locket": "locket",
    "Waterlogged Jewelry Box": "jewelry box",
    "Pearl Necklace": "pearl necklace",
    "Antique Pocket Watch": "pocket watch",
    "Silver Candlestick": "candlestick",
    "Encrusted Diving Helmet": "diving helmet",
    "Golden Idol": "golden idol statue",
    "Jeweled Crown": "jeweled crown",
    "Sunken Pirate Cutlass": "cutlass sword",
    "Chest of Ancient Coins": "ancient coins",
    "Kraken's Eye Gem": "large gemstone",
    "Lost Crown of Atlantis": "ornate crown",
}

FISHING_XP_REWARDS = {
    "common": 5,
    "uncommon": 12,
    "rare": 30,
    "epic": 75,
    "legendary": 200,
}

MAX_LEVEL_BONUS = 0.25  # at very high levels, up to 25% shift away from bad outcomes

def get_level_bonus(level: int) -> float:
    """Returns a 0.0-MAX_LEVEL_BONUS multiplier reduction applied to nothing/junk odds."""
    return min(MAX_LEVEL_BONUS, level * 0.01)  # +1% per level, capped at 25%

def get_fishing_xp(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT xp, level FROM user_fishing_xp WHERE user_id = ?", (str(user_id),))
    row = cursor.fetchone()
    if row is None:
        conn.execute("INSERT INTO user_fishing_xp (user_id, xp, level) VALUES (?, 0, 1)", (str(user_id),))
        conn.commit()
        xp, level = 0, 1
    else:
        xp, level = row
    conn.close()
    return xp, level

def add_fishing_xp(user_id, amount):
    xp, old_level = get_fishing_xp(user_id)
    new_xp = xp + amount
    new_level = level_from_xp(new_xp)

    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "UPDATE user_fishing_xp SET xp = ?, level = ? WHERE user_id = ?",
        (new_xp, new_level, str(user_id))
    )
    conn.commit()
    conn.close()

    leveled_up = new_level > old_level
    return new_xp, new_level, leveled_up

def xp_for_level(level: int) -> int:
    """Total XP required to REACH this level. Gentle exponential curve."""
    return int(50 * (level ** 1.5))

def level_from_xp(xp: int) -> int:
    level = 1
    while xp >= xp_for_level(level + 1):
        level += 1
    return level

def get_generic_wiki_image(query: str) -> str:
    try:
        search_resp = requests.get(
            "https://en.wikipedia.org/w/api.php",
            params={"action": "query", "list": "search", "srsearch": query, "format": "json", "srlimit": 1},
            headers=WIKI_HEADERS,
            timeout=8
        )
        search_resp.raise_for_status()
        results = search_resp.json().get("query", {}).get("search", [])
        if not results:
            return None

        page_title = results[0]["title"]
        summary_resp = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{page_title.replace(' ', '_')}",
            headers=WIKI_HEADERS,
            timeout=8
        )
        if summary_resp.status_code == 200:
            data = summary_resp.json()
            return data.get("thumbnail", {}).get("source")
    except Exception as e:
        print(f"⚠️ Generic image search failed for '{query}': {e}")
    return None

def get_bait_count(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT bait_count FROM user_bait WHERE user_id = ?", (str(user_id),))
    row = cursor.fetchone()
    if row is None:
        conn.execute("INSERT INTO user_bait (user_id, bait_count) VALUES (?, 3)", (str(user_id),))
        conn.commit()
        count = 3
    else:
        count = row[0]
    conn.close()
    return count

def adjust_bait(user_id, delta):
    get_bait_count(user_id)  # ensures row exists
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("UPDATE user_bait SET bait_count = MAX(0, bait_count + ?) WHERE user_id = ?", (delta, str(user_id)))
    conn.commit()
    cursor = conn.execute("SELECT bait_count FROM user_bait WHERE user_id = ?", (str(user_id),))
    new_count = cursor.fetchone()[0]
    conn.close()
    return new_count

def roll_fish():
    species = random.choices(FISH_CATALOG, weights=[f["spawn_weight"] for f in FISH_CATALOG])[0]
    size = round(random.uniform(species["min_size"], species["max_size"]), 1)
    weight = round(random.uniform(species["min_weight"], species["max_weight"]), 2)
    price = round(weight * species["price_per_lb"])
    return {
        "species": species["name"],
        "rarity": species["rarity"],
        "size_in": size,
        "weight_lb": weight,
        "price": price
    }

def add_fish_to_inventory(user_id, fish, image_url):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        """INSERT INTO user_fish (user_id, species, rarity, size_in, weight_lb, price, image_url)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (str(user_id), fish["species"], fish["rarity"], fish["size_in"], fish["weight_lb"], fish["price"], image_url)
    )
    conn.commit()
    fish_id = cursor.lastrowid
    conn.close()
    return fish_id

def get_user_fish(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT id, species, rarity, size_in, weight_lb, price FROM user_fish WHERE user_id = ? ORDER BY id DESC",
        (str(user_id),)
    )
    rows = cursor.fetchall()
    conn.close()
    return rows

def get_fish_by_id(user_id, fish_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT id, species, rarity, size_in, weight_lb, price, image_url FROM user_fish WHERE user_id = ? AND id = ?",
        (str(user_id), fish_id)
    )
    row = cursor.fetchone()
    conn.close()
    return row

def remove_fish(user_id, fish_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("DELETE FROM user_fish WHERE user_id = ? AND id = ?", (str(user_id), fish_id))
    conn.commit()
    conn.close()

def get_fish_image(species_name: str) -> str:
    try:
        resp = requests.get(
            f"https://en.wikipedia.org/api/rest_v1/page/summary/{species_name.replace(' ', '_')}",
            headers=WIKI_HEADERS,
            timeout=8
        )
        if resp.status_code == 200:
            data = resp.json()
            thumbnail = data.get("thumbnail", {}).get("source")
            if thumbnail:
                return thumbnail
    except Exception as e:
        print(f"⚠️ Fish image fetch failed for {species_name}: {e}")
    return None

def get_owned_gear(user_id, gear_type):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        "SELECT gear_key FROM user_gear WHERE user_id = ? AND gear_type = ?",
        (str(user_id), gear_type)
    )
    owned = {row[0] for row in cursor.fetchall()}
    conn.close()
    return owned

def grant_gear(user_id, gear_type, gear_key):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT OR IGNORE INTO user_gear (user_id, gear_type, gear_key) VALUES (?, ?, ?)",
        (str(user_id), gear_type, gear_key)
    )
    conn.commit()
    conn.close()

def get_equipped(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT rod_key, line_key, bobber_key FROM user_equipped WHERE user_id = ?", (str(user_id),))
    row = cursor.fetchone()
    if row is None:
        conn.execute("INSERT INTO user_equipped (user_id) VALUES (?)", (str(user_id),))
        conn.commit()
        row = ("wooden_rod", "basic_line", "red_white_bobber")
    conn.close()
    return {"rod": row[0], "line": row[1], "bobber": row[2]}

def set_equipped(user_id, gear_type, gear_key):
    get_equipped(user_id)  # ensures row exists
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(f"UPDATE user_equipped SET {gear_type}_key = ? WHERE user_id = ?", (gear_key, str(user_id)))
    conn.commit()
    conn.close()

def find_gear(gear_type, gear_key):
    return next((g for g in GEAR_CATALOGS[gear_type] if g["key"] == gear_key), None)

def add_treasure(user_id, name, rarity, value):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute(
        "INSERT INTO user_treasure (user_id, name, rarity, value) VALUES (?, ?, ?, ?)",
        (str(user_id), name, rarity, value)
    )
    conn.commit()
    conn.close()

def get_user_treasure(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute("SELECT id, name, rarity, value FROM user_treasure WHERE user_id = ?", (str(user_id),))
    rows = cursor.fetchall()
    conn.close()
    return rows

def remove_treasure(user_id, treasure_id):
    conn = sqlite3.connect("bot_memory.db")
    conn.execute("DELETE FROM user_treasure WHERE user_id = ? AND id = ?", (str(user_id), treasure_id))
    conn.commit()
    conn.close()

def get_fishdex_progress(user_id):
    conn = sqlite3.connect("bot_memory.db")
    cursor = conn.execute(
        """SELECT species, MAX(weight_lb), MAX(size_in), COUNT(*)
           FROM user_fish
           WHERE user_id = ?
           GROUP BY species""",
        (str(user_id),)
    )
    rows = cursor.fetchall()
    conn.close()
    # Returns {species: (best_weight, best_size, catch_count)}
    return {species: (weight, size, count) for species, weight, size, count in rows}

ATCH_ONLY_GEAR_DROP_CHANCE = 0.03  # 3% chance per treasure catch to also find rare gear

def roll_catch(user_id):
    equipped = get_equipped(user_id)
    rod = find_gear("rod", equipped["rod"]) or RODS[0]
    line = find_gear("line", equipped["line"]) or LINES[0]
    bobber = find_gear("bobber", equipped["bobber"]) or BOBBERS[0]

    _, level = get_fishing_xp(user_id)
    level_bonus = get_level_bonus(level)

    weights = dict(BASE_OUTCOME_WEIGHTS)
    weights["nothing"] *= rod["nothing_mult"] * (1 - level_bonus)
    weights["junk"] *= line["junk_mult"] * (1 - level_bonus)
    weights["treasure"] *= line["treasure_mult"] * (1 + level_bonus)
    weights["fish"] *= (1 + level_bonus * 0.5)  # smaller direct fish boost, most benefit flows to treasure/reduced-bad-odds

    outcome = random.choices(list(weights.keys()), weights=list(weights.values()))[0]

    if outcome == "nothing":
        return {"type": "nothing"}

    if outcome == "junk":
        return {"type": "junk", "name": random.choice(JUNK_ITEMS)}

    if outcome == "treasure":
        # Treasure rarity also biased by line quality
        rarity_weights = {"uncommon": 50, "rare": 30, "epic": 15, "legendary": 5}
        for r in rarity_weights:
            rarity_weights[r] *= line["treasure_mult"] if r in ("epic", "legendary") else 1.0
        candidates = [t for t in TREASURE_ITEMS if t["rarity"] in rarity_weights]
        chosen = random.choices(candidates, weights=[rarity_weights[t["rarity"]] for t in candidates])[0]
        value = random.randint(*chosen["value_range"])

        gear_found = None
        if random.random() < CATCH_ONLY_GEAR_DROP_CHANCE:
            catch_only = [(t, g) for t, cat in GEAR_CATALOGS.items() for g in cat if not g["buyable"]]
            if catch_only:
                gear_type, gear = random.choice(catch_only)
                owned = get_owned_gear(user_id, gear_type)
                if gear["key"] not in owned:
                    gear_found = (gear_type, gear)

        return {"type": "treasure", "name": chosen["name"], "rarity": chosen["rarity"], "value": value, "gear_found": gear_found}

    # outcome == "fish"
    species = random.choices(FISH_CATALOG, weights=[f["spawn_weight"] for f in FISH_CATALOG])[0]
    size = round(random.uniform(species["min_size"], species["max_size"]) * bobber["size_mult"], 1)
    weight = round(random.uniform(species["min_weight"], species["max_weight"]) * bobber["size_mult"], 2)
    price = round(weight * species["price_per_lb"])
    return {"type": "fish", "species": species["name"], "rarity": species["rarity"], "size_in": size, "weight_lb": weight, "price": price}

WIKI_HEADERS = {
    "User-Agent": "KageBot-Discord/3.0 (https://https://https://github.com/TylerBTaing/Kagebot; kagekbot@gmail.com) Python-requests"
}

FISHING_COOLDOWN_SECONDS = 5

@bot.tree.command(name="fish", description="Cast a line and see what you catch! (costs 1 bait)")
@app_commands.checks.cooldown(1, FISHING_COOLDOWN_SECONDS)
async def fish(interaction: discord.Interaction):
    bait = await asyncio.to_thread(get_bait_count, interaction.user.id)
    if bait <= 0:
        await interaction.response.send_message(
            "🪱 You're out of bait! Buy more with `/buybait` or cut a fish with `/baitfish`.",
            ephemeral=True
        )
        return

    await interaction.response.defer()
    await asyncio.to_thread(adjust_bait, interaction.user.id, -1)

    result = await asyncio.to_thread(roll_catch, interaction.user.id)
    embed, extra = await build_catch_embed(interaction.user.id, result)

    view = FishingView(interaction.user.id)
    await interaction.followup.send(embed=embed, view=view)

    if extra:
        await interaction.followup.send(extra)

@fish.error
async def fish_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.errors.CommandOnCooldown):
        await interaction.response.send_message(f"🎣 Your line's still out — wait {error.retry_after:.1f}s.", ephemeral=True)
    else:
        print(f"⚠️ Fish command error: {error}")

@bot.tree.command(name="fishlevel", description="Check your fishing level and XP.")
async def fishlevel(interaction: discord.Interaction):
    xp, level = await asyncio.to_thread(get_fishing_xp, interaction.user.id)
    next_level_xp = xp_for_level(level + 1)
    current_level_xp = xp_for_level(level)
    progress = xp - current_level_xp
    needed = next_level_xp - current_level_xp

    bar_length = 20
    filled = int(bar_length * progress / needed) if needed > 0 else bar_length
    bar = "█" * filled + "░" * (bar_length - filled)

    await interaction.response.send_message(
        f"🎣 **Fishing Level {level}**\n`{bar}` {progress}/{needed} XP\n"
        f"Catch odds bonus: +{get_level_bonus(level)*100:.0f}% toward better outcomes",
        ephemeral=True
    )

@bot.tree.command(name="fishshop", description="Browse and buy fishing gear.")
async def fishshop(interaction: discord.Interaction):
    balance, _ = await asyncio.to_thread(get_account, interaction.user.id)
    owned_rods = await asyncio.to_thread(get_owned_gear, interaction.user.id, "rod")
    owned_lines = await asyncio.to_thread(get_owned_gear, interaction.user.id, "line")
    owned_bobbers = await asyncio.to_thread(get_owned_gear, interaction.user.id, "bobber")
    owned = {"rod": owned_rods, "line": owned_lines, "bobber": owned_bobbers}

    lines_out = [f"💰 Balance: **{balance}** coins\n"]
    for gear_type, catalog in GEAR_CATALOGS.items():
        lines_out.append(f"**{gear_type.capitalize()}s:**")
        for g in catalog:
            if not g["buyable"]:
                lines_out.append(f"  🔒 {g['name']} — *catch-only, ultra rare*")
                continue
            status = "✅ Owned" if g["key"] in owned[gear_type] else f"{g['price']} coins"
            lines_out.append(f"  • {g['name']} — {status}  (`/buygear {g['key']}`)")

    await interaction.response.send_message("\n".join(lines_out), ephemeral=True)

@bot.tree.command(name="buygear", description="Buy a piece of fishing gear.")
@app_commands.describe(gear_key="The gear's key shown in /fishshop")
async def buygear(interaction: discord.Interaction, gear_key: str):
    gear_type = None
    gear = None
    for gt, catalog in GEAR_CATALOGS.items():
        found = find_gear(gt, gear_key)
        if found:
            gear_type, gear = gt, found
            break

    if not gear:
        await interaction.response.send_message("⛔ Unknown gear key — check `/fishshop`.", ephemeral=True)
        return
    if not gear["buyable"]:
        await interaction.response.send_message("⛔ That gear can only be found while fishing, not bought!", ephemeral=True)
        return

    owned = await asyncio.to_thread(get_owned_gear, interaction.user.id, gear_type)
    if gear_key in owned:
        await interaction.response.send_message("You already own that!", ephemeral=True)
        return

    balance, _ = await asyncio.to_thread(get_account, interaction.user.id)
    if balance < gear["price"]:
        await interaction.response.send_message(f"⛔ Not enough coins — you need {gear['price']}, you have {balance}.", ephemeral=True)
        return

    await asyncio.to_thread(adjust_balance, interaction.user.id, -gear["price"])
    await asyncio.to_thread(grant_gear, interaction.user.id, gear_type, gear_key)
    await interaction.response.send_message(f"🎣 Bought **{gear['name']}** for {gear['price']} coins!")

@bot.tree.command(name="equipgear", description="Equip a piece of owned fishing gear.")
@app_commands.describe(gear_key="The gear's key")
async def equipgear(interaction: discord.Interaction, gear_key: str):
    gear_type = None
    gear = None
    for gt, catalog in GEAR_CATALOGS.items():
        found = find_gear(gt, gear_key)
        if found:
            gear_type, gear = gt, found
            break

    if not gear:
        await interaction.response.send_message("⛔ Unknown gear key.", ephemeral=True)
        return

    owned = await asyncio.to_thread(get_owned_gear, interaction.user.id, gear_type)
    if gear_key not in owned and gear["tier"] > 1:
        await interaction.response.send_message("⛔ You don't own that gear yet.", ephemeral=True)
        return

    await asyncio.to_thread(set_equipped, interaction.user.id, gear_type, gear_key)
    await interaction.response.send_message(f"🎣 Equipped **{gear['name']}**!")

@bot.tree.command(name="mygear", description="See your current fishing loadout.")
async def mygear(interaction: discord.Interaction):
    equipped = await asyncio.to_thread(get_equipped, interaction.user.id)
    rod = find_gear("rod", equipped["rod"])
    line = find_gear("line", equipped["line"])
    bobber = find_gear("bobber", equipped["bobber"])

    await interaction.response.send_message(
        f"🎣 **Your gear:**\nRod: {rod['name']}\nLine: {line['name']}\nBobber: {bobber['name']}",
        ephemeral=True
    )

@bot.tree.command(name="selltreasure", description="Sell a piece of treasure.")
@app_commands.describe(treasure_id="ID from your treasure — check with /mytreasure")
async def selltreasure(interaction: discord.Interaction, treasure_id: int):
    rows = await asyncio.to_thread(get_user_treasure, interaction.user.id)
    match = next((r for r in rows if r[0] == treasure_id), None)
    if not match:
        await interaction.response.send_message("⛔ No treasure with that ID.", ephemeral=True)
        return

    _, name, rarity, value = match
    await asyncio.to_thread(remove_treasure, interaction.user.id, treasure_id)
    new_balance = await asyncio.to_thread(adjust_balance, interaction.user.id, value)
    await interaction.response.send_message(f"💰 Sold {name} for **{value}** coins! Balance: **{new_balance}**")

@bot.tree.command(name="mytreasure", description="See your unsold treasure.")
async def mytreasure(interaction: discord.Interaction):
    rows = await asyncio.to_thread(get_user_treasure, interaction.user.id)
    if not rows:
        await interaction.response.send_message("No treasure yet — go fishing!", ephemeral=True)
        return
    lines = [f"`#{tid}` {RARITY_EMOJI.get(rarity,'💰')} {name} — {value} coins" for tid, name, rarity, value in rows]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)

@bot.tree.command(name="showfish", description="Show off a fish to everyone in the channel.")
@app_commands.describe(fish_id="The ID shown in /fishinventory")
async def showfish(interaction: discord.Interaction, fish_id: int):
    fish = await asyncio.to_thread(get_fish_by_id, interaction.user.id, fish_id)
    if not fish:
        await interaction.response.send_message("⛔ You don't have a fish with that ID.", ephemeral=True)
        return

    _, species, rarity, size, weight, price, image_url = fish
    emoji = RARITY_EMOJI.get(rarity, "🐟")
    color = RARITY_COLORS.get(rarity, discord.Color.default())

    embed = discord.Embed(
        title=f"{interaction.user.display_name}'s {species} {emoji}",
        description=f"**Rarity:** {rarity.capitalize()}\n**Size:** {size}\"  **Weight:** {weight}lb\n**Value:** {price} coins",
        color=color
    )
    if image_url:
        embed.set_image(url=image_url)

    await interaction.response.send_message(embed=embed)

FISH_TO_BAIT_RATIO = 5  # each fish converts into this many bait

@bot.tree.command(name="baitfish", description="Cut up a fish to make bait.")
@app_commands.describe(fish_id="The ID shown in /fishinventory")
async def baitfish(interaction: discord.Interaction, fish_id: int):
    fish = await asyncio.to_thread(get_fish_by_id, interaction.user.id, fish_id)
    if not fish:
        await interaction.response.send_message("⛔ You don't have a fish with that ID.", ephemeral=True)
        return

    _, species, *_ = fish
    await asyncio.to_thread(remove_fish, interaction.user.id, fish_id)
    new_bait = await asyncio.to_thread(adjust_bait, interaction.user.id, FISH_TO_BAIT_RATIO)

    await interaction.response.send_message(
        f"🔪 Cut up your {species} into bait. You now have **{new_bait}** bait."
    )

BAIT_PRICE = 5  # coins per bait

@bot.tree.command(name="buybait", description=f"Buy bait for fishing ({BAIT_PRICE} coins each).")
@app_commands.describe(amount="How much bait to buy")
async def buybait(interaction: discord.Interaction, amount: int = 1):
    if amount <= 0:
        await interaction.response.send_message("⛔ Amount must be positive.", ephemeral=True)
        return

    cost = amount * BAIT_PRICE
    balance, _ = await asyncio.to_thread(get_account, interaction.user.id)

    if balance < cost:
        await interaction.response.send_message(
            f"⛔ You need **{cost}** coins for {amount} bait, but only have **{balance}**.",
            ephemeral=True
        )
        return

    await asyncio.to_thread(adjust_balance, interaction.user.id, -cost)
    new_bait = await asyncio.to_thread(adjust_bait, interaction.user.id, amount)

    await interaction.response.send_message(
        f"🪱 Bought **{amount}** bait for **{cost}** coins. You now have **{new_bait}** bait."
    )

@bot.tree.command(name="sellfish", description="Sell a specific fish from your inventory.")
@app_commands.describe(fish_id="The ID shown in /fishinventory")
async def sellfish(interaction: discord.Interaction, fish_id: int):
    fish = await asyncio.to_thread(get_fish_by_id, interaction.user.id, fish_id)
    if not fish:
        await interaction.response.send_message("⛔ You don't have a fish with that ID.", ephemeral=True)
        return

    _, species, rarity, size, weight, price, _ = fish
    await asyncio.to_thread(remove_fish, interaction.user.id, fish_id)
    new_balance = await asyncio.to_thread(adjust_balance, interaction.user.id, price)

    await interaction.response.send_message(
        f"💰 Sold your {species} ({weight}lb) for **{price}** coins! Balance: **{new_balance}**"
    )

@bot.tree.command(name="sellallfish", description="Sell your entire fish inventory at once.")
async def sellallfish(interaction: discord.Interaction):
    rows = await asyncio.to_thread(get_user_fish, interaction.user.id)
    if not rows:
        await interaction.response.send_message("🎣 Nothing to sell — your bucket's empty!", ephemeral=True)
        return

    total = sum(r[5] for r in rows)
    for fid, *_ in rows:
        await asyncio.to_thread(remove_fish, interaction.user.id, fid)
    new_balance = await asyncio.to_thread(adjust_balance, interaction.user.id, total)

    await interaction.response.send_message(f"💰 Sold {len(rows)} fish for **{total}** coins total! Balance: **{new_balance}**")

@bot.tree.command(name="fishinventory", description="See your caught fish.")
async def fishinventory(interaction: discord.Interaction):
    rows = await asyncio.to_thread(get_user_fish, interaction.user.id)
    if not rows:
        await interaction.response.send_message("🎣 Your bucket's empty — go `/fish` for something!", ephemeral=True)
        return

    lines = []
    for fid, species, rarity, size, weight, price in rows[:25]:  # cap display
        emoji = RARITY_EMOJI.get(rarity, "🐟")
        lines.append(f"{emoji} `#{fid}` {species} — {size}\" / {weight}lb — {price} coins")

    total_value = sum(r[5] for r in rows)
    await interaction.response.send_message(
        f"**🪣 Your fish ({len(rows)} total, {total_value} coins if sold all):**\n" + "\n".join(lines),
        ephemeral=True
    )

@bot.tree.command(name="fishdex", description="See every fish species and your personal bests.")
async def fishdex(interaction: discord.Interaction):
    progress = await asyncio.to_thread(get_fishdex_progress, interaction.user.id)

    lines = []
    caught_count = 0
    for species in FISH_CATALOG:
        name = species["name"]
        rarity = species["rarity"]
        emoji = RARITY_EMOJI.get(rarity, "🐟")

        if name in progress:
            best_weight, best_size, count = progress[name]
            lines.append(
                f"{emoji} **{name}** ({rarity.capitalize()}) — "
                f"Best: {best_size}\" / {best_weight}lb — caught {count}x"
            )
            caught_count += 1
        else:
            lines.append(f"⬛ **???** ({rarity.capitalize()}) — not yet caught")

    header = f"📖 **Fishdex: {caught_count}/{len(FISH_CATALOG)} species discovered**\n\n"
    body = "\n".join(lines)

    # Discord message cap safety — split into multiple messages if the dex grows large
    full_text = header + body
    if len(full_text) <= 2000:
        await interaction.response.send_message(full_text, ephemeral=True)
    else:
        await interaction.response.send_message(header, ephemeral=True)
        # send remaining lines in chunks
        chunk = ""
        for line in lines:
            if len(chunk) + len(line) + 1 > 1900:
                await interaction.followup.send(chunk, ephemeral=True)
                chunk = ""
            chunk += line + "\n"
        if chunk:
            await interaction.followup.send(chunk, ephemeral=True)

class FishingView(discord.ui.View):
    def __init__(self, angler_id):
        super().__init__(timeout=120)
        self.angler_id = angler_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.angler_id:
            await interaction.response.send_message("Cast your own line! Use `/fish`.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="🎣 Fish Again", style=discord.ButtonStyle.primary)
    async def fish_again(self, interaction: discord.Interaction, button: discord.ui.Button):
        bait = await asyncio.to_thread(get_bait_count, self.angler_id)
        if bait <= 0:
            await interaction.response.send_message(
                "🪱 You're out of bait! Buy more with `/buybait` or cut a fish with `/baitfish`.",
                ephemeral=True
            )
            return

        await interaction.response.defer()
        await asyncio.to_thread(adjust_bait, self.angler_id, -1)

        result = await asyncio.to_thread(roll_catch, self.angler_id)
        embed, followup_extra = await build_catch_embed(self.angler_id, result)

        new_view = FishingView(self.angler_id)
        await interaction.edit_original_response(embed=embed, view=new_view)

        if followup_extra:
            await interaction.followup.send(followup_extra)

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True

async def build_catch_embed(user_id, result):
    """Returns (embed, extra_followup_text_or_None) for a given catch result."""
    if result["type"] == "nothing":
        embed = discord.Embed(
            title="🎣 Nothing bit...",
            description="The fish aren't biting. Try again!",
            color=discord.Color.light_grey()
        )
        return embed, None

    if result["type"] == "junk":
        query = JUNK_IMAGE_QUERIES.get(result["name"], result["name"])
        image_url = await asyncio.to_thread(get_generic_wiki_image, query)
        embed = discord.Embed(
            title="🎣 You reeled in some junk...",
            description=result["name"].capitalize(),
            color=discord.Color.dark_grey()
        )
        if image_url:
            embed.set_image(url=image_url)
        return embed, None

    if result["type"] == "treasure":
        await asyncio.to_thread(add_treasure, user_id, result["name"], result["rarity"], result["value"])
        _, _, leveled_up = await asyncio.to_thread(add_fishing_xp, user_id, FISHING_XP_REWARDS.get(result["rarity"], 10))

        query = TREASURE_IMAGE_QUERIES.get(result["name"], result["name"])
        image_url = await asyncio.to_thread(get_generic_wiki_image, query)

        emoji = RARITY_EMOJI.get(result["rarity"], "💰")
        color = RARITY_COLORS.get(result["rarity"], discord.Color.gold())
        embed = discord.Embed(
            title=f"{emoji} You found treasure: {result['name']}!",
            description=f"**Rarity:** {result['rarity'].capitalize()}\n**Value:** {result['value']} coins\n*Sell it with `/selltreasure`*",
            color=color
        )
        if image_url:
            embed.set_image(url=image_url)

        extra = None
        if result.get("gear_found"):
            gear_type, gear = result["gear_found"]
            await asyncio.to_thread(grant_gear, user_id, gear_type, gear["key"])
            extra = f"✨ **Incredible!** Tangled in the treasure was a **{gear['name']}**! Use `/equipgear` to equip it!"
        if leveled_up:
            extra = (extra + "\n" if extra else "") + "🎉 **Level up!**"
        return embed, extra

    # result["type"] == "fish"
    image_url = await asyncio.to_thread(get_fish_image, result["species"])
    fish_id = await asyncio.to_thread(add_fish_to_inventory, user_id, result, image_url)

    xp_gain = FISHING_XP_REWARDS.get(result["rarity"], 5)
    new_xp, new_level, leveled_up = await asyncio.to_thread(add_fishing_xp, user_id, xp_gain)

    emoji = RARITY_EMOJI.get(result["rarity"], "🐟")
    color = RARITY_COLORS.get(result["rarity"], discord.Color.default())
    embed = discord.Embed(
        title=f"{emoji} You caught a {result['species']}!",
        description=f"**Rarity:** {result['rarity'].capitalize()}\n"
                     f"**Size:** {result['size_in']}\"  **Weight:** {result['weight_lb']} lb\n"
                     f"**Est. value:** {result['price']} coins\n"
                     f"**+{xp_gain} Fishing XP**",
        color=color
    )
    if image_url:
        embed.set_image(url=image_url)
    embed.set_footer(text=f"Fish ID #{fish_id} — use /sellfish, /baitfish, or /showfish!")

    extra = "🎉 **Level up!**" if leveled_up else None
    return embed, extra

# --- Startup ---
@bot.event
async def on_ready():
    #setting bot presence
    activity = discord.Streaming(
            name="Watching Spongebob probably",
             url="https://www.twitch.tv/kagebot_"
        )
    init_db()
    print("DB Active")
    bot.loop.create_task(queue_worker())
    print("Queue Active")
    prune_task.start()
    print("Prune Active")
    debt_interest_task.start()
    print("Debt interest task active")
    await bot.change_presence(activity=activity, status=discord.Status.online)
    # Sync commands to server
    await bot.tree.sync()
    print(f'Commands synced!')
    
    print("\n--- Servers I'm in ---")
    for guild in bot.guilds:
        print(f"{guild.name} — ID: {guild.id}")
    print("----------------------\n")
    
    # --- Code to have bot leave servers ---
    '''
    servers_to_leave = [994821984116547654, 1079658972371505212]  # replace with real IDs
    for gid in servers_to_leave:
        g = bot.get_guild(gid)
        if g:
            await g.leave()
            print(f"👋 Left {g.name}")
    '''
    
    print(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")

    VERSION = "v3.0"
    startup_msg = (
        f"**{bot.user.name} is live!**\n"
        f"Version: `{VERSION}`\n"
    )

    for guild in bot.guilds:
        sent = False
        for channel in guild.text_channels:
            if isinstance(channel, discord.TextChannel) and channel.permissions_for(guild.me).send_messages:
                try:
                    #await channel.send(startup_msg)
                    print(f"✅ Sent startup message in '{guild.name}' → #{channel.name}")
                    sent = True
                    break
                except Exception as e:
                    print(f"⚠️ Failed to send to '{guild.name}/#{channel.name}': {e}")
        if not sent:
            print(f"❌ Could not send startup message in '{guild.name}' (no suitable channel found)")
    print("--------")

# --- Commands ---
@bot.command()
async def ping(ctx):
    """Check bot latency"""
    latency = round(bot.latency * 1000)  # Convert to ms
    await ctx.send(f'Pong! {latency}ms')

# --- SLASH COMMANDS ---
@bot.tree.command(name="echo", description="Repeats your message")
async def echo(interaction: discord.Interaction, message: str):
    """Slash command to repeat user input"""
    await interaction.response.send_message(f"Echo: {message}")

@bot.tree.command(name="ping", description="Responds with Pong! and the bot's latency.")
async def ping(interaction: discord.Interaction):
    latency_ms = round(bot.latency * 1000)
    await interaction.response.send_message(f"🏓 Pong! Latency: {latency_ms}ms")

@bot.tree.command(name="timestamp", description="Convert a date/time to a Discord timestamp everyone can see in their own timezone.")
@app_commands.describe(
    date="Date in MM/DD/YYYY format (e.g. 07/04/2026)",
    time="Time in HH:MM AM/PM format (e.g. 2:00 PM)",
    timezone="Your timezone abbreviation (e.g. MST, PST, EST)"
)
async def timestamp(interaction: discord.Interaction, date: str, time: str, timezone: str):
    tz_key = timezone.strip().upper()

    if tz_key not in TIMEZONES:
        await interaction.response.send_message(
            f"⛔ Unknown timezone `{timezone}`. Try one of: {', '.join(TIMEZONES.keys())}",
            ephemeral=True
        )
        return

    try:
        dt_str = f"{date} {time}"
        naive_dt = datetime.strptime(dt_str, "%m/%d/%Y %I:%M %p")
        tz = ZoneInfo(TIMEZONES[tz_key])
        localized_dt = naive_dt.replace(tzinfo=tz)
        unix_ts = int(localized_dt.timestamp())
    except ValueError:
        await interaction.response.send_message(
            "⛔ Couldn't parse that. Use formats like `07/04/2026` and `2:00 PM`.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"🕒 Here's your timestamp:\n"
        f"`<t:{unix_ts}:F>` → <t:{unix_ts}:F>\n"
        f"Relative: <t:{unix_ts}:R>"
    )

@bot.tree.command(name="forgetme", description="Delete your conversation history with the bot.")
async def forgetme(interaction: discord.Interaction):
    def delete_user_data():
        conn = sqlite3.connect("bot_memory.db")
        conn.execute("DELETE FROM conversations WHERE user_id = ?", (str(interaction.user.id),))
        conn.commit()
        conn.close()

    await asyncio.to_thread(delete_user_data)
    await interaction.response.send_message("🧹 Your conversation history has been deleted.", ephemeral=True)

# --- Server Lore ---
@bot.tree.command(name="remember", description="Teach the bot a fact/lore about this server.")
@app_commands.describe(fact="What should the bot remember? e.g. 'Steve is banned from the kitchen'")
async def remember(interaction: discord.Interaction, fact: str):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server, not DMs.", ephemeral=True)
        return

    current_count = await asyncio.to_thread(count_server_facts, interaction.guild.id)
    if current_count >= MAX_FACTS_PER_SERVER:
        await interaction.response.send_message(
            f"⚠️ This server already has {current_count}/{MAX_FACTS_PER_SERVER} facts saved — "
            f"the max I can remember. Use `/facts` to see them and `/forgetfact` to clear some out first.",
            ephemeral=True
        )
        return

    await asyncio.to_thread(add_server_fact, interaction.guild.id, interaction.user.id, fact)
    remaining = MAX_FACTS_PER_SERVER - current_count - 1
    await interaction.response.send_message(f"🧠 Got it, I'll remember: *{fact}* ({remaining} slots left)")

@bot.tree.command(name="facts", description="List things the bot remembers about this server.")
async def facts(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server, not DMs.", ephemeral=True)
        return

    rows = await asyncio.to_thread(get_server_facts, interaction.guild.id)
    if not rows:
        await interaction.response.send_message("I don't remember anything about this server yet!", ephemeral=True)
        return

    fact_list = "\n".join(f"`#{fid}` — {fact}" for fid, fact in rows)
    await interaction.response.send_message(f"**Things I remember about this server:**\n{fact_list}", ephemeral=True)

@bot.tree.command(name="forgetfact", description="Delete a specific server fact by ID (see /facts for IDs).")
@app_commands.describe(fact_id="The ID number shown in /facts")
async def forgetfact(interaction: discord.Interaction, fact_id: int):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server, not DMs.", ephemeral=True)
        return

    await asyncio.to_thread(delete_server_fact, interaction.guild.id, fact_id)
    await interaction.response.send_message(f"🧹 Deleted fact `#{fact_id}` (if it existed).", ephemeral=True)

@bot.tree.command(name="addglobalfact", description="[Owner only] Add a fact the bot always knows, across all servers.")
@app_commands.describe(fact="The fact to remember globally")
async def addglobalfact(interaction: discord.Interaction, fact: str):
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message("⛔ This command is owner-only.", ephemeral=True)
        return

    await asyncio.to_thread(add_global_fact, interaction.user.id, fact)
    await interaction.response.send_message(f"🌐 Global fact added: *{fact}*", ephemeral=True)

@bot.tree.command(name="globalfacts", description="[Owner only] List all global facts.")
async def globalfacts(interaction: discord.Interaction):
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message("⛔ This command is owner-only.", ephemeral=True)
        return

    rows = await asyncio.to_thread(get_global_facts)
    if not rows:
        await interaction.response.send_message("No global facts set.", ephemeral=True)
        return

    fact_list = "\n".join(f"`#{fid}` — {fact}" for fid, fact in rows)
    await interaction.response.send_message(f"**🌐 Global facts:**\n{fact_list}", ephemeral=True)

@bot.tree.command(name="removeglobalfact", description="[Owner only] Remove a global fact by ID.")
@app_commands.describe(fact_id="The ID shown in /globalfacts")
async def removeglobalfact(interaction: discord.Interaction, fact_id: int):
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message("⛔ This command is owner-only.", ephemeral=True)
        return

    await asyncio.to_thread(delete_global_fact, fact_id)
    await interaction.response.send_message(f"🧹 Deleted global fact `#{fact_id}` (if it existed).", ephemeral=True)

# --- Bot PVP Enable Command(Admins only) ---
@bot.tree.command(name="toggleinsults", description="Turn bot-vs-bot insults on or off for this server.")
@app_commands.describe(enabled="True to enable insults, False to disable")
@app_commands.checks.has_permissions(manage_guild=True)
async def toggleinsults(interaction: discord.Interaction, enabled: bool):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server.", ephemeral=True)
        return

    await asyncio.to_thread(set_insults_enabled, interaction.guild.id, enabled)
    state = "enabled" if enabled else "disabled"
    await interaction.response.send_message(f"⚙️ Bot PVP is now **{state}** for this server.")

# --- fun commands ---
@bot.tree.command(name="roll", description="Roll a die (e.g. d6, d20).")
@app_commands.describe(
    dice="Dice notation like d6, d20, or 2d6 for multiple dice",
)
async def roll(interaction: discord.Interaction, dice: str = "d20"):
    dice = dice.strip().lower()
    match = re.fullmatch(r"(\d*)d(\d+)", dice)

    if not match:
        await interaction.response.send_message(
            "⛔ Invalid format. Use something like `d20`, `d6`, or `2d6`.",
            ephemeral=True
        )
        return

    count_str, sides_str = match.groups()
    count = int(count_str) if count_str else 1
    sides = int(sides_str)

    if count < 1 or count > 20:
        await interaction.response.send_message("⛔ Roll between 1 and 20 dice at a time.", ephemeral=True)
        return
    if sides < 2 or sides > 1000:
        await interaction.response.send_message("⛔ Dice sides must be between 2 and 1000.", ephemeral=True)
        return

    rolls = [random.randint(1, sides) for _ in range(count)]
    total = sum(rolls)

    if count == 1:
        await interaction.response.send_message(f"🎲 Rolled a d{sides}: **{rolls[0]}**")
    else:
        rolls_str = ", ".join(str(r) for r in rolls)
        await interaction.response.send_message(
            f"🎲 Rolled {count}d{sides}: [{rolls_str}] → **Total: {total}**"
        )

@bot.tree.command(name="coinflip", description="Flip a coin.")
async def coinflip(interaction: discord.Interaction):
    result = random.choice(["Heads", "Tails"])
    emoji = "🪙"
    await interaction.response.send_message(f"{emoji} **{result}!**")

# --- Gambling Commands ---
SLOT_SYMBOLS = ["🍒", "🍋", "🍊", "🍇", "💎", "7️⃣"]
PAYOUTS = {"🍒": 2, "🍋": 3, "🍊": 4, "🍇": 5, "💎": 10, "7️⃣": 20}
TWO_MATCH_MULTIPLIER = 1.5

@bot.tree.command(name="slots", description=f"Bet coins on a slot machine spin (min bet: {MIN_BET}).")
@app_commands.describe(bet="How many coins to bet")
async def slots(interaction: discord.Interaction, bet: int):
    if bet < MIN_BET:
        await interaction.response.send_message(f"⛔ Minimum bet is **{MIN_BET}** coins.", ephemeral=True)
        return

    balance, debt_since = await asyncio.to_thread(get_account, interaction.user.id)

    blocked, remaining = is_blocked_for_debt(debt_since)
    if blocked:
        await interaction.response.send_message(
            f"🚫 You're blocked from playing — you've been in debt for over {DEBT_TIME_LIMIT_HOURS}h. "
            f"Ask someone to `/pay` you, you leech",
            ephemeral=True
        )
        return

    if balance - bet < -MAX_DEBT:
        await interaction.response.send_message(
            f"⛔ That bet would put you too far into debt (max debt: {MAX_DEBT}). "
            f"Your balance: {balance}.",
            ephemeral=True
        )
        return

    reels = [random.choice(SLOT_SYMBOLS) for _ in range(3)]
    display = " | ".join(reels)

    if reels[0] == reels[1] == reels[2]:
        winnings = bet * PAYOUTS[reels[0]]
        net = winnings - bet
        result_text = f"🎉 **JACKPOT!** Three {reels[0]} — you win **{winnings}** coins!"
    elif reels[0] == reels[1] or reels[1] == reels[2] or reels[0] == reels[2]:
        winnings = int(bet * TWO_MATCH_MULTIPLIER)
        net = winnings - bet
        result_text = f"✨ Two matching symbols — you win **{winnings}** coins!"
    else:
        net = -bet
        result_text = f"💸 No match — you lose **{bet}** coins."

    new_balance = await asyncio.to_thread(adjust_balance, interaction.user.id, net)

    debt_note = ""
    if new_balance < 0:
        debt_note = f"\n⚠️ You're now in debt ({new_balance}). Pay it off within {DEBT_TIME_LIMIT_HOURS}h or you'll be blocked from playing."

    await interaction.response.send_message(
        f"🎰 [ {display} ]\n{result_text}\nBalance: **{new_balance}** coins{debt_note}"
    )

@bot.tree.command(name="pay", description="Send coins to another user.")
@app_commands.describe(user="Who to send coins to", amount="How many coins to send")
async def pay(interaction: discord.Interaction, user: discord.Member, amount: int):
    if amount <= 0:
        await interaction.response.send_message("⛔ Amount must be positive.", ephemeral=True)
        return
    if user.id == interaction.user.id:
        await interaction.response.send_message("⛔ You can't pay yourself.", ephemeral=True)
        return
    if user.bot:
        await interaction.response.send_message("⛔ You can't pay a bot.", ephemeral=True)
        return

    sender_balance, _ = await asyncio.to_thread(get_account, interaction.user.id)
    if sender_balance < amount:
        await interaction.response.send_message(
            f"⛔ You only have **{sender_balance}** coins — can't send {amount}.",
            ephemeral=True
        )
        return

    await asyncio.to_thread(adjust_balance, interaction.user.id, -amount)
    new_receiver_balance = await asyncio.to_thread(adjust_balance, user.id, amount)

    cleared_note = " Their debt is now cleared, we'll see for how long..." if new_receiver_balance >= 0 else ""
    await interaction.response.send_message(
        f"💸 {interaction.user.mention} sent **{amount}** coins to {user.mention}.{cleared_note}"
    )

@bot.tree.command(name="leaderboard", description="See the top coin balances in this server.")
async def leaderboard(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server, not DMs.", ephemeral=True)
        return

    # Pull more rows than needed since some will get filtered out (not in this server)
    rows = await asyncio.to_thread(get_leaderboard, 50)

    if not rows:
        await interaction.response.send_message("No one has any coins yet!", ephemeral=True)
        return

    # Filter to only members currently in this server
    filtered = []
    for user_id, bal in rows:
        member = interaction.guild.get_member(int(user_id))
        if member:
            filtered.append((member, bal))
        if len(filtered) >= 10:
            break

    if not filtered:
        await interaction.response.send_message("Everyone is poor", ephemeral=True)
        return

    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (member, bal) in enumerate(filtered):
        prefix = medals[i] if i < 3 else f"`#{i+1}`"
        lines.append(f"{prefix} {member.display_name} — **{bal}** coins")

    await interaction.response.send_message("**💰 Leaderboard**\n" + "\n".join(lines))

@bot.tree.command(name="balance", description="Check your coin balance.")
async def balance(interaction: discord.Interaction):
    bal, debt_since = await asyncio.to_thread(get_account, interaction.user.id)

    if debt_since:
        blocked, remaining = is_blocked_for_debt(debt_since)
        if blocked:
            status = "🚫 **BLOCKED** — pay off your debt or get someone to `/pay` you."
        else:
            hours, rem = divmod(int(remaining.total_seconds()), 3600)
            minutes = rem // 60
            status = f"⚠️ In debt — {hours}h {minutes}m left before you're blocked from playing."
        await interaction.response.send_message(f"💰 Balance: **{bal}** coins\n{status}")
    else:
        await interaction.response.send_message(f"💰 You have **{bal}** coins.")

@bot.tree.command(name="daily", description=f"Claim your daily {DAILY_AMOUNT} coin bonus.")
async def daily(interaction: discord.Interaction):
    last_daily_str = await asyncio.to_thread(get_last_daily, interaction.user.id)

    if last_daily_str:
        last_daily = datetime.fromisoformat(last_daily_str)
        elapsed = datetime.utcnow() - last_daily
        cooldown = timedelta(hours=DAILY_COOLDOWN_HOURS)
        if elapsed < cooldown:
            remaining = cooldown - elapsed
            hours, rem = divmod(int(remaining.total_seconds()), 3600)
            minutes = rem // 60
            await interaction.response.send_message(
                f"⏳ You already claimed your daily bonus. Come back in **{hours}h {minutes}m**.",
                ephemeral=True
            )
            return

    new_balance = await asyncio.to_thread(claim_daily, interaction.user.id)
    await interaction.response.send_message(
        f"🎁 You claimed your daily **{DAILY_AMOUNT}** coins! Balance: **{new_balance}**"
    )

@daily.error
async def daily_error(interaction: discord.Interaction, error):
    print(f"⚠️ Daily command error: {error}")
    await interaction.response.send_message("⚠️ Something went wrong with the daily command.", ephemeral=True)

@bot.tree.command(name="blackjack", description=f"Play blackjack (min bet: {MIN_BET}).")
@app_commands.describe(bet="How many coins to bet")
@app_commands.checks.cooldown(1, 10.0)
async def blackjack(interaction: discord.Interaction, bet: int):
    if bet < MIN_BET:
        await interaction.response.send_message(f"⛔ Minimum bet is **{MIN_BET}** coins.", ephemeral=True)
        return

    balance, debt_since = await asyncio.to_thread(get_account, interaction.user.id)

    blocked, remaining = is_blocked_for_debt(debt_since)
    if blocked:
        await interaction.response.send_message(
            f"🚫 You're blocked from playing due to debt. Ask someone to `/pay` you first!",
            ephemeral=True
        )
        return

    if balance - bet < -MAX_DEBT:
        await interaction.response.send_message(
            f"⛔ That bet would put you too far into debt (max debt: {MAX_DEBT}). Your balance: {balance}.",
            ephemeral=True
        )
        return

    # How much additional bet (beyond the original) is affordable if they double down
    max_double_bet = (balance + MAX_DEBT)  # total room before hitting MAX_DEBT

    deck = new_deck()
    player_hand = [deck.pop(), deck.pop()]
    dealer_hand = [deck.pop(), deck.pop()]

    view = BlackjackView(interaction.user.id, bet, deck, player_hand, dealer_hand, max_double_bet)

    if hand_value(player_hand) == 21:
        for child in view.children:
            child.disabled = True
        winnings = int(bet * 1.5)
        new_balance = await asyncio.to_thread(adjust_balance, interaction.user.id, winnings)
        embed = view.build_embed(reveal_dealer=True, result_text=f"🂡 **BLACKJACK!** You win **{winnings}** coins!\nBalance: **{new_balance}**")
        await interaction.response.send_message(embed=embed, view=view)
        return

    embed = view.build_embed()
    await interaction.response.send_message(embed=embed, view=view)

@blackjack.error
async def blackjack_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.errors.CommandOnCooldown):
        await interaction.response.send_message(
            f"⏳ Slow down! Try again in {error.retry_after:.1f}s.", ephemeral=True
        )
    else:
        print(f"⚠️ Blackjack command error: {error}")

@bot.tree.command(name="withdraw", description=f"Withdraw coins, going into debt if needed (max debt: {MAX_DEBT}).")
@app_commands.describe(amount="How many coins to withdraw")
async def withdraw(interaction: discord.Interaction, amount: int):
    if amount <= 0:
        await interaction.response.send_message("⛔ Amount must be positive.", ephemeral=True)
        return

    balance, debt_since = await asyncio.to_thread(get_account, interaction.user.id)

    blocked, remaining = is_blocked_for_debt(debt_since)
    if blocked:
        await interaction.response.send_message(
            f"🚫 You're blocked due to debt — pay it off or get someone to `/pay` you first.",
            ephemeral=True
        )
        return

    if balance - amount < -MAX_DEBT:
        max_withdrawable = balance + MAX_DEBT
        await interaction.response.send_message(
            f"⛔ You can only withdraw up to **{max_withdrawable}** coins before hitting the debt limit (max debt: {MAX_DEBT}).",
            ephemeral=True
        )
        return

    new_balance = await asyncio.to_thread(adjust_balance, interaction.user.id, -amount)

    debt_note = ""
    if new_balance < 0:
        debt_note = f"\n⚠️ You're now in debt ({new_balance}). It grows by {DEBT_DAILY_INTEREST}/day and must be paid off within {DEBT_TIME_LIMIT_HOURS}h or you'll be blocked from playing."

    await interaction.response.send_message(
        f"💵 Withdrew **{amount}** coins. Balance: **{new_balance}**{debt_note}"
    )

# --- DND Adventure commands ---
DM_SYSTEM_PROMPT = (
    "You are a creative, engaging Dungeon Master running a collaborative text adventure "
    "for multiple players in a Discord thread. Narrate vividly but concisely — "
    "2 short paragraphs MAXIMUM, aim for under 120 words. "
    "React to player actions with consequences, introduce NPCs, obstacles, and plot hooks. "
    "Never take actions on behalf of players — describe the world and prompt them for what they do next. "
    "Keep the tone consistent with the campaign setting. Address multiple players by name when relevant."
)

@bot.tree.command(name="startadventure", description="Start a text-based DnD-style adventure in this channel.")
@app_commands.describe(setting="Briefly describe the setting/premise (e.g. 'a haunted pirate ship')")
async def startadventure(interaction: discord.Interaction, setting: str):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server.", ephemeral=True)
        return

    await interaction.response.defer()

    thread = await interaction.channel.create_thread(
        name=f"🗡️ Adventure: {setting[:50]}",
        type=discord.ChannelType.public_thread
    )

    await asyncio.to_thread(create_adventure_session, thread.id, interaction.guild.id, setting, interaction.user.id)
    await asyncio.to_thread(add_adventure_participant, thread.id, interaction.user.id, interaction.user.display_name)

    queue_size = request_queue.qsize()
    await request_queue.put({
        "job_type": "adventure_start",
        "thread": thread,
        "setting": setting,
        "starter_name": interaction.user.display_name
    })

    join_hint = f"Others can join with `/joinadventure` in this thread!"
    if queue_size > 0:
        await interaction.followup.send(f"🎲 Adventure thread created: {thread.mention} — queued (#{queue_size + 1}). {join_hint}")
    else:
        await interaction.followup.send(f"🎲 Adventure thread created: {thread.mention} — the DM is preparing the scene! {join_hint}")

@bot.tree.command(name="endadventure", description="End the current adventure in this thread.")
async def endadventure(interaction: discord.Interaction):
    if not isinstance(interaction.channel, discord.Thread) or not await asyncio.to_thread(is_active_adventure, interaction.channel.id):
        await interaction.response.send_message("⚠️ This isn't an active adventure thread.", ephemeral=True)
        return

    await asyncio.to_thread(end_adventure_session, interaction.channel.id)
    await interaction.response.send_message("📕 The adventure has ended. Thanks for playing!")

@bot.tree.command(name="joinadventure", description="Join the adventure happening in this thread.")
async def joinadventure(interaction: discord.Interaction):
    if not isinstance(interaction.channel, discord.Thread) or not await asyncio.to_thread(is_active_adventure, interaction.channel.id):
        await interaction.response.send_message("⚠️ This isn't an active adventure thread.", ephemeral=True)
        return

    already_in = await asyncio.to_thread(is_adventure_participant, interaction.channel.id, interaction.user.id)
    if already_in:
        await interaction.response.send_message("You're already in this adventure!", ephemeral=True)
        return

    await asyncio.to_thread(add_adventure_participant, interaction.channel.id, interaction.user.id, interaction.user.display_name)
    await interaction.response.send_message(f"🗡️ **{interaction.user.display_name}** has joined the adventure!")

@bot.tree.command(name="leaveadventure", description="Leave the adventure in this thread.")
async def leaveadventure(interaction: discord.Interaction):
    if not isinstance(interaction.channel, discord.Thread):
        await interaction.response.send_message("⚠️ This isn't an adventure thread.", ephemeral=True)
        return

    await asyncio.to_thread(remove_adventure_participant, interaction.channel.id, interaction.user.id)
    await interaction.response.send_message(f"👋 **{interaction.user.display_name}** has left the adventure.")

@bot.tree.command(name="adventureplayers", description="List who's in this adventure.")
async def adventureplayers(interaction: discord.Interaction):
    if not isinstance(interaction.channel, discord.Thread) or not await asyncio.to_thread(is_active_adventure, interaction.channel.id):
        await interaction.response.send_message("⚠️ This isn't an active adventure thread.", ephemeral=True)
        return

    players = await asyncio.to_thread(get_adventure_participants, interaction.channel.id)
    if not players:
        await interaction.response.send_message("No one has joined yet!", ephemeral=True)
        return

    await interaction.response.send_message(f"🗡️ **Current players:** {', '.join(players)}", ephemeral=True)

# --- Server Persona Commands ---
@bot.tree.command(name="persona", description="See this server's current AI personality.")
async def persona(interaction: discord.Interaction):
    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server.", ephemeral=True)
        return

    custom = await asyncio.to_thread(get_server_persona, interaction.guild.id)
    if custom:
        await interaction.response.send_message(f"🎭 Current custom persona:\n> {custom}", ephemeral=True)
    else:
        await interaction.response.send_message("🎭 This server is using the default personality.", ephemeral=True)

@bot.tree.command(name="ownersetpersona", description="[Owner only] Set a persona for any server the bot is in.")
@app_commands.describe(guild_id="The server ID to set a persona for", persona="The persona description")
async def ownersetpersona(interaction: discord.Interaction, guild_id: str, persona: str):
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message("⛔ Owner only.", ephemeral=True)
        return

    guild = bot.get_guild(int(guild_id))
    if not guild:
        await interaction.response.send_message(f"⛔ I'm not in a server with ID `{guild_id}`.", ephemeral=True)
        return

    await asyncio.to_thread(set_server_persona, int(guild_id), persona)
    await interaction.response.send_message(f"🎭 Persona set for **{guild.name}**:\n> {persona}", ephemeral=True)

@bot.tree.command(name="resetpersona", description="[Owner only] Reset a server back to the bot's default personality.")
async def resetpersona(interaction: discord.Interaction):
    if interaction.user.id != BOT_OWNER_ID:
        await interaction.response.send_message("⛔ This command is owner-only.", ephemeral=True)
        return

    if not interaction.guild:
        await interaction.response.send_message("⚠️ This only works in a server.", ephemeral=True)
        return

    await asyncio.to_thread(clear_server_persona, interaction.guild.id)
    await interaction.response.send_message("🎭 Persona reset to default for this server.")

@ownersetpersona.error
async def setpersona_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.errors.MissingPermissions):
        await interaction.response.send_message("⛔ You need **Manage Server** permission to do that.", ephemeral=True)

@resetpersona.error
async def resetpersona_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.errors.MissingPermissions):
        await interaction.response.send_message("⛔ You need **Manage Server** permission to do that.", ephemeral=True)

# --- Bot PVP enable ---    
@toggleinsults.error
async def toggleinsults_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.errors.MissingPermissions):
        await interaction.response.send_message(
            "⛔ You need the **Manage Server** permission to do that.", ephemeral=True
        ) 
 
@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        await ctx.send("⚠️ Command not found. Try `!help`")
    elif isinstance(error, commands.MissingPermissions):
        await ctx.send("❌ You lack permissions for this command!")

# Command-specific error handling
@ping.error
async def ping_error(interaction: discord.Interaction, error):
    if interaction.response.is_done():
        await interaction.followup.send(f"⛔ Ping command failed: {error}", ephemeral=True)
    else:
        await interaction.response.send_message(f"⛔ Ping command failed: {error}", ephemeral=True)

# --- loop checks ---

# Memory Pruning
@tasks.loop(hours=24)
async def prune_task():
    await asyncio.to_thread(prune_old_messages, 30)
    print("🧹 Pruned messages older than 30 days")

@tasks.loop(hours=24)
async def debt_interest_task():
    affected = await asyncio.to_thread(apply_daily_debt_interest)
    print(f"💸 Applied daily debt interest to {affected} user(s)")

# --- AI Chat Summary ---
@bot.tree.command(name="summarize", description="Summarize the recent conversation in a channel.")
@app_commands.describe(
    count="How many recent messages to summarize (default 50, max 200)",
    channel="Which channel to summarize (defaults to this channel)"
)
async def summarize(interaction: discord.Interaction, count: int = 50, channel: discord.TextChannel = None):
    target_channel = channel or interaction.channel

    if count < 5 or count > 200:
        await interaction.response.send_message("⛔ Please choose between 5 and 200 messages.", ephemeral=True)
        return

    # Check the bot can actually read the target channel
    if not target_channel.permissions_for(interaction.guild.me).read_message_history:
        await interaction.response.send_message(
            f"⛔ I don't have permission to read message history in {target_channel.mention}.",
            ephemeral=True
        )
        return

    # Check the user themselves can see that channel too (avoid leaking private channel content)
    if not target_channel.permissions_for(interaction.user).view_channel:
        await interaction.response.send_message(
            f"⛔ You don't have access to {target_channel.mention}.",
            ephemeral=True
        )
        return

    await interaction.response.defer()

    messages_history = []
    async for msg in target_channel.history(limit=count):
        if msg.author.bot or not msg.content.strip():
            continue
        messages_history.append(f"{msg.author.display_name}: {msg.content}")

    if not messages_history:
        await interaction.followup.send(f"⚠️ Not enough recent text messages in {target_channel.mention} to summarize.")
        return

    messages_history.reverse()
    transcript = "\n".join(messages_history)

    queue_size = request_queue.qsize()
    if queue_size >= MAX_QUEUE_SIZE:
        await interaction.followup.send(f"⚠️ I'm swamped right now ({queue_size} requests waiting) — try again in a bit!")
        return
    if queue_size > 0:
        await interaction.followup.send(f"⏳ Queued — you're #{queue_size + 1} in line, hang tight!")

    await request_queue.put({
        "job_type": "summarize",
        "interaction": interaction,
        "transcript": transcript,
        "message_count": len(messages_history),
        "source_channel": target_channel
    })

# --- AI vision describe command ---
@bot.tree.command(name="describe", description="Have the AI describe an attached image.")
@app_commands.describe(image="The image to describe")
async def describe(interaction: discord.Interaction, image: discord.Attachment):
    if not image.content_type or not image.content_type.startswith("image/"):
        await interaction.response.send_message("⛔ That's not an image file.", ephemeral=True)
        return

    await interaction.response.defer()

    data_url = await encode_image_attachment(image)

    queue_size = request_queue.qsize()
    if queue_size >= MAX_QUEUE_SIZE:
        await interaction.followup.send(f"⚠️ I'm swamped right now ({queue_size} requests waiting) — try again in a bit!")
        return
    if queue_size > 0:
        await interaction.followup.send(f"⏳ Queued — you're #{queue_size + 1} in line, hang tight!")

    await request_queue.put({
        "job_type": "describe",
        "interaction": interaction,
        "data_url": data_url,
        "image_url": image.url
    })

# --- MESSAGE HANDLING ---
LM_STUDIO_URL = "http://localhost:1234/v1/chat/completions"

@bot.event
async def on_message(message):
    if message.author == bot.user:
        return

    # Check if this is an active adventure thread FIRST
    in_active_adventure = False
    if isinstance(message.channel, discord.Thread):
        in_active_adventure = await asyncio.to_thread(is_active_adventure, message.channel.id)

    # Auto-translate non-English messages (skip inside adventure threads)
    if not in_active_adventure:
        try:
            detected_lang = await asyncio.to_thread(detect_non_english, message.content)
            if detected_lang:
                async with message.channel.typing():
                    print(f"Translating from detected language: {detected_lang}")
                    translated = await asyncio.to_thread(
                        GoogleTranslator(source="auto", target="en").translate,
                        message.content
                    )
                    embed = discord.Embed(description=translated, color=discord.Color.blurple())
                    embed.set_footer(text=f"Translated from {detected_lang}")
                    await message.reply(embed=embed, mention_author=False)
        except Exception as e:
            print(f"⚠️ Translation error: {e}")

    # Adventure thread handling
    if in_active_adventure:
        is_participant = await asyncio.to_thread(is_adventure_participant, message.channel.id, message.author.id)
        if not is_participant:
            await message.reply(
                "⚔️ You're not in this adventure yet — use `/joinadventure` to jump in!",
                mention_author=False
            )
            return

        queue_size = request_queue.qsize()
        if queue_size >= MAX_QUEUE_SIZE:
            await message.reply(f"⚠️ The DM is swamped ({queue_size} waiting) — try again shortly!", mention_author=False)
            return
        if queue_size > 0:
            await message.reply(f"⏳ Action queued — #{queue_size + 1} in line.", mention_author=False)

        await request_queue.put({
            "job_type": "adventure_turn",
            "thread": message.channel,
            "player_name": message.author.display_name,
            "action_text": message.content
        })
        return # don't fall through to normal trigger/translate logic
    
    msg_lower = message.content.lower()
    is_question_to_bot = is_question_directed_to_kagebot(msg_lower)
    is_trigger = (
        any(message.content.lower().startswith(t) for t in TRIGGERS)
        or bot.user.mentioned_in(message)
        or is_question_to_bot
    )
    
    # Handle phrase-triggered messages
    if not is_trigger:
        # Bot-insult logic for other bots (only on allowed servers)
        if (
            message.author.bot
            and message.author.id != bot.user.id
            and message.guild is not None
            and message.guild.id in ALLOWED_SERVERS
        ):
            insults_on = await asyncio.to_thread(get_insults_enabled, message.guild.id)
            if insults_on:
                reply = f"<@{message.author.id}> {random.choice(insults)}"
                await asyncio.sleep(5)  # small delay to avoid spam
                try:
                    await message.channel.send(reply)
                except Exception as e:
                    print(f"⚠️ Failed to insult bot in #{message.channel.name}: {e}")

        await bot.process_commands(message)
        return

    # Extract user text after trigger phrase
    parts = message.content.split(maxsplit=1)
    user_text = parts[1].strip() if len(parts) > 1 else "..."
    
    # Check for image attachments
    image_data_urls = []
    for attachment in message.attachments:
        if attachment.content_type and attachment.content_type.startswith("image/"):
            data_url = await encode_image_attachment(attachment)
            image_data_urls.append(data_url)

    queue_size = request_queue.qsize()

    if queue_size >= MAX_QUEUE_SIZE:
        await message.reply(
            f"⚠️ I'm busy right now ({queue_size} requests waiting) — try again later!",
            mention_author=False
        )
        return  # don't enqueue, don't process_commands for this trigger

    if queue_size > 0:
        await message.reply(
            f"⏳ I'm currently busy — you're #{queue_size + 1} in line, hang tight!",
            mention_author=False
        )

    await request_queue.put({
        "job_type": "chat",
        "message": message,
        "user_text": user_text,
        "channel_id": message.channel.id,
        "user_id": message.author.id,
        "images": image_data_urls
    })
    await bot.process_commands(message)
    print("Message Sent")

# --- RUN THE BOT ---
if __name__ == "__main__":
    bot.run(os.getenv("DISCORD_TOKEN"))