
import os
import sqlite3
import asyncio
import random
import logging
import time
import uuid

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ==================================================
# CONFIGURATION
# ==================================================

BOT_TOKEN = os.getenv("BOT_TOKEN")
CHANNEL_ID = os.getenv("CHANNEL_ID")
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip()
}
DB_PATH = os.getenv("DB_PATH", "quiz.db")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s"
)
logger = logging.getLogger(__name__)

exam = None
participants = {}
student_tasks = {}
exam_monitor = None
last_exam_id = None

# ==================================================
# DATABASE
# ==================================================

def connect():
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def setup_database():
    con = connect()

    con.execute("""
        CREATE TABLE IF NOT EXISTS questions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            question TEXT NOT NULL,
            a TEXT NOT NULL,
            b TEXT NOT NULL,
            c TEXT NOT NULL,
            d TEXT NOT NULL,
            correct INTEGER NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS results (
            exam_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            score INTEGER DEFAULT 0,
            attempted INTEGER DEFAULT 0,
            PRIMARY KEY(exam_id, user_id)
        )
    """)

    con.execute("""
        CREATE TABLE IF NOT EXISTS exam_answers (
            exam_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            selected INTEGER NOT NULL,
            correct INTEGER NOT NULL,
            PRIMARY KEY(exam_id, user_id, question_id)
        )
    """)

    defaults = {
        "question_count": "20",
        "question_seconds": "30",
        "total_minutes": "15"
    }

    for key, value in defaults.items():
        con.execute(
            "INSERT OR IGNORE INTO settings VALUES (?,?)",
            (key, value)
        )

    con.commit()
    con.close()


def get_setting(key):
    con = connect()
    row = con.execute(
        "SELECT value FROM settings WHERE key=?", (key,)
    ).fetchone()
    con.close()
    return row[0] if row else None


def save_setting(key, value):
    con = connect()
    con.execute(
        "INSERT OR REPLACE INTO settings VALUES (?,?)",
        (key, str(value))
    )
    con.commit()
    con.close()


def is_admin(user_id):
    return user_id in ADMIN_IDS


# ==================================================
# START AND HELP
# ==================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🙏 MPSC Chaha Pani Quiz Bot\n\n"
        "परीक्षेत सहभागी होण्यासाठी /join पाठवा.\n"
        "Admin Panel उघडण्यासाठी /admin वापरा."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "विद्यार्थी कमांड:\n"
        "/start - बॉट सुरू करा\n"
        "/join - परीक्षेत सहभागी व्हा\n\n"
        "Admin कमांड:\n"
        "/admin - Admin Panel"
    )


# ==================================================
# ADMIN PANEL
# ==================================================

def admin_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ नवीन प्रश्न तयार करा", callback_data="add")],
        [InlineKeyboardButton("📚 प्रश्नांची संख्या", callback_data="count")],
        [InlineKeyboardButton("📋 प्रश्नांची यादी", callback_data="list")],
        [InlineKeyboardButton("✏️ प्रश्न एडिट करा", callback_data="edit")],
        [InlineKeyboardButton("🗑 प्रश्न डिलीट करा", callback_data="delete")],
        [InlineKeyboardButton("🔢 परीक्षेतील प्रश्नसंख्या", callback_data="setcount")],
        [InlineKeyboardButton("⏱ प्रत्येक प्रश्नाची वेळ", callback_data="setqtime")],
        [InlineKeyboardButton("🕒 एकूण परीक्षेची वेळ", callback_data="settotal")],
        [InlineKeyboardButton("⚙️ सध्याच्या सेटिंग", callback_data="settings")],
        [InlineKeyboardButton("🚀 परीक्षा सुरू करा", callback_data="startquiz")],
        [InlineKeyboardButton("⛔ परीक्षा बंद करा", callback_data="stopquiz")],
        [InlineKeyboardButton("🏆 निकाल पाहा", callback_data="results")],
    ])


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("तुम्हाला Admin परवानगी नाही.")
        return

    await update.message.reply_text(
        "📚 MPSC CHAHA PANI\n"
        "ADMIN CONTROL PANEL\n\n"
        "खालील पर्याय निवडा:",
        reply_markup=admin_keyboard()
    )


# ==================================================
# ADMIN QUESTION CREATION
# ==================================================

async def begin_add(query, context):
    context.user_data.clear()
    context.user_data["mode"] = "add"
    context.user_data["stage"] = 0
    context.user_data["data"] = {}

    await query.message.reply_text("✍️ नवीन प्रश्न लिहा:")


async def begin_edit(query, context):
    context.user_data.clear()
    context.user_data["mode"] = "edit_id"

    await query.message.reply_text(
        "एडिट करायच्या प्रश्नाचा ID पाठवा.\n"
        "प्रश्नांचे ID पाहण्यासाठी प्रश्नांची यादी उघडा."
    )


async def begin_delete(query, context):
    context.user_data.clear()
    context.user_data["mode"] = "delete_id"

    await query.message.reply_text(
        "डिलीट करायच्या प्रश्नाचा ID पाठवा."
    )


async def admin_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id

    if not is_admin(uid):
        return

    mode = context.user_data.get("mode")

    if not mode:
        return

    text = update.message.text.strip()

    # -------- SETTINGS --------

    setting_modes = {
        "setcount": ("question_count", "प्रश्नांची संख्या"),
        "setqtime": ("question_seconds", "प्रत्येक प्रश्नाची सेकंदांमधील वेळ"),
        "settotal": ("total_minutes", "एकूण परीक्षेची मिनिटांमधील वेळ")
    }

    if mode in setting_modes:
        try:
            number = int(text)
            if number < 1:
                raise ValueError
        except ValueError:
            await update.message.reply_text(
                "कृपया 1 किंवा त्यापेक्षा मोठी पूर्ण संख्या लिहा."
            )
            return

        key, label = setting_modes[mode]
        save_setting(key, number)
        context.user_data.clear()

        await update.message.reply_text(
            f"✅ {label} सेव्ह झाली: {number}"
        )
        return

    # -------- DELETE --------

    if mode == "delete_id":
        try:
            qid = int(text)
        except ValueError:
            await update.message.reply_text("योग्य प्रश्न ID लिहा.")
            return

        con = connect()
        cur = con.execute(
            "DELETE FROM questions WHERE id=?", (qid,)
        )
        con.commit()
        deleted = cur.rowcount
        con.close()

        context.user_data.clear()

        await update.message.reply_text(
            "✅ प्रश्न डिलीट झाला."
            if deleted else "हा प्रश्न ID सापडला नाही."
        )
        return

    # -------- EDIT ID --------

    if mode == "edit_id":
        try:
            qid = int(text)
        except ValueError:
            await update.message.reply_text("योग्य ID लिहा.")
            return

        con = connect()
        row = con.execute(
            "SELECT id FROM questions WHERE id=?", (qid,)
        ).fetchone()
        con.close()

        if not row:
            await update.message.reply_text("प्रश्न सापडला नाही.")
            return

        context.user_data.clear()
        context.user_data["mode"] = "edit"
        context.user_data["edit_id"] = qid
        context.user_data["stage"] = 0
        context.user_data["data"] = {}

        await update.message.reply_text("नवीन प्रश्न लिहा:")
        return

    # -------- ADD OR EDIT QUESTIONS --------

    if mode not in ("add", "edit"):
        return

    stage = context.user_data["stage"]
    data = context.user_data["data"]

    fields = ["question", "a", "b", "c", "d"]
    prompts = [
        "पर्याय A लिहा:",
        "पर्याय B लिहा:",
        "पर्याय C लिहा:",
        "पर्याय D लिहा:",
        "योग्य उत्तर निवडा:"
    ]

    if stage < 5:
        data[fields[stage]] = text
        context.user_data["stage"] = stage + 1

        if stage < 4:
            await update.message.reply_text(prompts[stage])
        else:
            keyboard = [
                [
                    InlineKeyboardButton("A", callback_data="correct:0"),
                    InlineKeyboardButton("B", callback_data="correct:1")
                ],
                [
                    InlineKeyboardButton("C", callback_data="correct:2"),
                    InlineKeyboardButton("D", callback_data="correct:3")
                ]
            ]

            await update.message.reply_text(
                "योग्य उत्तर निवडा:",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )


# ==================================================
# SAVE QUESTION
# ==================================================

async def save_question(query, context):
    if not is_admin(query.from_user.id):
        await query.answer("परवानगी नाही.", show_alert=True)
        return

    mode = context.user_data.get("mode")

    if mode not in ("add", "edit"):
        await query.answer("प्रश्न सत्र उपलब्ध नाही.")
        return

    data = context.user_data.get("data", {})
    if len(data) != 5:
        await query.answer("प्रश्नाची माहिती अपूर्ण आहे.")
        return

    correct = int(query.data.split(":")[1])

    con = connect()

    if mode == "add":
        con.execute("""
            INSERT INTO questions
            (question,a,b,c,d,correct)
            VALUES (?,?,?,?,?,?)
        """, (
            data["question"],
            data["a"],
            data["b"],
            data["c"],
            data["d"],
            correct
        ))
        message = "✅ नवीन प्रश्न सेव्ह झाला."

    else:
        con.execute("""
            UPDATE questions
            SET question=?,a=?,b=?,c=?,d=?,correct=?
            WHERE id=?
        """, (
            data["question"],
            data["a"],
            data["b"],
            data["c"],
            data["d"],
            correct,
            context.user_data["edit_id"]
        ))
        message = "✅ प्रश्न अपडेट झाला."

    con.commit()
    con.close()

    context.user_data.clear()

    await query.answer("सेव्ह झाले!")
    await query.message.reply_text(message)


# ==================================================
# QUESTION LIST AND COUNT
# ==================================================

async def show_count(query):
    con = connect()
    count = con.execute(
        "SELECT COUNT(*) FROM questions"
    ).fetchone()[0]
    con.close()

    await query.answer()
    await query.message.reply_text(
        f"📚 एकूण तयार प्रश्न: {count}"
    )


async def show_list(query):
    con = connect()
    rows = con.execute(
        "SELECT id,question FROM questions ORDER BY id"
    ).fetchall()
    con.close()

    await query.answer()

    if not rows:
        await query.message.reply_text("अजून प्रश्न तयार केलेले नाहीत.")
        return

    await query.message.reply_text(
        f"📋 एकूण प्रश्न: {len(rows)}"
    )

    for start in range(0, len(rows), 20):
        part = rows[start:start + 20]
        msg = "\n\n".join(
            f"ID: {qid}\n{question}"
            for qid, question in part
        )
        await query.message.reply_text(msg)


async def show_settings(query):
    count = get_setting("question_count")
    qtime = get_setting("question_seconds")
    total = get_setting("total_minutes")

    await query.answer()

    await query.message.reply_text(
        "⚙️ सध्याच्या परीक्षा सेटिंग\n\n"
        f"प्रश्नसंख्या: {count}\n"
        f"प्रत्येक प्रश्न: {qtime} सेकंद\n"
        f"एकूण परीक्षा: {total} मिनिटे"
    )


# ==================================================
# EXAM START
# ==================================================

async def start_exam(query, context):
    global exam, participants, student_tasks, exam_monitor

    if exam is not None:
        await query.answer("आधीची परीक्षा सुरू आहे.", show_alert=True)
        return

    count = int(get_setting("question_count"))
    qtime = int(get_setting("question_seconds"))
    total_minutes = int(get_setting("total_minutes"))
    total_seconds = total_minutes * 60

    con = connect()
    all_questions = con.execute("""
        SELECT id,question,a,b,c,d,correct
        FROM questions
        ORDER BY id
    """).fetchall()
    con.close()

    if count > len(all_questions):
        await query.answer(
            f"फक्त {len(all_questions)} प्रश्न उपलब्ध आहेत.",
            show_alert=True
        )
        return

    # Select ONE common question set for everyone.
    common_questions = random.sample(all_questions, count)

    exam = {
        "id": uuid.uuid4().hex,
        "questions": common_questions,
        "count": count,
        "qtime": qtime,
        "deadline": time.monotonic() + total_seconds,
        "active": True
    }

    participants = {}
    student_tasks = {}

    await query.answer()

    await query.message.reply_text(
        "🚀 परीक्षा सुरू झाली!\n\n"
        f"प्रश्न: {count}\n"
        f"प्रत्येक प्रश्न: {qtime} सेकंद\n"
        f"एकूण वेळ: {total_minutes} मिनिटे\n\n"
        "विद्यार्थ्यांनी बॉटला /join पाठवावे."
    )

    if CHANNEL_ID:
        try:
            await context.bot.send_message(
                chat_id=CHANNEL_ID,
                text=(
                    "📚 MPSC CHAHA PANI प्रश्नमंजुषा सुरू झाली आहे!\n\n"
                    f"एकूण प्रश्न: {count}\n"
                    f"प्रत्येक प्रश्न: {qtime} सेकंद\n"
                    f"एकूण वेळ: {total_minutes} मिनिटे\n\n"
                    "सहभागी होण्यासाठी बॉटच्या वैयक्तिक Chat मध्ये /join पाठवा."
                )
            )
        except Exception:
            logger.exception("Channel announcement failed")

    exam_monitor = asyncio.create_task(
        monitor_exam(context.application)
    )


# ==================================================
# EXAM MONITOR
# ==================================================

async def monitor_exam(application):
    global exam

    try:
        while exam and exam["active"]:
            remaining = exam["deadline"] - time.monotonic()

            if remaining <= 0:
                break

            await asyncio.sleep(min(remaining, 1))

        if exam:
            await finish_exam(application)

    except asyncio.CancelledError:
        return

    except Exception:
        logger.exception("Exam monitor error")


# ==================================================
# STUDENT JOIN
# ==================================================

async def join_exam(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if update.effective_chat.type != "private":
        await update.message.reply_text(
            "कृपया बॉटला वैयक्तिक मेसेज करा."
        )
        return

    if not exam or not exam["active"]:
        await update.message.reply_text("सध्या परीक्षा सुरू नाही.")
        return

    if time.monotonic() >= exam["deadline"]:
        await update.message.reply_text("परीक्षेची वेळ संपली आहे.")
        return

    if user.id in student_tasks:
        await update.message.reply_text(
            "तुमची परीक्षा आधीच सुरू आहे."
        )
        return

    # Same questions, independently shuffled order for each student.
    personal_questions = list(exam["questions"])
    random.shuffle(personal_questions)

    participants[user.id] = {
        "name": user.full_name,
        "questions": personal_questions,
        "index": 0,
        "score": 0,
        "attempted": 0,
        "event": None,
        "answer": None,
        "correct_display": None,
        "message_id": None
    }

    con = connect()
    con.execute("""
        INSERT OR REPLACE INTO results
        (exam_id,user_id,name,score,attempted)
        VALUES (?,?,?,?,?)
    """, (
        exam["id"], user.id, user.full_name, 0, 0
    ))
    con.commit()
    con.close()

    task = asyncio.create_task(
        run_student(context.application, user.id)
    )
    student_tasks[user.id] = task

    await update.message.reply_text(
        "✅ तुम्ही परीक्षेत सहभागी झाला आहात!\n"
        "शुभेच्छा! 🎯"
    )


# ==================================================
# STUDENT QUIZ
# ==================================================

async def run_student(application, uid):
    p = participants[uid]

    try:
        while p["index"] < len(p["questions"]):

            if not exam or not exam["active"]:
                break

            remaining = exam["deadline"] - time.monotonic()
            if remaining <= 0:
                break

            q = p["questions"][p["index"]]
            qid, question, a, b, c, d, correct = q

            options = [
                (a, 0),
                (b, 1),
                (c, 2),
                (d, 3)
            ]

            random.shuffle(options)

            correct_display = next(
                i for i, item in enumerate(options)
                if item[1] == correct
            )

            keyboard = []

            for i, (value, original_index) in enumerate(options):
                keyboard.append([
                    InlineKeyboardButton(
                        f"{chr(65+i)}. {value}",
                        callback_data=f"answer:{uid}:{p['index']}:{i}"
                    )
                ])

            wait_time = min(exam["qtime"], remaining)

            p["event"] = asyncio.Event()
            p["answer"] = None
            p["correct_display"] = correct_display

            message = await application.bot.send_message(
                chat_id=uid,
                text=(
                    f"📚 MPSC CHAHA PANI\n\n"
                    f"प्रश्न {p['index']+1}/{exam['count']}\n\n"
                    f"{question}\n\n"
                    f"⏳ वेळ: {int(wait_time)} सेकंद"
                ),
                reply_markup=InlineKeyboardMarkup(keyboard)
            )

            p["message_id"] = message.message_id

            try:
                await asyncio.wait_for(
                    p["event"].wait(),
                    timeout=wait_time
                )
            except asyncio.TimeoutError:
                pass

            selected = p["answer"]

            if selected is not None:
                p["attempted"] += 1

                if selected == p["correct_display"]:
                    p["score"] += 1

                con = connect()
                con.execute("""
                    INSERT OR IGNORE INTO exam_answers
                    (exam_id,user_id,question_id,selected,correct)
                    VALUES (?,?,?,?,?)
                """, (
                    exam["id"],
                    uid,
                    qid,
                    selected,
                    p["correct_display"]
                ))
                con.commit()
                con.close()

            try:
                await application.bot.edit_message_reply_markup(
                    chat_id=uid,
                    message_id=message.message_id,
                    reply_markup=None
                  
                )
            except Exception:
                pass

            p["index"] += 1

            con = connect()
            con.execute("""
                UPDATE results
                SET score=?, attempted=?
                WHERE exam_id=? AND user_id=?
            """, (
                p["score"],
                p["attempted"],
                exam["id"],
                uid
            ))
            con.commit()
            con.close()

        await application.bot.send_message(
            chat_id=uid,
            text=(
                "🏁 तुमची परीक्षा पूर्ण झाली!\n\n"
                f"एकूण गुण: {p['score']}/{exam['count']}\n"
                f"उत्तर दिले: {p['attempted']}\n"
                f"अनुत्तरित: {exam['count']-p['attempted']}"
            )
        )

    except Exception:
        logger.exception("Student error: %s", uid)

    finally:
        student_tasks.pop(uid, None)


# ==================================================
# STUDENT ANSWER
# ==================================================

async def receive_answer(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query

    try:
        _, uid, index, option = query.data.split(":")
        uid = int(uid)
        index = int(index)
        option = int(option)
    except (ValueError, TypeError):
        await query.answer("अवैध उत्तर.")
        return

    if query.from_user.id != uid:
        await query.answer("हा प्रश्न तुमच्यासाठी नाही.", show_alert=True)
        return

    p = participants.get(uid)

    if not p or p["index"] != index or not p["event"]:
        await query.answer("या प्रश्नाची वेळ संपली.", show_alert=True)
        return

    if not exam or not exam["active"]:
        await query.answer("परीक्षा संपली आहे.", show_alert=True)
        return

    if time.monotonic() >= exam["deadline"]:
        await query.answer("एकूण परीक्षेची वेळ संपली.", show_alert=True)
        return

    if p["event"].is_set():
        await query.answer("उत्तर आधीच नोंदवले आहे.")
        return

    if option not in range(4):
        await query.answer("चुकीचा पर्याय.")
        return

    p["answer"] = option
    p["event"].set()

    await query.answer("उत्तर नोंदवले!")


# ==================================================
# FINISH EXAM
# ==================================================

async def finish_exam(application):
    global exam, last_exam_id

    if not exam or not exam["active"]:
        return

    exam["active"] = False
    last_exam_id = exam["id"]

    for p in participants.values():
        if p["event"] and not p["event"].is_set():
            p["event"].set()

    tasks = list(student_tasks.values())

    if tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=15
            )
        except asyncio.TimeoutError:
            for task in tasks:
                task.cancel()

    if CHANNEL_ID:
        try:
            await application.bot.send_message(
                chat_id=CHANNEL_ID,
                text="🏁 MPSC Chaha Pani परीक्षा पूर्ण झाली आहे!"
            )
        except Exception:
            logger.exception("Finish announcement failed")

    exam = None


# ==================================================
# STOP EXAM
# ==================================================

async def stop_exam(query, application):
    if not exam or not exam["active"]:
        await query.answer("परीक्षा सुरू नाही.")
        return

    await query.answer()
    await finish_exam(application)

    await query.message.reply_text(
        "⛔ परीक्षा Admin ने बंद केली."
    )


# ==================================================
# RESULTS
# ==================================================

async def show_results(query):
    target_exam = last_exam_id or (
        exam["id"] if exam else None
    )

    if not target_exam:
        await query.answer()
        await query.message.reply_text("अजून निकाल उपलब्ध नाही.")
        return

    con = connect()
    rows = con.execute("""
        SELECT name,score,attempted
        FROM results
        WHERE exam_id=?
        ORDER BY score DESC, attempted DESC, name ASC
    """, (target_exam,)).fetchall()
    con.close()

    await query.answer()

    if not rows:
        await query.message.reply_text("निकाल उपलब्ध नाही.")
        return

    result = "🏆 MPSC CHAHA PANI निकाल\n\n"

    for rank, (name, score, attempted) in enumerate(rows, 1):
        result += (
            f"{rank}. {name}\n"
            f"गुण: {score} | उत्तर दिले: {attempted}\n\n"
        )

    await query.message.reply_text(result)


# ==================================================
# CALLBACK ROUTER
# ==================================================

async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data

    if data.startswith("answer:"):
        await receive_answer(update, context)
        return

    if not is_admin(query.from_user.id):
        await query.answer(
            "Admin परवानगी आवश्यक.",
            show_alert=True
        )
        return

    if data == "add":
        await query.answer()
        await begin_add(query, context)

    elif data == "edit":
        await query.answer()
        await begin_edit(query, context)

    elif data == "delete":
        await query.answer()
        await begin_delete(query, context)

    elif data == "count":
        await show_count(query)

    elif data == "list":
        await show_list(query)

    elif data == "settings":
        await show_settings(query)

    elif data in ("setcount", "setqtime", "settotal"):
        context.user_data.clear()
        context.user_data["mode"] = data

        prompts = {
            "setcount": "परीक्षेत किती प्रश्न विचारायचे?",
            "setqtime": "प्रत्येक प्रश्नासाठी किती सेकंद द्यायचे?",
            "settotal": "एकूण परीक्षा किती मिनिटे चालवायची?"
        }

        await query.answer()
        await query.message.reply_text(prompts[data])

    elif data == "startquiz":
        await start_exam(query, context)

    elif data == "stopquiz":
        await stop_exam(query, context.application)

    elif data == "results":
        await show_results(query)

    elif data.startswith("correct:"):
        await save_question(query, context)


# ==================================================
# MAIN
# ==================================================

def main():
    if not BOT_TOKEN:
        raise ValueError("BOT_TOKEN सेट केलेला नाही.")

    if not ADMIN_IDS:
        raise ValueError("ADMIN_IDS सेट केलेला नाही.")

    setup_database()

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .build()
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("admin", admin_command))
    app.add_handler(CommandHandler("join", join_exam))

    app.add_handler(CallbackQueryHandler(callbacks))

    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND,
            admin_text
        )
    )

    logger.info("MPSC Chaha Pani Quiz Bot Started")

    app.run_polling()


if __name__ == "__main__":
    main()
