# Token Usage and Cost Analysis

- **Run Scope**: Full-Dataset Scored Run
- **Requests Processed**: 500
- **Provider**: `openai_compatible`
- **Total Model Calls**: 1,027
- **Total Input Tokens**: 6,335,184
- **Total Cached Input Tokens**: 1,955,968
- **Total Output Tokens**: 470,164
- **Total Tokens**: 6,805,348
- **Average Tokens per Request**: 13,610.7
- **Estimated Total Cost (USD)**: `$7.8518`
- **Estimated Cost per Request (USD)**: `$0.015704`

## Per-Model Breakdown

| Provider | Model | Calls | Input Tokens | Cached Input Tokens | Output Tokens | Total Tokens | Avg Tokens / Req | Estimated Cost (USD) | Est. Cost / Req (USD) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `openai_compatible` | `gpt-6-luna` | 633 | 2,387,192 | 0 | 249,965 | 2,637,157 | 5,274.3 | `$1.5685` | `$0.003137` |
| `openai_compatible` | `grok-4-7` | 394 | 3,947,992 | 1,955,968 | 220,199 | 4,168,191 | 8,336.4 | `$6.2832` | `$0.012566` |
| **TOTAL** | **All Models** | **1,027** | **6,335,184** | **1,955,968** | **470,164** | **6,805,348** | **13,610.7** | **`$7.8518`** | **`$0.015704`** |

## Notes

Generated automatically from `marketing_requests.csv` (500 requests) in 1179.5s using `concurrency=8` and `sha256` media manifest caching. Token counts come verbatim from OpenAI-compatible API `usage` responses; estimated USD costs use the configurable per-1M-token rates in `config.example.yaml`.
