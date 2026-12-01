# 飞书请求者审查自己的补丁

群消息里的审查地址为 `https://<团队域名>/source/coding/reviews/<run_id>`。两名成员可以使用同一个站点，各自用浏览器的 HTTP Basic 登录框出示独立的只读凭据。服务按原消息的飞书身份、安装实例、项目、仓库、基线和路径重新核对访问权。

### 启用审查入口

1. 启动 SA20 的 HTTPS 网关，以团队成员能访问的域名和受信任的 TLS 证书提供服务。网关和群控制器运行在同一台 Linux 主机，后台 API 绑定回环地址。网关只向匹配任务审查路径的 GET 请求转发 Basic 凭据。
2. 在群控制器 `/etc/mgar-sa20/controller/server.env` 中设置 `MGAR_V3_WEB_PUBLIC_ORIGIN=https://reviews.example.org` 和 `MGAR_V3_GROUP_REVIEW_READERS_FILE=/etc/mgar-sa20/controller/review-readers.json`，将域名替换为当前网关冻结的源。首次变更环境设置后重启 `mgar-group.service`。在单机受控试验中，也可从回环接口本地访问审查路径。
3. 用以下只读查询核对原任务、平台发送者及内部身份。项目负责人应独立核实申请人的身份，再发放下列凭据。

```sql
SELECT b.ticket_id, b.identity_id, b.source_instance_id, b.project_id,
       t.repository, i.sender_ref->>'actor_id' AS feishu_sender
FROM app.sa_coding_bindings b
JOIN app.threads t USING(thread_id, project_id)
JOIN app.source_ingress_inputs i USING(input_id, source_instance_id, project_id)
WHERE b.ticket_id = :'ticket_id'::uuid;
```

4. 为每名成员单独生成 32 字节随机密码。以下示例将密码写入新建的私有文件，终端只打印应写入配置的 SHA-256。操作账号应在私有临时目录执行，分别为每人选不同的输出文件，用受控私密渠道把身份 UUID 和密码交给本人。

```sh
umask 077
python3 - <<'PY'
import hashlib, secrets
password = secrets.token_urlsafe(32)
with open("member-a-review-password", "x") as output:
    output.write(password + "\n")
print(hashlib.sha256(password.encode("ascii")).hexdigest())
PY
```

5. 由控制器服务账号拥有配置文件，权限设为 `0600`，父目录由管理员或控制器账号控制。将下例中的值替换为查询所得的已授权身份、各自的新密码哈希和负责人批准的 UTC 到期时间。第二名成员需要单独的一条记录，使用其自己的 `identity_id` 和 `token_sha256`。

```json
{
  "schema_version": "sa22-review-readers-v1",
  "readers": [
    {
      "identity_id": "11111111-1111-4111-8111-111111111111",
      "source_instance_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      "project_id": "orders-demo",
      "repository": "example/exporter",
      "token_sha256": "<64位小写十六进制哈希>",
      "valid_until": "2026-12-08T00:00:00Z"
    }
  ]
}
```

### 成员使用和撤权

成员打开原话题中的审查链接，用分配给自己的身份 UUID 作用户名，输入独立密码。通过审查页可以看到该任务的补丁和验证结果。群消息只包含审查地址。原消息失去读取许可、仓库路径被收回、访问其他请求者的任务或验证记录已失效时，页面返回 404。凭据缺失、无效或过期时，浏览器收到 401。

撤权时，在同一受保护目录内准备新 `0600` 文件，删除对应成员记录后用 `mv` 原子替换配置。轮换时替换该成员的密码哈希。控制器每次访问都重新读取文件并核对权限，下一次请求即生效。已经交付的补丁副本仍由收到它的成员持有。
