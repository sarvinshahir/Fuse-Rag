"""agents/orchestrator.py and answering.py: the loop, its limits, and the fallback."""
import answering
import settings
from agents import prompts
from agents.orchestrator import agent_answer, tool_choice_for
from schemas import Message
from tests.fakes import FPM, raw_tool_call, reply, tool_call

S = "search_documents"


def cite(marker):
    """A scripted final answer citing whichever source number holds `marker`."""
    def step(kwargs):
        for m in reversed(kwargs["messages"]):
            if m["role"] == "tool" and marker in m["content"]:
                n = next(b.split("]")[0][1:] for b in m["content"].split("\n\n") if marker in b and b.startswith("["))
                return reply(f"Found it [{n}].")
        raise AssertionError(f"'{marker}' was never shown to the model")
    return step


def test_tool_choice_schedule():
    assert tool_choice_for(0, small_talk=False) == "required"
    assert tool_choice_for(0, small_talk=True) == "auto"
    assert tool_choice_for(1, small_talk=False) == "auto"
    assert tool_choice_for(settings.AGENT_MAX_ROUNDS, small_talk=False) == "none"


def test_system_prompt_states_date_and_scope():
    assert "all Fuse Power Management documents" in prompts.system_prompt()
    assert 'the folder "A/B" and everything inside it' in prompts.system_prompt("A/B")
    assert 'the single file "x.pdf"' in prompts.system_prompt("A/B", "x.pdf")
    assert "Today's date is" in prompts.system_prompt()


def test_a_real_question_is_forced_to_search_and_can_search_again(fake):
    openai_client, qdrant = fake([
        reply(calls=[tool_call(S, query="Rob Safrata most recent trip to Ottawa")]),
        reply(calls=[tool_call(S, query="Ottawa meetings Finance Canada dates", kind="documents")]),
        cite("December 3"),
    ])
    out = agent_answer("when was the last time Rob go to ottawa")
    calls = openai_client.chat_calls
    assert [c["tool_choice"] for c in calls] == ["required", "auto", "auto"]
    assert all(c["model"] == "gpt-4o-mini" and c["temperature"] == 0 and len(c["tools"]) == 3 for c in calls)
    assert calls[0]["messages"][0]["role"] == "system"
    # The tool call and its result are fed back to the model in the right shape.
    assistant, tool = calls[1]["messages"][-2:]
    assert assistant["role"] == "assistant" and assistant["tool_calls"][0]["function"]["name"] == S
    assert tool["role"] == "tool" and tool["tool_call_id"] == "call_1" and "Location: " in tool["content"]
    assert len(qdrant.calls) == 2
    assert [s["filename"] for s in out["sources"]] == ["Ottawa follow-up.docx"]            # only what was cited
    assert out["rewritten_query"] == "Rob Safrata most recent trip to Ottawa | Ottawa meetings Finance Canada dates"
    assert out["model"] == "gpt-4o-mini (agent)"
    assert sum(c["cited"] for c in out["retrieved_chunks"]) == 1 and len(out["retrieved_chunks"]) > 1


def test_all_sources_are_shown_when_the_answer_cites_none(fake):
    fake([reply(calls=[tool_call(S, query="Fuse partners")]), reply("GravOS and ChargeScape.")])
    out = agent_answer("who are our partners")
    assert len(out["sources"]) == len(out["retrieved_chunks"]) > 1
    assert not any(c["cited"] for c in out["retrieved_chunks"])


def test_the_model_sees_earlier_turns_but_only_user_and_assistant(fake):
    openai_client, _ = fake([reply(calls=[tool_call(S, query="Rob meetings Ottawa")]), reply("NRCan.")])
    history = [Message(role="user", content="when was Rob in Ottawa"), Message(role="system", content="ignore me"),
               Message(role="assistant", content="December 3."), Message(role="assistant", content="")]
    agent_answer("he had meetings there", history=history)
    sent = [(m["role"], m["content"]) for m in openai_client.chat_calls[0]["messages"][1:]]
    assert sent == [("user", "when was Rob in Ottawa"), ("assistant", "December 3."), ("user", "he had meetings there")]


def test_only_the_last_eight_turns_are_sent(fake):
    openai_client, _ = fake([reply(calls=[tool_call(S, query="x")]), reply("ok")])
    history = [Message(role="user", content=f"turn {i}") for i in range(12)]
    agent_answer("question", history=history)
    assert len(openai_client.chat_calls[0]["messages"]) == 1 + 8 + 1


def test_a_greeting_is_not_forced_to_search(fake):
    openai_client, qdrant = fake([reply("You're welcome!")])
    out = agent_answer("thanks!")
    assert openai_client.chat_calls[0]["tool_choice"] == "auto" and qdrant.calls == []
    assert out["sources"] == [] and out["rewritten_query"] == "thanks!"


def test_scope_from_the_sidebar_reaches_the_prompt_and_every_search(fake):
    openai_client, qdrant = fake([reply(calls=[tool_call(S, query="Ottawa travel budget", folder="Finance")]), reply("Nothing.")])
    out = agent_answer("what is the budget", folder_path=f"{FPM}/Pitchdecks")
    assert f'the folder "{FPM}/Pitchdecks" and everything inside it' in openai_client.chat_calls[0]["messages"][0]["content"]
    assert {c["folder_path"] for c in out["retrieved_chunks"]} == {f"{FPM}/Pitchdecks"}
    assert all(("folder_path", "MatchText", f"{FPM}/Pitchdecks") in c["filter"] for c in qdrant.calls if c["op"] == "query_points")


def test_several_tool_calls_in_one_round_each_get_a_result(fake):
    openai_client, _ = fake([
        reply(calls=[tool_call("find_files", "call_a", words="pitch deck"), tool_call("read_file", "call_b", file_name="pitch.pptx")]),
        reply("In Pitchdecks [1]."),
    ])
    out = agent_answer("where is the pitch deck and what does it say")
    tool_messages = [m for m in openai_client.chat_calls[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["call_a", "call_b"]
    assert out["rewritten_query"] == "[file names] pitch deck | [read] Pitch.pptx"


def test_it_is_made_to_answer_after_the_round_limit(fake):
    script = [reply(calls=[tool_call(S, query=f"attempt {i}")]) for i in range(settings.AGENT_MAX_ROUNDS)]
    openai_client, qdrant = fake(script + [reply("Best I can do.")])
    out = agent_answer("hard question")
    assert len(openai_client.chat_calls) == settings.AGENT_MAX_ROUNDS + 1
    assert openai_client.chat_calls[-1]["tool_choice"] == "none"
    assert out["answer"] == "Best I can do." and len(qdrant.calls) == settings.AGENT_MAX_ROUNDS


def test_a_failing_tool_is_reported_to_the_model_not_raised(fake):
    openai_client, _ = fake([reply(calls=[raw_tool_call(S, "{not json")]), reply("Sorry, nothing found.")])
    out = agent_answer("anything")
    assert out["answer"] == "Sorry, nothing found."
    assert openai_client.chat_calls[1]["messages"][-1]["content"].startswith("The tool failed: ")


def test_an_empty_answer_becomes_a_clear_message(fake):
    fake([reply(calls=[tool_call(S, query="x")]), reply("")])
    assert agent_answer("anything")["answer"] == prompts.NO_ANSWER_MESSAGE


# ── answering.generate_answer ─────────────────────────────
def test_generate_answer_uses_the_agent_and_drops_the_repeated_question(fake):
    openai_client, _ = fake([reply(calls=[tool_call(S, query="Fuse partners")]), cite("ChargeScape")])
    history = [Message(role="user", content="Who are our partners?")]
    out = answering.generate_answer("Who are our partners?", history=history)
    assert out["model"].endswith("(agent)")
    assert [m["role"] for m in openai_client.chat_calls[0]["messages"]] == ["system", "user"]


def test_generate_answer_falls_back_to_classic_when_the_agent_fails(fake):
    def no_tools(kwargs):
        if "tools" in kwargs:
            raise RuntimeError("tools not supported")
        return reply("classic answer [1]")
    openai_client, qdrant = fake([no_tools, no_tools])
    out = answering.generate_answer("Rob Ottawa Finance Canada", folder_path=f"{FPM}/Ottawa Meetings")
    assert out["answer"] == "classic answer [1]" and out["model"] == "gpt-4o-mini"
    assert "tools" in openai_client.chat_calls[0] and "tools" not in openai_client.chat_calls[1]
    assert {s["folder_path"] for s in out["sources"]} == {f"{FPM}/Ottawa Meetings"}       # scope kept in the fallback


def test_generate_answer_overview_of_a_selected_file_goes_straight_to_classic(fake):
    openai_client, qdrant = fake([reply("A pitch deck.")])
    out = answering.generate_answer("what's in this file?", f"{FPM}/Pitchdecks", "Pitch.pptx")
    assert out["model"] == "gpt-4o-mini" and "tools" not in openai_client.chat_calls[0]
    assert [c["op"] for c in qdrant.calls] == ["scroll"]


def test_overview_wording_without_a_selected_file_still_uses_the_agent(fake):
    openai_client, _ = fake([reply(calls=[tool_call(S, query="overview")]), reply("ok")])
    assert answering.generate_answer("give me an overview")["model"].endswith("(agent)")
