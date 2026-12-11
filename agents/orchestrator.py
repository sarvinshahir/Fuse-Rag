"""The agent loop: ask the model, run the tools it asks for, repeat, answer."""
import json
import re

import clients
import settings
from agents.executor import ToolExecutor
from agents.prompts import NO_ANSWER_MESSAGE, system_prompt
from agents.tools import AGENT_TOOLS
from retrieval.intent import is_small_talk


def build_messages(query_text, folder_path, selected_file, history):
    messages = [{"role": "system", "content": system_prompt(folder_path, selected_file)}]
    for m in history[-8:]:
        if m.role in ("user", "assistant") and m.content:
            messages.append({"role": m.role, "content": m.content})
    messages.append({"role": "user", "content": query_text})
    return messages


def tool_choice_for(round_number, small_talk):
    if round_number == settings.AGENT_MAX_ROUNDS:
        return "none"                    # out of rounds: answer with what you have
    if round_number == 0 and not small_talk:
        return "required"                # a real question always gets at least one search
    return "auto"


def agent_answer(query_text, folder_path=None, selected_file=None, history=None):
    history = history or []
    executor = ToolExecutor(query_text, folder_path, selected_file)
    messages = build_messages(query_text, folder_path, selected_file, history)
    small_talk = is_small_talk(query_text)

    answer = None
    for round_number in range(settings.AGENT_MAX_ROUNDS + 1):
        response = clients.get_openai().chat.completions.create(
            model=settings.ANSWER_MODEL,
            messages=messages,
            tools=AGENT_TOOLS,
            tool_choice=tool_choice_for(round_number, small_talk),
            temperature=0
        )
        message = response.choices[0].message
        tool_calls = getattr(message, "tool_calls", None) or []
        if not tool_calls:
            answer = message.content or ""
            break
        messages.append({
            "role": "assistant",
            "content": message.content or "",
            "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in tool_calls
            ],
        })
        for c in tool_calls:
            try:
                result = executor.run(c.function.name, json.loads(c.function.arguments or "{}"))
            except Exception as e:
                result = f"The tool failed: {e}"
            messages.append({"role": "tool", "tool_call_id": c.id, "content": result})

    if not answer:
        answer = NO_ANSWER_MESSAGE

    # Show only the sources the answer actually cites (all of them if it cites none).
    cited = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
    shown_sources = [s for s in executor.sources if s["index"] in cited] or executor.sources
    for chunk in executor.retrieved_chunks:
        chunk["cited"] = chunk["rank"] in cited

    return {
        "answer": answer,
        "sources": shown_sources,
        "rewritten_query": " | ".join(executor.queries) if executor.queries else query_text,
        "retrieved_chunks": executor.retrieved_chunks,
        "model": f"{settings.ANSWER_MODEL} (agent)"
    }
