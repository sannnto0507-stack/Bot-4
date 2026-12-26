# Run once on your own device to create the SESSION secret. Never share or upload its output.
from telethon.sessions import StringSession
from telethon.sync import TelegramClient

with TelegramClient(StringSession(), int(input("API_ID: ")), input("API_HASH: ")) as client:
    print("SESSION =", client.session.save())
