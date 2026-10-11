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
HEADLESS = False

# Діагностика: що відбувається, коли Chrome помирає посеред роботи. Пише
# власний журнал Chrome у файл поруч із профілем; при несподіваній смерті
# скрипт покаже хронологію подій і хвіст цього журналу — тоді причину видно
# одразу в консолі, без ручного пошуку. Після з'ясування можна вимкнути.
CHROME_DEBUG_LOG = True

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


# ==================== ЕКСПОРТ ОДНІЄЇ СЕСІЇ (одна вкладка) ====================

# Скільки разів пробувати одну сесію, перш ніж здатись. 2 = одна спроба
# + один повтор при збої (нестабільне з'єднання, таймаут тощо). Кожна
# спроба — своя, СВІЖА вкладка (стара сторінка могла зависнути в
# невизначеному стані після невдачі, тому не перевикористовуємо її).
MAX_ATTEMPTS_PER_SESSION = 2
RETRY_DELAY_SECONDS = 3

# Фрагменти тексту помилок Playwright, що означають "помер сам браузер",
# а не "не вдалась ця конкретна сесія". Порівнюємо без урахування регістру.
_BROWSER_DEAD_MARKERS = (
    "has been closed",              # "Target page, context or browser has been closed"
    "target closed",
    "browser has disconnected",
    "connection closed",
    "не вдалось запустити chrome",  # наше власне повідомлення з _run_batch
)


# Хронологія подій поточного запуску Chrome: (секунди від запуску, текст).
# Нічого не друкується, поки все гаразд — показується лише коли Chrome помирає.
_EVENTS: list = []
_LAUNCH_T0 = [0.0]


def _note(text: str) -> None:
    _EVENTS.append((time.monotonic() - _LAUNCH_T0[0], text))


def _chrome_log_tail(path, n: int = 10) -> list:
    """Останні n рядків власного журналу Chrome (порожній список, якщо файлу нема)."""
    try:
        data = Path(path).read_bytes()[-8000:].decode("utf-8", errors="replace")
    except OSError:
        return []
    return [l.strip() for l in data.splitlines() if l.strip()][-n:]


def _print_death_report(died_at: float, log_path) -> None:
    """Хронологія подій з міткою, КОЛИ саме закрився Chrome, + хвіст його власного
    журналу. Друкується вже після того, як усі сесії відзвітували, щоб у хронології
    були й кроки, які сесії встигли зробити біля самої смерті."""
    timeline = sorted(_EVENTS + [(died_at, "✖✖✖ CHROME ЗАКРИВСЯ ✖✖✖")], key=lambda e: e[0])
    print("  Хронологія (секунди від запуску Chrome):")
    for t, text in timeline[-14:]:
        print(f"    {t:5.1f} с  {text}")
    if CHROME_DEBUG_LOG:
        tail = _chrome_log_tail(log_path)
        if tail:
            print(f"  Хвіст журналу Chrome ({log_path}):")
            for line in tail:
                print("    " + line[:220])
        else:
            print(f"  (журнал Chrome порожній або недоступний: {log_path})")


def _is_browser_dead_error(err) -> bool:
    text = str(err).lower()
    return any(marker in text for marker in _BROWSER_DEAD_MARKERS)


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
    try:
        print(f"[{label}] відкриваю сесію {code}...")
        _note(f"[{label}] відкриваю сесію")
        await page.goto(f"https://www.classtime.com/sessions/{code}")

        export_url_holder = {}

        async def handle_response(resp):
            if "exportSession" in resp.url:
                try:
                    body = await resp.body()
                    match = re.search(rb"https://export\.classtime\.com/[^\x00-\x1f\"]+", body)
                    if match:
                        export_url_holder["url"] = match.group(0).decode("utf-8")
                except Exception:
                    pass  # тіло могло вже звільнитись — не критично, спробуємо ще раз на наступній відповіді

        page.on("response", handle_response)

        # НЕ чекаємо page.wait_for_load_state("networkidle") — сторінка
        # сесії тримає WebSocket/polling, мережа там не "замовкає"
        # ніколи. Чекаємо саме кнопку меню дій.
        actions_button = page.get_by_test_id("actions-buttons").get_by_role("button").filter(has_text=re.compile(r"^$"))
        await actions_button.wait_for(state="visible", timeout=60000)
        await actions_button.click()
        await page.get_by_text("Excel", exact=True).click()

        for _ in range(20):
            if "url" in export_url_holder:
                break
            await asyncio.sleep(0.5)

        if "url" not in export_url_holder:
            # М'яка відмова перетворюємо на виняток, щоб її так само
            # підхопив ретрай-цикл — не перехопити посилання це майже
            # завжди тимчасова примха мережі/таймінгу, а не постійна проблема.
            raise RuntimeError("не перехоплено посилання на експорт exportSession")

        file_url = export_url_holder["url"]
        _note(f"[{label}] посилання на файл отримано")
        dl_response = await page.request.get(file_url)
        filename = unquote(file_url.split("/")[-1])
        filepath = DOWNLOAD_DIR / filename
        filepath.write_bytes(await dl_response.body())
        print(f"[{label}] ✅ збережено: {filepath.name}")
        _note(f"[{label}] файл збережено")
        return {"label": label, "code": code, "status": "ok", "file": filepath.name}
    finally:
        _note(f"[{label}] закриваю вкладку")
        try:
            await page.close()
        except Exception:
            pass  # вкладка/браузер могли вже померти — не затираємо цим справжню помилку


async def export_one_session(context, label: str, code: str, semaphore: asyncio.Semaphore) -> dict:
    async with semaphore:
        last_error = None
        browser_died = False
        for attempt in range(1, MAX_ATTEMPTS_PER_SESSION + 1):
            try:
                if attempt > 1:
                    print(f"[{label}] повторна спроба {attempt}/{MAX_ATTEMPTS_PER_SESSION} (пауза {RETRY_DELAY_SECONDS}с)...")
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                return await _export_one_attempt(context, label, code)
            except Exception as e:
                last_error = e
                print(f"[{label}] спроба {attempt}/{MAX_ATTEMPTS_PER_SESSION} невдала: {_short_error(e)}")
                if _is_browser_dead_error(e):
                    # Браузер помер цілком — нова вкладка в ньому неможлива,
                    # тож друга спроба тут марна. Передаємо нагору: run()
                    # перезапустить Chrome і дозавантажить цю сесію.
                    browser_died = True
                    break

        if browser_died:
            print(f"[{label}] ⚠ Chrome закрився — сесія чекає перезапуску браузера")
        else:
            print(f"[{label}] ❌ усі {MAX_ATTEMPTS_PER_SESSION} спроби(а) невдалі")
        return {"label": label, "code": code, "status": "error", "reason": _short_error(last_error)}


# ==================== ГОЛОВНИЙ ЗАПУСК ====================

async def _run_batch(p, batch: list) -> list:
    """Один запуск Chrome: відкриває браузер, вантажить сесії з batch, гарантовано
    закриває браузер. Повертає список результатів (по одному на сесію).
    Якщо сам Chrome не запустився — повертає помилку для кожної сесії пакета
    (з міткою, яку run() розпізнає як "браузер не працює", щоб спробувати ще раз)."""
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
        return [{"label": l, "code": c, "status": "error", "reason": reason} for l, c in batch]

    started = time.monotonic()
    _LAUNCH_T0[0] = started
    _EVENTS.clear()
    closing = {"by_us": False}
    died = {"at": None}

    def on_context_close(*_):
        # Спрацьовує і при нашому власному закритті — його ігноруємо; цікавить
        # лише НЕсподіване. Подробиці (хронологію, журнал Chrome) друкуємо
        # пізніше, у finally нижче, коли сесії вже відзвітували про невдачі.
        if closing["by_us"]:
            return
        died["at"] = time.monotonic() - started
        print(f"⚠ Chrome неочікувано закрився через {died['at']:.0f} с після запуску")

    context.on("close", on_context_close)

    try:
        tasks = [export_one_session(context, label, code, semaphore) for label, code in batch]
        return await asyncio.gather(*tasks)
    finally:
        closing["by_us"] = True
        if died["at"] is not None:
            _print_death_report(died["at"], log_path)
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

    print(f"\nБуде завантажено {len(resolved)} сесій(ї), не більше {MAX_CONCURRENT_TABS} одночасно:")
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
            # посилання тощо) вже отримала свої ретраї, перезапуск їй не допоможе.
            pending = [(r["label"], r["code"]) for r in batch_results
                       if r["status"] == "error" and _is_browser_dead_error(r["reason"])]
            if not pending:
                break

    results = [results_by_label[label] for label, _ in resolved]

    ok = [r for r in results if r["status"] == "ok"]
    failed = [r for r in results if r["status"] == "error"]

    print("\n" + "=" * 44)
    print(f"Готово: {len(ok)} завантажено, {len(failed)} з помилкою.")
    if failed:
        for r in failed:
            print(f"  ✗ {r['label']} ({r['code']}): {r['reason']}")
    if unmatched:
        print(f"  ⚠ Не знайдено в реєстрі: {', '.join(unmatched)}")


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
        query = input('Які сесії завантажити? (напр. "1 2 нмт 1 2 1.3d", або "list" — побачити реєстр): ')

    if query.strip().lower() == "list":
        print_session_list(load_sessions())
        sys.exit(0)

    asyncio.run(run(query))