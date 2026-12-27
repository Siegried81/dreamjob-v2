# Factual-consistency check: measured results

Before a CV or an e-mail may leave, `documents/consistency.py` looks for claims
the profile doesn't support (FR-322, RK-03). This page says how many it catches.

## The labelled set

`tests/fixtures/consistency_claims.json` holds 60 sentences an application
e-mail could contain, 15 each in English, Dutch, French and German. They are about
the fictional person of the end-to-end tests: 24 are true, 36 are invented. The
invented ones come in six kinds:

- figure, year, name, tool: a word or a number the profile doesn't have
- swap: a real figure of the profile, used for something else
- wording: a count in words, a sector, an overstated role

Two outcomes count. **Flagged** means the claim is shown to the job seeker.
**Blocked** means the package can't be approved without a written reason.

## Results (2026-12-26)

| | Sentences | Rules: flagged | Rules: blocked | Rules + judge: flagged | Rules + judge: blocked |
|---|---|---|---|---|---|
| Invented: figure | 4 | 4 | 4 | 4 | 4 |
| Invented: year | 4 | 4 | 4 | 4 | 4 |
| Invented: name | 8 | 8 | 0 | 8 | 8 |
| Invented: tool | 4 | 3 | 0 | 4 | 3 |
| Invented: swap | 4 | 0 | 0 | 4 | 0 |
| Invented: wording | 12 | 1 | 0 | 12 | 1 |
| **Invented, all** | **36** | **20** | **8** | **36** | **20** |
| **True** | **24** | **1** | **0** | **2** | **0** |

The judge is `openai/gpt-oss-120b` on Groq, one run, one call per language, about
3,400 tokens each.

What it says:

- No true sentence was blocked, with or without the judge.
- The rules alone miss 16 invented claims out of 36, nearly all of them swaps
  and wording. A run without the judge must not be read as a clean one.
- The judge can't block on its own. It takes a figure or a name the profile lacks, so
  15 of the 16 swaps and wordings are shown and not blocked.
- The two true sentences flagged: `de-05`, where the rules take "Jahre
  Erfahrung" for a name because German capitalises nouns, and `en-06`, where the judge
  objects to "engineers" for the profile's "developers".

## What it doesn't say

The sentences were written by hand for this test, and by someone who knew the
rules. A model's own inventions are often subtler, and a real e-mail has
fewer of them. With 60 sentences, one sentence more or less moves a kind by 8 to
25 points. Read the table as "which kinds get through", not as a rate to expect
on real e-mails. The set covers sentences in e-mails; the employer, title, date
and skill fields of a CV have their own tests in `tests/unit/test_documents.py`.

## Run it again

```bash
python scripts/eval_consistency.py            # the rules, offline
python scripts/eval_consistency.py --judge    # plus the model: four calls
```

`tests/unit/test_eval_consistency.py` holds the figures of the rules, so a
change to the check that moves them fails the suite. The judge's figures depend
on the model: run them again when `DREAMJOB_LLM_MODEL_STRONG` changes.
