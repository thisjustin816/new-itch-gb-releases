# Model freshness

When starting work here, check the latest [Weekly model watch](https://github.com/thisjustin816/new-itch-gb-releases/actions/workflows/model-watch.yml) run on main and its summary. Compare its production tag and digest with the scan configuration, repository variables when accessible, and defaults in `local_model.py`. Flag a missing, failed, mismatched or more than eight-day-old check. If variables are unavailable, check the latest inference log and say what remains unverified.

This is a quick status check. Do not start a benchmark for routine edits. The watch checks the reviewed Ollama Instruct tag and its moving alias weekly, reusing successful comparisons for up to 90 days. Review new digests, licenses and CPU compatibility before changing the allowlist. Use development labels for comparisons. Reserve the holdout for a single finished proposal and get explicit approval before changing the production pin.
