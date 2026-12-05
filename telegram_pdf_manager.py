"""
telegram_pdf_manager.py

One combined app that replaces:
    - Download pdf(not private group).py
    - download pdf(private group and range).py
    - Download.py
    - download_pdfs(range not private group).py
    - rename_pdfs.py
    - verify_pdfs.py

It has three steps, all in one window:
    1. DOWNLOAD  - connect to a public or private Telegram channel/group,
                   optionally only grab chapters in a number range, and
                   download every PDF with retries.
    2. VERIFY    - automatically runs right after downloading. Checks every
                   PDF actually opens and isn't broken/incomplete.
    3. RENAME    - completely optional, separate button. Renames the PDFs
                   with a zero-padded number prefix so CDisplay/CDisplayEx
                   reads them in the correct order.

The Download tab shows a live, download-manager style list: files that are
downloading right now sit at the top with their own progress bars, then
anything that needs attention, then what's up next, then what's completed.

Nothing about how the original scripts talked to Telegram or checked PDFs
was changed - this file just puts a GUI in front of the same logic and
lets one setting (Public/Private, filter on/off) pick which code path
runs, instead of you having four separate files.

FIRST-TIME USE:
    - Fill in your API ID / API Hash / Session name on the Settings tab
      and click Save. These are the same values you already used before.
    - If this Telegram account has never logged in under that session
      name, Telegram will ask you to log in the FIRST time you click
      "Start Download". That login prompt appears in the terminal/console
      window this app was launched from (not a popup), so keep an eye on
      it the very first run. After that, it's saved and you won't be
      asked again.
"""

import sys
import os

# A windowed .exe has no console, so sys.stdout / sys.stderr can be None.
# Point them at "nowhere" so print() and error tracebacks never crash the app.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

import asyncio
import json
import queue
import re
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
from collections import deque
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import DocumentAttributeFilename

# ============================================================
# WHERE SETTINGS + LOGIN SESSIONS ARE STORED
# ============================================================

APP_FOLDER = Path.home() / ".telegram_pdf_manager"
APP_FOLDER.mkdir(exist_ok=True)

CONFIG_PATH = APP_FOLDER / "config.json"

DEFAULT_DOWNLOAD_FOLDER = str(Path.home() / "Downloads" / "PDFs")

DEFAULT_CONFIG = {
    "api_id": "",
    "api_hash": "",
    "session_name": "telegram_pdf_manager",
    "download_folder": DEFAULT_DOWNLOAD_FOLDER,
    "max_workers": 5,
    "max_retries": 5,
    "pdf_password": "",
}


def load_config():
    """Read saved settings from disk, filling in defaults for anything missing."""
    config = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text())
            config.update(saved)
        except Exception:
            pass  # if the file is corrupted, just fall back to defaults
    return config


def save_config(config):
    CONFIG_PATH.write_text(json.dumps(config, indent=2))


def existing_session_files():
    """Find .session files already sitting in the app folder or home folder,
    so you can reuse a login you already did with one of the old scripts."""
    found = set()
    for folder in (APP_FOLDER, Path.home(), Path.cwd()):
        try:
            for f in folder.glob("*.session"):
                found.add(f.stem)
        except Exception:
            pass
    return sorted(found)


# ============================================================
# SHARED HELPERS
# (identical to what your original scripts did - just no longer
#  copy-pasted four times)
# ============================================================

def get_filename(message):
    """Get the original filename of the Telegram document."""
    if message.document:
        for attribute in message.document.attributes:
            if isinstance(attribute, DocumentAttributeFilename) and attribute.file_name:
                return attribute.file_name
    return f"{message.id}.pdf"


def is_pdf(message):
    """Return True if the Telegram message contains a PDF."""
    if not message.document:
        return False
    if message.document.mime_type == "application/pdf":
        return True
    return get_filename(message).lower().endswith(".pdf")


def clean_filename(filename):
    """Remove characters that Windows does not allow in filenames."""
    invalid_characters = '<>:"/\\|?*'
    for character in invalid_characters:
        filename = filename.replace(character, "_")
    return filename


def short_error(error):
    """One short line describing an exception (shown in the download list)."""
    text = str(error).strip().splitlines()[0] if str(error).strip() else ""
    return (text or type(error).__name__)[:120]


# Matches "Chapter 176", "Ch.176", "Ch_176", "ch176", etc.
CHAPTER_KEYWORD_PATTERN = re.compile(
    r"(?:chapter|chap|ch)[\s_.\-]*?(\d+(?:\.\d+)?)", re.IGNORECASE
)
# Fallback: just grab the first number in the filename
FALLBACK_NUMBER_PATTERN = re.compile(r"(\d+(?:\.\d+)?)")


def extract_chapter_number(filename):
    """Pull a chapter number out of a filename. Returns a float or None."""
    match = CHAPTER_KEYWORD_PATTERN.search(filename)
    if match:
        return float(match.group(1))
    match = FALLBACK_NUMBER_PATTERN.search(filename)
    if match:
        return float(match.group(1))
    return None


def natural_sort_key(name: str):
    """Splits a filename into text/number chunks so files sort by their
    real numeric value instead of character-by-character (used by rename)."""
    parts = re.split(r"(\d+)", name)
    key = []
    for p in parts:
        if p.isdigit():
            key.append((1, int(p)))
        else:
            key.append((0, p.lower()))
    return key


def verify_pdf(filepath: Path, password: str = ""):
    """Same checks as verify_pdfs.py: size, header, %%EOF, structure,
    and (if PyMuPDF is installed) actually opening every page.

    If a PDF is password-protected and a password is given, it is unlocked
    and PERMANENTLY decrypted in place (same as your PowerShell command), so
    it opens normally from then on. Needs PyMuPDF."""
    try:
        size = filepath.stat().st_size

        if size < 1024:
            return False, "Too small (< 1 KB)"

        with open(filepath, "rb") as f:
            header = f.read(8)
        if not header.startswith(b"%PDF-"):
            return False, "Missing PDF header"

        with open(filepath, "rb") as f:
            if size > 8192:
                f.seek(-8192, 2)
                tail = f.read(8192)
            else:
                tail = f.read()
        if b"%%EOF" not in tail:
            return False, "Missing %%EOF marker (possibly incomplete)"

        with open(filepath, "rb") as f:
            data = f.read(1024 * 1024)
        if b"obj" not in data:
            return False, "No PDF objects found"
        if b"xref" not in data and b"/Type" not in data:
            return False, "PDF structure looks suspicious"

        try:
            try:
                import pymupdf as fitz  # newer PyMuPDF name
            except ImportError:
                import fitz  # older PyMuPDF name
        except ImportError:
            return True, f"Looks valid ({size:,} bytes) - install PyMuPDF for a deeper check"

        try:
            doc = fitz.open(filepath)
            needs_decrypt = False

            if doc.needs_pass:
                if not password:
                    doc.close()
                    return False, ("Encrypted - put the PDF password in Settings, "
                                   "then run Start Download again to decrypt it")
                if not doc.authenticate(password):
                    doc.close()
                    return False, "Encrypted - the password in Settings did not unlock it"
                needs_decrypt = True

            if doc.page_count == 0:
                doc.close()
                return False, "PDF contains 0 pages"
            for page_number in range(doc.page_count):
                doc.load_page(page_number)
            pages = doc.page_count

            if needs_decrypt:
                # Save an unencrypted copy next to the file, then swap it in.
                # (The original is only replaced once the copy saved fine.)
                temp_path = filepath.with_name(filepath.name + ".decrypting")
                try:
                    doc.save(str(temp_path), encryption=fitz.PDF_ENCRYPT_NONE)
                    doc.close()
                    temp_path.replace(filepath)
                except Exception:
                    if not doc.is_closed:
                        doc.close()
                    if temp_path.exists():
                        temp_path.unlink()
                    raise
                new_size = filepath.stat().st_size
                return True, f"Decrypted + valid ({pages} page(s), {new_size:,} bytes)"

            doc.close()
            return True, f"Valid PDF ({pages} page(s), {size:,} bytes)"
        except Exception as e:
            return False, f"PDF parser error: {e}"

    except Exception as e:
        return False, f"File error: {e}"


# ============================================================
# DOWNLOAD WORKER
# (this is Download.py / download_pdf(private+range).py /
#  Download pdf(not private).py / download_pdfs(range not private).py,
#  merged so the public/private and range/no-range choices are just
#  parameters instead of four separate files)
# ============================================================

class Cancelled(Exception):
    """Raised internally to stop a download cleanly when the user cancels."""


class DownloadJob:
    def __init__(self, log_fn, cancel_event, api_id, api_hash, session_name,
                 channel, is_public, use_range, chapter_start, chapter_end,
                 download_folder, max_workers, max_retries, event_fn=None, ask_fn=None):
        self.ask = ask_fn  # ask(prompt, secret) -> str, shows a pop-up on the main thread
        self.log = log_fn
        # event_fn(kind, payload) feeds the live download list in the window.
        # It's optional: without it the job works exactly as before.
        self.emit = event_fn or (lambda kind, payload=None: None)
        self.cancel_event = cancel_event
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_name = session_name
        self.channel = channel
        self.is_public = is_public
        self.use_range = use_range
        self.chapter_start = chapter_start
        self.chapter_end = chapter_end
        self.download_folder = Path(download_folder)
        self.max_workers = max_workers
        self.max_retries = max_retries

    def check_cancel(self):
        if self.cancel_event.is_set():
            raise Cancelled()

    # --------------------------------------------------------
    # Finding the channel (private groups: search by display name,
    # same as find_channel() in your original scripts)
    # --------------------------------------------------------
    async def find_private_channel(self, client):
        self.log(f'Searching your Telegram chats for "{self.channel}"...')

        matches = []
        async for dialog in client.iter_dialogs():
            if not dialog.name:
                continue
            if self.channel.lower() in dialog.name.lower():
                matches.append(dialog)

        if not matches:
            self.log(f'Could not find "{self.channel}" in your Telegram chats.')
            self.log("Make sure you have joined the channel/group with this account.")
            return None

        if len(matches) == 1:
            return matches[0].entity

        # Multiple matches: original scripts asked via console input().
        # We do the same here, but tell the GUI log clearly what to do,
        # since a GUI popup from a background thread isn't safe here.
        self.log(f"Found {len(matches)} matching chats - narrowing needed:")
        for i, dialog in enumerate(matches, start=1):
            entity_type = type(dialog.entity).__name__
            self.log(f"   {i}. {dialog.name} [{entity_type}]")
        self.log(
            "Please re-run with a more specific/unique part of the channel "
            "name so only one match is found."
        )
        return None

    # --------------------------------------------------------
    # Downloading one PDF, with retries (unchanged from your scripts)
    # --------------------------------------------------------
    async def download_pdf(self, client, message, semaphore, number, total):
        filename = clean_filename(get_filename(message))
        filepath = self.download_folder / filename
        key = message.id
        size = getattr(message.document, "size", 0) or 0

        def update(**fields):
            self.emit("file", (key, fields))

        if filepath.exists() and filepath.stat().st_size > 1000:
            self.log(f"[{number}/{total}] Already exists: {filename}")
            existing = filepath.stat().st_size
            update(state="done", received=existing, total=existing,
                   note="Already downloaded", skipped=True, finished_at=0)
            return True

        async with semaphore:
            for attempt in range(1, self.max_retries + 1):
                self.check_cancel()
                try:
                    self.log(
                        f"[{number}/{total}] Downloading: {filename} "
                        f"(attempt {attempt}/{self.max_retries})"
                    )
                    update(state="active", received=0, total=size,
                           note=f"Attempt {attempt}/{self.max_retries}" if attempt > 1 else "")
                    temp_filepath = self.download_folder / f"{filename}.part"
                    if temp_filepath.exists():
                        temp_filepath.unlink()

                    last_sent = [0.0]

                    def on_progress(received, expected, _last=last_sent):
                        now = time.monotonic()
                        if received >= (expected or 0) or now - _last[0] >= 0.15:
                            _last[0] = now
                            update(received=received, total=expected or size)

                    await client.download_media(message, file=str(temp_filepath),
                                                progress_callback=on_progress)

                    if temp_filepath.exists():
                        temp_filepath.replace(filepath)

                    final_size = filepath.stat().st_size if filepath.exists() else size
                    update(state="done", received=final_size, total=final_size, note="")
                    self.log(f"[{number}/{total}] \u2713 Completed: {filename}")
                    return True

                except FloodWaitError as e:
                    self.log(
                        f"[{number}/{total}] Telegram rate limit. "
                        f"Waiting {e.seconds} seconds..."
                    )
                    update(state="waiting", note=f"Telegram rate limit \u2014 waiting {e.seconds}s")
                    await asyncio.sleep(e.seconds + 1)

                except (RPCError, ConnectionError, OSError, asyncio.TimeoutError) as e:
                    self.log(f"[{number}/{total}] Error downloading {filename}: {e}")
                    if attempt < self.max_retries:
                        delay = 5 * attempt
                        self.log(f"[{number}/{total}] Retrying in {delay} seconds...")
                        update(state="waiting",
                               note=f"Error \u2014 retrying in {delay}s (try {attempt}/{self.max_retries})")
                        await asyncio.sleep(delay)
                    else:
                        self.log(f"[{number}/{total}] \u2717 FAILED: {filename}")
                        update(state="failed", note=short_error(e))
                        if temp_filepath.exists():
                            temp_filepath.unlink()
                        return False

                except Exception as e:
                    self.log(f"[{number}/{total}] Unexpected error for {filename}: {e}")
                    if attempt < self.max_retries:
                        update(state="waiting", note="Unexpected error \u2014 retrying in 5s")
                        await asyncio.sleep(5)
                    else:
                        update(state="failed", note=short_error(e))
                        if temp_filepath.exists():
                            temp_filepath.unlink()
                        return False
        update(state="failed", note="Gave up after repeated Telegram rate limits")
        return False

    # --------------------------------------------------------
    # Main run: connect, resolve channel, scan, filter, download
    # --------------------------------------------------------
    async def run(self):
        self.download_folder.mkdir(parents=True, exist_ok=True)

        session_path = str(APP_FOLDER / self.session_name)
        client = TelegramClient(session_path, self.api_id, self.api_hash)

        stats = {"successful": 0, "failed": 0, "total": 0}

        try:
            try:
                import cryptg  # noqa: F401
            except ImportError:
                self.log("Tip: run  pip install cryptg  - downloads get much faster and the "
                         "window stays smoother (Telegram's encryption runs in fast C code).")
            self.log("Connecting to Telegram...")
            if self.ask is None:
                await client.start()
            else:
                loop = asyncio.get_running_loop()

                async def ask_async(prompt, secret=False):
                    # Wait for the pop-up WITHOUT freezing the Telegram connection.
                    value = await loop.run_in_executor(None, self.ask, prompt, secret)
                    if value is None:
                        raise Cancelled()
                    return value

                async def get_phone():
                    return await ask_async("Enter your Telegram phone number\n"
                                           "(with country code, e.g. +260971234567):")

                async def get_code():
                    return await ask_async("Telegram sent you a login code (check the Telegram app).\n"
                                           "Enter the code:")

                async def get_password():
                    return await ask_async("Your account has two-step verification.\n"
                                           "Enter your Telegram password:", True)

                await client.start(phone=get_phone, code_callback=get_code, password=get_password)

            me = await client.get_me()
            self.log("Successfully logged in!")
            self.log(f"Account: @{me.username}" if me.username else f"Account: {me.first_name}")
            self.emit("stage", ("scanning", "Finding the channel\u2026"))

            self.check_cancel()

            if self.is_public:
                self.log(f"Connecting to channel: {self.channel}")
                entity = await client.get_entity(self.channel)
            else:
                entity = await self.find_private_channel(client)

            if entity is None:
                self.emit("stage", ("problem", "Couldn't find that channel or group \u2014 see the activity log below."))
                return stats

            self.log(f"Target channel: {getattr(entity, 'title', 'Unknown')}")
            self.emit("stage", ("scanning", "Scanning the channel for PDFs\u2026"))

            self.check_cancel()

            if self.use_range:
                self.log("Scanning for PDFs and reading chapter numbers...")
                matched = []
                unrecognized = []
                skipped_out_of_range = 0

                async for message in client.iter_messages(entity):
                    self.check_cancel()
                    if not is_pdf(message):
                        continue
                    filename = get_filename(message)
                    chapter_num = extract_chapter_number(filename)

                    if chapter_num is None:
                        unrecognized.append(filename)
                        continue
                    if chapter_num < self.chapter_start:
                        skipped_out_of_range += 1
                        continue
                    if self.chapter_end is not None and chapter_num > self.chapter_end:
                        skipped_out_of_range += 1
                        continue
                    matched.append((chapter_num, message))

                matched.sort(key=lambda pair: pair[0])
                pdf_messages = [msg for _, msg in matched]

                self.log(f"Found {len(pdf_messages)} chapter(s) in range")
                if matched:
                    self.log(f"  (chapter {matched[0][0]:g} to chapter {matched[-1][0]:g})")
                self.log(f"Skipped {skipped_out_of_range} PDF(s) outside the chapter range")
                if unrecognized:
                    self.log(f"Could not detect a chapter number in {len(unrecognized)} file(s):")
                    for name in unrecognized:
                        self.log(f"    - {name}")
            else:
                self.log("Scanning for PDFs...")
                pdf_messages = []
                async for message in client.iter_messages(entity):
                    self.check_cancel()
                    if is_pdf(message):
                        pdf_messages.append(message)

            total = len(pdf_messages)
            stats["total"] = total
            self.log(f"Found {total} PDF(s) to download")

            if total == 0:
                self.emit("stage", ("problem", "No PDFs found in that chapter range." if self.use_range
                                    else "No PDFs found in that channel."))
                return stats

            self.emit("queue", [
                (m.id, clean_filename(get_filename(m)), getattr(m.document, "size", 0) or 0)
                for m in pdf_messages
            ])
            self.emit("stage", ("downloading", ""))

            semaphore = asyncio.Semaphore(self.max_workers)
            tasks = [
                asyncio.create_task(self.download_pdf(client, message, semaphore, number, total))
                for number, message in enumerate(pdf_messages, start=1)
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            successful = sum(1 for r in results if r is True)
            stats["successful"] = successful
            stats["failed"] = total - successful

            self.log("DOWNLOAD COMPLETE - "
                      f"Successful: {successful}, Failed: {total - successful}, Total: {total}")
            return stats

        except Cancelled:
            self.log("Download cancelled.")
            return stats
        finally:
            await client.disconnect()


# ============================================================
# VERIFY (same as verify_pdfs.py, just returning results instead
# of only printing them)
# ============================================================

def run_verify(folder, log_fn, cancel_event, password="", result_fn=None):
    folder = Path(folder)
    results = {"valid": [], "invalid": []}

    if not folder.exists():
        log_fn("ERROR: PDF folder does not exist.")
        return results

    pdf_files = sorted(folder.glob("*.pdf"))
    if not pdf_files:
        log_fn("No PDF files found to verify.")
        return results

    log_fn(f"Verifying {len(pdf_files)} PDF file(s)...")

    for number, filepath in enumerate(pdf_files, start=1):
        if cancel_event.is_set():
            log_fn("Verification cancelled.")
            break
        ok, message = verify_pdf(filepath, password)
        if result_fn:
            result_fn(filepath, ok, message, number, len(pdf_files))
        if ok:
            log_fn(f"[{number}/{len(pdf_files)}] \u2713 {filepath.name} - {message}")
            results["valid"].append(filepath)
        else:
            log_fn(f"[{number}/{len(pdf_files)}] \u2717 {filepath.name} - {message}")
            results["invalid"].append(filepath)

    log_fn(
        f"VERIFY COMPLETE - Valid: {len(results['valid'])}, "
        f"Invalid: {len(results['invalid'])}"
    )
    return results


# ============================================================
# RENAME (same as rename_pdfs.py, split into "build the plan" and
# "apply the plan" so the GUI can preview before touching files)
# ============================================================

# Matches a "001 - " / "010.5 - " prefix that this app (or an older version
# of it) already added, so renaming a second time doesn't stack prefixes
# like "002 - 001 - Chapter 2.pdf".
RENAME_PREFIX_PATTERN = re.compile(r"^\d+(?:\.\d+)?\s-\s")


def strip_rename_prefix(stem):
    return RENAME_PREFIX_PATTERN.sub("", stem, count=1)


def format_chapter_prefix(number, pad_digits):
    """12.0 -> '012', 10.5 -> '010.5' (so it still sorts between 010 and 011)."""
    if float(number).is_integer():
        return str(int(number)).zfill(pad_digits)
    whole, _, fraction = f"{number:.6f}".rstrip("0").partition(".")
    if not fraction:
        return whole.zfill(pad_digits)
    return f"{whole.zfill(pad_digits)}.{fraction}"


def build_rename_plan(folder_path, pad_digits=3, keep_original_name=True,
                      use_chapter_numbers=True):
    """Work out what every PDF in the folder should be renamed to.

    use_chapter_numbers=True  -> the prefix is the REAL chapter number found in
        the filename (Chapter 2 becomes '002 - ...'), so a folder that starts
        at chapter 2 stays numbered from 2. Files with no detectable chapter
        number are left alone and reported back.
    use_chapter_numbers=False -> old behaviour: just count 1, 2, 3... in order.

    Returns (result, error). result is a dict with:
        plan        list of (old_path, new_path)
        skipped     files left unchanged because no chapter number was found
        duplicates  chapter numbers that more than one file claimed
    """
    folder = Path(folder_path)
    if not folder.is_dir():
        return None, f"'{folder_path}' is not a valid folder."

    pdf_files = [f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".pdf"]
    result = {"plan": [], "skipped": [], "duplicates": []}
    if not pdf_files:
        return result, None

    entries = []  # (chapter_number_or_None, file, name_without_old_prefix)
    for f in pdf_files:
        base = strip_rename_prefix(f.stem)
        if use_chapter_numbers:
            number = extract_chapter_number(base)
            if number is None:
                number = extract_chapter_number(f.stem)
            if number is None:
                result["skipped"].append(f)
                continue
        else:
            number = None
        entries.append((number, f, base))

    if use_chapter_numbers:
        entries.sort(key=lambda e: (e[0], natural_sort_key(e[2])))
        counts = {}
        for number, _, _ in entries:
            counts[number] = counts.get(number, 0) + 1
        result["duplicates"] = sorted(n for n, c in counts.items() if c > 1)
    else:
        entries.sort(key=lambda e: natural_sort_key(e[2]))
        entries = [(i, f, base) for i, (_, f, base) in enumerate(entries, start=1)]

    # Names that are already taken on disk by files we are NOT renaming
    used = {f.name.lower() for f in result["skipped"]}

    for number, f, base in entries:
        prefix = format_chapter_prefix(number, pad_digits)
        new_name = f"{prefix} - {base}{f.suffix}" if keep_original_name else f"{prefix}{f.suffix}"

        # Two files claiming the same number must never overwrite each other
        candidate, n = new_name, 2
        while candidate.lower() in used:
            candidate = f"{new_name[:-len(f.suffix)]} ({n}){f.suffix}"
            n += 1
        used.add(candidate.lower())
        result["plan"].append((f, folder / candidate))

    return result, None


def count_changes(plan):
    return sum(1 for old, new in plan if old.name != new.name)


def apply_rename_plan(plan):
    """Rename in two passes (via temp names) to avoid collisions.
    Files whose name wouldn't change are left untouched."""
    plan = [(old, new) for old, new in plan if old.name != new.name]

    temp_stage = []
    for old, new in plan:
        temp_path = old.with_name(f"__tmp__{old.name}")
        old.rename(temp_path)
        temp_stage.append((temp_path, new))

    for temp_path, new in temp_stage:
        temp_path.rename(new)


# ============================================================
# ============================================================
# LOOK & FEEL
# (change the colours below to re-theme the whole app)
# ============================================================

C = {
    "bg": "#0d1015",
    "surface": "#151922",
    "surface2": "#1c212c",
    "surface3": "#262d3a",
    "border": "#293040",
    "text": "#e7eaf0",
    "muted": "#8b94a6",
    "faint": "#596273",
    "accent": "#5b8cff",
    "accent_hover": "#7ba0ff",
    "accent_press": "#4a78e6",
    "green": "#34d399",
    "red": "#f87171",
    "amber": "#fbbf24",
}
# soft tinted circles behind the status icons in the download list
CHIP = {"blue": "#1a2a4f", "green": "#12342c", "red": "#3b1f26",
        "amber": "#3a2f14", "gray": "#232a37"}

FONT = "Segoe UI"   # replaced by the best installed font when the app starts
MONO = "Consolas"


def pick_fonts(root):
    global FONT, MONO
    families = set(tkfont.families(root))
    for name in ("Segoe UI Variable Text", "Segoe UI", "SF Pro Text", "Helvetica Neue",
                 "Inter", "Ubuntu", "Noto Sans", "DejaVu Sans"):
        if name in families:
            FONT = name
            break
    for name in ("Cascadia Mono", "Consolas", "SF Mono", "Menlo", "DejaVu Sans Mono", "Courier New"):
        if name in families:
            MONO = name
            break


def enable_high_dpi():
    """Windows only: stops the blurry text you get on high-resolution screens."""
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def human_size(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def human_time(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def verify_summary(message):
    """Turn verify_pdf's message into a short tag like 'Verified (34 pages)'."""
    bits = []
    match = re.search(r"(\d+) page", message)
    if match:
        bits.append(plural(int(match.group(1)), "page"))
    if message.startswith("Decrypted"):
        bits.append("decrypted")
    return "Verified" + (f" ({', '.join(bits)})" if bits else "")


def lbl(parent, text="", size=10, color=None, bold=False, **kw):
    kw.setdefault("bg", parent.cget("bg"))
    return tk.Label(parent, text=text, font=(FONT, size, "bold") if bold else (FONT, size),
                    fg=color or C["text"], **kw)


# ============================================================
# SMALL CUSTOM WIDGETS
# ============================================================

class Card(tk.Frame):
    """A rounded-looking panel. Put your widgets in card.body."""

    def __init__(self, parent, pad=(18, 14)):
        super().__init__(parent, bg=C["surface"], highlightbackground=C["border"],
                         highlightthickness=1)
        self.body = tk.Frame(self, bg=C["surface"])
        self.body.pack(fill="both", expand=True, padx=pad[0], pady=pad[1])


class Segmented(tk.Frame):
    """A pill-shaped toggle (like iOS segmented controls) bound to a StringVar."""

    def __init__(self, parent, variable, options, accent=True):
        super().__init__(parent, bg=C["surface3"], padx=2, pady=2)
        self.var = variable
        self.accent = accent
        self.buttons = {}
        for label, value in options:
            b = tk.Label(self, text=label, font=(FONT, 10), padx=14, pady=5, cursor="hand2")
            b.pack(side="left")
            b.bind("<Button-1>", lambda e, v=value: self.var.set(v))
            b.bind("<Enter>", lambda e, v=value: self._hover(v, True))
            b.bind("<Leave>", lambda e, v=value: self._hover(v, False))
            self.buttons[value] = b
        self.var.trace_add("write", lambda *a: self._sync())
        self._sync()

    def _sync(self):
        for value, b in self.buttons.items():
            selected = self.var.get() == value
            if selected:
                b.configure(bg=C["accent"] if self.accent else C["bg"], fg="#ffffff")
            else:
                b.configure(bg=C["surface3"], fg=C["muted"])

    def _hover(self, value, inside):
        b = self.buttons[value]
        if self.var.get() != value:
            b.configure(fg=C["text"] if inside else C["muted"])


class Bar(tk.Canvas):
    """A thin rounded progress bar (determinate or 'busy' sliding animation)."""

    def __init__(self, parent, height=8, bg=None, track=None):
        super().__init__(parent, height=height, bg=bg or parent.cget("bg"),
                         highlightthickness=0, bd=0)
        self.h = height
        self.track = track or C["surface3"]
        self.color = C["accent"]
        self.fraction = 0.0
        self.mode = "determinate"
        self._phase = 0.0
        self._job = None
        self.bind("<Configure>", lambda e: self._draw())

    def set(self, fraction, color=None):
        self.fraction = max(0.0, min(1.0, fraction))
        if color:
            self.color = color
        if self.mode == "determinate":
            self._draw()

    def indeterminate(self, on=True):
        if on and self.mode != "indeterminate":
            self.mode = "indeterminate"
            self._tick()
        elif not on and self.mode == "indeterminate":
            self.mode = "determinate"
            if self._job:
                self.after_cancel(self._job)
                self._job = None
            self._draw()

    def _tick(self):
        self._phase = (self._phase + 0.018) % 1.0
        self._draw()
        self._job = self.after(30, self._tick)

    def _line(self, x0, x1, y, color):
        r = self.h / 2
        xa, xb = x0 + r, max(x0 + r, x1 - r)
        self.create_line(xa, y, xb, y, width=self.h, capstyle="round", fill=color)

    def _draw(self):
        self.delete("all")
        w = self.winfo_width()
        if w < 8:
            return
        y = self.h / 2
        self._line(0, w, y, self.track)
        if self.mode == "indeterminate":
            seg = w * 0.28
            x = self._phase * (w + seg) - seg
            x0, x1 = max(0, x), min(w, x + seg)
            if x1 - x0 > self.h:
                self._line(x0, x1, y, self.color)
        elif self.fraction > 0:
            self._line(0, max(self.h, w * self.fraction), y, self.color)


# ============================================================
# THE DOWNLOAD LIST
# (grouped by status, like Steam / Windows Store / IDM:
#  Downloading -> Needs attention -> Up next -> Completed)
# ============================================================

class FileItem:
    """One row in the download list.

    state is one of: queued, active, waiting, done, failed, stopped"""
    __slots__ = ("key", "name", "order", "size", "state", "received", "total",
                 "note", "finished_at", "verified", "vnote", "skipped")

    def __init__(self, key, name, order, size):
        self.key = key
        self.name = name
        self.order = order
        self.size = size
        self.state = "queued"
        self.received = 0
        self.total = size
        self.note = ""
        self.finished_at = 0.0
        self.verified = None
        self.vnote = ""
        self.skipped = False


class QueueView(tk.Frame):
    # (state-group, heading, colour). Order here = order on screen.
    SECTIONS = (
        ("active", "Downloading", "accent"),
        ("failed", "Needs attention", "red"),
        ("done", "Completed", "green"),
        ("queued", "Up next", "muted"),
        ("stopped", "Not downloaded", "muted"),
    )
    SECTION_OF = {"active": "active", "waiting": "active", "failed": "failed",
                  "queued": "queued", "stopped": "stopped", "done": "done"}
    PREVIEW = 5   # how many "Up next" rows to show before "+ N more"

    def __init__(self, parent, scale=1.0):
        super().__init__(parent, bg=C["bg"])
        self.sc = scale
        self.row_h = self._p(54)      # rows with a progress bar / error text (two lines)
        self.row_c = self._p(36)      # compact one-line rows (completed, waiting)
        self.head_h = self._p(36)
        self.more_h = self._p(32)

        self.items = []
        self.collapsed = set()
        self.show_all_queued = False
        self._layout = []
        self._total_h = 0
        self._offset = 0

        self.f_name = tkfont.Font(family=FONT, size=10)
        self.f_small = tkfont.Font(family=FONT, size=9)
        self.f_bold = tkfont.Font(family=FONT, size=9, weight="bold")
        self.f_chip = tkfont.Font(family=FONT, size=9, weight="bold")
        self.f_chip_s = tkfont.Font(family=FONT, size=8, weight="bold")

        self.canvas = tk.Canvas(self, bg=C["bg"], highlightthickness=0, bd=0)
        self.scroll = ttk.Scrollbar(self, orient="vertical", style="Slim.Vertical.TScrollbar",
                                    command=self._on_scrollbar)
        self.scroll.pack(side="right", fill="y", padx=(6, 0))
        self.canvas.pack(side="left", fill="both", expand=True)

        self.canvas.bind("<Configure>", lambda e: self._draw())
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _p(self, n):
        return int(n * self.sc)

    # ---- public API ------------------------------------------------
    def clear(self):
        self.set_items([])

    def set_items(self, items):
        self.items = list(items)
        self._offset = 0
        self.collapsed = set()
        self.show_all_queued = False
        self.refresh()

    def add_item(self, item):
        self.items.append(item)

    def refresh(self):
        self._build_layout()
        self._draw()

    # ---- layout ----------------------------------------------------
    def _build_layout(self):
        buckets = {key: [] for key, _, _ in self.SECTIONS}
        for it in self.items:
            buckets[self.SECTION_OF[it.state]].append(it)
        # most recently finished first (files that already existed go last)
        buckets["done"].sort(key=lambda i: i.finished_at, reverse=True)

        layout, y = [], 0
        for key, title, color in self.SECTIONS:
            rows = buckets[key]
            if not rows:
                continue
            layout.append((y, self.head_h, "head", (key, title, C[color], len(rows))))
            y += self.head_h
            if key in self.collapsed:
                continue
            long_queue = key == "queued" and len(rows) > self.PREVIEW
            shown = rows[:self.PREVIEW] if long_queue and not self.show_all_queued else rows
            for it in shown:
                h = self.row_h if it.state in ("active", "waiting", "failed") else self.row_c
                layout.append((y, h, "row", it))
                y += h
            if long_queue:
                text = ("Show fewer" if self.show_all_queued
                        else f"+ {len(rows) - self.PREVIEW} more waiting \u2014 show all")
                layout.append((y, self.more_h, "more", text))
                y += self.more_h
        self._layout = layout
        self._total_h = y + self._p(8)

    def _clamp(self, view_h):
        self._offset = max(0, min(self._offset, self._total_h - view_h))

    # ---- drawing ---------------------------------------------------
    def _rrect(self, x1, y1, x2, y2, r, **kw):
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
               x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.canvas.create_polygon(pts, smooth=True, **kw)

    def _pill(self, x0, x1, y, h, color):
        r = h / 2
        xa, xb = x0 + r, max(x0 + r, x1 - r)
        self.canvas.create_line(xa, y, xb, y, width=h, capstyle="round", fill=color)

    def _fit(self, text, font, max_w):
        if max_w <= 0:
            return ""
        if font.measure(text) <= max_w:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + "\u2026") <= max_w:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo].rstrip() + "\u2026"

    def _draw(self):
        c = self.canvas
        c.delete("all")
        W, H = c.winfo_width(), c.winfo_height()
        if W < 60 or H < 40:
            return
        self._clamp(H)
        if not self._layout:
            c.create_text(W / 2, H / 2 - self._p(10), text="No downloads yet", fill=C["muted"],
                          font=(FONT, 12, "bold"))
            c.create_text(W / 2, H / 2 + self._p(14), fill=C["faint"], font=(FONT, 10),
                          text="Files will appear here, grouped by what they're doing.")
        else:
            lo, hi = self._offset, self._offset + H
            for y, h, kind, obj in self._layout:
                if y + h < lo:
                    continue
                if y > hi:
                    break
                top = y - lo
                if kind == "head":
                    self._draw_head(top, obj)
                elif kind == "more":
                    c.create_text(W / 2, top + h / 2, text=obj, fill=C["accent"], font=self.f_small)
                else:
                    self._draw_row(obj, top, W, h)
        if self._total_h <= H:
            self.scroll.set(0, 1)
        else:
            self.scroll.set(self._offset / self._total_h, (self._offset + H) / self._total_h)

    def _draw_head(self, top, obj):
        key, title, color, count = obj
        c, p = self.canvas, self._p
        y = top + self.head_h - p(16)
        c.create_text(p(8), y, text="\u25b8" if key in self.collapsed else "\u25be",
                      anchor="w", fill=C["muted"], font=self.f_small)
        c.create_text(p(26), y, text=title, anchor="w", fill=color, font=self.f_bold)
        tw = self.f_bold.measure(title)
        c.create_text(p(26) + tw + p(8), y, text=str(count), anchor="w", fill=C["faint"],
                      font=self.f_bold)

    def _draw_row(self, it, top, W, h):
        c, p = self.canvas, self._p
        x0, x1 = p(2), W - p(2)
        y0, y1 = top + p(2), top + h - p(2)
        mid = (y0 + y1) / 2
        st = it.state
        busy = st in ("active", "waiting")
        compact = h == self.row_c

        if busy:
            self._rrect(x0, y0, x1, y1, p(10), fill=C["surface2"], outline=C["border"])
        else:
            self._rrect(x0, y0, x1, y1, p(10 if not compact else 8), fill=C["surface"], outline="")

        look = {
            "active": (C["accent"], CHIP["blue"], "\u2193"),
            "waiting": (C["amber"], CHIP["amber"], "\u2026"),
            "queued": (C["muted"], CHIP["gray"], str(it.order)),
            "done": (C["green"], CHIP["green"], "\u2713"),
            "failed": (C["red"], CHIP["red"], "!"),
            "stopped": (C["muted"], CHIP["gray"], "\u2013"),
        }
        color, chip_bg, glyph = look[st]
        r = p(11) if compact else p(15)
        cx = x0 + (p(22) if compact else p(30))
        c.create_oval(cx - r, mid - r, cx + r, mid + r, fill=chip_bg, outline="")
        c.create_text(cx, mid, text=glyph, fill=color,
                      font=self.f_chip_s if (len(glyph) > 2 or compact) else self.f_chip)

        text_x = x0 + (p(46) if compact else p(58))
        right_x = x1 - p(16)

        if compact:
            if st == "done":
                parts = ["Already downloaded" if it.skipped else "Downloaded"]
                if it.verified:
                    parts.append(it.vnote or "Verified")
                parts.append(human_size(it.total or it.received))
                right = " \u00b7 ".join(parts)
            elif st == "queued":
                right = human_size(it.total) if it.total else ""
            else:
                right = "Not downloaded" + (f" \u00b7 {human_size(it.total)}" if it.total else "")
            rw = self.f_small.measure(right) if right else 0
            c.create_text(text_x, mid, anchor="w", fill=C["text"] if st == "done" else C["muted"],
                          font=self.f_name,
                          text=self._fit(it.name, self.f_name, right_x - rw - p(14) - text_x))
            if right:
                c.create_text(right_x, mid, text=right, anchor="e", fill=C["muted"], font=self.f_small)
            return

        ly1 = y0 + (y1 - y0) * 0.33
        ly2 = y0 + (y1 - y0) * 0.75
        right, right_color, right_font = "", C["muted"], self.f_small
        sub, sub_color = "", C["muted"]
        if st == "active":
            pct = int(100 * min(it.received, it.total) / it.total) if it.total else 0
            right, right_color, right_font = f"{pct}%", C["accent"], self.f_bold
        elif st == "waiting":
            right, right_color, right_font = "Waiting", C["amber"], self.f_bold
            sub, sub_color = it.note, C["amber"]
        else:  # failed
            right, right_color, right_font = "Failed", C["red"], self.f_bold
            sub, sub_color = it.note, C["red"]

        rw = right_font.measure(right) if right else 0
        c.create_text(text_x, ly1, anchor="w", fill=C["text"], font=self.f_name,
                      text=self._fit(it.name, self.f_name, right_x - rw - p(14) - text_x))
        if right:
            c.create_text(right_x, ly1, text=right, anchor="e", fill=right_color, font=right_font)

        if st == "active":
            sizes = (f"{human_size(it.received)} / {human_size(it.total)}" if it.total
                     else human_size(it.received))
            sw = self.f_small.measure(sizes)
            c.create_text(right_x, ly2, text=sizes, anchor="e", fill=C["muted"], font=self.f_small)
            bx1 = right_x - sw - p(12)
            self._pill(text_x, bx1, ly2, p(5), C["surface3"])
            frac = min(it.received / it.total, 1.0) if it.total else 0
            if frac > 0:
                self._pill(text_x, text_x + max(p(5), (bx1 - text_x) * frac), ly2, p(5), C["accent"])
        elif sub:
            c.create_text(text_x, ly2, anchor="w", fill=sub_color, font=self.f_small,
                          text=self._fit(sub, self.f_small, right_x - text_x))

    # ---- mouse / scrolling ----------------------------------------
    def _hit(self, ev_y):
        y = ev_y + self._offset
        for top, h, kind, obj in self._layout:
            if top <= y < top + h:
                return kind, obj
            if top > y:
                break
        return None, None

    def _on_click(self, e):
        kind, obj = self._hit(e.y)
        if kind == "head":
            key = obj[0]
            if key in self.collapsed:
                self.collapsed.discard(key)
            else:
                self.collapsed.add(key)
        elif kind == "more":
            self.show_all_queued = not self.show_all_queued
        else:
            return
        self.refresh()

    def _on_motion(self, e):
        kind, _ = self._hit(e.y)
        self.canvas.configure(cursor="hand2" if kind in ("head", "more") else "")

    def _bind_wheel(self, _e):
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.bind_all(seq, self._on_wheel)

    def _unbind_wheel(self, _e):
        for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.canvas.unbind_all(seq)

    def _on_wheel(self, e):
        if e.num == 4:
            direction = -1
        elif e.num == 5:
            direction = 1
        else:
            direction = -1 if e.delta > 0 else 1
        self._offset += direction * self._p(54)
        self._draw()

    def _on_scrollbar(self, *args):
        H = self.canvas.winfo_height()
        if args[0] == "moveto":
            self._offset = float(args[1]) * self._total_h
        elif args[0] == "scroll":
            step = self._p(54) if args[2] == "units" else H * 0.9
            self._offset += int(args[1]) * step
        self._draw()


# ============================================================
# GUI
# ============================================================

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        pick_fonts(self)
        self.sc = max(1.0, self.winfo_fpixels("1i") / 96.0)

        self.title("Telegram Comic PDF Manager")
        width = int(920 * self.sc)
        height = min(int(780 * self.sc), self.winfo_screenheight() - int(90 * self.sc))
        self.geometry(f"{width}x{height}")
        self.minsize(int(780 * self.sc), int(560 * self.sc))
        self.configure(bg=C["bg"])

        self.config_data = load_config()

        # A background thread with its own asyncio event loop, so
        # Telegram downloads never freeze the window. It lives for as
        # long as the app is open.
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.loop_thread.start()

        self.log_queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.last_download_folder = None

        # live status of the current run
        self.items_by_key = {}
        self.items_by_name = {}
        self.stage = "idle"
        self.stage_text = ""
        self.stage_sub = ""
        self.stage_color = None
        self.verify_done = 0
        self.verify_total = 0
        self._samples = deque()
        self._dirty = False

        self._setup_style()
        self._build_widgets()
        self._load_settings_into_fields()
        self._dark_titlebar()
        self._refresh_status()
        self.after(100, self._poll_log_queue)

    # --------------------------------------------------------
    # THEME
    # --------------------------------------------------------
    def _setup_style(self):
        sc = self.sc
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", background=C["bg"], foreground=C["text"], font=(FONT, 10))

        # text boxes
        s.configure("TEntry", fieldbackground=C["surface2"], foreground=C["text"],
                    bordercolor=C["border"], lightcolor=C["border"], darkcolor=C["border"],
                    insertcolor=C["text"], selectbackground=C["accent"],
                    selectforeground="#ffffff", padding=(8, 6), borderwidth=1)
        s.map("TEntry",
              bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])],
              darkcolor=[("focus", C["accent"])],
              fieldbackground=[("disabled", C["surface"])], foreground=[("disabled", C["faint"])])

        s.configure("TCombobox", fieldbackground=C["surface2"], background=C["surface3"],
                    foreground=C["text"], arrowcolor=C["muted"], bordercolor=C["border"],
                    lightcolor=C["border"], darkcolor=C["border"], insertcolor=C["text"],
                    selectbackground=C["surface2"], selectforeground=C["text"], padding=(8, 6))
        s.map("TCombobox",
              fieldbackground=[("readonly", C["surface2"])],
              bordercolor=[("focus", C["accent"])], lightcolor=[("focus", C["accent"])],
              darkcolor=[("focus", C["accent"])], arrowcolor=[("active", C["text"])])
        self.option_add("*TCombobox*Listbox.background", C["surface2"])
        self.option_add("*TCombobox*Listbox.foreground", C["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", C["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.option_add("*TCombobox*Listbox.font", (FONT, 10))

        # buttons: normal (grey) and Accent (blue)
        def button(name, bg, hover, press, fg, dis_bg, dis_fg):
            s.configure(name, background=bg, foreground=fg, bordercolor=bg, lightcolor=bg,
                        darkcolor=bg, focuscolor=bg, padding=(18, 8), relief="flat",
                        borderwidth=0, font=(FONT, 10))
            states = [("disabled", dis_bg), ("pressed", press), ("active", hover)]
            for opt in ("background", "bordercolor", "lightcolor", "darkcolor"):
                s.map(name, **{opt: states})
            s.map(name, foreground=[("disabled", dis_fg)])

        button("TButton", C["surface3"], "#313a4a", C["border"], C["text"], C["surface2"], C["faint"])
        button("Accent.TButton", C["accent"], C["accent_hover"], C["accent_press"], "#ffffff",
               C["surface3"], C["faint"])

        s.configure("TCheckbutton", background=C["surface"], foreground=C["text"],
                    indicatorbackground=C["surface2"], indicatorforeground="#ffffff",
                    upperbordercolor=C["border"], lowerbordercolor=C["border"],
                    focuscolor=C["surface"], indicatorsize=int(15 * sc))
        s.map("TCheckbutton",
              background=[("active", C["surface"])],
              indicatorbackground=[("selected", C["accent"]), ("pressed", C["surface3"])],
              upperbordercolor=[("selected", C["accent"])],
              lowerbordercolor=[("selected", C["accent"])])

        # slim scrollbar with no arrow buttons
        name = "Slim.Vertical.TScrollbar"
        s.layout(name, [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        s.configure(name, background=C["surface3"], troughcolor=C["bg"], bordercolor=C["bg"],
                    lightcolor=C["surface3"], darkcolor=C["surface3"], gripcount=0,
                    relief="flat", borderwidth=0, arrowsize=int(10 * sc), width=int(10 * sc))
        for opt in ("background", "lightcolor", "darkcolor", "bordercolor"):
            s.map(name, **{opt: [("disabled", C["bg"]), ("pressed", C["muted"]),
                                 ("active", C["faint"])]})

    def _dark_titlebar(self):
        """Windows 10/11: make the title bar dark to match."""
        try:
            import ctypes
            self.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            value = ctypes.c_int(1)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                        hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                    break
        except Exception:
            pass

    # --------------------------------------------------------
    # LAYOUT
    # --------------------------------------------------------
    def _build_widgets(self):
        top = tk.Frame(self, bg=C["bg"])
        top.pack(fill="x", padx=24, pady=(18, 12))
        lbl(top, "Telegram PDF Manager", size=16, bold=True).pack(side="left")

        self.page_var = tk.StringVar(value="download")
        Segmented(top, self.page_var,
                  [("Download + Verify", "download"), ("Rename", "rename"), ("Settings", "settings")],
                  accent=False).pack(side="right")

        host = tk.Frame(self, bg=C["bg"])
        host.pack(fill="both", expand=True, padx=24, pady=(0, 18))

        self.download_tab = tk.Frame(host, bg=C["bg"])
        self.rename_tab = tk.Frame(host, bg=C["bg"])
        self.settings_tab = tk.Frame(host, bg=C["bg"])
        self._pages = {"download": self.download_tab, "rename": self.rename_tab,
                       "settings": self.settings_tab}

        self._build_download_tab()
        self._build_rename_tab()
        self._build_settings_tab()

        self.page_var.trace_add("write", lambda *a: self._show_page())
        self._show_page()

    def _show_page(self):
        for frame in self._pages.values():
            frame.pack_forget()
        self._pages[self.page_var.get()].pack(fill="both", expand=True)

    # ---- Download + Verify tab ----
    def _build_download_tab(self):
        page = self.download_tab
        S = C["surface"]

        # --- where to download from
        card = Card(page)
        card.pack(fill="x", pady=(0, 10))
        self.source_card = card
        g = card.body
        g.columnconfigure(1, weight=1)

        self.channel_label = lbl(g, "Channel @username", color=C["muted"], width=17, anchor="w")
        self.channel_label.grid(row=0, column=0, sticky="w", pady=5)
        self.channel_var = tk.StringVar()
        ttk.Entry(g, textvariable=self.channel_var).grid(row=0, column=1, sticky="ew", pady=5)
        self.public_var = tk.StringVar(value="public")
        Segmented(g, self.public_var,
                  [("Public channel", "public"), ("Private group", "private")]
                  ).grid(row=0, column=2, padx=(12, 0))
        self.public_var.trace_add("write", self._on_source_type_change)

        lbl(g, "Save to", color=C["muted"], width=17, anchor="w").grid(row=1, column=0, sticky="w", pady=5)
        self.folder_var = tk.StringVar(value=self.config_data.get("download_folder", DEFAULT_DOWNLOAD_FOLDER))
        ttk.Entry(g, textvariable=self.folder_var).grid(row=1, column=1, sticky="ew", pady=5)
        ttk.Button(g, text="Browse\u2026", command=self._browse_download_folder).grid(
            row=1, column=2, padx=(12, 0))

        rr = tk.Frame(g, bg=S)
        rr.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.use_range_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(rr, text="Only download a chapter range", variable=self.use_range_var,
                        command=self._toggle_range_fields).pack(side="left")
        lbl(rr, "From", color=C["muted"]).pack(side="left", padx=(20, 6))
        self.chapter_start_var = tk.StringVar(value="1")
        self.start_entry = ttk.Entry(rr, textvariable=self.chapter_start_var, width=7)
        self.start_entry.pack(side="left")
        lbl(rr, "To", color=C["muted"]).pack(side="left", padx=(14, 6))
        self.chapter_end_var = tk.StringVar(value="")
        self.end_entry = ttk.Entry(rr, textvariable=self.chapter_end_var, width=7)
        self.end_entry.pack(side="left")
        lbl(rr, "(blank = latest)", size=9, color=C["faint"]).pack(side="left", padx=(8, 0))
        self._toggle_range_fields()

        # --- overall status (also holds the Start / Cancel buttons)
        stat = Card(page, pad=(18, 12))
        stat.pack(fill="x", pady=(0, 10))
        self.status_card = stat
        row = tk.Frame(stat.body, bg=S)
        row.pack(fill="x")
        btns = tk.Frame(row, bg=S)
        btns.pack(side="right")
        self.cancel_button = ttk.Button(btns, text="Cancel", command=self._cancel_current_job,
                                        state="disabled")
        self.cancel_button.pack(side="right", padx=(8, 0))
        self.download_button = ttk.Button(btns, text="Start Download", style="Accent.TButton",
                                          command=self._start_download)
        self.download_button.pack(side="right")
        self.status_pct = lbl(row, "", size=13, bold=True, color=C["muted"])
        self.status_pct.pack(side="right", padx=(0, 16))
        self.status_title = lbl(row, "Ready to download", size=13, bold=True, anchor="w")
        self.status_title.pack(side="left")
        self.status_sub = lbl(stat.body, "", size=10, color=C["muted"], anchor="w", justify="left")
        self.status_sub.pack(fill="x", pady=(2, 10))
        self.status_sub.bind("<Configure>", lambda e: self.status_sub.configure(wraplength=e.width))
        self.bar = Bar(stat.body, height=int(8 * self.sc), bg=S)
        self.bar.pack(fill="x")
        self.source_line = lbl(stat.body, "", size=9, color=C["faint"], anchor="w")

        # --- activity log (collapsible, sits at the very bottom)
        bottom = tk.Frame(page, bg=C["bg"])
        bottom.pack(side="bottom", fill="x")
        foot = tk.Frame(bottom, bg=C["bg"])
        foot.pack(fill="x", pady=(8, 0))
        self.log_toggle = lbl(foot, "\u25b8  Activity log", size=10, color=C["muted"], cursor="hand2")
        self.log_toggle.pack(side="left")
        self.log_toggle.bind("<Button-1>", lambda e: self._toggle_log())
        self.log_toggle.bind("<Enter>", lambda e: self.log_toggle.configure(fg=C["text"]))
        self.log_toggle.bind("<Leave>", lambda e: self.log_toggle.configure(fg=C["muted"]))

        self.log_wrap = tk.Frame(bottom, bg=C["bg"])
        self.log_box = tk.Text(self.log_wrap, height=9, state="disabled", wrap="word",
                               bg=C["surface"], fg=C["text"], relief="flat", bd=0,
                               highlightthickness=1, highlightbackground=C["border"],
                               highlightcolor=C["border"], padx=12, pady=8,
                               font=(MONO, 9), selectbackground=C["accent"])
        log_scroll = ttk.Scrollbar(self.log_wrap, orient="vertical", style="Slim.Vertical.TScrollbar",
                                   command=self.log_box.yview)
        self.log_box.configure(yscrollcommand=log_scroll.set)
        log_scroll.pack(side="right", fill="y", padx=(6, 0))
        self.log_box.pack(side="left", fill="both", expand=True)
        self.log_box.tag_configure("ok", foreground=C["green"])
        self.log_box.tag_configure("err", foreground=C["red"])
        self.log_open = False

        # --- the live download list (takes all the remaining space)
        self.queue_view = QueueView(page, scale=self.sc)
        self.queue_view.pack(fill="both", expand=True)

    def _set_form_visible(self, visible):
        """Hide the channel form while a job runs so the download list gets the room."""
        if visible:
            self.source_line.pack_forget()
            if not self.source_card.winfo_ismapped():
                self.source_card.pack(fill="x", pady=(0, 10), before=self.status_card)
        else:
            self.source_card.pack_forget()
            self.source_line.configure(
                text=f"{self.channel_var.get().strip()}   \u2192   {self.folder_var.get().strip()}")
            self.source_line.pack(fill="x", pady=(8, 0))

    def _toggle_log(self, show=None):
        self.log_open = (not self.log_open) if show is None else show
        if self.log_open:
            self.log_wrap.pack(fill="x", pady=(6, 0))
            self.log_toggle.configure(text="\u25be  Activity log")
            self.log_box.see("end")
        else:
            self.log_wrap.pack_forget()
            self.log_toggle.configure(text="\u25b8  Activity log")

    def _on_source_type_change(self, *_):
        self.channel_label.configure(
            text="Channel @username" if self.public_var.get() == "public" else "Group name")

    def _toggle_range_fields(self):
        state = "normal" if self.use_range_var.get() else "disabled"
        self.start_entry.configure(state=state)
        self.end_entry.configure(state=state)

    def _browse_download_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.folder_var.get() or str(Path.home()))
        if chosen:
            self.folder_var.set(chosen)

    # ---- Rename tab ----
    def _build_rename_tab(self):
        page = self.rename_tab
        S = C["surface"]

        note = ("This step is completely optional. It renames PDFs in a folder "
                "with a number prefix (e.g. '002 - Chapter 2.pdf') so CDisplay/"
                "CDisplayEx opens them in the right reading order. By default the "
                "number is the real chapter number from each filename, so a folder "
                "that starts at chapter 2 stays numbered from 2. Nothing is "
                "renamed until you click Apply after previewing.")
        lbl(page, note, size=10, color=C["muted"], anchor="w", justify="left").pack(fill="x", pady=(0, 12))
        page.winfo_children()[-1].bind(
            "<Configure>", lambda e: e.widget.configure(wraplength=e.width))

        card = Card(page)
        card.pack(fill="x", pady=(0, 10))
        g = card.body
        g.columnconfigure(1, weight=1)

        lbl(g, "Folder to rename", color=C["muted"], width=17, anchor="w").grid(row=0, column=0, sticky="w", pady=5)
        self.rename_folder_var = tk.StringVar(value=self.config_data.get("download_folder", DEFAULT_DOWNLOAD_FOLDER))
        ttk.Entry(g, textvariable=self.rename_folder_var).grid(row=0, column=1, sticky="ew", pady=5)
        ttk.Button(g, text="Browse\u2026", command=self._browse_rename_folder).grid(row=0, column=2, padx=(12, 0))

        row2 = tk.Frame(g, bg=S)
        row2.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        lbl(row2, "Pad numbers to this many digits", color=C["muted"]).pack(side="left")
        self.pad_digits_var = tk.StringVar(value="3")
        ttk.Entry(row2, textvariable=self.pad_digits_var, width=5).pack(side="left", padx=8)
        self.keep_name_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(row2, text="Keep original filename after the number",
                        variable=self.keep_name_var).pack(side="left", padx=(16, 0))

        self.use_chapter_numbers_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            g, text="Number by the chapter number in each filename (untick to just count 1, 2, 3...)",
            variable=self.use_chapter_numbers_var).grid(row=2, column=0, columnspan=3, sticky="w", pady=(10, 0))

        btn_row = tk.Frame(g, bg=S)
        btn_row.grid(row=3, column=0, columnspan=3, sticky="w", pady=(14, 0))
        ttk.Button(btn_row, text="Preview", command=self._preview_rename).pack(side="left")
        self.apply_rename_button = ttk.Button(btn_row, text="Apply Rename", style="Accent.TButton",
                                              command=self._apply_rename, state="disabled")
        self.apply_rename_button.pack(side="left", padx=8)

        lbl(page, "Preview (old name \u2192 new name)", size=10, color=C["muted"], anchor="w").pack(fill="x")
        wrap = tk.Frame(page, bg=C["bg"])
        wrap.pack(fill="both", expand=True, pady=(6, 0))
        self.rename_box = tk.Text(wrap, state="disabled", wrap="none", bg=C["surface"], fg=C["text"],
                                  relief="flat", bd=0, highlightthickness=1,
                                  highlightbackground=C["border"], highlightcolor=C["border"],
                                  padx=12, pady=8, font=(MONO, 9), selectbackground=C["accent"])
        sb = ttk.Scrollbar(wrap, orient="vertical", style="Slim.Vertical.TScrollbar",
                           command=self.rename_box.yview)
        self.rename_box.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y", padx=(6, 0))
        self.rename_box.pack(side="left", fill="both", expand=True)

        self._current_rename_plan = None

    def _browse_rename_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.rename_folder_var.get() or str(Path.home()))
        if chosen:
            self.rename_folder_var.set(chosen)

    def _write_rename_box(self, text):
        self.rename_box.configure(state="normal")
        self.rename_box.delete("1.0", "end")
        self.rename_box.insert("end", text)
        self.rename_box.configure(state="disabled")

    def _preview_rename(self):
        try:
            digits = int(self.pad_digits_var.get())
        except ValueError:
            messagebox.showerror("Invalid input", "Digit padding must be a number.")
            return

        result, error = build_rename_plan(
            self.rename_folder_var.get(), pad_digits=digits,
            keep_original_name=self.keep_name_var.get(),
            use_chapter_numbers=self.use_chapter_numbers_var.get())

        if error:
            messagebox.showerror("Error", error)
            return

        plan = result["plan"]
        skipped = result["skipped"]
        if not plan:
            msg = "No PDF files found in this folder."
            if skipped:
                msg = ("None of the PDFs have a chapter number in their name, so "
                       "nothing can be numbered. Untick the chapter-number option "
                       "above to just count 1, 2, 3...")
            self._write_rename_box(msg)
            self.apply_rename_button.configure(state="disabled")
            self._current_rename_plan = None
            return

        lines = [f"Found {len(plan)} PDF file(s) to number. Proposed reading order:\n"]
        for old, new in plan:
            marker = " (no change)" if old.name == new.name else ""
            lines.append(f"{old.name}  ->  {new.name}{marker}")

        if result["duplicates"]:
            nums = ", ".join(f"{n:g}" for n in result["duplicates"])
            lines.append(f"\nHeads-up: more than one file has chapter number {nums}. "
                         "They were both kept and the second one got a (2) on the end.")
        if skipped:
            lines.append(f"\n{len(skipped)} file(s) have no chapter number in the name, "
                         "so they will be left exactly as they are:")
            lines.extend(f"    {f.name}" for f in skipped)

        self._write_rename_box("\n".join(lines))

        self._current_rename_plan = plan
        changes = count_changes(plan)
        self.apply_rename_button.configure(state="normal" if changes else "disabled")

    def _apply_rename(self):
        if not self._current_rename_plan:
            return
        changes = count_changes(self._current_rename_plan)
        confirm = messagebox.askyesno(
            "Confirm rename",
            f"Rename {changes} file(s) now? "
            "This matches the preview you just saw.")
        if not confirm:
            return
        try:
            apply_rename_plan(self._current_rename_plan)
        except Exception as e:
            messagebox.showerror("Rename failed", str(e))
            return
        messagebox.showinfo("Done", f"Renamed {changes} file(s).")
        self._current_rename_plan = None
        self.apply_rename_button.configure(state="disabled")
        self._preview_rename()

    # ---- Settings tab ----
    def _build_settings_tab(self):
        page = self.settings_tab
        S = C["surface"]

        note = ("These are the same API ID / API Hash you already used in your "
                "old scripts (from my.telegram.org). They're saved on this "
                "computer only, in:\n" + str(CONFIG_PATH))
        n = lbl(page, note, size=10, color=C["muted"], anchor="w", justify="left")
        n.pack(fill="x", pady=(0, 12))
        n.bind("<Configure>", lambda e: e.widget.configure(wraplength=e.width))

        card = Card(page)
        card.pack(fill="x")
        grid = card.body
        grid.columnconfigure(1, weight=1)

        def field_label(row, text):
            lbl(grid, text, color=C["muted"], anchor="w").grid(row=row, column=0, sticky="w", pady=7, padx=(0, 18))

        field_label(0, "API ID")
        self.api_id_var = tk.StringVar()
        ttk.Entry(grid, textvariable=self.api_id_var).grid(row=0, column=1, sticky="ew", pady=3)

        field_label(1, "API Hash")
        self.api_hash_var = tk.StringVar()
        ttk.Entry(grid, textvariable=self.api_hash_var, show="\u2022").grid(row=1, column=1, sticky="ew", pady=3)

        field_label(2, "Session name")
        self.session_name_var = tk.StringVar()
        session_options = existing_session_files()
        self.session_combo = ttk.Combobox(grid, textvariable=self.session_name_var, values=session_options)
        self.session_combo.grid(row=2, column=1, sticky="ew", pady=3)

        field_label(3, "Max simultaneous downloads")
        self.max_workers_var = tk.StringVar()
        ttk.Entry(grid, textvariable=self.max_workers_var, width=8).grid(row=3, column=1, sticky="w", pady=3)

        field_label(4, "Max retries per file")
        self.max_retries_var = tk.StringVar()
        ttk.Entry(grid, textvariable=self.max_retries_var, width=8).grid(row=4, column=1, sticky="w", pady=3)

        field_label(5, "PDF password")
        self.pdf_password_var = tk.StringVar()
        ttk.Entry(grid, textvariable=self.pdf_password_var, show="\u2022").grid(row=5, column=1, sticky="ew", pady=3)
        lbl(grid, "Leave blank if none \u2014 encrypted PDFs are decrypted during Verify.",
            size=9, color=C["faint"], anchor="w").grid(row=6, column=1, sticky="w")

        hint = ("If you already logged in before with one of the old scripts, pick "
                "that same session name above (e.g. 'telegram_pdf_downloader_new' or "
                "'telegram_pdf_downloader_reincarnated') and it'll reuse that login "
                "instead of asking you to log in again.")
        h = lbl(page, hint, size=10, color=C["muted"], anchor="w", justify="left")
        h.pack(fill="x", pady=(12, 12))
        h.bind("<Configure>", lambda e: e.widget.configure(wraplength=e.width))

        row = tk.Frame(page, bg=C["bg"])
        row.pack(fill="x")
        ttk.Button(row, text="Save Settings", style="Accent.TButton",
                   command=self._save_settings).pack(side="left")
        self.save_note = lbl(row, "", size=10, color=C["green"])
        self.save_note.pack(side="left", padx=12)

    def _load_settings_into_fields(self):
        self.api_id_var.set(str(self.config_data.get("api_id", "")))
        self.api_hash_var.set(self.config_data.get("api_hash", ""))
        self.session_name_var.set(self.config_data.get("session_name", "telegram_pdf_manager"))
        self.max_workers_var.set(str(self.config_data.get("max_workers", 5)))
        self.max_retries_var.set(str(self.config_data.get("max_retries", 5)))
        self.pdf_password_var.set(self.config_data.get("pdf_password", ""))

    def _save_settings(self):
        self.config_data["api_id"] = self.api_id_var.get().strip()
        self.config_data["api_hash"] = self.api_hash_var.get().strip()
        self.config_data["session_name"] = self.session_name_var.get().strip() or "telegram_pdf_manager"
        self.config_data["download_folder"] = self.folder_var.get().strip() or DEFAULT_DOWNLOAD_FOLDER
        try:
            self.config_data["max_workers"] = int(self.max_workers_var.get())
        except ValueError:
            self.config_data["max_workers"] = 5
        try:
            self.config_data["max_retries"] = int(self.max_retries_var.get())
        except ValueError:
            self.config_data["max_retries"] = 5
        self.config_data["pdf_password"] = self.pdf_password_var.get()
        save_config(self.config_data)
        self.save_note.configure(text="\u2713  Saved")
        self.after(2500, lambda: self.save_note.configure(text=""))

    # --------------------------------------------------------
    # LOG HELPERS (thread-safe: worker threads only ever put()
    # onto the queue; only the Tk main loop touches widgets)
    # --------------------------------------------------------
    def _log(self, text):
        self.log_queue.put(("log", text))

    def _emit(self, kind, payload=None):
        """Used by the download worker to send live updates to the window."""
        self.log_queue.put((kind, payload))

    @staticmethod
    def _log_tag(line):
        low = line.lower()
        if "\u2717" in line or "failed" in low or "error" in low:
            return "err"
        if "\u2713" in line or "complete" in low or "successfully" in low:
            return "ok"
        return ()

    def _append_log(self, lines):
        """Add several log lines with a single widget update."""
        if not lines:
            return
        self.log_box.configure(state="normal")
        for line in lines:
            self.log_box.insert("end", line + "\n", self._log_tag(line))
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _poll_log_queue(self):
        try:
            self._drain_queue()
        except Exception:
            import traceback
            traceback.print_exc()
        finally:
            self.after(100, self._poll_log_queue)

    def _ask_from_thread(self, prompt, secret=False):
        """Called from a background thread: shows a pop-up on the main window
        thread and waits for the answer. Returns None if the user cancels."""
        done = threading.Event()
        holder = {}
        self.log_queue.put(("ask", (prompt, secret, holder, done)))
        done.wait()
        return holder.get("value")

    def _show_ask_dialog(self, prompt, secret, holder, done):
        from tkinter import simpledialog
        try:
            holder["value"] = simpledialog.askstring(
                "Telegram login", prompt, show="*" if secret else None, parent=self)
        finally:
            done.set()

    def _drain_queue(self):
        lines = []
        try:
            for _ in range(1000):  # cap per tick so the window never stalls on a flood of messages
                kind, payload = self.log_queue.get_nowait()
                if kind == "log":
                    lines.append(payload)
                elif kind == "file":
                    self._apply_file_update(*payload)
                elif kind == "queue":
                    self._apply_queue(payload)
                elif kind == "stage":
                    self._apply_stage(*payload)
                elif kind == "verify_item":
                    self._apply_verify_item(payload)
                else:
                    self._append_log(lines)  # keep log lines in order before handling the event
                    lines = []
                    if kind == "ask":
                        self.after(0, self._show_ask_dialog, *payload)
                    elif kind == "download_done":
                        self._on_download_done(payload)
                    elif kind == "verify_done":
                        self._on_verify_done(payload)
        except queue.Empty:
            pass
        self._append_log(lines)
        if self._dirty:
            self._dirty = False
            self.queue_view.refresh()
        self._refresh_status()

    # --------------------------------------------------------
    # LIVE LIST + STATUS CARD
    # --------------------------------------------------------
    def _apply_queue(self, entries):
        items = [FileItem(key, name, number, size)
                 for number, (key, name, size) in enumerate(entries, start=1)]
        self.items_by_key = {it.key: it for it in items}
        self.items_by_name = {it.name.lower(): it for it in items}
        self.queue_view.set_items(items)
        self._samples.clear()
        self._dirty = False

    def _apply_file_update(self, key, fields):
        item = self.items_by_key.get(key)
        if item is None:
            return
        new_state = fields.get("state")
        if new_state == "done" and item.state != "done" and "finished_at" not in fields:
            item.finished_at = time.time()
        for name, value in fields.items():
            if name in FileItem.__slots__:
                setattr(item, name, value)
        self._dirty = True

    def _apply_stage(self, stage, text=""):
        if self.cancel_event.is_set() and stage != "problem":
            return
        if stage == "downloading":
            self._set_stage("downloading")
        elif stage == "problem":
            self._set_stage("problem", "Nothing was downloaded", text, color=C["amber"])
            self._toggle_log(True)
        else:
            self._set_stage(stage, text)

    def _set_stage(self, stage, text="", sub="", color=None):
        self.stage, self.stage_text, self.stage_sub, self.stage_color = stage, text, sub, color
        self.bar.indeterminate(stage in ("connecting", "scanning", "cancelling"))

    def _apply_verify_item(self, payload):
        path, ok, message, number, total = payload
        self.verify_done, self.verify_total = number, total
        item = self.items_by_name.get(path.name.lower())
        if ok:
            if item is not None and item.state == "done":
                item.verified = True
                item.vnote = verify_summary(message)
        else:
            if item is None:
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                item = FileItem(("extra", path.name), path.name, len(self.queue_view.items) + 1, size)
                self.queue_view.add_item(item)
                self.items_by_name[path.name.lower()] = item
            item.state = "failed"
            item.verified = False
            item.note = message
        self._dirty = True

    def _refresh_status(self):
        items = self.queue_view.items
        n = len(items)
        counts = {"queued": 0, "active": 0, "waiting": 0, "done": 0, "failed": 0, "stopped": 0}
        skipped = total_b = done_b = 0
        for it in items:
            counts[it.state] += 1
            if it.skipped:
                skipped += 1
                continue
            total_b += it.total or 0
            if it.state == "done":
                done_b += it.total or 0
            elif it.state in ("active", "waiting"):
                done_b += it.received or 0

        stage = self.stage
        title, sub, pct = self.stage_text, self.stage_sub, ""
        color = self.stage_color or C["text"]
        fraction = None

        if stage == "idle":
            title = "Ready to download"
            sub = "Enter a channel above and press Start Download."
            fraction = 0
        elif stage == "downloading":
            title = f"Downloading \u2014 {counts['done']} of {n} files"
            now = time.monotonic()
            if not self._samples or now - self._samples[-1][0] >= 0.5:
                self._samples.append((now, done_b))
            while len(self._samples) > 2 and now - self._samples[0][0] > 6:
                self._samples.popleft()
            speed = 0.0
            if len(self._samples) >= 2:
                (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
                if t1 - t0 >= 1:
                    speed = max(0.0, (b1 - b0) / (t1 - t0))
            parts = []
            busy = counts["active"] + counts["waiting"]
            if busy:
                parts.append(f"{busy} active")
            if counts["queued"]:
                parts.append(f"{counts['queued']} waiting")
            if counts["failed"]:
                parts.append(f"{counts['failed']} failed")
            if speed:
                parts.append(f"{human_size(speed)}/s")
                if total_b > done_b:
                    parts.append(f"{human_time((total_b - done_b) / speed)} left")
            if skipped:
                parts.append(f"{skipped} already on disk")
            sub = "  \u00b7  ".join(parts)
            fraction = done_b / total_b if total_b else (counts["done"] / n if n else 0)
            pct = f"{int(fraction * 100)}%"
        elif stage == "verifying":
            title = (f"Verifying PDFs \u2014 {self.verify_done} of {self.verify_total}"
                     if self.verify_total else "Verifying PDFs\u2026")
            sub = "Checking that every file opens correctly."
            fraction = self.verify_done / self.verify_total if self.verify_total else 0
            pct = f"{int(fraction * 100)}%" if self.verify_total else ""
        elif stage in ("done", "problem", "cancelled"):
            fraction = 1 if stage == "done" else 0

        self.status_title.configure(text=title, fg=color)
        self.status_sub.configure(text=sub)
        self.status_pct.configure(text=pct)
        if fraction is not None:
            self.bar.set(fraction, (self.stage_color or C["accent"]) if stage == "done" else C["accent"])

    # --------------------------------------------------------
    # DOWNLOAD -> auto VERIFY pipeline
    # --------------------------------------------------------
    def _start_download(self):
        channel = self.channel_var.get().strip()
        if not channel:
            messagebox.showerror("Missing info", "Enter a channel name or @username.")
            return
        if not self.api_id_var.get().strip() or not self.api_hash_var.get().strip():
            messagebox.showerror("Missing info", "Fill in API ID and API Hash on the Settings tab first.")
            return

        use_range = self.use_range_var.get()
        chapter_start, chapter_end = 1, None
        if use_range:
            try:
                chapter_start = float(self.chapter_start_var.get())
            except ValueError:
                messagebox.showerror("Invalid input", "'From chapter' must be a number.")
                return
            end_text = self.chapter_end_var.get().strip()
            if end_text:
                try:
                    chapter_end = float(end_text)
                except ValueError:
                    messagebox.showerror("Invalid input", "'To chapter' must be a number or left blank.")
                    return

        download_folder = self.folder_var.get().strip() or DEFAULT_DOWNLOAD_FOLDER
        self.last_download_folder = download_folder
        self.rename_folder_var.set(download_folder)

        self.cancel_event = threading.Event()
        self.download_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self._set_form_visible(False)

        self.items_by_key, self.items_by_name = {}, {}
        self.queue_view.clear()
        self._samples.clear()
        self.verify_done = self.verify_total = 0
        self._set_stage("connecting", "Connecting to Telegram\u2026",
                        "First time on this account? A login box will pop up \u2014 "
                        "enter your phone number, then the code Telegram sends you.")
        self._toggle_log(False)

        job = DownloadJob(
            log_fn=self._log,
            cancel_event=self.cancel_event,
            api_id=self.api_id_var.get().strip(),
            api_hash=self.api_hash_var.get().strip(),
            session_name=self.session_name_var.get().strip() or "telegram_pdf_manager",
            channel=channel,
            is_public=(self.public_var.get() == "public"),
            use_range=use_range,
            chapter_start=chapter_start,
            chapter_end=chapter_end,
            download_folder=download_folder,
            max_workers=int(self.max_workers_var.get() or 5),
            max_retries=int(self.max_retries_var.get() or 5),
            event_fn=self._emit,
            ask_fn=self._ask_from_thread,
        )

        def runner():
            future = asyncio.run_coroutine_threadsafe(job.run(), self.loop)
            try:
                stats = future.result()
            except Exception as e:
                self._log(f"Download error: {e}")
                self._emit("stage", ("problem", f"Download error: {short_error(e)}"))
                stats = {"successful": 0, "failed": 0, "total": 0}
            self.log_queue.put(("download_done", (stats, download_folder)))

        threading.Thread(target=runner, daemon=True).start()

    def _cancel_current_job(self):
        self.cancel_event.set()
        self.cancel_button.configure(state="disabled")
        self._log("Cancelling... (finishing current file first)")
        self._set_stage("cancelling", "Cancelling\u2026",
                        "Finishing the files already in progress.")

    def _on_download_done(self, payload):
        stats, download_folder = payload
        self.cancel_button.configure(state="disabled")

        if self.cancel_event.is_set():
            items = self.queue_view.items
            for it in items:
                if it.state in ("queued", "active", "waiting"):
                    it.state = "stopped"
            done = sum(1 for it in items if it.state == "done")
            text = (f"Cancelled \u2014 {done} of {len(items)} files downloaded" if items
                    else "Cancelled")
            self._set_stage("cancelled", text, color=C["amber"])
            self.download_button.configure(state="normal")
            self._set_form_visible(True)
            self._dirty = True
            return

        if self.stage == "problem":
            # Nothing was downloaded, so there is nothing to verify.
            self.download_button.configure(state="normal")
            self._set_form_visible(True)
            return

        self._log("")
        self._log("Starting automatic verification of downloaded PDFs...")
        self._set_stage("verifying")

        pdf_password = self.pdf_password_var.get()

        def on_result(path, ok, message, number, total):
            self.log_queue.put(("verify_item", (path, ok, message, number, total)))

        def verify_runner():
            results = run_verify(download_folder, self._log, self.cancel_event, pdf_password, on_result)
            self.log_queue.put(("verify_done", results))

        threading.Thread(target=verify_runner, daemon=True).start()

    def _on_verify_done(self, results):
        self.download_button.configure(state="normal")
        self._set_form_visible(True)
        valid = len(results.get("valid", []))
        problems = sum(1 for it in self.queue_view.items if it.state == "failed")
        if problems:
            self._set_stage(
                "done", f"Finished \u2014 {plural(problems, 'file')} need{'s' if problems == 1 else ''} attention",
                "Press Start Download again: files that are already good are skipped "
                "and only the problem ones are fetched again.", color=C["amber"])
        elif valid:
            self._set_stage("done", f"All done \u2014 {plural(valid, 'PDF')} verified",
                            f"Saved to {self.last_download_folder}", color=C["green"])
        else:
            self._set_stage("done", "Finished", f"Saved to {self.last_download_folder}")
        self._dirty = True


if __name__ == "__main__":
    enable_high_dpi()
    app = App()
    app.mainloop()
