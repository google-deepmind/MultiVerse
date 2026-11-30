---
name: Bug report
about: Something in the evaluation code, a harness integration, or a GUI does not work
---

**What happened, and what you expected**


**The command**

```bash

```

**Versions**

- Commit (`git rev-parse HEAD`):
- API version (`--api_version`):
- Data version (`--data_version`):

**The run's `run_metadata.json`**

Attach the file from the run's folder under `output/results/`, or paste it.

**Before you post**

- [ ] The text and the files hold no API key or token.
- [ ] No task data, trajectory, or result is pasted without its canary; where possible the `task_id` is named instead. See [CANARY.md](https://github.com/google-deepmind/MultiVerse/blob/main/CANARY.md).

To report a problem with a task, name its `task_id` and the data version. To add results to the leaderboard, use `multiverse submit`; see the [submission guide](https://github.com/google-deepmind/MultiVerse/blob/main/docs/leaderboard-submission.md).
