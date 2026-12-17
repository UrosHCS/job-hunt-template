---
name: unslop
description: Remove AI writing patterns from text before it is saved or shown. Use on every piece of prose written in this repo.
---

# Unslop

Run the `t3-pstack:unslop` skill (`/t3-pstack:unslop`) on the text, then apply its rewrite.

If your host can't invoke it by name (Codex, other providers), read the file and follow it: `~/.claude/plugins/cache/t3-pstack/t3-pstack/<version>/skills/unslop/SKILL.md`, highest version.

If that file is missing, apply the rules below. They copy the plugin's rules in short form and keep its numbers, so a citation like "rule 13" means the same rule in both places. The plugin has no rules 1, 2, 4, 6 or 21.

## Rules when the plugin is missing

Scan the text for these patterns, then rewrite it. Keep the meaning and the intended tone.

3. No trailing "-ing" phrase that adds no fact ("highlighting...", "ensuring...").
5. No vague attribution ("experts believe"). Name the source or delete the claim.
7. No AI vocabulary: additionally, crucial, delve, enhance, foster, landscape, pivotal, showcase, testament, underscore, vibrant.
8. Say "is" or "has", not "serves as", "stands as", "boasts" or "features".
9. No "not just X, but Y". State the point.
10. Don't force ideas into threes.
11. One name per thing. Repeat it.
12. No "from X to Y" unless X and Y sit on a real scale.
13. No em dashes, en dashes, or hyphens used as dashes, and no parentheses in their place. Use a period or a comma.
14. A colon goes before a list or an example, never mid-sentence as a connector.
15. Don't bold every proper noun or acronym.
16. No bold label and colon that restates its line. A bold lead-in that ends in a period and adds new detail is fine.
17. Sentence case headings.
18. No decorative emojis.
19. Straight quotes.
20. No chatbot phrases ("I hope this helps!", "Let me know if...").
22. No praise or agreement openers. Respond directly.
23. Cut filler. "In order to" becomes "to". Delete "it is important to note that".
24. One hedge at most: "may".
25. No generic conclusions. State specific plans or facts.
26. No abstract metaphor nouns: substrate, wedge, vector, nexus, primitive, harness, surface, scaffolding, paradigm, ratchet, north star, flywheel. Use the concrete word.
27. Say what it does, not how it feels. Name the mechanism or the number. Cut a sentence that could appear unchanged in another project's docs.
28. One idea per sentence. Split a sentence the reader has to reread.
29. Active voice. Name the actor unless it is unknown or doesn't matter.
30. Cut adverbs or use a stronger verb. Give the number.
31. Use the plain word: "use", not "utilize" or "leverage".
32. No metaphor, aphorism, personified code, or figurative verb where a literal phrase exists.
33. Write whole sentences with their articles and verbs. Spell out arrows and abbreviations.

## Limits in this repo

- Unslopping never changes a fact, number, date, employer or title. After a CV edit, run `python3 scripts/check_cv_facts.py <cv.md>` again.
- The ad title in an adapted CV stays character for character as the ad writes it.
- Don't rewrite text the answer bank says to paste word for word, such as the fixed part of a tier 1 cover letter (`workspace/answers/set-a/long/cover-letter.md`).
