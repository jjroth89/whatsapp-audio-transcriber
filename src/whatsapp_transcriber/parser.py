import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional

@dataclass
class ChatMessage:
    line_number: int
    raw_timestamp: str
    date_iso: str
    time_str: str
    sender: str
    content: str
    is_system: bool = False
    attachment_filename: Optional[str] = None
    attachment_evidence: Optional[str] = None  # explicit_marker | source_filename_match
    attachment_type: Optional[str] = None  # "audio", "image", "video", "document", "cad", "contact", "archive", "sticker", "attachment"
    is_forwarded: bool = False
    is_edited: bool = False
    is_omitted_media: bool = False
    parsed_datetime: Optional[datetime] = None

# Regex patterns for Android, iOS, and Markdown formats
ANDROID_PATTERN = re.compile(
    r"^(\d{1,2}[\/\.-]\d{1,2}[\/\.-]\d{2,4}),?\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?)\s*-\s*(.*?)$"
)

IOS_PATTERN = re.compile(
    r"^\[(\d{1,2}[\/\.-]\d{1,2}[\/\.-]\d{2,4}),?\s+(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp][Mm])?)\]\s*(.*?)$"
)

MD_PATTERN = re.compile(
    r"^\*{0,2}\[(\d{1,2}[\/\.-]\d{1,2}[\/\.-]\d{2,4})\s+(\d{1,2}:\d{2}(?::\d{2})?)\]\s*([^:]+?)\*{0,2}:\s*(.*?)$"
)

KNOWN_EXTENSIONS = (
    "opus|ogg|m4a|mp3|wav|aac|flac|"
    "jpg|jpeg|png|webp|gif|heic|bmp|tiff|"
    "mp4|3gp|mov|avi|mkv|webm|"
    "pdf|docx?|xlsx?|pptx?|csv|txt|odt|ods|rtf|"
    "dwg|dxf|rvt|ifc|skp|step|stp|"
    "vcf|zip|rar|7z"
)

# A filename-like token in ordinary text is NOT evidence of an attachment.
# Match an explicit WhatsApp marker, or a basename confirmed by the source inventory.
ANDROID_ATTACH_REGEX = re.compile(
    r"(?m)^\s*(?P<name>[^\r\n<>]+?\.[A-Za-z0-9]{2,6})"
    r"\s*\((?:file attached|arquivo anexado|ficheiro anexado)\)(?=\s|$)",
    re.IGNORECASE,
)
IOS_ATTACH_REGEX = re.compile(
    r"<(?:attached|anexado):\s*(?P<name>[^<>\r\n]+?\.[A-Za-z0-9]{2,6})\s*>",
    re.IGNORECASE,
)

FORWARDED_INDICATORS = [
    "<mensagem encaminhada>",
    "mensagem encaminhada",
    "<forwarded message>",
    "forwarded message",
    "<reenviado>",
    "reenviado",
    "[mensagem encaminhada]",
    "[forwarded]",
]

OMITTED_MEDIA_INDICATORS = [
    "<media omitted>",
    "<mídia oculta>",
    "<midia oculta>",
    "image omitted",
    "video omitted",
    "audio omitted",
    "document omitted",
    "sticker omitted",
    "imagem ocultada",
    "vídeo ocultado",
    "áudio ocultado",
    "documento ocultado",
]

EDITED_INDICATORS = [
    "<this message was edited>",
    "this message was edited",
    "<mensagem editada>",
    "esta mensagem foi editada",
]

def resolve_attachment(
    text: str, known_filenames: Optional[set[str]] = None
) -> tuple[Optional[str], Optional[str]]:
    """Return (basename, evidence), without treating ordinary filename mentions as missing attachments."""
    clean = text.strip().strip("\u200e\u200f\ufeff")
    for pattern in (ANDROID_ATTACH_REGEX, IOS_ATTACH_REGEX):
        match = pattern.search(clean)
        if match:
            name = match.group("name").strip().strip("\u200e\u200f\ufeff")
            if "/" not in name and "\\" not in name:
                return name, "explicit_marker"

    if known_filenames:
        for name in sorted(known_filenames, key=lambda value: (-len(value), value.casefold())):
            if "/" in name or "\\" in name:
                continue
            if re.search(rf"(?<![\w./\\]){re.escape(name)}(?![\w.])", clean, re.IGNORECASE):
                return name, "source_filename_match"
    return None, None


def extract_attachment_filename(
    text: str, known_filenames: Optional[set[str]] = None
) -> Optional[str]:
    """Backward-compatible filename accessor; no unverified regex fallback."""
    return resolve_attachment(text, known_filenames)[0]


def classify_attachment(filename: str) -> str:
    """Classifies attachment filename into a semantic category."""
    ext = Path(filename).suffix.lower()
    fname_upper = filename.upper()
    if ext in [".opus", ".ogg", ".m4a", ".mp3", ".wav", ".aac", ".flac"]:
        return "audio"
    if ext in [".jpg", ".jpeg", ".png", ".gif", ".heic", ".bmp", ".tiff"]:
        return "image"
    if ext == ".webp" or fname_upper.startswith("STK-"):
        return "sticker"
    if ext in [".mp4", ".3gp", ".mov", ".avi", ".mkv", ".webm"]:
        return "video"
    if ext in [".dwg", ".dxf", ".rvt", ".ifc", ".skp", ".step", ".stp"]:
        return "cad"
    if ext == ".vcf":
        return "contact"
    if ext in [".zip", ".rar", ".7z", ".tar", ".gz"]:
        return "archive"
    if ext in [".pdf", ".docx", ".doc", ".xlsx", ".xls", ".csv", ".pptx", ".ppt", ".txt", ".odt", ".ods", ".rtf"]:
        return "document"
    return "attachment"

def extract_chat_title(source_name: str) -> str:
    """Extracts a clean conversation title from WhatsApp file or zip name."""
    clean_stem = Path(source_name).stem
    m = re.search(r"(?:WhatsApp Chat with|Conversa do WhatsApp com)\s+(.+)$", clean_stem, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return clean_stem

VALID_DATE_ORDERS = ("dmy", "mdy")

SYSTEM_EVENT_PATTERNS = (
    # English WhatsApp system events
    re.compile(r"\badded\b", re.IGNORECASE),
    re.compile(r"\bremoved\b", re.IGNORECASE),
    re.compile(r"\bleft\.?$", re.IGNORECASE),
    re.compile(r"\bjoined using\b", re.IGNORECASE),
    re.compile(r"\bjoined from the community\b", re.IGNORECASE),
    re.compile(r"\bcreated (?:group|this group)\b", re.IGNORECASE),
    re.compile(r"\bchanged (?:the subject|the group name|this group's icon|the group description|this group's settings)\b", re.IGNORECASE),
    re.compile(r"\bis now an admin\b|\byou're now an admin\b", re.IGNORECASE),
    re.compile(r"\bmessages and calls are end-to-end encrypted\b", re.IGNORECASE),
    re.compile(r"\bsecurity code changed\b", re.IGNORECASE),
    re.compile(r"\b(?:turned on|turned off) disappearing messages\b|\bupdated the message timer\b", re.IGNORECASE),
    re.compile(r"\bpinned a message\b", re.IGNORECASE),
    # Portuguese WhatsApp system events
    re.compile(r"\badicionou\b", re.IGNORECASE),
    re.compile(r"\bremoveu\b", re.IGNORECASE),
    re.compile(r"\bsaiu\.?$", re.IGNORECASE),
    re.compile(r"\bentrou (?:usando o link|pelo link|na comunidade)\b", re.IGNORECASE),
    re.compile(r"\bcriou (?:o grupo|este grupo)\b", re.IGNORECASE),
    re.compile(r"\b(?:alterou|mudou) (?:o nome do grupo|a imagem deste grupo|a descrição do grupo|as configurações do grupo)\b", re.IGNORECASE),
    re.compile(r"\bagora é admin\b", re.IGNORECASE),
    re.compile(r"\bas mensagens e ligações são protegidas com a criptografia de ponta a ponta\b", re.IGNORECASE),
    re.compile(r"\bcódigo de segurança .* mudou\b", re.IGNORECASE),
    re.compile(r"\b(?:ativou|desativou) as mensagens temporárias\b", re.IGNORECASE),
    re.compile(r"\bfixou uma mensagem\b", re.IGNORECASE),
)


def is_recognized_system_event(content: str) -> bool:
    """Return True if a system-message body matches a known WhatsApp system event."""
    clean = content.strip().strip("\u200e\u200f\ufeff").strip()
    if not clean:
        return False
    return any(pattern.search(clean) for pattern in SYSTEM_EVENT_PATTERNS)


def _split_date_parts(date_str: str) -> tuple[str, str, str]:
    for d in ("/", "-", "."):
        if d in date_str:
            parts = date_str.split(d)
            if len(parts) == 3:
                return parts[0].strip(), parts[1].strip(), parts[2].strip()
            break
    raise ValueError(f"Invalid date format: {date_str!r}")


def _normalize_date_order(date_order: Optional[str]) -> Optional[str]:
    if date_order is None:
        return None
    normalized = date_order.strip().lower()
    if normalized not in VALID_DATE_ORDERS:
        raise ValueError(f"Invalid date_order {date_order!r}; expected 'dmy' or 'mdy'")
    return normalized


def _match_header_line(clean_line: str):
    match = ANDROID_PATTERN.match(clean_line) or IOS_PATTERN.match(clean_line)
    if match:
        date_raw, time_raw, remainder = match.groups()
        return date_raw, time_raw, remainder, None
    md_match = MD_PATTERN.match(clean_line)
    if md_match:
        date_raw, time_raw, sender, content = md_match.groups()
        return date_raw, time_raw, f"{sender}: {content}", (sender, content)
    return None


def detect_date_order(text: str, *, date_order: Optional[str] = None) -> Optional[str]:
    """Inspect an entire chat export to determine 'dmy' or 'mdy' date order.

    - Unambiguous DMY evidence: first field > 12 (e.g. 15/12/26).
    - Unambiguous MDY evidence: second field > 12 (e.g. 12/15/26).
    - Contradictory evidence (both first > 12 and second > 12, or conflict with
      explicit date_order): raises ValueError.
    - Exclusively ambiguous dates (both fields <= 12 with at least one date
      having first != second): requires explicit/saved date_order, else raises
      ValueError.
    - Symmetric dates (first == second <= 12, e.g. 01/01/2026) and ISO
      YYYY-MM-DD dates yield the same calendar date under both DMY and MDY, so
      they succeed without forcing an arbitrary order (returning None unless
      explicitly provided).
    """
    explicit = _normalize_date_order(date_order)
    has_dmy = False
    has_mdy = False
    has_ambiguous = False
    raw_dates: list[str] = []

    for line in text.splitlines():
        clean_line = line.strip("\u200e\u200f\ufeff")
        header = _match_header_line(clean_line)
        if not header:
            continue
        date_raw = header[0]
        raw_dates.append(date_raw)
        p1_s, p2_s, p3_s = _split_date_parts(date_raw)
        if len(p1_s) == 4:
            datetime(int(p1_s), int(p2_s), int(p3_s))
            continue
        first, second = int(p1_s), int(p2_s)
        if first < 1 or second < 1 or first > 31 or second > 31:
            raise ValueError(f"Out-of-range date values in export: {date_raw!r}")
        if first > 12 and second > 12:
            raise ValueError(
                f"Contradictory/invalid date in export (both fields > 12): {date_raw!r}"
            )
        if first > 12:
            has_dmy = True
        elif second > 12:
            has_mdy = True
        elif first != second:
            has_ambiguous = True

    if has_dmy and has_mdy:
        raise ValueError(
            "Contradictory date format evidence in chat export: found both DMY "
            "(first field > 12) and MDY (second field > 12) dates."
        )

    inferred = "dmy" if has_dmy else ("mdy" if has_mdy else None)

    if explicit is not None:
        if inferred is not None and inferred != explicit:
            raise ValueError(
                f"Explicit date order '{explicit}' contradicts export date evidence ('{inferred}')."
            )
        resolved = explicit
    elif inferred is not None:
        resolved = inferred
    elif has_ambiguous:
        raise ValueError(
            "Ambiguous date format in chat export: all dates have both fields <= 12. "
            "Pass --date-order {dmy,mdy} or use a previously confirmed conversation date order."
        )
    else:
        resolved = None

    # Validate every date produces a real calendar date under the resolved order.
    for date_raw in raw_dates:
        _parse_date(date_raw, date_order=resolved)

    return resolved


def _parse_date(date_str: str, *, date_order: Optional[str] = None) -> str:
    """Normalize date strings to ISO YYYY-MM-DD using the resolved date order."""
    p1, p2, p3 = _split_date_parts(date_str)
    if len(p1) == 4:
        year, month, day = int(p1), int(p2), int(p3)
    else:
        year = int(("20" + p3) if len(p3) == 2 else p3)
        if date_order == "mdy":
            month, day = int(p1), int(p2)
        else:
            day, month = int(p1), int(p2)
    datetime(year, month, day)
    return f"{year:04d}-{month:02d}-{day:02d}"


def parse_chat_log(
    text: str,
    known_filenames: Optional[set[str]] = None,
    *,
    date_order: Optional[str] = None,
) -> List[ChatMessage]:
    """Parse WhatsApp conversation log into a structured list of ChatMessages."""
    resolved_date_order = detect_date_order(text, date_order=date_order)
    lines = text.splitlines()
    messages: List[ChatMessage] = []
    current_msg: Optional[ChatMessage] = None

    for idx, line in enumerate(lines, 1):
        clean_line = line.strip("\u200e\u200f\ufeff")  # Strip unicode direction marks
        header = _match_header_line(clean_line)

        if header:
            date_raw, time_raw, remainder, md_parts = header
            date_iso = _parse_date(date_raw, date_order=resolved_date_order)

            if md_parts is not None:
                sender = md_parts[0].strip()
                content = md_parts[1].strip()
                is_system = False
            elif ": " in remainder:
                sender_part, content_part = remainder.split(": ", 1)
                sender = sender_part.strip()
                content = content_part.strip()
                is_system = False
            else:
                sender = "System"
                content = remainder.strip()
                is_system = True

            content_lower = content.lower()
            is_fwd = any(fwd in content_lower for fwd in FORWARDED_INDICATORS)
            is_omitted = any(om in content_lower for om in OMITTED_MEDIA_INDICATORS)
            is_edited = any(ed in content_lower for ed in EDITED_INDICATORS)

            attachment_file, attachment_evidence = resolve_attachment(content, known_filenames)
            attachment_type = classify_attachment(attachment_file) if attachment_file else None

            current_msg = ChatMessage(
                line_number=idx,
                raw_timestamp=f"{date_raw} {time_raw}",
                date_iso=date_iso,
                time_str=time_raw.strip(),
                sender=sender,
                content=content,
                is_system=is_system,
                attachment_filename=attachment_file,
                attachment_evidence=attachment_evidence,
                attachment_type=attachment_type,
                is_forwarded=is_fwd,
                is_edited=is_edited,
                is_omitted_media=is_omitted,
            )
            messages.append(current_msg)
        else:
            if current_msg:
                current_msg.content += "\n" + line
                line_lower = line.lower()
                if not current_msg.attachment_filename:
                    att_file, evidence = resolve_attachment(line, known_filenames)
                    if att_file:
                        current_msg.attachment_filename = att_file
                        current_msg.attachment_evidence = evidence
                        current_msg.attachment_type = classify_attachment(att_file)
                if not current_msg.is_forwarded:
                    if any(fwd in line_lower for fwd in FORWARDED_INDICATORS):
                        current_msg.is_forwarded = True
                if not current_msg.is_edited:
                    if any(ed in line_lower for ed in EDITED_INDICATORS):
                        current_msg.is_edited = True
                if not current_msg.is_omitted_media:
                    if any(om in line_lower for om in OMITTED_MEDIA_INDICATORS):
                        current_msg.is_omitted_media = True

    return messages
