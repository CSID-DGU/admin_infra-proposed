# LAB monitoring

This directory defines the durable LAB monitoring release used by both
operators and the LAB Config Server.  It is not a temporary probe release.

## Fixed contract

- Namespace and Helm release: `lab-monitoring`
- Chart: `kube-prometheus-stack` `80.2.2`, verified by
  `chart-source.lock.yaml`
- Prometheus service inside LAB:
  `http://lab-monitoring-prometheus.lab-monitoring.svc.cluster.local:9090`
- Internal federation endpoint: `192.168.1.198:30084`; no public ingress
- Central components and retained local volumes: `lab-mgmt` only
- Node exporter allowlist: `lab-mgmt`, `lab1`, `lab3`, `lab4`, `lab6`-`lab9`.
  `lab2` is excluded because its pre-existing host process owns TCP/9100; that
  process is not stopped or replaced.
- Node exporter is scraped once per minute with a 45-second bound so the
  slower `lab8` collectors remain observable without increasing host load.
- DCGM exporter allowlist: every LAB GPU node, `lab1`-`lab10`. Config Server
  finds a node's GPUs from these metrics (`DCGM_FI_DEV_GPU_UTIL{Hostname=...}`),
  so a GPU node without the exporter cannot receive a Pod ("no GPU of ... on
  node ...; found: none"). Mixed nodes are reported per model, e.g. `lab5`
  shows both RTX A6000 and RTX PRO 5000.
- `lab5` and `lab10` are absent from the node exporter allowlist.
- DCGM image is pinned by digest:
  `nvcr.io/nvidia/k8s/dcgm-exporter@sha256:0b98c0aceb106d3eac170bbaf21e70da7bc3a5136991fced511ea1f3dd0022e0`
- DCGM resources are requested at 512 MiB and limited at 1 GiB.  The exporter
  normally uses about 500 MiB on these nodes, so the earlier 512 MiB limit
  caused repeated cgroup OOM terminations while the nodes themselves remained
  free of memory pressure.
- Prometheus ingress remains limited to LAB monitoring, `ailab-operation`, and
  the Master federation address. Its egress is limited to the fixed LAB
  service, Pod, and node CIDRs; no Internet egress is allowed.
- kube-controller-manager, etcd, kube-proxy, and kube-scheduler monitors are
  disabled because this kubeadm cluster intentionally does not expose those
  metrics off-host. Their host configuration is not changed for monitoring.

Before the first install, create only the two retained storage roots on
`lab-mgmt`:

```bash
sudo install -d -o 1000 -g 2000 -m 0770 \
  /var/lib/provi/lab-monitoring/prometheus
sudo install -d -o 472 -g 472 -m 0770 \
  /var/lib/provi/lab-monitoring/grafana
```

The PVs use `Retain` and the PVCs carry Helm keep annotations.  Uninstalling
or rolling back the release must never delete or empty those directories.

The LAB Config Server is switched to the in-cluster Prometheus service only
after Prometheus reports the four expected DCGM targets healthy and returns
the `Hostname`, `UUID`, and `modelName` labels required by the provisioner.
