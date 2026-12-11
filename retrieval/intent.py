"""Cheap, rule-based reading of what kind of message this is. No model calls."""
import re

SMALL_TALK = re.compile(
    r"^\s*(hi|hello|hey|hey there|hi there|good (morning|afternoon|evening)|thanks|thank you|thanks a lot|"
    r"thx|ty|ok|okay|great|cool|nice|perfect|awesome|got it|sounds good|bye|goodbye|see you|"
    r"how are you|who are you|what can you do|what do you do)[\s!.?,]*$",
    re.IGNORECASE,
)

OVERVIEW_PHRASES = [
    "what's in this file", "what is in this file", "whats in this file",
    "summarize this file", "summarize this", "what does this file contain",
    "overview of this file", "what are the sheets", "explain this file",
    "what is this file about", "give me an overview", "what info is here",
    "what information is here", "contents of this file", "what is in here",
    "what's in here", "whats in here", "tell me about this file",
    "describe this file", "what does this contain"
]

LOCATION_WORDS = (
    "where", "path", "folder", "located", "location", "which file", "what file",
    "find the file", "find the document", "directory", "saved", "stored",
)


def is_small_talk(message):
    return bool(SMALL_TALK.match(message or ""))


def is_search_query(message):
    """Everything is treated as a question about the documents unless it is
    plainly a greeting or a thank-you. (This used to ask the language model to
    decide, and it sometimes filed real questions under small talk, which
    produced chatty replies with no document search behind them.)"""
    return not is_small_talk(message)


def is_overview_question(question):
    q = question.lower().strip()
    return any(phrase in q for phrase in OVERVIEW_PHRASES)


def is_location_question(question):
    q = question.lower()
    return any(word in q for word in LOCATION_WORDS)
