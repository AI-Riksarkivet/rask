"""Table maintenance: expires superseded versions, lists the tables due a rewrite, reports drift and ends expired drops.

It compacts nothing and builds or optimizes no index: a job outside the lakehouse does, from the due list the catalog
serves. Run it with `python -m maintenance.worker`.
"""
