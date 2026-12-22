"""How a lakehouse process reaches its object store and signs its calls.

Re-export nothing here: a settings module imports `endpoint_scheme`, and must not load boto3 or pyarrow with it.
"""
