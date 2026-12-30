import os
import sqlite3
import asyncio
import random
import logging
import time
import uuid
import datetime
from urllib.parse import quote

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

# ---------- CONFIG ----------
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
ADMIN_IDS = {
    int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip()
}
DB_PATH = os.getenv("DB_PATH", "quiz.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
log = logging.getLogger("mpsc_quiz")

active_exam = None
participants = {}
student_tasks = {}
monitor_task = None
SUBJECTS = ["भूगोल", "राज्यशास्त्र", "इतिहास", "अर्थशास्त्र", "चालू घडामोडी", "बुद्धिमत्ता चाचणी", "गणित"]


# ---------- DATABASE ----------
def db():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    return con


def init_db():
    con = db()
    con.executescript("""
    CREATE TABLE IF NOT EXISTS questions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        question TEXT NOT NULL,
        a TEXT NOT NULL,
        b TEXT NOT NULL,
        c TEXT NOT NULL,
        d TEXT NOT NULL,
        correct INTEGER NOT NULL CHECK(correct BETWEEN 0 AND 3)
    );

    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS papers (
        paper_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        exam_date TEXT NOT NULL,
        question_count INTEGER NOT NULL,
        total_minutes INTEGER NOT NULL,
        join_window_seconds INTEGER NOT NULL DEFAULT 60,
        start_time TEXT NOT NULL DEFAULT '00:00',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS paper_questions (
        paper_id INTEGER NOT NULL,
        question_id INTEGER NOT NULL,
        position INTEGER NOT NULL,
        PRIMARY KEY(paper_id, question_id),
        UNIQUE(paper_id, position)
    );

    CREATE TABLE IF NOT EXISTS exams (
        exam_id TEXT PRIMARY KEY,
        started_at TEXT DEFAULT CURRENT_TIMESTAMP,
        question_count INTEGER NOT NULL,
        total_minutes INTEGER NOT NULL,
        status TEXT NOT NULL,
        paper_id INTEGER,
        scheduled_start_at TEXT
    );

    CREATE TABLE IF NOT EXISTS exam_questions (
        exam_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        question_id INTEGER NOT NULL,
        PRIMARY KEY(exam_id, position)
    );

    CREATE TABLE IF NOT EXISTS results (
        exam_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        username TEXT,
        score INTEGER DEFAULT 0,
        attempted INTEGER DEFAULT 0,
        completed INTEGER DEFAULT 0,
        elapsed_seconds REAL,
        PRIMARY KEY(exam_id, user_id)
    );

    CREATE TABLE IF NOT EXISTS exam_answers (
        exam_id TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        question_id INTEGER NOT NULL,
        selected_original INTEGER NOT NULL,
        is_correct INTEGER NOT NULL,
        PRIMARY KEY(exam_id, user_id, question_id)
    );
    """)

    paper_columns = {row[1] for row in con.execute("PRAGMA table_info(papers)").fetchall()}
    if "join_window_seconds" not in paper_columns:
        con.execute("ALTER TABLE papers ADD COLUMN join_window_seconds INTEGER NOT NULL DEFAULT 60")
    if "start_time" not in paper_columns:
        con.execute("ALTER TABLE papers ADD COLUMN start_time TEXT NOT NULL DEFAULT '00:00'")
    if "exam_date" not in paper_columns:
        con.execute("ALTER TABLE papers ADD COLUMN exam_date TEXT NOT NULL DEFAULT ''")

    result_columns = {row[1] for row in con.execute("PRAGMA table_info(results)").fetchall()}
    if "username" not in result_columns:
        con.execute("ALTER TABLE results ADD COLUMN username TEXT")

    question_columns = {
        row[1] for row in con.execute("PRAGMA table_info(questions)").fetchall()
    }
    if "explanation" not in question_columns:
        con.execute("ALTER TABLE questions ADD COLUMN explanation TEXT NOT NULL DEFAULT ''")
    question_columns = {row[1] for row in con.execute("PRAGMA table_info(questions)").fetchall()}
    if "subject" not in question_columns:
        con.execute("ALTER TABLE questions ADD COLUMN subject TEXT NOT NULL DEFAULT 'सामान्य'")
    if "used" not in question_columns:
        con.execute("ALTER TABLE questions ADD COLUMN used INTEGER NOT NULL DEFAULT 0")
    exam_columns = {row[1] for row in con.execute("PRAGMA table_info(exams)").fetchall()}
    if "review_sent" not in exam_columns:
        con.execute("ALTER TABLE exams ADD COLUMN review_sent INTEGER NOT NULL DEFAULT 0")

    # Migrate databases created by the earlier version.
    exam_columns = {
        row[1] for row in con.execute("PRAGMA table_info(exams)").fetchall()
    }
    if "total_minutes" not in exam_columns:
        con.execute("ALTER TABLE exams ADD COLUMN total_minutes INTEGER NOT NULL DEFAULT 15")

    exam_columns = {row[1] for row in con.execute("PRAGMA table_info(exams)").fetchall()}
    if "paper_id" not in exam_columns:
        con.execute("ALTER TABLE exams ADD COLUMN paper_id INTEGER")
    if "scheduled_start_at" not in exam_columns:
        con.execute("ALTER TABLE exams ADD COLUMN scheduled_start_at TEXT")

    result_columns = {
        row[1] for row in con.execute("PRAGMA table_info(results)").fetchall()
    }
    if "elapsed_seconds" not in result_columns:
        con.execute("ALTER TABLE results ADD COLUMN elapsed_seconds REAL")

    answer_columns = {
        row[1] for row in con.execute("PRAGMA table_info(exam_answers)").fetchall()
    }
    if "time_taken_seconds" not in answer_columns:
        con.execute("ALTER TABLE exam_answers ADD COLUMN time_taken_seconds REAL")

    defaults = {"question_count": "20", "total_minutes": "15", "join_window_seconds": "60"}
    for key, value in defaults.items():
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            (key, value)
        )
    con.commit()
    con.close()


def get_setting(key):
    con = db()
    row = con.execute(
        "SELECT value FROM settings WHERE key=?", (key,)
    ).fetchone()
    con.close()
    return row[0]


def set_setting(key, value):
    con = db()
    con.execute(
        "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
        (key, str(value))
    )
    con.commit()
    con.close()


def parse_start_time(value):
    value = value.strip().upper().replace(".", ":")
    for fmt in ("%H:%M", "%I:%M %p", "%I:%M%p"):
        try:
            return datetime.datetime.strptime(value, fmt).strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError("वेळ HH:MM किंवा 11:00 AM स्वरूपात द्या.")


def parse_exam_date(value):
    value = value.strip()
    try:
        return datetime.datetime.strptime(value, "%d-%m-%Y").strftime("%d-%m-%Y")
    except ValueError:
        raise ValueError("तारीख DD-MM-YYYY स्वरूपात द्या. उदा. 31-12-2026")


def is_admin(uid):
    return uid in ADMIN_IDS


def restore_scheduled_exam(exam_id=None):
    """Rebuild a scheduled/running exam after a Railway process restart."""
    global active_exam
    con = db()
    if exam_id:
        row = con.execute(
            "SELECT e.exam_id,e.question_count,e.total_minutes,e.paper_id,e.scheduled_start_at,p.name,p.join_window_seconds "
            "FROM exams e JOIN papers p ON p.paper_id=e.paper_id "
            "WHERE e.exam_id=? AND e.status IN ('scheduled','active')", (exam_id,)
        ).fetchone()
    else:
        row = con.execute(
            "SELECT e.exam_id,e.question_count,e.total_minutes,e.paper_id,e.scheduled_start_at,p.name,p.join_window_seconds "
            "FROM exams e JOIN papers p ON p.paper_id=e.paper_id "
            "WHERE e.status IN ('scheduled','active') ORDER BY e.started_at DESC LIMIT 1"
        ).fetchone()
    if not row:
        con.close()
        return None
    eid,count,minutes,paper_id,scheduled_text,name,join_secs = row
    if not scheduled_text:
        con.close()
        return None
    questions = con.execute(
        "SELECT q.subject,q.id,q.question,q.a,q.b,q.c,q.d,q.correct "
        "FROM exam_questions eq JOIN questions q ON q.id=eq.question_id "
        "WHERE eq.exam_id=? ORDER BY eq.position", (eid,)
    ).fetchall()
    con.close()
    scheduled = datetime.datetime.fromisoformat(scheduled_text)
    now = datetime.datetime.now(scheduled.tzinfo)
    delay = (scheduled-now).total_seconds()
    now_mono = time.monotonic()
    start_mono = now_mono + delay
    active_exam = {
        "id":eid,"name":name,"questions":[tuple(r[1:]) for r in questions],
        "count":count,"minutes":minutes,"started":start_mono,
        "join_deadline":start_mono+join_secs,
        "deadline":start_mono+minutes*60,"active":True,
        "scheduled":delay>0,"start_delay":max(0.0,delay),"paper_id":paper_id
    }
    return active_exam


# ---------- COMMON ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].startswith("exam_"):
        requested_exam = context.args[0][5:]
        if not active_exam or active_exam.get("id") != requested_exam:
            restore_scheduled_exam(requested_exam)
            if active_exam and active_exam.get("id") == requested_exam:
                global monitor_task
                if monitor_task is None or monitor_task.done():
                    monitor_task = asyncio.create_task(exam_monitor(context.application, requested_exam))
        if active_exam and active_exam.get("id") == requested_exam and active_exam.get("active"):
            await join_exam(update, context)
            return
        await update.message.reply_text("ही परीक्षा उपलब्ध नाही. Admin ने परीक्षा शेड्यूल केली आहे का ते तपासा.")
        return
    await update.message.reply_text(
        "🙏 MPSC Chaha Pani Quiz Bot\n\n"
        "परीक्षेत सहभागी होण्यासाठी /join पाठवा.\n"
        "मदतीसाठी /help वापरा."
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_admin(uid):
        context.user_data.clear()
        await update.message.reply_text("चालू Admin प्रक्रिया रद्द केली.")
        return
    p = participants.get(uid)
    if p and active_exam and active_exam.get("active") and not p.get("submitted"):
        p["submitted"] = True
        p["event"].set()
        await update.message.reply_text("तुमची टेस्ट सबमिट केली. उर्वरित प्रश्न स्किप मानले जातील.")
    else:
        await update.message.reply_text("रद्द करण्यासाठी चालू परीक्षा नाही.")


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "विद्यार्थी: /start, /join\n"
        "Admin: /admin\n\n"
        "परीक्षा सुरू असताना बॉटच्या वैयक्तिक Chat मध्ये /join पाठवा."
    )


# ---------- ADMIN PANEL ----------
def admin_markup():
    rows = [
        [InlineKeyboardButton("📚 प्रश्न व्यवस्थापन", callback_data="menu_questions")],
        [InlineKeyboardButton("📄 प्रश्नपत्रिका", callback_data="menu_papers")],
        [InlineKeyboardButton("🚀 परीक्षा नियंत्रण", callback_data="menu_exam")],
        [InlineKeyboardButton("🏆 निकाल व रँकिंग", callback_data="menu_results")],
        [InlineKeyboardButton("⚙️ सर्व सेटिंग", callback_data="menu_settings")],
    ]
    return InlineKeyboardMarkup(rows)


def submenu(items):
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=key)] for label, key in items] + [[InlineKeyboardButton("⬅️ मुख्य Admin Panel", callback_data="admin_home")]])


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Admin परवानगी नाही.")
        return
    await update.message.reply_text(
        "📚 MPSC CHAHA PANI – ADMIN PANEL",
        reply_markup=admin_markup()
    )


async def show_count(q):
    con = db()
    n = con.execute("SELECT COUNT(*) FROM questions").fetchone()[0]
    con.close()
    await q.answer()
    await q.message.reply_text(f"एकूण तयार प्रश्न: {n}")


async def show_list(q):
    con = db()
    rows = con.execute(
        "SELECT id,question FROM questions ORDER BY id"
    ).fetchall()
    con.close()
    await q.answer()
    if not rows:
        await q.message.reply_text("अजून प्रश्न तयार केलेले नाहीत.")
        return
    await q.message.reply_text(f"एकूण प्रश्न: {len(rows)}")
    for start_i in range(0, len(rows), 15):
        chunk = rows[start_i:start_i + 15]
        msg = "\n\n".join(
            f"ID: {qid}\n{question[:250]}" for qid, question in chunk
        )
        await q.message.reply_text(msg)


async def show_settings(q):
    await q.answer()
    await q.message.reply_text(
        "⚙️ सध्याची सेटिंग\n\n"
        f"प्रश्नसंख्या: {get_setting('question_count')}\n"
        f"एकूण वेळ: {get_setting('total_minutes')} मिनिटे\n"
        f"Join Window: {get_setting('join_window_seconds')} सेकंद\n"
        "प्रत्येक प्रश्नाला स्वतंत्र वेळ: नाही"
    )


# ---------- ADMIN INPUT ----------
async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    mode = context.user_data.get("mode")
    if not mode:
        return

    text_value = update.message.text.strip()

    if mode == "bulk_question":
        import re
        # प्रश्नातील सर्व ओळी पहिल्या रिकाम्या ओळीपर्यंत घ्या.
        # त्या रिकाम्या ओळीनंतर फक्त 1/2/3/4 किंवा १/२/३/४ ने सुरू होणाऱ्या ओळी पर्याय आहेत.
        parts = re.split(r"\r?\n[ \t]*\r?\n[ \t]*\r?\n", text_value, maxsplit=1)
        if len(parts) != 2:
            await update.message.reply_text(
                "❌ प्रश्न आणि पर्याय यांच्या मध्ये दोन रिकाम्या ओळी ठेवा. एक रिकामी ओळ ग्राह्य नाही.\n\n"
                "उदाहरण:\nभारताची राजधानी कोणती?\nराजधानी कोणत्या राज्यात आहे?\n\n\n"
                "1) मुंबई\n2) पुणे\n3) नवी दिल्ली ✅\n4) कोलकाता"
            )
            return
        question = parts[0].strip()
        option_lines = [line.strip() for line in parts[1].splitlines() if line.strip()]
        if not question:
            await update.message.reply_text("❌ प्रश्न रिकामा आहे. रिकाम्या ओळीच्या वर प्रश्न लिहा.")
            return
        parsed = []
        correct = None
        pattern = re.compile(r"^\s*([1-4१-४])\s*[.)、:-]?\s*(.*?)\s*$")
        digits = {"१": "1", "२": "2", "३": "3", "४": "4"}
        for line in option_lines:
            marked = "✅" in line or "✔" in line or "✓" in line
            clean = line.replace("✅", "").replace("✔", "").replace("✓", "").strip()
            match = pattern.match(clean)
            if not match:
                await update.message.reply_text("❌ रिकाम्या ओळीनंतर फक्त 1), 2), 3), 4) किंवा १), २), ३), ४) असे क्रमांकित पर्याय द्या. A/B/C/D ग्राह्य धरले जाणार नाहीत.")
                return
            number = digits.get(match.group(1), match.group(1))
            parsed.append((int(number), match.group(2).strip()))
            if marked:
                if correct is not None:
                    await update.message.reply_text("❌ फक्त एका बरोबर उत्तरासमोर ✅ लावा.")
                    return
                correct = int(number) - 1
        if len(parsed) != 4 or sorted(n for n, _ in parsed) != [1, 2, 3, 4]:
            await update.message.reply_text("❌ 1), 2), 3), 4) असे चारही पर्याय द्या.")
            return
        if any(not value for _, value in parsed):
            await update.message.reply_text("❌ पर्याय रिकामा ठेवू नका.")
            return
        if correct is None:
            await update.message.reply_text("❌ बरोबर उत्तराच्या पर्यायाच्या शेवटी ✅ लावा.")
            return
        options = [dict(parsed)[i] for i in range(1, 5)]
        con = db()
        cur = con.execute(
            "INSERT INTO questions(question,a,b,c,d,correct,explanation,subject) VALUES(?,?,?,?,?,?,?,?)",
            (question, *options, correct, "", context.user_data.get("subject", "सामान्य"))
        )
        qid = cur.lastrowid
        paper_id = context.user_data.get("paper_id")
        if paper_id:
            pos = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM paper_questions WHERE paper_id=?", (paper_id,)).fetchone()[0]
            con.execute("INSERT OR IGNORE INTO paper_questions(paper_id,question_id,position) VALUES(?,?,?)", (paper_id, qid, pos))
        con.commit(); con.close()
        await update.message.reply_text(
            f"✅ प्रश्न सेव्ह झाला! (ID: {qid})\nविषय: {context.user_data.get('subject', 'सामान्य')}\n\n"
            "पुढचा प्रश्न याच फॉरमॅटमध्ये पाठवा. प्रश्न जोडणे थांबवण्यासाठी /cancel पाठवा."
        )
        return

    if mode == "explanation":
        data = context.user_data.get("data", {})
        correct = data.get("correct")
        if correct is None:
            context.user_data.clear()
            await update.message.reply_text("प्रश्नाची माहिती हरवली आहे. कृपया पुन्हा प्रश्न जोडा.")
            return
        con = db()
        if context.user_data.get("edit_id"):
            con.execute("""
                UPDATE questions SET question=?,a=?,b=?,c=?,d=?,correct=?,explanation=?
                WHERE id=?
            """, (data["question"], data["a"], data["b"], data["c"], data["d"],
                  correct, text_value, context.user_data["edit_id"]))
            msg = "✅ प्रश्न आणि स्पष्टीकरण अपडेट झाले."
        else:
            con.execute("""
                INSERT INTO questions(question,a,b,c,d,correct,explanation,subject)
                VALUES(?,?,?,?,?,?,?,?)
            """, (data["question"], data["a"], data["b"], data["c"], data["d"],
                  correct, text_value, context.user_data.get("subject", "सामान्य")))
            msg = "✅ प्रश्न सेव्ह झाला."
        paper_id = context.user_data.get("paper_id")
        subject = context.user_data.get("subject")
        if paper_id and not context.user_data.get("edit_id"):
            qid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            pos = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM paper_questions WHERE paper_id=?", (paper_id,)).fetchone()[0]
            con.execute("INSERT OR IGNORE INTO paper_questions(paper_id,question_id,position) VALUES(?,?,?)", (paper_id, qid, pos))
        con.commit()
        con.close()
        if context.user_data.get("edit_id"):
            context.user_data.clear()
            await update.message.reply_text(msg)
        else:
            context.user_data.clear()
            next_data = {"mode": "add", "stage": 0, "data": {}}
            if subject:
                next_data["subject"] = subject
            if paper_id:
                next_data["paper_id"] = paper_id
            context.user_data.update(next_data)
            await update.message.reply_text(msg + "\nआता पुढील प्रश्न लिहा:")
        return

    paper_edit_modes = {
        "paper_edit_name": "name",
        "paper_edit_start": "start_time",
        "paper_edit_date": "exam_date",
        "paper_edit_minutes": "total_minutes",
        "paper_edit_join": "join_window_seconds"
    }
    if mode in paper_edit_modes:
        paper_id = context.user_data.get("paper_id")
        key = paper_edit_modes[mode]
        if key == "exam_date":
            try:
                value = parse_exam_date(text_value)
            except ValueError:
                await update.message.reply_text("तारीख DD-MM-YYYY स्वरूपात द्या. उदा. 31-12-2026")
                return
        elif key == "start_time":
            try:
                value = parse_start_time(text_value)
            except ValueError:
                await update.message.reply_text("वेळ 11:00 AM किंवा 23:00 स्वरूपात द्या. उदा. 11:00 AM")
                return
        elif key in ("question_count", "total_minutes", "join_window_seconds"):
            try:
                value = int(text_value)
                if value < (0 if key == "join_window_seconds" else 1): raise ValueError
            except ValueError:
                await update.message.reply_text("1 किंवा त्यापेक्षा मोठी पूर्ण संख्या द्या.")
                return
        else:
            value = text_value
        con = db()
        con.execute(f"UPDATE papers SET {key}=? WHERE paper_id=?", (value, paper_id))
        con.commit(); con.close()
        context.user_data.clear()
        await update.message.reply_text("✅ बदल सेव्ह झाला.")
        return

    if mode == "paper_name":
        if not text_value:
            await update.message.reply_text("प्रश्नपत्रिकेचे नाव रिकामे ठेवू नका.")
            return
        context.user_data.setdefault("paper_data", {})["name"] = text_value
        context.user_data["paper_data"]["exam_date"] = ""
        context.user_data["paper_data"]["total_minutes"] = int(get_setting("total_minutes"))
        context.user_data["mode"] = "paper_library_count"
        context.user_data["current_subject"] = SUBJECTS[0]
        context.user_data["paper_subject_counts"] = {}
        await update.message.reply_text(
            f"📚 प्रश्नपत्रिकेची विषयवार निवड सुरू.\n{SUBJECTS[0]} मधून किती प्रश्न घ्यायचे? आकडा लिहा.\n"
            "प्रश्न लायब्ररीतून आपोआप निवडले जातील. 0 लिहिल्यास त्या विषयातून प्रश्न येणार नाहीत."
        )
        return

    if mode == "paper_library_count":
        try:
            value = int(text_value)
            if value < 0:
                raise ValueError
        except ValueError:
            await update.message.reply_text("0 किंवा त्यापेक्षा मोठी पूर्ण संख्या द्या.")
            return
        subject = context.user_data["current_subject"]
        context.user_data.setdefault("paper_subject_counts", {})[subject] = value
        idx = SUBJECTS.index(subject) + 1
        if idx < len(SUBJECTS):
            nxt = SUBJECTS[idx]
            context.user_data["current_subject"] = nxt
            await update.message.reply_text(f"{nxt} मधून किती प्रश्न घ्यायचे? आकडा लिहा:")
            return

        counts = context.user_data.get("paper_subject_counts", {})
        total = sum(counts.values())
        if total < 1:
            await update.message.reply_text("किमान एका विषयातून 1 प्रश्न निवडा.")
            return
        context.user_data["paper_data"]["question_count"] = total
        context.user_data["mode"] = "paper_library_minutes"
        await update.message.reply_text(f"एकूण {total} प्रश्न निवडले. या प्रश्नपत्रिकेचा कालावधी किती मिनिटे? (उदा. 10)")
        return

    if mode in ("paper_add_subject_count", "paper_replace_subject_count"):
        try:
            value = int(text_value)
            if value < 0: raise ValueError
        except ValueError:
            await update.message.reply_text("0 किंवा त्यापेक्षा मोठी पूर्ण संख्या द्या.")
            return
        subject = context.user_data["current_subject"]
        context.user_data.setdefault("paper_subject_counts", {})[subject] = value
        idx = SUBJECTS.index(subject) + 1
        if idx < len(SUBJECTS):
            nxt = SUBJECTS[idx]
            context.user_data["current_subject"] = nxt
            await update.message.reply_text(f"{nxt} मधून किती प्रश्न जोडायचे? आकडा लिहा:")
            return
        counts = context.user_data["paper_subject_counts"]
        total_add = sum(counts.values())
        if total_add < 1:
            await update.message.reply_text("किमान एका विषयातून 1 प्रश्न निवडा.")
            return
        paper_id = context.user_data["paper_id"]
        action = context.user_data["paper_question_action"]
        con=db(); selected=[]; shortages=[]
        for subject, amount in counts.items():
            if amount:
                if action == "replace":
                    rows=con.execute("SELECT id FROM questions WHERE subject=? AND (used=0 OR id IN (SELECT question_id FROM paper_questions WHERE paper_id=?)) ORDER BY RANDOM() LIMIT ?",(subject,paper_id,amount)).fetchall()
                else:
                    rows=con.execute("SELECT id FROM questions WHERE subject=? AND used=0 ORDER BY RANDOM() LIMIT ?",(subject,amount)).fetchall()
                if len(rows)<amount: shortages.append(f"{subject}: मागितले {amount}, उपलब्ध {len(rows)}")
                selected.extend(row[0] for row in rows)
        if shortages:
            con.close(); await update.message.reply_text("❌ पुरेसे प्रश्न उपलब्ध नाहीत:\n"+"\n".join(shortages)); return
        if action == "replace":
            con.execute("DELETE FROM paper_questions WHERE paper_id=?",(paper_id,))
        start_pos=con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM paper_questions WHERE paper_id=?",(paper_id,)).fetchone()[0]
        for offset,qid in enumerate(selected):
            con.execute("INSERT INTO paper_questions(paper_id,question_id,position) VALUES(?,?,?)",(paper_id,qid,start_pos+offset))
            con.execute("UPDATE questions SET used=1 WHERE id=?",(qid,))
        new_count=con.execute("SELECT COUNT(*) FROM paper_questions WHERE paper_id=?",(paper_id,)).fetchone()[0]
        con.execute("UPDATE papers SET question_count=? WHERE paper_id=?",(new_count,paper_id))
        con.commit(); con.close()
        context.user_data.clear()
        await update.message.reply_text(f"✅ प्रश्नपत्रिकेतील विषयवार प्रश्न {'बदलले' if action == 'replace' else 'जोडले'}.\nआता एकूण प्रश्न: {new_count}")
        return

    if mode == "paper_library_minutes":
        try:
            mins = int(text_value)
            if mins < 1: raise ValueError
        except ValueError:
            await update.message.reply_text("1 किंवा त्यापेक्षा जास्त मिनिटे द्या.")
            return
        context.user_data["paper_data"]["total_minutes"] = mins
        context.user_data["mode"] = "paper_library_join"
        await update.message.reply_text("स्टार्ट टाइमपासून Join Window किती सेकंद? (उदा. 10, 30, 60)")
        return

    if mode == "paper_library_join":
        try:
            join_secs = int(text_value)
            if join_secs < 0: raise ValueError
        except ValueError:
            await update.message.reply_text("0 किंवा त्यापेक्षा मोठे सेकंद द्या.")
            return
        context.user_data["paper_data"]["join_window_seconds"] = join_secs
        context.user_data["mode"] = "paper_library_date"
        await update.message.reply_text("परीक्षेची तारीख द्या (DD-MM-YYYY). उदा. 31-12-2026")
        return

    if mode == "paper_library_date":
        try:
            exam_date = parse_exam_date(text_value)
        except ValueError:
            await update.message.reply_text("❌ तारीख DD-MM-YYYY स्वरूपात द्या. उदा. 31-12-2026")
            return
        context.user_data["paper_data"]["exam_date"] = exam_date
        context.user_data["mode"] = "paper_library_start"
        await update.message.reply_text("त्या दिवशीचा Start Time द्या (उदा. 11:00 AM किंवा 23:00).")
        return
        return

    if mode == "paper_library_start":
        try:
            start_time = parse_start_time(text_value)
        except ValueError:
            await update.message.reply_text("वेळ 11:00 AM किंवा 23:00 स्वरूपात द्या. उदा. 11:00 AM")
            return
        context.user_data["paper_data"]["start_time"] = start_time
        data = context.user_data["paper_data"]
        join_secs = data["join_window_seconds"]
        counts = context.user_data.get("paper_subject_counts", {})
        total = data["question_count"]
        con = db()
        selected = []
        shortages = []
        for subj, amount in counts.items():
            if amount:
                rows = con.execute("SELECT id FROM questions WHERE subject=? AND used=0 ORDER BY RANDOM() LIMIT ?", (subj, amount)).fetchall()
                if len(rows) < amount: shortages.append(f"{subj}: मागितले {amount}, उपलब्ध {len(rows)}")
                selected.extend((subj, row[0]) for row in rows)
        if shortages:
            con.close()
            await update.message.reply_text("❌ लायब्ररीत पुरेसे उपलब्ध प्रश्न नाहीत:\n" + "\n".join(shortages) + "\nप्रश्न वाढवा किंवा संख्या कमी करा.")
            return
        cur = con.execute("INSERT INTO papers(name,exam_date,question_count,total_minutes,join_window_seconds,start_time) VALUES(?,?,?,?,?,?)", (data["name"], data["exam_date"], total, data["total_minutes"], join_secs, start_time))
        paper_id = cur.lastrowid
        random.shuffle(selected)
        for pos, (_, qid) in enumerate(selected):
            con.execute("INSERT INTO paper_questions(paper_id,question_id,position) VALUES(?,?,?)", (paper_id, qid, pos))
            con.execute("UPDATE questions SET used=1 WHERE id=?", (qid,))
        con.commit(); con.close()
        summary = "\n".join(f"{subj}: {amount}" for subj, amount in counts.items() if amount)
        context.user_data.clear()
        await update.message.reply_text(
            f"✅ प्रश्नपत्रिका लायब्ररीतून तयार झाली!\nID: {paper_id}\nनाव: {data['name']}\n"
            f"एकूण प्रश्न: {total}\nपरीक्षेचा कालावधी: {data['total_minutes']} मिनिटे\nStart Time: {start_time}\nJoin Window: {join_secs} सेकंद\n\n"
            f"विषयनिहाय निवड:\n{summary}\n\nप्रश्न आपोआप या पेपरमध्ये जोडले आहेत."
        )
        return

    setting_modes = {
        "set_count": ("question_count", "परीक्षेतील प्रश्नसंख्या"),
        "set_total": ("total_minutes", "एकूण वेळ (मिनिटे)"),
        "set_join_window": ("join_window_seconds", "Join Window (सेकंद)")
    }
    if mode in setting_modes:
        try:
            value = int(text_value)
            minimum = 1
            if value < minimum:
                raise ValueError
        except ValueError:
            if mode == "set_total":
                await update.message.reply_text("एकूण वेळ किमान 3 मिनिटे असणे आवश्यक आहे.")
            else:
                await update.message.reply_text("कृपया 1 किंवा त्यापेक्षा मोठी पूर्ण संख्या द्या.")
            return
        key, label = setting_modes[mode]
        set_setting(key, value)
        context.user_data.clear()
        await update.message.reply_text(f"✅ {label} सेव्ह: {value}")
        return

    if mode in ("delete_id", "edit_id"):
        try:
            qid = int(text_value)
        except ValueError:
            await update.message.reply_text("योग्य प्रश्न ID पाठवा.")
            return
        con = db()
        row = con.execute(
            "SELECT id FROM questions WHERE id=?", (qid,)
        ).fetchone()
        if not row:
            con.close()
            await update.message.reply_text("हा प्रश्न ID सापडला नाही.")
            return
        if mode == "delete_id":
            con.execute("DELETE FROM questions WHERE id=?", (qid,))
            con.commit()
            con.close()
            context.user_data.clear()
            await update.message.reply_text("✅ प्रश्न डिलीट झाला.")
            return
        con.close()
        context.user_data.clear()
        context.user_data.update({
            "mode": "edit", "edit_id": qid, "stage": 0, "data": {}
        })
        await update.message.reply_text("नवीन प्रश्न लिहा:")
        return

    if mode not in ("add", "edit"):
        return

    fields = ["question", "a", "b", "c", "d"]
    stage = context.user_data["stage"]
    context.user_data["data"][fields[stage]] = text_value
    context.user_data["stage"] += 1

    prompts = [
        "पर्याय 1 लिहा:", "पर्याय 2 लिहा:",
        "पर्याय 3 लिहा:", "पर्याय 4 लिहा:"
    ]
    if stage < 4:
        await update.message.reply_text(prompts[stage])
    else:
        keyboard = [
            [InlineKeyboardButton("1", callback_data="correct:0"),
             InlineKeyboardButton("2", callback_data="correct:1")],
            [InlineKeyboardButton("3", callback_data="correct:2"),
             InlineKeyboardButton("4", callback_data="correct:3")]
        ]
        await update.message.reply_text(
            "योग्य उत्तर निवडा:",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )


async def begin_question(q, context, mode):
    context.user_data.clear()
    context.user_data.update({"mode": mode, "stage": 0, "data": {}})
    await q.answer()
    await q.message.reply_text("प्रश्न लिहा:")


async def save_question(q, context):
    if not is_admin(q.from_user.id):
        await q.answer("परवानगी नाही.", show_alert=True)
        return
    mode = context.user_data.get("mode")
    data = context.user_data.get("data", {})
    if mode not in ("add", "edit") or len(data) != 5:
        await q.answer("प्रश्नाची माहिती अपूर्ण आहे.", show_alert=True)
        return

    correct = int(q.data.split(":")[1])
    context.user_data["data"]["correct"] = correct
    context.user_data["mode"] = "explanation"
    await q.answer()
    await q.message.reply_text(
        "📝 या प्रश्नाचे स्पष्टीकरण लिहा.\n"
        "स्पष्टीकरण नको असल्यास '⏭️ स्पष्टीकरण स्किप करा' बटण दाबा.",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("⏭️ स्पष्टीकरण स्किप करा", callback_data="skip_explanation")
        ]])
    )


async def finalize_question(q, context, explanation=""):
    data = context.user_data.get("data", {})
    if context.user_data.get("mode") != "explanation" or not all(
        k in data for k in ("question", "a", "b", "c", "d", "correct")
    ):
        await q.answer("प्रश्नाची माहिती अपूर्ण आहे.", show_alert=True)
        return
    con = db()
    if context.user_data.get("edit_id"):
        con.execute("""
            UPDATE questions SET question=?,a=?,b=?,c=?,d=?,correct=?,explanation=?
            WHERE id=?
        """, (data["question"], data["a"], data["b"], data["c"], data["d"],
              data["correct"], explanation, context.user_data["edit_id"]))
        msg = "✅ प्रश्न आणि स्पष्टीकरण अपडेट झाले."
    else:
        con.execute("""
            INSERT INTO questions(question,a,b,c,d,correct,explanation,subject)
            VALUES(?,?,?,?,?,?,?,?)
        """, (data["question"], data["a"], data["b"], data["c"], data["d"],
              data["correct"], explanation, context.user_data.get("subject", "सामान्य")))
        msg = "✅ प्रश्न सेव्ह झाला."
    if context.user_data.get("paper_id") and not context.user_data.get("edit_id"):
        qid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        pos = con.execute("SELECT COALESCE(MAX(position),-1)+1 FROM paper_questions WHERE paper_id=?", (context.user_data["paper_id"],)).fetchone()[0]
        con.execute("INSERT OR IGNORE INTO paper_questions(paper_id,question_id,position) VALUES(?,?,?)", (context.user_data["paper_id"], qid, pos))
    con.commit()
    con.close()
    is_edit = bool(context.user_data.get("edit_id"))
    paper_id = context.user_data.get("paper_id")
    subject = context.user_data.get("subject")
    context.user_data.clear()
    await q.answer("सेव्ह झाले.")
    if is_edit:
        await q.message.reply_text(msg)
    else:
        next_data = {"mode": "add", "stage": 0, "data": {}}
        if subject:
            next_data["subject"] = subject
        if paper_id:
            next_data["paper_id"] = paper_id
        context.user_data.update(next_data)
        await q.message.reply_text(msg + "\nआता पुढील प्रश्न लिहा:")


# ---------- EXAM START / STOP ----------
async def start_exam(q, context):
    global active_exam, participants, student_tasks, monitor_task
    if active_exam:
        await q.answer("परीक्षा आधीच सुरू आहे.", show_alert=True)
        return
    paper_id = context.user_data.pop("selected_paper_id", None)
    if not paper_id:
        await q.answer("प्रश्नपत्रिका निवडा.", show_alert=True)
        return
    con = db()
    paper = con.execute("SELECT name,question_count,total_minutes,join_window_seconds,start_time,exam_date FROM papers WHERE paper_id=?", (paper_id,)).fetchone()
    if not paper:
        con.close(); await q.answer("प्रश्नपत्रिका सापडली नाही.", show_alert=True); return
    name, count, minutes, join_secs, start_time, exam_date = paper
    # Keep subjects in contiguous blocks, but shuffle question order inside each subject.
    subject_rows = con.execute(
        "SELECT q.subject,q.id,q.question,q.a,q.b,q.c,q.d,q.correct "
        "FROM paper_questions pq JOIN questions q ON q.id=pq.question_id "
        "WHERE pq.paper_id=? ORDER BY pq.position", (paper_id,)
    ).fetchall()
    con.close()
    subject_groups = {}
    for row in subject_rows:
        subject_groups.setdefault(row[0] or "इतर", []).append(tuple(row[1:]))
    questions = []
    for subject_questions in subject_groups.values():
        random.shuffle(subject_questions)
        questions.extend(subject_questions)
    if len(questions) != count:
        await q.answer(f"या पेपरमध्ये {count} प्रश्न आवश्यक; सध्या {len(questions)} जोडले आहेत.", show_alert=True); return
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now = datetime.datetime.now(ist)
    hh, mm = map(int, start_time.split(":"))
    # Use the selected local time for today. Do not silently roll a missed
    # start time into tomorrow: once its join window has passed, entry must
    # be rejected as expired rather than reported as "not started".
    try:
        scheduled_date = datetime.datetime.strptime(exam_date, "%d-%m-%Y").date()
    except (ValueError, TypeError):
        await q.answer("प्रश्नपत्रिकेची तारीख DD-MM-YYYY मध्ये सेट करा.", show_alert=True)
        return
    scheduled = datetime.datetime.combine(
        scheduled_date,
        datetime.time(hour=hh, minute=mm),
        tzinfo=ist
    )
    delay = (scheduled - now).total_seconds()
    exam_id = uuid.uuid4().hex
    con = db()
    con.execute("INSERT INTO exams(exam_id,question_count,total_minutes,status,paper_id,scheduled_start_at) VALUES(?,?,?,?,?,?)", (exam_id,count,minutes,"scheduled",paper_id,scheduled.isoformat()))
    for pos,row in enumerate(questions):
        con.execute("INSERT INTO exam_questions(exam_id,position,question_id) VALUES(?,?,?)",(exam_id,pos,row[0]))
    con.commit(); con.close()
    now_mono = time.monotonic()
    active_exam = {"id":exam_id,"name":name,"questions":questions,"count":count,"minutes":minutes,"started":now_mono+delay,"join_deadline":now_mono+delay+join_secs,"deadline":now_mono+delay+minutes*60,"active":True,"scheduled":True,"start_delay":delay,"paper_id":paper_id}
    participants = {}; student_tasks = {}
    me = await context.bot.get_me()
    link = f"https://t.me/{me.username}?start=exam_{exam_id}"
    await q.answer()
    # Admin gets scheduling confirmation only. A separate share action below
    # sends a forwardable student message containing only the Start Test button.
    await q.message.reply_text(
        f"✅ प्रश्नपत्रिका शेड्यूल झाली: {name}\nStart Time: {start_time}\nकालावधी: {minutes} मिनिटे\nJoin Window: {join_secs} सेकंद\n\nविद्यार्थ्यांना पाठवण्यासाठी 'टेस्ट शेअर करा' बटण वापरा.")
    monitor_task = asyncio.create_task(exam_monitor(context.application, exam_id))


async def exam_monitor(application, exam_id):
    while active_exam and active_exam["id"] == exam_id and active_exam["active"]:
        remaining = active_exam["started"] - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, 1))
    if not active_exam or active_exam.get("id") != exam_id or not active_exam.get("active"):
        return
    active_exam["scheduled"] = False
    con = db(); con.execute("UPDATE exams SET status='active' WHERE exam_id=?", (exam_id,)); con.commit(); con.close()
    while active_exam and active_exam["id"] == exam_id and active_exam["active"]:
        remaining = active_exam["deadline"] - time.monotonic()
        if remaining <= 0: break
        await asyncio.sleep(min(remaining, 1))
    if active_exam and active_exam.get("id") == exam_id:
        await finish_exam(application, exam_id)


async def finish_exam(application, exam_id):
    global active_exam
    if not active_exam or active_exam["id"] != exam_id:
        return
    active_exam["active"] = False

    for p in participants.values():
        if p["event"] and not p["event"].is_set():
            p["event"].set()

    tasks = list(student_tasks.values())
    if tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=25
            )
        except asyncio.TimeoutError:
            for task in tasks:
                task.cancel()

    con = db()
    con.execute("UPDATE exams SET status='finished' WHERE exam_id=?", (exam_id,))
    con.commit()
    con.close()

    con=db()
    final_rows=con.execute("SELECT user_id,score,attempted,elapsed_seconds FROM results WHERE exam_id=?",(exam_id,)).fetchall()
    total=con.execute("SELECT question_count FROM exams WHERE exam_id=?",(exam_id,)).fetchone()[0]
    con.close()
    for uid,score,attempted,elapsed in final_rows:
        await send_delayed_result(application,uid,exam_id,total,score or 0,attempted or 0,elapsed or 0)
    con=db(); con.execute("UPDATE exams SET review_sent=1 WHERE exam_id=?",(exam_id,)); con.commit(); con.close()

    if CHANNEL_ID:
        try:
            await application.bot.send_message(
                CHANNEL_ID, "🏁 MPSC Chaha Pani परीक्षा पूर्ण झाली!"
            )
        except Exception:
            log.exception("Exam finish announcement failed")

    active_exam = None


async def admin_submit_exam(q, application):
    if not active_exam or not active_exam["active"]:
        await q.answer("सध्या कोणतीही टेस्ट सुरू नाही.", show_alert=True)
        return

    exam_id = active_exam["id"]
    # Admin can submit the test for all participants, including incomplete attempts.
    for p in participants.values():
        p["submitted"] = True
        if p["event"] and not p["event"].is_set():
            p["event"].set()

    await q.answer("सर्व विद्यार्थ्यांची टेस्ट सबमिट केली.")
    await q.message.reply_text(
        "📨 Admin ने सर्व सहभागी विद्यार्थ्यांची टेस्ट सबमिट केली आहे."
    )
    await finish_exam(application, exam_id)


async def stop_exam(q, application):
    if not active_exam:
        await q.answer("सध्या परीक्षा सुरू नाही.")
        return
    exam_id = active_exam["id"]
    await q.answer()
    await finish_exam(application, exam_id)
    await q.message.reply_text("⛔ Admin ने परीक्षा बंद केली.")


# ---------- STUDENT ----------
async def join_exam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if update.effective_chat.type != "private":
        await update.message.reply_text("बॉटला वैयक्तिक मेसेज करा.")
        return
    if not active_exam or not active_exam["active"]:
        await update.message.reply_text("सध्या परीक्षा सुरू नाही.")
        return
    if time.monotonic() < active_exam.get("started", 0):
        await update.message.reply_text("प्रश्नपत्रिकेचा Start Time अजून झालेला नाही. Start Time नंतर Join Window मध्येच प्रवेश मिळेल.")
        return
    if time.monotonic() >= active_exam.get("join_deadline", active_exam["deadline"]):
        await update.message.reply_text("विद्यार्थी नोंदणीची वेळ संपली. आता सहभागी होता येणार नाही.")
        return
    if time.monotonic() >= active_exam["deadline"]:
        await update.message.reply_text("परीक्षेची वेळ संपली.")
        return
    if user.id in participants:
        await update.message.reply_text("तुम्ही या परीक्षेत आधीच सहभागी झाला आहात.")
        return

    exam_id = active_exam["id"]
    con = db()
    existing = con.execute(
        "SELECT 1 FROM results WHERE exam_id=? AND user_id=?",
        (exam_id, user.id)
    ).fetchone()
    if existing:
        con.close()
        await update.message.reply_text("तुमची नोंद आधीच झाली आहे.")
        return

    con.execute("""
        INSERT INTO results(exam_id,user_id,name,username,score,attempted,completed,elapsed_seconds)
        VALUES(?,?,?,?,?,?,?,NULL)
    """, (exam_id, user.id, user.full_name, user.username, 0, 0, 0))
    con.commit()
    con.close()

    # Question order is already shuffled within subject blocks at exam start.
    # Do not shuffle the full list here, otherwise topics would be mixed.
    personal = list(active_exam["questions"])
    participants[user.id] = {
        "name": user.full_name,
        "questions": personal,
        "index": 0,
        "score": 0,
        "attempted": 0,
        "event": asyncio.Event(),
        "answer": None,
        "options": None,
        "message_id": None,
        "started": time.monotonic(),
        "submitted": False
    }
    participants[user.id]["timer_task"] = asyncio.create_task(student_timer(context.application, user.id, participants[user.id], exam_id))
    student_tasks[user.id] = asyncio.create_task(
        run_student(context.application, user.id, exam_id)
    )
    await update.message.reply_text("💐 ALL THE BEST! 💐\n\nतुमची परीक्षा सुरू होत आहे. शांतपणे प्रश्न सोडवा आणि प्रत्येक प्रश्न काळजीपूर्वक वाचा.\n\n💐 MPSC Chaha Pani कडून हार्दिक शुभेच्छा!")


async def send_current_question(application, uid, p):
    qid, question, a, b, c, d, correct = p["questions"][p["index"]]
    options = [(a, 0), (b, 1), (c, 2), (d, 3)]
    random.shuffle(options)
    p["options"] = options
    keyboard = [[
        InlineKeyboardButton(
            f"{value}",
            callback_data=f"ans:{uid}:{p['index']}:{i}"
        )
    ] for i, (value, _) in enumerate(options)]
    keyboard.append([InlineKeyboardButton("⏭️ स्किप", callback_data=f"skip:{uid}:{p['index']}")])
    p["keyboard"] = keyboard

    base_text = (f"📚 MPSC Chaha Pani\n\n"
        f"प्रश्न {p['index']+1}/{len(p['questions'])}\n\n{question}\n\n"
        "उत्तर निवडल्यानंतर पुढील प्रश्न दिसेल.")
    p["question_base_text"] = base_text
    msg = await application.bot.send_message(
        uid, base_text + "\n\n⏳ उरलेला वेळ: मोजत आहे...",
        reply_markup=InlineKeyboardMarkup(keyboard), protect_content=True
    )
    p["message_id"] = msg.message_id


async def student_timer(application, uid, p, exam_id):
    """Show a live countdown of the full exam duration in the student's private chat."""
    try:
        while active_exam and active_exam.get("id") == exam_id and active_exam.get("active") and not p.get("submitted"):
            remaining = max(0, int(active_exam["deadline"] - time.monotonic() + 0.999))
            mins, secs = divmod(remaining, 60)
            try:
                if p.get("message_id") and p.get("question_base_text"):
                    await application.bot.edit_message_text(
                        chat_id=uid, message_id=p["message_id"],
                        text=p["question_base_text"] + f"\n\n⏳ उरलेला वेळ: {mins:02d}:{secs:02d}",
                        reply_markup=None if p.get("submitted") else InlineKeyboardMarkup(p.get("keyboard", [])),
                        protect_content=True)
            except Exception:
                pass
            if remaining <= 0:
                break
            await asyncio.sleep(1)
    except Exception:
        log.exception("Student timer failed: %s", uid)


async def run_student(application, uid, exam_id):
    p = participants[uid]
    count = len(p["questions"])
    try:
        while p["index"] < count:
            if not active_exam or active_exam.get("id") != exam_id or not active_exam.get("active") or p.get("submitted"):
                break
            if time.monotonic() >= active_exam["deadline"]: break
            p["event"].clear(); p["answer"] = None; p["question_started"] = time.monotonic()
            await send_current_question(application, uid, p)
            remaining = active_exam["deadline"] - time.monotonic()
            try: await asyncio.wait_for(p["event"].wait(), timeout=max(0, remaining))
            except asyncio.TimeoutError: break
            if p.get("submitted"): break
            qid, _, _, _, _, _, correct = p["questions"][p["index"]]
            selected_original = -1
            is_correct = 0
            if p.get("answer") is not None:
                selected_original = p["options"][p["answer"]][1]
                is_correct = int(selected_original == correct)
                p["attempted"] += 1
                p["score"] += 1.0 if is_correct else -0.25
            con=db()
            seconds=max(0.0,time.monotonic()-p.get("question_started",p["started"]))
            con.execute("INSERT OR REPLACE INTO exam_answers(exam_id,user_id,question_id,selected_original,is_correct,time_taken_seconds) VALUES(?,?,?,?,?,?)",(exam_id,uid,qid,selected_original,is_correct,seconds))
            con.execute("UPDATE results SET score=?,attempted=? WHERE exam_id=? AND user_id=?",(p["score"],p["attempted"],exam_id,uid))
            con.commit(); con.close()
            try: await application.bot.edit_message_reply_markup(chat_id=uid,message_id=p["message_id"],reply_markup=None)
            except Exception: pass
            p["index"] += 1
        if p["index"] >= count and active_exam and active_exam.get("id")==exam_id and active_exam.get("active") and not p.get("submitted"):
            msg=await application.bot.send_message(uid,"✅ सर्व प्रश्न पूर्ण झाले. टेस्ट जमा करण्यासाठी सबमिट बटण दाबा.",reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📨 टेस्ट सबमिट करा",callback_data=f"submit:{uid}")]]),protect_content=True)
            p["submit_message_id"]=msg.message_id
            remaining=max(0,active_exam["deadline"]-time.monotonic()); p["event"].clear()
            try: await asyncio.wait_for(p["event"].wait(),timeout=remaining)
            except asyncio.TimeoutError: pass
        # वेळ संपल्यास उरलेले प्रश्न आपोआप skip म्हणून नोंदवले जातात.
        while p["index"] < count:
            qid=p["questions"][p["index"]][0]
            con=db(); con.execute("INSERT OR IGNORE INTO exam_answers(exam_id,user_id,question_id,selected_original,is_correct,time_taken_seconds) VALUES(?,?,?,?,?,0)",(exam_id,uid,qid,-1,0)); con.commit(); con.close()
            p["index"] += 1
        elapsed=max(0.0,time.monotonic()-p["started"])
        con=db(); con.execute("UPDATE results SET completed=1,score=?,attempted=?,elapsed_seconds=? WHERE exam_id=? AND user_id=?",(p["score"],p["attempted"],elapsed,exam_id,uid)); con.commit(); con.close()
    except Exception: log.exception("Student quiz failed: %s",uid)
    finally: student_tasks.pop(uid,None)


async def send_delayed_result(application, uid, exam_id, count, score, attempted, elapsed):
    """Deliver final result and answer review after the exam has ended."""
    try:
        con=db()
        rows=con.execute("""
            SELECT r.user_id,r.score,r.elapsed_seconds,
                   (SELECT COUNT(*) FROM exam_answers ea WHERE ea.exam_id=r.exam_id AND ea.user_id=r.user_id AND ea.is_correct=1)
            FROM results r WHERE r.exam_id=?
            ORDER BY 4 DESC, CASE WHEN r.elapsed_seconds IS NULL THEN 999999999 ELSE r.elapsed_seconds END ASC, r.score DESC
        """,(exam_id,)).fetchall()
        my_right=con.execute("SELECT COUNT(*) FROM exam_answers WHERE exam_id=? AND user_id=? AND is_correct=1",(exam_id,uid)).fetchone()[0]
        rank=1
        for row in rows:
            if row[0] == uid: break
            rank += 1
        review_rows=con.execute("""
            SELECT q.question,q.a,q.b,q.c,q.d,q.correct,COALESCE(q.explanation,''),
                   ea.selected_original,ea.is_correct
            FROM exam_questions eq JOIN questions q ON q.id=eq.question_id
            LEFT JOIN exam_answers ea ON ea.exam_id=eq.exam_id AND ea.question_id=q.id AND ea.user_id=?
            WHERE eq.exam_id=? ORDER BY eq.position
        """,(uid,exam_id)).fetchall()
        con.close()
        right=sum(1 for r in review_rows if r[7] is not None and r[7] >= 0 and r[8])
        wrong=sum(1 for r in review_rows if r[7] is not None and r[7] >= 0 and not r[8])
        skipped=count-right-wrong
        await application.bot.send_message(uid,
            "🏁 परीक्षा पूर्ण — तुमचा निकाल\n\n"
            f"एकूण प्रश्न: {count}\nसोडवलेले प्रश्न: {right+wrong}\n"
            f"बरोबर: {right} | चुकीचे: {wrong} | स्किप: {skipped}\n"
            f"एकूण गुण: {float(score):.2f}/{count}\nरँक: {rank}/{len(rows)}\n"
            f"लागलेला वेळ: {int(elapsed//60)} मिनिटे {int(elapsed%60)} सेकंद",
            protect_content=True)
        for number,row in enumerate(review_rows,1):
            question,a,b,c,d,correct,explanation,selected,is_correct=row
            options=[a,b,c,d]
            if selected is None or selected < 0:
                chosen="⏭️ स्किप"
            else:
                chosen=f"तुमचे उत्तर: {options[selected]} — {'बरोबर' if is_correct else 'चुकीचे'}"
            review=(f"📖 प्रश्न {number}: {question}\n\n"
                    f"1) {a}\n2) {b}\n3) {c}\n4) {d}\n\n"
                    f"{chosen}\nयोग्य उत्तर: {options[correct]}")
            if explanation.strip(): review += f"\n\nस्पष्टीकरण: {explanation}"
            await application.bot.send_message(uid,review,protect_content=True)
    except Exception:
        log.exception("Result delivery failed for user %s",uid)


async def answer_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, uid, index, option = q.data.split(":")
        uid, index, option = int(uid), int(index), int(option)
    except Exception:
        await q.answer("अवैध उत्तर.")
        return

    if q.from_user.id != uid:
        await q.answer("हा प्रश्न तुमच्यासाठी नाही.", show_alert=True)
        return

    p = participants.get(uid)
    if not p or p["index"] != index or not p["event"]:
        await q.answer("या प्रश्नाची वेळ संपली.", show_alert=True)
        return

    if not active_exam or not active_exam["active"]:
        await q.answer("परीक्षा संपली.", show_alert=True)
        return

    if time.monotonic() >= active_exam["deadline"]:
        await q.answer("एकूण वेळ संपली.", show_alert=True)
        return

    if p["event"].is_set():
        await q.answer("उत्तर आधीच नोंदवले.")
        return

    if option not in range(4):
        await q.answer("अवैध पर्याय.")
        return

    p["answer"] = option
    p["event"].set()
    await q.answer("उत्तर नोंदवले!")


async def skip_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    try: _,uid,index=q.data.split(":"); uid=int(uid); index=int(index)
    except Exception: await q.answer("अवैध विनंती."); return
    if q.from_user.id != uid: await q.answer("हे बटण तुमच्यासाठी नाही.",show_alert=True); return
    p=participants.get(uid)
    if not p or p.get("index") != index or not active_exam or not active_exam.get("active"):
        await q.answer("हा प्रश्न उपलब्ध नाही.",show_alert=True); return
    p["answer"] = None; p["event"].set(); await q.answer("प्रश्न स्किप केला.")
    try: await q.edit_message_reply_markup(reply_markup=None)
    except Exception: pass


async def submit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = int(q.data.split(":")[1])

    if q.from_user.id != uid:
        await q.answer("हे बटण तुमच्यासाठी नाही.", show_alert=True)
        return

    p = participants.get(uid)
    if not p or not active_exam or not active_exam["active"]:
        await q.answer("परीक्षा संपली आहे.", show_alert=True)
        return

    if p["submitted"]:
        await q.answer("टेस्ट आधीच सबमिट झाली आहे.")
        return

    p["submitted"] = True
    p["event"].set()
    await q.answer("टेस्ट सबमिट झाली!")

    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass


# ---------- RESULTS ----------
async def show_results(q, paper_id=None):
    con = db()
    if paper_id is None:
        latest = con.execute(
            "SELECT exam_id,question_count FROM exams ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    else:
        latest = con.execute(
            "SELECT exam_id,question_count FROM exams WHERE paper_id=? ORDER BY started_at DESC LIMIT 1",
            (paper_id,)
        ).fetchone()

    if not latest:
        con.close()
        await q.answer()
        await q.message.reply_text("अजून परीक्षा झालेली नाही.")
        return

    exam_id, total = latest
    rows = con.execute("""
        SELECT r.user_id,r.name,r.username,r.score,r.attempted,r.elapsed_seconds,r.completed,
               (SELECT COUNT(*) FROM exam_answers ea WHERE ea.exam_id=r.exam_id AND ea.user_id=r.user_id AND ea.is_correct=1)
        FROM results r WHERE r.exam_id=?
        ORDER BY 7 DESC,
                 CASE WHEN r.elapsed_seconds IS NULL THEN 999999999 ELSE r.elapsed_seconds END ASC,
                 r.score DESC, r.name COLLATE NOCASE ASC
    """, (exam_id,)).fetchall()

    con.close()
    await q.answer()

    if not rows:
        await q.message.reply_text("या परीक्षेत कोणी सहभागी झाले नाही.")
        return

    output = f"🏆 MPSC Chaha Pani निकाल\nएकूण प्रश्न: {total}\n\n"

    for rank, (user_id, name, username, score, attempted, elapsed, completed, right_count) in enumerate(rows, 1):
        seconds = int(elapsed or 0)
        time_text = f"{seconds//60} मि. {seconds%60} से."
        display_name = f"@{username}" if username else name
        output += f"{rank}. {display_name} — {float(score):.2f} गुण — {time_text}\n"

    for i in range(0, len(output), 3500):
        await q.message.reply_text(output[i:i+3500])


async def show_dashboard(q):
    con = db()
    latest = con.execute(
        "SELECT exam_id,question_count,total_minutes,status,started_at "
        "FROM exams ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    await q.answer()
    if not latest:
        con.close()
        await q.message.reply_text("अजून कोणतीही परीक्षा घेतलेली नाही.")
        return

    exam_id, total_questions, total_minutes, status, started_at = latest
    total_joined, submitted, incomplete = con.execute("""
        SELECT COUNT(*),
               COALESCE(SUM(CASE WHEN completed=1 THEN 1 ELSE 0 END),0),
               COALESCE(SUM(CASE WHEN completed=0 THEN 1 ELSE 0 END),0)
        FROM results WHERE exam_id=?
    """, (exam_id,)).fetchone()

    summary = (
        "📊 MPSC Chaha Pani – टेस्ट डॅशबोर्ड\n\n"
        f"परीक्षेची स्थिती: {status}\n"
        f"एकूण प्रश्न: {total_questions}\n"
        f"एकूण वेळ: {total_minutes} मिनिटे\n"
        f"एकूण सहभागी विद्यार्थी: {total_joined}\n"
        f"टेस्ट सबमिट केले: {submitted}\n"
        f"अपूर्ण / वेळेत न सबमिट: {incomplete}\n"
        "रँकिंग: सर्वाधिक बरोबर उत्तरे प्रथम; गुण समान असल्यास कमी वेळेला प्राधान्य.\n"
        "ही रँकिंग फक्त Admin Dashboard मध्ये दिसेल.\n"
    )
    await q.message.reply_text(summary)

    students = con.execute("""
        SELECT r.user_id,r.name,r.username,r.score,r.attempted,r.elapsed_seconds,r.completed,
               (SELECT COUNT(*) FROM exam_answers ea WHERE ea.exam_id=r.exam_id AND ea.user_id=r.user_id AND ea.is_correct=1)
        FROM results r WHERE r.exam_id=?
        ORDER BY 7 DESC,
                 CASE WHEN r.elapsed_seconds IS NULL THEN 999999999 ELSE r.elapsed_seconds END,
                 r.score DESC, r.name COLLATE NOCASE
    """, (exam_id,)).fetchall()

    for rank, (user_id, name, username, score, attempted, elapsed, completed, right_count) in enumerate(students, 1):
        elapsed_text = "नोंद नाही" if elapsed is None else f"{int(elapsed)//60} मि. {int(elapsed)%60} से."
        display_name = f"@{username}" if username else name
        lines = [f"🏅 {rank}. {display_name} — {float(score):.2f} गुण — {elapsed_text}"]
        answers = con.execute("""
            SELECT eq.position, q.question, q.a, q.b, q.c, q.d, q.correct,
                   ea.selected_original, ea.is_correct, ea.time_taken_seconds
            FROM exam_questions eq
            JOIN questions q ON q.id=eq.question_id
            LEFT JOIN exam_answers ea
              ON ea.exam_id=eq.exam_id AND ea.question_id=q.id AND ea.user_id=?
            WHERE eq.exam_id=?
            ORDER BY eq.position
        """, (user_id, exam_id)).fetchall()

        for pos, question, a, b, c, d, correct, selected, is_correct, seconds in answers:
            opts = [a, b, c, d]
            if selected is None:
                answer_text = "उत्तर नाही"
            else:
                answer_text = f"पर्याय {selected+1} ({'बरोबर' if is_correct else 'चूक'})"
            correct_text = f"पर्याय {correct+1}"
            time_text = "—" if seconds is None else f"{seconds:.1f} से."
            lines.append(
                f"प्र. {pos+1}: {answer_text}; योग्य: {correct_text}; वेळ: {time_text}"
            )

        await q.message.reply_text("\n".join(lines))

    con.close()


async def paper_buttons(q, action):
    con = db()
    rows = con.execute("SELECT paper_id,name,exam_date,question_count,total_minutes,join_window_seconds FROM papers ORDER BY paper_id").fetchall()
    con.close()
    await q.answer()
    if not rows:
        await q.message.reply_text("अजून प्रश्नपत्रिका तयार नाही. आधी 'नवीन प्रश्नपत्रिका तयार करा' निवडा.")
        return
    buttons = []
    for pid, name, date, count, minutes, join_secs in rows:
        buttons.append([InlineKeyboardButton(f"{name} ({count} प्रश्न, {minutes} मि., Join {join_secs} से.)", callback_data=f"{action}:{pid}")])
    await q.message.reply_text("प्रश्नपत्रिका निवडा:", reply_markup=InlineKeyboardMarkup(buttons))


async def show_paper_list(q):
    con = db()
    rows = con.execute("SELECT p.paper_id,p.name,p.start_time,p.question_count,p.total_minutes,p.join_window_seconds,COUNT(pq.question_id) FROM papers p LEFT JOIN paper_questions pq ON pq.paper_id=p.paper_id GROUP BY p.paper_id ORDER BY p.exam_date,p.paper_id").fetchall()
    con.close(); await q.answer()
    if not rows:
        await q.message.reply_text("अजून प्रश्नपत्रिका नाहीत."); return
    for pid,name,start_time,count,minutes,join_secs,added in rows:
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ प्रश्नपत्रिकेचे नाव", callback_data=f"paperfield:name:{pid}")],
            [InlineKeyboardButton("📅 तारीख", callback_data=f"paperfield:date:{pid}"), InlineKeyboardButton("🕚 Start Time", callback_data=f"paperfield:start:{pid}")],
            [InlineKeyboardButton("⏱️ End Time / कालावधी", callback_data=f"paperfield:minutes:{pid}")],
            [InlineKeyboardButton("🚪 Join Window", callback_data=f"paperfield:join:{pid}")],
            [InlineKeyboardButton("📝 प्रश्न एडिट", callback_data=f"paperreplace:{pid}")],
            [InlineKeyboardButton("📤 टेस्ट शेअर करा", callback_data=f"papershare:{pid}")]
        ])
        await q.message.reply_text(
            f"📄 ID: {pid}\n{name}\nप्रश्नसंख्या: {count}\n"
            f"Start Time: {start_time}\nवेळ: {minutes} मिनिटे\nJoin Window: {join_secs} सेकंद\nजोडलेले प्रश्न: {added}\nअजून प्रश्न जोडा: {max(0,count-added)}",
            reply_markup=keyboard
        )


# ---------- CALLBACK ROUTER ----------
async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data

    if data.startswith("ans:"):
        await answer_callback(update, context)
        return

    if data.startswith("submit:"):
        await submit_callback(update, context)
        return
    if data.startswith("skip:"):
        await skip_callback(update, context)
        return

    if not is_admin(q.from_user.id):
        await q.answer("Admin परवानगी आवश्यक.", show_alert=True)
        return

    if data == "admin_home":
        await q.answer(); await q.message.reply_text("📚 ADMIN PANEL", reply_markup=admin_markup())
    elif data == "menu_questions":
        await q.answer(); await q.message.reply_text("📚 प्रश्न व्यवस्थापन", reply_markup=submenu([("➕ विषयानुसार प्रश्न जोडा","subject_add"),("📊 विषयवार उपलब्ध/वापरलेले प्रश्न","subject_stats"),("📋 प्रश्न यादी","list"),("✏️ प्रश्न एडिट","edit"),("🗑 प्रश्न डिलीट","delete")]))
    elif data == "menu_papers":
        await q.answer(); await q.message.reply_text("📄 प्रश्नपत्रिका", reply_markup=submenu([("नवीन प्रश्नपत्रिका","paper_create"),("लायब्ररीतून विषयवार प्रश्न जोडा","paper_add_questions"),("प्रश्नपत्रिकेतील प्रश्न बदला","paper_replace_questions"),("प्रश्नपत्रिका यादी","paper_list"),("प्रश्नपत्रिका परीक्षा सुरू","paper_start")]))
    elif data == "menu_exam":
        await q.answer(); await q.message.reply_text("🚀 परीक्षा नियंत्रण", reply_markup=submenu([("⛔ परीक्षा बंद","stop_exam"),("📨 सर्व टेस्ट सबमिट करा","admin_submit_exam")]))
    elif data == "menu_results":
        await q.answer(); await q.message.reply_text("🏆 निकाल व रँकिंग", reply_markup=submenu([("ताज्या परीक्षेचा निकाल","results"),("निकाल पुन्हा पाठवणे (बंद)","send_reviews"),("डॅशबोर्ड","dashboard"),("प्रश्नपत्रिकेनुसार निकाल","paper_results")]))
    elif data == "menu_settings":
        await q.answer(); await q.message.reply_text("⚙️ सर्व सेटिंग", reply_markup=submenu([("डीफॉल्ट एकूण वेळ","set_total"),("डीफॉल्ट Join Window","set_join_window"),("सेटिंग पाहा","settings")]))
    elif data == "subject_add":
        await q.answer(); await q.message.reply_text("प्रश्न कोणत्या विषयाचा?", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(x,callback_data="addsubject:"+str(i))] for i,x in enumerate(SUBJECTS)]))
    elif data.startswith("addsubject:"):
        subject=SUBJECTS[int(data.split(":")[1])]; context.user_data.clear(); context.user_data.update({"mode":"bulk_question","subject":subject}); await q.answer(); await q.message.reply_text(f"{subject} विषय निवडला. खालील फॉरमॅटमध्ये पूर्ण प्रश्न एकाच मेसेजमध्ये पाठवा:\n\nप्रश्न लिहा?\n\n\n1) पहिला पर्याय\n2) दुसरा पर्याय\n3) तिसरा पर्याय\n4) चौथा पर्याय ✅\n\nबरोबर पर्यायाच्या शेवटी ✅ लावा. पुढील प्रश्नही असाच पाठवा. थांबण्यासाठी /cancel.")
    elif data == "subject_stats":
        con=db(); rows=con.execute("SELECT subject,COUNT(*),SUM(CASE WHEN used=0 THEN 1 ELSE 0 END),SUM(CASE WHEN used=1 THEN 1 ELSE 0 END) FROM questions GROUP BY subject ORDER BY subject").fetchall(); con.close(); await q.answer(); await q.message.reply_text("📊 विषयवार प्रश्न\n"+"\n".join(f"{a}: एकूण {b}, उपलब्ध {c or 0}, वापरलेले {d or 0}" for a,b,c,d in rows) if rows else "अजून प्रश्न नाहीत.")
    elif data == "send_reviews":
        await q.answer("निकाल आणि Answer Review परीक्षा संपल्यावर आपोआप पाठवले जातात.", show_alert=True)
    if data == "paper_create":
        context.user_data.clear(); context.user_data.update({"mode":"paper_name", "paper_data":{}})
        await q.answer(); await q.message.reply_text("प्रश्नपत्रिकेचे नाव लिहा:")

    elif data == "paper_add_questions":
        await paper_buttons(q, "paperadd")

    elif data.startswith("paperadd:") or data.startswith("paperreplace:"):
        paper_id=int(data.split(":")[1])
        action="replace" if data.startswith("paperreplace:") else "add"
        con=db(); row=con.execute("SELECT name FROM papers WHERE paper_id=?",(paper_id,)).fetchone(); con.close()
        if not row: await q.answer("पेपर सापडला नाही.",show_alert=True); return
        context.user_data.clear(); context.user_data.update({"paper_id":paper_id,"paper_question_action":action,"mode":"paper_add_subject_count" if action=="add" else "paper_replace_subject_count","current_subject":SUBJECTS[0],"paper_subject_counts":{}})
        await q.answer(); await q.message.reply_text(f"'{row[0]}' — {SUBJECTS[0]} मधून किती प्रश्न {'जोडायचे' if action=='add' else 'ठेवायचे'}? आकडा लिहा. पुढे प्रत्येक विषयासाठी संख्या विचारा.")

    elif data == "paper_replace_questions":
        await paper_buttons(q,"paperreplace")

    elif data == "paper_list":
        await show_paper_list(q)

    elif data.startswith("paperfield:"):
        _, field, paper_id = data.split(":")
        modes = {"name": ("paper_edit_name", "नवीन प्रश्नपत्रिकेचे नाव लिहा:"),
                 "date": ("paper_edit_date", "नवीन तारीख DD-MM-YYYY स्वरूपात द्या (उदा. 31-12-2026):"),
                 "start": ("paper_edit_start", "नवीन Start Time द्या (उदा. 11:00 AM):"),
                 "minutes": ("paper_edit_minutes", "नवीन परीक्षा कालावधी (मिनिटे) द्या:"),
                 "join": ("paper_edit_join", "नवीन Join Window (सेकंद) द्या:")}
        mode, prompt = modes[field]
        context.user_data.clear(); context.user_data.update({"paper_id": int(paper_id), "mode": mode})
        await q.answer(); await q.message.reply_text(prompt)

    elif data.startswith("paperedit:"):
        paper_id = int(data.split(":")[1])
        context.user_data.clear()
        context.user_data.update({"paper_id": paper_id, "mode": "paper_edit_name"})
        await q.answer()
        await q.message.reply_text("नवीन पेपर नाव लिहा:")

    elif data == "paper_start":
        await paper_buttons(q, "paperstart")

    elif data.startswith("papershare:"):
        paper_id = int(data.split(":")[1])
        # Admin may share at any time. If this paper has not yet been scheduled,
        # create its scheduled exam now using the saved Start Time, duration and
        # Join Window. The student deep link is then valid immediately, but the
        # join handler still enforces the scheduled start and join deadline.
        exam_found = False
        if active_exam and active_exam.get("active") and active_exam.get("paper_id") == paper_id:
            exam_found = True
        if not exam_found:
            con = db()
            exam_row = con.execute(
                "SELECT exam_id FROM exams WHERE paper_id=? AND status IN ('scheduled','active') ORDER BY rowid DESC LIMIT 1",
                (paper_id,)
            ).fetchone()
            con.close()
            if exam_row:
                restored = restore_scheduled_exam(exam_row[0])
                exam_found = bool(restored and restored.get("paper_id") == paper_id)
                if exam_found:
                    global monitor_task
                    if monitor_task is None or monitor_task.done():
                        monitor_task = asyncio.create_task(
                            exam_monitor(context.application, active_exam["id"])
                        )
        if not exam_found:
            # Reuse the normal scheduling routine so question selection,
            # shuffle, timing and database records remain consistent.
            context.user_data["selected_paper_id"] = paper_id
            await start_exam(q, context)
            exam_found = bool(active_exam and active_exam.get("active") and active_exam.get("paper_id") == paper_id)
        else:
            await q.answer()
        if not exam_found:
            return
        me = await context.bot.get_me()
        link = f"https://t.me/{me.username}?start=exam_{active_exam['id']}"
        student_markup = InlineKeyboardMarkup([
            [InlineKeyboardButton("🚀 स्टार्ट टेस्ट", url=link)]
        ])
        # Forwardable student notice: keep the deep link only inside the button.
        paper_info = db()
        paper_row = paper_info.execute(
            "SELECT start_time,total_minutes,join_window_seconds FROM papers WHERE paper_id=?",
            (paper_id,)
        ).fetchone()
        paper_info.close()
        start_time, minutes, join_secs = paper_row if paper_row else ("निर्धारित", active_exam.get("minutes", 0), 0)
        share_text = (
            f"📄 {active_exam['name']}\n"
            f"🕚 Start Time: {start_time}\n"
            f"⏱️ वेळ: {minutes} मिनिटे\n"
            f"🚪 Join Window: {join_secs} सेकंद\n\n"
            f"खालील बटण दाबून टेस्ट सुरू करा. 👇"
        )
        await q.message.reply_text(
            share_text,
            reply_markup=student_markup,
            protect_content=False
        )

    elif data.startswith("paperstart:"):
        context.user_data["selected_paper_id"] = int(data.split(":")[1])
        await start_exam(q, context)

    elif data == "add":
        await begin_question(q, context, "add")

    elif data == "edit":
        context.user_data.clear()
        context.user_data["mode"] = "edit_id"
        await q.answer()
        await q.message.reply_text("एडिट करायच्या प्रश्नाचा ID पाठवा.")

    elif data == "delete":
        context.user_data.clear()
        context.user_data["mode"] = "delete_id"
        await q.answer()
        await q.message.reply_text("डिलीट करायच्या प्रश्नाचा ID पाठवा.")

    elif data == "count":
        await show_count(q)

    elif data == "list":
        await show_list(q)

    elif data == "settings":
        await show_settings(q)

    elif data in ("set_count", "set_total", "set_join_window"):
        context.user_data.clear()
        context.user_data["mode"] = data

        prompts = {
            "set_count": "परीक्षेत किती प्रश्न विचारायचे?",
            "set_total": "एकूण परीक्षा किती मिनिटे चालवायची?",
            "set_join_window": "Join Window किती सेकंद? (उदा. 30, 60, 120)",
        }

        await q.answer()
        await q.message.reply_text(prompts[data])

    elif data == "start_exam":
        await start_exam(q, context)

    elif data == "stop_exam":
        await stop_exam(q, context.application)

    elif data == "admin_submit_exam":
        await admin_submit_exam(q, context.application)

    elif data == "results":
        await show_results(q)

    elif data == "paper_results":
        await paper_buttons(q, "paperresult")

    elif data.startswith("paperresult:"):
        await show_results(q, int(data.split(":")[1]))

    elif data == "dashboard":
        await show_dashboard(q)

    elif data.startswith("correct:"):
        await save_question(q, context)

    elif data == "skip_explanation":
        await finalize_question(q, context, "")


# ---------- MAIN ----------
def main():
    if not BOT_TOKEN:
        raise RuntimeError("Railway मध्ये BOT_TOKEN सेट करा.")

    if not ADMIN_IDS:
        raise RuntimeError("Railway मध्ये ADMIN_IDS सेट करा.")

    init_db()
    app = ApplicationBuilder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    for command in ("newpaper", "addquestion", "papers", "startexam", "stopexam", "results", "dashboard", "settings"):
        app.add_handler(CommandHandler(command, admin_cmd))
    app.add_handler(CommandHandler("join", join_exam))

    app.add_handler(CallbackQueryHandler(callbacks))

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, admin_text)
    )

    log.info("MPSC Chaha Pani Quiz Bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
