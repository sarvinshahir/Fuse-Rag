"""Prompts for the classic search-then-answer method."""
from datetime import datetime

NO_RESULTS_MESSAGE = (
    "I couldn't find information about that in the selected documents. "
    "You may want to try a different folder or rephrase your question."
)


def rewrite_prompt(history_text, question):
    return f"Given this conversation history, rewrite the latest question as a complete standalone search query that includes all necessary context.\n\nConversation:\n{history_text}\nLatest question: {question}\n\nRewritten query (just the query, nothing else):"


def small_talk_prompt(message):
    return (
        "You are the Fuse Power Management knowledge assistant. You answer questions by searching "
        "the company's documents. Reply to this greeting or thank-you in one short friendly sentence, "
        "and if it fits, invite a question about Fuse documents. Do not ask personal follow-up "
        f"questions and do not guess at facts. Message: {message}"
    )


def overview_instruction(selected_file):
    return f"""You are an AI assistant for Fuse Power Management.
The user has selected the file "{selected_file}" and wants an overview of its contents.
Based on ALL the context provided below (which contains chunks from the entire file), provide a comprehensive summary including:
- What the file is about
- Key sections or sheets
- Important data, numbers, or findings
- How the information is structured

Do not say you could not find information — summarize everything you can see in the context.
Do not cite source numbers for overview questions — just give a clear structured summary."""


def answer_instruction():
    return f"""You are an AI assistant for Fuse Power Management.
Today's date is {datetime.utcnow().strftime("%B %d, %Y")}. Use it for questions about "last", "latest", "next" or "upcoming".
Answer the question based on the context provided below.
Extract and summarize any relevant information you find, even if it is partial.
If the answer is not in the context, say you couldn't find it in the selected documents and suggest trying a different folder.
Always cite which source number(s) you used.
Each source starts with its Location: the folder path and file name, and the page or slide when known.
When the user asks where something is, or asks for a path, folder or file, give the Location exactly as written.
If a list of matching folders and files is provided, use it for those questions too.
Respond in a natural, helpful tone."""


def final_prompt(instruction, path_matches, context, question):
    return f"""{instruction}
{path_matches}
Context:
{context}

Question: {question}

Answer:"""
