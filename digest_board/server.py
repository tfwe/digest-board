#!/usr/bin/env python3
"""Digest Board HTTP server (stdlib only, tailnet-bound)."""
import datetime
import email.utils
import glob
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

HH = os.environ.get("HERMES_HOME", "/var/lib/hermes")
BOARD_DIR = os.path.dirname(os.path.abspath(__file__))
INDEX_HTML = os.path.join(BOARD_DIR, "index.html")
# PWA static assets: URL path -> (file name in BOARD_DIR, Content-Type, extra headers)
PWA_ASSETS = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json", {}),
    "/sw.js": ("sw.js", "text/javascript", {"Cache-Control": "no-cache"}),
    "/icon-192.png": ("icon-192.png", "image/png", {}),
    "/icon-512.png": ("icon-512.png", "image/png", {}),
}
GMAIL_SCRIPT = os.path.join(HH, "scripts", "gmail_open_threads.py")
GMAIL_BODY_SCRIPT = os.path.join(HH, "skills/productivity/google-workspace/scripts/gmail_body.py")
EMAIL_QUERY = "newer_than:3d -in:chats -category:promotions"  # same window as gmail_open_threads.py
GOOGLE_API = os.path.join(HH, "skills/productivity/google-workspace/scripts/google_api.py")
DIGEST_ACK = os.path.join(HH, "scripts", "digest_ack.json")
WA_ACK = os.path.join(HH, "scripts", "whatsapp_ack.json")
WA_LABELS = os.path.join(HH, "state", "whatsapp_labels.json")
WA_CHATS = os.path.join(os.environ.get("WHATSAPP_SPIKE") or "/var/lib/comms/whatsapp-spike", "state", "whatsapp_chats.json")
WA_READ = os.path.join(os.environ.get("WHATSAPP_SPIKE") or "/var/lib/comms/whatsapp-spike", "read.py")
COMMITMENTS_SCRIPT = os.path.join(HH, "scripts", "commitments.py")
PROMO_SCRIPT = os.path.join(HH, "scripts", "promo_sweep.py")
WAITING_SCRIPT = os.path.join(HH, "scripts", "waiting.py")
WAITING_STORE = os.path.join(HH, "state", "waiting.json")
WAITING_KEY_RE = re.compile(r"^[0-9a-f]{8}$")

WA_CACHE_TTL = 60.0
_wa_cache_lock = threading.Lock()
_wa_cache = {"ts": 0.0, "stdout": ""}
PROMO_CACHE_TTL = 600.0
_promo_cache_lock = threading.Lock()
_promo_cache = {"ts": 0.0, "data": None}
EMAIL_CACHE_TTL = 45.0
_email_cache_lock = threading.Lock()
_email_cache = {"ts": 0.0, "data": None}
MESSAGE_CACHE_TTL = 600.0
MESSAGE_MAX_CHARS = 4000
_message_cache_lock = threading.Lock()
_message_cache = {}  # thread id -> {"ts": monotonic, "data": payload}
THREAD_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_store_locks = {
    DIGEST_ACK: threading.Lock(),
    WA_ACK: threading.Lock(),
}


def find_py():
    pats = sorted(glob.glob(os.path.join(HH, "installs/*/environments/*/venv/bin/python")))
    return pats[0] if pats else sys.executable


def atomic_update_json(path, default_obj, mutator):
    lock = _store_locks[path]
    with lock:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = dict(default_obj)
        except Exception:
            data = dict(default_obj)
        mutator(data)
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.write("\n")
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return data


def fetch_email():
    """Cached like fetch_marketing(). Returns (items, snippet_error or None)."""
    now = time.monotonic()
    with _email_cache_lock:
        if _email_cache["data"] is not None and (now - _email_cache["ts"]) < EMAIL_CACHE_TTL:
            return _email_cache["data"]
    data = _fetch_email_uncached()
    with _email_cache_lock:
        _email_cache["ts"] = time.monotonic()
        _email_cache["data"] = data
    return data


def _invalidate_email_cache():
    with _email_cache_lock:
        _email_cache["ts"] = 0.0
        _email_cache["data"] = None


def _clean_snippet(raw):
    text = html.unescape(str(raw or ""))
    # Marketing mail pads snippets with invisible filler (combining grapheme joiner, zero-width
    # chars); drop those so the 3-line clamp shows words, not blank runs.
    text = re.sub(r"[\u034f\u00ad\u180e\u200b-\u200f\u2060-\u2064\ufeff]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:220]


def _fetch_snippets():
    """One Gmail search per refresh -> {threadId: snippet}. Raises on failure."""
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    p = subprocess.run(
        [find_py(), GOOGLE_API, "gmail", "search",
         "newer_than:3d -in:chats -category:promotions", "--max", "40"],
        capture_output=True, text=True, timeout=60, env=env,
    )
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:300] or "gmail search failed")
    rows = json.loads(p.stdout or "[]")
    out = {}
    for row in rows if isinstance(rows, list) else []:
        tid = str(row.get("threadId") or "")
        snip = _clean_snippet(row.get("snippet"))
        if tid and snip and tid not in out:
            out[tid] = snip
    return out


def _fetch_email_uncached():
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    # Gmail rate-limits per user and this call shares that budget with the marketing
    # classifier and anything run by hand. A 403 there is transient: retry once before
    # reporting an error, or the page renders "email: 0" for a quarter of a minute.
    p = None
    for attempt in range(2):
        p = subprocess.run(
            [find_py(), GMAIL_SCRIPT, "--days", "3"],
            capture_output=True, text=True, timeout=60, env=env,
        )
        if p.returncode == 0 or attempt == 1:
            break
        err = (p.stderr or p.stdout)
        if "403" not in err and "429" not in err and "rate" not in err.lower():
            break
        time.sleep(8)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:300] or "gmail_open_threads failed")
    items = []
    for line in p.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 6:
            continue
        date, frm, subj, n_msg, unread, tid = parts[:6]
        frm = frm.strip()
        subj = subj.strip()
        name, addr = email.utils.parseaddr(frm)
        subj_re = subj if subj.lower().startswith("re:") else "Re: " + subj
        items.append({
            "id": tid.strip(),
            "date": date.strip(),
            "from": frm,
            "subject": subj,
            "sender_email": addr.strip(),
            "sender_name": (name or "").strip(),
            "reply_subject": subj_re,
            "snippet": "",
            "n_messages": int(n_msg) if n_msg.strip().isdigit() else 1,
            "unread": unread.strip() == "UNREAD",
        })
    snip_err = None
    if items:
        try:
            snippets = _fetch_snippets()
            for it in items:
                it["snippet"] = snippets.get(it["id"], "")
        except Exception as e:
            snip_err = str(e)
    return {"items": items, "snippet_error": snip_err}


class MessageError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status
        self.msg = msg


def _find_message_id(thread_id):
    """Newest message of thread_id inside the email window, via the same search the list uses."""
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    try:
        p = subprocess.run(
            [find_py(), GOOGLE_API, "gmail", "search", EMAIL_QUERY, "--max", "40"],
            capture_output=True, text=True, timeout=60, env=env,
        )
    except subprocess.TimeoutExpired:
        raise MessageError(502, "gmail search timed out")
    if p.returncode != 0:
        raise MessageError(502, ((p.stderr or p.stdout).strip()[:300]) or "gmail search failed")
    try:
        rows = json.loads(p.stdout or "[]")
    except ValueError:
        raise MessageError(502, "gmail search returned non-JSON output")
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and str(row.get("threadId") or "") == thread_id and row.get("id"):
            return str(row["id"])
    raise MessageError(502, "thread not found in the last 3 days of mail")


def _clean_message_body(raw):
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    if re.search(r"<[a-zA-Z/!][^>]*>", text):
        # Body arrived as HTML: keep the words, drop the markup, then unescape entities.
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"[\u034f\u00ad\u180e\u200b-\u200f\u2060-\u2064\ufeff]", "", text)
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r"\n[ \t]*\n(\s*\n)+", "\n\n", text).strip()
    if len(text) > MESSAGE_MAX_CHARS:
        text = text[:MESSAGE_MAX_CHARS].rstrip() + "\n\n[truncated]"
    return text


def _fetch_message_uncached(thread_id):
    msg_id = _find_message_id(thread_id)
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    try:
        p = subprocess.run(
            [find_py(), GMAIL_BODY_SCRIPT, msg_id, "--chars", "0"],
            capture_output=True, text=True, timeout=60, env=env,
        )
    except subprocess.TimeoutExpired:
        raise MessageError(502, "gmail_body timed out")
    if p.returncode != 0:
        raise MessageError(502, ((p.stderr or p.stdout).strip()[:300]) or "gmail_body failed")
    lines = (p.stdout or "").split("\n")
    if not lines or not lines[0].startswith("#########"):
        raise MessageError(502, "unexpected gmail_body output")
    meta_from, meta_date, subject = "", "", ""
    body_start = 1
    for i, line in enumerate(lines[1:6], start=1):
        if line.startswith("FROM:"):
            left, _, right = line[5:].partition("| DATE:")
            meta_from, meta_date = left.strip(), right.strip()
        elif line.startswith("SUBJ:"):
            subject = line[5:].strip()
            body_start = i + 1
            break
    raw_body = "\n".join(lines[body_start:])
    if raw_body.strip() == "<<no text part found — message may be attachment-only>>":
        raise MessageError(502, "message has no text part (attachment-only)")
    body = _clean_message_body(raw_body)
    if not body:
        raise MessageError(502, "message body is empty")
    return {"ok": True, "thread": thread_id, "subject": subject,
            "from": meta_from, "date": meta_date, "body": body}


def fetch_message(thread_id):
    """On-demand full body for one thread. Cached 10 min per thread; failures are not cached."""
    now = time.monotonic()
    with _message_cache_lock:
        hit = _message_cache.get(thread_id)
        if hit and (now - hit["ts"]) < MESSAGE_CACHE_TTL:
            return hit["data"]
    data = _fetch_message_uncached(thread_id)
    with _message_cache_lock:
        _message_cache[thread_id] = {"ts": time.monotonic(), "data": data}
    return data


def _get_wa_raw():
    now = time.monotonic()
    with _wa_cache_lock:
        if _wa_cache["stdout"] and (now - _wa_cache["ts"]) < WA_CACHE_TTL:
            return _wa_cache["stdout"]
    p = subprocess.run(
        [sys.executable, WA_READ, "--hours", "36", "--count", "600"],
        capture_output=True, text=True, timeout=60,
    )
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:300] or "whatsapp read.py failed")
    with _wa_cache_lock:
        _wa_cache["ts"] = time.monotonic()
        _wa_cache["stdout"] = p.stdout
    return p.stdout


def _load_wa_labels():
    try:
        with open(WA_LABELS, encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if not k.startswith("_")}
    except Exception:
        return {}


def _load_wa_chats():
    try:
        with open(WA_CHATS, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if isinstance(v, dict)}
    except Exception:
        pass
    return {}


def _resolve_wa_label(chat, chats_meta, labels, fallback=None):
    meta = chats_meta.get(chat) or {}
    if chat.endswith("@g.us"):
        return meta.get("name") or labels.get(chat) or fallback or chat
    if meta.get("source") == "verifiedName" or meta.get("kind") == "business":
        return labels.get(chat) or meta.get("name") or fallback or chat
    return labels.get(chat) or meta.get("name") or fallback or chat


def _load_wa_state():
    try:
        with open(WA_ACK, encoding="utf-8") as f:
            data = json.load(f)
        chats = data.get("chats")
        muted = data.get("muted")
        return (
            chats if isinstance(chats, dict) else {},
            muted if isinstance(muted, dict) else {},
        )
    except Exception:
        return {}, {}


def fetch_whatsapp():
    raw = _get_wa_raw()
    chats = {}
    order = []
    cur = None
    for line in raw.splitlines():
        if line.startswith("    "):
            if cur is not None:
                cur["text"] = line.strip()
            continue
        if "  chat=" not in line:
            continue
        head, chat_part = line.rsplit("  chat=", 1)
        chat, msgid = (chat_part.split("  id=", 1) + [""])[:2] if "  id=" in chat_part \
            else (chat_part, "")
        bits = head.split("  ")
        ts = bits[0] if bits else ""
        who = (bits[1] if len(bits) > 1 else "?").replace(" [media]", "").strip()
        kind = bits[2].strip("()") if len(bits) > 2 else "?"
        cur = {"ts": ts, "who": who, "kind": kind, "text": "", "fromMe": who == "me", "id": msgid}
        if chat not in chats:
            chats[chat] = []
            order.append(chat)
        chats[chat].append(cur)

    labels = _load_wa_labels()
    chats_meta = _load_wa_chats()
    acks, muted = _load_wa_state()
    items = []
    for chat in order:
        if chat in muted:
            continue
        rows = chats[chat]
        ack_ts = acks.get(chat)
        if isinstance(ack_ts, str) and ack_ts:
            rows = [r for r in rows if r["ts"] > ack_ts]
        if not rows:
            continue
        last_me = max((i for i, r in enumerate(rows) if r["fromMe"]), default=-1)
        tail = rows[last_me + 1:]
        if not tail:
            continue
        fallback_who = next((r["who"] for r in tail if not r["fromMe"]), chat)
        label = _resolve_wa_label(chat, chats_meta, labels, fallback=fallback_who)
        newest = tail[-1]
        readable = next((r for r in reversed(tail) if (r["text"] or "").strip()), None)
        if readable is not None:
            text = readable["text"].replace("\n", " ")[:240]
        else:
            n = len(tail)
            text = f"{n} message{'s' if n != 1 else ''}, no text"
        items.append({
            "id": chat,
            "label": label,
            "ts": newest["ts"],
            "text": text,
            "count": len(tail),
            "is_group": chat.endswith("@g.us"),
        })
    return items


def fetch_commitments():
    p = subprocess.run(
        [sys.executable, COMMITMENTS_SCRIPT, "list"],
        capture_output=True, text=True, timeout=30,
    )
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:300] or "commitments.py failed")
    items = []
    for line in p.stdout.splitlines():
        line = line.strip()
        if not line.startswith("- "):
            continue
        parts = line[2:].split(" | ")
        if len(parts) < 3:
            continue
        due_part = parts[0].strip()
        due = due_part
        days = ""
        m = re.match(r"^(\S+|no date)\s+\(([^)]+)\)$", due_part)
        if m:
            due, days = m.group(1), m.group(2)
        text = parts[1].strip()
        cid = ""
        origin = ""
        origin_kind = ""
        origin_ref = ""
        for seg in parts[2:]:
            seg = seg.strip()
            if seg.startswith("id="):
                cid = seg[3:]
            elif seg.startswith("origin: "):
                origin = seg[8:]
            elif seg.startswith("origin-kind="):
                origin_kind = seg[12:]
            elif seg.startswith("origin-ref="):
                origin_ref = seg[11:]
        if cid:
            items.append({
                "id": cid,
                "due": due,
                "days": days,
                "text": text,
                "origin": origin,
                "origin_kind": origin_kind,
                "origin_ref": origin_ref,
            })
    return items


def _waiting_view(r, today):
    due = str(r.get("due_at") or "")
    days = None
    try:
        days = (datetime.date.fromisoformat(due) - today).days
    except ValueError:
        pass
    return {
        "key": str(r.get("key") or ""),
        "counterpart": str(r.get("counterpart") or ""),
        "subject": str(r.get("subject") or ""),
        "thread_id": str(r.get("thread_id") or ""),
        "due": due,
        "days": days,
        "bumps": r.get("bumps") or 0,
        "resolved_at": r.get("resolved_at"),
    }


def _merged_view(r):
    return {
        "key": str(r.get("key") or ""),
        "counterpart": str(r.get("counterpart") or ""),
        "subject": str(r.get("subject") or ""),
        "thread_id": str(r.get("thread_id") or ""),
        "superseded_reason": str(r.get("superseded_reason") or ""),
        "superseded_by": str(r.get("superseded_by") or ""),
        "superseded_at": r.get("superseded_at"),
    }


def fetch_waiting():
    """Open follow-ups, plus today's auto-resolves (audit trail; reversible via reopen)."""
    try:
        with open(WAITING_STORE, encoding="utf-8") as f:
            rows = json.load(f)
    except FileNotFoundError:
        rows = []
    if not isinstance(rows, list):
        raise RuntimeError("waiting store is not a JSON list")
    rows = [r for r in rows if isinstance(r, dict)]
    today = datetime.date.today()
    today_s = today.isoformat()
    open_rows = sorted(
        (r for r in rows if r.get("status") == "open"),
        key=lambda r: str(r.get("due_at") or "9999-99-99"),
    )
    recent = sorted(
        (r for r in rows if r.get("status") == "resolved" and r.get("resolved_at") == today_s),
        key=lambda r: str(r.get("counterpart") or ""),
    )
    merged = sorted(
        (r for r in rows if r.get("status") == "superseded"),
        key=lambda r: str(r.get("superseded_at") or ""),
        reverse=True,
    )[:10]
    return {
        "open": [_waiting_view(r, today) for r in open_rows],
        "recent": [_waiting_view(r, today) for r in recent],
        "merged": [_merged_view(r) for r in merged],
    }


def waiting_cmd(verb, kind, key, args=()):
    if not WAITING_KEY_RE.match(key):
        raise ValueError(f"invalid waiting key: {key!r}")
    p = subprocess.run(
        [sys.executable, WAITING_SCRIPT, verb, key, *args],
        capture_output=True, text=True, timeout=30,
    )
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:300] or f"waiting.py {verb} failed")
    return {"ok": True, "kind": kind, "id": key}


def mark_gmail_read(thread_id, frm="", subject=""):
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    py = find_py()
    msg_ids = []
    m = re.search(r"<([^>]+)>", frm or "")
    sender = m.group(1) if m else (frm or "").strip()
    query = f"from:{sender} is:unread" if sender else "is:unread"
    try:
        sp = subprocess.run(
            [py, GOOGLE_API, "gmail", "search", query, "--max", "20"],
            capture_output=True, text=True, timeout=30, env=env,
        )
        if sp.returncode == 0 and sp.stdout.strip():
            rows = json.loads(sp.stdout)
            for r in rows:
                if r.get("threadId") == thread_id and "UNREAD" in (r.get("labels") or []):
                    msg_ids.append(r["id"])
    except Exception as e:
        return False, f"search failed: {e}"

    if not msg_ids:
        msg_ids = [thread_id]

    errors = []
    modified = 0
    for mid in msg_ids:
        try:
            mp = subprocess.run(
                [py, GOOGLE_API, "gmail", "modify", mid, "--remove-labels", "UNREAD"],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if mp.returncode == 0:
                modified += 1
            else:
                errors.append((mp.stderr or mp.stdout).strip()[:200])
        except Exception as e:
            errors.append(str(e))

    if modified and not errors:
        return True, f"marked {modified} message(s) read"
    if modified:
        return True, f"marked {modified} read, partial errors: {'; '.join(errors)}"
    return False, "; ".join(errors) or "no messages modified"


def ack_email(tid, extra):
    today = datetime.date.today()
    expires = (today + datetime.timedelta(days=365)).isoformat()
    entry = {
        "from": str(extra.get("from") or ""),
        "subject": str(extra.get("subject") or ""),
        "reason": "acknowledged on digest board",
        "acked": today.isoformat(),
        "expires": expires,
    }
    default_doc = {
        "_doc": "Threads Carlo has acknowledged in chat as needing no reply.",
        "threads": {},
    }

    def mutate(data):
        threads = data.setdefault("threads", {})
        threads[tid] = entry

    atomic_update_json(DIGEST_ACK, default_doc, mutate)
    ok_gmail, note = mark_gmail_read(tid, entry["from"], entry["subject"])
    return {"ok": True, "kind": "email", "id": tid, "expires": expires,
            "gmail_marked_read": ok_gmail, "gmail_note": note}


def ack_whatsapp(chat_id, extra):
    raw_ts = str(extra.get("ts") or "").strip()
    if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", raw_ts):
        ack_ts = raw_ts
    elif re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", raw_ts):
        ack_ts = raw_ts + ":00"
    else:
        ack_ts = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    default_doc = {
        "_doc": "chats: chat id -> local timestamp (messages <= ts acked); muted: chat id -> {reason, muted} (permanently hidden)",
        "chats": {},
        "muted": {},
    }

    def mutate(data):
        chats = data.setdefault("chats", {})
        chats[chat_id] = ack_ts
        data.setdefault("muted", {})

    atomic_update_json(WA_ACK, default_doc, mutate)
    return {"ok": True, "kind": "whatsapp", "id": chat_id, "ts": ack_ts}


def mute_whatsapp(chat_id, extra):
    today = datetime.date.today().isoformat()
    reason = str(extra.get("reason") or "muted on digest board").strip()
    entry = {"reason": reason, "muted": today}
    default_doc = {
        "_doc": "chats: chat id -> local timestamp (messages <= ts acked); muted: chat id -> {reason, muted} (permanently hidden)",
        "chats": {},
        "muted": {},
    }

    def mutate(data):
        data.setdefault("chats", {})
        muted = data.setdefault("muted", {})
        muted[chat_id] = entry

    atomic_update_json(WA_ACK, default_doc, mutate)
    return {"ok": True, "kind": "whatsapp_mute", "id": chat_id, **entry}


def fetch_marketing():
    now = time.monotonic()
    with _promo_cache_lock:
        if _promo_cache["data"] is not None and (now - _promo_cache["ts"]) < PROMO_CACHE_TTL:
            return _promo_cache["data"]
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    try:
        p = subprocess.run(
            [find_py(), PROMO_SCRIPT, "classify", "--json"],
            capture_output=True, text=True, timeout=180, env=env,
        )
        if p.returncode != 0:
            raise RuntimeError((p.stderr or p.stdout).strip()[:300] or "promo_sweep classify failed")
        data = json.loads(p.stdout)
    except Exception:
        # A slow or quota-blocked Gmail read must not blank the Marketing section
        # (or keep the whole request open for minutes): serve the last good
        # payload and let the refresh happen on a later request.
        with _promo_cache_lock:
            if _promo_cache["data"] is not None:
                return _promo_cache["data"]
        raise
    for sec in ("candidates", "held_back"):
        for item in data.get(sec) or []:
            if isinstance(item, dict):
                item.pop("list_unsubscribe", None)
                item.pop("list_unsubscribe_post", None)
                item.pop("thread_id", None)
                item.pop("sender_domain", None)
    with _promo_cache_lock:
        _promo_cache["ts"] = time.monotonic()
        _promo_cache["data"] = data
    return data


def _invalidate_promo_cache():
    with _promo_cache_lock:
        _promo_cache["ts"] = 0.0
        _promo_cache["data"] = None


def run_promo_action(args, timeout=60):
    env = dict(os.environ, PYTHONPATH=os.path.join(HH, "hermes-agent"))
    p = subprocess.run(
        [find_py(), PROMO_SCRIPT, *args],
        capture_output=True, text=True, timeout=timeout, env=env,
    )
    _invalidate_promo_cache()
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:300] or f"promo_sweep {args[0]} failed")
    return json.loads(p.stdout)


def ack_commitment(cid):
    p = subprocess.run(
        [sys.executable, COMMITMENTS_SCRIPT, "done", cid],
        capture_output=True, text=True, timeout=30,
    )
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[:200] or "commitments.py done failed")
    return {"ok": True, "kind": "commitment", "id": cid}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(f"[{ts}] {self.address_string()} - {fmt % args}\n")
        sys.stdout.flush()

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status, html_bytes):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(html_bytes)

    def _send_static(self, filename, content_type, extra_headers):
        try:
            with open(os.path.join(BOARD_DIR, filename), "rb") as f:
                body = f.read()
        except OSError as e:
            self._send_json(404, {"ok": False, "error": f"{filename} error: {e}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for k, v in extra_headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        # Headers-only twin of do_GET for the PWA assets (curl -sI, install checks).
        path = self.path.split("?", 1)[0]
        if path in PWA_ASSETS:
            _, content_type, extra = PWA_ASSETS[path]
            filename = PWA_ASSETS[path][0]
            try:
                size = os.path.getsize(os.path.join(BOARD_DIR, filename))
            except OSError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            return
        if path in ("/", "/index.html"):
            # The page itself: HEAD must answer 200 like GET, or a probe (and the
            # service worker's shell precache) reads the app as missing.
            try:
                size = os.path.getsize(INDEX_HTML)
            except OSError:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in PWA_ASSETS:
            filename, content_type, extra = PWA_ASSETS[path]
            self._send_static(filename, content_type, extra)
            return
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_HTML, "rb") as f:
                    self._send_html(200, f.read())
            except OSError as e:
                self._send_json(500, {"ok": False, "error": f"index.html error: {e}"})
            return
        if path == "/api/message":
            qs = parse_qs(urlsplit(self.path).query)
            tid = (qs.get("thread") or [""])[0].strip()
            if not THREAD_ID_RE.match(tid):
                self._send_json(400, {"ok": False, "error": "missing or invalid thread"})
                return
            try:
                self._send_json(200, fetch_message(tid))
            except MessageError as e:
                self._send_json(e.status, {"ok": False, "error": e.msg})
            except Exception as e:  # noqa: BLE001
                self._send_json(502, {"ok": False, "error": str(e)[:300] or "message fetch failed"})
            return
        if path == "/api/items":
            errors = {}
            email, wa, comm = [], [], []
            waiting = {"open": [], "recent": [], "merged": []}
            marketing = {"candidates": [], "held_back": [], "filed": [], "never_touch": []}
            try:
                email_data = fetch_email()
                email = email_data["items"]
                if email_data["snippet_error"]:
                    errors["email_snippets"] = email_data["snippet_error"]
            except Exception as e:
                errors["email"] = str(e)
            try:
                wa = fetch_whatsapp()
            except Exception as e:
                errors["whatsapp"] = str(e)
            try:
                comm = fetch_commitments()
            except Exception as e:
                errors["commitments"] = str(e)
            try:
                waiting = fetch_waiting()
            except Exception as e:
                errors["waiting"] = str(e)
            try:
                marketing = fetch_marketing()
            except Exception as e:
                errors["marketing"] = str(e)
            payload = {
                "email": email,
                "whatsapp": wa,
                "commitments": comm,
                "waiting": waiting,
                "marketing": marketing,
                "generated": datetime.datetime.now().astimezone().isoformat(),
            }
            if errors:
                payload["errors"] = errors
            self._send_json(200, payload)
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path != "/api/ack":
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length)
            body = json.loads(raw.decode("utf-8"))
        except Exception as e:
            self._send_json(400, {"ok": False, "error": f"invalid json: {e}"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "body must be a JSON object"})
            return
        kind = str(body.get("kind") or "").strip()
        item_id = str(body.get("id") or "").strip()
        extra = body.get("extra") if isinstance(body.get("extra"), dict) else {}
        if not kind or not item_id:
            self._send_json(400, {"ok": False, "error": "missing kind or id"})
            return
        try:
            if kind == "email":
                res = ack_email(item_id, extra)
                _invalidate_email_cache()
            elif kind == "whatsapp":
                res = ack_whatsapp(item_id, extra)
            elif kind == "whatsapp_mute":
                res = mute_whatsapp(item_id, extra)
            elif kind == "commitment":
                res = ack_commitment(item_id)
            elif kind == "waiting":
                # Manual dismiss -> status 'dismissed' (not 'resolved'), so it stays out of
                # the "auto-resolved today" audit list.
                res = waiting_cmd("dismiss", kind, item_id)
            elif kind == "waiting_reopen":
                res = waiting_cmd("reopen", kind, item_id)
            elif kind == "waiting_bump":
                args = ["--days", "3"] + (["--undo"] if extra.get("undo") else [])
                res = waiting_cmd("bump", kind, item_id, args)
            elif kind == "promo_file":
                rec = run_promo_action(["file", item_id], timeout=45)
                res = {"ok": True, "kind": kind, "id": item_id, "record": rec}
            elif kind == "promo_keep":
                out = run_promo_action(["keep", item_id], timeout=30)
                res = {"ok": True, "kind": kind, "id": item_id, **out}
            elif kind == "promo_sweep_all":
                out = run_promo_action(["sweep-all"], timeout=180)
                res = {"ok": True, "kind": kind, "id": item_id, **out}
            elif kind == "promo_undo":
                out = run_promo_action(["undo", item_id], timeout=45)
                res = {"ok": True, "kind": kind, "id": item_id, **out}
            else:
                self._send_json(400, {"ok": False, "error": f"unknown kind: {kind}"})
                return
            self._send_json(200, res)
        except Exception as e:
            self._send_json(500, {"ok": False, "error": str(e)})


class BoardServer(ThreadingHTTPServer):
    allow_reuse_address = True


def main():
    host = os.environ.get("DIGEST_BOARD_HOST", "127.0.0.1").strip()
    port = int(os.environ.get("DIGEST_BOARD_PORT", "9130"))
    if not host or host in ("0.0.0.0", "::"):
        raise SystemExit(f"refusing unsafe bind host: {host!r}")
    srv = BoardServer((host, port), Handler)
    print(f"digest-board listening on http://{host}:{port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
