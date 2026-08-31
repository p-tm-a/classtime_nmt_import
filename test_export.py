import asyncio
import re
from pathlib import Path
from urllib.parse import unquote
from playwright.async_api import async_playwright

# --- НАЛАШТУВАННЯ (заміни під себе) ---

# Тека з профілями Chrome, БЕЗ назви самого профілю
USER_DATA_DIR = r"C:\Users\Admin\PlaywrightProfile"

# Назва профілю
PROFILE_DIRECTORY = "Profile 7"

# Код сесії для тесту
SESSION_CODE = "E8GRCH"  # твій претест

# Куди зберігати скачані файли (тека, синхронізована з Google Drive)
DOWNLOAD_DIR = Path(r"G:\Мій диск\Classtime_вхідні")

DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)


async def export_session(session_code: str):
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=False,
            channel="chrome",  # використовує системний Chrome, не вбудований Chromium
            args=[f"--profile-directory={PROFILE_DIRECTORY}"],
        )
        page = await context.new_page()

        export_url_holder = {}

        async def handle_response(resp):
            if "exportSession" in resp.url:
                try:
                    body = await resp.body()
                    match = re.search(rb"https://export\.classtime\.com/[^\x00-\x1f\"]+", body)
                    if match:
                        export_url_holder["url"] = match.group(0).decode("utf-8")
                except Exception as e:
                    print("Не вдалось прочитати відповідь exportSession:", e)

        page.on("response", handle_response)

        print(f"Відкриваю сесію {session_code}...")
        await page.goto(f"https://www.classtime.com/sessions/{session_code}")

        # ВАЖЛИВО: НЕ чекаємо page.wait_for_load_state("networkidle") —
        # сторінка сесії Classtime, схоже, тримає WebSocket/polling для
        # живих оновлень, тому мережа там ніколи не "замовкає" на 500мс,
        # як того вимагає networkidle. Раніше це якось проскакувало (на
        # швидкому з'єднанні елементи встигали з'явитись до 30-секундного
        # таймауту), але за задумом networkidle тут завжди був крихким —
        # при нестабільному інтернеті запити ретраяться довше, і "тиша"
        # не настає взагалі, звідси стабільний TimeoutError.
        #
        # Натомість чекаємо саме на елемент, який реально потрібен —
        # кнопку меню дій. Це не залежить від фонової мережевої активності.
        actions_button = page.get_by_test_id("actions-buttons").get_by_role("button").filter(has_text=re.compile(r"^$"))
        await actions_button.wait_for(state="visible", timeout=60000)

        # Крок 1: клік по іконці випадаючого меню (стрілочка ⬇, кнопка без тексту)
        await actions_button.click()

        # Крок 2: у меню, що відкрилось, клік по пункту "Excel"
        await page.get_by_text("Excel", exact=True).click()

        for _ in range(20):
            if "url" in export_url_holder:
                break
            await asyncio.sleep(0.5)

        if "url" not in export_url_holder:
            print("❌ Не вдалось перехопити посилання. Перевір, чи справді натиснулась кнопка Export.")
            await context.close()
            return

        file_url = export_url_holder["url"]
        print("✅ Знайдено посилання:", file_url)

        response = await page.request.get(file_url)
        filename = unquote(file_url.split("/")[-1])
        filepath = DOWNLOAD_DIR / filename
        filepath.write_bytes(await response.body())
        print(f"✅ Збережено: {filepath}")

        await context.close()


if __name__ == "__main__":
    asyncio.run(export_session(SESSION_CODE))