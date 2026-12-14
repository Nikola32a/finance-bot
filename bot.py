"""
Бот "Долги и платежи" v6.0
Упрощённая версия: только долги, регулярные долги, регулярные платежи (напоминания за день) и курс валют.
Убрано: учёт трат, категории, бюджет, зарплата, цели, рассрочки, отчёты/аналитика, ИИ-советы, голосовой ввод трат.

Семантика долгов: "дал Саше 500" = Саша должен МНЕ (я дал в долг)
                  "Саша вернул 500" = Саша отдал мне обратно
                  "отдал Саше 500" = НЕ долг, это я заплатил/потратил (бот это игнорирует)
"""
import os, logging, tempfile, json, re, asyncio, time, hmac, hashlib
from urllib.parse import parse_qsl
from datetime import datetime, timedelta, time as dtime
from dotenv import load_dotenv

load_dotenv()

from telegram import (Update, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton,
                      WebAppInfo, MenuButtonWebApp, MenuButtonCommands, BotCommand)
from telegram.ext import (Application, CommandHandler, MessageHandler, filters, ContextTypes, CallbackQueryHandler,
                          TypeHandler, ApplicationHandlerStop)
from groq import Groq
from zoneinfo import ZoneInfo
LOCAL_TZ = ZoneInfo(os.getenv("BOT_TZ", "Europe/Prague"))  # время по Брно
import gspread
from google.oauth2.service_account import Credentials
import httpx

# ── ENV ─────────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN     = os.getenv("TELEGRAM_TOKEN")
GROQ_API_KEY       = os.getenv("GROQ_API_KEY")
GOOGLE_SHEET_ID    = os.getenv("GOOGLE_SHEET_ID")
GOOGLE_CREDENTIALS = os.getenv("GOOGLE_CREDENTIALS")
CHAT_ID            = os.getenv("CHAT_ID")
WEBAPP_URL         = (os.getenv("WEBAPP_URL") or "").rstrip("/")   # https://<сервис>.up.railway.app
PORT               = int(os.getenv("PORT", "8080"))
try:
    OWNER_ID = int(CHAT_ID) if CHAT_ID else None
except ValueError:
    OWNER_ID = None

groq_client = Groq(api_key=GROQ_API_KEY)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── КОНСТАНТЫ ────────────────────────────────────────────────────────────────
CURRENCY_SYMBOLS = {"UAH": "₴", "USD": "$", "EUR": "€", "CZK": "Kč"}
DAYS_LABELS = {1:"1 день",3:"3 дня",7:"1 неделю",14:"2 недели",21:"3 недели",30:"1 месяц"}

# ── ДОЛГОВЫЕ ПАТТЕРНЫ ────────────────────────────────────────────────────────
DEBT_PATTERNS = re.compile(
    r"\b("
    r"дал|дав|позичив|позычил|одолжил|одолжив|в\s+долг"
    r"|взял\s+у|взяв\s+у"
    r"|должен|винен|должна|должны|борг|долг"
    r"|вернул|вернула|повернув|повернула|віддав|віддала|отдал|отдала"
    r"|напомни\s+о\s+долг|нагадай\s+про\s+борг"
    r")\b",
    re.IGNORECASE
)

CURRENCY_AMOUNT_PATTERNS = re.compile(
    r"(\d[\d\s,\.]*)\s*"
    r"(долар\w*|доллар\w*|бакс\w*|usd|\$|євро\w*|евро\w*|eur|€|фунт\w*|gbp|злот\w*|pln|крон\w*|kč|czk)"
    r"|\bв\s+(долар\w*|доллар\w*|бакс\w*|usd|євро\w*|евро\w*|eur|фунт\w*|gbp|злот\w*|pln|крон\w*|kč|czk)\b",
    re.IGNORECASE
)

def _detect_currency(text: str) -> str:
    t = text.lower()
    if re.search(r"гривн\w*|гривень|грн\b|₴|uah\b", t):
        return "UAH"
    if re.search(r"долар\w*|доллар\w*|бакс\w*|usd|\$", t):
        return "USD"
    if re.search(r"євро\w*|евро\w*|eur\b|€", t):
        return "EUR"
    if re.search(r"крон\w*|kč|czk\b", t):
        return "CZK"
    return "UAH"

def fmt(amt: float) -> str:
    return f"{amt:,.0f}".replace(",", " ")

# ── GOOGLE SHEETS ─────────────────────────────────────────────────────────────
_gs_client = None
_spreadsheet = None

def _gs_retry(func, *args, retries=3, delay=1.5, **kwargs):
    """Повторяет вызов Google Sheets API при сетевых сбоях/лимитах.
    Критично при работе с ноутбука: вайфай моргнул / ноутбук заснул на секунду —
    без ретрая запись просто терялась молча."""
    global _gs_client, _spreadsheet
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_err = e
            logger.warning(f"_gs_retry: попытка {attempt}/{retries} не удалась: {e}")
            if attempt < retries:
                _gs_client = None
                _spreadsheet = None
                time.sleep(delay * attempt)
    logger.error(f"_gs_retry: ВСЕ {retries} попытки провалились: {last_err}")
    raise last_err

def _get_gs_client():
    global _gs_client
    if _gs_client is None:
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = (Credentials.from_service_account_info(json.loads(GOOGLE_CREDENTIALS), scopes=scopes)
                 if GOOGLE_CREDENTIALS else
                 Credentials.from_service_account_file("credentials.json", scopes=scopes))
        _gs_client = gspread.authorize(creds)
    return _gs_client

def _get_spreadsheet():
    global _spreadsheet
    if _spreadsheet is None:
        _spreadsheet = _get_gs_client().open_by_key(GOOGLE_SHEET_ID)
    return _spreadsheet

def _worksheet_get_or_create(sp, name):
    try:
        return sp.worksheet(name)
    except gspread.exceptions.WorksheetNotFound:
        return sp.add_worksheet(title=name, rows=200, cols=10)

def _get_worksheet(name: str):
    sp = _get_spreadsheet()
    return _worksheet_get_or_create(sp, name)

def _get_or_add_col(sh, name: str) -> int:
    """Находит колонку по имени, а если её нет в старой таблице — добавляет."""
    headers = sh.row_values(1)
    try:
        return headers.index(name) + 1
    except ValueError:
        col = len(headers) + 1
        sh.update_cell(1, col, name)
        return col

# ── НАСТРОЙКИ (интервал напоминаний по умолчанию, расписания по долгам) ──────
_settings: dict = {}

def _settings_sheet():
    sh = _get_worksheet("Настройки")
    if not sh.get_all_values():
        sh.insert_row(["Ключ", "Значение"], 1)
    return sh

def load_settings():
    try:
        data = {r["Ключ"]: str(r["Значение"]) for r in _settings_sheet().get_all_records()
                if r.get("Ключ") and str(r.get("Значение","")) != ""}
        _settings.update(data)
        logger.info(f"Настройки загружены: {list(data.keys())}")
    except Exception as e:
        logger.error(f"load_settings: {e}")

def save_setting(key: str, value: str) -> bool:
    _settings[key] = value
    def _do():
        sh = _settings_sheet()
        for i, r in enumerate(sh.get_all_records(), start=2):
            if r.get("Ключ") == key:
                sh.update_cell(i, 2, value); return
        sh.append_row([key, value])
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"save_setting: {e}"); return False

def get_setting(key: str, default=None):
    return _settings.get(key, default)

def get_reminder_interval(chat_id) -> timedelta:
    val = get_setting(f"reminder_interval_{chat_id}")
    return timedelta(days=int(val)) if val else timedelta(weeks=2)

def set_reminder_interval(chat_id, days: int):
    save_setting(f"reminder_interval_{chat_id}", str(days))

def reminder_label(chat_id) -> str:
    val = get_setting(f"reminder_interval_{chat_id}")
    days = int(val) if val else 14
    return DAYS_LABELS.get(days, f"{days} дней")

def _arm_debt_reminder(job_queue, did: str, chat_id, when: timedelta):
    """Планирует срабатывание И сохраняет АБСОЛЮТНОЕ время срабатывания в таблицу.
    Критично: JobQueue живёт только в памяти процесса и слетает при любом
    перезапуске бота (сон ноутбука, редеплой, краш). Без сохранённого срока
    каждый рестарт откладывал бы напоминание заново на полный интервал вперёд —
    и оно могло вообще никогда не дойти, если рестарты происходят чаще интервала."""
    for job in job_queue.get_jobs_by_name(f"debt_{did}"):
        job.schedule_removal()
    due = datetime.now(LOCAL_TZ) + when
    save_setting(f"debt_reminder_due_{did}", due.isoformat())
    job_queue.run_once(send_debt_reminder, when=when,
        data={"debt_id":did,"chat_id":chat_id}, name=f"debt_{did}")

# ── КУРС ВАЛЮТ ────────────────────────────────────────────────────────────────
_rates_cache: dict = {}
_rates_ts: float = 0
_mono_cache: dict = {}
_mono_ts: float = 0
_privat_cache: dict = {}
_privat_ts: float = 0
_credit_rates_cache: dict = {}
_credit_rates_ts: float = 0

async def fetch_credit_rates() -> dict:
    """Средние кредитные ставки — используются только для подсказки % при создании долга."""
    global _credit_rates_cache, _credit_rates_ts
    now_ts = datetime.now(LOCAL_TZ).timestamp()
    if _credit_rates_cache and now_ts - _credit_rates_ts < 86400:
        return _credit_rates_cache
    result = {
        "UAH": {"annual_min": 24, "annual_max": 36, "monthly_min": 2.0, "monthly_max": 3.0, "label": "₴"},
        "USD": {"annual_min": 8,  "annual_max": 14, "monthly_min": 0.67, "monthly_max": 1.17, "label": "$"},
        "EUR": {"annual_min": 7,  "annual_max": 12, "monthly_min": 0.58, "monthly_max": 1.0, "label": "€"},
        "CZK": {"annual_min": 8,  "annual_max": 13, "monthly_min": 0.67, "monthly_max": 1.08, "label": "Kč"},
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://bank.gov.ua/NBUStatService/v1/statdirectory/InterestRates?json",
                headers={"User-Agent": "Mozilla/5.0"}
            )
            if resp.status_code == 200:
                data = resp.json()
                uah_rates = [float(item.get("iRateS", 0)) for item in data
                             if item.get("ccy") == "UAH" and float(item.get("iRateS", 0)) > 5]
                usd_rates = [float(item.get("iRateS", 0)) for item in data
                             if item.get("ccy") == "USD" and float(item.get("iRateS", 0)) > 1]
                if uah_rates:
                    avg_uah = sum(uah_rates) / len(uah_rates)
                    result["UAH"]["annual_min"] = round(avg_uah * 0.8, 1)
                    result["UAH"]["annual_max"] = round(avg_uah * 1.2, 1)
                    result["UAH"]["monthly_min"] = round(avg_uah * 0.8 / 12, 2)
                    result["UAH"]["monthly_max"] = round(avg_uah * 1.2 / 12, 2)
                if usd_rates:
                    avg_usd = sum(usd_rates) / len(usd_rates)
                    result["USD"]["annual_min"] = round(avg_usd * 0.8, 1)
                    result["USD"]["annual_max"] = round(avg_usd * 1.2, 1)
                    result["USD"]["monthly_min"] = round(avg_usd * 0.8 / 12, 2)
                    result["USD"]["monthly_max"] = round(avg_usd * 1.2 / 12, 2)
    except Exception as e:
        logger.warning(f"fetch_credit_rates: {e} — используем дефолтные значения")
    _credit_rates_cache = result
    _credit_rates_ts = now_ts
    return result

async def fetch_nbu_rates() -> dict:
    global _rates_cache, _rates_ts
    now = datetime.now(LOCAL_TZ).timestamp()
    if _rates_cache and now - _rates_ts < 3600:
        return _rates_cache
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get("https://bank.gov.ua/NBUStatService/v1/statdirectory/exchange?json")
            data = resp.json()
            rates = {item["cc"]: item["rate"] for item in data}
            _rates_cache = rates; _rates_ts = now
            return rates
    except Exception as e:
        logger.error(f"NBU rates: {e}")
        return _rates_cache or {"USD": 41.5, "EUR": 44.0, "CZK": 1.8}

async def convert_to_uah(amount: float, currency: str) -> float:
    if currency == "UAH": return amount
    rates = await fetch_nbu_rates()
    return amount * rates.get(currency, 1.0)

async def fetch_monobank_rates() -> dict:
    """Купить/продать по USD, EUR и CZK (коды ISO: USD=840, EUR=978, CZK=203)."""
    global _mono_cache, _mono_ts
    now = datetime.now(LOCAL_TZ).timestamp()
    if _mono_cache and now - _mono_ts < 600: return _mono_cache
    codes = {840: "USD", 978: "EUR", 203: "CZK"}
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get("https://api.monobank.ua/bank/currency")
            data = resp.json()
            result = {}
            for item in data:
                if item.get("currencyCodeB") == 980 and item.get("currencyCodeA") in codes:
                    result[codes[item["currencyCodeA"]]] = item
            _mono_cache = result; _mono_ts = now
            return result
    except Exception as e:
        logger.error(f"monobank rates: {e}"); return {}

async def fetch_privat_rates() -> dict:
    """Наличный курс ПриватБанка: USD, EUR, CZK (если банк её публикует)."""
    global _privat_cache, _privat_ts
    now = datetime.now(LOCAL_TZ).timestamp()
    if _privat_cache and now - _privat_ts < 600: return _privat_cache
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get("https://api.privatbank.ua/p24api/pubinfo?json&exchange&coursid=5")
            data = resp.json()
            result = {}
            for item in data:
                ccy = item.get("ccy","")
                if ccy in ("USD","EUR","CZK"):
                    result[ccy] = {"buy": float(item.get("buy",0)), "sale": float(item.get("sale",0))}
            _privat_cache = result; _privat_ts = now
            return result
    except Exception as e:
        logger.error(f"privat rates: {e}"); return {}

async def build_rates_msg() -> str:
    nbu, mono, privat = await asyncio.gather(
        fetch_nbu_rates(), fetch_monobank_rates(), fetch_privat_rates())
    now = datetime.now(LOCAL_TZ).strftime("%H:%M")
    lines = [f"💱 *Курс валют* _{now}_\n"]
    def v(val, fallback="  — "):
        return f"{float(val):.2f}" if val else fallback

    for cur, flag in [("USD","🇺🇸"),("EUR","🇪🇺")]:
        mono_d = mono.get(cur, {})
        privat_d = privat.get(cur, {})
        lines.append(
            f"{flag} *{cur}*\n"
            f"`{'':1}{'':7}{'Моно':>6}  {'Приват':>9}`\n"
            f"`{'':1}{'Купить':<7}{v(mono_d.get('rateSell')):>7}  {v(privat_d.get('sale')):>7}`\n"
            f"`{'':1}{'Продать':<7}{v(mono_d.get('rateBuy')):>7}  {v(privat_d.get('buy')):>7}`"
        )

    # Чешская крона: ни Приват (его публичный API её вообще не отдаёт), ни Моно
    # (даёт только справочный кросс-курс, а не реальную куплю/продажу) не торгуют
    # ей как обычной наличкой — поэтому показываем то, что реально есть.
    czk_mono = mono.get("CZK", {})
    czk_ref = czk_mono.get("rateBuy") or czk_mono.get("rateSell") or czk_mono.get("rateCross")
    czk_nbu = nbu.get("CZK")
    if czk_ref or czk_nbu:
        parts = []
        if czk_ref: parts.append(f"Моно: {v(czk_ref)}")
        if czk_nbu: parts.append(f"НБУ: {v(czk_nbu)}")
        lines.append(f"🇨🇿 *CZK → ₴*\n`{'   '.join(parts)}`")
        # кросс-курсы через НБУ — сколько крон за доллар/евро
        if czk_nbu and (nbu.get("USD") or nbu.get("EUR")):
            cross = []
            if nbu.get("EUR"): cross.append(f"1 € = {nbu['EUR']/czk_nbu:.2f} Kč")
            if nbu.get("USD"): cross.append(f"1 $ = {nbu['USD']/czk_nbu:.2f} Kč")
            cross.append(f"1000 ₴ = {1000/czk_nbu:.0f} Kč")
            lines.append("🔀 *Кросс-курс (НБУ)*\n`" + "   ".join(cross) + "`")

    if nbu.get("USD") or nbu.get("EUR"):
        lines.append(f"🏛 *НБУ *\n`USD: {v(nbu.get('USD'))}   EUR: {v(nbu.get('EUR'))}   CZK: {v(nbu.get('CZK'))}`")
    return "\n\n".join(lines)

# ── КОНТЕКСТ РАЗГОВОРА (чтобы "ещё 500" понималось после "дал Саше 500") ────
_conv_context: dict = {}

def get_ctx(chat_id) -> dict:
    return _conv_context.get(str(chat_id), {})

def set_ctx(chat_id, **kwargs):
    cid = str(chat_id)
    if cid not in _conv_context: _conv_context[cid] = {}
    _conv_context[cid].update(kwargs)

# ── ДОЛГИ ────────────────────────────────────────────────────────────────────
debts: dict = {}
debt_counter = [0]

# ── ИСТОРИЯ (лист «История») ─────────────────────────────────────────────────
# Пишем сюда каждое изменение долга: выдал / добавил / вернул / закрыт.
# Чтобы не трогать все места, где меняются суммы, держим «снимок» сумм по каждому
# долгу и при сохранении в таблицу сравниваем новый вариант со снимком.
HISTORY_HEADERS = ["Дата", "ID", "Кто", "Действие", "Сумма", "Валюта", "Примечание"]
_amount_snapshot: dict = {}   # did -> {currency: amount}

def _history_sheet():
    sh = _get_worksheet("История")
    if not sh.get_all_values():
        sh.insert_row(HISTORY_HEADERS, 1)
    return sh

def _amounts_by_cur(amounts: list) -> dict:
    out: dict = {}
    for a in amounts or []:
        cur = a.get("currency", "UAH")
        out[cur] = out.get(cur, 0.0) + float(a.get("amount", 0) or 0)
    return out

def log_history(did, name, action, amount=0.0, currency="UAH", note=""):
    """action: выдал | добавил | вернул | закрыт | изменён"""
    ts = datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M")
    row = [ts, str(did), name, action, round(float(amount or 0), 2), currency, note]
    try:
        _gs_retry(lambda: _history_sheet().append_row(row))
    except Exception as e:
        logger.error(f"log_history: {e}")

def _log_amount_diff(did, name, new_amounts, correction=False):
    old = _amount_snapshot.get(str(did), {})
    new = _amounts_by_cur(new_amounts)
    for cur in sorted(set(old) | set(new)):
        delta = round(new.get(cur, 0.0) - old.get(cur, 0.0), 2)
        if correction and delta:
            log_history(did, name, "исправлено", delta, cur, "правка в дашборде")
        elif delta > 0:
            log_history(did, name, "добавил", delta, cur)
        elif delta < 0:
            log_history(did, name, "вернул", -delta, cur)
    _amount_snapshot[str(did)] = new

def load_history(limit: int = 300) -> list:
    try:
        rows = _gs_retry(lambda: _history_sheet().get_all_records())
        return rows[-limit:]
    except Exception as e:
        logger.error(f"load_history: {e}"); return []

def _debts_sheet():
    sh = _get_worksheet("Долги")
    if not sh.get_all_values():
        sh.insert_row(["ID","Кому","Сумма","Дата","Статус","Примечание","Процент"], 1)
    return sh

def load_debts():
    try:
        sym_map = {"₴":"UAH","$":"USD","€":"EUR","Kč":"CZK"}
        rows = _debts_sheet().get_all_records()
        logger.info(f"load_debts: найдено {len(rows)} записей")
    except Exception as e:
        logger.error(f"load_debts: не удалось прочитать таблицу: {e}"); return
    for r in rows:
        try:
            if r.get("Статус") != "активен": continue
            did = str(r["ID"])
            raw = r["Сумма"]
            try: amounts = [{"amount":float(raw),"currency":"UAH"}]
            except:
                amounts = []
                for part in str(raw).split("+"):
                    part = part.strip()
                    for sym, cur in sym_map.items():
                        if sym in part:
                            nums = re.findall(r'[\d,.]+', part)
                            if nums: amounts.append({"amount":float(nums[0].replace(",","")), "currency":cur})
                            break
                if not amounts: amounts = [{"amount":0,"currency":"UAH"}]
            interest = 0.0
            try: interest = float(r.get("Процент", 0) or 0)
            except: pass
            debts[did] = {"name":r["Кому"],"amounts":amounts,"date":r["Дата"],"note":r.get("Примечание",""),"interest":interest}
            _amount_snapshot[did] = _amounts_by_cur(amounts)
            try: debt_counter[0] = max(debt_counter[0], int(r["ID"]))
            except: pass
        except Exception as e:
            logger.error(f"load_debts: пропускаю кривую строку {r}: {e}")
    logger.info(f"load_debts: загружено активных долгов: {len(debts)}")

def save_debt(did, name, amounts, date, note="", interest=0.0, log=True) -> bool:
    amt_str = amounts_str(amounts)
    if log and str(did) not in _amount_snapshot:
        for cur, amt in _amounts_by_cur(amounts).items():
            log_history(did, name, "выдал", amt, cur, note)
        _amount_snapshot[str(did)] = _amounts_by_cur(amounts)
    def _do():
        _debts_sheet().append_row([did, name, amt_str, date, "активен", note, interest])
    try:
        _gs_retry(_do)
        logger.info(f"save_debt: ID={did}, имя={name}, сумма={amt_str} — ЗАПИСАНО")
        return True
    except Exception as e:
        logger.error(f"save_debt: НЕ УДАЛОСЬ записать долг {did}/{name}: {e}")
        return False

def mark_paid(did, name: str = "") -> bool:
    snap = _amount_snapshot.pop(str(did), {})
    for cur, amt in snap.items():
        if amt > 0: log_history(did, name, "вернул", amt, cur)
    log_history(did, name, "закрыт")
    def _do():
        sh = _debts_sheet()
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(did):
                sh.update_cell(i, 5, "погашен"); return
        raise RuntimeError(f"долг {did} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"mark_paid: {e}"); return False

def update_debt_amounts(did, new_amounts, correction=False) -> bool:
    _log_amount_diff(did, debts.get(str(did), {}).get("name", ""), new_amounts, correction)
    def _do():
        sh = _debts_sheet()
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(did):
                sh.update_cell(i, 3, amounts_str(new_amounts)); return
        raise RuntimeError(f"долг {did} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"update_debt_amounts: {e}"); return False

def update_debt_interest(did, interest: float) -> bool:
    def _do():
        sh = _debts_sheet()
        interest_col = _get_or_add_col(sh, "Процент")
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(did):
                sh.update_cell(i, interest_col, interest); return
        raise RuntimeError(f"долг {did} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"update_debt_interest: {e}"); return False

def update_debt_field(did, col_name: str, value) -> bool:
    """Меняет одну колонку долга (Кому / Примечание / Дата) — используется дашбордом."""
    def _do():
        sh = _debts_sheet()
        col = _get_or_add_col(sh, col_name)
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(did):
                sh.update_cell(i, col, value); return
        raise RuntimeError(f"долг {did} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"update_debt_field({col_name}): {e}"); return False

def calc_debt_with_interest(principal: float, interest_monthly: float, days: int) -> tuple[float, float]:
    if not interest_monthly or days <= 0:
        return principal, 0.0
    daily_rate = interest_monthly / 100 / 30
    total = principal * ((1 + daily_rate) ** days)
    accrued = total - principal
    return total, accrued

def amounts_str(amounts: list) -> str:
    return " + ".join(f"{a['amount']} {CURRENCY_SYMBOLS.get(a.get('currency','UAH'),'₴')}" for a in amounts)

def format_amounts(amounts: list) -> str:
    parts = [f"*{a['amount']:,.0f} {CURRENCY_SYMBOLS.get(a.get('currency','UAH'),'₴')}*" for a in amounts]
    return " + ".join(parts)

async def build_debts_msg() -> str:
    if not debts: return "✅ Активных долгов нет!"
    lines = ["💸 *Мне должны:*\n"]
    totals: dict = {"UAH": 0.0, "USD": 0.0, "EUR": 0.0, "CZK": 0.0}   # с учётом процентов, по валютам
    uah_equivalent = 0.0                                   # итог в пересчёте на грн по курсу НБУ
    for d in debts.values():
        try:
            days_ago = (datetime.now(LOCAL_TZ) - datetime.strptime(d["date"], "%d.%m.%Y").replace(tzinfo=LOCAL_TZ)).days
        except:
            days_ago = 0
        note = f" — _{d['note']}_" if d.get("note") else ""
        ams = d.get("amounts", [{"amount": d.get("amount", 0), "currency": "UAH"}])
        interest = d.get("interest", 0)
        interest_str = f" · 📈 {interest}%/мес ({round(interest*12, 1)}%/год)" if interest else ""
        accrued_str = ""
        for a in ams:
            principal = float(a["amount"])
            cur = a.get("currency", "UAH")
            sym = CURRENCY_SYMBOLS.get(cur, "₴")
            if interest and days_ago > 0:
                total, accrued = calc_debt_with_interest(principal, interest, days_ago)
                accrued_str += (f"\n   📈 Начислено: *+{fmt(accrued)} {sym}*"
                                f"\n   💰 Итого с %: *{fmt(total)} {sym}*")
                total_for_sum = total
            else:
                total_for_sum = principal
            totals[cur] = totals.get(cur, 0.0) + total_for_sum
            uah_equivalent += await convert_to_uah(total_for_sum, cur)
        lines.append(f"👤 *{d['name']}* — {format_amounts(ams)}{note}{interest_str}")
        lines.append(f"   📅 {d['date']} ({days_ago} дн. назад){accrued_str}")
    lines.append("")
    lines.append("💰 *Итого по валютам:*")
    for cur in ["UAH", "USD", "EUR", "CZK"]:
        if totals.get(cur):
            sym = CURRENCY_SYMBOLS[cur]
            lines.append(f"   {sym} {cur}: *{fmt(totals[cur])} {sym}*")

    rates = await fetch_nbu_rates()
    lines.append(f"\n🇺🇦 *Всего в пересчёте на грн: {fmt(uah_equivalent)} ₴*")
    if any(totals.get(c) for c in ("USD","EUR","CZK")):
        rate_note = " + ".join(
            f"{CURRENCY_SYMBOLS[c]}={rates.get(c,0):.2f}₴" for c in ("USD","EUR","CZK") if totals.get(c)
        )
        lines.append(f"_(курс НБУ: {rate_note})_")

    czk_rate = rates.get("CZK")
    eur_rate = rates.get("EUR")
    if czk_rate:
        lines.append(f"🇨🇿 *В кронах: {fmt(uah_equivalent / czk_rate)} Kč*")
    if eur_rate:
        lines.append(f"🇪🇺 *В евро: {fmt(uah_equivalent / eur_rate)} €*")
    if czk_rate or eur_rate:
        lines.append(f"_(курс НБУ: Kč={czk_rate or 0:.2f}₴, €={eur_rate or 0:.2f}₴)_")
    return "\n".join(lines)

# ── РЕГУЛЯРНЫЕ ДОЛГИ (напр. "Саня скидывает 2000 каждый месяц") ─────────────
recurring_debts: dict = {}
_recurring_debts_counter = [0]

def _recurring_debts_sheet():
    sh = _get_worksheet("Регулярные долги")
    if not sh.get_all_values():
        sh.insert_row(["ID","Кому","Сумма","День","Примечание","Статус","Последнее начисление","Валюта"], 1)
    return sh

def _safe_float(val, default=0.0) -> float:
    """Достаёт число даже из подпорченной строки вроде '2000 ₴' или '2 000,50'."""
    try: return float(val)
    except (TypeError, ValueError):
        m = re.search(r"[\d.,]+", str(val).replace(" ",""))
        if m:
            try: return float(m.group(0).replace(",", "."))
            except ValueError: pass
        return default

def _safe_int(val, default=1) -> int:
    try: return int(val)
    except (TypeError, ValueError):
        m = re.search(r"\d+", str(val))
        return int(m.group(0)) if m else default

def load_recurring_debts():
    try:
        rows = _recurring_debts_sheet().get_all_records()
        logger.info(f"load_recurring_debts: найдено {len(rows)} записей")
    except Exception as e:
        logger.error(f"load_recurring_debts: не удалось прочитать таблицу: {e}"); return
    for r in rows:
        try:
            status = str(r.get("Статус","")).strip().lower()
            if status not in ("активен", "активна", "active"): continue
            rid = str(r["ID"])
            day = _safe_int(r.get("День", 1))
            if not 1 <= day <= 31: day = 1
            recurring_debts[rid] = {
                "name": r["Кому"],
                "amount": _safe_float(r.get("Сумма", 0)),
                "day": day,
                "currency": str(r.get("Валюта","") or "UAH").upper(),
                "note": r.get("Примечание","") or "",
                "last_fired": str(r.get("Последнее начисление","") or ""),
            }
            try: _recurring_debts_counter[0] = max(_recurring_debts_counter[0], int(r["ID"]))
            except: pass
        except Exception as e:
            logger.error(f"load_recurring_debts: пропускаю кривую строку {r}: {e}")
    logger.info(f"load_recurring_debts: загружено {len(recurring_debts)} регулярных долгов")

def save_recurring_debt_to_sheet(rid, name, amount, day, currency="UAH", note="") -> bool:
    """Пишем всю строку ЗА ОДИН append_row, с колонками по их реальным позициям
    в таблице. Раньше сумма/валюта дописывались вторым отдельным update_cell
    по номеру «последней строки», а он считался через повторный get_all_values() —
    из-за задержки согласованности Google Sheets это иногда попадало не в ту
    строку/колонку и портило таблицу (сумма пропадала, валюта уезжала не туда)."""
    def _do():
        sh = _recurring_debts_sheet()
        needed = ["ID","Кому","Сумма","День","Примечание","Статус","Последнее начисление","Валюта"]
        col_of = {col_name: _get_or_add_col(sh, col_name) for col_name in needed}
        values = {"ID":rid, "Кому":name, "Сумма":amount, "День":day, "Примечание":note,
                  "Статус":"активен", "Последнее начисление":"", "Валюта":currency}
        width = max(col_of.values())
        row = [""] * width
        for col_name, val in values.items():
            row[col_of[col_name] - 1] = val
        sh.append_row(row)
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"save_recurring_debt: {e}"); return False

def delete_recurring_debt_from_sheet(rid) -> bool:
    def _do():
        sh = _recurring_debts_sheet()
        status_col = _get_or_add_col(sh, "Статус")
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(rid):
                sh.update_cell(i, status_col, "удалён"); return
        raise RuntimeError(f"регулярный долг {rid} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"delete_recurring_debt: {e}"); return False

def mark_recurring_debt_fired(rid, date_str) -> bool:
    def _do():
        sh = _recurring_debts_sheet()
        col = _get_or_add_col(sh, "Последнее начисление")
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(rid):
                sh.update_cell(i, col, date_str); return
        raise RuntimeError(f"регулярный долг {rid} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"mark_recurring_debt_fired: {e}"); return False

def build_recurring_debts_msg() -> str:
    if not recurring_debts:
        return "🔁 Регулярных долгов нет.\n\nДобавь: «Саня должен скидывать 2000 каждый месяц 5го»"
    lines = ["🔁 *Регулярные долги (мне должны каждый месяц):*\n"]
    for r in recurring_debts.values():
        sym = CURRENCY_SYMBOLS.get(r.get("currency","UAH"), "₴")
        note = f" — _{r['note']}_" if r.get("note") else ""
        lines.append(f"👤 *{r['name']}* — {fmt(r['amount'])} {sym} каждое *{r['day']}-е* число{note}")
    return "\n".join(lines)

async def fire_recurring_debts(context: ContextTypes.DEFAULT_TYPE):
    """Ежедневно проверяем регулярные долги. Условие «день ≥ N и ещё не начислялось
    в этом месяце» + перезапуск проверки при старте бота — чтобы пропуск дня
    из-за выключенного бота не терял начисление совсем."""
    if not CHAT_ID: return
    now = datetime.now(LOCAL_TZ)
    this_month = now.strftime("%Y-%m")
    date_str = now.strftime("%d.%m.%Y")
    fired = []
    for rid, r in recurring_debts.items():
        already = r.get("last_fired","").startswith(this_month)
        if now.day >= r["day"] and not already:
            name = r["name"]
            cur = r.get("currency","UAH")
            existing = next((k for k, d in debts.items() if name.lower() in d["name"].lower()), None)
            if existing:
                ex_ams = debts[existing].get("amounts", [])
                found = next((a for a in ex_ams if a.get("currency","UAH") == cur), None)
                if found: found["amount"] = float(found["amount"]) + r["amount"]
                else: ex_ams.append({"amount": r["amount"], "currency": cur})
                debts[existing]["amounts"] = ex_ams
                ok = update_debt_amounts(existing, ex_ams)
            else:
                debt_counter[0] += 1
                did = str(debt_counter[0])
                note = f"регулярный долг{': ' + r['note'] if r.get('note') else ''}"
                debts[did] = {"name": name, "amounts": [{"amount": r["amount"], "currency": cur}],
                              "date": date_str, "note": note, "interest": 0.0}
                ok = save_debt(did, name, debts[did]["amounts"], date_str, note)
            r["last_fired"] = now.strftime("%Y-%m-%d")
            mark_recurring_debt_fired(rid, r["last_fired"])
            fired.append((r, ok))
    if fired:
        lines = ["🔁 *Регулярные долги начислены:*\n"]
        for r, ok in fired:
            sym = CURRENCY_SYMBOLS.get(r.get("currency","UAH"), "₴")
            warn = "" if ok else " ⚠️ _не записалось в таблицу, проверь вручную_"
            lines.append(f"👤 *{r['name']}* — +{fmt(r['amount'])} {sym}{warn}")
        await context.bot.send_message(chat_id=CHAT_ID, text="\n".join(lines), parse_mode="Markdown")

# ── РЕГУЛЯРНЫЕ ПЛАТЕЖИ (напоминание за день до срока) ────────────────────────
recurring: dict = {}
_recurring_counter = [0]

def _recurring_sheet():
    sh = _get_worksheet("Регулярные платежи")
    if not sh.get_all_values():
        sh.insert_row(["ID","Название","Сумма","День","Примечание","Статус","Последнее напоминание"], 1)
    return sh

def load_recurring():
    try:
        rows = _recurring_sheet().get_all_records()
        logger.info(f"load_recurring: найдено {len(rows)} записей")
    except Exception as e:
        logger.error(f"load_recurring: не удалось прочитать таблицу: {e}"); return
    for r in rows:
        try:
            status = str(r.get("Статус","")).strip().lower()
            if status not in ("активен", "активна", "active"): continue
            rid = str(r["ID"])
            day = _safe_int(r.get("День", 1))
            if not 1 <= day <= 31: day = 1
            recurring[rid] = {
                "name": r["Название"],
                "amount": _safe_float(r.get("Сумма", 0)),
                "day": day,
                "note": r.get("Примечание","") or "",
                "currency": str(r.get("Валюта","") or "UAH").upper(),
                "last_fired": str(r.get("Последнее напоминание","") or ""),
            }
            try: _recurring_counter[0] = max(_recurring_counter[0], int(r["ID"]))
            except: pass
        except Exception as e:
            logger.error(f"load_recurring: пропускаю кривую строку {r}: {e}")
    logger.info(f"load_recurring: загружено {len(recurring)} регулярных платежей")

def save_recurring_to_sheet(rid, name, amount, day, note="", currency="UAH") -> bool:
    def _do():
        sh = _recurring_sheet()
        needed = ["ID","Название","Сумма","День","Примечание","Статус","Последнее напоминание","Валюта"]
        col_of = {c: _get_or_add_col(sh, c) for c in needed}
        values = {"ID":rid, "Название":name, "Сумма":amount, "День":day, "Примечание":note,
                  "Статус":"активен", "Последнее напоминание":"", "Валюта":currency}
        row = [""] * max(col_of.values())
        for c, val in values.items(): row[col_of[c] - 1] = val
        sh.append_row(row)
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"save_recurring: {e}"); return False

def delete_recurring_from_sheet(rid) -> bool:
    def _do():
        sh = _recurring_sheet()
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(rid):
                sh.update_cell(i, 6, "удалён"); return
        raise RuntimeError(f"регулярный платёж {rid} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"delete_recurring: {e}"); return False

def mark_recurring_fired(rid, date_str) -> bool:
    def _do():
        sh = _recurring_sheet()
        col = _get_or_add_col(sh, "Последнее напоминание")
        for i, r in enumerate(sh.get_all_records(), start=2):
            if str(r.get("ID")) == str(rid):
                sh.update_cell(i, col, date_str); return
        raise RuntimeError(f"регулярный платёж {rid} не найден в таблице")
    try:
        _gs_retry(_do); return True
    except Exception as e:
        logger.error(f"mark_recurring_fired: {e}"); return False

def build_recurring_msg() -> str:
    if not recurring:
        return "🔄 Регулярных платежей нет.\n\nДобавь: «Учёба каждый месяц 24го 3000» — напомню за день до срока"
    lines = ["🔄 *Регулярные платежи (напомню за день):*\n"]
    for r in recurring.values():
        note = f" — _{r['note']}_" if r.get("note") else ""
        sym = CURRENCY_SYMBOLS.get(r.get("currency","UAH"), "₴")
        lines.append(f"💳 *{r['name']}* — {fmt(r['amount'])} {sym} каждое *{r['day']}-е* число{note}")
    return "\n".join(lines)

async def remind_recurring_payments(context: ContextTypes.DEFAULT_TYPE):
    """Ежедневно проверяем регулярные платежи и напоминаем ЗА ДЕНЬ до срока.
    Если бот был выключен именно в день напоминания — при первом же запуске
    в этом месяце всё равно напомнит (лучше поздно, чем никогда)."""
    if not CHAT_ID: return
    now = datetime.now(LOCAL_TZ)
    tomorrow = now + timedelta(days=1)
    this_month = now.strftime("%Y-%m")
    fired = []
    for rid, r in recurring.items():
        already = r.get("last_fired","").startswith(this_month)
        if already:
            continue
        if tomorrow.day == r["day"]:
            fired.append((r, "завтра"))
        elif now.day >= r["day"]:
            fired.append((r, "сегодня/просрочено"))
        else:
            continue
        r["last_fired"] = now.strftime("%Y-%m-%d")
        mark_recurring_fired(rid, r["last_fired"])
    if fired:
        lines = ["🔔 *Напоминание о регулярных платежах:*\n"]
        for r, when in fired:
            note = f" — _{r['note']}_" if r.get("note") else ""
            sym = CURRENCY_SYMBOLS.get(r.get("currency","UAH"), "₴")
            lines.append(f"💳 *{r['name']}* — {fmt(r['amount'])} {sym}, оплата *{when}* ({r['day']}-е число){note}")
        await context.bot.send_message(chat_id=CHAT_ID, text="\n".join(lines), parse_mode="Markdown")

# ── ПОДСТРАХОВКА ОТ ОБРЫВОВ СЕТИ ──────────────────────────────────────────────
async def resync_to_sheets(context: ContextTypes.DEFAULT_TYPE):
    """Раз в 20 минут сверяем, что всё активное в памяти реально есть в таблице,
    и дозаписываем то, что могло не сохраниться из-за оборвавшейся сети."""
    try:
        sheet_ids = {str(r.get("ID")) for r in _debts_sheet().get_all_records()}
        for did, d in list(debts.items()):
            if did not in sheet_ids:
                logger.warning(f"resync: долг {did} ({d['name']}) отсутствует в таблице — дозаписываю")
                save_debt(did, d["name"], d["amounts"], d["date"], d.get("note",""), d.get("interest",0), log=False)
    except Exception as e:
        logger.error(f"resync(долги): {e}")
    try:
        sheet_ids = {str(r.get("ID")) for r in _recurring_sheet().get_all_records()}
        for rid, r in list(recurring.items()):
            if rid not in sheet_ids:
                logger.warning(f"resync: регулярный платёж {rid} ({r['name']}) отсутствует в таблице — дозаписываю")
                save_recurring_to_sheet(rid, r["name"], r["amount"], r["day"], r.get("note",""), r.get("currency","UAH"))
    except Exception as e:
        logger.error(f"resync(регулярные платежи): {e}")
    try:
        sheet_ids = {str(r.get("ID")) for r in _recurring_debts_sheet().get_all_records()}
        for rid, r in list(recurring_debts.items()):
            if rid not in sheet_ids:
                logger.warning(f"resync: регулярный долг {rid} ({r['name']}) отсутствует в таблице — дозаписываю")
                save_recurring_debt_to_sheet(rid, r["name"], r["amount"], r["day"], r.get("currency","UAH"), r.get("note",""))
    except Exception as e:
        logger.error(f"resync(регулярные долги): {e}")

# ── GROQ / LLM ───────────────────────────────────────────────────────────────
def transcribe(path: str) -> str:
    with open(path, "rb") as f:
        return groq_client.audio.transcriptions.create(
            model="whisper-large-v3", file=f, language="ru").text

def _llm(messages: list, max_tokens=500, temperature=0.0, reasoning_effort=None) -> str:
    """gpt-oss — reasoning-модель: она тратит часть max_tokens на внутренние
    рассуждения ДО того, как написать финальный ответ. При небольшом max_tokens
    и чуть более неоднозначной фразе рассуждения иногда съедают весь лимит,
    и модель возвращает ПУСТОЙ content → JSON парсинг падает, а бот отвечает
    «не понял», хотя фраза была нормальной (напр. «Меньшов отдал 450»).
    reasoning_effort="low" срезает лишние раздумья для простых команд бота."""
    kwargs = dict(model="openai/gpt-oss-120b", messages=messages,
                  max_tokens=max_tokens, temperature=temperature)
    if reasoning_effort:
        kwargs["reasoning_effort"] = reasoning_effort
    try:
        r = groq_client.chat.completions.create(**kwargs)
    except TypeError:
        kwargs.pop("reasoning_effort", None)
        r = groq_client.chat.completions.create(**kwargs)
    return (r.choices[0].message.content or "").strip()

def _extract_json(raw: str, bracket="[") -> str:
    close = "]" if bracket == "[" else "}"
    raw = raw.replace("```json","").replace("```","").strip()
    s = raw.find(bracket)
    if s == -1: return raw
    depth = 0
    for i, ch in enumerate(raw[s:], start=s):
        if ch == bracket: depth += 1
        elif ch == close:
            depth -= 1
            if depth == 0: return raw[s:i+1]
    return raw[s:]

async def ai_answer(user_message: str) -> str:
    """Лёгкий ответ на вопросы про долги/регулярные платежи — без общей бухгалтерии."""
    debts_info = ", ".join(f"{d['name']}: {format_amounts(d['amounts']).replace('*','')}" for d in debts.values()) or "нет"
    recdebts_info = ", ".join(f"{r['name']}: {fmt(r['amount'])}{CURRENCY_SYMBOLS.get(r.get('currency','UAH'),'₴')}/мес ({r['day']}-го)" for r in recurring_debts.values()) or "нет"
    recurring_info = ", ".join(f"{r['name']}: {fmt(r['amount'])}₴/мес ({r['day']}-го)" for r in recurring.values()) or "нет"
    system = (
        "Ты — короткий помощник по личным долгам и регулярным платежам. "
        "Отвечай кратко, без вступлений, на языке вопроса (рус/укр).\n"
        f"ДОЛГИ (мне должны): {debts_info}\n"
        f"РЕГУЛЯРНЫЕ ДОЛГИ (мне должны каждый месяц): {recdebts_info}\n"
        f"РЕГУЛЯРНЫЕ ПЛАТЕЖИ (я плачу каждый месяц): {recurring_info}\n"
        "Если вопрос не про долги, регулярные платежи или курс валют — вежливо скажи, "
        "что умеешь помогать только с этим."
    )
    try:
        return _llm([{"role":"system","content":system},{"role":"user","content":user_message}],
                    max_tokens=400, temperature=0.3)
    except Exception as e:
        logger.error(f"ai_answer: {e}")
        return "❌ Не удалось ответить, попробуй ещё раз."

# ── НАПОМИНАНИЯ О ДОЛГАХ ──────────────────────────────────────────────────────
async def send_debt_reminder(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data or {}
    did = data.get("debt_id")
    cid = data.get("chat_id") or CHAT_ID
    if not did or did not in debts or not cid: return
    d = debts[did]
    ams = d.get("amounts",[])
    interest = d.get("interest", 0)
    now = datetime.now(LOCAL_TZ)
    days_ago = 0
    try:
        days_ago = (now - datetime.strptime(d["date"], "%d.%m.%Y").replace(tzinfo=LOCAL_TZ)).days
    except: pass
    interest_line = ""
    if interest and days_ago > 0:
        total_now = 0.0
        principal_total = 0.0
        sym = CURRENCY_SYMBOLS.get(ams[0].get("currency","UAH"),"₴") if ams else "₴"
        for a in ams:
            t, _ = calc_debt_with_interest(float(a["amount"]), interest, days_ago)
            total_now += t
            principal_total += float(a["amount"])
        accrued = total_now - principal_total
        interest_line = f"\n📈 С процентами: *{fmt(total_now)} {sym}* (+{fmt(accrued)} {sym})"
    kb = inline_kb([[("✅ Вернули","paid_"+did),("⏰ Напомнить ещё","remind_"+did)]])
    await context.bot.send_message(
        chat_id=cid,
        text=(f"⏰ *Напоминание о долге*\n\n"
              f"👤 *{d['name']}* должен тебе {format_amounts(ams)}\n"
              f"📅 Дата выдачи: {d['date']} ({days_ago} дн. назад)"
              f"{interest_line}"),
        parse_mode="Markdown", reply_markup=kb)
    sched = get_setting(f"debt_schedule_{did}")
    if sched and context.job_queue:
        _schedule_debt_reminder(context.job_queue, did, cid, sched)

def _parse_debt_schedule(text: str) -> dict | None:
    t = text.lower()
    wd_map = {
        "понедельник":0,"пн":0,"monday":0,
        "вторник":1,"вт":1,"tuesday":1,
        "среду":2,"среда":2,"ср":2,"wednesday":2,
        "четверг":3,"чт":3,"thursday":3,
        "пятницу":4,"пятница":4,"пт":4,"friday":4,
        "субботу":5,"суббота":5,"сб":5,"saturday":5,
        "воскресенье":6,"вс":6,"sunday":6,
    }
    for word, wd in wd_map.items():
        if word in t:
            return {"type": "weekday", "weekday": wd}
    nums = re.findall(r"\b(\d{1,2})[-\s]?(?:го|е|ого)?\b", t)
    if len(nums) >= 2:
        days = [int(n) for n in nums if 1 <= int(n) <= 31]
        if len(days) >= 2:
            return {"type": "monthdays", "days": sorted(set(days))}
    if len(nums) == 1:
        d = int(nums[0])
        if 1 <= d <= 31:
            return {"type": "monthdays", "days": [d]}
    return None

def _schedule_debt_reminder(job_queue, did: str, chat_id, sched_str: str):
    try:
        sched = json.loads(sched_str) if isinstance(sched_str, str) else sched_str
    except:
        return
    for job in job_queue.get_jobs_by_name(f"debt_{did}"):
        job.schedule_removal()
    now = datetime.now(LOCAL_TZ)
    remind_time = dtime(9, 0, tzinfo=LOCAL_TZ)
    stype = sched.get("type")
    if stype == "weekday":
        wd = sched["weekday"]
        tg_day = (wd + 1) % 7
        job_queue.run_daily(send_debt_reminder, time=remind_time,
            days=(tg_day,), data={"debt_id":did,"chat_id":chat_id},
            name=f"debt_{did}")
    elif stype == "monthdays":
        days = sched.get("days", [])
        for day in days:
            try:
                next_dt = now.replace(day=day, hour=9, minute=0, second=0, microsecond=0)
                if next_dt <= now:
                    nm = (now.replace(day=1) + timedelta(days=32)).replace(day=1)
                    next_dt = nm.replace(day=min(day, 28), hour=9, minute=0, second=0, microsecond=0)
                job_queue.run_once(send_debt_reminder,
                    when=next_dt - now,
                    data={"debt_id":did,"chat_id":chat_id},
                    name=f"debt_{did}")
            except ValueError:
                pass
    elif stype == "interval":
        interval_days = sched.get("days", 14)
        _arm_debt_reminder(job_queue, did, chat_id, timedelta(days=interval_days))

def _sched_label(sched_str: str) -> str:
    try:
        sched = json.loads(sched_str) if isinstance(sched_str, str) else sched_str
    except:
        return sched_str or "каждые 2 недели"
    stype = sched.get("type")
    wd_names = ["понедельник","вторник","среду","четверг","пятницу","субботу","воскресенье"]
    if stype == "weekday":
        return f"каждую {wd_names[sched['weekday']]}"
    elif stype == "monthdays":
        days = sched.get("days",[])
        return "каждое " + " и ".join(f"{d}-е" for d in days) + " число"
    elif stype == "interval":
        d = sched.get("days",14)
        return DAYS_LABELS.get(d, f"каждые {d} дней")
    return "каждые 2 недели"

def restore_debt_reminders(job_queue):
    """Восстанавливает напоминания после рестарта бота.
    - У расписаний типа "каждую среду" / "1 и 15 числа" дата всегда пересчитывается
      от текущего календаря — рестарт им не вредит.
    - У обычного интервала (в т.ч. дефолтного, без явного расписания) — раньше
      каждый рестарт откладывал напоминание на полный интервал заново. Теперь
      используем сохранённое АБСОЛЮТНОЕ время срабатывания: если оно уже прошло
      (пока бот был выключен) — напомним почти сразу, а не молчим ещё N дней."""
    if not CHAT_ID or not job_queue: return
    now = datetime.now(LOCAL_TZ)
    restored_sched = 0
    restored_timer = 0
    for did in debts:
        sched_str = get_setting(f"debt_schedule_{did}")
        sched = None
        if sched_str:
            try: sched = json.loads(sched_str)
            except Exception: sched = None
        if sched and sched.get("type") in ("weekday", "monthdays"):
            try:
                _schedule_debt_reminder(job_queue, did, CHAT_ID, sched_str)
                restored_sched += 1
                continue
            except Exception as e:
                logger.error(f"restore_debt_reminder {did}: {e}")
                continue
        # interval-расписание (включая дефолтное без явного расписания)
        due_str = get_setting(f"debt_reminder_due_{did}")
        remaining = None
        if due_str:
            try:
                due = datetime.fromisoformat(due_str)
                remaining = due - now
            except Exception:
                remaining = None
        if remaining is None:
            remaining = get_reminder_interval(CHAT_ID)
        if remaining.total_seconds() < 30:
            remaining = timedelta(seconds=30)  # срок уже настал, пока бот был выключен — напомним почти сразу
        _arm_debt_reminder(job_queue, did, CHAT_ID, remaining)
        restored_timer += 1
    logger.info(f"restore_debt_reminders: по расписанию {restored_sched}, по таймеру {restored_timer}")

# ── КЛАВИАТУРЫ ───────────────────────────────────────────────────────────────
def _build_main_kb() -> ReplyKeyboardMarkup:
    rows = [
        [KeyboardButton("💸 Долги"), KeyboardButton("🔁 Регулярные долги")],
        [KeyboardButton("🔄 Регулярные платежи"), KeyboardButton("💱 Курс валют")],
    ]
    if WEBAPP_URL:
        rows.append([KeyboardButton("📊 Дашборд", web_app=WebAppInfo(url=WEBAPP_URL))])
    # is_persistent — клавиатура не сворачивается и не пропадает после ответов бота
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Дал Саше 500 / Саша вернул 200")

MAIN_KB = _build_main_kb()

BOT_COMMANDS = [
    BotCommand("start", "Главное меню и кнопки"),
    BotCommand("debts", "Кто мне должен"),
    BotCommand("recdebts", "Регулярные долги"),
    BotCommand("recurring", "Регулярные платежи"),
    BotCommand("rates", "Курс валют"),
    BotCommand("reminder", "Интервал напоминаний"),
]

def _is_owner(update: Update) -> bool:
    """Бот личный: отвечаем только владельцу (CHAT_ID). Если CHAT_ID не задан — пускаем всех."""
    if OWNER_ID is None: return True
    chat = update.effective_chat
    return bool(chat and chat.id == OWNER_ID)

def inline_kb(buttons: list[list]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t,d in row] for row in buttons])

REMINDER_KB = inline_kb([
    [("1 день","reminder_1"),("3 дня","reminder_3")],
    [("1 неделю","reminder_7"),("2 недели","reminder_14")],
    [("3 недели","reminder_21"),("1 месяц","reminder_30")],
])

# ── HANDLERS ─────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _settings.clear()
    load_settings()
    debts.clear(); debt_counter[0] = 0; load_debts()
    recurring.clear(); _recurring_counter[0] = 0; load_recurring()
    recurring_debts.clear(); _recurring_debts_counter[0] = 0; load_recurring_debts()
    await update.message.reply_text(
        "👋 Привет! Я слежу за долгами и регулярными платежами.\n\n"
        "Просто пиши как обычно:\n"
        "💸 «Дал Саше 500» — запишу что Саша должен тебе\n"
        "✅ «Саша вернул 500» — закрою/уменьшу долг\n"
        "🔁 «Саня должен скидывать 2000 каждый месяц 5го» — регулярный долг\n"
        "🔄 «Учёба каждый месяц 24го 3000» — регулярный платёж (напомню за день)\n"
        "💶 Можно в кронах, евро и долларах: «Квартира каждый месяц 5го 15000 крон»\n"
        "💱 «100 баксов в гривны» — конвертирую по курсу НБУ\n\n"
        "_Понимаю русский и украинский_ 🧠",
        parse_mode="Markdown", reply_markup=MAIN_KB)

async def cmd_debts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await build_debts_msg()
    if debts:
        kb = inline_kb([[("✅ Отметить погашенным","show_debts")]])
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=MAIN_KB)

async def cmd_recdebts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = build_recurring_debts_msg()
    if recurring_debts:
        kb = inline_kb([[("🗑 Удалить регулярный долг","recdebt_del_menu")]])
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=MAIN_KB)

async def cmd_recurring(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = build_recurring_msg()
    if recurring:
        kb = inline_kb([[("🗑 Удалить платёж","recur_del_menu")]])
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=MAIN_KB)

async def cmd_rates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Запрашиваю курс...")
    msg = await build_rates_msg()
    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=MAIN_KB)

async def cmd_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cur = reminder_label(update.effective_chat.id)
    await update.message.reply_text(
        f"⏰ *Напоминания о долгах (по умолчанию)*\n\nТекущий интервал: *{cur}*\n\nВыбери:",
        parse_mode="Markdown", reply_markup=REMINDER_KB)

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("🎙 Распознаю...")
    try:
        file = await context.bot.get_file(update.message.voice.file_id)
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            await file.download_to_drive(tmp.name); path = tmp.name
        text = transcribe(path)
        os.unlink(path)
        await update.message.reply_text(f"📝 Распознал: _{text}_", parse_mode="Markdown", reply_markup=MAIN_KB)
        await process(update, context, text)
    except Exception as e:
        logger.error(f"voice: {e}")
        await update.message.reply_text("❌ Не удалось распознать. Попробуй ещё раз.", reply_markup=MAIN_KB)

async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    chat_id = update.effective_chat.id

    routes = {
        "💸 Долги": cmd_debts,
        "🔁 Регулярные долги": cmd_recdebts,
        "🔄 Регулярные платежи": cmd_recurring,
        "💱 Курс валют": cmd_rates,
    }
    if text in routes: await routes[text](update, context); return

    # ── ввод своих чисел месяца для напоминания о долге ─────────────────────
    if "debt_custom_sched_id" in context.user_data:
        did = context.user_data.pop("debt_custom_sched_id")
        nums = re.findall(r"\b(\d{1,2})\b", text)
        days_list = sorted(set(int(n) for n in nums if 1 <= int(n) <= 31))
        if days_list and did in debts:
            sched = {"type":"monthdays","days":days_list}
            sched_str = json.dumps(sched, ensure_ascii=False)
            save_setting(f"debt_schedule_{did}", sched_str)
            if context.job_queue:
                _schedule_debt_reminder(context.job_queue, did, chat_id, sched_str)
            label = _sched_label(sched_str)
            await update.message.reply_text(
                f"✅ Буду напоминать о *{debts[did]['name']}* — *{label}* 🔔",
                parse_mode="Markdown", reply_markup=MAIN_KB); return
        await update.message.reply_text("🤔 Не понял числа. Напиши например: `1 и 24`",
                                        parse_mode="Markdown", reply_markup=MAIN_KB); return

    # ── ввод своего процента по долгу ────────────────────────────────────────
    if "debt_rate_id" in context.user_data:
        did = context.user_data.pop("debt_rate_id")
        try:
            raw = text.strip().replace(",",".")
            is_annual = bool(re.search(r"год|annual|year|%\s*год", raw, re.IGNORECASE))
            rate_raw = float(re.sub(r"[^\d.]", "", raw))
            rate = round(rate_raw / 12, 2) if is_annual else rate_raw
            if 0 < rate <= 100 and did in debts:
                debts[did]["interest"] = rate
                update_debt_interest(did, rate)
                annual_note = f" _(годовых {rate_raw}% ÷ 12)_" if is_annual else ""
                await update.message.reply_text(
                    f"✅ *{debts[did]['name']}* — установлен *{rate}%/мес*{annual_note}\n"
                    f"_Буду считать сумму на каждый день_",
                    parse_mode="Markdown", reply_markup=MAIN_KB); return
        except (ValueError, TypeError):
            pass
        await update.message.reply_text("🤔 Не понял процент. Введи число, например: `2.5`",
                                        parse_mode="Markdown", reply_markup=MAIN_KB); return

    # ── частичное погашение долга ────────────────────────────────────────────
    if "partial_debt_id" in context.user_data:
        did = context.user_data.get("partial_debt_id")
        idx = context.user_data.get("partial_amt_idx", 0)
        try:
            amount = float(text.strip().replace(",",".").replace(" ",""))
            if amount > 0 and did in debts:
                ex_ams = list(debts[did].get("amounts",[]))
                if idx < len(ex_ams):
                    ea = ex_ams[idx]
                    sym = CURRENCY_SYMBOLS.get(ea.get("currency","UAH"),"₴")
                    new_val = float(ea["amount"]) - amount
                    d = debts[did]
                    if new_val <= 0:
                        ex_ams = [a for i,a in enumerate(ex_ams) if i != idx]
                        msg = f"✅ *{d['name']}* вернул *{fmt(amount)} {sym}*\n💰 Этот долг закрыт"
                    else:
                        ea["amount"] = new_val
                        msg = f"✅ *{d['name']}* вернул *{fmt(amount)} {sym}*\n📊 Остаток: *{fmt(new_val)} {sym}*"
                    ok = True
                    if not ex_ams:
                        debts.pop(did); ok = mark_paid(did, d["name"])
                        msg += "\n\n🎉 *Долг полностью закрыт!*"
                    else:
                        debts[did]["amounts"] = ex_ams
                        ok = update_debt_amounts(did, ex_ams)
                    if not ok:
                        msg += "\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
                    del context.user_data["partial_debt_id"]
                    context.user_data.pop("partial_amt_idx", None)
                    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=MAIN_KB)
                    return
        except (ValueError, TypeError):
            pass
        del context.user_data["partial_debt_id"]
        context.user_data.pop("partial_amt_idx", None)

    await process(update, context, text)

# ── REGEX-РОУТЕР ──────────────────────────────────────────────────────────────
def _parse_recurring_phrase(t: str):
    """Достаёт (день_месяца, сумма) из фразы вида '... каждый месяц 5-го ... 2000 ...'
    НЕЗАВИСИМО от того, в каком порядке в предложении идут день и сумма —
    старый вариант ломался на любой перестановке слов и путал день с суммой."""
    day_m = re.search(r"кажд\w*\s+мес\w*\s+(\d{1,2})[-\s]?(?:го|е|ого|числа)?", t, re.IGNORECASE) \
         or re.search(r"(\d{1,2})[-\s]?(?:го|ого)?\s+числ\w*\s+кажд\w*\s+мес\w*", t, re.IGNORECASE)
    if not day_m: return None, None
    day = int(day_m.group(1))
    if not 1 <= day <= 31: return None, None
    day_start, day_end = day_m.span(1)
    amount = None
    for am in re.finditer(r"(\d[\d\s.,]*)\s*(?:(к|тыс)\b)?\s*(?:₴|грн|гривень|гривен)?", t, re.IGNORECASE):
        a_start, a_end = am.span(1)
        if a_start < day_end and a_end > day_start:
            continue  # это и есть число дня месяца — не считаем его суммой
        raw = am.group(1).strip().replace(" ", "").replace(",", ".")
        if not raw or raw == ".": continue
        mult = 1000 if (am.group(2) and am.group(2).lower() in ("к","тыс")) else 1
        try:
            val = float(raw) * mult
        except ValueError:
            continue
        if val > 0:
            amount = val
            break
    return day, amount

def _regex_route(text: str) -> list | None:
    t = text.strip()

    # Напоминание о долге с расписанием — "напоминай о долге Саши каждую среду"
    m_remind = re.search(
        r"напомин\w+\s+(?:мне\s+)?(?:о\s+)?долг\w*\s+([А-ЯЁа-яёіїєa-zA-Z][А-ЯЁа-яёіїєa-zA-Z\s]{0,30}?)\s+"
        r"(каждую?\s+\w+|\d+\s+и\s+\d+\s+числ\w*|\d+[-\s]?го\s+и\s+\d+[-\s]?го|\d{1,2}\s+числ\w*|каждые?\s+\d+\s*\w*)",
        t, re.IGNORECASE
    )
    if m_remind:
        name_hint = m_remind.group(1).strip().rstrip("аяоуьий").strip().capitalize()
        sched_text = m_remind.group(2).strip()
        found_name = name_hint
        for d in debts.values():
            dname = d["name"].lower()
            hint_low = name_hint.lower()
            if len(hint_low) >= 3 and (dname.startswith(hint_low[:3]) or hint_low.startswith(dname[:3])):
                found_name = d["name"]; break
            if hint_low in dname or dname in hint_low:
                found_name = d["name"]; break
        return [{"action":"debt_remind_schedule","name":found_name,"schedule_text":sched_text}]

    # Возврат долга — "Имя [все] вернул/отдал [все] [сумма] [валюта]".
    # Раньше это целиком отдавалось ИИ, а reasoning-модель на простых фразах
    # вроде "Имя отдал 100 крон" иногда даже при temperature=0 отвечала
    # то debt_return, то question, то пустым массивом — возврат долга
    # ловил себя нестабильно. Детерминированный разбор частого случая убирает
    # эту нестабильность; всё более сложное (без имени в начале фразы,
    # с контекстом "ещё" и т.п.) по-прежнему идёт через ИИ.
    if not re.match(r"^\s*я\s+", t, re.IGNORECASE):
        m_return = re.match(
            r"^([А-ЯЁа-яёіїєA-Za-z][а-яёіїєa-zA-Z]{1,20})\s+"
            r"(?:(все|всё)\s+)?"
            r"(?:вернул|вернула|повернув|повернула|віддав|віддала|отдал|отдала)\s*"
            r"(все|всё)?\s*"
            r"(\d[\d\s.,]*)?\s*"
            r"(грн\w*|гривень|гривен|₴|uah|долар\w*|доллар\w*|бакс\w*|usd|\$|євро\w*|евро\w*|eur|€|крон\w*|kč|czk)?",
            t, re.IGNORECASE
        )
        if m_return:
            name = m_return.group(1).strip().capitalize()
            all_flag = bool(m_return.group(2) or m_return.group(3))
            action = {"action":"debt_return","name":name}
            if m_return.group(4) and not all_flag:
                raw = m_return.group(4).strip().replace(" ", "").replace(",", ".")
                try:
                    amt = float(raw)
                    if amt > 0:
                        action["amount"] = amt
                        action["currency"] = _detect_currency(t)
                except ValueError:
                    pass
            return [action]

    is_debtish = re.search(r"должен|винен|повинен", t, re.IGNORECASE) and \
                 re.search(r"скид[ыи]ва|присыла|пересыла|переводит|отправля|надсила", t, re.IGNORECASE)
    is_recurring_phrase = re.search(r"кажд\w*\s+мес\w*", t, re.IGNORECASE)

    # Регулярный ДОЛГ — "Саня должен скидывать/присылать 2000 каждый месяц 5го"
    # (в любом порядке слов: день и сумма ищутся независимо друг от друга)
    if is_debtish and is_recurring_phrase:
        day, amount = _parse_recurring_phrase(t)
        # Имя — это слово ПЕРЕД "должен/винен/повинен", а не первое слово фразы:
        # раньше брали первое слово безусловно, и любое вступление ("напомни",
        # "добавь" и т.п.) перед именем записывалось в таблицу как имя должника.
        name_m = re.search(r"([А-ЯЁа-яёіїєA-Za-z]{2,20})\s+(?:должен|винен|повинен)", t, re.IGNORECASE)
        currency = _detect_currency(t)
        if day and amount and name_m:
            name = name_m.group(1).strip().capitalize()
            return [{"action":"recurring_debt_new","name":name,"amount":amount,"day":day,"currency":currency,"note":""}]
        return None  # похоже на регулярный долг, но не разобрали — пусть решает ИИ

    # Регулярный ПЛАТЁЖ — "учёба каждый месяц 24го 3000" (я плачу, не мне должны)
    if is_recurring_phrase and not is_debtish:
        day, amount = _parse_recurring_phrase(t)
        if day and amount:
            name_m = re.match(r"^(.+?)\s+кажд\w*\s+мес\w*", t, re.IGNORECASE)
            name = name_m.group(1).strip().capitalize() if name_m else "Платёж"
            return [{"action":"recurring_new","name":name,"amount":amount,"day":day,"note":""}]

    return None

# ── LLM-РОУТЕР ───────────────────────────────────────────────────────────────
ROUTER_SYSTEM = """Бот учёта долгов и регулярных платежей. Верни ТОЛЬКО JSON {{"actions":[...]}}.

ДЕЙСТВИЯ:
debt_new: {{"action":"debt_new","name":"N","amounts":[{{"amount":N,"currency":"UAH"}}],"note":"","interest":0}}
debt_add: {{"action":"debt_add","name":"N","amount":N,"currency":"UAH"}}
debt_return: {{"action":"debt_return","name":"N","amount":N,"currency":"UAH"}}
debt_remind: {{"action":"debt_remind","name":"N","minutes":N}}
debt_remind_schedule: {{"action":"debt_remind_schedule","name":"N","schedule_text":"каждую среду"}}
recurring_new: {{"action":"recurring_new","name":"N","amount":N,"day":N,"note":""}}
recurring_debt_new: {{"action":"recurring_debt_new","name":"N","amount":N,"day":N,"currency":"UAH","note":""}}
convert: {{"action":"convert","amount":N,"from_currency":"USD","to_currency":"UAH"}}
question: {{"action":"question","text":"T"}}

ДОЛГИ СЕЙЧАС: {debts} | КОНТЕКСТ: {context}

ПРАВИЛА ДОЛГОВ (КРИТИЧНО!):
- "дал/дав/позичив Имя сумму" → debt_new
- "дал в долг Имя сумму под X%" → debt_new с interest=X
- "Имя борг/долг сумма" → debt_new
- "Имя вернул/повернув/отдал(-а) [мне] сумму" → debt_return (даже без слова "мне" — если Имя ПОДЛЕЖАЩЕЕ, а не тот, кому дали)
- НЕ путать: "я отдал Имени сумму" (я — подлежащее) ≠ debt_return, это игнорируется
- ВАЖНО: если во фразе есть "каждый месяц" — это НИКОГДА не debt_new/debt_add,
  это всегда recurring_new или recurring_debt_new (см. ниже)

ПРАВИЛА РЕГУЛЯРНЫХ ПЛАТЕЖЕЙ (я плачу, напомнить за день):
- "учёба/курс/абонемент каждый месяц Nго СУММА" → recurring_new

ПРАВИЛА РЕГУЛЯРНЫХ ДОЛГОВ (мне должны каждый месяц):
- "Имя должен/скидывает/присылает мне СУММА каждый месяц Nго" (в любом порядке слов) → recurring_debt_new
- Отличие от recurring_new: тут человек ДОЛЖЕН мне, а не я плачу за что-то
- "day" = число месяца (1-31) из "каждый месяц N-го/числа", "amount" = отдельное
  число из фразы — это два РАЗНЫХ числа, не путай их местами

ДРУГИЕ ПРАВИЛА:
- "3к"=3000 | рус/укр одинаково
- несколько команд→все в массиве
- суммы с USD/EUR/крони/CZK → currency="USD"/"EUR"/"CZK"
- "крон"/"крони"/"чеських крон"/"kč"/"czk" → currency="CZK"
- регулярный долг тоже может быть в валюте — если есть "долар"/"євро"/"крон" → currency соответствующая, иначе "UAH"
- вопрос не про долги/платежи/курс → question
{{"actions": [...]}}"""

async def route_message(text: str, chat_id, conv_ctx: dict) -> list:
    debts_info = ", ".join(f"{d['name']}: {format_amounts(d['amounts']).replace('*','')}" for d in list(debts.values())[:8]) or "нет"
    last_msgs = conv_ctx.get("last_messages",[])
    ctx_info = (f"имя: {conv_ctx.get('last_name','нет')}, "
                f"действие: {conv_ctx.get('last_action','нет')}, "
                f"последние: {'; '.join(last_msgs[-3:]) if last_msgs else 'нет'}")

    system = ROUTER_SYSTEM.format(context=ctx_info, debts=debts_info)

    messages = [
        {"role":"system","content":system},
        {"role":"user","content":"дал Саше 500"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_new","name":"Саша","amounts":[{"amount":500,"currency":"UAH"}],"note":""}]}'},
        {"role":"user","content":"дал папе 55000 долларов"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_new","name":"Папа","amounts":[{"amount":55000,"currency":"USD"}],"note":""}]}'},
        {"role":"user","content":"папа долг + 55000 доларів"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_add","name":"Папа","amount":55000,"currency":"USD"}]}'},
        {"role":"user","content":"Саша вернул 300"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_return","name":"Саша","amount":300,"currency":"UAH"}]}'},
        {"role":"user","content":"папа вернул 1000 долларов"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_return","name":"Папа","amount":1000,"currency":"USD"}]}'},
        {"role":"user","content":"Меньшов отдал 450"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_return","name":"Меньшов","amount":450,"currency":"UAH"}]}'},
        {"role":"user","content":"100 баксів в гривні"},
        {"role":"assistant","content":'{"actions":[{"action":"convert","amount":100,"from_currency":"USD","to_currency":"UAH"}]}'},
        {"role":"user","content":"дав Марку 2000 крон"},
        {"role":"assistant","content":'{"actions":[{"action":"debt_new","name":"Марк","amounts":[{"amount":2000,"currency":"CZK"}],"note":""}]}'},
        {"role":"user","content":"Игорь должен присылать мне каждый месяц 15-го по 3000"},
        {"role":"assistant","content":'{"actions":[{"action":"recurring_debt_new","name":"Игорь","amount":3000,"day":15,"currency":"UAH","note":""}]}'},
        {"role":"user","content":"Марк должен каждый месяц 10-го присылать 500 крон"},
        {"role":"assistant","content":'{"actions":[{"action":"recurring_debt_new","name":"Марк","amount":500,"day":10,"currency":"CZK","note":""}]}'},
        {"role":"user","content":"добавь регулярный платёж Спортзал 1200 3-го числа"},
        {"role":"assistant","content":'{"actions":[{"action":"recurring_new","name":"Спортзал","amount":1200,"day":3,"note":""}]}'},
        {"role":"user","content":"сколько мне всего должны?"},
        {"role":"assistant","content":'{"actions":[{"action":"question","text":"сколько мне всего должны?"}]}'},
        {"role":"user","content":text},
    ]
    try:
        raw = _llm(messages, max_tokens=900, temperature=0.0, reasoning_effort="low")
        if not raw:
            logger.warning("route_message: пустой ответ модели, пробую ещё раз с большим лимитом")
            raw = _llm(messages, max_tokens=1500, temperature=0.0, reasoning_effort="low")
        raw = _extract_json(raw, "{")
        result = json.loads(raw)
        actions = result.get("actions",[result])
        return actions if isinstance(actions, list) else [actions]
    except Exception as e:
        logger.error(f"route_message error: {e} | raw: {raw if 'raw' in dir() else '?'}")
        return [{"action":"unknown"}]

async def execute_action(route: dict, update, context, chat_id: int, text: str, conv_ctx: dict) -> str | None:
    action = route.get("action","unknown")

    if action == "debt_new":
        name = str(route.get("name","")).strip().capitalize()
        ams = route.get("amounts",[])
        if not ams:
            amt = route.get("amount")
            cur = route.get("currency","UAH")
            if amt: ams = [{"amount":float(amt),"currency":cur}]
        if not name or not ams: return "🤔 Не понял кому и сколько."
        detected_cur = _detect_currency(text)
        if detected_cur != "UAH":
            for a in ams:
                if a.get("currency","UAH") == "UAH":
                    a["currency"] = detected_cur
        interest = float(route.get("interest", 0) or 0)
        if not interest:
            m_interest = re.search(r"под\s+(\d+(?:[.,]\d+)?)\s*%", text, re.IGNORECASE)
            if m_interest:
                interest = float(m_interest.group(1).replace(",","."))
        existing = next((k for k,d in debts.items() if name.lower() in d["name"].lower()), None)
        if existing:
            ex_ams = debts[existing].get("amounts",[])
            for na in ams:
                cur = na.get("currency","UAH")
                found = next((a for a in ex_ams if a.get("currency","UAH")==cur), None)
                if found: found["amount"] = float(found["amount"]) + float(na["amount"])
                else: ex_ams.append(na)
            debts[existing]["amounts"] = ex_ams
            if interest: debts[existing]["interest"] = interest
            ok = update_debt_amounts(existing, ex_ams)
            set_ctx(chat_id, last_name=name, last_action="debt_add")
            warn = "" if ok else "\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
            return f"➕ *{name}* — долг обновлён\n💰 Итого: {format_amounts(ex_ams)}{warn}"
        note = route.get("note","")
        debt_counter[0] += 1
        did = str(debt_counter[0])
        date_str = datetime.now(LOCAL_TZ).strftime("%d.%m.%Y")
        debts[did] = {"name":name,"amounts":ams,"date":date_str,"note":note,"interest":interest}
        _debt_new_ok = save_debt(did, name, ams, date_str, note, interest)
        _arm_debt_reminder(context.job_queue, did, chat_id, get_reminder_interval(chat_id))
        set_ctx(chat_id, last_name=name, last_action="debt_new")
        note_str = f"\n📝 {note}" if note else ""
        interest_str = f"\n📈 Процент: *{interest}% в месяц*" if interest else ""

        if not interest and update is not None:
            main_cur = ams[0].get("currency","UAH") if ams else "UAH"
            try:
                credit_rates = await fetch_credit_rates()
                rates_info = credit_rates.get(main_cur, credit_rates["UAH"])
                mmin = rates_info["monthly_min"]; mmax = rates_info["monthly_max"]; sym = rates_info["label"]
                opt_low = round(mmin, 1); opt_mid = round((mmin + mmax) / 2, 1); opt_high = round(mmax, 1)
            except:
                sym = CURRENCY_SYMBOLS.get(main_cur, "₴")
                opt_low, opt_mid, opt_high = (2.0, 2.5, 3.0) if main_cur == "UAH" else (0.7, 1.0, 1.2)
                mmin, mmax = (opt_low, opt_high)
            warn_str = "" if _debt_new_ok else "\n\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
            base_msg = (f"💸 *Записал долг!*\n\n👤 *{name}* должен тебе:\n"
                        f"💰 {format_amounts(ams)}{note_str}{warn_str}\n\n"
                        f"📈 *Добавить процент?*\n"
                        f"_Средние ставки по кредитам в {sym}: {mmin}–{mmax}%/мес_")
            kb = inline_kb([
                [(f"📈 {opt_low}%/мес", f"debt_rate_{did}_{opt_low}"),
                 (f"📈 {opt_mid}%/мес", f"debt_rate_{did}_{opt_mid}"),
                 (f"📈 {opt_high}%/мес", f"debt_rate_{did}_{opt_high}")],
                [(f"✍️ Свой %", f"debt_rate_{did}_custom"),
                 (f"🚫 Без процента", f"debt_rate_{did}_0")],
            ])
            await update.message.reply_text(base_msg, parse_mode="Markdown", reply_markup=kb)
            await asyncio.sleep(0)
            return None

        warn_str = "" if _debt_new_ok else "\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
        return (f"💸 *Записал долг!*\n\n👤 *{name}* должен тебе:\n💰 {format_amounts(ams)}{note_str}{interest_str}{warn_str}\n\n"
                f"_«ещё 500» — добавит к долгу_\n⏰ Напомню через {reminder_label(chat_id)}.")

    elif action == "debt_add":
        name = str(route.get("name", conv_ctx.get("last_name",""))).strip().capitalize()
        amount = float(str(route.get("amount",0)).replace(",","."))
        currency = route.get("currency","UAH")
        detected_cur = _detect_currency(text)
        if detected_cur != "UAH" and currency == "UAH":
            currency = detected_cur
        did = next((k for k,d in debts.items() if name.lower() in d["name"].lower()), None)
        if not did: return f"🤔 Не нашёл долга для *{name}*."
        ex_ams = debts[did].get("amounts",[])
        found = next((a for a in ex_ams if a.get("currency","UAH")==currency), None)
        if found: found["amount"] = float(found["amount"]) + amount
        else: ex_ams.append({"amount":amount,"currency":currency})
        debts[did]["amounts"] = ex_ams
        ok = update_debt_amounts(did, ex_ams)
        sym = CURRENCY_SYMBOLS.get(currency,"₴")
        set_ctx(chat_id, last_name=debts[did]["name"], last_action="debt_add")
        warn = "" if ok else "\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
        return f"➕ Добавил *{fmt(amount)} {sym}* к *{debts[did]['name']}*\n💰 Итого: {format_amounts(ex_ams)}{warn}"

    elif action == "debt_return":
        name = str(route.get("name", conv_ctx.get("last_name",""))).strip().capitalize()
        did = next((k for k,d in debts.items() if name.lower() in d["name"].lower()), None)
        if not did: return f"🤔 Не нашёл долга для *{name}*."
        d = debts[did]
        ret_amount = route.get("amount")
        currency = route.get("currency","UAH")
        detected_cur = _detect_currency(text)
        if detected_cur != "UAH" and currency == "UAH":
            currency = detected_cur
        ex_ams = list(d.get("amounts",[]))
        lines = [f"✅ *{d['name']}* вернул тебе:\n"]
        if ret_amount:
            for ea in ex_ams:
                if ea.get("currency","UAH") == currency:
                    new = float(ea["amount"]) - float(ret_amount)
                    sym = CURRENCY_SYMBOLS.get(currency,"₴")
                    if new <= 0:
                        ex_ams = [a for a in ex_ams if a.get("currency","UAH") != currency]
                        lines.append(f"💰 {sym}: долг закрыт")
                    else:
                        ea["amount"] = new
                        lines.append(f"💸 {sym}: вернул {fmt(ret_amount)} → остаток *{fmt(new)} {sym}*")
                    break
            else:
                if ex_ams:
                    ea = ex_ams[0]
                    new = float(ea["amount"]) - float(ret_amount)
                    sym = CURRENCY_SYMBOLS.get(ea.get("currency","UAH"),"₴")
                    if new <= 0:
                        ex_ams = []
                        lines.append(f"💰 {sym}: долг закрыт")
                    else:
                        ea["amount"] = new
                        lines.append(f"💸 {sym}: вернул {fmt(ret_amount)} → остаток *{fmt(new)} {sym}*")
        else:
            ex_ams = []
            lines.append("💰 Вернул всё!")
        if not ex_ams:
            debts.pop(did)
            ok = mark_paid(did, d["name"])
            lines.append("\n🎉 *Долг полностью закрыт!*")
        else:
            debts[did]["amounts"] = ex_ams
            ok = update_debt_amounts(did, ex_ams)
            lines.append(f"\n📊 Остаток: {format_amounts(ex_ams)}")
        if not ok:
            lines.append("⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._")
        set_ctx(chat_id, last_name=d["name"], last_action="debt_return")
        return "\n".join(lines)

    elif action == "debt_remind_schedule":
        name_raw = str(route.get("name", conv_ctx.get("last_name",""))).strip()
        sched_text = str(route.get("schedule_text", text))
        name_low = name_raw.lower()
        did = next((k for k,d in debts.items() if d["name"].lower() == name_low), None)
        if not did:
            did = next((k for k,d in debts.items() if name_low in d["name"].lower() or d["name"].lower() in name_low), None)
        if not did and len(name_low) >= 3:
            did = next((k for k,d in debts.items() if d["name"].lower().startswith(name_low[:3]) or name_low.startswith(d["name"].lower()[:3])), None)
        if not did and debts:
            did = list(debts.keys())[-1]
        if not did: return "🤔 Нет активных долгов."
        d = debts[did]
        sched = _parse_debt_schedule(sched_text)
        if not sched:
            m_days = re.search(r"(\d+)\s*(?:дн|день|недел\w*|week)", sched_text, re.IGNORECASE)
            if m_days:
                n = int(m_days.group(1))
                if "недел" in sched_text.lower() or "week" in sched_text.lower():
                    n *= 7
                sched = {"type":"interval","days":n}
            else:
                return f"🤔 Не понял расписание. Попробуй:\n• «каждую среду»\n• «1 и 24 числа»\n• «каждые 2 недели»"
        sched_str = json.dumps(sched, ensure_ascii=False)
        save_setting(f"debt_schedule_{did}", sched_str)
        if context.job_queue:
            _schedule_debt_reminder(context.job_queue, did, chat_id, sched_str)
        label = _sched_label(sched_str)
        set_ctx(chat_id, last_name=d["name"], last_action="debt_remind")
        return f"✅ Буду напоминать о долге *{d['name']}* — *{label}* 🔔"

    elif action == "debt_remind":
        name = str(route.get("name", conv_ctx.get("last_name",""))).strip().capitalize()
        minutes = float(route.get("minutes", route.get("hours",24)*60))
        did = next((k for k,d in debts.items() if name.lower() in d["name"].lower()), None) if name else None
        if not did and debts: did = list(debts.keys())[-1]
        if not did: return "🤔 Нет активных долгов."
        d = debts[did]
        _arm_debt_reminder(context.job_queue, did, chat_id, timedelta(minutes=minutes))
        if minutes < 60: label = f"{int(minutes)} минут"
        elif minutes == 60: label = "1 час"
        elif minutes < 1440: label = f"{int(minutes//60)} часов"
        elif minutes == 1440: label = "1 день"
        else: label = f"{int(minutes//1440)} дней"
        set_ctx(chat_id, last_name=d["name"], last_action="debt_remind")
        return f"⏰ Напомню о долге *{d['name']}* через *{label}*."

    elif action == "recurring_new":
        name = str(route.get("name","Платёж")).strip().capitalize()
        amount = float(str(route.get("amount",0)).replace(",","."))
        day = int(route.get("day", 1))
        note = str(route.get("note","") or "")
        if amount <= 0: return "🤔 Не понял сумму. Пример: «Учёба каждый месяц 24го 3000»"
        if not 1 <= day <= 31: return "🤔 Не понял день месяца."
        currency = str(route.get("currency") or "UAH").upper()
        detected_cur = _detect_currency(text)
        if detected_cur != "UAH" and currency == "UAH":
            currency = detected_cur
        _recurring_counter[0] += 1
        rid = str(_recurring_counter[0])
        recurring[rid] = {"name":name,"amount":amount,"day":day,"note":note,"currency":currency,"last_fired":""}
        ok = save_recurring_to_sheet(rid, name, amount, day, note, currency)
        warn = "" if ok else "\n\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
        return (f"🔄 *Регулярный платёж добавлен!*\n\n"
                f"💳 *{name}* — {fmt(amount)} {CURRENCY_SYMBOLS.get(currency,'₴')}\n"
                f"📅 Каждое *{day}-е* число{warn}\n\n"
                f"_Напомню за день до срока_")

    elif action == "recurring_debt_new":
        name = str(route.get("name","")).strip().capitalize()
        amount = float(str(route.get("amount",0)).replace(",","."))
        day = int(route.get("day", 1))
        note = str(route.get("note","") or "")
        currency = route.get("currency","UAH")
        detected_cur = _detect_currency(text)
        if detected_cur != "UAH" and currency == "UAH":
            currency = detected_cur
        if not name or amount <= 0:
            return "🤔 Не понял кому и сколько. Пример: «Саня должен скидывать 2000 каждый месяц 5го»"
        if not 1 <= day <= 31: return "🤔 Не понял день месяца."
        _recurring_debts_counter[0] += 1
        rid = str(_recurring_debts_counter[0])
        recurring_debts[rid] = {"name":name,"amount":amount,"day":day,"currency":currency,"note":note,"last_fired":""}
        ok = save_recurring_debt_to_sheet(rid, name, amount, day, currency, note)
        sym = CURRENCY_SYMBOLS.get(currency,"₴")
        warn = "" if ok else "\n\n⚠️ _Не удалось сразу записать в таблицу — попробую ещё раз автоматически._"
        return (f"🔁 *Регулярный долг добавлен!*\n\n"
                f"👤 *{name}* должен присылать *{fmt(amount)} {sym}* каждое *{day}-е* число{warn}\n\n"
                f"_Буду автоматически прибавлять этот долг каждый месяц, если {name} не скинул_")

    elif action == "convert":
        amount = float(str(route.get("amount", 0)).replace(",", "."))
        from_cur = route.get("from_currency", "USD").upper()
        to_cur = route.get("to_currency", "UAH").upper()

        t = text.lower()
        if re.search(r"\bв\s+(долар\w*|доллар\w*|бакс\w*|usd|\$)", t) and \
           not re.search(r"долар\w*|доллар\w*|бакс\w*|usd|\$", t.split("в")[0]):
            from_cur = "UAH"; to_cur = "USD"
        elif re.search(r"\bв\s+(євро\w*|евро\w*|eur\b|€)", t) and \
             not re.search(r"євро\w*|евро\w*|eur\b|€", t.split("в")[0]):
            from_cur = "UAH"; to_cur = "EUR"
        elif re.search(r"\bв\s+(крон\w*|kč|czk\b)", t) and \
             not re.search(r"крон\w*|kč|czk\b", t.split("в")[0]):
            from_cur = "UAH"; to_cur = "CZK"
        elif re.search(r"\bв\s+(гривн\w*|грн\b|₴|uah\b)", t):
            to_cur = "UAH"
            if from_cur == "UAH":
                if re.search(r"долар\w*|доллар\w*|бакс\w*|usd|\$", t): from_cur = "USD"
                elif re.search(r"євро\w*|евро\w*|eur\b|€", t): from_cur = "EUR"
                elif re.search(r"крон\w*|kč|czk\b", t): from_cur = "CZK"

        rates = await fetch_nbu_rates()
        if to_cur == "UAH":
            rate = rates.get(from_cur, 1.0)
            result = amount * rate
            from_sym = CURRENCY_SYMBOLS.get(from_cur, from_cur)
            return f"💱 *{fmt(amount)} {from_sym}* = *{fmt(result)} ₴*\n_(курс НБУ: {rate:.2f} ₴/{from_sym})_"
        elif from_cur == "UAH":
            rate = rates.get(to_cur, 1.0)
            if rate == 0: return "❌ Не удалось получить курс."
            result = amount / rate
            to_sym = CURRENCY_SYMBOLS.get(to_cur, to_cur)
            return f"💱 *{fmt(amount)} ₴* = *{result:.2f} {to_sym}*\n_(курс НБУ: {rate:.2f} ₴/{to_sym})_"
        else:
            rate_from = rates.get(from_cur, 1.0)
            rate_to = rates.get(to_cur, 1.0)
            uah = amount * rate_from
            result = uah / rate_to if rate_to else 0
            from_sym = CURRENCY_SYMBOLS.get(from_cur, from_cur)
            to_sym = CURRENCY_SYMBOLS.get(to_cur, to_cur)
            return f"💱 *{fmt(amount)} {from_sym}* = *{result:.2f} {to_sym}*\n_(через гривну по курсу НБУ)_"

    elif action == "question":
        q = route.get("text", text)
        return await ai_answer(q)

    return None

async def process(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    chat_id = update.effective_chat.id
    conv_ctx = get_ctx(chat_id)
    await update.message.reply_chat_action("typing")

    regex_actions = _regex_route(text)
    if regex_actions:
        logger.info(f"RegexRouter: '{text[:50]}' → {[a.get('action') for a in regex_actions]}")
        responses = []
        handled = False
        for route in regex_actions:
            try:
                result = await execute_action(route, update, context, chat_id, text, conv_ctx)
                if result: responses.append(result)
                handled = True
            except Exception as e:
                logger.error(f"regex execute_action {route.get('action')}: {e}")
        if responses:
            combined = "\n\n".join(responses)
            await update.message.reply_text(combined if len(combined) <= 4096 else responses[0], parse_mode="Markdown", reply_markup=MAIN_KB)
        if handled:
            return

    actions = await route_message(text, chat_id, conv_ctx)
    logger.info(f"Router: '{text[:50]}' → {[a.get('action') for a in actions]}")

    last_msgs = conv_ctx.get("last_messages",[])
    last_msgs.append(text[:100])
    set_ctx(chat_id, last_messages=last_msgs[-10:])

    responses = []
    llm_handled = False
    for route in actions:
        action_name = route.get("action","unknown")
        if action_name == "unknown": continue
        try:
            result = await execute_action(route, update, context, chat_id, text, conv_ctx)
            if result: responses.append(result)
            llm_handled = True
        except Exception as e:
            logger.error(f"execute_action {route.get('action')}: {e}")

    if responses:
        combined = "\n\n".join(responses)
        if len(combined) <= 4096:
            await update.message.reply_text(combined, parse_mode="Markdown", reply_markup=MAIN_KB)
        else:
            for r in responses: await update.message.reply_text(r, parse_mode="Markdown", reply_markup=MAIN_KB)
        return

    if llm_handled:
        return

    await update.message.reply_text(
        "🤔 Не понял. Попробуй:\n"
        "• *Долг:* «Дал Саше 500» (Саша должен тебе)\n"
        "• *Возврат:* «Саша вернул 500»\n"
        "• *Регулярный долг:* «Саня должен скидывать 2000 каждый месяц 5го»\n"
        "• *Регулярный платёж:* «Учёба каждый месяц 24го 3000»\n"
        "• *Курс:* «100 баксов в гривны»\n"
        "• *Вопрос:* «Сколько мне всего должны?»",
        parse_mode="Markdown", reply_markup=MAIN_KB)

# ── CALLBACK ─────────────────────────────────────────────────────────────────
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data
    chat_id = query.message.chat_id

    async def send(text, **kw):
        await context.bot.send_message(chat_id=chat_id, text=text, **kw)

    if data.startswith("reminder_"):
        days = int(data[9:])
        set_reminder_interval(chat_id, days)
        label = DAYS_LABELS.get(days, f"{days} дней")
        await query.edit_message_text(f"✅ Интервал установлен: *{label}*", parse_mode="Markdown"); return

    if data == "show_debts":
        if not debts: await query.edit_message_text("✅ Никто тебе не должен!"); return
        kb = []
        for did, d in debts.items():
            ams = d.get("amounts",[{"amount":d.get("amount",0),"currency":"UAH"}])
            amt = format_amounts(ams).replace("*","")
            kb.append([(f"👤 {d['name']} — {amt}", f"debt_menu_{did}")])
        kb.append([("← Назад","back")])
        await query.edit_message_text("Выбери долг:", reply_markup=inline_kb(kb)); return

    if data == "back":
        msg = await build_debts_msg()
        kb = inline_kb([[("✅ Отметить погашенным","show_debts")]]) if debts else None
        await query.edit_message_text(msg, parse_mode="Markdown", reply_markup=kb); return

    if data.startswith("debt_menu_"):
        did = data[10:]
        if did not in debts: await query.edit_message_text("Долг уже закрыт."); return
        d = debts[did]
        ams = d.get("amounts",[{"amount":d.get("amount",0),"currency":"UAH"}])
        cur_remind = get_setting(f"debt_reminder_{did}") or reminder_label(chat_id)
        note = f"\n📝 {d['note']}" if d.get("note") else ""
        kb = inline_kb([
            [("✅ Вернули полностью", f"paid_{did}")],
            [("💰 Частичное погашение", f"partial_{did}")],
            [(f"⏰ {cur_remind}", f"debt_remind_settings_{did}")],
            [("← Назад","show_debts")],
        ])
        await query.edit_message_text(
            f"👤 *{d['name']}* должен тебе — {format_amounts(ams)}{note}\n📅 {d['date']}\n\nЧто сделать?",
            parse_mode="Markdown", reply_markup=kb); return

    if data.startswith("debt_remind_settings_"):
        did = data[21:]
        if did not in debts: await query.edit_message_text("Долг уже закрыт."); return
        d = debts[did]
        cur_sched = get_setting(f"debt_schedule_{did}")
        cur_label = _sched_label(cur_sched) if cur_sched else reminder_label(chat_id)
        kb = inline_kb([
            [("1 день",f"dremind_{did}_1"),("3 дня",f"dremind_{did}_3")],
            [("1 неделю",f"dremind_{did}_7"),("2 недели",f"dremind_{did}_14")],
            [("1 месяц",f"dremind_{did}_30")],
            [("📅 Каждый пн",f"dremsched_{did}_weekday_0"),("📅 Каждую ср",f"dremsched_{did}_weekday_2"),("📅 Каждую пт",f"dremsched_{did}_weekday_4")],
            [("✍️ Свои числа месяца",f"dremsched_{did}_custom")],
            [("← Назад",f"debt_menu_{did}")],
        ])
        await query.edit_message_text(
            f"⏰ *Напоминание для {d['name']}*\n\nТекущее: *{cur_label}*\n\nВыбери интервал или день:",
            parse_mode="Markdown", reply_markup=kb); return

    if data.startswith("debt_rate_"):
        prefix = "debt_rate_"
        rest = data[len(prefix):]
        last_sep = rest.rfind("_")
        if last_sep == -1:
            await query.edit_message_text("🤔 Ошибка данных."); return
        did = rest[:last_sep]
        val_str = rest[last_sep+1:]
        if did not in debts:
            await query.edit_message_text("Долг уже закрыт."); return
        d = debts[did]
        if val_str == "custom":
            context.user_data["debt_rate_id"] = did
            await query.edit_message_text(
                f"✍️ Напиши процент для *{d['name']}*\n\n"
                f"Например: `2.5` = 2.5%/мес или `36` = 36%/год\n"
                f"_Если указываешь годовой — напиши, например, «36 год»_",
                parse_mode="Markdown"); return
        try: rate = float(val_str)
        except: rate = 0.0
        debts[did]["interest"] = rate
        update_debt_interest(did, rate)
        if rate > 0:
            ams = d.get("amounts", [])
            txt = (f"✅ *{d['name']}* — {format_amounts(ams)}\n"
                   f"📈 Процент: *{rate}%/мес* ({round(rate*12,1)}%/год) установлен\n"
                   f"_Сложный процент, считается каждый день_\n\n"
                   f"⏰ Напомню через {reminder_label(chat_id)}.")
        else:
            txt = (f"✅ *{d['name']}* — записан без процентов.\n"
                   f"⏰ Напомню через {reminder_label(chat_id)}.")
        await query.edit_message_text(txt, parse_mode="Markdown"); return

    if data.startswith("dremsched_"):
        parts = data.split("_")
        did = parts[1]
        mode = parts[2] if len(parts) > 2 else ""
        if did not in debts: await query.edit_message_text("Долг уже закрыт."); return
        d = debts[did]
        if mode == "custom":
            context.user_data["debt_custom_sched_id"] = did
            await query.edit_message_text(
                f"✍️ Напиши числа месяца для *{d['name']}*\n\nПример: `1 и 24` или `15`",
                parse_mode="Markdown"); return
        elif mode == "weekday":
            wd = int(parts[3]) if len(parts) > 3 else 0
            sched = {"type":"weekday","weekday":wd}
        else:
            await query.edit_message_text("🤔 Не понял."); return
        sched_str = json.dumps(sched, ensure_ascii=False)
        save_setting(f"debt_schedule_{did}", sched_str)
        if context.job_queue:
            _schedule_debt_reminder(context.job_queue, did, chat_id, sched_str)
        label = _sched_label(sched_str)
        await query.edit_message_text(f"✅ Буду напоминать о *{d['name']}* — *{label}* 🔔",
                                      parse_mode="Markdown"); return

    if data.startswith("dremind_"):
        parts = data.split("_")
        did, days = parts[1], int(parts[2])
        if did not in debts: await query.edit_message_text("Долг уже закрыт."); return
        d = debts[did]
        sched = {"type":"interval","days":days}
        sched_str = json.dumps(sched, ensure_ascii=False)
        save_setting(f"debt_schedule_{did}", sched_str)
        _arm_debt_reminder(context.job_queue, did, chat_id, timedelta(days=days))
        label = DAYS_LABELS.get(days, f"{days} дней")
        save_setting(f"debt_reminder_{did}", label)
        await query.edit_message_text(f"✅ Напомню о *{d['name']}* через *{label}*.", parse_mode="Markdown"); return

    if data.startswith("paid_"):
        did = data[5:]
        if did in debts:
            d = debts.pop(did); mark_paid(did, d["name"])
            ams = d.get("amounts",[{"amount":d.get("amount",0),"currency":"UAH"}])
            await query.edit_message_text(
                f"✅ *{d['name']}* вернул тебе {format_amounts(ams)}\n\n🎉 Долг закрыт!",
                parse_mode="Markdown")
        else:
            await query.edit_message_text("Долг уже закрыт."); return

    if data.startswith("partial_"):
        did = data[8:]
        if did not in debts: await query.edit_message_text("Долг уже закрыт."); return
        d = debts[did]
        ams = d.get("amounts",[{"amount":d.get("amount",0),"currency":"UAH"}])
        kb = []
        for i, a in enumerate(ams):
            sym = CURRENCY_SYMBOLS.get(a.get("currency","UAH"),"₴")
            kb.append([(f"💰 В {sym} (осталось {fmt(a['amount'])} {sym})", f"partialcur_{did}_{i}")])
        kb.append([(f"← Назад", f"debt_menu_{did}")])
        await query.edit_message_text("💰 Частичное погашение — выбери валюту:", reply_markup=inline_kb(kb)); return

    if data.startswith("partialcur_"):
        parts = data.split("_")
        did, idx = parts[1], int(parts[2])
        if did not in debts: await query.edit_message_text("Долг уже закрыт."); return
        ams = debts[did].get("amounts",[])
        if idx >= len(ams): return
        sym = CURRENCY_SYMBOLS.get(ams[idx].get("currency","UAH"),"₴")
        context.user_data["partial_debt_id"] = did
        context.user_data["partial_amt_idx"] = idx
        await query.edit_message_text(f"💰 Сколько вернули в {sym}?\n\nНапиши сумму в чат:", parse_mode="Markdown"); return

    if data.startswith("remind_"):
        did = data[7:]
        if did in debts:
            d = debts[did]
            _arm_debt_reminder(context.job_queue, did, chat_id, get_reminder_interval(chat_id))
            await query.edit_message_text(f"⏰ Напомню о *{d['name']}* через {reminder_label(chat_id)}.", parse_mode="Markdown"); return

    # ── Регулярные платежи ───────────────────────────────────────────────────
    if data == "recur_del_menu":
        if not recurring: await query.edit_message_text("🔄 Регулярных платежей нет."); return
        kb = [[(f"🗑 {v['name']} ({fmt(v['amount'])} ₴, {v['day']}-е)", f"recur_del_{k}")] for k,v in recurring.items()]
        await query.edit_message_text("Какой платёж удалить?", reply_markup=inline_kb(kb)); return

    if data.startswith("recur_del_"):
        rid = data[10:]
        if rid in recurring:
            r = recurring.pop(rid)
            delete_recurring_from_sheet(rid)
            await query.edit_message_text(f"🗑 Платёж *{r['name']}* удалён.", parse_mode="Markdown")
        return

    # ── Регулярные долги ──────────────────────────────────────────────────────
    if data == "recdebt_del_menu":
        if not recurring_debts: await query.edit_message_text("🔁 Регулярных долгов нет."); return
        kb = [[(f"🗑 {v['name']} ({fmt(v['amount'])} {CURRENCY_SYMBOLS.get(v.get('currency','UAH'),'₴')}, {v['day']}-е)", f"recdebt_del_{k}")] for k,v in recurring_debts.items()]
        await query.edit_message_text("Какой регулярный долг удалить?", reply_markup=inline_kb(kb)); return

    if data.startswith("recdebt_del_"):
        rid = data[12:]
        if rid in recurring_debts:
            r = recurring_debts.pop(rid)
            delete_recurring_debt_from_sheet(rid)
            await query.edit_message_text(f"🗑 Регулярный долг *{r['name']}* удалён.", parse_mode="Markdown")
        return


# ── MAIN ─────────────────────────────────────────────────────────────────────
# ═════════════════════════════════════════════════════════════════════════════
# ── MINI APP (дашборд внутри Telegram) ───────────────────────────────────────
# Работает в том же процессе, что и бот: aiohttp-сервер на $PORT (Railway сам
# задаёт PORT и выдаёт https-домен). Страница — webapp/index.html.
# Каждый запрос к /api подписан Telegram (initData) — проверяем подпись токеном
# бота и что открыл именно владелец (CHAT_ID). Чужой человек ничего не увидит.
# ═════════════════════════════════════════════════════════════════════════════
from aiohttp import web

WEBAPP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webapp")
WEBAPP_DEV = os.getenv("WEBAPP_DEV") == "1"   # только для теста в браузере на своём ПК
_app_ref = {"app": None}
_web_runner = {"runner": None}

def verify_init_data(init_data: str, max_age: int = 7 * 86400) -> dict | None:
    """Проверка подписи Telegram WebApp initData (core.telegram.org/bots/webapps)."""
    if not init_data or not TELEGRAM_TOKEN: return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    recv_hash = pairs.pop("hash", None)
    if not recv_hash: return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", TELEGRAM_TOKEN.encode(), hashlib.sha256).digest()
    calc = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calc, recv_hash): return None
    try:
        if time.time() - int(pairs.get("auth_date", "0")) > max_age: return None
        user = json.loads(pairs.get("user", "{}"))
    except (ValueError, TypeError):
        return None
    if OWNER_ID is not None and user.get("id") != OWNER_ID: return None
    return user

@web.middleware
async def _auth_mw(request, handler):
    if request.path.startswith("/api/"):
        ok = verify_init_data(request.headers.get("X-Telegram-Init-Data", ""))
        if not ok and WEBAPP_DEV and request.remote in ("127.0.0.1", "::1"):
            ok = {"id": OWNER_ID}
        if not ok:
            return web.json_response({"error": "unauthorized"}, status=401)
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    except Exception as e:
        logger.exception(f"webapp {request.path}: {e}")
        return web.json_response({"error": "server error"}, status=500)

def _days_since(date_str: str) -> int:
    try:
        return (datetime.now(LOCAL_TZ) - datetime.strptime(date_str, "%d.%m.%Y").replace(tzinfo=LOCAL_TZ)).days
    except Exception:
        return 0

def _debt_reminder_label(did: str) -> str:
    sched = get_setting(f"debt_schedule_{did}")
    if sched: return _sched_label(sched)
    due = get_setting(f"debt_reminder_due_{did}")
    if due:
        try: return "следующее " + datetime.fromisoformat(due).astimezone(LOCAL_TZ).strftime("%d.%m %H:%M")
        except Exception: pass
    return ""

async def _state_payload() -> dict:
    rates = await fetch_nbu_rates()
    def to_uah(amount, cur): return amount if cur == "UAH" else amount * rates.get(cur, 1.0)
    out_debts, by_cur, uah_total = [], {}, 0.0
    for did, d in debts.items():
        days = _days_since(d.get("date", ""))
        interest = float(d.get("interest", 0) or 0)
        ams, debt_uah = [], 0.0
        for a in d.get("amounts", []):
            principal = float(a["amount"]); cur = a.get("currency", "UAH")
            total, accrued = calc_debt_with_interest(principal, interest, days) if interest else (principal, 0.0)
            ams.append({"currency": cur, "amount": round(principal, 2),
                        "total": round(total, 2), "accrued": round(accrued, 2)})
            by_cur[cur] = by_cur.get(cur, 0.0) + total
            debt_uah += to_uah(total, cur)
        uah_total += debt_uah
        out_debts.append({"id": did, "name": d["name"], "date": d.get("date", ""), "days": days,
                          "note": d.get("note", "") or "", "interest": interest, "amounts": ams,
                          "uah": round(debt_uah, 2), "reminder": _debt_reminder_label(did)})
    out_debts.sort(key=lambda x: -x["uah"])
    def rec_list(src):
        return [{"id": rid, "name": r["name"], "amount": r["amount"], "currency": r.get("currency", "UAH"),
                 "day": r["day"], "note": r.get("note", ""), "last_fired": r.get("last_fired", "")}
                for rid, r in sorted(src.items(), key=lambda x: x[1]["day"])]
    return {
        "now": datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M"),
        "rates": {c: rates.get(c) for c in ("USD", "EUR", "CZK")},
        "debts": out_debts,
        "totals": {"by_currency": {k: round(v, 2) for k, v in by_cur.items()},
                   "uah": round(uah_total, 2),
                   "czk": round(uah_total / rates["CZK"], 2) if rates.get("CZK") else None,
                   "eur": round(uah_total / rates["EUR"], 2) if rates.get("EUR") else None},
        "recurring_debts": rec_list(recurring_debts),
        "recurring": rec_list(recurring),
        "reminder_default": reminder_label(OWNER_ID or CHAT_ID),
    }

def _num(v, field="сумма") -> float:
    try:
        x = float(str(v).replace(",", ".").replace(" ", ""))
    except (TypeError, ValueError):
        raise ValueError(f"не понял {field}")
    if x < 0: raise ValueError(f"{field} не может быть отрицательной")
    return x

def _cur(v) -> str:
    c = str(v or "UAH").upper()
    if c not in CURRENCY_SYMBOLS: raise ValueError("неизвестная валюта")
    return c

def _get_debt(request):
    did = request.match_info["did"]
    if did not in debts: raise web.HTTPNotFound(text=json.dumps({"error": "долг не найден"}),
                                                content_type="application/json")
    return did, debts[did]

async def _notify(text: str):
    """Короткое сообщение в чат, чтобы изменения из дашборда были видны и в истории чата."""
    app = _app_ref["app"]
    if app and CHAT_ID:
        try: await app.bot.send_message(chat_id=CHAT_ID, text=text, parse_mode="Markdown")
        except Exception as e: logger.warning(f"notify: {e}")

async def api_state(request):
    return web.json_response(await _state_payload())

async def api_history(request):
    rows = await asyncio.to_thread(load_history, 500)
    return web.json_response({"history": rows[::-1]})

async def api_debt_new(request):
    b = await request.json()
    name = str(b.get("name", "")).strip()
    if not name: raise ValueError("укажи имя")
    name = name[:1].upper() + name[1:]
    amount = _num(b.get("amount"))
    if amount <= 0: raise ValueError("сумма должна быть больше 0")
    cur = _cur(b.get("currency")); note = str(b.get("note", "") or "").strip()
    interest = _num(b.get("interest") or 0, "процент")
    existing = next((k for k, d in debts.items() if d["name"].lower() == name.lower()), None)
    if existing:
        ams = debts[existing]["amounts"]
        found = next((a for a in ams if a.get("currency", "UAH") == cur), None)
        if found: found["amount"] = float(found["amount"]) + amount
        else: ams.append({"amount": amount, "currency": cur})
        update_debt_amounts(existing, ams)
        if interest:
            debts[existing]["interest"] = interest; update_debt_interest(existing, interest)
        await _notify(f"📊 Дашборд: ➕ *{debts[existing]['name']}* +{fmt(amount)} {CURRENCY_SYMBOLS[cur]}")
    else:
        debt_counter[0] += 1; did = str(debt_counter[0])
        date_str = datetime.now(LOCAL_TZ).strftime("%d.%m.%Y")
        ams = [{"amount": amount, "currency": cur}]
        debts[did] = {"name": name, "amounts": ams, "date": date_str, "note": note, "interest": interest}
        save_debt(did, name, ams, date_str, note, interest)
        app = _app_ref["app"]
        if app and app.job_queue and CHAT_ID:
            _arm_debt_reminder(app.job_queue, did, CHAT_ID, get_reminder_interval(CHAT_ID))
        await _notify(f"📊 Дашборд: 💸 записал долг *{name}* — {fmt(amount)} {CURRENCY_SYMBOLS[cur]}")
    return web.json_response(await _state_payload())

async def api_debt_return(request):
    did, d = _get_debt(request); b = await request.json()
    ams = [dict(a) for a in d["amounts"]]
    if b.get("all"):
        ams = []
    else:
        amount = _num(b.get("amount")); cur = _cur(b.get("currency"))
        if amount <= 0: raise ValueError("сумма должна быть больше 0")
        found = next((a for a in ams if a.get("currency", "UAH") == cur), None)
        if not found: raise ValueError(f"у {d['name']} нет долга в {cur}")
        found["amount"] = round(float(found["amount"]) - amount, 2)
        ams = [a for a in ams if float(a["amount"]) > 0]
    if not ams:
        debts.pop(did); mark_paid(did, d["name"])
        for job in (_app_ref["app"].job_queue.get_jobs_by_name(f"debt_{did}") if _app_ref["app"] and _app_ref["app"].job_queue else []):
            job.schedule_removal()
        await _notify(f"📊 Дашборд: 🎉 *{d['name']}* — долг закрыт")
    else:
        d["amounts"] = ams; update_debt_amounts(did, ams)
        await _notify(f"📊 Дашборд: ✅ *{d['name']}* вернул часть, остаток {format_amounts(ams)}")
    return web.json_response(await _state_payload())

async def api_debt_edit(request):
    did, d = _get_debt(request); b = await request.json()
    if "name" in b:
        name = str(b["name"]).strip()
        if name and name != d["name"]:
            d["name"] = name; update_debt_field(did, "Кому", name)
    if "note" in b:
        note = str(b["note"] or "").strip()
        if note != (d.get("note") or ""):
            d["note"] = note; update_debt_field(did, "Примечание", note)
    if "date" in b:
        ds = str(b["date"]).strip()
        try: datetime.strptime(ds, "%d.%m.%Y")
        except ValueError: raise ValueError("дата в формате ДД.ММ.ГГГГ")
        if ds != d.get("date"):
            d["date"] = ds; update_debt_field(did, "Дата", ds)
    if "interest" in b:
        it = _num(b["interest"] or 0, "процент")
        if it > 100: raise ValueError("процент слишком большой")
        if it != float(d.get("interest", 0) or 0):
            d["interest"] = it; update_debt_interest(did, it)
    if "amounts" in b:
        new = []
        for a in b["amounts"] or []:
            amt = _num(a.get("amount")); cur = _cur(a.get("currency"))
            if amt > 0: new.append({"amount": amt, "currency": cur})
        if not new: raise ValueError("сумма не может быть пустой — используй «Закрыть»")
        if _amounts_by_cur(new) != _amounts_by_cur(d["amounts"]):
            d["amounts"] = new; update_debt_amounts(did, new, correction=True)
    return web.json_response(await _state_payload())

async def api_debt_remind(request):
    did, d = _get_debt(request); b = await request.json()
    days = int(_num(b.get("days"), "дни"))
    if not 1 <= days <= 365: raise ValueError("от 1 до 365 дней")
    app = _app_ref["app"]
    if not (app and app.job_queue): raise ValueError("планировщик не запущен")
    save_setting(f"debt_schedule_{did}", "")
    _settings.pop(f"debt_schedule_{did}", None)
    _arm_debt_reminder(app.job_queue, did, CHAT_ID, timedelta(days=days))
    return web.json_response(await _state_payload())

async def api_recurring_new(request):
    b = await request.json()
    name = str(b.get("name", "")).strip()
    amount = _num(b.get("amount")); day = int(_num(b.get("day"), "день"))
    cur = _cur(b.get("currency")); note = str(b.get("note", "") or "").strip()
    if not name or amount <= 0 or not 1 <= day <= 31: raise ValueError("заполни название, сумму и день 1–31")
    kind = request.match_info["kind"]
    if kind == "payments":
        _recurring_counter[0] += 1; rid = str(_recurring_counter[0])
        recurring[rid] = {"name": name, "amount": amount, "day": day, "note": note, "currency": cur, "last_fired": ""}
        save_recurring_to_sheet(rid, name, amount, day, note, cur)
    else:
        _recurring_debts_counter[0] += 1; rid = str(_recurring_debts_counter[0])
        recurring_debts[rid] = {"name": name, "amount": amount, "day": day, "currency": cur, "note": note, "last_fired": ""}
        save_recurring_debt_to_sheet(rid, name, amount, day, cur, note)
    return web.json_response(await _state_payload())

async def api_recurring_delete(request):
    kind = request.match_info["kind"]; rid = request.match_info["rid"]
    if kind == "payments":
        if rid in recurring: recurring.pop(rid); delete_recurring_from_sheet(rid)
    else:
        if rid in recurring_debts: recurring_debts.pop(rid); delete_recurring_debt_from_sheet(rid)
    return web.json_response(await _state_payload())

async def _index(request):
    path = os.path.join(WEBAPP_DIR, "index.html")
    if not os.path.exists(path): return web.Response(text="webapp/index.html не найден", status=404)
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

async def _health(request):
    return web.Response(text="ok")

def build_web_app() -> web.Application:
    wa = web.Application(middlewares=[_auth_mw])
    wa.router.add_get("/", _index)
    wa.router.add_get("/health", _health)
    wa.router.add_get("/api/state", api_state)
    wa.router.add_get("/api/history", api_history)
    wa.router.add_post("/api/debts", api_debt_new)
    wa.router.add_post("/api/debts/{did}/return", api_debt_return)
    wa.router.add_post("/api/debts/{did}/edit", api_debt_edit)
    wa.router.add_post("/api/debts/{did}/remind", api_debt_remind)
    wa.router.add_post("/api/recurring/{kind:payments|debts}", api_recurring_new)
    wa.router.add_delete("/api/recurring/{kind:payments|debts}/{rid}", api_recurring_delete)
    return wa

async def _post_init(app: Application):
    _app_ref["app"] = app
    try:
        await app.bot.set_my_commands(BOT_COMMANDS)
        if OWNER_ID:
            if WEBAPP_URL:
                await app.bot.set_chat_menu_button(chat_id=OWNER_ID, menu_button=MenuButtonWebApp(
                    text="📊 Дашборд", web_app=WebAppInfo(url=WEBAPP_URL)))
            else:
                await app.bot.set_chat_menu_button(chat_id=OWNER_ID, menu_button=MenuButtonCommands())
    except Exception as e:
        logger.warning(f"post_init: меню/команды не установлены: {e}")
    try:
        runner = web.AppRunner(build_web_app())
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", PORT).start()
        _web_runner["runner"] = runner
        logger.info(f"Mini App сервер слушает порт {PORT}" + (f" ({WEBAPP_URL})" if WEBAPP_URL else ""))
    except Exception as e:
        logger.error(f"Mini App сервер не запустился: {e}")

async def _post_shutdown(app: Application):
    if _web_runner["runner"]:
        await _web_runner["runner"].cleanup()

async def _owner_gate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Стоит первым в очереди: всё, что пришло не от владельца, дальше не идёт."""
    if not _is_owner(update):
        user = update.effective_user
        logger.warning(f"Чужой пользователь {user.id if user else '?'} — игнорирую")
        if update.callback_query:
            try: await update.callback_query.answer()
            except Exception: pass
        raise ApplicationHandlerStop

def main():
    app = (Application.builder().token(TELEGRAM_TOKEN)
           .post_init(_post_init).post_shutdown(_post_shutdown).build())

    # Доступ только владельцу — проверка раньше всех остальных обработчиков
    app.add_handler(TypeHandler(Update, _owner_gate), group=-1)

    for cmd, handler in [
        ("start",cmd_start),("debts",cmd_debts),("recdebts",cmd_recdebts),
        ("recurring",cmd_recurring),("rates",cmd_rates),("reminder",cmd_reminder),
    ]:
        app.add_handler(CommandHandler(cmd, handler))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    load_settings(); time.sleep(1)
    load_debts(); time.sleep(1)
    load_recurring(); time.sleep(1)
    load_recurring_debts()

    if CHAT_ID and app.job_queue:
        # Напоминание о регулярных платежах за день до срока
        app.job_queue.run_daily(remind_recurring_payments, time=dtime(10, 0, tzinfo=LOCAL_TZ), data={"chat_id": CHAT_ID})
        # Автоначисление регулярных долгов
        app.job_queue.run_daily(fire_recurring_debts, time=dtime(9, 10, tzinfo=LOCAL_TZ), data={"chat_id": CHAT_ID})
        # Дублируем проверку сразу при старте — важно для ноутбука, который может
        # быть выключен именно в момент срабатывания расписания
        app.job_queue.run_once(remind_recurring_payments, when=15, data={"chat_id": CHAT_ID})
        app.job_queue.run_once(fire_recurring_debts, when=20, data={"chat_id": CHAT_ID})
        # Подстраховка от обрывов сети
        app.job_queue.run_repeating(resync_to_sheets, interval=1200, first=60)
        # Восстановление персональных напоминаний о долгах
        restore_debt_reminders(app.job_queue)

    logger.info("Бот 'Долги и платежи' запущен! 🤖")
    app.run_polling()

if __name__ == "__main__":
    main()
