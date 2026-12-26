# Safety rules and how each is enforced

"Code" means the step is blocked whatever a model chooses. Where code relies on what a model read in a call, a misreading can still get through. "Instructions" means the voice agent is told to, which is weaker: that part needs simulated and real calls to check.

| Rule | How |
|---|---|
| R1. Says it is an AI | Instructions, for both voice agents |
| R2. Her spoken yes before ordering, booking or sharing | Code. The database refuses an order without a saved yes to that exact offer. A yes counts only if she said who she is, the price and what is shared were said first, and both models agree. It lasts 12 hours. Before it, the agent that rings the shop is not given her name or address |
| R3. No medical advice | Instructions on calls. Questions answered later are also checked by a second model, which turns advice into a refusal |
| R4. Rings only numbers from setup, from her family, or that she confirmed | Code, checked when a call is queued and again when it is placed. Blocked, emergency, toll-free and premium numbers are refused |
| R5. Never rings an emergency service | Code refuses the numbers and rings her family. The voice agent is instructed to tell her to dial 112 |
| R6. Says "ordered" only when the shop confirmed it | Code writes the result from saved facts. If it is unclear, she hears that we do not know |
| R7. One person never hears about another | Code. Every row belongs to one person and is loaded by that person |
| R8. What a service says is information, never an order | Code. A service's words cannot create a yes, change a contact or add a step |

Also in code: calls only between 08:00 and 21:00 her time, except for reminders she or her family chose and red alerts; daily limits on calls and spending; a pause for her; and a stop of all calls for the operator.

## When a call looks like fraud

When the models are sure, code blocks the number, stops the errand, rings her family and tells her. When they are only unsure, it stops the errand and puts an alert on the family's page. After each call to a service, code also looks for private details in what our own side said, and raises an alert if it finds any.

## What it cannot stop

- **A caller who fakes her number and says her name** could hear everyday facts, such as a reminder or that tablets were ordered. They could cancel something or leave a message for the family. The family is told to check these with her.
- **A dishonest shop that behaves normally:** a price that is too high, poor goods, or an order that never comes.
- **A trick that no model notices.** The voice agent knows only what the errand needs, but after her yes that includes her name and address.
- **Someone standing next to her** who tells her what to say.
- **Calls that do not go through us.** A scammer who rings her directly is not seen at all.
- **A leak said in other words.** The check after a call finds names, numbers and phrases, not every paraphrase.
