"""بوت الأنبار بوست على تلغرام.

كل تشغيلة (كل 5 دقائق على GitHub Actions):
1. يقرأ أزرار المشرفين ورسائلهم (نشر / عاجل / قالب ثاني / تعديل / تجاهل) وينفذها.
2. يرصد مصادر غرفة جوبا (RSS وقنوات تلغرام العامة) ويختار أخبار الأنبار الجديدة.
3. يصيغ الخبر، ويرسم الكارت بصفحة الاستوديو نفسها، ويرسله للمشرفين للموافقة.

الإعدادات (GitHub Secrets / Variables):
  BOT_TOKEN          مفتاح البوت من BotFather (سري)
  ADMIN_IDS          أرقام حسابات المشرفين، مفصولة بفاصلة
  CHANNEL            قناة النشر، مثل @anbarpost أو -100xxxxxxxxxx
  ANTHROPIC_API_KEY  اختياري: صياغة العناوين بـ Claude (سري)
"""
from __future__ import annotations

import concurrent.futures as cf
import csv
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import feedparser
import requests

HERE = Path(__file__).resolve().parent
STATE_PATH = Path(os.environ.get("STATE_PATH", HERE / "state" / "state.json"))
TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMINS = [a.strip() for a in os.environ.get("ADMIN_IDS", "").split(",") if a.strip()]
CHANNEL = os.environ.get("CHANNEL", "").strip()
AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
AI_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5").strip()
MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN", "6"))
MAX_AGE_H = float(os.environ.get("MAX_AGE_HOURS", "4"))
TAGS = os.environ.get("POST_TAGS", "").strip() or "#الأنبار #الأنبار_بوست"
API = os.environ.get("TG_API") or f"https://api.telegram.org/bot{TOKEN}"
UA = {"User-Agent": "Mozilla/5.0 (AnbarPostBot; +https://t.me/)"}
BAGHDAD = timezone(timedelta(hours=3))

TEMPLATES = {"split-d": "مقسوم داكن", "split-l": "مقسوم فاتح", "loc": "بموقع", "trend": "متداول", "breaking": "عاجل"}
SIZES = {"post45": "4:5", "post": "3:4", "reel": "9:16"}
STUDIO_URL = os.environ.get("STUDIO_URL", "").strip() or "https://abdullahalturky.github.io/anbar-studio/"
LOOP_SECONDS = int(os.environ.get("LOOP_SECONDS", "240"))

# ---------------------------------------------------------------- relevance
PLACES = ["الأنبار", "الانبار", "الرمادي", "الفلوجة", "الفلوجه", "هيت", "الرطبة", "راوة", "الخالدية",
          "الحبانية", "الصقلاوية", "عامرية الفلوجة", "العامرية الفلوجة", "الرحالية", "النخيب", "طريبيل", "عكاشات",
          "منفذ الوليد", "البوفراج", "كبيسة", "الحقلانية", "بروانة", "الثرثار"]
PLACE_RX = re.compile("|".join(map(re.escape, PLACES)) +
                      r"|(?:قضاء|ناحية|مدينة)\s+(?:عنه|عانة|حديثة|القائم|البغدادي|الكرمة|العامرية)|سد حديثة|منفذ القائم|دبوس")
LOC_ORDER = ["الرمادي", "الفلوجة", "هيت", "حديثة", "القائم", "عنه", "عانة", "راوة", "الرطبة", "الكرمة", "الخالدية",
             "الحبانية", "الصقلاوية", "العامرية", "البغدادي", "النخيب", "الرحالية", "كبيسة"]
URGENT_RX = re.compile(r"عاجل|انفجار|اغتيال|مقتل|استشهاد|هجوم|حريق|غرق|اشتباك|قصف|وفاة|إصابة|اصابة")
CAT_RULES = [("أمن", r"شرطة|أمن|امني|أمني|عمليات|قوات|اعتقال|القبض|مخدرات|حشد|إرهاب|ارهاب"),
             ("خدمات", r"كهرباء|ماء|مجاري|بلدية|طريق|جسر|مشروع|إعمار|اعمار|تأهيل|تبليط"),
             ("صحة", r"صحة|مستشفى|مستشفيات|طبي|لقاح|مرض"),
             ("تعليم", r"تربية|مدرسة|مدارس|جامعة|طلبة|امتحان"),
             ("سياسة", r"مجلس|نائب|برلمان|انتخاب|المحافظ|حزب|تقدم|الحلبوسي"),
             ("اقتصاد", r"استثمار|سوق|أسعار|اسعار|تجارة|زراعة|نفط")]


def is_anbar(text: str, scope: str) -> bool:
    return scope == "anbar" or bool(PLACE_RX.search(text))


def guess_loc(text: str) -> str:
    for p in LOC_ORDER:
        if p in text:
            return p
    return "الأنبار"


def guess_cat(text: str) -> str:
    if URGENT_RX.search(text[:200]):
        return "عاجل"
    for name, rx in CAT_RULES:
        if re.search(rx, text):
            return name
    return "محلي"


# ---------------------------------------------------------------- text utils
TASHKEEL = re.compile(r"[ً-ْـ]")
NONWORD = re.compile(r"[^\w\s]", re.U)
STOP = set("في من على عن إلى الى مع و او أو ان أن إن الذي التي هذا هذه ذلك تلك قد لا ما بعد قبل خلال حول بين عاجل".split())


def norm(s: str) -> str:
    s = TASHKEEL.sub("", s or "")
    s = re.sub("[إأآ]", "ا", s).replace("ة", "ه").replace("ى", "ي")
    return NONWORD.sub(" ", s)


def tokens(s: str) -> set:
    return {w for w in norm(s).split() if len(w) > 2 and w not in STOP}


def similar(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(1, min(len(a), len(b)))


def strip_html(s: str) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t ]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def two_lines(t: str, limit: int = 34) -> str:
    """يقسم العنوان على سطرين متوازنين."""
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= limit:
        return t
    words = t.split(" ")
    best, cut = 1e9, 1
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        d = abs(len(a) - len(b))
        if d < best:
            best, cut = d, i
    return " ".join(words[:cut]) + "\n" + " ".join(words[cut:])


def headline_from(text: str) -> str:
    t = re.sub(r"https?://\S+|#\S+|@\S+", "", text)
    t = re.sub(r"^(عاجل|خاص|مباشر)\s*[|:：\-–]\s*", "", t.strip())
    first = re.split(r"(?<=[.!؟?\n])\s|\n", t, maxsplit=1)[0].strip(" .،-–|")
    if len(first) > 90:
        first = first[:90].rsplit(" ", 1)[0] + "…"
    return two_lines(first)


# ---------------------------------------------------------------- sources
TG_MSG = re.compile(r'<div class="tgme_widget_message_wrap[^"]*".*?(?=<div class="tgme_widget_message_wrap|</section>)', re.S)
TG_POST = re.compile(r'data-post="([^"]+)"')
TG_TEXT = re.compile(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S)
TG_TIME = re.compile(r'<time[^>]*datetime="([^"]+)"')
TG_PHOTO = re.compile(r"tgme_widget_message_photo_wrap[^>]*style=\"[^\"]*background-image:url\('([^']+)'\)")
TG_VTHUMB = re.compile(r"tgme_widget_message_video_thumb\"[^>]*style=\"[^\"]*background-image:url\('([^']+)'\)")


def load_sources():
    with open(os.environ.get("SOURCES_CSV") or HERE / "sources.csv", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def fetch_telegram(src):
    ch = src["url"].rstrip("/").split("/")[-1]
    r = requests.get(f"https://t.me/s/{ch}", headers=UA, timeout=20)
    r.raise_for_status()
    out = []
    for block in TG_MSG.findall(r.text):
        m = TG_POST.search(block)
        t = TG_TEXT.search(block)
        if not m or not t:
            continue
        text = strip_html(t.group(1))
        tm = TG_TIME.search(block)
        when = None
        if tm:
            try:
                when = datetime.fromisoformat(tm.group(1).replace("Z", "+00:00"))
            except ValueError:
                pass
        ph = TG_PHOTO.search(block) or TG_VTHUMB.search(block)
        out.append({"title": text.split("\n")[0][:200], "text": text, "link": f"https://t.me/{m.group(1)}",
                    "image": ph.group(1) if ph else "", "when": when})
    return out


def fetch_rss(src):
    r = requests.get(src["url"], headers=UA, timeout=20)
    r.raise_for_status()
    feed = feedparser.parse(r.content)
    out = []
    for e in feed.entries[:30]:
        title = strip_html(e.get("title", ""))
        pub = ((e.get("source") or {}).get("title") or "").strip()
        if pub and title.endswith(" - " + pub):
            title = title[: -len(pub) - 3].strip()
        summary = strip_html(e.get("summary", ""))
        if "news.google.com" in src["url"]:
            summary = ""  # ملخص غوغل هو العنوان نفسه
        img = ""
        for key in ("media_content", "media_thumbnail"):
            for m in e.get(key, []) or []:
                if m.get("url"):
                    img = m["url"]
                    break
            if img:
                break
        when = None
        tp = e.get("published_parsed") or e.get("updated_parsed")
        if tp:
            when = datetime(*tp[:6], tzinfo=timezone.utc)
        body = summary if summary and norm(summary).startswith(norm(title)[:40]) else (title + "\n" + summary)
        out.append({"title": title, "text": body.strip(), "link": e.get("link", ""),
                    "image": img, "when": when, "publisher": pub})
    return out


def fetch_all(sources):
    items, errors = [], 0

    def one(src):
        fn = fetch_telegram if src["connector"] == "telegram_public" else fetch_rss
        res = fn(src)
        for it in res:
            it["source"] = it.pop("publisher", "") or src["name"].split("—")[0].strip()
            it["scope"] = src["scope"]
        return res

    with cf.ThreadPoolExecutor(16) as ex:
        futs = {ex.submit(one, s): s for s in sources}
        for f in cf.as_completed(futs):
            try:
                items.extend(f.result())
            except Exception as e:  # noqa: BLE001
                errors += 1
                print("source failed:", futs[f]["name"], e.__class__.__name__)
    return items, errors


# ---------------------------------------------------------------- AI (optional)
def ai_write(item):
    if not AI_KEY:
        return None
    prompt = (
        "إنت محرر بمنصة الأنبار بوست الإخبارية. هذا خبر من مصدر إخباري:\n\n"
        f"{item['text'][:2500]}\n\n"
        "رجّع JSON فقط بهذي الحقول:\n"
        '{"relevant": هل الخبر يخص محافظة الأنبار العراقية (true/false),'
        ' "title": "عنوان قصير للكارت بالفصحى، سطرين كحد أقصى مفصولين بـ \\n، كل سطر 35 حرف تقريباً",'
        ' "post": "نص منشور قصير بالفصحى (2-4 جمل) بدون هاشتاكات، يلتزم بالمعلومات الواردة فقط",'
        ' "loc": "اسم المدينة أو القضاء", "urgent": true/false}'
    )
    try:
        r = requests.post("https://api.anthropic.com/v1/messages", timeout=60, headers={
            "x-api-key": AI_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": AI_MODEL, "max_tokens": 600, "messages": [{"role": "user", "content": prompt}]})
        r.raise_for_status()
        txt = "".join(c.get("text", "") for c in r.json().get("content", []))
        m = re.search(r"\{.*\}", txt, re.S)
        return json.loads(m.group(0)) if m else None
    except Exception as e:  # noqa: BLE001
        print("AI failed:", e.__class__.__name__)
        return None


# ---------------------------------------------------------------- images & cards
def og_image(url: str) -> str:
    if not url or "news.google.com" in url or "t.me/" in url:
        return ""
    try:
        r = requests.get(url, headers=UA, timeout=15)
        m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', r.text) or \
            re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', r.text)
        return html.unescape(m.group(1)) if m else ""
    except Exception:  # noqa: BLE001
        return ""


def download(url: str, dest: Path) -> str:
    if not url:
        return ""
    try:
        r = requests.get(url, headers=UA, timeout=20)
        ctype = r.headers.get("content-type", "").split(";")[0].strip()
        if r.ok and ctype.startswith("image") and len(r.content) > 8000:
            ext = {"image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}.get(ctype, ".jpg")
            dest = dest.with_suffix(ext)
            dest.write_bytes(r.content)
            return str(dest)
    except Exception:  # noqa: BLE001
        pass
    return ""


def render_cards(jobs):
    if not jobs:
        return
    jf = Path(tempfile.mkstemp(suffix=".json")[1])
    jf.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
    subprocess.run(["node", str(HERE / "render.js"), str(jf)], check=False, timeout=600)


# ---------------------------------------------------------------- telegram api
def tg(method, files=None, **params):
    data = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
            for k, v in params.items() if v is not None}
    for attempt in range(3):
        try:
            r = requests.post(f"{API}/{method}", data=data, files=files, timeout=60)
            j = r.json()
            if j.get("ok"):
                return j["result"]
            if j.get("error_code") == 429:
                time.sleep(j.get("parameters", {}).get("retry_after", 3))
                continue
            print("tg error", method, j.get("description"))
            return None
        except Exception as e:  # noqa: BLE001
            print("tg exception", method, e.__class__.__name__)
            time.sleep(2)
    return None


def keyboard(pid, published=False):
    if published:
        return {"inline_keyboard": []}
    return {"inline_keyboard": [
        [{"text": "✅ انشر", "callback_data": f"pub:{pid}"}, {"text": "🔴 انشر كعاجل", "callback_data": f"urg:{pid}"}],
        [{"text": "🎨 " + n, "callback_data": f"tpl:{pid}:{k}"} for k, n in list(TEMPLATES.items())[:4]],
        [{"text": "📐 " + n, "callback_data": f"siz:{pid}:{k}"} for k, n in SIZES.items()],
        [{"text": "✏️ تعديل", "callback_data": f"edt:{pid}"}, {"text": "❌ تجاهل", "callback_data": f"skp:{pid}"}],
    ]}


def admin_caption(p, note=""):
    t = f"📰 <b>{html.escape(p['source'])}</b>"
    if p.get("also"):
        t += " + " + html.escape("، ".join(p["also"][:3]))
    t += f"\n\n{html.escape(p['post'])}"
    if p.get("link"):
        t += f"\n\n🔗 <a href=\"{html.escape(p['link'])}\">المصدر</a>"
    if note:
        t += f"\n\n{note}"
    return t[:1020]


def channel_caption(p):
    return (p["post"].strip() + "\n\n" + TAGS).strip()[:1020]


# ---------------------------------------------------------------- state
def load_state():
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {"offset": 0, "seen": {}, "recent": [], "pending": {}, "queue": [], "await": {}, "started": False}


def save_state(st):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    st["seen"] = {k: v for k, v in st["seen"].items() if now - v < 4 * 86400}
    st["recent"] = st["recent"][-600:]
    st["pending"] = {k: v for k, v in st["pending"].items() if now - v.get("ts", now) < 3 * 86400}
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")


def uid(link, title):
    return hashlib.sha1((link or title).encode()).hexdigest()[:10]


# ---------------------------------------------------------------- card (re)build
def build_card(p, tmpdir: Path):
    img = ""
    if p.get("tg_file"):
        img = tg_download(p["tg_file"], tmpdir / f"{p['id']}_src")
    elif p.get("image_url"):
        img = download(p["image_url"], tmpdir / f"{p['id']}_src")
    out = tmpdir / f"{p['id']}_{p['tpl']}_{p.get('size', 'post45')}_{int(time.time())}.jpg"
    render_cards([{"tpl": p["tpl"], "size": p.get("size", "post45"), "title": p["title"], "loc": p["loc"],
                   "cat": p["cat"], "image": img, "out": str(out)}])
    return out if out.exists() else None


def tg_download(file_id: str, dest: Path) -> str:
    """ينزّل صورة أرسلها المستخدم للبوت."""
    f = tg("getFile", file_id=file_id)
    if not f or not f.get("file_path"):
        return ""
    base = API.replace("/bot", "/file/bot", 1)
    try:
        r = requests.get(f"{base}/{f['file_path']}", timeout=60)
        if r.ok:
            dest = dest.with_suffix(Path(f["file_path"]).suffix or ".jpg")
            dest.write_bytes(r.content)
            return str(dest)
    except Exception:  # noqa: BLE001
        pass
    return ""


def studio_buttons():
    return {"inline_keyboard": [
        [{"text": "🎬 افتح الاستوديو هنا", "web_app": {"url": STUDIO_URL}}],
        [{"text": "🌐 افتح بالمتصفح (للتنزيل والحفظ)", "url": STUDIO_URL}],
    ]}


def setup_bot(st):
    """زر القائمة يفتح الاستوديو، وقائمة الأوامر. مرة وحدة."""
    if st.get("setup_v") == 1:
        return
    tg("setChatMenuButton", menu_button={"type": "web_app", "text": "الاستوديو", "web_app": {"url": STUDIO_URL}})
    tg("setMyCommands", commands=[
        {"command": "studio", "description": "فتح استوديو الأنبار بوست"},
        {"command": "card", "description": "شلون أسوي كارت من صورة ونص"},
        {"command": "status", "description": "حالة البوت والرصد"},
        {"command": "start", "description": "رقم حسابك"}])
    st["setup_v"] = 1


def send_candidate(st, p, card: Path, only=None):
    p["msgs"] = {}
    for chat in (only or ADMINS):
        with open(card, "rb") as f:
            res = tg("sendPhoto", files={"photo": f}, chat_id=chat, caption=admin_caption(p),
                     parse_mode="HTML", reply_markup=keyboard(p["id"]))
        if res:
            p["msgs"][chat] = res["message_id"]
            p["file_id"] = res["photo"][-1]["file_id"]
    st["pending"][p["id"]] = p


def replace_card(p, card: Path, note=""):
    for chat, mid in p.get("msgs", {}).items():
        with open(card, "rb") as f:
            media = {"type": "photo", "media": "attach://card", "caption": admin_caption(p, note), "parse_mode": "HTML"}
            res = tg("editMessageMedia", files={"card": f}, chat_id=chat, message_id=mid,
                     media=media, reply_markup=keyboard(p["id"]))
        if res and res.get("photo"):
            p["file_id"] = res["photo"][-1]["file_id"]


def mark_done(p, note):
    for chat, mid in p.get("msgs", {}).items():
        tg("editMessageCaption", chat_id=chat, message_id=mid, caption=admin_caption(p, note),
           parse_mode="HTML", reply_markup={"inline_keyboard": []})


def publish(p):
    if not CHANNEL:
        return False, "ما محدد قناة النشر (CHANNEL)"
    res = tg("sendPhoto", chat_id=CHANNEL, photo=p["file_id"], caption=channel_caption(p))
    return (True, "") if res else (False, "ما انشر — تأكد البوت مشرف بالقناة")


# ---------------------------------------------------------------- updates
def handle_updates(st, tmpdir: Path, wait: int = 0):
    ups = tg("getUpdates", offset=st.get("offset", 0) + 1 if st.get("offset") else None, timeout=wait,
             allowed_updates=["message", "callback_query"]) or []
    for u in ups:
        st["offset"] = u["update_id"]
        try:
            if "callback_query" in u:
                on_callback(st, u["callback_query"], tmpdir)
            elif "message" in u:
                on_message(st, u["message"], tmpdir)
        except Exception as e:  # noqa: BLE001
            print("update failed:", e)


def on_callback(st, q, tmpdir):
    who = str(q["from"]["id"])
    tg("answerCallbackQuery", callback_query_id=q["id"], text="تم الاستلام")
    if who not in ADMINS:
        return
    parts = q["data"].split(":")
    act, pid = parts[0], parts[1]
    p = st["pending"].get(pid)
    if not p or p.get("done"):
        return
    by = q["from"].get("first_name", "")
    if act == "pub":
        ok, err = publish(p)
        if ok:
            p["done"] = "pub"
            mark_done(p, f"✅ نُشر بالقناة — {html.escape(by)}")
        else:
            tg("sendMessage", chat_id=who, text="⚠️ " + err)
    elif act == "urg":
        p["tpl"], p["cat"] = "breaking", "عاجل"
        card = build_card(p, tmpdir)
        if card:
            replace_card(p, card)
        ok, err = publish(p)
        if ok:
            p["done"] = "pub"
            mark_done(p, f"🔴 نُشر كعاجل — {html.escape(by)}")
        else:
            tg("sendMessage", chat_id=who, text="⚠️ " + err)
    elif act == "tpl":
        p["tpl"] = parts[2]
        card = build_card(p, tmpdir)
        if card:
            replace_card(p, card, f"🎨 القالب: {TEMPLATES.get(p['tpl'], p['tpl'])}")
    elif act == "siz":
        p["size"] = parts[2]
        card = build_card(p, tmpdir)
        if card:
            replace_card(p, card, f"📐 المقاس: {SIZES.get(p['size'], p['size'])}")
    elif act == "edt":
        res = tg("sendMessage", chat_id=who, parse_mode="HTML",
                 text="✏️ ارسل التعديل <b>ردّاً على هذي الرسالة</b>:\n"
                      "• السطر الأول (وإذا تريد الثاني) = عنوان الكارت\n"
                      "• بعد سطر فارغ = نص المنشور (اختياري)",
                 reply_markup={"force_reply": True})
        if res:
            st["await"][f"{who}:{res['message_id']}"] = pid
    elif act == "skp":
        p["done"] = "skip"
        mark_done(p, f"❌ تم التجاهل — {html.escape(by)}")


def on_message(st, m, tmpdir):
    chat = str(m["chat"]["id"])
    text = (m.get("text") or "").strip()
    if text.startswith("/start") or text.startswith("/id"):
        tg("sendMessage", chat_id=chat, text=f"أهلاً 👋\nرقم حسابك: {chat}\n"
                                              "حطه بـ ADMIN_IDS حتى توصلك أخبار الأنبار للموافقة.")
        return
    if chat not in ADMINS:
        return
    if text.startswith("/studio"):
        tg("sendMessage", chat_id=chat, text="🎬 استوديو الأنبار بوست بكل أقسامه: الكروت، والفيديوهات، والأغلفة.",
           reply_markup=studio_buttons())
        return
    if text.startswith("/card") or text.startswith("/help"):
        tg("sendMessage", chat_id=chat, parse_mode="HTML", text=(
            "🖼 <b>كارت من صورة ونص</b>\n"
            "دز صورة، واكتب بالتعليق عليها:\n"
            "• السطر الأول (والثاني إذا تريد) = عنوان الكارت\n"
            "• بعد سطر فارغ = نص المنشور\n\n"
            "أو دز نص بس بدون صورة، ويطلع الكارت بخلفية الهوية.\n"
            "يرجعلك الكارت ويا أزرار: القالب، والمقاس، والنشر بالقناة."))
        return
    if text.startswith("/status"):
        pend = sum(1 for p in st["pending"].values() if not p.get("done"))
        tg("sendMessage", chat_id=chat, text=f"البوت شغال ✅\nبانتظار الموافقة: {pend}\nبالطابور: {len(st['queue'])}\n"
                                              f"المصادر: {len(load_sources())}")
        return
    rep = m.get("reply_to_message")
    caption = (m.get("caption") or "").strip()
    if m.get("photo") or (text and not rep and not text.startswith("/")):
        manual_card(st, m, chat, caption if m.get("photo") else text, tmpdir)
        return
    if not rep or not text:
        return
    pid = st["await"].pop(f"{chat}:{rep['message_id']}", None)
    if not pid:
        for k, p in st["pending"].items():
            if p.get("msgs", {}).get(chat) == rep["message_id"]:
                pid = k
                break
    p = st["pending"].get(pid or "")
    if not p or p.get("done"):
        return
    head, _, body = text.partition("\n\n")
    lines = [x.strip() for x in head.split("\n") if x.strip()]
    p["title"] = "\n".join(lines[:2]) if len(lines) > 1 else two_lines(lines[0])
    if body.strip():
        p["post"] = body.strip()
    card = build_card(p, tmpdir)
    if card:
        replace_card(p, card, "✏️ تم التعديل")
    tg("sendMessage", chat_id=chat, text="تم التعديل ✅ راجع الكارت واضغط انشر.")


def split_title_post(text: str):
    head, _, body = text.partition("\n\n")
    lines = [x.strip() for x in head.split("\n") if x.strip()]
    if not lines:
        return "", body.strip()
    title = "\n".join(lines[:2]) if len(lines) > 1 and len(lines[0]) < 45 else headline_from(head)
    return title, (body.strip() or text.strip())


def manual_card(st, m, chat, text, tmpdir):
    if not text and not m.get("photo"):
        return
    title, post = split_title_post(text) if text else ("", "")
    if not title:
        tg("sendMessage", chat_id=chat, text="اكتب عنوان الخبر بالتعليق على الصورة حتى أسوي الكارت ✍️")
        return
    pid = f"m{chat[-4:]}{m['message_id']}"
    p = {"id": pid, "source": "من إرسالك", "link": "", "ts": time.time(), "also": [], "title": title, "post": post,
         "loc": guess_loc(text), "cat": guess_cat(text), "size": "post45", "manual": True}
    p["tpl"] = "breaking" if p["cat"] == "عاجل" else "split-d"
    if m.get("photo"):
        p["tg_file"] = m["photo"][-1]["file_id"]
    tg("sendChatAction", chat_id=chat, action="upload_photo")
    card = build_card(p, tmpdir)
    if card:
        send_candidate(st, p, card, only=[chat])
    else:
        tg("sendMessage", chat_id=chat, text="⚠️ ما گدرت أرسم الكارت، جرّب مرة ثانية.")


# ---------------------------------------------------------------- monitoring
def monitor(st, tmpdir: Path):
    sources = load_sources()
    items, errors = fetch_all(sources)
    now = datetime.now(timezone.utc)
    first_run = not st.get("started")
    fresh = []
    for it in items:
        key = uid(it["link"], it["title"])
        if key in st["seen"]:
            continue
        st["seen"][key] = time.time()
        if first_run:
            continue
        if it.get("when") and now - it["when"] > timedelta(hours=MAX_AGE_H):
            continue
        if len(it["text"]) < 25 or not is_anbar(it["text"], it["scope"]):
            continue
        toks = tokens(it["title"] or it["text"][:200])
        dup = None
        for rec in st["recent"]:
            if similar(toks, set(rec["t"])) >= 0.6:
                dup = rec
                break
        if dup:
            p = st["pending"].get(dup["id"])
            if p and it["source"] not in p.get("also", []) and it["source"] != p["source"]:
                p.setdefault("also", []).append(it["source"])
            continue
        it["id"], it["toks"] = key, sorted(toks)
        st["recent"].append({"id": key, "t": sorted(toks)})
        fresh.append(it)
    if first_run:
        st["started"] = True
        for chat in ADMINS:
            tg("sendMessage", chat_id=chat, text="✅ بوت الأنبار بوست اشتغل.\nابتدى يرصد "
                                                  f"{len(sources)} مصدر، وأي خبر جديد عن الأنبار يوصلك هنا للموافقة.")
        return
    # الأحدث أولاً، والباقي بالطابور
    fresh.sort(key=lambda x: x.get("when") or now, reverse=True)
    queue = fresh + st.get("queue", [])
    batch, st["queue"] = queue[:MAX_PER_RUN], [_slim(x) for x in queue[MAX_PER_RUN:MAX_PER_RUN + 30]]
    jobs, prepared = [], []
    for it in batch:
        ai = ai_write(it)
        if ai is not None and ai.get("relevant") is False:
            continue
        text = it["text"]
        p = {"id": it["id"], "source": it["source"], "link": it["link"], "ts": time.time(), "also": [],
             "title": (ai or {}).get("title") or headline_from(text),
             "post": (ai or {}).get("post") or _post_from(text),
             "loc": (ai or {}).get("loc") or guess_loc(text),
             "cat": "عاجل" if (ai or {}).get("urgent") else guess_cat(text)}
        p["tpl"] = "breaking" if p["cat"] == "عاجل" else "split-d"
        p["image_url"] = it.get("image") or og_image(it["link"])
        img = download(p["image_url"], tmpdir / f"{p['id']}_src")
        out = tmpdir / f"{p['id']}_{p['tpl']}.jpg"
        jobs.append({"tpl": p["tpl"], "title": p["title"], "loc": p["loc"], "cat": p["cat"], "image": img, "out": str(out)})
        prepared.append((p, out))
    render_cards(jobs)
    for p, out in prepared:
        if out.exists():
            send_candidate(st, p, out)
    print(f"sources={len(sources)} errors={errors} items={len(items)} fresh={len(fresh)} sent={len(prepared)}")


def _slim(it):
    d = dict(it)
    if isinstance(d.get("when"), datetime):
        d["when"] = d["when"].isoformat()
    return d


def _post_from(text: str) -> str:
    t = re.sub(r"https?://\S+|@\S+", "", text).strip()
    t = re.sub(r"\n{2,}", "\n", t)
    return t[:700].rsplit(" ", 1)[0] + ("…" if len(t) > 700 else "")


def selftest():
    """بدون مفتاح: يفحص المصادر ويرسم كارت تجريبي، حتى نتأكد إن كل شي شغال."""
    print("BOT_TOKEN غير موجود — فحص ذاتي فقط")
    sources = load_sources()
    items, errors = fetch_all(sources)
    anbar = [i for i in items if is_anbar(i["text"], i["scope"])]
    print(f"sources={len(sources)} failed={errors} items={len(items)} anbar={len(anbar)}")
    for it in anbar[:5]:
        print(" -", it["source"], "|", headline_from(it["text"]).replace("\n", " / "))
    out = Path(tempfile.mkdtemp()) / "selftest.jpg"
    t = headline_from(anbar[0]["text"]) if anbar else "فحص ذاتي لبوت الأنبار بوست"
    render_cards([{"tpl": "split-d", "title": t, "loc": "الأنبار", "cat": "محلي", "image": "", "out": str(out)}])
    print("card:", out.exists() and out.stat().st_size)


def main():
    if not TOKEN:
        selftest()
        return
    st = load_state()
    for q in st.get("queue", []):
        if isinstance(q.get("when"), str):
            try:
                q["when"] = datetime.fromisoformat(q["when"])
            except ValueError:
                q["when"] = None
    tmpdir = Path(tempfile.mkdtemp())
    t0 = time.time()
    try:
        setup_bot(st)
        handle_updates(st, tmpdir)
        save_state(st)
        if ADMINS:
            monitor(st, tmpdir)
            save_state(st)
        # يبقى يستلم الأزرار والرسائل لحد التشغيلة الجاية، حتى يرد بسرعة
        while time.time() - t0 < LOOP_SECONDS:
            handle_updates(st, tmpdir, wait=20)
            save_state(st)
    finally:
        save_state(st)


if __name__ == "__main__":
    main()
