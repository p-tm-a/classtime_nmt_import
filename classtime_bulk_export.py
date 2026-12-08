"""
Classtime → масове завантаження вигрузок кількох сесій одночасно.

Один залогінений профіль Chrome (один context), під кожну сесію — окрема
вкладка. Не більше MAX_CONCURRENT_TABS вкладок одночасно; решта чекає своєї
черги (asyncio.Semaphore). Кожна вкладка закривається сама одразу після
власного завершення — не чекає на інші. Кожна сесія обробляється у власному
try/except: якщо одна впала, решта спокійно довантажуються.

Список сесій, які треба завантажити, задається одним рядком — або аргументом
командного рядка, або (якщо аргументів нема) звичайним input(). Приклади:

    "1 2 3"            → усі заняття (ДЗ і тест) модулів 1, 2 і 3
    "1.1"              → і ДЗ, і тест заняття 1.1 (що є в реєстрі)
    "1.1d"             → тільки ДЗ заняття 1.1
    "1.1t"             → тільки тест заняття 1.1
    "нмт"              → ВСІ тести НМТ, що є в реєстрі (nmt1, nmt2, ...)
    "нмт 1 2 3"        → тільки тести НМТ №1, №2, №3
    "nmt1 2 1.3d"      → nmt1, nmt2 (слово "нмт"/"nmt" перемикає режим для
                          наступних голих чисел, доки не зустрінеться слово
                          "модуль"), і окремо ДЗ заняття 1.3
    "претест"          → претест

Сам реєстр — окремий файл sessions.json поруч зі скриптом. Ключі — ЛАТИНИЦЕЮ
(щоб не було сюрпризів з кодуванням), формат "{модуль}.{заняття}d" / "...t",
плюс "pretest", "nmt1", "nmt2" тощо. Слова в запиті можна вводити як
кирилицею, так і латиницею — це лише зручність вводу, на сам файл не впливає.

Захисти від випадків, що вже траплялись:
  • Classtime у відповідях exportSession може віддати посилання на ЧУЖУ
    сесію (ту, яку саме експортує сусідня вкладка). Беремо лише посилання,
    в імені файлу якого є код саме цієї сесії; чужі ігноруємо й повідомляємо.
  • Назви сесій можуть містити символи, заборонені Windows у назвах файлів
    (напр. двокрапка). Такі символи замінюються на "_" — імпорту це не
    заважає, бо тип сесії він визначає за назвою всередині файлу.
  • Закриття окремої вкладки ≠ смерть Chrome. Якщо закрилась лише вкладка,
    а браузер живий — звичайна повторна спроба в новій вкладці; перезапуск
    Chrome — лише коли помер сам браузер.
  • Збої, коли вікно скрипта перекрите іншим вікном. Windows повідомляє
    Chrome, що вікно не видно, і той перестає малювати сторінку; Playwright
    перед кожним кліком чекає, поки сторінка "домалюється", — і не
    дочікується. Тому за замовчуванням Chrome працює БЕЗ вікна (HEADLESS):
    малювати нікому не заважає, а ви вільно користуєтесь комп'ютером.
"""

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote
from playwright.async_api import async_playwright

# ==================== НАЛАШТУВАННЯ (заміни під себе) ====================

# Тека з профілями Chrome, БЕЗ назви самого профілю
USER_DATA_DIR = r"C:\Users\Admin\PlaywrightProfile"

# Назва профілю (має бути залогінений у Classtime)
PROFILE_DIRECTORY = "Profile 7"

# Куди зберігати скачані файли (тека, синхронізована з Google Drive)
DOWNLOAD_DIR = Path(r"G:\Мій диск\Classtime_вхідні")

# Реєстр сесій — окремий файл поруч зі скриптом
SESSIONS_FILE = Path(__file__).parent / "sessions.json"

# Скільки вкладок можуть вантажитись одночасно
MAX_CONCURRENT_TABS = 4

# Якщо Chrome помирає ПОСЕРЕД роботи (закрився/впав цілком) — скільки разів
# скрипт сам його перезапускає й дозавантажує лише ті сесії, що не встигли.
# Повторні спроби всередині мертвого браузера марні, тому перезапуск — окремий рівень.
MAX_BROWSER_RESTARTS = 2
RESTART_DELAY_SECONDS = 5

# Який браузер і в якому режимі запускати (винесено, щоб можна було
# перевіряти логіку на іншому браузері без правки самого коду).
BROWSER_CHANNEL = "chrome"

# True — Chrome працює без вікна, у фоні: можна перемикатись на інші вікна,
# відкривати свій Chrome, згортати все — завантаження це не зачіпає.
# Профіль і вхід у Classtime ті самі, що й з вікном.
# False — з видимим вікном: лише щоб подивитись очима, що відбувається.
# У цьому режимі не перекривайте вікно скрипта повністю.
# Увійти в Classtime (якщо скрипт напише, що профіль вийшов з акаунта) —
# окремою командою «login», HEADLESS для цього міняти не треба.
HEADLESS = True

# Діагностика: що відбувається, коли Chrome помирає посеред роботи або
# закриваються окремі вкладки. Пише власний журнал Chrome у файл поруч із
# профілем; при несподіваній смерті браузера чи закритті вкладки скрипт
# покаже хронологію подій — тоді причину видно одразу в консолі.
# Після з'ясування можна вимкнути.
CHROME_DEBUG_LOG = True

# Скільки секунд після кліку "Excel" чекати посилання саме на цю сесію.
# Чужі посилання можуть прилітати першими, тож запас трохи більший, ніж був.
EXPORT_LINK_WAIT_SECONDS = 15

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


# ==================== ЗАХИСТ ВІД "ВІДНОВИТИ СТОРІНКИ?" ПІСЛЯ КРАШУ ====================

def clear_crash_flag(user_data_dir: str, profile_directory: str) -> None:
    """
    Коли Chrome закривається НЕправильно (крашиться, а не звичайне
    закриття), він пише в свій власний файл профілю "Preferences" позначку
    про аварійне завершення. Наступного разу Chrome сам показує спливаюче
    вікно "Відновити сторінки?" — і саме ВОНО блокує Playwright, бо скрипт
    очікує звичайну чисту сторінку, а отримує натомість це системне вікно.

    Ручний обхідний шлях (відновити вкладки → закрити нормально → знову
    запустити скрипт) якраз вручну скидає цю саму позначку. Робимо те
    саме автоматично, перед КОЖНИМ запуском — редагуємо сам файл
    Preferences напряму, до того, як Playwright відкриє Chrome.

    Якщо файл не знайдено (перший запуск узагалі) чи не вдалось
    прочитати/записати — не критично, просто пропускаємо: це лише
    профілактика, а не обов'язкова умова роботи скрипта.
    """
    prefs_path = Path(user_data_dir) / profile_directory / "Preferences"
    if not prefs_path.exists():
        return
    try:
        with open(prefs_path, "r", encoding="utf-8") as f:
            prefs = json.load(f)
        profile_section = prefs.setdefault("profile", {})
        profile_section["exit_type"] = "Normal"
        profile_section["exited_cleanly"] = True
        with open(prefs_path, "w", encoding="utf-8") as f:
            json.dump(prefs, f)
    except (OSError, json.JSONDecodeError) as e:
        print(f"(не вдалось зняти позначку аварійного завершення — не критично: {e})")


# ==================== РЕЄСТР СЕСІЙ ====================

def load_sessions() -> dict:
    if not SESSIONS_FILE.exists():
        raise FileNotFoundError(
            f"Не знайдено {SESSIONS_FILE} — створіть файл з реєстром сесій "
            f"(формат: {{\"pretest\": \"КОД\", \"1.1d\": \"КОД\", ...}})."
        )
    with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


# ==================== РОЗБІР ЗАПИТУ ====================

NMT_WORDS = {"нмт", "nmt"}
MODULE_RESET_WORDS = {"модуль", "модулі", "заняття", "module"}
PRETEST_WORDS = {"претест", "pretest"}

# "1.1", "1.1d", "1.1т" — модуль.заняття, опційно тип в кінці (d/д = ДЗ, t/т = тест)
LESSON_RE = re.compile(r"^(\d+)\.(\d+)([a-zа-яіїєґ]?)$", re.IGNORECASE)
# "нмт1" / "nmt1" — злите написання без пробілу
NMT_INLINE_RE = re.compile(r"^(нмт|nmt)(\d+)$", re.IGNORECASE)
BARE_NUM_RE = re.compile(r"^\d+$")


def _suffix_to_type(suffix: str):
    """'d'/'д' -> 'd' (ДЗ); 't'/'т' -> 't' (тест); '' -> None (обидва типи)."""
    s = suffix.lower()
    if s in ("d", "д"):
        return "d"
    if s in ("t", "т"):
        return "t"
    if s == "":
        return None
    return "invalid"


def _all_nmt_keys(sessions: dict) -> list:
    """Усі ключі виду nmtN з реєстру, відсортовані ЧИСЛОВО (nmt2 перед nmt10)."""
    found = []
    for key in sessions:
        m = re.match(r"^nmt(\d+)$", key)
        if m:
            found.append((int(m.group(1)), key))
    return [key for _, key in sorted(found)]


def _nmt_followed_by_numbers(tokens: list, idx: int) -> bool:
    """
    Чи йдуть після слова "нмт" (токен idx) конкретні номери НМТ — голі числа
    або злиті "nmt2" — раніше, ніж зустрінеться інше слово-режим чи кінець
    запиту. Якщо ні, "нмт" означає "усі тести НМТ".
    """
    for t in tokens[idx + 1:]:
        t = t.strip().lower()
        if t in NMT_WORDS or t in MODULE_RESET_WORDS:
            return False
        if BARE_NUM_RE.match(t) or NMT_INLINE_RE.match(t):
            return True
    return False


def resolve_request(raw_input: str, sessions: dict):
    """
    Розбирає рядок запиту в список конкретних сесій до завантаження.

    Повертає (resolved, unmatched):
      resolved  — список (label, code), без дублів за code
      unmatched — список рядків, які не вдалось зіставити з реєстром
                  (для явного попередження, а не мовчазного пропуску)
    """
    tokens = raw_input.strip().split()
    resolved = []
    unmatched = []
    seen_codes = set()
    mode = "module"  # "module" або "nmt" — перемикається словами-режимами

    def add(label):
        code = sessions.get(label)
        if code is None:
            unmatched.append(label)
            return False
        if code not in seen_codes:
            seen_codes.add(code)
            resolved.append((label, code))
        return True

    for idx, raw in enumerate(tokens):
        tok = raw.strip().lower()
        if not tok:
            continue

        if tok in NMT_WORDS:
            mode = "nmt"
            # "нмт" без номерів після нього = усі тести НМТ з реєстру.
            # "нмт 1 2" лишається як було: лише №1 і №2.
            if not _nmt_followed_by_numbers(tokens, idx):
                all_nmt = _all_nmt_keys(sessions)
                if not all_nmt:
                    unmatched.append("нмт (у реєстрі немає жодного тесту НМТ)")
                for key in all_nmt:
                    add(key)
            continue
        if tok in MODULE_RESET_WORDS:
            mode = "module"
            continue
        if tok in PRETEST_WORDS:
            add("pretest")
            continue

        m = NMT_INLINE_RE.match(tok)
        if m:
            add(f"nmt{m.group(2)}")
            continue

        m = LESSON_RE.match(tok)
        if m:
            module_num, lesson_num, suffix = m.groups()
            t = _suffix_to_type(suffix)
            if t == "invalid":
                unmatched.append(raw)
                continue
            base = f"{module_num}.{lesson_num}"
            keys = [base + t] if t else [base + "d", base + "t"]
            found_any = False
            for k in keys:
                if k in sessions:
                    found_any = True
                    add(k)
            if not found_any:
                unmatched.append(raw)
            continue

        if BARE_NUM_RE.match(tok):
            if mode == "nmt":
                add(f"nmt{tok}")
            else:
                prefix = f"{tok}."
                matches = sorted(k for k in sessions if k.startswith(prefix))
                if not matches:
                    unmatched.append(f"модуль {tok}")
                else:
                    for k in matches:
                        add(k)
            continue

        # нічого зі схем вище не підійшло
        unmatched.append(raw)

    return resolved, unmatched


# ==================== ПОСИЛАННЯ НА ЕКСПОРТ І НАЗВА ФАЙЛУ ====================

_EXPORT_URL_RE = re.compile(rb"https://export\.classtime\.com/[^\x00-\x1f\"]+")
# Ім'я файлу експорту Classtime: "2026-09-04-I2YPA7-Тест_1_1__....xlsx"
_FILE_CODE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-([A-Za-z0-9]+)-")
# Символи, заборонені Windows у назвах файлів (+ керівні символи)
_WIN_FORBIDDEN_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _pick_export_url(body: bytes, code: str):
    """
    Шукає у тілі відповіді exportSession посилання на файл САМЕ цієї сесії.

    Повертає (own_url, foreign_codes):
      own_url       — посилання, в імені файлу якого є "-{code}-", або None
      foreign_codes — множина кодів інших сесій, чиї посилання теж трапились
                      (для діагностики: так раніше вкладка тесту 1.2 зберегла
                      файл тесту 1.1 з сусідньої вкладки)
    """
    own = None
    foreign = set()
    needle = f"-{code.upper()}-"
    for m in _EXPORT_URL_RE.finditer(body):
        url = m.group(0).decode("utf-8", errors="replace")
        name = unquote(url.split("/")[-1])
        if needle in name.upper():
            if own is None:
                own = url
        else:
            fm = _FILE_CODE_RE.match(name)
            foreign.add(fm.group(1) if fm else name[:40])
    return own, foreign


def _safe_filename(name: str) -> str:
    """Замінює символи, які Windows не дозволяє в назвах файлів, на "_".
    Windows також не любить пробіли й крапки в кінці назви — прибираємо."""
    cleaned = _WIN_FORBIDDEN_RE.sub("_", name).rstrip(" .")
    return cleaned or "classtime_export.xlsx"


# ==================== ЕКСПОРТ ОДНІЄЇ СЕСІЇ (одна вкладка) ====================

# Скільки разів пробувати одну сесію, перш ніж здатись. 2 = одна спроба
# + один повтор при збої (нестабільне з'єднання, таймаут, закрита вкладка).
# Кожна спроба — своя, СВІЖА вкладка (стара сторінка могла зависнути в
# невизначеному стані після невдачі, тому не перевикористовуємо її).
MAX_ATTEMPTS_PER_SESSION = 2
RETRY_DELAY_SECONDS = 3

# Фрагменти тексту помилок Playwright, що означають "щось закрилось" —
# вкладка АБО весь браузер. Що саме, вирішує не текст помилки (він однаковий),
# а подія закриття всього браузера (_STATE["browser_dead"]).
_CLOSED_MARKERS = (
    "has been closed",              # "Target page, context or browser has been closed"
    "target closed",
    "browser has disconnected",
    "connection closed",
)

# Стан поточного запуску Chrome (скидається на початку кожного запуску).
_STATE = {
    "browser_dead": False,    # Chrome помер цілком (несподівано, не нами)
    "closing_by_us": False,   # скрипт сам закриває браузер наприкінці
    "tab_close_times": [],    # моменти, коли вкладку закрив НЕ скрипт
}

# Хронологія подій поточного запуску Chrome: (секунди від запуску, текст).
# Друкується лише коли щось закрилось несподівано.
_EVENTS: list = []
_LAUNCH_T0 = [0.0]


def _now() -> float:
    return time.monotonic() - _LAUNCH_T0[0]


def _note(text: str) -> None:
    _EVENTS.append((_now(), text))


def _chrome_log_tail(path, n: int = 10) -> list:
    """Останні n рядків власного журналу Chrome (порожній список, якщо файлу нема)."""
    try:
        data = Path(path).read_bytes()[-8000:].decode("utf-8", errors="replace")
    except OSError:
        return []
    return [l.strip() for l in data.splitlines() if l.strip()][-n:]


def _print_timeline(focus_times: list, extra_events: list, window: float = 8.0) -> None:
    """Події в межах ±window секунд від кожного цікавого моменту (смерть браузера,
    закриття вкладки) — щоб у хронології було видно, що відбувалось саме поруч."""
    timeline = sorted(_EVENTS + extra_events, key=lambda e: e[0])
    shown = [(t, text) for t, text in timeline
             if any(abs(t - c) <= window for c in focus_times)]
    print("  Хронологія (секунди від запуску Chrome):")
    for t, text in shown[-24:]:
        print(f"    {t:5.1f} с  {text}")


def _print_death_report(died_at: float, log_path) -> None:
    """Хронологія з міткою, КОЛИ саме закрився Chrome, + хвіст його власного журналу.
    Друкується вже після того, як усі сесії відзвітували, щоб у хронології були
    й кроки, які сесії встигли зробити біля самої смерті."""
    _print_timeline([died_at], [(died_at, "✖✖✖ CHROME ЗАКРИВСЯ ✖✖✖")])
    if CHROME_DEBUG_LOG:
        tail = _chrome_log_tail(log_path)
        if tail:
            print(f"  Хвіст журналу Chrome ({log_path}):")
            for line in tail:
                print("    " + line[:220])
        else:
            print(f"  (журнал Chrome порожній або недоступний: {log_path})")


def _print_tab_close_report(log_path) -> None:
    times = _STATE["tab_close_times"]
    print(f"\n⚠ За цей запуск Chrome вкладки закривались НЕ скриптом: {len(times)} раз(и). "
          f"Браузер при цьому працював.")
    _print_timeline(times, [])
    if CHROME_DEBUG_LOG:
        print(f"  Повний журнал Chrome за цей запуск: {log_path}")


_LOGIN_URL_MARKERS = ("login", "signin", "sign-in", "sign_in", "accounts.google.com")

LOGIN_HELP = ("схоже, профіль вийшов з акаунта Classtime: замість сесії відкрилась сторінка входу. "
              "Запустіть скрипт командою «login», увійдіть у Classtime у вікні, що відкриється, "
              "і закрийте його — після цього все запрацює як раніше")


def _looks_like_login(url: str) -> bool:
    u = (url or "").lower()
    return any(m in u for m in _LOGIN_URL_MARKERS)


class LoginRequired(RuntimeError):
    """Профіль не залогінений у Classtime — повторні спроби нічого не дадуть."""


def _is_closed_error(err) -> bool:
    text = str(err).lower()
    return any(marker in text for marker in _CLOSED_MARKERS)


def _short_error(err) -> str:
    """Перший змістовний рядок помилки. Playwright додає до тексту цілі
    сторінки службових логів (усі аргументи запуску Chrome тощо) — у консолі
    вони лише ховають суть."""
    for line in str(err).splitlines():
        if line.strip():
            return line.strip()
    return type(err).__name__ if err is not None else "невідома помилка"


async def _export_one_attempt(context, label: str, code: str) -> dict:
    """Одна спроба експорту однієї сесії, у власній вкладці. Кидає
    виняток при будь-якому збої (мережа, таймаут, не перехоплено
    посилання) — ретраї обробляються в export_one_session вище по стеку."""
    page = await context.new_page()
    closed_by_us = {"v": False}

    def on_page_close(*_):
        if closed_by_us["v"] or _STATE["closing_by_us"]:
            return
        _STATE["tab_close_times"].append(_now())
        _note(f"[{label}] ✖ вкладку закрито НЕ скриптом")

    def on_popup(popup):
        _note(f"[{label}] сторінка відкрила нову вкладку: {popup.url}")
        print(f"[{label}] (сторінка Classtime відкрила нову вкладку: {popup.url})")

    page.on("close", on_page_close)
    page.on("popup", on_popup)

    try:
        print(f"[{label}] відкриваю сесію {code}...")
        _note(f"[{label}] відкриваю сесію")
        await page.goto(f"https://www.classtime.com/sessions/{code}")

        export_url_holder = {}
        seen_foreign = set()

        async def handle_response(resp):
            if "exportSession" not in resp.url or "url" in export_url_holder:
                return
            try:
                body = await resp.body()
            except Exception:
                return  # тіло могло вже звільнитись — не критично, чекаємо наступну відповідь
            own_url, foreign = _pick_export_url(body, code)
            for fc in sorted(foreign - seen_foreign):
                seen_foreign.add(fc)
                print(f"[{label}] ↷ проігноровано посилання на чужу сесію ({fc})")
                _note(f"[{label}] проігноровано чуже посилання ({fc})")
            if own_url:
                export_url_holder["url"] = own_url

        page.on("response", handle_response)

        # НЕ чекаємо page.wait_for_load_state("networkidle") — сторінка
        # сесії тримає WebSocket/polling, мережа там не "замовкає"
        # ніколи. Чекаємо саме кнопку меню дій.
        actions_button = page.get_by_test_id("actions-buttons").get_by_role("button").filter(has_text=re.compile(r"^$"))
        try:
            await actions_button.wait_for(state="visible", timeout=60000)
        except Exception:
            # Без вікна сторінку входу не видно очима — кажемо про це прямо,
            # а не загальним "таймаут".
            if _looks_like_login(page.url):
                raise LoginRequired(LOGIN_HELP)
            raise
        await actions_button.click()
        await page.get_by_text("Excel", exact=True).click()
        _note(f"[{label}] клік Excel")

        for _ in range(EXPORT_LINK_WAIT_SECONDS * 2):
            if "url" in export_url_holder:
                break
            await asyncio.sleep(0.5)

        if "url" not in export_url_holder:
            # М'яку відмову перетворюємо на виняток, щоб її так само
            # підхопив ретрай-цикл — не перехопити посилання це майже
            # завжди тимчасова примха мережі/таймінгу, а не постійна проблема.
            extra = f" (траплялись лише чужі: {', '.join(sorted(seen_foreign))})" if seen_foreign else ""
            raise RuntimeError(f"не перехоплено посилання на експорт саме цієї сесії{extra}")

        file_url = export_url_holder["url"]
        _note(f"[{label}] посилання на файл отримано")
        dl_response = await page.request.get(file_url)
        if not dl_response.ok:
            raise RuntimeError(f"сервер віддав статус {dl_response.status} на запит файлу")
        filename = _safe_filename(unquote(file_url.split("/")[-1]))
        filepath = DOWNLOAD_DIR / filename
        filepath.write_bytes(await dl_response.body())
        print(f"[{label}] ✅ збережено: {filepath.name}")
        _note(f"[{label}] файл збережено")
        return {"label": label, "code": code, "status": "ok", "file": filepath.name}
    finally:
        closed_by_us["v"] = True
        _note(f"[{label}] закриваю вкладку")
        try:
            await page.close()
        except Exception:
            pass  # вкладка/браузер могли вже померти — не затираємо цим справжню помилку


async def export_one_session(context, label: str, code: str, semaphore: asyncio.Semaphore) -> dict:
    async with semaphore:
        if _STATE["browser_dead"]:
            # Сесія дочекалась черги вже після смерті браузера — навіть не пробуємо.
            return {"label": label, "code": code, "status": "error",
                    "reason": "Chrome закрився ще до початку цієї сесії", "browser_died": True}

        last_error = None
        for attempt in range(1, MAX_ATTEMPTS_PER_SESSION + 1):
            if attempt > 1:
                if _STATE["browser_dead"]:
                    break
                print(f"[{label}] повторна спроба {attempt}/{MAX_ATTEMPTS_PER_SESSION} (пауза {RETRY_DELAY_SECONDS}с)...")
                await asyncio.sleep(RETRY_DELAY_SECONDS)
            try:
                return await _export_one_attempt(context, label, code)
            except LoginRequired as e:
                # Повтор не допоможе — без входу в Classtime жодна сесія не завантажиться.
                print(f"[{label}] ❌ {e}")
                return {"label": label, "code": code, "status": "error",
                        "reason": "немає входу в Classtime", "browser_died": False, "login": True}
            except Exception as e:
                last_error = e
                print(f"[{label}] спроба {attempt}/{MAX_ATTEMPTS_PER_SESSION} невдала: {_short_error(e)}")
                if _is_closed_error(e):
                    # Текст помилки однаковий і для закритої вкладки, і для мертвого
                    # браузера. Даємо події закриття браузера секунду долетіти й
                    # лише тоді вирішуємо, що саме сталось.
                    await asyncio.sleep(1.0)
                    if _STATE["browser_dead"]:
                        break
                    if attempt < MAX_ATTEMPTS_PER_SESSION:
                        print(f"[{label}] ↻ закрилась лише вкладка, Chrome працює — пробую в новій вкладці")

        browser_died = _STATE["browser_dead"]
        if browser_died:
            print(f"[{label}] ⚠ Chrome закрився — сесія чекає перезапуску браузера")
        else:
            print(f"[{label}] ❌ усі {MAX_ATTEMPTS_PER_SESSION} спроби(а) невдалі")
        return {"label": label, "code": code, "status": "error",
                "reason": _short_error(last_error), "browser_died": browser_died}


# ==================== ГОЛОВНИЙ ЗАПУСК ====================

async def _run_batch(p, batch: list) -> list:
    """Один запуск Chrome: відкриває браузер, вантажить сесії з batch, гарантовано
    закриває браузер. Повертає список результатів (по одному на сесію).
    Якщо сам Chrome не запустився — повертає помилку для кожної сесії пакета
    з позначкою browser_died, щоб run() спробував запустити його ще раз."""
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_TABS)

    clear_crash_flag(USER_DATA_DIR, PROFILE_DIRECTORY)

    launch_args = [
        f"--profile-directory={PROFILE_DIRECTORY}",
        "--disable-session-crashed-bubble",  # ховає спливайку "Відновити сторінки?", якщо позначку краху не встигли зняти
    ]
    log_path = Path(USER_DATA_DIR) / "chrome_debug.log"
    if CHROME_DEBUG_LOG:
        try:
            log_path.unlink()  # свіжий журнал на кожен запуск — хвіст завжди стосується саме цього запуску
        except OSError:
            pass
        launch_args += ["--enable-logging", f"--log-file={log_path}", "--log-level=0"]

    try:
        context = await p.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=HEADLESS,
            channel=BROWSER_CHANNEL,
            # Власні завантаження Chrome заборонені: скрипт їх ніде не використовує
            # (файл береться окремим запитом нижче). А клік "Excel" у Classtime,
            # імовірно, сам ініціює завантаження в браузері — воно збігалось у часі
            # зі смертю Chrome, тож краще, щоб його взагалі не було.
            accept_downloads=False,
            args=launch_args,
        )
    except Exception as e:
        reason = f"не вдалось запустити Chrome: {_short_error(e)}"
        print(f"⚠ {reason}")
        return [{"label": l, "code": c, "status": "error", "reason": reason, "browser_died": True}
                for l, c in batch]

    started = time.monotonic()
    _LAUNCH_T0[0] = started
    _EVENTS.clear()
    _STATE["browser_dead"] = False
    _STATE["closing_by_us"] = False
    _STATE["tab_close_times"] = []
    died = {"at": None}

    def on_context_close(*_):
        # Спрацьовує і при нашому власному закритті — його ігноруємо; цікавить
        # лише НЕсподіване. Подробиці (хронологію, журнал Chrome) друкуємо
        # пізніше, у finally нижче, коли сесії вже відзвітували про невдачі.
        if _STATE["closing_by_us"]:
            return
        _STATE["browser_dead"] = True
        died["at"] = _now()
        print(f"⚠ Chrome неочікувано закрився через {died['at']:.0f} с після запуску")

    context.on("close", on_context_close)

    try:
        tasks = [export_one_session(context, label, code, semaphore) for label, code in batch]
        return await asyncio.gather(*tasks)
    finally:
        _STATE["closing_by_us"] = True
        if died["at"] is not None:
            _print_death_report(died["at"], log_path)
        elif _STATE["tab_close_times"]:
            _print_tab_close_report(log_path)
        try:
            await context.close()
        except Exception:
            pass  # браузер міг уже померти — закривати нічого


async def run(raw_input: str):
    sessions = load_sessions()
    resolved, unmatched = resolve_request(raw_input, sessions)

    if not resolved:
        print("Жодної сесії не розпізнано з реєстру.")
        if unmatched:
            print("⚠ Не знайдено в реєстрі:", ", ".join(f'"{u}"' for u in unmatched))
        return

    mode = "без вікна, у фоні" if HEADLESS else "з видимим вікном — не перекривайте його повністю"
    print(f"\nРежим Chrome: {mode}.")
    print(f"Буде завантажено {len(resolved)} сесій(ї), не більше {MAX_CONCURRENT_TABS} одночасно:")
    for label, code in resolved:
        print(f"  {label} → {code}")
    print()

    results_by_label = {}
    pending = list(resolved)

    async with async_playwright() as p:
        for launch_no in range(1 + MAX_BROWSER_RESTARTS):
            if launch_no > 0:
                names = ", ".join(l for l, _ in pending)
                print(f"\n↻ Перезапускаю Chrome ({launch_no}/{MAX_BROWSER_RESTARTS}) — дозавантажую лише невдалі: {names}")
                await asyncio.sleep(RESTART_DELAY_SECONDS)

            batch_results = await _run_batch(p, pending)
            for r in batch_results:
                results_by_label[r["label"]] = r

            # Перезапускаємо Chrome ЛИШЕ заради тих сесій, що впали через
            # смерть самого браузера. Звичайна невдача сесії (не перехопилось
            # посилання, закрилась вкладка тощо) вже отримала свої ретраї,
            # перезапуск їй не допоможе.
            pending = [(r["label"], r["code"]) for r in batch_results
                       if r["status"] == "error" and r.get("browser_died")]
            if not pending:
                break

    results = [results_by_label[label] for label, _ in resolved]

    ok = [r for r in results if r["status"] == "ok"]
    failed = [r for r in results if r["status"] == "error"]

    print("\n" + "=" * 44)
    print(f"Готово: {len(ok)} завантажено, {len(failed)} з помилкою (усього в запиті: {len(resolved)}).")
    if failed:
        for r in failed:
            print(f"  ✗ {r['label']} ({r['code']}): {r['reason']}")
        if any(r.get("login") for r in failed):
            print(f"\n  ⚠ {LOGIN_HELP}.")
    if unmatched:
        print(f"  ⚠ Не знайдено в реєстрі: {', '.join(unmatched)}")


# ==================== ВХІД У CLASSTIME (команда "login") ====================

async def open_for_login():
    """Відкриває Chrome з профілем скрипта у звичайному вікні на classtime.com
    і чекає, поки людина увійде й закриє вікно. Нічого не завантажує."""
    clear_crash_flag(USER_DATA_DIR, PROFILE_DIRECTORY)
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=False,
            channel=BROWSER_CHANNEL,
            args=[f"--profile-directory={PROFILE_DIRECTORY}", "--disable-session-crashed-bubble"],
        )
        closed = asyncio.Event()
        context.on("close", lambda *_: closed.set())
        page = context.pages[0] if context.pages else await context.new_page()
        try:
            await page.goto("https://www.classtime.com/")
        except Exception:
            pass  # вікно могли закрити одразу — не страшно
        print("Увійдіть у Classtime у вікні, що відкрилось, і просто закрийте це вікно.")
        await closed.wait()
    print("Готово. Тепер можна запускати завантаження як звичайно.")


# ==================== СПИСОК РЕЄСТРУ (команда "list") ====================

_LESSON_KEY_RE = re.compile(r"^(\d+)\.(\d+)([dt])$")
_NMT_KEY_RE = re.compile(r"^nmt(\d+)$")


def print_session_list(sessions: dict):
    """Друкує акуратний, згрупований список усіх сесій у реєстрі.
    Ключі, що починаються з "_" (типу "_legend"), — службові, не сесії,
    і в список не потрапляють."""
    modules = {}   # {номер_модуля: [ключі]}
    nmt_keys = []
    other_keys = []
    has_pretest = False

    for key in sessions:
        if key.startswith("_"):
            continue
        if key == "pretest":
            has_pretest = True
            continue
        m = _LESSON_KEY_RE.match(key)
        if m:
            module_num = int(m.group(1))
            modules.setdefault(module_num, []).append(key)
            continue
        if _NMT_KEY_RE.match(key):
            nmt_keys.append(key)
            continue
        other_keys.append(key)

    print("\n=== Реєстр сесій (sessions.json) ===\n")

    if has_pretest:
        print(f"  Претест: {sessions['pretest']}")
        print()

    if modules:
        for module_num in sorted(modules):
            keys_sorted = sorted(modules[module_num])
            print(f"  Модуль {module_num}: {', '.join(keys_sorted)}")
        print()

    if nmt_keys:
        nmt_sorted = sorted(nmt_keys, key=lambda k: int(_NMT_KEY_RE.match(k).group(1)))
        print(f"  НМТ: {', '.join(nmt_sorted)}")
        print()

    if other_keys:
        print(f"  Інше (нестандартний формат ключа): {', '.join(sorted(other_keys))}")
        print()

    total = sum(1 for k in sessions if not k.startswith("_"))
    print(f"Усього сесій у реєстрі: {total}\n")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        query = " ".join(sys.argv[1:])
    else:
        query = input('Які сесії завантажити? (напр. "1 2 нмт 1 2 1.3d"; "list" — побачити реєстр; '
                      '"login" — увійти в Classtime): ')

    if query.strip().lower() == "list":
        print_session_list(load_sessions())
        sys.exit(0)

    if query.strip().lower() in ("login", "логін", "вхід"):
        asyncio.run(open_for_login())
        sys.exit(0)

    asyncio.run(run(query))