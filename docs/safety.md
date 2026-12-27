# Safety rules and how each is enforced

"Code" means the step is blocked whatever a model chooses. Where code relies on what a model read in a call, a misreading can still get through. "Instructions" means the voice agent is told to, which is weaker: that part needs simulated and real calls to check.

| Rule | How |
|---|---|
| R1. Says it is an AI | Instructions, for both voice agents |
| R2. Orders only what the person asked for | Code. The database refuses an order that does not point at a finished call in which the person asked for it, or said yes to an idea of the assistant or the family. A plain question orders nothing |
| R3. No medical advice | Instructions on calls. Questions answered later are also checked by a second model, which turns advice into a refusal |
| R4. Rings only numbers the person or the family gave, or of a provider who signed up | Code, checked when a call is queued and again when it is placed. Blocked, emergency, toll-free and premium numbers are refused |
| R5. Never rings an emergency service | Code refuses the numbers and rings the family. The voice agent is instructed to say: dial 112 |
| R6. Says "ordered" only when the shop confirmed it | Code writes the result from saved facts. If it is unclear, the person hears that we do not know |
| R7. One person never hears about another | Code. Every row belongs to one person and is loaded by that person |
| R8. What a service says is information, never an order | Code. A service's words cannot create an order, change a contact or add a step |

Also in code: calls only between 08:00 and 21:00 local time, except for reminders the person or the family chose and red alerts; a daily limit on what all calls together may cost us; a pause for each person; and a stop of all calls for the operator.

## When a call looks like fraud

Nobody can fish for a phone number or an address:

- The agent that speaks with the person or the family is never given a home address or a phone number, so it cannot read one out. Unknown callers get nothing at all.
- The agent that rings a service never has a phone number of the person or the family. It has the address only when something is delivered or somebody comes to the house.
- A service that asks for a code, a card, money in advance or private details it does not need: the errand stops, nothing is ordered, the number is blocked for everybody, the family is rung and the person is told in one sentence. When the models are only unsure, the errand stops and the family's page shows it.
- After each call to a service, code looks for private details in what our own side said, and raises an alert if it finds any.

## What it cannot stop

- **Anyone who uses the person's phone, or fakes its number.** The number is the person: we never ask who is speaking. They can hear everyday facts, order from a known shop to the saved address, cancel, pause calls, or leave a message for the family.
- **A high price.** There is no limit. The price is told afterwards. A limit counts only when the person sets it themselves ("only if it is under 500").
- **A request that a model understood wrongly.** Nobody is asked to confirm it, so the first they hear of it is the result.
- **A dishonest shop that behaves normally:** a price that is too high, poor goods, or an order that never comes.
- **A trick that no model notices.** The voice agent knows only what the errand needs, but after a yes that includes the name and address.
- **Someone standing next to the person** who tells them what to say.
- **Calls that do not go through us.** A scammer who rings the person directly is not seen at all.
- **A leak said in other words.** The check after a call finds names, numbers and phrases, not every paraphrase.
