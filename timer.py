"""Check each Antigravity quota group independently, using only the official CLI."""
from datetime import datetime
import json
import os
import re
import subprocess
import tempfile
import time

MODELS = {"Gemini Models": "gemini-4-neon-low",
          "Claude and GPT models": "claude-sonnet-5-5-low"}
WINDOW = 5 * 3600


def usage():
    result = subprocess.run(["agy", "usage", "--json"], capture_output=True,
                            text=True, timeout=40, check=True)
    response = json.loads(result.stdout)["response"]
    groups = {name: {} for name in MODELS}
    for line in response.splitlines():
        fields = line.split("\t")
        if fields[0] not in groups:
            continue
        name, label, percent, reset = fields
        values = groups[name]
        if label in values or not percent.endswith("%"):
            raise ValueError("Unexpected quota format")
        remaining = float(percent[:-1])
        if not 0 <= remaining <= 100:
            raise ValueError("Invalid remaining percentage")
        stamp = datetime.fromisoformat(reset).timestamp() if reset else None
        values[label] = (remaining, stamp)
    return groups


def candidate(group, now):
    week, weekly_reset = group["Weekly Limit Remaining"]
    short, deadline = group["Five Hour Limit Remaining"]
    if week < 10 or short != 100 or not weekly_reset or weekly_reset <= now:
        return False
    return not deadline or deadline <= now or abs(deadline - now - WINDOW) <= 60


def idle(first, second, elapsed):
    if not first or first <= time.time() - elapsed:
        return not second or second <= time.time()
    return bool(second and abs(second - first - elapsed) <= 2)


def redact(text):
    text = re.sub(r"(ya29\.|1//|eyJ)[^\s\"']+", "<REDACTED>", text)
    return re.sub(r"[^\s\"']+@[^\s\"']+", "<EMAIL>", text)


def send(model, conversation_id=None):
    args = [
        "agy", "-p", "只回复嗨，不使用工具。",
        "--no-server",
        "--disable-slash-commands",
        "--model", model,
        "--output-format", "json",
        "--print-timeout", "90s",
    ]
    if conversation_id:
        args.extend(["--conversation", conversation_id])
    with tempfile.TemporaryDirectory() as cwd:
        result = subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, timeout=110
        )
    if result.returncode != 0:
        raise RuntimeError(f"agy print failed (rc={result.returncode}): {redact(result.stderr.strip())[:400]}")
    payload = json.loads(result.stdout)
    if payload.get("status") != "SUCCESS":
        raise RuntimeError(f"Unexpected status: {payload.get('status')}")
    return payload.get("conversation_id"), payload.get("response", ""), payload


def run():
    if subprocess.run(["agy", "login", "--status"], capture_output=True, timeout=20).returncode:
        raise SystemExit("Google OAuth sign-in required on this runner")
    if os.environ.get("FORCE_SEND") == "true":
        before = usage()["Gemini Models"]
        print(f"Before force send - Gemini Models: weekly={before['Weekly Limit Remaining'][0]:g}% reset={before['Weekly Limit Remaining'][1]}, five_hour={before['Five Hour Limit Remaining'][0]:g}% reset={before['Five Hour Limit Remaining'][1]}")
        model = MODELS["Gemini Models"]
        conv_id, reply, payload = send(model)
        if reply.strip().rstrip("。！!") != "嗨":
            raise RuntimeError(f"Unexpected greeting (len={len(reply)}, status={payload.get('status')}, num_turns={payload.get('num_turns')})")
        print(f"Manual turn completed: 嗨 (model={model}, conversation_id={conv_id}, duration={payload.get('duration_seconds')}s, num_turns={payload.get('num_turns')})")
        after = usage()["Gemini Models"]
        print(f"After force send - Gemini Models: weekly={after['Weekly Limit Remaining'][0]:g}% reset={after['Weekly Limit Remaining'][1]}, five_hour={after['Five Hour Limit Remaining'][0]:g}% reset={after['Five Hour Limit Remaining'][1]}")
        return
    groups = usage()
    start = time.time()
    selected = [name for name in MODELS if candidate(groups[name], start)]
    print("Read five-hour and weekly limits for both groups")
    for name in MODELS:
        week, weekly_reset = groups[name]["Weekly Limit Remaining"]
        short, deadline = groups[name]["Five Hour Limit Remaining"]
        print(f"{name}: weekly={week:g}% reset={weekly_reset}, five_hour={short:g}% reset={deadline}")
    if os.environ.get("READ_ONLY", "true") != "false" or not selected:
        return
    for name in selected:
        time.sleep(15)
        current = usage()[name]
        if not candidate(current, time.time()):
            continue
        first = groups[name]["Five Hour Limit Remaining"][1]
        second = current["Five Hour Limit Remaining"][1]
        if not idle(first, second, time.time() - start):
            continue
        print(name, "eligible; delivery disabled until cloud authentication is verified")


if __name__ == "__main__":
    run()
