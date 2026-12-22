"""Short-lived Portal OTP assistance and the patient-only view of its address."""

import asyncio
import re
from contextlib import asynccontextmanager
from enum import IntEnum
from hashlib import sha256
from uuid import UUID, uuid4

from secretaria.config import get_settings
from secretaria.core import crypto
from secretaria.core.logging import get_logger

logger = get_logger(__name__)

# A short lease renewed while the turn runs: a worker killed mid-turn frees the conversation
# within a minute, well inside the retries of the jobs waiting for it. The token prevents a
# cancelled or delayed job from renewing or unlocking a successor's lease.
_TURN_LOCK_SECONDS = 60
_TURN_RENEW_SECONDS = 20
_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
_UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# A single transition owns the count and the decision to send. In particular,
# resend number three after the help enters silence BEFORE calling the mailer.
_TRANSITION = """
if redis.call('EXISTS', KEYS[2]) == 1 then
    return 3
end
local mode = ARGV[1]
local warned = redis.call('HEXISTS', KEYS[1], 'warned') == 1
if warned and mode ~= 'failure' then
    local resends = redis.call('HINCRBY', KEYS[1], 'resends', 1)
    if resends >= tonumber(ARGV[4]) then
        local level = math.min(3, tonumber(redis.call('GET', KEYS[3]) or '0') + 1)
        local duration = tonumber(ARGV[5 + level])
        redis.call('SET', KEYS[2], '1', 'EX', duration)
        redis.call('SET', KEYS[3], level, 'EX', math.max(duration + 1, tonumber(ARGV[5])))
        redis.call('DEL', KEYS[1])
        return 3
    end
elseif not warned then
    local failures = redis.call('HINCRBY', KEYS[1], 'failures', 1)
    if mode == 'help' or failures >= tonumber(ARGV[3]) then
        redis.call('HSET', KEYS[1], 'warned', '1')
        redis.call('EXPIRE', KEYS[1], ARGV[2])
        return 2
    end
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
if mode == 'help' then
    return 2
end
if warned and mode == 'resend' then
    return 4
end
return 1
"""


class OtpAction(IntEnum):
    ALLOW = 1
    SHOW_HELP = 2
    PAUSED = 3
    RESEND_AFTER_HELP = 4


# The Portal can capture local parts with trailing asterisks, including in
# older history. Preserve sentence punctuation and mentions without a domain.
_PORTAL_ADDRESS = re.compile(
    r"""(?<![^\s@<>()\[\],;:"])[^\s@<>()\[\],;:"]+@"""
    r"""[^\s@.<>()\[\],;:!?"']+(?:\.[^\s@.<>()\[\],;:!?"']+)+"""
)
HELP_ADDRESS_MARKER = "[e-mail oculto]"


def scrub_address_text(value: str | None) -> str | None:
    """Hide a Portal address without dropping the rest of the message."""
    if value is None or "@" not in value:
        return value
    return _PORTAL_ADDRESS.sub(HELP_ADDRESS_MARKER, value)


def seal_queue_text(value: str | None) -> str | None:
    """ARQ records job arguments in Redis and may write them to logs."""
    return crypto.encrypt(value) if value is not None and "@" in value else None


def open_queue_text(envelope: str) -> str:
    return crypto.decrypt(envelope)


HELP_PREFIX = "📧 Confirme que seu e-mail é esse "
HELP_AFTER_ADDRESS = " e cheque o spam."


def help_body(inbox: str, *, sent: bool) -> str:
    delivery = " Mandamos o código mais uma vez." if sent else ""
    return (
        f"{HELP_PREFIX}{inbox}{HELP_AFTER_ADDRESS}{delivery}\n\nSe recebeu, é só digitar o código."
    )


def show_help_address(masked_text: str, address: str) -> str:
    """Expand only the address position of a known help template."""
    if not masked_text.startswith(HELP_PREFIX):
        return masked_text
    _, separator, rest = masked_text.partition(HELP_AFTER_ADDRESS)
    return f"{HELP_PREFIX}{address}{separator}{rest}" if separator else masked_text


class OtpConversation:
    """One visit in one clinic. All persisted fields have a Redis expiry."""

    def __init__(self, redis, tenant_id: UUID, external_id: str) -> None:
        self._redis = redis
        # Older internal callers can use a non-UUID handle. Hash it so no
        # caller-provided text can ever enter a Redis key.
        handle = sha256(external_id.encode()).hexdigest()
        self._prefix = f"portal_otp:{{{tenant_id}:{handle}}}"
        self._state_key = f"{self._prefix}:state"
        self.pause_key = f"{self._prefix}:paused"
        self._recurrence_key = f"{self._prefix}:recurrence"
        self._email_key = f"{self._prefix}:email"

    async def is_paused(self) -> bool:
        return self._redis is not None and bool(await self._redis.exists(self.pause_key))

    @asynccontextmanager
    async def turn_lock(self):
        if self._redis is None:  # direct calls in tests, outside the ARQ worker
            yield True
            return
        key = f"{self._prefix}:turn"
        token = uuid4().hex
        acquired = await self._redis.set(key, token, ex=_TURN_LOCK_SECONDS, nx=True)
        renewal = asyncio.create_task(self._renew_turn(key, token)) if acquired else None
        try:
            yield bool(acquired)
        finally:
            if renewal is not None:
                renewal.cancel()
                try:
                    await self._redis.eval(_UNLOCK, 1, key, token)
                except Exception as exc:
                    logger.warning("portal_otp_unlock_failed", error_type=type(exc).__name__)

    async def _renew_turn(self, key: str, token: str) -> None:
        while True:
            await asyncio.sleep(_TURN_RENEW_SECONDS)
            try:
                if not await self._redis.eval(_RENEW, 1, key, token, _TURN_LOCK_SECONDS):
                    return
            except Exception as exc:
                logger.warning("portal_otp_renew_failed", error_type=type(exc).__name__)

    async def _transition(self, mode: str) -> OtpAction:
        if self._redis is None:
            return OtpAction.SHOW_HELP if mode == "help" else OtpAction.ALLOW
        settings = get_settings()
        result = await self._redis.eval(
            _TRANSITION,
            3,
            self._state_key,
            self.pause_key,
            self._recurrence_key,
            mode,
            settings.PORTAL_OTP_STATE_TTL_SECONDS,
            settings.PORTAL_OTP_FAILURES_BEFORE_HELP,
            settings.PORTAL_OTP_RESENDS_AFTER_HELP,
            settings.PORTAL_OTP_RECURRENCE_TTL_SECONDS,
            *settings.PORTAL_OTP_PAUSE_SECONDS,
        )
        return OtpAction(result)

    async def record_failure(self) -> OtpAction:
        return await self._transition("failure")

    async def before_resend(self, *, help_requested: bool) -> OtpAction:
        return await self._transition("help" if help_requested else "resend")

    async def clear_verified(self) -> None:
        if self._redis is not None:
            try:
                await self._redis.delete(
                    self._state_key, self.pause_key, self._recurrence_key, self._email_key
                )
            except Exception as exc:
                # Successful verification is already authoritative. Don't stop the
                # booking or promotion if Redis becomes unavailable right after it.
                logger.warning("portal_otp_reset_failed", error_type=type(exc).__name__)

    async def forget_email(self) -> None:
        if self._redis is not None:
            try:
                await self._redis.delete(self._email_key)
            except Exception as exc:
                logger.warning("portal_otp_email_forget_failed", error_type=type(exc).__name__)

    async def remember_email(self, address: str) -> None:
        await self._store_secret(self._email_key, address)

    async def read_email(self) -> str | None:
        return await self._read_secret(self._email_key)

    async def remember_card(self, message_id: UUID, address: str) -> None:
        await self._store_secret(f"{self._prefix}:card:{message_id}", address)

    async def read_card(self, message_id: UUID) -> str | None:
        return await self._read_secret(f"{self._prefix}:card:{message_id}")

    async def _store_secret(self, key: str, address: str) -> None:
        if self._redis is not None:
            try:
                await self._redis.set(
                    key, crypto.encrypt(address), ex=get_settings().PORTAL_OTP_EMAIL_TTL_SECONDS
                )
            except Exception as exc:
                logger.warning("portal_otp_secret_store_failed", error_type=type(exc).__name__)

    async def _read_secret(self, key: str) -> str | None:
        if self._redis is not None:
            try:
                token = await self._redis.get(key)
                if token is not None:
                    ciphertext = token.decode("ascii") if isinstance(token, bytes) else token
                    return crypto.decrypt(ciphertext)
            except Exception as exc:
                logger.warning("portal_otp_secret_read_failed", error_type=type(exc).__name__)
        return None
