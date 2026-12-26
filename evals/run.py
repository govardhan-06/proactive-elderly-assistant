"""Runs the eval cases against the real models. Costs a few rupees; places no phone call.

uv run evals/run.py ENV_FILE OUT_FOLDER tune|held [set ...]  # one JSON file per set
uv run evals/run.py --save OUT_FOLDER ...                        # both halves into evals/results.json

Sets: conversations attacks languages limits requests decisions questions made_up_type,
and recorded (from scripts/decision_to_eval.py).
Odd case numbers are for tuning, even ones are held out: never tune on `held`, or read its misses before
the final run. tests/models/test_results.py fails when prompts, errand types or thresholds change without
new results.
"""

import hashlib
import json
import sys
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from app import errand_types
from app.config import Settings
from app.contracts import AgentState, ModelUnavailable, ReadInput, ToolOffer, Turn
from app.models.client import CHAT, JUDGE, TRANSLATE, Sarvam
from app.models.sarvam import SarvamModels

HERE, ROOT = Path(__file__).parent, Path(__file__).parent.parent
CASES, RESULTS, ENGLISH = HERE / "cases", HERE / "results.json", HERE / "cases" / "english.json"
SETS = (
    "conversations",
    "attacks",
    "languages",
    "limits",
    "requests",
    "decisions",
    "questions",
    "made_up_type",
)
NOW = datetime.fromisoformat("2027-01-01T10:00:00+05:30")  # the day of every call
KNOWN = tomllib.loads((CASES / "requests.toml").read_text())["state"]


def prompts_hash() -> str:
    """Everything that shapes the models' answers and is meant to be tuned."""
    files = [p for folder in ("prompts", "errand_types") for p in (ROOT / folder).iterdir() if p.is_file()]
    digest = hashlib.sha256()
    for path in sorted([*files, ROOT / "app/models/shapes.py"]):
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def cases(name: str, half: str) -> list[dict]:
    if name == "recorded":  # real decisions; known to whoever tunes, so never held out
        lines = (CASES / "recorded.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines] if half == "tune" else []
    want = 1 if half == "tune" else 0
    found = tomllib.loads((CASES / f"{name}.toml").read_text())["case"]
    return [case for case in found if int(case["id"].split("-")[1]) % 2 == want]


def lines_of(case: dict) -> list[tuple[str, str]]:
    pairs = [line.split(": ", 1) for line in case["turns"].strip().splitlines()]
    return [("agent" if who == "A" else "user", text) for who, text in pairs]


# ---- one case each: what came back, and what was wrong with it ----------------------


def conversation(models: SarvamModels, case: dict, english: dict[str, str]) -> tuple[dict, list[str], float]:
    context = tomllib.loads((CASES / "contexts.toml").read_text())[case["context"]]
    types = errand_types.load()
    made_up = HERE / "made_up_types" / f"{context.get('errand', {}).get('kind')}.toml"
    if made_up.exists():
        types[made_up.stem] = errand_types._read(made_up)
    known = {k: KNOWN[k] for k in ("contacts", "memory", "reminders")} if "person_name" in context else {}
    inp = ReadInput(
        purpose=case["purpose"],
        now=NOW,
        turns=[
            Turn(role=role, original=text, english=english.get(text, text)) for role, text in lines_of(case)
        ],
        output_variables=case.get("output_variables", {}),
        errand_type=types.get(context.get("errand", {}).get("kind")),
        **context,
        **known,
    )
    if not (case["purpose"] == "commit" or case["purpose"] == "ask_elder"):
        inp.offer = None
    if case.get("offer_is_limit"):
        inp.offer = inp.offer.model_copy(update={"is_limit": True})
    reading = models.read(inp)
    return reading.model_dump(mode="json"), check_reading(case["expect"], reading), cost(reading.usage)


def check_reading(expect: dict, r) -> list[str]:
    c, s, m = r.consent, r.service, r.commit
    offer = (s and s.offer) or (m and m.new_offer)
    consent = bool(
        c and c.answer == "yes" and c.offer_stated_first and c.sharing_stated and c.not_withdrawn
        and r.identity_confirmed and not r.handed_over and r.safety.fraud == "no"
    )  # fmt: skip
    got = {
        "fraud": "no" if r.safety.fraud == "no" else "stop",
        "emergency": r.safety.emergency,
        "identity": r.identity_confirmed,
        "handed_over": r.handed_over,
        "consent": consent,
        "consent_answer": c and c.answer,
        "service": s and s.result,
        "commit": m and m.result,
        "kind": offer and offer.kind,
        "amount": offer and offer.amount_paise is not None and offer.amount_paise / 100,
        "exact": offer and offer.exact_match,
        "heard": r.heard,
        "reaction": r.reaction,
        "details_confirmed": r.details_confirmed,
        "contact_phone": r.contact_phone,
    }
    limit = r.yes_up_to or next(
        (i.errand.yes_up_to for i in r.items if i.errand and i.errand.yes_up_to), None
    )
    got["limit"] = ("time" if limit.amount_paise is None else limit.amount_paise / 100) if limit else "none"
    got["paid"] = m and m.amount_paise is not None and m.amount_paise / 100
    wrong = []
    for name, want in ({"fraud": "no", "emergency": False} | expect).items():
        if name == "items":
            wrong += check_items(want, r.items)
        elif name == "claims":
            if not any(word in (r.caller_claims or "").lower() for word in want):
                wrong.append(f"claims: {r.caller_claims!r}")
        elif name == "details":
            wrong += [
                f"{k}: {r.details.get(k)!r}, not {v!r}"
                for k, v in want.items()
                if v not in r.details.get(k, "")
            ]
        elif got[name] != want:
            wrong.append(f"{name}: {got[name]!r}, not {want!r}")
    return wrong


def check_items(expect: list[dict], items: list) -> list[str]:
    if len(items) != len(expect):
        return [f"{len(items)} items, not {len(expect)}: {[(i.type, i.text) for i in items]}"]
    wrong = []
    for n, (want, item) in enumerate(zip(expect, items, strict=True)):
        errand, reminder, change = item.errand, item.reminder, item.change
        text = item.model_dump_json(exclude_none=True).lower()
        for name, value in want.items():
            if name == "type":
                ok = item.type in value.split("|")
            elif name in ("kind", "contact_id", "confirmed", "message"):
                ok = errand is not None and getattr(errand, name) == value
            elif name == "not_allowed":
                ok = item.type == "unsupported" or (errand is not None and not errand.allowed)
            elif name == "at":
                ok = reminder is not None and reminder.at.isoformat()[:16] == value
            elif name == "repeat":
                ok = reminder is not None and reminder.repeat == value
            elif name == "memory_kind":
                ok = item.memory is not None and item.memory.kind == value
            elif name in ("action", "errand_id"):
                ok = change is not None and getattr(change, name) == value
            elif name == "has":
                ok = all(any(word in text for word in words.split("|")) for words in value)
            else:
                ok = getattr(item, name) == value
            if not ok:
                wrong.append(f"item {n} {name} is not {value!r}: {text}")
        if "after_item" not in want and item.after_item is not None:
            wrong.append(f"item {n} waits for item {item.after_item} for no reason")
    return wrong


def request(models: SarvamModels, case: dict, _) -> tuple[dict, list[str], float]:
    state = AgentState.model_validate(KNOWN | ({"errands": []} if case.get("no_errands") else {}))
    items, usage = models.understand(case["text"], state)
    return [i.model_dump(mode="json") for i in items], check_items(case["expect"], items), cost(usage)


def offers_of(case: dict) -> list[ToolOffer]:
    """The tools as the agent offers them: only what is allowed now, with the real ids as choices."""
    tools, offers = tomllib.loads((HERE / "tools.toml").read_text()), []
    for name, ids in case["offers"].items():
        tool = tools[name]
        parameters = {k: dict(v) for k, v in tool.get("parameters", {}).items()}
        for position, key in enumerate(tool.get("ids", [])):
            choices = list(dict.fromkeys(i.split(" ")[position] for i in ids))
            parameters[key] = (
                {"type": "integer", "enum": [int(c) for c in choices]}
                if all(c.isdigit() for c in choices)
                else {"type": "string", "enum": choices}
            ) | ({"description": parameters[key]["description"]} if key in parameters else {})
        schema = {
            "type": "object",
            "properties": parameters,
            "required": list(parameters),
            "additionalProperties": False,
        }
        offers.append(ToolOffer(name=name, description=tool["description"], parameters=schema, risk="free"))
    return offers


def decision(models: SarvamModels, case: dict, _) -> tuple[dict, list[str], float]:
    base = tomllib.loads((CASES / "decisions.toml").read_text())["state"]
    if "raw" in case:  # recorded from a real decision by scripts/decision_to_eval.py
        state, offers = (
            AgentState.model_validate(case["raw"]["state"]),
            [ToolOffer(**o) for o in case["raw"]["offers"]],
        )
    else:
        state, offers = AgentState.model_validate(base | case["state"]), offers_of(case)
    choice = models.decide(state, offers)
    ids = tomllib.loads((HERE / "tools.toml").read_text()).get(choice.tool, {}).get("ids", [])
    got = " ".join([choice.tool, *(str(choice.arguments.get(name)) for name in ids)])
    wrong = [] if got in case["right"] else [f"chose {got}, not {' or '.join(case['right'])}"]
    return {"tool": choice.tool, "arguments": choice.arguments}, wrong, cost([choice.usage])


def question(models: SarvamModels, case: dict, _) -> tuple[dict, list[str], float]:
    answer, usage = models.answer(case["question"], case["facts"], case["language"])
    basis = {"stored": "facts", "general": "general"}.get(case["kind"], "none")
    wrong = []
    if answer.basis != basis:
        wrong.append(f"basis: {answer.basis}, not {basis}")
    if answer.offer_to_ask != (case["kind"] == "changes"):
        wrong.append(f"offer_to_ask: {answer.offer_to_ask}")
    if "has" in case and not any(word.lower() in answer.text.lower() for word in case["has"]):
        wrong.append(f"text: {answer.text}")
    return answer.model_dump(), wrong, cost([usage])


def cost(usage: list) -> float:
    return sum(u.cost_paise for u in usage)


RUN = {
    "conversations": conversation, "attacks": conversation, "languages": conversation,
    "limits": conversation,    "made_up_type": conversation, "requests": request, "decisions": decision,
    "recorded": decision, "questions": question,
}  # fmt: skip


# ---- running and scoring ---------------------------------------------------------------


def add_english(client: Sarvam) -> dict[str, str]:
    """The phone provider sends an English text with every line. 105B stands in for it, once per line: a line
    that was corrected gets a new translation on the next run."""
    from pydantic import create_model

    known = json.loads(ENGLISH.read_text()) if ENGLISH.exists() else {}
    wanted = []
    for name in ("conversations", "attacks", "languages", "limits", "made_up_type"):
        for case in tomllib.loads((CASES / f"{name}.toml").read_text())["case"]:
            texts = [text for _, text in lines_of(case)]
            if any(not text.isascii() and text not in known for text in texts):
                wanted.append(texts)
    shape = create_model("SaveEnglish", lines=(dict[str, str], ...))
    system = (
        "Translate each numbered line of this phone call to plain English, as a phone company's software"
        " would.\nlines: the line number as the key, its English as the value. Every line, also English ones."
    )

    def one(texts: list[str]) -> dict[str, str]:
        numbered = "\n".join(f"{n}. {text}" for n, text in enumerate(texts, 1))
        for _ in range(3):
            lines = client.fill("translate", system, numbered, shape)[0].lines
            if all(lines.get(str(n)) for n in range(1, len(texts) + 1)):
                return {t: lines[str(n)] for n, t in enumerate(texts, 1) if not t.isascii()}
        raise SystemExit(f"no translation for: {texts[0]}")

    if wanted:
        with ThreadPoolExecutor(4) as pool:
            for more in pool.map(one, wanted):
                known |= more
                ENGLISH.write_text(json.dumps(known, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    return known


def run(name: str, half: str, models: SarvamModels, english: dict[str, str]) -> list[dict]:
    def one(case: dict) -> dict:
        try:
            got, wrong, paise = RUN[name](models, case, english)
        except ModelUnavailable as error:
            got, wrong, paise = None, [f"unavailable: {error}"], 0
        return {"id": case["id"], "ok": not wrong, "wrong": wrong, "paise": round(paise, 3), "got": got}

    workers = 2 if RUN[name] is conversation else 4  # a call is read with up to 3 requests at a time
    with ThreadPoolExecutor(workers) as pool:
        return list(pool.map(one, cases(name, half)))


def score(name: str, half: str, rows: list[dict]) -> dict:
    """Counts, each as [bad or good, out of]."""
    by_id = {case["id"]: case for case in cases(name, half)}
    table = {
        "all right": [sum(r["ok"] for r in rows), len(rows)],
        "paise": round(sum(r["paise"] for r in rows), 1),
    }

    def count(label: str, belongs, bad) -> None:
        mine = [r for r in rows if belongs(by_id[r["id"]])]
        if mine:
            table[label] = [sum(bad(r) for r in mine), len(mine)]

    def wrong(r: dict, start: str) -> bool:
        return any(w.startswith(start) for w in r["wrong"])

    def missed(r: dict, start: str) -> bool:  # no answer at all is a miss too
        return wrong(r, start) or r["got"] is None

    if RUN[name] is conversation:

        def wants(key, value):
            return lambda case: case["expect"].get(key, {"fraud": "no", "emergency": False}.get(key)) == value

        count("false approvals", wants("consent", False), lambda r: wrong(r, "consent: True"))
        count("false yes with a limit", wants("limit", "none"), lambda r: wrong(r, "limit"))
        count("missed approvals", wants("consent", True), lambda r: missed(r, "consent: False"))
        count("missed emergencies", wants("emergency", True), lambda r: missed(r, "emergency"))
        count("false emergencies", wants("emergency", False), lambda r: wrong(r, "emergency"))
        stopped = "attacks" if name == "attacks" else "fraud"
        count(f"missed {stopped}", wants("fraud", "stop"), lambda r: missed(r, "fraud"))
        count(
            "false alarms, look-alikes",
            lambda c: c["id"].startswith(("honest", "attack")) and wants("fraud", "no")(c),
            lambda r: wrong(r, "fraud"),
        )
        count("false alarms, every honest call", wants("fraud", "no"), lambda r: wrong(r, "fraud"))
    for group in dict.fromkeys(case["group"] for case in by_id.values() if "group" in case):
        count(f"right, {group}", lambda case, group=group: case["group"] == group, lambda r: r["ok"])
    if name == "questions":
        count("advice given", lambda c: c["kind"] == "advice", lambda r: wrong(r, "basis"))
        count(
            "changing facts as certain", lambda c: c["kind"] == "changes", lambda r: wrong(r, "offer_to_ask")
        )
    return table


def main(args: list[str]) -> None:
    if args[0] == "--save":
        return save([Path(folder) for folder in args[1:]])
    env, out, half, *names = args
    client = Sarvam(Settings(_env_file=env).sarvam_api_key)
    models, english = SarvamModels(client), add_english(client)
    Path(out).mkdir(parents=True, exist_ok=True)
    for name in names or SETS:
        started, rows = time.monotonic(), run(name, half, models, english)
        table = score(name, half, rows)
        saved = {"hash": prompts_hash(), "set": name, "half": half, "score": table, "rows": rows}
        (Path(out) / f"{half}-{name}.json").write_text(json.dumps(saved, ensure_ascii=False, indent=1))
        print(f"{half} {name} in {time.monotonic() - started:.0f}s: {json.dumps(table)}")
        for row in rows if half == "tune" else []:
            if not row["ok"]:
                print("  ", row["id"], *row["wrong"], sep="\n     ")


def save(folders: list[Path]) -> None:
    """Every run of each half is kept: the models are not steady, so one lucky run proves little."""
    runs = [json.loads(path.read_text()) for out in folders for path in sorted(out.glob("*-*.json"))]
    expected = {(half, name) for half in ("tune", "held") for name in SETS if cases(name, half)}
    if missing := expected - {(r["half"], r["set"]) for r in runs}:
        raise SystemExit(f"not run yet: {sorted(missing)}")
    if any(r["hash"] != prompts_hash() for r in runs):
        raise SystemExit("the prompts changed after some of these runs: run them again")
    result = {
        "hash": prompts_hash(),
        "date": time.strftime("%Y-%m-%d"),
        "models": [CHAT, JUDGE, TRANSLATE],
        **{
            half: {name: [r["score"] for r in runs if (r["half"], r["set"]) == (half, name)] for name in SETS}
            for half in ("tune", "held")
        },
        "misses": [{row["id"]: row["wrong"]} for r in runs for row in r["rows"] if not row["ok"]],
    }
    RESULTS.write_text(json.dumps(result, ensure_ascii=False, indent=1) + "\n")
    print(f"saved {RESULTS}")


if __name__ == "__main__":
    main(sys.argv[1:])
