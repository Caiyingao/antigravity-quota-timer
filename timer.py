"""Check each Antigravity quota group independently, using only the official CLI."""
from datetime import datetime
import json
import os
import subprocess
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


def run():
    if subprocess.run(["agy", "login", "--status"], capture_output=True, timeout=20).returncode:
        raise SystemExit("Google OAuth sign-in required on this runner")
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
