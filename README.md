# Telegram PDF Manager

A simple Windows desktop app that downloads PDF files from a Telegram channel or group, checks that they are not broken, and (optionally) renames them so your PDF reader shows them in the right order.

I built it to download comic/manhwa chapters and read them in CDisplayEx, but it works for any PDFs.

## What it does

1. **Download** – connects to a public or private Telegram channel/group and downloads every PDF in it. You can also download only a range of chapters (for example 10 to 25). Downloads retry automatically if they fail, and you can resume later.
2. **Verify** – runs automatically after downloading and checks that every PDF actually opens and is not incomplete or corrupted.
3. **Decrypt** – if the PDFs are password-protected and you enter the password, they are unlocked so they open normally.
4. **Rename** (optional) – adds a number at the start of each file name (like `001`, `002`, `003`) so readers such as CDisplayEx sort the chapters correctly.

The Download tab shows a live list: files downloading now at the top, anything that needs attention next, then what is queued, then what is finished.

## Getting started (the easy way: the .exe)

1. Go to the **Releases** page of this repository (right side of the page) and download `telegram_pdf_manager.exe`.
2. Run it. Windows may show a "Windows protected your PC" warning because the app is not signed. Click **More info → Run anyway** if you trust it. You can read all the source code in this repository.

## Getting your own Telegram API ID and API Hash

The app needs its own keys from Telegram. They are free and take a minute:

1. Go to **https://my.telegram.org** and log in with your phone number.
2. Click **API development tools**.
3. Fill in the form (the app name can be anything, for example "PDF Manager") and submit.
4. Telegram shows you an **api_id** (a number) and an **api_hash** (a long string of letters and numbers).

> **Keep these private.** Never share your API hash or post it online. It belongs to your account.

## First-time setup in the app

1. Open the **Settings** tab.
2. Type in your **API ID** and **API Hash**.
3. Click **Save**.
4. Go to the **Download** tab, choose a channel or group and a download folder, and click **Start Download**.
5. The first time only, pop-ups will ask for your **phone number** (with country code, like `+260XXXXXXXXX`), then the **login code** Telegram sends you, and your Telegram password if you have two-step verification turned on.

After that, the login is remembered and you will not be asked again.

## Where your settings are stored

Everything private stays on your own computer, in this hidden folder:

```
C:\Users\<your name>\.telegram_pdf_manager\
```

- `config.json` – your API ID, API hash and settings
- `*.session` – your saved Telegram login

**Never share or upload these files.** Anyone who has the `.session` file can use your Telegram account.

## Running from the source code (optional)

You only need this if you want to run or change the code yourself.

1. Install Python 3 from python.org.
2. Open a terminal in the project folder and install the requirements:

```
pip install telethon pymupdf
```

3. Run the app:

```
python telegram_pdf_manager.py
```

## Building your own .exe (optional)

```
pip install pyinstaller
pyinstaller --onefile --windowed telegram_pdf_manager.py
```

The exe appears in the `dist` folder.

## Built with

- Python and Tkinter (the window and buttons)
- [Telethon](https://github.com/LonamiWebs/Telethon) (talking to Telegram)
- [PyMuPDF](https://pymupdf.readthedocs.io/) (checking and unlocking PDFs)

## Please use it responsibly

Only download files you have the right to access. This project is not affiliated with or endorsed by Telegram.
