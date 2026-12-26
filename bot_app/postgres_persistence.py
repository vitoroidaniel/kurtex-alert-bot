"""Keep python-telegram-bot persistence on the PostgreSQL session repository."""
import asyncio
from copy import deepcopy

from telegram.ext import DictPersistence, PersistenceInput


class PostgresPersistence(DictPersistence):
    def __init__(self, sessions):
        super().__init__(
            store_data=PersistenceInput(user_data=True, chat_data=False, bot_data=False, callback_data=False),
            update_interval=30,
        )
        self.sessions = sessions

    async def get_user_data(self):
        return await asyncio.to_thread(self.sessions.get_users)

    async def update_user_data(self, user_id, data):
        await asyncio.to_thread(self.sessions.update_user, user_id, data)

    async def checkpoint_delivery(self, user_id, data):
        # PTB's scheduled persistence reports failures to its error handler.
        # Report confirmation needs the committed receipt or the actual error.
        await self.update_user_data(user_id, deepcopy(data))

    async def drop_user_data(self, user_id):
        await asyncio.to_thread(self.sessions.drop_user, user_id)

    async def get_conversations(self, name):
        return await asyncio.to_thread(self.sessions.get_conversations, name)

    async def update_conversation(self, name, key, new_state):
        await asyncio.to_thread(self.sessions.update_conversation, name, key, new_state)
