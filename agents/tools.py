"""The tools offered to the model (OpenAI function-calling format).

These are descriptions only. What each tool does is in executor.py.
"""

SEARCH_DOCUMENTS = "search_documents"
FIND_FILES = "find_files"
READ_FILE = "read_file"

AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": SEARCH_DOCUMENTS,
            "description": (
                "Search the text inside Fuse Power Management's documents (reports, proposals, meeting minutes, "
                "slide decks, spreadsheets). Returns the best matching passages, each with a source number and "
                "its location. Call it again with different wording, or narrowed to a folder or file, if the "
                "first results do not answer the question."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "What to look for, as a full descriptive phrase. Include names, places and topics from the conversation."},
                    "folder": {"type": "string", "description": "Optional. Limit the search to this folder (a path or folder name seen in earlier results)."},
                    "file_name": {"type": "string", "description": "Optional. Limit the search to this one file."},
                    "kind": {"type": "string", "enum": ["any", "documents", "spreadsheets"], "description": "Optional. 'documents' skips spreadsheets and data tables; 'spreadsheets' searches only those."},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": FIND_FILES,
            "description": "Find folders and files by NAME. Use for 'where is', 'which folder', 'what is the path' questions, or to locate a file or folder before searching inside it.",
            "parameters": {
                "type": "object",
                "properties": {"words": {"type": "string", "description": "Words expected in the folder or file name."}},
                "required": ["words"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": READ_FILE,
            "description": "Read a file from its beginning, in order. Use to summarise or describe one specific file.",
            "parameters": {
                "type": "object",
                "properties": {"file_name": {"type": "string", "description": "The file's name, as seen in earlier results."}},
                "required": ["file_name"],
            },
        },
    },
]
