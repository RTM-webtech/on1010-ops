# on1010-ops

Standalone operations scripts for [ON1010](https://on1010.com).

This repository exists so that scheduled automation can fetch a script at run time
instead of carrying a pasted copy of it. A pasted copy has no way to stay in sync and
no way to announce that it has gone stale. A fetched one cannot drift, because there is
only ever one of it.

## Contents

### `on1010_qa_audit.py`

An outside-in health check for on1010.com. It runs from outside the system and asks only
what an anonymous visitor could ask. It imports no application code and reads no
application state, so where the system's belief and the public reality disagree, that
gap is reported as a finding.

```
python3 on1010_qa_audit.py           # human-readable
python3 on1010_qa_audit.py --json    # machine-readable
```

Exit code 0 means clean. Exit code 1 means something needs a human.

Requires Python 3.9 or newer and the `requests` package. Read-only, holds no
credentials, and costs nothing to run.

## Contents policy

Everything in this repository is safe to be public. No API keys, no tokens, no
credentials, no customer data, and no internal incident history. Design notes and
operational history are kept privately, outside this repository.

Anything that needs a secret does not belong here.
