"""Anti-harassment guard for stranger private messages.

Layers, cheapest first (all before any AI call or owner notification):

1. First-contact verification - an unknown user must answer a one-tap
   arithmetic challenge (4 options; sub-3-second answers are re-challenged
   as automated). Until then nothing is forwarded and no AI runs.
2. Intent verification + first-contact quarantine - a newly verified
   stranger states in one sentence why they are contacting the owner.
   Genuine, specific intent forwards immediately; promotional, evasive
   or AI-unverifiable intent is held in quarantine for owner review,
   because production spammers pitch seconds after verifying.
   Grandfathered known contacts and users who were already forwarded
   before this layer existed are exempt from both.
3. Probation - links, media and forwarded messages are quarantined for
   owner review until the user is trusted (owner release/reply, or enough
   clean messages over at least the minimum probation age).
4. Score tiers - heuristic spam score maps to allow / quarantine / drop.
5. Flood + duplicate suppression - per-user hourly quota, identical
   content repeats, and cross-account campaign hashes.
6. Quarantine + digest - borderline content is stored silently and the
   owner gets a batched digest instead of one alert per harassment
   attempt. Owner can release (marks trusted), dismiss, or ban per item.
7. Strikes - drops, failed verification, flooding, high-score quarantine
   and AI-classified spam accrue strikes; reaching the threshold
   auto-bans (when ENABLE_AUTO_BAN is on). Link/media-only quarantine
   from an untrusted user does not strike (could be legitimate).

State lives in one JSON file under DATA_DIR and is written atomically.
Counters are kept so `/guardstats` can show what was intercepted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any

from src.config import settings
from src.services.rate_limit import WindowLimiter

log = logging.getLogger(__name__)

GUARD_FILE: Path = settings.data_path / "abuse_guard.json"


def content_hash(text: str, media_unique_id: str | None = None) -> str:
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    normalized = re.sub(r"\s+", "", normalized)
    payload = normalized or f"media:{media_unique_id or ''}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


class AbuseGuard:
    def __init__(self, path: Path = GUARD_FILE, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()
        self._data = self._load()
        # In-memory flood controls (reset on restart is acceptable; the
        # persistent strike/quarantine state is what must survive).
        self._private_limiter = WindowLimiter(settings.PRIVATE_MESSAGES_PER_HOUR, 3600)
        self._forward_limiter = WindowLimiter(settings.PRIVATE_FORWARDS_PER_HOUR, 3600)

    # ---------- persistence ----------

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("users", {})
                data.setdefault("quarantine", [])
                data.setdefault("counters", {})
                data.setdefault("campaigns", {})
                data.setdefault("last_digest_at", self.clock())
                return data
        except FileNotFoundError:
            pass
        except Exception as error:  # noqa: BLE001
            log.warning("Failed to load abuse guard state %s: %s", self.path, error)
        return {"users": {}, "quarantine": [], "counters": {}, "campaigns": {}, "last_digest_at": self.clock()}

    def _save_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except Exception as error:  # noqa: BLE001
            log.error("Failed to save abuse guard state: %s", error)

    def _user_locked(self, user_id: int) -> dict[str, Any]:
        return self._data["users"].setdefault(
            str(user_id),
            {
                "verified": False,
                "trusted": False,
                "clean_count": 0,
                "strikes": 0,
                "challenge": None,
                "recent_hashes": {},
                "first_seen": self.clock(),
                # First-contact quarantine bookkeeping. Records written by
                # older versions lack these fields; every read below uses
                # .get() with a safe default, so old state loads unchanged.
                "grandfathered": False,
                "first_contact_quarantined": 0,
                # Intent verification bookkeeping (same .get() rule).
                "intent_verified": False,
                "intent_attempts": 0,
                "intent_state": None,
            },
        )

    def _count_locked(self, key: str, amount: int = 1) -> None:
        counters = self._data["counters"]
        counters[key] = int(counters.get(key) or 0) + amount

    # ---------- trust state ----------

    def is_verified(self, user_id: int) -> bool:
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            return bool(record.get("verified"))

    def is_trusted(self, user_id: int) -> bool:
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            return bool(record.get("trusted"))

    def is_grandfathered(self, user_id: int) -> bool:
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            return bool(record.get("grandfathered"))

    def mark_verified(
        self, user_id: int, *, trusted: bool = False, grandfathered: bool = False
    ) -> None:
        with self._lock:
            record = self._user_locked(user_id)
            record["verified"] = True
            record["challenge"] = None
            if trusted:
                record["trusted"] = True
            if grandfathered:
                record["grandfathered"] = True
            self._save_locked()

    def mark_trusted(self, user_id: int) -> None:
        self.mark_verified(user_id, trusted=True)
        with self._lock:
            record = self._user_locked(user_id)
            record["intent_verified"] = True
            record["intent_state"] = "passed"
            self._save_locked()

    # ---------- intent verification ----------

    def _intent_exempt_locked(self, record: dict[str, Any]) -> bool:
        return bool(
            record.get("trusted")
            or record.get("grandfathered")
            or record.get("intent_verified")
            or int(record.get("clean_count") or 0) > 0
        )

    def needs_intent(self, user_id: int) -> bool:
        """True while a verified stranger still owes an intent sentence."""
        if not settings.ENABLE_INTENT_VERIFICATION:
            return False
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            if not record.get("verified") or self._intent_exempt_locked(record):
                return False
            return int(record.get("intent_attempts") or 0) < settings.INTENT_MAX_ATTEMPTS

    def intent_exhausted(self, user_id: int) -> bool:
        """True after failed intent attempts: quarantine path from here."""
        if not settings.ENABLE_INTENT_VERIFICATION:
            return False
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            if not record.get("verified") or self._intent_exempt_locked(record):
                return False
            return int(record.get("intent_attempts") or 0) >= settings.INTENT_MAX_ATTEMPTS

    def is_intent_verified(self, user_id: int) -> bool:
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            return bool(record.get("intent_verified"))

    def intent_awaiting(self, user_id: int) -> bool:
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            return record.get("intent_state") == "awaiting"

    def begin_intent(self, user_id: int) -> bool:
        """Mark that the next text message is the intent answer."""
        if not self.needs_intent(user_id):
            return False
        with self._lock:
            record = self._user_locked(user_id)
            if record.get("intent_state") != "awaiting":
                record["intent_state"] = "awaiting"
                self._count_locked("intent_prompts")
                self._save_locked()
            return True

    def record_intent_result(self, user_id: int, verdict: str) -> None:
        """Consume one intent attempt. verdict: genuine|promotional|generic|error."""
        with self._lock:
            record = self._user_locked(user_id)
            record["intent_attempts"] = int(record.get("intent_attempts") or 0) + 1
            if verdict == "genuine":
                record["intent_verified"] = True
                record["intent_state"] = "passed"
                self._count_locked("intent_passed")
            else:
                record["intent_state"] = "failed"
                self._count_locked(f"intent_failed_{verdict}")
            self._save_locked()
            log.info(
                "abuse_guard decision=intent_%s user_id=%s attempts=%s",
                verdict, user_id, record["intent_attempts"],
            )

    def mark_grandfathered(self, user_id: int) -> None:
        """Exempt a pre-guard known contact from first-contact quarantine."""
        self.mark_verified(user_id, grandfathered=True)

    def note_clean_forward(self, user_id: int) -> bool:
        """Count a clean forwarded message; returns True if now trusted.

        Clean count alone no longer confers trust: the account must also
        be at least PROBATION_MIN_TRUST_AGE_HOURS old in the guard, so a
        bait account cannot send a burst of clean messages and pitch
        minutes later. Owner release/reply still trusts instantly.
        """
        with self._lock:
            record = self._user_locked(user_id)
            record["clean_count"] = int(record.get("clean_count") or 0) + 1
            first_seen = float(record.get("first_seen") or self.clock())
            record.setdefault("first_seen", first_seen)
            age_hours = (self.clock() - first_seen) / 3600
            if (
                record["clean_count"] >= settings.PROBATION_CLEAN_MESSAGES_TO_TRUST
                and age_hours >= settings.PROBATION_MIN_TRUST_AGE_HOURS
            ):
                record["trusted"] = True
            trusted = bool(record["trusted"])
            self._save_locked()
            return trusted

    # ---------- first-contact verification ----------

    def _new_challenge_locked(self, record: dict[str, Any], attempts: int = 0) -> dict[str, Any]:
        a, b = random.randint(2, 9), random.randint(2, 9)
        correct = a + b
        options = {correct}
        while len(options) < 4:
            options.add(correct + random.choice([-3, -2, -1, 1, 2, 3]))
        challenge = {
            "question": f"{a} + {b} = ?",
            "options": sorted(options),
            "correct": correct,
            "attempts": attempts,
            "created_at": self.clock(),
        }
        record["challenge"] = challenge
        self._count_locked("challenges_issued")
        return challenge

    def start_challenge(self, user_id: int) -> dict[str, Any]:
        """Create (or reuse a fresh) arithmetic challenge for a stranger."""
        with self._lock:
            record = self._user_locked(user_id)
            existing = record.get("challenge")
            now = self.clock()
            if existing and now - float(existing.get("created_at") or 0) < settings.VERIFICATION_TTL_SECONDS:
                return existing
            challenge = self._new_challenge_locked(record)
            self._save_locked()
            return challenge

    def answer_challenge(self, user_id: int, answer: int) -> str:
        """Return 'verified', 'wrong', 'too_fast', 'expired' or 'locked'.

        Answers tapped within VERIFICATION_MIN_ANSWER_SECONDS of the
        challenge being issued look automated (production spammers solved
        in seconds): the attempt is counted and a fresh challenge issued,
        but no strike is recorded for a first too-fast answer — the
        caller only strikes on 'locked'.
        """
        with self._lock:
            record = self._user_locked(user_id)
            challenge = record.get("challenge")
            if not challenge:
                return "expired"
            elapsed = self.clock() - float(challenge.get("created_at") or 0)
            if elapsed > settings.VERIFICATION_TTL_SECONDS:
                record["challenge"] = None
                self._save_locked()
                return "expired"
            if elapsed < settings.VERIFICATION_MIN_ANSWER_SECONDS:
                attempts = int(challenge.get("attempts") or 0) + 1
                self._count_locked("challenges_too_fast")
                if attempts >= settings.VERIFICATION_MAX_ATTEMPTS:
                    record["challenge"] = None
                    self._save_locked()
                    return "locked"
                self._new_challenge_locked(record, attempts=attempts)
                self._save_locked()
                log.info("abuse_guard decision=challenge_too_fast user_id=%s", user_id)
                return "too_fast"
            if int(answer) == int(challenge.get("correct")):
                record["verified"] = True
                record["challenge"] = None
                self._count_locked("challenges_passed")
                self._save_locked()
                log.info("abuse_guard decision=verified user_id=%s", user_id)
                return "verified"
            challenge["attempts"] = int(challenge.get("attempts") or 0) + 1
            self._count_locked("challenges_failed")
            if challenge["attempts"] >= settings.VERIFICATION_MAX_ATTEMPTS:
                record["challenge"] = None
                self._save_locked()
                return "locked"
            self._save_locked()
            return "wrong"

    # ---------- strikes / auto-ban ----------

    def add_strike(self, user_id: int, reason: str) -> bool:
        """Add a strike; return True when the auto-ban threshold is hit."""
        with self._lock:
            record = self._user_locked(user_id)
            record["strikes"] = int(record.get("strikes") or 0) + 1
            record["last_strike_reason"] = reason
            record["last_strike_at"] = self.clock()
            self._count_locked("strikes")
            hit = bool(settings.ENABLE_AUTO_BAN and record["strikes"] >= settings.MAX_STRIKES)
            self._save_locked()
            log.info(
                "abuse_guard decision=strike user_id=%s strikes=%s reason=%s auto_ban=%s",
                user_id, record["strikes"], reason, hit,
            )
            return hit

    def strike_count(self, user_id: int) -> int:
        with self._lock:
            return int((self._data["users"].get(str(user_id)) or {}).get("strikes") or 0)

    # ---------- flood / duplicate / campaign ----------

    def check_private_quota(self, user_id: int) -> bool:
        return self._private_limiter.allow(user_id)

    def check_forward_quota(self) -> bool:
        return self._forward_limiter.allow("forwards")

    def check_duplicate(self, user_id: int, digest: str) -> bool:
        """True when this user repeats identical content too often."""
        if not digest:
            return False
        now = self.clock()
        with self._lock:
            record = self._user_locked(user_id)
            recent = {
                key: value for key, value in (record.get("recent_hashes") or {}).items()
                if now - float((value or {}).get("last_at") or 0) < settings.DUPLICATE_WINDOW_SECONDS
            }
            entry = recent.get(digest) or {"count": 0, "last_at": now}
            entry["count"] = int(entry.get("count") or 0) + 1
            entry["last_at"] = now
            recent[digest] = entry
            record["recent_hashes"] = dict(list(recent.items())[-50:])
            self._save_locked()
            return entry["count"] > settings.DUPLICATE_MAX_REPEATS

    def note_campaign(self, digest: str, user_id: int) -> int:
        """Track identical dropped content across accounts.

        Returns how many distinct users sent it recently; >=3 means a
        coordinated spam campaign, so later copies can be dropped on sight
        even if a fresh account tweaks nothing else.
        """
        if not digest:
            return 0
        now = self.clock()
        with self._lock:
            campaigns = {
                key: value for key, value in (self._data.get("campaigns") or {}).items()
                if now - float((value or {}).get("last_at") or 0) < 86400
            }
            entry = campaigns.get(digest) or {"users": [], "last_at": now}
            if user_id not in entry["users"]:
                entry["users"] = [*entry["users"], user_id][-50:]
            entry["last_at"] = now
            campaigns[digest] = entry
            self._data["campaigns"] = dict(list(campaigns.items())[-500:])
            self._save_locked()
            return len(entry["users"])

    def campaign_users(self, digest: str) -> int:
        with self._lock:
            entry = (self._data.get("campaigns") or {}).get(digest) or {}
            if self.clock() - float(entry.get("last_at") or 0) > 86400:
                return 0
            return len(entry.get("users") or [])

    # ---------- decision ----------

    def _first_contact_hold(self, user_id: int) -> bool:
        """True while a new stranger's first message(s) await owner review.

        Exempt: trusted users, grandfathered pre-guard contacts, and
        anyone already forwarded to the owner before this layer existed
        (clean_count > 0) — old contacts are never suddenly quarantined.
        A verified stranger who has never reached the owner is held even
        if they verified before the feature shipped. While a first-contact
        item is pending, later messages are held too, so a bait-then-pitch
        sequence cannot slip the pitch through; owner dismiss resolves the
        item and normal probation resumes.
        """
        if not settings.ENABLE_FIRST_CONTACT_QUARANTINE:
            return False
        if settings.FIRST_CONTACT_QUARANTINE_MESSAGES <= 0:
            return False
        # Intent verification replaces the wait for genuine strangers:
        # while an intent sentence is still owed the handler prompts for
        # it instead of holding; once intent passes there is no hold.
        # Failed/exhausted intent falls back to this quarantine hold.
        if self.needs_intent(user_id):
            return False
        exhausted = self.intent_exhausted(user_id)
        with self._lock:
            record = self._data["users"].get(str(user_id)) or {}
            if record.get("trusted") or record.get("grandfathered"):
                return False
            if record.get("intent_verified"):
                return False
            if int(record.get("clean_count") or 0) > 0:
                return False
            pending_first = any(
                item.get("status") == "pending"
                and item.get("user_id") == user_id
                and str(item.get("reason") or "").startswith(("first_contact", "intent_"))
                for item in self._data["quarantine"]
            )
            if pending_first:
                return True
            if exhausted:
                return True
            return int(record.get("first_contact_quarantined") or 0) < (
                settings.FIRST_CONTACT_QUARANTINE_MESSAGES
            )

    def decide_private(
        self,
        *,
        user_id: int,
        score: int,
        has_link: bool,
        has_media: bool,
        is_forwarded: bool,
        text_length: int,
    ) -> tuple[str, str]:
        """Return (decision, reason): allow | quarantine | drop."""
        if score >= settings.SPAM_DROP_SCORE:
            return "drop", f"spam score {score} >= {settings.SPAM_DROP_SCORE}"
        if score >= settings.SPAM_QUARANTINE_SCORE:
            return "quarantine", f"spam score {score} >= {settings.SPAM_QUARANTINE_SCORE}"
        if self._first_contact_hold(user_id):
            return "quarantine", "first_contact: first message from new stranger held for owner review"
        if settings.STRICT_STRANGER_CONTENT and not self.is_trusted(user_id):
            if has_link:
                return "quarantine", "link from untrusted user"
            if is_forwarded:
                return "quarantine", "forwarded message from untrusted user"
            if has_media and text_length == 0:
                return "quarantine", "media without caption from untrusted user"
            if has_media:
                return "quarantine", "media from untrusted user"
        return "allow", "clean"

    # ---------- quarantine ----------

    def quarantine_add(
        self,
        *,
        user_id: int,
        user_name: str,
        username: str | None,
        chat_id: int,
        message_id: int,
        preview: str,
        score: int,
        signals: list[str],
        reason: str,
        digest: str,
    ) -> dict[str, Any]:
        with self._lock:
            items = self._data["quarantine"]
            for item in items:
                if (
                    item.get("status") == "pending"
                    and item.get("user_id") == user_id
                    and digest
                    and item.get("content_hash") == digest
                ):
                    item["repeat_count"] = int(item.get("repeat_count") or 1) + 1
                    item["updated_at"] = self.clock()
                    self._count_locked("quarantined_duplicates")
                    self._save_locked()
                    return item
            item = {
                "id": f"q{int(self.clock() * 1000)}_{user_id}",
                "user_id": user_id,
                "user_name": user_name,
                "username": username,
                "chat_id": chat_id,
                "message_id": message_id,
                "preview": (preview or "")[:500],
                "score": score,
                "signals": list(signals or []),
                "reason": reason,
                "content_hash": digest,
                "repeat_count": 1,
                "status": "pending",
                "created_at": self.clock(),
                "updated_at": self.clock(),
            }
            items.insert(0, item)
            self._data["quarantine"] = items[: settings.QUARANTINE_MAX_ITEMS]
            self._count_locked("quarantined")
            if str(reason or "").startswith("first_contact"):
                record = self._user_locked(user_id)
                record["first_contact_quarantined"] = (
                    int(record.get("first_contact_quarantined") or 0) + 1
                )
                self._count_locked("first_contact_quarantined")
            self._save_locked()
            log.info(
                "abuse_guard decision=quarantine user_id=%s score=%s signals=%s reason=%s",
                user_id, score, ",".join(signals or []), reason,
            )
            return item

    def quarantine_pending(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._lock:
            return [i for i in self._data["quarantine"] if i.get("status") == "pending"][:limit]

    def quarantine_get(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            for item in self._data["quarantine"]:
                if item.get("id") == item_id:
                    return dict(item)
            return None

    def quarantine_resolve(self, item_id: str, status: str) -> dict[str, Any] | None:
        with self._lock:
            for item in self._data["quarantine"]:
                if item.get("id") == item_id and item.get("status") == "pending":
                    item["status"] = status
                    item["updated_at"] = self.clock()
                    self._count_locked(f"quarantine_{status}")
                    self._save_locked()
                    return dict(item)
            return None

    def digest_due(self) -> bool:
        if settings.SPAM_ALERT_MODE != "digest":
            return False
        with self._lock:
            pending = sum(1 for i in self._data["quarantine"] if i.get("status") == "pending")
            if pending == 0:
                return False
            last = float(self._data.get("last_digest_at") or 0)
            elapsed = self.clock() - last
            if elapsed >= settings.QUARANTINE_DIGEST_INTERVAL_HOURS * 3600:
                return True
            # Threshold digests at most hourly, so a full quarantine
            # cannot turn back into one alert per message.
            return pending >= settings.QUARANTINE_DIGEST_MIN_ITEMS and elapsed >= 3600

    def mark_digest_sent(self) -> None:
        with self._lock:
            self._data["last_digest_at"] = self.clock()
            self._count_locked("digests_sent")
            self._save_locked()

    def count(self, key: str, amount: int = 1) -> None:
        with self._lock:
            self._count_locked(key, amount)
            self._save_locked()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            users = self._data["users"]
            return {
                "counters": dict(self._data["counters"]),
                "known_users": len(users),
                "verified_users": sum(1 for u in users.values() if u.get("verified")),
                "trusted_users": sum(1 for u in users.values() if u.get("trusted")),
                "intent_verified_users": sum(
                    1 for u in users.values() if u.get("intent_verified")
                ),
                "quarantine_pending": sum(
                    1 for i in self._data["quarantine"] if i.get("status") == "pending"
                ),
            }


abuse_guard = AbuseGuard()
