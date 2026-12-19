#!/usr/bin/env python3
"""
Overnight automated agent for "The chart without a CSV" (GA6) with Telegram bot alerts & control.
Modes:
  python agent.py --login   Open Chrome to log into GA6 once (saves persistent cookies + storage_state.json)
  python agent.py --test    Verify GitHub API, Vision LLM, Telegram bot, and Browser/GA6 access
  python agent.py --run     Watch GA6 overnight, reply to Telegram commands, solve & submit automatically
  python agent.py --once    Single check-and-solve pass (useful for GitHub Actions / scheduled runs)
"""

import argparse
import base64
import ctypes
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
PROFILE_DIR = BASE_DIR / "browser_profile"
STORAGE_STATE_PATH = BASE_DIR / "storage_state.json"
LOG_DIR = BASE_DIR / "runs_log"


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_DIR / "agent.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def prevent_windows_sleep(enable: bool = True) -> None:
    if sys.platform != "win32":
        return
    ES_CONTINUOUS = 0x80000000
    ES_SYSTEM_REQUIRED = 0x00000001
    ES_AWAYMODE_REQUIRED = 0x00000040
    flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED if enable else ES_CONTINUOUS
    try:
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception as exc:
        log(f"Warning: could not set Windows sleep prevention: {exc}")


def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8-sig") as f:
            cfg = json.load(f)
    else:
        cfg = {}

    # Allow environment variable overrides (handy for GitHub Actions)
    env_map = {
        "GA6_URL": "ga6_url",
        "LLM_PROVIDER": "llm_provider",
        "LLM_MODEL": "llm_model",
        "LLM_API_KEY": "llm_api_key",
        "GITHUB_TOKEN": "github_token",
        "GH_PAT": "github_token",
        "GITHUB_OWNER": "github_owner",
        "GITHUB_REPO": "github_repo",
        "TELEGRAM_BOT_TOKEN": "telegram_bot_token",
        "TELEGRAM_CHAT_ID": "telegram_chat_id",
    }
    for env_key, cfg_key in env_map.items():
        val = os.environ.get(env_key)
        if val:
            cfg[cfg_key] = val

    if not cfg.get("github_repo") and cfg.get("target_repo"):
        cfg["github_repo"] = cfg["target_repo"]

    if not cfg.get("ga6_url"):
        raise FileNotFoundError(
            f"Missing {CONFIG_PATH} (or GA6_URL env). Copy config.example.json to config.json and fill in your keys."
        )
    return cfg


def http_json(url: str, method: str = "GET", headers: dict | None = None, body: dict | None = None, timeout: int = 60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        return e.code, {"error": err_body}


# ================= TELEGRAM BOT HELPERS =================
def tg_enabled(cfg: dict) -> bool:
    tok = str(cfg.get("telegram_bot_token", "")).strip()
    cid = str(cfg.get("telegram_chat_id", "")).strip()
    return bool(tok and cid and "PASTE_" not in tok and "PASTE_" not in cid)


def tg_send_message(cfg: dict, text: str) -> None:
    if not tg_enabled(cfg):
        return
    tok = cfg["telegram_bot_token"].strip()
    cid = str(cfg["telegram_chat_id"]).strip()
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    try:
        status, res = http_json(
            url,
            method="POST",
            headers={"Content-Type": "application/json"},
            body={"chat_id": cid, "text": text[:4000], "disable_web_page_preview": True},
            timeout=20,
        )
        if status != 200:
            log(f"Telegram sendMessage error ({status}): {res}")
    except Exception as exc:
        log(f"Telegram sendMessage failed: {exc}")


def tg_send_photo(cfg: dict, photo_bytes: bytes, caption: str = "") -> None:
    if not tg_enabled(cfg):
        return
    tok = cfg["telegram_bot_token"].strip()
    cid = str(cfg["telegram_chat_id"]).strip()
    url = f"https://api.telegram.org/bot{tok}/sendPhoto"
    boundary = "----NightAgentBoundary" + uuid.uuid4().hex

    parts = []
    for name, val in [("chat_id", cid), ("caption", caption[:1000])]:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode("utf-8")
        )
    parts.append(
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"chart.png\"\r\nContent-Type: image/png\r\n\r\n".encode("utf-8")
        + photo_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status != 200:
                log(f"Telegram sendPhoto HTTP {resp.status}")
    except Exception as exc:
        log(f"Telegram sendPhoto failed: {exc}")


def tg_poll_commands(cfg: dict, offset: int | None) -> tuple[int | None, list[str]]:
    if not tg_enabled(cfg):
        return offset, []
    tok = cfg["telegram_bot_token"].strip()
    allowed_cid = str(cfg["telegram_chat_id"]).strip()
    params = {"timeout": 0, "allowed_updates": '["message"]'}
    if offset is not None:
        params["offset"] = offset
    url = f"https://api.telegram.org/bot{tok}/getUpdates?{urllib.parse.urlencode(params)}"
    cmds = []
    try:
        status, res = http_json(url, method="GET", timeout=15)
        if status != 200 or not res.get("ok"):
            return offset, []
        for upd in res.get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            txt = (msg.get("text") or "").strip()
            if chat_id == allowed_cid and txt:
                cmds.append(txt)
    except Exception:
        pass
    return offset, cmds


# ================= GITHUB + HTTP HELPERS =================
def wait_for_url_200(url: str, timeout_s: int = 90) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            req = urllib.request.Request(url, method="GET", headers={"User-Agent": "night-chart-agent/1.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(4)
    return False


def github_put_file(cfg: dict, repo_path: str, content_bytes: bytes, message: str) -> dict:
    owner = cfg["github_owner"]
    repo = cfg["github_repo"]
    branch = cfg.get("github_branch", "main")
    token = cfg["github_token"]
    api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{repo_path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
        "User-Agent": "night-chart-agent/1.0",
    }

    status, existing = http_json(f"{api_url}?ref={branch}", method="GET", headers=headers)
    payload = {
        "message": message,
        "content": base64.b64encode(content_bytes).decode("ascii"),
        "branch": branch,
    }
    if status == 200 and isinstance(existing, dict) and existing.get("sha"):
        payload["sha"] = existing["sha"]

    put_status, res = http_json(api_url, method="PUT", headers=headers, body=payload)
    if put_status not in (200, 201):
        raise RuntimeError(f"GitHub upload failed ({put_status}) for {repo_path}: {res}")
    return res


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


# ================= VISION LLM =================
def call_vision_llm(cfg: dict, prompt_text: str, image_png_bytes: bytes) -> dict:
    provider = cfg["llm_provider"].lower().strip()
    model = cfg["llm_model"]
    api_key = cfg["llm_api_key"]
    b64_img = base64.b64encode(image_png_bytes).decode("ascii")

    if provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        body = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt_text},
                        {"inline_data": {"mime_type": "image/png", "data": b64_img}},
                    ]
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        status, res = http_json(
            url,
            method="POST",
            headers={"Content-Type": "application/json"},
            body=body,
            timeout=120,
        )
        if status != 200:
            raise RuntimeError(f"Gemini API error ({status}): {res}")
        text = res["candidates"][0]["content"]["parts"][0]["text"]
        return extract_json_object(text)

    if provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        body = {
            "model": model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_text},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_img}", "detail": "high"}},
                    ],
                }
            ],
        }
        status, res = http_json(
            url,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            body=body,
            timeout=120,
        )
        if status != 200:
            raise RuntimeError(f"OpenAI API error ({status}): {res}")
        text = res["choices"][0]["message"]["content"]
        return extract_json_object(text)

    raise ValueError(f"Unsupported llm_provider: {provider}")


def build_solver_prompt(
    cfg: dict,
    run_folder: str,
    question_text: str,
    svg_or_dom: str,
    previous_feedback: str = "",
    previous_files: dict | None = None,
) -> str:
    owner = cfg["github_owner"]
    repo = cfg["github_repo"]
    branch = cfg.get("github_branch", "main")
    pages_base = f"https://{owner}.github.io/{repo}/{run_folder}"
    raw_base = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{run_folder}"
    repo_tree_base = f"https://github.com/{owner}/{repo}/tree/{branch}/{run_folder}"

    return f"""You are an autonomous data-extraction and web-publishing agent solving an online exam chart challenge ("The chart without a CSV").
Look carefully at the attached chart screenshot AND the extracted DOM/SVG snippet below.

=== LIVE QUESTION TEXT ===
{question_text[:4500]}

=== EXTRACTED CHART SVG/DOM (if available; use exact coordinates if <svg> is present!) ===
{svg_or_dom[:6000]}

=== PREVIOUS ATTEMPT FEEDBACK (empty if first attempt) ===
{previous_feedback[:2000]}

=== PREVIOUS GENERATED FILES (if retrying) ===
{json.dumps(previous_files or {})[:4000]}

=== PUBLISHING DESTINATIONS ===
Any files you return in "files" will be uploaded to folder "{run_folder}" in GitHub repo "{owner}/{repo}" (branch "{branch}"):
- GitHub Pages URL base: {pages_base}/<filename>
- GitHub Raw URL base:   {raw_base}/<filename>
- GitHub Folder URL:     {repo_tree_base}

=== YOUR TASK ===
1. Read EVERY axis label, tick mark, legend, series, and data point from the chart with extreme precision. If inline SVG path/circle coordinates are present above, compute exact data values mathematically from the SVG coordinates and axis bounds, then cross-check against the image.
2. Follow EVERY instruction and file/format requirement in LIVE QUESTION TEXT (e.g., if it asks for an HTML report, CSV, JSON, Markdown, etc.). Always include an informative `index.html` AND a clean `data.csv` if tabular values are extracted, unless the question forbids extra files.
3. Choose the exact URL to submit in the question's input box ("submit_url") matching what the question asks for (GitHub Pages URL like `{pages_base}/index.html`, or raw CSV URL, or GitHub repo/blob URL). If unsure and it says "publish files on GitHub and submit a link" expecting a viewable report/page, `{pages_base}/index.html` is usually best when GitHub Pages is enabled.

Return ONLY valid JSON with this exact schema:
{{
  "summary": "1-sentence summary of extracted series and key values",
  "submit_url": "exact URL to paste into the GA6 submission box",
  "files": {{
    "index.html": "full self-contained HTML content...",
    "data.csv": "optional CSV if useful/requested..."
  }}
}}"""


# ================= PLAYWRIGHT BROWSER HELPERS =================
def locate_question_container(page, anchor_text: str):
    js = """(anchor) => {
      document.querySelectorAll('[data-night-agent-target]').forEach(e => e.removeAttribute('data-night-agent-target'));
      const hashId = (location.hash || '').replace(/^#/, '');
      if (hashId) {
        const byHash = document.getElementById(hashId);
        if (byHash) {
          const card = byHash.closest('section, article, .card, fieldset, form') || byHash.parentElement || byHash;
          if (card && (card.innerText || '').toLowerCase().includes(anchor.toLowerCase())) {
            card.setAttribute('data-night-agent-target', '1');
            return true;
          }
        }
      }
      const target = anchor.toLowerCase();
      const all = Array.from(document.querySelectorAll('section, article, div, fieldset, form'));
      let best = null;
      let bestLen = Infinity;
      for (const el of all) {
        if (el.tagName === 'BODY' || el.tagName === 'HTML') continue;
        const txt = (el.innerText || '').toLowerCase();
        if (!txt.includes(target) || txt.length <= target.length + 10) continue;
        // Never pick a giant page wrapper that includes unrelated questions
        if (txt.includes('how much can ai do') || txt.includes('cost of ai generation')) continue;
        const hasSignal = /no chart currently available|best score/i.test(txt) || el.querySelector('input, svg, canvas, img');
        if (hasSignal && txt.length < bestLen) {
          best = el;
          bestLen = txt.length;
        }
      }
      if (!best) return null;
      best.setAttribute('data-night-agent-target', '1');
      return true;
    }"""
    found = page.evaluate(js, anchor_text)
    if not found:
        return None
    loc = page.locator('[data-night-agent-target="1"]').first
    try:
        loc.scroll_into_view_if_needed()
    except Exception:
        pass
    return loc


def inspect_question_state(container) -> dict:
    return container.evaluate(
        """(el) => {
          const text = (el.innerText || '').trim();
          const hasNoChart = /no chart currently available/i.test(text);
          const svgs = Array.from(el.querySelectorAll('svg')).map(s => s.outerHTML);
          const imgs = Array.from(el.querySelectorAll('img')).map(i => ({
            src: i.src || '',
            w: i.naturalWidth || i.width || 0,
            h: i.naturalHeight || i.height || 0
          }));
          const canvases = el.querySelectorAll('canvas').length;
          const inputs = Array.from(el.querySelectorAll('input, textarea')).map(inp => ({
            type: inp.type || inp.tagName.toLowerCase(),
            placeholder: inp.placeholder || '',
            value: inp.value || ''
          }));
          const buttons = Array.from(el.querySelectorAll('button')).map(b => (b.innerText || '').trim());
          return { text, hasNoChart, svgs, imgs, canvases, inputs, buttons };
        }"""
    )


def submit_url_in_container(container, url_to_submit: str) -> bool:
    filled = container.evaluate(
        """(el, url) => {
          const inputs = Array.from(el.querySelectorAll('input[type="url"], input[type="text"], input:not([type]), textarea'));
          if (!inputs.length) return false;
          const inp = inputs[0];
          inp.focus();
          const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set
            || Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
          if (setter) setter.call(inp, url);
          else inp.value = url;
          inp.dispatchEvent(new Event('input', { bubbles: true }));
          inp.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        }""",
        url_to_submit,
    )
    if not filled:
        return False

    time.sleep(0.6)
    clicked = container.evaluate(
        """(el) => {
          const btns = Array.from(el.querySelectorAll('button, input[type="submit"]'));
          const preferred = btns.find(b => /submit|save|check|grade/i.test(b.innerText || b.value || ''));
          const btn = preferred || btns[0];
          if (!btn) return false;
          btn.click();
          return true;
        }"""
    )
    return bool(clicked)


def open_browser_session(playwright, cfg: dict):
    """Uses persistent browser_profile locally, or storage_state.json in CI/headless mode."""
    headless = bool(cfg.get("headless", False))
    if os.environ.get("CI") == "true":
        headless = True

    if PROFILE_DIR.exists() or not STORAGE_STATE_PATH.exists():
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
        kwargs = {
            "user_data_dir": str(PROFILE_DIR),
            "headless": headless,
            "viewport": {"width": 1280, "height": 900},
            "device_scale_factor": 2,
        }
        for channel in ("chrome", "msedge", None):
            try:
                if channel:
                    ctx = playwright.chromium.launch_persistent_context(channel=channel, **kwargs)
                else:
                    ctx = playwright.chromium.launch_persistent_context(**kwargs)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                return None, ctx, page
            except Exception:
                continue
        raise RuntimeError("Could not launch Chromium/Chrome/Edge. Run: pip install playwright && playwright install chromium")
    else:
        browser = playwright.chromium.launch(headless=headless)
        ctx = browser.new_context(
            storage_state=str(STORAGE_STATE_PATH),
            viewport={"width": 1280, "height": 900},
            device_scale_factor=2,
        )
        page = ctx.new_page()
        return browser, ctx, page


def close_browser_session(browser, ctx) -> None:
    try:
        ctx.close()
    finally:
        if browser is not None:
            browser.close()


# ================= MODES =================
def mode_login(cfg: dict) -> None:
    from playwright.sync_api import sync_playwright

    log("Launching browser for one-time GA6 login...")
    with sync_playwright() as p:
        browser, ctx, page = open_browser_session(p, {**cfg, "headless": False})
        page.goto(cfg["ga6_url"], wait_until="domcontentloaded")
        print("\n>>> Log into GA6 in the opened Chrome window until you see the question.")
        print(">>> IMPORTANT: Leave the Chrome window OPEN, return here, and press ENTER.\n")
        input()
        ctx.storage_state(path=str(STORAGE_STATE_PATH))
        state_data = json.loads(STORAGE_STATE_PATH.read_text(encoding="utf-8"))
        log(
            f"Saved {STORAGE_STATE_PATH.name}: {len(state_data.get('cookies', []))} cookies, "
            f"{len(state_data.get('origins', []))} origins."
        )
        close_browser_session(browser, ctx)
    log("Login profile saved.")


def mode_test(cfg: dict) -> None:
    from PIL import Image, ImageDraw
    from playwright.sync_api import sync_playwright

    log("1/4 Testing GitHub REST API write...")
    test_path = "runs/healthcheck/ping.txt"
    github_put_file(cfg, test_path, f"ok {datetime.now().isoformat()}\n".encode("utf-8"), "Night agent healthcheck")
    pages_url = f"https://{cfg['github_owner'].lower()}.github.io/{cfg['github_repo']}/{test_path}"
    raw_url = f"https://raw.githubusercontent.com/{cfg['github_owner']}/{cfg['github_repo']}/{cfg.get('github_branch','main')}/{test_path}"
    if wait_for_url_200(raw_url, timeout_s=30):
        log(f"GitHub upload + fetch OK: {raw_url}")
        log(f"GitHub Pages URL (takes ~30-60s on first deploy): {pages_url}")
    else:
        log(f"Warning: uploaded to GitHub, but {raw_url} did not return 200 within 30s (is repo public?).")

    log("2/4 Testing Vision LLM with synthetic line chart...")
    img = Image.new("RGB", (480, 300), "white")
    draw = ImageDraw.Draw(img)
    draw.line([(50, 250), (430, 250)], fill="black", width=2)
    draw.line([(50, 30), (50, 250)], fill="black", width=2)
    pts = [(80, 210), (190, 140), (300, 90), (410, 50)]
    draw.line(pts, fill="blue", width=4)
    draw.text((20, 240), "0", fill="black")
    draw.text((20, 25), "100", fill="black")
    draw.text((70, 260), "Q1", fill="black")
    draw.text((180, 260), "Q2", fill="black")
    draw.text((290, 260), "Q3", fill="black")
    draw.text((400, 260), "Q4", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    res = call_vision_llm(
        cfg,
        'Read this synthetic chart and return JSON {"summary": "...", "points": [..]}.',
        buf.getvalue(),
    )
    log(f"Vision LLM OK: {res}")

    log("3/4 Testing Telegram Bot (if configured)...")
    if tg_enabled(cfg):
        tg_send_photo(cfg, buf.getvalue(), "Night Chart Agent test OK! Telegram alerts & photo delivery working.")
        log("Sent test photo to Telegram.")
    else:
        log("Telegram not configured (skipping; add telegram_bot_token & telegram_chat_id in config.json).")

    log("4/4 Testing Playwright browser launch on GA6 URL...")
    with sync_playwright() as p:
        browser, ctx, page = open_browser_session(p, cfg)
        page.goto(cfg["ga6_url"], wait_until="domcontentloaded")
        time.sleep(3)
        container = locate_question_container(page, cfg.get("question_anchor_text", "chart without a CSV"))
        if container:
            st = inspect_question_state(container)
            log(f"Found GA6 question block! hasNoChart={st['hasNoChart']}, text_preview={st['text'][:140]!r}")
            ctx.storage_state(path=str(STORAGE_STATE_PATH))
            sd = json.loads(STORAGE_STATE_PATH.read_text(encoding="utf-8"))
            log(f"Exported {STORAGE_STATE_PATH.name}: {len(sd.get('cookies', []))} cookies, {len(sd.get('origins', []))} origins.")
        else:
            log("Warning: could not locate question anchor text on page (make sure you ran --login first).")
        close_browser_session(browser, ctx)
    log("All healthchecks finished.")


def solve_open_chart(cfg: dict, page, container) -> None:
    run_id = datetime.now().strftime("run_%Y%m%d_%H%M%S")
    run_dir = LOG_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    anchor = cfg.get("question_anchor_text", "chart without a CSV")
    log(f"CHART OPENED! Starting solver session {run_id}...")

    max_attempts = int(cfg.get("max_attempts_per_chart", 4))
    prev_feedback = ""
    prev_files = None

    for attempt in range(1, max_attempts + 1):
        container = locate_question_container(page, anchor) or container
        state = inspect_question_state(container)
        if state["hasNoChart"] and not state["svgs"] and not state["imgs"] and state["canvases"] == 0:
            log("Chart closed before next attempt.")
            tg_send_message(cfg, f"[{run_id}] Chart closed before attempt {attempt}.")
            return

        shot_path = run_dir / f"chart_attempt_{attempt}.png"
        container.screenshot(path=str(shot_path))
        img_bytes = shot_path.read_bytes()
        (run_dir / f"question_attempt_{attempt}.txt").write_text(state["text"], encoding="utf-8")

        if attempt == 1:
            tg_send_photo(cfg, img_bytes, f"CHART OPENED ({run_id})!\nSolving now...")

        svg_or_dom = "\n".join(state["svgs"]) if state["svgs"] else json.dumps(
            {"imgs": state["imgs"], "canvases": state["canvases"], "inputs": state["inputs"]}
        )

        prompt = build_solver_prompt(cfg, run_id, state["text"], svg_or_dom, prev_feedback, prev_files)
        log(f"Attempt {attempt}/{max_attempts}: querying Vision LLM ({cfg['llm_provider']}/{cfg['llm_model']})...")
        plan = call_vision_llm(cfg, prompt, img_bytes)
        files = plan.get("files", {})
        submit_url = plan.get("submit_url", "").strip()
        summary = plan.get("summary", "")
        log(f"LLM summary: {summary}")

        if not files or not submit_url:
            raise RuntimeError(f"LLM returned incomplete response: {plan}")

        for fname, content in files.items():
            safe_name = fname.lstrip("/")
            local_out = run_dir / safe_name
            local_out.parent.mkdir(parents=True, exist_ok=True)
            local_out.write_text(content, encoding="utf-8")
            github_put_file(
                cfg,
                f"{run_id}/{safe_name}",
                content.encode("utf-8"),
                f"{run_id} attempt {attempt}: {safe_name}",
            )
            log(f"Uploaded {run_id}/{safe_name} to GitHub.")

        log(f"Waiting for {submit_url} to return HTTP 200...")
        live = wait_for_url_200(submit_url, timeout_s=75)
        if not live:
            log(f"Warning: {submit_url} not 200 after 75s; submitting anyway.")

        if not submit_url_in_container(container, submit_url):
            msg = "Error: could not find submission input/button inside question container."
            log(msg)
            tg_send_message(cfg, f"[{run_id}] {msg}")
            return

        log(f"Submitted {submit_url}. Waiting 18s for grading feedback...")
        time.sleep(18)
        container = locate_question_container(page, anchor) or container
        after = inspect_question_state(container)
        (run_dir / f"feedback_attempt_{attempt}.txt").write_text(after["text"], encoding="utf-8")
        after_shot = run_dir / f"after_attempt_{attempt}.png"
        container.screenshot(path=str(after_shot))

        if re.search(r"best\s*score\s*:\s*1(\b|\.0+)", after["text"], re.I):
            log(f"FULL SCORE ACHIEVED on attempt {attempt}!")
            tg_send_photo(
                cfg,
                after_shot.read_bytes(),
                f"FULL SCORE (1/1) on attempt {attempt}!\nURL: {submit_url}\nSummary: {summary}",
            )
            return

        prev_feedback = after["text"]
        prev_files = files
        tg_send_message(
            cfg,
            f"[{run_id}] Attempt {attempt} submitted: {submit_url}\nFeedback: {after['text'][:500]}\nRetrying...",
        )
        log("Not full score yet; retrying with grader feedback...")


def handle_tg_command(cfg: dict, cmd: str, page, container, last_status: str) -> bool:
    """Handles Telegram commands. Returns True if caller should force an immediate solve."""
    c = cmd.split()[0].lower()
    if c == "/status":
        tg_send_message(cfg, f"Agent alive ({datetime.now().strftime('%H:%M:%S')})\n{last_status}")
    elif c == "/shot":
        if container is not None:
            tg_send_photo(cfg, container.screenshot(), f"Live question view ({datetime.now().strftime('%H:%M:%S')})")
        else:
            tg_send_photo(cfg, page.screenshot(), f"Full page view ({datetime.now().strftime('%H:%M:%S')})")
    elif c == "/reload":
        page.reload(wait_until="domcontentloaded")
        tg_send_message(cfg, "Reloaded GA6 page.")
    elif c == "/solve":
        tg_send_message(cfg, "Forcing immediate solve check...")
        return True
    elif c == "/help":
        tg_send_message(cfg, "Commands:\n/status - current state\n/shot - live screenshot\n/reload - refresh page\n/solve - force solve now")
    return False


def mode_once(cfg: dict) -> None:
    from playwright.sync_api import sync_playwright

    anchor = cfg.get("question_anchor_text", "chart without a CSV")
    with sync_playwright() as p:
        browser, ctx, page = open_browser_session(p, cfg)
        try:
            page.goto(cfg["ga6_url"], wait_until="domcontentloaded")
            container = None
            for _ in range(8):
                time.sleep(2)
                container = locate_question_container(page, anchor)
                if container:
                    break
            if not container:
                body_preview = page.evaluate("() => (document.body?.innerText || '').slice(0, 220)")
                msg = f"GA6 question anchor not found (title={page.title()!r}, preview={body_preview!r})."
                log(msg)
                tg_send_message(cfg, msg)
                return
            state = inspect_question_state(container)
            if re.search(r"best\s*score\s*:\s*1(\b|\.0+)", state["text"], re.I):
                log("Already scored 1/1; skipping.")
                return
            is_open = (not state["hasNoChart"]) and (
                bool(state["svgs"]) or bool(state["imgs"]) or state["canvases"] > 0 or bool(state["inputs"])
            )
            if is_open:
                solve_open_chart(cfg, page, container)
            else:
                log("Checked once: No chart currently available.")
        finally:
            close_browser_session(browser, ctx)


def mode_run(cfg: dict) -> None:
    from playwright.sync_api import sync_playwright

    prevent_windows_sleep(True)
    log("Starting overnight watch loop (Windows sleep prevented)...")
    tg_send_message(cfg, "Night Chart Agent started! Watching GA6. Send /help for commands.")
    poll_s = int(cfg.get("poll_interval_seconds", 10))
    reload_s = int(cfg.get("reload_heartbeat_seconds", 600))
    anchor = cfg.get("question_anchor_text", "chart without a CSV")
    tg_offset = None

    try:
        with sync_playwright() as p:
            browser, ctx, page = open_browser_session(p, cfg)
            page.goto(cfg["ga6_url"], wait_until="domcontentloaded")
            last_reload = time.time()
            last_solved_sig = None
            last_status = "Starting..."
            alerted_missing = False

            while True:
                try:
                    if time.time() - last_reload >= reload_s:
                        log("Heartbeat reload of GA6 page...")
                        page.reload(wait_until="domcontentloaded")
                        last_reload = time.time()
                        time.sleep(3)

                    container = locate_question_container(page, anchor)
                    if not container:
                        last_status = "Question anchor not found (reloading)."
                        if not alerted_missing:
                            tg_send_message(cfg, "Warning: GA6 question not visible (maybe logged out?).")
                            alerted_missing = True
                        log("Question anchor not found; reloading page...")
                        page.reload(wait_until="domcontentloaded")
                        last_reload = time.time()
                        time.sleep(poll_s)
                        continue

                    alerted_missing = False
                    state = inspect_question_state(container)
                    last_status = state["text"][:350]
                    is_open = (not state["hasNoChart"]) and (
                        bool(state["svgs"]) or bool(state["imgs"]) or state["canvases"] > 0 or bool(state["inputs"])
                    )

                    tg_offset, cmds = tg_poll_commands(cfg, tg_offset)
                    force_solve = False
                    for cmd in cmds:
                        if handle_tg_command(cfg, cmd, page, container, last_status):
                            force_solve = True

                    if is_open or force_solve:
                        sig = (len(state["svgs"]), len(state["imgs"]), state["canvases"], state["text"][:200])
                        if force_solve or sig != last_solved_sig:
                            solve_open_chart(cfg, page, container)
                            last_solved_sig = sig
                    else:
                        last_solved_sig = None

                except Exception as exc:
                    log(f"Loop error (continuing): {exc}")
                    tg_send_message(cfg, f"Agent error (retrying): {exc}")

                time.sleep(poll_s)
    finally:
        prevent_windows_sleep(False)


def main() -> None:
    parser = argparse.ArgumentParser(description="GA6 Overnight Chart Agent with Telegram")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--login", action="store_true", help="Log into GA6 once and save session")
    group.add_argument("--test", action="store_true", help="Run healthcheck (GitHub, Vision LLM, Telegram, Browser)")
    group.add_argument("--run", action="store_true", help="Start overnight polling & auto-solver")
    group.add_argument("--once", action="store_true", help="Run a single check-and-solve pass (for GitHub Actions)")
    args = parser.parse_args()

    cfg = load_config()
    if args.login:
        mode_login(cfg)
    elif args.test:
        mode_test(cfg)
    elif args.run:
        mode_run(cfg)
    elif args.once:
        mode_once(cfg)


if __name__ == "__main__":
    main()
