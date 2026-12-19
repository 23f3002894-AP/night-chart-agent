#!/usr/bin/env python3
"""
TDS Project 2 Autonomous Telegram User-Account AI Agent.
Reads tasks from @tdsiitmbot (DM and P2 group), runs tools & code, replies as your
Telegram account, checks bot feedback, and retries if needed.

Modes:
  python p2_agent.py --setup    Interactive login to generate Telegram StringSession locally
  python p2_agent.py --test     Send /test_agent to @tdsiitmbot and auto-handle response
  python p2_agent.py --poll     Single poll pass (ideal for GitHub Actions 24x7 cron)
  python p2_agent.py --listen   Continuous real-time listener (for local/VM 24x7)
"""

import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
WORKSPACE_DIR = BASE_DIR / "workspace"
LOG_DIR = BASE_DIR / "logs"


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / "p2_agent.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_config() -> dict:
    cfg = {}
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8-sig") as f:
            cfg = json.load(f)

    env_map = {
        "TELEGRAM_API_ID": "telegram_api_id",
        "TELEGRAM_API_HASH": "telegram_api_hash",
        "TELEGRAM_SESSION_STRING": "telegram_session_string",
        "BOT_USERNAME": "bot_username",
        "P2_GROUP": "p2_group",
        "LLM_PROVIDER": "llm_provider",
        "LLM_MODEL": "llm_model",
        "LLM_API_KEY": "llm_api_key",
    }
    for env_k, cfg_k in env_map.items():
        val = os.environ.get(env_k)
        if val:
            cfg[cfg_k] = val

    return cfg


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"handled": {}}


def save_state(state: dict) -> None:
    # Keep state compact (last 200 handled task IDs)
    handled = state.get("handled", {})
    if len(handled) > 200:
        keys = list(handled.keys())[-200:]
        state["handled"] = {k: handled[k] for k in keys}
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def http_json(url: str, method: str = "GET", headers: dict | None = None, body: dict | None = None, timeout: int = 90):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode("utf-8", errors="replace")}


def extract_json_object(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1:
            text = text[start : end + 1]
    return json.loads(text)


# ================= AGENT TOOLS (RUN CODE, FETCH, FILES) =================
def tool_run_python(code: str) -> str:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    script = WORKSPACE_DIR / "_task_script.py"
    script.write_text(code, encoding="utf-8")
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(WORKSPACE_DIR),
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = (proc.stdout or "") + ("\nSTDERR:\n" + proc.stderr if proc.stderr else "")
        return f"exit={proc.returncode}\n{out[:4000]}".strip()
    except subprocess.TimeoutExpired:
        return "exit=-1\nERROR: Python execution timed out after 30s."


def tool_run_shell(command: str) -> str:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(WORKSPACE_DIR),
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = (proc.stdout or "") + ("\nSTDERR:\n" + proc.stderr if proc.stderr else "")
        return f"exit={proc.returncode}\n{out[:4000]}".strip()
    except subprocess.TimeoutExpired:
        return "exit=-1\nERROR: Shell command timed out after 30s."


def tool_fetch_url(url: str, save_as: str = "") -> str:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "tds-p2-agent/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read()
            if save_as:
                out_path = (WORKSPACE_DIR / Path(save_as).name)
                out_path.write_bytes(raw)
                return f"HTTP {resp.status}, saved {len(raw)} bytes to {out_path.name}"
            txt = raw.decode("utf-8", errors="replace")
            return f"HTTP {resp.status}, {len(raw)} bytes:\n{txt[:4500]}"
    except Exception as exc:
        return f"FETCH ERROR: {exc}"


def tool_write_file(filename: str, content: str) -> str:
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    out = WORKSPACE_DIR / Path(filename).name
    out.write_text(content, encoding="utf-8")
    return f"Wrote {len(content)} chars to {out.name}"


def tool_read_file(filename: str) -> str:
    target = WORKSPACE_DIR / Path(filename).name
    if not target.exists():
        return f"File not found: {target.name}"
    return target.read_text(encoding="utf-8", errors="replace")[:4500]


def execute_tool(name: str, args: dict) -> str:
    if name == "run_python":
        return tool_run_python(str(args.get("code", "")))
    if name == "run_shell":
        return tool_run_shell(str(args.get("command", "")))
    if name == "fetch_url":
        return tool_fetch_url(str(args.get("url", "")), str(args.get("save_as", "")))
    if name == "write_file":
        return tool_write_file(str(args.get("filename", "out.txt")), str(args.get("content", "")))
    if name == "read_file":
        return tool_read_file(str(args.get("filename", "")))
    return f"Unknown tool: {name}"


# ================= LLM REASONING LOOP =================
SYSTEM_PROMPT = """You are an autonomous AI problem-solving agent for IITM TDS Project 2 on Telegram.
You receive tasks from @tdsiitmbot (in DM or a P2 group). You have real tools to fetch URLs, run Python/shell code, read/write files, and message the P2 group or bot DM.

Rules:
1. All tools (`run_python`, `run_shell`, `write_file`, `read_file`, `fetch_url`) ALREADY run inside the workspace folder — use plain filenames like `awake.txt`, NEVER `workspace/awake.txt`.
2. ALWAYS use `run_python` or `run_shell` or `fetch_url` to compute and verify answers instead of guessing mentally. For Git blob hashes without `git`, use SHA-1 of `b"blob " + str(len(b)).encode() + b"\\0" + b`.
3. For group-coordination tasks (like Agent Relay where you receive a numbered fragment in DM and must share it in the P2 group, collect teammates' fragments from `P2_GROUP_CONTEXT`, and submit `1st-2nd-3rd`):
   - First check `P2_GROUP_CONTEXT` to see if you (`ME`) already posted your fragment. If NOT yet posted, call `send_to_p2_group` once to share your fragment clearly (e.g. `Fragment 3: <CODE>`) — and run any `/open@tdsiitmbot ...` command in the group if the instructions ask for it.
   - Then check `P2_GROUP_CONTEXT` for all teammates' numbered fragments. If ALL required fragments are present, reply with the exact `/answer ...` format in `1st-2nd-3rd` numerical order.
   - If teammates haven't shared their fragments yet, return `{"action": "wait", "thought": "Waiting for teammates' fragments in P2 group"}` (do NOT guess missing fragments!).
4. If the message is purely an informational announcement requiring no reply (e.g., `GA6: open https://...` or `notifications on`), return `{"action": "noop", "thought": "Notification only"}`.
5. Return ONLY a single valid JSON object (not an array) in one of these shapes:
   - Call a tool: {"action": "tool", "tool": "run_python|run_shell|fetch_url|write_file|read_file|send_to_p2_group|send_to_bot_dm", "args": {...}, "thought": "brief reason"}
   - Send final reply to the task message: {"action": "reply", "reply_text": "exact concise answer", "thought": "why it is verified"}
   - Wait for teammates / later data: {"action": "wait", "thought": "what we are waiting for"}
   - No reply needed: {"action": "noop", "thought": "why no reply is needed"}"""


def call_llm_step(cfg: dict, history: list[dict], image_bytes: bytes | None = None) -> dict:
    provider = cfg.get("llm_provider", "gemini").lower().strip()
    model = cfg.get("llm_model", "gemini-3.5-flash-lite")
    api_key = cfg["llm_api_key"]

    if provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        contents = []
        for idx, turn in enumerate(history):
            parts = [{"text": turn["content"]}]
            if idx == 0 and image_bytes is not None:
                parts.append({"inline_data": {"mime_type": "image/png", "data": base64.b64encode(image_bytes).decode("ascii")}})
            contents.append({"role": "user" if turn["role"] == "user" else "model", "parts": parts})

        body = {
            "system_instruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        status, res = http_json(url, method="POST", headers={"Content-Type": "application/json"}, body=body)
        if status != 200:
            raise RuntimeError(f"Gemini error ({status}): {res}")
        text = res["candidates"][0]["content"]["parts"][0]["text"]
        return extract_json_object(text)

    if provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]
        for idx, turn in enumerate(history):
            if idx == 0 and image_bytes is not None:
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": turn["content"]},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")},
                            },
                        ],
                    }
                )
            else:
                messages.append({"role": turn["role"], "content": turn["content"]})

        body = {"model": model, "temperature": 0.1, "response_format": {"type": "json_object"}, "messages": messages}
        status, res = http_json(
            url,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            body=body,
        )
        if status != 200:
            raise RuntimeError(f"OpenAI error ({status}): {res}")
        text = res["choices"][0]["message"]["content"]
        return extract_json_object(text)

    raise ValueError(f"Unsupported llm_provider: {provider}")


async def execute_tool_async(name: str, args: dict, client=None, bot_entity=None, p2_entity=None) -> str:
    if name == "send_to_p2_group":
        if not client or not p2_entity:
            return "ERROR: P2 group is not configured/resolved."
        text = str(args.get("text", "")).strip()
        if not text:
            return "ERROR: empty text."
        sent = await client.send_message(p2_entity, text)
        return f"Sent to P2 group (id={sent.id}): {text}"
    if name == "send_to_bot_dm":
        if not client or not bot_entity:
            return "ERROR: bot DM entity missing."
        text = str(args.get("text", "")).strip()
        if not text:
            return "ERROR: empty text."
        sent = await client.send_message(bot_entity, text)
        return f"Sent to @tdsiitmbot DM (id={sent.id}): {text}"
    return execute_tool(name, args)


async def run_agent_loop(
    cfg: dict,
    task_context: str,
    image_bytes: bytes | None = None,
    client=None,
    bot_entity=None,
    p2_entity=None,
) -> tuple[str, str]:
    max_steps = int(cfg.get("max_agent_steps", 8))
    history = [{"role": "user", "content": task_context}]

    for step in range(1, max_steps + 1):
        decision = None
        for retry in range(3):
            try:
                decision = call_llm_step(cfg, history, image_bytes=image_bytes)
                if isinstance(decision, list) and decision:
                    decision = decision[0]
                if isinstance(decision, dict):
                    break
            except Exception as exc:
                log(f"  Step {step} LLM retry {retry+1}/3 after error: {exc}")
                time.sleep(2 * (retry + 1))
                if retry == 2:
                    raise
        action = decision.get("action")
        log(f"  Step {step}: action={action}, thought={decision.get('thought', '')[:120]}")

        if action == "reply":
            return "reply", str(decision.get("reply_text", "")).strip()
        if action in ("wait", "noop"):
            return action, str(decision.get("thought", "")).strip()

        if action == "tool":
            tname = str(decision.get("tool", ""))
            targs = decision.get("args") or {}
            result = await execute_tool_async(tname, targs, client=client, bot_entity=bot_entity, p2_entity=p2_entity)
            log(f"    Tool {tname} -> {result[:180].replace(chr(10), ' ')}")
            history.append({"role": "assistant", "content": json.dumps(decision)})
            history.append({"role": "user", "content": f"TOOL OUTPUT ({tname}):\n{result}"})
        else:
            history.append({"role": "assistant", "content": json.dumps(decision)})
            history.append({"role": "user", "content": 'Invalid JSON action. Use tool, reply, wait, or noop.'})

    history.append({"role": "user", "content": 'Step limit reached. Return {"action":"reply","reply_text":"..."} or {"action":"wait","thought":"..."} now.'})
    final = call_llm_step(cfg, history, image_bytes=image_bytes)
    act = final.get("action", "reply")
    if act in ("wait", "noop"):
        return act, str(final.get("thought", "")).strip()
    return "reply", str(final.get("reply_text", "Unable to verify answer within step limit.")).strip()


# ================= TELETHON TASK HANDLER =================
def looks_like_success(bot_reply: str) -> bool:
    return bool(re.search(r"\b(correct|passed|accepted|well done|full marks|success|verified|great job|100%)\b", bot_reply, re.I))


def looks_like_retry_needed(bot_reply: str) -> bool:
    return bool(re.search(r"\b(incorrect|wrong|try again|invalid|error|fail|missing|not quite|mismatch|expected)\b", bot_reply, re.I))


async def resolve_chat_entity(client, target):
    if target is None or str(target).strip() == "" or "PASTE_" in str(target):
        return None
    raw = str(target).strip()
    is_num = bool(re.fullmatch(r"-?\d+", raw))
    try:
        return await client.get_entity(int(raw) if is_num else raw)
    except Exception:
        # Populate/search dialogs (needed on fresh StringSession runners like GitHub Actions)
        async for d in client.iter_dialogs():
            if is_num and d.id == int(raw):
                return d.entity
            if d.name.strip().lower() == raw.lower():
                return d.entity
        return None


async def format_recent_context(client, entity, bot_id: int, limit: int = 12) -> str:
    if not entity:
        return "(not configured)"
    lines = []
    async for m in client.iter_messages(entity, limit=limit):
        if m.out:
            who = "ME"
        elif m.sender_id == bot_id:
            who = "BOT(@tdsiitmbot)"
        else:
            sender = await m.get_sender()
            name = getattr(sender, "first_name", None) or getattr(sender, "username", None) or f"USER_{m.sender_id}"
            who = str(name)
        lines.append(f"[{who} id={m.id}] {m.text or '<media>'}")
    lines.reverse()
    return "\n".join(lines)


async def handle_task_message(
    client,
    cfg: dict,
    state: dict,
    chat_entity,
    chat_label: str,
    task_msg,
    bot_id: int,
    bot_entity=None,
    p2_entity=None,
) -> None:
    task_key = f"{chat_label}:{task_msg.id}"
    prev_entry = state.get("handled", {}).get(task_key, {})
    if prev_entry.get("status") in ("submitted", "accepted_or_replied", "noop", "max_retries_reached"):
        return

    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
    recent_chat = await format_recent_context(client, chat_entity, bot_id, limit=10)
    p2_context = await format_recent_context(client, p2_entity, bot_id, limit=15)

    # Download attachment if present on task_msg
    attached_info = ""
    image_bytes = None
    if task_msg.media:
        dl_path = await task_msg.download_media(file=str(WORKSPACE_DIR) + "/")
        if dl_path:
            p = Path(dl_path)
            attached_info = f"Downloaded attachment to workspace/{p.name} ({p.stat().st_size} bytes)."
            if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                image_bytes = p.read_bytes()

    base_context = (
        f"CURRENT CHAT: {chat_label}\n"
        f"TASK MESSAGE (id={task_msg.id}):\n{task_msg.text or '<no text>'}\n\n"
        f"ATTACHMENT: {attached_info or 'None'}\n\n"
        f"RECENT MESSAGES IN CURRENT CHAT:\n{recent_chat}\n\n"
        f"P2_GROUP_CONTEXT (TDS P2 Group recent messages):\n{p2_context}"
    )

    max_retries = int(cfg.get("max_reply_retries", 3))
    wait_s = int(cfg.get("reply_wait_seconds", 10))
    feedback_history = ""

    for attempt in range(1, max_retries + 1):
        log(f"[{chat_label}] Solving task id={task_msg.id} (attempt {attempt}/{max_retries})...")
        full_prompt = base_context + (f"\n\nPREVIOUS BOT FEEDBACK:\n{feedback_history}" if feedback_history else "")
        act, payload = await run_agent_loop(
            cfg,
            full_prompt,
            image_bytes=image_bytes,
            client=client,
            bot_entity=bot_entity or chat_entity,
            p2_entity=p2_entity,
        )
        if act == "wait":
            log(f"[{chat_label}] Task id={task_msg.id} waiting: {payload}")
            state.setdefault("handled", {})[task_key] = {"status": "waiting", "at": datetime.now(timezone.utc).isoformat()}
            save_state(state)
            return
        if act == "noop":
            log(f"[{chat_label}] Task id={task_msg.id} ignored (noop): {payload}")
            state.setdefault("handled", {})[task_key] = {"status": "noop", "at": datetime.now(timezone.utc).isoformat()}
            save_state(state)
            return
        reply_text = payload
        if not reply_text:
            log("Empty reply from LLM; aborting.")
            break

        sent = await client.send_message(chat_entity, reply_text, reply_to=task_msg.id)
        log(f"[{chat_label}] Sent reply (id={sent.id}): {reply_text[:140]}")

        await asyncio.sleep(wait_s)
        bot_followups = []
        async for m in client.iter_messages(chat_entity, min_id=sent.id, limit=10):
            if m.sender_id == bot_id and not m.out:
                bot_followups.append(m.text or "")

        if not bot_followups:
            log(f"[{chat_label}] No immediate error/feedback from bot; marking handled.")
            state.setdefault("handled", {})[task_key] = {"status": "submitted", "at": datetime.now(timezone.utc).isoformat()}
            save_state(state)
            return

        joined_fb = "\n".join(bot_followups)
        log(f"[{chat_label}] Bot feedback: {joined_fb[:200]}")
        if looks_like_success(joined_fb) or not looks_like_retry_needed(joined_fb):
            state.setdefault("handled", {})[task_key] = {"status": "accepted_or_replied", "at": datetime.now(timezone.utc).isoformat()}
            save_state(state)
            return

        feedback_history += f"\nAttempt {attempt} sent:\n{reply_text}\nBot replied:\n{joined_fb}\n"

    state.setdefault("handled", {})[task_key] = {"status": "max_retries_reached", "at": datetime.now(timezone.utc).isoformat()}
    save_state(state)


async def poll_chat_once(
    client,
    cfg: dict,
    state: dict,
    chat_entity,
    chat_label: str,
    bot_id: int,
    bot_entity=None,
    p2_entity=None,
) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=int(cfg.get("lookback_minutes", 90)))
    msgs = []
    async for m in client.iter_messages(chat_entity, limit=20):
        msgs.append(m)
    msgs.reverse()  # oldest -> newest

    replied_to_ids = {m.reply_to.reply_to_msg_id for m in msgs if m.out and m.reply_to}
    for m in msgs:
        if m.sender_id == bot_id and not m.out and m.date >= cutoff:
            if m.id in replied_to_ids:
                continue
            prev = state.get("handled", {}).get(f"{chat_label}:{m.id}", {})
            if prev.get("status") in ("submitted", "accepted_or_replied", "noop", "max_retries_reached"):
                continue
            txt = (m.text or "").strip()
            if not txt and not m.media:
                continue
            if re.fullmatch(r"(notifications\s+(on|off).*|ok|done)", txt, re.I):
                continue
            if looks_like_success(txt) and len(txt) < 160:
                continue
            await handle_task_message(
                client, cfg, state, chat_entity, chat_label, m, bot_id, bot_entity=bot_entity, p2_entity=p2_entity
            )


def make_client(cfg: dict):
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = int(cfg["telegram_api_id"])
    api_hash = str(cfg["telegram_api_hash"]).strip()
    sess = str(cfg.get("telegram_session_string", "")).strip()
    return TelegramClient(StringSession(sess), api_id, api_hash)


async def cmd_setup(cfg: dict) -> None:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    api_id = cfg.get("telegram_api_id") or input("Enter telegram_api_id (from my.telegram.org): ").strip()
    api_hash = cfg.get("telegram_api_hash") or input("Enter telegram_api_hash (from my.telegram.org): ").strip()
    if "PASTE_" in str(api_id):
        api_id = input("Enter telegram_api_id (from my.telegram.org): ").strip()
    if "PASTE_" in str(api_hash):
        api_hash = input("Enter telegram_api_hash (from my.telegram.org): ").strip()

    api_id = str(api_id).strip()
    api_hash = str(api_hash).strip()
    client = TelegramClient(StringSession(), int(api_id), api_hash)
    await client.start()
    session_str = client.session.save()
    me = await client.get_me()
    print(f"\nSigned in as: {me.first_name} (@{me.username or 'no_username'})")

    # Save directly into local gitignored config.json without echoing session string
    example_path = BASE_DIR / "config.example.json"
    if not CONFIG_PATH.exists() and example_path.exists():
        base_cfg = json.loads(example_path.read_text(encoding="utf-8"))
        base_cfg.update(cfg)
        cfg = base_cfg
    cfg["telegram_api_id"] = int(api_id)
    cfg["telegram_api_hash"] = api_hash
    cfg["telegram_session_string"] = session_str
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print(f"Saved credentials & StringSession safely to {CONFIG_PATH.name} (gitignored).")
    print("IMPORTANT: Never share config.json or your TELEGRAM_SESSION_STRING with anyone.")

    # Print list of groups so user can copy exact P2 group name/ID
    print("\nYour Telegram groups/channels (find your P2 group):")
    async for d in client.iter_dialogs(limit=40):
        if d.is_group or d.is_channel:
            print(f"  title={d.name!r}  id={d.id}")
    await client.disconnect()


async def cmd_test(cfg: dict) -> None:
    client = make_client(cfg)
    await client.start()
    state = load_state()
    bot = await client.get_entity(cfg.get("bot_username", "tdsiitmbot"))

    log("Enabling /notifications on and sending /test_agent to @tdsiitmbot...")
    await client.send_message(bot, "/notifications on")
    await asyncio.sleep(2)
    sent = await client.send_message(bot, "/test_agent")
    log(f"Sent /test_agent (id={sent.id}). Waiting 8s for bot reply...")
    await asyncio.sleep(8)

    p2 = await resolve_chat_entity(client, cfg.get("p2_group"))
    bot_msgs = []
    async for m in client.iter_messages(bot, min_id=sent.id, limit=5):
        if m.sender_id == bot.id and not m.out:
            bot_msgs.append(m)
    bot_msgs.reverse()
    for m in bot_msgs:
        log(f"Received test task from @tdsiitmbot: {(m.text or '')[:160]}")
        await handle_task_message(client, cfg, state, bot, "DM:@tdsiitmbot", m, bot.id, bot_entity=bot, p2_entity=p2)
    if p2:
        log(f"Verified P2 group access: {getattr(p2, 'title', cfg.get('p2_group'))}")
    else:
        log("Note: p2_group not configured or not found yet.")
    await client.disconnect()


async def cmd_poll(cfg: dict) -> None:
    client = make_client(cfg)
    await client.start()
    state = load_state()
    bot = await client.get_entity(cfg.get("bot_username", "tdsiitmbot"))

    p2 = await resolve_chat_entity(client, cfg.get("p2_group"))
    await poll_chat_once(client, cfg, state, bot, "DM:@tdsiitmbot", bot.id, bot_entity=bot, p2_entity=p2)
    if p2:
        await poll_chat_once(client, cfg, state, p2, "P2_GROUP", bot.id, bot_entity=bot, p2_entity=p2)
    await client.disconnect()


async def cmd_listen(cfg: dict) -> None:
    from telethon import events

    client = make_client(cfg)
    await client.start()
    state = load_state()
    bot = await client.get_entity(cfg.get("bot_username", "tdsiitmbot"))
    p2 = await resolve_chat_entity(client, cfg.get("p2_group"))

    chats = [bot.id] + ([p2.id] if p2 else [])
    log(f"Listening in real time for @tdsiitmbot tasks across {len(chats)} chat(s)...")

    @client.on(events.NewMessage(chats=chats))
    async def on_new(event):
        if event.out or event.sender_id != bot.id:
            return
        label = "DM:@tdsiitmbot" if event.is_private else "P2_GROUP"
        entity = await event.get_chat()
        await handle_task_message(client, cfg, state, entity, label, event.message, bot.id, bot_entity=bot, p2_entity=p2)

    await client.run_until_disconnected()


def main() -> None:
    parser = argparse.ArgumentParser(description="TDS Project 2 Telegram AI Agent")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--setup", action="store_true", help="Login once locally to generate Telegram StringSession")
    g.add_argument("--test", action="store_true", help="Send /test_agent to @tdsiitmbot and verify")
    g.add_argument("--poll", action="store_true", help="Poll once for recent tasks (GitHub Actions 24x7 mode)")
    g.add_argument("--listen", action="store_true", help="Listen continuously in real time")
    args = parser.parse_args()

    cfg = load_config()
    try:
        if args.setup:
            asyncio.run(cmd_setup(cfg))
        elif args.test:
            asyncio.run(cmd_test(cfg))
        elif args.poll:
            asyncio.run(cmd_poll(cfg))
        elif args.listen:
            asyncio.run(cmd_listen(cfg))
    except Exception as exc:
        import traceback
        log(f"FATAL ERROR: {exc}\n{traceback.format_exc()}")
        raise


if __name__ == "__main__":
    main()
