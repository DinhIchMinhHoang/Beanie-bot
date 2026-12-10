"""
AI Chat Feature Module for Beanie Bot
Handles AI conversation via OpenCode API (OpenAI-compatible),
agent tool dispatch, memory management, and chat commands.
"""

import asyncio
import json
import logging
import gc
import re
from datetime import datetime, timedelta
from discord.ext import commands, tasks
import discord

from core.rate_limiter import RateLimiter
from core.validation import Validator
from core.llm_chain import AllModelsFailed, LLMChain, check_models
from features.agent import TOOL_DEFINITIONS, build_messages, dispatch_tool

CONTEXT_MESSAGES = 60
GUILD_RATE_MAX = 30       # AI requests per guild per minute
MAX_CONCURRENT_LLM = 3    # simultaneous LLM calls across all guilds
TOOL_RESULT_MAX = 4000
MAX_TOOLS_PER_ROUND = 5
MAX_VIEWS_PER_TURN = 3
MAX_PENDING_PER_USER = 2  # queued (not yet running) items per user per guild
_TRIGGER = re.compile(r"^/beanie(\s|$)", re.IGNORECASE)
AI_DOWN_MSG = "😴 AI đang tạm nghỉ, thử lại sau ít phút nhé."
_TOOL_NAMES = {t["function"]["name"] for t in TOOL_DEFINITIONS}
EMPTY_REPLY_MSG = "🤔 Mình chưa nghĩ ra câu trả lời, bạn hỏi lại giúp mình nhé."
FINAL_ANSWER_HINT = ("Đã đủ số lần tra cứu. Hãy trả lời người dùng ngay bây giờ bằng thông tin đã có; "
                     "nếu chưa đủ thông tin, nói rõ phần nào còn thiếu. Không gọi công cụ nữa.")
TOO_MANY_ROUNDS_MSG ="😵 Mình gọi công cụ quá nhiều vòng mà chưa ra kết quả, thử hỏi lại ngắn gọn hơn nhé."


def _valid_json_or_empty(raw):
    """Providers 400 on non-JSON tool arguments echoed in history; replace them with '{}'."""
    try:
        json.loads(raw)
        return raw
    except (TypeError, ValueError):
        return "{}"


def _is_tool_entry(entry):
    return entry["role"] == "tool" or bool(entry.get("tool_calls"))


class AIChatFeature(commands.Cog):
    def __init__(self, bot, openai_client, config, voice_feature=None, economy_feature=None):
        self.bot = bot
        self.tree = bot.tree
        self.openai_client = openai_client
        self.config = config
        self.voice_feature = voice_feature
        self.economy_feature = economy_feature

        self.chat_memory = {}
        self.lockdown = {}
        self.lockdown_until = {}

        self.ai_queues = {}
        self.ai_processing = {}
        self._pending = {}  # (guild_id, user_id) -> queued count
        self._tasks = set()  # strong refs: the loop only keeps weak ones

        self.rate_limiter = RateLimiter(max_calls=10, period_seconds=60, name="ai_chat")
        self.guild_rate_limiter = RateLimiter(max_calls=GUILD_RATE_MAX, period_seconds=60, name="ai_chat_guild")
        self._llm_semaphore = asyncio.Semaphore(MAX_CONCURRENT_LLM)

        self.chain = self._build_chain()
        self.cooldown_check.start()

    def _cfg_num(self, name, default):
        value = getattr(self.config, name, default)
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0
        return value if ok else default

    def get_guild_queue(self, guild_id: int):
        if guild_id not in self.ai_queues:
            self.ai_queues[guild_id] = asyncio.Queue()
        return self.ai_queues[guild_id]

    def get_guild_memory(self, guild_id: int):
        if guild_id not in self.chat_memory:
            self.chat_memory[guild_id] = self._load_memory(guild_id)
        return self.chat_memory[guild_id]

    def _load_memory(self, guild_id: int):
        """Reload the last user/assistant TEXT turns persisted before a restart (no tool internals)."""
        try:
            rows = self._get_storage().load_chat_history(guild_id)
        except Exception:
            logging.exception("Could not reload chat history for guild %s", guild_id)
            return []
        entries = []
        for row in rows:
            try:
                data = json.loads(row[row.index("{"):])
            except (ValueError, TypeError, AttributeError):
                continue
            if not isinstance(data, dict):
                continue
            if data.get("role") == "wipe":
                entries = []
            elif (data.get("role") in ("user", "assistant") and isinstance(data.get("content"), str)
                  and not data.get("tool_calls")):
                entry = {"role": data["role"], "content": data["content"]}
                if isinstance(data.get("user"), str):
                    entry["user"] = data["user"]
                entries.append(entry)
        return entries[-CONTEXT_MESSAGES:]

    def get_context(self, guild_id: int):
        memory = self.get_guild_memory(guild_id)
        return [f"[{m['role']}] {m.get('content', '')}" for m in memory]

    def _get_storage(self):
        return self.config.get_storage()

    @staticmethod
    def turn_count(memory):
        """User + final assistant entries only: tool plumbing does not use up the lockdown budget."""
        return sum(1 for m in memory if not _is_tool_entry(m))

    def _trim(self, memory):
        """Drop oldest entries beyond MEMORY_LIMIT, then any group the cut left orphaned."""
        while memory and self.turn_count(memory) > self.config.MEMORY_LIMIT:
            memory.pop(0)
            while memory and _is_tool_entry(memory[0]):
                memory.pop(0)

    def _persist(self, guild_id: int, entry):
        if _is_tool_entry(entry):
            return
        try:
            self._get_storage().append_chat_history(
                guild_id, entry["role"], json.dumps(entry, default=str), self.config.MEMORY_LIMIT)
        except Exception as e:
            logging.error(f"Failed to write chat history for guild {guild_id}: {e}")

    def add_to_memory(self, guild_id: int, role: str, content=None, tool_calls=None,
                      tool_call_id=None, user_name=None, persist=True):
        now_vn = datetime.now(self.config.VIETNAM_TZ)
        memory = self.get_guild_memory(guild_id)
        entry = {"role": role, "time": now_vn}
        if content is not None:
            entry["content"] = content
        if tool_calls is not None:
            entry["tool_calls"] = tool_calls
        if tool_call_id is not None:
            entry["tool_call_id"] = tool_call_id
        if user_name is not None:
            entry["user"] = user_name
        memory.append(entry)
        self._trim(memory)
        if persist:
            self._persist(guild_id, entry)
        return entry

    def clear_memory(self, guild_id: int):
        # In place: the running queue holds a reference to this very list.
        self.get_guild_memory(guild_id).clear()
        try:  # marker so a restart does not reload what was wiped
            self._get_storage().append_chat_history(
                guild_id, "wipe", json.dumps({"role": "wipe"}), self.config.MEMORY_LIMIT)
        except Exception:
            logging.exception("Could not persist wipe marker for guild %s", guild_id)
        gc.collect()

    def check_lockdown(self, guild_id: int):
        now_vn = datetime.now(self.config.VIETNAM_TZ)
        is_locked = self.lockdown.get(guild_id, False)
        lockdown_until = self.lockdown_until.get(guild_id)

        if is_locked and lockdown_until and now_vn >= lockdown_until:
            self.lockdown[guild_id] = False
            self.lockdown_until[guild_id] = None
            self.clear_memory(guild_id)
            return True
        return False

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot:
            return
        if not message.guild:
            return
        if not _TRIGGER.match(message.content):
            return

        guild_id = message.guild.id
        user_id = message.author.id

        allowed, wait_seconds = self.rate_limiter.is_allowed(user_id)
        if not allowed:
            await message.reply(f"⏱️ Rate limited. Please wait {wait_seconds:.0f} seconds.", delete_after=5)
            return
        allowed, wait_seconds = self.guild_rate_limiter.is_allowed(guild_id)
        if not allowed:
            await message.reply(f"⏱️ Server đang gửi quá nhiều yêu cầu AI. Thử lại sau {wait_seconds:.0f}s.", delete_after=5)
            return

        is_locked = self.lockdown.get(guild_id, False)
        if is_locked:
            await message.reply("⏳ AI Chat is cooling down. Please wait.")
            return

        text = message.content[len("/beanie"):].strip()

        if not text:
            await message.reply("Please type something after /beanie!")
            return

        is_valid, error_msg = Validator.validate_message(text, max_length=500)
        if not is_valid:
            await message.reply(f"❌ Invalid message: {error_msg}", delete_after=5)
            return

        key = (guild_id, user_id)
        if self._pending.get(key, 0) >= MAX_PENDING_PER_USER:
            await message.reply("⏳ Bạn đã có 2 yêu cầu đang chờ, đợi mình trả lời xong đã nhé.",
                                delete_after=5, allowed_mentions=discord.AllowedMentions.none())
            return
        queue = self.get_guild_queue(guild_id)
        self._pending[key] = self._pending.get(key, 0) + 1
        await queue.put((message, text))

        # Flag is set at scheduling time (no await between check and set), reset in process_guild_queue's finally.
        if not self.ai_processing.get(guild_id, False):
            self.ai_processing[guild_id] = True
            self._spawn(self.process_guild_queue(guild_id))

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _build_chain(self):
        models = getattr(self.config, "OPENROUTER_MODELS", None)
        if not (isinstance(models, (list, tuple)) and models and all(isinstance(m, str) for m in models)):
            models = [self.config.OPENROUTER_MODEL]

        async def call(model, messages, tools):
            # no 'provider'/'models' extra_body: order and cost are controlled client-side
            extra = {"tools": tools, "tool_choice": "auto"} if tools else {}  # final no-tools call omits both
            return await asyncio.wait_for(
                self.openai_client.chat.completions.create(
                    model=model,
                    messages=messages,
                    max_tokens=int(self._cfg_num("AI_MAX_TOKENS", 2000)),
                    **extra,
                ),
                timeout=self._cfg_num("AI_TIMEOUT_SECONDS", 45),
            )

        return LLMChain(
            models, call,
            retries=int(self._cfg_num("AI_RETRIES_PER_MODEL", 2)),
            free_base=self._cfg_num("AI_FREE_COOLDOWN_BASE_SECONDS", 600),
            cooldown_max=self._cfg_num("AI_COOLDOWN_MAX_SECONDS", 3600),
            paid_daily_limit=self._cfg_num("AI_PAID_DAILY_LIMIT", 300),
        )

    async def _llm(self, messages, tools=TOOL_DEFINITIONS):
        async with self._llm_semaphore:
            return await self.chain.complete(messages, tools)

    async def cog_load(self):
        async def check():
            try:
                await asyncio.wait_for(check_models(self.chain.models), timeout=10)
            except Exception as e:
                logging.warning("llm_catalog_check failed: %s", type(e).__name__)
        self._spawn(check())

    async def _run_turn(self, guild_id, message, text, turn_entries, user_entry):
        """One user turn: LLM <-> tools loop. Returns (reply_text, views). Entries it adds go to turn_entries."""
        # the user entry is already in memory, so build the context without it (it is appended as the last message)
        prior = [e for e in self.get_guild_memory(guild_id) if e is not user_entry]
        messages = build_messages(prior, f"{message.author.display_name}: {text}", max_context=CONTEXT_MESSAGES)
        ctx = {
            "guild_id": guild_id,
            "user_id": message.author.id,
            "channel": message.channel,
            "bot": self.bot,
            "storage": self._get_storage(),
            "config": self.config,
            "voice_feature": self.voice_feature,
            "economy_feature": self.economy_feature,
            "minecraft_feature": self._get_minecraft_feature(),
            "views": [],
        }
        max_rounds = int(self._cfg_num("AI_MAX_TOOL_ROUNDS", 4))
        rounds = 0
        while True:
            response, model = await self._llm(messages)
            msg = response.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None)
            if not tool_calls:
                reply = msg.content or ""
                return (reply or (EMPTY_REPLY_MSG if not ctx["views"] else "")), ctx["views"]
            if rounds >= max_rounds:
                # the unanswered tool_calls message is not in `messages` yet, so no orphan tool ids; hint is in-turn only
                try:
                    final, _ = await self._llm(messages + [{"role": "system", "content": FINAL_ANSWER_HINT}], None)
                    final_msg = final.choices[0].message
                    reply = "" if getattr(final_msg, "tool_calls", None) else (final_msg.content or "")
                except Exception:
                    logging.warning("AI chat: final no-tools call failed", exc_info=True)
                    reply = ""
                return (reply or TOO_MANY_ROUNDS_MSG), ctx["views"]
            rounds += 1

            api_calls = [{
                "id": tc.id, "type": "function",
                "function": {"name": tc.function.name, "arguments": _valid_json_or_empty(tc.function.arguments)},
            } for tc in tool_calls]
            messages.append({"role": "assistant", "content": None, "tool_calls": api_calls})
            turn_entries.append(self.add_to_memory(guild_id, "assistant", tool_calls=api_calls, persist=False))

            bad = False
            for idx, call in enumerate(api_calls):
                # parse the model's raw args (not the sanitised copy) so bad JSON still yields the error result
                name, raw_args = call["function"]["name"], tool_calls[idx].function.arguments or "{}"
                if idx >= MAX_TOOLS_PER_ROUND:  # still answer every tool_call id: no orphan tool messages
                    result = "bỏ qua: quá nhiều tool trong một lượt"
                    messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                    turn_entries.append(
                        self.add_to_memory(guild_id, "tool", content=result, tool_call_id=call["id"], persist=False))
                    continue
                try:
                    args = json.loads(raw_args)
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be a JSON object")
                    bad = bad or name not in _TOOL_NAMES
                    result = await dispatch_tool(name, args, ctx)
                except (ValueError, TypeError):
                    bad = True
                    result = "Lỗi: tham số tool không phải JSON object hợp lệ. Hãy gọi lại tool với JSON đúng."
                result = str(result)[:TOOL_RESULT_MAX]
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
                turn_entries.append(
                    self.add_to_memory(guild_id, "tool", content=result, tool_call_id=call["id"], persist=False))
            del ctx["views"][MAX_VIEWS_PER_TURN:]
            (self.chain.report_bad_output if bad else self.chain.report_good_output)(model)

    def _rollback(self, memory, turn_entries):
        """Remove this turn's partial entries (by identity) so a failed turn cannot poison later ones."""
        ids = {id(e) for e in turn_entries}
        memory[:] = [e for e in memory if id(e) not in ids]
        self._trim(memory)

    @staticmethod
    def _drop_tool_entries(memory, turn_entries):
        ids = {id(e) for e in turn_entries if _is_tool_entry(e)}
        memory[:] = [e for e in memory if id(e) not in ids]

    async def _safe_send(self, send, *args, **kwargs):
        try:
            return await send(*args, **kwargs)
        except Exception:
            logging.warning("AI chat: could not send message", exc_info=True)
            return None

    async def process_guild_queue(self, guild_id: int):
        # ai_processing is normally set by on_message when scheduling; set again for direct callers.
        self.ai_processing[guild_id] = True
        try:
            queue = self.get_guild_queue(guild_id)
            memory = self.get_guild_memory(guild_id)

            while not queue.empty():
                message, text = await queue.get()
                key = (guild_id, message.author.id)
                if self._pending.get(key, 0) <= 1:
                    self._pending.pop(key, None)
                else:
                    self._pending[key] -= 1
                turn_entries = []
                try:
                    user_entry = self.add_to_memory(
                        guild_id, "user", text, user_name=message.author.display_name, persist=False)
                    turn_entries.append(user_entry)
                    count = self.turn_count(memory)

                    if count == self.config.WARNING_THRESHOLD:
                        await self._safe_send(message.channel.send, "⚠️ You have 3 messages left, make them worthy!")
                    if count >= self.config.MEMORY_LIMIT:
                        self.lockdown[guild_id] = True
                        now_vn = datetime.now(self.config.VIETNAM_TZ)
                        self.lockdown_until[guild_id] = now_vn + timedelta(minutes=self.config.COOLDOWN_MINUTES)
                        await self._safe_send(message.channel.send, "🔒 AI Chat is now locked for 1 hour! (Vietnam time)")
                        continue

                    async with message.channel.typing():
                        reply, views = await self._run_turn(guild_id, message, text, turn_entries, user_entry)

                    if reply:
                        chunks = [reply[i:i+self.config.CHUNK_SIZE] for i in range(0, len(reply), self.config.CHUNK_SIZE)]
                        for chunk in chunks:
                            await message.reply(chunk, allowed_mentions=discord.AllowedMentions.none())
                    for view in views:
                        view.message = await message.reply(view.prompt, view=view,
                                                           allowed_mentions=discord.AllowedMentions.none())

                    # privacy: tool rows may hold one user's private data; shared memory keeps only user + final text
                    self._drop_tool_entries(memory, turn_entries)
                    self._persist(guild_id, user_entry)
                    if reply:
                        self.add_to_memory(guild_id, "assistant", reply)
                except AllModelsFailed as e:
                    logging.warning("AI chain exhausted for guild %s: %s", guild_id, e)
                    self._rollback(memory, turn_entries)
                    await self._safe_send(message.reply, AI_DOWN_MSG, allowed_mentions=discord.AllowedMentions.none())
                except Exception as e:
                    logging.error(f"AI API error for guild {guild_id}: {e}", exc_info=True)
                    self._rollback(memory, turn_entries)
                    await self._safe_send(message.reply, "❌ Có lỗi khi xử lý, thử lại sau nhé.",
                                          allowed_mentions=discord.AllowedMentions.none())
                gc.collect()
        finally:
            self.ai_processing[guild_id] = False

    def _get_minecraft_feature(self):
        for cog in self.bot.cogs.values():
            if cog.__class__.__name__ == "MinecraftFeature":
                return cog
        return None

    @commands.hybrid_command(name="wipe", description="(Admin) Wipe Beanie's memory")
    async def wipe(self, ctx):
        if not ctx.guild:
            await ctx.send("Lệnh này chỉ dùng được trong server.", ephemeral=True)
            return
        if not ctx.author.guild_permissions.administrator:
            await ctx.send("You need admin rights to use this.", ephemeral=True)
            return
        await ctx.defer(ephemeral=True)  # ack first: storage write + gc.collect follow
        guild_id = ctx.guild.id
        self.clear_memory(guild_id)
        await ctx.send("Beanie's memory wiped!", ephemeral=True)

    @commands.Cog.listener()
    async def on_cog_load(self):
        logging.info("AI Chat feature loaded")

    def cog_unload(self):
        self.cooldown_check.cancel()

    @tasks.loop(minutes=1)
    async def cooldown_check(self):
        self.rate_limiter.cleanup_old_users()
        self.guild_rate_limiter.cleanup_old_users()
        for guild in self.bot.guilds:
            if self.check_lockdown(guild.id):
                for channel in guild.text_channels:
                    try:
                        await channel.send("🔔 AI Chat is available now!")
                        break
                    except (discord.HTTPException, discord.Forbidden, discord.NotFound):
                        continue
                    except asyncio.TimeoutError:
                        logging.warning(f"Timeout sending cooldown message")
                        continue
                    except Exception as e:
                        logging.error(f"Error sending cooldown message: {e}")
                        continue


async def setup(bot):
    pass
