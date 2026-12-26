"""One real model call through LangGraph; prints the tool it picked. Costs a few paise, places no phone call.

uv run scripts/check_brain.py [path to a .env file, if not ./.env]
"""

import sys
from pathlib import Path

from langchain_core.tools import tool
from langchain_sarvam import ChatSarvam
from langgraph.graph import END, START, MessagesState, StateGraph

from app.config import Settings


@tool
def call_service(contact: str) -> str:
    """Ring a shop or clinic to ask about something."""


@tool
def do_nothing(reason: str) -> str:
    """Stay quiet because nothing useful needs doing."""


env_file = Path(sys.argv[1] if len(sys.argv) > 1 else ".env")
key = Settings(_env_file=env_file).sarvam_api_key
if not key.get_secret_value():
    sys.exit(f"SARVAM_API_KEY is not set, and not in {env_file}")

llm = ChatSarvam(model="sarvam-105b", temperature=0.2, max_tokens=1500, max_retries=4, api_key=key)
llm = llm.bind_tools([call_service, do_nothing], tool_choice="required", parallel_tool_calls=False)

graph = StateGraph(MessagesState)
graph.add_node("decide", lambda state: {"messages": [llm.invoke(state["messages"])]})
graph.add_edge(START, "decide")
graph.add_edge("decide", END)
question = "She asked for the price of milk at Ravi Stores and confirmed it. Pick the next step."
[call] = graph.compile().invoke({"messages": [("user", question)]})["messages"][-1].tool_calls
print("tool:", call["name"])
