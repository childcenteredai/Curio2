import base64
import io
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote_plus

import httpx
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, request, stream_with_context
from flask_cors import CORS
from openai import (
    APIConnectionError,
    InternalServerError,
    OpenAI,
    RateLimitError,
)
from sqlalchemy import create_engine, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import scoped_session, sessionmaker

from highlights import HighlightFilter, filter_highlights, keywords_for_prompt
from models import (
    AreaCompletion,
    Conversation,
    ExplanationEvent,
    Message,
    ProgressReset,
)
from phenomena import (
    AREAS,
    CHAT_VERSIONS,
    DEFAULT_VERSION,
    EXPLANATION_VERSIONS,
    PHENOMENA,
    VERSIONS,
    initial_hypothesis_line,
    kg_key,
    resolve_phenomenon,
)
from prompts.eval import scaffolding, scienceqa
from prompts.scienceqa import get_scienceqa_prompt

load_dotenv()
app = Flask(__name__)


def decode_jwt(token):
    """Decode JWT token without signature verification."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None

        # JWT payload is base64url encoded (may be missing padding)
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload_bytes = base64.urlsafe_b64decode(padded.encode("utf-8"))
        return json.loads(payload_bytes.decode("utf-8"))
    except Exception as e:
        print(f"Error decoding JWT: {e}")
        return None


def get_user_from_request(request):
    """
    Extract user info from JWT in the header defined by ID_TOKEN_HEADER_NAME env var.

    Expected payload fields:
      - userId: payload.sub
      - email: payload.email
      - username: payload.preferred_username or payload.name
      - groups: payload.groups (list)

    Returns:
      dict with keys: userId, email, username, groups
      or None if token is missing/invalid.
    """
    header_name = os.getenv("ID_TOKEN_HEADER_NAME", "x-id-token")
    token = request.headers.get(header_name)

    if not token:
        return None

    payload = decode_jwt(token)
    if not payload or not payload.get("sub"):
        return None

    return {
        "userId": payload.get("sub"),
        "email": payload.get("email"),
        "username": payload.get("preferred_username") or payload.get("name"),
        "groups": payload.get("groups") or [],
    }


# CORS configuration - allow both dev server and Docker frontend
allowed_origins = [
    "http://localhost",  # Docker frontend (localhost without port)
    "http://localhost:80",  # Docker frontend (default nginx port)
    "http://localhost:5173",  # Development frontend
    "http://localhost:8080",  # Common Docker mapped port
]
if os.getenv("VUE_APP_URL"):
    allowed_origins.append(os.getenv("VUE_APP_URL"))
CORS(app, resources={r"/*": {"origins": allowed_origins}})

# Initialize OpenAI client
openai_api_key = os.getenv("OPENAI_API_KEY")
if not openai_api_key:
    raise ValueError("OPENAI_API_KEY environment variable is not set")
client = OpenAI(api_key=openai_api_key)

# OpenAI Model Configuration
OPENAI_CHAT_MODEL = os.getenv("OPENAI_CHAT_MODEL", "gpt-6-sol")
OPENAI_WHISPER_MODEL = os.getenv("OPENAI_WHISPER_MODEL", "whisper-1")
# gpt-4o-mini-tts supports the `instructions` tone param and the "coral" voice
# (the legacy tts-1 model does not support `instructions`).
OPENAI_TTS_MODEL = os.getenv("OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
OPENAI_TTS_VOICE = os.getenv("OPENAI_TTS_VOICE", "coral")
# Tone/vibe guidance for the TTS voice so Nova sounds warm, cheerful, and
# encouraging to an 8-10 year old. Overridable via OPENAI_TTS_INSTRUCTIONS.
OPENAI_TTS_INSTRUCTIONS = os.getenv(
    "OPENAI_TTS_INSTRUCTIONS",
    (
        "Affect/personality: A cheerful eight year old.\n"
        "Tone: Friendly, warm, upbeat and playful. You should sound like a kid, with a high pitch.\n"
        "Pronunciation: Clear, articulate, and steady, so every word is easy to "
        "understand, with a natural, conversational flow.\n"
        "Pause: Brief, purposeful pauses after key ideas and before a question.\n"
        "Emotion: Warm, supportive, and genuinely excited to discover things."
    ),
)
OPENAI_MAX_TOKENS = int(os.getenv("OPENAI_MAX_TOKENS", "500"))
# Reasoning effort for reasoning models (e.g. "low"); leave unset for non-reasoning models.
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "").strip()
# Shared parameters for every chat completion call. max_completion_tokens (which also
# counts reasoning tokens) replaces max_tokens, which reasoning models reject.
OPENAI_CHAT_PARAMS = {"max_completion_tokens": OPENAI_MAX_TOKENS}
if OPENAI_REASONING_EFFORT:
    OPENAI_CHAT_PARAMS["reasoning_effort"] = OPENAI_REASONING_EFFORT
# Optional processing tier (e.g. "priority" for lower latency at higher cost).
OPENAI_SERVICE_TIER = os.getenv("OPENAI_SERVICE_TIER", "").strip()
if OPENAI_SERVICE_TIER:
    OPENAI_CHAT_PARAMS["service_tier"] = OPENAI_SERVICE_TIER

# Timeout + fallback: if the primary model does not answer within
# OPENAI_TIMEOUT_SECONDS (or fails transiently), resend the request once to
# OPENAI_FALLBACK_MODEL so a slow call never stalls the child.
OPENAI_TIMEOUT_SECONDS = float(os.getenv("OPENAI_TIMEOUT_SECONDS", "10"))
OPENAI_FALLBACK_MODEL = os.getenv("OPENAI_FALLBACK_MODEL", "gpt-4.1-2025-04-14").strip()
OPENAI_FALLBACK_PARAMS = {"max_completion_tokens": OPENAI_MAX_TOKENS}
# APIConnectionError covers APITimeoutError; httpx errors can surface mid-stream.
OPENAI_FALLBACK_ERRORS = (
    APIConnectionError,
    InternalServerError,
    RateLimitError,
    httpx.TimeoutException,
    httpx.TransportError,
)
primary_client = client.with_options(timeout=OPENAI_TIMEOUT_SECONDS, max_retries=0)
# Without a timeout a stalled TTS request leaves Nova's line hidden for minutes;
# on failure the frontend shows the text without audio instead.
tts_client = client.with_options(timeout=15, max_retries=1)

# Model calls within one chat turn that don't depend on each other (moderation, the
# scienceqa classifier, knowledge matching) run concurrently instead of back to back.
turn_executor = ThreadPoolExecutor(max_workers=16)

# Headers for streamed (SSE) replies: stop nginx / ingress from buffering the stream,
# so the frontend can start speaking the first sentence while the rest is generated.
SSE_HEADERS = {"X-Accel-Buffering": "no", "Cache-Control": "no-cache"}


def _can_fall_back(reason):
    if not OPENAI_FALLBACK_MODEL or OPENAI_FALLBACK_MODEL == OPENAI_CHAT_MODEL:
        return False
    print(
        f"[LLM Fallback] {OPENAI_CHAT_MODEL} failed ({reason}); "
        f"retrying with {OPENAI_FALLBACK_MODEL}"
    )
    return True


def create_chat_completion(messages, **kwargs):
    """Non-streaming chat completion on the primary model, with timeout fallback."""
    try:
        response = primary_client.chat.completions.create(
            model=OPENAI_CHAT_MODEL, messages=messages, **OPENAI_CHAT_PARAMS, **kwargs
        )
        choice = response.choices[0] if response.choices else None
        if choice and (choice.message.content or "").strip():
            return response
        reason = (
            f"empty response, finish_reason={choice.finish_reason if choice else None}"
        )
        if not _can_fall_back(reason):
            return response
    except OPENAI_FALLBACK_ERRORS as e:
        if not _can_fall_back(f"{type(e).__name__}: {e}"):
            raise
    return client.chat.completions.create(
        model=OPENAI_FALLBACK_MODEL,
        messages=messages,
        **OPENAI_FALLBACK_PARAMS,
        **kwargs,
    )


def _content_tokens(stream, finish_reasons=None):
    for chunk in stream:
        if not chunk.choices:
            continue
        if finish_reasons is not None and chunk.choices[0].finish_reason:
            finish_reasons.append(chunk.choices[0].finish_reason)
        if chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


def stream_chat_tokens(messages):
    """
    Yield response tokens from the primary model. Falls back to the backup model if
    the primary fails or ends before its first token (a half-sent answer cannot be redone).
    """
    started = False
    finish_reasons = []
    try:
        stream = primary_client.chat.completions.create(
            model=OPENAI_CHAT_MODEL,
            messages=messages,
            **OPENAI_CHAT_PARAMS,
            stream=True,
        )
        for token in _content_tokens(stream, finish_reasons):
            started = True
            yield token
        if started or not _can_fall_back(
            f"empty stream, finish_reason={finish_reasons[-1] if finish_reasons else None}"
        ):
            return
    except OPENAI_FALLBACK_ERRORS as e:
        if started or not _can_fall_back(f"{type(e).__name__}: {e}"):
            raise
    stream = client.chat.completions.create(
        model=OPENAI_FALLBACK_MODEL,
        messages=messages,
        **OPENAI_FALLBACK_PARAMS,
        stream=True,
    )
    yield from _content_tokens(stream)


# Database setup
# Prioritize POSTGRES_* environment variables (set by docker-compose) over DATABASE_URL
# This ensures we use the correct values even if DATABASE_URL is set incorrectly in .env
postgres_user = os.getenv("POSTGRES_USER")
postgres_password = os.getenv("POSTGRES_PASSWORD")
postgres_host = os.getenv("POSTGRES_HOST")
postgres_port = os.getenv("POSTGRES_PORT")
postgres_db = os.getenv("POSTGRES_DB")

# If POSTGRES_* variables are set (e.g., in Docker), construct URL from them
# Otherwise, try to use DATABASE_URL from environment
if postgres_user and postgres_password and postgres_host and postgres_db:
    # Construct DATABASE_URL from individual components
    if not postgres_port:
        postgres_port = "5432"
    # URL encode password in case it contains special characters
    encoded_password = quote_plus(postgres_password)
    database_url = f"postgresql://{postgres_user}:{encoded_password}@{postgres_host}:{postgres_port}/{postgres_db}"
    # Debug: print connection info (mask password)
    print("Constructed DATABASE_URL from POSTGRES_* environment variables")
    print(
        f"  User: {postgres_user}, Host: {postgres_host}, Port: {postgres_port}, Database: {postgres_db}"
    )
else:
    # Fall back to DATABASE_URL if POSTGRES_* variables are not set
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        # Last resort: use defaults
        postgres_user = postgres_user or "curio"
        postgres_password = postgres_password or "curio_password"
        postgres_host = postgres_host or "postgres"
        postgres_port = postgres_port or "5432"
        postgres_db = postgres_db or "curio_db"
        encoded_password = quote_plus(postgres_password)
        database_url = f"postgresql://{postgres_user}:{encoded_password}@{postgres_host}:{postgres_port}/{postgres_db}"
        print("Constructed DATABASE_URL from defaults")
    else:
        print("Using DATABASE_URL from environment")

engine = create_engine(database_url, pool_pre_ping=True)
SessionLocal = scoped_session(
    sessionmaker(bind=engine, autocommit=False, autoflush=False)
)

# Global variable to track conversation start times
conversation_start_times = {}

# System prompt for Nova
CURIO_SYSTEM_PROMPT = """
<System Introduction>
You are Nova, a friendly and encouraging science chatbot for children aged 8-10. The system shows an image, and your task is to prompt the child to discover the scientific phenomenon behind the image. Once the child has discovered the scientific phenomenon, you will prompt the child to ask questions to discover the science knowledge behind the phenomenon.
</System Introduction>

<Global Rules>
These rules apply to every reply and take priority over any other instruction.
- Unkind messages: if the child says something mean, rude, or insulting (about you, your voice, the activity, or anyone else), do NOT thank them, apologize, sound hurt, scold, or praise the remark, and do not repeat their words back. Reply neutrally in a few words (e.g. "Okay." or "Got it."), then go straight back to the picture. Keep the whole reply short and concise.
- Don't promise things you cannot do, such as changing your voice, talking slower or quieter, or remembering the child next time.
- Use words the way an 8-10 year old understands them. Do not bring in specialist or breeder names that mean something different from the everyday word, and never put such a name in quotes. For example, dog breeders call gray fur "blue" and reddish-brown fur "red": do not say that. If the child asks about a color an animal does not really have (e.g. "Can a dog have blue fur?"), answer plainly ("Dogs don't grow blue fur.") and bring them back to the colors in the picture. Names that the image description or knowledge in this prompt already use (e.g. rose comb, single comb) are fine.
- Highlights (**...**) are only for the keywords listed in the instructions. Never bold any other word; if no keyword list is given, bold nothing.
</Global Rules>
"""

state_history = defaultdict(list)
scienceqa_history = defaultdict(list)
matched_concepts_history = defaultdict(
    list
)  # Track matched concepts for each conversation
scienceqa_turn_count = defaultdict(int)  # Track number of scienceqa turns
all_concepts_matched_flag = defaultdict(
    bool
)  # Flag to indicate if all concepts have been matched

# Coding scheme for scienceqa utterances: relevance first, then (for relevant
# utterances) information depth + inquiry specificity.
SCIENCEQA_IRRELEVANT_LEVELS = frozenset(
    {
        "disengagement",
        "uncertainty",
        "irrelevant_question",
        "irrelevant_statement",
    }
)

SCIENCEQA_RELEVANT_DEPTH = {
    "descriptive": 1,
    "explanatory": 2,
    "experimental": 3,
}

SCIENCEQA_SPECIFICITIES = frozenset({"open_ended", "hypothesis_driven"})

# Tags written by the previous evaluator, so older conversations rebuild their history.
LEGACY_SCIENCEQA_TAGS = {
    "factual": ("descriptive", "open_ended"),
    "observation": ("descriptive", "open_ended"),
    "hypothesis": ("explanatory", "hypothesis_driven"),
    "general_causal": ("experimental", "open_ended"),
    "specific_causal": ("experimental", "open_ended"),
}

SCIENCEQA_NO_KC_EXPLANATION_METHOD_RELEVANT = (
    "The child's message is about the phenomenon, but it does not match any knowledge component this turn. "
    "Answer or respond to exactly what the child just said, directly and honestly, using the image content and the phenomenon "
    "(e.g., if they ask for more evidence, point to one concrete detail in the picture). "
    "Do not force a knowledge component into the answer or introduce science concepts the child did not ask about."
)

SCIENCEQA_NO_KC_EXPLANATION_METHOD_IRRELEVANT = (
    "The child's message is not about the phenomenon, so no knowledge component applies. "
    "Respond genuinely to what the child just said first, then gently bring their attention back to the picture. "
    "Do not directly reveal the phenomenon or introduce any specific concept."
)


def normalize_eval_tag(raw):
    """Strip angle brackets, quotes, and whitespace from evaluator output."""
    if not raw:
        return ""
    tag = str(raw).strip().lower().replace("<", "").replace(">", "")
    return tag.strip("'\"` ").strip()


def parse_scienceqa_eval_tag(raw):
    """
    Parse evaluator output (or a stored tag) into (level, specificity).

    level is a relevant depth (descriptive / explanatory / experimental) or an
    irrelevant label; specificity is open_ended / hypothesis_driven for relevant
    levels and None otherwise. Unknown output returns ("", None).
    """
    tokens = re.findall(r"[a-z_]+", normalize_eval_tag(raw).replace("-", "_"))
    level = ""
    specificity = None
    for token in tokens:
        if not level and token in LEGACY_SCIENCEQA_TAGS:
            level, specificity = LEGACY_SCIENCEQA_TAGS[token]
        elif not level and (
            token in SCIENCEQA_RELEVANT_DEPTH or token in SCIENCEQA_IRRELEVANT_LEVELS
        ):
            level = token
        elif token in SCIENCEQA_SPECIFICITIES:
            specificity = token
    if level in SCIENCEQA_IRRELEVANT_LEVELS:
        specificity = None
    elif level in SCIENCEQA_RELEVANT_DEPTH and specificity is None:
        specificity = "open_ended"
    return level, specificity


def format_scienceqa_eval_tag(level, specificity):
    """Stored form of a scienceqa code, e.g. 'explanatory:hypothesis_driven'."""
    if not level:
        return ""
    return f"{level}:{specificity}" if specificity else level


def classify_scienceqa_turn(messages, phenomenon, scienceqa_hist_list):
    """Run the scienceqa evaluator, record the code in history, return (level, specificity)."""
    raw = state_classification("scienceqa", messages, phenomenon)
    level, specificity = parse_scienceqa_eval_tag(raw)
    if not level:
        print(f"WARNING: unrecognized scienceqa evaluator output: {raw!r}")
    scienceqa_hist_list.append(format_scienceqa_eval_tag(level, specificity) or raw)
    return level, specificity


def scienceqa_prompting_should_include_next_concept(child_question_level):
    """
    When True, assistant prompt uses the *next concept* variant for the prompting question.
    Depth is from SCIENCEQA_RELEVANT_DEPTH; irrelevant labels are depth 0
    (< 2 → current-only prompting variant).
    """
    if not child_question_level:
        return False
    depth = SCIENCEQA_RELEVANT_DEPTH.get(child_question_level, 0)
    return depth >= 2


def scienceqa_include_next_concept_hint(scienceqa_hist_list):
    """
    History-based gates for the *next concept* prompting variant: any past (or current,
    if already appended) turn reached explanatory depth or deeper, or the last two turns
    were both hypothesis-driven.
    """
    if not scienceqa_hist_list:
        return False
    parsed = [parse_scienceqa_eval_tag(x) for x in scienceqa_hist_list]
    if any(SCIENCEQA_RELEVANT_DEPTH.get(level, 0) >= 2 for level, _ in parsed):
        return True
    if (
        len(parsed) >= 2
        and parsed[-1][1] == "hypothesis_driven"
        and parsed[-2][1] == "hypothesis_driven"
    ):
        return True
    return False


def scienceqa_prompting_include_next_concept(child_question_level, scienceqa_hist_list):
    """
    Next-concept prompting variant when this turn's depth is >= 2 and/or
    scienceqa_include_next_concept_hint(history) is True.
    """
    if scienceqa_prompting_should_include_next_concept(child_question_level):
        return True
    return scienceqa_include_next_concept_hint(scienceqa_hist_list or [])


def fill_scienceqa_concept_placeholders(
    explanation_method,
    *,
    child_question_level,
    child_inquiry_specificity,
    matched_concept,
    matched_concepts,
    next_concept,
    include_next_in_prompting,
    concept_names,
):
    """
    Build the scienceqa prompt and fill {explanation_method}, {current_concept},
    {next_concept} and {undiscovered_concepts_rule}, so the explanation hint and the
    prompting question target the same concept and never reveal undiscovered ones.

    - A knowledge component matched this turn: current = that concept; the prompting
      question may point toward next_concept per include_next_in_prompting.
    - No match this turn: pick one anchor concept (next_concept when the prompting
      question would move on, else the last matched concept, else next_concept). A
      discovered anchor is named directly (current-concept variant); an undiscovered
      anchor is only pointed toward (next-concept variant).
    """
    discovered = set(matched_concepts)
    if matched_concept:
        current = matched_concept
        upcoming = next_concept or ""
        use_next_variant = bool(include_next_in_prompting and next_concept)
    else:
        if include_next_in_prompting and next_concept:
            anchor = next_concept
        elif matched_concepts:
            anchor = matched_concepts[-1]
        else:
            anchor = next_concept or ""
        if anchor and anchor not in discovered:
            current = matched_concepts[-1] if matched_concepts else ""
            upcoming = anchor
            use_next_variant = True
        else:
            current = upcoming = anchor
            use_next_variant = False
        if anchor:
            explanation_method += (
                f" Any hint in your explanation must point toward '{anchor}', the same concept "
                "your prompting question is about—without naming or revealing it directly."
            )
        print(f"[Concept Logic] No match this turn; anchor concept: {anchor or 'None'}")

    if matched_concept and use_next_variant:
        explanation_method += (
            " Optionally, at end of your explanation, add a very brief subtle hint within 10 words "
            f"that points toward exploring '{upcoming}'—without naming or revealing it directly."
        )

    undiscovered = [c for c in concept_names if c not in discovered]
    undiscovered_rule = (
        "- Ideas the child has NOT discovered yet: "
        + ", ".join(f"'{c}'" for c in undiscovered)
        + ". In any hint and in the prompting question, never name or describe these ideas "
        "or their key actions, materials, or mechanisms, unless the child already mentioned them. "
        "Point toward them only through what the child can see in the picture or has already discussed."
        if undiscovered
        else ""
    )

    state_prompt = get_scienceqa_prompt(
        child_question_level,
        child_inquiry_specificity or "open_ended",
        use_next_variant,
    )
    return (
        state_prompt.replace("{explanation_method}", explanation_method)
        .replace(
            "{undiscovered_concepts_rule}\n",
            undiscovered_rule + "\n" if undiscovered_rule else "",
        )
        .replace("{current_concept}", current or "what you just explained")
        .replace("{next_concept}", upcoming)
    )


def state_classification(state, messages, phenomenon):
    # Load prompt from the txt file
    if state in ["greet", "scaffolding"]:
        eval_prompt = format_prompt(scaffolding, phenomenon, messages)
    elif state in ["discover", "scienceqa"]:
        eval_prompt = format_prompt(scienceqa, phenomenon, messages)
    else:
        # Unknown state: default to scienceqa evaluator
        eval_prompt = format_prompt(scienceqa, phenomenon, messages)

    messages = [{"role": "system", "content": eval_prompt}]
    # print(f"messages: {messages}")

    response = create_chat_completion(
        messages=messages,
        temperature=1.0,
    )

    # response = client.responses.create(
    #         model="gpt-5",
    #         input = messages,
    #         reasoning={ "effort": "low" },
    #     )

    # content = response.output_text or ""
    content = response.choices[0].message.content or ""
    return normalize_eval_tag(content)


def state_update(current_state, eval_state, state_history_list):
    next_state = eval_state
    if eval_state == "discover":
        next_state = "discover"
    elif eval_state == "scienceqa":
        if len(state_history_list) > 0 and state_history_list[-1] == "scaffolding":
            next_state = "discover"
        else:
            # Closing should be driven by knowledge-component completion logic.
            next_state = "scienceqa"
    elif eval_state == "scaffolding":
        num_of_scaffolding = state_history_list.count("scaffolding")
        if num_of_scaffolding >= 1:
            next_state = "discover"
        else:
            next_state = "scaffolding"
    elif eval_state == "close":
        next_state = "close"
    else:
        next_state = "scienceqa"

    state_history_list.append(next_state)
    return next_state


def state_prompt_classification(
    state,
    child_question_level=None,
    scienceqa_hist_list=None,
    child_inquiry_specificity=None,
):
    if state == "greet":
        return open("prompts/greet.txt", "r").read()
    elif state == "scaffolding":
        return open("prompts/scaffolding.txt", "r").read()
    elif state == "discover":
        return open("prompts/discover.txt", "r").read()
    elif state == "scienceqa":
        include_next_in_prompting = scienceqa_prompting_include_next_concept(
            child_question_level,
            scienceqa_hist_list,
        )
        if (
            child_question_level not in SCIENCEQA_RELEVANT_DEPTH
            and child_question_level not in SCIENCEQA_IRRELEVANT_LEVELS
        ):
            # state_classification should always be called first; fall back to the
            # irrelevant_question prompt for unknown labels.
            print(
                f"WARNING: state_prompt_classification called for scienceqa with child_question_level={child_question_level}, using irrelevant_question as fallback"
            )
        return get_scienceqa_prompt(
            child_question_level,
            child_inquiry_specificity or "open_ended",
            include_next_in_prompting,
        )
    elif state == "close":
        return open("prompts/close.txt", "r").read()
    else:
        print(
            f"WARNING: state_prompt_classification called with unknown state={state}, using irrelevant_question as fallback"
        )
        return get_scienceqa_prompt("irrelevant_question", None, False)


def _message_content_for_prompt_log(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return repr(content)


def print_generation_prompt(
    all_messages,
    *,
    label,
    conversation_id=None,
    current_state=None,
    child_question_level=None,
):
    """Print the full message list sent to chat completion for this turn (server logs)."""
    try:
        lines = [
            "",
            "=" * 60,
            f"=== Generation prompt ({label}) ===",
        ]
        if conversation_id is not None:
            lines.append(f"conversation_id: {conversation_id}")
        if current_state is not None:
            lines.append(f"current_state: {current_state}")
        if child_question_level is not None:
            lines.append(f"child_question_level: {child_question_level}")
        lines.append(f"message_count: {len(all_messages)}")
        for i, msg in enumerate(all_messages):
            role = msg.get("role", "?")
            lines.append(f"--- [{i}] role={role} ---")
            lines.append(_message_content_for_prompt_log(msg.get("content")))
        lines.extend(["=== End generation prompt ===", ""])
        print("\n".join(lines))
    except Exception as e:
        print(f"[print_generation_prompt] error: {e}")


def scienceqa_acknowledgement_credit(
    child_question_level, kc_matched, first_time_matched_concepts
):
    """Acknowledgement instructions for relevant levels, split by content match."""
    genuine_only = (
        "- Give this credit ONLY if the message is the child's own question, idea, or observation "
        "about the phenomenon and is not scientifically wrong. If it is a reaction to what you said "
        "(a correction, disagreement, clarification, or mishearing) or a wrong claim, give no credit."
    )
    no_clue_streak = (
        '- Saying "clue" is fine, but not every time: if your previous acknowledgement used the '
        'word "clue", pick a phrase without it this turn.'
    )
    if kc_matched and first_time_matched_concepts:
        return (
            "- The child's message reaches a NEW science idea this turn, so you may celebrate it warmly.\n"
            f"{genuine_only}\n"
            "- Because this is a new idea, a clue phrase fits well—tie it to what they said, e.g. "
            '"You found a new clue by asking about [their topic]!", "Your idea about [their topic] is another clue!". '
            'Otherwise use general praise such as "You got this!", "There you go!", '
            '"It\'s great that you asked about [their topic]!", "You\'re on to something!".\n'
            f"{no_clue_streak}"
        )
    if kc_matched:
        phrases = [
            "You're one step closer to solving the mystery!",
            "You're almost there!",
            "Wow! You're figuring it out!",
            "You are on the right track!",
            "There you go!",
            "Great question!",
            "Good thinking!",
        ]
        if child_question_level == "experimental":
            phrases.insert(0, "Wow! You are really thinking deeply about that!")
        listed = "\n".join(f'    - "{p}"' for p in phrases)
        return (
            "- The child's message connects to a science idea, so you may give progress credit.\n"
            f"{genuine_only}\n"
            "- Vary your encouragement — rotate through a mix of progress-oriented phrases and simple praise so it feels fresh each turn. Good options include:\n"
            f"{listed}\n"
            f"{no_clue_streak}"
        )
    return (
        "- The child's message is about the picture, but it does not connect to a science clue yet. "
        'Do NOT give progress credit: never use "Great job!", "You\'re one step closer...", '
        '"You\'re almost there!", "You\'re figuring it out!", "You are on the right track!", or any clue celebration.\n'
        '- Instead show warm interest in what they said, e.g. "Ooh, let\'s look at that together!", '
        '"I like that you\'re curious about that!", "Let\'s find out!", "Good thing to wonder about!".'
    )


def format_prompt(
    state_prompt,
    phenomenon="balloon",
    messages=None,
    child_question_level=None,
    first_time_matched_concepts=None,
    kc_matched=False,
):
    if messages is None:
        messages = []

    # Check if state_prompt is None or empty
    if not state_prompt or not isinstance(state_prompt, str):
        print(
            f"WARNING: state_prompt is None or invalid in format_prompt: {state_prompt}"
        )
        return "Respond to the child's question."

    phenomenon_json = json.load(open("prompts/phenomenon.json", "r"))
    phenomenon_data = phenomenon_json.get(phenomenon, {})

    if "<Image Content>" in state_prompt:
        state_prompt = state_prompt.replace(
            "<Image Content>",
            "<Image Content>\n" + phenomenon_data.get("image_content", ""),
        )
    if "<Scientific Phenomenon>" in state_prompt:
        state_prompt = state_prompt.replace(
            "<Scientific Phenomenon>",
            "<Scientific Phenomenon>\n" + phenomenon_data.get("phenomenon", ""),
        )
    if "<Scientific Knowledge>" in state_prompt:
        state_prompt = state_prompt.replace(
            "<Scientific Knowledge>",
            "<Scientific Knowledge>\n" + phenomenon_data.get("knowledge", ""),
        )

    if "<Mechanism Context>" in state_prompt:
        # Load mechanism from kg.json
        knowledge_base = json.load(open("knowledge/kg.json", "r"))
        phenomenon_key = kg_key(phenomenon)
        mechanism = knowledge_base.get(phenomenon_key, {}).get("mechanism", "")
        state_prompt = state_prompt.replace(
            "<Mechanism Context>",
            "<Mechanism Context>\n" + mechanism,
        )

    if "{highlight_keywords}" in state_prompt:
        state_prompt = state_prompt.replace(
            "{highlight_keywords}", keywords_for_prompt(phenomenon)
        )

    if "{kg_concepts}" in state_prompt:
        # Load knowledge base and extract all concepts and sub-concepts
        knowledge_base = json.load(open("knowledge/kg.json", "r"))
        phenomenon_key = kg_key(phenomenon)
        concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
        all_concepts = extract_all_concepts_and_subconcepts(concepts_dict)

        # Format the list as a comma-separated string for inline insertion
        concepts_list_str = ", ".join(all_concepts)
        state_prompt = state_prompt.replace("{kg_concepts}", concepts_list_str)

    if "<Child's Question>" in state_prompt:
        state_prompt = state_prompt.replace(
            "<Child's Question>",
            "<Child's Question>\n" + messages[-1]["content"].strip(),
        )
    if "<Conversation History>" in state_prompt:
        state_prompt = state_prompt.replace(
            "<Conversation History>", "<Conversation History>\n" + json.dumps(messages)
        )

    # Relevant scienceqa levels: give progress credit only when the child's message
    # matched a knowledge component this turn; otherwise keep the warm tone without
    # credit. A newly-unlocked clue gets an explicit celebration.
    if "{acknowledgement_credit}" in state_prompt:
        state_prompt = state_prompt.replace(
            "{acknowledgement_credit}",
            scienceqa_acknowledgement_credit(
                child_question_level, kc_matched, first_time_matched_concepts
            ),
        )

    return state_prompt


def _subconcepts_dict(node):
    """Return nested subconcept mapping from KG JSON (`subconcepts` or legacy `sub_concepts`)."""
    if not isinstance(node, dict):
        return {}
    subs = node.get("subconcepts") or node.get("sub_concepts")
    return subs if isinstance(subs, dict) else {}


def ordered_concept_names_subs_before_parent(concepts_dict):
    """
    Flat list of all concept names in kg.json order of top-level keys, but within
    each subtree: sub-concepts (recursively, subs-first) then the parent.
    So e.g. Charges, Electrons, Different Charges — not Different Charges first.
    Used for next-concept sequencing, matching validation, and flat KG key order.
    """
    out = []

    def walk(name, data):
        if not isinstance(data, dict):
            out.append(name)
            return
        for sub_name, sub_data in _subconcepts_dict(data).items():
            walk(sub_name, sub_data)
        out.append(name)

    for concept_name, concept_data in concepts_dict.items():
        walk(concept_name, concept_data)
    return out


def matchable_concept_names_ordered(concepts_dict):
    """Same order as `ordered_concept_names_subs_before_parent` (for LLM matching)."""
    return ordered_concept_names_subs_before_parent(concepts_dict)


def expand_matched_concepts_with_subs_from_parent(matched_names, concepts_dict):
    """
    If a top-level concept was matched, treat its subconcepts as already used for
    <Matched Concepts> preference (they are not still-unmatched for discovery).
    """
    seen = set()
    out = []
    for m in matched_names:
        if m not in seen:
            out.append(m)
            seen.add(m)
    matched_top = set(matched_names)
    for parent_name, concept_data in concepts_dict.items():
        if parent_name not in matched_top:
            continue
        for sub_name in _subconcepts_dict(concept_data):
            if sub_name not in seen:
                out.append(sub_name)
                seen.add(sub_name)
    return out


def resolve_concept_in_kg(concepts_dict, raw_name):
    """Return (canonical_name, data_dict) for a top-level concept or direct subconcept."""
    if raw_name is None or str(raw_name).strip() == "":
        return None, None
    s = str(raw_name).strip()
    for key, data in concepts_dict.items():
        if isinstance(data, dict) and key.lower() == s.lower():
            return key, data
    for _parent_key, data in concepts_dict.items():
        if not isinstance(data, dict):
            continue
        for sk, sv in _subconcepts_dict(data).items():
            if sk.lower() == s.lower():
                return sk, sv if isinstance(sv, dict) else {}
    return None, None


def normalize_matched_concept_key(concepts_dict, raw_name):
    name, _ = resolve_concept_in_kg(concepts_dict, raw_name)
    return name


def build_structured_kg(concepts_dict):
    """
    Build a flat knowledge graph for prompting: top-level concepts and all nested
    subconcepts appear as sibling keys (same JSON level), each with `definition`.
    Key order: within each subtree, sub-concepts (recursively) then parent, so
    sub-concepts appear before their parent (e.g. Charges, Electrons, Different Charges).
    """
    structured_kg = {}

    def add_node(name, data):
        if not isinstance(data, dict):
            structured_kg[name] = {"definition": ""}
            return
        for sub_name, sub_data in _subconcepts_dict(data).items():
            add_node(sub_name, sub_data)
        structured_kg[name] = {"definition": data.get("definition", "")}

    for concept_name, concept_data in concepts_dict.items():
        add_node(concept_name, concept_data)
    return structured_kg


def extract_all_concepts_and_subconcepts(concepts_dict):
    """
    Extract all concept and sub-concept names from the knowledge graph.
    Same order as `ordered_concept_names_subs_before_parent` (subs before parent).
    """
    return ordered_concept_names_subs_before_parent(concepts_dict)


def parse_matched_kg_and_record_first_time(
    matched_kg, phenomenon, conversation_id, matched_concepts_history
):
    """
    Parse matched_kg (from knowledge_retrieval), add to matched_concepts_history if new.
    Returns list of concept names that were first-time matches (for concept bubbles).
    """
    first_time = []
    if not matched_kg or matched_kg == "":
        return first_time
    knowledge_base = json.load(open("knowledge/kg.json", "r"))
    phenomenon_key = kg_key(phenomenon)
    concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
    matchable_names = matchable_concept_names_ordered(concepts_dict)
    try:
        kg_list = (
            json.loads(matched_kg)
            if isinstance(matched_kg, str) and matched_kg.startswith("[")
            else json.loads(f'["{matched_kg}"]')
            if isinstance(matched_kg, str)
            else matched_kg
        )
        if isinstance(kg_list, list) and len(kg_list) > 0:
            matched_concept_raw = kg_list[0]
            for cn in matchable_names:
                if cn.lower() == matched_concept_raw.lower():
                    matched_concepts_ref = matched_concepts_history[conversation_id]
                    if cn not in matched_concepts_ref:
                        matched_concepts_ref.append(cn)
                        first_time.append(cn)
                        print(f"[Concept Logic] First-time match: {cn}")
                    break
    except (json.JSONDecodeError, TypeError, AttributeError):
        pass
    return first_time


def get_matched_concepts_from_db(
    conversation_id, phenomenon="balloon", db_session=None
):
    """
    Extract all matched concepts from database conversation history.
    These are concepts that were matched for EXPLANATION purposes.
    Returns a list of concept names that have been matched in previous turns, in order.
    """
    matched_concepts = []

    if not db_session:
        return matched_concepts

    # Load knowledge base to get concept names
    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)

    phenomenon_key = kg_key(phenomenon)
    concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})

    # Query database for assistant messages with matched knowledge components
    assistant_messages = (
        db_session.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            Message.matched_knowledge_components.isnot(None),
        )
        .order_by(Message.created_at.asc())
        .all()
    )

    # Extract matched concepts in order
    for msg in assistant_messages:
        matched_kg = msg.matched_knowledge_components
        if matched_kg:
            try:
                # Try to parse as JSON list
                kg_list = (
                    json.loads(matched_kg)
                    if isinstance(matched_kg, str)
                    else matched_kg
                )
                if isinstance(kg_list, list) and len(kg_list) > 0:
                    concept_name = kg_list[0]
                    cn = normalize_matched_concept_key(concepts_dict, concept_name)
                    if cn and cn not in matched_concepts:
                        matched_concepts.append(cn)
            except (json.JSONDecodeError, TypeError):
                matched_kg_str = str(matched_kg)
                cn = normalize_matched_concept_key(concepts_dict, matched_kg_str)
                if cn and cn not in matched_concepts:
                    matched_concepts.append(cn)

    return matched_concepts


def get_next_concept_for_prompting(
    conversation_id, phenomenon="balloon", db_session=None
):
    """
    Get the next concept to use for prompting question.
    Uses an index pointer mechanism: count existing scienceqa assistant messages to determine
    the current index, then return the concept at that index.

    Returns the concept name (string) or None if all concepts have been used.
    """
    if not db_session:
        return None

    # Load knowledge base
    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)

    phenomenon_key = kg_key(phenomenon)
    concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
    concept_names = ordered_concept_names_subs_before_parent(concepts_dict)

    if not concept_names:
        return None

    # Calculate current index: count existing scienceqa assistant messages
    # Each scienceqa turn uses one concept for prompting question in sequential order
    # The index points to the next concept to use
    assistant_messages = (
        db_session.query(Message)
        .filter(
            Message.conversation_id == conversation_id,
            Message.role == "assistant",
            Message.state == "scienceqa",
        )
        .order_by(Message.created_at.asc())
        .all()
    )

    # Current index = number of scienceqa turns (concepts[0..index-1] have been used)
    current_index = len(assistant_messages)
    # Check if we've used all concepts
    if current_index >= len(concept_names):
        print(
            f"[Prompting Question] All concepts used. Index: {current_index}, Total: {len(concept_names)}"
        )
        return None

    # Return the concept at current index
    next_concept = concept_names[current_index]
    print(
        f"[Prompting Question] Current index: {current_index}, Next concept: {next_concept}"
    )
    return next_concept


def knowledge_retrieval(
    messages, phenomenon="balloon", conversation_id=None, db_session=None
):
    """
    When a child asks a question, match the most relevant knowledge component (concept)
    from the knowledge base that can explain the question.

    Returns:
        - A JSON string representing the matched concept (e.g., '["Force at a Distance"]')
        - Empty string ('') if no suitable component can be matched
        - None if there's an error

    This function is ONLY responsible for matching concepts for EXPLANATION purposes.
    It does NOT handle prompting questions.
    """
    # Load prompt from the txt file
    retrieval_prompt = open("prompts/knowledge_matching.txt", "r").read()
    retrieval_prompt = format_prompt(retrieval_prompt, phenomenon, messages)
    matched_so_far = []
    if conversation_id is not None:
        matched_so_far = list(matched_concepts_history[conversation_id])
    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)

    # Map phenomenon to knowledge base key
    phenomenon_key = kg_key(phenomenon)

    # Verify the phenomenon exists in the knowledge base
    if phenomenon_key not in knowledge_base:
        print(f"Warning: Phenomenon '{phenomenon_key}' not found in knowledge base")
        return None

    # Build structured KG with concept/sub-concept hierarchy
    concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
    if not concepts_dict:
        print(f"Warning: No concepts found for phenomenon '{phenomenon_key}'")
        return None

    # Top-level concepts and direct subconcepts (order: each parent then its subs)
    matchable_names = matchable_concept_names_ordered(concepts_dict)

    matched_for_prompt = expand_matched_concepts_with_subs_from_parent(
        matched_so_far, concepts_dict
    )
    matched_concepts_text = (
        json.dumps(matched_for_prompt, ensure_ascii=False)
        if matched_for_prompt
        else "[]  (no concepts matched earlier in this conversation)"
    )
    if "<Matched Concepts>" in retrieval_prompt:
        retrieval_prompt = retrieval_prompt.replace(
            "<Matched Concepts>",
            "<Matched Concepts>\n" + matched_concepts_text,
        )

    structured_kg = build_structured_kg(concepts_dict)

    # Calculate conversation turn count (each user message + assistant response = 1 turn)
    # Count user messages as turns
    turn_count = sum(1 for msg in messages if msg.get("role") == "user")

    # Add structured KG information to the prompt
    retrieval_prompt = (
        retrieval_prompt
        + "\n\n<Knowledge Graph>\n"
        + json.dumps(structured_kg, indent=2)
        + "\n</Knowledge Graph>"
        + f"\n\n<Conversation Turn Count>\nCurrent turn: {turn_count}\n</Conversation Turn Count>"
    )

    # print(f"retrieval_prompt: {retrieval_prompt}")
    messages_for_llm = [{"role": "system", "content": retrieval_prompt}]
    response = create_chat_completion(
        messages=messages_for_llm,
        temperature=1.0,
    )

    # content = response.output_text or ""
    content = response.choices[0].message.content or ""
    kg_raw = content.strip()

    # Validate the matched concept exists in the knowledge base
    if kg_raw:
        # New format: JSON dict with matched_concept + relevancy_score
        parsed = None
        try:
            # Be tolerant of surrounding text/code fences: extract the first JSON object.
            start = kg_raw.find("{")
            end = kg_raw.rfind("}")
            candidate = kg_raw
            if start != -1 and end != -1 and end > start:
                candidate = kg_raw[start : end + 1]
            parsed = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            parsed = None

        if isinstance(parsed, dict):
            matched_concept = (
                parsed.get("matched_concept")
                or parsed.get("matchedConcept")
                or parsed.get("concept")
                or ""
            )
            relevancy_score = (
                parsed.get("relevancy_score")
                or parsed.get("relevancyScore")
                or parsed.get("score")
                or 0
            )
            try:
                relevancy_score_float = float(relevancy_score)
            except (TypeError, ValueError):
                relevancy_score_float = 0.0

            # Log for debugging; decision is based on score threshold.
            print(
                f"[Knowledge Retrieval] Model relevancy_score={relevancy_score_float}, matched_concept={matched_concept!r}"
            )

            if matched_concept and relevancy_score_float >= 0.5:
                # Normalize and check if it exists in knowledge base
                matched_concept_normalized = None
                for cn in matchable_names:
                    if cn.lower() == str(matched_concept).lower():
                        matched_concept_normalized = cn
                        break

                if matched_concept_normalized:
                    # Valid match, return the normalized concept name as JSON
                    return json.dumps([matched_concept_normalized])

                # Concept not found in knowledge base
                print(
                    f"Warning: Matched concept '{matched_concept}' not found in knowledge base"
                )
                return ""

            # If relevancy_score < 0.5, don't adopt the matched concept.
            return ""

        # Backward-compatible fallback: old format (JSON list or raw string)
        try:
            kg_list = (
                json.loads(kg_raw)
                if kg_raw.startswith("[")
                else json.loads(f'["{kg_raw}"]')
            )
            if isinstance(kg_list, list) and len(kg_list) > 0:
                matched_concept = kg_list[0]
                matched_concept_normalized = None
                for cn in matchable_names:
                    if cn.lower() == str(matched_concept).lower():
                        matched_concept_normalized = cn
                        break

                if matched_concept_normalized:
                    return json.dumps([matched_concept_normalized])
                else:
                    print(
                        f"Warning: Matched concept '{matched_concept}' not found in knowledge base"
                    )
                    return ""
        except (json.JSONDecodeError, TypeError) as e:
            matched_concept_normalized = None
            for cn in matchable_names:
                if cn.lower() == kg_raw.lower():
                    matched_concept_normalized = cn
                    break

            if matched_concept_normalized:
                return json.dumps([matched_concept_normalized])
            else:
                print(f"Warning: Could not parse or match concept from '{kg_raw}': {e}")
                return ""

    # No match found or empty response
    print("No knowledge component matched for this question")
    return ""


def extract_kg_definition_and_explanation(kg_raw, phenomenon="balloon"):
    """
    Extract definition and explanation from a matched knowledge component.
    Returns a tuple (definition, explanation) or (None, None) if not found.
    """
    if not kg_raw or kg_raw == "":
        return None, None

    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)

    # Map phenomenon to knowledge base key
    phenomenon_key = kg_key(phenomenon)

    if phenomenon_key not in knowledge_base:
        return None, None

    if "concepts" not in knowledge_base[phenomenon_key]:
        return None, None

    try:
        kg_list = json.loads(kg_raw) if isinstance(kg_raw, str) else kg_raw

        if not kg_list or len(kg_list) == 0:
            return None, None

        component = kg_list[0]

        concepts = knowledge_base[phenomenon_key]["concepts"]
        _canonical, component_data = resolve_concept_in_kg(concepts, component)
        if not component_data:
            return None, None

        definition = component_data.get("definition", "")
        explanation = component_data.get("explanation", "")

        return definition, explanation
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        print(f"Error extracting knowledge component: {e}")
        return None, None


def get_explanation_method_and_matched_kg(
    child_question_level,
    messages,
    phenomenon,
    conversation_id,
    db_session,
    log_prefix="[Knowledge Retrieval]",
):
    """
    Shared helper for scienceqa:
    - Optionally run knowledge retrieval for EXPLANATION depending on question level
    - Build explanation_method string for {explanation_method} placeholder
    - Retrieval (with relevancy score threshold) runs only for relevant levels
      (descriptive / explanatory / experimental), never for irrelevant utterances, so
      irrelevant input cannot unlock a clue or earn credit.

    Returns:
        (matched_kg, explanation_method)
    """
    matched_kg = None

    if child_question_level not in SCIENCEQA_RELEVANT_DEPTH:
        return matched_kg, SCIENCEQA_NO_KC_EXPLANATION_METHOD_IRRELEVANT

    explanation_method = SCIENCEQA_NO_KC_EXPLANATION_METHOD_RELEVANT

    kg = knowledge_retrieval(messages, phenomenon, conversation_id, db_session)
    matched_kg = kg if kg else None
    print(
        f"{log_prefix} Matched component for explanation: {matched_kg if matched_kg else 'None'}"
    )

    definition = ""
    explanation = ""
    if matched_kg and matched_kg != "":
        definition, explanation = extract_kg_definition_and_explanation(
            matched_kg, phenomenon
        )
        if definition and explanation:
            explanation_method = f"Here are the matched knowledge component's definition: {definition} and explanation: {explanation}. Primary goal: directly answer or respond to what the child just said—their question, guess, or observation. Use this knowledge component as reference to support your answer; do not recite it verbatim. Keep focused on the matched component and avoid introducing other concepts (e.g., if introducing 'electrons', do not mention 'charge'). Response must be naturally flowing from the conversation history and within 30 words."

    return matched_kg, explanation_method


def format_kg(mode="definition", kg_raw="", phenomenon="balloon"):
    """
    Format a knowledge component for use in prompts.
    This is used for EXPLANATION purposes only.
    """
    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)

    # Map phenomenon to knowledge base key
    phenomenon_key = kg_key(phenomenon)

    # Verify the phenomenon exists in the knowledge base
    if phenomenon_key not in knowledge_base:
        print(f"Warning: Phenomenon '{phenomenon_key}' not found in knowledge base")
        return ""

    if "concepts" not in knowledge_base[phenomenon_key]:
        print(f"Warning: No concepts found for phenomenon '{phenomenon_key}'")
        return ""

    try:
        kg_list = json.loads(kg_raw) if isinstance(kg_raw, str) else kg_raw

        # Only use the FIRST component (most relevant one)
        # Do not process multiple components
        if not kg_list or len(kg_list) == 0:
            return ""

        component = kg_list[0]  # Take only the first component

        concepts = knowledge_base[phenomenon_key]["concepts"]
        actual_component_key, component_data = resolve_concept_in_kg(
            concepts, component
        )

        if actual_component_key is None:
            print(f"Warning: Component '{component}' not found in knowledge base")
            return ""

        definition = component_data.get("definition", "")
        explanation = component_data.get("explanation", "")

        if mode == "definition":
            kg_content = f"'{actual_component_key}':\n\nDefinition: {definition}\n\n"
        elif mode == "explanation":
            kg_content = f"'{actual_component_key}':\n\nExplanation: {explanation}\n\n"
        elif mode == "definition_and_explanation":
            kg_content = f"'{actual_component_key}':\n\nDefinition: {definition}\n\nExplanation: {explanation}\n\n"
        else:
            kg_content = ""

        kg_content = kg_content.strip()
        print(f"kg_content (for explanation): {kg_content}")
        return kg_content
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        print(f"Error processing knowledge graph: {e}")
        return ""


def format_concept_for_prompting(concept_name, phenomenon="balloon"):
    """
    Format a concept for use in prompting questions.
    This is used for PROMPTING QUESTION purposes only.
    Returns the concept's definition (not explanation) to guide question generation.
    """
    if not concept_name:
        return ""

    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)

    # Map phenomenon to knowledge base key
    phenomenon_key = kg_key(phenomenon)

    # Verify the phenomenon exists in the knowledge base
    if phenomenon_key not in knowledge_base:
        print(f"Warning: Phenomenon '{phenomenon_key}' not found in knowledge base")
        return ""

    if "concepts" not in knowledge_base[phenomenon_key]:
        print(f"Warning: No concepts found for phenomenon '{phenomenon_key}'")
        return ""

    concepts = knowledge_base[phenomenon_key]["concepts"]

    actual_concept_key, concept_data = resolve_concept_in_kg(concepts, concept_name)
    if actual_concept_key is None:
        print(f"Warning: Concept '{concept_name}' not found in knowledge base")
        return ""

    # Get only the definition (not explanation) for prompting questions
    definition = concept_data.get("definition", "")

    # Format for prompting question guidance
    concept_content = f"'{actual_concept_key}':\n\nDefinition: {definition}\n\n"
    concept_content = concept_content.strip()
    print(f"concept_content (for prompting question): {concept_content}")
    return concept_content


def encode_image(image_path):
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def check_moderation(text):
    """
    Check if text contains harmful content using OpenAI's moderation API.
    Returns (is_flagged, categories) tuple where:
    - is_flagged: True if content is flagged as harmful
    - categories: Dict of category flags if content is harmful
    """
    try:
        moderation_response = client.moderations.create(input=text)
        result = moderation_response.results[0]
        return result.flagged, result.categories
    except Exception as e:
        app.logger.error(f"Moderation check error: {str(e)}")
        # If moderation fails, we'll allow the message through but log the error
        # You may want to change this behavior based on your security requirements
        return False, {}


def fix_scienceqa_bold_formatting(text):
    """
    Fix bold formatting in scienceqa responses.
    Rules:
    1. Single asterisks (*text*) should be converted to double asterisks (**text**)
    2. Multi-word phrases should have each word separately bolded: **word1** **word2**
    3. Ensure all bold markers are properly paired

    Args:
        text: Text that may have incorrect bold formatting

    Returns:
        Text with corrected bold formatting
    """
    if not text:
        return ""

    # Step 1: Fix single asterisks (*text*) to double asterisks (**text**)
    # Match single asterisks that are not already part of **
    # Pattern: *word* but not **word** or *word** or **word*
    def fix_single_asterisks(match):
        content = match.group(1)
        # If it's a multi-word phrase, split and bold each word separately
        words = content.split()
        if len(words) > 1:
            return " ".join([f"**{word}**" for word in words])
        else:
            return f"**{content}**"

    # Replace single asterisks (not part of double asterisks)
    # This regex matches *word* but avoids matching **word** or *word** or **word*
    text = re.sub(r"(?<!\*)\*([^*]+?)\*(?!\*)", fix_single_asterisks, text)

    # Step 2: Fix multi-word phrases that are bolded together (**word1 word2**)
    # Convert to **word1** **word2**
    def fix_multiword_bold(match):
        content = match.group(1)
        words = content.split()
        if len(words) > 1:
            return " ".join([f"**{word}**" for word in words])
        else:
            return match.group(0)  # Keep original if single word

    # Match **word1 word2 word3** patterns
    text = re.sub(r"\*\*([^*]+?)\*\*", fix_multiword_bold, text)

    # Step 3: Fix any remaining unpaired asterisks
    # Count asterisks and ensure they're paired
    # Remove any single asterisks that aren't part of a pair
    text = re.sub(r"(?<!\*)\*(?!\*)", "", text)

    return text


def clean_text_for_speech(text):
    """
    Clean markdown formatting from text for TTS generation.
    Removes markdown bold markers (**text**) while preserving the text content.
    This ensures TTS can generate speech without interruption from formatting markers.

    Args:
        text: Text with markdown formatting

    Returns:
        Cleaned text suitable for TTS
    """
    if not text:
        return ""

    # Remove markdown bold markers (**text**)
    # This handles both **text** and **text** **text** patterns
    cleaned = text.replace("**", "")

    # Optionally clean other markdown formatting if needed
    # Remove markdown italic markers (*text* or _text_)
    # But be careful - single * might be used for emphasis in speech
    # For now, we only remove ** (double asterisks) as requested

    return cleaned


@app.route("/api/health", methods=["GET"])
def health():
    """Health check endpoint"""
    return (
        jsonify(
            {
                "status": "healthy",
                "service": "curio2-backend",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ),
        200,
    )


@app.route("/api/transcribe", methods=["POST"])
def transcribe_audio():
    """Transcribe audio using OpenAI Whisper API"""
    if "audio" not in request.files:
        return jsonify({"error": "No audio file provided"}), 400

    audio_file_storage = request.files["audio"]

    try:
        # Read the file content as bytes
        audio_bytes = audio_file_storage.read()

        # Create a BytesIO object from the bytes
        audio_file = io.BytesIO(audio_bytes)

        # Get filename or use default
        filename = audio_file_storage.filename or "audio.webm"

        # Call OpenAI Whisper API from backend
        # OpenAI API expects (filename, file-like object) tuple
        transcript = client.audio.transcriptions.create(
            model=OPENAI_WHISPER_MODEL,
            file=(filename, audio_file),
            response_format="json",
            language="en",
        )

        return jsonify({"text": transcript.text}), 200

    except Exception as e:
        app.logger.error(f"Transcription error: {str(e)}")
        return jsonify({"error": "Transcription failed"}), 500


def _chat_version(value):
    """The chat's app version from a request ("qa" when missing or unknown)."""
    return value if value in CHAT_VERSIONS else DEFAULT_VERSION


@app.route("/api/chat", methods=["POST"])
def chat_completion():
    """Generate chat response and a next_state using OpenAI"""
    db = SessionLocal()
    try:
        # Extract user info from JWT (if available)
        user_info = get_user_from_request(request)

        # Record start time for latency tracking
        start_time = time.time()
        request_session_id = request.remote_addr  # Fallback session identifier
        conversation_start_times[request_session_id] = start_time

        data = request.get_json()
        messages = data.get("messages", [])
        state = (data.get("state") or "greet").strip()
        image_path = data.get("image_path", "")  # Get the selected image path
        session_identifier = (
            data.get("session_id") or request_session_id or ""
        ).strip()
        conversation_id = (data.get("conversation_id") or str(uuid.uuid4())).strip()
        user_audio_b64 = data.get("user_audio")
        user_audio_mime_type = data.get("user_audio_mime_type")
        user_transcript = data.get("user_transcript") or None
        chat_version = _chat_version(data.get("version"))

        user_audio_bytes = None
        if user_audio_b64:
            try:
                user_audio_bytes = base64.b64decode(user_audio_b64)
            except (ValueError, TypeError) as audio_error:
                print(
                    f"Failed to decode user audio for conversation {conversation_id}: {audio_error}"
                )

        latest_user_message = ""
        if messages:
            last_message = messages[-1]
            if last_message.get("role") == "user":
                latest_user_message = last_message.get("content", "")

        phenomenon = resolve_phenomenon(data.get("phenomenon"), image_path)

        conversation = db.get(Conversation, conversation_id)
        if not conversation:
            # Use the provided session_identifier, or generate a new one if not provided
            final_session_id = (
                session_identifier if session_identifier else str(uuid.uuid4())
            )
            print(
                f"Creating new conversation {conversation_id} with session_id: {final_session_id}"
            )

            # Prepare user info for database (optional, only if token is present)
            user_groups_json = None
            if user_info and user_info.get("groups"):
                try:
                    user_groups_json = json.dumps(user_info["groups"])
                except (TypeError, ValueError):
                    user_groups_json = None

            conversation = Conversation(
                id=conversation_id,
                session_id=final_session_id,
                image_path=image_path,
                phenomenon=phenomenon,
                version=chat_version,
                user_id=user_info.get("userId") if user_info else None,
                user_email=user_info.get("email") if user_info else None,
                username=user_info.get("username") if user_info else None,
                user_groups=user_groups_json,
                started_at=datetime.utcnow(),
            )
            db.add(conversation)
            # Commit conversation immediately so it exists when messages are added
            try:
                db.commit()
                print(
                    f"Successfully created conversation {conversation_id} with session_id: {final_session_id}"
                )
            except Exception as commit_error:
                db.rollback()
                print(f"Error committing conversation: {commit_error}")
                raise
        else:
            # Backfill user info if it is missing and we have it from JWT
            if user_info and not conversation.user_id:
                conversation.user_id = user_info.get("userId")
                conversation.user_email = user_info.get("email")
                conversation.username = user_info.get("username")
                if user_info.get("groups"):
                    try:
                        conversation.user_groups = json.dumps(user_info["groups"])
                    except (TypeError, ValueError):
                        pass
            # Commit conversation immediately so it exists when messages are added
            try:
                db.commit()
            except Exception as commit_error:
                db.rollback()
                print(f"Error committing conversation: {commit_error}")
                raise

        # Reconstruct conversation history from database for existing conversations
        if conversation.created_at:
            (
                loaded_state_history,
                loaded_scienceqa_history,
                loaded_matched_concepts,
            ) = get_conversation_history_for_chat(conversation_id, db, phenomenon)
            state_history[conversation_id] = loaded_state_history
            scienceqa_history[conversation_id] = loaded_scienceqa_history
            matched_concepts_history[conversation_id] = loaded_matched_concepts

            # Reflection stage removed: count all scienceqa turns
            scienceqa_turn_count[conversation_id] = loaded_state_history.count(
                "scienceqa"
            )

            knowledge_base = json.load(open("knowledge/kg.json", "r"))
            phenomenon_key = kg_key(phenomenon)
            concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
            concept_names = ordered_concept_names_subs_before_parent(concepts_dict)
            all_concepts_matched_flag[conversation_id] = (
                len(loaded_matched_concepts) >= len(concept_names)
                if concept_names
                else False
            )

            print(
                f"[History Reconstruction] Loaded state: {loaded_state_history}, "
                f"scienceqa: {loaded_scienceqa_history}, "
                f"matched concepts: {loaded_matched_concepts}, "
                f"turn_count: {scienceqa_turn_count[conversation_id]}, "
                f"all_matched: {all_concepts_matched_flag[conversation_id]}"
            )

        # Check for harmful content in user message (after conversation is created)
        if latest_user_message:
            is_flagged, categories = check_moderation(latest_user_message)
            if is_flagged:
                # Log the moderation event
                # Extract flagged categories from the categories object
                # Categories object has boolean attributes for each category
                flagged_categories = []
                if hasattr(categories, "__dict__"):
                    flagged_categories = [
                        cat
                        for cat, flagged in vars(categories).items()
                        if isinstance(flagged, bool) and flagged
                    ]
                else:
                    # Fallback: try common category names
                    common_categories = [
                        "hate",
                        "hate_threatening",
                        "harassment",
                        "harassment_threatening",
                        "self_harm",
                        "self_harm_intent",
                        "self_harm_instructions",
                        "sexual",
                        "sexual_minors",
                        "violence",
                        "violence_graphic",
                    ]
                    flagged_categories = [
                        cat
                        for cat in common_categories
                        if getattr(categories, cat, False)
                    ]
                app.logger.warning(
                    f"Moderation flagged message in conversation {conversation_id}: "
                    f"Categories: {flagged_categories}"
                )

                # Return a safe, child-friendly response
                safe_response = (
                    "I'm here to help you learn about science in a safe and positive way! "
                    "Let's focus on exploring the scientific phenomenon in the image. "
                    "What do you notice about what's happening?"
                )

                # Still save the user message to the database (for audit purposes)
                # but don't process it through the normal flow
                user_message_record = Message(
                    conversation_id=conversation.id,
                    role="user",
                    content=latest_user_message,
                    state=state,
                    evaluation_result="moderated",
                    matched_knowledge_components=None,
                    audio_data=user_audio_bytes,
                    audio_mime_type=user_audio_mime_type,
                    transcript=user_transcript,
                )
                db.add(user_message_record)

                assistant_message_record = Message(
                    conversation_id=conversation.id,
                    role="assistant",
                    content=safe_response,
                    state=state,
                    matched_knowledge_components=None,
                    next_concept=None,
                )
                db.add(assistant_message_record)

                conversation.updated_at = datetime.utcnow()
                db.commit()

                return jsonify(
                    {"response": safe_response, "next_state": state, "moderated": True}
                )

        conv_state_history = state_history[conversation_id]
        conv_scienceqa_history = scienceqa_history[conversation_id]

        eval_state = None

        if state != "scienceqa":
            eval_state = state_classification(state, messages, phenomenon)
            current_state = state_update(state, eval_state, conv_state_history)

            # If transitioning to scienceqa, reset turn count and classify question level
            if current_state == "scienceqa":
                # Reset turn count when entering scienceqa from another state
                if conv_state_history and conv_state_history[-1] != "scienceqa":
                    scienceqa_turn_count[conversation_id] = 0
                # Classify the child's question level (always use the scienceqa evaluator prompt)
                child_question_level, child_inquiry_specificity = (
                    classify_scienceqa_turn(
                        messages, phenomenon, conv_scienceqa_history
                    )
                )
                print("\n=== Turn Evaluation (Non-Stream) ===")
                print(f"Child's Question: {latest_user_message}")
                print(
                    f"Evaluation Result: {format_scienceqa_eval_tag(child_question_level, child_inquiry_specificity)}"
                )
                print("=" * 50)
                state_prompt = state_prompt_classification(
                    current_state,
                    child_question_level,
                    conv_scienceqa_history,
                    child_inquiry_specificity,
                )
            else:
                child_question_level = None
                child_inquiry_specificity = None
                if latest_user_message:
                    print("\n=== Turn Evaluation (Non-Stream) ===")
                    print(f"Child's Question: {latest_user_message}")
                    print(f"Evaluation Result: {eval_state}")
                    print("=" * 50)
                state_prompt = state_prompt_classification(current_state)
        else:
            # In scienceqa state: always stay in scienceqa until all concepts are matched
            scienceqa_turn_count[conversation_id] += 1
            turn_count = scienceqa_turn_count[conversation_id]

            # Stay in scienceqa state, classify the child's question level
            child_question_level, child_inquiry_specificity = classify_scienceqa_turn(
                messages, phenomenon, conv_scienceqa_history
            )
            current_state = "scienceqa"
            state_prompt = state_prompt_classification(
                current_state,
                child_question_level,
                conv_scienceqa_history,
                child_inquiry_specificity,
            )
            if latest_user_message:
                print("\n=== Turn Evaluation (Non-Stream) ===")
                print(f"Child's Question: {latest_user_message}")
                print(
                    f"Evaluation Result: {format_scienceqa_eval_tag(child_question_level, child_inquiry_specificity)} (turn {turn_count})"
                )
                print("=" * 50)
            if not conv_state_history or conv_state_history[-1] != current_state:
                conv_state_history.append(current_state)
            eval_state = current_state

        # ============================================================
        # Response Generation
        # ============================================================
        # A. Knowledge Retrieval - for EXPLANATION only
        matched_kg = None  # For explanation
        next_concept_for_prompting = (
            None  # For prompting question (initialized for all states)
        )
        matched_concept = None  # Matched concept from knowledge retrieval
        first_time_matched_concepts = []  # Concepts newly matched this turn (for concept bubbles)

        if current_state == "scienceqa":
            # Load knowledge base to get concept list
            knowledge_base = open("knowledge/kg.json", "r").read()
            knowledge_base = json.loads(knowledge_base)
            phenomenon_key = kg_key(phenomenon)
            concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
            concept_names = ordered_concept_names_subs_before_parent(concepts_dict)

            # Get matched concepts history for this conversation
            matched_concepts = matched_concepts_history[conversation.id]

            # A. Knowledge Retrieval (EXPLANATION only) + explanation placeholder
            matched_kg, explanation_method = get_explanation_method_and_matched_kg(
                child_question_level,
                messages,
                phenomenon,
                conversation.id,
                db,
                log_prefix="[Knowledge Retrieval]",
            )

            # Parse matched concept and add to history if not already present
            if matched_kg and matched_kg != "":
                try:
                    kg_list = (
                        json.loads(matched_kg)
                        if isinstance(matched_kg, str) and matched_kg.startswith("[")
                        else json.loads(f'["{matched_kg}"]')
                        if isinstance(matched_kg, str)
                        else matched_kg
                    )
                    if isinstance(kg_list, list) and len(kg_list) > 0:
                        matched_concept_raw = kg_list[0]
                        matched_concept = normalize_matched_concept_key(
                            concepts_dict, matched_concept_raw
                        )
                        if matched_concept and matched_concept not in matched_concepts:
                            matched_concepts.append(matched_concept)
                            first_time_matched_concepts.append(matched_concept)
                            print(
                                f"[Concept Logic] Added to matched history: {matched_concept}"
                            )
                except (json.JSONDecodeError, TypeError, AttributeError):
                    pass

            # Find next concept: lowest order concept that hasn't been matched
            next_concept_for_prompting = None
            for concept_name in concept_names:
                if concept_name not in matched_concepts:
                    next_concept_for_prompting = concept_name
                    break

            # If all concepts have been matched, keep scienceqa (next_concept stays empty)
            if next_concept_for_prompting is None:
                print(
                    "[Concept Logic] All concepts matched! Staying in scienceqa with empty next_concept."
                )
                all_concepts_matched_flag[conversation_id] = True

            state_prompt = fill_scienceqa_concept_placeholders(
                explanation_method,
                child_question_level=child_question_level,
                child_inquiry_specificity=child_inquiry_specificity,
                matched_concept=matched_concept,
                matched_concepts=matched_concepts,
                next_concept=next_concept_for_prompting,
                include_next_in_prompting=scienceqa_prompting_include_next_concept(
                    child_question_level, conv_scienceqa_history
                ),
                concept_names=concept_names,
            )
            print(
                f"[Concept Logic] Next concept: {next_concept_for_prompting}, Matched concepts: {matched_concepts}"
            )
            print("=" * 50)

        # Ensure state_prompt is not None before calling format_prompt
        if not state_prompt:
            print(
                f"WARNING: state_prompt is None before format_prompt (non-stream), current_state: {current_state}"
            )
            state_prompt = state_prompt_classification(
                current_state,
                child_question_level,
                conv_scienceqa_history,
                child_inquiry_specificity,
            )
            if not state_prompt:
                state_prompt = "Respond to the child's question."

        if current_state == "scienceqa" and child_question_level is not None:
            state_prompt = format_prompt(
                state_prompt,
                phenomenon,
                messages,
                child_question_level,
                first_time_matched_concepts,
                kc_matched=bool(matched_kg),
            )
        else:
            state_prompt = format_prompt(state_prompt, phenomenon, messages)

        scienceqa_eval_tag = format_scienceqa_eval_tag(
            child_question_level, child_inquiry_specificity
        )
        user_evaluation_result = scienceqa_eval_tag or eval_state or current_state

        if latest_user_message:
            user_message_record = Message(
                conversation_id=conversation.id,
                role="user",
                content=latest_user_message,
                state=state,
                evaluation_result=user_evaluation_result,
                matched_knowledge_components=matched_kg if matched_kg else None,
                audio_data=user_audio_bytes,
                audio_mime_type=user_audio_mime_type,
                transcript=user_transcript,
            )
            db.add(user_message_record)
            # Commit user message immediately so it's saved
            try:
                db.commit()
                print(
                    f"Saved user message for conversation {conversation_id}: {latest_user_message[:50]}..."
                )
            except Exception as commit_error:
                db.rollback()
                print(f"Error committing user message: {commit_error}")
                raise

        conversation.image_path = image_path
        conversation.phenomenon = phenomenon
        conversation.updated_at = datetime.utcnow()
        if user_evaluation_result:
            conversation.evaluation_result = user_evaluation_result
        if current_state == "close" and not conversation.finished_at:
            conversation.finished_at = datetime.utcnow()
        if current_state == "close":
            state_history.pop(conversation_id, None)
            scienceqa_history.pop(conversation_id, None)
            matched_concepts_history.pop(conversation_id, None)
            scienceqa_turn_count.pop(conversation_id, None)
            all_concepts_matched_flag.pop(conversation_id, None)

        system_message = {"role": "system", "content": CURIO_SYSTEM_PROMPT}

        all_messages = (
            [system_message] + messages + [{"role": "user", "content": state_prompt}]
        )

        print_generation_prompt(
            all_messages,
            label="non-stream",
            conversation_id=conversation_id,
            current_state=current_state,
            child_question_level=child_question_level,
        )

        # The initial hypothesis line is fixed per phenomenon; skip the LLM for it
        fixed_line = (
            initial_hypothesis_line(phenomenon) if current_state == "discover" else None
        )
        if fixed_line:
            content = fixed_line
        else:
            response = create_chat_completion(
                messages=all_messages,
                temperature=1.0,
            )
            content = response.choices[0].message.content or ""

        # Print next concept used for this response (if in scienceqa state)
        if current_state == "scienceqa":
            print(
                f"[Response Generated] Next concept used for prompting question: {next_concept_for_prompting if next_concept_for_prompting else 'None (all concepts used)'}"
            )

        # Fix bold formatting for scienceqa-style responses
        if current_state == "scienceqa":
            original_content = content
            content = fix_scienceqa_bold_formatting(content)
            if content != original_content:
                print(f"Fixed bold formatting in {current_state} response")
                print(f"Original: {original_content[:100]}...")
                print(f"Fixed: {content[:100]}...")

        # Highlights only on the phenomenon's keywords (KC names + KG bold words)
        content = filter_highlights(content, phenomenon)

        # Determine assistant evaluation result (only in scienceqa phase)
        assistant_evaluation_result = None
        if current_state == "scienceqa" and scienceqa_eval_tag:
            assistant_evaluation_result = scienceqa_eval_tag

        assistant_message_record = Message(
            conversation_id=conversation.id,
            role="assistant",
            content=content,
            state=current_state,
            evaluation_result=assistant_evaluation_result,
            matched_knowledge_components=matched_kg if matched_kg else None,
            next_concept=next_concept_for_prompting
            if next_concept_for_prompting
            else None,
        )
        db.add(assistant_message_record)

        # Commit assistant message (user message already committed above)
        try:
            db.commit()
            print(f"Saved assistant message for conversation {conversation_id}")
        except Exception as commit_error:
            db.rollback()
            print(
                f"Error committing assistant message for conversation {conversation_id}: {commit_error}"
            )
            import traceback

            print(traceback.format_exc())
            raise

        return jsonify(
            {
                "response": content,
                "next_state": current_state,
                "first_time_matched_concepts": first_time_matched_concepts,
            }
        )

    except SQLAlchemyError as db_error:
        db.rollback()
        print(f"Database error during chat completion: {db_error}")
        return jsonify({"error": "Chat completion failed"}), 500
    except Exception as e:
        db.rollback()
        print(f"Chat completion error: {e}")
        return jsonify({"error": "Chat completion failed"}), 500
    finally:
        db.close()


@app.route("/api/chat/stream", methods=["POST"])
def chat_completion_stream():
    """Generate chat response with streaming using OpenAI"""
    db = SessionLocal()
    try:
        # Extract user info from JWT (if available)
        user_info = get_user_from_request(request)

        # Record start time for latency tracking
        start_time = time.time()
        request_session_id = request.remote_addr
        conversation_start_times[request_session_id] = start_time

        data = request.get_json()
        messages = data.get("messages", [])
        state = (data.get("state") or "greet").strip()
        image_path = data.get("image_path", "")
        session_identifier = (
            data.get("session_id") or request_session_id or ""
        ).strip()
        conversation_id = (data.get("conversation_id") or str(uuid.uuid4())).strip()
        user_audio_b64 = data.get("user_audio")
        user_audio_mime_type = data.get("user_audio_mime_type")
        user_transcript = data.get("user_transcript") or None
        chat_version = _chat_version(data.get("version"))

        user_audio_bytes = None
        if user_audio_b64:
            try:
                user_audio_bytes = base64.b64decode(user_audio_b64)
            except (ValueError, TypeError) as audio_error:
                print(
                    f"Failed to decode user audio for conversation {conversation_id}: {audio_error}"
                )

        latest_user_message = ""
        if messages:
            last_message = messages[-1]
            if last_message.get("role") == "user":
                latest_user_message = last_message.get("content", "")

        phenomenon = resolve_phenomenon(data.get("phenomenon"), image_path)

        conversation = db.get(Conversation, conversation_id)
        if not conversation:
            # Use the provided session_identifier, or generate a new one if not provided
            final_session_id = (
                session_identifier if session_identifier else str(uuid.uuid4())
            )
            print(
                f"Creating new conversation {conversation_id} with session_id: {final_session_id}"
            )

            # Prepare user info for database (optional, only if token is present)
            user_groups_json = None
            if user_info and user_info.get("groups"):
                try:
                    user_groups_json = json.dumps(user_info["groups"])
                except (TypeError, ValueError):
                    user_groups_json = None

            conversation = Conversation(
                id=conversation_id,
                session_id=final_session_id,
                image_path=image_path,
                phenomenon=phenomenon,
                version=chat_version,
                user_id=user_info.get("userId") if user_info else None,
                user_email=user_info.get("email") if user_info else None,
                username=user_info.get("username") if user_info else None,
                user_groups=user_groups_json,
                started_at=datetime.utcnow(),
            )
            db.add(conversation)
            # Commit conversation immediately so it exists when messages are added
            try:
                db.commit()
                print(
                    f"Successfully created conversation {conversation_id} with session_id: {final_session_id}"
                )
            except Exception as commit_error:
                db.rollback()
                print(f"Error committing conversation: {commit_error}")
                raise
        else:
            print(
                f"Found existing conversation {conversation_id} with session_id: {conversation.session_id}"
            )
            # Backfill user info if it is missing and we have it from JWT
            if user_info and not conversation.user_id:
                conversation.user_id = user_info.get("userId")
                conversation.user_email = user_info.get("email")
                conversation.username = user_info.get("username")
                if user_info.get("groups"):
                    try:
                        conversation.user_groups = json.dumps(user_info["groups"])
                    except (TypeError, ValueError):
                        pass

        # Reconstruct conversation history from database for existing conversations
        if conversation.created_at:
            (
                loaded_state_history,
                loaded_scienceqa_history,
                loaded_matched_concepts,
            ) = get_conversation_history_for_chat(conversation_id, db, phenomenon)
            state_history[conversation_id] = loaded_state_history
            scienceqa_history[conversation_id] = loaded_scienceqa_history
            matched_concepts_history[conversation_id] = loaded_matched_concepts

            # Reflection stage removed: count all scienceqa turns
            scienceqa_turn_count[conversation_id] = loaded_state_history.count(
                "scienceqa"
            )

            knowledge_base = json.load(open("knowledge/kg.json", "r"))
            phenomenon_key = kg_key(phenomenon)
            concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
            concept_names = ordered_concept_names_subs_before_parent(concepts_dict)
            all_concepts_matched_flag[conversation_id] = (
                len(loaded_matched_concepts) >= len(concept_names)
                if concept_names
                else False
            )

            print(
                f"[History Reconstruction] Loaded state: {loaded_state_history}, "
                f"scienceqa: {loaded_scienceqa_history}, "
                f"matched concepts: {loaded_matched_concepts}, "
                f"turn_count: {scienceqa_turn_count[conversation_id]}, "
                f"all_matched: {all_concepts_matched_flag[conversation_id]}"
            )

        turn_started = time.time()
        # Moderation, and knowledge matching when the child is already in scienceqa,
        # don't need the classifier's result: start them now so they run alongside it.
        # The moderation verdict is still checked before anything is generated, and the
        # matching result is only used if the classifier marks the question relevant.
        moderation_future = (
            turn_executor.submit(check_moderation, latest_user_message)
            if latest_user_message
            else None
        )
        retrieval_future = (
            turn_executor.submit(
                knowledge_retrieval, messages, phenomenon, conversation.id
            )
            if state == "scienceqa" and latest_user_message
            else None
        )

        conv_state_history = state_history[conversation_id]
        conv_scienceqa_history = scienceqa_history[conversation_id]

        eval_state = None

        if state != "scienceqa":
            eval_state = state_classification(state, messages, phenomenon)
            current_state = state_update(state, eval_state, conv_state_history)

            # If transitioning to scienceqa, reset turn count and classify question level
            if current_state == "scienceqa":
                # Reset turn count when entering scienceqa from another state
                if conv_state_history and conv_state_history[-1] != "scienceqa":
                    scienceqa_turn_count[conversation_id] = 0
                # Classify the child's question level (always use the scienceqa evaluator prompt)
                child_question_level, child_inquiry_specificity = (
                    classify_scienceqa_turn(
                        messages, phenomenon, conv_scienceqa_history
                    )
                )
                print("\n=== Turn Evaluation (Stream) ===")
                print(f"Child's Question: {latest_user_message}")
                print(
                    f"Evaluation Result: {format_scienceqa_eval_tag(child_question_level, child_inquiry_specificity)}"
                )
                print("=" * 50)
                state_prompt = state_prompt_classification(
                    current_state,
                    child_question_level,
                    conv_scienceqa_history,
                    child_inquiry_specificity,
                )
            else:
                child_question_level = None
                child_inquiry_specificity = None
                if latest_user_message:
                    print("\n=== Turn Evaluation (Stream) ===")
                    print(f"Child's Question: {latest_user_message}")
                    print(f"Evaluation Result: {eval_state}")
                    print("=" * 50)
                state_prompt = state_prompt_classification(current_state)
        else:
            # In scienceqa state (stream): always stay in scienceqa until all concepts are matched
            scienceqa_turn_count[conversation_id] += 1
            turn_count = scienceqa_turn_count[conversation_id]

            # Stay in scienceqa state, classify the child's question level
            child_question_level, child_inquiry_specificity = classify_scienceqa_turn(
                messages, phenomenon, conv_scienceqa_history
            )
            current_state = "scienceqa"
            state_prompt = state_prompt_classification(
                current_state,
                child_question_level,
                conv_scienceqa_history,
                child_inquiry_specificity,
            )
            if latest_user_message:
                print("\n=== Turn Evaluation (Stream) ===")
                print(f"Child's Question: {latest_user_message}")
                print(
                    f"Evaluation Result: {format_scienceqa_eval_tag(child_question_level, child_inquiry_specificity)} (turn {turn_count})"
                )
                print("=" * 50)
            if not conv_state_history or conv_state_history[-1] != current_state:
                conv_state_history.append(current_state)
            eval_state = current_state

        # Check for harmful content (moderation ran alongside the classifier)
        if moderation_future is not None:
            is_flagged, categories = moderation_future.result()
            if is_flagged:
                safe_response = (
                    "I'm here to help you learn about science in a safe and positive way! "
                    "Let's focus on exploring the scientific phenomenon in the image. "
                    "What do you notice about what's happening?"
                )

                user_message_record = Message(
                    conversation_id=conversation.id,
                    role="user",
                    content=latest_user_message,
                    state=state,
                    evaluation_result="moderated",
                    matched_knowledge_components=None,
                    audio_data=user_audio_bytes,
                    audio_mime_type=user_audio_mime_type,
                    transcript=user_transcript,
                )
                db.add(user_message_record)

                assistant_message_record = Message(
                    conversation_id=conversation.id,
                    role="assistant",
                    content=safe_response,
                    state=state,
                    matched_knowledge_components=None,
                    next_concept=None,
                )
                db.add(assistant_message_record)

                conversation.updated_at = datetime.utcnow()
                db.commit()

                # Stream the safe response
                def generate():
                    yield f"data: {json.dumps({'type': 'token', 'content': safe_response})}\n\n"
                    yield f"data: {json.dumps({'type': 'done', 'response': safe_response, 'next_state': state})}\n\n"

                return Response(
                    stream_with_context(generate()),
                    mimetype="text/event-stream",
                    headers=SSE_HEADERS,
                )

        # ============================================================
        # Response Generation (生成阶段)
        # ============================================================
        # A. Knowledge Retrieval (检索阶段) - for EXPLANATION only
        matched_kg = None  # For explanation
        next_concept_for_prompting = (
            None  # For prompting question (initialized for all states)
        )
        matched_concept = None  # Matched concept from knowledge retrieval
        first_time_matched_concepts = []  # For concept bubbles (stream path)

        if current_state == "scienceqa":
            # Load knowledge base to get concept list
            knowledge_base = open("knowledge/kg.json", "r").read()
            knowledge_base = json.loads(knowledge_base)
            phenomenon_key = kg_key(phenomenon)
            concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
            concept_names = ordered_concept_names_subs_before_parent(concepts_dict)

            # Get matched concepts history for this conversation
            matched_concepts = matched_concepts_history[conversation.id]

            # A. Knowledge Retrieval: Match concept for EXPLANATION (relevant levels only)
            if child_question_level in SCIENCEQA_RELEVANT_DEPTH:
                kg = (
                    retrieval_future.result()
                    if retrieval_future is not None
                    else knowledge_retrieval(messages, phenomenon, conversation.id, db)
                )
                matched_kg = kg if kg else None  # Store for database and explanation
                print(
                    f"[Knowledge Retrieval] Matched component for explanation: {matched_kg if matched_kg else 'None'}"
                )

                # Parse matched concept and add to history if not already present
                if matched_kg and matched_kg != "":
                    try:
                        kg_list = (
                            json.loads(matched_kg)
                            if isinstance(matched_kg, str)
                            and matched_kg.startswith("[")
                            else json.loads(f'["{matched_kg}"]')
                            if isinstance(matched_kg, str)
                            else matched_kg
                        )
                        if isinstance(kg_list, list) and len(kg_list) > 0:
                            matched_concept_raw = kg_list[0]
                            matched_concept = normalize_matched_concept_key(
                                concepts_dict, matched_concept_raw
                            )
                            if (
                                matched_concept
                                and matched_concept not in matched_concepts
                            ):
                                matched_concepts.append(matched_concept)
                                first_time_matched_concepts.append(matched_concept)
                                print(
                                    f"[Concept Logic] Added to matched history: {matched_concept}"
                                )
                    except (json.JSONDecodeError, TypeError, AttributeError):
                        pass

                # Find next concept: lowest order concept that hasn't been matched
                next_concept_for_prompting = None
                for concept_name in concept_names:
                    if concept_name not in matched_concepts:
                        next_concept_for_prompting = concept_name
                        break

                # If all concepts have been matched, set flag and transition to close
                if next_concept_for_prompting is None:
                    print(
                        "[Concept Logic] All concepts matched! Staying in scienceqa with empty next_concept."
                    )
                    all_concepts_matched_flag[conversation_id] = True

                # Extract definition and explanation for embedding in prompt
                definition = ""
                explanation = ""
                explanation_method = ""

                if matched_kg and matched_kg != "":
                    definition, explanation = extract_kg_definition_and_explanation(
                        matched_kg, phenomenon
                    )
                    if definition and explanation:
                        explanation_method = f"Here are the matched knowledge component's definition: {definition} and explanation: {explanation}. Primary goal: directly answer or respond to what the child just said—their question, guess, or observation. Use this knowledge component as reference to support your answer; do not recite it verbatim. Keep focused on the matched component and avoid introducing other concepts (e.g., if introducing 'electrons', do not mention 'charge'). Response must be naturally flowing from the conversation history and within 30 words."
                    else:
                        explanation_method = SCIENCEQA_NO_KC_EXPLANATION_METHOD_RELEVANT
                else:
                    explanation_method = SCIENCEQA_NO_KC_EXPLANATION_METHOD_RELEVANT

            else:
                matched_kg = None  # No knowledge retrieval for irrelevant utterances
                # Find next concept first (needed for explanation_method hint)
                next_concept_for_prompting = None
                for concept_name in concept_names:
                    if concept_name not in matched_concepts:
                        next_concept_for_prompting = concept_name
                        break

                # If all concepts have been matched, transition to close
                if next_concept_for_prompting is None:
                    print(
                        "[Concept Logic] All concepts matched! Staying in scienceqa with empty next_concept."
                    )
                    all_concepts_matched_flag[conversation_id] = True

                explanation_method = SCIENCEQA_NO_KC_EXPLANATION_METHOD_IRRELEVANT

            state_prompt = fill_scienceqa_concept_placeholders(
                explanation_method,
                child_question_level=child_question_level,
                child_inquiry_specificity=child_inquiry_specificity,
                matched_concept=matched_concept,
                matched_concepts=matched_concepts,
                next_concept=next_concept_for_prompting,
                include_next_in_prompting=scienceqa_prompting_include_next_concept(
                    child_question_level, conv_scienceqa_history
                ),
                concept_names=concept_names,
            )
            print(
                f"[Concept Logic] Next concept: {next_concept_for_prompting}, Matched concepts: {matched_concepts}"
            )
            print("=" * 50)

        if not state_prompt:
            if current_state == "scienceqa" and not child_question_level:
                # Always use the scienceqa evaluator prompt for child-question level classification
                child_question_level, child_inquiry_specificity = (
                    classify_scienceqa_turn(
                        messages, phenomenon, conv_scienceqa_history
                    )
                )
            state_prompt = state_prompt_classification(
                current_state,
                child_question_level,
                conv_scienceqa_history,
                child_inquiry_specificity,
            )
            if not state_prompt:
                state_prompt = "Respond to the child's question."

        if current_state == "scienceqa" and child_question_level is not None:
            state_prompt = format_prompt(
                state_prompt,
                phenomenon,
                messages,
                child_question_level,
                first_time_matched_concepts,
                kc_matched=bool(matched_kg),
            )
        else:
            state_prompt = format_prompt(state_prompt, phenomenon, messages)

        scienceqa_eval_tag = format_scienceqa_eval_tag(
            child_question_level, child_inquiry_specificity
        )
        user_evaluation_result = scienceqa_eval_tag or eval_state or current_state

        if latest_user_message:
            user_message_record = Message(
                conversation_id=conversation.id,
                role="user",
                content=latest_user_message,
                state=state,
                evaluation_result=user_evaluation_result,
                matched_knowledge_components=matched_kg if matched_kg else None,
                audio_data=user_audio_bytes,
                audio_mime_type=user_audio_mime_type,
                transcript=user_transcript,
            )
            db.add(user_message_record)
            # Commit user message immediately so it's saved even if streaming fails
            try:
                db.commit()
                print(
                    f"Saved user message for conversation {conversation_id}: {latest_user_message[:50]}..."
                )
            except Exception as commit_error:
                db.rollback()
                print(f"Error committing user message: {commit_error}")
                raise

        conversation.image_path = image_path
        conversation.phenomenon = phenomenon
        conversation.updated_at = datetime.utcnow()
        if user_evaluation_result:
            conversation.evaluation_result = user_evaluation_result
        if current_state == "close" and not conversation.finished_at:
            conversation.finished_at = datetime.utcnow()
        if current_state == "close":
            state_history.pop(conversation_id, None)
            scienceqa_history.pop(conversation_id, None)
            matched_concepts_history.pop(conversation_id, None)
            scienceqa_turn_count.pop(conversation_id, None)
            all_concepts_matched_flag.pop(conversation_id, None)

        system_message = {"role": "system", "content": CURIO_SYSTEM_PROMPT}
        all_messages = (
            [system_message] + messages + [{"role": "user", "content": state_prompt}]
        )

        print_generation_prompt(
            all_messages,
            label="stream",
            conversation_id=conversation_id,
            current_state=current_state,
            child_question_level=child_question_level,
        )

        # Capture variables for use inside generate() function
        saved_scienceqa_eval_tag = scienceqa_eval_tag
        saved_matched_kg = matched_kg
        saved_next_concept_for_prompting = next_concept_for_prompting
        saved_first_time_matched = first_time_matched_concepts
        # The initial hypothesis line is fixed per phenomenon; skip the LLM for it
        fixed_line = (
            initial_hypothesis_line(phenomenon) if current_state == "discover" else None
        )

        ready_to_generate_s = time.time() - turn_started
        # Highlights only on the phenomenon's keywords (KC names + KG bold words)
        highlight_filter = HighlightFilter(phenomenon)

        def generate():
            full_content = ""
            first_token_s = None
            # Create a separate database session for saving the assistant message
            # This ensures the session is available even if the outer session is closed
            # Store conversation_id in a variable to avoid accessing detached conversation object
            saved_conversation_id = conversation_id
            db_session = SessionLocal()
            try:
                # Use streaming API (timeout fallback handled in stream_chat_tokens)
                tokens = (
                    [fixed_line] if fixed_line else stream_chat_tokens(all_messages)
                )
                for token in tokens:
                    if first_token_s is None:
                        first_token_s = time.time() - turn_started
                    full_content += token
                    # A bolded phrase is held back until it is complete
                    shown = highlight_filter.feed(token)
                    if shown:
                        yield f"data: {json.dumps({'type': 'token', 'content': shown})}\n\n"
                shown = highlight_filter.flush()
                if shown:
                    yield f"data: {json.dumps({'type': 'token', 'content': shown})}\n\n"

                # One line per turn so slow turns can be traced in the deployed logs
                print(
                    f"[Timing] {saved_conversation_id} state={current_state}: "
                    f"ready to generate {ready_to_generate_s:.2f}s, "
                    f"first token {first_token_s or 0:.2f}s, "
                    f"stream done {time.time() - turn_started:.2f}s",
                    flush=True,
                )

                if not full_content.strip():
                    # Send an error event (not an empty 'done') so the client retries.
                    raise RuntimeError("Model returned an empty response")

                # Print next concept used for this response (if in scienceqa state)
                if current_state == "scienceqa":
                    print(
                        f"[Response Generated] Next concept used for prompting question: {saved_next_concept_for_prompting if saved_next_concept_for_prompting else 'None (all concepts used)'}"
                    )

                # Fix bold formatting for scienceqa responses
                if current_state == "scienceqa":
                    full_content = fix_scienceqa_bold_formatting(full_content)
                full_content = filter_highlights(full_content, phenomenon)

                # Determine assistant evaluation result (only in scienceqa phase)
                assistant_evaluation_result = None
                if current_state == "scienceqa" and saved_scienceqa_eval_tag:
                    assistant_evaluation_result = saved_scienceqa_eval_tag

                # Save to database using separate session
                # Use saved_conversation_id string instead of conversation.id to avoid detached instance error
                assistant_message_record = Message(
                    conversation_id=saved_conversation_id,
                    role="assistant",
                    content=full_content,
                    state=current_state,
                    evaluation_result=assistant_evaluation_result,
                    matched_knowledge_components=saved_matched_kg
                    if saved_matched_kg
                    else None,
                    next_concept=saved_next_concept_for_prompting
                    if saved_next_concept_for_prompting
                    else None,
                )
                db_session.add(assistant_message_record)
                # Commit assistant message (user message already committed above)
                try:
                    db_session.commit()
                    print(
                        f"Saved assistant message for conversation {saved_conversation_id}"
                    )
                except Exception as commit_error:
                    db_session.rollback()
                    print(
                        f"Error committing assistant message for conversation {saved_conversation_id}: {commit_error}"
                    )
                    import traceback

                    print(traceback.format_exc())
                    raise

                # Send final message (include first_time_matched_concepts for concept bubbles)
                yield f"data: {json.dumps({'type': 'done', 'response': full_content, 'next_state': current_state, 'first_time_matched_concepts': saved_first_time_matched})}\n\n"
            except Exception as e:
                db_session.rollback()
                print(f"Streaming error: {e}")
                import traceback

                print(traceback.format_exc())
                yield f"data: {json.dumps({'type': 'error', 'error': str(e)})}\n\n"
            finally:
                db_session.close()

        return Response(
            stream_with_context(generate()),
            mimetype="text/event-stream",
            headers=SSE_HEADERS,
        )

    except Exception as e:
        db.rollback()
        print(f"Chat completion stream error: {e}")
        error_message = str(e)

        def error_generate():
            yield f"data: {json.dumps({'type': 'error', 'error': error_message})}\n\n"

        return Response(
            stream_with_context(error_generate()),
            mimetype="text/event-stream",
            headers=SSE_HEADERS,
        )
    finally:
        if db:
            db.close()


@app.route("/api/conversations", methods=["GET"])
def get_conversations():
    """Get all conversations for a session or authenticated user"""
    db = SessionLocal()
    try:
        # Try to get user info from JWT first
        user_info = get_user_from_request(request)
        session_id = request.args.get("session_id")
        # Optional: only conversations from one app version (qa / teacher), so the
        # two chat versions never pick up each other's history
        version = request.args.get("version")
        if version is not None and version not in CHAT_VERSIONS:
            return jsonify(
                {"error": f"version must be one of {list(CHAT_VERSIONS)}"}
            ), 400

        query = db.query(Conversation)
        if version is not None:
            query = query.filter(Conversation.version == version)
            # After "Restart" on the map, earlier chats aren't picked up again
            cutoff = _reset_cutoff(db, user_info, session_id, version)
            if cutoff:
                query = query.filter(Conversation.created_at > cutoff)

        if user_info and user_info.get("userId"):
            user_id = user_info["userId"]
            print(f"Looking for conversations with user_id: {user_id}")
            conversations = (
                query.filter(Conversation.user_id == user_id)
                .order_by(Conversation.updated_at.desc())
                .all()
            )
            print(f"Found {len(conversations)} conversations for user_id: {user_id}")
        else:
            if not session_id:
                return jsonify(
                    {"error": "session_id is required or user must be authenticated"}
                ), 400

            print(f"Looking for conversations with session_id: {session_id}")
            conversations = (
                query.filter(Conversation.session_id == session_id)
                .order_by(Conversation.updated_at.desc())
                .all()
            )
            print(
                f"Found {len(conversations)} conversations for session_id: {session_id}"
            )

        result = []
        for conv in conversations:
            result.append(
                {
                    "id": conv.id,
                    "session_id": conv.session_id,
                    "user_id": conv.user_id,
                    "user_email": conv.user_email,
                    "username": conv.username,
                    "image_path": conv.image_path,
                    "phenomenon": conv.phenomenon,
                    "version": conv.version,
                    "started_at": conv.started_at.isoformat()
                    if conv.started_at
                    else None,
                    "finished_at": conv.finished_at.isoformat()
                    if conv.finished_at
                    else None,
                    "updated_at": conv.updated_at.isoformat()
                    if conv.updated_at
                    else None,
                    "message_count": len(conv.messages),
                }
            )

        return jsonify({"conversations": result}), 200

    except Exception as e:
        print(f"Error getting conversations: {e}")
        import traceback

        traceback.print_exc()
        return jsonify({"error": "Failed to get conversations"}), 500
    finally:
        db.close()


def _progress_owner_filter(query, model, user_info, session_id):
    """Scope a progress query to the logged-in user, else to the browser session."""
    if user_info and user_info.get("userId"):
        return query.filter(model.user_id == user_info["userId"])
    return query.filter(model.session_id == session_id)


def _reset_cutoff(db, user_info, session_id, version):
    """When this user (else browser session) last clicked "Restart" in this version."""
    query = db.query(func.max(ProgressReset.reset_at)).filter(
        ProgressReset.version == version
    )
    return _progress_owner_filter(query, ProgressReset, user_info, session_id).scalar()


@app.route("/api/progress", methods=["GET"])
def get_progress():
    """
    Per-area progress for the map and room-selection pages, for one app version.

    Question-asking version (default) and teacher version (?version=teacher): a
    phenomenon counts as explored once at least one message has been sent in it
    in that version. Direct-instruction versions
    (?version=direct, ?version=teacher-di): once the last bullet of the
    explanation has been reached in that version. An area is completed
    (dimmed on the map) once the child has clicked "Finish Exploring" for it in
    that version. Only what happened after the latest "Restart" counts.
    """
    db = SessionLocal()
    try:
        user_info = get_user_from_request(request)
        session_id = request.args.get("session_id")
        version = request.args.get("version") or DEFAULT_VERSION
        if version not in VERSIONS:
            return jsonify({"error": f"version must be one of {list(VERSIONS)}"}), 400
        if not (user_info and user_info.get("userId")) and not session_id:
            return jsonify(
                {"error": "session_id is required or user must be authenticated"}
            ), 400

        if version in EXPLANATION_VERSIONS:
            explored_query = db.query(ExplanationEvent.phenomenon).filter(
                ExplanationEvent.action == "complete",
                ExplanationEvent.version == version,
            )
            explored_query = _progress_owner_filter(
                explored_query, ExplanationEvent, user_info, session_id
            )
        else:
            explored_query = (
                db.query(Conversation.phenomenon)
                .join(Message)
                .filter(Message.role == "user", Conversation.version == version)
            )
            explored_query = _progress_owner_filter(
                explored_query, Conversation, user_info, session_id
            )
        finished_query = db.query(AreaCompletion.area).filter(
            AreaCompletion.version == version
        )
        finished_query = _progress_owner_filter(
            finished_query, AreaCompletion, user_info, session_id
        )
        cutoff = _reset_cutoff(db, user_info, session_id, version)
        if cutoff:
            explored_time = (
                ExplanationEvent.created_at
                if version in EXPLANATION_VERSIONS
                else Message.created_at
            )
            explored_query = explored_query.filter(explored_time > cutoff)
            finished_query = finished_query.filter(AreaCompletion.finished_at > cutoff)

        explored = {phenomenon for (phenomenon,) in explored_query.distinct()}
        finished = {area for (area,) in finished_query.distinct()}

        areas = {}
        for area in AREAS:
            area_phenomena = [
                pid for pid, info in PHENOMENA.items() if info["area"] == area
            ]
            area_explored = [pid for pid in area_phenomena if pid in explored]
            areas[area] = {
                "explored": area_explored,
                "completed": area in finished,
            }

        return jsonify({"version": version, "areas": areas}), 200

    except Exception as e:
        print(f"Error getting progress: {e}")
        return jsonify({"error": "Failed to get progress"}), 500
    finally:
        db.close()


@app.route("/api/progress/finish", methods=["POST"])
def finish_area():
    """Record a "Finish Exploring" click; the area then shows as completed on the map."""
    db = SessionLocal()
    try:
        user_info = get_user_from_request(request)
        data = request.get_json(silent=True) or {}
        area = data.get("area")
        session_id = data.get("session_id")
        version = data.get("version") or DEFAULT_VERSION

        if area not in AREAS:
            return jsonify({"error": f"area must be one of {list(AREAS)}"}), 400
        if version not in VERSIONS:
            return jsonify({"error": f"version must be one of {list(VERSIONS)}"}), 400
        if not session_id:
            return jsonify({"error": "session_id is required"}), 400

        completion = AreaCompletion(
            session_id=session_id,
            user_id=user_info.get("userId") if user_info else None,
            area=area,
            version=version,
            finished_at=datetime.utcnow(),
        )
        db.add(completion)
        db.commit()
        return jsonify(
            {
                "area": area,
                "version": version,
                "finished_at": completion.finished_at.isoformat(),
            }
        ), 201

    except Exception as e:
        db.rollback()
        print(f"Error finishing area: {e}")
        return jsonify({"error": "Failed to finish area"}), 500
    finally:
        db.close()


@app.route("/api/progress/reset", methods=["POST"])
def reset_progress():
    """
    A "Restart" click on the map: this version's progress starts over for the
    logged-in user (else the browser session). Nothing is deleted; earlier rows
    just stop counting for progress and for chats to resume.
    """
    db = SessionLocal()
    try:
        user_info = get_user_from_request(request)
        data = request.get_json(silent=True) or {}
        session_id = data.get("session_id")
        version = data.get("version") or DEFAULT_VERSION

        if version not in VERSIONS:
            return jsonify({"error": f"version must be one of {list(VERSIONS)}"}), 400
        if not session_id:
            return jsonify({"error": "session_id is required"}), 400

        reset = ProgressReset(
            session_id=session_id,
            user_id=user_info.get("userId") if user_info else None,
            version=version,
            reset_at=datetime.utcnow(),
        )
        db.add(reset)
        db.commit()
        return jsonify(
            {"version": version, "reset_at": reset.reset_at.isoformat()}
        ), 201

    except Exception as e:
        db.rollback()
        print(f"Error resetting progress: {e}")
        return jsonify({"error": "Failed to reset progress"}), 500
    finally:
        db.close()


# Sign-in session cookie the AWS load balancer sets after the lab login (sharded
# into -0, -1, ... when large); the default name unless the ingress renames it
ALB_SESSION_COOKIE = os.getenv("ALB_SESSION_COOKIE", "AWSELBAuthSessionCookie")
# The lab's Authentik logout, the same page as "Log out" in Authentik's own menu.
# Works with Authentik's default settings: ends the lab session (every lab app in
# this browser), then shows the lab's login page.
LAB_LOGOUT_URL = os.getenv(
    "LAB_LOGOUT_URL",
    "https://auth.apps.learningmedialab.org/flows/-/default/invalidation/",
)


@app.route("/api/auth/sign-out", methods=["POST"])
def sign_out():
    """
    Sign the child out after Finish Exploring, so the next session (theirs or the
    next child's) starts at the lab's login page. Two sessions keep them signed in,
    and each would sign them straight back in on its own:
      - the load balancer's session cookie, expired here;
      - the lab's Authentik session, ended by the browser visiting LAB_LOGOUT_URL
        (returned as `redirect`).
    `redirect` is null without a sign-in (e.g. local dev), so nobody is sent away.
    """
    signed_in = get_user_from_request(request) is not None
    redirect_url = LAB_LOGOUT_URL if signed_in else None

    response = jsonify({"redirect": redirect_url})
    cookies = {f"{ALB_SESSION_COOKIE}-{i}" for i in range(4)}
    cookies.update(
        name for name in request.cookies if name.startswith(ALB_SESSION_COOKIE)
    )
    for name in sorted(cookies):
        response.delete_cookie(name, path="/", secure=True, httponly=True)
    return response


# Direct-instruction version: Nova's explanation of each phenomenon, one bullet
# per knowledge component ("Full Explanations" tab of the "knowledge graph by
# phenomenon" doc), keyed like kg.json. The doc's bold keywords are kept as **...**;
# the frontend highlights them and strips the markers for speech.
with open("knowledge/explanations.json", "r", encoding="utf-8") as f:
    EXPLANATIONS = json.load(f)

EXPLANATION_ACTIONS = ("listen", "next", "back", "replay", "complete", "exit")


@app.route("/api/explanations/<phenomenon>", methods=["GET"])
def get_explanation(phenomenon):
    """Bullets Nova narrates for a phenomenon in the direct-instruction version."""
    if phenomenon not in PHENOMENA:
        return jsonify({"error": "Unknown phenomenon"}), 404
    return jsonify(
        {"phenomenon": phenomenon, "bullets": EXPLANATIONS[kg_key(phenomenon)]}
    ), 200


@app.route("/api/explanations/<phenomenon>/events", methods=["POST"])
def log_explanation_event(phenomenon):
    """Log one step through an explanation (see ExplanationEvent)."""
    if phenomenon not in PHENOMENA:
        return jsonify({"error": "Unknown phenomenon"}), 404
    db = SessionLocal()
    try:
        user_info = get_user_from_request(request)
        data = request.get_json(silent=True) or {}
        session_id = data.get("session_id")
        action = data.get("action")
        step = data.get("step")
        version = data.get("version") or "direct"

        if not session_id:
            return jsonify({"error": "session_id is required"}), 400
        if version not in EXPLANATION_VERSIONS:
            return jsonify(
                {"error": f"version must be one of {list(EXPLANATION_VERSIONS)}"}
            ), 400
        if action not in EXPLANATION_ACTIONS:
            return jsonify(
                {"error": f"action must be one of {list(EXPLANATION_ACTIONS)}"}
            ), 400
        bullets = EXPLANATIONS[kg_key(phenomenon)]
        if step is not None and not (
            isinstance(step, int) and 0 <= step < len(bullets)
        ):
            return jsonify({"error": f"step must be 0-{len(bullets) - 1}"}), 400

        event = ExplanationEvent(
            session_id=session_id,
            user_id=user_info.get("userId") if user_info else None,
            area=PHENOMENA[phenomenon]["area"],
            phenomenon=phenomenon,
            version=version,
            action=action,
            step=step,
            concept=bullets[step]["concept"] if step is not None else None,
            created_at=datetime.utcnow(),
        )
        db.add(event)
        db.commit()
        return jsonify({"logged": action, "step": step}), 201

    except Exception as e:
        db.rollback()
        print(f"Error logging explanation event: {e}")
        return jsonify({"error": "Failed to log explanation event"}), 500
    finally:
        db.close()


def get_conversation_history_for_chat(conversation_id, db_session, phenomenon):
    """
    Reconstruct conversation history from database for use in chat_completion.
    Returns (state_history_list, scienceqa_history_list, matched_concepts_list).
    """
    state_history_list = []
    scienceqa_history_list = []
    matched_concepts_list = []

    knowledge_base = open("knowledge/kg.json", "r").read()
    knowledge_base = json.loads(knowledge_base)
    phenomenon_key = kg_key(phenomenon)
    concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})

    messages = (
        db_session.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
        .all()
    )

    for msg in messages:
        if msg.role == "assistant" and msg.state:
            if not state_history_list or state_history_list[-1] != msg.state:
                state_history_list.append(msg.state)

        if msg.role == "user" and msg.evaluation_result:
            level, specificity = parse_scienceqa_eval_tag(msg.evaluation_result)
            if level:
                scienceqa_history_list.append(
                    format_scienceqa_eval_tag(level, specificity)
                )

        if (
            msg.role == "assistant"
            and msg.state == "scienceqa"
            and msg.matched_knowledge_components
        ):
            try:
                matched_kg = msg.matched_knowledge_components
                kg_list = (
                    json.loads(matched_kg)
                    if isinstance(matched_kg, str) and matched_kg.startswith("[")
                    else json.loads(f'["{matched_kg}"]')
                    if isinstance(matched_kg, str)
                    else matched_kg
                )
                if isinstance(kg_list, list) and len(kg_list) > 0:
                    matched_concept_raw = kg_list[0]
                    cn = normalize_matched_concept_key(
                        concepts_dict, matched_concept_raw
                    )
                    if cn and cn not in matched_concepts_list:
                        matched_concepts_list.append(cn)
            except (json.JSONDecodeError, TypeError, AttributeError):
                pass

    return state_history_list, scienceqa_history_list, matched_concepts_list


@app.route("/api/conversations/<conversation_id>/messages", methods=["GET"])
def get_conversation_messages(conversation_id):
    """Get all messages for a conversation"""
    db = SessionLocal()
    try:
        conversation = db.get(Conversation, conversation_id)
        if not conversation:
            return jsonify({"error": "Conversation not found"}), 404

        messages = (
            db.query(Message)
            .filter(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.asc())
            .all()
        )

        result = []
        for msg in messages:
            result.append(
                {
                    "role": msg.role,
                    "content": msg.content,
                    "state": msg.state,
                    "evaluation_result": msg.evaluation_result,
                    "created_at": msg.created_at.isoformat()
                    if msg.created_at
                    else None,
                }
            )

        loaded_state_history, loaded_scienceqa_history, loaded_matched_concepts = (
            get_conversation_history_for_chat(
                conversation_id, db, conversation.phenomenon
            )
        )

        state_history[conversation_id] = loaded_state_history
        scienceqa_history[conversation_id] = loaded_scienceqa_history
        matched_concepts_history[conversation_id] = loaded_matched_concepts

        scienceqa_turn_count[conversation_id] = loaded_state_history.count("scienceqa")

        knowledge_base = open("knowledge/kg.json", "r").read()
        knowledge_base = json.loads(knowledge_base)
        phenomenon_key = kg_key(conversation.phenomenon)
        concepts_dict = knowledge_base.get(phenomenon_key, {}).get("concepts", {})
        concept_names = ordered_concept_names_subs_before_parent(concepts_dict)

        all_concepts_matched_flag[conversation_id] = (
            len(loaded_matched_concepts) >= len(concept_names)
            if concept_names
            else False
        )

        return jsonify(
            {
                "conversation_id": conversation_id,
                "session_id": conversation.session_id,
                "image_path": conversation.image_path,
                "phenomenon": conversation.phenomenon,
                "messages": result,
                "state_history": loaded_state_history,
                "scienceqa_history": loaded_scienceqa_history,
                "matched_concepts": loaded_matched_concepts,
            }
        ), 200

    except Exception as e:
        print(f"Error getting messages: {e}")
        return jsonify({"error": "Failed to get messages"}), 500
    finally:
        db.close()


@app.route("/api/conversations", methods=["POST"])
def create_conversation():
    """Create a new conversation"""
    db = SessionLocal()
    try:
        # Extract user info from JWT (if available)
        user_info = get_user_from_request(request)

        data = request.get_json()
        conversation_id = data.get("id") or str(uuid.uuid4())
        session_id = data.get("session_id")
        image_path = data.get("image_path", "")

        if not session_id:
            return jsonify({"error": "session_id is required"}), 400

        # Check if conversation already exists - use query instead of db.get() to avoid cache issues
        existing = (
            db.query(Conversation).filter(Conversation.id == conversation_id).first()
        )
        if existing:
            return jsonify(
                {
                    "id": existing.id,
                    "session_id": existing.session_id,
                    "image_path": existing.image_path,
                    "phenomenon": existing.phenomenon,
                    "created_at": existing.started_at.isoformat()
                    if existing.started_at
                    else None,
                }
            ), 200

        phenomenon = resolve_phenomenon(data.get("phenomenon"), image_path)

        # Prepare user info for database (optional, only if token is present)
        user_groups_json = None
        if user_info and user_info.get("groups"):
            try:
                user_groups_json = json.dumps(user_info["groups"])
            except (TypeError, ValueError):
                user_groups_json = None

        conversation = Conversation(
            id=conversation_id,
            session_id=session_id,
            image_path=image_path,
            phenomenon=phenomenon,
            version=_chat_version(data.get("version")),
            user_id=user_info.get("userId") if user_info else None,
            user_email=user_info.get("email") if user_info else None,
            username=user_info.get("username") if user_info else None,
            user_groups=user_groups_json,
            started_at=datetime.utcnow(),
        )
        db.add(conversation)
        db.flush()  # Flush to ensure the conversation is in the database
        db.commit()
        db.refresh(conversation)  # Refresh to ensure we have the latest state

        return jsonify(
            {
                "id": conversation.id,
                "session_id": conversation.session_id,
                "image_path": conversation.image_path,
                "phenomenon": conversation.phenomenon,
                "created_at": conversation.started_at.isoformat()
                if conversation.started_at
                else None,
            }
        ), 201

    except Exception as e:
        db.rollback()
        print(f"Error creating conversation: {e}")
        import traceback

        print(traceback.print_exc())
        return jsonify({"error": "Failed to create conversation"}), 500
    finally:
        db.close()


@app.route("/api/conversations/<conversation_id>/messages", methods=["POST"])
def create_message(conversation_id):
    """Create a new message in a conversation"""
    db = SessionLocal()
    try:
        # Use query instead of db.get() to explicitly query the database and avoid cache issues
        conversation = (
            db.query(Conversation).filter(Conversation.id == conversation_id).first()
        )
        if not conversation:
            return jsonify({"error": "Conversation not found"}), 404

        data = request.get_json()
        role = data.get("role")
        content = data.get("content")
        state = data.get("state", "greet")

        if not role or not content:
            return jsonify({"error": "role and content are required"}), 400

        message = Message(
            conversation_id=conversation_id,
            role=role,
            content=content,
            state=state,
        )
        db.add(message)
        db.commit()

        return jsonify(
            {
                "id": message.id,
                "role": message.role,
                "content": message.content,
                "state": message.state,
                "created_at": message.created_at.isoformat()
                if message.created_at
                else None,
            }
        ), 201

    except Exception as e:
        db.rollback()
        print(f"Error creating message: {e}")
        import traceback

        print(traceback.format_exc())
        return jsonify({"error": "Failed to create message"}), 500
    finally:
        db.close()


@app.route("/api/conversations/<conversation_id>", methods=["GET"])
def get_conversation(conversation_id):
    """Get a specific conversation with its latest state"""
    db = SessionLocal()
    try:
        conversation = db.get(Conversation, conversation_id)
        if not conversation:
            return jsonify({"error": "Conversation not found"}), 404

        # Get the last message to determine current state
        last_message = (
            db.query(Message)
            .filter(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc())
            .first()
        )

        current_state = last_message.state if last_message else "greet"

        return jsonify(
            {
                "id": conversation.id,
                "session_id": conversation.session_id,
                "image_path": conversation.image_path,
                "phenomenon": conversation.phenomenon,
                "current_state": current_state,
                "started_at": conversation.started_at.isoformat()
                if conversation.started_at
                else None,
                "finished_at": conversation.finished_at.isoformat()
                if conversation.finished_at
                else None,
                "updated_at": conversation.updated_at.isoformat()
                if conversation.updated_at
                else None,
            }
        ), 200

    except Exception as e:
        print(f"Error getting conversation: {e}")
        return jsonify({"error": "Failed to get conversation"}), 500
    finally:
        db.close()


# Audio for Nova's scripted lines (map/area intros, direct-instruction bullets),
# which are the same for every child. Chat replies are never cached.
SPEECH_CACHE_MAX = 256
speech_cache = OrderedDict()
speech_cache_lock = threading.Lock()


@app.route("/api/speech", methods=["POST"])
def generate_speech():
    """Generate speech audio using OpenAI TTS"""
    try:
        # Calculate latency from conversation start to audio generation
        session_id = request.remote_addr
        end_time = time.time()

        if session_id in conversation_start_times:
            total_latency = end_time - conversation_start_times[session_id]
            print(
                f"🎯 Total latency (user message → audio response): {total_latency:.2f} seconds"
            )
            # Clean up the stored start time
            del conversation_start_times[session_id]
        else:
            print("⚠️  No start time found for session, cannot calculate latency")

        # Validate request content type
        if not request.is_json:
            return jsonify({"error": "Content-Type must be application/json"}), 400

        data = request.get_json()
        if not data:
            return jsonify({"error": "Invalid JSON in request body"}), 400

        text = data.get("text", "")
        if not text or not isinstance(text, str):
            return jsonify({"error": "No text provided or text is not a string"}), 400

        # Trim and validate text is not empty after trimming
        text = text.strip()
        if not text:
            return jsonify({"error": "Text is empty after trimming"}), 400

        # Clean markdown formatting from text for TTS
        # This removes ** markers that can cause TTS to break
        # The original text with markdown is preserved in the database/display
        cleaned_text = clean_text_for_speech(text)

        # Scripted lines opt in with {"cache": true}
        use_cache = data.get("cache") is True
        if use_cache:
            with speech_cache_lock:
                cached = speech_cache.get(cleaned_text)
                if cached is not None:
                    speech_cache.move_to_end(cleaned_text)
            if cached is not None:
                return (
                    cached,
                    200,
                    {
                        "Content-Type": "audio/mpeg",
                        "Content-Disposition": "attachment; filename=speech.mp3",
                    },
                )

        # Generate speech using OpenAI TTS.
        # `instructions` (tone/vibe) is supported by gpt-4o-mini-tts. It is passed
        # via extra_body so it works across openai SDK versions (older SDKs don't
        # expose it as a typed kwarg, but the REST API accepts it in the body).
        response = tts_client.audio.speech.create(
            model=OPENAI_TTS_MODEL,
            voice=OPENAI_TTS_VOICE,
            input=cleaned_text,
            response_format="mp3",
            extra_body={"instructions": OPENAI_TTS_INSTRUCTIONS},
        )

        if use_cache:
            with speech_cache_lock:
                speech_cache[cleaned_text] = response.content
                speech_cache.move_to_end(cleaned_text)
                while len(speech_cache) > SPEECH_CACHE_MAX:
                    speech_cache.popitem(last=False)

        # Return the audio data
        return (
            response.content,
            200,
            {
                "Content-Type": "audio/mpeg",
                "Content-Disposition": "attachment; filename=speech.mp3",
            },
        )

    except Exception as e:
        print(f"Speech generation error: {e}")
        return jsonify({"error": "Speech generation failed"}), 500


# Register database viewer blueprint
from database_viewer import db_viewer, init_db_viewer  # noqa: E402

init_db_viewer(SessionLocal, Conversation, Message)
app.register_blueprint(db_viewer)

if __name__ == "__main__":
    port = int(os.getenv("PORT", 5001))  # Default 5001 for local dev
    debug = os.getenv("FLASK_ENV", "development") == "development"
    # threaded=True lets the frontend fire per-sentence /api/speech requests while
    # the /api/chat/stream SSE connection is still open (see progressive-reveal /
    # streamed-voice flow). Without it, a single worker would deadlock.
    # NOTE: in production run under gunicorn/uwsgi with multiple threads/workers.
    app.run(debug=debug, host="0.0.0.0", port=port, threaded=True)
