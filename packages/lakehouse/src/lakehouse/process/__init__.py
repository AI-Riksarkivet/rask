"""What a lakehouse process is and says about itself while it runs: its loops, lifecycle, probes and logs (ADR 0203).

The rest of the library builds on this package, so it imports nothing of it but the probes' bodies
(`lakehouse.schemas.health`). Build a dependency that names the bus or the store beside the bus or the store.
"""
