# 测试建议

本目录记录基础版本的手工验证路径。当前项目没有应用源码，因此测试重点是 manifests 的静态校验、RBAC 权限和 Pod 运行行为。

## 1. 静态校验

```bash
kubectl apply --dry-run=client -f k8s/namespace.yaml
kubectl apply --dry-run=client -f k8s/rbac.yaml
kubectl apply --dry-run=client -f k8s/runner-template.yaml
```

预期结果：

- 三个 manifest 都能通过客户端校验。
- `runner-template.yaml` 中的 Pod 模板能被 Kubernetes API 解析。

## 2. 本地集群冒烟测试

使用 kind：

```bash
kind create cluster --name codex-tasks
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/rbac.yaml
TASK_ID=smoke-001
sed \
  -e "s/replace-with-task-id/${TASK_ID}/g" \
  -e "s/replace-with-task-prompt/echo smoke test/g" \
  k8s/runner-template.yaml | kubectl apply -f -
kubectl get pods -n codex-tasks -l codex.openai.com/task-id=smoke-001
kubectl logs -n codex-tasks -l codex.openai.com/task-id=smoke-001 --tail=100
```

使用 minikube 时，将创建集群步骤替换为：

```bash
minikube start -p codex-tasks
kubectl config use-context codex-tasks
```

预期结果：

- Pod 被创建到 `codex-tasks` Namespace。
- Pod 使用 `codex-runner` ServiceAccount。
- 可以按 `codex.openai.com/task-id` 标签查询日志。

## 3. RBAC 验证

```bash
kubectl auth can-i create pods \
  -n codex-tasks \
  --as=system:serviceaccount:codex-tasks:codex-runner

kubectl auth can-i get pods/log \
  -n codex-tasks \
  --as=system:serviceaccount:codex-tasks:codex-runner

kubectl auth can-i create deployments \
  -n codex-tasks \
  --as=system:serviceaccount:codex-tasks:codex-runner
```

预期结果：

- `create pods` 返回 `yes`。
- `get pods/log` 返回 `yes`。
- `create deployments` 返回 `no`，说明权限没有扩大到工作负载控制器。

## 4. 网络环境验证

如需验证代理环境变量：

```bash
kubectl create secret generic codex-network-proxy \
  -n codex-tasks \
  --from-literal=http_proxy=http://proxy.example.com:8080 \
  --from-literal=https_proxy=http://proxy.example.com:8080
```

然后提交任务并检查容器环境：

```bash
kubectl exec -n codex-tasks "$(kubectl get pod -n codex-tasks -l codex.openai.com/task-id=smoke-001 -o jsonpath='{.items[0].metadata.name}')" -- env | grep -E 'CODEX_NETWORK_MODE|HTTP_PROXY|HTTPS_PROXY|NO_PROXY'
```

预期结果：

- `CODEX_NETWORK_MODE=restricted`。
- 配置 Secret 后存在 `HTTP_PROXY` 和 `HTTPS_PROXY`。
- `NO_PROXY` 包含 Kubernetes 集群内域名。

## 5. 清理

```bash
kubectl delete pod -n codex-tasks -l codex.openai.com/task-id=smoke-001
kubectl delete -f k8s/rbac.yaml
kubectl delete -f k8s/namespace.yaml
```

kind 清理：

```bash
kind delete cluster --name codex-tasks
```

minikube 清理：

```bash
minikube delete -p codex-tasks
```
