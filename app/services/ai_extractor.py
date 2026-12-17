"""Multi-provider AI Extraction & Classification Engine (OpenAI, Anthropic Claude, and Smart Mock)."""

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    BadRequestError,
    RateLimitError,
)

from app.core.config import Settings
from app.core.exceptions import PermanentProcessingError, TransientExternalError
from app.models.db_models import EventCategory
from app.schemas.schemas import ExtractedData

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are AutoFlow AI, an enterprise business operations extraction and triage engine.
Analyze the incoming business message, CRM lead payload, support ticket, or invoice document and return a strictly structured JSON object.

Classification Taxonomy:
- SALES_LEAD: Prospective customer inquiry, RFP, project request, pricing/demo inquiry, or partnership opportunity.
- INVOICE_PROCESSING: Vendor invoice, billing statement, payment request, receipt, or accounts payable document.
- SUPPORT_TICKET: Bug report, outage alert, integration error, account issue, or technical support request.
- GENERAL_INQUIRY: Any general administrative or informational inquiry that does not fit the categories above.

Urgency Scoring Rubric (1-10):
- 9-10: Production outage, overdue/final-notice invoice, immediate SLA breach, or enterprise lead requesting urgent response today.
- 7-8: High-value sales lead ($15k+), invoice due within 7 days, or blocking customer issue.
- 4-6: Standard business lead, routine Net-30 invoice, or normal support question.
- 1-3: Low-priority informational inquiry or newsletter/non-urgent request.

Drafted Reply Guidelines:
- Write a concise, executive-ready, personalized reply directly addressing the sender by name (when available) and referencing specific extracted details (company, invoice number/amount/due date, or project goal).
- Never invent facts, invoice numbers, or monetary amounts not present in the source text.
- Use ISO format (YYYY-MM-DD) for due_date whenever a specific calendar date is present.
"""


@dataclass(frozen=True)
class AIExtractionResult:
    """Output envelope pairing validated structured extraction with provider metadata."""

    data: ExtractedData
    provider: str
    model: str


class AIExtractionService:
    """Facade selecting OpenAI, Anthropic Claude, or intelligent deterministic Mock mode."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._mock = HeuristicMockExtractor()

    @property
    def active_provider(self) -> str:
        return self._settings.resolved_ai_provider

    async def extract(
        self,
        text: str,
        *,
        source: str = "api",
        filename: str | None = None,
        metadata: dict[str, Any] | None = None,
        simulate_failure: bool = False,
        simulate_transient_failures: int = 0,
        attempt_tracker: dict[str, int] | None = None,
    ) -> AIExtractionResult:
        """Run structured extraction, classification, and personalized reply generation."""
        # Track invocation count across retry loop for deterministic fault-injection testing
        current_attempt = 1
        if attempt_tracker is not None:
            attempt_tracker["count"] = attempt_tracker.get("count", 0) + 1
            current_attempt = attempt_tracker["count"]

        if simulate_failure or "SIMULATE_AI_FAILURE" in text:
            raise TransientExternalError(
                f"Simulated upstream LLM service outage (HTTP 503) on attempt {current_attempt}."
            )

        if simulate_transient_failures > 0 and current_attempt <= simulate_transient_failures:
            raise TransientExternalError(
                f"Simulated transient LLM rate limit (HTTP 429) on attempt "
                f"{current_attempt}/{simulate_transient_failures}."
            )

        provider = self._settings.resolved_ai_provider
        if provider == "openai":
            return await self._extract_openai(text, source=source, filename=filename)
        if provider == "anthropic":
            return await self._extract_anthropic(text, source=source, filename=filename)

        extracted = self._mock.extract(text, source=source, filename=filename, metadata=metadata)
        return AIExtractionResult(
            data=extracted,
            provider="mock",
            model="autoflow-heuristic-v1",
        )

    async def _extract_openai(
        self,
        text: str,
        *,
        source: str,
        filename: str | None,
    ) -> AIExtractionResult:
        """Call OpenAI Chat Completions with native Pydantic structured outputs."""
        client = AsyncOpenAI(
            api_key=self._settings.openai_api_key,
            timeout=self._settings.ai_timeout_seconds,
            max_retries=0,  # Retries are controlled centrally by AutoFlow's backoff engine
        )
        user_prompt = self._build_user_prompt(text, source=source, filename=filename)

        try:
            completion = await client.beta.chat.completions.parse(
                model=self._settings.openai_model,
                temperature=0.1,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=ExtractedData,
            )
            parsed = completion.choices[0].message.parsed
            if parsed is None:
                raise TransientExternalError("OpenAI returned an empty structured extraction.")
            return AIExtractionResult(
                data=parsed,
                provider="openai",
                model=self._settings.openai_model,
            )
        except (APITimeoutError, RateLimitError, APIConnectionError) as exc:
            raise TransientExternalError(f"OpenAI transient API error: {exc}") from exc
        except APIStatusError as exc:
            if exc.status_code >= 500 or exc.status_code == 429:
                raise TransientExternalError(
                    f"OpenAI upstream HTTP {exc.status_code}: {exc.message}"
                ) from exc
            raise PermanentProcessingError(
                f"OpenAI non-retryable HTTP {exc.status_code}: {exc.message}"
            ) from exc
        except (AuthenticationError, BadRequestError) as exc:
            raise PermanentProcessingError(f"OpenAI request/auth error: {exc}") from exc

    async def _extract_anthropic(
        self,
        text: str,
        *,
        source: str,
        filename: str | None,
    ) -> AIExtractionResult:
        """Call Anthropic Messages API enforcing strict JSON schema via tool_choice."""
        schema = ExtractedData.model_json_schema()
        user_prompt = self._build_user_prompt(text, source=source, filename=filename)
        payload = {
            "model": self._settings.anthropic_model,
            "max_tokens": 1200,
            "temperature": 0.1,
            "system": SYSTEM_PROMPT,
            "tools": [
                {
                    "name": "record_extraction",
                    "description": "Submit the structured business extraction, classification, and drafted reply.",
                    "input_schema": schema,
                }
            ],
            "tool_choice": {"type": "tool", "name": "record_extraction"},
            "messages": [{"role": "user", "content": user_prompt}],
        }
        headers = {
            "x-api-key": self._settings.anthropic_api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=self._settings.ai_timeout_seconds) as client:
                response = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers=headers,
                    json=payload,
                )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise TransientExternalError(f"Anthropic network/timeout error: {exc}") from exc

        if response.status_code in (429, 500, 502, 503, 504, 529):
            raise TransientExternalError(
                f"Anthropic transient HTTP {response.status_code}: {response.text[:300]}"
            )
        if response.status_code >= 400:
            raise PermanentProcessingError(
                f"Anthropic permanent HTTP {response.status_code}: {response.text[:300]}"
            )

        body = response.json()
        for block in body.get("content", []):
            if block.get("type") == "tool_use" and block.get("name") == "record_extraction":
                extracted = ExtractedData.model_validate(block["input"])
                return AIExtractionResult(
                    data=extracted,
                    provider="anthropic",
                    model=self._settings.anthropic_model,
                )

        raise TransientExternalError("Anthropic response did not contain structured tool_use output.")

    @staticmethod
    def _build_user_prompt(text: str, *, source: str, filename: str | None) -> str:
        header = f"Source Channel: {source}"
        if filename:
            header += f"\nUploaded Filename: {filename}"
        return f"{header}\n\n--- INCOMING CONTENT ---\n{text[:16000]}"


class HeuristicMockExtractor:
    """Deterministic NLP/regex fallback engine enabling full local execution without API keys."""

    _EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
    _INVOICE_NO_RE = re.compile(
        r"(?:invoice\s*(?:number|no\.?|#|id)\s*[:#-]?\s*|ref(?:erence)?\s*[:#]\s*)"
        r"([A-Z]{1,6}[-/]?\d{2,6}(?:[-/]\d{1,6})?|\d{4,10})",
        re.IGNORECASE,
    )
    _INV_PREFIX_RE = re.compile(r"\b(INV[-_/]\d{4}[-_/]?\d{2,6}|INV-\d{3,8})\b", re.IGNORECASE)

    _TOTAL_AMOUNT_RE = re.compile(
        r"(?:total\s+due|amount\s+due|grand\s+total|balance\s+due|invoice\s+total|total\s+amount|"
        r"estimated\s+budget|budget|project\s+budget|total)\s*[:\-]?\s*"
        r"(?:(USD|EUR|GBP|CAD|AUD)\s*)?([$€£])?\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(k|K)?",
        re.IGNORECASE,
    )
    _ANY_AMOUNT_RE = re.compile(
        r"(?:(USD|EUR|GBP|CAD|AUD)\s*([$€£])?|([$€£]))\s*"
        r"(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(k|K)?",
    )

    _DATE_CONTEXT_RE = re.compile(
        r"(?:due\s+date|payment\s+due|due\s+by|deadline|target\s+launch|pay\s+by)\s*[:\-]?\s*([^\n\r;]+)",
        re.IGNORECASE,
    )
    _ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
    _WRITTEN_DATE_RE = re.compile(
        r"\b((?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
        r"Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
        r"\s+\d{1,2},?\s+\d{4})\b",
        re.IGNORECASE,
    )
    _US_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{4})\b")
    _NET_DAYS_RE = re.compile(r"\bNet\s+(\d{1,3})\b", re.IGNORECASE)

    _CURRENCY_SYMBOL_MAP = {"$": "USD", "€": "EUR", "£": "GBP"}

    def extract(
        self,
        text: str,
        *,
        source: str = "api",
        filename: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ExtractedData:
        metadata = metadata or {}
        lower = text.lower()

        email = self._extract_email(text, metadata)
        name = self._extract_name(text, metadata, email)
        company = self._extract_company(text, metadata, email)
        invoice_number = self._extract_invoice_number(text)
        amount, currency = self._extract_amount_and_currency(text)
        due_date = self._extract_due_date(text)
        category = self._classify(lower, invoice_number=invoice_number, filename=filename, source=source)
        urgency = self._score_urgency(lower, category=category, amount=amount, due_date=due_date)
        summary = self._build_summary(
            category=category,
            name=name,
            company=company,
            invoice_number=invoice_number,
            amount=amount,
            currency=currency,
            due_date=due_date,
            urgency=urgency,
        )
        action_items = self._build_action_items(
            category=category,
            invoice_number=invoice_number,
            amount=amount,
            currency=currency,
            urgency=urgency,
        )
        drafted_reply = self._draft_reply(
            category=category,
            name=name,
            company=company,
            invoice_number=invoice_number,
            amount=amount,
            currency=currency,
            due_date=due_date,
            urgency=urgency,
        )

        # Deterministic confidence reflects how many core structured fields were extracted
        signals_found = sum(
            1 for v in (name, company, email, amount, invoice_number or due_date) if v is not None
        )
        confidence = round(min(0.98, 0.80 + (signals_found * 0.035)), 2)

        return ExtractedData(
            name=name,
            company=company,
            email=email,
            budget_or_amount=amount,
            currency=currency,
            invoice_number=invoice_number,
            due_date=due_date,
            urgency_score=urgency,
            category=category,
            confidence=confidence,
            summary=summary,
            action_items=action_items,
            drafted_reply=drafted_reply,
        )

    def _extract_email(self, text: str, metadata: dict[str, Any]) -> str | None:
        for key in ("sender_email", "email", "contact_email", "from_email"):
            val = metadata.get(key)
            if isinstance(val, str) and "@" in val:
                return val.strip().lower()

        matches = self._EMAIL_RE.findall(text)
        if not matches:
            return None
        # Prefer personal/contact addresses over generic no-reply mailboxes
        for match in matches:
            if not any(prefix in match.lower() for prefix in ("noreply@", "no-reply@", "donotreply@")):
                return match.lower()
        return matches[0].lower()

    def _extract_name(
        self,
        text: str,
        metadata: dict[str, Any],
        email: str | None,
    ) -> str | None:
        for key in ("sender_name", "name", "contact_name", "full_name"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

        patterns = [
            r"(?:From Name|Contact Name|Contact|Attn|Attention|Prepared By|Submitted By)\s*[:\-]\s*([A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+){1,2})",
            r"(?:Best regards|Warm regards|Kind regards|Regards|Sincerely|Thanks|Cheers),?\s*\r?\n\s*([A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+){1,2})",
            r"(?:Hi|Hello),?\s+I['’]m\s+([A-Z][a-zA-Z'-]+(?:\s+[A-Z][a-zA-Z'-]+)?)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                candidate = match.group(1).strip()
                if len(candidate) >= 3 and candidate.lower() not in {"the team", "accounts payable"}:
                    return candidate

        if email:
            local = email.split("@", 1)[0]
            if local.lower() not in {"billing", "accounts", "ap", "support", "info", "sales", "finance", "hello"}:
                parts = [p.capitalize() for p in re.split(r"[._-]+", local) if p.isalpha()]
                if parts:
                    return " ".join(parts[:2])
        return None

    def _extract_company(
        self,
        text: str,
        metadata: dict[str, Any],
        email: str | None,
    ) -> str | None:
        for key in ("company", "organization", "vendor", "account_name"):
            val = metadata.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

        patterns = [
            r"(?:Company|Organization|Vendor|Billed By|Issued By|From Company|Account)\s*[:\-]\s*([^\n\r,;|]{2,80})",
            r"^([A-Z][A-Za-z0-9&\s.-]{2,60}\s(?:Inc\.?|LLC|Ltd\.?|Corp\.?|Corporation|LLP|Technologies|Systems|Solutions|Cloud|Partners|Labs|Group))\b",
            r"\b([A-Z][A-Za-z0-9&]+(?:\s+[A-Z][A-Za-z0-9&]+){0,3}\s(?:Inc\.?|LLC|Ltd\.?|Corp\.?|LLP|Technologies|Systems|Solutions|Group|Partners|Labs))\b",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.MULTILINE)
            if match:
                candidate = match.group(1).strip(" .,-")
                if len(candidate) >= 2:
                    return candidate

        if email and "@" in email:
            domain = email.split("@", 1)[1].split(".")[0]
            if domain.lower() not in {"gmail", "yahoo", "outlook", "hotmail", "icloud", "protonmail"}:
                return domain.replace("-", " ").title()
        return None

    def _extract_invoice_number(self, text: str) -> str | None:
        match = self._INVOICE_NO_RE.search(text)
        if match:
            return match.group(1).strip().upper()
        prefix_match = self._INV_PREFIX_RE.search(text)
        if prefix_match:
            return prefix_match.group(1).strip().upper()
        return None

    def _extract_amount_and_currency(self, text: str) -> tuple[float | None, str]:
        # Priority 1: Explicit labeled totals or budgets (take the last labeled total on invoices)
        labeled_matches = list(self._TOTAL_AMOUNT_RE.finditer(text))
        if labeled_matches:
            match = labeled_matches[-1]
            cur_code, cur_sym, num_str, k_suffix = match.groups()
            return self._parse_money(num_str, k_suffix), self._resolve_currency(cur_code, cur_sym)

        # Priority 2: Any currency-prefixed number; choose the largest value (usually total/budget)
        candidates: list[tuple[float, str]] = []
        for match in self._ANY_AMOUNT_RE.finditer(text):
            cur_code, cur_sym1, cur_sym2, num_str, k_suffix = match.groups()
            amount = self._parse_money(num_str, k_suffix)
            currency = self._resolve_currency(cur_code, cur_sym1 or cur_sym2)
            if amount is not None:
                candidates.append((amount, currency))

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return candidates[0]

        return None, "USD"

    @staticmethod
    def _parse_money(num_str: str, k_suffix: str | None) -> float | None:
        try:
            value = float(num_str.replace(",", ""))
            if k_suffix and k_suffix.lower() == "k":
                value *= 1000.0
            return round(value, 2)
        except ValueError:
            return None

    def _resolve_currency(self, code: str | None, symbol: str | None) -> str:
        if code:
            return code.upper()
        if symbol and symbol in self._CURRENCY_SYMBOL_MAP:
            return self._CURRENCY_SYMBOL_MAP[symbol]
        return "USD"

    def _extract_due_date(self, text: str) -> str | None:
        # First inspect date context snippets (e.g., "Due Date: January 15, 2027")
        context_match = self._DATE_CONTEXT_RE.search(text)
        search_targets = [context_match.group(1)] if context_match else []
        search_targets.append(text)

        for target in search_targets:
            iso = self._ISO_DATE_RE.search(target)
            if iso:
                return iso.group(1)

            written = self._WRITTEN_DATE_RE.search(target)
            if written:
                parsed = self._try_parse_date(written.group(1))
                if parsed:
                    return parsed

            us = self._US_DATE_RE.search(target)
            if us:
                parsed = self._try_parse_date(us.group(1))
                if parsed:
                    return parsed

            net = self._NET_DAYS_RE.search(target)
            if net:
                days = int(net.group(1))
                return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")

        return None

    @staticmethod
    def _try_parse_date(raw_date: str) -> str | None:
        cleaned = raw_date.replace(",", "").strip()
        for fmt in ("%B %d %Y", "%b %d %Y", "%m/%d/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
            except ValueError:
                continue
        return None

    def _classify(
        self,
        lower_text: str,
        *,
        invoice_number: str | None,
        filename: str | None,
        source: str,
    ) -> EventCategory:
        scores = {
            EventCategory.INVOICE_PROCESSING: 0,
            EventCategory.SALES_LEAD: 0,
            EventCategory.SUPPORT_TICKET: 0,
            EventCategory.GENERAL_INQUIRY: 1,
        }

        if invoice_number:
            scores[EventCategory.INVOICE_PROCESSING] += 6
        if filename and "invoice" in filename.lower():
            scores[EventCategory.INVOICE_PROCESSING] += 5
        if "invoice" in source.lower():
            scores[EventCategory.INVOICE_PROCESSING] += 3

        invoice_kw = (
            "invoice", "amount due", "total due", "remit payment", "bill to",
            "payment terms", "wire transfer", "ach routing", "subtotal", "past due",
            "overdue", "accounts payable", "po number", "tax id",
        )
        sales_kw = (
            "budget", "proposal", "quote", "rfp", "looking to automate", "pricing",
            "demo", "consultation", "project scope", "enterprise plan", "implementation",
            "crm integration", "migrate", "hire", "retainer", "annual contract", "timeline",
        )
        support_kw = (
            "outage", "production down", "error 500", "502", "503", "failing", "broken",
            "bug", "incident", "ticket", "crash", "cannot log in", "webhook failure",
            "timeout", "support request", "urgent fix", "escalate",
        )

        for kw in invoice_kw:
            if kw in lower_text:
                scores[EventCategory.INVOICE_PROCESSING] += 2
        for kw in sales_kw:
            if kw in lower_text:
                scores[EventCategory.SALES_LEAD] += 2
        for kw in support_kw:
            if kw in lower_text:
                scores[EventCategory.SUPPORT_TICKET] += 2

        best_category = max(scores, key=lambda cat: scores[cat])
        return best_category

    def _score_urgency(
        self,
        lower_text: str,
        *,
        category: EventCategory,
        amount: float | None,
        due_date: str | None,
    ) -> int:
        score = 4
        if category == EventCategory.SUPPORT_TICKET:
            score = 6
        elif category == EventCategory.SALES_LEAD:
            score = 5
        elif category == EventCategory.INVOICE_PROCESSING:
            score = 5

        critical_terms = (
            "production down", "outage", "p0", "sev1", "final notice", "overdue",
            "past due", "immediately", "service suspension", "legal notice",
        )
        high_terms = ("urgent", "asap", "critical", "today", "blocking", "escalate", "eod")

        if any(term in lower_text for term in critical_terms):
            score += 4
        elif any(term in lower_text for term in high_terms):
            score += 2

        if amount is not None:
            if amount >= 25000:
                score += 2
            elif amount >= 10000:
                score += 1

        if due_date and category == EventCategory.INVOICE_PROCESSING:
            try:
                due_dt = datetime.strptime(due_date, "%Y-%m-%d").date()
                days_left = (due_dt - datetime.now(timezone.utc).date()).days
                if days_left < 0:
                    score = max(score, 9)
                elif days_left <= 7:
                    score = max(score, 8)
            except ValueError:
                pass

        return max(1, min(10, score))

    @staticmethod
    def _build_summary(
        *,
        category: EventCategory,
        name: str | None,
        company: str | None,
        invoice_number: str | None,
        amount: float | None,
        currency: str,
        due_date: str | None,
        urgency: int,
    ) -> str:
        actor = company or name or "External Sender"
        money_str = f"{currency} {amount:,.2f}" if amount is not None else "unspecified amount"

        if category == EventCategory.INVOICE_PROCESSING:
            inv_part = f"Invoice {invoice_number}" if invoice_number else "Vendor invoice"
            due_part = f", due {due_date}" if due_date else ""
            return (
                f"{inv_part} from {actor} totaling {money_str}{due_part} "
                f"(urgency {urgency}/10) routed for AP verification."
            )
        if category == EventCategory.SALES_LEAD:
            budget_part = f" with an estimated budget of {money_str}" if amount else ""
            return (
                f"Inbound sales lead from {actor}{budget_part} "
                f"(urgency {urgency}/10) qualified for sales follow-up."
            )
        if category == EventCategory.SUPPORT_TICKET:
            return (
                f"Technical support incident reported by {actor} "
                f"(urgency {urgency}/10) requiring engineering triage."
            )
        return f"General business inquiry received from {actor} (urgency {urgency}/10)."

    @staticmethod
    def _build_action_items(
        *,
        category: EventCategory,
        invoice_number: str | None,
        amount: float | None,
        currency: str,
        urgency: int,
    ) -> list[str]:
        if category == EventCategory.INVOICE_PROCESSING:
            items = [
                f"Verify PO match and vendor banking details for {invoice_number or 'invoice'}.",
                "Sync structured line items to ERP / QuickBooks / Xero accounts payable ledger.",
            ]
            if urgency >= 8 or (amount and amount >= 10000):
                items.append(
                    f"Route {currency} {amount:,.2f} approval directly to Finance Controller."
                    if amount
                    else "Escalate to Finance Controller for expedited approval."
                )
            return items

        if category == EventCategory.SALES_LEAD:
            items = [
                "Upsert lead and extracted budget into CRM pipeline (HubSpot/Salesforce).",
                "Send personalized discovery response and calendar booking link within SLA.",
            ]
            if urgency >= 8:
                items.append("Alert Account Executive immediately via Slack for same-day outreach.")
            return items

        if category == EventCategory.SUPPORT_TICKET:
            items = [
                "Create linked incident ticket in Jira / Linear with extracted error context.",
                "Acknowledge receipt to customer with expected resolution SLA.",
            ]
            if urgency >= 8:
                items.append("Page on-call automation engineer due to high urgency score.")
            return items

        return [
            "Log inquiry in CRM / shared inbox.",
            "Review drafted response and route to appropriate business unit.",
        ]

    @staticmethod
    def _draft_reply(
        *,
        category: EventCategory,
        name: str | None,
        company: str | None,
        invoice_number: str | None,
        amount: float | None,
        currency: str,
        due_date: str | None,
        urgency: int,
    ) -> str:
        greeting_name = name.split()[0] if name else "there"
        org_phrase = f" at {company}" if company else ""
        money_str = f"{currency} {amount:,.2f}" if amount is not None else None

        if category == EventCategory.INVOICE_PROCESSING:
            inv_ref = f" ({invoice_number})" if invoice_number else ""
            amt_ref = f" for {money_str}" if money_str else ""
            due_ref = f" with a due date of {due_date}" if due_date else ""
            expedite = (
                " Because this invoice is flagged as high priority, we have escalated it for expedited review."
                if urgency >= 8
                else ""
            )
            return (
                f"Hi {greeting_name},\n\n"
                f"Thank you for sending over your invoice{inv_ref}{amt_ref}{due_ref}. "
                f"Our automated Accounts Payable system has logged and verified the document for {company or 'your team'}.{expedite}\n\n"
                f"Once final approval is recorded in our ledger, payment will be scheduled via your registered remittance method. "
                f"Please reply to this thread if any updated PO or remittance documentation is needed.\n\n"
                f"Best regards,\nFinance Operations Team"
            )

        if category == EventCategory.SALES_LEAD:
            budget_note = (
                f" We have noted your indicative scope/budget around {money_str} and assigned a senior solutions architect to review your requirements."
                if money_str
                else " A senior solutions architect is reviewing your automation requirements right now."
            )
            sla = "within the next 2 hours" if urgency >= 8 else "within one business day"
            return (
                f"Hi {greeting_name},\n\n"
                f"Thank you for reaching out about working with your team{org_phrase}!{budget_note}\n\n"
                f"I would love to schedule a brief 20-minute technical discovery call {sla} to map out your current workflows, "
                f"integrations, and target timeline. Please let me know two time slots that work best for you.\n\n"
                f"Best regards,\nSolutions Engineering Team"
            )

        if category == EventCategory.SUPPORT_TICKET:
            priority_label = "Priority-1 (Urgent)" if urgency >= 8 else "Standard Priority"
            sla = "15 minutes" if urgency >= 8 else "2 business hours"
            return (
                f"Hi {greeting_name},\n\n"
                f"We have received your support report{org_phrase} and classified it as {priority_label}. "
                f"Our engineering team has been alerted and is actively investigating the root cause.\n\n"
                f"You will receive a detailed status update within {sla}. If you have additional error logs or request IDs, "
                f"please reply directly to attach them to this incident.\n\n"
                f"Best regards,\nReliability & Support Engineering"
            )

        return (
            f"Hi {greeting_name},\n\n"
            f"Thank you for contacting us{org_phrase}. We have logged your message and routed it to the right team member, "
            f"who will follow up with you shortly.\n\n"
            f"Best regards,\nOperations Team"
        )
