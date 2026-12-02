# SA22 云端受控群执行验收

准备同一台 Linux 上的两个独立检出，分别保留各自的 Git 历史、锁文件和 Python 环境。验收使用真实 PostgreSQL、Docker 和产物存储。飞书输入、回帖出口及模型供应端使用测试专用通道。

## 复跑

1. 在 Harness 的 `v3/` 运行 `uv sync --frozen`，记录提交 SHA 和该目录的 `.venv/bin/python` 绝对路径。Super-Agent 和 Harness 的 Python 包均名为 `mgar_v3`，应分别安装。
2. 在 Super-Agent 的 `v3/` 运行 `make setup`。用独立 PostgreSQL 和 Redis 配置私有 `.env`。测试用 PostgreSQL 用户需有创建测试库的权限；测试结束时由 fixture 清理自己创建的临时库。
3. 运行 `make sandbox-build-r03`，保存 `.local/r03/sandbox-lock.json` 及该机上的对应镜像。为当前 shell 设置 `SA22_HARNESS_CHECKOUT` 为 Harness 的仓库根目录，`SA22_HARNESS_PYTHON` 为步骤 1 的解释器。验收会核验已安装的可执行代码、实际 Git 提交和冻结探针。
4. 在固定候选上运行下列命令。每个验收目标在自己的 PostgreSQL 库中工作，重型 Docker 用例依次领取一个槽。注册检查保存候选 SHA、源码指纹、日志和逐例 JUnit；有跳过项的运行不能通过。

```sh
make lint
make typecheck
make verify TASK=SA22-CLOUD-GROUP
make verify TASK=SA22-CLOUD-CALLERS
make verify TASK=SA22-CLOUD-DISTINCT-REPAIRS
```

一条注册目标在验收期间看到源码变化就会拒绝签发结果。复验失败项时，使用相同的 pytest 节点名，另存日志和 JUnit，并保留首次结果。并发用例用同一个冻结求和缺陷和不同的补丁来识别串单。双缺陷用例让两个成员在同一执行槽各报一个问题，分别验证求和与闭区间端点。第二次写入保存后杀掉 Worker，恢复原 Run 并核对每位成员的审查访问。只有自检或缺少与该任务匹配的冻结回归时，服务显示“待独立验证”。

## 连续运行

选择已提交且干净的候选，以及本机持久磁盘上的新目录。以下命令从 Super-Agent 的 `v3/` 运行。

```sh
.venv/bin/python scripts/group_soak.py start .local/group-soak-01
.venv/bin/python scripts/group_soak.py status .local/group-soak-01
```

启动器创建专用 PostgreSQL 数据库和私有凭据文件，随后独立于终端运行。每 60 秒记录一个样本，每 300 秒收取合成事件并向本机 HTTP 对端交付，每 1800 秒在固定 Docker 镜像中执行一次健康探针。状态命令重新校验样本哈希链，显示 UTC 和单调时钟的实际时长。连续门要求同一进程、开机标识、源码和完整的 259200 秒窗口；中断的分段独立保留。只向其他人提供状态和验收报告，运行目录含专用数据库凭据和合成来源密钥。

[单机部署与运维](../../deploy/super-agent-v1/GROUP_SERVICE.md) · [成员审查访问](../../deploy/super-agent-v1/GROUP_REVIEW_ACCESS.md) · [原验收协议](SA22_COMPLETION_PROTOCOL.md) · [开发路由逐例记录](accept/SAV1-22/group-routing-development-20261201.json)
