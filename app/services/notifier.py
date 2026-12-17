"""Formatted Slack Block Kit and Telegram Bot webhook notification dispatcher + local simulator."""

import html
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import NotificationDeliveryError
from app.core.retry import RetryPolicy, execute_with_retry
from app.models.db_models import AutomationEvent, NotificationLog
from app.schemas.schemas import ExtractedData

logger = logging.getLogger(__name__)


class NotificationService:
    """Dispatches enterprise alerts to Slack and Telegram with retry and local simulation mode."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def mode(self) -> str:
        has_slack = bool(self._settings.slack_webhook_url.strip())
        has_telegram = bool(
            self._settings.telegram_bot_token.strip() and self._settings.telegram_chat_id.strip()
        )
        if has_slack and has_telegram:
            return "live"
        if has_slack or has_telegram:
            return "hybrid"
        return "simulator"

    async def notify_processed_event(
        self,
        db: Session,
        event: AutomationEvent,
        extracted: ExtractedData,
    ) -> list[NotificationLog]:
        """Send formatted Slack and Telegram notifications for a successfully processed event."""
        slack_payload = self.build_slack_payload(event, extracted)
        telegram_payload = self.build_telegram_payload(event, extracted)

        logs: list[NotificationLog] = []
        logs.append(await self._dispatch_slack(db, event.id, slack_payload))
        logs.append(await self._dispatch_telegram(db, event.id, telegram_payload))
        return logs

    async def notify_dlq_alert(
        self,
        db: Session,
        event: AutomationEvent,
        *,
        dlq_id: str,
        error_message: str,
    ) -> list[NotificationLog]:
        """Send high-priority operations alert when an event is quarantined in the Dead-Letter Queue."""
        slack_payload = {
            "text": f"[DLQ ALERT] Event {event.id} failed and was quarantined",
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": "DEAD-LETTER QUEUE ALERT — Processing Failed",
                        "emoji": True,
                    },
                },
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": f"*Event ID:*\n`{event.id}`"},
                        {"type": "mrkdwn", "text": f"*DLQ Record:*\n`{dlq_id}`"},
                        {"type": "mrkdwn", "text": f"*Source:*\n{event.source}"},
                        {"type": "mrkdwn", "text": f"*Retries Exhausted:*\n{event.retry_count}"},
                    ],
                },
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*Error Details:*\n```{error_message[:600]}```",
                    },
                },
            ],
        }
        telegram_payload = {
            "chat_id": self._settings.telegram_chat_id or "SIMULATED_OPS_CHAT",
            "parse_mode": "HTML",
            "text": (
                f"<b>[DLQ ALERT] AutoFlow AI Event Failed</b>\n"
                f"<b>Event:</b> <code>{html.escape(event.id)}</code>\n"
                f"<b>DLQ ID:</b> <code>{html.escape(dlq_id)}</code>\n"
                f"<b>Source:</b> {html.escape(event.source)}\n"
                f"<b>Retries:</b> {event.retry_count}\n"
                f"<b>Error:</b> <code>{html.escape(error_message[:400])}</code>\n"
                f"Action required: Review in /dashboard DLQ panel."
            ),
        }

        logs: list[NotificationLog] = []
        logs.append(await self._dispatch_slack(db, event.id, slack_payload))
        logs.append(await self._dispatch_telegram(db, event.id, telegram_payload))
        return logs

    def build_slack_payload(
        self, event: AutomationEvent, extracted: ExtractedData
    ) -> dict[str, Any]:
        """Construct a Slack Block Kit message suitable for Incoming Webhooks."""
        urgency_badge = (
            "CRITICAL" if extracted.urgency_score >= 8 else "NORMAL" if extracted.urgency_score >= 5 else "LOW"
        )
        amount_str = (
            f"{extracted.currency} {extracted.budget_or_amount:,.2f}"
            if extracted.budget_or_amount is not None
            else "N/A"
        )
        category_label = extracted.category.value.replace("_", " ").title()
        reply_preview = extracted.drafted_reply[:320] + (
            "..." if len(extracted.drafted_reply) > 320 else ""
        )

        return {
            "text": f"[{urgency_badge}] {category_label} from {extracted.company or extracted.name or 'Unknown'}",
            "blocks": [
                {
                    "type": "header",
                    "text": {
                        "type": "plain_text",
                        "text": f"AutoFlow AI | {category_label} ({urgency_badge} — {extracted.urgency_score}/10)",
                        "emoji": True,
                    },
                },
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": f"*Contact:*\n{extracted.name or 'N/A'}"},
                        {"type": "mrkdwn", "text": f"*Company:*\n{extracted.company or 'N/A'}"},
                        {"type": "mrkdwn", "text": f"*Email:*\n{extracted.email or 'N/A'}"},
                        {"type": "mrkdwn", "text": f"*Amount / Budget:*\n{amount_str}"},
                        {"type": "mrkdwn", "text": f"*Invoice #:*\n{extracted.invoice_number or 'N/A'}"},
                        {"type": "mrkdwn", "text": f"*Due Date:*\n{extracted.due_date or 'N/A'}"},
                    ],
                },
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*Executive Summary:*\n{extracted.summary}"},
                },
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"*Drafted Reply Preview:*\n>{reply_preview}"},
                },
                {
                    "type": "context",
                    "elements": [
                        {
                            "type": "mrkdwn",
                            "text": (
                                f"Event `{event.id}` | Source: `{event.source}` | "
                                f"Provider: `{event.ai_provider}` | Confidence: `{int(extracted.confidence * 100)}%`"
                            ),
                        }
                    ],
                },
            ],
        }

    def build_telegram_payload(
        self, event: AutomationEvent, extracted: ExtractedData
    ) -> dict[str, Any]:
        """Construct a Telegram Bot API `sendMessage` HTML payload."""
        amount_str = (
            f"{extracted.currency} {extracted.budget_or_amount:,.2f}"
            if extracted.budget_or_amount is not None
            else "N/A"
        )
        category_label = extracted.category.value.replace("_", " ").title()
        actions_text = "\n".join(f"• {html.escape(item)}" for item in extracted.action_items[:3])

        message = (
            f"<b>AutoFlow AI — {html.escape(category_label)}</b>\n"
            f"<b>Urgency:</b> {extracted.urgency_score}/10 | <b>Confidence:</b> {int(extracted.confidence * 100)}%\n"
            f"<b>Contact:</b> {html.escape(extracted.name or 'N/A')} ({html.escape(extracted.company or 'N/A')})\n"
            f"<b>Email:</b> {html.escape(extracted.email or 'N/A')}\n"
            f"<b>Amount:</b> {html.escape(amount_str)}"
            + (
                f" | <b>Invoice:</b> <code>{html.escape(extracted.invoice_number)}</code>"
                if extracted.invoice_number
                else ""
            )
            + (f" | <b>Due:</b> {html.escape(extracted.due_date)}" if extracted.due_date else "")
            + f"\n\n<b>Summary:</b> {html.escape(extracted.summary)}"
            + (f"\n\n<b>Next Steps:</b>\n{actions_text}" if actions_text else "")
            + f"\n\n<i>Event ID: {html.escape(event.id)}</i>"
        )
        return {
            "chat_id": self._settings.telegram_chat_id or "SIMULATED_OPS_CHAT",
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "text": message,
        }

    async def _dispatch_slack(
        self, db: Session, event_id: str, payload: dict[str, Any]
    ) -> NotificationLog:
        webhook_url = self._settings.slack_webhook_url.strip()
        if not webhook_url:
            return self._record_simulated(db, event_id, "slack", payload)
        return await self._post_webhook(db, event_id, "slack", webhook_url, payload)

    async def _dispatch_telegram(
        self, db: Session, event_id: str, payload: dict[str, Any]
    ) -> NotificationLog:
        token = self._settings.telegram_bot_token.strip()
        chat_id = self._settings.telegram_chat_id.strip()
        if not token or not chat_id:
            return self._record_simulated(db, event_id, "telegram", payload)
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        return await self._post_webhook(db, event_id, "telegram", url, payload)

    async def _post_webhook(
        self,
        db: Session,
        event_id: str,
        channel: str,
        url: str,
        payload: dict[str, Any],
    ) -> NotificationLog:
        policy = RetryPolicy(
            max_attempts=self._settings.retry_max_attempts,
            base_delay_seconds=self._settings.retry_base_delay_seconds,
            max_delay_seconds=self._settings.retry_max_delay_seconds,
            backoff_factor=self._settings.retry_backoff_factor,
        )

        async def _send() -> int:
            try:
                async with httpx.AsyncClient(
                    timeout=self._settings.notification_timeout_seconds
                ) as client:
                    resp = await client.post(url, json=payload)
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                raise NotificationDeliveryError(f"{channel} network error: {exc}") from exc

            if resp.status_code >= 500 or resp.status_code == 429:
                raise NotificationDeliveryError(
                    f"{channel} returned retryable HTTP {resp.status_code}"
                )
            if resp.status_code >= 400:
                raise ValueError(
                    f"{channel} rejected payload with HTTP {resp.status_code}: {resp.text[:200]}"
                )
            return resp.status_code

        try:
            status_code, _ = await execute_with_retry(
                _send,
                policy=policy,
                retryable_exceptions=(NotificationDeliveryError,),
                operation_name=f"{channel}_notification",
            )
            log_row = NotificationLog(
                event_id=event_id,
                channel=channel,
                status="SENT",
                payload=payload,
                response_code=status_code,
            )
        except Exception as exc:
            logger.error("Failed to deliver %s notification for event %s: %s", channel, event_id, exc)
            log_row = NotificationLog(
                event_id=event_id,
                channel=channel,
                status="FAILED",
                payload=payload,
                error_message=str(exc),
            )

        db.add(log_row)
        db.flush()
        return log_row

    def _record_simulated(
        self, db: Session, event_id: str, channel: str, payload: dict[str, Any]
    ) -> NotificationLog:
        log_row = NotificationLog(
            event_id=event_id,
            channel=channel,
            status="SIMULATED",
            payload=payload,
            response_code=200,
        )
        db.add(log_row)
        db.flush()

        self._mirror_simulated_to_file(
            {
                "notification_id": log_row.id,
                "event_id": event_id,
                "channel": channel,
                "status": "SIMULATED",
                "payload": payload,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        logger.info(
            "Simulated %s notification dispatched for event %s",
            channel,
            event_id,
            extra={"event_id": event_id, "channel": channel},
        )
        return log_row

    def _mirror_simulated_to_file(self, entry: dict[str, Any]) -> None:
        path: Path = self._settings.simulated_notifications_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, default=str) + "\n")
        except OSError as exc:
            logger.warning("Failed to write simulated webhook log to %s: %s", path, exc)
