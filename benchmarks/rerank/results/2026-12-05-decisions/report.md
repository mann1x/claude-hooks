# Decision rerank bench (ch-37)

12 prompts, 12 with a non-empty pool; 35 grade-2 decisions in all pools; top 3.

| arm | shown / prompt | precision (>=1) | grade-2 shown | unrelated shown |
|---|---|---|---|---|
| cosine >= 0.56 | 2.50 | 0.900 | 12 of 35 | 3 |
| rerank floor 0.0 | 3.00 | 0.917 | 19 of 35 | 3 |
| rerank floor 0.05 | 3.00 | 0.917 | 19 of 35 | 3 |
| rerank floor 0.1 | 2.83 | 0.912 | 18 of 35 | 3 |
| rerank floor 0.2 | 2.58 | 0.903 | 17 of 35 | 3 |
| rerank floor 0.3 | 2.00 | 0.917 | 14 of 35 | 2 |
