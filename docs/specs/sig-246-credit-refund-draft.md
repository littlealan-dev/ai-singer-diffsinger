# SIG-246: give back the credits a repair didn't need (postponed)

**Status: postponed (Alan, 2026-12-27). Review after launch.** Nothing here is built.

The price was refitted instead: 20 credits + 1 for every 5 bars + 1 for every 3 circled bars, with a budget of $0.11
per credit ([backend spec](sig-246-pdf-import-backend-spec.md) §11). Everything below was written for the price before
that (30 + 1 for every 3 circled bars, $0.10 per credit), so work its numbers out again first.

On the 14 real repairs at the new price, this rule would give back 95 of 528 credits (18%), to 10 of the 14, and
profit would go from 134% to 92%.

**What to look at after launch,** from the daily report:
- how much of each quote a repair really needed (the `spent_usd` and `charged` of the `done` events);
- whether it's small, long or heavily circled scores that are over-quoted. If it's one kind, change the price instead;
- scores over 76 bars, which nobody has repaired yet;
- the real value of a credit, instead of $0.13.

## 1. The rule

The quote becomes the most a repair can cost. When the repair ends, we work out what it really needed, charge that,
and give the rest back.

```
quote  = 30 + round up (circled ÷ 3)                       # 30 from launch, no switch-over date
needed = round up (2 × (token cost + $0.07) ÷ $0.13)       # 2× = 100% profit
charge = the smaller of (quote, needed)
refund = quote − charge
```

| Number | Meaning |
|---|---|
| token cost | what this round's model calls cost, at Gemini's price from 12 January 2027, used from launch |
| $0.07 | the sandbox and the repair job, per round |
| $0.13 | what one credit earns us (average, 14 Nov 2026) |

A refund starts when the tokens cost less than about 63% of the agent's budget. For a 30-credit quote: under $1.88 of
a $3.00 budget.

**On the 14 real repairs, at the 12 January price:** 562 credits quoted, 438 charged, 124 given back. 11 of 14 get a
refund, of 3 to 18 credits. Overall profit is 94%.

## 2. When it applies

| How the repair ends | Charged today | Charged with this rule |
|---|---|---|
| Fixed | the quote | `charge` |
| Stopped early by the 60-minute limit or by itself, partly fixed | the quote | `charge` |
| Budget ran out, partly fixed | the quote | the quote: the spend is always too high for a refund |
| Ended with nothing fixed | 0 | 0 |
| Stopped by the user, crashed, or didn't start | 0 | 0 |
| We couldn't measure the cost | – | the quote, and we log it |

The last row is a safety net. If a model reply comes without its token count, the cost looks too low, and we would
give back too much.

**Later rounds:** each round has its own quote, cost, $0.07 and refund.

## 3. What happens to the credits

```
Fix It pressed   hold the full quote (as today)
repair ends      charge `charge`, and free the rest in the same step
```

- The refund is immediate: there is no second transaction that could fail.
- The charge takes monthly credits first, then pack credits. So what comes back is pack credits first, and they last
  longer. The credit code already works this way.
- The credit record keeps the held and the charged amounts, so the refund is the difference. It needs no new entry.
- **The user needs the full quote to start.** 8 of the 14 repairs would have been charged 30 credits or less, but all
  14 need more than 30 to press Fix It.

## 4. What the user sees

Example: Stille Nacht, 19 circled bars.

| Where | Text |
|---|---|
| Card, under the price | "30 credits, plus 1 for every 3 circled bars. This is the most you'll pay: credits the fix doesn't need come back." |
| Card, when fixed | "✓ Fixed · 25 cr · 12 of 37 came back" |
| Card, partly fixed | "Round 1 fixed part of the score · 25 cr charged · 12 came back" |
| Card, no refund | as today: "✓ Fixed · 37 cr" |
| Chat | the chat model says it in its own words. It gets the credits charged and given back, and one new line in its prompt: "If credits came back, say how many." |

The user never sees token costs or the 2×.

## 5. What has to change

| Part | Change |
|---|---|
| Quote | minimum 25 → 30 from launch, with a new rate version and no switch-over date (Alan, 2026-12-27). The budget stays $0.10 per credit, so the smallest one goes from $2.50 to $3.00. |
| Token price | $3.75 instead of $3.00 for new input, from launch, with no date in the code either. If we launch a few days before 12 January, those repairs are charged up to 5 credits more than at the old price (1 to 2 on average, on the 14 repairs), and never more than the quote. |
| End of a repair | work out `charge` once, when the agent ends. The card, the chat message and the credits all use that number. |
| Settings | the 2×, $0.07 and $0.13 are saved with the quote, so a later price change doesn't touch a running repair. |
| Pretend repairs (local, no real model) | pretend the tokens cost half the budget, so the refund can be tested without paying: 32 quoted → 26 charged, 6 back. |
| Log | quoted, charged and given back, for the daily report. |

**Tests:** every row of §2; the 14 repairs above; the refund goes back to the right credits (monthly, pack, both); a
repair that ends twice is charged once.

## 6. Limits

- **Not every repair makes 100%.** The refund never takes a repair below it, but a quote that was too low stays too
  low: Liu 91%, Obradors 76%, Fauré 43%.
- **$0.13 may be out of date,** because prices have changed since 14 November. A lower real value means less profit.
- **Not covered:** free failed repairs, free upload checks and the chat message. They belong in the price reset
  before launch, as does the 15-credit base of later rounds.
