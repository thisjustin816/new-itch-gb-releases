# Frozen holdout audit

Candidate frozen at b72d96c36394cc99a2344998e7fdd402f708795f before inspecting holdout sources. 44 of 50 creator pages independently inspected; 6 unavailable via web access remain provisional and excluded from primary source-reviewed metrics. Corrected Anguna and Monkey Warp to false, Chibi Sherlock to true; class balance now 24 eligible / 26 excluded. No candidate changes based on holdout. Workflow auto-starts after the specified candidate development run succeeds and only proceeds if paired accuracy improves, recall does not decrease, and coverage does not decrease. A skipped gate is not a passing holdout. Compare both frozen classifiers against the same fetched HTML, show source-reviewed and provisional-inclusive metrics separately. Holdout evaluation does not access production SQLite or credentials. A separate credentials check creates and revokes a temporary session without publishing.

## User confirmations

All six previously provisional cases were confirmed by the user on 2026-12-15; Snowfall also explicitly mentions GBDK-2020. No verdicts changed in this round. All 50 labels are now reviewed (44 source-reviewed, 6 user-reviewed); no candidate changes.
