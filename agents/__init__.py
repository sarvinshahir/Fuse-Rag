"""Agentic answering.

The model drives. It is given the conversation and three tools, and decides
what to search for, whether to search again with different words, and when it
has enough to answer. There is no separate "is this a question?" step.

  prompts.py       what the model is told
  tools.py         the tools it is offered
  executor.py      what happens when it calls one
  orchestrator.py  the loop that ties these together
"""
