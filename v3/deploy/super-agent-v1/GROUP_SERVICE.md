# 单机飞书群执行服务

在常开 Linux 主机上部署一个 Controller。它在同一个 PostgreSQL advisory lock 下处理收件、领取与回帖；每条代码命令由现有 Docker Broker 在独立、断网、只读或按路径授权的沙箱中执行。Redis 用作缓存。PG 数据使用 Compose 命名卷，工作区、验证 CAS、收件密钥及账本在进程重启后继续使用。

## 从空主机启动 Shadow

主机需要 Git、uv、Python 3.12、Docker Engine、Compose 和 systemd。以下代码从检出的 `v3/` 运行。服务账号固定为 `mgar-sa20-controller`；部署目录为 `/opt/mgar-sa20/v3`。首次安装时创建该无交互账号并将源码部署到上述目录，让账号可读执行代码和锁定的虚拟环境。为该账号提供可运行仓库 Broker 的 Docker socket，项目代码只进入隔离容器。

1. 运行 `uv sync --frozen`。用 `docker pull golang:1.27.1-bookworm` 准备锁定构建使用的基础镜像，再运行 `make sandbox-build`。记录 `.local/r03/sandbox-lock.json` 的完整镜像 ID。
2. 按本目录 SA20 模板创建 `/etc/mgar-sa20/controller`、`/var/lib/mgar-sa20/controller`，生成私有 PG 密码文件 `pg.password`、本机令牌和 `server.env`。设置 `MGAR_V3_DATABASE_URL` 为同一密码，端口 15432；Redis 地址使用回环 16379。数据卷随服务停止保留。控制器写数据目录，程序目录以只读方式运行。
3. 将 `group.shadow.json` 安装为 `/etc/mgar-sa20/controller/group.json`，将文件所有者设为服务账号、权限设为 0600。先不开源连接，模型及外发开关保持 0。独立组部署可去掉 `server.env` 中未配置的 SA20 components.json 和 HTTPS 示例项。把 `systemd/mgar-group.service` 安装到 `/etc/systemd/system/`。
4. 启动依赖并以服务账号在相同环境中迁移。然后启动控制器。

```sh
docker compose --project-name magr-group -f deploy/super-agent-v1/compose.yaml up -d --wait
systemd-run --wait --pipe --collect --uid=mgar-sa20-controller \
  --working-directory=/opt/mgar-sa20/v3 \
  -p EnvironmentFile=/etc/mgar-sa20/controller/server.env \
  /opt/mgar-sa20/v3/.venv/bin/python -m mgar_v3.store.migrate
sudo deploy/super-agent-v1/group-host.sh start
```

控制台为 `http://127.0.0.1:18080`。通过宿主回环或 SSH 隧道创建首个 Owner。该 unit 与 SA20 默认 Controller 互斥；同一 PG 同时只运行一个写者。停止、重启、服务状态分别使用 `group-host.sh stop|restart|status`。Compose 的重启策略与 systemd enable 共同支持主机重启。保护和备份 PG、数据目录、当前镜像 lock 以及 group.json 中的正文密钥。

## 绑定来源和授权

Owner 在原控制台登记飞书来源、bot、允许的群、发起人及仓库授权；给群成员建立已验证的平台身份映射，授权原生 @ 和已选话题，配置目前有效的 Ingress generation。为自动执行签署 `auto_repair` 策略、带价格的项目与组织预算、一槽 Scheduler 配置与固定仓库操作授权。原回复配置的 `destination`、`additional_destinations` 和策略 `notification.destinations` 需覆盖允许的原话题，`content_classes` 选择 `coding_admission`、`coding_result` 和所需的状态/澄清类型。设置 `MGAR_V3_WEB_PUBLIC_ORIGIN` 为团队可达的固定 HTTPS 域，按 SA20 反向代理配置向有仓库权限的审查者提供链接。申请人身份绑定和撤权见[审查访问](GROUP_REVIEW_ACCESS.md)。

group.json 的原生配置类型为 `mgar_v3.super_agent.source_group_service.GroupConfig`。下列命令可生成含字段类型、必填项与约束的当前 JSON Schema。

```sh
.venv/bin/python -c 'import json; from mgar_v3.super_agent.source_group_service import GroupConfig; print(json.dumps(GroupConfig.model_json_schema(), indent=2))'
```

- `source` 固定 Source UUID、Feishu 配置 revision、Ingress generation、接收起止 UTC 时间、仓库名和完整基线 SHA。`app_secret`、`verification_token`、`encrypt_key` 来自同一应用。`ingress_body_key` 填原安装的 Fernet 密钥；新安装生成一次并私密保存，升级时沿用。服务端 `owner_cookie` 为有效的既有 Owner 会话，写入私有配置。会话默认七天，到期或被撤销后，换用本人重新登录取得的会话并重启。关闭个人客户端不结束已签发的后台授权。
- Shadow 中启用 `live_socket` 会使用官方 SDK 出站长连接；只在来源、连接窗口和真实平台测试许可均有效时配置。Shadow 只记录路由观察。切换 active 时将 `receive_from` 明确设到开放窗口，已写入 Shadow 的事件不会因切换模式自动执行。
- `source.profile` 固定人员、源目录、独立状态目录、精确 commit/tree、仓库 ID、路径、回归命令、cwd、Docker 镜像摘要、已复核的 H12 证据指纹以及预算价格。`source_root` 是负责人选定的 Git 快照；`state_root` 应在持久数据目录，沙箱不挂载控制器配置。启用独立验证时按 `RepairVerifierConfig` 固定两个仓库的真实 SHA、Harness Python、镜像 lock、冻结探针、原有测试清单及基线树。将预先复核的需求摘要放入 `repair_verifier.requirement_sha256s`。原始需求使用 `source_group_verifier.requirement_sha256`，已有授权补充时由 `current_requirement` 绑定原始摘要和当前上下文修订。空列表或不匹配时保留“待验证”。每个不同受信清单均须重新签发 profile。
- 默认模式在安装和恢复时核对 `source_root` 的规范上游 GitHub origin、HEAD、Git 树，以及 Broker 能读到的全部常规文件与各自的提交 blob。工作区需干净；Git 忽略的额外文件、变更的字节/可执行位或符号链接均会阻止签发。状态目录须位于代码树外。
- 使用预先审查过的代码投影时，`source.profile.projection` 必须同时填写 `upstream_checkout`（真实上游仓库的固定 checkout）、`materialized_commit`（投影本身的 Git SHA）、`materialized_tree_sha256`（投影的 H03 工作树 SHA-256）。两份身份分开校验，首次签发和恢复都要核对实际注册/materialized 快照与该冻结值，原注册及权限不被替换。
- 分别设置项目所允许的实际模型/平台能力以及部署开关 `MGAR_V3_ALLOW_PAID`、`MGAR_V3_ALLOW_EXTERNAL_WRITE`，实际模型凭据通过私有环境提供。设置 `mode=active`、`worker_enabled=true`、`dispatcher_enabled=true` 后重启。平台开关与 PG 预算、路径及逐次授权一起检查。将 `admission_enabled` 设为 false 可暂停新建任务，同时继续按任务号查询、取消及处理在途记录。设置 `intake_enabled=false` 可暂停整个路由循环。

本组服务响应编码、跟进、状态查询和控制。原只读仓库问答服务可单独配置。

将当前 Owner 会话保存为自己的 0600 JSON（只含 `owner_cookie`），再运行：

```sh
.venv/bin/python scripts/groupctl.py --session /private/session.json status
.venv/bin/python scripts/groupctl.py --session /private/session.json install-profile
.venv/bin/python scripts/groupctl.py --session /private/session.json grant TRIAL_UUID
.venv/bin/python scripts/groupctl.py --session /private/session.json grant TRIAL_UUID --change /private/change.json
```

首次 install 在原有 PG 账本安装短期编码 profile，并返回 UUID。重启按原清单及 registry 恢复。日常项目授权通过 `grant --change` 单独签署；例如 `{"expected_revision":0,"enabled":true,"valid_until":"2027-01-10T12:00:00Z","review_ref":"team review 145"}`。同范围续期使用读出的当前 revision；撤权提交 `enabled:false`。每次签署保留历史，变更人员、仓库、策略或预算不得沿用旧签名。状态查询遵循独立的来源与通知许可，编码授权到期后仍可查询保留的任务。

`status` 单独返回平台连接、是否可接任务、授权执行槽、回帖能力与最近失败原因。受理、查询、补充、执行和回帖分别使用 PG 的权威记录；通知必须在最终发送前再次校验。平台回执和费用未知可使用原 SA20 指标与 incidents 入口对账。

`groupctl status` 的 `diagnostics` 在一次 PG 查询中按当前项目与飞书 Source 取样，可在平台离线时查看：

- `ingress.received_to_routed_seconds` 是当前模式最近一个已路由输入从 **PG 收件持久化** 到 **路由决策持久化** 的秒数，`last_routed_at` 是该决策的时间。尚无样本时均为空。
- `queue.queued` 是正在排队的项数，`oldest_wait_seconds` 是最早一项至取样时的等待秒数。队列空时等待值为空。
- `coding_model.unknown_calls` 与 `unknown_reserved_micros` 来自本源编码 Run 的实际模型账本，`outstanding_reserved_micros` 总计 reserved 与 unknown 占款；金额单位为百万分之一美元。
- `replies.pending` 计 ready 与 dispatching，`failed`、`unknown` 对应失败与待核对的 Outbox。`latest_failure_code` 记录最近拒收、回执未知、授权阻断或恢复待核对的结果码，`latest_failure_at` 给出发生时间。各项取样只读元数据，不打开消息正文。

同一仓库里有多个缺陷时，负责人可在同一份 `repair_verifier` 中预置 `additional_probes`。每项填写 `probe_asset_sha256`、`probe_id`、`case_ids`、`expected_failure_id` 和该回归专用的 `requirement_sha256s`。需求摘要只能指向一份回归。所有回归共用已签署的仓库、基线、原测试、镜像和两库版本。Worker 领取任务和恢复已保存的编辑时，都按该任务的当前需求选择回归。

## 受控复跑

从源码执行 `make setup`、启动测试专用 PostgreSQL 和 Redis 后，用 `.venv/bin/pytest -q tests/test_sa22_group_service.py` 验证 PG 路由、两次独立启动、续期及撤权。完整工程候选还需要实际 Docker 回归、跨库证据和故障用例。真实长连接、两用户实群回执、独立操作者主机重启与 72 小时运行按试用计划另外记录。
