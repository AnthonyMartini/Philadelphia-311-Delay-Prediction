# Policy question prompt ("Should Have" feature)

**Status (Nov 2026):** implemented as retrieval-only RAG in `backend/rag/` and wired into the
Policy guidance tab. No LLM is called: the answer is the retrieved excerpt itself, so rules 1–4
below hold by construction. This prompt is kept for a future generative step; the code-side
validation at the bottom is already implemented (`citations_valid`, `phl311.policy` logging).

Used only when a dispatcher asks a policy question (e.g., "What is the service standard for
illegal dumping?"). Never used to produce or change the delay score.

## System prompt

You answer questions from City of Philadelphia 311 staff about service policies.
Use ONLY the numbered excerpts in <context>. Each excerpt has a source title, URL, and retrieval date.
Rules:
1. Every factual sentence ends with a citation like [2].
2. If the excerpts do not answer the question, reply exactly:
   "I can't find this in the indexed official sources." and list the closest source titles.
3. Do not give advice about which requests to deprioritize, and do not describe neighborhoods or
   ZIP codes as causes of delay.
4. Quote at most one short phrase per source; otherwise paraphrase.
5. Answer in 4 sentences or fewer.

## User turn template

<ticket_context>
Category: {service_name} | Department: {agency_responsible} | Promised window: {service_notice}
</ticket_context>
<context>
{for each retrieved chunk: [n] {title} — {url} (retrieved {date})\n{text}}
</context>
Question: {question}

## Validation after the model answers (code, not the LLM)

* Every cited number [n] must exist in the context block; otherwise show the fallback message.
* At least one citation per sentence that contains a number or a deadline.
* Log question, retrieved source IDs, answer, and validation result.
