"""One-time Telegram login for the standby bot: creates its own session file."""
import os

from dotenv import load_dotenv
from telethon.sync import TelegramClient

load_dotenv(".env")
client = TelegramClient("notebooklm_session", int(os.environ["API_ID"]), os.environ["API_HASH"])
client.start(phone=os.environ.get("PHONE_NUMBER"))        # asks for the code (and the 2FA password, if set)
me = client.get_me()
print(f"logged in as {me.first_name} (id {me.id}); session saved as notebooklm_session.session")
client.disconnect()
