from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from company_assistant.auth import AuthorizedActor, can_delete_link
from company_assistant.config import Settings
from company_assistant.db import Database
from company_assistant.models import Link, PendingAction
from company_assistant.repositories.links import LinkRepository
from company_assistant.services.tasks import (
    CONFIRMATION_TTL_SECONDS,
    AuthorizationError,
    NotFoundError,
    ValidationError,
)
from company_assistant.time_utils import Clock, to_epoch, utc_now

MAX_URL_LEN = 2048
MAX_LINK_TITLE_LEN = 200

_URL_CANDIDATE_RE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://\S+|www\.\S+)", re.IGNORECASE)
_DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class LinkError(ValidationError):
    """Raised when a URL or link command input is invalid."""


@dataclass(frozen=True, slots=True)
class LinkPageResult:
    items: list[Link]
    total: int
    page: int
    total_pages: int
    start_number: int = 1


def _is_valid_hostname(host: str) -> bool:
    if not host or len(host) > 253 or any(ch.isspace() for ch in host):
        return False
    # Accept valid IPv4/IPv6 literals or dotted DNS hostnames.
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass

    stripped = host.rstrip(".")
    if "." not in stripped:
        return False
    labels = stripped.split(".")
    return all(_DOMAIN_LABEL_RE.match(label) for label in labels)


def validate_and_normalize_url(raw_url: str) -> tuple[str, str, str]:
    """Validate an HTTP(S) URL without fetching it.

    Returns (original_trimmed_url, duplicate_url_key, hostname).
    Preserves path, query parameters, and signed tokens verbatim.
    """
    url = raw_url.strip().rstrip(".,;)>]}")
    if not url:
        raise LinkError("URL cannot be empty.")
    if len(url) > MAX_URL_LEN:
        raise LinkError(f"URL is too long ({len(url)} characters; maximum is {MAX_URL_LEN}).")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in url):
        raise LinkError("URL contains whitespace or unsafe control characters.")

    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise LinkError("Only http:// and https:// URLs are allowed.")

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise LinkError("URLs containing embedded usernames or passwords are not allowed.")

    try:
        port = parsed.port
    except ValueError as exc:
        raise LinkError("URL contains an invalid port number.") from exc

    host = parsed.hostname
    if not host or not _is_valid_hostname(host):
        raise LinkError("URL must have a valid public hostname (e.g. https://example.com).")

    host_norm = host.lower()
    netloc_norm = f"[{host_norm}]" if ":" in host_norm else host_norm
    if port is not None:
        netloc_norm = f"{netloc_norm}:{port}"

    # Preserve path, query, and fragment verbatim so signed/case-sensitive URLs never break.
    url_key = f"{scheme}://{netloc_norm}{parsed.path}"
    if parsed.query:
        url_key += f"?{parsed.query}"
    if parsed.fragment:
        url_key += f"#{parsed.fragment}"
    return url, url_key, host_norm


def extract_urls_from_text(text: str, extra_entity_urls: list[str] | None = None) -> list[str]:
    """Collect candidate URLs from text and optional Telegram entity URLs, deduplicated in order."""
    found: list[str] = []
    seen: set[str] = set()

    for candidate in extra_entity_urls or []:
        c = candidate.strip()
        if c and c not in seen:
            seen.add(c)
            found.append(c)

    for match in _URL_CANDIDATE_RE.finditer(text or ""):
        c = match.group(0).strip().rstrip(".,;)>]}")
        if c and c not in seen:
            seen.add(c)
            found.append(c)
    return found


def parse_direct_link_args(
    args_text: str,
    entity_urls: list[str] | None = None,
) -> tuple[str, str]:
    """Parse `/link [title] <url>` enforcing the single-URL rule.

    Returns (title, raw_url). If title is omitted, returns ("", raw_url) so caller defaults to hostname.
    """
    text = args_text.strip()
    if not text:
        raise LinkError(
            "Missing URL. Usage: /link Project Docs https://example.com (or reply to a message containing a URL)."
        )

    matches = list(_URL_CANDIDATE_RE.finditer(text))
    # Also consider Telegram text_link entities if the command itself had one.
    if not matches and entity_urls:
        if len(entity_urls) > 1:
            raise LinkError("Found multiple URLs. Save one URL per /link command.")
        return text, entity_urls[0]

    if not matches:
        raise LinkError(
            "No valid http:// or https:// URL found. Usage: /link Grabbit website https://example.com"
        )
    if len(matches) > 1:
        raise LinkError("Found multiple URLs in one command. Please save one URL at a time.")

    m = matches[0]
    raw_url = m.group(0)
    before = text[: m.start()].strip()
    after = text[m.end() :].strip()
    title = f"{before} {after}".strip() if (before and after) else (before or after)
    return title, raw_url


class LinkService:
    def __init__(
        self,
        db: Database,
        links: LinkRepository,
        settings: Settings,
        *,
        clock: Clock = utc_now,
    ) -> None:
        self._db = db
        self._links = links
        self._settings = settings
        self._clock = clock

    def _now_ts(self) -> int:
        return to_epoch(self._clock())

    async def save_link(
        self,
        actor: AuthorizedActor,
        *,
        title: str,
        raw_url: str,
        source_message_id: int | None = None,
        operation_key: str | None = None,
    ) -> tuple[Link, bool]:
        url, url_key, hostname = validate_and_normalize_url(raw_url)
        clean_title = " ".join(title.strip().split()) or hostname
        if len(clean_title) > MAX_LINK_TITLE_LEN:
            raise LinkError(
                f"Link title is too long ({len(clean_title)} characters; maximum is {MAX_LINK_TITLE_LEN})."
            )
        return await self._links.create_or_get_active(
            chat_id=actor.chat_id,
            title=clean_title,
            url=url,
            url_key=url_key,
            created_by=actor.user_id,
            now_ts=self._now_ts(),
            source_message_id=source_message_id,
            operation_key=operation_key,
        )

    async def list_links(
        self,
        chat_id: int,
        *,
        page: int = 1,
        all_items: bool = False,
    ) -> LinkPageResult:
        if all_items:
            # ponytail: single-message /links caps query at 500 rows (Telegram's ~4KB text limit truncates earlier).
            items, total = await self._links.list_links(chat_id, limit=500, offset=0)
            return LinkPageResult(
                items=items,
                total=total,
                page=1,
                total_pages=1,
                start_number=1,
            )
        if page < 1:
            raise ValidationError("Page number must be a positive integer (1 or greater).")
        page_size = self._settings.page_size
        offset = (page - 1) * page_size
        items, total = await self._links.list_links(chat_id, limit=page_size, offset=offset)
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages and total > 0:
            page = total_pages
            offset = (page - 1) * page_size
            items, total = await self._links.list_links(chat_id, limit=page_size, offset=offset)
        return LinkPageResult(
            items=items,
            total=total,
            page=page,
            total_pages=total_pages,
            start_number=offset + 1,
        )

    async def get_link_position(self, chat_id: int, link_id: int) -> int | None:
        return await self._links.get_active_position(chat_id, link_id)

    async def remove_link_by_number(self, actor: AuthorizedActor, number: int) -> tuple[Link, int]:
        """Soft-delete the Nth active link (1-based) so remaining links shift up automatically.

        Returns (removed_link, remaining_active_count).
        """
        if number < 1:
            raise ValidationError("Link number must be 1 or greater.")
        link = await self._links.get_by_position(actor.chat_id, number)
        if link is None:
            total = await self._links.count_active(actor.chat_id)
            if total == 0:
                raise NotFoundError("There are no saved links to remove.")
            raise NotFoundError(
                f"Link #{number} does not exist. There are currently {total} saved link"
                f"{'s' if total != 1 else ''} (use 1–{total})."
            )
        if not can_delete_link(actor.user_id, link, self._settings):
            raise AuthorizationError(
                f"Only the creator of link #{number} or a configured admin can remove it."
            )
        deleted = await self._links.soft_delete_link(
            chat_id=actor.chat_id,
            link_id=link.id,
            actor_user_id=actor.user_id,
            now_ts=self._now_ts(),
        )
        if not deleted:
            raise NotFoundError(f"Link #{number} was already removed.")
        remaining = await self._links.count_active(actor.chat_id)
        return link, remaining

    async def request_delete(
        self, actor: AuthorizedActor, link_id: int
    ) -> tuple[Link, PendingAction]:
        link = await self._links.get_link(actor.chat_id, link_id)
        if link is None:
            raise NotFoundError(f"Link #{link_id} was not found.")
        if not can_delete_link(actor.user_id, link, self._settings):
            raise AuthorizationError(
                f"Only the creator of Link #{link_id} or an admin can delete it."
            )
        pending = await self._db.create_pending_action(
            chat_id=actor.chat_id,
            actor_user_id=actor.user_id,
            action_type="delete_link",
            target_id=link_id,
            payload=None,
            now_ts=self._now_ts(),
            ttl_seconds=CONFIRMATION_TTL_SECONDS,
        )
        return link, pending

    async def confirm_delete(self, actor: AuthorizedActor, token: str) -> int:
        now_ts = self._now_ts()
        pending = await self._db.get_pending_action(token, chat_id=actor.chat_id)
        if pending is None or pending.action_type != "delete_link" or pending.target_id is None:
            raise NotFoundError("This confirmation request is invalid or no longer exists.")
        if pending.actor_user_id != actor.user_id:
            raise AuthorizationError("Only the user who requested this deletion can confirm it.")
        if pending.consumed_at_utc is not None:
            raise ValidationError("This confirmation has already been used.")
        if pending.expires_at_utc <= now_ts:
            raise ValidationError(
                "This confirmation has expired. Run /unlink again if still needed."
            )

        link_id = pending.target_id
        link = await self._links.get_link(actor.chat_id, link_id)
        if link is None:
            raise NotFoundError(f"Link #{link_id} was already deleted.")
        if not can_delete_link(actor.user_id, link, self._settings):
            raise AuthorizationError(f"You are no longer authorized to delete Link #{link_id}.")

        deleted = await self._links.soft_delete_link(
            chat_id=actor.chat_id,
            link_id=link_id,
            actor_user_id=actor.user_id,
            now_ts=now_ts,
            confirmation_token=token,
        )
        if not deleted:
            raise ValidationError("This confirmation expired or was already processed.")
        return link_id
