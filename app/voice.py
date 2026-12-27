import io
import os
import re
import edge_tts
from groq import Groq

AVAILABLE_VOICES = {
    "en-US-AriaNeural": "Aria (US Female)",
    "en-US-GuyNeural": "Guy (US Male)",
    "en-IN-NeerjaNeural": "Neerja (IN Female)",
    "en-GB-SoniaNeural": "Sonia (UK Female)",
}

WELCOME_GREETING_TEXT = "Hi! Welcome to Deskly. How can I help you today?"

# Domain vocabulary prompt improves HR/IT/name accuracy without leaking short fillers ("okay", "yes") on noise
WHISPER_DOMAIN_PROMPT = (
    "Deskly HR and IT helpdesk. "
    "Leave policy, annual leave, sick leave, parental leave, carry-over, public holidays, "
    "IT security, password, MFA, VPN, WireGuard, GlobalProtect, encryption, laptop, lost device, "
    "remote work, hybrid work, home office stipend, ticket, E101, E102, E103, E104, "
    "flowchart, flow chart, Flowchart Studio, diagram, visualize, explain this flow, "
    "Priya, Aarav, Rohan, Sneha, Navi."
)

# Short valid conversational replies that must never be dropped as noise
ALWAYS_VALID_SHORT_REPLIES = {
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "no", "nope", "skip",
    "hi", "hey", "stop", "wait", "pause", "bye", "right", "correct", "help",
}

# Known Whisper silence/noise hallucination phrases
PHANTOM_PHRASE_RE = re.compile(
    r"^\s*("
    r"thank you(?:\s+for\s+watching|\s+so\s+much|\s+very\s+much)?|"
    r"thanks(?:\s+for\s+watching|\s+for\s+listening)?|"
    r"please\s+subscribe|subscribe\s+to.*|like\s+and\s+subscribe|"
    r"subtitles?\s+by.*|transcribed\s+by.*|caption(?:s|ed)\s+by.*|"
    r"www\.[^\s]+|amara\.org|aux\s+villes|"
    r"bye-?bye|see\s+you\s+(?:next\s+time|later|soon)|"
    r"you|oh|uh|um|hm+|mm+|mhm+|ah+|eh+|the|a|i"
    r")[.!?\s]*$",
    re.IGNORECASE,
)


def clean_spoken_text(text: str) -> str:
    """Normalize invisible Unicode spaces/hyphens for crisp TTS and transcripts."""
    if not text:
        return ""
    text = text.replace("\u202f", " ").replace("\xa0", " ")
    text = text.replace("\u2011", "-").replace("\u2013", "-").replace("\u2014", " - ")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def is_meaningful_transcript(text: str) -> bool:
    """Return False for empty, punctuation-only, or known Whisper silence hallucinations."""
    if not text:
        return False
    cleaned = clean_spoken_text(text)
    alnum = re.sub(r"[^A-Za-z0-9]", "", cleaned)
    if len(alnum) < 2:
        return False
    norm_low = re.sub(r"[^a-z\s]", "", cleaned.lower()).strip()
    if norm_low in ALWAYS_VALID_SHORT_REPLIES:
        return True
    if PHANTOM_PHRASE_RE.match(cleaned):
        return False
    return True


def strip_markdown_for_speech(text: str) -> str:
    """Remove Markdown formatting so TTS reads clean natural sentences."""
    if not text:
        return ""
    text = clean_spoken_text(text)
    # Replace redaction placeholders BEFORE stripping markdown underscores
    text = text.replace("[REDACTED_EMAIL]", "redacted email")
    text = text.replace("[REDACTED_PHONE]", "redacted phone number")
    text = text.replace("[REDACTED_SSN]", "redacted SSN")
    text = text.replace("[REDACTED_CARD]", "redacted card number")
    text = text.replace("[REDACTED_API_KEY]", "redacted API key")
    # Replace markdown links [label](url) -> label
    text = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", text)
    # Remove code blocks and inline backticks
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = text.replace("`", "")
    # Remove bold/italic/strikethrough markers and heading hashes
    text = re.sub(r"^\s*#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"(\*\*|__|\*|~~)", "", text)
    # Only strip standalone markdown underscores (not snake_case identifiers)
    text = re.sub(r"(?<!\w)_|_(?!\w)", "", text)
    # Remove bullet markers at start of lines
    text = re.sub(r"^\s*[-*•]\s+", "", text, flags=re.MULTILINE)
    # Remove stray pipe characters
    text = text.replace("|", " ")
    # Collapse whitespace
    text = re.sub(r"\s+", " ", text).strip()
    return text


def transcribe_audio_with_meta(audio_bytes: bytes, filename: str = "audio.wav") -> dict:
    """Transcribe audio with Groq Whisper (locked English, temp=0, hallucination & confidence filters)."""
    if not audio_bytes:
        raise ValueError("Audio payload is empty.")
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key or api_key == "your_groq_api_key_here":
        raise RuntimeError("GROQ_API_KEY is not configured.")

    client = Groq(api_key=api_key)
    model = os.getenv("GROQ_WHISPER_MODEL", "whisper-large-v3-turbo")
    file_obj = (filename, io.BytesIO(audio_bytes))
    transcription = client.audio.transcriptions.create(
        file=file_obj,
        model=model,
        response_format="verbose_json",
        language="en",
        temperature=0.0,
        prompt=WHISPER_DOMAIN_PROMPT,
    )
    raw_text = clean_spoken_text(str(getattr(transcription, "text", "") or ""))
    duration = float(getattr(transcription, "duration", 0) or 0)
    segments = getattr(transcription, "segments", None) or []

    min_logprob = 0.0
    max_no_speech = 0.0
    max_comp_ratio = 0.0
    filtered_reason = ""
    kept_parts: list[str] = []

    if segments:
        has_kept = False
        for seg in segments:
            seg_text = clean_spoken_text(str(seg.get("text", "") or ""))
            seg_end = float(seg.get("end", 0) or 0)
            no_speech = float(seg.get("no_speech_prob", 0) or 0)
            avg_lp = float(seg.get("avg_logprob", 0) or 0)
            comp_ratio = float(seg.get("compression_ratio", 0) or 0)

            max_no_speech = max(max_no_speech, no_speech)
            max_comp_ratio = max(max_comp_ratio, comp_ratio)
            if not has_kept:
                min_logprob = avg_lp
            else:
                min_logprob = min(min_logprob, avg_lp)

            # Strict hallucination gates
            if no_speech > 0.52:
                filtered_reason = filtered_reason or f"no_speech_prob={no_speech:.2f}"
                continue
            if avg_lp < -1.05:
                filtered_reason = filtered_reason or f"avg_logprob={avg_lp:.2f}"
                continue
            if comp_ratio > 2.4:
                filtered_reason = filtered_reason or f"compression_ratio={comp_ratio:.2f}"
                continue
            if duration > 0 and seg_end > duration + 2.0:
                filtered_reason = filtered_reason or f"seg_end={seg_end:.2f}>{duration:.2f}"
                continue
            if seg_text:
                has_kept = True
                kept_parts.append(seg_text)
        text = " ".join(kept_parts).strip()
    else:
        text = raw_text

    if not text:
        return {
            "text": "",
            "confidence": "none",
            "avg_logprob": round(min_logprob, 3),
            "no_speech_prob": round(max_no_speech, 3),
            "compression_ratio": round(max_comp_ratio, 2),
            "duration": round(duration, 2),
            "filtered_reason": filtered_reason or "empty",
        }

    if not is_meaningful_transcript(text):
        return {
            "text": "",
            "confidence": "none",
            "avg_logprob": round(min_logprob, 3),
            "no_speech_prob": round(max_no_speech, 3),
            "compression_ratio": round(max_comp_ratio, 2),
            "duration": round(duration, 2),
            "filtered_reason": f"phantom_phrase:{text[:30]}",
        }

    norm_low = re.sub(r"[^a-z\s]", "", text.lower()).strip()
    # Keep clear short confirmation words ("yes", "yeah", "no", "skip") confident unless acoustic score is awful
    if norm_low in ALWAYS_VALID_SHORT_REPLIES and min_logprob >= -0.95:
        confidence = "high"
    elif segments and (min_logprob < -0.62 or (max_no_speech > 0.36 and len(norm_low.split()) <= 3)):
        confidence = "borderline"
    else:
        confidence = "high"

    # Normalize common Whisper phonetic mishearings of "flowchart"
    text = re.sub(
        r"\b(?:float\s*jart|flow\s*jart|float\s*chart|flow\s*cart|flo\s*chart|flow\s*chat|flow\s*chert)\b",
        "flowchart",
        text,
        flags=re.IGNORECASE,
    )
    return {
        "text": text,
        "confidence": confidence,
        "avg_logprob": round(min_logprob, 3),
        "no_speech_prob": round(max_no_speech, 3),
        "compression_ratio": round(max_comp_ratio, 2),
        "duration": round(duration, 2),
        "filtered_reason": "",
    }


def transcribe_audio(audio_bytes: bytes, filename: str = "audio.webm") -> str:
    """Backward-compatible wrapper returning only the filtered transcript text."""
    return transcribe_audio_with_meta(audio_bytes, filename=filename)["text"]


async def synthesize_speech_with_timings(
    text: str, voice: str = "en-US-AriaNeural"
) -> tuple[bytes, list[dict]]:
    """Synthesize speech MP3 bytes and real WordBoundary timings (in seconds) using edge-tts."""
    clean_text = strip_markdown_for_speech(text)
    if not clean_text:
        return b"", []
    chosen_voice = voice if voice in AVAILABLE_VOICES else "en-US-AriaNeural"
    communicate = edge_tts.Communicate(clean_text, chosen_voice, boundary="WordBoundary")
    audio_chunks: list[bytes] = []
    timings: list[dict] = []
    offset_shift = 0.0
    last_end = 0.0
    async for chunk in communicate.stream():
        ctype = chunk.get("type")
        if ctype == "audio":
            audio_chunks.append(chunk["data"])
        elif ctype == "WordBoundary":
            raw_start = float(chunk["offset"]) / 10_000_000.0
            raw_dur = float(chunk["duration"]) / 10_000_000.0
            # Guard in case a multi-chunk stream resets offset back to 0
            if timings and raw_start + offset_shift < last_end - 0.5:
                offset_shift = last_end
            start = round(raw_start + offset_shift, 4)
            end = round(start + max(0.02, raw_dur), 4)
            last_end = end
            timings.append(
                {
                    "word": str(chunk.get("text", "")),
                    "start": start,
                    "end": end,
                }
            )
    return b"".join(audio_chunks), timings


async def synthesize_speech(text: str, voice: str = "en-US-AriaNeural") -> bytes:
    """Synthesize speech MP3 bytes using free edge-tts after stripping markdown."""
    audio_bytes, _ = await synthesize_speech_with_timings(text, voice=voice)
    return audio_bytes
