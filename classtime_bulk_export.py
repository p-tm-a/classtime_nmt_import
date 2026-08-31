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
    "нмт 1 2 3"        → тести НМТ №1, №2, №3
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

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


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

    for raw in tokens:
        tok = raw.strip().lower()
        if not tok:
            continue

        if tok in NMT_WORDS:
            mode = "nmt"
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


async def _export_one_attempt(context, label: str, code: str) -> dict:
    """Одна спроба експорту однієї сесії, у власній вкладці. Кидає
    виняток при будь-якому збої (мережа, таймаут, не перехоплено
    посилання) — ретраї обробляються в export_one_session вище по стеку."""
    page = await context.new_page()
    try:
        print(f"[{label}] відкриваю сесію {code}...")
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
        dl_response = await page.request.get(file_url)
        filename = unquote(file_url.split("/")[-1])
        filepath = DOWNLOAD_DIR / filename
        filepath.write_bytes(await dl_response.body())
        print(f"[{label}] ✅ збережено: {filepath.name}")
        return {"label": label, "code": code, "status": "ok", "file": filepath.name}
    finally:
        await page.close()


async def export_one_session(context, label: str, code: str, semaphore: asyncio.Semaphore) -> dict:
    async with semaphore:
        last_error = None
        for attempt in range(1, MAX_ATTEMPTS_PER_SESSION + 1):
            try:
                if attempt > 1:
                    print(f"[{label}] повторна спроба {attempt}/{MAX_ATTEMPTS_PER_SESSION} (пауза {RETRY_DELAY_SECONDS}с)...")
                    await asyncio.sleep(RETRY_DELAY_SECONDS)
                return await _export_one_attempt(context, label, code)
            except Exception as e:
                last_error = e
                print(f"[{label}] спроба {attempt}/{MAX_ATTEMPTS_PER_SESSION} невдала: {e}")

        print(f"[{label}] ❌ усі {MAX_ATTEMPTS_PER_SESSION} спроби(а) невдалі")
        return {"label": label, "code": code, "status": "error", "reason": str(last_error)}


# ==================== ГОЛОВНИЙ ЗАПУСК ====================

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

    semaphore = asyncio.Semaphore(MAX_CONCURRENT_TABS)

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=False,
            channel="chrome",
            args=[f"--profile-directory={PROFILE_DIRECTORY}"],
        )
        try:
            tasks = [export_one_session(context, label, code, semaphore) for label, code in resolved]
            results = await asyncio.gather(*tasks)
        finally:
            # Контекст закривається один раз, коли ВСІ вкладки (успішні
            # чи ні) уже завершились і самі себе закрили.
            await context.close()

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