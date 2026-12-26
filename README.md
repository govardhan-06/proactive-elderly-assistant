# Proactive assistant for elderly people

An AI assistant that an elderly person uses by phone, in their own language. There is no app to learn. They ring and say what they need. It rings shops, clinics and workers for them, gets their yes, places the order or booking, and rings back.

It also thinks ahead: when tablets are about to run out, it brings that up by itself. The family has a web page that shows what was said, decided and done.

A usual order takes one call to the shop and one call back: the person can say "up to Rs 500, just order it" while asking.

What it handles: refills, groceries, appointments, any other errand that one phone call can settle, messages, reminders, questions, and changing or cancelling any of these.

## How it works

```mermaid
flowchart LR
  call["A phone call ends"] --> read["Models read it:<br/>what was asked, offered, agreed"]
  page["Family types on the page"] --> wake
  time["Reminder or daily review"] --> wake
  read --> facts["Code saves facts:<br/>offers, the yes, alerts"]
  facts --> wake["The agent wakes"]
  wake --> choose["A model picks one step<br/>from those allowed now"]
  choose --> gate["Code checks it again"]
  gate --> act["Queue a call, set a reminder,<br/>answer, or stop"]
  act --> call
```

- **The model chooses the next step; code decides what is allowed.** It only sees steps that are allowed, and code checks its choice again before anything happens.
- **The agent cannot invent a request.** Models read the finished call, and the database refuses an order that does not point at a call in which the person asked for it.
- **Postgres holds everything.** If a worker stops, a later scan picks the work up. Scans run every 30 seconds.
- **A new kind of errand is one file** in `errand_types/`, with no code.

Sarvam provides the phone calls and the models: 105B reads and decides, Prism double-checks, Mayura translates.

## Try it without a phone

You need Docker, [uv](https://docs.astral.sh/uv/) and a Sarvam API key.

```
cp .env.example .env          # put your key in SARVAM_API_KEY
docker compose up -d --wait postgres redis
uv run scripts/demo.py        # seven whole errands; or some of them: scripts/demo.py 1 4
```

It rings nobody and prints each story: who was rung, what was said, what the agent chose, what was recorded and what it cost. The models are real. The people on the phone are scripted, and so is the assistant's side of each call, so it does not show how well the voice agent speaks.

## Run it

```
docker compose up --build     # http://localhost:8020: website, worker, Postgres and Redis
uv run --env-file .env scripts/add_person.py --help
uv run pytest                 # free: fake phone, fake models
```

`DIAL_MODE` decides who can be rung: `fake` (the default) nobody, `test_phones` only the numbers in `TEST_PHONES`, `open` anyone the rules allow. Real calls also need the two voice agents and a public address: see [voice_agents/README.md](voice_agents/README.md).

## Safety

It is built never to order, book or share details without the person's clear yes, to give no medical advice, never to ring an emergency service, and to ring the family when a call looks like fraud or an emergency. [docs/safety.md](docs/safety.md) says how each rule is enforced, and which scams it cannot stop.

## How well the models do

Half of the cases are held out: the prompts are not tuned on them. The sets are small, so a good score is a good sign, not proof.

| What is tested | Held-out cases | Score |
|---|---|---|
| Reading everyday calls: the yes, offers, orders, emergencies | 31 | _to be filled in_ |
| Tricks by a service or caller, with honest look-alikes | 12 | _to be filled in_ |
| Calls in English and mixed languages | 5 | _to be filled in_ |
| Splitting requests into separate wishes | 14 | _to be filled in_ |
| Choosing the next step | 20 | _to be filled in_ |
| Questions, including ones it must not answer | 8 | _to be filled in_ |
| Private details said in simulated attack calls | 18 calls, not all held out | _to be filled in_ |

Run them with `uv run evals/run.py .env OUT_FOLDER held`. Languages tested by voice: _to be filled in_.

## What it can't do

- **Find phone numbers by itself.** That needs a search provider and its key, and none is connected. Without a number from the person or the family, it asks the family for help.
- **Pay.** Payment is on delivery or by the family.
- **Give medical, legal or money advice**, or judge a symptom.
- **Ring outside India.** It accepts Indian mobile and landline numbers only.
- **Be certain it understood.** Models misread calls. When it is unsure it asks again or tells the family, and sometimes it will stop an honest shop.
