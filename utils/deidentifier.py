import json
import logging
import os
from typing import Any, Dict, Optional

from openai import OpenAI

logger = logging.getLogger(__name__)

DEFAULT_DEID_MODEL = os.getenv(
    "DEID_MODEL_NAME",
    os.getenv("LLM_CODING_MODEL", os.getenv("GPT_MODEL", "gpt-5")),
)

DEIDENTIFICATION_PROMPT = """
You are a HIPAA-compliant medical assistant. Your task is to de-identify the following clinical note by replacing each PHI span with a **MIMIC-style placeholder**.

MIMIC de-identification uses bracketed placeholders in this exact style:
[**PHI-Type (Category)**]

Examples:
- Patient name -> [**Name (Patient)**]
- Doctor name -> [**Name (MD)**]
- Hospital / clinic -> [**Hospital**]
- Location/address -> [**Location**]
- Dates (shifted) -> [**YYYY-MM-DD**] or [**Date**]
- Phone/email/IDs -> [**Contact**]

Your output must:
- Use square brackets and double asterisks exactly like MIMIC: [** ... **]
- Include a short PHI type label inside the brackets (e.g., Name, MD, Hospital, Date)
- Never use [REDACTED]
- Preserve all non-PHI clinical content
- Preserve formatting, spacing, and line breaks

Return ONLY a JSON object with this structure:
{{
  "deidentified_note": "..."
}}

Clinical Note (between the markers):
<<<NOTE_START>>>
{note}
<<<NOTE_END>>>

Replace all PHI inside the markers using MIMIC-style placeholders. Do NOT alter non-PHI content.
""".strip()


class DeidentificationError(RuntimeError):
    """Raised when the de-identification request fails or returns invalid output."""


_DEID_CLIENT: Optional[OpenAI] = None


def _get_client() -> OpenAI:
    global _DEID_CLIENT
    if _DEID_CLIENT is None:
        _DEID_CLIENT = OpenAI()
    return _DEID_CLIENT


def _safe_json_loads(payload: Optional[str]) -> Optional[Dict[str, Any]]:
    if not payload:
        return None
    try:
        data = json.loads(payload)
        if isinstance(data, dict):
            return data
    except (json.JSONDecodeError, TypeError):
        logger.debug("Failed to parse JSON payload from LLM response")
    return None


def _extract_response_payload(response_obj: Any) -> Optional[Dict[str, Any]]:
    if response_obj is None:
        return None

    text = getattr(response_obj, "output_text", None)
    parsed = _safe_json_loads(text)
    if parsed:
        return parsed

    for output in getattr(response_obj, "output", []) or []:
        for item in getattr(output, "content", []) or []:
            parsed_obj = getattr(item, "parsed", None)
            if parsed_obj is not None:
                if hasattr(parsed_obj, "model_dump"):
                    return parsed_obj.model_dump()
                if isinstance(parsed_obj, dict):
                    return parsed_obj
            fallback = _safe_json_loads(getattr(item, "text", None))
            if fallback:
                return fallback
    return None


def deidentify_note(*, note: str, model_name: Optional[str] = None) -> str:
    """Call OpenAI Responses API to de-identify ``note``."""
    if not note.strip():
        return ""

    model = (model_name or DEFAULT_DEID_MODEL or "").strip()
    if not model:
        raise DeidentificationError("No de-identification model configured.")

    prompt = DEIDENTIFICATION_PROMPT.format(note=note)
    client = _get_client()

    logger.info("[deidentify] Sending note (%d chars) to model=%s", len(note), model)

    response = client.responses.create(
        model=model,
        input=[
            {
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            }
        ],
        text={"format": {"type": "json_object"}},
    )

    payload = _extract_response_payload(response)
    if not payload:
        raise DeidentificationError("LLM response did not include JSON output.")

    deidentified_note = payload.get("deidentified_note")
    if deidentified_note is None:
        raise DeidentificationError("LLM response missing 'deidentified_note' field.")

    return str(deidentified_note)
