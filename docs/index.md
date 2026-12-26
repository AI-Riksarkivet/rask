---
title: rask
description: "What rask is, what each of its parts does, and where to read on."
---

# rask

--8<-- "README.md:what"

![The console, showing which tables a table was made from and by which jobs](assets/console/lineage.webp)

--8<-- "README.md:parts"

## Where to go next

<div class="grid cards" markdown>

-   __You read or write tables__

    ---

    [The console](getting-started/console.md), page by page. [Use rask from Python](getting-started/python.md).
    What a write must fulfil: [write governance](WRITE-GOVERNANCE.md) and [the data contract](DATA-CONTRACT.md).
    Where data came from: [lineage](LINEAGE.md).

-   __You run it__

    ---

    [Quick start](getting-started/index.md) on one machine. [Deployment](architecture/deployment.md) and
    [what the platform brings](OPERATORS.md). When something fails: [the on-call runbook](runbooks/RUNBOOK-oncall.md).

-   __You build something beside it__

    ---

    [Commit events](COMMIT-EVENTS.md) tell a pipeline, a lineage tool or a notifier what changed.
    [The API](API.md) and [maintenance jobs](MAINTENANCE-JOBS.md) you run yourself.

-   __You work on rask__

    ---

    [Architecture](architecture/index.md), [the repository's layout](architecture/layout.md) and
    [contributing](contributions/CONTRIBUTING.md). Why it is as it is: [the decisions](adr/README.md).

</div>
