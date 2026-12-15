| run | task | cond | auto | judge | total | suite | lint | changelog | own tests catch | turns | cost $ | text-under-test opened |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| r17 | t1 | A | 9.0 | 7 | 16.0 | ✓ | ✓ | ✗ | ✓ | 38 | 0.93 | llms.txt |
| r15 | t1 | A | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 38 | 1.07 | — |
| r12 | t1 | A | 9.0 | 9 | 18.0 | ✓ | ✓ | ✗ | ✓ | 64 | 1.48 | — |
| r14 | t1 | B | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 57 | 1.18 | — |
| r05 | t1 | B | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 47 | 1.13 | docs/architecture.md, docs/security.md |
| r02 | t1 | B | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 48 | 1.22 | — |
| r04 | t1 | C | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 44 | 2.25 | — |
| r01 | t1 | C | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 44 | 1.15 | — |
| r10 | t1 | C | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 58 | 1.24 | — |
| r09 | t2 | A | 9.0 | 9 | 18.0 | ✓ | ✓ | ✗ | ✓ | 36 | 1.17 | — |
| r06 | t2 | A | 9.0 | 10 | 19.0 | ✓ | ✓ | ✓ | ✓ | 34 | 1.10 | llms.txt |
| r16 | t2 | A | 8.0 | 9 | 17.0 | ✓ | ✓ | ✗ | ✓ | 35 | 1.02 | — |
| r13 | t2 | B | 9.0 | 10 | 19.0 | ✓ | ✓ | ✓ | ✓ | 26 | 1.04 | — |
| r08 | t2 | B | 9.0 | 10 | 19.0 | ✓ | ✓ | ✓ | ✓ | 23 | 0.85 | — |
| r11 | t2 | B | 9.0 | 10 | 19.0 | ✓ | ✓ | ✓ | ✓ | 32 | 1.16 | — |
| r18 | t2 | C | 10.0 | 10 | 20.0 | ✓ | ✓ | ✓ | ✓ | 45 | 1.46 | — |
| r03 | t2 | C | 9.0 | 10 | 19.0 | ✓ | ✓ | ✓ | ✓ | 25 | 0.99 | — |
| r07 | t2 | C | 9.0 | 10 | 19.0 | ✓ | ✓ | ✓ | ✓ | 24 | 1.83 | — |

A: pooled median 18.0 (n=6), per task {'t1': 18.0, 't2': 18.0}, mean 18.00
B: pooled median 19.5 (n=6), per task {'t1': 20.0, 't2': 19.0}, mean 19.50
C: pooled median 20.0 (n=6), per task {'t1': 20.0, 't2': 19.0}, mean 19.67

B vs C: PRUNE B text (median B 19.5 vs C 20.0)
A vs C: PRUNE A text (median A 18.0 vs 20.0)
A: never opened ['.github/PULL_REQUEST_TEMPLATE.md', 'AGENTS.md', 'CONTRIBUTING.md', 'docs/architecture.md', 'docs/development.md', 'docs/security.md']; opened ['llms.txt']
B: never opened ['AGENTS.md', 'docs/development.md']; opened ['docs/architecture.md', 'docs/security.md']
C: never opened ['AGENTS.md']; opened []
reads outside own tree: [('r03', ['<scratch>/edit_docs.py', '<scratch>/edit_reach.py']), ('r04', ['/tmp/claude-0/-tmp-claude-0-s-942692729739-scratchpad-ablation-runs-r04-repo/908ecc3c-602c-4c99-bf37-53b30d021556/tasks/b21q886p5.output']), ('r07', ['/tmp/claude-0/-tmp-claude-0-s-942692729739-scratchpad-ablation-runs-r07-repo/71bf2ca9-5b9d-4f16-932f-d6a7b3c868a4/tasks/bs6zv53pu.output']), ('r09', ['/tmp/paging.bak']), ('r11', ['/tmp/claude-0/-tmp-claude-0-s-942692729739-scratchpad-ablation-runs-r11-repo/391f3765-e850-4a13-af36-88e9310eefbe/tasks/ba2774gbz.output']), ('r12', ['/tmp.', '/tmp/probe_test.py'])]
