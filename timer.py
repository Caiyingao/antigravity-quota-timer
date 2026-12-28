"""Check each Antigravity quota group independently, using only the official CLI."""
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

MODELS = {
    "Gemini Models": "gemini-4-neon-low",
    "Claude and GPT models": "claude-sonnet-5-5-low",
}
WINDOW = 5 * 3600
CST = timezone(timedelta(hours=8))
CACHE_DIR = Path("quota-state")
CONVS_CACHE = CACHE_DIR / "conversations"
STATE_FILE = CACHE_DIR / "state.json"
ENC_PATH = Path("quota.enc")
AAD = b"antigravity-quota-v1"
MAX_DB_BYTES = 20 * 1024 * 1024
AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"
TOKEN_FILE = AGY_DIR / "antigravity-oauth-token-unified"


def is_valid_uuid(value):
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, TypeError):
        return False


def protect(mode):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key_hex = os.environ.pop("QUOTA_KEY").strip()
    cipher = AESGCM(bytes.fromhex(key_hex))
    if mode == "pack":
        payload = {}
        if STATE_FILE.exists():
            payload["state.json"] = base64.b64encode(STATE_FILE.read_bytes()).decode("ascii")
        if CONVS_CACHE.exists():
            for db in sorted(CONVS_CACHE.glob("*.db")):
                if not is_valid_uuid(db.stem):
                    raise ValueError(f"Unexpected conversation file: {db.name}")
                raw_db = db.read_bytes()
                if len(raw_db) > MAX_DB_BYTES:
                    raise ValueError(f"Conversation DB too large: {db.name}")
                payload[f"conversations/{db.name}"] = base64.b64encode(raw_db).decode("ascii")
        nonce = os.urandom(12)
        ENC_PATH.write_bytes(
            nonce + cipher.encrypt(nonce, json.dumps(payload).encode("utf-8"), AAD)
        )
        print(f"Encrypted state saved ({len(payload)} files)")
        return

    raw = ENC_PATH.read_bytes()
    payload = json.loads(cipher.decrypt(raw[:12], raw[12:], AAD).decode("utf-8"))
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    for name, encoded in payload.items():
        dest = (CACHE_DIR / name).resolve()
        if not dest.is_relative_to(CACHE_DIR.resolve()):
            raise ValueError("Unexpected state path")
        if name == "state.json":
            pass
        elif (
            dest.parent == CONVS_CACHE.resolve()
            and dest.suffix == ".db"
            and is_valid_uuid(dest.stem)
        ):
            pass
        else:
            raise ValueError(f"Unexpected state entry: {name}")
        data = base64.b64decode(encoded.encode("ascii"), validate=True)
        if len(data) > MAX_DB_BYTES:
            raise ValueError(f"Decoded entry too large: {name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
    print(f"Authenticated state restored ({len(payload)} files)")


if sys.argv[1:] in (["pack"], ["unpack"]):
    protect(sys.argv[1])
    sys.exit(0)


def save_state(data):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True))
    tmp.replace(STATE_FILE)


def load_state():
    if STATE_FILE.exists():
        data = json.loads(STATE_FILE.read_text())
    else:
        data = {"groups": {}}
    data.setdefault("groups", {})
    for name in MODELS:
        data["groups"].setdefault(name, {"after": 0})
    return data


def redact(text):
    text = re.sub(r"(ya29\.|1//|eyJ)[^\s\"']+", "<REDACTED>", text)
    return re.sub(r"[^\s\"']+@[^\s\"']+", "<EMAIL>", text)


def usage():
    result = subprocess.run(
        ["agy", "usage", "--json"],
        capture_output=True,
        text=True,
        timeout=40,
        check=True,
    )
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
    for name, values in groups.items():
        if "Weekly Limit Remaining" not in values or "Five Hour Limit Remaining" not in values:
            raise ValueError(f"Missing quota fields for {name}")
    return groups


def print_groups(prefix, groups):
    for name in MODELS:
        week, weekly_reset = groups[name]["Weekly Limit Remaining"]
        short, deadline = groups[name]["Five Hour Limit Remaining"]
        print(
            f"{prefix}{name}: weekly={week:g}% reset={weekly_reset}, "
            f"five_hour={short:g}% reset={deadline}"
        )


def candidate(group, now):
    week, weekly_reset = group["Weekly Limit Remaining"]
    short, deadline = group["Five Hour Limit Remaining"]
    if week < 10 or short != 100 or not weekly_reset or weekly_reset <= now:
        return False
    return not deadline or deadline <= now or abs(deadline - now - WINDOW) <= 60


def idle(first, second, first_at, second_at):
    if not first or first <= first_at:
        return not second or second <= second_at
    elapsed = second_at - first_at
    return bool(
        second
        and abs(second - second_at - WINDOW) <= 60
        and abs((second - first) - elapsed) <= 5
    )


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
        raise RuntimeError(
            f"agy print failed (rc={result.returncode}): {redact(result.stderr.strip())[:400]}"
        )
    payload = json.loads(result.stdout)
    if payload.get("status") != "SUCCESS":
        raise RuntimeError(f"Unexpected status: {payload.get('status')}")
    return payload.get("conversation_id"), payload.get("response", ""), payload


def restore_conversation(conv_id):
    if not is_valid_uuid(conv_id):
        raise RuntimeError(f"Invalid stored conversation_id: {conv_id}")
    src = CONVS_CACHE / f"{conv_id}.db"
    if not src.exists():
        raise RuntimeError(f"Missing dedicated conversation DB for {conv_id}")
    dst_dir = AGY_DIR / "conversations"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / f"{conv_id}.db"
    shutil.copy2(src, dst)
    os.chmod(dst, 0o600)


def snapshot_conversation(conv_id):
    if not is_valid_uuid(conv_id):
        raise RuntimeError(f"Invalid returned conversation_id: {conv_id}")
    src = AGY_DIR / "conversations" / f"{conv_id}.db"
    if not src.exists():
        raise RuntimeError(f"Conversation DB not found after turn: {conv_id}")
    CONVS_CACHE.mkdir(parents=True, exist_ok=True)
    tmp_db = CONVS_CACHE / f"{conv_id}.db.tmp"
    with sqlite3.connect(src) as src_conn:
        with sqlite3.connect(tmp_db) as dst_conn:
            src_conn.backup(dst_conn)
    raw = tmp_db.read_bytes()
    if len(raw) > MAX_DB_BYTES:
        tmp_db.unlink(missing_ok=True)
        raise RuntimeError(f"Conversation DB exceeds limit: {len(raw)}")
    if TOKEN_FILE.exists():
        tokens = json.loads(TOKEN_FILE.read_text()).get("token", {})
        if any(
            isinstance(tokens.get(k), str)
            and len(tokens[k]) > 20
            and tokens[k].encode("utf-8") in raw
            for k in ("access_token", "refresh_token")
        ):
            tmp_db.unlink(missing_ok=True)
            raise RuntimeError("Sensitive token detected in conversation DB")
    dst = CONVS_CACHE / f"{conv_id}.db"
    tmp_db.replace(dst)
    os.chmod(dst, 0o600)


def run():
    if subprocess.run(["agy", "login", "--status"], capture_output=True, timeout=20).returncode:
        raise SystemExit("Google OAuth sign-in required on this runner")

    if os.environ.get("FORCE_SEND") == "true":
        before = usage()
        print_groups("Before force send - ", before)
        model = MODELS["Gemini Models"]
        conv_id, reply, payload = send(model)
        if reply.strip().rstrip("。！!") != "嗨":
            raise RuntimeError(
                f"Unexpected greeting (len={len(reply)}, status={payload.get('status')}, "
                f"num_turns={payload.get('num_turns')})"
            )
        print(
            f"Manual turn completed: 嗨 (model={model}, conversation_id={conv_id}, "
            f"duration={payload.get('duration_seconds')}s, num_turns={payload.get('num_turns')})"
        )
        after = usage()
        print_groups("After force send - ", after)
        return

    data = load_state()
    if os.environ.get("READ_ONLY", "true") != "false":
        groups = usage()
        print("Read five-hour and weekly limits for both groups (read-only)")
        print_groups("", groups)
        save_state(data)
        return

    if not (6 <= datetime.now(CST).hour < 22):
        print("Outside daily window (06:00-22:00 CST); skipping")
        return

    now = int(time.time())
    due = []
    for name in MODELS:
        g = data["groups"][name]
        if g.get("pending"):
            print(f"{name}: blocked pending prior confirmation")
            continue
        if now < g.get("after", 0):
            print(f"{name}: cooldown until {g['after']}")
            continue
        due.append(name)

    if not due:
        return

    groups = usage()
    first_at = int(time.time())
    print("Read five-hour and weekly limits for both groups")
    print_groups("", groups)

    candidates = []
    for name in due:
        g = data["groups"][name]
        next_after = first_at + 3600
        deadline = groups[name]["Five Hour Limit Remaining"][1]
        if deadline and deadline > first_at:
            next_after = min(next_after, int(deadline) + 5)
        g["after"] = next_after
        if candidate(groups[name], first_at):
            candidates.append(name)
        else:
            print(f"{name}: skipped (not eligible)")
    save_state(data)

    if not candidates:
        return

    time.sleep(15)
    current_groups = usage()
    second_at = int(time.time())
    errors = []

    for name in candidates:
        first_deadline = groups[name]["Five Hour Limit Remaining"][1]
        second_deadline = current_groups[name]["Five Hour Limit Remaining"][1]
        if not candidate(current_groups[name], second_at):
            print(f"{name}: skipped after re-check")
            continue
        if not idle(first_deadline, second_deadline, first_at, second_at):
            print(f"{name}: active fixed countdown detected; skipped")
            continue

        g = data["groups"][name]
        conv_id = g.get("conversation_id")
        if conv_id:
            restore_conversation(conv_id)
            print(f"{name}: restored fixed conversation {conv_id}")

        g["after"] = 9999999999
        g["pending"] = True
        save_state(data)

        try:
            start = int(time.time())
            new_id, reply, payload = send(MODELS[name], conv_id)
            finished = int(time.time())
            if reply.strip().rstrip("。！!") != "嗨":
                raise RuntimeError(
                    f"Unexpected greeting (len={len(reply)}, num_turns={payload.get('num_turns')})"
                )
            if conv_id and new_id != conv_id:
                raise RuntimeError(f"Conversation ID changed: {conv_id} -> {new_id}")
            snapshot_conversation(new_id)
            g["conversation_id"] = new_id
            save_state(data)
            print(f"{name}: greeting completed ({new_id}, {payload.get('duration_seconds')}s)")

            observed = None
            pre_deadlines = {
                int(d) for d in (first_deadline, second_deadline) if d is not None
            }
            confirmed = False
            for delay in (3, 15, 30):
                time.sleep(delay)
                check = usage()[name]
                dl = check["Five Hour Limit Remaining"][1]
                if not dl:
                    continue
                dl_int = int(dl)
                if dl_int in pre_deadlines:
                    continue
                if not (start + WINDOW - 5 <= dl_int <= finished + WINDOW + 5):
                    continue
                if dl_int != observed:
                    observed = dl_int
                    continue
                g.update(
                    after=start + 3600,
                    deadline=dl_int,
                    verified=True,
                    conversation_id=new_id,
                    pending=False,
                )
                save_state(data)
                print(f"{name}: countdown verified (deadline={dl_int})")
                confirmed = True
                break
            if not confirmed:
                raise RuntimeError(f"{name}: unconfirmed countdown")
        except Exception as exc:
            errors.append(f"{name}: {exc}")

    if errors:
        raise RuntimeError("; ".join(errors))


if __name__ == "__main__":
    run()
