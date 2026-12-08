"""
АкБарак — авто-печать на терминале.
Запускается на компьютере с принтером (лучше через start_worker.bat).
Каждые 5 секунд забирает оплаченные заказы с сервера и печатает.

Настройка (один раз):
  1. pip install requests pywin32 pillow pypdf
  2. Рядом с этим файлом создайте файл worker_key.txt и вставьте в него
     значение WORKER_KEY из Railway (если ключ на сервере ещё не задан — файл не нужен).
  3. Для печати DOC/DOCX/TXT нужен Microsoft Word или бесплатный LibreOffice.
  4. Двусторонняя печать и брошюры: на сервере включите DUPLEX_ENABLED=1.
     Умеет ли принтер печатать с двух сторон сам, программа узнаёт у Windows. Если не умеет —
     печатаются лицевые стороны, вы переворачиваете пачку и жмёте Enter.
  5. Фото (10×15 и паспортное) печатаются на глянцевой фотобумаге из ЗАДНЕГО лотка.
     Для этого в Windows нужен второй принтер «АкБарак Фото» — копия того же Canon.
     Программа сама пробует его создать при запуске (нужны права администратора).
     Если не создался: Параметры → Принтеры → Добавить принтер → «Нужный принтер отсутствует» →
     «Добавить локальный принтер» → порт как у Canon (USB001…) → драйвер Canon G5080 →
     «Использовать уже установленный драйвер» → имя: АкБарак Фото.
     Затем у «АкБарак Фото» → Настройка печати: Источник — Задний лоток, Размер — 10x15 (4"x6"),
     Тип носителя — глянцевая фотобумага (Photo Paper Plus Glossy II), Без полей — включить. OK.
     Для 15×21 можно сделать третий принтер с «A5» в имени (А5, тот же задний лоток).
"""

import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from logging.handlers import RotatingFileHandler

import requests

# ─────────────────────── Настройки ───────────────────────

SERVER = "https://akbarak-production.up.railway.app"
def _default_printer():
    """Принтер берётся тот, что стоит «по умолчанию» в Windows (зелёная галочка).
    Можно задать явно переменной окружения AKBARAK_PRINTER."""
    name = os.getenv("AKBARAK_PRINTER")
    if name:
        return name
    try:
        import win32print
        return win32print.GetDefaultPrinter()
    except Exception:
        return "Pantum M6500W series"

PRINTER_NAME = _default_printer()


def refresh_printer():
    """Перед каждым заказом перечитываем принтер «по умолчанию»: если его поменяли
    в Windows, программу не нужно перезапускать."""
    global PRINTER_NAME
    name = _default_printer()
    if name and name != PRINTER_NAME:
        log.info("Принтер по умолчанию сменился: %s → %s", PRINTER_NAME, name)
        PRINTER_NAME = name
        log.info("Двусторонняя печать: %s", "вручную" if manual_duplex() else "автоматически — принтер сам")
def _find_sumatra():
    """SumatraPDF ищем рядом с программой и в обычных местах установки — путь не зависит от имени пользователя."""
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "SumatraPDF.exe"),
              os.path.join(here, "SumatraPDF", "SumatraPDF.exe"),
              os.path.join(os.getenv("LOCALAPPDATA", ""), "SumatraPDF", "SumatraPDF.exe"),
              os.path.join(os.getenv("ProgramFiles", r"C:\Program Files"), "SumatraPDF", "SumatraPDF.exe"),
              os.path.join(os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)"), "SumatraPDF", "SumatraPDF.exe"),
              r"C:\Users\user\AppData\Local\SumatraPDF\SumatraPDF.exe"):
        if p and os.path.exists(p):
            return p
    return os.path.join(os.getenv("LOCALAPPDATA", ""), "SumatraPDF", "SumatraPDF.exe")

SUMATRA = _find_sumatra()
TERMINAL_ID = os.getenv("AKBARAK_TERMINAL", "kgma-1")
CHECK_INTERVAL = 5          # секунд между проверками очереди
HEARTBEAT_INTERVAL = 30     # секунд между отчётами о состоянии принтера
VERSION = "2026-12-09 v45 файл готовится заранее, пока студент платит"   # видно в окне при запуске — так проверяете, что стоит новая версия
SCAN_DPI = 200          # 200 dpi: текст чёткий, а сканирует почти вдвое быстрее, чем 300
SCAN_WAIT_MIN = 5            # сколько ждать, пока студент положит следующий лист

# Двусторонняя печать. Программа сама спрашивает у Windows, умеет ли принтер печатать
# с двух сторон (Canon G5080 — умеет, Pantum M6500W — нет):
#   умеет   → принтер сам переворачивает лист (двусторонняя и брошюра печатаются сразу);
#   не умеет → печатаются лицевые стороны, вы переворачиваете пачку и жмёте Enter.
# Принудительно: переменная окружения AKBARAK_MANUAL_DUPLEX=1 (ручной) или =0 (автоматический).
MANUAL_DUPLEX = None          # None — определить автоматически
# Настройки ручного переворота — подбираются тестовой печатью (akbarak_test_8.pdf):
BACK_REVERSE = True          # печатать обороты в обратном порядке
BACK_ROTATE_DUPLEX = 0       # повернуть оборот на 180°, если он вверх ногами (0 или 180)
BACK_ROTATE_BOOKLET = 180    # то же для брошюры
MANUAL_WAIT_MIN = 15         # сколько ждать переворота, потом заказ — ошибка
COPY_DPI = 200

LIBREOFFICE_PATHS = [
    r"C:\Program Files\LibreOffice\program\soffice.exe",
    r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
]

HERE = os.path.dirname(os.path.abspath(__file__))


def find_soffice():
    """Все найденные soffice.exe: стандартные папки, любые «LibreOffice*» в Program Files,
    путь из реестра (App Paths) и портативная версия рядом с программой."""
    import glob
    found = list(LIBREOFFICE_PATHS)
    for pf in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
               os.environ.get("LOCALAPPDATA", ""), HERE, r"C:\akbarak"):
        if pf:
            found += glob.glob(os.path.join(pf, "LibreOffice*", "program", "soffice.exe"))
            found += glob.glob(os.path.join(pf, "LibreOffice*", "App", "libreoffice", "program", "soffice.exe"))
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(root, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\soffice.exe") as k:
                    found.append(winreg.QueryValue(k, None))
            except OSError:
                pass
    except ImportError:
        pass
    out = []
    for f in found:
        f = (f or "").strip('"')
        if f and f not in out and os.path.exists(f):
            out.append(f)
    return out


def _load_key():
    key = os.getenv("AKBARAK_WORKER_KEY", "").strip()
    path = os.path.join(HERE, "worker_key.txt")
    if not key and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            key = f.read().strip()
    return key


WORKER_KEY = _load_key()

# ─────────────────────── Журнал ───────────────────────

log = logging.getLogger("akbarak")
log.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s - %(message)s")
for _h in (logging.StreamHandler(sys.stdout),
           RotatingFileHandler(os.path.join(HERE, "akbarak_worker.log"), maxBytes=2_000_000,
                               backupCount=3, encoding="utf-8")):
    _h.setFormatter(_fmt)
    log.addHandler(_h)

session = requests.Session()
if WORKER_KEY:
    session.headers["X-Worker-Key"] = WORKER_KEY

# ─────────────────────── Связь с сервером ───────────────────────


def api(method, path, **kw):
    kw.setdefault("timeout", 15)
    try:
        resp = session.request(method, f"{SERVER}{path}", **kw)
        if resp.status_code == 403:
            log.error("Сервер отказал в доступе: проверьте worker_key.txt")
        return resp
    except Exception as e:
        log.error("Нет связи с сервером (%s): %s", path, e)
        return None


def get_new_orders(wait=0):
    """wait>0 — сервер держит запрос до wait секунд и отвечает сразу, как появился заказ."""
    resp = api("GET", "/pending", params={"terminal": TERMINAL_ID, "wait": wait}, timeout=wait + 15)
    if resp is not None and resp.status_code == 200:
        return resp.json().get("orders", [])
    return []


def report(order_id, action, error=None):
    """action: printing | done | failed. Повторяем, чтобы сервер точно узнал."""
    for attempt in range(3):
        resp = api("POST", f"/{action}/{order_id}", json={"error": error} if error else None)
        if resp is not None and resp.ok:
            return True
        time.sleep(2 * (attempt + 1))
    return False


def printer_is_color():
    """True — цветной принтер, False — чёрно-белый (например, Pantum), None — не удалось узнать.
    Сервер по этому прячет цветную печать на этом терминале."""
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME)
        try:
            port = win32print.GetPrinter(h, 2)["pPortName"]
        finally:
            win32print.ClosePrinter(h)
        return bool(win32print.DeviceCapabilities(PRINTER_NAME, port, 32))   # DC_COLORDEVICE
    except Exception:
        return None


def printer_has_duplex():
    """True — принтер сам печатает с двух сторон, False — нет, None — не удалось узнать."""
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME)
        try:
            port = win32print.GetPrinter(h, 2)["pPortName"]
        finally:
            win32print.ClosePrinter(h)
        return bool(win32print.DeviceCapabilities(PRINTER_NAME, port, 7))    # DC_DUPLEX
    except Exception:
        return None


# ── Лотки: обычная A4 — нижняя кассета, фотобумага — задний лоток ──────────
# Слова, по которым узнаём лоток в списке драйвера (английский и русский драйвер Canon).
PLAIN_BIN_WORDS = ("cassette", "кассет")
PHOTO_BIN_WORDS = ("rear", "задн", "тыл")
# Можно задать вручную точным именем лотка: AKBARAK_PLAIN_BIN / AKBARAK_PHOTO_BIN.
# Отдельный «фото-принтер» в Windows (копия того же Canon с настройками
# «Задний лоток + глянцевая фотобумага») находится сам по слову «фото»/«photo»
# в имени, или задаётся точно: AKBARAK_PHOTO_PRINTER.


def printer_bins(name):
    """Названия лотков принтера, как их отдаёт драйвер."""
    try:
        import win32print
        h = win32print.OpenPrinter(name)
        try:
            port = win32print.GetPrinter(h, 2)["pPortName"]
        finally:
            win32print.ClosePrinter(h)
        return [str(b).strip("\x00 ") for b in (win32print.DeviceCapabilities(name, port, 12) or [])]  # DC_BINNAMES
    except Exception:
        return []


def pick_bin(name, words, env_key):
    forced = os.getenv(env_key)
    if forced:
        return forced
    for b in printer_bins(name):
        if any(w in b.lower() for w in words):
            return b
    return None


PHOTO_PRINTER_DEFAULT_NAME = "АкБарак Фото"
A5_WORDS = ("a5", "15x21", "15×21")


def _all_printers():
    try:
        import win32print
        flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
        return [p["pPrinterName"] for p in win32print.EnumPrinters(flags, None, 2)]
    except Exception:
        return []


def photo_printer(a5=False):
    """Отдельно настроенный в Windows принтер для фото, если он есть.
    a5=False — принтер для 10×15 (в имени «фото»/«photo»);
    a5=True  — принтер для 15×21 (в имени ещё и «A5» или «15x21»)."""
    forced = os.getenv("AKBARAK_PHOTO_PRINTER_A5" if a5 else "AKBARAK_PHOTO_PRINTER")
    if forced:
        return forced
    for n in _all_printers():
        low = n.lower()
        if n == PRINTER_NAME or not ("фото" in low or "photo" in low):
            continue
        if any(w in low for w in A5_WORDS) == a5:
            return n
    return None


DOC_SIZES = {          # как написано в заказе (см) → размер в photo_sheet.py (мм)
    "3.5x4.5": "35x45", "3x4": "30x40", "2.5x3.5": "25x35", "5x5": "50x50",
}


def photo_kind(fmt):
    """Формат из заказа → 10x15 / 15x21 / doc:<размер> (фото на документы листом 10×15)."""
    f = (fmt or "").lower().replace("×", "x").replace(" ", "").replace(",", ".")
    for cm, key in DOC_SIZES.items():
        if cm in f:
            return "doc:" + key
    if "паспорт" in f or "документ" in f:
        return "doc:35x45"
    if "15x21" in f:
        return "15x21"
    return "10x15"


def photo_target(kind="10x15"):
    """(принтер, лоток, бумага) для фото.
    Лучше всего — отдельный принтер «АкБарак Фото» (копия Canon) с настройками
    «Задний лоток + 10×15 + глянцевая фотобумага + без полей».
    бумага — что передать SumatraPDF (None — как настроено в самом принтере)."""
    if kind == "15x21":
        p = photo_printer(a5=True)
        if p:
            return p, pick_bin(p, PHOTO_BIN_WORDS, "AKBARAK_PHOTO_BIN"), None
        p = photo_printer() or PRINTER_NAME
        return p, pick_bin(p, PHOTO_BIN_WORDS, "AKBARAK_PHOTO_BIN"), "A5"
    p = photo_printer() or PRINTER_NAME
    return p, pick_bin(p, PHOTO_BIN_WORDS, "AKBARAK_PHOTO_BIN"), None


# Коды Windows для DeviceCapabilities / DEVMODE
DC_BINS, DC_PAPERS, DC_BINNAMES, DC_PAPERNAMES = 6, 2, 12, 16
DC_MEDIATYPENAMES, DC_MEDIATYPES = 34, 35
DM_ORIENTATION, DM_PAPERSIZE, DM_DEFAULTSOURCE, DM_MEDIATYPE = 0x1, 0x2, 0x200, 0x2000000
PAPER_10x15_WORDS = ("10x15", "10×15", "4x6", "4\"x6", "4 x 6", "102x152", "101.6x152.4")
GLOSSY_WORDS = ("glossy", "глянц")


def _caps(name, port, code):
    import win32print
    try:
        return list(win32print.DeviceCapabilities(name, port, code) or [])
    except Exception:
        return []


def photo_paper_name(name):
    """Какой размер бумаги стоит по умолчанию у принтера (для проверки фото-принтера)."""
    try:
        import win32print
        h = win32print.OpenPrinter(name)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
        dm, port = info["pDevMode"], info["pPortName"]
        papers = _caps(name, port, DC_PAPERS)
        names = [str(n).strip("\x00 ") for n in _caps(name, port, DC_PAPERNAMES)]
        if dm.PaperSize in papers and len(names) == len(papers):
            return names[papers.index(dm.PaperSize)]
        return getattr(dm, "FormName", "") or str(dm.PaperSize)
    except Exception:
        return ""


def is_10x15(paper):
    p = (paper or "").lower().replace(" ", "")
    return any(w.replace(" ", "") in p for w in PAPER_10x15_WORDS)


def setup_photo_defaults(name):
    """Ставит принтеру name по умолчанию: задний лоток, 10×15, глянцевая фотобумага, книжная.
    Драйвер Canon может что-то не принять — тогда это делается руками один раз."""
    import win32print
    done = []
    try:
        h = win32print.OpenPrinter(name, {"DesiredAccess": win32print.PRINTER_ALL_ACCESS})
    except Exception as e:
        return f"нет прав менять настройки принтера ({e})"
    try:
        info = win32print.GetPrinter(h, 2)
        dm, port = info["pDevMode"], info["pPortName"]
        papers = _caps(name, port, DC_PAPERS)
        pnames = [str(n).strip("\x00 ") for n in _caps(name, port, DC_PAPERNAMES)]
        for code, n in zip(papers, pnames):
            if is_10x15(n):
                dm.PaperSize = code; dm.Fields |= DM_PAPERSIZE; done.append(f"бумага «{n}»"); break
        bins = _caps(name, port, DC_BINS)
        bnames = [str(n).strip("\x00 ") for n in _caps(name, port, DC_BINNAMES)]
        for code, n in zip(bins, bnames):
            if any(w in n.lower() for w in PHOTO_BIN_WORDS):
                dm.DefaultSource = code; dm.Fields |= DM_DEFAULTSOURCE; done.append(f"лоток «{n}»"); break
        media = _caps(name, port, DC_MEDIATYPES)
        mnames = [str(n).strip("\x00 ") for n in _caps(name, port, DC_MEDIATYPENAMES)]
        best = None
        for code, n in zip(media, mnames):
            if any(w in n.lower() for w in GLOSSY_WORDS):
                best = best or (code, n)
                if "plus" in n.lower() or "плюс" in n.lower():   # Photo Paper Plus Glossy II — самая близкая к 240 г/м²
                    best = (code, n); break
        if best:
            dm.MediaType = best[0]; dm.Fields |= DM_MEDIATYPE; done.append(f"тип «{best[1]}»")
        dm.Orientation = 1; dm.Fields |= DM_ORIENTATION
        try:
            win32print.DocumentProperties(0, h, name, dm, dm, 2 | 8)   # DM_OUT_BUFFER | DM_IN_BUFFER
        except Exception:
            pass
        info["pDevMode"] = dm
        win32print.SetPrinter(h, 2, info, 0)
        return "поставлено: " + (", ".join(done) or "ничего (драйвер не отдал список)")
    except Exception as e:
        return f"не получилось: {e}"
    finally:
        win32print.ClosePrinter(h)


def ensure_photo_printer():
    """Если отдельного фото-принтера нет — создаём «АкБарак Фото» (тот же Canon, тот же USB)
    и пробуем сразу выставить ему фото-настройки. Нужны права администратора."""
    if photo_printer() or os.getenv("AKBARAK_NO_PHOTO_PRINTER") == "1":
        return
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME)
        try:
            base = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
        win32print.ClosePrinter(win32print.AddPrinter(None, 2, {
            "pPrinterName": PHOTO_PRINTER_DEFAULT_NAME, "pDriverName": base["pDriverName"],
            "pPortName": base["pPortName"], "pPrintProcessor": base["pPrintProcessor"] or "winprint",
            "pDatatype": base["pDatatype"] or "RAW", "Attributes": base["Attributes"]}))
        log.info("Создан принтер «%s» для фото (копия «%s»)", PHOTO_PRINTER_DEFAULT_NAME, PRINTER_NAME)
        log.info("Фото-настройки: %s", setup_photo_defaults(PHOTO_PRINTER_DEFAULT_NAME))
    except Exception as e:
        log.warning("Не удалось создать фото-принтер автоматически (%s). Создайте его вручную — "
                    "инструкция в начале print_worker.py", e)


def prepare_photo(src, kind, oid):
    """Готовит картинку ровно под лист: 10×15 (102×152 мм) или 15×21 (A5), книжная, 300 dpi.
    Паспортное — лист 10×15 с 6 фото 3.5×4.5 и линиями реза (photo_sheet.py).
    Обычное фото обрезается по краям под пропорцию листа, как в фотосалоне."""
    if src.lower().endswith(".pdf"):
        return src
    from PIL import Image, ImageOps
    out = os.path.join(tempfile.gettempdir(), f"akbarak_photo_{oid}.jpg")
    if kind.startswith("doc:"):
        from photo_sheet import make_sheet
        make_sheet(src, out, size=kind[4:], order_id=oid)
        img = Image.open(out).convert("RGB")
        if img.width > img.height:
            img = img.rotate(90, expand=True)
        img.save(out, "JPEG", quality=95, dpi=(300, 300))
        return out
    w_mm, h_mm = (148, 210) if kind == "15x21" else (102, 152)
    img = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
    if img.width > img.height:                         # горизонтальное фото — поворачиваем под лист
        img = img.rotate(90, expand=True)
    px = lambda v: round(v / 25.4 * 300)
    img = ImageOps.fit(img, (px(w_mm), px(h_mm)), Image.LANCZOS, centering=(0.5, 0.45))
    try:
        from photo_sheet import print_boost
        img = print_boost(img)
    except Exception as e:
        log.warning("Не удалось усилить цвета фото: %s", e)
    img.save(out, "JPEG", quality=95, dpi=(300, 300))
    return out


def image_to_a4_pdf(src, oid):
    """Картинка → PDF на лист A4 (300 dpi, поля 5 мм, по центру, без обрезки).
    Поворот по EXIF, прозрачность — на белом фоне, CMYK/16 бит — в обычный RGB."""
    from PIL import Image, ImageOps
    img = Image.open(src)
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, "white")
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    W, H = 2480, 3508                                   # A4 при 300 dpi
    if img.width > img.height:                          # горизонтальная картинка — лист тоже горизонтально
        W, H = H, W
    m = 59                                              # 5 мм
    img.thumbnail((W - 2 * m, H - 2 * m), Image.LANCZOS)
    if img.width < (W - 2 * m) * 0.5 and img.height < (H - 2 * m) * 0.5:   # маленькую — увеличиваем
        k = min((W - 2 * m) / img.width, (H - 2 * m) / img.height)
        img = img.resize((max(1, int(img.width * k)), max(1, int(img.height * k))), Image.LANCZOS)
    page = Image.new("RGB", (W, H), "white")
    page.paste(img, ((W - img.width) // 2, (H - img.height) // 2))
    if W > H:
        page = page.rotate(90, expand=True)            # в принтер идёт книжный лист A4
    out = os.path.join(tempfile.gettempdir(), f"akbarak_img_{oid}.pdf")
    page.save(out, "PDF", resolution=300.0)
    log.info("Заказ #%s: картинка %s → PDF A4", oid, os.path.basename(src))
    return out


def manual_duplex():
    """Нужно ли переворачивать листы вручную для двусторонней печати и брошюры."""
    env = os.getenv("AKBARAK_MANUAL_DUPLEX")
    if env in ("0", "1"):
        return env == "1"
    if MANUAL_DUPLEX is not None:
        return MANUAL_DUPLEX
    return printer_has_duplex() is not True


CMD_RESULT = None
_ANYDESK = {"id": None, "at": 0}


def anydesk_id():
    """Номер AnyDesk этого компьютера — админка открывает по нему удалённый доступ. Узнаём раз в час."""
    if time.time() - _ANYDESK["at"] < 3600:
        return _ANYDESK["id"]
    _ANYDESK["at"] = time.time()
    for exe in (os.path.join(os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)"), "AnyDesk", "AnyDesk.exe"),
                os.path.join(os.getenv("ProgramFiles", r"C:\Program Files"), "AnyDesk", "AnyDesk.exe")):
        if not os.path.exists(exe):
            continue
        try:
            out = subprocess.run([exe, "--get-id"], capture_output=True, text=True, timeout=20).stdout
            digits = "".join(ch for ch in (out or "") if ch.isdigit())
            if 6 <= len(digits) <= 12:
                _ANYDESK["id"] = digits
                return digits
        except Exception as e:
            log.debug("AnyDesk id: %s", e)
    return _ANYDESK["id"]


CUR_STATUS = {"v": "ok"}   # последнее состояние принтера; поток сигналов отправляет его на сервер


def send_heartbeat(status):
    global CMD_RESULT
    body = {"terminal": TERMINAL_ID, "printer_status": status, "color": printer_is_color(),
            "host": socket.gethostname(), "version": VERSION[:40]}
    ad = anydesk_id()
    if ad:
        body["anydesk"] = ad
    if CMD_RESULT:
        body["cmd_result"] = CMD_RESULT
    resp = api("POST", "/heartbeat", json=body, timeout=10)
    if resp is None or resp.status_code != 200:
        return
    CMD_RESULT = None
    try:
        cmd = resp.json().get("cmd")
    except Exception:
        cmd = None
    if cmd in ("kiosk_off", "kiosk_on"):
        CMD_RESULT = kiosk_control(cmd)
    elif cmd == "update":
        # Свежую программу берём с нашего сервера (GitHub закрыт), потом перезапуск, когда нет печати
        CMD_RESULT = f"♻ перезапускаюсь за обновлением (сейчас {VERSION[:16]})"
        log.info("Команда из админки: обновиться — скачиваю и перезапускаюсь, когда закончится печать")

        def _upd():
            self_update()
            UPDATE_READY.set()
        threading.Thread(target=_upd, daemon=True).start()
    elif cmd:
        CMD_RESULT = printer_service(cmd)


# ─────────────────────── Самообновление ───────────────────────
# Репозиторий кода закрытый: свежие файлы программы терминал берёт с нашего сервера по своему ключу.
# Новую версию скачиваем в фоне, а перезапускаемся только когда ничего не печатается.
UPDATE_READY = threading.Event()
UPDATE_CHECK_EVERY = 15 * 60


def _fetch_code(name, marker):
    try:
        r = session.get(f"{SERVER}/terminal/file/{name}", timeout=60)
    except Exception as e:
        log.debug("обновление %s: %s", name, e)
        return None
    if r.status_code != 200 or marker.encode("utf-8") not in r.content:
        return None
    return r.content


def _replace_file(name, data):
    path = os.path.join(HERE, name)
    try:
        with open(path, "rb") as f:
            if f.read() == data:
                return False
    except OSError:
        pass
    tmp = path + ".new"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return True


def self_update():
    """Скачивает свежие print_worker.py, photo_sheet.py, mkassa_relay.py. True — если вышла новая версия воркера."""
    newer = False
    try:
        data = _fetch_code("print_worker.py", "VERSION =")
        if data:
            m = re.search(rb'^VERSION = "([^"]*)"', data, re.M)
            if m and m.group(1).decode("utf-8", "replace") != VERSION:
                _replace_file("print_worker.py", data)
                log.info("♻ Скачана новая версия программы: %s", m.group(1).decode("utf-8", "replace"))
                newer = True
        for name, marker in (("photo_sheet.py", "def make_sheet"), ("mkassa_relay.py", "VERSION =")):
            data = _fetch_code(name, marker)
            if data and _replace_file(name, data):
                log.info("♻ Обновлён файл %s", name)
                newer = newer or name == "photo_sheet.py"
    except Exception as e:
        log.warning("Самообновление не удалось: %s", e)
    return newer


def self_update_loop():
    time.sleep(90)
    while not UPDATE_READY.is_set():
        if self_update():
            UPDATE_READY.set()
            break
        time.sleep(UPDATE_CHECK_EVERY)


KIOSK_OFF_FLAG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kiosk_off.txt")


def kiosk_control(cmd):
    """Свернуть/вернуть экран терминала по кнопке в админке.
    start_kiosk.bat сам перезапускает экран, если его закрыть (студент не выйдет на рабочий стол),
    но пока лежит kiosk_off.txt — не перезапускает."""
    try:
        if cmd == "kiosk_off":
            with open(KIOSK_OFF_FLAG, "w", encoding="utf-8") as f:
                f.write("Экран свёрнут из админки. Удалите этот файл или нажмите «Вернуть экран».\n")
            for exe in ("chrome.exe", "msedge.exe"):
                subprocess.run(["taskkill", "/IM", exe, "/F"], capture_output=True)
            log.info("Экран терминала свёрнут из админки")
            return "✅ экран свёрнут — открыт рабочий стол"
        if os.path.exists(KIOSK_OFF_FLAG):
            os.remove(KIOSK_OFF_FLAG)
        log.info("Экран терминала возвращён из админки")
        return "✅ экран вернётся в течение 5 секунд"
    except Exception as e:
        log.warning("Команда экрана %s не выполнена: %s", cmd, e)
        return f"❌ не получилось: {e}"


# ─────────────────────── Обслуживание Epson: проверка и прочистка дюз ───────────────────────
# Те же служебные команды, что шлёт утилита Epson (формат ESC/P «remote mode», как в escputil).
# Отправляются «сырым» заданием в очередь принтера. Работает на струйных Epson (L-серия).

def _epson_remote(cmd: bytes) -> bytes:
    init = b"\x00\x00\x00\x1b\x01@EJL 1284.4\n@EJL     \n\x1b@\x1b@"
    return init + b"\x1b(R\x08\x00\x00REMOTE1" + cmd + b"\x1b\x00\x00\x00"


EPSON_CMDS = {
    "nozzle": ("проверка дюз", b"NC\x02\x00\x00\x00"),   # печатает тестовый шаблон
    "clean": ("прочистка дюз", b"CH\x02\x00\x00\x00"),    # цикл прочистки головки (~1 мин)
}


def printer_service(cmd):
    name, code = EPSON_CMDS.get(cmd, (cmd, None))
    if code is None:
        return f"❌ неизвестная команда {cmd}"
    if "EPSON" not in (PRINTER_NAME or "").upper():
        log.warning("%s: принтер %s не Epson — команда не поддерживается", name, PRINTER_NAME)
        return f"❌ {name}: только для Epson (сейчас {PRINTER_NAME})"
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME)
        try:
            win32print.StartDocPrinter(h, 1, (f"AkBarak {name}", None, "RAW"))
            try:
                win32print.StartPagePrinter(h)
                win32print.WritePrinter(h, _epson_remote(code))
                win32print.EndPagePrinter(h)
            finally:
                win32print.EndDocPrinter(h)
        finally:
            win32print.ClosePrinter(h)
        log.info("🧽 %s: команда отправлена на %s", name, PRINTER_NAME)
        return f"✅ {name}: отправлено на принтер " + time.strftime("%H:%M")
    except Exception as e:
        log.error("%s: %s", name, e)
        return f"❌ {name}: {str(e)[:120]}"


# ─────────────────────── Состояние принтера ───────────────────────

PRINTER_FLAGS = [  # флаги Windows PRINTER_STATUS_*
    (0x00000002, "ошибка принтера"),
    (0x00000008, "замялась бумага"),
    (0x00000010, "закончилась бумага"),
    (0x00000040, "нужна бумага (ручная подача)"),
    (0x00000080, "принтер не на связи"),
    (0x00001000, "принтер недоступен"),          # 0x400 — это «печатает», не ошибка
    (0x00000800, "переполнен выходной лоток"),
    (0x00040000, "закончился тонер"),
    (0x00400000, "открыта крышка"),
    (0x00100000, "нужно вмешательство"),
]


_LAST_UNOFFLINE = [0.0]
_OFFLINE_LOGGED = [0.0]


def clear_work_offline():
    """Windows сама ставит принтеру «Работать автономно» (часто у USB-принтеров на стандартном
    драйвере, в названии которых «HTTP»), хотя принтер подключён и печатает.
    Снимаем эту галочку сами, не чаще раза в минуту. True — получилось."""
    if time.time() - _LAST_UNOFFLINE[0] < 10:
        return False
    _LAST_UNOFFLINE[0] = time.time()
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME, {"DesiredAccess": win32print.PRINTER_ALL_ACCESS})
        try:
            info = win32print.GetPrinter(h, 2)
            if not info["Attributes"] & 0x00000400:
                return True
            info["Attributes"] &= ~0x00000400
            info["pSecurityDescriptor"] = None
            win32print.SetPrinter(h, 2, info, 0)
        finally:
            win32print.ClosePrinter(h)
        if time.time() - _OFFLINE_LOGGED[0] > 600:
            _OFFLINE_LOGGED[0] = time.time()
            log.info("Снял с принтера «%s» режим «Работать автономно»", PRINTER_NAME)
        return True
    except Exception as e:
        log.warning("Не удалось снять «Работать автономно»: %s (снимите галочку вручную: "
                    "Принтеры и сканеры → принтер → Открыть очередь → меню «Принтер»)", e)
        return False


STATUS_HOLD = 45   # секунд: столько проблема должна держаться, чтобы считаться настоящей
_PROBLEM_SINCE = {"status": None, "t": 0.0}


def stable_printer_status():
    """Как printer_status(), но мигающие ошибки не считаются.
    Драйвер Canon на пару секунд выставляет «ошибка принтера» (прогрев, проверка чернил,
    выход из сна) и сразу снимает — из-за этого было «ошибка / готов / ошибка» в окне и в Telegram.
    Проблема засчитывается, только если держится STATUS_HOLD секунд подряд; «готов» — сразу."""
    raw = printer_status()
    if raw == "ok":
        _PROBLEM_SINCE["status"] = None
        return "ok"
    if _PROBLEM_SINCE["status"] != raw:
        _PROBLEM_SINCE["status"], _PROBLEM_SINCE["t"] = raw, time.time()
        log.info("Принтер сообщил: %s — проверяю, не кратковременно ли", raw)
    if time.time() - _PROBLEM_SINCE["t"] < STATUS_HOLD:
        return "ok"
    return raw


def printer_status():
    """'ok' или описание проблемы на русском."""
    try:
        import win32print
        h = win32print.OpenPrinter(PRINTER_NAME)
        try:
            info = win32print.GetPrinter(h, 2)
        finally:
            win32print.ClosePrinter(h)
        problems = [text for flag, text in PRINTER_FLAGS if info["Status"] & flag]
        if info["Attributes"] & 0x00000400:  # PRINTER_ATTRIBUTE_WORK_OFFLINE
            # Галочку «Работать автономно» стандартный драйвер Windows ставит сам, хотя принтер
            # подключён и печатает, — печать из-за неё НЕ останавливаем, только снимаем её.
            # Если принтер правда выключен, Windows сообщит это флагом «не на связи» выше.
            clear_work_offline()
        return ", ".join(problems) or "ok"
    except ImportError:
        return "ok"  # pywin32 не установлен — проверить нельзя
    except Exception as e:
        return f"принтер «{PRINTER_NAME}» не найден: {e}"


# ─────────────────────── Файлы ───────────────────────


def download_file(order_id, file_name):
    resp = api("GET", f"/file/{order_id}", timeout=60, stream=True)
    if resp is None or resp.status_code != 200:
        return None
    ext = os.path.splitext(file_name or "")[1].lower() or ".pdf"
    tmp = tempfile.NamedTemporaryFile(suffix=ext, delete=False)
    for chunk in resp.iter_content(8192):
        tmp.write(chunk)
    tmp.close()
    return tmp.name


def _convert_with_wps(path, pdf_path):
    """DOC/DOCX/TXT → PDF через WPS Writer (COM). None, если WPS нет или не вышло."""
    try:
        import win32com.client
    except Exception:
        return None
    for prog_id in ("KWps.Application", "Kwps.Application", "wps.Application"):
        app = None
        try:
            app = win32com.client.DispatchEx(prog_id)
        except Exception:
            continue
        try:
            try:
                app.Visible = False
            except Exception:
                pass
            try:
                app.DisplayAlerts = 0
            except Exception:
                pass
            doc = app.Documents.Open(path, False, True)  # (файл, ConfirmConversions, ReadOnly)
            try:
                for export in (lambda: doc.ExportAsFixedFormat(pdf_path, 17),
                               lambda: doc.ExportPdf(pdf_path),
                               lambda: doc.SaveAs2(pdf_path, 17),
                               lambda: doc.SaveAs(pdf_path, 17)):
                    try:
                        export()
                    except Exception:
                        continue
                    if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 0:
                        log.info("DOCX → PDF через WPS (%s)", prog_id)
                        return pdf_path
            finally:
                try:
                    doc.Close(False)
                except Exception:
                    pass
        except Exception as e:
            log.info("WPS (%s) не смог открыть файл: %s", prog_id, e)
        finally:
            try:
                app.Quit()
            except Exception:
                pass
    return None


CONVERT_LOCK = threading.Lock()


def to_printable(path):
    """PDF и картинки печатаются как есть; DOC/DOCX/TXT/PPTX переводим в PDF."""
    with CONVERT_LOCK:
        try:
            import pythoncom
            pythoncom.CoInitialize()      # Word через COM работает и из фонового потока
        except Exception:
            pass
        return _to_printable(path)


def _to_printable(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".pdf", ".jpg", ".jpeg", ".png"):
        return path
    pdf_path = os.path.splitext(path)[0] + ".pdf"

    # Презентация (.pptx): PowerPoint → WPS Презентация → LibreOffice
    if ext in (".pptx", ".ppt"):
        pdf = _convert_slides(path, pdf_path)
        if pdf:
            return pdf
        return _convert_with_libreoffice(path, pdf_path)

    # 1) Microsoft Word, если установлен
    try:
        import win32com.client
        word = win32com.client.DispatchEx("Word.Application")
        word.Visible = False
        word.DisplayAlerts = 0
        try:
            doc = word.Documents.Open(path, ReadOnly=True, ConfirmConversions=False)
            doc.ExportAsFixedFormat(pdf_path, 17)  # 17 = PDF
            doc.Close(False)
        finally:
            word.Quit()
        if os.path.exists(pdf_path):
            return pdf_path
    except Exception as e:
        log.info("Word недоступен (%s), пробую WPS Office", e)

    # 2) WPS Office (часто уже стоит на ноутбуках; API совместим с Word)
    pdf = _convert_with_wps(path, pdf_path)
    if pdf:
        return pdf

    # 3) LibreOffice (бесплатный)
    return _convert_with_libreoffice(path, pdf_path)


def _convert_slides(path, pdf_path):
    """PPTX → PDF через PowerPoint или WPS Презентацию (COM). None, если их нет или не вышло."""
    try:
        import win32com.client
    except Exception:
        return None
    for prog_id in ("PowerPoint.Application", "KWPP.Application", "Kwpp.Application", "wpp.Application"):
        app = None
        try:
            app = win32com.client.DispatchEx(prog_id)
        except Exception:
            continue
        try:
            try:
                app.DisplayAlerts = 1          # ppAlertsNone
            except Exception:
                pass
            pres = app.Presentations.Open(path, True, False, False)   # (файл, ReadOnly, Untitled, WithWindow)
            try:
                # Intent=1 (для экрана): картинки сжаты — PDF в разы меньше, принтер получает его быстрее
                for export in (lambda: pres.ExportAsFixedFormat(pdf_path, 2, 1),
                               lambda: pres.SaveAs(pdf_path, 32),       # 32 = ppSaveAsPDF
                               lambda: pres.ExportAsFixedFormat(pdf_path, 2),
                               lambda: pres.ExportPdf(pdf_path)):
                    try:
                        export()
                    except Exception:
                        continue
                    if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 0:
                        log.info("PPTX → PDF через %s", prog_id)
                        return pdf_path
            finally:
                try:
                    pres.Close()
                except Exception:
                    pass
        except Exception as e:
            log.info("%s не смог открыть презентацию: %s", prog_id, e)
        finally:
            try:
                app.Quit()
            except Exception:
                pass
    return None


def _lo_pdf_filter(path):
    """Для презентаций сжимаем картинки до 150 dpi: большие фото на слайдах иначе дают огромный PDF,
    и принтер получает его минутами."""
    if os.path.splitext(path)[1].lower() in (".pptx", ".ppt"):
        return ('pdf:impress_pdf_Export:{"ReduceImageResolution":{"type":"boolean","value":"true"},'
                '"MaxImageResolution":{"type":"long","value":"150"},"Quality":{"type":"long","value":"80"}}')
    return "pdf"


def _convert_with_libreoffice(path, pdf_path):
    # Отдельный профиль: если LibreOffice уже открыт (или висит окно первого запуска),
    # без него конвертация молча ничего не делает.
    prof = os.path.join(HERE, "lo_profile").replace("\\", "/")
    for soffice in find_soffice():
        if not os.path.exists(soffice):
            continue
        for attempt in (1, 2):   # самый первый запуск только создаёт профиль — тогда пробуем ещё раз
            try:
                r = subprocess.run([soffice, "-env:UserInstallation=file:///" + prof,
                                    "--headless", "--norestore", "--nologo", "--nodefault",
                                    "--convert-to", _lo_pdf_filter(path), "--outdir", os.path.dirname(path), path],
                                   timeout=180, capture_output=True,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as e:
                log.warning("LibreOffice (%s) ошибка: %s", soffice, e)
                break
            if os.path.exists(pdf_path):
                log.info("%s → PDF через LibreOffice", os.path.splitext(path)[1].upper().lstrip("."))
                return pdf_path
            out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()[:300]
            log.warning("LibreOffice попытка %d: код %s, PDF не появился. %s", attempt, r.returncode, out)
    return None


def _page_list(page_range, total):
    """«1-3,5» → [0, 1, 2, 4] (номера с нуля). Пусто — все страницы."""
    if not page_range:
        return list(range(total))
    pages = []
    for part in str(page_range).replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            pages += range(int(a), int(b) + 1)
        elif part:
            pages.append(int(part))
    return [p - 1 for p in pages if 1 <= p <= total]


def make_booklet(pdf_path, page_range=None):
    """Собирает брошюру: на каждом листе А4 (альбомном) по 2 страницы А5 с каждой стороны,
    в таком порядке, чтобы после сгиба пополам получилась книжечка. Возвращает путь к новому PDF."""
    from pypdf import PdfReader, PdfWriter, Transformation
    # pypdf 7: страницы можно менять только если они привязаны к writer —
    # поэтому сначала копируем исходник в отдельный writer
    srcw = PdfWriter(clone_from=PdfReader(pdf_path))
    src = [srcw.pages[i] for i in _page_list(page_range, len(srcw.pages))]
    if not src:
        raise ValueError("нет страниц для брошюры")
    while len(src) % 4:
        src.append(None)              # пустые страницы в конце
    n = len(src)
    W, H = 842, 595                   # А4 альбомный, в пунктах
    half = W / 2

    def place(sheet, page, left):
        if page is None:
            return
        page.transfer_rotation_to_content()
        box = page.mediabox
        pw, ph = float(box.width), float(box.height)
        k = min(half / pw, H / ph)
        x = (0 if left else half) + (half - pw * k) / 2 - float(box.left) * k
        y = (H - ph * k) / 2 - float(box.bottom) * k
        sheet.merge_transformed_page(page, Transformation().scale(k).translate(x, y))

    writer = PdfWriter()
    for i in range(n // 4):
        front = writer.add_blank_page(width=W, height=H)
        place(front, src[n - 1 - 2 * i], True)
        place(front, src[2 * i], False)
        back = writer.add_blank_page(width=W, height=H)
        place(back, src[2 * i + 1], True)
        place(back, src[n - 2 - 2 * i], False)
    out = os.path.splitext(pdf_path)[0] + "_booklet.pdf"
    with open(out, "wb") as f:
        writer.write(f)
    return out


def split_for_manual_duplex(pdf_path, page_range, copies, rotate):
    """Делит PDF на два файла: лицевые стороны и обороты (для ручного переворота).
    Копии раскладываются листами, нечётное число страниц дополняется пустой."""
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(pdf_path)
    pages = [reader.pages[i] for i in _page_list(page_range, len(reader.pages))]
    if not pages:
        raise ValueError("нет страниц для печати")
    if len(pages) % 2:
        pages.append(None)
    sheets = [(pages[i], pages[i + 1]) for i in range(0, len(pages), 2)] * copies
    fronts, backs = PdfWriter(), PdfWriter()
    w = float(pages[0].mediabox.width)
    h = float(pages[0].mediabox.height)
    for front, _ in sheets:
        fronts.add_page(front) if front is not None else fronts.add_blank_page(w, h)
    order = list(reversed(sheets)) if BACK_REVERSE else sheets
    for _, back in order:
        if back is None:
            backs.add_blank_page(w, h)
        else:
            backs.add_page(back)
            if rotate:
                backs.pages[-1].rotate(rotate)
    base = os.path.splitext(pdf_path)[0]
    paths = (base + "_fronts.pdf", base + "_backs.pdf")
    for writer, path in zip((fronts, backs), paths):
        with open(path, "wb") as f:
            writer.write(f)
    return paths[0], paths[1], len(sheets)


def wait_for_flip(oid, sheets):
    """Ждёт, пока человек перевернёт пачку и нажмёт Enter. True — можно печатать обороты."""
    log.info("=" * 60)
    log.info("📄 Заказ #%s: лицевые стороны напечатаны (%s л.).", oid, sheets)
    log.info("   Возьмите пачку из лотка, НЕ меняя порядок листов, переверните")
    log.info("   и положите в лоток подачи. Затем нажмите Enter в этом окне.")
    log.info("   (ждём %s мин.)", MANUAL_WAIT_MIN)
    log.info("=" * 60)
    print("\a", end="", flush=True)                 # звуковой сигнал
    deadline = time.time() + MANUAL_WAIT_MIN * 60
    try:
        import msvcrt                                # Windows
        while msvcrt.kbhit():
            msvcrt.getwch()                          # убрать старые нажатия
        while time.time() < deadline:
            if msvcrt.kbhit() and msvcrt.getwch() in ("\r", "\n"):
                return True
            time.sleep(0.2)
        return False
    except ImportError:
        try:
            input()
            return True
        except EOFError:
            return False


def print_manual_duplex(oid, pdf_path, page_range, copies, color, booklet):
    """Двусторонняя печать на принтере без дуплекса: лицо → переворот → оборот."""
    rotate = BACK_ROTATE_BOOKLET if booklet else BACK_ROTATE_DUPLEX
    try:
        fronts, backs, sheets = split_for_manual_duplex(pdf_path, page_range, copies, rotate)
    except Exception as e:
        return f"не удалось подготовить двустороннюю печать: {e}"
    try:
        err = print_file(fronts, 1, None, color, "single")
        if err:
            return err
        if not wait_for_flip(oid, sheets):
            return "не перевернули листы вовремя — обороты не напечатаны"
        log.info("Печатаю обороты заказа #%s", oid)
        return print_file(backs, 1, None, color, "single")
    finally:
        _remove(fronts, backs)


def expand_copies(pdf_path, copies, page_range=None, even=False):
    """PDF, в котором весь документ повторён copies раз подряд (1-2-3, 1-2-3…).
    even=True — каждая копия дополняется до чётного числа страниц, чтобы при
    двусторонней печати следующая копия начиналась с нового листа."""
    from pypdf import PdfReader, PdfWriter
    reader = PdfReader(pdf_path)
    pages = [reader.pages[i] for i in _page_list(page_range, len(reader.pages))]
    if not pages:
        raise ValueError("нет страниц для печати")
    writer = PdfWriter()
    box = pages[0].mediabox
    for _ in range(copies):
        for page in pages:
            writer.add_page(page)
        if even and len(pages) % 2:
            writer.add_blank_page(float(box.width), float(box.height))
    out = os.path.splitext(pdf_path)[0] + f"_x{copies}.pdf"
    with open(out, "wb") as f:
        writer.write(f)
    return out


def print_file(path, copies=1, page_range=None, color=False, sides="single", printer=None, tray=None, fit=False,
               paper=None, clean=True, wait=True):
    """Возвращает None при успехе или текст ошибки.
    printer/tray — куда печатать; по умолчанию основной принтер и кассета с обычной A4.
    sides: single — с одной стороны; duplex — переворот по длинному краю;
    booklet — уже собранная брошюра, переворот по короткому краю.
    Копии печатаем сами: SumatraPDF и некоторые драйверы игнорируют copies
    (например, для JPG выходила одна копия вместо семи)."""
    if not os.path.exists(SUMATRA):
        return "SumatraPDF не найден"
    copies = max(1, int(copies or 1))
    if copies > 1:
        if path.lower().endswith(".pdf"):
            try:
                many = expand_copies(path, copies, page_range, even=sides != "single")
            except Exception as e:
                return f"не удалось подготовить копии: {e}"
            try:
                return print_file(many, 1, None, color, sides, printer, tray, fit, paper)
            finally:
                _remove(many)
        for n in range(copies):                    # картинка: отдельное задание на каждую копию
            err = print_file(path, 1, page_range, color, sides, printer, tray, fit, paper, clean=n == 0)
            if err:
                return f"копия {n + 1} из {copies}: {err}"
        return None
    printer = printer or PRINTER_NAME
    plain = tray is None and printer == PRINTER_NAME     # обычный лист из кассеты (не фото)
    if plain:
        tray = pick_bin(printer, PLAIN_BIN_WORDS, "AKBARAK_PLAIN_BIN")
    settings = f"copies=1,{'color' if color else 'monochrome'}"
    if plain:
        # Кассета Canon берёт только обычную бумагу A4/A5/B5/Letter. Если у файла нестандартный
        # размер страницы, драйвер выбирал «бумагу не для кассеты» и печать вставала с ошибкой
        # «Была выбрана бумага, которую нельзя подавать из кассеты». Всегда печатаем на A4.
        settings += ",paper=A4"
    elif paper:
        settings += f",paper={paper}"
    settings += {"duplex": ",duplexlong", "booklet": ",duplexshort"}.get(sides, ",simplex")
    if tray and "," not in tray:
        settings += f",bin={tray}"
    if fit:
        settings += ",fit"
    if page_range:
        settings += f",{page_range}"
    cmd = [SUMATRA, "-print-to", printer, "-print-settings", settings, "-silent", path]
    doc = os.path.basename(path)
    gone = cancel_jobs(printer, doc) if clean else 0   # старое застрявшее задание этого же файла (перепечатка) — убрать,
    if gone:                                 # иначе принтер, «очнувшись», напечатает и его, и новое
        log.warning("Убрал из очереди «%s» %s старых заданий «%s» — не будет двойной печати", printer, gone, doc)
    # Большой цветной файл (презентация на 30 слайдов) SumatraPDF отправляет на принтер долго.
    # Раньше ждали ровно 3 минуты: заказ помечался «ошибка, возврат», а принтер потом всё равно печатал.
    # Теперь ждём по числу страниц, а если время всё-таки вышло — убираем задание из очереди,
    # чтобы «ошибка» в админке и у клиента точно означала «ничего не напечатано».
    pages = _pdf_pages(path) or 1
    limit = max(180, min(1800, 60 + pages * (25 if color else 12)))
    for attempt in (1, 2):
        log.info("Печать (попытка %s, жду до %s с): %s", attempt, limit, " ".join(cmd))
        try:
            result = subprocess.run(cmd, timeout=limit)
        except subprocess.TimeoutExpired:
            gone = cancel_jobs(printer, doc)
            log.error("SumatraPDF не успел за %s с — убрал из очереди %s заданий «%s»", limit, gone, doc)
            return f"SumatraPDF не успел отправить файл за {limit // 60} мин — задание убрано, ничего не напечатано"
        if result.returncode == 0:
            if not wait:
                return None                   # задание уже в очереди Windows; дождёмся позже
            return wait_job(printer, doc, limit=max(240, pages * (20 if color else 8)))
        log.warning("SumatraPDF вернул код %s", result.returncode)
        time.sleep(3)
    st = printer_status()
    why = f" Windows сообщает: {st}." if st != "ok" else ""
    return (f"Windows не принял задание на принтер «{printer}» (SumatraPDF, код {result.returncode}).{why} "
            "Проверьте: принтер включён, в Windows «Готов», пробная страница печатается.")


# ─────────────── Очередь печати Windows: ждём, пока задание реально напечатается ───────────────
JOB_BAD = {0x2: "ошибка", 0x20: "принтер не в сети", 0x40: "нет бумаги", 0x200: "очередь заблокирована",
           0x400: "нужно вмешательство (замятие / крышка / чернила)"}


def _jobs(printer):
    import win32print
    h = win32print.OpenPrinter(printer)
    try:
        return h, win32print.EnumJobs(h, 0, 999, 1)
    except Exception:
        win32print.ClosePrinter(h)
        raise


def cancel_jobs(printer, doc):
    """Удаляет из очереди принтера задания с этим файлом. Сколько удалил."""
    try:
        import win32print
        h, jobs = _jobs(printer)
    except Exception:
        return 0
    n = 0
    try:
        for j in jobs:
            if doc and doc in (j.get("pDocument") or ""):
                try:
                    win32print.SetJob(h, j["JobId"], 0, None, win32print.JOB_CONTROL_DELETE)
                    n += 1
                except Exception as e:
                    log.warning("Не смог удалить задание %s из очереди: %s", j.get("JobId"), e)
    finally:
        win32print.ClosePrinter(h)
    return n


def wait_job(printer, doc, limit=None):
    """Ждём, пока задание уйдёт из очереди Windows. Если оно висит с ошибкой (нет бумаги, замятие,
    принтер не в сети) дольше 40 с — удаляем его и возвращаем текст ошибки: заказ станет «не напечатан»,
    а перепечатка из админки не даст двойного листа. None — напечатано (или проверить нельзя)."""
    limit = limit or int(os.getenv("AKBARAK_JOB_WAIT", "240"))
    t0, bad_since, last = time.time(), None, ""
    while time.time() - t0 < limit:
        try:
            import win32print
            h, jobs = _jobs(printer)
            win32print.ClosePrinter(h)
        except Exception:
            return None                                   # очередь не читается — не мешаем печати
        mine = [j for j in jobs if doc in (j.get("pDocument") or "")]
        if not mine:
            return None                                   # ушло на принтер
        st = mine[0].get("Status") or 0
        bad = [txt for bit, txt in JOB_BAD.items() if st & bit]
        if bad:
            last = ", ".join(bad)
            bad_since = bad_since or time.time()
            if time.time() - bad_since > 40:
                cancel_jobs(printer, doc)
                return f"принтер не напечатал: {last}. Задание убрано из очереди, чтобы не было двойной печати"
        else:
            bad_since = None
        time.sleep(2)
    log.warning("Задание «%s» всё ещё в очереди «%s» через %s с (%s) — считаю отправленным", doc, printer, limit,
                last or "без ошибки")
    return None


def _pdf_pages(path):
    """Число страниц PDF (для расчёта, сколько ждать печать). None — не PDF или не прочиталось."""
    if not str(path).lower().endswith(".pdf"):
        return None
    try:
        from pypdf import PdfReader
        return len(PdfReader(path).pages)
    except Exception:
        return None


def _remove(*paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.unlink(p)
        except OSError:
            pass


# ─────────────────────── Сканер ───────────────────────


SCAN_PAGE_MAX_MB = 3          # один лист скана
SCAN_UPLOAD_MAX_MB = 22       # весь скан (сервер принимает до 25 МБ)


def _wia_set(item, prop_id, name, value):
    """Ставит настройку сканера по номеру (не зависит от языка Windows), иначе по имени."""
    for key in (prop_id, name):
        try:
            item.Properties(key).Value = value
            return True
        except Exception:
            pass
    log.warning("Сканер не принял настройку %s = %s", name, value)
    return False


def scan_to_jpeg(order_id, dpi, color=False, sheet=1):
    """Сканирует лист со стекла. Сканер после печати или сна часто отвечает «занят» —
    поэтому до 3 попыток с паузой, прежде чем сдаться."""
    for attempt in range(1, 4):
        path = _scan_once(order_id, dpi, color, sheet)
        if path:
            return path
        if attempt < 3:
            log.warning("Заказ #%s: сканер не ответил (попытка %s из 3), жду и пробую снова…", order_id, attempt)
            time.sleep(4)
    return None


def _scan_once(order_id, dpi, color=False, sheet=1):
    """Одна попытка сканирования (цвет или оттенки серого). Возвращает путь к JPEG или None."""
    try:
        import win32com.client
        from PIL import Image

        dm = win32com.client.Dispatch("WIA.DeviceManager")
        # Сканеров в Windows может быть несколько (старый Pantum остаётся в системе,
        # даже когда отключён). Сначала пробуем сканер той же марки, что принтер
        # по умолчанию, потом остальные; отключённые («не в режиме ONLINE») пропускаем.
        infos = []
        for i in range(dm.DeviceInfos.Count):
            info = dm.DeviceInfos.Item(i + 1)
            if info.Type == 1:
                try:
                    name = str(info.Properties("Name").Value)
                except Exception:
                    name = ""
                infos.append((name, info))
        # Порядок: 1) сканер из scanner.txt / AKBARAK_SCANNER (часть названия);
        # 2) отдельный сканер (не той марки, что принтер) — его ставят специально, в нишу терминала;
        # 3) сканер, встроенный в принтер.
        want = (os.environ.get("AKBARAK_SCANNER") or "").strip().lower()
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "scanner.txt"), encoding="utf-8") as f:
                want = f.read().strip().lower() or want
        except OSError:
            pass
        brand = (PRINTER_NAME.split() or [""])[0].lower()

        def rank(t):
            n = t[0].lower()
            if want and want in n:
                return 0
            return 2 if brand and brand in n else 1
        infos.sort(key=rank)
        if sheet == 1:
            log.info("Сканеры в Windows: %s", ", ".join(n or "без имени" for n, _ in infos) or "нет")
        scanner = None
        for name, info in infos:
            try:
                scanner = info.Connect()
                log.info("Сканер: %s", name or "без имени")
                break
            except Exception as e:
                log.warning("Сканер «%s» недоступен, пробую следующий: %s", name, e)
        if not scanner:
            log.error("Сканер не найден! Проверьте, что принтер со сканером включён и подключён по USB.")
            return None

        item = scanner.Items(1)
        # Порядок важен: смена режима сбрасывает разрешение, поэтому сначала режим, потом dpi.
        # Режимы WIA: 1 — цвет, 2 — оттенки серого, 4 — чёрно-белый текст (1 бит, плохо для документов).
        _wia_set(item, "6146", "Current Intent", 1 if color else 2)
        _wia_set(item, "4103", "Data Type", 3 if color else 2)        # 3 — цвет, 2 — серый
        _wia_set(item, "4104", "Bits Per Pixel", 24 if color else 8)
        _wia_set(item, "6147", "Horizontal Resolution", dpi)
        _wia_set(item, "6148", "Vertical Resolution", dpi)

        image = item.Transfer("{B96B3CAB-0728-11D3-9D7B-0000F81EF32E}")
        tmp_path = os.path.join(tempfile.gettempdir(), f"scan_{order_id}_{sheet}.jpg")
        _remove(tmp_path)
        image.SaveFile(tmp_path)
        if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            return None

        img = Image.open(tmp_path).convert("RGB" if color else "L")
        # Хорошее качество; жмём сильнее, только если лист вышел очень тяжёлым
        quality = 90
        while True:
            img.save(tmp_path, "JPEG", quality=quality, dpi=(dpi, dpi))
            if os.path.getsize(tmp_path) <= SCAN_PAGE_MAX_MB * 1024 * 1024 or quality <= 70:
                break
            quality -= 10
        return tmp_path
    except Exception as e:
        log.exception("Ошибка сканирования: %s", e)
        return None


# ─────────────────────── Обработка заказов ───────────────────────

finished = set()  # заказы, которые уже выполнены, но сервер мог не узнать об этом


def kind_of(order):
    t = order.get("order_type")
    if t:
        return t
    name = order.get("file_name") or ""
    return name if name in ("scan", "copy") else "print"


def wait_next_sheet(oid, sheet):
    """Ждёт, пока студент положит лист № sheet и нажмёт кнопку на экране или в телефоне."""
    deadline = time.time() + SCAN_WAIT_MIN * 60
    log.info("Заказ #%s: ждём лист %s (кнопка «Сканировать» на экране или в телефоне)", oid, sheet)
    while time.time() < deadline:
        resp = api("GET", f"/scan_go/{oid}", timeout=10)
        if resp is not None and resp.ok:
            d = resp.json()
            if d.get("status") not in (None, "printing"):
                return False                          # заказ отменили
            if int(d.get("go") or 1) >= sheet:
                return True
        time.sleep(1.5)
    return False


def scan_sheets(oid, sheets, dpi, color):
    """Сканирует листы по одному. Возвращает список путей к JPEG (может быть меньше sheets,
    если студент ушёл, не положив следующий лист)."""
    paths = []
    for sheet in range(1, sheets + 1):
        if sheet > 1:
            api("POST", f"/scan_progress/{oid}", json={"done": sheet - 1}, timeout=10)
            if not wait_next_sheet(oid, sheet):
                log.warning("Заказ #%s: следующий лист не положили — отсканировано %s из %s",
                            oid, len(paths), sheets)
                break
        path = scan_to_jpeg(oid, dpi, color, sheet)
        if not path:
            break
        paths.append(path)
        log.info("Заказ #%s: лист %s из %s отсканирован", oid, sheet, sheets)
    api("POST", f"/scan_progress/{oid}", json={"done": len(paths)}, timeout=10)
    return paths


def images_to_pdf(paths, out_path, dpi, repeat=1, max_mb=None):
    """Склеивает сканы в один PDF. repeat — сколько раз повторить весь комплект (для копий).
    max_mb — если файл вышел тяжелее, пересобираем с меньшим размером (для загрузки на сервер)."""
    from PIL import Image
    base = [Image.open(p) for p in paths]
    base = [im if im.mode in ("RGB", "L") else im.convert("RGB") for im in base]
    scale, quality = 1.0, 88
    while True:
        images = base if scale == 1.0 else [im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
                                            for im in base]
        images = images * repeat
        images[0].save(out_path, "PDF", save_all=True, append_images=images[1:],
                       resolution=dpi * scale, quality=quality)
        if not max_mb or os.path.getsize(out_path) <= max_mb * 1024 * 1024 or scale < 0.4:
            return out_path
        scale, quality = scale * 0.75, 75


def _span(prof, lo, hi, gap):
    """Самый длинный непрерывный участок профиля, где «чернила» есть, но это не сплошная полоса."""
    best, start, last = None, None, None
    for i, v in enumerate(prof):
        if lo < v < hi:
            if start is None or i - last > gap:
                start = i
            last = i
            if best is None or last - start > best[1] - best[0]:
                best = (start, last)
    return best


def _crop_document(img):
    """Находит документ (карту) на белом фоне скана и вырезает его.
    Тёмные полосы по краям стекла и тени крышки не мешают: они тянутся через весь лист,
    а карта — нет. Если карту найти не удалось, возвращает None."""
    from PIL import Image, ImageFilter, ImageOps
    k = 4
    small = ImageOps.grayscale(img).resize((img.width // k, img.height // k)).filter(ImageFilter.MedianFilter(5))
    mask = small.point(lambda v: 255 if v < 238 else 0)
    w, h = mask.size

    def only(box):                                        # маска, где оставлен только участок box
        m = Image.new("L", (w, h), 0)
        m.paste(mask.crop(box), box[:2])
        return m

    def cols(m):
        return list(m.resize((w, 1), Image.BOX).getdata())

    def rows(m):
        return list(m.resize((1, h), Image.BOX).getdata())

    lo, hi = 0.03 * 255, 0.75 * 255
    xs = _span(cols(mask), lo, hi, w // 30)
    if not xs:
        return None
    ys = _span(rows(only((xs[0], 0, xs[1] + 1, h))), 0.02 * 255, hi, h // 30)
    if not ys:
        return None
    xs2 = _span(cols(only((0, ys[0], w, ys[1] + 1))), 0.01 * 255, hi, w // 30)
    if xs2:
        xs = xs2
    bw, bh = xs[1] - xs[0], ys[1] - ys[0]
    if bw < w * 0.12 or bh < h * 0.06 or (bw > w * 0.9 and bh > h * 0.9):
        return None
    pad = 3
    box = (max(0, (xs[0] - pad) * k), max(0, (ys[0] - pad) * k),
           min(img.width, (xs[1] + pad) * k), min(img.height, (ys[1] + pad) * k))
    return img.crop(box)


def compose_idcard(paths, dpi, color, out_path):
    """Лицевая и обратная сторона на одном листе А4: в верхней части, одна под другой,
    в натуральную величину, отступ сверху 2 см, между сторонами 1 см."""
    from PIL import Image
    mode = "RGB" if color else "L"
    cm = dpi / 2.54
    page_w, page_h = int(21.0 * cm), int(29.7 * cm)       # А4
    sheet = Image.new(mode, (page_w, page_h), "white")
    top, gap, side_margin = int(2 * cm), int(1 * cm), int(1.5 * cm)
    slot_h = (page_h - 2 * top - gap) // 2
    y = top
    for p in paths[:2]:
        src = Image.open(p).convert(mode)
        side = _crop_document(src)
        if side is None:
            log.warning("ID-карта: не нашёл края документа на скане — кладу скан целиком")
            side = src
        f = min(1.0, (page_w - 2 * side_margin) / side.width, slot_h / side.height)
        if f < 1.0:
            side = side.resize((int(side.width * f), int(side.height * f)), Image.LANCZOS)
        sheet.paste(side, ((page_w - side.width) // 2, y))
        y += side.height + gap
    sheet.save(out_path, "JPEG", quality=90, dpi=(dpi, dpi))
    return out_path


def handle_scan(oid, order):
    sheets = int(order.get("pages") or 1)
    color = order.get("print_type") == "color"
    if order.get("sides") == "idcard":
        paths = scan_sheets(oid, 2, SCAN_DPI, color)
        if not paths:
            return "не удалось отсканировать"
        sheet = compose_idcard(paths, SCAN_DPI, color, os.path.join(tempfile.gettempdir(), f"id_{oid}.jpg"))
        pdf = images_to_pdf([sheet], os.path.join(tempfile.gettempdir(), f"scan_{oid}.pdf"), SCAN_DPI,
                            max_mb=SCAN_UPLOAD_MAX_MB)
        try:
            with open(pdf, "rb") as f:
                resp = api("POST", f"/scan_upload/{oid}", files={"file": f}, timeout=180)
            if resp is None or not resp.ok:
                return "не удалось загрузить скан на сервер"
            return None
        finally:
            _remove(*paths, sheet, pdf)
    paths = scan_sheets(oid, sheets, SCAN_DPI, color)
    if not paths:
        return "не удалось отсканировать"
    upload = paths[0]
    if len(paths) > 1:
        upload = images_to_pdf(paths, os.path.join(tempfile.gettempdir(), f"scan_{oid}.pdf"), SCAN_DPI,
                               max_mb=SCAN_UPLOAD_MAX_MB)
    try:
        with open(upload, "rb") as f:
            resp = api("POST", f"/scan_upload/{oid}", files={"file": f}, timeout=180)
        if resp is None or not resp.ok:
            return "не удалось загрузить скан на сервер"
        return None
    finally:
        _remove(*paths, upload if upload not in paths else None)


def handle_copy(oid, order):
    sheets = int(order.get("pages") or 1)
    copies = int(order.get("copies") or 1)
    color = order.get("print_type") == "color"
    if order.get("sides") == "idcard":
        paths = scan_sheets(oid, 2, COPY_DPI, color)
        if not paths:
            return "не удалось отсканировать документ"
        sheet = compose_idcard(paths, COPY_DPI, color, os.path.join(tempfile.gettempdir(), f"id_{oid}.jpg"))
        try:
            return print_file(sheet, copies, color=color)
        finally:
            _remove(*paths, sheet)
    paths = scan_sheets(oid, sheets, COPY_DPI, color)
    if not paths:
        return "не удалось отсканировать оригинал"
    pdf = None
    try:
        if len(paths) == 1:
            return print_file(paths[0], copies, color=color)
        # весь комплект по порядку, столько раз, сколько копий
        pdf = images_to_pdf(paths, os.path.join(tempfile.gettempdir(), f"copy_{oid}.pdf"), COPY_DPI, copies)
        return print_file(pdf, 1, color=color)
    finally:
        _remove(*paths, pdf)


# ─────────────── Предподготовка: файл скачан и переведён в PDF, пока студент платит ───────────────
PREP = {}                         # id заказа → (скачанный файл, файл для печати, когда готов)
PREP_LOCK = threading.Lock()
PREP_TTL = 40 * 60                # неоплаченный заказ закрывается через 30 мин — держим чуть дольше


def take_prepared(oid):
    with PREP_LOCK:
        item = PREP.pop(oid, None)
    if item and os.path.exists(item[1]):
        log.info("Заказ #%s: файл был подготовлен заранее — печатаю сразу", oid)
        return item[0], item[1]
    if item:
        _remove(item[0], item[1])
    return None, None


def prefetch_loop():
    """Смотрит заказы, которые ещё не оплачены (или ждут код выдачи), и готовит их файлы заранее."""
    time.sleep(10)
    while True:
        try:
            resp = api("GET", "/api/prefetch", params={"terminal": TERMINAL_ID}, timeout=15)
            items = resp.json().get("orders", []) if resp is not None and resp.status_code == 200 else []
            for o in items:
                oid = o.get("id")
                with PREP_LOCK:
                    known = oid in PREP or oid in _ACTIVE
                if known:
                    continue
                src = download_file(oid, o.get("file_name"))
                if not src:
                    continue
                try:
                    printable = to_printable(src)
                except Exception as e:
                    log.info("Заранее не подготовил #%s (%s) — подготовлю при печати", oid, e)
                    _remove(src)
                    continue
                if not printable:
                    _remove(src)
                    continue
                with PREP_LOCK:
                    if oid in _ACTIVE:            # пока готовили, заказ уже взяли в печать обычным путём
                        _remove(src, printable if printable != src else None)
                        continue
                    PREP[oid] = (src, printable, time.time())
                log.info("Заказ #%s подготовлен заранее (%s)", oid, os.path.basename(printable))
            now_t = time.time()
            with PREP_LOCK:
                old = [k for k, v in PREP.items() if now_t - v[2] > PREP_TTL]
                for k in old:                     # так и не оплатили — убираем
                    v = PREP.pop(k)
                    _remove(v[0], v[1] if v[1] != v[0] else None)
        except Exception as e:
            log.warning("Предподготовка: %s", e)
        time.sleep(3)


def handle_print(oid, order):
    src, printable = take_prepared(oid)
    if not src:
        src = download_file(oid, order.get("file_name"))
    if not src:
        return "не удалось скачать файл с сервера"
    booklet = None
    color = order.get("print_type") == "color"
    sides = order.get("sides") or "single"
    copies = int(order.get("copies") or 1)
    try:
        printable = printable or to_printable(src)
        if not printable:
            return "не удалось открыть DOC/DOCX: установите Word, WPS Office или LibreOffice"
        if order.get("order_type") == "photo":
            kind = photo_kind(order.get("photo_format"))
            printer, tray, paper = photo_target(kind)
            try:
                ready = prepare_photo(printable, kind, oid)
            except Exception as e:
                log.warning("Заказ #%s: не удалось подготовить фото (%s), печатаю как есть", oid, e)
                ready = printable
            log.info("Заказ #%s: фото %s (%s) → «%s», лоток: %s, бумага: %s", oid, order.get("photo_format"),
                     kind, printer, tray or "по настройкам принтера", paper or "по настройкам принтера")
            try:
                return print_file(ready, copies, None, True, "single", printer, tray or "", fit=True, paper=paper)
            finally:
                if ready != printable:
                    _remove(ready)
        if not printable.lower().endswith(".pdf"):
            sides = "single"              # картинка — одна страница
            # JPG/PNG на обычный лист: SumatraPDF с некоторыми картинками (CMYK, прозрачный PNG,
            # огромное разрешение, поворот из EXIF) выдавал пустой лист. Делаем из картинки PDF A4.
            try:
                pdf = image_to_a4_pdf(printable, oid)
                if pdf:
                    if printable != src:
                        _remove(printable)
                    printable = pdf
            except Exception as e:
                log.warning("Заказ #%s: не смог сделать PDF из картинки (%s) — печатаю как есть", oid, e)
        if sides == "booklet":
            try:
                booklet = make_booklet(printable, order.get("page_range"))
            except Exception as e:
                return f"не удалось собрать брошюру: {e}"
            if manual_duplex():
                return print_manual_duplex(oid, booklet, None, copies, color, True)
            return print_file(booklet, copies, None, color, "booklet")
        if sides == "duplex" and manual_duplex():
            return print_manual_duplex(oid, printable, order.get("page_range"), copies, color, False)
        if copies == 1 and printable.lower().endswith(".pdf"):
            parts = split_chunks(printable, order.get("page_range"), sides)
            if len(parts) > 1:
                return print_in_chunks(oid, parts, color, sides)
        return print_file(printable, copies, order.get("page_range"), color, sides)
    finally:
        _remove(src, printable if printable != src else None, booklet)


# ─────────────── Большие файлы — кусками, чтобы короткие заказы не ждали ───────────────
CHUNK_PAGES = int(os.getenv("AKBARAK_CHUNK_PAGES", "20"))
SQUEEZE_MAX_SHEETS = 10                   # между частями влезают только короткие заказы
_ACTIVE = set()                           # заказы, которые сейчас в работе (чтобы не взять их дважды)


def split_chunks(pdf_path, page_range, sides):
    """Длинный PDF → несколько файлов по CHUNK_PAGES страниц (для двусторонней — чётное число).
    Короткий файл — один кусок, ничего не режем."""
    try:
        from pypdf import PdfReader, PdfWriter
        reader = PdfReader(pdf_path)
        pages = _page_list(page_range, len(reader.pages))
    except Exception as e:
        log.warning("Не смог разрезать файл на части (%s) — печатаю целиком", e)
        return [pdf_path]
    size = CHUNK_PAGES + (CHUNK_PAGES % 2 if sides != "single" else 0)
    if len(pages) <= size + 2:
        return [pdf_path]
    parts = []
    for n in range(0, len(pages), size):
        w = PdfWriter()
        for p in pages[n:n + size]:
            w.add_page(reader.pages[p])
        out = f"{os.path.splitext(pdf_path)[0]}_part{n // size + 1}.pdf"
        with open(out, "wb") as f:
            w.write(f)
        parts.append(out)
    return parts


def print_in_chunks(oid, parts, color, sides):
    """Части отправляем в очередь принтера одну за другой БЕЗ пауз — принтер печатает непрерывно.
    Паузу делаем, только если у терминала ждёт короткий заказ: дожидаемся конца текущей части,
    печатаем короткий и продолжаем."""
    sent = []
    try:
        for n, part in enumerate(parts, 1):
            log.info("Заказ #%s: часть %s из %s", oid, n, len(parts))
            err = print_file(part, 1, None, color, sides, wait=False)
            if err:
                return f"часть {n} из {len(parts)}: {err}"
            sent.append(part)
            if n < len(parts) and short_orders_waiting(oid):
                for p in sent:                       # дать допечататься уже отправленному
                    werr = wait_job(PRINTER_NAME, os.path.basename(p))
                    if werr:
                        return f"часть {n} из {len(parts)}: {werr}"
                sent.clear()
                squeeze_short_orders(oid)
        for p in sent:
            werr = wait_job(PRINTER_NAME, os.path.basename(p))
            if werr:
                return werr
        return None
    finally:
        _remove(*parts)


def short_orders_waiting(current_id):
    try:
        return any(o.get("id") != current_id and o.get("id") not in _ACTIVE
                   and int(o.get("pages") or 1) * int(o.get("copies") or 1) <= SQUEEZE_MAX_SHEETS
                   for o in get_new_orders())
    except Exception:
        return False


def squeeze_short_orders(current_id):
    try:
        orders = get_new_orders()
    except Exception:
        return
    for o in orders:
        sheets = int(o.get("pages") or 1) * int(o.get("copies") or 1)
        if o.get("id") == current_id or o.get("id") in _ACTIVE or sheets > SQUEEZE_MAX_SHEETS:
            continue
        log.info("Пропускаю вперёд короткий заказ #%s (%s лист.) между частями #%s", o.get("id"), sheets, current_id)
        process(o)
        _SQUEEZED.add(o.get("id"))


_SQUEEZED = set()    # пропущены вперёд между частями: в старом списке основного цикла их надо пропустить один раз


def process(order):
    oid = order["id"]
    if oid in _ACTIVE:
        return
    refresh_printer()
    if oid in finished:  # уже напечатан, просто сообщаем серверу ещё раз
        if report(oid, "done"):
            finished.discard(oid)
        return
    if oid in _SQUEEZED:  # уже напечатан между частями большого файла — список основного цикла устарел
        _SQUEEZED.discard(oid)
        return

    kind = kind_of(order)
    log.info("Заказ #%s: %s, %s, %s коп., %s сом", oid, kind, order.get("file_name"),
             order.get("copies"), order.get("total"))
    report(oid, "printing")

    _ACTIVE.add(oid)
    try:
        if kind == "scan":
            error = handle_scan(oid, order)
        elif kind == "copy":
            error = handle_copy(oid, order)
        else:
            error = handle_print(oid, order)
    finally:
        _ACTIVE.discard(oid)

    if error:
        log.error("❌ Заказ #%s: %s", oid, error)
        report(oid, "failed", error)
    else:
        log.info("✅ Заказ #%s выполнен", oid)
        if kind != "scan":  # скан сервер отмечает сам при загрузке
            finished.add(oid)
            if report(oid, "done"):
                finished.discard(oid)


# ─────────────────────── Канал к МБанку (MKassa) ───────────────────────
# MKassa не пускает зарубежные IP, а наш сервер за рубежом. Ноутбук терминала в КР
# забирает у сервера готовый запрос, отправляет его в MKassa и возвращает ответ.
# Работает в отдельном потоке и не мешает печати. Ходит только на api.mkassa.kg.

MKASSA_PREFIX = "https://api.mkassa.kg/api/partners/"


def mkassa_relay_loop():
    s = requests.Session()
    s.headers["X-Worker-Key"] = WORKER_KEY
    warned = False
    while True:
        try:
            r = s.get(f"{SERVER}/mkassa/relay/next", params={"terminal": TERMINAL_ID}, timeout=40)
            if r.status_code != 200:
                if r.status_code == 403 and not warned:
                    log.warning("МБанк-канал: сервер не принял ключ терминала (worker_key.txt)")
                    warned = True
                time.sleep(2 if r.status_code == 204 else 15)
                continue
            job = r.json()
            out = {"id": job.get("id")}
            url = str(job.get("url", ""))
            if not url.startswith(MKASSA_PREFIX) or job.get("method") not in ("GET", "POST", "PUT"):
                out["error"] = "запрещённый адрес"
            else:
                try:
                    m = requests.request(job["method"], url, headers=job.get("headers") or {},
                                         json=job.get("json"), timeout=18)
                    out.update(status=m.status_code, text=m.text[:20000])
                except Exception as e:
                    out["error"] = str(e)[:300]
            s.post(f"{SERVER}/mkassa/relay/result", json=out, timeout=15)
            log.info("МБанк: %s %s → %s", job.get("method"), url.replace(MKASSA_PREFIX, ""),
                     out.get("status", out.get("error")))
        except Exception as e:
            log.debug("МБанк-канал: %s", e)
            time.sleep(5)


# ─────────────────────── Экран терминала всегда сверху ───────────────────────
# При печати драйвер (монитор состояния Canon) и другие окна выскакивают поверх экрана,
# появляется панель задач Windows — студент может свернуть экран. Раз в 2 секунды
# возвращаем окно киоска наверх. Не трогаем, пока экран свёрнут из админки (kiosk_off.txt).

def _kiosk_window():
    import win32api, win32con, win32gui, win32process
    found = []

    def cb(h, _):
        try:
            if not win32gui.IsWindowVisible(h) or win32gui.GetClassName(h) != "Chrome_WidgetWin_1":
                return True
            if not win32gui.GetWindowText(h):
                return True
            # Экран терминала (--kiosk) — окно без заголовка; обычный Chrome (скачать драйвер) не трогаем
            if win32gui.GetWindowLong(h, win32con.GWL_STYLE) & win32con.WS_CAPTION:
                return True
            _, pid = win32process.GetWindowThreadProcessId(h)
            hp = win32api.OpenProcess(0x0400 | 0x0010, False, pid)
            try:
                exe = win32process.GetModuleFileNameEx(hp, 0).lower()
            finally:
                win32api.CloseHandle(hp)
            if exe.endswith(("chrome.exe", "msedge.exe")):
                found.append(h)
        except Exception:
            pass
        return True

    win32gui.EnumWindows(cb, None)
    return found[0] if found else None


def kiosk_guard_loop():
    try:
        import win32con, win32gui, win32com.client
    except ImportError:
        return
    last_focus = 0.0
    while True:
        time.sleep(2)
        try:
            if os.path.exists(KIOSK_OFF_FLAG):
                continue
            h = _kiosk_window()
            if not h:
                continue
            if win32gui.IsIconic(h):
                win32gui.ShowWindow(h, win32con.SW_RESTORE)
                log.info("Экран терминала был свёрнут — вернул")
            win32gui.SetWindowPos(h, win32con.HWND_TOPMOST, 0, 0, 0, 0,
                                  win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
            if win32gui.GetForegroundWindow() != h and time.time() - last_focus > 8:
                last_focus = time.time()
                win32com.client.Dispatch("WScript.Shell").SendKeys("%")   # Windows разрешает сменить фокус
                win32gui.SetForegroundWindow(h)
        except Exception as e:
            log.debug("kiosk guard: %s", e)


def install_photo_libs():
    """QR Instagram и поиск лица для фото на документы. Ставим в фоне, печать не ждёт.
    Пока библиотеки нет, фото печатаются без QR и с обычной обрезкой."""
    for mod, pkg, why in (("qrcode", "qrcode", "QR Instagram на фото"),
                          ("cv2", "opencv-python-headless<5", "поиск лица на фото на документы")):
        try:
            __import__(mod)
            continue
        except ImportError:
            pass
        log.info("Фоном ставлю %s (%s) — печать при этом работает", pkg, why)
        try:
            r = subprocess.run([sys.executable, "-m", "pip", "install", pkg, "--quiet", "--disable-pip-version-check"],
                               capture_output=True, text=True, timeout=1200)
            if r.returncode == 0:
                log.info("✓ %s установлен", pkg)
            else:
                log.warning("Не удалось поставить %s: %s", pkg, (r.stderr or r.stdout or "").strip()[-300:])
        except Exception as e:
            log.warning("Не удалось поставить %s: %s", pkg, e)


def main():
    log.info("🖨 АкБарак авто-печать запущена (версия %s). Терминал: %s, принтер: %s", VERSION, TERMINAL_ID, PRINTER_NAME)
    if not os.getenv("AKBARAK_TERMINAL"):
        log.warning("⚠ Номер терминала НЕ задан на этом компьютере (%s) — взят %s по умолчанию. "
                    "Если это второй терминал, запустите setup.bat и введите его номер, иначе он будет "
                    "печатать чужие заказы.", socket.gethostname(), TERMINAL_ID)
    log.info("SumatraPDF: %s", "найден" if os.path.exists(SUMATRA) else "НЕ НАЙДЕН!")
    _so = find_soffice()
    log.info("LibreOffice (печать Word): %s", _so[0] if _so else "НЕ НАЙДЕН — DOC/DOCX печататься не будут")
    log.info("Лотки принтера: %s", ", ".join(printer_bins(PRINTER_NAME)) or "не удалось узнать")
    log.info("Обычная A4 → лоток: %s", pick_bin(PRINTER_NAME, PLAIN_BIN_WORDS, "AKBARAK_PLAIN_BIN") or "по настройкам принтера")
    ensure_photo_printer()
    threading.Thread(target=install_photo_libs, daemon=True).start()   # в фоне: печать работает сразу
    _pp, _pb, _ = photo_target()
    log.info("Фото 10×15 → принтер «%s», лоток: %s", _pp, _pb or "по настройкам принтера")
    if _pp == PRINTER_NAME:
        log.warning("⚠ Отдельного фото-принтера нет — фото пойдут с настройками обычной бумаги A4. "
                    "Создайте «%s» (инструкция в начале print_worker.py).", PHOTO_PRINTER_DEFAULT_NAME)
    else:
        _paper = photo_paper_name(_pp)
        if is_10x15(_paper):
            log.info("Фото-принтер: бумага по умолчанию «%s» ✓", _paper)
        else:
            log.warning("⚠ У «%s» по умолчанию бумага «%s», а нужна 10×15 — поправьте в «Настройке печати»",
                        _pp, _paper or "?")
    _a5 = photo_printer(a5=True)
    log.info("Фото 15×21 → %s", f"принтер «{_a5}»" if _a5 else f"«{_pp}» с бумагой A5")
    log.info("Ключ терминала: %s", "задан" if WORKER_KEY else "не задан")
    c = printer_is_color()
    log.info("Цветной принтер: %s", {True: "да", False: "НЕТ — цветная печать на этом терминале скрыта", None: "не удалось узнать"}[c])
    log.info("Двусторонняя печать: %s", "вручную (переворачивать пачку)" if manual_duplex() else "автоматически — принтер сам")

    if WORKER_KEY:
        threading.Thread(target=mkassa_relay_loop, daemon=True).start()
        log.info("Канал оплаты МБанк: включён")
    else:
        log.info("Канал оплаты МБанк: выключен (нет worker_key.txt)")

    threading.Thread(target=kiosk_guard_loop, daemon=True).start()
    threading.Thread(target=prefetch_loop, daemon=True).start()     # готовим файлы, пока студент платит
    log.info("Защита экрана: окно терминала держится поверх всех окон")

    # Сигнал «я на связи» шлём из отдельного потока. Раньше он шёл из того же цикла, что и печать:
    # пока печатался длинный цветной файл (несколько минут), сигналов не было, сервер решал,
    # что терминал пропал, и экран писал «терминал временно не работает» прямо во время печати.
    beat_wake = threading.Event()

    def heartbeat_loop():
        while True:
            try:
                send_heartbeat(CUR_STATUS["v"])
            except Exception as e:
                log.debug("heartbeat: %s", e)
            beat_wake.wait(HEARTBEAT_INTERVAL)
            beat_wake.clear()

    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=self_update_loop, daemon=True).start()
    while True:
        if UPDATE_READY.is_set():
            log.info("♻ Перезапуск ради обновления (печать не идёт)")
            os._exit(0)
        try:
            refresh_printer()                 # сменили принтер по умолчанию — подхватываем сразу
            status = stable_printer_status()
            if status != CUR_STATUS["v"]:
                CUR_STATUS["v"] = status
                beat_wake.set()               # статус сменился — сообщаем сразу

            if status != "ok":
                # Принтер не готов — заказы не берём, они спокойно ждут в очереди.
                log.warning("Принтер не готов: %s", status)
                get_new_orders()  # отмечаемся на сервере, что терминал жив
            else:
                t_poll = time.time()
                orders = get_new_orders(wait=20)      # ждём заказ на сервере, без пауз
                if not orders and time.time() - t_poll < 2:
                    time.sleep(CHECK_INTERVAL)        # сервер не ждал (нет сети / старый сервер) — не долбим его
                for order in orders:
                    t0 = time.time()
                    process(order)
                    log.info("Заказ #%s обработан за %.0f с", order.get("id"), time.time() - t0)
                if orders:
                    continue                          # сразу смотрим, нет ли следующего
        except Exception as e:
            log.exception("Непредвиденная ошибка: %s", e)
            time.sleep(CHECK_INTERVAL)
            continue
        if status != "ok":
            time.sleep(CHECK_INTERVAL)


if __name__ == "__main__":
    main()
