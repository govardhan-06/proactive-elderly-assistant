"""What the AI is told must fit any request: nothing from our own test calls may end up in it."""

import re
from pathlib import Path

ROOT = Path(__file__).parents[1]
OURS = r"dolo|telma|amlodipine|babu|biju|lakshmi|gopalakrishnan|sree|kochi|electrician"
OURS += r"|ഇലക്ട്രീഷ്യ|ഗുളിക|ലക്ഷ്മി|നാനൂറ്|അര മണിക്കൂ"


def test_no_example_comes_from_a_test_call():
    told = [*ROOT.glob("prompts/*"), *ROOT.glob("voice_agents/*.md"), *ROOT.glob("voice_agents/*.toml")]
    told = [path for path in told if path.name != "README.md"]
    assert len(told) > 8
    found = {path.name: re.findall(OURS, path.read_text(), re.IGNORECASE) for path in told}
    assert not any(found.values()), found
