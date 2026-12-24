import json
import os
import logging
import time
from typing import Dict
from src.config import settings

log = logging.getLogger(__name__)
DB_FILE = str(settings.data_path / settings.BLACKLIST_DB_FILE)

class BlacklistManager:
	def __init__(self):
		self.data = self._load_db()

	def _load_db(self) -> Dict:
		if not os.path.exists(DB_FILE):
			return {"banned": [], "warnings": {}}
		try:
			with open(DB_FILE, 'r') as f: return json.load(f)
		except: return {"banned": [], "warnings": {}}

	def _save_db(self):
		os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
		with open(DB_FILE, 'w') as f: json.dump(self.data, f, indent=2)

	def is_banned(self, user_id: int) -> bool:
		return user_id in self.data["banned"]

	def ban_user(self, user_id: int):
		if user_id not in self.data["banned"]:
			self.data["banned"].append(user_id)
			if str(user_id) in self.data["warnings"]: del self.data["warnings"][str(user_id)]
			self._save_db()

	def unban_user(self, user_id: int):
		if user_id in self.data["banned"]:
			self.data["banned"].remove(user_id)
			self._save_db()
			return True
		return False

	def add_strike(self, user_id: int, max_strikes: int | None = None) -> str:
		"""Record a strike; warnings older than WARNING_EXPIRE_DAYS reset."""
		limit = max_strikes if max_strikes is not None else settings.MAX_STRIKES
		uid_str = str(user_id)
		raw = self.data["warnings"].get(uid_str, 0)
		if isinstance(raw, dict):
			count = int(raw.get("count") or 0)
			last_at = float(raw.get("last_at") or 0)
		else:  # legacy plain-int format
			count, last_at = int(raw or 0), 0.0
		if last_at and time.time() - last_at > settings.WARNING_EXPIRE_DAYS * 86400:
			count = 0
		current = count + 1
		if current >= limit:
			self.ban_user(user_id)
			return "banned"
		self.data["warnings"][uid_str] = {"count": current, "last_at": time.time()}
		self._save_db()
		return "warned"

	def get_strike_count(self, user_id: int) -> int:
		raw = self.data["warnings"].get(str(user_id), 0)
		if isinstance(raw, dict):
			last_at = float(raw.get("last_at") or 0)
			if last_at and time.time() - last_at > settings.WARNING_EXPIRE_DAYS * 86400:
				return 0
			return int(raw.get("count") or 0)
		return int(raw or 0)

blacklist = BlacklistManager()
