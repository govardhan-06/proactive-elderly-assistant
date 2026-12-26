"""The assistant looks after anybody. It never guesses from a name whether that is a man or a woman."""

import ast
import re
from pathlib import Path

from app.agent import registry, wording
from app.contracts import Item
from app.web import views
from tests.conftest import ROOT
from tests.web.conftest import Home

SHE = re.compile(r"\b(she|her|hers|herself)\b", re.IGNORECASE)


def _texts(path: Path) -> list[str]:
    """Every string in a file that can be shown, spoken or sent to a model: not its docstrings."""
    tree = ast.parse(path.read_text())
    notes = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    return [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and id(n) not in notes]


def test_nothing_shown_or_spoken_about_a_man_says_she(make, at):
    at("2027-01-10 11:00")
    # every text in the code, whatever the situation
    code = [path for path in (ROOT / "app").rglob("*.py") if "models" not in path.parts]
    found = {f"{p.name}: {t}" for p in code for t in _texts(p) if isinstance(t, str) and SHE.search(t)}
    found |= {p.name for p in (ROOT / "app/web").rglob("*.html") if SHE.search(p.read_text())}
    assert found == set()

    # and one man, so that what is put together reads well
    his = Home(make, "George", family_name="Sam")
    errand = his.errand("Mend the fan", contact="Electrician")
    offer = his.offer(errand, "booking", 30000, "a visit", when_text="Monday")
    asked = his.call("ask_elder", errand, offer_id=offer)
    text = Item(type="tell_family", text="Ring me tonight").model_dump(mode="json")
    message = his.call("tell_family", item_id=make.item(his.her, "tell_family", data=text))
    said = [wording.build(his.tx, call).variables["brief"] for call in (asked, message)]
    assert "After a yes, Electrician will be told" in said[0] and "A message from George" in said[1]
    status = views.errand_card(views.Viewer(his.tx, his.her), errand)["status"]
    assert (status.line, status.why) == ("Asking George", "Nothing goes ahead until George says yes.")
    said += [wording.known_facts(his.tx, his.her), *(tool.description for tool in registry.TOOLS.values())]
    assert not SHE.search("\n".join(said))


def test_the_voice_agent_hears_what_they_like_to_be_called(make, at):
    at("2027-01-10 11:00")
    for called, line in (("Achan", "Call them: Achan"), (None, None)):
        his = Home(make, f"George {called}", called=called)
        errand = his.errand(contact="Electrician", confirmed=False)
        brief = wording.build(his.tx, his.call("ask_elder", errand)).variables["brief"]
        shop = wording.build(his.tx, his.call("ask_service", his.errand(contact="Shop"))).variables
        facts = wording.known_facts(his.tx, his.her)
        if line:
            assert brief.startswith(line) and facts.startswith(line)
        else:
            assert "Call them" not in brief + facts
        assert "Call them" not in str(shop)
