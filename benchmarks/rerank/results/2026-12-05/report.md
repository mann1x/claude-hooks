# Recall rerank bench (ch-37)

40 prompts, 38 with at least one related passage in the pool; top 5; judge grades 0/1/2.

| arm | nDCG@k | precision@k | unrelated shown / prompt | a grade-2 in top k | grade-2 first |
|---|---|---|---|---|---|
| baseline | 0.678 | 0.695 | 1.53 | 63% | 42% |
| reranked | 0.778 | 0.758 | 1.21 | 66% | 53% |

Floor on the reranker's probability (reranked top k):

| floor | kept / prompt | precision of kept | grade-2 kept |
|---|---|---|---|
| 0.0 | 5.00 | 0.758 | 56 of 93 |
| 0.05 | 4.84 | 0.772 | 55 of 93 |
| 0.1 | 4.11 | 0.814 | 53 of 93 |
| 0.2 | 3.45 | 0.893 | 52 of 93 |
| 0.3 | 2.97 | 0.894 | 43 of 93 |
| 0.4 | 2.55 | 0.897 | 37 of 93 |
| 0.5 | 1.39 | 0.962 | 26 of 93 |
