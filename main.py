import os
import sqlite3
import asyncio
import random
import logging
import time
import uuid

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

    CREATE TABLE IF NOT EXISTS exams (
        exam_id TEXT PRIMARY KEY,
        started_at TEXT DEFAULT CURRENT_TIMESTAMP,
        question_count INTEGER NOT NULL,
        total_minutes INTEGER NOT NULL,
        status TEXT NOT NULL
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

    question_columns = {
        row[1] for row in con.execute("PRAGMA table_info(questions)").fetchall()
    }
    if "explanation" not in question_columns:
        con.execute("ALTER TABLE questions ADD COLUMN explanation TEXT NOT NULL DEFAULT ''")

    # Migrate databases created by the earlier version.
    exam_columns = {
        row[1] for row in con.execute("PRAGMA table_info(exams)").fetchall()
    }
    if "total_minutes" not in exam_columns:
        con.execute("ALTER TABLE exams ADD COLUMN total_minutes INTEGER NOT NULL DEFAULT 15")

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

    defaults = {"question_count": "20", "total_minutes": "15", "min_submit_minutes": "3"}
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


def is_admin(uid):
    return uid in ADMIN_IDS


# ---------- COMMON ----------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🙏 MPSC Chaha Pani Quiz Bot\n\n"
        "परीक्षेत सहभागी होण्यासाठी /join पाठवा.\n"
        "मदतीसाठी /help वापरा."
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "विद्यार्थी: /start, /join\n"
        "Admin: /admin\n\n"
        "परीक्षा सुरू असताना बॉटच्या वैयक्तिक Chat मध्ये /join पाठवा."
    )


# ---------- ADMIN PANEL ----------
def admin_markup():
    rows = [
        [InlineKeyboardButton("➕ नवीन प्रश्न", callback_data="add")],
        [InlineKeyboardButton("📚 प्रश्न संख्या", callback_data="count"),
         InlineKeyboardButton("📋 प्रश्न यादी", callback_data="list")],
        [InlineKeyboardButton("✏️ प्रश्न एडिट", callback_data="edit"),
         InlineKeyboardButton("🗑 प्रश्न डिलीट", callback_data="delete")],
        [InlineKeyboardButton("🔢 परीक्षेतील प्रश्न", callback_data="set_count")],
        [InlineKeyboardButton("🕒 एकूण वेळ (मिनिटे)", callback_data="set_total")],
        [InlineKeyboardButton("⏱️ किमान सबमिशन वेळ (मिनिटे)", callback_data="set_min_submit")],
        [InlineKeyboardButton("⚙️ सेटिंग पाहा", callback_data="settings")],
        [InlineKeyboardButton("🚀 परीक्षा सुरू", callback_data="start_exam")],
        [InlineKeyboardButton("⛔ परीक्षा बंद", callback_data="stop_exam")],
        [InlineKeyboardButton("📨 सर्व विद्यार्थ्यांची टेस्ट सबमिट", callback_data="admin_submit_exam")],
        [InlineKeyboardButton("🏆 ताज्या परीक्षेचा निकाल", callback_data="results")],
        [InlineKeyboardButton("📊 संपूर्ण टेस्ट डॅशबोर्ड", callback_data="dashboard")],
    ]
    return InlineKeyboardMarkup(rows)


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
        f"किमान सबमिशन वेळ: {get_setting('min_submit_minutes')} मिनिटे\n"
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
                INSERT INTO questions(question,a,b,c,d,correct,explanation)
                VALUES(?,?,?,?,?,?,?)
            """, (data["question"], data["a"], data["b"], data["c"], data["d"],
                  correct, text_value))
            msg = "✅ प्रश्न सेव्ह झाला."
        con.commit()
        con.close()
        if context.user_data.get("edit_id"):
            context.user_data.clear()
            await update.message.reply_text(msg)
        else:
            context.user_data.clear()
            context.user_data.update({"mode": "add", "stage": 0, "data": {}})
            await update.message.reply_text(msg + "\nआता पुढील प्रश्न लिहा:")
        return

    setting_modes = {
        "set_count": ("question_count", "परीक्षेतील प्रश्नसंख्या"),
        "set_total": ("total_minutes", "एकूण वेळ (मिनिटे)"),
        "set_min_submit": ("min_submit_minutes", "किमान सबमिशन वेळ (मिनिटे)")
    }
    if mode in setting_modes:
        try:
            value = int(text_value)
            minimum = 3 if mode == "set_total" else (0 if mode == "set_min_submit" else 1)
            if value < minimum:
                raise ValueError
        except ValueError:
            if mode == "set_total":
                await update.message.reply_text("एकूण वेळ किमान 3 मिनिटे असणे आवश्यक आहे.")
            elif mode == "set_min_submit":
                await update.message.reply_text("किमान सबमिशन वेळ 0 किंवा त्यापेक्षा मोठी पूर्ण संख्या द्या.")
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
        "पर्याय A लिहा:", "पर्याय B लिहा:",
        "पर्याय C लिहा:", "पर्याय D लिहा:"
    ]
    if stage < 4:
        await update.message.reply_text(prompts[stage])
    else:
        keyboard = [
            [InlineKeyboardButton("A", callback_data="correct:0"),
             InlineKeyboardButton("B", callback_data="correct:1")],
            [InlineKeyboardButton("C", callback_data="correct:2"),
             InlineKeyboardButton("D", callback_data="correct:3")]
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
            INSERT INTO questions(question,a,b,c,d,correct,explanation)
            VALUES(?,?,?,?,?,?,?)
        """, (data["question"], data["a"], data["b"], data["c"], data["d"],
              data["correct"], explanation))
        msg = "✅ प्रश्न सेव्ह झाला."
    con.commit()
    con.close()
    is_edit = bool(context.user_data.get("edit_id"))
    context.user_data.clear()
    await q.answer("सेव्ह झाले.")
    if is_edit:
        await q.message.reply_text(msg)
    else:
        context.user_data.update({"mode": "add", "stage": 0, "data": {}})
        await q.message.reply_text(msg + "\nआता पुढील प्रश्न लिहा:")


# ---------- EXAM START / STOP ----------
async def start_exam(q, context):
    global active_exam, participants, student_tasks, monitor_task
    if active_exam:
        await q.answer("परीक्षा आधीच सुरू आहे.", show_alert=True)
        return

    count = int(get_setting("question_count"))
    minutes = int(get_setting("total_minutes"))
    min_submit_minutes = int(get_setting("min_submit_minutes"))
    if min_submit_minutes > minutes:
        await q.answer(
            "किमान सबमिशन वेळ ही एकूण परीक्षेच्या वेळेपेक्षा जास्त असू शकत नाही.",
            show_alert=True
        )
        return

    con = db()
    questions = con.execute(
        "SELECT id,question,a,b,c,d,correct FROM questions ORDER BY id"
    ).fetchall()

    if count > len(questions):
        con.close()
        await q.answer(
            f"फक्त {len(questions)} प्रश्न उपलब्ध आहेत.",
            show_alert=True
        )
        return

    selected = random.sample(questions, count)
    exam_id = uuid.uuid4().hex
    con.execute("""
        INSERT INTO exams(exam_id,question_count,total_minutes,status)
        VALUES(?,?,?,?)
    """, (exam_id, count, minutes, "active"))

    for pos, row in enumerate(selected):
        con.execute(
            "INSERT INTO exam_questions(exam_id,position,question_id) VALUES(?,?,?)",
            (exam_id, pos, row[0])
        )
    con.commit()
    con.close()

    now = time.monotonic()
    active_exam = {
        "id": exam_id,
        "questions": selected,
        "count": count,
        "minutes": minutes,
        "min_submit_minutes": min_submit_minutes,
        "started": now,
        "deadline": now + minutes * 60,
        "active": True
    }
    participants = {}
    student_tasks = {}

    await q.answer()
    notice = (
        "🚀 MPSC Chaha Pani परीक्षा सुरू!\n\n"
        f"प्रश्न: {count}\n"
        f"एकूण वेळ: {minutes} मिनिटे\n"
        "प्रत्येक प्रश्नाला स्वतंत्र वेळ नाही.\n"
        "किमान 3 मिनिटांनंतर टेस्ट सबमिट करता येईल.\n\n"
        "सहभागी होण्यासाठी बॉटच्या वैयक्तिक Chat मध्ये /join पाठवा."
    )
    await q.message.reply_text(notice)
    if CHANNEL_ID:
        try:
            await context.bot.send_message(CHANNEL_ID, notice)
        except Exception:
            log.exception("Channel announcement failed")
    monitor_task = asyncio.create_task(
        exam_monitor(context.application, exam_id)
    )


async def exam_monitor(application, exam_id):
    while active_exam and active_exam["id"] == exam_id and active_exam["active"]:
        remaining = active_exam["deadline"] - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(min(remaining, 1))
    if active_exam and active_exam["id"] == exam_id:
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
        INSERT INTO results(exam_id,user_id,name,score,attempted,completed,elapsed_seconds)
        VALUES(?,?,?,?,?,?,NULL)
    """, (exam_id, user.id, user.full_name, 0, 0, 0))
    con.commit()
    con.close()

    personal = list(active_exam["questions"])
    random.shuffle(personal)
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
    student_tasks[user.id] = asyncio.create_task(
        run_student(context.application, user.id, exam_id)
    )
    await update.message.reply_text("✅ परीक्षा सुरू होत आहे. शुभेच्छा!")


async def send_current_question(application, uid, p):
    qid, question, a, b, c, d, correct = p["questions"][p["index"]]
    options = [(a, 0), (b, 1), (c, 2), (d, 3)]
    random.shuffle(options)
    p["options"] = options
    keyboard = [[
        InlineKeyboardButton(
            f"{chr(65+i)}. {value}",
            callback_data=f"ans:{uid}:{p['index']}:{i}"
        )
    ] for i, (value, _) in enumerate(options)]

    msg = await application.bot.send_message(
        uid,
        f"📚 MPSC Chaha Pani\n\n"
        f"प्रश्न {p['index']+1}/{len(p['questions'])}\n\n{question}\n\n"
        "उत्तर निवडल्यानंतर पुढील प्रश्न दिसेल.",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    p["message_id"] = msg.message_id


async def run_student(application, uid, exam_id):
    p = participants[uid]
    count = len(p["questions"])
    try:
        while p["index"] < count:
            if not active_exam or active_exam["id"] != exam_id or not active_exam["active"]:
                break
            if time.monotonic() >= active_exam["deadline"]:
                break

            p["event"].clear()
            p["answer"] = None
            p["question_started"] = time.monotonic()
            await send_current_question(application, uid, p)

            remaining = active_exam["deadline"] - time.monotonic()
            try:
                await asyncio.wait_for(p["event"].wait(), timeout=max(0, remaining))
            except asyncio.TimeoutError:
                break

            if not active_exam or not active_exam["active"]:
                break

            selected = p["answer"]
            if selected is None:
                # Submit event is used only after all questions have been answered.
                if p["submitted"]:
                    break
                continue

            qid, _, _, _, _, _, correct = p["questions"][p["index"]]
            original_index = p["options"][selected][1]
            is_correct = int(original_index == correct)
            p["attempted"] += 1
            p["score"] += is_correct

            con = db()
            question_seconds = max(
                0.0, time.monotonic() - p.get("question_started", p["started"])
            )
            con.execute("""
                INSERT OR IGNORE INTO exam_answers
                (exam_id,user_id,question_id,selected_original,is_correct,time_taken_seconds)
                VALUES(?,?,?,?,?,?)
            """, (exam_id, uid, qid, original_index, is_correct, question_seconds))
            con.execute("""
                UPDATE results SET score=?,attempted=?
                WHERE exam_id=? AND user_id=?
            """, (p["score"], p["attempted"], exam_id, uid))
            con.commit()
            con.close()

            try:
                await application.bot.edit_message_reply_markup(
                    chat_id=uid, message_id=p["message_id"], reply_markup=None
                )
            except Exception:
                pass

            p["index"] += 1

        # All answers are complete: wait for the student's explicit submit action.
        if p["index"] >= count and active_exam and active_exam["id"] == exam_id and active_exam["active"]:
            await application.bot.send_message(
                uid,
                "✅ सर्व प्रश्नांची उत्तरे पूर्ण झाली आहेत.\\n"
                "आता खालील सबमिट बटण दाबून टेस्ट जमा करा.",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("📨 टेस्ट सबमिट करा", callback_data=f"submit:{uid}")
                ]])
            )
            remaining = max(0, active_exam["deadline"] - time.monotonic())
            p["event"].clear()
            try:
                await asyncio.wait_for(p["event"].wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass

        elapsed = max(0.0, time.monotonic() - p["started"])
        completed = int(p["submitted"])
        con = db()
        con.execute("""
            UPDATE results
            SET completed=?,score=?,attempted=?,elapsed_seconds=?
            WHERE exam_id=? AND user_id=?
        """, (completed, p["score"], p["attempted"], elapsed, exam_id, uid))
        con.commit()
        con.close()

        if completed:
            # Send the student's personal result independently after five minutes.
            asyncio.create_task(
                send_delayed_result(
                    application, uid, exam_id, count,
                    p["score"], p["attempted"], elapsed
                )
            )
        else:
            await application.bot.send_message(
                uid,
                "⏰ टेस्टची वेळ संपली / टेस्ट अपूर्ण राहिली.\\n"
                f"गुण: {p['score']}/{count}\\n"
                f"उत्तर दिले: {p['attempted']}\\n"
                f"अनुत्तरित: {count-p['attempted']}"
            )

    except Exception:
        log.exception("Student quiz failed: %s", uid)
    finally:
        student_tasks.pop(uid, None)


async def send_delayed_result(application, uid, exam_id, count, score, attempted, elapsed):
    """Send the personal score and answer review five minutes after submission."""
    await asyncio.sleep(300)

    try:
        await application.bot.send_message(
            uid,
            "🏁 तुमचा टेस्ट रिझल्ट तयार आहे!\\n\\n"
            f"गुण: {score}/{count}\\n"
            f"बरोबर उत्तरे: {score}\\n"
            f"चुकीची उत्तरे: {attempted-score}\\n"
            f"अनुत्तरित: {count-attempted}\\n"
            f"लागलेला वेळ: {int(elapsed//60)} मिनिटे {int(elapsed%60)} सेकंद"
        )

        con = db()
        review_rows = con.execute("""
            SELECT q.question, q.a, q.b, q.c, q.d, q.correct,
                   COALESCE(q.explanation, ''),
                   ea.selected_original, ea.is_correct
            FROM exam_questions eq
            JOIN questions q ON q.id = eq.question_id
            LEFT JOIN exam_answers ea
              ON ea.exam_id = eq.exam_id
             AND ea.question_id = q.id
             AND ea.user_id = ?
            WHERE eq.exam_id = ?
            ORDER BY eq.position
        """, (uid, exam_id)).fetchall()
        con.close()

        for number, row in enumerate(review_rows, 1):
            question, a, b, c, d, correct, explanation, selected, is_correct = row
            options = [a, b, c, d]
            correct_text = options[correct]
            if selected is None:
                result_text = "उत्तर दिले नाही"
            elif is_correct:
                result_text = "✅ तुमचे उत्तर बरोबर"
            else:
                result_text = "❌ तुमचे उत्तर चूक"

            review_text = (
                f"📖 प्रश्न {number}: {question}\\n\\n"
                f"A. {a}\\nB. {b}\\nC. {c}\\nD. {d}\\n\\n"
                f"{result_text}\\n"
                f"योग्य उत्तर: {chr(65 + correct)}. {correct_text}"
            )
            if explanation.strip():
                review_text += f"\\n\\nस्पष्टीकरण: {explanation}"
            await application.bot.send_message(uid, review_text)

    except Exception:
        log.exception("Delayed result delivery failed for user %s", uid)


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

    if p["index"] < len(p["questions"]):
        await q.answer("आधी सर्व प्रश्नांची उत्तरे द्या.", show_alert=True)
        return

    elapsed = time.monotonic() - p["started"]
    minimum_seconds = active_exam["min_submit_minutes"] * 60
    if elapsed < minimum_seconds:
        left = int(minimum_seconds - elapsed)
        await q.answer(
            f"सबमिट करण्यासाठी अजून {left} सेकंद थांबा.",
            show_alert=True
        )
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
async def show_results(q):
    con = db()
    latest = con.execute(
        "SELECT exam_id,question_count FROM exams ORDER BY started_at DESC LIMIT 1"
    ).fetchone()

    if not latest:
        con.close()
        await q.answer()
        await q.message.reply_text("अजून परीक्षा झालेली नाही.")
        return

    exam_id, total = latest
    rows = con.execute("""
        SELECT name,score,attempted,elapsed_seconds,completed
        FROM results WHERE exam_id=?
        ORDER BY score DESC,
                 CASE WHEN elapsed_seconds IS NULL THEN 999999999 ELSE elapsed_seconds END ASC,
                 completed DESC,
                 name COLLATE NOCASE ASC
    """, (exam_id,)).fetchall()

    con.close()
    await q.answer()

    if not rows:
        await q.message.reply_text("या परीक्षेत कोणी सहभागी झाले नाही.")
        return

    output = f"🏆 MPSC Chaha Pani निकाल\nएकूण प्रश्न: {total}\n\n"

    for rank, (name, score, attempted, elapsed, completed) in enumerate(rows, 1):
        if elapsed is None:
            time_text = "वेळ नोंद नाही"
        else:
            seconds = int(elapsed)
            time_text = f"{seconds//60} मिनिटे {seconds%60} सेकंद"

        state = "सबमिट" if completed else "अपूर्ण"

        output += (
            f"{rank}. {name}\n"
            f"गुण: {score}/{total} | उत्तर दिले: {attempted}\n"
            f"वेळ: {time_text} | स्थिती: {state}\n\n"
        )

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
        SELECT user_id,name,score,attempted,elapsed_seconds,completed
        FROM results WHERE exam_id=?
        ORDER BY score DESC,
                 CASE WHEN elapsed_seconds IS NULL THEN 999999999 ELSE elapsed_seconds END,
                 name COLLATE NOCASE
    """, (exam_id,)).fetchall()

    for rank, (user_id, name, score, attempted, elapsed, completed) in enumerate(students, 1):
        elapsed_text = "नोंद नाही" if elapsed is None else (
            f"{int(elapsed)//60} मि. {int(elapsed)%60} से."
        )
        status_text = "सबमिट" if completed else "अपूर्ण"
        lines = [
            f"🏅 रँक: {rank} — {name}",
            f"बरोबर उत्तरे / गुण: {score}/{total_questions} | सोडवले: {attempted}/{total_questions}",
            f"एकूण वेळ: {elapsed_text} | स्थिती: {status_text}",
        ]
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
                answer_text = f"{chr(65+selected)} ({'बरोबर' if is_correct else 'चूक'})"
            correct_text = f"{chr(65+correct)}"
            time_text = "—" if seconds is None else f"{seconds:.1f} से."
            lines.append(
                f"प्र. {pos+1}: {answer_text}; योग्य: {correct_text}; वेळ: {time_text}"
            )

        await q.message.reply_text("\n".join(lines))

    con.close()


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

    if not is_admin(q.from_user.id):
        await q.answer("Admin परवानगी आवश्यक.", show_alert=True)
        return

    if data == "add":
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

    elif data in ("set_count", "set_total", "set_min_submit"):
        context.user_data.clear()
        context.user_data["mode"] = data

        prompts = {
            "set_count": "परीक्षेत किती प्रश्न विचारायचे?",
            "set_total": "एकूण परीक्षा किती मिनिटे चालवायची?",
            "set_min_submit": "टेस्ट सबमिट करण्यासाठी किमान किती मिनिटे ठेवायची?\n0 दिल्यास सर्व प्रश्नांची उत्तरे दिल्यावर लगेच सबमिट करता येईल."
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
    app.add_handler(CommandHandler("join", join_exam))

    app.add_handler(CallbackQueryHandler(callbacks))

    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, admin_text)
    )

    log.info("MPSC Chaha Pani Quiz Bot started")
    app.run_polling()


if __name__ == "__main__":
    main()
