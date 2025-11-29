# bot.py
import os
import logging
import requests
from datetime import datetime, timezone, timedelta, date
from dotenv import load_dotenv
import asyncio
from collections import defaultdict

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    CallbackQueryHandler,
    ConversationHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# --------------------
# 日誌
# --------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)
logger = logging.getLogger(__name__)

# --------------------
# 環境變數
# --------------------
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID")

if not BOT_TOKEN:
    raise RuntimeError("ERROR: BOT_TOKEN not found in environment variables")

# --------------------
# Notion API
# --------------------
NOTION_API_CREATE = "https://api.notion.com/v1/pages"
NOTION_API_QUERY = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
NOTION_VERSION = "2022-06-28"


def notion_create_page(properties: dict):
    if not (NOTION_TOKEN and NOTION_DATABASE_ID):
        return False, {"error": "Missing NOTION_TOKEN or NOTION_DATABASE_ID"}

    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

    payload = {
        "parent": {"database_id": NOTION_DATABASE_ID},
        "properties": properties,
    }

    try:
        r = requests.post(NOTION_API_CREATE, json=payload, headers=headers, timeout=10)
        if r.status_code in (200, 201):
            return True, r.json()
        return False, {"status": r.status_code, "text": r.text}
    except Exception as e:
        logger.error("Notion API failed: %s", e)
        return False, {"error": str(e)}


def notion_query(filter_body: dict, page_size: int = 100):
    """Query Notion database with pagination. Returns list of results (raw) or (False, error)."""
    if not (NOTION_TOKEN and NOTION_DATABASE_ID):
        return False, {"error": "Missing NOTION_TOKEN or NOTION_DATABASE_ID"}

    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }

    results = []
    payload = {"filter": filter_body, "page_size": page_size}
    next_cursor = None

    try:
        while True:
            if next_cursor:
                payload["start_cursor"] = next_cursor
            r = requests.post(NOTION_API_QUERY, json=payload, headers=headers, timeout=15)
            if r.status_code not in (200, 201):
                return False, {"status": r.status_code, "text": r.text}
            data = r.json()
            results.extend(data.get("results", []))
            next_cursor = data.get("next_cursor")
            if not next_cursor:
                break
        return True, results
    except Exception as e:
        logger.error("Notion query failed: %s", e)
        return False, {"error": str(e)}


# --------------------
# 匯率（台銀即期買入匯率）
# --------------------
def fetch_rate(currency: str):
    if currency == "TWD":
        return 1.0, "local:TWD=1"

    try:
        url = "https://rate.bot.com.tw/xrt?Lang=zh-TW"
        r = requests.get(url, timeout=6)
        r.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(r.text, "html.parser")

        rows = soup.select("table tbody tr")
        rate_map = {}

        for row in rows:
            title_cell = row.select_one("td.currency")
            if not title_cell:
                continue

            # 幣別名稱清洗後變成 USD / JPY / EUR
            name_raw = title_cell.get_text(strip=True)
            if "美元" in name_raw:
                code = "USD"
            elif "日圓" in name_raw or "日幣" in name_raw:
                code = "JPY"
            elif "歐元" in name_raw:
                code = "EUR"
            else:
                continue

            # 各欄位
            tds = row.select("td")
            # 0 幣別名稱, 1 現金買入, 2 現金賣出, 3 即期買入, 4 即期賣出
            try:
                spot_buy = float(tds[3].text.strip())
                rate_map[code] = spot_buy
            except:
                continue

        if currency in rate_map:
            return rate_map[currency], f"台銀即期買入:{currency}->{rate_map[currency]}"
        else:
            return None, "currency_not_found"

    except Exception as e:
        return None, f"exception:{str(e)}"


# --------------------
# Telegram flow (記帳)
# --------------------
CHOOSING_CATEGORY, CHOOSING_CURRENCY, ENTER_AMOUNT, ENTER_NOTE = range(4)
CATEGORIES = ["飲食", "交通", "住宿", "購物", "娛樂", "其他"]
CURRENCIES = ["TWD", "USD", "JPY", "EUR"]


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [[InlineKeyboardButton(cat, callback_data=f"cat:{cat}")]
                for cat in CATEGORIES]
    await update.message.reply_text(
        "請選擇類別：",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    return CHOOSING_CATEGORY


async def choose_category(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    category = query.data.split(":")[1]
    context.user_data["category"] = category

    keyboard = [[InlineKeyboardButton(cur, callback_data=f"cur:{cur}")]
                for cur in CURRENCIES]
    await query.edit_message_text(
        "選擇幣別：",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )
    return CHOOSING_CURRENCY


async def choose_currency(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    currency = query.data.split(":")[1]
    context.user_data["currency"] = currency

    await query.edit_message_text("請輸入金額：")
    return ENTER_AMOUNT


async def enter_amount(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    try:
        amount = float(text)
    except ValueError:
        await update.message.reply_text("金額格式錯誤，請重新輸入。")
        return ENTER_AMOUNT

    context.user_data["amount"] = amount

    await update.message.reply_text("要加備註嗎？\n若不要請輸入 /skip")
    return ENTER_NOTE


async def enter_note(update: Update, context: ContextTypes.DEFAULT_TYPE):
    note_text = update.message.text.strip()
    if note_text == "/skip":
        context.user_data["note"] = ""
    else:
        context.user_data["note"] = note_text

    return await finalize_record(update, context)


async def finalize_record(update: Update, context: ContextTypes.DEFAULT_TYPE):
    category = context.user_data["category"]
    currency = context.user_data["currency"]
    amount = context.user_data["amount"]
    note_text = context.user_data.get("note", "")

    rate, _ = fetch_rate(currency)
    if rate is None:
        rate = 0.0
        twd_amount = 0.0
        note_text = (note_text + "\n匯率查詢失敗").strip()
    else:
        twd_amount = round(amount * rate, 2)

    now = datetime.now(timezone(timedelta(hours=8))).isoformat()

    properties = {
        "Date": {"date": {"start": now}},
        "Category": {"select": {"name": category}},
        "Currency": {"select": {"name": currency}},
        "Amount": {"number": amount},
        "Rate": {"number": rate},
        "TWD_Amount": {"number": twd_amount},
        "Note": {"rich_text": [{"text": {"content": note_text}}]},
    }

    success, resp = notion_create_page(properties)

    if success:
        await update.message.reply_text(
            f"✅ 已記帳：\n"
            f"類別：{category}\n"
            f"幣別：{currency}\n"
            f"金額：{amount}\n"
            f"匯率：{rate}\n"
            f"折合台幣：{twd_amount}\n"
            f"備註：{note_text if note_text else '（無）'}"
        )
    else:
        await update.message.reply_text(
            f"❗ 記帳成功，但寫入 Notion 失敗。\n原因：{resp}"
        )

    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("已取消。")
    return ConversationHandler.END


# --------------------
# Notion records / report
# --------------------
def notion_records_to_simple(results):
    simple = []
    for item in results:
        props = item.get("properties", {})
        try:
            date_str = props["Date"]["date"]["start"]
            d = datetime.strptime(date_str.split("T")[0], "%Y-%m-%d").date()
        except Exception:
            d = None
        try:
            cat = props["Category"]["select"]["name"]
        except Exception:
            cat = "未分類"
        try:
            currency = props["Currency"]["select"]["name"]
        except Exception:
            currency = None
        try:
            amount = props["Amount"]["number"] or 0
        except Exception:
            amount = 0
        try:
            twd = props["TWD_Amount"]["number"] or 0
        except Exception:
            twd = 0
        simple.append({
            "category": cat,
            "twd": float(twd),
            "amount": float(amount),
            "currency": currency,
            "date": d,
        })
    return simple


def query_records_period(period="week"):
    today = date.today()
    if period == "week":
        start_date = today - timedelta(days=today.weekday())
    else:
        start_date = today.replace(day=1)
    start_iso = start_date.isoformat()

    filter_body = {"property": "Date", "date": {"on_or_after": start_iso}}
    ok, data = notion_query(filter_body)
    if not ok:
        logger.error("Notion query error: %s", data)
        return []
    results = data
    simple = notion_records_to_simple(results)
    return [r for r in simple if r["date"] is not None]


def build_report_v2(simple_records, period):
    if not simple_records:
        return "⚠️ 查無資料，該期間沒有紀錄。"

    summary = defaultdict(float)
    raw_amounts = defaultdict(list)
    for r in simple_records:
        summary[r["category"]] += r["twd"]
        raw_amounts[r["category"]].append(r["twd"])

    total = sum(summary.values())
    percent_lines = []
    for cat, amt in summary.items():
        percent = (amt / total) * 100 if total > 0 else 0
        percent_lines.append((cat, amt, percent))
    percent_lines.sort(key=lambda x: x[1], reverse=True)

    flat_list = []
    for cat, amounts in raw_amounts.items():
        for a in amounts:
            flat_list.append((cat, a))
    top3 = sorted(flat_list, key=lambda x: x[1], reverse=True)[:3]

    lines = [f"📊 {'本週' if period=='week' else '本月'}花費報表", "——————————————"]
    lines.append("🏷 類別佔比：")
    for cat, amt, pct in percent_lines:
        lines.append(f"{cat}: {amt:.0f} TWD（{pct:.1f}%）")
    lines.append("——————————————")
    lines.append("🔥 Top 3 消費（單筆）：")
    for cat, amt in top3:
        lines.append(f"{cat}: {amt:.0f} TWD")
    lines.append("——————————————")
    lines.append(f"💰 總花費：{total:.0f} TWD")
    lines.append("📈 趨勢判讀：自動化判讀中（暫時回傳概略）")
    return "\n".join(lines)


# --------------------
# /report 按鈕選單
# --------------------
async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = [
        [InlineKeyboardButton("📅 本週", callback_data="period:week")],
        [InlineKeyboardButton("📅 本月", callback_data="period:month")],
        [InlineKeyboardButton("❌ 取消", callback_data="period:cancel")]
    ]
    await update.message.reply_text(
        "請選擇報表期間：",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )


async def choose_report_period(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    period = query.data.split(":")[1]

    if period == "cancel":
        await query.edit_message_text("已取消。")
        return

    simple = query_records_period(period)
    text_report = build_report_v2(simple, period)
    await query.edit_message_text(text_report)


# --------------------
# 啟動 Bot
# --------------------
if __name__ == "__main__":
    import warnings
    warnings.filterwarnings("ignore", category=UserWarning)

    app = ApplicationBuilder().token(BOT_TOKEN).build()

    conv = ConversationHandler(
        entry_points=[CommandHandler("start", cmd_start)],
        states={
            CHOOSING_CATEGORY: [CallbackQueryHandler(choose_category, pattern="^cat:")],
            CHOOSING_CURRENCY: [CallbackQueryHandler(choose_currency, pattern="^cur:")],
            ENTER_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_amount)],
            ENTER_NOTE: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_note)],
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )
    app.add_handler(conv)

    # 報表
    app.add_handler(CommandHandler("report", cmd_report))
    app.add_handler(CallbackQueryHandler(choose_report_period, pattern="^period:"))

    app.add_handler(CommandHandler("cancel", cancel))

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    logger.info("Bot start polling ...")
    try:
        loop.run_until_complete(app.run_polling())
    except KeyboardInterrupt:
        logger.info("Bot stopped manually")
