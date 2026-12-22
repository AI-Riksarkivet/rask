"""Every process that reaches the platform's object store checks its certificate against the one file `objectStore.ca` names.

boto3 takes its roots from the file `RASK_S3_CA_BUNDLE` names, and pylance and pyarrow from `SSL_CERT_FILE`, so a pod
given only the first would sign in to the store and then fail every table open.
"""

from tests.chart.chart_render import PROD_ARGS, containers, env_of, pod_template, render


def test_each_container_holding_a_store_session_names_the_mounted_ca_to_every_client() -> None:
    chart = render(*PROD_ARGS, "--set-string", "objectStore.ca.configMap=platform-roots", "--set-string", "objectStore.ca.key=roots.pem")

    held = {
        (
            env_of(container).get("RASK_S3_CA_BUNDLE"),
            env_of(container).get("SSL_CERT_FILE"),
            tuple(mount["mountPath"] for mount in container["volumeMounts"] if mount["name"] == "object-store-ca"),
        )
        for _, _, container in containers(chart)
        if any(name.endswith("_S3_STS_ENDPOINT") for name in env_of(container))
    }
    mounted = {
        (volume["configMap"]["name"], item["key"], item["path"])
        for doc in chart
        if (template := pod_template(doc)) is not None
        for volume in template["spec"].get("volumes") or []
        if volume["name"] == "object-store-ca"
        for item in volume["configMap"]["items"]
    }

    file = "/etc/rask/object-store-ca/ca.crt"
    assert (held, mounted) == ({(file, file, ("/etc/rask/object-store-ca",))}, {("platform-roots", "roots.pem", "ca.crt")})
