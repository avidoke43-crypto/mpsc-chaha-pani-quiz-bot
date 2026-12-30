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
        question_seconds INTEGER NOT NULL,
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
    defaults = {
        "question_count": "20",
        "question_seconds": "30",
        "total_minutes": "15"
    }
    for k, v in defaults.items():
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",
            (k, v)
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


def load_question(qid):
    con = db()
    row = con.execute(
        "SELECT id,question,a,b,c,d,correct FROM questions WHERE id=?",
        (qid,)
    ).fetchone()
    con.close()
    return row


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
        [InlineKeyboardButton("⏱ प्रत्येक प्रश्नाची वेळ", callback_data="set_qtime")],
        [InlineKeyboardButton("🕒 एकूण वेळ (मिनिटे)", callback_data="set_total")],
        [InlineKeyboardButton("⚙️ सेटिंग पाहा", callback_data="settings")],
        [InlineKeyboardButton("🚀 परीक्षा सुरू", callback_data="start_exam")],
        [InlineKeyboardButton("⛔ परीक्षा बंद", callback_data="stop_exam")],
        [InlineKeyboardButton("🏆 ताज्या परीक्षेचा निकाल", callback_data="results")],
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
        f"प्रत्येक प्रश्न: {get_setting('question_seconds')} सेकंद\n"
        f"एकूण वेळ: {get_setting('total_minutes')} मिनिटे"
    )


# ---------- ADMIN INPUT ----------
async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    mode = context.user_data.get("mode")
    if not mode:
        return

    text = update.message.text.strip()

    setting_modes = {
        "set_count": ("question_count", "प्रश्नसंख्या"),
        "set_qtime": ("question_seconds", "प्रत्येक प्रश्नाची वेळ (सेकंद)"),
        "set_total": ("total_minutes", "एकूण वेळ (मिनिटे)")
    }
    if mode in setting_modes:
        try:
            value = int(text)
            if value < 1:
                raise ValueError
        except ValueError:
            await update.message.reply_text("कृपया 1 किंवा त्यापेक्षा मोठी पूर्ण संख्या द्या.")
            return
        key, label = setting_modes[mode]
        set_setting(key, value)
        context.user_data.clear()
        await update.message.reply_text(f"✅ {label} सेव्ह: {value}")
        return

    if mode in ("delete_id", "edit_id"):
        try:
            qid = int(text)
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
    context.user_data["data"][fields[stage]] = text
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
    con = db()
    if mode == "add":
        con.execute("""
            INSERT INTO questions(question,a,b,c,d,correct)
            VALUES(?,?,?,?,?,?)
        """, (data["question"], data["a"], data["b"],
              data["c"], data["d"], correct))
        msg = "✅ प्रश्न सेव्ह झाला."
    else:
        con.execute("""
            UPDATE questions SET question=?,a=?,b=?,c=?,d=?,correct=?
            WHERE id=?
        """, (data["question"], data["a"], data["b"],
              data["c"], data["d"], correct,
              context.user_data["edit_id"]))
        msg = "✅ प्रश्न अपडेट झाला."
    con.commit()
    con.close()
    context.user_data.clear()
    await q.answer("सेव्ह झाले.")
    await q.message.reply_text(msg)


# ---------- EXAM START / STOP ----------
async def start_exam(q, context):
    global active_exam, participants, student_tasks, monitor_task
    if active_exam:
        await q.answer("परीक्षा आधीच सुरू आहे.", show_alert=True)
        return

    count = int(get_setting("question_count"))
    qtime = int(get_setting("question_seconds"))
    minutes = int(get_setting("total_minutes"))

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
        INSERT INTO exams(exam_id,question_count,question_seconds,total_minutes,status)
        VALUES(?,?,?,?,?)
    """, (exam_id, count, qtime, minutes, "active"))

    for pos, row in enumerate(selected):
        con.execute(
            "INSERT INTO exam_questions(exam_id,position,question_id) VALUES(?,?,?)",
            (exam_id, pos, row[0])
        )
    con.commit()
    con.close()

    active_exam = {
        "id": exam_id,
        "questions": selected,
        "count": count,
        "qtime": qtime,
        "deadline": time.monotonic() + minutes * 60,
        "active": True
    }
    participants = {}
    student_tasks = {}

    await q.answer()
    notice = (
        "🚀 MPSC Chaha Pani परीक्षा सुरू!\n\n"
        f"प्रश्न: {count}\nप्रत्येक प्रश्न: {qtime} सेकंद\n"
        f"एकूण वेळ: {minutes} मिनिटे\n\n"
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
                timeout=20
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
    global active_exam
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
        INSERT INTO results(exam_id,user_id,name,score,attempted,completed)
        VALUES(?,?,?,?,?,0)
    """, (exam_id, user.id, user.full_name, 0, 0))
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
        "event": None,
        "answer": None,
        "correct_display": None
    }
    student_tasks[user.id] = asyncio.create_task(
        run_student(context.application, user.id, exam_id)
    )
    await update.message.reply_text("✅ परीक्षा सुरू होत आहे. शुभेच्छा!")


async def run_student(application, uid, exam_id):
    p = participants[uid]
    # Snapshot values: finishing an exam cannot erase these.
    questions = p["questions"]
    count = len(questions)
    qtime = active_exam["qtime"]
    deadline = active_exam["deadline"]

    try:
        while p["index"] < count:
            if not active_exam or active_exam["id"] != exam_id or not active_exam["active"]:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            qid, question, a, b, c, d, correct = questions[p["index"]]
            options = [(a, 0), (b, 1), (c, 2), (d, 3)]
            random.shuffle(options)
            correct_display = next(
                i for i, item in enumerate(options) if item[1] == correct
            )

            keyboard = [[
                InlineKeyboardButton(
                    f"{chr(65+i)}. {value}",
                    callback_data=f"ans:{uid}:{p['index']}:{i}"
                )
            ] for i, (value, _) in enumerate(options)]

            wait_time = min(qtime, remaining)
            p["event"] = asyncio.Event()
            p["answer"] = None
            p["correct_display"] = correct_display

            msg = await application.bot.send_message(
                uid,
                f"📚 MPSC Chaha Pani\n\n"
                f"प्रश्न {p['index']+1}/{count}\n\n{question}\n\n"
                f"⏳ वेळ: {int(wait_time)} सेकंद",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )

            try:
                await asyncio.wait_for(p["event"].wait(), timeout=wait_time)
            except asyncio.TimeoutError:
                pass

            selected = p["answer"]
            if selected is not None:
                original_index = options[selected][1]
                is_correct = int(original_index == correct)
                p["attempted"] += 1
                p["score"] += is_correct

                con = db()
                con.execute("""
                    INSERT OR IGNORE INTO exam_answers
                    (exam_id,user_id,question_id,selected_original,is_correct)
                    VALUES(?,?,?,?,?)
                """, (exam_id, uid, qid, original_index, is_correct))
                con.commit()
                con.close()

            try:
                await application.bot.edit_message_reply_markup(
                    chat_id=uid, message_id=msg.message_id, reply_markup=None
                )
            except Exception:
                pass

            p["index"] += 1
            con = db()
            con.execute("""
                UPDATE results SET score=?,attempted=?
                WHERE exam_id=? AND user_id=?
            """, (p["score"], p["attempted"], exam_id, uid))
            con.commit()
            con.close()

        con = db()
        con.execute("""
            UPDATE results SET completed=1,score=?,attempted=?
            WHERE exam_id=? AND user_id=?
        """, (p["score"], p["attempted"], exam_id, uid))
        con.commit()
        con.close()

        await application.bot.send_message(
            uid,
            "🏁 तुमची परीक्षा पूर्ण झाली!\n\n"
            f"गुण: {p['score']}/{count}\n"
            f"उत्तर दिले: {p['attempted']}\n"
            f"अनुत्तरित: {count-p['attempted']}"
        )
    except Exception:
        log.exception("Student quiz failed: %s", uid)
    finally:
        student_tasks.pop(uid, None)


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
        SELECT name,score,attempted
        FROM results WHERE exam_id=?
        ORDER BY score DESC, attempted DESC, name COLLATE NOCASE
    """, (exam_id,)).fetchall()
    con.close()

    await q.answer()
    if not rows:
        await q.message.reply_text("या परीक्षेत कोणी सहभागी झाले नाही.")
        return

    text = f"🏆 MPSC Chaha Pani निकाल\nएकूण प्रश्न: {total}\n\n"
    for rank, (name, score, attempted) in enumerate(rows, 1):
        text += f"{rank}. {name}\nगुण: {score}/{total} | उत्तरे: {attempted}\n\n"

    for i in range(0, len(text), 3500):
        await q.message.reply_text(text[i:i+3500])


# ---------- CALLBACK ROUTER ----------
async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data

    if data.startswith("ans:"):
        await answer_callback(update, context)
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
    elif data in ("set_count", "set_qtime", "set_total"):
        context.user_data.clear()
        context.user_data["mode"] = data
        prompts = {
            "set_count": "परीक्षेत किती प्रश्न विचारायचे?",
            "set_qtime": "प्रत्येक प्रश्नाला किती सेकंद द्यायचे?",
            "set_total": "एकूण परीक्षा किती मिनिटे चालवायची?"
        }
        await q.answer()
        await q.message.reply_text(prompts[data])
    elif data == "start_exam":
        await start_exam(q, context)
    elif data == "stop_exam":
        await stop_exam(q, context.application)
    elif data == "results":
        await show_results(q)
    elif data.startswith("correct:"):
        await save_question(q, context)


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
