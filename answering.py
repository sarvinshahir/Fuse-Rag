"""Decides how a question gets answered: the agent, or classic RAG."""
from agents.orchestrator import agent_answer
from retrieval.classic import classic_answer
from retrieval.intent import is_overview_question


def generate_answer(query_text, folder_path=None, selected_file=None, history=None):
    history = history or []
    # The UI sends the question being asked as the last history item too.
    if history and history[-1].role == "user" and history[-1].content.strip() in query_text:
        history = history[:-1]

    # "Summarise this file" with a file selected keeps the whole-file overview.
    if selected_file and is_overview_question(query_text):
        return classic_answer(query_text, folder_path, selected_file, history)
    try:
        return agent_answer(query_text, folder_path, selected_file, history)
    except Exception as e:
        # If the agent cannot run (for example an API error), fall back to the
        # simple search-then-answer method rather than failing the request.
        print(f"Agent failed, using classic answer: {e!r}")
        return classic_answer(query_text, folder_path, selected_file, history)
